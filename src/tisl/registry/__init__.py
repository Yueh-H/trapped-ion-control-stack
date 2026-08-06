"""Adapter registry —— 自動探索 + 唯一性驗證。

**新增一條 lane = 在 ``tisl/adapters/`` 放一個新模組，並在模組層宣告 ``DESCRIPTOR``。
既有檔案的修改數是 0。** 這個數字由 ``tests/architecture/test_extensibility.py``
實際量出來並斷言，不是宣傳詞。

為什麼是 pkgutil 掃描而不是一份手寫清單：手寫清單一定會有人忘記加。
掃描不會忘記，而唯一性驗證會在註冊當下就抓到衝突，而不是在執行到一半時。
"""

from __future__ import annotations

import importlib
import pkgutil
from dataclasses import dataclass
from typing import Any, Callable

from ..contracts import AdapterCapability


class RegistryError(RuntimeError):
    """註冊期就能發現的錯誤。越早失敗越好。"""


@dataclass(frozen=True, slots=True)
class AdapterDescriptor:
    """一條 lane 的宣告。``make`` 是 lazy 的——描述一條 lane 不該把它的相依都載進來。"""

    backend_id: str
    capability: AdapterCapability
    make: Callable[..., Any]
    summary: str = ""

    def __post_init__(self) -> None:
        if not self.backend_id.isidentifier():
            raise RegistryError(f"backend id {self.backend_id!r} must be a valid identifier")
        if self.capability.adapter != self.backend_id:
            raise RegistryError(
                f"descriptor {self.backend_id!r} declares capability for {self.capability.adapter!r}"
            )


_CACHE: dict[str, AdapterDescriptor] | None = None


def _discover() -> dict[str, AdapterDescriptor]:
    from .. import adapters as adapters_pkg

    found: dict[str, AdapterDescriptor] = {}
    for info in pkgutil.iter_modules(adapters_pkg.__path__):
        if info.name.startswith("_") or info.name == "base":
            continue
        module = importlib.import_module(f"{adapters_pkg.__name__}.{info.name}")
        descriptor = getattr(module, "DESCRIPTOR", None)
        if descriptor is None:
            continue
        if not isinstance(descriptor, AdapterDescriptor):
            raise RegistryError(f"{module.__name__}.DESCRIPTOR is not an AdapterDescriptor")
        if descriptor.backend_id in found:
            other = found[descriptor.backend_id]
            raise RegistryError(
                f"duplicate backend id {descriptor.backend_id!r} declared by "
                f"{module.__name__} and {other.make.__module__}"
            )
        found[descriptor.backend_id] = descriptor
    return found


def all_descriptors(*, refresh: bool = False) -> dict[str, AdapterDescriptor]:
    global _CACHE
    if _CACHE is None or refresh:
        _CACHE = _discover()
    return dict(_CACHE)


def get(backend_id: str, **kwargs: Any) -> Any:
    descriptors = all_descriptors()
    try:
        descriptor = descriptors[backend_id]
    except KeyError:
        raise RegistryError(
            f"unknown backend {backend_id!r}; available: {sorted(descriptors)}"
        ) from None
    return descriptor.make(**kwargs)


def backend_ids() -> list[str]:
    return sorted(all_descriptors())
