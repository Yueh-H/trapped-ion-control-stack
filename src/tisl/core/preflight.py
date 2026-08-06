"""提交前的 fail-closed 檢查。

原則：**在花掉儀器時間之前，先把能在本機發現的問題發現掉。**

每個檢查回傳一組 :class:`PreflightResult`。任何一個 ``critical`` 失敗，
``run_all`` 就 raise，執行不會開始。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from ..contracts import DeviceCapabilities, RunConfig
from .faults import Fault, FaultKind


@dataclass(frozen=True, slots=True)
class PreflightResult:
    check: str
    passed: bool
    critical: bool
    message: str = ""

    def to_dict(self) -> dict[str, object]:
        return {"check": self.check, "passed": self.passed, "critical": self.critical, "message": self.message}


@dataclass
class PreflightReport:
    results: list[PreflightResult] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(r.passed for r in self.results if r.critical)

    @property
    def failures(self) -> list[PreflightResult]:
        return [r for r in self.results if not r.passed]

    def to_dict(self) -> dict[str, object]:
        return {
            "passed": self.passed,
            "checks": [r.to_dict() for r in self.results],
        }


#: 單一 point 數上限。超過這個規模幾乎一定是設定打錯，而不是真的想跑。
MAX_POINTS = 1_000_000
#: 單次執行的 shot 總數上限。
MAX_TOTAL_SHOTS = 50_000_000

Check = Callable[[RunConfig, "DeviceCapabilities | None"], Sequence[PreflightResult]]


def _check_axes(cfg: RunConfig, _caps: DeviceCapabilities | None) -> list[PreflightResult]:
    out = [PreflightResult("axes_present", bool(cfg.axes), True, "" if cfg.axes else "no scan axis")]
    seen: set[tuple[str, str]] = set()
    dupes = [f"{a.block}.{a.param}" for a in cfg.axes if (a.block, a.param) in seen or seen.add((a.block, a.param))]
    out.append(
        PreflightResult(
            "axes_unique", not dupes, True, "" if not dupes else f"duplicate axes: {dupes}"
        )
    )
    return out


def _check_scale(cfg: RunConfig, _caps: DeviceCapabilities | None) -> list[PreflightResult]:
    points = cfg.total_points
    total_shots = points * cfg.shots
    return [
        PreflightResult(
            "point_budget",
            points <= MAX_POINTS,
            True,
            "" if points <= MAX_POINTS else f"{points} points exceeds cap {MAX_POINTS}",
        ),
        PreflightResult(
            "shot_budget",
            total_shots <= MAX_TOTAL_SHOTS,
            True,
            "" if total_shots <= MAX_TOTAL_SHOTS else f"{total_shots} shots exceeds cap {MAX_TOTAL_SHOTS}",
        ),
    ]


def _check_dimensionality(cfg: RunConfig, _caps: DeviceCapabilities | None) -> list[PreflightResult]:
    """N>2 維在這個平台上**沒有測試覆蓋**，所以它是警告而不是靜默允許。

    誠實優於方便：結構上支援不等於驗證過。
    """
    ok = cfg.dimensionality <= 2
    return [
        PreflightResult(
            "dimensionality_tested",
            ok,
            False,
            "" if ok else (
                f"{cfg.dimensionality}-D scan requested; only 1-D and 2-D are covered by tests. "
                "The point generator supports N-D structurally, but that is not the same as verified."
            ),
        )
    ]


def _check_admission(cfg: RunConfig, caps: DeviceCapabilities | None) -> list[PreflightResult]:
    if caps is None:
        return [PreflightResult("device_admission", True, False, "no device capability document supplied")]
    try:
        caps.admit(qubits=cfg.qubits)
    except Exception as exc:  # AdmissionError 或其子類
        return [PreflightResult("device_admission", False, True, str(exc))]
    return [PreflightResult("device_admission", True, True)]


def _check_seed_for_replay(cfg: RunConfig, _caps: DeviceCapabilities | None) -> list[PreflightResult]:
    ok = cfg.seed is not None
    return [
        PreflightResult(
            "seed_present",
            ok,
            False,
            "" if ok else "no seed set; this run will not be byte-reproducible",
        )
    ]


DEFAULT_CHECKS: tuple[Check, ...] = (
    _check_axes,
    _check_scale,
    _check_dimensionality,
    _check_admission,
    _check_seed_for_replay,
)


def run_all(cfg: RunConfig, caps: DeviceCapabilities | None = None, *,
            checks: Sequence[Check] = DEFAULT_CHECKS) -> PreflightReport:
    """跑完所有檢查。critical 失敗會 raise :class:`Fault`。"""
    report = PreflightReport()
    for check in checks:
        report.results.extend(check(cfg, caps))
    if not report.passed:
        blocking = [r for r in report.failures if r.critical]
        raise Fault(
            kind=FaultKind.CONFIG,
            user_message="Preflight blocked this run: " + "; ".join(r.message or r.check for r in blocking),
            suggested_action="Fix the configuration and resubmit. Nothing was sent to the device.",
            detail=repr([r.to_dict() for r in blocking]),
        )
    return report
