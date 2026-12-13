import json
import logging
import time
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from nanoid import generate

from app.services.redis import redis, save_session, get_session, extend_session_ttl
from app.models import Session
from app.services.llm import extract_waitlist_context
from app.services.turnstile import verify_turnstile

logger = logging.getLogger(__name__)
router = APIRouter(tags=["waitlist"])


class WaitlistStartRequest(BaseModel):
    name: str
    email: str
    website: str
    phone: str | None = None
    cf_turnstile_response: str | None = None


class WaitlistSubmitRequest(BaseModel):
    session_id: str


@router.post("/waitlist/start")
async def waitlist_start(request: Request, body: WaitlistStartRequest):
    client_ip = request.client.host if request.client else ""

    if not await verify_turnstile(body.cf_turnstile_response or "", client_ip):
        raise HTTPException(status_code=403, detail="Turnstile verification failed")

    session_id = generate(size=10)

    session = Session(
        session_id=session_id,
        kb_id="demo",
        messages=[],
        contact_captured=True,
        contact_value=body.email,
        created_at=int(time.time()),
    )

    await redis.set(
        f"waitlist:{session_id}",
        json.dumps(
            {
                "name": body.name,
                "email": body.email,
                "website": body.website,
                "phone": body.phone or "",
            }
        ),
        ex=3600,
    )

    await save_session(session_id, session)
    await extend_session_ttl(session_id, ttl=86400)
    return {"session_id": session_id}


@router.post("/waitlist/submit")
async def waitlist_submit(body: WaitlistSubmitRequest):
    raw = await redis.get(f"waitlist:{body.session_id}")
    if not raw:
        raise HTTPException(status_code=404, detail="Waitlist session not found")

    prefill = json.loads(raw)
    session = await get_session(body.session_id)

    if session and session.messages:
        transcript = "\n".join(f"{m.role}: {m.text}" for m in session.messages)
        await extract_waitlist_context(transcript)

    logger.info(
        "[waitlist] submission received session_id=%s website=%s",
        body.session_id,
        prefill.get("website", ""),
    )

    return {"status": "ok"}
