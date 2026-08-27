"""Local administrator authentication and capability-based authorization.

This module deliberately contains no HTTP-framework code.  The HTTP layer is
responsible for putting :class:`IssuedSession.token` in the cookie described by
:class:`SessionCookiePolicy`; every other layer only sees an authenticated
:class:`Principal`.  In particular, callers must derive audit ``actor`` values
from ``Principal.actor`` and must never trust an actor supplied in a request.

The control database stores only a SHA-256 digest of each randomly generated
session token.  Passwords use the standard-library scrypt implementation, so
deployments do not need an additional cryptography dependency.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import secrets
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol
from urllib.parse import urlsplit

from ..knowledge.store import KnowledgeStore

__all__ = [
    "AuthService",
    "AuthenticationError",
    "AuthenticationRequired",
    "AuthorizationError",
    "Capability",
    "InvalidCredentials",
    "IssuedSession",
    "KnowledgeSessionStore",
    "PasswordHashError",
    "PermissionDenied",
    "Principal",
    "Role",
    "SessionCookiePolicy",
    "SessionExpired",
    "SessionRecord",
    "SessionRepository",
    "actor_from_principal",
    "hash_password",
    "hash_session_token",
    "principal_for_roles",
    "require_capability",
    "require_trusted_origin",
    "verify_password",
]


_PASSWORD_SCHEME = "arkts-scrypt"
_PASSWORD_VERSION = 1
_SCRYPT_N = 1 << 15
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024
_SCRYPT_VERIFY_MAXMEM = 256 * 1024 * 1024
_PASSWORD_MIN_BYTES = 12
_PASSWORD_MAX_BYTES = 1024
_SESSION_TOKEN_BYTES = 32
_TOKEN_HASH_DOMAIN = b"arkts-wiki-session-v1\0"


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("datetime must include a timezone")
    return value.astimezone(UTC)


def _timestamp(value: datetime) -> str:
    return _as_utc(value).isoformat(timespec="seconds")


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return _as_utc(parsed)


def _b64encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class PasswordHashError(ValueError):
    """The password or encoded hash does not satisfy the local policy."""


def _password_bytes(password: str, *, enforce_strength: bool) -> bytes:
    if not isinstance(password, str):
        raise TypeError("password must be a string")
    encoded = password.encode("utf-8")
    if len(encoded) > _PASSWORD_MAX_BYTES:
        raise PasswordHashError("password_too_long")
    if enforce_strength and len(encoded) < _PASSWORD_MIN_BYTES:
        raise PasswordHashError("password_too_short")
    return encoded


def hash_password(password: str) -> str:
    """Return a self-describing scrypt hash suitable for server-side storage.

    A fresh 128-bit salt is generated for every call.  The returned string is
    configuration/secret material and must never be copied into a release
    bundle, source control, logs, or document metadata.
    """

    secret = _password_bytes(password, enforce_strength=True)
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        secret,
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    return (
        f"${_PASSWORD_SCHEME}$v={_PASSWORD_VERSION}"
        f"$n={_SCRYPT_N},r={_SCRYPT_R},p={_SCRYPT_P}"
        f"${_b64encode(salt)}${_b64encode(derived)}"
    )


def verify_password(password: str, encoded_hash: str) -> bool:
    """Verify an encoded scrypt hash without exposing parse failures.

    Parameters embedded in a stored hash are bounded before invoking scrypt.
    This prevents a corrupted control row from requesting unbounded memory.
    """

    try:
        secret = _password_bytes(password, enforce_strength=False)
        parts = encoded_hash.split("$")
        if len(parts) != 6 or parts[0] or parts[1] != _PASSWORD_SCHEME:
            return False
        if parts[2] != f"v={_PASSWORD_VERSION}":
            return False
        parameters = dict(item.split("=", 1) for item in parts[3].split(","))
        n = int(parameters["n"])
        r = int(parameters["r"])
        p = int(parameters["p"])
        if set(parameters) != {"n", "r", "p"}:
            return False
        if n < (1 << 14) or n > (1 << 20) or n & (n - 1):
            return False
        if not 1 <= r <= 32 or not 1 <= p <= 16:
            return False
        estimated_memory = 128 * n * r
        if estimated_memory > _SCRYPT_VERIFY_MAXMEM:
            return False
        salt = _b64decode(parts[4])
        expected = _b64decode(parts[5])
        if len(salt) < 16 or len(expected) != _SCRYPT_DKLEN:
            return False
        maxmem = max(_SCRYPT_MAXMEM, estimated_memory + 1024 * 1024)
        derived = hashlib.scrypt(
            secret,
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected),
            maxmem=maxmem,
        )
        return hmac.compare_digest(derived, expected)
    except (KeyError, TypeError, ValueError, binascii.Error):
        return False


def hash_session_token(token: str) -> str:
    """Return the one-way value persisted for a random session token."""

    if not isinstance(token, str) or not token or len(token) > 1024:
        # Hashing an empty or attacker-sized value is never a valid lookup.
        raise AuthenticationRequired()
    return hashlib.sha256(_TOKEN_HASH_DOMAIN + token.encode("utf-8")).hexdigest()


class Role(StrEnum):
    EDITOR = "editor"
    REVIEWER = "reviewer"
    RELEASE_MANAGER = "release_manager"
    ADMIN = "admin"


class Capability(StrEnum):
    MANUAL_READ = "manual:read"
    MANUAL_EDIT = "manual:edit"
    MANUAL_SUBMIT = "manual:submit"
    MANUAL_REVIEW = "manual:review"
    MANUAL_PUBLISH = "manual:publish"
    MANUAL_LIFECYCLE = "manual:lifecycle"
    PUBLICATION_READ = "publication:read"
    PUBLICATION_RETRY = "publication:retry"
    RELEASE_ACTIVATE = "release:activate"
    RELEASE_ROLLBACK = "release:rollback"
    SESSION_REVOKE = "session:revoke"
    AI_DRAFT_SAVE = "ai_draft:save"


_ROLE_CAPABILITIES: dict[Role, frozenset[Capability]] = {
    Role.EDITOR: frozenset(
        {
            Capability.MANUAL_READ,
            Capability.MANUAL_EDIT,
            Capability.MANUAL_SUBMIT,
            Capability.AI_DRAFT_SAVE,
        }
    ),
    Role.REVIEWER: frozenset(
        {
            Capability.MANUAL_READ,
            Capability.MANUAL_REVIEW,
            Capability.MANUAL_PUBLISH,
            Capability.MANUAL_LIFECYCLE,
            Capability.PUBLICATION_READ,
        }
    ),
    Role.RELEASE_MANAGER: frozenset(
        {
            Capability.PUBLICATION_READ,
            Capability.PUBLICATION_RETRY,
            Capability.RELEASE_ACTIVATE,
            Capability.RELEASE_ROLLBACK,
        }
    ),
    Role.ADMIN: frozenset({Capability.SESSION_REVOKE}),
}

LOCAL_ADMIN_ROLES = frozenset(
    {Role.EDITOR, Role.REVIEWER, Role.RELEASE_MANAGER, Role.ADMIN}
)


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated server-side identity passed to business services."""

    principal_id: str
    roles: frozenset[Role]
    capabilities: frozenset[Capability]
    session_id: str
    authenticated_at: datetime
    expires_at: datetime

    @property
    def actor(self) -> str:
        """Canonical audit actor; request payloads must not override this."""

        return self.principal_id

    def can(self, capability: Capability | str) -> bool:
        try:
            requested = Capability(capability)
        except ValueError:
            return False
        return requested in self.capabilities


