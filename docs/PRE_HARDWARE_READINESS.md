# Pre-Hardware Readiness

This is the deployment and commissioning boundary for TISL's current
pre-hardware software stack. It is intentionally stricter than "the tests pass."

> **Current decision: PHYSICAL OUTPUT NO-GO.**
>
> The repository has a tested software control boundary, but it ships no real
> non-synthetic adapter, certified interlock, physical E-stop, TLS deployment,
> vendor transport qualification, or onsite electrical/ion evidence.

The software may be used now for deterministic simulation, API/GUI integration,
contract testing, failure injection, operator training, and preparation of an
onsite acceptance plan. It must not be presented as eleQtron-compatible control
software or connected to an output-capable laboratory device until every onsite
gate below has an identified owner and accepted evidence.

## Current software boundary

The implemented boundary separates ordinary software execution from future
physical control:

| Concern | Current mechanism | Current limit |
|---|---|---|
| Simulation | Canonical `SoftwareSimulationAdapter`; legacy `sim` import/registry shim | Host-side synthetic data only |
| Route policy | All 42 routes declare effect, idempotency, safety class, and role policy; request bodies are capped at 1 MiB; the built-in server accepts only numeric loopback in `127.0.0.0/8` or `::1` | Hostnames, including `localhost`, are rejected. Policy metadata, observability and input bounds are not a network security perimeter; remote access requires a deployment-owned proxy |
| Physical admission | Dedicated `prepare` and `start` endpoints; ordinary `POST /runs` rejects physical adapters | Tested with an injected physical-shaped fake; no real adapter ships |
| Readiness | Typed identity/revision/freshness plus exact immutable limits, calibration, and command-manifest documents and hashes bound to device/config/readiness/plan/start | Documents, assertions, and stop reports come from the adapter; they are not independent physical proof |
| Operator authorization | Injected RBAC on physical-control routes, maintenance status, and conditional physical-run terminate; out-of-band plan-bound one-shot approval | There is no global AuthN/AuthZ, TLS, or rate limiting. Default authenticator denies protected control routes; bundled bearer/approval implementations are reference mechanisms |
| Concurrency | Process-lifetime controller-instance `fcntl.flock` canonically derived from the resolved control-store path; every separately configured per-run resource lease is tracked and release requires both a durable safe terminal state and a persisted settled audit | Changing `lease_path` cannot create a second owner. `close()` refuses for active runs or any open/retained lease and keeps canonical ownership. macOS/Linux only; no distributed coordination |
| Deadline | Server-owned execution timeout dispatches software inhibit/stop | Not an independent hardware watchdog |
| Persistence | One exact shared SQLite store and one verifier for runtime admission, offline verification, and WAL-aware backup; it checks exact schema, canonical application rows, cross-row hashes/provenance/replay, inhibit/audit state, and capacity | Existing stores are never bootstrapped or repaired; live broker/SSE buffers remain process memory; no HA, prune, restore, or keyed/off-host audit custody |
| Audit admission | After approval consumption, `hardware.run.start_authorized` must persist before idempotency reservation, run intent, or worker creation; failed shared integrity verification also latches recovery state and blocks recovery plus every new physical PREPARE/START | Pre/post-lease readiness and safety-document adapter calls occur before authorization audit. Completed, exactly bound idempotency replay is readback-only; the local chain is neither signed nor off-host anchored |
| Stop | Persistent software inhibit is latched before adapter stop dispatch | Not a certified physical E-stop or interlock; HTTP cannot clear it |
| Evidence | A hardware-shaped run without an independent evidence issuer is capped at `implemented` | No electrical or physical-ion claim is authorized |

Authoritative implementation references are
`src/tisl/service/hardware.py`, `src/tisl/service/security.py`,
`src/tisl/service/persistence.py`, `src/tisl/service/control_store_ops.py`,
`src/tisl/core/hardware.py`, and `src/tisl/contracts/hardware.py`. Operational
commands and the candidate-only recovery policy are in
[`PRE_HARDWARE_OPERATIONS.md`](PRE_HARDWARE_OPERATIONS.md).

## API flow

The API descriptor at `GET /api/v1` is the route SSOT. A future physical adapter
must use this flow; it must not be submitted through ordinary `POST /api/v1/runs`.

