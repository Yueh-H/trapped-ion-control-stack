# Repository Blueprint

方案 C（modular reference platform + evidence gallery）的具體結構。

> **實作時的一處修正（2026-08-06）**：套件目錄叫 `src/tisl/` 而不是 `platform/`。
> `platform` 是 Python 標準函式庫的模組名，拿它當頂層套件名會遮蔽 stdlib——
> 這是實作階段才發現的，已由 `tests/architecture` 加測試釘住。
> 下面的樹以實際結構為準；模組職責與依賴規則不變。

---

## 1. 主要 repository tree

這是職責導向的主要結構，不是逐檔案 manifest；權威檔案清單以 Git tree 為準。

```
trapped-ion-systems-engineering/
├── README.md                      # ← 由 SSOT 生成，禁止手寫數字
├── LICENSE                        # Apache-2.0（見 §5）
├── NOTICE                         # 授權、clean-room 與 claim-boundary 聲明
├── pyproject.toml
├── capabilities.yaml              # SSOT ①：能力
├── quality_attributes.yaml        # SSOT ②：非功能性需求
├── demos.yaml                     # SSOT ③：展示案例
│
├── src/tisl/                      # 唯一的可執行核心（小而真）
│   ├── contracts/                 # 型別化契約 —— 其他所有模組只依賴這裡
│   │   ├── claims.py              #   ClaimLevel（有序）+ hardware_claim_eligible
│   │   ├── evidence.py            #   EvidenceBundle / Provenance / does_not_prove
│   │   ├── run.py                 #   RunConfig / RunResult / ScanAxis
│   │   ├── telemetry.py           #   LivePoint（run_id 必填）/ LifecycleEvent
│   │   ├── capability.py          #   能力宣告 + admission + 單次核准 token
│   │   ├── calibration.py         #   DataSource（決定能不能落盤）
│   │   └── ids.py                 #   RunId
│   ├── core/                      # 與 backend 無關的編排（且不碰檔案系統）
│   │   ├── ports.py               #   ExecutionAdapter protocol（port 定義在 core）
│   │   ├── lifecycle.py           #   phase × outcome × state_rev
│   │   ├── preflight.py           #   提交前 fail-closed 檢查
│   │   ├── broker.py              #   身分歸屬 / stale 拒絕 / 逾時 fallback
│   │   ├── pipeline.py            #   validate→preflight→execute→analyze→accept→record
│   │   ├── evidence.py            #   證據包組裝（唯一組裝點，由 A6 強制）
│   │   └── faults.py              #   失敗分類 × 重試決策
│   ├── adapters/                  # 唯一允許碰外界的地方
│   │   ├── sim.py                 #   確定性模擬 lane
│   │   ├── fake_hardware.py       #   假硬體：9 種故障注入
│   │   ├── artiq_sim.py           #   migration-compatible clean-room lane
│   │   ├── artiq_program.py       #   QASM/profile-driven compatibility lane
│   │   └── reference_awg.py       #   可探索的 synthetic instrument reference
│   ├── registry/                  # adapter 自動探索 + 唯一性驗證（新增只加檔不改檔）
│   ├── analysis/                  # fitter registry + typed readout analysis
│   ├── calibration/               # 校正基準 + fail-closed 寫入 gate
│   ├── compiler/                  # QASM subset、modalities、schedule 與 round-trip verifier
│   │   └── blocks/                # sequence block registry
│   ├── simulation/                # ideal state-vector 與 synthetic experiment models
│   ├── optimization/              # circuit/control optimization contracts
│   ├── automation/                # composable device plans、locks 與 compensation
│   ├── automation_profiles/       # bundled declarative automation profiles
│   ├── device_db/                 # bundled reference device profiles
│   ├── kernels/                   # clean-room ARTIQ-like API-shape execution lane
│   ├── service/                   # HTTP + SSE backend（stdlib only；不掛載 browser UI）
│   │   ├── api.py                 #   route table / method / role / schema binding
│   │   ├── api_schemas.py         #   Draft 2020-12 request/response/error catalog
│   │   ├── http_runtime.py        #   bounded transport + loopback/payload helpers
│   │   ├── http_bootstrap.py      #   server/controller composition root
│   │   ├── app.py                 #   thin Handler transport/decode/dispatch/encode facade
│   │   ├── http_*_routes.py       #   catalog/workspace/compute/run/streaming owners
│   │   ├── runs.py                #   public RunManager orchestration facade
│   │   ├── run_admission.py       #   capacity + Run ID claim/rollback transaction
│   │   ├── run_execution.py       #   worker + durable intent + terminal settlement
│   │   ├── persistence.py         #   public SQLite control-store facade
│   │   ├── control_store_backend.py # abstract hooks + shared capacity models
│   │   ├── control_store_records.py # inhibit/plan/idempotency/audit
│   │   ├── control_store_run_journal.py # run journal/finalization/query
│   │   ├── control_store_capacity.py # storage/admission calculations
│   │   ├── control_store_validation.py # schema/canonical/cross-binding checks
│   │   └── control_store_recovery.py   # single-transaction restart recovery
│   ├── gui/                       # optional PyQt6 client；只透過 versioned API
│   │   ├── main_window.py         #   composition root + presentation-layer API orchestration
│   │   ├── window_start_actions.py #  header START ownership + circuit submission chain
│   │   ├── scan_tab.py            #   scan state/controller facade
│   │   ├── scan_{layout,workspace,sequence,run}.py # cohesive scan owners
│   │   ├── scan_sections.py       #   shared scan section/widget construction
│   │   ├── fullstack_tab.py       #   fullstack state/auto-compile facade
│   │   ├── fullstack_{layout,workspace,circuit,hardware,automation,control}.py # owners
│   │   ├── fullstack_sections.py  #   shared fullstack section/widget construction
│   │   ├── circuit_gallery.py     #   standalone catalog-card renderer；正式 workspace 不掛載
│   │   ├── circuit_svg.py         #   safe abstract/primitive circuit SVG renderer
│   │   ├── livepoint.py           #   typed counts/probability/readout view registry
│   │   └── defaults.py            #   neutral cross-tab defaults
│   ├── circuit_catalog/           # packaged 28-circuit manifest + editable QASM resources
│   ├── scan_store.py               # server-owned Scan profiles；includes 33-point 2Q parity phase
│   ├── analysis/                   # scalar + typed-LivePoint observable fit registry
│   ├── atomic_io.py               # POSIX atomic replace + file/directory fsync
│   ├── records.py                 # 證據落盤 / 讀回 / 十環節溯源
│   ├── schema_impact.py           # callable-bound schema impact registry
│   └── cli.py                     # run / replay / trace / faultlab / devices / serve
│   [尚未實作：bench/（D9）、adapters/recorded_replay（D7）、persistent agent（D12）]
│
├── demos/                         # D1–D14 catalog；11 個 runnable、D7/D9/D12 planned
│   ├── d01_live_point/            # ✅ runnable
│   ├── d02_software_sim/          # ✅ runnable
│   ├── d03_compiler_verify/       # ✅ runnable
│   ├── d04_scan_autocal/          # ✅ runnable
│   ├── d05_extensible_backend/    # ✅ runnable
│   ├── d06_photon_readout/        # ✅ runnable
│   ├── d08_failure_lab/           # ✅ runnable
│   ├── d10_traceable_evidence/    # ✅ runnable
│   ├── d11_schema_impact/         # ✅ runnable
│   ├── d13_artiq_daxsim/          # ✅ runnable
│   ├── d14_laser_free_compiler/   # ✅ runnable
│   └── README.md                  # demos.yaml + entrypoint discovery 的生成物
│
├── evidence/                      # Evidence policy/scaffold；尚無 committed gallery
│   ├── README.md                  # claim level 與 publication policy
│   └── templates/                 # 空 scaffold；模板內容尚未建立
│   [尚未實作：各級模板、scope replay gallery（D7）、representative runs]
│
├── tools/
│   ├── render_ssot.py             # SSOT → README / HTML atlas / demo catalog
│   ├── render_profiles.py         # 產生並檢查 bundled device profiles
│   ├── check_publication.py       # fail-closed tree + complete-history publication scan
│   └── build_public_snapshot.py   # allowlisted one-root-commit public candidate
│
├── docs/
│   ├── ARCHITECTURE_OPTIONS.md
│   ├── REPOSITORY_BLUEPRINT.md
│   ├── DEMO_CATALOG.md
│   ├── QUALITY_ATTRIBUTES.md
│   ├── EVIDENCE_MODEL.md
│   ├── PUBLICATION_BOUNDARY.md
│   ├── QUALITY_GATES.md
│   ├── SUPPORT_MATRIX.md
│   ├── TEAM_BUILDING_PLAYBOOK.md
│   ├── IMPLEMENTATION_ROADMAP.md
│   └── CAPABILITY_MAP.html        # 生成物
│
├── tests/
│   ├── contracts/                 # 契約測試（跨模組）
│   ├── architecture/              # 架構測試（依賴方向、無硬編主機）
│   ├── failure_lab/               # 9 種故障注入
│   ├── integration/               # HTTP/CLI/GUI/demo vertical slices
│   ├── daxsim/                    # clean-room API-shape compatibility tests
│   └── unit/
│
└── .github/workflows/ci.yml
```

