"""TMS webhook receiver. The payload is a hint, never a source of truth (see ingest.py)."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse

from ..ingest import extract_awb

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])

MAX_BODY_BYTES = 16 * 1024


async def _process(request_app, awb: str) -> None:
    try:
        outcome = await request_app.state.webhook.handle(awb)
        log.info("webhook handled", extra={"outcome": outcome})
    except Exception as exc:  # a background task must never raise into the server
        log.error("webhook processing failed", extra={"error": type(exc).__name__})


@router.post("/ndr", status_code=202)
async def ndr_created(request: Request, background: BackgroundTasks):
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return JSONResponse({"error": "Payload too large"}, status_code=413)
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return JSONResponse({"accepted": False}, status_code=202)  # never make the sender retry garbage
    awb = extract_awb(payload)
    if awb:
        background.add_task(_process, request.app, awb)
    return {"accepted": bool(awb)}
