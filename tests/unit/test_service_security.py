from __future__ import annotations

import math
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from tisl.contracts import ApprovalToken
from tisl.service.api import ROUTES
from tisl.service.security import (
    ApprovalError,
    ApprovalProvider,
    Authenticator,
    AuthorizationError,
    CONTROL_AUDITOR_ROLE,
    DisabledAuthenticator,
    InMemoryOneShotApprovalProvider,
    Principal,
    StaticBearerAuthenticator,
    require_role,
)


PLAN = "a" * 64
OTHER_PLAN = "b" * 64


def test_principal_is_strict_immutable_and_json_safe() -> None:
    principal = Principal("operator@example.test", {"viewer", "operator"})

    assert principal.roles == frozenset({"viewer", "operator"})
    assert principal.to_dict() == {
        "identity": "operator@example.test",
        "roles": ["operator", "viewer"],
    }
    with pytest.raises((AttributeError, TypeError)):
        principal.identity = "other"  # type: ignore[misc]
    with pytest.raises(ValueError):
        Principal(" operator", {"operator"})
    with pytest.raises(ValueError):
        Principal("operator", {"bad\nrole"})
    with pytest.raises(ValueError):
        Principal("operator", "operator")  # type: ignore[arg-type]


def test_disabled_authenticator_never_authenticates_and_roles_fail_closed() -> None:
    authenticator = DisabledAuthenticator()

    assert isinstance(authenticator, Authenticator)
    assert authenticator.authenticate(None) is None
    assert authenticator.authenticate("Bearer even-a-valid-looking-token") is None
    with pytest.raises(AuthorizationError, match="authentication is required"):
        require_role(None, "operator")


def test_static_bearer_authenticator_is_explicit_strict_and_redacts_secret() -> None:
    secret = "test-deployment-only-secret-token"
    principal = Principal("operator", {"operator"})
    authenticator = StaticBearerAuthenticator(secret, principal)

    assert isinstance(authenticator, Authenticator)
    assert authenticator.authenticate(f"Bearer {secret}") == principal
    assert authenticator.authenticate(f"bearer {secret}") == principal
    for rejected in (
        None,
        secret,
        f"Basic {secret}",
        f"Bearer  {secret}",
        f"Bearer {secret} ",
        "Bearer wrong-token",
    ):
        assert authenticator.authenticate(rejected) is None
    assert secret not in repr(authenticator)
    assert secret not in str(authenticator.to_dict())
    assert authenticator.to_dict() == {
        "kind": "static_bearer",
        "enabled": True,
    }
    assert principal.identity not in str(authenticator.to_dict())
    with pytest.raises(ValueError):
        StaticBearerAuthenticator(" token", principal)


def test_require_role_returns_only_a_principal_with_the_exact_role() -> None:
    principal = Principal("operator", {"run:start", "viewer"})

    assert require_role(principal, "run:start") is principal
    with pytest.raises(AuthorizationError, match="lacks required role"):
        require_role(principal, "run:stop")
    with pytest.raises(ValueError):
        require_role(principal, " run:start")

    auditor = Principal("auditor", {CONTROL_AUDITOR_ROLE})
    assert require_role(auditor, CONTROL_AUDITOR_ROLE) is auditor


def test_approval_is_opaque_plan_principal_expiry_and_single_use_bound() -> None:
    now = [1_000.0]
    provider = InMemoryOneShotApprovalProvider(clock=lambda: now[0])
    operator = Principal("operator", {"run:start"})
    other = Principal("other", {"run:start"})
    approval_id = provider.grant(
        plan_sha256=PLAN,
        principal=operator,
        expires_at=1_010.0,
    )

    assert isinstance(provider, ApprovalProvider)
    assert operator.identity not in approval_id
    assert PLAN not in approval_id
    with pytest.raises(ApprovalError, match="plan"):
        provider.consume(approval_id, plan_sha256=OTHER_PLAN, principal=operator)
    with pytest.raises(ApprovalError, match="principal"):
        provider.consume(approval_id, plan_sha256=PLAN, principal=other)

    token = provider.consume(approval_id, plan_sha256=PLAN, principal=operator)
    assert isinstance(token, ApprovalToken)
    assert token.plan_sha256 == PLAN
    assert token.granted_by == operator.identity
    token.consume(PLAN)
    with pytest.raises(ApprovalError, match="already consumed"):
        provider.consume(approval_id, plan_sha256=PLAN, principal=operator)


def test_expired_or_malformed_approvals_fail_closed_without_consuming_another() -> None:
    now = [2_000.0]
    provider = InMemoryOneShotApprovalProvider(clock=lambda: now[0])
    principal = Principal("operator", {"run:start"})

    with pytest.raises(ValueError):
        provider.grant(plan_sha256="not-a-hash", principal=principal, expires_at=2_010.0)
    with pytest.raises(ValueError):
        provider.grant(plan_sha256=PLAN, principal=principal, expires_at=2_000.0)
    with pytest.raises(ValueError):
        provider.grant(plan_sha256=PLAN, principal=principal, expires_at=math.inf)

    approval_id = provider.grant(
        plan_sha256=PLAN,
        principal=principal,
        expires_at=2_001.0,
    )
    now[0] = 2_001.0
    with pytest.raises(ApprovalError, match="expired"):
        provider.consume(approval_id, plan_sha256=PLAN, principal=principal)
    with pytest.raises((ValueError, ApprovalError)):
        provider.consume(" unknown", plan_sha256=PLAN, principal=principal)


def test_concurrent_consumers_can_obtain_exactly_one_token() -> None:
    provider = InMemoryOneShotApprovalProvider(clock=lambda: 3_000.0)
    principal = Principal("operator", {"run:start"})
    approval_id = provider.grant(
        plan_sha256=PLAN,
        principal=principal,
        expires_at=3_010.0,
    )
    workers = 24
    barrier = threading.Barrier(workers)

    def consume_once() -> ApprovalToken | ApprovalError:
        barrier.wait(timeout=5)
        try:
            return provider.consume(
                approval_id,
                plan_sha256=PLAN,
                principal=principal,
            )
        except ApprovalError as exc:
            return exc

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda _index: consume_once(), range(workers)))

    assert sum(isinstance(result, ApprovalToken) for result in results) == 1
    assert sum(isinstance(result, ApprovalError) for result in results) == workers - 1


def test_security_slice_exposes_no_http_approval_grant_endpoint() -> None:
    assert all("approval" not in route.path for route in ROUTES)
