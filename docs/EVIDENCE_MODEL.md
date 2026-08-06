# Evidence Model

一個結果要能被相信，需要什麼。這份文件定義**證據鏈**與**證據等級**。

---

## 1. 核心原則

> **沒有 claim level 的結果，在型別系統上不存在。**

這不是文件約定，是 `src/tisl/contracts/evidence.py` 的型別要求：
任何產生結果的路徑都必須經過 `EvidenceBundle`，而 `EvidenceBundle` 的
`claim_level` 與 `does_not_prove` 皆為必填。

這條規則把原本容易散落在報告中的 disclaimer 變成不可繞過的 data contract，
讓 API、檔案、GUI 與 replay 都能保留同一個 claim boundary。

---

## 2. 證據等級（八級）

| Level | 意義 | 最低證據 | 誰能產生 |
|---|---|---|---|
| `planned_only` | 只有設計 | 文件 | — |
| `implemented` | 程式碼存在 | source path | — |
| `unit_tested` | 有測試覆蓋該行為 | 測試 + 斷言 | CI |
| `integration_tested` | 跨模組驗證 | 整合測試 | CI |
| `software_simulated` | host-side 模擬跑通 | 執行紀錄 + seed | sim adapter |
| `photon_simulated` | 合成 photon-count/readout 模型 | 模型、seed 與執行紀錄 | photon-sim lane |
| `electrically_verified` | 量到真實電訊號 | 波形 artifact + 驗收 | scope lane |
| `physical_ion_verified` | 真離子物理結果 | physical run id + 驗收 artifact | 真硬體 lane |

**型別上的強制**：adapter 宣告自己能產生的最高等級。
`sim` adapter 在型別上**不可能**產生 `electrically_verified` 以上的證據包。
這封掉了「模擬結果被誤標成硬體結果」的整類錯誤。

### 2.1 等級不是完成度

一個 `unit_tested` 的能力可能比 `electrically_verified` 的更完整、更重要。
等級只回答一個問題：**這個宣稱背後的證據有多強。**

### 2.2 目前的全域事實

**`physical_ion_verified` 能力數 = 0。**

依據是機器可讀 SSOT 與公開 artifact inventory：本 repository 沒有任何可獨立驗證、
具有 custody/provenance 的 physical-ion artifact。這不是對實體設備能力的否定，而是
公開證據邊界；未提供的證據一律不推論。

---

## 3. 證據鏈：從一個數字回到源頭

任何結果都必須能回答這十個問題。缺一環即標記 `not_traceable`，而不是留白。

| # | 環節 | 型別欄位 | 缺失時 |
|---|---|---|---|
| 1 | 這是哪一次執行？ | `run_id`（UUID-slug）+ `scheduler_rid`（整數，若有） | 致命 |
| 2 | 用哪版程式碼？ | `source_commit` + `dirty: bool` | 致命 |
| 3 | 用什麼設定？ | `effective_config_sha256` | 致命 |
| 4 | 哪個 profile？ | `profile_id` + `profile_sha256` | 致命 |
| 5 | 當時的校正基準？ | `calibration_snapshot_id` + 每個值的 provenance | 高 |
| 6 | 原始資料在哪？ | `raw_data_path` + `raw_data_sha256` | 致命 |
| 7 | 用哪版分析？ | `analysis_version` | 高 |
| 8 | 依什麼規則驗收？ | `acceptance_rule_id` + 版本 | 高 |
| 9 | 最終狀態？ | `terminal_state`（單向、不可逆） | 致命 |
| 10 | 產出了什麼？ | `artifacts[]` + 各自 hash | 中 |

### 3.1 執行端獨立回報 hash

編排端在**提交前**先計算並記錄設定的 hash；執行端（kernel/adapter）
**獨立重新計算**並在結果中回報。兩者不符 → fail closed。

為什麼重要：這抓的是「部署過期」——編排端以為在跑新版，
實際上遠端跑的是舊版。這種錯誤不會產生任何例外，只會產生**看起來正常但是錯的數字**。

### 3.2 提交前先 hash

編譯/設定的 hash 在**提交之前**就寫入證據，因此即使執行中途死掉，
仍留得下「我當時打算跑什麼」。這對事後除錯的價值遠高於它的實作成本。

