# Control stack decisions

本檔給維護者與 agent 使用。公開導覽見 [`docs/CONTROL_STACK.html`](docs/CONTROL_STACK.html)。

## 2026-08-24 — site/ 以線上部署為準，GIF 工具鏈保留但不發佈

- `main` 與 `feature/autocal-p5-gui` 從 `fdb0c4c` 分岔後長出兩套作品集：main 走
  bundled GIF，feature 走 inline SVG 並被實際部署到 gh-pages。線上是 recruiter 唯一
  看得到的東西，因此 `site/` 一律以已部署的版本為準，逐頁 byte-identical 比對確認。
- GIF 產生器、DejaVu 字型與 publication scanner 的二進位消毒器**全部保留**。feature
  分支當初把 `ALLOWED_BINARY_ASSETS`、`PINNED_BINARY_SHA256`、GIF metadata 解析器整段
  刪除；字型仍在 repo 內，刪掉這段等於讓未釘選的二進位失去掃描覆蓋，是安全倒退。
- 產生器預設輸出從 `site/` 改到 `build/`（已 gitignore，且在 scanner 的 SKIP_DIRS）。
  否則跑一次產生器就會在 `site/` 留下未預期檔案，讓 `verify_portfolio_site.py` 的
  精確 allowlist 失敗。
- `PAGES_BOUNDARY_MARKERS` 跟著站走，改為 `physical-ion verified capability count: 0`。
- 移除 `test_committed_gif_is_a_fresh_render_of_the_bundled_fonts`：它的標的（committed
  asset）不再存在，而跨主機可重現性已由 `test_external_output_is_deterministic` 涵蓋。
  消毒器測試改為自行 render 一張真 GIF，不再依賴發佈產物。

## 2026-08-15 — 2Q parity phase scan 屬於 Scan，fit 直接讀 typed joint counts

- Fullstack 的 Bell even／odd profile 是單一 circuit 的 computational-basis parity
  範例；它們可以顯示一次 counts/parity，但不是 phase scan，也不能證明 coherence。
- Phase-dependent parity 是多點 experiment，因此由 server-owned Scan profile
  `18_magic_2q_parity_phase` 擁有。Fullstack 只提供明示的 handoff 按鈕，不在
  Circuit one-shot 路徑內偷偷迴圈提交 33 次。
- profile 準備 |Φ+⟩，掃 compiler 回傳的 `gate:rz.phase_turns`，再對兩顆 qubit
  做 analysis-basis rotation 與 typed joint readout。使用 RZ address 是刻意的：
  schedule reconstruction 對任意 RZ phase 有完整語意；不能把任意 RX/RY pulse
  phase 當成相同契約。
- 顯示點數固定為 33：`0, 1/32, …, 31/32, 1`。最後一點是 closed-cycle
  endpoint，留在 LivePoint/evidence 供 closure 檢查；least-squares 只吃前 32
  個唯一 phase，避免 phase zero 被雙倍加權，並另外回報 `closure_error`。
- 分析 registry 新增 point-aware projector。`parity_phase` 從完整 `LivePoint` 的
  exactly-two-qubit counts 計算 Σ(-1)^popcount P(state)，不使用 adapter 歷史上定義
  為第一顆 qubit bright probability 的 `y`。缺 joint counts、bin 數或 qubit 數不符
  時 fit fail closed；execution adapter 不因選了某個分析器而改寫遙測語意。
- 此 reference lane 的結果最高仍是 `software_simulated`。33 點曲線與高 R²
  只驗證 compiler/simulator/readout/analysis/GUI vertical slice；不證明實機 Bell
  coherence、entanglement、gate fidelity、tomography，也不是 1Q/2Q RB campaign。

## 2026-08-06 — `eleqctron` 解讀為 eleQtron

