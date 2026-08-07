#!/usr/bin/env python3
"""把內建參考 profile 寫成 ``profiles/*.json``。

**這些檔案是生成物，不是真相源。** 真相源是
:mod:`tisl.compiler.profiles` 裡的函式——它們引用 modality 模組的
``REF_*`` 常數，而那些常數旁邊寫著出處（Phys. Rev. X 15, 021079 等）。
如果 JSON 才是真相源，那條「數字從哪來」的線就斷了。

生成它們的用途有兩個：

1. **範本**——要接自己的機器，複製一份改成自己的校正值就好，
   不必先讀 Python。
2. **可 diff**——校正值的改動應該看得出來是哪一個數字動了。

用法：
    python tools/render_profiles.py            # 生成
    python tools/render_profiles.py --check    # 只比對（CI 用）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "profiles"
BANNER_KEY = "_generated_by"
BANNER = "tools/render_profiles.py — DO NOT EDIT BY HAND; copy it to make your own"


def payloads() -> dict[str, str]:
    sys.path.insert(0, str(ROOT / "src"))
    from tisl.compiler.profiles import REFERENCE_PROFILES

    out: dict[str, str] = {}
    for make in REFERENCE_PROFILES.values():
        profile = make()
        # banner 放在 dict 裡而不是註解裡：JSON 沒有註解，而一個
        # 沒有任何標記的生成檔一定會有人手改，然後在下次生成時被覆蓋。
        document = {BANNER_KEY: BANNER, **profile.to_dict()}
        out[f"{profile.device_id}.json"] = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="只比對，不寫入（CI 用）")
    args = parser.parse_args()

    OUT.mkdir(exist_ok=True)
    drift = []
    for name, content in payloads().items():
        path = OUT / name
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if args.check:
            if current != content:
                drift.append(name)
        else:
            path.write_text(content, encoding="utf-8")
            print(f"wrote profiles/{name}")

    if args.check:
        if drift:
            print("profile drift detected in: " + ", ".join(drift), file=sys.stderr)
            print("run: python tools/render_profiles.py", file=sys.stderr)
            return 1
        print("generated profiles are in sync with tisl.compiler.profiles")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
