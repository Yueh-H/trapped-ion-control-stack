"""Sequence-block registry: drop-in discovery with registration-time validation.

Adding a block means adding one module with a module-level ``BLOCK`` object.  The
compiler, API, and UI all consume this registry; none maintains a second list.
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ...contracts import BlockRequest, BlockSpec
from ...contracts.device import DeviceProfile
from ...contracts.schedule import PulseOp, PulseSchedule


class BlockRegistryError(RuntimeError):
    """A block plug-in is invalid or conflicts with another plug-in."""


@dataclass(frozen=True, slots=True)
class BlockContext:
    profile: DeviceProfile
    gate_schedule: PulseSchedule
    qubits: tuple[int, ...]

    def channel_for_role(self, role: str, preferred: str = "") -> str:
        channels = self.profile.channels_with_role(role)
        if not channels:
            raise BlockRegistryError(
                f"profile {self.profile.device_id!r} has no channel with role {role!r}"
            )
        return preferred if preferred in channels else channels[0]


@runtime_checkable
class SequenceBlock(Protocol):
    spec: BlockSpec

    def lower(self, request: BlockRequest, context: BlockContext) -> tuple[PulseOp, ...]:
        """Lower one configured block to schedule operations relative to time zero."""
        ...


_CACHE: dict[str, SequenceBlock] | None = None


def _discover() -> dict[str, SequenceBlock]:
    found: dict[str, SequenceBlock] = {}
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        block = getattr(module, "BLOCK", None)
        if block is None:
            continue
        if not isinstance(block, SequenceBlock):
            raise BlockRegistryError(
                f"{module.__name__}.BLOCK does not implement the SequenceBlock protocol"
            )
        block_id = block.spec.block_id
        if block_id in found:
            raise BlockRegistryError(
                f"duplicate sequence block id {block_id!r} declared by "
                f"{module.__name__} and {type(found[block_id]).__module__}"
            )
        found[block_id] = block
    return found


def all_blocks(*, refresh: bool = False) -> dict[str, SequenceBlock]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = _discover()
    return dict(_CACHE)


def get_block(block_id: str) -> SequenceBlock:
    try:
        return all_blocks()[block_id]
    except KeyError:
        raise BlockRegistryError(
            f"unknown sequence block {block_id!r}; available={sorted(all_blocks())}"
        ) from None


def catalog() -> list[dict[str, object]]:
    return [
        block.spec.to_dict()
        for block in sorted(all_blocks().values(), key=lambda item: (item.spec.default_order, item.spec.block_id))
    ]


__all__ = [
    "BlockContext",
    "BlockRegistryError",
    "SequenceBlock",
    "all_blocks",
    "catalog",
    "get_block",
]
