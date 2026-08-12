"""Local administrator authentication/RBAC core (IAM-001~003, AUTH-01/02)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from arkts_wiki.knowledge.store import SqliteKnowledgeStore
from arkts_wiki.service.auth import (
    AuthenticationRequired,
    AuthService,
    Capability,
    InvalidCredentials,
    KnowledgeSessionStore,
    PasswordHashError,
    PermissionDenied,
    Role,
    SessionCookiePolicy,
    SessionExpired,
    actor_from_principal,
    hash_password,
    principal_for_roles,
    require_capability,
    require_trusted_origin,
    verify_password,
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 8, 11, 1, 2, 3, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture()
def store(tmp_path):
    with SqliteKnowledgeStore(str(tmp_path / "knowledge.db")) as handle:
        handle._conn.execute(  # keep this unit test runnable against either schema baseline
            """
            CREATE TABLE IF NOT EXISTS auth_sessions (
                session_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                principal_id TEXT NOT NULL,
                roles_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                revoked_at TEXT,
                revoked_reason TEXT
            )
            """
        )
        handle.commit()
        yield handle


@pytest.fixture()
def clock():
    return Clock()


@pytest.fixture()
def auth(store, clock):
    return AuthService(
        KnowledgeSessionStore(store),
        username="admin",
        password_hash=hash_password("correct horse battery staple"),
        session_ttl=timedelta(hours=2),
        clock=clock,
    )


def test_scrypt_password_hash_is_salted_and_verifiable():
    first = hash_password("correct horse battery staple")
    second = hash_password("correct horse battery staple")

    assert first.startswith("$arkts-scrypt$v=1$")
    assert first != second
    assert "correct horse" not in first
    assert verify_password("correct horse battery staple", first)
    assert not verify_password("wrong password", first)
    assert not verify_password("correct horse battery staple", "malformed")


def test_password_hash_rejects_short_initial_secret():
    with pytest.raises(PasswordHashError, match="password_too_short"):
        hash_password("short")


def test_login_stores_only_token_hash_and_authenticate_returns_no_token(auth, store):
    issued = auth.login("admin", "correct horse battery staple")
    row = store.fetch(
        "SELECT token_hash, principal_id, roles_json FROM auth_sessions "
        "WHERE session_id=?",
        (issued.principal.session_id,),
    )[0]

    assert len(issued.token) >= 40
    assert issued.token not in repr(row)
    assert row[0] != issued.token
    assert row[1] == "admin"

    principal = auth.authenticate(issued.token)
    assert principal.actor == "admin"
    assert not hasattr(principal, "token")
    assert principal.roles == {
        Role.EDITOR,
        Role.REVIEWER,
        Role.RELEASE_MANAGER,
        Role.ADMIN,
    }
    assert principal.can(Capability.MANUAL_EDIT)
    assert principal.can(Capability.MANUAL_REVIEW)
    assert principal.can(Capability.RELEASE_ACTIVATE)
    assert principal.can(Capability.SESSION_REVOKE)


@pytest.mark.parametrize(
    ("username", "password"),
    [("unknown", "correct horse battery staple"), ("admin", "wrong password")],
)
def test_bad_credentials_use_same_401_error(auth, username, password):
    with pytest.raises(InvalidCredentials) as caught:
        auth.login(username, password)
    assert caught.value.status_code == 401
    assert caught.value.error_code == "invalid_credentials"
    assert "admin" not in str(caught.value)
    assert "unknown" not in str(caught.value)


def test_missing_expired_logged_out_and_revoked_sessions_fail_closed(auth, clock):
    with pytest.raises(AuthenticationRequired):
        auth.authenticate(None)

    expired = auth.login("admin", "correct horse battery staple")
    clock.advance(timedelta(hours=2, seconds=1))
    with pytest.raises(SessionExpired) as caught:
        auth.authenticate(expired.token)
    assert caught.value.status_code == 401
    assert caught.value.error_code == "session_expired"

    current = auth.login("admin", "correct horse battery staple")
    logged_out_by = auth.logout(current.token)
    assert logged_out_by.actor == "admin"
    with pytest.raises(AuthenticationRequired):
        auth.authenticate(current.token)

    first = auth.login("admin", "correct horse battery staple")
    second = auth.login("admin", "correct horse battery staple")
    assert auth.revoke_session(first.principal.session_id, by=second.principal)
    with pytest.raises(AuthenticationRequired):
        auth.authenticate(first.token)
    assert auth.revoke_all("admin", by=second.principal) >= 1
    with pytest.raises(AuthenticationRequired):
        auth.authenticate(second.token)


def test_cleanup_removes_expired_and_old_revoked_sessions(auth, clock, store):
    issued = auth.login("admin", "correct horse battery staple")
    auth.logout(issued.token)
    assert store.count("auth_sessions") == 1

    clock.advance(timedelta(days=8))
    assert auth.cleanup_sessions(retain_revoked_for=timedelta(days=7)) == 1
    assert store.count("auth_sessions") == 0


def test_capabilities_map_to_401_or_403_and_actor_is_server_principal(clock):
    editor = principal_for_roles(
        "server-side-editor",
        [Role.EDITOR],
        session_id="ses_editor",
        authenticated_at=clock(),
        expires_at=clock() + timedelta(hours=1),
    )

    with pytest.raises(AuthenticationRequired) as unauthenticated:
        require_capability(None, Capability.MANUAL_EDIT)
    assert unauthenticated.value.status_code == 401

    assert require_capability(editor, Capability.MANUAL_EDIT) is editor
    with pytest.raises(PermissionDenied) as forbidden:
        require_capability(editor, Capability.MANUAL_PUBLISH)
    assert forbidden.value.status_code == 403
    assert forbidden.value.error_code == "permission_denied"
    assert actor_from_principal(editor) == "server-side-editor"


def test_cookie_and_origin_policy_are_secure_by_default():
    cookie = SessionCookiePolicy()
    options = cookie.set_cookie_kwargs(max_age=3600)
    assert options["httponly"] is True
    assert options["secure"] is True
    assert options["samesite"] == "strict"
    assert options["path"] == "/"

    require_trusted_origin("GET", None, [])
    require_trusted_origin("POST", "https://wiki.example", ["https://wiki.example"])
    with pytest.raises(PermissionDenied):
        require_trusted_origin("POST", None, ["https://wiki.example"])
    with pytest.raises(PermissionDenied):
        require_trusted_origin(
            "POST", "https://attacker.example", ["https://wiki.example"]
        )


def test_authorization_errors_provide_stable_http_detail():
    error = PermissionDenied(Capability.RELEASE_ACTIVATE)
    assert error.to_detail(request_id="req-1") == {
        "code": "permission_denied",
        "message": "permission denied",
        "request_id": "req-1",
    }
