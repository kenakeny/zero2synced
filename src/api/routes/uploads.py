import asyncio
import json
import uuid
from pathlib import Path

from fastapi import APIRouter, Request, UploadFile, HTTPException, Depends
from sse_starlette.sse import EventSourceResponse
from sqlalchemy import text

from ..db import get_engine, touch_session
from ..auth import get_current_user, assert_session_owner
from ..agent_pool import get_runner
from ..ingestion import parse_file, upload_to_s3, build_agent_notification
from ..schemas import UploadInfo
from ..transcript import chat_title
from ..app import limiter
from .chat import APP_NAME, run_agent_turn

router = APIRouter(tags=["uploads"])

MAX_BYTES = 20 * 1024 * 1024


@router.post("/sessions/{session_id}/files")
@limiter.limit("10/minute")
async def upload_file(
    session_id: str,
    file: UploadFile,
    request: Request,
    user_id: str = Depends(get_current_user),
):
    await assert_session_owner(session_id, user_id)

    runner = await get_runner(request.app, user_id)
    if runner is None:
        raise HTTPException(
            status_code=409, detail="Connect your Fivetran account first to start syncing."
        )

    from ..app import get_session_lock, get_session_service

    session_service = await get_session_service(request.app)
    session = await session_service.get_session(
        app_name=APP_NAME, user_id=user_id, session_id=session_id
    )
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")

    raw = await file.read(MAX_BYTES + 1)  # never holds more than the limit in memory
    if len(raw) > MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 20 MB)")

    safe_name = Path((file.filename or "upload").replace("\\", "/")).name or "upload"

    try:
        parsed = await asyncio.to_thread(parse_file, safe_name, raw)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    file_id = str(uuid.uuid4())

    s3_key = f"uploads/{session_id}/{file_id}.csv"
    s3_uri = await asyncio.to_thread(upload_to_s3, parsed.csv_bytes, s3_key)
    status = "uploaded_to_s3" if s3_uri else "context_only"

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO uploads (id, session_id, filename, s3_key, status, row_count, columns) "
                "VALUES (:id, :sid, :fn, :key, :st, :rc, :cols)"
            ),
            {
                "id": file_id, "sid": session_id, "fn": safe_name,
                "key": s3_key if s3_uri else None, "st": status,
                "rc": parsed.row_count, "cols": json.dumps(parsed.columns),
            },
        )

    # tell the agent about the file; stream its reaction back as SSE
    notification = build_agent_notification(safe_name, parsed, s3_uri)
    await touch_session(session_id, chat_title(session.events, notification))

    lock = get_session_lock(session_id)

    async def event_stream():
        yield {"event": "file", "data": json.dumps({
            "file_id": file_id, "filename": safe_name, "status": status,
            "row_count": parsed.row_count, "columns": parsed.columns,
        })}
        async with lock:
            async for sse_event in run_agent_turn(runner, session_id, notification, user_id):
                yield sse_event

    return EventSourceResponse(event_stream())


@router.get("/sessions/{session_id}/files", response_model=list[UploadInfo])
async def list_files(session_id: str, user_id: str = Depends(get_current_user)):
    await assert_session_owner(session_id, user_id)
    engine = get_engine()
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT id, filename, status, row_count, columns "
                    "FROM uploads WHERE session_id = :sid ORDER BY created_at DESC"
                ),
                {"sid": session_id},
            )
        ).fetchall()
    return [
        UploadInfo(
            file_id=r.id, filename=r.filename, status=r.status,
            row_count=r.row_count,
            columns=json.loads(r.columns) if r.columns else None,
        )
        for r in rows
    ]
