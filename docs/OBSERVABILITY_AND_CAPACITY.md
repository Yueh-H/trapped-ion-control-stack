# 可擴展 Observability 與容量契約

本文件描述 TISL 的 operational observability。它回答的是「哪一層慢、失敗、塞住或接近容量」，不是實驗物理結果本身。Scientific `LivePoint`、安全 audit、evidence bundle 與 operational telemetry 刻意分離；log 或 exporter 遺失不得改寫物理 claim，也不得繞過 fail-closed control path。

## 1. 跨層 correlation

```mermaid
flowchart LR
    HTTP["HTTP route\nrequest_id + trace_id"] --> RUN["RunManager\nexplicit context handoff"]
    RUN --> PIPE["Pipeline\npreflight / admission / analysis / evidence"]
    PIPE --> ADAPTER["ExecutionAdapter\nexecute attempt"]
    ADAPTER --> SQLITE["SQLite journal\nintent / events / snapshot"]
    SQLITE --> BROKER["Bounded StreamBroker"]
    BROKER --> SSE["SSE run stream\nlinked request, same trace"]
    HTTP --> OBS["ObservabilityHub"]
    RUN --> OBS
    PIPE --> OBS
    ADAPTER --> OBS
    SQLITE --> OBS
    BROKER --> OBS
    SSE --> OBS
    OBS --> JSONL["Structured JSONL"]
    OBS --> METRICS["Bounded metrics"]
    OBS --> ALERTS["Central alert policy"]
    OBS --> SINK["Injected ObservationSink"]
```

HTTP 產生 server-owned `request_id`、`trace_id` 與 root span。提交 run 時，`RunHandle` 保存綁定 `run_id` 的 context；background thread 必須明確 `activate()`，不假設 context 會自動跨 thread。SSE 新請求產生新的 request span，但 link 回該 run 的 trace。因此一次 run 的 API、Pipeline、Adapter、SQLite 與 SSE 事件可以由 `trace_id + run_id` 查回完整路徑。

## 2. 重要節點的觀測契約

| 節點 | Structured event / span | Metrics | 主要告警 | 容量行為 |
|---|---|---|---|---|
| HTTP | 固定 route id、bounded method、status、bytes、latency；不記 raw query/header/body；未知 method 正規化為 `OTHER` | request rate、latency、request/response bytes、active/rejected connections | P1 server error / worker capacity | JSON body 1 MiB；64 workers；accepted socket 10 秒 read timeout；所有 supported/unsupported method 都有 correlation/access event；超量在建立 worker 前關閉；built-in server loopback only |
| Run admission | active/retained/pending run、adapter resolution、terminal outcome | active/pending runs、retained handles、run duration/rate | P1 active/work/broker/adapter-domain capacity、stuck timeout | RunManager work 與 broker view 在 resolver、run id、SQLite intent、physical preflight/lease/approval/audit 前共同預留；pending→active 原子移轉。32 active、256 handles、64 個 process-lifetime adapter id；每 run 10,000 points／5,000,000 total shots／1,000,000 dense cells／1,000,000 photon-histogram cells；in-flight 上限 20,000／10,000,000／2,000,000／2,000,000；service 預設每 qubit histogram 64 bins；只淘汰 oldest terminal |
| Pipeline | preflight、admission、execute attempt、analysis、evidence；actual-work rejection 帶 fault taxonomy | 每階段 rate/latency、accepted LivePoint count | 失敗依 component/outcome 聚合 | 不建立 per-shot span；每個外掛 point 先 canonicalize 並驗證 run/index/grid/shots/count shape/readout telemetry，再 persistence/broker；attempt 完成與 sink close 原子化，partial/retry/late callback fail closed；完整 grid 才可正常完成 |
| Adapter | 每次 execute attempt；adapter id 同時是 structured attribute 與 registry-bounded metric label，不接受 request 任意值 | execute rate/latency、LivePoint count | execution error | retry 次數由既有 policy 控制；新增 adapter 必須納入 series-capacity review |
| Hardware completion | active settlement marker → provisional audit → **atomic terminal lifecycle + settled audit + terminal snapshot** → lease ownership transfer → cleanup enrichment | generic operation rate/latency、active hardware/open lease status、terminal evidence digest | P0 safety/audit/restart recovery；P2 lease cleanup degradation | 每個 physical run 一把 OS lease；atomic terminal evidence 未完成就不釋放；close 不重試 |
| SQLite | intent/event/snapshot/audit/idempotency/read spans | DB/WAL bytes、run/event/audit/plan/idempotency rows、operation latency | P0 audit integrity；P1 persistence/capacity | 100,000 runs、100,000 events/run、100,000 plans、100,000 idempotency keys、1,000,000 audit rows；record-size 與 8 GiB conservative write-admission estimate 到界拒絕 |
| Broker | stale/late rejection、overflow、eviction、timeout fallback | subscribers、queue depth、retained runs/points、drops | P1 stream capacity、run timeout；P2 rejected telemetry | 256 run views、10,000 points/run、32 subscribers、1,024 events/subscriber、500 replay events/run |
| SSE | connection outcome/duration、events/bytes sent | active/total connections、event/byte rate | disconnect warning、broker overflow P1 | admission 在 HTTP 200 前執行；滿載回 429；300 秒 reference 上限；overflow 先送 `gap` |
| Process | snapshot refresh | uptime、RSS、CPU、threads、export queue depth/drops | 由部署 SLO 決定 | 2,048 recent events、4,096 metric series、256 priority-preserving alerts、1,024 queued exports；stdout 僅 JSONL，startup banner 走 stderr |

