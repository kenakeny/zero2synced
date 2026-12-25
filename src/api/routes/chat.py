import json
import logging

from fastapi import APIRouter, Request, HTTPException, Depends
from sse_starlette.sse import EventSourceResponse

from ..db import touch_session
from ..auth import get_current_user, assert_session_owner
from ..agent_pool import agent_turn, get_runner
from ..schemas import ChatRequest
from ..transcript import REPLY_GAP, chat_title, event_text
from ..app import limiter

router = APIRouter(tags=["chat"])
logger = logging.getLogger(__name__)

APP_NAME = "Zero-to-Synced"

NOT_CONNECTED = "Connect your Fivetran account first to start syncing."
AGENT_FAILED = "Something went wrong talking to the agent. Please try again."


async def run_agent_turn(runner, session_id: str, message_text: str, user_id: str):
    """Yields SSE events: token / tool / done / error."""
    from google.genai import types
    from google.adk.agents.run_config import RunConfig, StreamingMode

    message = types.Content(role="user", parts=[types.Part(text=message_text)])
    replies: list[str] = []  # finished pieces of this turn's reply
    gap = ""  # goes before the next streamed chunk if a piece already finished

    try:
        async with agent_turn(user_id):
            async for event in runner.run_async(
                user_id=user_id,
                session_id=session_id,
                new_message=message,
                run_config=RunConfig(streaming_mode=StreamingMode.SSE),
            ):
                for call in event.get_function_calls():
                    yield {"event": "tool", "data": json.dumps(
                        {"name": call.name, "status": "running"})}
                for resp in event.get_function_responses():
                    yield {"event": "tool", "data": json.dumps(
                        {"name": resp.name, "status": "done"})}

                chunk = event_text(event)
                if not chunk:
                    continue
                if event.partial:
                    yield {"event": "token", "data": json.dumps({"text": gap + chunk})}
                    gap = ""
                else:
                    replies.append(chunk)
                    gap = REPLY_GAP

        yield {"event": "done", "data": json.dumps({"text": REPLY_GAP.join(replies)})}

    except Exception:
        # Details stay in the server log: they can name projects, quotas and URLs.
        logger.exception("Agent turn failed for session %s", session_id)
        yield {"event": "error", "data": json.dumps({"message": AGENT_FAILED})}


@router.post("/sessions/{session_id}/chat")
@limiter.limit("30/minute")
async def chat(
    session_id: str,
    body: ChatRequest,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    await assert_session_owner(session_id, user_id)

    runner = await get_runner(request.app, user_id)
    if runner is None:
        raise HTTPException(status_code=409, detail=NOT_CONNECTED)

    from ..app import get_session_lock, get_session_service

    session_service = await get_session_service(request.app)
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=user_id, session_id=session_id
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    # Before streaming: a failed or abandoned turn is still activity.
    await touch_session(session_id, chat_title(session.events, body.message))

    lock = get_session_lock(session_id)

    async def event_stream():
        async with lock:
            async for sse_event in run_agent_turn(runner, session_id, body.message, user_id):
                yield sse_event

    return EventSourceResponse(event_stream())
