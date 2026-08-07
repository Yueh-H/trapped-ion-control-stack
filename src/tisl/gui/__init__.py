"""Optional PyQt6 desktop client for the versioned TISL HTTP API.

Importing :mod:`tisl` or running the headless service never imports PyQt6.  The
GUI dependency is loaded only by ``tisl gui`` so lab servers can remain small
and display-free.
"""

from .api_client import API_PREFIX, ApiClient, ApiError, DEFAULT_API_URL

__all__ = ["API_PREFIX", "ApiClient", "ApiError", "DEFAULT_API_URL"]
