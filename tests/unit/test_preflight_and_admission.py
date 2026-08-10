import pytest

from tisl import registry
from tisl.analysis import get as get_fitter
from tisl.contracts import AdmissionError, ApprovalToken, DeviceCapabilities, RunConfig, ScanAxis
from tisl.core import Fault, FaultKind, Pipeline, run_all


def cfg(**kw) -> RunConfig:
    base = dict(
        profile_id="p", adapter="sim",
        axes=(ScanAxis("raman", "time", 0.0, 10.0, 20),),
        shots=100, seed=1,
    )
    base.update(kw)
    return RunConfig(**base)


def test_happy_path_passes():
    assert run_all(cfg()).passed is True


def test_point_budget_blocks_before_anything_is_submitted():
    with pytest.raises(Fault) as exc:
        run_all(cfg(axes=(ScanAxis("a", "b", 0.0, 1.0, 2_000_000),)))
    assert exc.value.kind is FaultKind.CONFIG
    assert "exceeds cap" in exc.value.user_message


def test_pipeline_emits_the_failed_preflight_report_before_terminalization() -> None:
    config = cfg(
        axes=(ScanAxis("a", "b", 0.0, 1.0, 2_000_000),),
        analysis="snapshot",
    )
    reports: list[dict[str, object]] = []
    result = Pipeline(
        registry.get("sim"),
        now=lambda: "20260810-070000",
        analyzer=get_fitter("snapshot"),
        analysis_version="test",
        source_commit="0" * 40,
        on_preflight=reports.append,
    ).run(config)

    assert result.terminal_state.value == "failed"
    assert len(reports) == 1
    assert reports[0]["passed"] is False
    point_budget = next(
        check
        for check in reports[0]["checks"]
        if check["check"] == "point_budget"
    )
    assert point_budget["passed"] is False
    assert point_budget["critical"] is True


def test_duplicate_axes_are_blocked():
    axes = (ScanAxis("raman", "time", 0, 1, 5), ScanAxis("raman", "time", 0, 2, 5))
    with pytest.raises(Fault, match="duplicate"):
        run_all(cfg(axes=axes))


def test_high_dimensional_scan_warns_but_does_not_block():
    """N>2 在這個平台上沒有測試覆蓋，所以是警告而不是靜默允許。

    誠實優於方便：結構上支援 ≠ 驗證過。
    """
    axes = tuple(ScanAxis(f"b{i}", "p", 0.0, 1.0, 3) for i in range(3))
    report = run_all(cfg(axes=axes, analysis="snapshot"))
    assert report.passed is True
    warn = [r for r in report.results if r.check == "dimensionality_tested"]
    assert warn and warn[0].passed is False and warn[0].critical is False
    assert "not the same as verified" in warn[0].message


def test_scalar_analysis_is_blocked_for_multi_axis_scan() -> None:
    axes = (
        ScanAxis("raman", "time", 0.0, 1.0, 2),
        ScanAxis("raman", "phase", -1.0, 1.0, 3),
    )
    with pytest.raises(Fault, match="scalar-x contract"):
        run_all(cfg(axes=axes, analysis="rabi"))

    report = run_all(cfg(axes=axes, analysis="snapshot"))
    assert report.passed is True


def test_missing_seed_is_a_warning_about_reproducibility():
    report = run_all(cfg(seed=None))
    seed_check = [r for r in report.results if r.check == "seed_present"][0]
    assert seed_check.passed is False and seed_check.critical is False


def test_admission_blocks_unaddressable_qubits():
    caps = DeviceCapabilities(device_id="demo", addressable_qubits=frozenset({0}),
                              measurable_qubits=frozenset({0}))
    with pytest.raises(Fault) as exc:
        run_all(cfg(qubits=(0, 1)), caps)
    assert "cannot address qubits [1]" in exc.value.user_message


def test_admission_refuses_unsupported_pairs():
    caps = DeviceCapabilities(device_id="demo", addressable_qubits=frozenset({0, 1}),
                              measurable_qubits=frozenset({0, 1}))
    with pytest.raises(AdmissionError, match="two-qubit"):
        caps.admit(qubits=(0, 1), pairs=((0, 1),))


def test_admission_has_no_boolean_variant():
    """``admit`` 只會 raise，不回傳 False——回傳值太容易被忽略。"""
    caps = DeviceCapabilities(device_id="d", addressable_qubits=frozenset({0}),
                              measurable_qubits=frozenset({0}))
    assert caps.admit(qubits=(0,)) is None


@pytest.mark.parametrize(
    "values",
    [
        {"device_id": ""},
        {"device_id": "d", "addressable_qubits": frozenset({True})},
        {
            "device_id": "d",
            "addressable_qubits": frozenset({0}),
            "measurable_qubits": frozenset({1}),
        },
        {
            "device_id": "d",
            "addressable_qubits": frozenset({0, 1}),
            "supported_pairs": frozenset({(1, 0)}),
        },
        {
            "device_id": "d",
            "addressable_qubits": frozenset({0, 1}),
            "supported_pairs": frozenset({(0, 2)}),
        },
        {"device_id": "d", "features": frozenset({""})},
    ],
)
def test_device_capabilities_strictly_validate_server_owned_document(values):
    with pytest.raises(AdmissionError):
        DeviceCapabilities(**values)


def test_device_capabilities_accept_canonical_subsets_and_pairs():
    caps = DeviceCapabilities(
        device_id="d",
        addressable_qubits=frozenset({0, 1}),
        measurable_qubits=frozenset({0}),
        supported_pairs=frozenset({(0, 1)}),
        features=frozenset({"single_tone"}),
    )

    assert caps.supported_pairs == frozenset({(0, 1)})


def test_approval_is_single_use_and_plan_bound():
    token = ApprovalToken(plan_sha256="a" * 64, granted_by="operator")
    with pytest.raises(AdmissionError, match="different plan"):
        token.consume("b" * 64)
    token.consume("a" * 64)
    with pytest.raises(AdmissionError, match="does not accumulate"):
        token.consume("a" * 64)
