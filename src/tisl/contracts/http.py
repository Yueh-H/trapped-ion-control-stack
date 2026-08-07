"""Versioned HTTP identifiers shared by the service and independent clients."""

from __future__ import annotations


API_VERSION = "v1"
API_PREFIX = f"/api/{API_VERSION}"
PARAMETER_WORKSPACE_RESOURCE = "/parameters/workspace"
PARAMETER_WORKSPACE_PATH = f"{API_PREFIX}{PARAMETER_WORKSPACE_RESOURCE}"


__all__ = [
    "API_PREFIX",
    "API_VERSION",
    "PARAMETER_WORKSPACE_PATH",
    "PARAMETER_WORKSPACE_RESOURCE",
]
