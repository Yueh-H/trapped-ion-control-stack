"""Explicit, fail-closed registration for clean-room control devices."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from typing import Any

from ..contracts.device_api import (
    DeviceCallResult,
    DeviceContractError,
    DeviceSpec,
    DeviceTransport,
    JsonValue,
)


DeviceFactory = Callable[[DeviceSpec], object]


class DeviceRegistryError(RuntimeError):
    """A registration, alias, driver, or method cannot be resolved safely."""


class BoundDevice:
    """A driver proxy that exposes only methods declared by ``DeviceSpec``."""

    def __init__(
        self,
        spec: DeviceSpec,
        driver: object,
        lock: threading.RLock,
        quarantine_check: Callable[[], None],
    ) -> None:
        self._spec = spec
        self._driver = driver
        self._lock = lock
        self._quarantine_check = quarantine_check

    @property
    def device_id(self) -> str:
        return self._spec.device_id

    @property
    def spec(self) -> DeviceSpec:
        return self._spec

    def call(self, method_name: str, *args: Any, **kwargs: Any) -> DeviceCallResult:
        self._quarantine_check()
        try:
            method = self._spec.method(method_name)
            bound = method.bind(args, kwargs)
        except DeviceContractError as exc:
            raise DeviceRegistryError(str(exc)) from exc

        implementation = getattr(self._driver, method_name, None)
        if not callable(implementation):
            raise DeviceRegistryError(
                f"driver {self._spec.driver_id!r} does not implement declared method {method_name!r}"
            )
        try:
            with self._lock:
                # Re-check after waiting: the resource may have been quarantined
                # while this caller was queued behind an indeterminate action.
                self._quarantine_check()
                value = implementation(**bound)
                safe_value = method.validate_result(value)
        except DeviceContractError as exc:
            raise DeviceRegistryError(str(exc)) from exc
        except Exception as exc:
            raise DeviceRegistryError(
                f"device {self.device_id!r} method {method_name!r} failed: {exc}"
            ) from exc
        return DeviceCallResult(device_id=self.device_id, method=method_name, value=safe_value)

    def describe(self) -> dict[str, JsonValue]:
        return self._spec.to_dict()

    def __getattr__(self, name: str) -> Callable[..., DeviceCallResult]:
        try:
            self._spec.method(name)
        except DeviceContractError as exc:
            raise AttributeError(name) from exc

        def invoke(*args: Any, **kwargs: Any) -> DeviceCallResult:
            return self.call(name, *args, **kwargs)

        return invoke


class DeviceRegistry:
    """Device declarations resolved only through explicitly supplied factories."""

    def __init__(self, factories: Mapping[str, DeviceFactory] | None = None) -> None:
        self._factories: dict[str, DeviceFactory] = {}
        self._specs: dict[str, DeviceSpec] = {}
        self._aliases: dict[str, str] = {}
        self._instances: dict[str, BoundDevice] = {}
        self._locks: dict[str, threading.RLock] = {}
        self._resource_group_locks: dict[str, threading.RLock] = {}
        self._resource_groups: dict[str, str] = {}
        self._quarantined_groups: dict[str, str] = {}
        self._registry_lock = threading.RLock()
        for driver_id, factory in (factories or {}).items():
            self.register_driver(driver_id, factory)

    def register_driver(self, driver_id: str, factory: DeviceFactory) -> None:
        if driver_id in self._factories:
            raise DeviceRegistryError(f"duplicate driver id {driver_id!r}")
        if not driver_id or not callable(factory):
            raise DeviceRegistryError("driver registration needs a non-empty id and callable factory")
        self._factories[driver_id] = factory

    def register(self, spec: DeviceSpec) -> None:
        self._ensure_name_available(spec.device_id)
        if spec.driver_id not in self._factories:
            raise DeviceRegistryError(
                f"unknown driver {spec.driver_id!r}; registered={sorted(self._factories)}"
            )
        resource_group = spec.config.get("resource_group", spec.device_id)
        if not isinstance(resource_group, str) or not resource_group.strip():
            raise DeviceRegistryError(
                f"device {spec.device_id!r} resource_group must be a non-empty string"
            )
        self._specs[spec.device_id] = spec
        self._resource_groups[spec.device_id] = resource_group
        self._locks[spec.device_id] = self._resource_group_locks.setdefault(
            resource_group, threading.RLock()
        )

    def register_alias(self, alias: str, target: str) -> None:
        self._ensure_name_available(alias)
        if not alias or not target:
            raise DeviceRegistryError("alias and target must be non-empty")
        self._aliases[alias] = target

    def validate(self) -> None:
        for alias in self._aliases:
            self._resolve(alias)

    def get_device(self, name: str) -> BoundDevice:
        canonical, _chain = self._resolve(name)
        with self._registry_lock:
            if canonical not in self._instances:
                spec = self._specs[canonical]
                try:
                    driver = self._factories[spec.driver_id](spec)
                except Exception as exc:
                    raise DeviceRegistryError(
                        f"factory {spec.driver_id!r} failed for device {canonical!r}: {exc}"
                    ) from exc
                canonical_name = canonical

                def quarantine_check() -> None:
                    self._ensure_not_quarantined(canonical_name)

                self._instances[canonical] = BoundDevice(
                    spec,
                    driver,
                    self._locks[canonical],
                    quarantine_check,
                )
            return self._instances[canonical]

    def canonical_name(self, name: str) -> str:
        canonical, _chain = self._resolve(name)
        return canonical

    def validate_call(
        self, name: str, method_name: str, *args: Any, **kwargs: Any,
    ) -> tuple[str, dict[str, JsonValue]]:
        """Validate and canonicalise a call without constructing a driver or doing I/O."""
        canonical, _chain = self._resolve(name)
        try:
            method = self._specs[canonical].method(method_name)
            bound = method.bind(args, kwargs)
        except DeviceContractError as exc:
            raise DeviceRegistryError(str(exc)) from exc
        return canonical, bound

    def transport(self, name: str) -> DeviceTransport:
        canonical, _chain = self._resolve(name)
        return self._specs[canonical].transport

    def resource_group(self, name: str) -> str:
        canonical, _chain = self._resolve(name)
        return self._resource_groups[canonical]

    def quarantine_resources(self, names: tuple[str, ...] | list[str], *, reason: str) -> None:
        """Fail closed after an unbounded call; restart/recovery is intentionally external."""
        if not reason.strip():
            raise DeviceRegistryError("quarantine reason must be non-empty")
        canonical = tuple({self.canonical_name(name) for name in names})
        with self._registry_lock:
            for name in canonical:
                self._quarantined_groups[self._resource_groups[name]] = reason

    def quarantine_status(self, name: str) -> str | None:
        canonical, _chain = self._resolve(name)
        with self._registry_lock:
            return self._quarantined_groups.get(self._resource_groups[canonical])

    @contextmanager
    def acquire_resources(
        self, names: tuple[str, ...] | list[str],
    ) -> Iterator[tuple[str, ...]]:
        """Acquire unique resource-group locks in global key order to prevent deadlocks."""
        canonical = tuple(sorted({self.canonical_name(name) for name in names}))
        groups = tuple(sorted({self._resource_groups[name] for name in canonical}))
        with ExitStack() as stack:
            for group in groups:
                stack.enter_context(self._resource_group_locks[group])
            yield canonical

    def setattr_device(self, owner: object, name: str, attribute: str | None = None) -> BoundDevice:
        target = attribute or name
        if not target.isidentifier():
            raise DeviceRegistryError(f"attribute name {target!r} must be a Python identifier")
        device = self.get_device(name)
        setattr(owner, target, device)
        return device

    def call(self, name: str, method_name: str, *args: Any, **kwargs: Any) -> DeviceCallResult:
        return self.get_device(name).call(method_name, *args, **kwargs)

    def describe(self, name: str) -> dict[str, JsonValue]:
        canonical, chain = self._resolve(name)
        return {
            "requested_name": name,
            "canonical_name": canonical,
            "alias_chain": list(chain),
            "spec": self._specs[canonical].to_dict(),
            "resource_group": self._resource_groups[canonical],
            "quarantine_reason": self.quarantine_status(canonical),
        }

    def describe_all(self) -> dict[str, JsonValue]:
        self.validate()
        drivers: list[JsonValue] = list(sorted(self._factories))
        return {
            "devices": [self._specs[name].to_dict() for name in sorted(self._specs)],
            "aliases": dict(sorted(self._aliases.items())),
            "drivers": drivers,
            "quarantined_resource_groups": dict(sorted(self._quarantined_groups.items())),
        }

    def _ensure_not_quarantined(self, canonical: str) -> None:
        reason = self.quarantine_status(canonical)
        if reason is not None:
            raise DeviceRegistryError(
                f"device {canonical!r} is quarantined after an indeterminate call: {reason}; "
                "restart the controller after confirming a safe physical state"
            )

    def _ensure_name_available(self, name: str) -> None:
        if name in self._specs or name in self._aliases:
            raise DeviceRegistryError(f"duplicate device or alias name {name!r}")

    def _resolve(self, name: str) -> tuple[str, tuple[str, ...]]:
        current = name
        chain: list[str] = []
        while current in self._aliases:
            if current in chain:
                start = chain.index(current)
                cycle = chain[start:] + [current]
                raise DeviceRegistryError(f"alias cycle detected: {' -> '.join(cycle)}")
            chain.append(current)
            current = self._aliases[current]
        if current not in self._specs:
            via = f" via {' -> '.join(chain)}" if chain else ""
            raise DeviceRegistryError(f"unknown device {current!r}{via}")
        return current, tuple(chain)
