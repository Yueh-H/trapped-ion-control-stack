# Demo Catalog

14 個展示案例。完整結構化規格在 `demos.yaml`（SSOT）；本文件是敘述版，
並依要求對 **Demo 1（live point）** 與 **Demo 2（software-sim）** 做完整描述。

---

## 0. 共通規則

| # | 規則 | 為什麼 |
|---|---|---|
| R1 | 每個 demo 必須可執行 | 只有 screenshot 的 portfolio 說服力接近零 |
| R2 | 每個 demo 必須有 failure injection | 只展示 happy path 等於沒展示可靠性 |
| R3 | 每個 demo 產生的證據包必須標 claim level | 見 `EVIDENCE_MODEL.md` |
| R4 | demo 之間共用同一個 platform core | demo 各自為政就看不出你能設計 subsystem boundary |
| R5 | 每個 demo 有明確驗收條件 | 否則「做完了」沒有定義 |

---

## Demo 1 — Live Point End-to-End（完整規格）

### 工程問題

掃描執行中，前端如何確保看到的每個資料點屬於「**目前這一次**執行」，
而不是上一次殘留、或下一次搶先寫入的資料？終止之後狀態如何收斂？

這個問題聽起來像 UI 細節，實際上是分散式狀態一致性問題：
編排端、執行端、觀測端是三個獨立進程，共享一個**全域、無命名空間**的資料看板。

### 本 demo 鎖定的失敗模式

1. **逐點資料若不帶執行識別碼，綁定就會依賴隱式全域狀態。**
2. broker、桌面監控與校正讀回若各自判斷執行邊界，狀態會逐漸分歧。
3. stale rejection、next-run boundary 與 hard-kill fallback 必須收斂在同一 typed contract，
   並由可重播事件測試驗證。

### 這個 demo 要展示什麼

把三套實作收斂成**單一 typed 契約**：每個 live point 事件在型別上必帶 `run_id`，
不存在「隱式歸屬」的可能。

### 執行步驟

```
profile → effective config (+SHA-256) → 寫入 → 提交 → run_id
   → 執行中逐點發布（每點攜帶 run_id）
   → HTTP/SSE 串流（follow-mode 或 run-mode）
   → terminal state → 證據包
```

### 介面

```bash
tisl run --profile examples/rabi.json --backend sim --follow
```

- `POST /runs` → `{run_id}`
- `GET /runs/{run_id}/stream` → SSE
- `GET /runs/stream`（follow-mode，追隨目前活躍執行）
- `POST /runs/{run_id}/terminate`
- `GET /runs/{run_id}`

GUI：`docs/demos/d1_live_point.html`（自足 HTML、無 CDN、原生 EventSource）

### 預期輸出

- SSE 事件序列：`snapshot` → `point` × N → `terminal`
- 每個事件帶 `run_id` 與單調遞增的 `state_rev`
- 終止時 partial manifest 落盤，`completed_points < total_points`
- 證據包：config SHA、run_id、terminal state、`claim_level=software_simulated`

### Failure injection（四種）

| id | 注入方式 | 預期行為 |
|---|---|---|
| `stale_point` | 送一個帶舊 `run_id` 的點事件 | 拒絕，計入 `rejected_stale`，不污染目前執行 |
| `rid_reuse` | terminal 之後、下次執行開始前送非終態訊號 | 判為 next-run boundary，進入等待狀態，不歸屬任一執行 |
| `hard_kill` | 執行中殺掉 worker，永不送 finalized | 有界逾時 fallback commit；terminal = failed；證據標記 incomplete |
| `cancel_midway` | 半途 terminate | graceful stop → partial save → terminal = interrupted |

### 展示的非功能性

observability、correctness、reliability、traceability、fail-closed

### 驗收條件

1. 錄下的 SSE 事件序列可完整重播並得到相同前端狀態
2. 四種 failure injection 全部有對應斷言測試
3. **「一個 point 屬於哪個 run」在型別上不可能出錯** —— `run_id` 是必填欄位而非隱含狀態

### 估計工作量

5 天

---

## Demo 2 — Software Simulation（完整規格）

### 工程問題

如何讓一條「完全不碰硬體」的路徑，既能**真正驗證**分析與資料處理，
又在**制度上不可能**被誤認為物理證據？

### 執行步驟

```
experiment config → compile → 模擬執行 → 模擬讀出 → 分析 → 驗收 → 證據包
```

```bash
tisl run --profile examples/rabi.json --backend sim --seed 20260806
tisl replay evidence/runs/<bundle>/     # 重播並比對 hash
```

### 必須回答的八個問題

**Q1. software-sim 驗證了什麼？**
分析管線、資料處理、契約一致性、編排邏輯、失敗路徑、狀態機轉移、證據組裝。
這些佔一個控制系統絕大部分的程式碼，而且是**最常出 bug** 的部分。

**Q2. software-sim 無法證明什麼？**
即時時序、硬體實際行為、光子統計的真實分佈、任何物理參數的真值。
特別注意：**擬合的 R² 0.99 只證明擬合鏈正確，不證明物理正確** ——
模擬的 ground truth 是自己設的。

**Q3. 如何避免 software-sim 被誤認為 physical evidence？**
三層防護，都是機制不是約定：

1. **型別層**：`sim` adapter 宣告 `max_claim_level = software_simulated`，
   在型別上不可能產生更高等級的證據包
