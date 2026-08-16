# QASM、Scan scripts 與 backend onboarding

本文件回答兩件事：現在能否明確做到 `INPUT QASM -> OUTPUT RESULT`，以及接上
ARTIQ、QM、Qblox、AWG 或自製系統時，backend 必須提供哪些內容。

結論是：repository 內的 clean-room synthetic lane 已能端到端執行；真 vendor runtime
與真硬體則只有明確的 plugin／gateway／transport contract，尚未因為介面存在而被宣稱為
已驗證。所有 physical output 仍必須走 service-owned approval、resource lease、readiness、
safe-state 與獨立 interlock。

## 1. 兩個正式 entry point

安裝 package 後使用：

```sh
tisl-qasm [options] program.qasm
tisl-scan [options] request.json
```

從 source checkout 直接執行：

```sh
PYTHONPATH=src python3 -m tisl.control.qasm_cli program.qasm
PYTHONPATH=src python3 -m tisl.control.scan_cli request.json
```

`examples/control_scripts/run_qasm.py` 與 `run_scan.py` 只是上述正式 entry point 的薄 wrapper，
不含第二套 parser、schema 或 execution pipeline。

兩個命令都有兩種 output：

- `--output-format jsonl`（預設）：逐行輸出 `tisl.control-event/v1`，包含 before／during／after。
- `--output-format result`：只輸出一個 `tisl.control-result/v1` JSON object。

`result` 內最多 inline 16 points。超過 16 點時必須加 `--output-dir DIR`，由
`tisl.raw-points/v2` 保存完整 telemetry，result 只保留前 16 點並回報
`points_truncated`、relative `record_path` 與 content-addressed raw artifact。這是可稽核的
run record；目前不宣稱 legacy `tisl replay` 對 control-script record 一定得到 `MATCH`，因為
兩者的 analysis/adapter composition metadata 尚不同。

exit code 固定為：`0` completed、`1` 執行後 failed/interrupted、`2` input/admission rejected。
若 point 或 device side effect 可能已發生，後續 persistence/transport failure 會輸出
`terminal_state=failed`、`execution_may_have_occurred=true`、`retry_safe=false`，不會誤標成
pre-execution `rejected`。

## 2. 明確的 QASM input -> result

例：

```qasm
OPENQASM 3.0;
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
measure q -> c;
```

執行：

```sh
PYTHONPATH=src python3 -m tisl.control.qasm_cli \
  --adapter artiq_program \
  --profile-id magic-reference \
  --shots 100 \
  --output-format result \
  bell.qasm
```

輸出是一個 strict JSON object，至少包含：

```json
{
  "schema": "tisl.control-result/v1",
  "run_id": "...",
  "terminal_state": "completed",
  "completed_points": 1,
  "total_points": 1,
  "is_partial": false,
  "fit": {
    "mean_probability": 0.5,
    "min_probability": 0.5,
    "max_probability": 0.5
  },
  "points": [
    {
      "index": 0,
      "coordinates": {},
      "shots": 100,
      "counts": [50, 0, 0, 50]
    }
  ],
  "effective_config_sha256": "...",
  "evidence_sha256": "...",
  "evidence": {}
}
```

`counts` 的實際值由 seed/shots 決定；上例是 Bell-state shape 的 synthetic illustrative value。
QASM 是真正 zero-axis one-shot：
`axes=()`、`dimensions=0`、`total_points=1`，不再製造假的 dummy scan axis。
`--qubits` 是 allowed/readout reservation，不是改寫 QASM measurement；預設涵蓋所有 declared
qubits，且必須至少包含 QASM measured qubits。實際 result 的 `readout_qubits` 仍由 QASM
measurement 決定，joint count index 採該 tuple 的 LSB-first 順序。

目前 parser 刻意是 fail-closed 子集，不是完整 OpenQASM implementation：

- 若提供 header，只接受 exact `OPENQASM 2.0` 或 `OPENQASM 3.0`；include 只接受
  `qelib1.inc`/`stdgates.inc`。支援 OpenQASM 2 `qreg`/`creg` 與 OpenQASM 3 sized
  `qubit`/`bit` declaration；必須 exactly one quantum register，最多 one classical
  register，且兩者各自不得超過 12 bits。
