"""Automation profiles from bundled JSON plus an OCP extension directory."""

from __future__ import annotations

import json
import os
from importlib.resources import files
from pathlib import Path

from ..contracts.automation import AutomationContractError, AutomationProfile


PROFILE_DIR_ENV = "TISL_AUTOMATION_PROFILE_DIR"


class ProfileStoreError(ValueError):
    """An automation profile is missing, duplicated, or malformed."""


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ProfileStoreError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ProfileStoreError(f"non-finite JSON number {value!r} is not allowed")


def _decode(text: str, *, source: str) -> AutomationProfile:
    try:
        payload = json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
        if not isinstance(payload, dict):
            raise ProfileStoreError(f"{source}: profile root must be an object")
        return AutomationProfile.from_dict(payload)
    except ProfileStoreError:
        raise
    except json.JSONDecodeError as exc:
        raise ProfileStoreError(f"{source}: invalid JSON: {exc}") from exc
    except AutomationContractError as exc:
        raise ProfileStoreError(f"{source}: {exc}") from exc


def builtin() -> dict[str, AutomationProfile]:
    root = files("tisl.automation_profiles")
    result: dict[str, AutomationProfile] = {}
    for resource in sorted(root.iterdir(), key=lambda item: item.name):
        if not resource.name.endswith(".json"):
            continue
        profile = _decode(resource.read_text(encoding="utf-8"), source=resource.name)
        if profile.profile_id != resource.name.removesuffix(".json"):
            raise ProfileStoreError(
                f"{resource.name}: profile_id {profile.profile_id!r} must match the file name"
            )
        if profile.profile_id in result:
            raise ProfileStoreError(f"duplicate bundled profile {profile.profile_id!r}")
        result[profile.profile_id] = profile
    return result


def from_directory(path: str | Path) -> dict[str, AutomationProfile]:
    directory = Path(path)
    if not directory.is_dir():
        raise ProfileStoreError(f"automation profile directory {directory} does not exist")
    result: dict[str, AutomationProfile] = {}
    for path_item in sorted(directory.glob("*.json")):
        profile = _decode(path_item.read_text(encoding="utf-8"), source=str(path_item))
        if profile.profile_id != path_item.stem:
            raise ProfileStoreError(
                f"{path_item.name}: profile_id {profile.profile_id!r} must match the file name"
            )
        if profile.profile_id in result:
            raise ProfileStoreError(f"duplicate automation profile {profile.profile_id!r}")
        result[profile.profile_id] = profile
    return result


def available(*, directory: str | Path | None = None) -> dict[str, AutomationProfile]:
    result = builtin()
    target = directory if directory is not None else os.environ.get(PROFILE_DIR_ENV)
    if not target:
        return result
    for profile_id, profile in from_directory(target).items():
        if profile_id in result:
            raise ProfileStoreError(
                f"automation profile {profile_id!r} exists in bundled data and {target}; "
                "silent shadowing would make plan identity environment-dependent"
            )
        result[profile_id] = profile
    return result


def load(profile_id: str, *, directory: str | Path | None = None) -> AutomationProfile:
    try:
        return available(directory=directory)[profile_id]
    except KeyError:
        raise ProfileStoreError(
            f"unknown automation profile {profile_id!r}; available={sorted(available(directory=directory))}"
        ) from None


__all__ = ["PROFILE_DIR_ENV", "ProfileStoreError", "available", "builtin", "from_directory", "load"]
