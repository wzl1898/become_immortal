"""HTTP authentication for the hosted frontend and local CLI compatibility."""

import re
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

import accounts


router = APIRouter(prefix="/api/auth")
_USER_ID = re.compile(r"[A-Za-z0-9._%~-]{1,64}")
_attempt_window = -1
_attempts: dict[str, int] = {}


class Credentials(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)


class Registration(Credentials):
    invite: str = Field(min_length=1, max_length=128)


def require_origin(request: Request) -> None:
    if request.headers.get("origin") != accounts.origin():
        raise HTTPException(403, "请求来源无效")


def _allow_auth_attempt(request: Request) -> None:
    global _attempt_window
    window = int(time.monotonic() // 60)
    if window != _attempt_window:
        _attempt_window = window
        _attempts.clear()
    ip = request.client.host if request.client else "unknown"
    if _attempts.get(ip, 0) >= 12 or sum(_attempts.values()) >= 60:
        raise HTTPException(429, "尝试次数过多，请稍后重试", headers={"Retry-After": "60"})
    _attempts[ip] = _attempts.get(ip, 0) + 1


async def player_id(
    request: Request,
    legacy_id: str | None = Header(default=None, alias="X-User-ID"),
) -> str:
    if not accounts.origin():
        if legacy_id is None:
            raise HTTPException(422, "缺少 X-User-ID")
        legacy_id = legacy_id.strip()
        if not _USER_ID.fullmatch(legacy_id):
            raise HTTPException(400, "用户标识格式无效")
        return legacy_id
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        require_origin(request)
    account = await accounts.authenticated(request.cookies.get(accounts.COOKIE))
    if account is None:
        raise HTTPException(401, "请先登录")
    request.state.account = account
    return account["id"]


def can_debug(request: Request) -> bool:
    account = getattr(request.state, "account", None)
    return not accounts.origin() or bool(account and account["is_admin"])


async def require_admin(request: Request, _player: str = Depends(player_id)) -> None:
    if not can_debug(request):
        raise HTTPException(403, "此功能仅向管理员开放")


async def legacy_route() -> None:
    if accounts.origin():
        raise HTTPException(405, "请使用 POST 发起操作", headers={"Allow": "POST"})


def _account_response(response: Response, account: dict, token: str | None = None) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if token:
        response.set_cookie(
            accounts.COOKIE, token, max_age=accounts.SESSION_SECONDS,
            httponly=True, secure=True, samesite="lax", path="/",
        )
    return {"mode": "hosted", "user": account}


@router.get("/session")
async def session(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    if not accounts.origin():
        return {"mode": "local", "user": None}
    account = await accounts.authenticated(request.cookies.get(accounts.COOKIE))
    return {"mode": "hosted", "user": account}


@router.post("/register")
async def register(body: Registration, request: Request, response: Response):
    if not accounts.origin():
        raise HTTPException(404)
    require_origin(request)
    _allow_auth_attempt(request)
    try:
        account, token = await accounts.register(body.username, body.password, body.invite)
    except accounts.AccountError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _account_response(response, account, token)


@router.post("/login")
async def login(body: Credentials, request: Request, response: Response):
    if not accounts.origin():
        raise HTTPException(404)
    require_origin(request)
    _allow_auth_attempt(request)
    try:
        account, token = await accounts.login(body.username, body.password)
    except accounts.AccountError as exc:
        raise HTTPException(401, str(exc)) from exc
    return _account_response(response, account, token)


@router.post("/logout")
async def logout(request: Request, response: Response):
    if not accounts.origin():
        raise HTTPException(404)
    require_origin(request)
    await accounts.logout(request.cookies.get(accounts.COOKIE))
    response.delete_cookie(accounts.COOKIE, httponly=True, secure=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"
    return {"ok": True}