1. **Inspect status.** An authenticated `physical_operator` calls
   `GET /api/v1/hardware/status`; an independently assigned `control_auditor`
   may call `GET /api/v1/maintenance/control-store/status` for a fixed,
   payload-free SQLite/schema/FK/audit/inhibit/run/capacity summary. Authorization
   is checked before database inspection. A missing control plane returns 503;
   the default disabled authenticator and missing/wrong credentials fail closed.
2. **Resolve active inputs.** If the Parameter Workspace is initialized, the
   prepare request includes its exact schema/revision/SHA reference. Managed
   fields must match that active snapshot.
3. **Prepare without output.** Call `POST /api/v1/hardware/runs/prepare` with the
   adapter and run configuration. The server performs capability/resource
   admission, captures fresh readiness and the adapter's exact server-owned
   limits/calibration/command-manifest documents, then persists all documents and
   hashes in a content-addressed plan. Client-supplied safety documents cannot
   replace these values. Preparation does not authorize output.
4. **Review the exact plan.** The operator or approval service reviews the plan
   SHA, adapter/device identity, resource set, effective configuration,
   readiness identity, the complete limits/calibration/command-manifest documents
   and hashes, and execution timeout.
5. **Grant approval out of band.** There is deliberately no HTTP approval-grant
   endpoint. The current provider issues an opaque approval bound to the exact
   plan SHA, principal, expiry, and one use.
6. **Start once.** Call `POST /api/v1/hardware/runs/start` with
   `plan_sha256`, `approval_id`, and a principal-scoped `idempotency_key`. The
   server rehashes the persisted documents, reacquires current adapter documents,
   requires exact equality, rechecks readiness identity and timeout, acquires the
   per-run host lease, repeats admission, consumes approval, and hashes the exact
   principal + plan SHA + idempotency key. It must then persist
   `hardware.run.start_authorized` before reserving idempotency, recording a run
   intent, or creating the blocked worker. If that audit append fails, the
   approval remains consumed, but there is no run/idempotency row and no call to
   `execute`, `safe_state`, or `emergency_stop`; the earlier admission/readiness/
   safety-document adapter calls have already occurred. After submission, a final
   inhibit check still runs before the fixed-shape idempotency response is
   committed and the launch gate opens. A completed retry with the same exact
   principal/key/plan returns the original `run_id` even if a later software
   inhibit is latched; the inhibit still blocks every new START.
7. **Observe durable state.** With `SqliteControlStore` configured, use
   `GET /api/v1/runs/{run_id}` and `GET /api/v1/runs/{run_id}/events` for the
   durable journal. SSE remains a process-memory live convenience view and is not
   replayed after restart. Recovery marks a previously active run indeterminate
   and never resumes it; a composition without the store is memory-only. Unknown
   and malformed run identities fail before SSE headers with 404 and 400;
   recovered-run live streaming fails with 409 and directs the client to the
   durable events endpoint. Durable snapshots store non-empty `principal`, strict
   `synthetic`, and the exact effective-config SHA; physical rows also store the
   control request/plan hashes, while synthetic rows forbid them. The three base
   storage-provenance fields are deliberately omitted from the public run API.
   Completion first stores a non-terminal settlement marker and provisional
   audit. The terminal lifecycle batch, `hardware.run.settled`, and terminal
   snapshot then commit in one SQLite transaction, with digests binding the
   immutable terminal evidence and events. The lease is released only after
   exact verification. A failed or unreconciled commit makes the live handle
   error/unsafe, latches software inhibit, retains the lease, and makes `close()`
   refuse; a lost commit acknowledgement is accepted only after exact read-back
   reconciliation.
8. **Stop safely.** `POST /api/v1/hardware/software-inhibit` first persists a
   latch and then dispatches adapter stop requests. Durable success returns 200;
   persistence failure still installs a process-local volatile inhibit and
   dispatches stop, but returns 503 with the volatile state, persistence error,
   and adapter reports. The ordinary
   `/runs/{run_id}/terminate` endpoint conditionally requires a
   `physical_operator` when its target is a physical run, but it remains only a
   graceful point-boundary cancel and is not a physical stop mechanism.
9. **Recover out of band.** There is no HTTP inhibit-reset endpoint. An operator
   must independently verify physical safe state and follow a controlled
   recovery procedure before any reset is introduced or performed.

## Deployment trust boundary

The bundled server is a standard-library reference server, not an internet or
plant-network control appliance.

- `make_server` accepts only numeric loopback in `127.0.0.0/8` or `::1` for every
  composition, including those using `DisabledAuthenticator`; it rejects
  hostnames including `localhost` and rechecks the bound socket. The stdlib
  server is never the network security perimeter.
