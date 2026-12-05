"""Browser login with a revocable, shared 24-hour session.
浏览器登录使用可撤销、跨副本共享的 24 小时会话。
"""

import os
import secrets
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db import SessionLocal
from app.models import AuthSession, User
from app.security import (
    SESSION_COOKIE,
    SESSION_SECONDS,
    authenticate,
    digest,
    hash_password,
    require_browser_request,
    validate_account_credentials,
)

router = APIRouter(prefix="/auth", tags=["authentication"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class RegisterIn(BaseModel):
    username: str
    password: SecretStr


def secure_cookie(request: Request) -> bool:
    return request.url.scheme == "https" or os.getenv("SESSION_COOKIE_SECURE", "false").lower() == "true"


def start_browser_session(session: Session, user: User, request: Request, response: Response):
    """Use the caller's transaction so registration commits the account and session together.
    使用调用方的事务，使注册时的账号和会话记录一起提交。
    """
    token = secrets.token_urlsafe(32)
    previous = request.cookies.get(SESSION_COOKIE, "")
    now = session.scalar(select(func.clock_timestamp()))
    # Rotate the current browser's token and discard expired records without touching other devices.
    # 轮换当前浏览器令牌并清理过期记录，不影响其他设备。
    session.execute(delete(AuthSession).where(AuthSession.expires_at <= now))
    if previous:
        session.execute(delete(AuthSession).where(AuthSession.token_hash == digest(previous)))
    session.add(
        AuthSession(
            token_hash=digest(token),
            user_id=user.id,
            password_fingerprint=digest(user.password_hash),
            expires_at=now + timedelta(seconds=SESSION_SECONDS),
        )
    )
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_SECONDS,
        expires=now + timedelta(seconds=SESSION_SECONDS),
        httponly=True,
        secure=secure_cookie(request),
        samesite="lax",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"id": user.id, "username": user.username, "display_name": user.display_name}


@router.post("/login")
def login(payload: LoginIn, request: Request, response: Response):
    require_browser_request(request)
    user = authenticate(payload.username, payload.password)
    with SessionLocal.begin() as session:
        return start_browser_session(session, user, request, response)


@router.post("/register", status_code=201, description="Create a demo account and start a browser session.")
def register(payload: RegisterIn, request: Request, response: Response):
    require_browser_request(request)
    password = payload.password.get_secret_value()
    if not 8 <= len(password) <= 1024:
        raise HTTPException(422, "Use a password with 8–1024 ASCII characters")
    try:
        username = validate_account_credentials(payload.username, password)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    # Reserve configured privileged names even before their accounts exist.
    # 即使特权账号尚未创建，也保留已配置的名称。
    reserved = {os.getenv("BOOTSTRAP_USERNAME", "developer"), os.getenv("ORDER_ADMIN_USERNAME", "")}
    if username in {name.strip().lower() for name in reserved}:
        raise HTTPException(409, "Username is unavailable")

    password_hash = hash_password(password)
    with SessionLocal.begin() as session:
        # Let the unique constraint resolve simultaneous requests for the same normalized name.
        # 由数据库唯一约束裁决同一规范化用户名的并发注册请求。
        user = session.scalar(
            insert(User)
            .values(username=username, display_name=username, password_hash=password_hash)
            .on_conflict_do_nothing(index_elements=[User.username])
            .returning(User)
        )
        if user is None:
            raise HTTPException(409, "Username is unavailable")
        return start_browser_session(session, user, request, response)


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response):
    require_browser_request(request)
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        with SessionLocal.begin() as session:
            session.execute(delete(AuthSession).where(AuthSession.token_hash == digest(token)))
    response.delete_cookie(
        SESSION_COOKIE, httponly=True, secure=secure_cookie(request), samesite="lax", path="/"
    )
    response.headers["Cache-Control"] = "no-store"