def principal_for_roles(
    principal_id: str,
    roles: Iterable[Role | str],
    *,
    session_id: str,
    authenticated_at: datetime,
    expires_at: datetime,
) -> Principal:
    """Construct a principal and derive capabilities only from known roles."""

    normalized = frozenset(Role(role) for role in roles)
    capabilities = frozenset(
        capability
        for role in normalized
        for capability in _ROLE_CAPABILITIES[role]
    )
    return Principal(
        principal_id=principal_id,
        roles=normalized,
        capabilities=capabilities,
        session_id=session_id,
        authenticated_at=_as_utc(authenticated_at),
        expires_at=_as_utc(expires_at),
    )


class AuthorizationError(RuntimeError):
    """Framework-neutral error with a stable HTTP mapping."""

    status_code = 500
    error_code = "authorization_error"

    def __init__(self, message: str) -> None:
        super().__init__(message)

    def to_detail(self, *, request_id: str | None = None) -> dict[str, str]:
        detail = {"code": self.error_code, "message": str(self)}
        if request_id:
            detail["request_id"] = request_id
        return detail


class AuthenticationError(AuthorizationError):
    status_code = 401
    error_code = "authentication_required"


class AuthenticationRequired(AuthenticationError):
    def __init__(self, message: str = "authentication required") -> None:
        super().__init__(message)