- The server does not terminate TLS. A directly presented bearer credential would
  not be protected on an untrusted network.
- RBAC is currently attached to physical-control routes and conditionally to
  graceful terminate when the target is a physical run, not the complete API.
  Physical run result/event reads remain public at the reference-server layer.
  Run/configuration/readback endpoints therefore belong inside the same trusted
  deployment boundary. A reverse proxy alone is insufficient unless its policy
  covers every route, method, identity, body limit, timeout, and audit requirement.
- JSON request bodies are limited to 1 MiB and transfer-encoded bodies are refused.
  These fail-closed parser bounds do not provide rate limiting, TLS, identity, or
  data-confidentiality policy.
- `StaticBearerAuthenticator` is suitable for tests/reference composition, not a
  production credential lifecycle. There is no external IdP, rotation,
  revocation, session policy, or secrets-manager integration.
- The bundled approval provider is process-local memory. Its grant API is Python
  only; restart loses outstanding approvals.
- SQLite and the lease coordinate processes on one controller host. A newly
  created store directory/database uses mode `0700`/`0600`; existing modes are
  not silently changed. The required schema signature is derived from the DDL and
  includes table definitions (constraints and foreign keys), implicit indexes,
  and `sqlite_sequence`. An existing file is checked through a read-only
  connection before any writable open or DDL; it is never bootstrapped or
  repaired in place. The same application-row verifier runs during existing-store
  open, runtime `verify_audit()`, offline verify, and backup. It rejects invalid
  storage types, non-canonical JSON, prepared-plan/embedded-document hash drift,
  run/config/status or event-sequence mismatch, missing lane provenance, and a
  completed replay not exactly bound across principal, plan, idempotency key,
  response, and run.
- Audit verification requires the inhibit row and exactly one canonical
  `hardware.software_inhibit.latched` audit entry to imply each other and match
  payload, principal, target, and timestamps. Missing, extra, or mismatched state
  is invalid rather than interpreted as cleared.
- `tisl control-store verify` is read-only and reports schema, SQLite/FK/audit,
  inhibit, run/row-count, and DB/WAL/SHM capacity state. Online backup reserves a
  new `0700` directory without replacement, creates each `0600` artifact with
  `O_EXCL`, and publishes exactly `control.sqlite3` then UTC `manifest.json`
  (manifest last). It fsyncs and performs full verification after publication;
  partial, missing, or extra artifacts are invalid. There is no restore or prune
  operation. Deployment ownership, mount durability, alert thresholds,
  retention/archive policy, restore authorization, and clock discipline remain
  deployment responsibilities.
- The process-lifetime controller-instance lock is canonicalized from the resolved
  control-store path. The per-run resource lease is a separate configured file;
  changing `lease_path` cannot create a second controller owner for the same
  store. The physical `RunManager` must use `recover_incomplete=False`; generic
  recovery refuses valid active physical rows, while missing or malformed
  provenance invalidates the store before recovery. Only the process that
  acquires canonical controller ownership may recover valid physical rows, mark
  them indeterminate, and latch the restart inhibit. This prevents a losing
  process from mutating the live owner's journal.
- Every acquired per-run lease is registered with the owning control plane. The
  caller must invoke `HardwareControlPlane.close()`; close rejects active runs and
  any open or retained per-run lease, retaining the canonical instance lock. An
  alternate `lease_path` therefore cannot bypass ownership after an unsafe
  durable-inhibit or atomic-finalization failure. A normal release requires the
  verified atomic terminal record to be safe.
- A retained unsafe lease remains intentionally locked until process shutdown and
  controlled out-of-band recovery. A process crash releases OS locks but does not
  establish physical safe state, clear durable uncertainty, or replace an
  independently engineered interlock.
- These locks use POSIX `fcntl.flock` and support macOS/Linux only. Windows
  physical control is unsupported.
- `HardwareControlPlane` and `RunManager` must share the exact same SQLite store;
  construction fails otherwise. This prevents plan/audit and run/event durability
  from silently diverging and permits local atomic terminal finalization. It does
  not create a distributed transaction or HA, and cleanup enrichment after OS
  lease close remains a separately verified warning-only update.