- 使用者原文的 `eleqctron` 視為德國 trapped-ion 公司 **eleQtron** 的拼寫變體。
- 公開資料顯示 eleQtron 以 MAGIC（Magnetic Gradient Induced Coupling）和 microwave/radio-frequency control 描述其 trapped-ion 路線：<https://eleqtron.com/en/product/>。
- DLR QCI 的 QSea II 公開頁也描述 eleQtron 提供 MAGIC quantum processor hardware：<https://qci.dlr.de/en/qsea-ii/>。
- 本 repo 只據此選擇 `microwave_nearfield` modality 與 MAGIC reference profile；沒有使用、推測或聲稱相容任何 eleQtron 私有 protocol、firmware、校正資料或硬體介面。

## 2026-08-06 — ARTIQ-like ergonomics，不是 ARTIQ compatibility layer

- 保留可比較的概念：declarative device database、aliases、`get_device()`、`setattr_device()`、`build → prepare → run → analyze`、lifecycle events、headless service 與 GUI。
- 不保留 ARTIQ runtime、kernel language、RTIO compiler、scheduler wire protocol、dataset database、device drivers 或 binary compatibility。
- `src/tisl` 與新測試的接受條件是零 ARTIQ/DAX import。這是 clean-room design，不是 fork、wrapper 或 drop-in replacement。
- 對標依據是公開 ARTIQ manual 的 environment/device database 與 experiment API：<https://m-labs.hk/artiq/manual/environment.html>、<https://m-labs.hk/artiq/manual/core_language_reference.html>。

## 2026-08-06 — Device database 是 strict JSON SSOT

- 唯一 bundled reference database 是 package resource `src/tisl/device_db/magic-reference.json`。
- JSON 只含資料；禁止 `eval`、`exec`、module/class import path resolution。
- Core loader fail-closed 驗證 schema version、unknown fields、types、duplicates、aliases 與 JSON safety。
- Composition root 必須以 Python mapping 明示注入 driver factories。JSON 中的 driver id 只是 opaque key。
- Service、CLI、examples 都讀同一 resource；不得再維護第二份 programmatic `DeviceSpec` 清單。

## 2026-08-06 — stdlib API、optional PyQt 與零核心 runtime dependencies

- HTTP/SSE 使用標準函式庫；API 路由由 `service.api.ROUTES` 單一表驅動。Service 不 mount browser frontend，也不 import Qt。
- 操作介面是 optional PyQt6 desktop，只能透過版本化 `/api/v1` 存取 backend；headless runtime 仍維持零第三方 dependency。
- 優點：clone 後可直接執行、供應鏈面小、離線環境一致。
- 取捨：沒有 framework middleware、OpenAPI generator、authentication/session layer 或 production-grade async server。
- 因此 bundled service 預設只適合 localhost/reference use；真實 lab write path 必須另加 authentication、authorization、TLS、audit 與 hardware interlock。

## 2026-08-06 — Device 是 resource，method 才是 automation block

- 每個 `DeviceSpec` 是需要鎖住的 resource；每個 allowlisted method 自動映射成 `device:<device>.<method>` block。這避免把有狀態的 instrument instance 誤當成可任意複製的 workflow node。
- `tisl.automation-profile/v1` 是純 JSON composition：typed parameters、ordered prepare/run/finalize steps、optional compensation。外部 profile 用 `TISL_AUTOMATION_PROFILE_DIR` 加入；禁止覆寫 bundled id，符合 Open/Closed Principle 並維持 plan identity。
- Compile 必須在 driver factory 建立前完成 alias canonicalization、method allowlist、scalar bounds 與 bounded JSON schema validation。Plan hash涵蓋完整 action/compensation，execution 一次鎖住所有 resources；failure 在鎖內逆序補償。
- Execute request 必須帶 compile 回傳的 exact `plan_sha256`；profile 或 parameter 改變即拒絕。每個 action timeout 上限 300 秒、整份 plan return budget 上限 1800 秒；同步 driver 無法被 Python 安全終止，逾時後只能回報 `indeterminate`、保留 lock 並 quarantine 共用 resource group，不得聲稱補償成功。
- Raw HTTP device call 只允許 simulated transport；physical/local/remote transport 必須另接經授權、interlocked executor。`allow_physical` 是 composition-root capability，不可由 HTTP payload 指定。

## 2026-08-06 — Dense readout 與 GUI terminal 的有界邊界

