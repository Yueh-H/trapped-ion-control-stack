"""裝置設定檔的存取：內建參考值 + 使用者自己的檔案。

## 為什麼需要這一層

在這之前，能用的 profile 只有寫死在 :mod:`tisl.compiler.profiles` 裡的兩個
參考值。那對 demo 夠用，對「接上一台真的機器」完全不夠——一份校正值必須
**是一個可以版本控管、可以 diff、可以被 hash 進證據包的檔案**，
而不是一段 Python。

## 兩個來源，不會互相覆蓋

``builtin()``
    :mod:`tisl.compiler.profiles` 產生的參考設定。永遠可用，即使是
    pip 安裝的環境。它們是**範本與對照組**，不是任何機器的校正值。

``from_directory(path)``
    使用者的 JSON。目錄由 ``TISL_PROFILE_DIR`` 指定，
    或呼叫端明說。

id 撞名時**拒絕**，不做「使用者的覆蓋內建的」。覆蓋規則看起來很方便，
但它讓「這次跑的 magic-reference 是哪一份」變成一個要看環境變數才知道的問題。

## hash

:func:`sha256` 算的是 profile **內容**的 hash，不是檔名也不是 id。
證據包要能回答「跑的時候用的是哪一組校正值」——檔名會重複使用，內容不會。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from ..contracts.device import DeviceProfile
from ..contracts.evidence import sha256_of
from .profiles import REFERENCE_PROFILES

#: 使用者 profile 目錄的環境變數。沒設就只有內建的。
PROFILE_DIR_ENV = "TISL_PROFILE_DIR"


class ProfileStoreError(ValueError):
    """profile 找不到、重複，或內容不合法。"""


def builtin() -> dict[str, DeviceProfile]:
    """內建參考設定。key 是 ``device_id``，不是那個簡稱。

    用 ``device_id`` 當 key 是刻意的：``"magic"`` 是給人打字的捷徑，
    ``"magic-reference"`` 才是會被寫進證據的東西。兩者混用會讓
    「這份證據是哪個 profile 產生的」多一層要翻譯的東西。
    """
    profiles = {}
    for make in REFERENCE_PROFILES.values():
        profile = make()
        profiles[profile.device_id] = profile
    return profiles


def from_directory(path: str | Path) -> dict[str, DeviceProfile]:
    """讀一個目錄底下所有 ``*.json``。

    檔名不決定 id——``device_id`` 才是。檔名與 id 不一致時**拒絕**：
    那是一個很容易發生、而且很難查的錯（複製一份檔案改了內容忘了改 id）。
    """
    directory = Path(path)
    if not directory.is_dir():
        raise ProfileStoreError(f"profile directory {directory} does not exist")

    found: dict[str, DeviceProfile] = {}
    for file in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ProfileStoreError(f"{file}: not valid JSON: {exc}") from exc
        profile = DeviceProfile.from_dict(payload)
        if profile.device_id != file.stem:
            raise ProfileStoreError(
                f"{file.name} declares device_id {profile.device_id!r}. "
                "The file name and the device id must match, so that a profile can be "
                "found by the name that appears in the evidence."
            )
        if profile.device_id in found:
            raise ProfileStoreError(f"duplicate device_id {profile.device_id!r} in {directory}")
        found[profile.device_id] = profile
    return found


def available(*, directory: str | Path | None = None) -> dict[str, DeviceProfile]:
    """內建 + 使用者目錄。撞名就 raise，不靜默覆蓋。"""
    profiles = builtin()
    target = directory if directory is not None else os.environ.get(PROFILE_DIR_ENV)
    if not target:
        return profiles

    for device_id, profile in from_directory(target).items():
        if device_id in profiles:
            raise ProfileStoreError(
                f"{device_id!r} exists both as a built-in reference profile and in {target}. "
                "Rename yours — silently shadowing a reference profile would make "
                "'which calibration produced this evidence' depend on an environment variable."
            )
        profiles[device_id] = profile
    return profiles


def load(profile_id: str, *, directory: str | Path | None = None) -> DeviceProfile:
    """依 ``device_id`` 取一份。也接受 ``REFERENCE_PROFILES`` 的簡稱。"""
    if profile_id in REFERENCE_PROFILES:
        return REFERENCE_PROFILES[profile_id]()
    profiles = available(directory=directory)
    try:
        return profiles[profile_id]
    except KeyError:
        raise ProfileStoreError(
            f"unknown profile {profile_id!r}; available: {sorted(profiles)} "
            f"(shorthands: {sorted(REFERENCE_PROFILES)})"
        ) from None


def sha256(profile: DeviceProfile) -> str:
    """profile **內容**的 hash。檔名會被重複使用，內容不會。"""
    return sha256_of(profile.to_dict())


def describe(profile: DeviceProfile) -> dict[str, object]:
    """給 API 用的摘要。刻意包含 ``sha256`` 與 ``notes``——

    前端顯示一份 profile 時，最該讓人看到的不是通道數，
    是「這些數字從哪來、不能拿來宣稱什麼」。
    """
    return {
        "device_id": profile.device_id,
        "modality": profile.modality,
        "addressing": profile.addressing,
        "laser_free_scope": profile.laser_free_scope,
        "n_qubits": profile.n_qubits,
        "channels": [
            {"name": c.name, "role": c.role, "carrier_hz": c.carrier_hz} for c in profile.channels
        ],
        "globals": dict(sorted(profile.globals.items())),
        "notes": list(profile.notes),
        "sha256": sha256(profile),
        "builtin": profile.device_id in builtin(),
    }
