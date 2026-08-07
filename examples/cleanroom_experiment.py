"""Run one ARTIQ-like experiment against the packaged MAGIC reference devices.

Usage from the repository root:

    PYTHONPATH=src python examples/cleanroom_experiment.py

The result is ideal/synthetic software evidence.  It is not hardware evidence
and does not use or import ARTIQ, DAX, or a vendor-private API.
"""

from __future__ import annotations

import json

from tisl.contracts import RunId, TerminalState
from tisl.core import Experiment, ExperimentRuntime
from tisl.service.devices import make_reference_registry


class MagicReferenceExperiment(Experiment):
    """A deterministic microwave pulse followed by synthetic detection."""

    def build(self) -> None:
        self.setattr_device("core")
        self.setattr_device("mw0", "microwave")
        self.setattr_device("detector0", "detector")

    def prepare(self) -> None:
        self.core.reset()
        self.microwave.set_frequency(value_mhz=100.0)
        self.microwave.set_amplitude(value=0.8)

    def run(self) -> None:
        self.microwave.pulse(duration_us=12.0)

    def analyze(self) -> dict[str, object]:
        return self.detector.sample(shots=200, seed=7).value


def main() -> int:
    runtime = ExperimentRuntime(
        make_reference_registry(),
        now=lambda: "20260806-120000",
    )
    result = runtime.execute(
        MagicReferenceExperiment(),
        run_id=RunId("20260806-120000-magic-reference-0000"),
    )
    print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if result.terminal_state is TerminalState.COMPLETED else 1


if __name__ == "__main__":
    raise SystemExit(main())