- `x/y/z/h/t`、`rx/ry/rz`、`cx/cnot/cz/swap`、`cp/cry/ccx`、`xxphase`、indexed `delay`、`barrier`
  與 `measure` 的每個 operand 都必須指向已宣告 register，index 也必須在範圍內。
- measurement 可不寫 classical destination；若寫，只接受
  `q[i] -> c[i]` identity mapping。`measure q -> c` 則要求兩個 register 同尺寸。
  現有 IR/result 是以 measured qubit 編號表達，不會假裝已保留無法表達的
  classical remapping。
- 所有 measurement 必須形成 terminal suffix；同一 qubit 不可重複 measurement，第一個
  measurement 後也不可再有 gate/delay/barrier。這個 synthetic statevector lane 不支援
  mid-circuit collapse，所以會明確拒絕而不是忽略 placement 後回錯結果。
- multi-register、ghost register、out-of-range index、undeclared/wrong classical destination
  都會在 backend 執行前輸出 `rejected`，不會產生 point。通過驗證的 declaration
  與 operand binding 也會保留在 parsed `Circuit.metadata`。

QASM 會綁定 `control_program_kind=qasm`。所選 adapter 必須在 capability 中宣告
`accepted_program_kinds` 包含 `qasm`；例如把 QASM 指給只吃 scan parameters 的 `sim`，
會在第一個 point 前得到 `rejected`，不會把程式忽略後回報假的 `completed`。
若另帶 typed sequence，sequence 必須包含 exactly one enabled `gate_operation`，且
`sequence.qubits` 必須與 QASM measured qubits 完全相同；漏掉 gate、disable/duplicate gate，
或把 q0 measurement 改到 q1 都會在執行前拒絕。
`readout_source=edge_counter` 只可用於 exactly one measured qubit；multi-qubit QASM 必須用
能回傳完整 joint counts 的 readout，否則零 point 失敗。

目前 `artiq_program` 是 bundled clean-room software runtime。它驗證 TISL QASM parser、
compiler、schedule、point、analysis、evidence 與 lifecycle；不等於真 ARTIQ compiler、
`dax.sim`、RTIO、gateware、Kasli 或離子已執行。

## 3. 明確的 Scan parameters input -> result

Scan request 使用 exact `tisl.scan-run/v1`：

```json
{
  "schema": "tisl.scan-run/v1",
  "profile_id": "rabi-time-reference",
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
PYTHONPATH=src python3 -m tisl.control.scan_cli \
  --output-format result \
  scan.json
```

`program.kind` 只有四種：

| kind | value/source 的意義 |
|---|---|
| `none` | adapter 自己的固定、已安裝行為；不得有 `source` |
| `qasm` | `source` 是 QASM text |
| `backend_ref` | `source` 是 server/gateway 已知的 opaque program id |
| `installed_script` | `source` 必須等於被選取的 trusted script adapter id |

每一軸必須二選一：

```json
{"block":"drive","param":"amp","linear":{"start":0.0,"stop":1.0,"points":11}}
```

或：

```json
{"block":"drive","param":"amp","explicit":{"values":[0.0,0.1,0.4,1.0]}}
```

adapter capability 另行宣告 dimensionality 與 explicit-axis 支援。目前 `artiq_sim` 是
linear-1D-only；`artiq_program` 的 0/1/2-D 路徑有直接測試，>2-D 目前只有 structural
admission，result/preflight 會帶 non-critical unverified warning。2-D 以上每一個
`LivePoint` 都必須回傳完整 `coordinates` map 和 exact axis addresses；TISL 不會用預期 grid
補出 backend 沒回報的第二軸。現有 N-D analysis 只允許明示為 coordinate-invariant 的
`snapshot`；scalar-x fitter 不得把不同 coordinate tuple 壓成同一條 x curve。

## 4. Input security boundary

QASM/scan request 可以提供 program、sweep、shots、qubits、analysis 與有限的 typed options；
schema 沒有 connection、credential 或 executable 欄位，並拒絕其明顯 encoding。

