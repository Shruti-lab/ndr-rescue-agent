"""Customer chat API for the WhatsApp-style web page.

The conversation id is the credential (an unguessable 64-bit link, like a messaging deep link), so there is
no login. The page only ever sees message text, direction and time: never state, timeline, shipment data
or the TMS key. Ops and bot messages both appear as "agent".
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])

ConvId = Annotated[str, Path(pattern=r"^conv_[a-f0-9]{16}$")]


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str = Field(min_length=1, max_length=1000)


@router.get("/{conv_id}/messages")
def messages(request: Request, conv_id: ConvId, after: int = Query(default=0, ge=0)) -> dict:
    store = request.app.state.orch.store
    if store.get_conversation(conv_id) is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {
        "messages": [
            {"id": m["id"], "from": "customer" if m["direction"] == "in" else "agent", "text": m["text"], "at": m["at"]}
            for m in store.get_messages(conv_id, after)
        ]
    }


@router.post("/{conv_id}/messages")
async def send(request: Request, conv_id: ConvId, body: ChatMessage) -> dict:
    try:
        replies = await request.app.state.orch.handle_message(conv_id, body.text)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found") from None
    return {"messages": [{"text": t} for t in replies]}
