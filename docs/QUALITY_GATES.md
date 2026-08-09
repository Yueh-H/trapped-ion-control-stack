# Quality Gates

TISL 0.3.0 把 quality baseline 寫成可執行 gate；任何一項失敗都不能建立 release-ready
artifact。Baseline 是目前可證明的最低線，不是宣稱所有 technical debt 已消失。

## Gate 一覽

| Gate | 命令／量測 | Merge requirement |
|---|---|---|
| lint | `ruff check src tests tools plugins demos benchmarks` | 0 findings |
| typing | `mypy` | strict scope 0 errors |
| tests | `python -m pytest -ra` | supported Python 全通過，0 skipped |
| coverage | `python -m pytest --cov=tisl --cov-branch` | combined coverage >= 82% |
| API contracts | schema catalog contract tests | 42 routes 均有 request/response/error schema |
| generated SSOT | `render_ssot.py --check`, `render_profiles.py --check` | no drift |
| publication | fresh snapshot + `check_publication.py` | tree/history/claims 0 findings |
| packaging | deterministic `git archive`, wheel build + isolated install + plugin discovery | SHA-256 manifest、`pip check` 與 conformance 通過 |

## Ruff baseline

Lint 對 `src/`、`tests/`、`tools/`、`plugins/`、`demos/`、`benchmarks/` 執行，啟用
E4、E7、E9、F；這些規則
涵蓋 import placement、statement/syntax error 與 Pyflakes name/import correctness。E702 暫時
排除，因為部分 legacy Qt builder 仍以分號壓縮 presentation code；它是可讀性 debt，不得
被解讀為所有 Ruff rule 已清零。新增程式不應增加 E702。

## Mypy baseline

Mypy 以 `strict = true` 檢查 atomic I/O、API schema、HTTP runtime/bootstrap、control-store
facade/helpers、run admission/execution、remote bridge、GUI API client 與完整
`src/tisl/contracts/`，目前共 36 個 source
files。其餘 service
orchestration、GUI 與 dynamic adapter implementations 尚未列入 strict gate；後續應逐層加入，
而不是用 global `ignore_errors` 假裝全 repository typed。

## Coverage baseline

2026-08-09 在 CPython 3.14/macOS 的完整 test collection 量得 combined branch/statement
coverage 85.15%；CI floor 設為 82%，保留 3.15 percentage-point 的 rounding 與平台差異
空間。Coverage 是 regression
signal，不等於 correctness；低覆蓋且高風險的路徑仍應以 fault/contract tests 優先補強。

## Publication gate

Private development repository 的既有 history 不得直接公開。`build_public_snapshot.py` 只匯出
允許的 source tree，加入 SHA-256 manifest，建立單一 deterministic root commit，然後在該
新 history 內執行 strict scanner。Scanner 檢查：

- forbidden inventory/review/backup paths 與 symlink；
- non-loopback numeric IPv4/IPv6 addresses、user-specific absolute home paths、private provenance identifiers；
- credential-shaped assignments、known token/private-key patterns；
- 未有專用 sanitizer 的 opaque/binary assets（不能靠 regex 宣稱已淨化）；
- exported manifest、fresh Git index 與 clean worktree 必須完全一致；
- 每一個 Git blob，而非只看 HEAD；
- evidence item 的非空 `does_not_prove` contract。

`--report` 只供 private workspace 稽核，不是 release pass；release CI 不使用 bypass flag。
Release source tar 由已驗證的 commit tree 以 `git archive | gzip -n` 建立，不封裝 mutable
`.git/index`；root commit ID 與 core/plugin wheel/source digests 會作為同一 artifact 的 metadata。
Sanitized tree 產出的三個 wheels 會再於獨立 venv 一起安裝，執行 `pip check`、版本與
entry-point discovery 驗證；同一 allowlisted input 會建立兩份 snapshot、source tar 與三個
wheels 並逐 byte 比對。Build backend 使用 exact pin，GitHub Actions 使用 commit SHA；先前
editable checkout 的成功不能替代 artifact-level gate。

## 已知未涵蓋

- CI 不做實體設備、electrical 或 ion verification。
- Windows、PyPy、Python pre-release 不在 support matrix。
- installed plugin 是 trusted code；lint/typing/secret scan 不構成 OS sandbox。
- TLS/Auth lifecycle、interlock、network policy 與 commissioning 必須在實際 deployment 另設 gates。
