# 系統使用、硬體狀態與需求基線

本文件是目前 working tree 的使用入口，回答三件事：怎麼使用系統、目前究竟使用了哪些
硬體，以及功能需求（Functional Requirements, FR）與非功能需求（Non-Functional
Requirements, NFR）有哪些。

> **版本邊界：**本文件包含尚未發布的 post-v0.3.0 working-tree 功能。已發布的 v0.3.0
> 沒有被修改或重新發布；working tree 的 `shipped/current` 代表程式與測試存在，不代表已進入
> v0.3.0 release。

## 1. 本公開 repo 的硬體證據範圍

這套控制軟體已在實驗室以私有硬體 adapter 在真實離子上運行（ARTIQ on Kasli-SoC，含 PMT
計數）；那些 adapter 與原始證據不在此公開。下表只描述本公開 repo 內含的部分。

| 問題 | 本公開 repo |
|---|---|
| 真 ARTIQ/DAX/RTIO/Kasli 執行路徑 | **不含**（實驗室私有 adapter） |
| 真 QM、Qblox 或外部 AWG 執行 | **不含** |
| 真 PMT/camera、DDS、RF/microwave、DC supply 輸出 | **不含**（實驗室私有 adapter） |
| 內含的執行證據 | host-side synthetic/reference software |
| 公開的最高物理主張 | `physical_ion_verified = 0`；真離子結果的原始證據未公開，故不在此標記 |

因此，系統目前可驗證的是控制軟體的 parser、compiler、scan、lifecycle、transport、資料
mapping、evidence 與 failure behavior；不能驗證真實 timing、電壓、頻譜、光子統計、gate
fidelity、離子態或 vendor runtime compatibility。

## 2. 快速使用

### 2.1 安裝目前 working tree

```sh
python -m pip install -e .
```

需要 PyQt6 desktop 時：

```sh
python -m pip install -e '.[gui]'
./start_pyqt.sh
```

### 2.2 QASM input → result

```sh
tisl-qasm --adapter artiq_program --shots 100 --output-format result bell.qasm
```

也可由 stdin 輸入：

```sh
cat bell.qasm | tisl-qasm --output-format jsonl -
```

目前是 fail-closed OpenQASM 2.0/3.0 子集；不支援的 statement、register、measurement 或
readout mapping 會被拒絕，不會忽略後回報假 `completed`。完整子集見
[CONTROL_SCRIPTS_AND_BACKENDS.md](CONTROL_SCRIPTS_AND_BACKENDS.md)。

### 2.3 Scan parameters → result

最小 request：

```json
{
  "schema": "tisl.scan-run/v1",
  "profile_id": "raman-reference",
  "adapter": "artiq_sim",
  "program": {"kind": "none"},
  "axes": [
    {
      "block": "raman",
      "param": "time",
      "linear": {"start": 0.0, "stop": 12.0, "points": 5}
    }
  ],
  "shots": 100,
  "qubits": [0],
  "seed": 7,
  "analysis": "rabi",
  "label": "rabi-scan",
  "extras": {}
}
```

執行：

```sh
tisl-scan --output-format result scan.json
```

### 2.4 Output 怎麼讀

| 欄位／event | 意義 |
|---|---|
| `terminal_state` | `completed`、`failed`、`interrupted` 或 `rejected` |
| `points` | bounded inline telemetry；大型 run 需配 `--output-dir` |
| `counts` / `per_qubit` | joint outcome 與每 qubit marginal；順序為 LSB-first |
| `preflight` | 執行前檢查與 warning |
| `delivery` | multi-transport acknowledgement／gap 狀態 |
| `effective_config_sha256` | 實際 admission config identity |
| `evidence` | claim level、provenance、acceptance、限制與 artifact references |
| `traceable` / `missing_links` | 是否具備完整可追溯鏈；dirty tree 會明確不完整 |

`--output-format jsonl` 會輸出 before／during／after `tisl.control-event/v1`；
`--output-format result` 只輸出一個 `tisl.control-result/v1`。超過 16 points 的 result 必須使用
`--output-dir` 保存完整 `tisl.raw-points/v2` artifact 與 auditable record。

### 2.4 宣告式校正圖 → maintain 閉環（sim lane）

```sh
tisl autocal graph                                  # 載入 bundled reference graph（10 節點）
tisl autocal status --qubit 0                       # 派生的新鮮度（staged view；--view baseline 看可信層）
tisl autocal plan rabi_pi_time --qubit 0            # 只推計畫，無副作用
tisl autocal maintain rabi_pi_time --qubit 0 --yes  # 執行：staged 值、journal、帶證據等級的報告
tisl autocal maintain rabi_pi_time --qubit 0 --yes  # 第二次：nothing to do（已收斂）
tisl autocal values qubit:0.t_pi_us --history       # 值的 tier 歷史（staged / superseded / rejected）
```

