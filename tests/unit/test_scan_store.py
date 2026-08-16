"""存起來的掃描設定。**不需要 ARTIQ。**

一份掃描設定就是一份提交用的文件；載入它等於把表單填好，
不是另一條執行路徑。這個檔案守的就是那件事。
"""

import json

import pytest

from tisl import registry, scan_store
from tisl.analysis import names as analysis_names
from tisl.contracts import RunConfig, ScanAxis
from tisl.simulation import experiment_catalog


@pytest.fixture()
def user_dir(tmp_path):
    return tmp_path / "scans"


EXAMPLE = {
    "id": "41_my_scan", "title": "我的掃描", "adapter": "sim",
    "axes": [{"block": "raman", "param": "time", "start": 0, "stop": 12, "points": 5}],
}


def write(directory, document, *, filename=None):
    directory.mkdir(exist_ok=True)
    (directory / (filename or f"{document['id']}.json")).write_text(
        json.dumps(document), encoding="utf-8")


# --- 內建範例 ----------------------------------------------------------------

def test_the_builtin_examples_all_name_a_lane_that_exists():
    """一個指向不存在 lane 的範例，會在使用者第一次點它時才爆炸。"""
    known = set(registry.backend_ids())
    for scan_id, scan in scan_store.builtin().items():
        assert scan["adapter"] in known, f"{scan_id} -> {scan['adapter']}"


def test_every_builtin_example_becomes_a_valid_run_config():
    """載入一個設定＝把表單填好。如果它組不出 RunConfig，那它就不是設定。"""
    for scan_id, scan in scan_store.builtin().items():
        axes = tuple(ScanAxis(block=a["block"], param=a["param"], start=float(a["start"]),
                              stop=float(a["stop"]), points=int(a["points"]))
                     for a in scan["axes"])
        extras = dict(scan.get("extras", {}))
        if scan.get("qasm"):
            extras.update({"qasm": scan["qasm"], "profile": scan["profile"]})
            if scan.get("sequence"):
                extras["sequence"] = scan["sequence"]
        cfg = RunConfig(profile_id=scan_id, adapter=scan["adapter"], axes=axes,
                        shots=scan.get("shots", 100), seed=scan.get("seed"),
                        analysis=scan.get("analysis", "rabi"), extras=extras)
        assert cfg.total_points > 0


def test_examples_that_need_a_circuit_carry_both_circuit_and_profile():
    for scan_id, scan in scan_store.builtin().items():
        if scan["adapter"] == "artiq_program":
            assert scan.get("qasm"), scan_id
            assert scan.get("profile"), scan_id


def test_there_is_at_least_one_example_per_shipped_lane():
    """範例的用途是示範平台真的做得到的事。少一條 lane 就少一個入口。"""
    covered = {scan["adapter"] for scan in scan_store.builtin().values()}
    assert {"sim", "artiq_sim", "artiq_program", "fake_hardware"} <= covered


def test_at_least_one_example_is_two_dimensional():
    assert any(len(scan["axes"]) == 2 for scan in scan_store.builtin().values())


def test_two_qubit_parity_profile_uses_one_closed_32_interval_phase_cycle():
    scan = scan_store.load(scan_store.PARITY_PHASE_SCAN_ID)

    assert scan["adapter"] == "artiq_program"
    assert scan["analysis"] == "parity_phase"
    assert scan["qubits"] == [0, 1]
    assert "h q[0]" in scan["qasm"]
    assert "cx q[0], q[1]" in scan["qasm"]
    assert scan["axes"] == [{
        "block": "gate:rz",
        "param": "phase_turns",
        "start": 0.0,
        "stop": 1.0,
        "points": scan_store.PARITY_PHASE_POINT_COUNT,
    }]
    axis = ScanAxis.from_dict(scan["axes"][0])
    assert len(axis.values()) == 33
    assert axis.values()[0] == 0.0
    assert axis.values()[-1] == 1.0
    assert axis.values()[1] - axis.values()[0] == pytest.approx(1 / 32)


def test_physics_profiles_reference_registered_models_and_analyses():
    known_models = {item["model_id"] for item in experiment_catalog()}
    known_analyses = set(analysis_names())
    physics_profiles = [
        scan for scan in scan_store.builtin().values()
        if scan.get("extras", {}).get("experiment_model")
    ]
    assert len(physics_profiles) >= 7
    for scan in physics_profiles:
        assert scan["analysis"] in known_analyses
        assert scan["extras"]["experiment_model"] in known_models
        assert scan.get("category")
        assert scan.get("tags")


# --- 使用者目錄 ---------------------------------------------------------------

def test_a_user_directory_adds_scans(user_dir):
    write(user_dir, EXAMPLE)
    scans = scan_store.available(directory=user_dir)
    assert "41_my_scan" in scans
    assert scans["41_my_scan"]["origin"].startswith("file:")
    assert "01_rabi_time_sim" in scans, "使用者目錄不該取代內建的"


def test_a_user_scan_cannot_shadow_a_builtin_one(user_dir):
    write(user_dir, {**EXAMPLE, "id": "01_rabi_time_sim"}, filename="01_rabi_time_sim.json")
    with pytest.raises(scan_store.ScanStoreError, match="rename yours"):
        scan_store.available(directory=user_dir)


def test_the_file_name_must_match_the_id(user_dir):
    write(user_dir, EXAMPLE, filename="something-else.json")
    with pytest.raises(scan_store.ScanStoreError, match="file name and the id"):
        scan_store.available(directory=user_dir)


def test_a_scan_without_axes_is_refused(user_dir):
    write(user_dir, {**EXAMPLE, "axes": []})
    with pytest.raises(scan_store.ScanStoreError, match="missing"):
        scan_store.available(directory=user_dir)


def test_an_axis_missing_a_field_is_refused(user_dir):
    write(user_dir, {**EXAMPLE, "axes": [{"block": "raman", "param": "time"}]})
    with pytest.raises(scan_store.ScanStoreError, match="axis 0 is missing"):
        scan_store.available(directory=user_dir)


def test_an_unknown_scan_lists_what_exists():
    with pytest.raises(scan_store.ScanStoreError) as exc:
        scan_store.load("no-such-scan")
    assert "available" in str(exc.value)
