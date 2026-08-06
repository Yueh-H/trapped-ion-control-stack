"""執行識別碼。

刻意分成兩個概念，因為它們在真實系統裡就是兩個東西：

* ``RunId`` —— 本平台指派的識別碼，在提交**之前**就存在。
* ``scheduler_rid`` —— 外部排程器指派的整數，在提交**之後**才拿得到，而且可能拿不到。

把兩者混為一談會導致一個具體的 bug：如果只有排程器的 id，那麼「提交失敗」的
執行就沒有身分，也就無法留下證據。而提交失敗恰恰是最需要證據的時候。
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_RUN_ID_RE = re.compile(r"^\d{8}-\d{6}-[a-z0-9-]*-[0-9a-f]{4}$")


def _slugify(label: str) -> str:
    slug = _SLUG_RE.sub("-", label.lower()).strip("-")
    return slug[:40]


@dataclass(frozen=True, slots=True)
class RunId:
    """``YYYYmmdd-HHMMSS-<label-slug>-<4 hex>``

    可讀（人能在檔名裡認出來）、可排序（時間前綴）、且不會碰撞（隨機尾碼）。
    """

    value: str

    def __post_init__(self) -> None:
        if not _RUN_ID_RE.match(self.value):
            raise ValueError(f"malformed run id: {self.value!r}")

    @classmethod
    def mint(cls, label: str, *, now: str, entropy: str | None = None) -> "RunId":
        """建立一個新的 run id。

        ``now`` 必須由呼叫端傳入（格式 ``YYYYmmdd-HHMMSS``），不在這裡讀時鐘。
        理由：時鐘是外部世界，contracts 層不碰外部世界——這也讓測試不需要 monkeypatch。
        """
        tail = (entropy or uuid.uuid4().hex)[:4]
        return cls(f"{now}-{_slugify(label)}-{tail}")

    def __str__(self) -> str:
        return self.value