- Reference lanes 的 joint outcome 是 dense `2**n` tuple，因此 `RunConfig` 在 worker 建立前硬性限制最多 12 qubits；這是記憶體安全界線，不是物理能力宣稱。
- Pipeline 先完成 evidence 再由 `RunManager` 發布 terminal-outcome lifecycle；SSE terminal 因此保證對應的 `GET /runs/{id}` 已是 `done: true`，避免 GUI 把尚未完成的 evidence 誤標為 Done。
- Scan workspace 將 input、run monitor 與 LivePoint 合併在 `Input / Run / LivePoint`：外層 QSplitter 左側是整合 Experiment template 與 Registered device profile 的 Experiment Setup，中間是可垂直調整的剩餘 inputs/run，右側是 LivePoint。Setup 與 LivePoint 都可收合、拖曳縮放並持久化尺寸。LivePoint 三個視圖只讀 typed per-qubit marginals，不從 aggregate curve 猜 qubit readout。

## 2026-08-06 — AutoCalibration preview 與真實 writeback 分權

- Recipe/DAG 可以在 synthetic lane 上測試 candidate extraction、fit-quality gate、TTL、upstream hash propagation 與 recalibration ordering。
- Calibration baseline writeback 是較高權限：只接受 server-side `TrustedEvidence` capability object且資料來源必須是真實量測。Client JSON 不能把自己升級成 `real`。
- Bundled service 沒有 trusted-real provider，因此公開 API 的 preview 可用、commit 固定 fail-closed。這不是未處理的例外，而是避免 synthetic calibration 污染 baseline 的安全邊界。

## 2026-08-06 — Optimization 與 simulation 的證據邊界

- `compile_optimize_simulate()` 使用 deterministic passes，逐 pass 以 ideal statevector fidelity 拒絕語意退化。
- Ideal simulation 不包含 decoherence、crosstalk、calibration drift、readout discrimination、electrical timing 或 hardware fidelity。
- MAGIC profile 和 reference devices 都是 simulated reference，且明示 `vendor_certified: false`。
- 軟體結果不得提升為 physical/electrical claim；證據等級仍由既有 `EvidenceBundle` 規則控制。

## 2026-08-07 — GUI workspace 與 compiler representations 分層

- Automation 與 AutoCal 是頂層 workspace；它們沿用同一個 API-backed controller lifecycle，但不再藏在 Quantum Fullstack 的內部分頁。
- 四個 operator workspace 的第一個子分頁都由 inputs 開始。Scan 使用整合的 `Input / Run / LivePoint`，Evidence 獨立；Automation 與 AutoCal 的第一頁是 `Input Parameters`；Quantum Fullstack 的第一頁是包含 QASM 與 profile controls 的 `Input Parameters`。
- Quantum Fullstack 預設落在 `Input Parameters`；QASM 與 device profile session overrides 都在此管理。API catalog bootstrap 完成後會自動 compile 預設 QASM，QASM 或 profile 改變後以 400 ms single-shot debounce 再 compile。手動 `Compile now` 保留，且自動與手動路徑共用相同的 fingerprint/request-id stale-response 防護。
- Fullstack 的 `Input Parameters` 是結構化 session-override workspace：identity/routing/notes 唯讀，globals、channel numeric controls、per-qubit calibration 與 QASM 可編輯。它不提供虛假的 Save；registered baseline 不變，Reset 可回復。修改後同一份完整 profile snapshot 與 hash 會供 Fullstack compile/program/control、Scan sequence compile 與 run 使用，並使所有舊 preview/plan 失效。
- Scan 的 Profile pane 只顯示 effective profile 的結構化摘要，不再把 registry JSON 當 UI。Profile detail 由既有 versioned API 讀取；session override 不會被提升為 trusted calibration writeback。
- Circuit compile response 明示 `abstract_circuit`、`primitive_circuit`、pulse schedule 三層。這是本 repository 的公開 contract；實作與測試只引用本 repository 內可重現的來源，沒有依賴私有程式碼。
- Abstract/Primitive 頁面以 bounded static SVG 畫 qubit wires、control/target、native rotation、XXPhase 與 measurement；禁止 script、external resource 與 `foreignObject`。SVG 可縮放，operation table 保留作可存取、可稽核的精確 read-back。
- Control optimizer registry 擁有 `scan_bindings` contract。Optimizer 決定結果欄位對應哪個 registered sequence block parameter、是 axis 還是 setpoint，以及建議 sweep range；GUI 不用名稱相似度猜 mapping。
- Compile 與 control-optimization request 都綁定 canonical input fingerprint 與 monotonic request id；QASM、profile、optimizer 或 parameter 改變後，晚到的 response 不得覆蓋新狀態。Optimization response 還必須匹配 registry profile hash。
- 套用 optimization 會在 Scan 邊界再次驗 profile id/hash，再原子更新 sequence setpoints、替換 Scan axes 並使舊 compile plan 失效。Rabi 的 duration 是 axis、amplitude 是 setpoint；MS 只把 duration 作 axis。Segmented MS phases 仍不冒充單一 scalar gate parameter。