store 預設在 `~/.tisl/calibration.sqlite3`（或 `TISL_CALIBRATION_STORE_PATH`），永遠在 repo tree 外。
`maintain` 在非互動 session 沒有 `--yes` 會拒跑；`accept`（升 baseline）在 bundled 發行中一律拒絕，
因為沒有 trusted-real measurement provider——與 HTTP `POST /autocalibration/commits` 的 409 是同一條規則。
整條閉環的證據天花板是 `software_simulated`：它證明編排會收斂、失敗會分類、合成值不會污染 baseline，
不證明任何物理參數真值。完整設計見 [AUTOCAL_DESIGN.html](AUTOCAL_DESIGN.html)。

## 3. 系統內的「硬體」到底是什麼

### 3.1 實際執行 lane

| Adapter | 目前角色 | 真硬體狀態 |
|---|---|---|
| `sim` | deterministic host simulator | synthetic only |
| `artiq_sim` | clean-room ARTIQ-like Rabi scan | 不 import／不執行真 ARTIQ/DAX |
| `artiq_program` | QASM → compiler → clean-room execution | 不執行真 compiler、RTIO 或 gateware |
| `fake_hardware` | 九類 fault injection | 名稱雖含 hardware，實際是 fake |
| `reference_awg` | logical AWG parameter dispatch | 不輸出 waveform／電訊號 |
| `remote_bridge` | synthetic-attested remote protocol seam | physical mode 在 submit 前拒絕 |

### 3.2 Reference device database

`src/tisl/device_db/magic-reference.json` 定義下列 simulated devices：

| Logical device | 模擬內容 | 不代表 |
|---|---|---|
| `core` | deterministic clock/reset | ARTIQ core device |
| `microwave0` | frequency/amplitude/phase/output/pulse state | 真 RF/microwave source |
| `detector0` | deterministic synthetic counts | PMT/camera 或真 photon statistics |
| `dc_supply0` | 4-channel voltage/current/interlock state | 真 trap/DC supply |
| `awg0` | bounded segmented waveform state machine | 真 AWG、trigger timing 或 analog output |

`magic-reference` 與 `raman-reference` profile 內的 `ttl_cooling`、`dds_raman`、
`pmt0_counter`、`gradient_coil` 等名稱是 logical reference roles，不是現場 channel inventory、
接線圖或校正值。

`software-reference-8q` 是為 8-qubit catalog 電路提供編譯與模擬的 synthetic
extrapolation；它不是八離子 topology、channel inventory、校正或 fidelity 的證據。

### 3.3 尚待接入的 real deployment targets

| Target | 真實接入時至少要補 |
|---|---|
| ARTIQ/Kasli | pinned ARTIQ/DAX runtime、device_db、scheduler/RID、RTIO mapping、cancel、safe-state、interlock |
| QM | pinned QM SDK、QUA/program binding、controller config、job/result/cancel/reconcile |
| Qblox | pinned SDK、cluster/module/sequencer map、upload/acquisition/cancel/reconcile |
| AWG | driver/protocol、waveform limits、trigger、upload/start/readback、output disable |
| Custom | exact protocol、units、device map、ack/idempotency、timeout、artifact 與 safe-state |

這些 target 的 data-only inventory 位於 `examples/backend_manifests/`。它們是 onboarding
contract，不是 executable connection configuration，也不含任何真 endpoint、credential、channel
map 或 calibration。

## 4. 功能需求（FR）

