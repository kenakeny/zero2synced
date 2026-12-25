# One Fivetran-connected agent per user, created lazily from their stored keys
# and reused across requests. Each one's MCP server is a subprocess that ADK starts
# on first use, and starts again if a turn needs it after we stopped it. So the pool
# keeps the cheap agents and limits how many subprocesses run.
import asyncio
import os
import time
from contextlib import asynccontextmanager

from .fivetran_store import get_credentials

APP_NAME = "Zero-to-Synced"

MAX_RUNNING = int(os.getenv("AGENT_POOL_MAX", "5"))
IDLE_SECONDS = 10 * 60

# user_id -> {"runner", "toolset", "running", "turns", "last_used"}
_pool: dict[str, dict] = {}
_locks: dict[str, asyncio.Lock] = {}
_slots = asyncio.Semaphore(MAX_RUNNING)  # further turns wait for one to finish


def _lock(user_id: str) -> asyncio.Lock:
    if user_id not in _locks:
        _locks[user_id] = asyncio.Lock()
    return _locks[user_id]


async def get_runner(app, user_id: str):
    """Return this user's Runner, or None if they haven't connected Fivetran."""
    if user_id in _pool:
        return _pool[user_id]["runner"]

    async with _lock(user_id):
        if user_id in _pool:  # built while we waited for the lock
            return _pool[user_id]["runner"]

        creds = await get_credentials(user_id)
        if not creds:
            return None

        api_key, api_secret = creds
        from google.adk.runners import Runner
        from ..agent.agent import create_agent
        from .app import get_session_service

        agent, toolset = await create_agent(api_key=api_key, api_secret=api_secret)
        session_service = await get_session_service(app)
        runner = Runner(
            agent=agent,
            app_name=APP_NAME,
            session_service=session_service,
        )
        _pool[user_id] = {
            "runner": runner, "toolset": toolset,
            "running": False, "turns": 0, "last_used": time.monotonic(),
        }
        return runner


async def _stop(entry: dict) -> None:
    entry["running"] = False
    try:
        await entry["toolset"].close()
    except Exception:
        pass


def _idle() -> list[dict]:
    """Running subprocesses with no turn in progress, longest idle first."""
    idle = [e for e in _pool.values() if e["running"] and not e["turns"]]
    return sorted(idle, key=lambda e: e["last_used"])


@asynccontextmanager
async def agent_turn(user_id: str):
    """Hold the user's subprocess for one turn, stopping idle ones to make room."""
    async with _slots:
        entry = _pool.get(user_id)
        if entry is None:
            yield
            return
        entry["turns"] += 1
        entry["running"] = True
        try:
            while sum(e["running"] for e in _pool.values()) > MAX_RUNNING and _idle():
                await _stop(_idle()[0])
            yield
        finally:
            entry["turns"] -= 1
            entry["last_used"] = time.monotonic()


async def stop_idle() -> None:
    for entry in _idle():
        # Checked again here: a turn may have started while we stopped the last one.
        if not entry["turns"] and time.monotonic() - entry["last_used"] > IDLE_SECONDS:
            await _stop(entry)


async def stop_idle_forever() -> None:
    while True:
        await asyncio.sleep(60)
        await stop_idle()


async def invalidate(user_id: str) -> None:
    """Drop a user's cached agent (e.g. after they reconnect with new keys)."""
    entry = _pool.pop(user_id, None)
    if entry:
        await _stop(entry)


async def close_all() -> None:
    for entry in list(_pool.values()):
        await _stop(entry)
    _pool.clear()
