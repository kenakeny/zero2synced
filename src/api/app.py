# FastAPI entrypoint. Agents are created per-user from each user's stored
# Fivetran keys (see agent_pool), so we do NOT build a shared agent at startup.
import asyncio
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# Bootstrap Vertex AI service account credentials from env var.
# Must happen before any google-auth import so ADC resolution picks it up.
_sa_json = os.getenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", "").strip().lstrip("﻿")
if _sa_json and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
    try:
        _tf = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False)
        _tf.write(_sa_json)
        _tf.close()
        os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = _tf.name
    except Exception:
        pass

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

logger = logging.getLogger(__name__)


def client_ip(request: Request) -> str:
    """On Fly every connection comes from its proxy, which passes on the real address.
    Elsewhere anyone could send that header, so it's ignored."""
    if os.getenv("FLY_APP_NAME"):
        return request.headers.get("Fly-Client-IP") or get_remote_address(request)
    return get_remote_address(request)


limiter = Limiter(key_func=client_ip)

from .db import init_tables, get_db_url  # noqa: E402
from .routes import chat, sessions, uploads, auth, fivetran  # noqa: E402
from .agent_pool import close_all, stop_idle_forever  # noqa: E402

APP_NAME = "Zero-to-Synced"


_storage_lock = asyncio.Lock()


async def get_session_service(app: FastAPI):
    """Return the ADK session service, first creating it and our tables if needed."""
    if getattr(app.state, "session_service", None) is None:
        async with _storage_lock:
            if getattr(app.state, "session_service", None) is None:
                from google.adk.sessions import DatabaseSessionService

                await init_tables()
                # Set last: once it's there, requests assume the tables are too.
                app.state.session_service = DatabaseSessionService(
                    db_url=get_db_url(), connect_args={"ssl": True}
                )
    return app.state.session_service


async def _warmup(app: FastAPI) -> None:
    """Get storage ready without blocking port binding, retrying while the DB is down."""
    delay = 1
    while True:
        try:
            await get_session_service(app)
            return
        except Exception:
            logger.exception("Storage isn't ready; retrying in %ss", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.session_locks = {}  # session_id -> asyncio.Lock
    app.state.session_service = None
    # Warm up ADK + Neon Postgres in the background so Uvicorn binds :8080
    # immediately and Fly's proxy doesn't time out during cold starts.
    tasks = [
        asyncio.create_task(_warmup(app)),
        asyncio.create_task(stop_idle_forever()),
    ]

    yield

    for task in tasks:
        task.cancel()
    await close_all()  # shut down any per-user MCP subprocesses


app = FastAPI(title="Zero-to-Synced API", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Same-origin in production (the API serves the built frontend), so CORS is
# only needed for local dev or a split deploy. Override with CORS_ORIGINS
# (comma-separated) when the frontend is hosted on a different origin.
_default_origins = "http://localhost:5173,http://localhost:3000"
_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", _default_origins).split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router, prefix="/api")
app.include_router(fivetran.router, prefix="/api")
app.include_router(sessions.router, prefix="/api")
app.include_router(chat.router, prefix="/api")
app.include_router(uploads.router, prefix="/api")


@app.get("/api/health")
async def health():
    return {"status": "ok"}


def get_session_lock(session_id: str) -> asyncio.Lock:
    locks = app.state.session_locks
    if session_id not in locks:
        locks[session_id] = asyncio.Lock()
    return locks[session_id]


# Serve the built React app (frontend/dist) as a same-origin SPA, if present.
# Mounted last so it never shadows the /api routes above. No-ops in local dev
# where you run Vite separately and there's no dist/ yet.
_frontend_dist = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if _frontend_dist.is_dir():
    app.mount("/", StaticFiles(directory=str(_frontend_dist), html=True), name="frontend")
