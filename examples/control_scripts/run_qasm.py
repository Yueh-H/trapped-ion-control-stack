"""Repository-local wrapper for the production ``tisl-qasm`` entry point.

From a source checkout::

    PYTHONPATH=src python3 examples/control_scripts/run_qasm.py bell.qasm
    cat bell.qasm | PYTHONPATH=src python3 examples/control_scripts/run_qasm.py -

The implementation and contract live in :mod:`tisl.control.qasm_cli`; this
wrapper intentionally contains no second parser or execution pipeline.
"""

from tisl.control.qasm_cli import main


if __name__ == "__main__":
    raise SystemExit(main())
