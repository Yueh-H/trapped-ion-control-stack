"""D5 — add an adapter without changing the orchestration core."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from tisl import registry  # noqa: E402
from tisl.adapters.reference_awg import (  # noqa: E402
    DEVICE_CAPABILITIES,
    PARAMETER_CODES,
    PARAMETER_DISPATCH,
    ReferenceAwgAdapter,
    validate_parameter_dispatch,
)
from tisl.analysis import get as get_fitter  # noqa: E402
from tisl.contracts import AdmissionError, RunConfig, ScanAxis, TerminalState  # noqa: E402
from tisl.core import Pipeline  # noqa: E402
from tisl.registry import RegistryError  # noqa: E402


CFG = RunConfig(
    profile_id="demo-awg-reference",
    adapter="reference_awg",
    axes=(ScanAxis("logical:awg", "amplitude", 0.0, 1.0, 9),),
    shots=64,
    qubits=(0,),
    seed=20260807,
    analysis="rabi",
    label="demo5",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="directory for d05-extension-report.json")
    return parser.parse_args()


def write_json(path: Path, payload: Any) -> None:
    path.write_text(
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False),
        encoding="utf-8",
    )


def rejected(label: str, operation: Callable[[], None], error: type[Exception]) -> dict[str, Any]:
    try:
        operation()
    except error as exc:
        return {"detected": True, "error": type(exc).__name__, "message": str(exc)}
    raise AssertionError(f"{label} was not rejected")


def main() -> int:
    args = parse_args()
    out = args.out or Path(tempfile.mkdtemp(prefix="tisl-d05-"))
    out.mkdir(parents=True, exist_ok=True)

    descriptors = registry.all_descriptors(refresh=True)
    descriptor = descriptors.get("reference_awg")
    if descriptor is None:
        raise AssertionError("registry did not auto-discover reference_awg")
    registry_source = Path(registry.__file__).read_text(encoding="utf-8")
    registry_mentions_backend = "reference_awg" in registry_source
    if registry_mentions_backend:
        raise AssertionError("reference_awg was manually wired into the registry core")

    adapter = registry.get("reference_awg")
    adapter.set_parameter("logical:awg.frequency_hz", 8_600_000_000.0)
    adapter.set_parameter("logical:awg.amplitude", 0.42)
    dispatched_parameter_state = adapter.parameter_state
    if dispatched_parameter_state != {
        "logical:awg.frequency_hz": 8_600_000_000.0,
        "logical:awg.amplitude": 0.42,
    }:
        raise AssertionError("reference_awg parameter dispatch did not reach its call targets")

    result = Pipeline(
        adapter,
        now=lambda: "20260807-050000",
        analyzer=get_fitter("rabi"),
        analysis_version="1.0.0",
        source_commit="demo-d05",
        capabilities=DEVICE_CAPABILITIES,
    ).run(CFG)
    if result.terminal_state is not TerminalState.COMPLETED:
        raise AssertionError(f"reference adapter run ended {result.terminal_state.value}")

    failures = {
        "duplicate_param_code": rejected(
            "duplicate parameter code",
            lambda: validate_parameter_dispatch(
                (("frequency_hz", 0), ("amplitude", 0)),
                PARAMETER_DISPATCH,
                owner=ReferenceAwgAdapter,
            ),
            RegistryError,
        ),
        "unsupported_capability": rejected(
            "unsupported capability",
            lambda: DEVICE_CAPABILITIES.admit(
                qubits=(0,), features=("segmented_waveform",)
            ),
            AdmissionError,
        ),
        "missing_dispatch_branch": rejected(
            "missing dispatch branch",
            lambda: validate_parameter_dispatch(
                PARAMETER_CODES,
                {"frequency_hz": "set_frequency_hz"},
                owner=ReferenceAwgAdapter,
            ),
            RegistryError,
        ),
    }
    evidence = result.evidence.to_dict()
    if not evidence["does_not_prove"] or evidence["hardware_claim_eligible"]:
        raise AssertionError("synthetic evidence boundary was not preserved")

    report = {
        "demo": "D5",
        "extension": {
            "module": descriptor.make.__module__,
            "auto_discovered": descriptor.backend_id in registry.backend_ids(),
            "registry_core_mentions_backend": registry_mentions_backend,
            "core_registration_edit_required": registry_mentions_backend,
            "zero_edit_ci_contract": (
                "tests/architecture/test_extensibility.py::"
                "test_adding_a_lane_modifies_zero_existing_files"
            ),
            "parameter_codes": dict(PARAMETER_CODES),
            "dispatch_branches": sorted(PARAMETER_DISPATCH),
            "dispatched_parameter_state": dispatched_parameter_state,
        },
        "shared_pipeline": {
            "terminal_state": result.terminal_state.value,
            "completed_points": result.completed_points,
            "total_points": result.total_points,
        },
        "failure_injections": failures,
        "claim_level": evidence["claim_level"],
        "synthetic": evidence["synthetic"],
        "hardware_claim_eligible": evidence["hardware_claim_eligible"],
        "does_not_prove": evidence["does_not_prove"],
    }
    artifact = out / "d05-extension-report.json"
    write_json(artifact, report)

    print(f"backend ids                    : {registry.backend_ids()}")
    print(f"auto-discovered reference_awg  : {report['extension']['auto_discovered']}")
    print(f"registry core edit required    : {report['extension']['core_registration_edit_required']}")
    print(f"shared pipeline terminal       : {result.terminal_state.value}")
    for name, row in failures.items():
        print(f"rejected {name:<24}: {row['detected']}")
    print("boundary                       : synthetic; no physical/electrical claim")
    print(f"ARTIFACT: {artifact}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
