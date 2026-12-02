"""Registers this service's MCP server (and keeps its discovered tool list
fresh) in MLflow's MCP Server Registry -- mlflow.genai.register_mcp_server /
update_mcp_server_version, experimental as of mlflow==3.15.0.

Why this doesn't call mlflow.genai.refresh_mcp_server_version_tools():
that function (and register_mcp_server's own auto-discovery when `tools` is
omitted) does its tool discovery *client-side*, in this process, using the
`fastmcp` package from the optional `mlflow[mcp]` extra. That extra pins
fastmcp<4, every fastmcp 3.x requires mcp<2, and this service hosts its MCP
server on mcp 2.x -- so the extra can't be installed here, and without it
every refresh raises "MCP tool discovery requires the optional MCP
dependencies" and every registration silently stores tools=None.
refresh_mcp_server_version_tools is just get version -> discover tools ->
update_mcp_server_version(tools=...), so this module does the same thing,
except discovery asks this process's own MCPServer for its tool list
directly (the same definitions tools/list serves) instead of scraping it
back over the network. That also drops the race the network scrape had: the
public remote URL in server.json routes through a Service/Route that may not
send traffic to this pod yet (or still sends it to the previous pod) a few
seconds into startup.

Also records this version's remotes[] as approved *access endpoints*
(mlflow.genai.create_mcp_access_endpoint) rather than leaving MLflow to show
the raw server.json remote URL as an unmanaged "official" endpoint -- access
endpoints are what MLflow's own UI/consumers are meant to connect through.
There is no server.json field for this (access endpoints are a registry-side
concept, not part of the MCP server.json schema), so it has to happen here.

Reuses the exact same MLFLOW_TRACKING_URI / MLFLOW_WORKSPACE /
MLFLOW_TRACKING_AUTH env vars tracing.py and prompts.py already rely on --
mlflow reads all three natively from the environment (MLFLOW_WORKSPACE is
equivalent to calling mlflow.set_workspace()), so nothing is set explicitly
here. Disabled outright, like tracing, when no tracking URI is configured;
independently toggleable via MCP_AUTODISCOVERY_ENABLED for a deployment that
has tracing on but doesn't want registry writes.

The server.json payload is read from this service's own server.json (sibling
of src/, see settings.MCP_SERVER_JSON_PATH) rather than duplicated as
hardcoded name/version strings, so the registry entry can never drift from
what's actually published there. That file deliberately has no remotes[]:
where this service is reachable depends on the cluster/namespace it's
deployed into, so remotes[] is filled in at runtime from
settings.MCP_REMOTE_URLS, which the Helm chart computes per deployment (see
deploy/helm/templates/_helpers.tpl "adc.mcp.remoteUrl"). Unset (e.g. local
dev) means the version is registered with no remotes/access endpoints.

configure_mcp_registration() is awaited from app.py's lifespan; it fires
the registry calls as a background task, after a short configurable delay,
so registry latency or outages never block startup.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from mlflow.exceptions import MlflowException

from .settings import settings

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer
    from mlflow.entities.mcp_server import MCPTool

logger = logging.getLogger(__name__)

# <service>/src/mcp_registration.py -> <service>/src -> <service>
_SERVICE_ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_SERVER_JSON_PATH = _SERVICE_ROOT / "server.json"

# Keeps the background task alive -- asyncio only holds a weak reference to
# a task once its creator drops the local variable, and configure_mcp_registration()
# returns immediately after scheduling it.
_background_tasks: set[asyncio.Task] = set()


def _server_json_path() -> Path:
    configured = settings.MCP_SERVER_JSON_PATH
    if not configured:
        return _DEFAULT_SERVER_JSON_PATH
    path = Path(configured)
    return path if path.is_absolute() else _SERVICE_ROOT / path


def _load_server_json() -> dict:
    server_json = json.loads(_server_json_path().read_text())
    remote_urls = [url.strip() for url in (settings.MCP_REMOTE_URLS or "").split(",") if url.strip()]
    if remote_urls:
        server_json["remotes"] = [{"type": "streamable-http", "url": url} for url in remote_urls]
    return server_json


def _source_url(server_json: dict) -> str | None:
    repository = server_json.get("repository") or {}
    if not repository.get("url"):
        return None
    subfolder = repository.get("subfolder", "")
    return f"{repository['url']}/blob/main/{subfolder}/server.json"


async def _discover_tools(mcp_server: MCPServer) -> list[MCPTool]:
    """This process's own tool list, converted to MLflow's MCPTool -- the same
    conversion mlflow.genai.mcp_tool_discovery applies to what a remote
    tools/list returns (MCP wire-format dict, minus the protocol-only _meta
    field MCPTool doesn't model)."""
    from mlflow.entities.mcp_server import MCPTool

    tools = []
    for tool in await mcp_server.list_tools():
        data = tool.model_dump(by_alias=True, exclude_none=True, mode="json")
        data.pop("_meta", None)
        data.pop("meta", None)
        tools.append(MCPTool.from_dict(data))
    return tools


def _ensure_access_endpoints(name: str, version: str, server_json: dict) -> None:
    """Backfills access endpoints for a server version that was registered
    before this existed, or by a call that hit the RESOURCE_ALREADY_EXISTS
    branch below (register_mcp_server's create_access_endpoints_from_remotes
    only fires on the call that actually creates the version). Idempotent --
    safe to call on every startup."""
    import mlflow.genai

    remotes = server_json.get("remotes") or []
    if not remotes:
        return
    try:
        existing_urls = {
            ep.url
            for ep in mlflow.genai.search_mcp_access_endpoints(server_name=name, server_version=version)
        }
    except Exception:
        logger.warning("Could not list existing MCP access endpoints for %s@%s", name, version, exc_info=True)
        return

    for remote in remotes:
        url = remote.get("url")
        if not url or url in existing_urls:
            continue
        try:
            mlflow.genai.create_mcp_access_endpoint(
                server_name=name,
                url=url,
                transport_type=remote.get("type", "streamable-http"),
                server_version=version,
            )
            logger.info("Created MCP access endpoint for %s@%s -> %s", name, version, url)
        except MlflowException as exc:
            if exc.error_code == "RESOURCE_ALREADY_EXISTS":
                logger.debug("MCP access endpoint for %s@%s -> %s already exists", name, version, url)
            else:
                logger.warning(
                    "Could not create MCP access endpoint for %s@%s -> %s: %s", name, version, url, exc
                )
        except Exception:
            logger.warning(
                "Could not create MCP access endpoint for %s@%s -> %s", name, version, url, exc_info=True
            )


def _register_and_refresh(tools: list[MCPTool]) -> None:
    import mlflow.genai  # deferred: keeps a cold import cheap when unused, same as prompts.py

    server_json = _load_server_json()
    name = server_json["name"]
    version = server_json["version"]

    try:
        mlflow.genai.register_mcp_server(
            server_json=server_json,
            source=_source_url(server_json),
            status="active",
            # Passed explicitly so MLflow doesn't attempt its own fastmcp-based
            # discovery (see module docstring).
            tools=tools,
            create_access_endpoints_from_remotes=True,
        )
        logger.info("Registered MCP server %s@%s in MLflow with %d tools", name, version, len(tools))
        newly_registered = True
    except MlflowException as exc:
        newly_registered = False
        if exc.error_code == "RESOURCE_ALREADY_EXISTS":
            logger.debug("MCP server %s@%s already registered in MLflow", name, version)
        else:
            logger.warning("Could not register MCP server %s@%s in MLflow: %s", name, version, exc)
    except Exception:
        newly_registered = False
        logger.warning("Could not register MCP server %s@%s in MLflow", name, version, exc_info=True)

    _ensure_access_endpoints(name, version, server_json)

    if newly_registered:
        return
    # Equivalent of mlflow.genai.refresh_mcp_server_version_tools(name, version):
    # overwrite the stored tool snapshot with what this build actually serves,
    # so a tool added/changed without bumping server.json's version still
    # shows up.
    try:
        mlflow.genai.update_mcp_server_version(name=name, version=version, tools=tools)
        logger.info("Refreshed MCP tools for %s@%s in MLflow (%d tools)", name, version, len(tools))
    except Exception:
        logger.warning("Could not refresh MCP tools for %s@%s in MLflow", name, version, exc_info=True)


async def configure_mcp_registration(mcp_server: MCPServer) -> None:
    """Schedules background MCP registry registration/tool refresh for
    `mcp_server` (the same instance mounted at /mcp). Never raises and never
    blocks the caller -- registry connectivity problems must not prevent
    this service from serving traffic."""
    if not settings.MLFLOW_TRACKING_URI or not settings.MCP_AUTODISCOVERY_ENABLED:
        return

    async def _run() -> None:
        await asyncio.sleep(settings.MCP_AUTODISCOVERY_STARTUP_DELAY_SECONDS)
        try:
            tools = await _discover_tools(mcp_server)
            await asyncio.to_thread(_register_and_refresh, tools)
        except Exception:
            logger.warning("MCP tool autodiscovery failed", exc_info=True)

    task = asyncio.create_task(_run())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
