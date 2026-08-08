"""Fail-closed authentication and one-shot approval primitives.

This module deliberately has no HTTP integration and no approval-grant route.
Deployments must inject an authenticator explicitly, while approvals are granted
out of band through the concrete provider's Python API.
"""

from __future__ import annotations

import hmac
import math
import re
import secrets
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ..contracts import ApprovalToken


_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

#: Least-privilege role for the fixed-shape, read-only control-store summary.
CONTROL_AUDITOR_ROLE = "control_auditor"


class SecurityError(RuntimeError):
    """Base class for a rejected security decision."""


class AuthorizationError(SecurityError):
    """A principal is missing or lacks a required role."""


class ApprovalError(SecurityError):
    """A one-shot approval is invalid, expired, mismatched, or consumed."""


def _validated_text(value: object, *, field: str, max_length: int = 256) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise ValueError(f"{field} must be a non-empty string without surrounding whitespace")
    if len(value) > max_length or any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError(f"{field} contains invalid characters or exceeds {max_length} characters")
    return value


def _validated_plan_sha256(value: object) -> str:
    if type(value) is not str or _SHA256_RE.fullmatch(value) is None:
        raise ValueError("plan_sha256 must be 64 lowercase hexadecimal characters")
    return value


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated identity plus its immutable deployment-assigned roles."""

    identity: str
    roles: frozenset[str]

    def __post_init__(self) -> None:
        identity = _validated_text(self.identity, field="identity")
        if isinstance(self.roles, (str, bytes)) or not isinstance(self.roles, Iterable):
            raise ValueError("roles must be an iterable of role names")
        roles = frozenset(
            _validated_text(role, field="role", max_length=128) for role in self.roles
        )
        object.__setattr__(self, "identity", identity)
        object.__setattr__(self, "roles", roles)

    def to_dict(self) -> dict[str, Any]:
        return {"identity": self.identity, "roles": sorted(self.roles)}


@runtime_checkable
class Authenticator(Protocol):
    """Resolve an Authorization header to a principal, or reject with ``None``."""

    def authenticate(self, authorization: str | None) -> Principal | None:
        ...


@dataclass(frozen=True, slots=True)
class DisabledAuthenticator:
    """Secure default: no credential is ever authenticated."""

    def authenticate(self, authorization: str | None) -> Principal | None:
        del authorization
        return None

    def to_dict(self) -> dict[str, Any]:
        return {"kind": "disabled", "enabled": False}


class StaticBearerAuthenticator:
    """One explicitly injected bearer credential for a deployment or test."""

    __slots__ = ("_principal", "_token")

    def __init__(self, token: str, principal: Principal) -> None:
        validated_token = _validated_text(token, field="bearer token", max_length=4096)
        if any(character.isspace() for character in validated_token):
            raise ValueError("bearer token must not contain whitespace")
        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        self._token = validated_token
        self._principal = principal

    def authenticate(self, authorization: str | None) -> Principal | None:
        if type(authorization) is not str:
            return None
        scheme, separator, presented = authorization.partition(" ")
        if separator != " " or scheme.lower() != "bearer" or not presented:
            return None
        if presented != presented.strip() or any(character.isspace() for character in presented):
            return None
        return self._principal if hmac.compare_digest(presented, self._token) else None

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(principal={self._principal!r}, "
            "token=<redacted>)"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": "static_bearer",
            "enabled": True,
        }


def require_role(principal: Principal | None, role: str) -> Principal:
    """Return the authorized principal or raise; there is no boolean bypass."""

    required = _validated_text(role, field="required role", max_length=128)
    if not isinstance(principal, Principal):
        raise AuthorizationError("authentication is required")
    if required not in principal.roles:
        raise AuthorizationError(f"principal {principal.identity!r} lacks required role {required!r}")
    return principal


@runtime_checkable
class ApprovalProvider(Protocol):
    """Consume an out-of-band approval; granting is intentionally not in this port."""

    def consume(
        self,
        approval_id: str,
        *,
        plan_sha256: str,
        principal: Principal,
    ) -> ApprovalToken:
        ...


@dataclass(slots=True)
class _ApprovalRecord:
    plan_sha256: str
    principal: Principal
    expires_at: float
    consumed: bool = False


class InMemoryOneShotApprovalProvider:
    """Thread-safe process-local approval store for explicit Python-side grants."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        if not callable(clock):
            raise TypeError("clock must be callable")
        self._clock = clock
        self._records: dict[str, _ApprovalRecord] = {}
        self._lock = threading.Lock()

    def grant(
        self,
        *,
        plan_sha256: str,
        principal: Principal,
        expires_at: float,
    ) -> str:
        """Grant via Python only and return a random identifier containing no plan data."""

        plan = _validated_plan_sha256(plan_sha256)
        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
            raise ValueError("expires_at must be a finite timestamp")
        expiry = float(expires_at)
        now = self._now()
        if not math.isfinite(expiry) or expiry <= now:
            raise ValueError("expires_at must be finite and in the future")

        with self._lock:
            approval_id = secrets.token_urlsafe(32)
            while approval_id in self._records:
                approval_id = secrets.token_urlsafe(32)
            self._records[approval_id] = _ApprovalRecord(plan, principal, expiry)
        return approval_id

    def consume(
        self,
        approval_id: str,
        *,
        plan_sha256: str,
        principal: Principal,
    ) -> ApprovalToken:
        approval = _validated_text(approval_id, field="approval_id", max_length=512)
        plan = _validated_plan_sha256(plan_sha256)
        if not isinstance(principal, Principal):
            raise TypeError("principal must be a Principal")
        now = self._now()

        # Lookup, all binding checks, and the consumed transition are one critical
        # section.  Therefore concurrent retries cannot both receive a token.
        with self._lock:
            record = self._records.get(approval)
            if record is None:
                raise ApprovalError("approval is unknown")
            if record.consumed:
                raise ApprovalError("approval was already consumed")
            if now >= record.expires_at:
                raise ApprovalError("approval has expired")
            if not hmac.compare_digest(record.plan_sha256, plan):
                raise ApprovalError("approval does not match this plan")
            if record.principal != principal:
                raise ApprovalError("approval does not match this principal")
            record.consumed = True
        return ApprovalToken(plan_sha256=plan, granted_by=principal.identity)

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ApprovalError("approval clock returned a non-finite timestamp")
        now = float(value)
        if not math.isfinite(now):
            raise ApprovalError("approval clock returned a non-finite timestamp")
        return now


__all__ = [
    "ApprovalError",
    "ApprovalProvider",
    "Authenticator",
    "AuthorizationError",
    "CONTROL_AUDITOR_ROLE",
    "DisabledAuthenticator",
    "InMemoryOneShotApprovalProvider",
    "Principal",
    "SecurityError",
    "StaticBearerAuthenticator",
    "require_role",
]