## 2026-08-07 — Structured contract UI 與單一 presentation source

- 一般 operator workflow 不顯示 raw JSON。唯一允許的文字 DSL 是 QASM；Scan block parameters、Device arguments 與 nested AWG segments 都由 server-owned schema 產生 typed controls 或 record table。
- `src/tisl/gui/structured_views.py` 是唯一 presentation primitive source，負責 Summary、record table、tree、limitations/list、event timeline 與 schema form。各 workspace 只負責 request identity、state wiring 與 domain layout，不複製 defaults、bounds、required 或 nested schema。
- API payload/contract 仍是唯一資料來源；`StructuredContractView` 保存完整 detached payload，再投影所有已知與未知欄位。畫面不靠 rendered strings 重建 request，也不維護第二份不完整 schema。
- Automation 將 Profile、Compiled Plan、Execution Trace 保存為三份同頁 snapshot；AutoCal 將 Dependency Graph 與 Candidate Preview 並存。後續 response 不得覆蓋建立它所需的上下文。
- Evidence 缺失或缺必要欄位時 fail closed 顯示 contract violation，不得拿一般 run info 冒充 evidence。Live events 使用 table-backed timeline；canonical event export 僅供測試/匯出，不是 primary UI。

## 2026-08-07 — Global START 與 EMERGENCY STOP

> **第二點已於 2026-08-11 被推翻**，見本檔〈2026-08-11 — Header START 依 workspace 分派〉。其餘各點仍然有效。

- PyQt header 提供全域 `START` 與 `EMERGENCY STOP`，操作模型對齊 ARTIQ dashboard 的 submit/schedule/request-termination lifecycle；不 import ARTIQ，也不聲稱 binary、gateware 或 protocol 相容。
- ~~`START` 只提交目前 Scan 的 API-owned request，並服從既有 compile freshness 與 submission lock。它會切回 Scan workspace，不能繞過 disabled Run scan。~~（已由 2026-08-11 決定取代）
- `EMERGENCY STOP` 對 active run 請求 terminate；若 submission 尚未取得 run id，先鎖住 START，等 run id 回來立即 terminate。終止在 point boundary 發生並保留 partial evidence。
- 這是 software termination，不是實體 interlock、斷電、RF inhibit 或 hardware safe-state 保證；GUI tooltip 與狀態列必須明示此邊界。

## 2026-08-08 — Versioned Plugin Platform 與不相容 runtime 隔離

