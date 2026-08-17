# Quality Attributes

> **Current status：20 項中 10 項為 `shipped/current`，10 項仍是 `planned`。**
> Maintainability、Extensibility、Automation、Observability、Portability、Scalability、Configuration
> management、Security、CI/CD 與 Deployment 已有
> current checks；其餘 mechanism、test、metric 與 acceptance 仍是目標規格。
> 權威狀態以 `quality_attributes.yaml` 為準。

20 項非功能性完成門檻。**這份文件裡不會出現只有形容詞的條目。**
每一項目標都必須有：做什麼（mechanism）、怎麼自動驗（test）、量什麼（metric）、
多少算過（acceptance）、不做會怎樣（failure mode）、誠實的缺口（known limitation）。

結構化資料在 `quality_attributes.yaml`（SSOT）；本文件是渲染版 + 敘述。

---

## 0. 為什麼這份文件存在

控制軟體最危險的失敗不一定會拋例外：synthetic 結果可能被誤當量測、
stale data 可能被當成新資料，文件數字也可能和程式碼分歧。

本 repo 的完成門檻是：把 evidence boundary、fail-closed write gate、SSOT 與 admission
從**團隊習慣**變成**可執行機制**。
每一項 quality attribute 只有在 current 自動化檢查確實存在且通過後，才可從
planned 升級；否則它仍是驗收規格，不是已完成主張。

---

## 1. 總表

以下 20 列同時包含 shipped/current 與 planned targets；只有 SSOT 標成
`shipped` 且 current test path 存在的列可解讀為已自動驗證。

| # | Attribute | Mechanism | Metric | Acceptance | Demo |
|---|---|---|---|---|---|
| 1 | **Maintainability** ✅ | 單一 SSOT + bounded facade/helper modules | 生成物漂移；facade/import-cycle regression | 兩者 = 0 | D11 |
| 2 | **Extensibility** ✅ | drop-in adapter descriptor + injectable ObservationSink | 新增 backend 的既有檔案修改數；新增 exporter 的 emitter 修改數 | **兩者 = 0** | D5 |
| 3 | **Automation** | 例行流程可排程；政策閘與人類核准在流程內 | 一次流程的人工介入次數 | ≤ 1（僅核准點） | D12 |
| 4 | **Reliability** | 單向狀態機 + partial-save + 冪等 finalize + 有界逾時 | 故障後收斂到明確 terminal 的比例 | 100% | D1, D8 |
| 5 | **Correctness** | 精確等價 + 雙路模擬比對 + 靜態 dispatcher 完整性 | 等價通過率；worst TV / BH | 100%；TV ≤ 0.02、BH ≥ 0.999 | D3 |
| 6 | **Testability** | 每個協作者可注入；核心不碰 I/O | 需真硬體才能跑的測試比例 | 核心 = 0% | D2, D5 |
| 7 | **Observability** ✅ | structured logs/metrics/traces/alerts + bounded queue/history | 缺 correlation 的重要 hop；無界 growth point；access-event coverage | 0；0；100% | D1 |
| 8 | **Traceability** | 十環節證據鏈；執行端獨立回報 hash | 可完整溯源的結果比例 | 100% | D10 |
| 9 | **Reproducibility** | seed 貫穿；證據包 hash；replay 比對；跨日 gate | 重播 hash 相符率 | 100%（模擬 lane） | D2, D9, D10 |
| 10 | **Safety** | 分層 admission；預設拒絕；核准不可累積 | 繞過 admission 的已知路徑數 | = 0 | D5, D8, D12 |
| 11 | **Fail-closed** | 六類 gate；不確定即拒絕不降級 | 靜默降級或未標記的部分成功數 | = 0 | D6, D8 |
| 12 | **Portability** ✅ | 路徑相對化；環境設定集中；不假設主機名 | 硬編主機/路徑數 | = 0 | D1 |
| 13 | **Scalability** ✅ | 事件緩衝上限；共享資源併發閘；點數上限檢查 | 無界成長的資料結構數 | = 0 | D1 |
| 14 | **Configuration mgmt** ✅ | 型別化 schema + 版本號；設定一律 hash | 未經 schema 驗證即進入執行的欄位數 | = 0 | D1, D11 |
| 15 | **Security** ✅ | allowlisted fresh-history snapshot；server-owned capability | public snapshot findings | = 0 | D12 |
| 16 | **CI/CD** ✅ | 每次 push：lint + 測試 + SSOT 一致性 + secret scan | **被靜默跳過的測試數** | = 0 | — |
| 17 | **Deployment** ✅ | 單一安裝入口；乾淨環境從零跑起 | clone 到第一個 demo 的指令數 | ≤ 3 | D1, D2 |
| 18 | **Operability** | 每個失敗有分類、可讀訊息與建議動作 | 只有 traceback 沒有可讀訊息的路徑數 | = 0 | D8 |
| 19 | **Documentation quality** | 數字由 SSOT 生成；每個證據標「不能證明什麼」 | 未標 claim level 的宣稱數；空的 does_not_prove 數 | 皆 = 0 | D7, D10 |
| 20 | **Team onboarding** | 模組所有權 + 介面契約 + DoD + 入門任務 | clone 到第一個有意義 PR 的時間 | ≤ 1 工作天 | D5, D11 |

