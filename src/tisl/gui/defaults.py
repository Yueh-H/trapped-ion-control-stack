"""GUI-neutral default documents shared by independent workspaces."""

from __future__ import annotations

DEFAULT_QASM = (
    "qubit[2] q;\n"
    "rx(pi) q[0];\n"
    "cx q[0], q[1];\n"
    "measure q[0];\n"
    "measure q[1];\n"
)

__all__ = ["DEFAULT_QASM"]
