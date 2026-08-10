"""Dependency-free public projection for unexpected exception messages."""

from __future__ import annotations


GENERIC_PRE_START_REJECTION_MESSAGE = (
    "Control request was rejected before execution; inspect trusted diagnostics."
)
GENERIC_INTERNAL_ERROR_MESSAGE = "Internal error; inspect trusted diagnostics."
MAX_PUBLIC_ERROR_MESSAGE_LENGTH = 2_048


def public_exception_message(
    exc: BaseException,
    *,
    safe_types: tuple[type[BaseException], ...] = (),
    fallback: str = GENERIC_INTERNAL_ERROR_MESSAGE,
) -> str:
    """Return a bounded message only for explicitly trusted exception types."""

    if isinstance(exc, safe_types):
        message = str(exc).strip()
        if message:
            return message[:MAX_PUBLIC_ERROR_MESSAGE_LENGTH]
    return fallback


__all__ = [
    "GENERIC_INTERNAL_ERROR_MESSAGE",
    "GENERIC_PRE_START_REJECTION_MESSAGE",
    "MAX_PUBLIC_ERROR_MESSAGE_LENGTH",
    "public_exception_message",
]
