# TISL Plugin Platform

這份文件說明如何在不修改 TISL 核心流程的前提下，接入新的模擬器、客製 Python
程式、遠端控制服務，或獨立部署的 ARTIQ 環境。這是 clean-room、API-shape 的擴展
邊界；它不代表 ARTIQ compiler、binary、gateware 或 vendor-private protocol 相容。

## 1. 選擇正確的擴展層

| 需求 | 擴展方式 | 適合情境 | 安全邊界 |
|---|---|---|---|
| 沿用 `RunConfig → LivePoint → EvidenceBundle` | Execution plugin | 新 simulator、instrument lane、optimizer-backed runner | 安裝的 Python package 是受信任程式碼 |
| 執行既有 Python CLI／script | Trusted subprocess plugin | 不能立即改寫成 adapter 的研究程式 | command、cwd、env 由 server 固定；不是 OS sandbox |
| 依賴衝突或 vendor runtime | Remote bridge plugin | ARTIQ VM、vendor SDK、另一台控制主機 | gateway 獨立部署並擁有 allowlist、admission、interlock |
| 完全不同的資料或生命週期語意 | 新 core port | 非 point-stream、分散式 workflow、large artifact pipeline | 先新增窄介面，再由 adapter 實作；不要塞入既有 plugin |

原則是使用最窄的擴展點。只有當資料模型或生命週期真的不同，才擴充 core port。

## 2. 執行流程與 Open/Closed Principle

```text
external wheel / bundled descriptor
        │  tisl.execution_adapters entry point
        ▼
atomic registry snapshot ── GET /api/v1/plugins ── PyQt typed parameter form
        │
        ▼
canonical RunConfig + server-side schema validation
        │
        ├── global work admission
        ├── plugin per-run limits
        └── plugin concurrent-run limit
        ▼
Pipeline → LivePoint → Analyzer → EvidenceBundle
        │
        └── implementation_version + identity_sha256
```

新增一般 plugin 不需修改 registry、HTTP route、GUI form、Pipeline 或 evidence builder。
descriptor 是單一資料來源：同一份 typed schema 同時產生 PyQt controls、套用 default，並由
server 再次驗證。GUI 驗證只改善操作體驗，server 驗證才是權威邊界。

## 3. 建立 execution plugin

套件需宣告 `tisl.execution_adapters` entry point：

```toml
[project.entry-points."tisl.execution_adapters"]
my_lane = "my_tisl_plugin.adapter:DESCRIPTOR"
```

descriptor 只輸出 JSON-safe data，factory 不會進 catalog：

```python
from tisl.plugin_sdk import AdapterCapability, ClaimLevel, PluginDescriptor

DESCRIPTOR = PluginDescriptor(
    plugin_id="my_lane",
    capability=AdapterCapability(
        adapter="my_lane",
        max_claim_level=ClaimLevel.SOFTWARE_SIMULATED,
        synthetic=True,
    ),
    make=MyAdapter,
    implementation_version="1.0.0",
    summary="Deterministic reference lane.",
    config_schema={
        "parameters": [{
            "name": "contrast",
            "kind": "float",
            "default": 0.8,
            "minimum": 0.0,
            "maximum": 1.0,
            "step": 0.05,
        }],
        "additional_properties": False,
    },
    limits={
        "max_points_per_run": 1000,
        "max_qubits": 8,
        "max_concurrent_runs": 4,
    },
)
```

可發布的 limit 名稱是封閉集合；runtime 會在建立 adapter 前強制執行。未知欄位、重複
plugin id、載入失敗、非法 default／step、過大 schema 或 catalog 都 fail closed。

作者可用 conformance kit 驗證：

```python
from tisl.plugin_testing import inspect_plugin, exercise_synthetic_plugin

catalog = inspect_plugin(DESCRIPTOR)       # 不建構 adapter
report = exercise_synthetic_plugin(DESCRIPTOR, representative_run_config)
```

完整的可建置範例在 `plugins/tisl-script-example`；remote client 範例在
`plugins/tisl-artiq-bridge`。

## 4. 客製 Python script

`SubprocessScriptAdapter` 只接受 server-owned `ScriptSpec`：絕對 argv、cwd、完整 env
allowlist 與資源上限都在安裝時決定，request 不能覆寫。它使用 `shell=False`，以 JSONL
交換 typed point／terminal event，並限制 timeout、event 數、stdout、stderr、單行大小。

