# Architecture Options

TISL 的公開架構選型。這份文件只使用本 repository 可重現的證據，不保存私有
repository、內部路徑、主機、commit 或硬體 inventory。

## 1. 不可違反的約束

1. 公開來源必須具有清楚的授權與 provenance；不明來源只可轉成抽象需求。
2. 公開 repository 必須從已通過 publication gate 的檔案建立 fresh history。
3. bundled runtime 的 claim ceiling 是 synthetic；沒有 signed physical artifact 就不能宣稱
   electrical 或 physical-ion verification。
4. 核心 orchestration 不得 import vendor runtime、GUI 或特定 driver。
5. 新增 device、execution lane、analysis 或 GUI plot 應透過 registry/contract 擴充，不改核心分派器。

## 2. 方案 A：單體控制程式

把 scan、compiler、simulation、analysis、API、persistence 與 GUI 放在少數大型模組。

優點是初期開發快、部署單純；缺點是變更影響面大、測試隔離困難，且很容易讓 GUI、
HTTP 與硬體 I/O 穿透 domain boundary。此方案只適合一次性 prototype，不作為 TISL 的目標架構。

## 3. 方案 B：Capability Atlas + 獨立 demos

以 `capabilities.yaml`、`quality_attributes.yaml`、`demos.yaml` 作為 SSOT，每個能力另做
獨立 demo。

優點是文件誠實、容易逐項交付；缺點是 demo 若沒有共用 runtime，無法證明模組邊界、
生命週期與跨層 observability 能在同一系統中成立。

## 4. 方案 C：模組化 reference platform + SSOT（採用）

保留方案 B 的機器可讀 SSOT，但所有 demo 共用同一條可執行垂直切片：

```text
contracts / registries
        ↓
compiler / admission
        ↓
RunManager orchestration
        ↓
execution adapter ──→ LivePoint broker
        ↓                    ↓
analysis / evidence     HTTP API / PyQt GUI
        ↓
atomic files / SQLite control store
```

採用理由：

- API、GUI、CLI 與測試共用同一 domain contract，不各自重做商業邏輯。
- adapter 與 device 由 descriptor/registry 註冊，核心依賴抽象 contract。
- claim level、`does_not_prove`、hash 與 terminal state 跟著結果流動。
- synthetic lane 可完整展示控制與驗證流程，又不冒充實體硬體證據。
- 單機 reference implementation 保持容易安裝；需要多 host 時才在已定義的 gateway seam 外擴。

## 5. 模組責任

| 邊界 | 責任 | 不應負責 |
|---|---|---|
| `contracts` | versioned data types、validation、schema | I/O、thread、GUI |
| `compiler` | circuit/sequence 到 bounded schedule | HTTP、device connection |
| `service` | run lifecycle、admission、API composition | GUI rendering、vendor protocol |
| `adapters` | 執行 lane 與外部 integration seam | 修改核心 lifecycle |
| `analysis` | fit、readout、acceptance | 保存 credential、控制設備 |
| `observability` | logs、metrics、trace correlation、alerts | 無界 telemetry storage |
| `gui` | API client 與 presentation | 直接 import service internals |
| persistence | atomic files、durable control records | 決定實驗物理意義 |

## 6. OCP 擴充點

- 新 execution lane：安裝具有 `tisl.execution_adapters` entry point 的 plugin。
- 新 device：新增 versioned device descriptor、driver factory 與 allowlisted methods。
- 新 simulation/analysis：向 model/fitter registry 註冊，並提供 schema 與 deterministic tests。
- 新 API：先建立 request/response/error schema，再把 route 綁到 schema catalog。
- 新 GUI plot：註冊 plot specification/controller；不修改 LivePoint transport 或 run lifecycle。

任何擴充都必須同時提供 capacity limits、claim ceiling、failure mapping、observability label
domain 與 contract tests。

## 7. 實體設備階段

ARTIQ gateway、interlock、TLS/Auth、credential lifecycle、network policy 與 commissioning 是
deployment project，不是 synthetic repository 的假資料功能。GUI 已提供 fail-closed 的
Prepare → 完整 plan review → 外部一次性 approval → Start 軟體邊界，但只有 server catalog
明示 approval-gated QASM lane 時才出現；沒有 real adapter、independent interlock 與 onsite
commissioning 前仍是 physical NO-GO，不能把按鈕存在解讀成設備已獲准上線。

## 8. 可翻案條件

只有在下列條件改變時重新評估架構：

- 單機 control plane 的容量量測已達瓶頸，且有可驗證的 multi-host 需求。
- 新 runtime 無法透過既有 plugin/gateway contract 表達。
- 實體 commissioning 已取得授權、設備 inventory 與安全責任人。
- public API 需要不相容變更；此時以新 major contract 平行 rollout，不就地破壞舊 client。