`extras` 是 allowlist：`readout_source`、`sequence`、`overrides`、`experiment_model`、
`model_parameters`、`point_delay_s`、`plugin_parameters`。其中仍會遞迴
拒絕 endpoint/URL/host/IP/port/token/password/credential/API key/command/argv/executable/
module/driver/path/transport 等 key，也會拒絕藏在 value 裡的 URI、IP 與 absolute path。

endpoint、TLS、credentials、driver imports、device map、calibration、safety limits、trusted
script argv/cwd/env 都必須由 server composition root 或 gateway operator 擁有。
上述文字/值檢查只能擋明顯 encoding，不能證明任意字串沒有被編碼成 secret 或 command。
真正的 security guarantee 是 reviewed `PluginDescriptor` typed schema 與 adapter governance：
adapter 不得把 client `plugin_parameters`/metadata 解讀成 endpoint、auth、argv、module 或 path。
零參數 descriptor 也會拒絕任何 undeclared plugin parameter。

## 5. Before / during / after observability

在所有 sink 正常 acknowledgement 的 happy path，每個 transport 都收到完全相同且 gap-free
的 `tisl.control-event/v1` envelope：

```text
schema, sequence, emitted_at_s, stage, type, run_id, payload
```

| stage | event / observation | 核心內容 |
|---|---|---|
| before | `request` | request schema、mode、program kind/hash、config hash、dimensions、point/shot budget |
| before | `backend` | adapter identity、claim ceiling、program/axis capabilities、synthetic flag |
| before | `admission` | descriptor 宣告的 program-kind、global/plugin work limit、scan shape；不支援即拒絕 |
| before | lifecycle / preflight | created→preparing→prepared、device/capability checks |
| during | lifecycle / point / observation | running、index、完整 coordinates、counts、timestamp、backend sequence |
| during | cancellation/control | timeout/requested cancel、ack/readback；physical lane 的 control reports |
| after | lifecycle / analysis / evidence | finalizing→finalized、fit/snapshot、acceptance、provenance |
| after | `observability_summary` | trace id、recent event count、alerts、export queue |
| after | `result` 或 `rejection` | terminal state、partial/completed work、points、hashes、evidence |

`stage` 是 transport delivery/lifecycle phase，必須單調 before→during→after；async observation
保留自己的 operation/timestamps，但若較晚才送達，event stage 會 clamp 到當下 phase。
preflight 的完整 checks（含 non-critical warning）同時存在 event 與 result。dirty source tree
若沒有額外 build/tree digest，evidence 會明確 `traceable=false`。
一般 wheel/site-packages 安裝若沒有 build-time embedded commit 與 wheel/image digest，也會誠實
缺少 exact source identity；vendor deployment 要宣稱可追溯，必須在 build/composition 注入並核對。

`LivePoint` 適合 bounded scalar/count data。waveform、IQ trace、camera frame 或大量 acquisition
必須寫成 bounded content-addressed artifact，event 只帶 media type、byte count 與 SHA-256
manifest；不能把大型資料硬塞進 point 或 ARTIQ dataset event。
control lane 的 `y` 固定是第一個 `readout_qubits` marginal 的 bright/shots probability；joint
counts、marginals、thresholded photon histogram 與 `y` 任一互相矛盾都會 fail closed。

## 6. Transport choices

同一個 `ControlEventStream` 可以 fan out 到多個 transport：

| transport | 用途 | 已驗證內容 |
|---|---|---|
| `JsonlTransport` | shell、file、log collector、其他語言 consumer | strict JSONL、每筆 flush、sequence identity |
| `MemoryTransport` | embedding、tests、callback bridge | exact event object |
| `ArtiqDatasetTransport` | ARTIQ-compatible `set_dataset` writer | run-scoped key、event/point/result aliases、manifest、bounds |

ARTIQ dataset keys 是：

```text
tisl.control.<run_id>.events.<sequence>
tisl.control.<run_id>.points.<index>
tisl.control.<run_id>.latest
tisl.control.<run_id>.phase
tisl.control.<run_id>.result
tisl.control.<run_id>.manifest
```

