# Session chats over HTTP: real routes and SSE framing, SQLite standing in for
# Postgres and a scripted runner standing in for the agent. Offline.
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from src.api.app import app, limiter
from src.api import db
from src.api.auth import get_current_user
from src.api.fivetran_store import encrypt
from src.api.routes import chat, uploads

LONG_AGO = "2000-01-01 00:00:00"

SCHEMA = """
CREATE TABLE app_sessions (
    id TEXT PRIMARY KEY, user_id TEXT, title TEXT NOT NULL DEFAULT 'New chat',
    created_at TIMESTAMP NOT NULL, last_active TIMESTAMP NOT NULL
);
CREATE TABLE uploads (
    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, filename TEXT NOT NULL, s3_key TEXT,
    status TEXT NOT NULL, row_count INTEGER, columns TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE fivetran_credentials (
    user_id TEXT PRIMARY KEY, api_key_enc TEXT NOT NULL, api_secret_enc TEXT NOT NULL
);
"""


def event(*texts, role="model", partial=False, calls=(), responses=()):
    """The parts of an ADK Event that the backend reads."""
    return SimpleNamespace(
        content=SimpleNamespace(role=role, parts=[SimpleNamespace(text=t) for t in texts]),
        partial=partial,
        timestamp=1.0,
        get_function_calls=lambda: [SimpleNamespace(name=n) for n in calls],
        get_function_responses=lambda: [SimpleNamespace(name=n) for n in responses],
    )


class FakeAgent:
    """Replays `script` and, like ADK, stores the user message and non-partial events."""

    def __init__(self):
        self.events = []
        self.script = []

    async def get_session(self, **_):
        return SimpleNamespace(events=self.events)

    async def run_async(self, *, new_message, **_):
        self.events.append(event(new_message.parts[0].text, role="user"))
        for item in self.script:
            if isinstance(item, Exception):
                raise item
            if not item.partial:
                self.events.append(item)
            yield item


class SessionChatTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name, "test.db")

        self.sql = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(self.sql.close)
        self.sql.executescript(SCHEMA)
        self.sql.execute(
            "INSERT INTO app_sessions (id, user_id, created_at, last_active) "
            "VALUES ('s1', 'u1', ?, ?)", (LONG_AGO, LONG_AGO),
        )

        self.agent = FakeAgent()

        async def get_runner(app, user_id):
            return self.agent

        engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
        for patcher in (
            patch.object(db, "_engine", engine),
            patch.object(chat, "get_runner", get_runner),
            patch.object(uploads, "get_runner", get_runner),
            patch.dict(os.environ, {"S3_BUCKET": ""}),
            patch.dict(app.dependency_overrides, {get_current_user: lambda: "u1"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

        limiter.reset()  # tests share one client address
        app.state.session_service = self.agent
        app.state.session_locks = {}
        # Not a `with` block: that would run the lifespan, which connects to Postgres.
        self.client = TestClient(app)

    def frames(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        frames = []
        for block in response.text.replace("\r\n", "\n").split("\n\n"):
            fields = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line)
            if "data" in fields:
                frames.append((fields["event"], json.loads(fields["data"])))
        return frames

    def send(self, message):
        return self.frames(self.client.post("/api/sessions/s1/chat", json={"message": message}))

    def upload(self, name):
        files = {"file": (name, b"id,amount\n1,9.99\n", "text/csv")}
        return self.frames(self.client.post("/api/sessions/s1/files", files=files))

    def session(self):
        [session] = self.client.get("/api/sessions").json()
        return session

    def history(self):
        messages = self.client.get("/api/sessions/s1/history").json()
        return [(m["role"], m["text"]) for m in messages]

    def assert_active_now(self):
        self.assertGreater(self.session()["last_active"], "2001")

    def test_first_message_becomes_a_title_that_sticks(self):
        self.agent.script = [event("Sure.")]
        self.send("  Sync my Shopify orders\ninto BigQuery, including refunds and payouts  ")
        title = "Sync my Shopify orders into BigQuery, including refunds and payouts"[:48]
        self.assertEqual(self.session()["title"], title)
        self.assert_active_now()

        self.send("yes, go ahead")
        self.assertEqual(self.session()["title"], title)

    def test_untitled_older_chat_is_named_after_its_first_message(self):
        self.agent.events = [event("Sync Stripe", role="user"), event("Which account?")]
        self.send("the main one")
        self.assertEqual(self.session()["title"], "Sync Stripe")

    def test_reloaded_chat_matches_what_was_streamed(self):
        self.agent.script = [
            event("Let me ", partial=True),
            event("check.", partial=True),
            event("Let me check.", calls=["list_destinations"]),
            event(role="user", responses=["list_destinations"]),
            event("You have ", partial=True),
            event("BigQuery.", partial=True),
            event("You have ", "BigQuery."),
        ]
        frames = self.send("What do I have?")

        reply = "Let me check.\n\nYou have BigQuery."
        self.assertEqual("".join(d["text"] for e, d in frames if e == "token"), reply)
        self.assertEqual(frames[-1], ("done", {"text": reply}))
        self.assertEqual(
            [d for e, d in frames if e == "tool"],
            [{"name": "list_destinations", "status": s} for s in ("running", "done")],
        )
        self.assertEqual(self.history(), [("user", "What do I have?"), ("agent", reply)])

    def test_upload_is_titled_touched_and_hidden_behind_its_filename(self):
        self.agent.script = [event("One order.")]
        frames = self.upload("orders (1).csv")

        self.assertEqual([e for e, _ in frames], ["file", "done"])
        self.assertEqual(self.session()["title"], "Uploaded orders (1).csv")
        self.assert_active_now()
        self.assertEqual(
            self.history(),
            [("user", "Uploaded orders (1).csv"), ("agent", "One order.")],
        )

    def test_failed_turn_still_counts_and_does_not_leak_internals(self):
        self.agent.script = [RuntimeError("project-1234 quota exceeded")]
        with self.assertLogs(level="ERROR") as logs:
            [(name, data)] = self.send("hello")

        self.assertEqual(name, "error")
        self.assertNotIn("project-1234", data["message"])
        self.assertIn("project-1234", "\n".join(logs.output))
        self.assert_active_now()
        self.assertEqual(self.session()["title"], "hello")

    def test_history_backfills_untitled_session_without_bumping_last_active(self):
        self.agent.events = [event("Sync HubSpot contacts", role="user"), event("Got it.")]
        self.assertEqual(self.history(), [("user", "Sync HubSpot contacts"), ("agent", "Got it.")])
        session = self.session()
        self.assertEqual(session["title"], "Sync HubSpot contacts")
        self.assertTrue(session["last_active"].startswith("2000-01-01"))

    def test_upload_filename_cannot_traverse_directories(self):
        self.agent.script = [event("Loaded.")]
        frames = self.upload("../../evil\\orders.csv")
        file_frame = next(d for e, d in frames if e == "file")
        self.assertEqual(file_frame["filename"], "orders.csv")

    def test_bad_uploads_are_refused_with_a_reason(self):
        def post(name, raw):
            files = {"file": (name, raw)}
            return self.client.post("/api/sessions/s1/files", files=files)

        broken = post("orders.xlsx", b"not a spreadsheet")
        self.assertEqual(broken.status_code, 400)
        self.assertIn("Couldn't read orders.xlsx", broken.json()["detail"])

        with patch.object(uploads, "MAX_BYTES", 10):
            self.assertEqual(post("orders.csv", b"id\n" + b"1\n" * 10).status_code, 413)

    def test_undecryptable_fivetran_keys_mean_reconnect_not_a_crash(self):
        def connected():
            return self.client.get("/api/fivetran/status").json()["connected"]

        save = "INSERT OR REPLACE INTO fivetran_credentials VALUES ('u1', ?, ?)"
        self.assertFalse(connected())
        self.sql.execute(save, (encrypt("key"), encrypt("secret")))
        self.assertTrue(connected())

        changed_secret = Fernet(Fernet.generate_key()).encrypt(b"key").decode()
        self.sql.execute(save, (changed_secret, changed_secret))
        self.assertFalse(connected())

    def test_uploads_are_rate_limited(self):
        codes = [
            self.client.post("/api/sessions/s1/files", files={"file": ("a.txt", b"x")}).status_code
            for _ in range(11)
        ]
        self.assertEqual(codes, [400] * 10 + [429])

    def test_delete_session_removes_session_and_uploads(self):
        self.agent.script = [event("Loaded.")]
        self.upload("orders.csv")

        res = self.client.delete("/api/sessions/s1")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"deleted": True})
        self.assertEqual(self.client.get("/api/sessions").json(), [])
        self.assertEqual(self.client.get("/api/sessions/s1/history").status_code, 404)
