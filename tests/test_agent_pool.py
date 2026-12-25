# The limits on per-user Fivetran subprocesses. Offline: fake toolsets, no agent.
import asyncio
import time

import pytest

from src.api import agent_pool
from src.api.agent_pool import agent_turn


class Toolset:
    closed = 0

    async def close(self):
        self.closed += 1


@pytest.fixture
def pool(monkeypatch):
    """Three users, u1 used longest ago, and room for two subprocesses."""
    entries = {
        f"u{n}": {"runner": None, "toolset": Toolset(), "running": False, "turns": 0,
                  "last_used": time.monotonic() - 100 + n}
        for n in (1, 2, 3)
    }
    monkeypatch.setattr(agent_pool, "_pool", entries)
    monkeypatch.setattr(agent_pool, "MAX_RUNNING", 2)
    monkeypatch.setattr(agent_pool, "_slots", asyncio.Semaphore(2))
    return entries


def running(pool):
    return {user for user, entry in pool.items() if entry["running"]}


def test_longest_idle_subprocess_makes_room(pool):
    async def scenario():
        for user in ("u1", "u2", "u3"):
            async with agent_turn(user):
                pass
            await asyncio.sleep(0.02)  # Windows' clock ticks every ~16 ms

    asyncio.run(scenario())
    assert running(pool) == {"u2", "u3"}
    assert [e["toolset"].closed for e in pool.values()] == [1, 0, 0]


def test_busy_subprocesses_are_never_stopped_and_extra_turns_wait(pool):
    async def scenario():
        async def third():
            async with agent_turn("u3"):
                pass

        async with agent_turn("u1"):
            async with agent_turn("u2"):
                waiting = asyncio.create_task(third())
                await asyncio.sleep(0.02)
                assert not waiting.done()
                assert running(pool) == {"u1", "u2"}
                assert not any(e["toolset"].closed for e in pool.values())
            await asyncio.wait_for(waiting, 1)

    asyncio.run(scenario())
    assert pool["u1"]["toolset"].closed == 0


def test_only_idle_subprocesses_time_out(pool, monkeypatch):
    monkeypatch.setattr(agent_pool, "IDLE_SECONDS", 0)

    async def scenario():
        async with agent_turn("u1"):
            pass
        async with agent_turn("u2"):
            await asyncio.sleep(0.02)
            await agent_pool.stop_idle()

    asyncio.run(scenario())
    assert running(pool) == {"u2"}


def test_an_abandoned_turn_gives_its_slot_back(pool):
    async def stream():
        async with agent_turn("u1"):
            yield 1
            yield 2

    async def scenario():
        async for _ in stream():
            break  # the browser went away mid-reply
        await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert pool["u1"]["turns"] == 0
    assert agent_pool._slots._value == 2