---

## 2. 各 module 責任

| Module | 責任 | **不**負責 |
|---|---|---|
| `tisl/contracts/` | 定義所有跨模組型別；claim level 是型別不是字串 | 任何邏輯、任何 I/O |
| `tisl/core/` | 編排順序、狀態機、失敗分類、證據組裝 | 知道任何具體 backend 的存在 |
| `tisl/adapters/` | 與外界互動（模擬器、假硬體、reference instruments） | 決定流程順序 |
| `tisl/registry/` | 探索與註冊 adapter descriptor，驗證 backend id 唯一性 | fitter 或 block registry |
| `tisl/analysis/` | fitter registry、readout 判別、統計 | 資料從哪來 |
| `tisl/compiler/` | 電路降階、schedule 與 bounded round-trip regression | 實體裝置執行或 formal QCEC |
| `tisl/optimization/` | circuit/control optimization | 宣稱物理 fidelity |
| `tisl/service/` | HTTP/SSE 邊界、串流、取消 | 業務規則（一律委派 core） |
| `tisl/gui/` | PyQt6 presentation 與 API client | 直接 import backend 或執行實驗邏輯 |
| `demos/` | 展示與教學；每個 demo 是 TISL production API 的一種用法 | 定義任何新契約 |
| `evidence/` | 證據政策與未來 gallery 的 scaffold | 產生真實資料或代表已有 gallery |
| `tools/` | SSOT 生成與檢查 | 執行期邏輯 |