- 新 execution backend 以 `tisl.execution_adapters` Python entry point 發布 `PluginDescriptor v1`；registry 以單一鎖定 snapshot 原子 discovery。重複 ID、載入錯誤或 malformed descriptor 使整次 refresh fail closed，不保留半套 catalog。
- descriptor 是 GUI 與 server 的共同 schema SSOT。PyQt 只負責提早提示；server 一律 canonicalize、套用 default、檢查 type/bound/step/encoded size，並在 adapter 建構前執行 global 與 per-plugin work/concurrency admission。
- catalog 只含 bounded JSON-safe data，不含 factory。runtime evidence 保存 plugin implementation version 與 descriptor+source `identity_sha256`；hardware PREPARE/START 將 identity 視為 approval boundary，變更即要求重新 prepare。
- 已審核的客製 Python 走 `SubprocessScriptAdapter`：argv/cwd/env 由 server 固定、`shell=False`、bounded JSONL、process-group cleanup、silent cancel、side-effect-sensitive no pre-point retry。這是 trusted code boundary，不是 OS sandbox，也不提供任意 code upload。
- ARTIQ／vendor dependency 走獨立部署的 `RemoteBridgeAdapter`。TISL client 不 import ARTIQ/DAX/vendor runtime；gateway 擁有 allowlist、scheduler/device admission、credential、TLS、interlock 與 physical acceptance。client integration success 不提升成 ARTIQ compiler、RTIO、gateware 或 physical-ion evidence。
- 現有 dense result 仍受 12-qubit admission boundary；更多 qubits 必須先採 sparse/marginal/chunked artifact 與 streaming analysis，不得只提高 `2**n` 常數。

## 2026-08-11 — Header START 依 workspace 分派

- 使用者明示推翻 2026-08-07 的「`START` 只提交目前 Scan」。Header START 現在依當前 workspace 改變 label、accessible name、tooltip 與行為：Scan → `START SCAN`（提交 Scan run）；Quantum Fullstack → `SUBMIT CIRCUIT`（以 Scan 的 program lane 提交電路）；Automation → `START AUTOMATION`（必要時先 preflight，通過後自動 execute）；AutoCal → `START AUTOCAL`（preview candidate）；Parameters 沒有可啟動動作，按鈕停用。
- 呈現與 dispatch key 只有一份真相：`src/tisl/gui/defaults.py` 的 `WORKSPACE_START_ACTIONS`。GUI 與測試都讀它，不各自硬編字串。
- START 不再切換分頁。舊行為會強制跳回 Scan workspace；現在每個 workspace 就地執行自己的動作，按鈕不把 operator 從當前脈絡拉走。
- 執行邊界沒有放寬。Run 仍然只從 `POST /api/v1/runs` 產生；`SUBMIT CIRCUIT` 走的是同一條 Scan program-lane 路徑，保留 compile freshness 與 submission lock。~~lane 不是 program lane 時 fail closed 拒絕，不會替 operator 改寫 Scan 設定。~~（此句已由 2026-08-12 決定取代）
- Automation 的兩段式 preflight → execute 契約不變。自動串接只是把 compile 成功立刻接上 execute，`plan_sha256` 仍必須對應當下參數；期間任何參數變動都會作廢 plan 並取消該次自動執行。
- AutoCal 仍然只有 preview。`POST /api/v1/autocalibration/commits` 維持 fail-closed（見〈2026-08-06 — AutoCalibration preview 與真實 writeback 分權〉），START 不提供 commit 路徑。
- `STOP RUN` 維持 Scan-only。它終止的是 run，而 Automation execute 與 AutoCal preview 是單次 compute request，沒有 run id 可終止；不為了對稱而假造一個停止語意。

## 2026-08-12 — SUBMIT CIRCUIT 自備前置，program lane 由 catalog 判定

- 使用者回報「要先去 Scan 設定才能提交電路」很怪。`SUBMIT CIRCUIT` 因此自己負責前置：必要時把 Scan lane 切到接受 QASM 的 backend、必要時 compile sequence，全部就緒才提交。Operator 在 Quantum Fullstack 按一次就會跑，不必先切分頁做設定。
- 這推翻 2026-08-11 的「lane 不是 program lane 時 fail closed 拒絕，不會替 operator 改寫 Scan 設定」。改寫是刻意的：Scan lane 是共用的 parameter-workspace 狀態，切換會持久化並在 status bar 說明，operator 看得到發生了什麼，而不是被一個永遠拒絕的按鈕擋住。
- 前置是有界的狀態機而不是重試迴圈：workspace latch 未釋放時不動作，compile 最多重試 `CIRCUIT_COMPILE_ATTEMPTS` 次（workspace revision 會反覆使 plan 失效），compile 被拒或超出次數就取消整次提交並在 status bar 說明原因。提交進行中 START 停用，避免重複送 run。
- 「哪些 lane 算 program lane」改為讀 lane catalog 的 `accepted_program_kinds`，不再用 adapter id 做 `"program" in id` 子字串比對。未宣告該欄位的 lane 依 `AdapterCapability` 的預設 `("none",)` 視為不接受 program，fail closed。這同時修掉一個真實風險：名字含 program 但不收 QASM、或收 QASM 但名字不含 program 的 plugin 都會被判錯。
- 執行邊界仍未放寬：run 只從 `POST /api/v1/runs` 產生，compile freshness 與 submission lock 都保留，QASM 仍由 Quantum Fullstack 擁有並在提交時附進 extras。

