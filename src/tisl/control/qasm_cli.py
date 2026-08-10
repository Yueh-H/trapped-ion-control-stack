"""Execute one supported OpenQASM program and emit a canonical result.

Examples::

    tisl-qasm bell.qasm
    tisl-qasm --adapter artiq_program --profile-id magic-reference bell.qasm
    cat bell.qasm | tisl-qasm --output-format result -

The bundled ``artiq_program`` lane is a clean-room software runtime.  Selecting
a physical backend still requires an installed hardware adapter and the
service-owned approval path; this CLI does not bypass that boundary.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from ..contracts.circuit import parse_qasm
from ..contracts.control_input import QASM_RUN_SCHEMA, QasmRunRequest
from .cli_common import (
    ControlCliError,
    execute_config,
    parse_qubits,
    read_bounded_text,
    reject_before_config,
    strict_json,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ControlCliError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    parser.add_argument("qasm", help="UTF-8 QASM file, or - for stdin")
    parser.add_argument("--adapter", default="artiq_program")
    parser.add_argument("--profile-id", default="magic-reference")
    parser.add_argument("--shots", type=int, default=100)
    parser.add_argument(
        "--qubits",
        help=(
            "comma-separated readout reservation; default: all declared; "
            "must include every measured qubit"
        ),
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--analysis", default="snapshot")
    parser.add_argument("--label", default="qasm-run")
    parser.add_argument(
        "--extras-json",
        default="{}",
        help="strict JSON object with non-connection adapter options",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        help="cooperative timeout for in-process lanes; hard bounds require isolation",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="persist the full raw-point artifact and auditable run record",
    )
    parser.add_argument(
        "--output-format",
        choices=("jsonl", "result"),
        default="jsonl",
    )
    return parser


def _request(args: argparse.Namespace, qasm: str) -> QasmRunRequest:
    circuit = parse_qasm(qasm)
    extras: Any = strict_json(args.extras_json)
    if type(extras) is not dict:
        raise ControlCliError("--extras-json must decode to an object")
    qubits = (
        parse_qubits(args.qubits) if args.qubits is not None else tuple(range(circuit.n_qubits))
    )
    return QasmRunRequest.from_dict(
        {
            "schema": QASM_RUN_SCHEMA,
            "qasm": qasm,
            "profile_id": args.profile_id,
            "adapter": args.adapter,
            "shots": args.shots,
            "qubits": list(qubits),
            "seed": args.seed,
            "analysis": args.analysis,
            "label": args.label,
            "extras": extras,
        }
    )


def main(argv: list[str] | None = None) -> int:
    output_format = "jsonl"
    try:
        args = _parser().parse_args(argv)
        output_format = args.output_format
        qasm = read_bounded_text(args.qasm, sys.stdin)
        request = _request(args, qasm)
        return execute_config(
            request.to_run_config(),
            output_format=output_format,
            timeout_s=args.timeout,
            output_dir=args.output_dir,
        )
    except (Exception, KeyboardInterrupt) as exc:
        return reject_before_config(exc, output_format=output_format)


if __name__ == "__main__":
    raise SystemExit(main())