`ArtiqDatasetTransport` 可接真正 `EnvExperiment.set_dataset` 或 compatibility writer；目前測試
證明的是 dataset binding/identity，不是 ARTIQ master/database/RTIO。若 backend 在另一個
environment 或 host，使用 versioned `tisl.remote-execution/v1` gateway；若是本機已審核 CLI，
使用 server-owned `ScriptSpec` JSONL subprocess。兩者都禁止 request 指定 endpoint/command。
bundled `remote_bridge`/`tisl-artiq-bridge` descriptor 只允許 health response attested
`execution_mode=synthetic`；宣告 physical 的 gateway 會在 submit 前拒絕。真 physical gateway
必須改走 `HardwareControlPlane` 與 `HardwareExecutionAdapter`，不能把 synthetic descriptor
指向真設備。
dataset transport 會在執行前 reservation 最大 event count並保留 terminal slot；
`events.<sequence>` 是 recovery 的 canonical blob，aliases/manifest 可由它 reconcile。多 key
dataset writes 並非 ARTIQ transaction，因此 deployment 仍需監控/修復 partial alias write。

Multi-sink fanout 會嘗試每個 sink；任一 sink 失敗時，該 sequence 仍視為 attempted 且永不重用，
但 point 只有在所有 sink acknowledgement 後才計入 `completed_points`/inline result。失敗 result
的 `delivery` 會記錄 gap、partial-delivery、first/last gap sequence 與 all-sink acknowledgement
進度。terminal 也只有所有 sink acknowledgement 後才是 stream terminal；若 terminal 本身只有
partial delivery，`terminal_attempted=true` 會阻止 runner 再送一個內容不同的第二 terminal，
各 sink 必須依 sequence gap 與 producer diagnostics 做 reconciliation。

`--timeout` 對 in-process adapter 是 cooperative：在 execution boundary/point sink 才能觀察。
真正 hard timeout/cancel/reconcile 必須由隔離的 trusted subprocess 或 remote gateway 擁有；
不能用一條仍可能留下 side effect 的 background thread 冒充 hard cancellation。
remote bridge 會在空 poll 期間檢查 cancellation，並在自己的 execution deadline 嘗試 bounded
cancel acknowledgement；physical deployment 仍必須另做 terminal reconciliation。

## 7. 每個 backend 必須配上的內容

新增 backend 不是只寫一個 `execute()`。至少要交付：

1. `PluginDescriptor`：stable id、implementation version、factory、typed parameter schema、limits。
2. `AdapterCapability`：claim ceiling、synthetic/approval、`accepted_program_kinds`、min/max
   dimensions、explicit-axis support、backend-specific limits。
3. Program binding：QASM translator、opaque backend ref 或 trusted script id；canonical hash、
   allowlist 與 unsupported-program tests。generic vendor lane 若要證明「實際消費 bytes」，還要
   回傳並核對 backend receipt/program hash；capability membership 只證明 declared support。
4. Sweep binding：每個 `block.param` 對應的 backend parameter、unit、bounds、linear/explicit
   能力；unknown/out-of-range 在 first point 前拒絕。
5. Server-owned connection：endpoint/TLS/auth、runtime identity、driver/SDK version、restart
   identity；request 不得覆寫。
6. Device/resource map：logical id、channel/module/sequencer、unit、firmware、resource ownership。
7. Result mapping：backend result 到 `LivePoint`/artifact/fault/result；每個 N-D point 的完整
   coordinates、freshness、sequence、shot/count identity。joint counts、LSB-first per-qubit
   marginals、thresholded photon histogram 必須互相一致。
8. Lifecycle control：timeout、cancel acknowledgement、restart/reconcile、partial result、
   idempotency與 retry-before-side-effect policy。
9. Physical safety：`HardwareExecutionAdapter`、one-shot approval、lease、fresh readiness、immutable
   safety documents、`safe_state()`、`emergency_stop()` 與獨立 physical interlock。
10. Evidence/acceptance：program/config/device/calibration/artifact hashes，與獨立量測才能提升的
    claim ceiling。

`examples/backend_manifests/*.json` 是五份 synthetic onboarding inventory；不是 executable
configuration，也不會 import vendor SDK 或開啟 output。

