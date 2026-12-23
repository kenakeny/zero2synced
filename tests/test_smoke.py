# Offline smoke tests: no API keys, database or Fivetran account needed.
import asyncio
import runpy
from pathlib import Path

import jwt
import pytest
from fastapi.testclient import TestClient

from src.agent.agent import create_agent
from src.api.app import app
from src.api.auth import get_current_user, hash_password, make_token, verify_password
from src.api.db import get_db_url
from src.api.fivetran_store import decrypt, encrypt
from src.api.ingestion import build_agent_notification, parse_file, upload_to_s3

MAIN_PY = str(Path(__file__).resolve().parents[1] / "main.py")

# A new route has to be added to one of these, so it can't ship without someone
# deciding whether it needs a login.
PUBLIC = {"GET /api/health", "POST /api/auth/signup", "POST /api/auth/login"}
PROTECTED = {
    "GET /api/auth/me",
    "GET /api/fivetran/status",
    "POST /api/fivetran/connect",
    "DELETE /api/fivetran/disconnect",
    "GET /api/sessions",
    "POST /api/sessions",
    "DELETE /api/sessions/{session_id}",
    "GET /api/sessions/{session_id}/history",
    "GET /api/sessions/{session_id}/files",
    "POST /api/sessions/{session_id}/files",
    "POST /api/sessions/{session_id}/chat",
}

# Deliberately not a `with` block: that would run the lifespan, which connects to Postgres.
client = TestClient(app)


def test_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_every_route_is_listed():
    routes = {
        f"{method.upper()} {path}"
        for path, methods in app.openapi()["paths"].items()
        for method in methods
    }
    assert routes == PUBLIC | PROTECTED


@pytest.mark.parametrize("route", sorted(PROTECTED))
def test_protected_routes_need_a_login(route):
    method, path = route.split()
    assert client.request(method, path.format(session_id="any")).status_code == 401


def test_signup_rejects_short_password():
    body = {"email": "someone@example.com", "password": "short"}
    assert client.post("/api/auth/signup", json=body).status_code == 400


def test_only_our_tokens_are_accepted():
    assert asyncio.run(get_current_user(f"Bearer {make_token('user-1')}")) == "user-1"

    forged = jwt.encode({"sub": "user-1"}, "x" * 32, algorithm="HS256")
    response = client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"})
    assert response.status_code == 401


def test_password_hash_and_key_encryption_round_trip():
    hashed = hash_password("a-good-password")
    assert verify_password("a-good-password", hashed)
    assert not verify_password("a-bad-password", hashed)

    encrypted = encrypt("fivetran-secret")
    assert "fivetran-secret" not in encrypted
    assert decrypt(encrypted) == "fivetran-secret"


def test_db_url_is_adapted_for_asyncpg(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://u:p@host/db?sslmode=require&application_name=z2s"
    )
    assert get_db_url() == "postgresql+asyncpg://u:p@host/db?application_name=z2s"

    monkeypatch.delenv("DATABASE_URL")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        get_db_url()


def test_csv_upload_becomes_an_agent_note():
    parsed = parse_file("orders.csv", b"id,amount\n1,9.99\n2,20.00\n")
    assert parsed.columns == ["id", "amount"]
    assert parsed.row_count == 2

    assert upload_to_s3(parsed.csv_bytes, "orders.csv") is None  # no bucket configured
    assert "only be used as context" in build_agent_notification("orders.csv", parsed, None)
    assert "s3://b/k" in build_agent_notification("orders.csv", parsed, "s3://b/k")


@pytest.mark.parametrize("name, raw", [("notes.txt", b"hello"), ("empty.csv", b"id,amount\n")])
def test_unusable_uploads_are_rejected(name, raw):
    with pytest.raises(ValueError):
        parse_file(name, raw)


def test_agent_builds_offline(monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test")
    agent, toolset = asyncio.run(create_agent("dummy-key", "dummy-secret"))
    assert agent.model == "gemini-test"
    assert toolset in agent.tools


def test_cli_needs_fivetran_keys(monkeypatch):
    with pytest.raises(ValueError, match="Missing Fivetran credentials"):
        runpy.run_path(MAIN_PY)

    monkeypatch.setenv("FIVETRAN_API_KEY", "dummy")
    monkeypatch.setenv("FIVETRAN_API_SECRET", "dummy")
    assert callable(runpy.run_path(MAIN_PY)["main"])