| ID | 功能 | 目前狀態 | 驗收邊界 |
|---|---|---|---|
| FR-01 | QASM one-shot input → canonical result | current / synthetic | supported subset completed；unsupported input 零 fake success |
| FR-02 | Linear、explicit、zero-axis、N-D scan input | current / synthetic | capability admission；N-D 必須回完整 coordinates |
| FR-03 | Circuit IR、native lowering、schedule 與 sequence blocks | current | compiler／round-trip／timeline tests；不證明真 RTIO |
| FR-04 | Adapter/plugin abstraction | current | bundled、entry-point、trusted subprocess、remote bridge conformance |
| FR-05 | JSONL、memory、ARTIQ dataset-compatible transport | current | sequence、stage、terminal、capacity、partial-delivery checks |
| FR-06 | Before／during／after lifecycle 與 observability | current | lifecycle、preflight、point、analysis、evidence、terminal events |
| FR-07 | Typed multi-qubit telemetry | current / synthetic | joint counts、marginals、photon histogram、`y` coherence |
| FR-08 | Evidence、raw artifact、record verification | current | config/profile/source/artifact hashes；dirty source 不冒充 traceable |
| FR-09 | HTTP/SSE API 與 optional PyQt6 client | current / reference | loopback reference server；GUI 只透過 API；Circuit Shots 獨立於 Scan |
| FR-10 | Profile、device registry、parameter workspace | current / reference | versioned schema、bounds、canonical hashing；值不是實機校正 |
| FR-11 | Calibration preview、automation profiles、optimization | current / synthetic preview | synthetic candidate 不可寫入 trusted-real baseline |
| FR-13 | 宣告式校正圖、staged/baseline 兩層 store、maintain 計畫與閉環執行 | current / synthetic（sim lane 收斂） | 圖載入 fail-closed；staged 讓收斂、baseline 只收 TrustedEvidence；bundled 無 provider → baseline 恆空 |
| FR-12 | Physical prepare/start/stop safety boundary | pre-hardware software current；GUI 有 exact-plan approval flow；physical NO-GO | 尚無 real adapter、onsite interlock 或 independent hardware evidence；STOP 非 E-stop |

機器可讀的完整功能清單以 repository root 的 `capabilities.yaml` 為唯一真相源；生成的人類可讀
總表是 [CAPABILITY_MAP.html](CAPABILITY_MAP.html)。

## 5. 非功能需求（NFR）

狀態定義：

- `shipped/current`：對應的 automated check 已存在且指向目前 repo 的真實 test path。
- `planned`：可能已有部分 mechanism 或局部測試，但尚未達到該 NFR 自己宣告的完整 acceptance
  gate；不可寫成已完成。

| ID | NFR | SSOT 狀態 |
|---|---|---|
| `maintainability` | Maintainability | `shipped/current` |
| `extensibility` | Extensibility | `shipped/current` |
| `automation` | Automation | `shipped/current` |
| `reliability` | Reliability | `planned` |
| `correctness` | Correctness | `planned` |
| `testability` | Testability | `planned` |
| `observability` | Observability | `shipped/current` |
| `traceability` | Traceability | `planned` |
| `reproducibility` | Reproducibility | `planned` |
| `safety` | Safety | `planned` |
| `fail_closed` | Fail-closed behavior | `planned` |
| `portability` | Portability | `shipped/current` |
| `scalability` | Scalability | `shipped/current` |
| `configuration_management` | Configuration management | `shipped/current` |
| `security` | Security | `shipped/current` |
| `ci_cd` | CI/CD | `shipped/current` |
| `deployment` | Deployment | `shipped/current` |
| `operability` | Operability | `planned` |
| `documentation_quality` | Documentation quality | `planned` |
| `team_onboarding` | Team onboarding | `planned` |

每項 NFR 的 mechanism、automated test、metric、acceptance、failure mode 與 known limitation
以 `quality_attributes.yaml` 為 SSOT；人類可讀說明在
[QUALITY_ATTRIBUTES.md](QUALITY_ATTRIBUTES.md)。

## 6. 接真硬體前的最低文件

每個 deployment 必須另有不可由 request 覆寫的受控文件：

1. exact hardware inventory 與 owner；
2. logical-to-physical device/channel map；
3. pinned driver／SDK／firmware／gateware identity；
4. unit、range、rate、memory 與 work limits；
5. program/sweep/result mapping 與 backend receipt；
6. calibration snapshot 與有效期限；
7. timeout、cancel acknowledgement、restart reconciliation；
8. safe-state、E-stop、independent interlock 與 operator responsibility；
9. electrical／onsite acceptance artifacts；
10. release/build provenance 與 rollback procedure。

在這十項完成前，系統只能稱為 pre-hardware control/reference platform。

## 7. 相關文件

- [CONTROL_SCRIPTS_AND_BACKENDS.md](CONTROL_SCRIPTS_AND_BACKENDS.md)：QASM／scan schema 與 backend onboarding。
- [PLUGIN_PLATFORM.md](PLUGIN_PLATFORM.md)：plugin、subprocess 與 remote bridge。
- [PRE_HARDWARE_READINESS.md](PRE_HARDWARE_READINESS.md)：接線／上電前 gates。
- [PRE_HARDWARE_OPERATIONS.md](PRE_HARDWARE_OPERATIONS.md)：故障、復原與維運演練。
- [EVIDENCE_MODEL.md](EVIDENCE_MODEL.md)：證據等級與 claim ceiling。
- [QUALITY_GATES.md](QUALITY_GATES.md)：測試、lint、typing、publication 與 packaging gates。
- [SUPPORT_MATRIX.md](SUPPORT_MATRIX.md)：Python、OS、GUI、persistence 與 deployment 支援範圍。
