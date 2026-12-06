"""Exercise account recovery, existing sessions, ownership and concurrent consumption.
验证账号恢复、已有会话、数据归属以及并发消耗恢复码。
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text

from app.account_recovery import recovery_digest
from app.db import SessionLocal
from app.main import app
from app.manage import save_user
from app.models import AuthRateLimit, User
from app.security import SESSION_COOKIE, digest, verify_password

HEADERS = {"X-AgentHub-Request": "1"}
PASSWORD = "a long original password1"
NEW_PASSWORD = "a long replacement password2"


def register(client, **values):
    client.auth = None
    return client.post(
        "/auth/register",
        headers=HEADERS,
        json={
            "username": "new-user",
            "email": "new-user@example.com",
            "password": PASSWORD,
            **values,
        },
    )


def login(client, username="new-user", password=PASSWORD):
    client.auth = None
    return client.post("/auth/login", headers=HEADERS, json={"username": username, "password": password})


def recover(client, code, **values):
    return client.post(
        "/auth/recover",
        headers=HEADERS,
        json={
            "username": "new-user",
            "recovery_code": code,
            "password": NEW_PASSWORD,
            **values,
        },
    )


def test_registration_login_and_isolated_workspace(client):
    private_chat = client.post("/conversations", json={"title": "Alice's saved chat"}).json()["id"]
    response = register(client, username="New-User", email="NEW-USER@Example.com")
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    assert client.get("/me").status_code == 401
    code = response.json()["recovery_code"]
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username == "new-user"))
        assert user.email == "new-user@example.com"
        assert user.recovery_code_hash == recovery_digest(code) and user.recovery_code_hash != code
        assert verify_password(PASSWORD, user.password_hash)
    assert login(client).status_code == 200
    identity = client.get("/me").json()
    assert set(identity) == {"id", "username", "display_name", "can_manage_credentials"}
    assert identity["can_manage_credentials"] is True
    assert client.get("/conversations").json() == []
    assert client.get(f"/conversations/{private_chat}/messages").status_code == 404
    assert client.post("/conversations", json={}, headers=HEADERS).status_code == 201


@pytest.mark.parametrize(
    "values",
    [
        {"email": "not-an-email"},
        {"email": "a\n@example.com"},
        {"email": "a@-invalid.com"},
        {"username": "has spaces"},
        {"password": "too short"},
        {"password": " " * 12},
    ],
)
def test_registration_rejects_invalid_fields_without_saving_accounts(client, values):
    assert register(client, **values).status_code == 422
    with SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(User)) == 2


def test_registration_duplicates_and_browser_header(client):
    client.auth = None
    payload = {"username": "new-user", "email": "new-user@example.com", "password": PASSWORD}
    assert client.post("/auth/register", json=payload).status_code == 403
    assert register(client).status_code == 201
    assert register(client, email="different@example.com").status_code == 409
    assert register(client, username="different", email="NEW-USER@example.com").status_code == 409
    assert login(client).status_code == 200


@pytest.mark.parametrize("password", ["abcdefghijkl", "ABCDEFGHIJKL", "123456789012", "!!!!!!!!!!!1"])
def test_new_passwords_require_both_a_letter_and_a_number(client, password):
    assert register(client, password=password).status_code == 422
    code = register(client).json()["recovery_code"]
    assert login(client).status_code == 200
    token = client.cookies[SESSION_COOKIE]
    assert recover(client, code, password=password).status_code == 422
    change = client.post(
        "/auth/change-password",
        headers=HEADERS,
        json={"current_password": PASSWORD, "password": password},
    )
    assert change.status_code == 422
    assert client.cookies[SESSION_COOKIE] == token and client.get("/me").status_code == 200
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username == "new-user"))
        assert verify_password(PASSWORD, user.password_hash)
        assert user.recovery_code_hash == recovery_digest(code)


@pytest.mark.parametrize("password", ["abcdefghijk1", "ABCDEFGHIJK1", "A12345678901"])
def test_either_letter_case_satisfies_new_password_policy(client, password):
    assert register(client, password=password).status_code == 201
    assert login(client, password=password).status_code == 200


def test_existing_password_without_numbers_still_signs_in_and_can_set_up_recovery(client):
    assert login(client, "alice", "alice-test-password").status_code == 200
    response = client.post(
        "/auth/recovery-code", headers=HEADERS, json={"current_password": "alice-test-password"}
    )
    assert response.status_code == 200
    assert client.get("/me").status_code == 200
    assert client.get("/me", auth=("alice", "alice-test-password")).status_code == 200


@pytest.mark.parametrize("configured", [None, "  Grader-Shared  "])
def test_shared_login_cannot_change_or_recover_credentials_and_keeps_other_sessions(
    client, monkeypatch, configured
):
    if configured is None:
        monkeypatch.delenv("BOOTSTRAP_USERNAME", raising=False)
    else:
        monkeypatch.setenv("BOOTSTRAP_USERNAME", configured)
    username = configured.strip().lower() if configured else "developer"
    save_user(username, PASSWORD)
    legacy_code = "legacy-shared-recovery-code"
    with SessionLocal.begin() as session:
        user = session.scalar(select(User).where(User.username == username))
        user.recovery_code_hash = recovery_digest(legacy_code)
        old_hash = user.password_hash
    response = login(client, username, PASSWORD)
    assert response.status_code == 200 and response.json()["can_manage_credentials"] is False
    with TestClient(app) as other:
        assert login(other, username, PASSWORD).status_code == 200
        for auth in (None, (username, PASSWORD)):
            for path, payload in (
                ("change-password", {"current_password": PASSWORD, "password": NEW_PASSWORD}),
                ("recovery-code", {"current_password": PASSWORD}),
            ):
                denied = client.post("/auth/" + path, headers=HEADERS, json=payload, auth=auth)
                assert denied.status_code == 403 and "recovery_code" not in denied.json()
        assert recover(client, legacy_code, username=username).status_code == 400
        assert client.get("/me").json()["can_manage_credentials"] is False
        assert other.get("/me").status_code == 200
        assert client.get("/me", auth=(username, PASSWORD)).status_code == 200
        assert client.post("/conversations", headers=HEADERS, json={}).status_code == 201
        with SessionLocal() as session:
            user = session.scalar(select(User).where(User.username == username))
            assert user.password_hash == old_hash
            assert user.recovery_code_hash == recovery_digest(legacy_code)
        assert client.post("/auth/logout", headers=HEADERS).status_code == 204
        assert other.get("/me").status_code == 200
    # Operators retain the existing recovery path for the shared login.
    # 运维人员仍可使用现有管理命令恢复共享账号。
    save_user(username, NEW_PASSWORD, reset=True)
    assert login(client, username, NEW_PASSWORD).status_code == 200
    with SessionLocal() as session:
        assert session.scalar(select(User).where(User.username == username)).recovery_code_hash is None


def test_unicode_passwords_work_in_browser_and_basic_after_registration_change_and_recovery(client):
    original = "original-password1-é密码🔐"
    changed = "changed-password2-é密码🔐"
    recovered = "recovered-password3-é密码🔐"
    assert register(client, password=original).status_code == 201
    assert login(client, password=original).status_code == 200
    assert client.get("/me", auth=("new-user", original)).status_code == 200
    response = client.post(
        "/auth/change-password",
        headers=HEADERS,
        json={"current_password": original, "password": changed},
    )
    assert response.status_code == 200
    assert client.get("/me", auth=("new-user", original)).status_code == 401
    assert client.get("/me", auth=("new-user", changed)).status_code == 200
    assert login(client, password=changed).status_code == 200
    assert recover(client, response.json()["recovery_code"], password=recovered).status_code == 200
    assert client.get("/me", auth=("new-user", changed)).status_code == 401
    assert client.get("/me", auth=("new-user", recovered)).status_code == 200
    assert login(client, password=recovered).status_code == 200


@pytest.mark.parametrize(
    "path,payload,field",
    [
        (
            "register",
            {"username": "valid", "email": "valid@example.com", "password": "short-secret"},
            "password",
        ),
        (
            "register",
            {"username": "valid", "email": "valid@example.com", "password": "letters-only-secret"},
            "password",
        ),
        ("login", {"username": "alice", "password": ["secret-password"]}, "password"),
        (
            "change-password",
            {"current_password": ["secret-current"], "password": NEW_PASSWORD},
            "current_password",
        ),
        ("recovery-code", {"current_password": "secret-current" * 100}, "current_password"),
        (
            "recover",
            {"username": "alice", "password": NEW_PASSWORD, "recovery_code": ["secret-recovery"]},
            "recovery_code",
        ),
    ],
)
def test_auth_validation_errors_omit_inputs_and_are_not_cached(client, path, payload, field):
    response = client.post("/auth/" + path, headers=HEADERS, json=payload)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    errors = response.json()["detail"]
    assert any(error["loc"][-1] == field for error in errors)
    assert all(set(error) == {"loc", "msg", "type"} and error["msg"] for error in errors)
    assert "secret" not in response.text and NEW_PASSWORD not in response.text


def test_malformed_auth_json_does_not_echo_secrets(client):
    response = client.post("/auth/login", headers=HEADERS, content='{"password":"secret-value",')
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert "secret-value" not in response.text
    assert all(set(error) == {"loc", "msg", "type"} for error in response.json()["detail"])


def test_registration_and_recovery_ignore_shared_proxy_addresses_and_legacy_ip_limits():
    with SessionLocal.begin() as session:
        for scope in ("register", "recover-ip"):
            session.add(
                AuthRateLimit(
                    bucket=digest(scope + ":10.0.0.2"),
                    attempts=999,
                    expires_at=func.clock_timestamp() + timedelta(hours=1),
                )
            )
    with TestClient(app, client=("10.0.0.2", 50000)) as browser:
        for index in range(12):
            registered = register(browser, username=f"user-{index}", email=f"user-{index}@example.com")
            assert registered.status_code == 201
        assert recover(browser, registered.json()["recovery_code"], username="user-11").status_code == 200
        assert login(browser, "user-11", NEW_PASSWORD).status_code == 200


def test_recovery_limit_is_per_account_even_when_users_share_one_proxy(client):
    register(client)
    second = register(client, username="second", email="second@example.com").json()["recovery_code"]
    for _ in range(10):
        assert recover(client, "incorrect").status_code == 400
    assert recover(client, "incorrect").status_code == 429
    assert recover(client, second, username="second").status_code == 200
    assert login(client).status_code == 200


@pytest.mark.parametrize("existing", [False, True])
def test_bootstrap_persists_shared_policy_without_api_environment_changes(client, monkeypatch, existing):
    monkeypatch.delenv("BOOTSTRAP_USERNAME", raising=False)
    username = "custom-shared-grader"
    if existing:
        save_user(username, PASSWORD)
        assert login(client, username, PASSWORD).status_code == 200
        token = client.cookies[SESSION_COOKIE]
        with SessionLocal() as session:
            original_hash = session.scalar(select(User).where(User.username == username)).password_hash
    save_user(username, "ignored-bootstrap-password1" if existing else PASSWORD, bootstrap=True)
    with SessionLocal() as session:
        user = session.scalar(select(User).where(User.username == username))
        assert user.is_shared is True
        assert verify_password(PASSWORD, user.password_hash)
        if existing:
            assert user.password_hash == original_hash
    if existing:
        assert client.cookies[SESSION_COOKIE] == token
        assert client.get("/me").status_code == 200
    assert login(client, username, PASSWORD).json()["can_manage_credentials"] is False
    assert client.get("/me", auth=(username, PASSWORD)).json()["can_manage_credentials"] is False
    for path, payload in (
        ("change-password", {"current_password": PASSWORD, "password": NEW_PASSWORD}),
        ("recovery-code", {"current_password": PASSWORD}),
    ):
        assert client.post("/auth/" + path, headers=HEADERS, json=payload).status_code == 403
    assert client.get("/me", auth=("alice", "alice-test-password")).json()["can_manage_credentials"] is True


def test_recovery_consumes_code_revokes_all_sessions_and_preserves_history(client):
    code = register(client).json()["recovery_code"]
    assert login(client).status_code == 200
    cid = client.post("/conversations", json={"title": "Keep me"}, headers=HEADERS).json()["id"]
    token = client.cookies[SESSION_COOKIE]
    with TestClient(app) as other_device:
        assert login(other_device).status_code == 200
        other_token = other_device.cookies[SESSION_COOKIE]
    # Formatting changes from copy/paste do not change the secret.
    # 复制粘贴产生的空格和大小写变化不会改变秘密。
    response = recover(client, code.lower().replace("-", " "))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    replacement = response.json()["recovery_code"]
    assert replacement != code
    for old_token in (token, other_token):
        with TestClient(app) as stale:
            stale.cookies.set(SESSION_COOKIE, old_token)
            assert stale.get("/me").status_code == 401
    assert login(client).status_code == 401
    assert login(client, password=NEW_PASSWORD).status_code == 200
    assert client.get("/conversations").json()[0]["id"] == cid
    assert recover(client, code).status_code == 400
    assert recover(client, replacement, password="another replacement password3").status_code == 200


def test_recovery_wrong_account_unknown_disabled_and_missing_code_share_error(client):
    code = register(client).json()["recovery_code"]
    invalid = recover(client, "wrong code")
    assert invalid.status_code == 400
    for username in ("alice", "missing-account"):
        response = recover(client, code, username=username)
        assert response.status_code == 400 and response.json() == invalid.json()
    with SessionLocal.begin() as session:
        user = session.scalar(select(User).where(User.username == "new-user"))
        user.is_active = False
    assert recover(client, code).json() == invalid.json()


def test_simultaneous_use_of_one_recovery_code_has_one_winner(client):
    code = register(client).json()["recovery_code"]

    def attempt(_):
        with TestClient(app) as browser:
            return recover(browser, code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(attempt, range(2)))
    assert sorted(response.status_code for response in results) == [200, 400]
    assert login(client, password=NEW_PASSWORD).status_code == 200


def test_existing_account_can_create_replace_code_and_change_password(client, accounts):
    assert login(client, "alice", "alice-test-password").status_code == 200
    payload = {"current_password": "alice-test-password"}
    assert client.post("/auth/recovery-code", json=payload).status_code == 403
    assert (
        client.post("/auth/recovery-code", json={"current_password": "wrong"}, headers=HEADERS).status_code
        == 400
    )
    first = client.post("/auth/recovery-code", json=payload, headers=HEADERS).json()["recovery_code"]
    second = client.post("/auth/recovery-code", json=payload, headers=HEADERS).json()["recovery_code"]
    assert client.get("/me").status_code == 200
    assert recover(client, first, username="alice").status_code == 400
    # An old tab for a different account cannot change this account's password.
    # 另一个账号的旧标签页不能更改当前账号的密码。
    changed = {**payload, "password": NEW_PASSWORD}
    stale_headers = {**HEADERS, "X-AgentHub-Account": str(accounts[1])}
    assert client.post("/auth/change-password", json=changed, headers=stale_headers).status_code == 401
    changed_response = client.post("/auth/change-password", json=changed, headers=HEADERS)
    assert changed_response.status_code == 200
    assert client.get("/me").status_code == 401
    assert login(client, "alice", "alice-test-password").status_code == 401
    assert login(client, "alice", NEW_PASSWORD).status_code == 200
    assert recover(client, second, username="alice").status_code == 400
    assert recover(client, changed_response.json()["recovery_code"], username="alice").status_code == 200


def test_admin_password_reset_invalidates_recovery_code(client):
    code = register(client).json()["recovery_code"]
    save_user("new-user", NEW_PASSWORD, reset=True)
    assert recover(client, code).status_code == 400
    assert login(client, password=NEW_PASSWORD).status_code == 200


def test_failed_recovery_attempts_are_limited_across_clients_and_expire(client):
    code = register(client).json()["recovery_code"]
    for _ in range(10):
        with TestClient(app) as browser:
            assert recover(browser, "incorrect").status_code == 400
    blocked = recover(client, code)
    assert blocked.status_code == 429 and "Retry-After" in blocked.headers
    # This throttle does not lock the account out of normal password login.
    # 此限流不会锁定正常密码登录。
    assert login(client).status_code == 200
    with SessionLocal.begin() as session:
        for row in session.scalars(select(AuthRateLimit)):
            row.expires_at = func.clock_timestamp() - timedelta(seconds=1)
    assert recover(client, code).status_code == 200


def test_additive_migration_preserves_legacy_password_and_session(client, accounts):
    assert login(client, "alice", "alice-test-password").status_code == 200
    cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(cfg, "0010_browser_sessions")
    with SessionLocal() as session:
        before = session.scalar(text("SELECT password_hash FROM users WHERE username = 'alice'"))
    command.upgrade(cfg, "head")
    assert client.get("/me").status_code == 200
    with SessionLocal() as session:
        user = session.get(User, accounts[0])
        assert user.password_hash == before
        assert user.email is None and user.recovery_code_hash is None
