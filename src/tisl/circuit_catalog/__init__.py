"""Strict, GUI-neutral access to the bundled circuit scenario catalog.

The catalog is package data rather than Python string literals so the same exact
OpenQASM source can be shown in the desktop editor, submitted through the API,
and inspected from a wheel installation.  Loading is deliberately fail-closed:
the manifest must contain exactly the expected 28 source scenarios, every field
is checked, and the manifest/resource inventories must agree byte-for-byte on
which QASM files exist.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import PurePosixPath
from typing import Any

CATALOG_SCHEMA_VERSION = "tisl.circuit-catalog/v1"
EXPECTED_CATALOG_SIZE = 28

_DOCUMENT_KEYS = frozenset({"schema_version", "entries"})
_ENTRY_KEYS = frozenset({
    "preset_id",
    "label",
    "category",
    "resource",
    "reference_path",
    "n_qubits",
    "measured_qubits",
    "expected_states",
    "note",
})
_CATEGORIES = frozenset({
    "Baseline",
    "Single-qubit",
    "Two-qubit",
    "Algorithms",
    "Entanglement",
    "Multi-qubit",
    "Native primitives",
})
_ID_RE = re.compile(r"[a-z][a-z0-9_]*\Z")
_QUBIT_DECL_RE = re.compile(r"\bqubit\s*\[\s*(\d+)\s*\]\s+([A-Za-z_]\w*)\s*;", re.I)
_MEASURE_RE = re.compile(
    r"\bmeasure\s+([A-Za-z_]\w*)\[(\d+)\]\s*"
    r"(?:->\s*([A-Za-z_]\w*)\[(\d+)\]\s*)?;",
    re.I,
)


class CircuitCatalogError(ValueError):
    """The bundled manifest and QASM resource set are inconsistent or invalid."""


@dataclass(frozen=True, slots=True)
class CircuitCatalogEntry:
    """One immutable catalog scenario, independent of any GUI toolkit."""

    preset_id: str
    label: str
    category: str
    resource: str
    reference_path: str
    n_qubits: int
    measured_qubits: tuple[int, ...]
    expected_states: tuple[str, ...]
    note: str
    qasm: str


def _resource(root: Traversable, relative_path: str) -> Traversable:
    current = root
    for component in PurePosixPath(relative_path).parts:
        current = current.joinpath(component)
    return current


def _qasm_inventory(directory: Traversable, prefix: str = "qasm") -> set[str]:
    inventory: set[str] = set()
    if not directory.is_dir():
        raise CircuitCatalogError("packaged qasm resource directory is missing")
    for child in directory.iterdir():
        relative = f"{prefix}/{child.name}"
        if child.is_dir():
            inventory.update(_qasm_inventory(child, relative))
        elif child.is_file():
            if not child.name.endswith(".qasm"):
                raise CircuitCatalogError(
                    f"unexpected non-QASM resource in catalog tree: {relative}"
                )
            inventory.add(relative)
        else:
            raise CircuitCatalogError(f"unsupported packaged resource type: {relative}")
    return inventory


def _exact_keys(payload: dict[str, Any], expected: frozenset[str], context: str) -> None:
    actual = frozenset(payload)
    if actual != expected:
        missing = sorted(expected - actual)
        extra = sorted(actual - expected)
        raise CircuitCatalogError(
            f"{context} fields differ from the schema; missing={missing}, extra={extra}"
        )


def _required_text(payload: dict[str, Any], key: str, context: str) -> str:
    value = payload[key]
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise CircuitCatalogError(f"{context}.{key} must be a non-empty trimmed string")
    return value


def _safe_resource_path(value: str, *, prefix: str, context: str) -> str:
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or path.parts[0] != prefix
        or any(part in {"", ".", ".."} for part in path.parts)
        or path.suffix != ".qasm"
        or path.as_posix() != value
    ):
        raise CircuitCatalogError(
            f"{context} must be a canonical .qasm path below {prefix}/"
        )
    return value


def _integer_list(payload: dict[str, Any], key: str, context: str) -> tuple[int, ...]:
    value = payload[key]
    if not isinstance(value, list) or not value:
        raise CircuitCatalogError(f"{context}.{key} must be a non-empty JSON array")
    if any(isinstance(item, bool) or not isinstance(item, int) for item in value):
        raise CircuitCatalogError(f"{context}.{key} must contain only integers")
    result = tuple(value)
    if result != tuple(sorted(set(result))):
        raise CircuitCatalogError(f"{context}.{key} must be unique and ascending")
    return result


def _state_list(payload: dict[str, Any], width: int, context: str) -> tuple[str, ...]:
    value = payload["expected_states"]
    if not isinstance(value, list) or not value:
        raise CircuitCatalogError(f"{context}.expected_states must be a non-empty array")
    if any(
        not isinstance(state, str)
        or len(state) != width
        or set(state) - {"0", "1"}
        for state in value
    ):
        raise CircuitCatalogError(
            f"{context}.expected_states must contain {width}-bit binary strings"
        )
    result = tuple(value)
    if len(result) != len(set(result)):
        raise CircuitCatalogError(f"{context}.expected_states contains duplicates")
    return result


def _validate_qasm(
    qasm: str,
    *,
    n_qubits: int,
    measured_qubits: tuple[int, ...],
    context: str,
) -> None:
    if not qasm or not qasm.endswith("\n") or "\x00" in qasm:
        raise CircuitCatalogError(f"{context} must be non-empty UTF-8 text ending in newline")
    if "OPENQASM 3.0;" not in qasm or 'include "stdgates.inc";' not in qasm:
        raise CircuitCatalogError(f"{context} must be an OpenQASM 3 stdgates program")
    declarations = _QUBIT_DECL_RE.findall(qasm)
    if len(declarations) != 1 or int(declarations[0][0]) != n_qubits:
        raise CircuitCatalogError(
            f"{context} must declare exactly one {n_qubits}-qubit register"
        )
    register_name = declarations[0][1]
    measurements = tuple(
        int(match.group(2))
        for match in _MEASURE_RE.finditer(qasm)
        if match.group(1) == register_name
    )
    if measurements != measured_qubits:
        raise CircuitCatalogError(
            f"{context} measures {measurements}, manifest declares {measured_qubits}"
        )


def _load_catalog_document(
    document: object,
    root: Traversable,
) -> tuple[CircuitCatalogEntry, ...]:
    """Validate one decoded manifest against ``root``; exposed privately for tests."""

    if not isinstance(document, dict):
        raise CircuitCatalogError("catalog manifest must be a JSON object")
    _exact_keys(document, _DOCUMENT_KEYS, "catalog")
    if document["schema_version"] != CATALOG_SCHEMA_VERSION:
        raise CircuitCatalogError(
            f"catalog schema must be {CATALOG_SCHEMA_VERSION!r}"
        )
    raw_entries = document["entries"]
    if not isinstance(raw_entries, list) or len(raw_entries) != EXPECTED_CATALOG_SIZE:
        raise CircuitCatalogError(
            f"catalog must contain exactly {EXPECTED_CATALOG_SIZE} entries"
        )

    entries: list[CircuitCatalogEntry] = []
    for index, raw in enumerate(raw_entries):
        context = f"catalog.entries[{index}]"
        if not isinstance(raw, dict):
            raise CircuitCatalogError(f"{context} must be a JSON object")
        _exact_keys(raw, _ENTRY_KEYS, context)
        preset_id = _required_text(raw, "preset_id", context)
        if _ID_RE.fullmatch(preset_id) is None:
            raise CircuitCatalogError(f"{context}.preset_id is not a stable snake_case id")
        label = _required_text(raw, "label", context)
        category = _required_text(raw, "category", context)
        if category not in _CATEGORIES:
            raise CircuitCatalogError(f"{context}.category is not registered: {category!r}")
        resource = _safe_resource_path(
            _required_text(raw, "resource", context), prefix="qasm", context=f"{context}.resource"
        )
        reference_path = _safe_resource_path(
            _required_text(raw, "reference_path", context),
            prefix="scripts",
            context=f"{context}.reference_path",
        )
        n_qubits = raw["n_qubits"]
        if isinstance(n_qubits, bool) or not isinstance(n_qubits, int) or not 1 <= n_qubits <= 12:
            raise CircuitCatalogError(f"{context}.n_qubits must be an integer in 1..12")
        measured_qubits = _integer_list(raw, "measured_qubits", context)
        if measured_qubits[-1] >= n_qubits:
            raise CircuitCatalogError(f"{context}.measured_qubits exceeds n_qubits")
        expected_states = _state_list(raw, len(measured_qubits), context)
        note = _required_text(raw, "note", context)

        qasm_resource = _resource(root, resource)
        if not qasm_resource.is_file():
            raise CircuitCatalogError(f"catalog resource is missing: {resource}")
        try:
            qasm = qasm_resource.read_text(encoding="utf-8")
        except UnicodeError as exc:
            raise CircuitCatalogError(f"catalog resource is not UTF-8: {resource}") from exc
        _validate_qasm(
            qasm,
            n_qubits=n_qubits,
            measured_qubits=measured_qubits,
            context=resource,
        )
        entries.append(CircuitCatalogEntry(
            preset_id=preset_id,
            label=label,
            category=category,
            resource=resource,
            reference_path=reference_path,
            n_qubits=n_qubits,
            measured_qubits=measured_qubits,
            expected_states=expected_states,
            note=note,
            qasm=qasm,
        ))

    for field, values in (
        ("preset_id", [entry.preset_id for entry in entries]),
        ("label", [entry.label for entry in entries]),
        ("resource", [entry.resource for entry in entries]),
        ("reference_path", [entry.reference_path for entry in entries]),
    ):
        if len(values) != len(set(values)):
            raise CircuitCatalogError(f"catalog {field} values must be unique")

    packaged = _qasm_inventory(_resource(root, "qasm"))
    declared = {entry.resource for entry in entries}
    if packaged != declared:
        raise CircuitCatalogError(
            "catalog manifest/resource drift; "
            f"undeclared={sorted(packaged - declared)}, missing={sorted(declared - packaged)}"
        )
    return tuple(entries)


@lru_cache(maxsize=1)
def load_catalog() -> tuple[CircuitCatalogEntry, ...]:
    """Load and validate the immutable 28-entry packaged catalog."""

    root = files(__package__)
    manifest = root.joinpath("catalog.json")
    if not manifest.is_file():
        raise CircuitCatalogError("packaged catalog.json is missing")
    try:
        document = json.loads(manifest.read_text(encoding="utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CircuitCatalogError(f"packaged catalog.json is invalid: {exc}") from exc
    return _load_catalog_document(document, root)


def get_entry(preset_id: str) -> CircuitCatalogEntry:
    """Return one scenario by stable id, refusing unknown ids."""

    for entry in load_catalog():
        if entry.preset_id == preset_id:
            return entry
    raise CircuitCatalogError(
        f"unknown circuit catalog id {preset_id!r}; "
        f"available: {[entry.preset_id for entry in load_catalog()]}"
    )


__all__ = [
    "CATALOG_SCHEMA_VERSION",
    "EXPECTED_CATALOG_SIZE",
    "CircuitCatalogEntry",
    "CircuitCatalogError",
    "get_entry",
    "load_catalog",
]