HTTP 的 durable `/runs/{run_id}/events` 使用 `after_sequence` 與 `limit` 分頁，預設 1,000、單頁最多 10,000。這避免網路請求把完整歷史一次載入記憶體。Python `SqliteControlStore.run_events(run_id)` 為相容既有 caller，省略 `limit` 時仍回傳完整、但受 `max_events_per_run=100,000` hard bound 的歷史；需要服務化或不可信 caller 時應明確傳入 page limit。序號仍逐頁驗證；gap 不是被當成正常結果。

Durable `/runs` 同樣使用 `offset` / `limit`；它讀 store-backed history，不以 RunManager 的 256-handle live cache 冒充完整清單。兩個舊式無 query 的 bare-list endpoint 一旦超過 1,000 筆會明確回 409，不會以 HTTP 200 靜默截斷。

SQLite 的 row count、per-run event count、record size 是程式內 hard admission contract；`max_storage_bytes` 是依目前 DB+WAL、payload 與保守 expansion factor 計算的 write-admission estimate。SQLite page layout、WAL 與 filesystem allocation 使它**不是物理磁碟 hard quota**。正式部署仍必須配置獨立 filesystem/project quota、free-space alarm、archive runbook，不能把此估算引用成「磁碟絕不超過 8 GiB」。

高頻的成功 point-journal write 只更新 operation counter/latency histogram，不為每個 point 寫一筆 recent trace/JSONL；intent、snapshot、read 與任何 write failure 仍保留 structured event。這避免 observability 成為 scan 點數的第二份無界資料流。

Run admission 是單一 ownership protocol，不是三層各自「先看一下容量」。`RunManager` 先精確保留 points、shots、dense result cells 與一個 broker view；broker reservation 以 broker-owned identity membership 驗證，偽造、跨 broker、重用 token 都不能穿越 hard cap。adapter id 僅接受 1–128 字元的 ASCII bounded domain；同一 id 的 concurrent resolver 使用 single-flight，callback 在 manager lock 外執行，而且 in-flight resolution 會出現在 capacity status。physical START 若容量不足，不執行 fresh preflight、lease acquisition、approval consumption、start audit 或 idempotency write。

