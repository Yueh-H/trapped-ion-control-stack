# Team Building Playbook

這份文件回答一個面試官一定會問的問題：
**「如果給你兩三個人，你要怎麼把這套東西變成一個團隊能一起維護的平台？」**

它同時是這個 repo 自己的貢獻規範。

---

## 1. 前提：目前是 solo，但架構要為多人設計

誠實的起點：這個 repo 目前只有一個人。
所以下面的機制**不能**是「靠團隊紀律維持」的那種，必須是**單人也會遵守、因為 CI 會擋**的那種。

判準：**任何一條規則，如果只寫在文件裡而沒有對應的自動檢查，就當它不存在。**

---

## 2. 模組責任與交接地圖

| 模組 | 責任範圍 | 需要的背景 | 適合誰接手 |
|---|---|---|---|
| `src/tisl/contracts/` | 所有跨模組型別 | 領域建模、型別設計 | 資深；變更成本最高 |
| `src/tisl/core/` | 編排、狀態機、失敗分類、證據 | 分散式狀態、可靠性 | 資深 |
| `src/tisl/adapters/` | 與外界互動 | 對應的儀器/協定知識 | **新人的最佳入口** |
| `src/tisl/analysis/` | 擬合、判別、統計 | 物理/統計 | 研究背景的人 |
| `src/tisl/compiler/` | 電路降階與等價驗證 | 量子計算 | 量子軟體背景 |
| `benchmarks/` | admission/campaign 基準 | 統計 + 效能 | 研究或效能背景 |
| `src/tisl/service/` | HTTP/SSE 邊界 | Web 服務 | 一般軟體工程師 |
| `demos/` + `evidence/` | 展示與證據 | 溝通能力 | 任何人 |
| `tools/` + CI | SSOT 生成與檢查 | 工具鏈 | 一般軟體工程師 |

這張表目前是 solo project 的交接地圖，不是強制 ownership gate；repository 尚未配置
`OWNERS`/`CODEOWNERS`。團隊增加到兩人以上時，才應新增 owner SSOT 與「所有維護中模組皆有
owner」的 CI 檢查，在那之前不得宣稱已有自動 ownership enforcement。

**為什麼 adapters 是新人入口**：它有最清楚的契約邊界、最不可能弄壞別人的東西、
而且有現成的標準入門任務（Demo 5）。新人的第一個 PR 就是加一個 adapter。

---

## 3. 介面契約：誰不能改誰

```
contracts  ←── 所有人都依賴，改動影響最大
    ↑
  core     ←── 改 core 不得 import 具體 adapter
    ↑
adapters   ←── 各自獨立，互不影響；加新的不需要動任何既有檔案
```

### 契約變更流程

1. 開 issue 說明**為什麼**現有契約不夠（不是「我想加個欄位」，是「什麼情境現在做不到」）
2. 跑 `python demos/d11_schema_impact/run.py`（Demo 11）列出 registered
   producer/consumer impact ——
   **這個清單由程式從 registry 生成，不是人工列**
3. 契約 PR 與消費者 PR 分開；契約先合，且必須向後相容
4. 舊欄位標 deprecated 並保留至少一個 release
5. 架構測試會擋下「改變既有欄位語意但不升版」

### 低協調成本的變更

- 新增一個 adapter（不動既有檔案，且契約測試自動覆蓋它）
- 新增一個 fitter（同上）
- demo 內部改動

這是刻意設計的：**讓最常見的擴充動作不需修改 core**；是否需要人類 review 仍由
repository branch protection 決定，本 repo 的 CI 不假裝已執行 review policy。

---

## 4. Definition of Done

一個 PR 可以合併，當且僅當：

| # | 條件 | 自動檢查 |
|---|---|---|
| 1 | lint 通過 | CI |
| 2 | 所有測試通過，**且無未列明理由的 skip** | CI |
| 3 | 新增行為有對應測試（含至少一個失敗路徑） | review + coverage |
| 4 | 若動到會產生結果的路徑：證據包仍帶完整 claim level 與非空 `does_not_prove` | `tests/unit/test_evidence_contract.py` |
| 5 | 若動到 SSOT：生成物已重新生成並一起提交 | `python tools/render_ssot.py --check` |
| 6 | 無硬編非 loopback 主機/IP | `tests/architecture/test_dependency_rules.py` |
| 7 | 公開候選沒有密鑰形狀內容（含 fresh history） | `tools/check_publication.py` |
| 8 | 依賴方向未被破壞 | `tests/architecture/` |
| 9 | **工作樹乾淨時才發布數字** | CI 只在 clean checkout 上重算 |
| 10 | shipped software-simulated-or-higher claim 有 SSOT evidence，且限制非空 | `tests/contracts/test_ssot.py` |

