# Offline smoke tests: no API keys, database or Fivetran account needed.
import asyncio
import io
import re
import runpy
import subprocess
import sys
from pathlib import Path

import jwt
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.agent.agent import FIVETRAN_TOOLS, create_agent, read_fivetran_schema
from src.agent.prompts import SYSTEM_PROMPT
from src.api import app as app_module
from src.api.app import app, client_ip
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


@pytest.mark.parametrize("secret", ["", "dev-insecure-secret-change-me"])
def test_api_refuses_to_start_without_a_real_jwt_secret(secret):
    # Set to "" rather than removed, so a developer's .env can't fill it in.
    code = f"import os; os.environ['JWT_SECRET'] = {secret!r}; import src.api.auth"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True,
        cwd=Path(MAIN_PY).parent,
    )
    assert result.returncode != 0
    assert "JWT_SECRET is not set" in result.stderr


def test_adding_a_fernet_key_keeps_older_credentials_readable(monkeypatch):
    before = encrypt("fivetran-secret")
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("FERNET_KEY", key)
    assert decrypt(before) == "fivetran-secret"
    assert Fernet(key).decrypt(encrypt("new").encode()) == b"new"


def test_client_ip_trusts_the_fly_header_only_on_fly(monkeypatch):
    request = Request({
        "type": "http", "client": ("172.16.0.1", 1),
        "headers": [(b"fly-client-ip", b"203.0.113.9")],
    })
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    assert client_ip(request) == "172.16.0.1"
    monkeypatch.setenv("FLY_APP_NAME", "zero2synced")
    assert client_ip(request) == "203.0.113.9"


def test_startup_survives_a_database_that_is_down_at_first(monkeypatch):
    calls = []

    async def init_tables():
        calls.append(getattr(app.state, "session_service", None))
        if len(calls) == 1:
            raise ConnectionError("database is waking up")

    async def no_wait(_):
        pass

    monkeypatch.setattr(app_module, "init_tables", init_tables)
    monkeypatch.setattr(app_module.asyncio, "sleep", no_wait)
    monkeypatch.setattr(app.state, "session_service", None, raising=False)
    asyncio.run(app_module._warmup(app))
    assert calls == [None, None]  # never published before the tables exist
    assert app.state.session_service is not None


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


def test_old_and_new_excel_files_are_read():
    import openpyxl
    import xlwt

    new, old = openpyxl.Workbook(), xlwt.Workbook()
    sheet = old.add_sheet("s")
    for r, row in enumerate([["id", "amount"], [1, 9.99]]):
        new.active.append(row)
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    for name, book in (("a.xlsx", new), ("a.xls", old)):
        raw = io.BytesIO()
        book.save(raw)
        parsed = parse_file(name, raw.getvalue())
        assert (parsed.columns, parsed.row_count) == (["id", "amount"], 1)


def test_fivetran_tools_exist_on_the_real_mcp_server():
    async def served_tools():
        _, toolset = await create_agent("dummy-key", "dummy-secret")
        try:
            return {t.name: t for t in await toolset.get_tools()}
        finally:
            await toolset.close()

    served = asyncio.run(served_tools())
    assert set(served) == set(FIVETRAN_TOOLS)

    for tool in served.values():  # every path the server asks for can be read
        described = tool.raw_mcp_tool.inputSchema["properties"]["schema_file"]["description"]
        schema = read_fivetran_schema(re.search(r"'(.+?)'", described)[1])
        assert "error" not in schema, tool.name
        assert len(str(schema)) < 10_000, tool.name


def test_prompt_only_names_tools_the_agent_has():
    verbs = r"`((?:list|get|create|modify|reload|run|sync|read)_\w+)`"
    named = set(re.findall(verbs, SYSTEM_PROMPT))
    assert named and named <= {*FIVETRAN_TOOLS, "read_fivetran_schema"}
    assert not re.search(r"`(metadata|connection|destination|connect)_\w+`", SYSTEM_PROMPT)


@pytest.mark.parametrize("path", ["../../.env", "open-api-definitions/../server.py", "", "C:/x.json"])
def test_schema_tool_stays_in_its_folder(path):
    assert "error" in read_fivetran_schema(path)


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
