"""Server-owned contracts for trusted subprocess execution lanes.

These contracts describe an installed script; they are never populated from a
run request.  They deliberately do not claim to provide an operating-system
sandbox.  Only trusted, reviewed scripts installed by the server operator may
be placed behind this interface.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import PurePath


class ScriptContractError(ValueError):
    """A server-owned script declaration is malformed."""


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True, slots=True)
class ScriptLimits:
    """Hard resource/protocol ceilings for one subprocess execution."""

    timeout_s: float = 30.0
    terminate_grace_s: float = 0.5
    max_stdin_bytes: int = 65_536
    max_stdout_line_bytes: int = 65_536
    max_stdout_bytes: int = 1_048_576
    max_stderr_bytes: int = 65_536
    max_events: int = 10_000

    def __post_init__(self) -> None:
        for name in ("timeout_s", "terminate_grace_s"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ScriptContractError(f"{name} must be a finite positive number")
            if not math.isfinite(float(value)) or float(value) <= 0:
                raise ScriptContractError(f"{name} must be a finite positive number")
        for name in (
            "max_stdin_bytes",
            "max_stdout_line_bytes",
            "max_stdout_bytes",
            "max_stderr_bytes",
            "max_events",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ScriptContractError(f"{name} must be a positive integer")
        if self.max_stdout_line_bytes > self.max_stdout_bytes:
            raise ScriptContractError(
                "max_stdout_line_bytes must not exceed max_stdout_bytes"
            )


@dataclass(frozen=True, slots=True)
class ScriptSpec:
    """Immutable, server-owned declaration for one trusted installed script.

    ``argv``, ``cwd``, and ``env`` are exact values selected by the server
    operator.  No part of them is taken from ``RunConfig``.  ``env`` is an
    allowlist as well as the complete child environment: the parent's ambient
    environment is not inherited.

    This is process isolation for protocol/lifecycle control, **not an OS
    sandbox**.  The child has the same operating-system privileges as the
    server and must therefore be a trusted, reviewed, installed script.
    """

    script_id: str
    argv: tuple[str, ...]
    cwd: str
    env: tuple[tuple[str, str], ...] = ()
    limits: ScriptLimits = field(default_factory=ScriptLimits)

    def __post_init__(self) -> None:
        if type(self.script_id) is not str or not self.script_id.isidentifier():
            raise ScriptContractError("script_id must be a valid Python identifier")
        if type(self.argv) is not tuple or not self.argv:
            raise ScriptContractError("argv must be a non-empty tuple")
        if any(type(value) is not str or not value or "\x00" in value for value in self.argv):
            raise ScriptContractError("argv must contain non-empty NUL-free strings")
        if not PurePath(self.argv[0]).is_absolute():
            raise ScriptContractError("argv[0] must be an absolute executable path")
        if type(self.cwd) is not str or not PurePath(self.cwd).is_absolute():
            raise ScriptContractError("cwd must be an absolute path")
        if "\x00" in self.cwd:
            raise ScriptContractError("cwd must be NUL-free")
        if type(self.env) is not tuple:
            raise ScriptContractError("env must be a tuple of (name, value) pairs")
        names: set[str] = set()
        for item in self.env:
            if (
                type(item) is not tuple
                or len(item) != 2
                or any(type(value) is not str for value in item)
            ):
                raise ScriptContractError("env must contain string (name, value) pairs")
            name, value = item
            if not _ENV_NAME_RE.fullmatch(name) or "\x00" in value:
                raise ScriptContractError(f"invalid environment entry {name!r}")
            if name in names:
                raise ScriptContractError(f"duplicate environment name {name!r}")
            names.add(name)
        if not isinstance(self.limits, ScriptLimits):
            raise ScriptContractError("limits must be a ScriptLimits instance")

    def environment(self) -> dict[str, str]:
        """Return a detached child environment containing only allowlisted keys."""

        return dict(self.env)
