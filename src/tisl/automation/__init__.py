"""Registry-driven device automation profiles, compilation, and execution."""

from .engine import (
    ActionTrace,
    AutomationEngine,
    AutomationError,
    AutomationRunResult,
    block_catalog,
    compile_profile,
)
from .profile_store import PROFILE_DIR_ENV, ProfileStoreError, available, builtin, load

__all__ = [
    "PROFILE_DIR_ENV", "ActionTrace", "AutomationEngine", "AutomationError",
    "AutomationRunResult", "ProfileStoreError", "available", "block_catalog",
    "builtin", "compile_profile", "load",
]
