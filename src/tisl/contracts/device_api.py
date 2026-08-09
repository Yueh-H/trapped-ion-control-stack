"""Stable, JSON-safe contracts for clean-room control devices.

The contracts describe *what* may be called.  They never import a driver and
never name a Python module.  A composition root supplies driver factories to
the core registry explicitly.
"""

from __future__ import annotations

import enum
import math
import re
from dataclasses import dataclass, field
from typing import Any, TypeAlias, cast


JsonScalar: TypeAlias = None | bool | int | float | str
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")


class DeviceContractError(ValueError):
    """A device declaration or call violates its published contract."""


def _finite_float(value: int | float, *, path: str) -> float:
    try:
        number = float(value)
    except (OverflowError, ValueError) as exc:
        raise DeviceContractError(f"{path} must be a finite number") from exc
    if not math.isfinite(number):
        raise DeviceContractError(f"{path} must be finite")
    return number


def json_safe(value: Any, *, path: str = "value") -> JsonValue:
    """Return a detached JSON-safe value, or fail with a useful path.

    Tuples are intentionally normalised to lists.  Non-finite floats are
    rejected because strict JSON cannot represent them portably.
    """

    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DeviceContractError(f"{path} must not contain NaN or infinity")
        return value
    if isinstance(value, (list, tuple)):
        return [json_safe(item, path=f"{path}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, dict):
        out: dict[str, JsonValue] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise DeviceContractError(f"{path} has non-string key {key!r}")
            out[key] = json_safe(item, path=f"{path}.{key}")
        return out
    raise DeviceContractError(f"{path} contains non-JSON value {type(value).__name__}")


class DeviceTransport(enum.Enum):
    LOCAL = "local"
    REMOTE = "remote"
    SIMULATED = "simulated"


class ValueKind(enum.Enum):
    BOOL = "bool"
    INT = "int"
    FLOAT = "float"
    STRING = "string"
    JSON = "json"

    def validate(self, value: Any, *, path: str) -> JsonValue:
        if self is ValueKind.BOOL:
            if type(value) is not bool:
                raise DeviceContractError(f"{path} must be bool, got {type(value).__name__}")
            return value
        if self is ValueKind.INT:
            if type(value) is not int:
                raise DeviceContractError(f"{path} must be int, got {type(value).__name__}")
            return value
        if self is ValueKind.FLOAT:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise DeviceContractError(f"{path} must be float, got {type(value).__name__}")
            return _finite_float(value, path=path)
        if self is ValueKind.STRING:
            if not isinstance(value, str):
                raise DeviceContractError(f"{path} must be string, got {type(value).__name__}")
            return value
        return json_safe(value, path=path)


_SCHEMA_FIELDS = {
    "number": {"type", "minimum", "maximum", "exclusive_minimum"},
    "integer": {"type", "minimum", "maximum", "exclusive_minimum"},
    "array": {"type", "min_items", "max_items", "items", "sum_field", "sum_maximum"},
    "object": {"type", "required", "properties", "additional_properties"},
    "string": {"type"},
    "boolean": {"type"},
}


def _schema_number(value: JsonValue, *, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DeviceContractError(f"{path} must be a finite number")
    return _finite_float(value, path=path)


def _validate_schema_definition(schema: dict[str, JsonValue], *, path: str) -> None:
    schema_type = schema.get("type")
    if not isinstance(schema_type, str) or schema_type not in _SCHEMA_FIELDS:
        raise DeviceContractError(
            f"{path}.type must be one of {sorted(_SCHEMA_FIELDS)}, got {schema_type!r}"
        )
    unknown = sorted(set(schema) - _SCHEMA_FIELDS[schema_type])
    if unknown:
        raise DeviceContractError(f"{path} has unsupported fields {unknown}")
    for key in ("minimum", "maximum", "exclusive_minimum", "sum_maximum"):
        if key in schema:
            _schema_number(schema[key], path=f"{path}.{key}")
    for key in ("min_items", "max_items"):
        if key in schema:
            limit = schema[key]
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise DeviceContractError(f"{path}.{key} must be a non-negative integer")
    if schema_type == "array":
        items = schema.get("items")
        if not isinstance(items, dict):
            raise DeviceContractError(f"{path}.items must be an object schema")
        _validate_schema_definition(items, path=f"{path}.items")
        if ("sum_field" in schema) != ("sum_maximum" in schema):
            raise DeviceContractError(
                f"{path} sum_field and sum_maximum must be declared together"
            )
        if "sum_field" in schema and not isinstance(schema["sum_field"], str):
            raise DeviceContractError(f"{path}.sum_field must be a string")
    if schema_type == "object":
        required = schema.get("required", [])
        properties = schema.get("properties")
        additional = schema.get("additional_properties", False)
        if not isinstance(required, list) or any(not isinstance(item, str) for item in required):
            raise DeviceContractError(f"{path}.required must be an array of strings")
        required_names = cast(list[str], required)
        if not isinstance(properties, dict):
            raise DeviceContractError(f"{path}.properties must be an object")
        if type(additional) is not bool:
            raise DeviceContractError(f"{path}.additional_properties must be bool")
        unknown_required = sorted(set(required_names) - set(properties))
        if unknown_required:
            raise DeviceContractError(
                f"{path}.required names unknown properties {unknown_required}"
            )
        for key, child in properties.items():
            if not isinstance(child, dict):
                raise DeviceContractError(f"{path}.properties.{key} must be an object schema")
            _validate_schema_definition(child, path=f"{path}.properties.{key}")


def _validate_json_schema(
    value: JsonValue, schema: dict[str, JsonValue], *, path: str,
) -> None:
    schema_type = schema["type"]
    if schema_type in ("number", "integer"):
        if schema_type == "integer" and type(value) is not int:
            raise DeviceContractError(f"{path} must be integer")
        number = _schema_number(value, path=path)
        if "minimum" in schema and number < _schema_number(schema["minimum"], path=f"{path}.minimum"):
            raise DeviceContractError(f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and number > _schema_number(schema["maximum"], path=f"{path}.maximum"):
            raise DeviceContractError(f"{path} must be <= {schema['maximum']}")
        if "exclusive_minimum" in schema and number <= _schema_number(schema["exclusive_minimum"], path=f"{path}.exclusive_minimum"):
            raise DeviceContractError(f"{path} must be > {schema['exclusive_minimum']}")
        return
    if schema_type == "string":
        if not isinstance(value, str):
            raise DeviceContractError(f"{path} must be string")
        return
    if schema_type == "boolean":
        if type(value) is not bool:
            raise DeviceContractError(f"{path} must be boolean")
        return
    if schema_type == "array":
        if not isinstance(value, list):
            raise DeviceContractError(f"{path} must be array")
        if "min_items" in schema:
            minimum_items = schema["min_items"]
            assert isinstance(minimum_items, int) and not isinstance(minimum_items, bool)
            if len(value) < minimum_items:
                raise DeviceContractError(f"{path} needs at least {minimum_items} items")
        if "max_items" in schema:
            maximum_items = schema["max_items"]
            assert isinstance(maximum_items, int) and not isinstance(maximum_items, bool)
            if len(value) > maximum_items:
                raise DeviceContractError(f"{path} accepts at most {maximum_items} items")
        item_schema = schema["items"]
        assert isinstance(item_schema, dict)
        for index, item in enumerate(value):
            _validate_json_schema(item, item_schema, path=f"{path}[{index}]")
        if "sum_field" in schema:
            field = str(schema["sum_field"])
            total = 0.0
            for index, item in enumerate(value):
                if not isinstance(item, dict) or field not in item:
                    raise DeviceContractError(f"{path}[{index}] is missing sum field {field!r}")
                total += _schema_number(item[field], path=f"{path}[{index}].{field}")
            maximum_sum = _schema_number(schema["sum_maximum"], path=f"{path}.sum_maximum")
            if total > maximum_sum:
                raise DeviceContractError(
                    f"{path} summed {field}={total} exceeds {schema['sum_maximum']}"
                )
        return
    if not isinstance(value, dict):
        raise DeviceContractError(f"{path} must be object")
    properties = schema["properties"]
    required = schema.get("required", [])
    assert isinstance(properties, dict) and isinstance(required, list)
    property_schemas: dict[str, JsonValue] = properties
    required_names = cast(list[str], required)
    missing = sorted(set(required_names) - set(value))
    if missing:
        raise DeviceContractError(f"{path} is missing fields {missing}")
    unknown = sorted(set(value) - set(property_schemas))
    if unknown and not schema.get("additional_properties", False):
        raise DeviceContractError(f"{path} has unknown fields {unknown}")
    for key, item in value.items():
        child = property_schemas.get(key)
        if isinstance(child, dict):
            _validate_json_schema(item, child, path=f"{path}.{key}")


@dataclass(frozen=True, slots=True)
class DeviceParameterSpec:
    """One named parameter in a callable device method."""

    name: str
    kind: ValueKind
    required: bool = True
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    schema: dict[str, JsonValue] | None = None

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise DeviceContractError(f"parameter name {self.name!r} must be an identifier")
        for label, value in (("minimum", self.minimum), ("maximum", self.maximum)):
            if value is not None and not math.isfinite(value):
                raise DeviceContractError(f"parameter {self.name!r} {label} must be finite")
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise DeviceContractError(f"parameter {self.name!r} minimum exceeds maximum")
        if (self.minimum is not None or self.maximum is not None) and self.kind not in (
            ValueKind.INT, ValueKind.FLOAT,
        ):
            raise DeviceContractError(
                f"parameter {self.name!r} numeric bounds require int or float kind"
            )
        if self.schema is not None:
            if self.kind is not ValueKind.JSON:
                raise DeviceContractError(
                    f"parameter {self.name!r} schema requires json kind"
                )
            safe_schema = json_safe(self.schema, path=f"{self.name}.schema")
            if not isinstance(safe_schema, dict):
                raise DeviceContractError(f"parameter {self.name!r} schema must be an object")
            _validate_schema_definition(safe_schema, path=f"{self.name}.schema")
            object.__setattr__(self, "schema", safe_schema)

    def validate(self, value: Any, *, path: str) -> JsonValue:
        safe = self.kind.validate(value, path=path)
        if self.kind in (ValueKind.INT, ValueKind.FLOAT):
            assert isinstance(safe, (int, float)) and not isinstance(safe, bool)
            number = _finite_float(safe, path=path)
            if self.minimum is not None and number < self.minimum:
                raise DeviceContractError(f"{path} must be >= {self.minimum}, got {number}")
            if self.maximum is not None and number > self.maximum:
                raise DeviceContractError(f"{path} must be <= {self.maximum}, got {number}")
        if self.schema is not None:
            _validate_json_schema(safe, self.schema, path=path)
        return safe

    def to_dict(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "name": self.name, "kind": self.kind.value, "required": self.required,
        }
        if self.unit:
            payload["unit"] = self.unit
        if self.minimum is not None:
            payload["minimum"] = self.minimum
        if self.maximum is not None:
            payload["maximum"] = self.maximum
        if self.schema is not None:
            payload["schema"] = json_safe(self.schema)
        return payload


@dataclass(frozen=True, slots=True)
class DeviceMethodSpec:
    """Allowlisted method plus its keyword-oriented type schema."""

    name: str
    parameters: tuple[DeviceParameterSpec, ...] = ()
    returns: ValueKind = ValueKind.JSON
    summary: str = ""

    def __post_init__(self) -> None:
        if not self.name.isidentifier():
            raise DeviceContractError(f"method name {self.name!r} must be an identifier")
        names = [parameter.name for parameter in self.parameters]
        if len(names) != len(set(names)):
            raise DeviceContractError(f"method {self.name!r} has duplicate parameters {names}")
        optional_seen = False
        for parameter in self.parameters:
            optional_seen = optional_seen or not parameter.required
            if optional_seen and parameter.required:
                raise DeviceContractError(
                    f"method {self.name!r} places required parameter {parameter.name!r} after optional"
                )

    def bind(self, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, JsonValue]:
        if len(args) > len(self.parameters):
            raise DeviceContractError(
                f"method {self.name!r} accepts at most {len(self.parameters)} positional arguments"
            )
        bound: dict[str, Any] = {}
        for parameter, value in zip(self.parameters, args, strict=False):
            bound[parameter.name] = value
        for name, value in kwargs.items():
            if name in bound:
                raise DeviceContractError(f"method {self.name!r} got {name!r} more than once")
            bound[name] = value

        declared = {parameter.name: parameter for parameter in self.parameters}
        unexpected = sorted(set(bound) - set(declared))
        if unexpected:
            raise DeviceContractError(f"method {self.name!r} got unexpected parameters {unexpected}")
        missing = [
            parameter.name
            for parameter in self.parameters
            if parameter.required and parameter.name not in bound
        ]
        if missing:
            raise DeviceContractError(f"method {self.name!r} is missing required parameters {missing}")
        return {
            name: declared[name].validate(value, path=f"{self.name}.{name}")
            for name, value in bound.items()
        }

    def validate_result(self, value: Any) -> JsonValue:
        return self.returns.validate(value, path=f"{self.name}.result")

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "parameters": [parameter.to_dict() for parameter in self.parameters],
            "returns": self.returns.value,
            "summary": self.summary,
        }


@dataclass(frozen=True, slots=True)
class DeviceSpec:
    """A local, remote, or simulated device declaration.

    ``driver_id`` is an opaque key resolved only against explicitly injected
    factories.  It is deliberately not a module or class path.
    """

    device_id: str
    driver_id: str
    transport: DeviceTransport
    methods: tuple[DeviceMethodSpec, ...] = ()
    config: dict[str, Any] = field(default_factory=dict)
    summary: str = ""

    def __post_init__(self) -> None:
        for label, value in (("device_id", self.device_id), ("driver_id", self.driver_id)):
            if not _ID_RE.fullmatch(value):
                raise DeviceContractError(f"{label} {value!r} is not a valid registry identifier")
        names = [method.name for method in self.methods]
        if len(names) != len(set(names)):
            raise DeviceContractError(f"device {self.device_id!r} has duplicate methods {names}")
        object.__setattr__(self, "config", json_safe(self.config, path=f"{self.device_id}.config"))

    def method(self, name: str) -> DeviceMethodSpec:
        for method in self.methods:
            if method.name == name:
                return method
        raise DeviceContractError(
            f"device {self.device_id!r} does not declare method {name!r}; "
            f"allowed={sorted(method.name for method in self.methods)}"
        )

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "device_id": self.device_id,
            "driver_id": self.driver_id,
            "transport": self.transport.value,
            "methods": [method.to_dict() for method in self.methods],
            "config": json_safe(self.config),
            "summary": self.summary,
        }


@dataclass(frozen=True, slots=True)
class DeviceCallResult:
    device_id: str
    method: str
    value: JsonValue

    def to_dict(self) -> dict[str, JsonValue]:
        return {"device_id": self.device_id, "method": self.method, "value": json_safe(self.value)}