## 8. ARTIQ、QM、Qblox、AWG、Custom 的實際分工

| backend | TISL 端 | backend/gateway 端還必須完成 | 目前 claim |
|---|---|---|---|
| ARTIQ | QASM/scan contract、clean-room lanes、ARTIQ dataset transport、remote bridge plugin shape | 真 ARTIQ/DAX packages、experiment allowlist、scheduler RID、dataset revision、device_db、RTIO/cancel/safe state | synthetic verified；vendor/physical unverified |
| QM | common plugin/remote protocol、program/scan/hash/event contract | pinned QM SDK、QUA/program translator、controller config、job/result/cancel/reconcile、device acceptance | planned only |
| Qblox | common plugin/remote protocol、program/scan/hash/event contract | pinned SDK、cluster/module/sequencer map、upload/acquisition/cancel/reconcile、firmware/device acceptance | planned only |
| AWG | `reference_awg` synthetic lane、typed DeviceRegistry/ExecutionAdapter boundary | driver/protocol、waveform format/memory/rate、trigger、upload/start/readback、output disable、electrical acceptance | synthetic reference only |
| Custom | plugin SDK、trusted subprocess、remote gateway、typed events | exact protocol/units/map/ack/timeouts/reconnect/safe state/artifacts、its own conformance/acceptance | common seams verified only |

真 ARTIQ/QM/Qblox/AWG runtime 應隔離在自己的 plugin/gateway environment；核心 package 維持
runtime zero-third-party dependency。vendor SDK API 名稱與版本必須由該 plugin 的 pinned tests
證明，不能在 common manifest 中臆造。

## 9. Claim ceiling

- `software_simulated`：只證明 software path 與 synthetic model。
- `integration_tested`：可證明 versioned adapter/transport/gateway contract；仍不證明 hardware。
- `electrically_verified`：需要獨立 timing/amplitude/spectrum/readback artifacts。
- `physical_ion_verified`：需要 onsite ion experiment 與相應 acceptance evidence。

SDK、gateway 或 device 自報 success 不能自行提高 claim。`artiq_program`、`artiq_sim`、
`reference_awg` 的名稱也不能當作 vendor certification。

## 10. Backend 驗收清單

在標成 vendor-runtime verified 前，至少必須通過：

1. manifest strict JSON parse、exact required sections、無 secret/非 loopback infrastructure value。
2. QASM/backend ref/installed script/none 四種 program admission 的正反測試。
3. zero-axis、linear、explicit、N-D capability tests；missing/wrong second axis fail closed。
4. malformed/foreign/replayed/gapped point、wrong shots/counts/run id/terminal 的 fault campaign。
5. success/partial/fault/timeout/cancel/restart/reconcile 的完整 lifecycle。
6. connection/device map/runtime/firmware identity 與 server-owned configuration review。
7. artifact size/hash、event bounds、credential/traceback/absolute-path non-disclosure tests。
8. physical lane approval/lease/readiness/safety-document/safe-state/E-stop tests。
9. pinned vendor runtime conformance artifacts。
10. onsite electrical/physical acceptance；沒有這項就不提高 physical claim。

Standalone control runner 的全域上限是 10,000 points、5,000,000 total shots、1,000,000
dense result cells 與 1,000,000 photon-histogram cells，並再套用 plugin descriptor limits；
全部在 adapter factory 前驗證。standalone CLI 不提供 service `RunManager` 的 concurrent-run
quota，部署成 multi-user service 時仍必須走 manager/broker capacity admission。

驗證 manifests 只做 data-only parse：

```sh
python - <<'PY'
import json
from pathlib import Path

for path in sorted(Path("examples/backend_manifests").glob("*.json")):
    value = json.loads(path.read_text(encoding="utf-8"))
    assert value["schema"] == "tisl.backend-onboarding-manifest/v1"
    assert value["example_only"] is True
    assert value["result_mapping"]["normalized_stream_schema"] == "tisl.control-event/v1"
    print(path.name, value["backend_family"])
PY
```

成功 parse 只證明 manifest contract 與 fixture safety，不代表 vendor/runtime/hardware 驗證。
