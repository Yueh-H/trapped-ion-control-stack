"""Repository-local wrapper for the production ``tisl-scan`` entry point.

From a source checkout::

    PYTHONPATH=src python3 examples/control_scripts/run_scan.py request.json
    cat request.json | PYTHONPATH=src python3 examples/control_scripts/run_scan.py -

The implementation and ``tisl.scan-run/v1`` contract live in
:mod:`tisl.control.scan_cli`; this wrapper contains no backend-specific code.
"""

from tisl.control.scan_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
