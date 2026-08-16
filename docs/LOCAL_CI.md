# Local CI

GitHub-hosted CI 的 shell gates 可以在本機以 Python 3.11–3.14 重跑。入口只有一支：

```sh
tools/local_ci.sh setup
tools/local_ci.sh test all
tools/local_ci.sh macos-smoke all
tools/local_ci.sh release
tools/local_ci.sh pages
tools/local_ci.sh linux all
```

`tools/local_ci.sh all` 會依序執行 native test、macOS smoke、release 與 Pages；Docker Linux matrix 要另跑 `tools/local_ci.sh linux all`。矩陣刻意序列執行；同一個工作區不得平行啟動兩份本機 CI。

最新分支也提供 `python tools/local_ci.py` 給真正的 Git checkout 使用；它與 shell runner 共用同一把 workspace lock。Codex exported workspace 沒有遠端 Git metadata，因此應使用上面的 `tools/local_ci.sh`，由它建立可清理、且不冒充遠端 SHA 的暫存 snapshot。

## Gate 對應

- `test 3.11`–`test 3.14`：wheel／external plugins、完整 pytest、零 skip、SSOT、profiles、HTTP API、全部 demos、CLI、replay／trace、control-store 與 backup。
- `test 3.14` 額外執行 branch coverage baseline、Ruff、Mypy 與 publication tree scan。
- `macos-smoke 3.11|3.14`：對應 GitHub workflow 的 macOS POSIX／GUI smoke 集合。
- `release`：建立兩份 fresh-history public snapshot，比對 commit、source tar 與三個 wheels 的 byte determinism，再以隔離環境驗證安裝、plugins、API 與 CLI。產物僅存在暫存目錄，不會 upload。
- `pages`：驗證 recruiter-safe Pages artifact；不會部署。
- `linux all`：用 digest-pinned base inputs 建立 Ubuntu 24.04 `linux/amd64` 工具映像，依序執行 3.11–3.14 test matrix、3.14 release 與 Pages。每個 job 使用全新非 root container，且 Python venv 位於 repository 外；原始碼先凍結成同一份唯讀、byte-checked tar，image 本身不包含 repository source、host `$HOME`、Docker socket 或憑證。最終 image ID、套件版本與證據保存在 `.tisl/linux-ci/<run-id>/`，不會 upload。

## Exported workspace

Codex desktop 有時提供沒有 `.git` 的匯出工作區。runner 會在系統暫存目錄建立一個單一 commit，並於 repo 根目錄短暫放置 `.git` pointer，讓 provenance 與 publication tests 保持原有語意。結束時兩者都會移除；它不冒充 GitHub commit，也不提供 `pull`／`push` 能力。

所有 entry point 都使用 `.tisl/local-ci.lock`，直接執行 `tools/ci/*.sh` 也不能繞過。若電腦斷電或程序遭 `SIGKILL` 留下 stale lock，先以 `ps -p "$(sed -n '1p' .tisl/local-ci.lock/pid)"` 確認該 PID 已不存在，再只移除 `.tisl/local-ci.lock/pid` 並對空的 `.tisl/local-ci.lock` 執行 `rmdir`。若 repo 根目錄仍有 `.git` pointer，不要直接刪除；先確認它指向已消失的 `tisl-ci.*` 或 `tisl-release-ci.*` 系統暫存目錄。

本機是 macOS runner，因此不能被引用為 Ubuntu 24.04 hosted runner 的完全等價證據。若需要 Linux runner parity，另以 Docker／VM 執行；仍應記錄 OS、architecture、Python 與 dependency versions。

Linux runner 需要 Docker Desktop daemon 已完成首次啟動。法律條款必須由操作者本人閱讀並接受；runner 不會代為同意。執行時固定使用 `desktop-linux` context、`linux/amd64`、Ubuntu 24.04 userland、uv 0.12.3 與 CPython 3.11.15／3.12.13／3.13.15／3.14.7。它能把證據提升到「Ubuntu 24.04 linux/amd64 container parity」，但 Docker Desktop LinuxKit kernel、ARM 上的 x64 emulation、uv CPython 與 GitHub Azure hosted runner／`setup-python` 仍不相同。