- The local audit hash chain detects modification when explicitly verified by
  hardware or maintenance status and by the CLI. After canonical controller
  ownership, a failed verification latches recovery state and fails closed
  before recovery or every new physical PREPARE/START; it does not block an
  already completed, exactly bound idempotency replay, which is readback only.
  The chain is unkeyed: a writer able to rewrite the complete database can
  recompute it. It has no independent signature, external timestamp, periodic
  enforcement, or off-host custody, so keyed/signature-backed off-host anchoring
  remains required.
- Hardware status remains available with HTTP 200 if audit verification itself
  fails. It reports `audit.verified=false`, `audit.valid=false`, `audit_error`, and
  `degraded=true`; this is an honest degraded observation, not a healthy verdict.
- After any durable-inhibit persistence failure, status also keeps the sticky
  `durable_inhibit_failure=true`, reports `open_run_leases`, and remains
  `degraded=true` even when a later status read can reach SQLite.
- `ApiClient` can attach a bearer token and provides hardware status, prepare,
  start, software-inhibit, and durable-event helpers. Its JSON and SSE transports
  share a no-redirect opener: every 3xx is an `ApiError`, preventing cross-origin
  credential forwarding and HTTPS-to-HTTP downgrade. Remote physical-control
  helpers refuse plain HTTP before network I/O; use deployment-owned HTTPS or a
  loopback tunnel.
- The PyQt GUI lists a physical Circuit backend only when the server catalog says
  it accepts QASM through `/hardware/runs/prepare`. It then requires healthy,
  uninhibited, audit-verified, idle status before PREPARE; displays the complete
  server-owned plan and safety documents; recomputes its SHA-256; and keeps START
  disabled until the operator reviews the plan, types the complete matching hash,
  and supplies an externally issued, plan-bound one-time approval. Changing the
  QASM, profile, backend, Circuit shots, or workspace invalidates the plan.
- The GUI does not grant approvals and ships no real physical adapter. Its STOP
  control is still graceful cancellation, not an E-stop or interlock. Therefore
  the presence of the workflow does not change the physical-output NO-GO decision.
- The PyQt `STOP RUN` control requests graceful cancellation. It is not the
  authenticated software-inhibit endpoint and must never be labeled or wired as
  an E-stop.

Any remote access must use a deployment-owned local reverse proxy: the proxy
terminates TLS/network authentication and forwards to the numeric-loopback
server. Its policy must cover the
whole route surface, including public-by-default reads and synthetic/configuration
routes. Until that deployment and route review exist, physical access stays local
and NO-GO.

Repository contract and fault tests establish only the device-free software
behavior above. They do not satisfy the exact deployment's restore/fault drills,
identity/proxy controls, off-host audit anchoring, or onsite acceptance record.

## Operator approval contract

Approval is authorization for one exact software plan; it is not evidence that
the laboratory is safe.

The approver must see, at minimum:

- principal and role;
- plan/configuration SHA and active Parameter Workspace identity;
- adapter, device id/serial, firmware, resources, and command-manifest hash;
- capability plus the complete server-owned limits, calibration, and command
  manifest documents and their hashes;
- readiness revision, timestamp/freshness window, and readback/interlock flags;
- declared execution timeout and expected safe-state behavior;
- claim ceiling and the statement that physical evidence is not yet established.

Approval must be short-lived, plan-bound, principal-bound, single-use, and
recorded. A changed revision, calibration, limit, command manifest, timeout, or
configuration requires a new prepare/review/approval cycle. Retrying a lost HTTP
response uses the same idempotency key; a completed exact replay returns the
original `run_id` without a second approval or run, even if inhibit was latched
later. That replay is readback of a committed response, not a new START; inhibit
continues to block every new key/request.

For onsite use, replace the process-local provider with a durable approval system
that records approver identity, reason, scope, expiry, separation-of-duty policy,
revocation, and audit export. This repository does not provide that system.

## Software inhibit is not a physical E-stop

The software inhibit is useful because it is persistent, latched before stop
dispatch, idempotent, restart-visible, and blocks later prepare/start requests.
Those properties do not turn it into a safety-rated function.

It can fail because the process, operating system, network, driver, controller,
power rail, or device may already be unhealthy. Adapter reports such as
`inhibited=true` and `safe_state_confirmed=true` are self-reports, not an
independent measurement.

Every hardware deployment therefore requires an independently engineered and
validated physical E-stop/interlock path that removes or prevents hazardous
output without depending on TISL, Python, HTTP, SQLite, the host OS, or the same
device communication channel. Its state must be observable to the operator and,
where appropriate, read back independently by the control system.

