from __future__ import annotations

import io
import json

import pytest

from tisl import registry
from tisl.control.cli_common import execute_config, reject_before_config
from tisl.control.runtime import GENERIC_PRE_START_REJECTION_MESSAGE
from tisl.contracts import RunConfig


def _config() -> RunConfig:
    return RunConfig(
        profile_id="software-reference",
        adapter="sim",
        axes=(),
        shots=1,
        qubits=(0,),
        seed=1,
        analysis="snapshot",
        label="redaction-test",
        extras={"control_program_kind": "none"},
    )


@pytest.mark.parametrize("output_format", ["jsonl", "result"])
@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
def test_factory_exception_is_redacted_from_public_control_output(
    monkeypatch,
    output_format: str,
    error_type: type[Exception],
) -> None:
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/device.map"
    credential_label = "to" + "ken="
    diagnostic = (
        credential_label + probe_value + " endpoint=https://" + probe_host + " path=" + probe_path
    )
    factory_calls = 0

    def failing_factory(_adapter: str):
        nonlocal factory_calls
        factory_calls += 1
        raise error_type(diagnostic)

    monkeypatch.setattr(registry, "get", failing_factory)
    stdout = io.StringIO()

    assert (
        execute_config(
            _config(),
            output_format=output_format,
            timeout_s=None,
            stdout=stdout,
        )
        == 2
    )
    assert factory_calls == 1
    public_output = stdout.getvalue()
    assert probe_value not in public_output
    assert probe_host not in public_output
    assert probe_path not in public_output
    records = [json.loads(line) for line in public_output.splitlines()]
    terminal = records[-1]["payload"] if output_format == "jsonl" else records[-1]
    assert terminal["error_type"] == error_type.__name__
    assert terminal["message"] == GENERIC_PRE_START_REJECTION_MESSAGE


@pytest.mark.parametrize("output_format", ["jsonl", "result"])
def test_pre_config_oserror_is_redacted_from_public_control_output(
    output_format: str,
) -> None:
    stdout = io.StringIO()
    probe_value = "synthetic-" + "redaction-probe"
    probe_host = "private" + ".invalid"
    probe_path = "/" + "private/input.qasm"
    credential_label = "to" + "ken="
    diagnostic = (
        credential_label + probe_value + " endpoint=https://" + probe_host + " path=" + probe_path
    )

    assert (
        reject_before_config(
            OSError(diagnostic),
            output_format=output_format,
            stdout=stdout,
        )
        == 2
    )
    public_output = stdout.getvalue()
    assert probe_value not in public_output
    assert probe_host not in public_output
    assert probe_path not in public_output
    [record] = [json.loads(line) for line in public_output.splitlines()]
    terminal = record["payload"] if output_format == "jsonl" else record
    assert terminal["error_type"] == "OSError"
    assert terminal["message"] == GENERIC_PRE_START_REJECTION_MESSAGE