---

## 4. 證據包（EvidenceBundle）結構

```yaml
schema: tisl.evidence/v1
run_id: 20260806-142211-rabi-sweep-a3f9
claim_level: software_simulated
hardware_claim_eligible: false        # 硬性欄位，隨結果流動
lane:
  adapter: sim
  max_claim_level: software_simulated # adapter 宣告的上限
provenance:
  source_commit: <sha>
  dirty: false
  effective_config_sha256: <sha>
  profile: {id: rabi_time_scan, sha256: <sha>}
  calibration_snapshot: {id: <id>, entries: [{key: ..., value: ..., r_squared: ..., measured_by_run: ..., valid_hours: ...}]}
  analysis_version: "1.2.0"
  seed: 20260806
raw_data: {path: ..., sha256: ...}
acceptance:
  rule_id: rb_epc_ci_v2
  result: rejected
  reasons: ["CI upper bound 0.071 exceeds max 0.05"]
terminal_state: completed
does_not_prove:                       # 必填且不得為空
  - RTIO 時序正確性
  - 任何物理參數的真實值
  - 硬體上的實際行為
artifacts: [{path: ..., sha256: ..., kind: plot}]
```

**`does_not_prove` 不得為空**，由 `tests/unit/test_evidence_contract.py` 強制。
這個欄位比 README 的一次性免責聲明更可靠，因為它會跟著資料、API response、
artifact 與 replay 一起流動。

---

## 5. 環境 × 可證明性矩陣

公開版使用下列「環境 × 可證明性」梯度：

| 梯級 | 環境 | 能證明 | **不能**證明 |
|---|---|---|---|
| 0 | 純 Python | 邏輯、契約、registry 一致性 | 一切即時行為 |
| 1 | 同源容器（可編譯核心） | 核心可編譯、單元行為 | 時序、硬體 |
| 2 | 模擬 backend | 編排行為、host-side 物理模型、分析管線 | 真實資料流 |
| 3 | 真控制硬體 + 真計數、無離子 | 完整資料流、即時時序、多進程整合 | 物理正確性 |
| 4 | 真離子 | 物理正確性 | —（唯一裁決場） |

三個必須反覆強調的誤判：

1. 模擬環境的綠燈 ＝ **序列與管線**正確，**不是**硬體正確
2. 擬合的 R² 0.99 ＝ **擬合鏈**正確，**不是**物理參數正確（模擬的 ground truth 是自己設的）
3. 依賴圖在模擬環境永遠 stale ＝ **正常**（模擬值禁寫校正基準的防呆），不要去「修」

---

## 6. Sanitized 證據的誠實規則

Evidence gallery 中的示波器證據是**合成重建**（見 `PUBLICATION_BOUNDARY.md`）。
處置規則：

| 規則 | 實作 |
|---|---|
| 頁面顯著標示「資料為合成重建」 | 生成器強制加 banner，非可選 |
| 證據包帶 `synthetic: true` 欄位 | 型別必填 |
| 機制為真、資料為假，且此區分明確寫出 | `does_not_prove` 中列出「不代表任何真實裝置的量測值」 |
| 驗收邏輯用真實閾值 | 讓 failure injection 有意義 |

**為什麼還值得做**：驗收機制本身（hash 綁定、來源凍結、容差檢查、
claim boundary 隨 artifact 走）才是工程能力的展示。資料是誰的不重要，
**能不能設計出一套讓別人可以重新檢查你結論的機制**才重要。

---

## 7. 驗收規則的版本化

驗收規則本身是有版本的資料，不是程式碼裡的魔術數字：

```yaml
acceptance_rules:
  - id: rb_epc_ci_v2
    version: 2
    applies_to: [bench.rb_family]
    conditions:
      - epc_ci_upper <= 0.05          # 1Q
      - distinct_days >= 3
      - span_days >= 2
    rationale: 單次跑綠不算可重現；跨日要求必須由公開 acceptance policy 明確定義
```

跨日與多次重複的門檻屬於 versioned acceptance policy；範例要求至少 3 個不同日期、
跨度至少 2 天、證據 30 天過期，並防護未來時鐘偏移。這些數值是公開範例規格，
不是本平台已取得的物理證據。