## Onsite gates

All gates are blocking. `GO` requires recorded evidence and named sign-off; an
unchecked box means physical output remains disabled.

### G1 — Real adapter and vendor boundary

- [ ] A non-synthetic `HardwareExecutionAdapter` exists outside the reference
  fakes and implements capability, resource, readiness, deadline, execute,
  safe-state, and emergency-stop contracts.
- [ ] Vendor/public protocol, command semantics, units, bounds, acknowledgements,
  error codes, reconnect behavior, and firmware compatibility are qualified.
- [ ] No claim of ARTIQ, DAX, eleQtron, or vendor-private compatibility is made
  without a separately approved compatibility test plan and artifacts.
- [ ] Device/channel/resource mapping is reviewed against as-built wiring.

### G2 — Independent safety path

- [ ] A physical E-stop and interlock operate without this software stack.
- [ ] Loss of host, network, process, clock, storage, controller link, or power
  converges to an accepted physical safe state.
- [ ] Hardware watchdog and output-enable behavior are measured, including stuck
  commands and unresponsive-controller cases.
- [ ] Safe-state and emergency-stop latency are measured at the physical output,
  not inferred from an adapter return value.

### G3 — Limits, calibration, and readback

- [ ] Device identity, firmware, command manifest, calibrated limits, and
  calibration hashes come from controlled records.
- [ ] The server-owned safety documents returned by the real adapter are compared
  with the controlled records; their content and hashes are included in the
  approved plan and independently archived.
- [ ] Range, slew, duty-cycle, energy, frequency, amplitude, timing, and resource
  exclusions are enforced both in software and by an independent hardware layer
  where safety requires it.
- [ ] Readback freshness, units, channel identity, disagreement handling, and
  fail-safe values are verified with fault injection.
- [ ] PMT/camera acquisition and discriminator calibration are implemented before
  any photon or ion-state claim.

### G4 — Secure deployment

- [ ] TLS or mTLS terminates at an approved boundary; plaintext bearer traffic is
  impossible on untrusted links, and the proxy-to-TISL hop stays loopback-local.
- [ ] Every API route has an explicit authorization and data-exposure decision,
  including runs, events, SSE, parameters, graceful terminate, and hardware
  status/control.
- [ ] Production identity, credential issuance/rotation/revocation, secrets
  storage, rate/body limits, network segmentation, and time synchronization are
  documented and tested.
- [ ] Approval is durable, attributable, reviewable, and separated from the
  requester where policy requires it.

### G5 — Durable operations and recovery

- [ ] SQLite filesystem ownership, permissions, capacity, corruption response,
  retention, migration, backup, restore, and off-host audit export are accepted.
- [ ] Audit integrity is checked automatically and anchored or signed outside the
  controller host.
- [ ] Crash/restart, incomplete idempotency reservation, lease contention,
  storage-full, fsync failure, and clock-error drills produce an operator-visible
  fail-closed outcome.
- [ ] Runbooks define inhibit recovery, safe-state verification, incident
  escalation, maintenance mode, and return-to-service approval.

### G6 — Staged commissioning evidence

- [ ] Contract tests and failure lab pass on the exact deployment candidate.
- [ ] No-output and dummy-load runs verify command ordering and recovery.
- [ ] Electrical commissioning uses bounded envelopes and independently captured
  artifacts before ion operation.
- [ ] Evidence records bind source commit, configuration, calibration, device
  identity, operator/approver, raw artifacts, timestamps, and acceptance result.
- [ ] A separate review authorizes each increase in evidence/energy scope; software
  test success alone never upgrades the claim level.

## GO/NO-GO record

The commissioning owner should copy this table into the controlled deployment
record and link immutable evidence rather than editing this repository as a live
permit system.

| Gate | Owner | Evidence location | Reviewer | Decision/date |
|---|---|---|---|---|
| G1 real adapter/vendor | unassigned | none | unassigned | NO-GO |
| G2 independent safety | unassigned | none | unassigned | NO-GO |
| G3 limits/readback | unassigned | none | unassigned | NO-GO |
| G4 secure deployment | unassigned | none | unassigned | NO-GO |
| G5 operations/recovery | unassigned | none | unassigned | NO-GO |
| G6 staged commissioning | unassigned | none | unassigned | NO-GO |

No row may become `GO` from a software simulation, injected fake adapter, unit
test, GUI screenshot, or adapter self-report alone.
