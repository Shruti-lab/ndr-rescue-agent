"""Ops console API (M5): live list, conversation view with timeline, human takeover, metrics.

Auth is one shared bearer token (CONSOLE_TOKEN, >= 24 chars) compared in constant time. The router is only
mounted when the token is set, so an unconfigured deployment exposes nothing. The console never returns a
phone number (none is stored) and shows only the customer's first name.
"""

from __future__ import annotations

import hmac
import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from ..orchestrator import OpsError
from ..tms import CircuitOpenError, TmsRejected, TmsUnavailable

log = logging.getLogger(__name__)

_CONV = r"^conv_[a-f0-9]{16}$"
ConvId = Annotated[str, Path(pattern=_CONV)]
Short = Annotated[str | None, Query(max_length=64)]


def require_console_token(request: Request, authorization: str | None = Header(default=None)) -> None:
    expected = request.app.state.settings.secret("console_token")
    supplied = authorization[7:].strip() if authorization and authorization[:7].lower() == "bearer " else ""
    if not expected or not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        log.warning("console auth failed", extra={"path": request.url.path})   # never the supplied value
        raise HTTPException(status_code=401, detail="Unauthorized")


router = APIRouter(prefix="/api/console", tags=["console"], dependencies=[Depends(require_console_token)])


class StartBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    awb: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")


class OpsMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str = Field(min_length=1, max_length=1000)


_OPS_ERRORS = {
    "not_found": (404, "Conversation not found"),
    "not_human": (409, "Take over the conversation before sending a message"),
    "opted_out": (409, "Customer has opted out; nothing can be sent"),
    "blocked": (422, "Message not sent: it mentions a refund, discount or similar promise"),
    "cap": (409, "Message limit for this conversation reached"),
}


def _ops_http(exc: OpsError) -> HTTPException:
    status, detail = _OPS_ERRORS.get(exc.code, (400, "Request refused"))
    return HTTPException(status_code=status, detail=detail)


@router.get("/conversations")
def list_conversations(
    request: Request,
    brand: Short = None,
    reason_code: Short = None,
    state: Short = None,
    language: Short = None,
    awb: Short = None,
    needs_attention: bool | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> dict:
    store = request.app.state.orch.store
    rows = store.list_conversations(
        brand=brand, reason_code=reason_code, state=state, language=language, awb_prefix=awb,
        needs_attention=needs_attention, limit=limit, offset=offset,
    )
    return {"data": rows, "limit": limit, "offset": offset}


@router.post("/conversations")
async def start_conversation(request: Request, body: StartBody) -> dict:
    """Open (or return) the conversation for an AWB using the server's own TMS key. Used for demos and pilots."""
    state = request.app.state
    key = state.settings.secret("tms_api_key")
    if not key or not state.settings.tms_base_url:
        raise HTTPException(status_code=503, detail="TMS is not configured")
    try:
        async with state.tms_factory(key) as tms:
            ndr = await tms.get_ndr_by_awb(body.awb)
    except (TmsRejected, TmsUnavailable, CircuitOpenError):
        raise HTTPException(status_code=503, detail="TMS unavailable") from None
    if ndr is None:
        raise HTTPException(status_code=404, detail="NDR not found")
    conv_id, _ = await state.orch.start_conversation(ndr, api_key=key)
    return {"conversation_id": conv_id}


@router.get("/filters")
def filters(request: Request) -> dict:
    return {"brands": request.app.state.orch.store.brands()}


@router.get("/metrics")
def metrics(request: Request, brand: Short = None) -> dict:
    return request.app.state.orch.store.metrics(brand)


@router.get("/conversations/{conv_id}")
def conversation(request: Request, conv_id: ConvId, after_message: int = Query(default=0, ge=0)) -> dict:
    store = request.app.state.orch.store
    conv = store.get_conversation(conv_id)
    ship = store.get_shipment(conv["awb"]) if conv else None
    if conv is None or ship is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    ndr = ship.get("ndr") or {}
    return {
        "conversation": {
            k: conv[k] for k in ("id", "awb", "state", "mode", "language", "needs_attention", "created_at", "updated_at", "reminder_sent_at")
        },
        "shipment": {
            "brand": ship["brand"], "reason_code": ship["reason_code"], "courier_remark": ndr.get("courier_remark"),
            "customer_first_name": (ship.get("customer_name") or "").split(" ")[0] or None, "city": ship["city"],
            "cod_amount": ship["cod_amount"], "attempt_no": ship["attempt_no"], "outcome": ship["outcome"],
            "opted_out": bool(ship["opted_out"]), "status": ship["status"],
        },
        "pending_writes": [
            {"action": r["action"], "attempts": r["attempts"], "last_error": r["last_error"]}
            for r in store.outbox_pending() if r["awb"] == conv["awb"]
        ],
        "messages": store.get_messages(conv_id, after_message),
        "timeline": store.get_timeline(conv["awb"]),
    }


async def _act(coro) -> dict:
    try:
        return {"ok": True, "changed": await coro}
    except OpsError as exc:
        raise _ops_http(exc) from None


@router.post("/conversations/{conv_id}/takeover")
async def takeover(request: Request, conv_id: ConvId) -> dict:
    return await _act(request.app.state.orch.takeover(conv_id))


@router.post("/conversations/{conv_id}/release")
async def release(request: Request, conv_id: ConvId) -> dict:
    return await _act(request.app.state.orch.release(conv_id))


@router.post("/conversations/{conv_id}/clear-attention")
async def clear_attention(request: Request, conv_id: ConvId) -> dict:
    async def run() -> bool:
        await request.app.state.orch.clear_attention(conv_id)
        return True

    return await _act(run())


@router.post("/conversations/{conv_id}/messages")
async def send_message(request: Request, conv_id: ConvId, body: OpsMessage) -> dict:
    async def run() -> bool:
        await request.app.state.orch.ops_message(conv_id, body.text)
        return True

    return await _act(run())
