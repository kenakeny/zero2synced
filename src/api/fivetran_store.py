# Per-user Fivetran credentials, encrypted at rest.
#
# Unlike passwords (one-way hashed), these must be reversible because the agent
# needs the real key/secret to talk to Fivetran. We encrypt with FERNET_KEY, or a
# key derived from JWT_SECRET when that isn't set.
import base64
import hashlib
import logging
import os

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from sqlalchemy import text

from .auth import JWT_SECRET
from .db import get_engine

logger = logging.getLogger(__name__)


def _fernet() -> MultiFernet:
    # Encrypts with the first key and decrypts with either, so adding FERNET_KEY
    # later doesn't lock out keys that were saved before it.
    derived = base64.urlsafe_b64encode(hashlib.sha256(JWT_SECRET.encode()).digest())
    return MultiFernet([Fernet(k) for k in (os.getenv("FERNET_KEY"), derived) if k])


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    return _fernet().decrypt(value.encode()).decode()


async def save_credentials(user_id: str, api_key: str, api_secret: str) -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO fivetran_credentials (user_id, api_key_enc, api_secret_enc) "
                "VALUES (:uid, :k, :s) "
                "ON CONFLICT (user_id) DO UPDATE SET "
                "api_key_enc = EXCLUDED.api_key_enc, "
                "api_secret_enc = EXCLUDED.api_secret_enc, "
                "updated_at = now()"
            ),
            {"uid": user_id, "k": encrypt(api_key), "s": encrypt(api_secret)},
        )


async def get_credentials(user_id: str) -> tuple[str, str] | None:
    """None if the user hasn't connected, or has to reconnect because we can no
    longer decrypt their keys (the encryption secret was changed)."""
    engine = get_engine()
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT api_key_enc, api_secret_enc "
                    "FROM fivetran_credentials WHERE user_id = :uid"
                ),
                {"uid": user_id},
            )
        ).first()
    if row is None:
        return None
    try:
        return decrypt(row.api_key_enc), decrypt(row.api_secret_enc)
    except InvalidToken:
        logger.warning("Can't decrypt Fivetran keys for user %s; they must reconnect", user_id)
        return None


async def has_credentials(user_id: str) -> bool:
    return await get_credentials(user_id) is not None


async def delete_credentials(user_id: str) -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.execute(
            text("DELETE FROM fivetran_credentials WHERE user_id = :uid"),
            {"uid": user_id},
        )