## 2026-08-12 — Quantum Fullstack 自己選 execution backend

- 電路原本被動吃 Scan 當下的 lane，`SUBMIT CIRCUIT` 只好去劫持它；這產生語意不一致的 run（sim 模板的 extras 被送進 program lane）。Fullstack 因此擁有自己的 `Execution backend` 選擇器，`SUBMIT CIRCUIT` 提交操作者明確選定的 backend，Scan lane 跟著這個明示選擇走，不再是隱藏的副作用。
- 清單完全由 server 的 lane catalog 產生：只列 `accepted_program_kinds` 含 `qasm` 的 lane，GUI 不硬編任何 backend id，plugin 新增一條 QASM lane 就自動出現。這保留了「加一個 backend＝加一列」的擴充性質，但真相來源是 server 契約而不是 client 端的本地對照表。
- Public run path 拒收的 lane（`requires_human_approval` 或非 `synthetic`）**照列但停用**，不從清單裡消失。隱藏會讓操作者以為那條 lane 不存在；顯示並停用則同時傳達「存在」與「你不能從這裡啟動它」。自動選取永遠落在可用的 lane 上。
- 每個項目與說明列都標出該 lane 的 `max_claim_level` 與是否 synthetic。GUI 不得因為使用者選了某個 backend 就提升證據等級；claim ceiling 仍由 server 決定。
- 失敗的 run 由 GUI 如實轉述 server 的 `fault.user_message` 與 `suggested_action`，不在呈現層重寫規則。先前嘗試在 GUI 自行檢查 qubit 數已撤除：那是 compiler 的契約，複製到第二處會漂移，而且切模板會清空 GUI 手上的 compile 結果，檢查時機不可靠。

## 2026-08-12 — 暫不新增 lane `selectable` 契約欄位（保守預設，待翻案）

- 背景：backend 選擇器目前從 `synthetic` 與 `requires_human_approval` **推論**哪條 lane 可以被操作者選取。另一種做法是在 lane capability 上新增明示欄位（例如 `selectable`／`offer_in_ui`），由 server 直接宣告「這條 lane 是否該出現在一般提交介面」。
- 決定：**暫不新增**。目前 catalog 的 6 條 lane 全為 synthetic 且無 approval gate，推論結果與明示宣告等價；新增欄位要同時動 capability 契約、API schema catalog、plugin SDK、conformance test 與 GUI，屬於為尚未存在的問題預先建設。
- 翻案觸發條件：一旦出現「技術上能跑、但不該提供給操作者選取」的 lane（例如 harness/dev 專用、或 readback 契約不同的 kernel），推論就會把它暴露出去，屆時必須改成明示欄位。這是有先例的失敗模式，不是假想。
- 本條在使用者的指示句被截斷、無法取得其明示限制的情況下依保守預設作成，記錄於此供翻案。

## 2026-08-12 — 完成的 run 一律聲明證據等級，不得只回報終態

- 使用者對 backend 選擇功能的限制是：**模擬不能冒充真結果**。原本從 Quantum Fullstack 送出的電路完成後，header 只顯示 `READY · COMPLETED`，claim level 與 `does_not_prove` 都在 Scan 的 Evidence pane —— 而操作者不在那一頁。一個綠色終態徽章配上沒有等級脈絡的結果，正是「software green 冒充 physical evidence」的入口。
- 因此 header 徽章與共用 status bar 都必須附上該次 run 的 claim level，成功與失敗一視同仁。文字直接引用 server evidence 的 `claim_level` 與第一條 `does_not_prove`，GUI 不改寫也不弱化。
- Evidence 缺失或沒有 `claim_level` 時，徽章顯示 `NO EVIDENCE`、status bar 明說「evidence contract violation：沒有回報 claim level，此結果不證明任何事」。fail closed 到「不證明任何事」，不是靜默省略等級。
- 這條與既有 evidence 不變式一致，並把它延伸到「操作者實際在看的那一頁」，而不只是 Evidence pane。

