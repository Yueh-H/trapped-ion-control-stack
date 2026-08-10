"""`RunConfig` 從 dict 重建有三條獨立路徑，這裡把它們釘在一起。

三條路徑刻意不互相 import（`app` 是未信任 HTTP payload 的寬鬆入口、
`runs` 不想依賴 HTTP parser、`persistence` 要嚴格 canonical 驗證），
代價是同一份重建邏輯寫了三次。若 `RunConfig` 新增欄位而只改到其中
一處，「HTTP 提交的 run」與「重啟後回填的 run」會靜默分岔——
這個檔案讓那種漂移在單元測試層當場失敗。
"""

from __future__ import annotations

import json

import pytest

from tisl.contracts import RunConfig, ScanAxis
from tisl.service.app import _config_from_payload
from tisl.service.persistence import (
    ControlStoreError,
    _canonical_json,
    _validate_run_config,
)
from tisl.service.runs import _config_from_dict


def _full_config() -> RunConfig:
    return RunConfig(
        profile_id="reconstruction",
        adapter="sim",
        axes=(
            ScanAxis("raman", "time", 0.0, 6.0, 4),
            ScanAxis("detect", "duration", 10.0, 20.0, 2),
        ),
        shots=64,
        qubits=(0, 2),
        seed=20260809,
        analysis="linear",
        label="pin-three-paths",
        extras={"note": "unicode 標籤", "nested": {"k": [1, 2.5, True, None]}},
    )


def test_a_full_payload_reconstructs_identically_across_all_three_paths():
    config = _full_config()
    # 三條路徑的真實輸入都是 JSON decode 後的 dict（HTTP body、DB row、
    # 完整性驗證），所以先走一次 JSON round-trip 把 tuple 變成 list。
    payload = json.loads(json.dumps(config.to_dict()))

    via_http = _config_from_payload(payload)
    via_durable = _config_from_dict(payload)
    via_verify = _validate_run_config(payload, canonical=_canonical_json(payload))

    assert via_http == config
    assert via_durable == config
    assert via_verify == config
    assert via_http.sha256() == via_durable.sha256() == via_verify.sha256()


def test_http_and_durable_paths_agree_on_every_shared_default():
    """兩條寬鬆路徑各自維護 shots/qubits/analysis/label/extras 的預設值。"""

    payload = {
        "profile_id": "defaults",
        "adapter": "sim",
        "axes": [
            {"block": "raman", "param": "time", "start": 0.0, "stop": 1.0, "points": 2},
        ],
    }
    assert _config_from_payload(dict(payload)) == _config_from_dict(dict(payload))


def test_zero_axis_default_is_a_one_shot_snapshot_in_both_permissive_paths():
    payload = {
        "profile_id": "one-shot-default",
        "adapter": "sim",
        "axes": [],
    }

    via_http = _config_from_payload(dict(payload))
    via_durable = _config_from_dict(dict(payload))

    assert via_http == via_durable
    assert via_http.analysis == "snapshot"
    assert via_http.total_points == 1


def test_the_integrity_path_stays_strict_about_missing_fields():
    """嚴格路徑對缺欄位必須 fail-closed，不得跟著寬鬆路徑補預設值。"""

    payload = {
        "profile_id": "defaults",
        "adapter": "sim",
        "axes": [
            {"block": "raman", "param": "time", "start": 0.0, "stop": 1.0, "points": 2},
        ],
    }
    with pytest.raises(ControlStoreError):
        _validate_run_config(payload, canonical=_canonical_json(payload))


@pytest.mark.parametrize(
    "axes",
    [
        [],
        [
            {
                "block": "raman",
                "param": "amplitude",
                "explicit_values": [0.1, 0.4, 0.9],
            }
        ],
        [
            {
                "block": "raman",
                "param": "amplitude",
                "start": 0.1,
                "stop": 0.9,
                "points": 3,
                "explicit_values": [0.1, 0.4, 0.9],
            }
        ],
    ],
)
def test_zero_axis_and_explicit_axis_reconstruct_without_hash_drift(axes):
    payload = {
        "profile_id": "reconstruction",
        "adapter": "sim",
        "axes": axes,
        "shots": 64,
        "qubits": [0],
        "seed": 20260810,
        "analysis": "snapshot" if len(axes) != 1 else "linear",
        "label": "public-axis-shape",
        "extras": {},
    }
    via_http = _config_from_payload(payload)
    canonical = json.loads(json.dumps(via_http.to_dict()))
    via_durable = _config_from_dict(canonical)
    via_verify = _validate_run_config(
        canonical,
        canonical=_canonical_json(canonical),
    )

    assert via_http == via_durable == via_verify
    assert via_http.sha256() == via_durable.sha256() == via_verify.sha256()
    assert via_http.total_points == (1 if not axes else 3)
