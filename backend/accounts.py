"""Accounts, one-time invitations, and browser sessions for hosted games."""

import hashlib
import hmac
import os
import re
import secrets
import time
import uuid

from sqlalchemy import Boolean, Column, Float, ForeignKey, Index, MetaData, String, Table
from sqlalchemy import delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from anyio import CapacityLimiter, to_thread

import db
import run_store


metadata = MetaData()
users = Table(
    "accounts", metadata,
    Column("id", String(64), primary_key=True),
    Column("username", String(32), unique=True, nullable=False),
    Column("password_hash", String(128), nullable=False),
    Column("is_admin", Boolean, nullable=False),
)
invites = Table(
    "account_invites", metadata,
    Column("digest", String(64), primary_key=True),
    Column("expires_at", Float, nullable=False),
    Column("is_admin", Boolean, nullable=False),
)
sessions = Table(
    "account_sessions", metadata,
    Column("digest", String(64), primary_key=True),
    Column("account_id", String(64), ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False),
    Column("expires_at", Float, nullable=False),
)
Index("idx_account_sessions_account", sessions.c.account_id)
Index("idx_account_sessions_expiry", sessions.c.expires_at)

SESSION_SECONDS = 30 * 86400
COOKIE = "__Host-story_session"
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,31}")
_DUMMY_HASH = "0" * 32 + ":" + "0" * 64
_HASH_LIMIT = CapacityLimiter(2)


class AccountError(ValueError):
    pass


def origin() -> str:
    return os.getenv("STORY_PUBLIC_ORIGIN", "").strip()


def validate_origin() -> None:
    if origin() and not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::[0-9]+)?", origin()):
        raise RuntimeError("STORY_PUBLIC_ORIGIN must be the HTTPS origin without a trailing slash")


async def init() -> None:
    async with run_store.engine().begin() as connection:
        await connection.run_sync(metadata.create_all)


def normalize_name(username: str) -> str:
    normalized = username.strip().lower()
    if not USERNAME.fullmatch(normalized):
        raise AccountError("用户名须为 3–32 位字母、数字或 . _ -，并以字母或数字开头")
    return normalized


def validate_password(password: str) -> None:
    if not 10 <= len(password) <= 128:
        raise AccountError("密码须为 10–128 个字符")


def _password_hash(password: str, salt: bytes) -> str:
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**16, r=8, p=2, maxmem=96 * 1024**2, dklen=32)
    return f"{salt.hex()}:{key.hex()}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def _open_session(connection, account_id: str) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    await connection.execute(delete(sessions).where(sessions.c.expires_at <= now))
    await connection.execute(insert(sessions).values(
        digest=_digest(token), account_id=account_id, expires_at=now + SESSION_SECONDS,
    ))
    return token


async def issue_invite(*, is_admin: bool = False, hours: int = 48) -> str:
    if not 1 <= hours <= 720:
        raise AccountError("邀请码有效期须为 1–720 小时")
    token = secrets.token_urlsafe(24)
    now = time.time()
    async with run_store.engine().begin() as connection:
        await connection.execute(delete(invites).where(invites.c.expires_at <= now))
        await connection.execute(insert(invites).values(
            digest=_digest(token), expires_at=now + hours * 3600, is_admin=is_admin,
        ))
    return token


async def register(username: str, password: str, invite: str) -> tuple[dict, str]:
    username = normalize_name(username)
    validate_password(password)
    valid_invite = invites.c.digest == _digest(invite.strip())
    async with run_store.engine().connect() as connection:
        valid = await connection.scalar(select(invites.c.digest).where(
            valid_invite, invites.c.expires_at > time.time(),
        ))
    if not valid:
        raise AccountError("邀请码无效、已使用或已过期")
    password_hash = await to_thread.run_sync(_password_hash, password, secrets.token_bytes(16), limiter=_HASH_LIMIT)
    account_id = uuid.uuid4().hex
    try:
        async with run_store.engine().begin() as connection:
            invite_row = (await connection.execute(delete(invites).where(
                valid_invite, invites.c.expires_at > time.time(),
            ).returning(invites.c.is_admin))).first()
            if invite_row is None:
                raise AccountError("邀请码无效、已使用或已过期")
            account = {"id": account_id, "username": username, "is_admin": invite_row.is_admin}
            await connection.execute(insert(users).values(**account, password_hash=password_hash))
            token = await _open_session(connection, account_id)
    except IntegrityError as exc:
        raise AccountError("用户名已存在") from exc
    return account, token


async def login(username: str, password: str) -> tuple[dict, str]:
    async with run_store.engine().connect() as connection:
        row = (await connection.execute(select(users).where(
            users.c.username == username.strip().lower(),
        ))).mappings().first()
    expected = row["password_hash"] if row else _DUMMY_HASH
    salt = bytes.fromhex(expected.split(":", 1)[0])
    candidate = await to_thread.run_sync(_password_hash, password, salt, limiter=_HASH_LIMIT)
    if not hmac.compare_digest(candidate, expected) or row is None:
        raise AccountError("用户名或密码错误")
    async with run_store.engine().begin() as connection:
        current = (await connection.execute(select(users).where(
            users.c.id == row["id"], users.c.password_hash == expected,
        ).with_for_update())).mappings().first()
        if current is None:
            raise AccountError("用户名或密码错误")
        token = await _open_session(connection, current["id"])
    return {key: current[key] for key in ("id", "username", "is_admin")}, token


async def authenticated(token: str | None) -> dict | None:
    if not token or len(token) != 43:
        return None
    async with run_store.engine().connect() as connection:
        row = (await connection.execute(select(users.c.id, users.c.username, users.c.is_admin)
            .join(sessions, sessions.c.account_id == users.c.id)
            .where(sessions.c.digest == _digest(token), sessions.c.expires_at > time.time())
        )).mappings().first()
    return dict(row) if row else None


async def logout(token: str | None) -> None:
    if token and len(token) == 43:
        async with run_store.engine().begin() as connection:
            await connection.execute(delete(sessions).where(sessions.c.digest == _digest(token)))


async def reset_password(username: str, password: str) -> None:
    username = normalize_name(username)
    validate_password(password)
    password_hash = await to_thread.run_sync(_password_hash, password, secrets.token_bytes(16), limiter=_HASH_LIMIT)
    async with run_store.engine().begin() as connection:
        account_id = await connection.scalar(update(users).where(users.c.username == username)
            .values(password_hash=password_hash).returning(users.c.id))
        if not account_id:
            raise AccountError("账号不存在")
        await connection.execute(delete(sessions).where(sessions.c.account_id == account_id))


async def claim_save(sid: str, username: str, legacy_user: str) -> None:
    async with run_store.engine().begin() as connection:
        account_id = await connection.scalar(select(users.c.id).where(
            users.c.username == normalize_name(username),
        ))
        if not account_id:
            raise AccountError("账号不存在")
        transferred = await connection.scalar(update(db.saves).where(
            db.saves.c.id == sid,
            db.saves.c.user_id == legacy_user,
            db.saves.c.active_run_id.is_(None),
        ).values(user_id=account_id).returning(db.saves.c.id))
        if not transferred:
            raise AccountError("找不到指定归属的存档，或存档仍有活动回合")
