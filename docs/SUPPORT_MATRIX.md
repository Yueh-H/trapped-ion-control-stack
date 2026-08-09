# Support Matrix

本文件區分「CI 保證」、「設計上可用」與「尚未支援」，避免 `requires-python` 或
README 被解讀成沒有驗證過的平台承諾。

## Python 與作業系統

| Component | Ubuntu 24.04 x64 | macOS 15 arm64 | Windows |
|---|---|---|---|
| contracts/compiler/simulation/analysis | CPython 3.11–3.14 full-suite CI | CPython 3.11 + 3.14 selected pipeline/simulation smoke | unsupported |
| stdlib HTTP/SSE API + RunManager | CPython 3.11–3.14 full-suite CI | CPython 3.11 + 3.14 API-contract + persistence-manager smoke | unsupported |
| file/SQLite persistence | CPython 3.11–3.14 full-suite CI | CPython 3.11 + 3.14 atomic-file + SQLite reopen/recovery smoke | unsupported |
| optional PyQt6 GUI | CPython 3.11–3.14 offscreen full-suite CI | CPython 3.11 + 3.14 offscreen integration smoke | unsupported |
| bundled plugins | CPython 3.11–3.14 wheel/install/discovery CI | CPython 3.11 + 3.14 source-package conformance smoke | unsupported |

`pyproject.toml` 使用 `>=3.11,<3.15`，表示套件只承諾上述四個 minor versions；新增
Python minor 前必須先把它放進 CI matrix 並完成 full-suite verification。
macOS 的 release gate 只涵蓋 3.11 與 3.14 targeted smoke；3.12/3.13 雖在 package
metadata 的 Python 範圍內，但目前沒有 macOS CI evidence，不能外推成已驗證組合。

CI 使用 pinned OS labels `ubuntu-24.04`（x64）與 `macos-15`（arm64），GitHub Actions
固定 commit SHA，Python build backend 固定 exact version，不使用 mutable action major tag。
Runner image patch、kernel、APT packages 與預裝工具仍由 GitHub/Ubuntu 更新；Python 亦以
minor line 解析到當時可用 patch。Release job 以相同 input 雙建 snapshot/source/wheels 並逐
byte 比對，但這仍是明確的 support target，不是完整 hermetic build environment。

## POSIX persistence contract

Atomic file replacement 依賴同目錄 temporary file、`fsync(file)`、`os.replace()` 與
`fsync(directory)`。這是 Linux/macOS 的 POSIX durability path。新建父目錄也必須逐層
同步其 directory entry；底層 filesystem、mount options 與 storage controller 仍決定最終
power-loss guarantee。

單一 record、raw artifact 或 calibration document 各自 atomic；多個檔案不是 distributed
transaction。需要跨檔一致性的 consumer 應以 record 中的 content hash 驗證 raw artifact，
並把不匹配視為 incomplete/invalid，而不是自動採信。

## Deployment boundary

- Built-in HTTP server：numeric loopback only，reference/synthetic deployment。
- Remote TLS termination、global AuthN/AuthZ、rate limiting、credential rotation：由 production
  deployment 提供，目前不屬於 bundled support。
- ARTIQ gateway、硬體 interlock、device commissioning：只有在指定實體設備與安全責任人後
  另案驗證；本 repository 不宣稱完成。

## Support policy

- Ubuntu 24.04 x64 full-suite CI 是 merge gate；macOS 15 arm64 smoke CI 只驗證表中列出的 targeted
  POSIX/API/RunManager/simulation/plugin/GUI 路徑，不等同 macOS full suite。
- 其他 Linux distribution、macOS/Intel、Windows 不在 support matrix；偶然成功 import 不構成支援承諾。
- PyPy、pre-release Python、32-bit runtime、Linux arm64 與 mobile OS 未支援。
- 每次 release 以 wheel build、isolated install、plugin discovery、full tests、lint、typing、
  coverage、SSOT consistency 與 fresh-history publication scan 作為最低 release evidence。
