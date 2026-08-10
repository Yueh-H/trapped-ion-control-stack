"""Adapter registry with internal-module and external-package discovery.

Bundled adapters retain the original drop-in ``DESCRIPTOR`` convention.  External
packages publish the same declaration through the ``tisl.execution_adapters``
Python entry-point group, so adding a backend package requires no core edit.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import pkgutil
import threading
from dataclasses import dataclass, replace
from typing import Any, Callable

from .. import __version__
from ..contracts import AdapterCapability, RunConfig, sha256_of, valid_adapter_id
from ..contracts.device_api import JsonValue, json_safe
from ..contracts.plugin import (
    EXECUTION_ADAPTER_ENTRY_POINT_GROUP,
    MAX_PLUGIN_SUMMARY_CHARS,
    PLUGIN_CATALOG_SCHEMA,
    PLUGIN_CONTRACT_VERSION,
    PLUGIN_PARAMETERS_KEY,
    PluginContractError,
    PluginDescriptor,
)
from ..core.ports import ExecutionAdapter


class RegistryError(RuntimeError):
    """A discovery problem that prevents a trustworthy registry snapshot."""


class UnknownPluginError(RegistryError):
    """A valid registry snapshot does not contain the requested plugin id."""


@dataclass(frozen=True, slots=True)
class AdapterDescriptor:
    """Legacy-compatible execution lane declaration.

    ``make`` remains lazy: discovery and catalog reads never construct an adapter.
    New external packages should prefer :class:`PluginDescriptor` so they can also
    publish typed configuration and capacity metadata.
    """

    backend_id: str
    capability: AdapterCapability
    make: Callable[..., Any]
    summary: str = ""

    def __post_init__(self) -> None:
        if not valid_adapter_id(self.backend_id):
            raise RegistryError(
                f"backend id {self.backend_id!r} must be 1-128 ASCII letters, "
                "digits, '.', '_', or '-', and start with a letter or digit"
            )
        if self.capability.adapter != self.backend_id:
            raise RegistryError(
                f"descriptor {self.backend_id!r} declares capability for "
                f"{self.capability.adapter!r}"
            )
        if not callable(self.make):
            raise RegistryError(f"descriptor {self.backend_id!r} make must be callable")
        if not isinstance(self.summary, str) or len(self.summary) > MAX_PLUGIN_SUMMARY_CHARS:
            raise RegistryError(
                f"summary must be a string of at most {MAX_PLUGIN_SUMMARY_CHARS} characters"
            )


@dataclass(frozen=True, slots=True)
class _PluginRegistration:
    descriptor: PluginDescriptor
    source: dict[str, JsonValue]

    def identity(self) -> dict[str, JsonValue]:
        body: dict[str, JsonValue] = {
            "descriptor": self.descriptor.to_catalog_dict(),
            "source": json_safe(self.source),
        }
        return {**body, "sha256": sha256_of(body)}

    def to_catalog_dict(self) -> dict[str, JsonValue]:
        identity = self.identity()
        return {
            **self.descriptor.to_catalog_dict(),
            "source": json_safe(self.source),
            "identity_sha256": identity["sha256"],
        }


@dataclass(frozen=True, slots=True)
class _RegistrySnapshot:
    adapters: dict[str, AdapterDescriptor]
    plugins: dict[str, _PluginRegistration]


_SNAPSHOT: _RegistrySnapshot | None = None
_DISCOVERY_LOCK = threading.RLock()


def _external_entry_points() -> tuple[Any, ...]:
    """Return installed external adapter declarations in deterministic order."""

    selected = importlib.metadata.entry_points(group=EXECUTION_ADAPTER_ENTRY_POINT_GROUP)
    return tuple(sorted(selected, key=lambda candidate: (candidate.name, candidate.value)))


def _distribution_details(entry_point: Any) -> tuple[str | None, str | None]:
    distribution = getattr(entry_point, "dist", None)
    if distribution is None:
        return None, None
    name = getattr(distribution, "name", None)
    version = getattr(distribution, "version", None)
    if name is None:
        metadata = getattr(distribution, "metadata", None)
        if metadata is not None:
            name = metadata.get("Name")
    return (
        str(name) if name is not None else None,
        str(version) if version is not None else None,
    )


def _normalise_descriptor(
    value: Any,
    *,
    implementation_version: str,
) -> tuple[AdapterDescriptor, PluginDescriptor]:
    if isinstance(value, PluginDescriptor):
        return (
            AdapterDescriptor(
                backend_id=value.plugin_id,
                capability=value.capability,
                make=value.make,
                summary=value.summary,
            ),
            value,
        )
    if isinstance(value, AdapterDescriptor):
        try:
            plugin = PluginDescriptor(
                plugin_id=value.backend_id,
                capability=value.capability,
                make=value.make,
                implementation_version=implementation_version,
                summary=value.summary,
            )
        except PluginContractError as exc:
            raise RegistryError(str(exc)) from exc
        return value, plugin
    raise RegistryError(
        "descriptor must be an AdapterDescriptor or PluginDescriptor, got "
        f"{type(value).__name__}"
    )


def _register(
    found: dict[str, AdapterDescriptor],
    plugins: dict[str, _PluginRegistration],
    *,
    value: Any,
    implementation_version: str,
    source: dict[str, JsonValue],
    origin: str,
) -> None:
    adapter, plugin = _normalise_descriptor(
        value, implementation_version=implementation_version,
    )
    if adapter.backend_id in found:
        previous = plugins[adapter.backend_id].source
        raise RegistryError(
            f"duplicate backend id {adapter.backend_id!r} declared by "
            f"{origin} and {previous.get('origin', 'an earlier plugin')}"
        )
    found[adapter.backend_id] = adapter
    plugins[adapter.backend_id] = _PluginRegistration(plugin, source)


def _discover_all() -> tuple[
    dict[str, AdapterDescriptor], dict[str, _PluginRegistration],
]:
    from .. import adapters as adapters_pkg

    found: dict[str, AdapterDescriptor] = {}
    plugins: dict[str, _PluginRegistration] = {}
    for info in sorted(pkgutil.iter_modules(adapters_pkg.__path__), key=lambda item: item.name):
        if info.name.startswith("_") or info.name == "base":
            continue
        module_name = f"{adapters_pkg.__name__}.{info.name}"
        try:
            module = importlib.import_module(module_name)
        except Exception as exc:  # noqa: BLE001 - discovery must fail as one closed snapshot
            raise RegistryError(f"failed to import bundled adapter {module_name}: {exc}") from exc
        descriptor = getattr(module, "DESCRIPTOR", None)
        if descriptor is None:
            continue
        _register(
            found,
            plugins,
            value=descriptor,
            implementation_version=__version__,
            source={"type": "bundled_module", "origin": module_name},
            origin=module_name,
        )

    try:
        entry_points = _external_entry_points()
    except Exception as exc:  # noqa: BLE001 - metadata failure invalidates the snapshot
        raise RegistryError(
            f"failed to enumerate entry-point group "
            f"{EXECUTION_ADAPTER_ENTRY_POINT_GROUP!r}: {exc}"
        ) from exc
    for entry_point in entry_points:
        origin = (
            f"entry point {EXECUTION_ADAPTER_ENTRY_POINT_GROUP}:"
            f"{getattr(entry_point, 'name', '<unnamed>')}"
        )
        try:
            descriptor = entry_point.load()
        except Exception as exc:  # noqa: BLE001 - partial plugin catalogs are unsafe
            raise RegistryError(f"failed to load {origin}: {exc}") from exc
        distribution, distribution_version = _distribution_details(entry_point)
        implementation_version = distribution_version or "0+external"
        _register(
            found,
            plugins,
            value=descriptor,
            implementation_version=implementation_version,
            source={
                "type": "entry_point",
                "origin": origin,
                "entry_point_group": EXECUTION_ADAPTER_ENTRY_POINT_GROUP,
                "entry_point_name": str(getattr(entry_point, "name", "")),
                "entry_point_value": str(getattr(entry_point, "value", "")),
                "distribution": distribution,
                "distribution_version": distribution_version,
            },
            origin=origin,
        )
        registered_id = (
            descriptor.plugin_id
            if isinstance(descriptor, PluginDescriptor)
            else descriptor.backend_id
        )
        if entry_point.name != registered_id:
            raise RegistryError(
                f"{origin} name must match declared plugin id {registered_id!r}"
            )
    return found, plugins


def all_descriptors(*, refresh: bool = False) -> dict[str, AdapterDescriptor]:
    return dict(_registry_snapshot(refresh=refresh).adapters)


def _registry_snapshot(*, refresh: bool = False) -> _RegistrySnapshot:
    """Build and publish both registry views as one lock-protected value."""

    global _SNAPSHOT
    with _DISCOVERY_LOCK:
        if _SNAPSHOT is None or refresh:
            descriptors, plugins = _discover_all()
            _SNAPSHOT = _RegistrySnapshot(descriptors, plugins)
        return _SNAPSHOT


def plugin_descriptor(plugin_id: str) -> PluginDescriptor:
    plugins = _registry_snapshot().plugins
    try:
        return plugins[plugin_id].descriptor
    except KeyError:
        raise UnknownPluginError(
            f"unknown plugin {plugin_id!r}; available: {sorted(plugins)}"
        ) from None


def plugin_catalog(*, refresh: bool = False) -> dict[str, JsonValue]:
    """Return a versioned data-only catalog without constructing any adapter."""

    plugins = _registry_snapshot(refresh=refresh).plugins
    return {
        "schema_version": PLUGIN_CATALOG_SCHEMA,
        "contract_version": PLUGIN_CONTRACT_VERSION,
        "entry_point_group": EXECUTION_ADAPTER_ENTRY_POINT_GROUP,
        "plugins": [
            plugins[plugin_id].to_catalog_dict()
            for plugin_id in sorted(plugins)
        ],
    }


def plugin_identity(plugin_id: str) -> dict[str, JsonValue]:
    """Return the exact installed descriptor/source identity bound to a run."""

    plugins = _registry_snapshot().plugins
    try:
        return plugins[plugin_id].identity()
    except KeyError:
        raise UnknownPluginError(
            f"unknown plugin {plugin_id!r}; available: {sorted(plugins)}"
        ) from None


def canonicalize_run_config(cfg: RunConfig) -> RunConfig:
    """Apply one plugin's typed defaults and detach its namespaced values.

    The returned config is the value that must be hashed, admitted, persisted,
    and executed.  A plugin with no declared parameters leaves legacy configs
    byte-for-byte equivalent unless the caller explicitly supplied the namespace.
    """

    if not isinstance(cfg, RunConfig):
        raise TypeError("cfg must be a RunConfig")
    descriptor = plugin_descriptor(cfg.adapter)
    has_schema = bool(descriptor.config_schema.get("parameters")) or bool(
        descriptor.config_schema.get("additional_properties")
    )
    supplied_present = PLUGIN_PARAMETERS_KEY in cfg.extras
    if not has_schema and not supplied_present:
        return cfg
    supplied = cfg.extras.get(PLUGIN_PARAMETERS_KEY, {})
    validated = descriptor.validate_configuration(supplied)
    extras = dict(cfg.extras)
    extras[PLUGIN_PARAMETERS_KEY] = validated
    return replace(cfg, extras=extras)


def get(backend_id: str, **kwargs: Any) -> Any:
    descriptors = all_descriptors()
    try:
        descriptor = descriptors[backend_id]
    except KeyError:
        raise RegistryError(
            f"unknown backend {backend_id!r}; available: {sorted(descriptors)}"
        ) from None
    adapter = descriptor.make(**kwargs)
    plugin = plugin_descriptor(backend_id)
    if not isinstance(adapter, ExecutionAdapter):
        raise RegistryError(f"factory for {backend_id!r} did not return an ExecutionAdapter")
    if adapter.name != backend_id:
        raise RegistryError(
            f"factory for {backend_id!r} returned adapter named {adapter.name!r}"
        )
    actual = adapter.capability
    expected = plugin.capability
    admission_fields = (
        "adapter",
        "max_claim_level",
        "requires_human_approval",
        "synthetic",
        "accepted_program_kinds",
        "min_dimensions",
        "max_dimensions",
        "supports_explicit_axes",
    )
    drifted = [
        field
        for field in admission_fields
        if getattr(actual, field) != getattr(expected, field)
    ]
    if drifted:
        raise RegistryError(
            f"factory capability for {backend_id!r} differs from its descriptor in {drifted}"
        )
    return adapter


def backend_ids() -> list[str]:
    return sorted(all_descriptors())


__all__ = [
    "AdapterDescriptor",
    "RegistryError",
    "UnknownPluginError",
    "all_descriptors",
    "backend_ids",
    "canonicalize_run_config",
    "get",
    "plugin_catalog",
    "plugin_descriptor",
    "plugin_identity",
]