2. **資料層**：`hardware_claim_eligible: false` 隨結果流動，不是只寫在報告開頭
3. **寫入層**：校正基準的寫入 gate 檢查 `data_source`，非真實來源一律拒寫

第 3 層在本 repository 由 calibration gate 與 HTTP writeback boundary 共同執行，
形成一致的安全網而非只靠 UI 提示。

**Q4. simulator 與 real backend 是否走相同 execution core？**
是。這是 platform 的核心不變式，由架構測試強制（`core/` 不得 import 具體 adapter）。
CLI／GUI／HTTP 透過同一組 service/core contract；simulation 與其他 lane 只替換 adapter。

**Q5. 哪些 adapter 不同？**
只有兩個：**readout adapter**（計數從哪來）與 **transport adapter**（指令送到哪）。
其餘全部共用。

**Q6. 如何注入 deterministic seed？**
`--seed` 貫穿所有 RNG 與取樣，記入證據包 provenance。

**Q7. 如何重播同一結果？**
`tisl replay <evidence-bundle>`：讀出 seed + config + analysis 版本，重跑並比對輸出 hash。

**Q8. 如何測試 analysis pipeline？**
同一組合成資料同時餵給 sim lane 與 replay lane，斷言分析輸出一致。
分析層是純函式，不依賴任何 I/O。

### Failure injection

| id | 注入方式 | 預期行為 |
|---|---|---|
| `sim_writes_calibration` | 用模擬結果提交校正更新 | 拒絕，錯誤訊息指出 `data_source` 不符 |
| `seed_drift` | 改變 seed | 結果改變、hash 不同，replay 比對失敗並明確報告 |

### 驗收條件

1. 同 seed 兩次執行的證據包 hash 相同
2. 模擬結果無法寫入校正儲存（有測試證明）
3. 文件明確列出「不能證明什麼」，且該清單有 CI 檢查（**不得為空**）

### 估計工作量

4 天

---

## Demo 3–14（摘要）

完整規格見 `demos.yaml`。

| ID | 標題 | 核心展示 | 關鍵 failure injection | 天數 |
|---|---|---|---|---|
| D3 | Compiler Round-trip | lowering 後的 NativeProgram → PulseSchedule → 重建 → same-engine TV/BH 比對；不驗證 QASM lowering，也不是 formal QCEC | 植入 reconstructed half-angle bug、不支援閘 | 6 |
| D4 | Scan to AutoCal Preview | HTTP synthetic scan → 擬合 → 品質/證據閘 → preview；沒有 trusted-real provider，HTTP writeback 明確停用 | 低品質 fit、上游過期、synthetic writeback 被拒 | 6 |
| D5 | Extensible Backend | 新增 adapter 的既有檔案修改數 = 0，並由 CI 斷言 | 參數碼衝突、不支援能力、忘記加 dispatch 分支 | 3 |
| D6 | Photon Readout | 計數 → 判別 → 讀回 → parity 分析 | 全暗、count-sum 不符、陳舊讀回、錯誤的偵測器對應 | 4 |
| D7 | Scope Evidence Replay | 波形 → metadata → 時序檢查 → 驗收（**資料為合成重建**） | hash 竄改、來源漂移、脈寬超容差 | 5 |
| D8 | Fail-Closed Failure Lab | 9 種故障 × (偵測點/分類/重試/terminal/訊息) 矩陣 | 即為 demo 本身 | 5 |
| D9 | Benchmark Campaign | RB 家族 + QV + GHZ/parity + 信賴區間 + 驗收 | 重複次數不足、CI 過寬 | 6 |
| D10 | Traceable Evidence | 由任一結果回推十個環節，缺一標 MISSING | 環節缺失、資料竄改、部署過期 | 4 |
| D11 | Maintainability | schema 加一個欄位的影響面（由 registry 反查非手寫） | 漏改消費者、破壞性變更未升版 | 4 |
| D12 | Automation Agent | 觸發 → 規劃 → 政策閘 → 預演 → 執行 → 驗收 → 稽核 | 政策閘拒絕、核准逾時、重試耗盡 | 7 |
| D13 | Clean-room ARTIQ-like Lane | bundled stdlib runtime 上跑同一套 pipeline；與 `sim` lane 數值完全一致；R² = 1.0 的平線仍被驗收拒絕 | 脈衝窗長度偏離、state-independent 讀出、vanilla Python 無 vendor runtime | 3 |
| D14 | Laser-Free Compiler | 同一份 QASM 編給 MAGIC 與 Raman 兩個 profile；頻譜 vs 空間定址的結構性差異 | 頻譜定址不可解析、addressing 宣告不符、laser-free profile 缺讀出通道 | 5 |

### D12 的硬性要求（因為它最容易做歪）

- 持久化狀態（重啟可續）
- 有界重試，且由失敗分類決定是否重試
- 任何階段可取消並收斂到 terminal state
- **任何寫入真實硬體的步驟需人類單次明示核准；核准不可累積**
- agent 不持有比人類更高的權限（沿用同一套 capability admission）
- 每個決策點記錄「為什麼」
- **語言模型只能產生提案**；提案必須通過與人類相同的政策閘。
  沒有任何路徑讓模型直接對硬體下指令，且有測試證明這一點。

---

## 總計

**67 人天**（D1–D12 共 59、D13–D14 共 8；不含 platform core 本身，
見 `IMPLEMENTATION_ROADMAP.md`）。

這是 solo 開發者的估算，且假設 platform core 已就緒。
Roadmap 的 S0 只做 D1 + D2，**不要一次做完 14 個**。