第 3 條的「**含至少一個失敗路徑**」是刻意的。
若建立 `lab` marker 卻沒有獨立 hardware CI 真正執行，機制存在但沒有證據，等於不存在。
只測 happy path 是同一類問題。

---

## 5. Contribution workflow

```
issue（說清楚問題，不是說解法）
  → 若涉及契約：先跑 impact 分析並貼進 issue
  → branch: <type>/<short-slug>
  → PR：描述「改了什麼」「為什麼」「怎麼驗的」「不能證明什麼」
  → CI 全綠
  → review（契約變更需全員；其餘一人）
  → squash merge
```

PR 描述模板的第四欄「**不能證明什麼**」是這個 repo 特有的。
它強迫作者思考自己這次改動的證據邊界，而不是只說「加了功能」。

### Commit 訊息

寫**為什麼**，不寫**做了什麼**（做了什麼看 diff 就好）。

```
fix: 讓逾時 fallback 在 worker 被硬殺時仍能收斂

硬殺路徑不保證送出 finalized，broker 會永遠停在 running。
改成有界等待後強制 commit，並在證據包標記 incomplete。
```

---

## 6. Release 與維運

### Release

| 項目 | 規則 |
|---|---|
| 版本 | SemVer。契約 breaking change 才升 major |
| 發布前 | 用 `tools/build_public_snapshot.py --output <repo 外的新目錄>` 建立單一 root commit 快照，再於快照內跑 `tools/check_publication.py`（見 `PUBLICATION_BOUNDARY.md`） |
| 發布物 | 通過 strict scan 的 fresh-history snapshot、core/plugin wheels、生成的 HTML capability map；實際發布仍需明確授權 |
| CHANGELOG | 從 commit 生成，但**每個 breaking change 需手寫遷移說明** |

### 維運（對這個 repo 而言就是「保持可信」）

| 節奏 | 動作 |
|---|---|
| 每次 push | CI 全套 |
| 每月 | 重跑所有 demo，確認證據包 hash 仍可重播 |
| 每季 | 檢查 SSOT 中 `implementation_status` 與實際是否相符；清掉不再成立的 `known_limitations` |
| 每次外部引用時 | 檢查引用的數字是否來自 SSOT 而非記憶 |

---

## 7. 如果真的要把這套東西搬進一個實驗室團隊

這是最可能被問到的延伸問題。答案分三階段：

**階段 1（第 1 個月）：建立共同語言**
先做 `contracts/` 與 evidence model。不寫任何功能。
理由：實驗室團隊最大的溝通成本是「你說的驗證過是哪一級」。
先把八個證據等級變成共同詞彙，後面所有討論都會變便宜。

**階段 2（第 2–3 個月）：一條垂直切片 + 一個 adapter 給新人**
做通一條 config → 執行 → 觀測 → 證據 的完整路徑，
然後讓第二個人用 Demo 5 的模式加第二個 adapter。
理由：驗證「新增不需改既有」這件事在真人身上成立，而不只是在測試裡。

**階段 3（第 4 個月起）：把既有腳本逐一收編**
實驗室一定已經有一堆各自為政的腳本。不要一次重寫。
規則：**新腳本必須產生標準證據包**；舊腳本在需要修改時才收編。
理由：一次性大重寫在實驗室環境幾乎必然失敗，因為儀器隨時要用。

### 三個一定會遇到的阻力，以及處理方式

| 阻力 | 處理 |
|---|---|
| 「這太麻煩了，我直接跑腳本比較快」 | 對。所以標準路徑必須比土法**更快**，而不是更嚴謹但更慢。這是設計約束不是溝通問題 |
| 「fail-closed 一直擋我」 | 收集每次誤擋，逐條檢討 gate 是否過嚴。gate 的錯誤訊息品質決定它會不會被繞過 |
| 「我們沒時間寫測試」 | 不要求全面覆蓋。要求的是：**每個會產生對外數字的路徑，至少有一個失敗路徑的測試** |