Adapter 是不受信任的 extension boundary。只有 exact `LivePoint` 會被接收，並重建成 canonical instance；因此 subclass 覆寫 `to_event()`、frozen dataclass mutation、foreign run id、duplicate/out-of-order index、錯誤 x grid、shots/count mismatch、非有限 y、錯誤 marginal/photon histogram/threshold，都不能在 durable journal 與 broker 形成不同內容。每個 attempt 使用 epoch sink；成功的 complete-check、attempt invalidation 與 sink close 在同一把 lock 內完成。只有 adapter 明確拋出、尚未發布 work 的 retryable fault才可 bounded retry；normal return 的 zero/partial data 都是 non-retryable contract failure，因為「沒有 point」不能證明 adapter 沒有做外部副作用。callback 即使丟出或被 adapter 吞掉 `BaseException`，publication failure 仍會被 latch，不能得到 COMPLETED。

Analyzer 回傳也屬資料邊界：必須是非空、最多 128 個 bounded-name、finite numeric 的 plain dict，之後才進 acceptance/evidence/JSON。analyzer exception、NaN/Infinity 或 malformed output 會讓原本完整的 run 一致收斂成 FAILED；已由 operator 中止的 partial run仍維持 INTERRUPTED，不被 secondary fit error 改寫。

Physical run 的完成順序是安全契約的一部分。Pipeline 先把 storage-only settlement marker 留在 `status=active` 的 row（不公開 terminal result），再寫 provisional `hardware.run.settlement_staged` audit。完成 policy 決定最終 safe/unsafe 後，terminal lifecycle batch、`hardware.run.settled` 與 terminal snapshot 由同一個 SQLite transaction 提交；hash-linked audit 以 `terminal_evidence_sha256` 綁定不受 cleanup enrichment 改變的 terminal evidence，並以 `terminal_events_sha256` 綁定完整 lifecycle batch。Verifier 會交叉檢查 row、audit、event count/revision/digest，而且 terminal 之後只允許 `settlement_warning`。

若 SQLite `commit()` 已成功但 acknowledgement 遺失，系統會 read back 並驗證同一 evidence digest；只有完全吻合才接受成功，否則 live/SSE 轉為 failed/unsafe、latch inhibit 並保留 lease。Crash 發生在 atomic commit 前，restart 會把 active physical run 標為 indeterminate、追加 failed supersession lifecycle 並 latch `system:restart-recovery`；crash 發生在 atomic commit 後、cleanup enrichment 前，terminal claim 保留，但 `hardware_cleanup_complete=false` 會觸發 durable restart inhibit、cleanup warning 與 `restart_recovery_required=true`，不會直接開放下一次 PREPARE。

Atomic terminal commit 成功後才授權把 lease descriptor ownership 交給 OS `close()`。授權決策與 inhibit/close 序列化，但可能阻塞的 close 在 lifecycle lock 外執行；controller tracking entry 會保留到 close 返回，使 status/close 能看見 in-flight ownership。POSIX close error 可能發生在 kernel 已解除 `flock` 之後，重試反而可能關掉已被重用的 descriptor；因此此錯誤不會把已安全且 durable 的 run 事後改成 unsafe，也不會重試 close。系統會在 run snapshot 寫入 `cleanup_warning`、在 hardware status 設定 sticky `lease_release_degraded=true` / `degraded=true`，並產生 P2 `hardware_cleanup_degraded` alert。這是 availability/operations degradation，不是物理 safe-state 的額外證明。

相反地，adapter 若未回報 `inhibited=true` 且 `safe_state_confirmed=true`，或已確認的 safe-state control event 無法 durable journal，Pipeline 會在返回 failed result 之前同步設定 `RunHandle.unsafe=true`、latch inhibit，並保留 per-run lease；`hardware_cleanup_complete` 保持 false。這條 P0 路徑與「safe-state 證據已 durable 後的 close ambiguity」不可混為一談。