class InvalidCredentials(AuthenticationError):
    error_code = "invalid_credentials"

    def __init__(self) -> None:
        # Keep username and password failures indistinguishable.
        super().__init__("invalid username or password")


class SessionExpired(AuthenticationError):
    error_code = "session_expired"

    def __init__(self) -> None:
        super().__init__("session expired")


class PermissionDenied(AuthorizationError):
    status_code = 403
    error_code = "permission_denied"

    def __init__(self, capability: Capability | str | None = None) -> None:
        self.capability = str(capability) if capability is not None else None
        super().__init__("permission denied")


def require_capability(
    principal: Principal | None, capability: Capability | str
) -> Principal:
    """Require authentication and one capability, mapping to 401/403 cleanly."""

    if principal is None:
        raise AuthenticationRequired()
    if not principal.can(capability):
        raise PermissionDenied(capability)
    return principal


def actor_from_principal(principal: Principal | None) -> str:
    """Return the only actor value a write/audit path is allowed to use."""

    if principal is None:
        raise AuthenticationRequired()
    return principal.actor


@dataclass(frozen=True, slots=True)
class SessionCookiePolicy:
    """Cookie attributes the HTTP adapter must apply to session tokens."""

    name: str = "arkts_wiki_session"
    secure: bool = True
    path: str = "/"

    def set_cookie_kwargs(self, *, max_age: int) -> dict[str, object]:
        if max_age <= 0:
            raise ValueError("max_age must be positive")
        return {
            "key": self.name,
            "httponly": True,
            "secure": self.secure,
            "samesite": "strict",
            "path": self.path,
            "max_age": max_age,
        }

    def delete_cookie_kwargs(self) -> dict[str, object]:
        return {
            "key": self.name,
            "httponly": True,
            "secure": self.secure,
            "samesite": "strict",
            "path": self.path,
        }


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def _canonical_origin(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("invalid origin")
    if parsed.username or parsed.password or parsed.path not in {"", "/"}:
        raise ValueError("invalid origin")
    if parsed.query or parsed.fragment:
        raise ValueError("invalid origin")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def require_trusted_origin(
    method: str, origin: str | None, trusted_origins: Sequence[str]
) -> None:
    """Reject browser cookie writes that do not carry an allowed Origin.

    SameSite=Strict is useful defense in depth but is not the authorization
    boundary.  Unsafe methods must pass this server-side comparison.
    """

    if method.upper() in _SAFE_METHODS:
        return
    try:
        supplied = _canonical_origin(origin or "")
        allowed = {_canonical_origin(item) for item in trusted_origins}
    except ValueError as exc:
        raise PermissionDenied() from exc
    if not any(hmac.compare_digest(supplied, candidate) for candidate in allowed):
        raise PermissionDenied()


@dataclass(frozen=True, slots=True)
class SessionRecord:
    session_id: str
    token_hash: str
    principal_id: str
    roles: frozenset[Role]
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None = None
    revoked_reason: str | None = None


class SessionRepository(Protocol):
    """Server-side session persistence boundary."""

    def create(self, record: SessionRecord) -> None: ...

    def find_by_token_hash(self, token_hash: str) -> SessionRecord | None: ...

    def touch(self, session_id: str, seen_at: datetime) -> None: ...

    def revoke_by_token_hash(
        self, token_hash: str, revoked_at: datetime, reason: str
    ) -> bool: ...

    def revoke_session(
        self, session_id: str, revoked_at: datetime, reason: str
    ) -> bool: ...

    def revoke_principal(
        self, principal_id: str, revoked_at: datetime, reason: str
    ) -> int: ...

    def cleanup(self, *, expired_before: datetime, revoked_before: datetime) -> int: ...


_SESSION_COLUMNS = (
    "session_id",
    "token_hash",
    "principal_id",
    "roles_json",
    "created_at",
    "expires_at",
    "last_seen_at",
    "revoked_at",
    "revoked_reason",
)


class KnowledgeSessionStore:
    """Persist sessions in the control database's ``auth_sessions`` table."""

    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store

    def create(self, record: SessionRecord) -> None:
        if self._store.fetch(
            "SELECT 1 FROM auth_sessions WHERE session_id=? OR token_hash=? LIMIT 1",
            (record.session_id, record.token_hash),
        ):
            raise RuntimeError("session identifier collision")
        try:
            result = self._store.upsert("auth_sessions", [self._to_row(record)])
            if result.inserted != 1 or result.collisions:
                raise RuntimeError("session was not inserted")
            self._store.commit()
        except BaseException:
            self._store.rollback()
            raise

    def find_by_token_hash(self, token_hash: str) -> SessionRecord | None:
        rows = self._store.fetch(
            f"SELECT {','.join(_SESSION_COLUMNS)} FROM auth_sessions "
            "WHERE token_hash=? LIMIT 1",
            (token_hash,),
        )
        return self._from_row(rows[0]) if rows else None

    def touch(self, session_id: str, seen_at: datetime) -> None:
        self._update(session_id, {"last_seen_at": _timestamp(seen_at)})

    def revoke_by_token_hash(
        self, token_hash: str, revoked_at: datetime, reason: str
    ) -> bool:
        rows = self._store.fetch(
            "SELECT session_id FROM auth_sessions WHERE token_hash=? LIMIT 1", (token_hash,)
        )
        return bool(rows) and self.revoke_session(rows[0][0], revoked_at, reason)

    def revoke_session(
        self, session_id: str, revoked_at: datetime, reason: str
    ) -> bool:
        rows = self._store.fetch(
            "SELECT revoked_at FROM auth_sessions WHERE session_id=? LIMIT 1", (session_id,)
        )
        if not rows or rows[0][0] is not None:
            return False
        self._update(
            session_id,
            {"revoked_at": _timestamp(revoked_at), "revoked_reason": reason[:200]},
        )
        return True

    def revoke_principal(
        self, principal_id: str, revoked_at: datetime, reason: str
    ) -> int:
        rows = self._store.fetch(
            "SELECT session_id FROM auth_sessions "
            "WHERE principal_id=? AND revoked_at IS NULL",
            (principal_id,),
        )
        for (session_id,) in rows:
            self._update(
                session_id,
                {"revoked_at": _timestamp(revoked_at), "revoked_reason": reason[:200]},
                commit=False,
            )
        if rows:
            self._store.commit()
        return len(rows)

    def cleanup(self, *, expired_before: datetime, revoked_before: datetime) -> int:
        rows = self._store.fetch(
            "SELECT session_id FROM auth_sessions "
            "WHERE expires_at<=? OR (revoked_at IS NOT NULL AND revoked_at<=?)",
            (_timestamp(expired_before), _timestamp(revoked_before)),
        )
        if not rows:
            return 0
        try:
            removed = self._store.delete("auth_sessions", [row[0] for row in rows])
            self._store.commit()
            return removed
        except BaseException:
            self._store.rollback()
            raise

    def _update(
        self, session_id: str, values: dict[str, str], *, commit: bool = True
    ) -> None:
        try:
            result = self._store.upsert(
                "auth_sessions", [{"session_id": session_id, **values}]
            )
            if result.updated != 1:
                raise RuntimeError("session no longer exists")
            if commit:
                self._store.commit()
        except BaseException:
            self._store.rollback()
            raise

    @staticmethod
    def _to_row(record: SessionRecord) -> dict[str, object]:
        return {
            "session_id": record.session_id,
            "token_hash": record.token_hash,
            "principal_id": record.principal_id,
            "roles_json": json.dumps(sorted(role.value for role in record.roles)),
            "created_at": _timestamp(record.created_at),
            "expires_at": _timestamp(record.expires_at),
            "last_seen_at": _timestamp(record.last_seen_at),
            "revoked_at": _timestamp(record.revoked_at) if record.revoked_at else None,
            "revoked_reason": record.revoked_reason,
        }

    @staticmethod
    def _from_row(row: Sequence[object]) -> SessionRecord:
        try:
            raw_roles = json.loads(str(row[3]))
            roles = frozenset(Role(role) for role in raw_roles)
            if not roles:
                raise ValueError("session has no roles")
            return SessionRecord(
                session_id=str(row[0]),
                token_hash=str(row[1]),
                principal_id=str(row[2]),
                roles=roles,
                created_at=_parse_timestamp(str(row[4])),
                expires_at=_parse_timestamp(str(row[5])),
                last_seen_at=_parse_timestamp(str(row[6])),
                revoked_at=_parse_timestamp(str(row[7])) if row[7] else None,
                revoked_reason=str(row[8]) if row[8] is not None else None,
            )
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            # A malformed server-side row must fail closed, not create a
            # partially authorized principal.
            raise AuthenticationRequired("invalid server-side session") from exc


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """Login result.  Only this object contains the raw bearer token."""

    token: str
    principal: Principal
    expires_at: datetime


class AuthService:
    """Authenticate the configured local administrator and manage sessions."""

    def __init__(
        self,
        sessions: SessionRepository,
        *,
        username: str,
        password_hash: str,
        session_ttl: timedelta = timedelta(hours=8),
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        username = username.strip()
        if not username:
            raise ValueError("username must not be empty")
        if session_ttl <= timedelta(0) or session_ttl > timedelta(days=30):
            raise ValueError("session_ttl must be between zero and 30 days")
        # Validate the format once, without retaining a plaintext password.
        if not isinstance(password_hash, str) or not password_hash.startswith(
            f"${_PASSWORD_SCHEME}$"
        ):
            raise PasswordHashError("unsupported_password_hash")
        self._sessions = sessions
        self._username = username
        self._password_hash = password_hash
        self._session_ttl = session_ttl
        self._clock = clock

    def login(self, username: str, password: str) -> IssuedSession:
        """Verify credentials and return a new raw token exactly once."""

        password_ok = verify_password(password, self._password_hash)
        if not isinstance(username, str):
            raise InvalidCredentials()
        try:
            supplied_username = username.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise InvalidCredentials() from exc
        if len(supplied_username) > 256:
            raise InvalidCredentials()
        supplied_user = hashlib.sha256(supplied_username).digest()
        expected_user = hashlib.sha256(self._username.encode("utf-8")).digest()
        if not password_ok or not hmac.compare_digest(supplied_user, expected_user):
            raise InvalidCredentials()

        now = _as_utc(self._clock())
        expires_at = now + self._session_ttl
        token = secrets.token_urlsafe(_SESSION_TOKEN_BYTES)
        session_id = f"ses_{secrets.token_urlsafe(18)}"
        record = SessionRecord(
            session_id=session_id,
            token_hash=hash_session_token(token),
            principal_id=self._username,
            roles=LOCAL_ADMIN_ROLES,
            created_at=now,
            expires_at=expires_at,
            last_seen_at=now,
        )
        self._sessions.create(record)
        principal = principal_for_roles(
            record.principal_id,
            record.roles,
            session_id=record.session_id,
            authenticated_at=record.created_at,
            expires_at=record.expires_at,
        )
        return IssuedSession(token=token, principal=principal, expires_at=expires_at)

    def authenticate(self, token: str | None) -> Principal:
        """Resolve a cookie token to an active principal, failing closed."""

        if not token:
            raise AuthenticationRequired()
        token_hash = hash_session_token(token)
        record = self._sessions.find_by_token_hash(token_hash)
        if record is None or record.revoked_at is not None:
            raise AuthenticationRequired()
        now = _as_utc(self._clock())
        if record.expires_at <= now:
            self._sessions.revoke_by_token_hash(token_hash, now, "expired")
            raise SessionExpired()
        self._sessions.touch(record.session_id, now)
        return principal_for_roles(
            record.principal_id,
            record.roles,
            session_id=record.session_id,
            authenticated_at=record.created_at,
            expires_at=record.expires_at,
        )

    def logout(self, token: str | None) -> Principal:
        """Revoke the current valid session and return its audit principal."""

        principal = self.authenticate(token)
        now = _as_utc(self._clock())
        assert token is not None  # narrowed by authenticate
        self._sessions.revoke_by_token_hash(hash_session_token(token), now, "logout")
        return principal

    def revoke_session(self, session_id: str, *, by: Principal) -> bool:
        require_capability(by, Capability.SESSION_REVOKE)
        return self._sessions.revoke_session(
            session_id, _as_utc(self._clock()), f"revoked_by:{by.actor}"
        )

    def revoke_all(self, principal_id: str, *, by: Principal) -> int:
        require_capability(by, Capability.SESSION_REVOKE)
        return self._sessions.revoke_principal(
            principal_id, _as_utc(self._clock()), f"revoked_by:{by.actor}"
        )

    def cleanup_sessions(self, *, retain_revoked_for: timedelta = timedelta(days=7)) -> int:
        if retain_revoked_for < timedelta(0):
            raise ValueError("retain_revoked_for must not be negative")
        now = _as_utc(self._clock())
        return self._sessions.cleanup(
            expired_before=now,
            revoked_before=now - retain_revoked_for,
        )