取消與 timeout 會終止整個 process group；在第一個 point 前也不自動 retry，避免已產生
side effect 的 script 被重跑。這仍然是「受信任的已安裝程式」，不是容器、seccomp、帳號
隔離或任意使用者 code upload。若要執行不受信任程式，應在主機外另設 sandbox service，
再透過 remote bridge 接入。

## 5. ARTIQ 與不相容 runtime

TISL 主程式與 `tisl-artiq-bridge` client 不 import ARTIQ、DAX、SiPyCo 或 vendor driver。
真正的 gateway 必須部署在 ARTIQ 所在 VM／host，實作 `tisl.remote-execution/v1` 的
health、submit、poll、cancel，並自行負責：

- experiment／argument allowlist；
- scheduler、device ownership 與併發 admission；
- credential、TLS、network policy；
- physical interlock、safe state 與 operator approval；
- 將遠端 fault 正規化，而不是回傳 traceback 或 secret。

client 只接受 HTTPS；純 HTTP 只允許數字 loopback 測試位址。request／response／event、
poll 次數與時間都有界，redirect 被拒絕。gateway 版本或 identity 改變後，舊 hardware plan
必須重新 PREPARE。

## 6. 多 qubit 與大量資料的擴展

目前 dense joint outcome 是 `2^n`，因此 bundled dense lane 明確限制最多 12 qubits。
這是記憶體 admission boundary，不是物理能力宣稱。每次 run 會預估：

```text
dense cells      = points × 2^qubits
histogram cells  = points × qubits × histogram_bins
total work       = points × shots
```

擴到更多 qubits 時，不應只提高常數：

1. adapter 改輸出 sparse outcomes、marginals 或 chunked artifact；
2. large readout 走 object/artifact store，不把完整 tensor 留在 LivePoint/SSE；
3. analyzer 以 streaming aggregation 處理，不累積所有 shot；
4. service 依 plugin 宣告的 result shape 做 admission；
5. telemetry 禁止 `qubit_id`、run id 成為無界 metric label，改用 aggregate、bucket 與 trace；
6. 單機容量不足時，把 remote workers 放到 bridge 後方，TISL 保留 control/evidence plane。

## 7. 可觀測性節點

| 節點 | 必要觀測 | 主要警報 |
|---|---|---|
| discovery | plugin id、version、source、identity、載入耗時／錯誤 | duplicate／malformed plugin（啟動 fail closed） |
| API ingress | trace id、adapter、validated config size、拒絕理由 | validation／rate rejection spike |
| admission | requested cells/work、global/plugin active＋pending | capacity saturation、queue starvation |
| subprocess | start、first point、exit、timeout、cancel、bounded stderr metadata | timeout、protocol fault、descendant cleanup |
| remote bridge | endpoint class、gateway version、poll latency、bounded fault code | unreachable、version drift、cancel failure |
| pipeline | lifecycle phase、point rate、fit、terminal、retry decision | stalled point stream、non-finite fit、terminal mismatch |
| persistence/evidence | artifact bytes/hash、commit latency、plugin identity | durability fault、identity mismatch |

metric labels 必須維持低 cardinality；run id 放在 trace/log，不放進 time-series label。部署層再
接 OpenTelemetry／Prometheus／Sentry 等 exporter，不修改 Pipeline emitters。

## 8. 發布與驗收清單

1. 建置 wheel，確認 entry point 在乾淨環境可 discovery。
2. `inspect_plugin` 與 conformance pipeline 通過。
3. 測試 invalid schema、unknown config、每個 limit 與 concurrent admission。
4. 測試 cancel、timeout、protocol fault、process／remote cleanup。
5. 確認 catalog 不含 factory、credential、path 或 secret。
6. 確認 evidence 含 implementation version 與 registry identity hash。
7. hardware lane 另做 gateway、interlock 與實體設備驗收；軟體測試不得提升 claim level。

目前平台已完成 plugin contract、discovery、typed GUI、server canonicalization、work guard、
trusted subprocess、remote bridge client與 conformance kit。它沒有提供任意 code sandbox，
也沒有內建真正的 ARTIQ gateway 或物理設備驗證。