Process-lifetime controller instance lock 使用相同的 descriptor ownership-transfer 規則，兩種 exported lease object 都用 object-local lock 原子交換 fd，因此 concurrent `release()` 也只會 close 一次。Controller close ambiguity 的影響更高：control plane 在呼叫 OS close **之前**先永久轉成 closed，避免 kernel 已放鎖時舊 plane 與新 process 同時可 START。close 不重試，呼叫者收到 sanitized error，並產生 P1 `controller_ownership_close_degraded` alert；此時必須重建 process/control plane，不能繼續使用舊 instance。若 durable inhibit persistence 曾失敗，close 直接拒絕並保留 canonical instance ownership，避免用 close/reopen 清掉 process-local inhibit。

## 3. Metrics 的擴展規則

所有 latency/rate 使用同一組 bounded labels：`component`、`operation`、`outcome`。Route 使用宣告表中的 handler id，不使用 raw URL；未知 HTTP method 合併成 `OTHER`。Adapter label 只能來自 RunManager 最多 64 個 process-lifetime admitted ids，超量 fail closed，不能靠淘汰 label 來假裝 Prometheus series 已消失。run id、trace id、qubit id、device serial、error message 都不可成為 metric label。它們只存在 structured event attribute 或 trace context。

新增節點時：

1. 在 `default_metric_specs()` 宣告 metric、unit、描述、允許 labels 與 histogram buckets。
2. 只在 composition-owned `ObservabilityHub` 上 increment/observe；控制邏輯不 import Prometheus、OpenTelemetry 或特定 vendor SDK。
3. 以 `hub.span(component, operation)` 記 latency/rate；高頻資料改用 counter，不建立每 shot / 每 histogram bin span。
4. 加入 metric series capacity 測試；任何動態 label 必須先證明值域有界。

## 4. OCP：新增 exporter 不修改 emitters

`ObservationSink` 是 exporter port。每個 `Observation` 在進入 hub／sink 前會重建 exact canonical `Observation` 與 `ObservationContext`，再完成最大深度 8 的 recursive redaction、cycle/truncation 處理、detached copy 與 immutable freeze；hostile subclass 或 malformed direct `emit()` 只增加 drop counter，不會進 JSONL 或 injected sink。新增 OpenTelemetry、OTLP、檔案 rotation 或 lab collector 時，只新增一個實作 `emit(observation)` 的 sink，並在 service composition 注入：

```python
hub = ObservabilityHub(sinks=(MyOtlpSink(...),))
manager = RunManager(observability=hub, ...)
server = make_server(manager, observability=hub)
```

HTTP、Pipeline、Adapter、SQLite、Broker 與 SSE 不需要修改。Hub 以 1,024 筆 bounded queue 與 daemon worker 隔離 JSONL / sinks；caller 只做 `put_nowait`，queue full 會增加 `tisl_observations_dropped_total{reason="export_queue_full"}`。因此 blocking exporter 不得卡住 run、safe-state 或 inhibit。若 exporter 另需 retry/batching，它仍必須使用自己的有界 buffer；shutdown 只做 bounded `flush/close`，不無限等待第三方 sink。

## 5. Central alert policy

| Severity | Rule | 必要反應 |
|---|---|---|
| P0 | hardware safety/inhibit failure | 停止新的 physical START；保留 inhibit/lease；operator recovery |
| P0 | audit integrity invalid/unavailable | physical control 維持 fail closed；驗證 store/backup |
| P1 | persistence failure/capacity | 停止 admission；保存錯誤與容量摘要；執行 verified archive/runbook |
| P1 | broker/run capacity、subscriber overflow | client 依 `gap` 重讀 durable events；調查 consumer latency，不盲目放大 queue |
| P1 | lifecycle timeout fallback | 查 worker、adapter、persistence latency，結果標記 degraded/failed |
| P1 | HTTP 5xx / worker capacity | 由 trace 定位失敗 component；worker 滿載先檢查 idle/slow client 與 proxy policy；不可只重試 physical action |
| P1 | controller ownership close ambiguity | 舊 control plane 已 fail-stop；檢查 OS/process health 後重建，不得 retry 舊 descriptor 或繼續呼叫舊 instance |
| P2 | stale/late telemetry rejection | 查 run identity、state revision、producer ordering；資料不併入 evidence |
| P2 | hardware lease close ambiguity | 查 `cleanup_warning`、hardware status 與 OS/process health；不得 retry 同一 descriptor，也不得把 warning 引用成 physical unsafe 或 safe-state evidence |

