"""Self-service registration and single-use recovery without an email provider.
无需邮件服务的自助注册与一次性恢复码。
"""

import base64
import os
import re
import secrets
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError

from app.auth import secure_cookie
from app.db import SessionLocal
from app.models import AuthRateLimit, AuthSession, User
from app.security import (
    SESSION_COOKIE,
    can_manage_credentials,
    current_user,
    digest,
    hash_password,
    require_browser_request,
    verify_password,
)

router = APIRouter(prefix="/auth", tags=["authentication"])


class UsernameIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value):
        value = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", value):
            raise ValueError("Use letters, numbers, dots, hyphens or underscores for the username")
        return value


class NewPasswordIn(BaseModel):
    password: str = Field(min_length=12, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password(cls, value):
        if not value.strip() or "\x00" in value:
            raise ValueError("Enter a password containing visible characters and no NUL")
        if not re.search(r"[A-Za-z]", value) or not re.search(r"[0-9]", value):
            raise ValueError("Include at least one letter (A-Z or a-z) and one number (0-9)")
        return value


class RegisterIn(UsernameIn, NewPasswordIn):
    email: str = Field(min_length=3, max_length=254)

    @field_validator("email")
    @classmethod
    def normalize_email(cls, value):
        # Check ordinary email syntax without claiming to verify mailbox ownership.
        # 校验常用邮箱格式，但不声称已经验证邮箱归属。
        value = value.strip().lower()
        local, separator, domain = value.rpartition("@")
        labels = domain.split(".")
        if (
            not separator
            or len(local) > 64
            or not re.fullmatch(r"[a-z0-9!#$%&'*+/=?^_`{|}~.-]+", local)
            or local.startswith(".")
            or local.endswith(".")
            or ".." in local
            or len(labels) < 2
            or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)
        ):
            raise ValueError("Enter a valid email address")
        return value


class RecoverIn(UsernameIn, NewPasswordIn):
    recovery_code: str = Field(min_length=1, max_length=128)


class CurrentPasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=1024)


class ChangePasswordIn(CurrentPasswordIn, NewPasswordIn):
    pass


def new_recovery_code():
    # 160 random bits remain impractical to guess even if the database digest is exposed.
    # 160 位随机熵确保即使摘要泄露，也难以猜出恢复码。
    raw = base64.b32encode(secrets.token_bytes(20)).decode()
    return "-".join(raw[index : index + 8] for index in range(0, len(raw), 8))


def recovery_digest(code):
    return digest(re.sub(r"[\s-]", "", code).upper())


def throttle(scope, identity, limit, seconds=900):
    """Commit attempts independently of rejected requests, using one atomic upsert.
    使用原子 upsert 独立提交尝试次数，避免请求失败时回滚限流记录。
    """
    with SessionLocal.begin() as session:
        now = session.scalar(select(func.clock_timestamp()))
        session.execute(delete(AuthRateLimit).where(AuthRateLimit.expires_at <= now))
        row = insert(AuthRateLimit).values(
            bucket=digest(scope + ":" + identity), attempts=1, expires_at=now + timedelta(seconds=seconds)
        )
        attempts = session.scalar(
            row.on_conflict_do_update(
                index_elements=[AuthRateLimit.bucket],
                set_={
                    "attempts": case(
                        (AuthRateLimit.attempts < limit + 1, AuthRateLimit.attempts + 1),
                        else_=AuthRateLimit.attempts,
                    )
                },
            ).returning(AuthRateLimit.attempts)
        )
    if attempts > limit:
        raise HTTPException(429, "Too many attempts. Try again later.", headers={"Retry-After": str(seconds)})


def public_attempt(request, scope, limit, seconds=900):
    require_browser_request(request)
    # Use the server's client address, never a caller-supplied forwarding header.
    # 使用服务器识别的客户端地址，不直接信任请求中的转发头。
    throttle(scope, request.client.host if request.client else "unknown", limit, seconds)


def result(response, user, code):
    response.headers["Cache-Control"] = "no-store"
    return {"username": user.username, "recovery_code": code}


def replace_password(session, user, password, code):
    user.password_hash = hash_password(password)
    user.recovery_code_hash = recovery_digest(code)
    user.updated_at = func.clock_timestamp()
    session.execute(delete(AuthSession).where(AuthSession.user_id == user.id))


