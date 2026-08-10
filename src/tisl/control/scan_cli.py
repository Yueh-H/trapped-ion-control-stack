"""Execute a strict, adapter-neutral parameter-scan request.

Usage::

    tisl-scan scan-request.json
    cat scan-request.json | tisl-scan --output-format result -

The request schema is ``tisl.scan-run/v1``.  Connections, credentials,
executables, and device paths are deployment-owned; the typed schema has no
such fields and rejects their obvious encodings.  Reviewed adapters must never
interpret client option strings as operational connection or execution data.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from ..contracts.control_input import ScanRunRequest
from .cli_common import (
    ControlCliError,
    execute_config,
    read_bounded_text,
    reject_before_config,
    strict_json,
)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ControlCliError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    parser.add_argument("request", help="UTF-8 request JSON file, or - for stdin")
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


def main(argv: list[str] | None = None) -> int:
    output_format = "jsonl"
    try:
        args = _parser().parse_args(argv)
        output_format = args.output_format
        payload = strict_json(read_bounded_text(args.request, sys.stdin))
        request = ScanRunRequest.from_dict(payload)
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
