"""裝置設定檔的存取。**不需要 ARTIQ。**

守的是一句話：一份校正值必須是一個可以版本控管、可以 diff、
可以被 hash 進證據包的檔案，而不是一段 Python。
"""

import json

import pytest

from tisl.compiler import profile_store
from tisl.compiler import compile_qasm
from tisl.compiler.profiles import REFERENCE_PROFILES
from tisl.contracts.device import DeviceProfile


def write(directory, profile: DeviceProfile, *, filename: str | None = None) -> None:
    name = filename or f"{profile.device_id}.json"
    (directory / name).write_text(json.dumps(profile.to_dict()), encoding="utf-8")


@pytest.fixture()
def user_dir(tmp_path):
    return tmp_path / "profiles"


def make_user_profile(device_id: str = "my-lab-trap") -> DeviceProfile:
    payload = REFERENCE_PROFILES["raman"]().to_dict()
    payload["device_id"] = device_id
    return DeviceProfile.from_dict(payload)


# --- 內建 --------------------------------------------------------------------

def test_builtin_profiles_are_keyed_by_device_id():
    """``magic`` 是給人打字的捷徑，``magic-reference`` 才是進證據的東西。"""
    profiles = profile_store.builtin()
    assert set(profiles) == {
        "magic-reference", "raman-reference", "software-reference-8q",
    }


def test_builtin_profiles_are_available_without_any_files():
    """pip 安裝的環境沒有 repo 的 profiles/ 目錄，但參考值必須還在。"""
    assert profile_store.load("magic-reference").modality == "microwave_nearfield"
    assert profile_store.load("raman").device_id == "raman-reference"


def test_software_reference_8q_is_an_explicit_synthetic_extrapolation():
    profile = profile_store.load("software-reference-8q")

    assert profile_store.load("software-8q") == profile
    assert profile.n_qubits == 8
    assert [entry.qubit for entry in profile.qubits] == list(range(8))
    assert any("synthetic extrapolation" in note for note in profile.notes)
    assert any("not evidence" in note for note in profile.notes)

    qasm = "qubit[8] q; x q[7]; measure q[0]; measure q[7];"
    schedule = compile_qasm(qasm, profile)
    assert schedule.readout_qubits == (0, 7)


def test_the_generated_files_match_the_builtin_profiles():
    """profiles/*.json 是生成物；真相源是 tisl.compiler.profiles。

    兩者漂移的症狀是「我照著 JSON 改了卻沒有生效」。
    """
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    proc = subprocess.run([sys.executable, "tools/render_profiles.py", "--check"],
                          cwd=root, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


# --- 使用者目錄 ---------------------------------------------------------------

def test_a_user_directory_adds_profiles(user_dir):
    user_dir.mkdir()
    write(user_dir, make_user_profile())
    profiles = profile_store.available(directory=user_dir)
    assert "my-lab-trap" in profiles
    assert "raman-reference" in profiles, "使用者目錄不該取代內建的"


def test_a_user_profile_cannot_shadow_a_builtin_one(user_dir):
    """覆蓋規則會讓「這次跑的是哪一份」變成要看環境變數才知道。"""
    user_dir.mkdir()
    write(user_dir, REFERENCE_PROFILES["raman"]())
    with pytest.raises(profile_store.ProfileStoreError, match="Rename yours"):
        profile_store.available(directory=user_dir)


def test_the_file_name_must_match_the_device_id(user_dir):
    """複製一份檔案改了內容忘了改 id——很容易發生，而且很難查。"""
    user_dir.mkdir()
    write(user_dir, make_user_profile(), filename="something-else.json")
    with pytest.raises(profile_store.ProfileStoreError, match="file name and the device id"):
        profile_store.available(directory=user_dir)


def test_broken_json_names_the_file(user_dir):
    user_dir.mkdir()
    (user_dir / "bad.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(profile_store.ProfileStoreError, match="bad.json"):
        profile_store.available(directory=user_dir)


def test_a_missing_directory_is_named_not_silently_ignored(user_dir):
    with pytest.raises(profile_store.ProfileStoreError, match="does not exist"):
        profile_store.from_directory(user_dir)


def test_an_unknown_profile_lists_what_exists():
    with pytest.raises(profile_store.ProfileStoreError) as exc:
        profile_store.load("no-such-machine")
    assert "available" in str(exc.value) and "shorthands" in str(exc.value)


# --- hash 與摘要 --------------------------------------------------------------

def test_the_hash_is_of_the_content_not_the_name():
    """檔名會被重複使用，內容不會。"""
    base = make_user_profile()
    renamed = DeviceProfile.from_dict({**base.to_dict(), "device_id": "other-name"})
    tweaked = DeviceProfile.from_dict({
        **base.to_dict(), "globals": {**base.globals, "ms_detuning_khz": 6.0}})

    assert profile_store.sha256(base) != profile_store.sha256(renamed), "id 是內容的一部分"
    assert profile_store.sha256(base) != profile_store.sha256(tweaked), "校正值改了 hash 就要變"
    assert profile_store.sha256(base) == profile_store.sha256(make_user_profile())


def test_the_summary_leads_with_where_the_numbers_came_from():
    """前端顯示一份 profile，最該讓人看到的不是通道數。"""
    summary = profile_store.describe(profile_store.load("magic-reference"))
    assert summary["notes"], "profile 摘要必須帶著它的出處與限制"
    assert summary["laser_free_scope"] == "gates"
    assert len(summary["sha256"]) == 64
    assert summary["builtin"] is True