def clear_cookie(request, response):
    response.delete_cookie(
        SESSION_COOKIE, httponly=True, secure=secure_cookie(request), samesite="lax", path="/"
    )


def require_personal_account(user):
    if not can_manage_credentials(user):
        raise HTTPException(403, "This shared account's credentials are managed by an operator")


@router.post("/register", status_code=201)
def register(payload: RegisterIn, request: Request, response: Response):
    public_attempt(request, "register", 10, 3600)
    # Preserve the reserved names from Demo Tools, including accounts not yet initialized.
    # 保留 Demo Tools 的受保护名称规则，包括尚未初始化的账号。
    reserved = {os.getenv("BOOTSTRAP_USERNAME", "developer"), os.getenv("ORDER_ADMIN_USERNAME", "")}
    if payload.username in {name.strip().lower() for name in reserved}:
        raise HTTPException(409, "Username is unavailable")
    code = new_recovery_code()
    user = User(
        username=payload.username,
        display_name=payload.username,
        email=payload.email,
        password_hash=hash_password(payload.password),
        recovery_code_hash=recovery_digest(code),
    )
    try:
        with SessionLocal.begin() as session:
            session.add(user)
            session.flush()
            previous = request.cookies.get(SESSION_COOKIE)
            if previous:
                session.execute(delete(AuthSession).where(AuthSession.token_hash == digest(previous)))
    except IntegrityError:
        raise HTTPException(409, "That username or email is already in use") from None
    clear_cookie(request, response)
    return result(response, user, code)


@router.post("/recover")
def recover(payload: RecoverIn, request: Request, response: Response):
    public_attempt(request, "recover-ip", 30)
    throttle("recover-account", payload.username, 10)
    candidate = recovery_digest(payload.recovery_code)
    with SessionLocal.begin() as session:
        # Lock consumption and replacement together so concurrent resets have exactly one winner.
        # 将恢复码消耗和替换放在同一个行锁事务中，保证并发重置只有一次成功。
        user = session.scalar(select(User).where(User.username == payload.username).with_for_update())
        expected = user.recovery_code_hash if user and user.recovery_code_hash else digest("no-recovery-code")
        valid = secrets.compare_digest(candidate, expected)
        if (
            not user
            or not user.is_active
            or not user.recovery_code_hash
            or not valid
            or not can_manage_credentials(user)
        ):
            raise HTTPException(400, "Username or recovery code is incorrect")
        code = new_recovery_code()
        replace_password(session, user, payload.password, code)
    # Recovery never creates a login session; use the normal sign-in flow afterwards.
    # 恢复操作不会创建登录会话，完成后使用正常登录流程。
    clear_cookie(request, response)
    return result(response, user, code)


@router.post("/change-password")
def change_password(
    payload: ChangePasswordIn, request: Request, response: Response, account: User = Depends(current_user)
):
    require_browser_request(request)
    require_personal_account(account)
    throttle("account-security", str(account.id), 10)
    with SessionLocal.begin() as session:
        user = session.scalar(select(User).where(User.id == account.id).with_for_update())
        if (
            not user
            or not user.is_active
            or not verify_password(payload.current_password, user.password_hash)
        ):
            raise HTTPException(400, "Current password is incorrect")
        code = new_recovery_code()
        replace_password(session, user, payload.password, code)
    clear_cookie(request, response)
    return result(response, user, code)


@router.post("/recovery-code")
def replace_recovery_code(
    payload: CurrentPasswordIn, request: Request, response: Response, account: User = Depends(current_user)
):
    require_browser_request(request)
    require_personal_account(account)
    throttle("account-security", str(account.id), 10)
    with SessionLocal.begin() as session:
        user = session.scalar(select(User).where(User.id == account.id).with_for_update())
        if (
            not user
            or not user.is_active
            or not verify_password(payload.current_password, user.password_hash)
        ):
            raise HTTPException(400, "Current password is incorrect")
        code = new_recovery_code()
        user.recovery_code_hash = recovery_digest(code)
        user.updated_at = func.clock_timestamp()
    return result(response, user, code)