---

## 2. 幾項值得展開的

### 2.1 Extensibility：把「好擴充」變成可量測的數字

多數 repo 說自己「架構良好、易於擴充」。這句話無法驗證。

本 repo 的定義是：**新增一個 backend 所需修改的既有檔案數 = 0**，
且這個數字由 CI 斷言（在暫存 package path 加一個假 adapter，以
`git status --porcelain` 驗證 tracked worktree 沒有任何修改）。

這個標準由本 repo 的 entry-point plugin、descriptor 與 conformance tests 直接量測：
「新增一個外部 execution plugin = 新增 package，改動既有 core 檔案數 0」。
Demo 5 把這件事做成可當場驗證的展示。

同一個 OCP 標準也套用到 operational telemetry：新增 exporter 只實作
`ObservationSink.emit()` 並在 composition 注入，不修改 HTTP、Pipeline、Adapter、
SQLite、Broker 或 SSE emitters。這由 `tests/unit/test_observability.py` 驗證。

### 2.2 Observability：從「看得到資料」升級成可定位、可控容量

目前每個 HTTP response（包含 unsupported method）都有 server-owned request/trace
id；提交 run 後，context 明確跨 background thread 與 hardware watchdog Timer，並讓
Pipeline、Adapter、SQLite 與後續 SSE 使用同一 trace。固定低基數 metrics 同時覆蓋 latency、rate、queue 與 resources；P0/P1/P2
alert policy 集中定義 safety、audit、persistence、capacity、timeout 與 stale data。

所有成長點都有容量契約：run handles/views、work/in-flight points/shots/dense cells、
adapter id domain、retained points、replay buffer、subscriber queue、recent observations、
metric series、active alerts、durable run rows/events/storage。
Queue overflow 會送 explicit `gap`；durable store 到界 fail closed，不把資料遺失偽裝成
完整成功。詳見 `docs/OBSERVABILITY_AND_CAPACITY.md`。

### 2.3 CI/CD：把「靜默跳過」當成失敗

一般 CI 綠燈代表「沒有測試失敗」。這不夠。

依賴缺失或 marker 設定很容易讓測試被 `importorskip` 靜默跳過；CI 仍可能是綠的，
但目標路徑其實沒跑。本 repo 的規則是：**所有 skip 必須在 CI 摘要中顯示並附理由，
supported matrix 的 gate 不接受 skip。**

### 2.4 Fail-closed：這不是防禦性程式設計，是資料完整性

校正資料寫入 gate（`data_source != real` 一律拒寫）必須同時存在於 typed contract、
AutoCal service 與 HTTP writeback boundary，形成一致安全網而非單點檢查。

為什麼需要這麼多層：因為污染校正基準的後果是**看起來正常但是錯的數字**，
而且會沿著依賴鏈傳播下去。這種錯誤不會拋例外，只會讓你在幾週後才發現
所有實驗都建立在一個假參數上。

### 2.5 Documentation quality：數字必須是生成的

route、test、demo 與 shipped capability 數都會隨程式成長；手寫副本終究漂移。
本 repo 的規則：受管理數字由 SSOT/route table 生成，CI 在 clean checkout 重算並以
`render_ssot.py --check` 比對；手寫敘述中的必要數字另有 contract test 綁定 production table。

### 2.6 Team onboarding：solo 專案如何驗證這一項

誠實地說：這一項在 solo 專案裡**無法真實驗證**。沒有新人可以計時。

能做的是把它設計成**可驗證的形式**：
定義一個標準入門任務（Demo 5：新增一個 adapter），
目前提供模組責任表、介面契約與 Definition of Done；若未來加入正式
OWNERS/CODEOWNERS，才會把「每個子模組都有 owner」提升成 CI gate。

這是誠實的處置 —— 承認指標無法量測，但不因此放棄機制。

---

## 3. 沒有納入的 quality attributes（以及為什麼）

| 未納入 | 理由 |
|---|---|
| Availability / uptime | 這是單機實驗控制平台，不是服務。SLA 概念不適用 |
| Horizontal scalability | 同上。硬加分散式是過度工程 |
| Internationalization | 對此 portfolio 無關 |
| Accessibility | demo 頁面會做基本語意 HTML，但不宣稱符合任何標準 |
| Performance / throughput | 真正的效能瓶頸在即時硬體路徑，而公開 repo 沒有硬體。宣稱效能會是空話 |

**不納入也是一種誠實。** 列一堆做不到的品質屬性，比只列做得到的更傷可信度。