## 2026-08-12 — Header START 的擁有權從 window 拆成 cohesive owner

- `main_window.py` 的宣告職責是 composition root 與 presentation-layer API orchestration。但 header START 的 workspace 分派、gate、以及 `SUBMIT CIRCUIT` 背後的 lane→compile→submit 有界狀態機累積下來，讓它從 634 行長到 861 行，成為 GUI 最大的模組並同時擁有三種職責。
- 這與 repo 既有的拆法不一致：`scan_tab.py`／`fullstack_tab.py` 是薄 facade（各 <100 行），職責拆進 `scan_{layout,workspace,sequence,run}.py` 與 `fullstack_{layout,workspace,circuit,automation,control}.py` 這些 cohesive owner mixin。
- 因此新增 `gui/window_start_actions.py`／`WindowStartActionMixin`，由 `ControlStudio` 以相同方式組合。`main_window.py` 回到 640 行，只留 composition、API wiring、parameter-workspace 與 run lifecycle。
- `tests/architecture/test_gui_modularity.py` 原本只釘 tab facade，window 完全沒被涵蓋 —— 這正是漂移沒被發現的原因。現在補上 window 的行數上限（700，因為它比 tab facade 合理地大）與擁有權不重疊斷言；還原拆分會使該測試失敗。

## 2026-08-17 — AutoCal 是三台狀態機：node 新鮮度派生、值的 tier 持久化、執行 journal

- node 的 fresh / stale / unverified / check_only **永遠由值與時鐘算出**（同 `core/lifecycle` 的「單一寫入源、多視圖派生」）；落盤成獨立欄位一定會與值脫節。因此 resume 免費：重跑 plan 會跳過已 fresh 者。
- 值有自己的 tier 狀態機（proposed → staged | rejected；staged → baseline 只經 `TrustedEvidence` + `DataSource.REAL` + 唯一的 `baseline_gate`）。合成值可 staged 讓閉環收斂；baseline gate 一行不動，bundled 發行沒有 trusted-real provider → baseline 恆空。
- node 執行是第三台（phase × outcome，派生字串），全部 journal；報告聲明證據等級與 `does_not_prove`。
- 完整設計與 P1–P4 交付紀錄：[`docs/AUTOCAL_DESIGN.html`](docs/AUTOCAL_DESIGN.html)。

## 2026-08-17 — Procedure registry 與 engine ignorance（A7）

- node = 外殼（scope / produces / depends_on / valid_hours）+ 受契約約束的 procedure（`describe / validate / plan / execute`）。kind 由 registry 提供；引擎（graph / dag / staleness / planner / runner / repository）不得 import 具體 kind，也不得依 kind id 分支——`tests/architecture` A7 鎖住。
- 「任意擴展」的邊界是契約三不變式：不執行就能宣告 reads / produces；`plan()` 說會提交什麼；回固定型別 `NodeOutcome`。dry-run 只呼叫 `plan()`，submit port 拒絕，不 staging——第三方 kind 忽略 `dry_run` 也提交不了。

## 2026-08-17 — 校正狀態用 SQLite（stdlib），自己的 DB，repository port

- 需求是 CLI / service / GUI 多 process 同時讀寫、stage 與 journal 同交易、per-key 歷史與時點快照——JSON 整檔重寫在第一個需求就開始說謊。與 `service/persistence.py` 同一套判斷（WAL、FULL、`user_version`、開檔 verify 欄位與 partial unique index）。
- 不併入 control store：層向會成環（`calibration/` 不得 import `service/`），且 run 關聯用 `run_id` 查回即可。JSON 只作 export / import 交換格式；匯入逐列重算 content hash 並過 baseline gate。