---

## 3. Dependency boundaries（架構測試強制）

```
contracts  ←──────────────────────────────┐
    ↑                                     │
  core  ←── registry ←── adapters         │
    ↑          ↑                          │
 analysis  compiler  optimization         │
    ↑          ↑        ↑                 │
    └──────  service  ──┘                 │
                ↑                         │
              demos ──────────────────────┘
```

強制規則（`tests/architecture/` 斷言）：

| # | 規則 | 理由 |
|---|---|---|
| A1 | `contracts/` 不得 import 本 repo 任何其他模組 | 它是所有人的共同語言，不能有方向 |
| A2 | `core/` 不得 import `adapters/` 的具體實作，只能依賴 `contracts` 與 registry 取得的協定 | 「同一 core、不同 adapter」的結構保證 |
| A3 | `service/` 不得包含業務規則（判定、驗收、狀態轉移） | 避免 HTTP 層與 CLI 層行為分歧 |
| A4 | `demos/` 不得定義新契約 | demo 必須是 TISL production API 的用法，不是第二個平台 |
| A5 | 全 repo 不得出現硬編 IP / 實驗室主機名 | portability + 不洩漏內部網路 |
| A6 | 任何產生結果的路徑都必須經過 `contracts.evidence.ClaimLevel` | 沒有 claim level 的結果在型別上不存在 |

A6 是這個 repo 的核心不變式：**「產出一個沒有標明證據等級的結果」在型別系統上是不可能的。**
這把「結果必須攜帶證據邊界」從寫作習慣變成型別與測試強制。

---

## 4. 生成物與手寫物的界線

| 檔案 | 來源 | 誰維護 |
|---|---|---|
| `README.md` | 三份 SSOT + repository measurements | `tools/render_ssot.py` 生成，禁止手改 |
| `docs/CAPABILITY_MAP.html` | `capabilities.yaml` | 生成 |
| `demos/README.md` | `demos.yaml` + discovered `demos/d*/run.py` | 生成 |
| `docs/DEMO_CATALOG.md` | `demos.yaml` 的敘述版 | 手寫；結構化規格仍以 YAML 為準 |
| `docs/QUALITY_ATTRIBUTES.md` | `quality_attributes.yaml` 的敘述版 | 手寫；結構化規格仍以 YAML 為準 |
| `evidence/README.md` | evidence gallery policy | 手寫；目前不宣稱由 renderer 管理 |
| 三份 `*.yaml` | — | 手寫（唯一真相源） |
| `docs/*.md` 的敘述 | — | 手寫 |

CI 跑 `python tools/render_ssot.py --check`：重新生成受管理的生成物並與 committed 版本 diff，不符即 fail。
**這直接封掉手寫文件數字漂移的風險。**

---

## 5. 授權選擇：Apache-2.0

不用 MIT 的理由：

- Apache-2.0 帶明確的**專利授權條款**與**貢獻者條款**，對可能涉及機構 IP 的專案較安全
- 有 `NOTICE` 機制可正式聲明出處與歸屬，而不是把歸屬塞在 README
- 對企業採用者友善（見使用者既有的授權立場：Apache/MIT/BSD 為綠燈）

`NOTICE` 內容要點：本 repo 是為公開展示而**獨立實作**的參考平台；
其設計受作者在離子阱控制系統上的工作啟發，但**不包含任何來自
非公開 repository 的原始碼、資料或證據**。

---

## 6. 明確不建立的東西

| 不建 | 理由 |
|---|---|
| 微服務 / 訊息佇列 / 容器編排 | 單機平台，加了是扣分 |
| 第二套文件入口 | SSOT + 生成物已足夠 |
| 資料庫抽象層 | SQLite 直用即可，加抽象是過度工程 |
| Browser 前端框架 | 已退役；桌面 UI 使用 optional PyQt6，後端只提供 HTTP/SSE API |
| 對未授權 private material 的 submodule 或連結 | 無法公開驗證，且會混淆 clean-room provenance |
