import uuid
from fastapi import APIRouter, Request, HTTPException, Depends
from sqlalchemy import text

from ..db import get_engine, backfill_session_title
from ..auth import get_current_user, assert_session_owner
from ..schemas import SessionInfo, HistoryMessage
from ..transcript import chat_title, history_messages
from ..app import limiter

router = APIRouter(tags=["sessions"])

APP_NAME = "Zero-to-Synced"


@router.post("/sessions")
@limiter.limit("30/minute")
async def create_session(request: Request, user_id: str = Depends(get_current_user)):
    from ..app import get_session_service

    session_id = str(uuid.uuid4())
    # ADK isolates conversation state by user_id; use the real authenticated user.
    session_service = await get_session_service(request.app)
    await session_service.create_session(
        app_name=APP_NAME, user_id=user_id, session_id=session_id
    )
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO app_sessions (id, user_id) VALUES (:id, :uid)"),
            {"id": session_id, "uid": user_id},
        )
    return {"session_id": session_id}


@router.get("/sessions", response_model=list[SessionInfo])
async def list_sessions(user_id: str = Depends(get_current_user)):
    engine = get_engine()
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT id, title, created_at, last_active "
                    "FROM app_sessions WHERE user_id = :uid ORDER BY last_active DESC"
                ),
                {"uid": user_id},
            )
        ).fetchall()
    return [
        SessionInfo(
            session_id=r.id, title=r.title,
            created_at=r.created_at, last_active=r.last_active,
        )
        for r in rows
    ]


@router.get("/sessions/{session_id}/history", response_model=list[HistoryMessage])
async def get_history(
    session_id: str, request: Request, user_id: str = Depends(get_current_user)
):
    from ..app import get_session_service

    await assert_session_owner(session_id, user_id)
    session_service = await get_session_service(request.app)
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=user_id, session_id=session_id
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    messages = history_messages(session.events)
    if any(m["role"] == "user" for m in messages):
        await backfill_session_title(session_id, chat_title(session.events, ""))
    return messages


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str, request: Request, user_id: str = Depends(get_current_user)
):
    await assert_session_owner(session_id, user_id)

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM uploads WHERE session_id = :sid"),
            {"sid": session_id},
        )
        await conn.execute(
            text("DELETE FROM app_sessions WHERE id = :sid AND user_id = :uid"),
            {"sid": session_id, "uid": user_id},
        )

    from ..app import get_session_service

    service = await get_session_service(request.app)
    if hasattr(service, "delete_session"):
        try:
            await service.delete_session(
                app_name=APP_NAME, user_id=user_id, session_id=session_id
            )
        except Exception:
            pass

    request.app.state.session_locks.pop(session_id, None)
    return {"deleted": True}
