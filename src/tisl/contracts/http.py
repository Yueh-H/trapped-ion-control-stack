"""Versioned HTTP identifiers shared by the service and independent clients."""

from __future__ import annotations


API_VERSION = "v1"
API_PREFIX = f"/api/{API_VERSION}"
PARAMETER_WORKSPACE_RESOURCE = "/parameters/workspace"
PARAMETER_WORKSPACE_PATH = f"{API_PREFIX}{PARAMETER_WORKSPACE_RESOURCE}"
#: ``GET /autocalibration/values`` returns at most this many records unless ``limit`` is given …
AUTOCAL_VALUES_LIMIT_DEFAULT = 50
#: … and never more than this many per request (there is no pagination cursor).
AUTOCAL_VALUES_LIMIT_MAX = 1000


__all__ = [
    "API_PREFIX",
    "API_VERSION",
    "AUTOCAL_VALUES_LIMIT_DEFAULT",
    "AUTOCAL_VALUES_LIMIT_MAX",
    "PARAMETER_WORKSPACE_PATH",
    "PARAMETER_WORKSPACE_RESOURCE",
]