## 2026-08-17 — 參數 key = profile schedule 位址 + scoped 後綴；MANUAL = unverified；scoped 節點無 scope 不評估

- `produces` / `updates.target` / `run.axis.address` 必須是宣告 profile 上 `addresses()` 的位址（模板 `{q}` / `{i}{j}` 代入後）；per_qubit / per_pair 的儲存 key 由 `contracts.scoped_key()` 單一規則加後綴（位址已帶 scope 者不加）。寫死 `qubit:N` 的模板與只含單一 pair 佔位的模板都拒絕——它們會校到錯的 ion 或讓不同 pair 共用 key。
- 操作者 seed 的值 `data_source=manual` → node `unverified`：不算 fresh、不觸發 maintain、不向下游傳播；`--force` 可把它拉回自動化。
- per_qubit / per_pair 節點在沒有 qubit / pair 的 status 視圖中回 `unverified(scope_required)`，不宣稱 missing。check-only 節點對傳播透明（穿過去看最近的產出祖先）。

## 2026-08-17 — MS 鏈採 reference ordering；HTTP 本輪唯讀；排程歸 D12

- 參考圖 MS 鏈：sideband(scan) → detuning(scan) → gate_time(derive, τ = 1000·K/δ, K=1 在 JSON 明碼) → parity verify(loop back to detuning)。這是以現有合成模型可實作的參考順序，不是對任何實驗室的物理宣稱；改序 = 改 `depends_on`。
- HTTP 只開 `GET status` / `GET values` / `POST plans`（無副作用）；執行 maintain 走 CLI，需 `--yes`（非互動）或互動確認——一次 maintain 恰好一個核准點（automation NFR 的 acceptance）。非同步 HTTP 執行、GUI 接線、`adaptive_search` kind、無人值守觸發（D12）留給之後。

## 2026-08-19 — Portfolio 站只從 `gh-pages` 分支部署；刪除 `pages.yml`

- GitHub Pages 的實際設定是 legacy「deploy from branch」，來源 = `gh-pages` 根目錄；
  `.github/workflows/pages.yml`（actions/deploy-pages）是第二條從未真正生效的路徑，
  留著只會讓「改了 main 的 `site/` 為何線上沒變」一再發生。刪掉，只留一條。
- 部署 = 把 `site/` 原樣複製到 `gh-pages` 根目錄（`git worktree add <dir> gh-pages`，
  `rsync -a --delete site/ <dir>/`，commit、push）。`gh-pages` 上不得有 `site/` 以外的東西；
  `git diff --stat origin/main:site origin/gh-pages` 為空即代表 main 與線上一致。
- `tools/verify_portfolio_site.py` 原本只在 `pages.yml` 跑；現改在 `ci.yml` 的 3.14 matrix
  與 `check_publication --tree-only` 並列，每個 push / PR 都過。`tools/local_ci.sh pages`
  不變，仍是本機對應。

## 2026-08-19 — Portfolio GIF 的字型 bundle 進 repo；scanner 用 SHA-256 pin 當 sanitizer

- `generate_autocalibration_gif.py` 原本挑系統字型（macOS SFNSMono/Arial、Linux DejaVu），同一份
  committed GIF 只有渲染它的那台機器重生得出來。改成只讀 `tools/fonts/` 的 DejaVu 2.37
  （sans / mono × regular / bold 四檔，約 2.1 MB，未修改的上游檔）、`layout_engine=BASIC`；
  沒 fallback——字型缺就 `FileNotFoundError`，不會靜默換字型。
- 選未修改的上游檔而不是 subset：可對上游 checksum 稽核、不必多一個 fontTools 工具鏈；
  體積代價可接受（GIF 本身 1.9 MB）。
- 字型是 opaque binary，publication scanner 對它沒有 metadata sanitizer；採「只接受釘死的
  SHA-256」：位元組不是那份公開檔就是 finding，改字型必須連 pin 一起改、一起 review。
  `test_committed_gif_is_a_fresh_render_of_the_bundled_fonts` 是跨主機可重生的實際證據，
  Pillow 版本（`pillow>=12,<13`）若改變 rasterization 會讓它紅——那正是要重生資產的訊號。
