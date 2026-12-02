from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, HTTPException

from .mcp_registration import configure_mcp_registration
from .mcp_server import build_mcp_server
from .models import CreateShipmentRequest, ResetResponse, ShipmentItemResponse, ShipmentResponse
from .shipping import (
    InvalidShipmentError,
    Shipment,
    ShipmentNotFoundError,
    ShippingStore,
    TrackingNumberNotFoundError,
)
from .settings import settings
from .tracing import configure_tracing

configure_tracing()
store = ShippingStore()
mcp_server = build_mcp_server(store)
# Stateless: no Mcp-Session-Id, no per-client transport kept between requests,
# and a plain JSON response per POST rather than an SSE stream -- every
# request stands alone, so any replica can serve any call and a restart
# strands no client. Clients speaking the 2026-07-28 protocol revision are
# session-less by definition; stateless_http extends the same treatment to
# handshake-era (2025) clients instead of opening a session for them.
mcp_app = mcp_server.streamable_http_app(
    streamable_http_path="/",
    stateless_http=True,
    json_response=True,
    host=settings.HOST,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(mcp_app.router.lifespan_context(mcp_app))
        await configure_mcp_registration(mcp_server)
        yield


app = FastAPI(title="Local Shipping API", lifespan=lifespan)
app.mount("/mcp", mcp_app)


def _to_response(shipment: Shipment) -> ShipmentResponse:
    return ShipmentResponse(
        id=shipment.id,
        po_number=shipment.po_number,
        customer_name=shipment.customer_name,
        customer_address=shipment.customer_address,
        items=[ShipmentItemResponse(sku=item.sku, qty=item.qty) for item in shipment.items],
        carrier=shipment.carrier,
        tracking_number=shipment.tracking_number,
        status=shipment.status,
        shipped_at=shipment.shipped_at,
        estimated_delivery=shipment.estimated_delivery,
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/shipments", response_model=ShipmentResponse)
def create_shipment(body: CreateShipmentRequest) -> ShipmentResponse:
    try:
        shipment = store.create_shipment(
            body.po_number,
            body.customer_name,
            body.customer_address,
            [(item.sku, item.qty) for item in body.items],
        )
    except InvalidShipmentError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    return _to_response(shipment)


@app.get("/shipments", response_model=list[ShipmentResponse])
def list_shipments(po_number: str | None = None) -> list[ShipmentResponse]:
    return [_to_response(s) for s in store.list_shipments(po_number)]


@app.get("/shipments/tracking/{tracking_number}", response_model=ShipmentResponse)
def get_shipment_by_tracking(tracking_number: str) -> ShipmentResponse:
    try:
        shipment = store.get_shipment_by_tracking(tracking_number)
    except TrackingNumberNotFoundError:
        raise HTTPException(
            status_code=404, detail=f"Unknown tracking number: {tracking_number}"
        ) from None
    return _to_response(shipment)


@app.get("/shipments/{shipment_id}", response_model=ShipmentResponse)
def get_shipment(shipment_id: int) -> ShipmentResponse:
    try:
        shipment = store.get_shipment(shipment_id)
    except ShipmentNotFoundError:
        raise HTTPException(status_code=404, detail=f"Unknown shipment: {shipment_id}") from None
    return _to_response(shipment)


@app.post("/shipments/reset", response_model=ResetResponse)
def reset_shipments() -> ResetResponse:
    store.reset()
    return ResetResponse(status="ok", shipment_count=len(store.list_shipments()))