Bundled policy 提供一致分類與 bounded active-alert records；capacity churn 只可淘汰同級或較低優先級，P2 不可隱藏 P0/P1，drop/eviction 另有 counter。它不負責 email/PagerDuty routing、acknowledgement lifecycle 或 burn-rate SLO；那些由 injected sink/collector 實作。

## 6. 面對更多 qubits 的 observability 擴展

Qubit 數增加時，最大的風險是 label cardinality 與 per-shot telemetry，而不是 trace id 本身：

- 不建立 `qubit=<id>` 的全域 metric series；使用 run-level counters/histograms，per-qubit 結果保留在 typed `LivePoint` payload。
- Service boundary 規定 `RunConfig.qubits` 必須宣告涵蓋所有可能 readout qubits 的上界集合；admission 同時計算 `points × 2**len(qubits)` 的 dense-result cells，Pipeline 再逐點強制 actual `counts` bins 不得超過這個 reservation。超過 per-run 或 aggregate in-flight budget 時，在 adapter resolver 與 worker 建立前同步拒絕；bundled `artiq_program` profile 因會讀 q0/q1，已明確宣告兩顆。調高此值前要先用 memory/latency load test 證明，不可只把數字放大。
- `LivePoint` core contract 的 `per_qubit_photon_histograms` 每顆、每點最多 4,096 bins，且必須 typed、非負、sum=shots；service composition 另預設最多 64 bins/qubit，並以 `points × len(qubits) × bins` 預留獨立 per-run 1,000,000／in-flight 2,000,000 cells。實驗若需要更高解析度，可注入新的 `RunWorkLimits`，但必須同時調整兩層 cell budget並做 load test；大量 qubits 的完整分布應改走有界 artifact/object-storage port，不把高解析 payload 常駐 live cache。
- GUI 只訂閱當前 run 的 bounded stream；完整 event history 走 SQLite pagination。
- `max_points_per_run` 是 live cache 上限，不是科學資料宣稱；truncation 必須顯示 `total_points / retained_points / dropped_points`。
- 多 qubit joint distribution 有 `2^n` 成長時，不把每個 basis state 轉成 span 或 label。應在 analysis layer 產生有界摘要（selected marginals、parity、top-k states）並將完整 artifact 交給獨立 object storage contract。
- 若單機 SQLite 的 write latency 或 WAL bytes 接近 SLO，先由既有 persistence spans 證明瓶頸，再把 store port 演進為外部 durable backend；不可讓 GUI 或 adapter 直接繞過 RunManager 寫另一份 history。

## 7. 查詢與驗收

- `GET /api/v1/observability`：metrics、active alerts、recent trace events、run/broker/SQLite capacity；`recent_limit` 預設 256、最大 512，輸出不含 database path 或 raw payload。
- HTTP response headers：`X-Request-ID`、`X-Trace-ID`。
- `tests/unit/test_observability.py`：redaction、exporter OCP、metrics、alerts、broker/run/SQLite bounds、pagination。
- `tests/unit/test_pipeline_work_guard.py`：外掛 actual work、canonical point、retry epoch、concurrent/late sink、publication、完整 grid 與 finite fit 的 fail-closed contract。
- `tests/unit/test_run_manager_persistence.py`：manager/broker 雙重 reservation、SQLite intent rollback/ambiguous acknowledgement reconciliation、pending→active work accounting。
- `tests/contracts/test_observability_http.py`：真 socket + background thread + SQLite + SSE 的完整 trace correlation。

目前能證明的是單機 reference composition 的 software integration。它不能證明外部 collector 可用性、多主機 clock correctness、production SLO、真硬體 timing 或物理量測正確性。
