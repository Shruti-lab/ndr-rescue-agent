"""Evaluation hooks, kept exactly as specified (enabled only with EVAL_HOOKS=1).

POST /api/eval/conversations                   {"awb","tms_api_key"} -> {"conversation_id","messages":[{"text"}]}
POST /api/eval/conversations/{id}/messages     {"text"}              -> {"messages":[{"text"}]}

The second call returns only after the agent finished acting on the message, including any TMS
write-back (retries, reconciliation of a lost response). The TMS client is built per request from the
supplied key; the key is held in memory for that conversation only and is never logged or stored.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ..tms import CircuitOpenError, TmsRejected, TmsUnavailable

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/eval", tags=["eval"])

_AWB = r"^[A-Za-z0-9_-]{1,64}$"
_KEY = r"^[A-Za-z0-9_.-]{8,128}$"
_CONV = r"^conv_[a-f0-9]{16}$"


class StartBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    awb: str = Field(pattern=_AWB)
    tms_api_key: SecretStr = Field(min_length=8, max_length=128)


class Message(BaseModel):
    text: str


class StartResponse(BaseModel):
    conversation_id: str
    messages: list[Message]


class MessageBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str = Field(min_length=1, max_length=1000)


class RepliesResponse(BaseModel):
    messages: list[Message]


def _err(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


@router.post("/conversations", response_model=StartResponse)
async def start_conversation(body: StartBody, request: Request):
    state = request.app.state
    if not state.settings.tms_base_url:
        return _err(503, "TMS not configured")
    key = body.tms_api_key.get_secret_value()
    try:
        async with state.tms_factory(key) as tms:
            ndr = await tms.get_ndr_by_awb(body.awb)
    except TmsRejected as exc:
        return _err(401, "TMS key rejected") if exc.status in {401, 403} else _err(404, "NDR not found")
    except (TmsUnavailable, CircuitOpenError):
        return _err(503, "TMS unavailable")
    if ndr is None:
        return _err(404, "NDR not found")
    conv_id, texts = await state.orch.start_conversation(ndr, api_key=key)
    return StartResponse(conversation_id=conv_id, messages=[Message(text=t) for t in texts])


@router.post("/conversations/{conversation_id}/messages", response_model=RepliesResponse)
async def post_message(conversation_id: str, body: MessageBody, request: Request):
    import re

    if not re.match(_CONV, conversation_id):
        return _err(404, "Conversation not found")
    orch = request.app.state.orch
    try:
        texts = await orch.handle_message(conversation_id, body.text)
    except KeyError:
        return _err(404, "Conversation not found")
    return RepliesResponse(messages=[Message(text=t) for t in texts])
