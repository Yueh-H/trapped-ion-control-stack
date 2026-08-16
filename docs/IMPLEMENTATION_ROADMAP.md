# Implementation Roadmap

Current-state roadmap for the clean-room TISL reference platform. This document
tracks only what this repository can reproduce now; private source-system planning
is deliberately excluded from the publishable tree.

Last reconciled: 2026-08-13. Physical bring-up remains a NO-GO; this
reconciliation covers the software pre-hardware boundary only.

## Current baseline

| Area | Current evidence | Status |
|---|---|---|
| Contracts and evidence boundaries | typed claims, required `does_not_prove`, immutable content-addressed hardware safety documents, architecture tests | shipped |
| HTTP/SSE vertical slice | 42 table-driven routes, per-route effect/idempotency/safety/role policy, 1 MiB request bound, lifecycle, stale-event rejection, observability and protected maintenance status | shipped |
| Operational observability | ingress-redacted pure-JSONL access events, unified latency/rate/queue/resource metrics, HTTP/watchdog→Pipeline→Adapter→SQLite→SSE traces, central P0/P1/P2 alerts, bounded histories/queues/run-work/adapter-domain | shipped single-process reference; external collector/SLO routing not bundled |
| PyQt desktop | Parameters, Fullstack, Scan, Automation, AutoCal via API only; Fullstack is the second top-level tab; QTest mouse/keyboard/screenshot E2E; independent Circuit shots; approval-gated physical QASM lanes render status → prepare → exact-plan review → one-time approval → start | shipped optional dependency; screenshot is a deterministic Qt render smoke, not a cross-platform pixel golden; no bundled real adapter and not a safety console |
| Device and sequence registries | strict device DB, allowlisted APIs, schema-driven blocks | shipped, simulated references |
| Compiler and simulation | QASM subset, two modalities, scan axes, ideal state-vector, canonical `software_sim` adapter | shipped, software evidence only |
| Calibration | dependency graph, fit registry, preview, trusted-evidence AutoCal gate | shipped preview; HTTP commit disabled without trusted-real provider |
| Automation | composable profiles, lock/compensation, simulated instruments | shipped reference path |
| Durable control state | one shared SQLite store for control plane/run manager, hard row/event/record admission limits, conservative DB/WAL storage admission estimate, run/event journal, prepared plans, idempotency, latched inhibit, local audit hash chain, read-only verify/capacity status and verified WAL-aware online backup | partial production foundation; deployment filesystem quota/free-space alarm, verified archive/delete, restore, off-host custody and multi-host operation are not bundled |
| Authentication and approval | injected RBAC only for physical-control routes, maintenance status, and conditional physical-run terminate; plan/principal/expiry-bound one-shot approval; numeric-loopback-only server (`127.0.0.0/8`, `::1`) | partial; hostnames including `localhost` rejected, but no global AuthN/AuthZ, TLS, rate limit, credential lifecycle, or durable approval provider |
| Physical hardware | real adapter, vendor transport, RTIO evidence, PMT/camera, independent interlock | **NO-GO — not implemented or onsite-verified** |

The authoritative count is generated from `capabilities.yaml`. A capability is
`shipped` only when its row cites `source_system: tisl`, current repository paths,
and current tests. Source-system provenance remains `planned` until the public
implementation matches the named scope.

## Milestone status

### M1 — Contracts + evidence model: shipped

- `src/tisl/contracts/` defines run, telemetry, device, schedule, circuit,
  calibration, evidence, parameter-workspace, hardware-readiness, and stop-report
  contracts.
- Software adapters cannot raise their evidence ceiling into physical claims.
- Construction and architecture tests reject missing claim boundaries and illegal
  dependency directions.

Current typing gate: mypy strict covers contracts plus the atomic I/O, API schema,
HTTP runtime/bootstrap, control-store facade/helpers, run-admission/execution, remote-bridge,
and GUI API-client boundaries. Remaining work is to expand that gate across the
rest of service orchestration, GUI presentation, and dynamic adapters; runtime
contract validation and tests remain mandatory alongside static typing.

### M2 — Vertical slice (D1 + D2): shipped

- D1 exercises lifecycle, typed LivePoints, stale rejection, termination, and
  evidence assembly.
- D2 proves deterministic software replay and synthetic-source rejection in the
  reference calibration store.
- HTTP/SSE and the PyQt client share the same versioned API contract.
- Run intent, lifecycle/control/point events, and final snapshots can be journaled
  to SQLite when `RunManager` is configured with `SqliteControlStore`. Restart
  recovery marks an active pre-crash run `indeterminate` and never silently
  resumes device I/O. Live `StreamBroker` fanout, subscriber queues, point/replay
  buffers, recent observations and run handles have explicit hard limits, but
  remain process memory and are not replayed after restart; a composition without
  the store remains memory-only. Subscriber overflow produces an explicit `gap`
  event instead of silently pretending the stream is complete.
- Generic recovery refuses valid active physical rows; missing or malformed run
  provenance invalidates the store before recovery. Physical recovery and
  restart-inhibit latching occur only after canonical controller-instance
  ownership has been acquired.
- Unknown and malformed run identities fail before SSE headers with 404/400. A
  recovered run has no live broker view, so its stream returns 409 and clients use
  the durable events endpoint instead.
- Every request receives `X-Request-ID` and `X-Trace-ID`. A submitted run retains
  that trace across its worker thread, Pipeline, Adapter and SQLite writes; a
  later SSE request links a new request span to the same run trace. The bounded
  sanitized snapshot is exposed at `GET /api/v1/observability`.

The store derives its required schema signature from DDL, including constraints,
foreign keys, implicit indexes, and `sqlite_sequence`. It checks every existing
file read-only before any writable open or DDL and never bootstraps or repairs an
existing store. Verification also binds a latched inhibit bidirectionally to
exactly one canonical latch audit entry; malformed storage/JSON, missing/extra
entries, or mismatched payload/identity/timestamps fail closed. Existing-open,
runtime audit verification, offline verify, and backup also share strict checks
for canonical prepared/idempotency/run/event rows, embedded/cross-row hashes,
run provenance/status, event sequence, and completed replay binding.

Online backup includes committed WAL state, reserves a no-replace directory,
uses `O_EXCL` for both artifacts, and publishes exactly `control.sqlite3` then a
strict UTC `manifest.json` last. It fsyncs and fully verifies after publication;
partial/extra artifacts are invalid. The backup is a candidate, never hardware
permission, and there is no HTTP backup, restore, or prune path.

Remaining: deployment-specific retention/archive and candidate-restore drills,
future offline schema migration when a real v2 exists, cross-host coordination,
external audit anchoring/export, and high availability. The parameter-workspace
JSON and SQLite journal are separate stores without a shared transaction.

### M3 — Extensibility + failure lab (D5 + D8): shipped reference scope

Production registry/admission seams and the nine-fault fake-hardware catalog are
tested and packaged as standalone D5 and D8 entry points with machine-readable
JSON evidence. D5 validates declared parameter codes against real callable targets;
D8 proves pipeline propagation and rejection of declared fake-adapter faults.

The 0.3 compatibility line now ships core and both example plugins together, with
`tisl>=0.3,<0.4`, wheel installation, entry-point discovery, and conformance gates.
The build backend is exactly pinned and the publication job byte-compares two independently
built sanitized snapshots, source archives, and three wheels before isolated installation.
Remaining: registry lifecycle/upgrade tooling, external index publication policy,
and health contracts for commissioned real drivers.

### M4 — Traceability + schema impact (D10 + D11): shipped reference scope

Run records, raw point artifacts, hashes, replay, and a ten-link trace report exist.
D10 now consumes the production `records.verify_record` gate for missing links,
artifact tamper, path escape, and expected-source mismatch. D11 uses a
production-owned, callable-bound schema-impact registry so the demo does not
hard-code producers, consumers, or migrations.

The local SQLite journal now provides durable run/control events and a verifiable
append hash chain. This improves crash visibility and tamper detection during
explicit verification, but the chain is unkeyed: a full-database writer can
rewrite and recompute it. It is not independent evidence custody without a keyed
or signature-backed off-host anchor. It also does not make the live broker/SSE
buffer durable or replay a live stream after restart.

Remaining: audit signing/anchoring, external forwarding, deployment-freshness
attestation, artifact signatures, retention/archive and authorized restore operations, and
organization-wide schema registry integration.

### M5 — Domain demos (D3 + D4 + D6): shipped reference scope

The compiler/optimizer/state-vector, AutoCal preview gate, and typed photon/readout
contracts are packaged as three end-to-end demos. D3 is explicitly a bounded
same-engine NativeProgram/PulseSchedule round-trip verifier; both compared paths
start after QASM lowering, so it is not a lowering check or QCEC. D4 uses the real
HTTP boundary and demonstrates that an untrusted request cannot grant writeback
authority. D6 shares reusable computational-basis population/parity analysis with
the PyQt views. The Scan registry also ships a 33-point closed-cycle two-qubit
parity phase profile. Its analyzer is point-aware: it projects typed joint counts
to parity at the pipeline boundary instead of fitting the historical first-qubit
``LivePoint.y`` scalar. The repeated 1-turn endpoint is retained as a closure
check and excluded from least-squares weighting.

Remaining: formal QCEC, physical PMT/camera mapping, readout calibration, noise and
decoherence models, real compiler concurrency campaigns, and any physical fidelity
claim. The fixed 1Q inverse sample and this parity scan are not a randomized
benchmarking campaign; D9 still requires randomized ensembles, depth/trial
aggregation, decay fitting, EPC/EPG and confidence intervals.

### M6 — Evidence gallery + benchmark (D7 + D9): not started

- D7 needs sanitized scope/electrical replay with explicit synthetic provenance.
- D9 needs reproducible benchmark campaigns and confidence intervals.
- `evidence/` currently contains policy only, not a representative gallery.

These are intentionally outside the first release rather than being represented by
placeholder success output.

### M7 — Automation agent (D12): partial foundation only

Composable automation profiles and compensation exist. A persistent background
agent with approval policy, restart recovery, bounded retry, cancellation, and an
audit decision log does not. D12 remains planned.

### Pre-hardware control boundary: shipped software scope; physical NO-GO

- The ordinary `POST /runs` path rejects non-synthetic approval-gated adapters.
- Physical-shaped execution has a separate authenticated `prepare → out-of-band
  approval → start` flow. Start rechecks the readiness identity, acquires a
  per-run single-host lease, consumes a one-shot approval, and requires an
  idempotency key. An exact completed replay returns the original `run_id` even
  after a later inhibit; every new START remains inhibited.
- A new START hashes principal + plan SHA + idempotency key. After pre/post-lease
  admission and approval consumption, `hardware.run.start_authorized` must persist
  before idempotency reservation, run intent, or blocked-worker creation. Audit
  failure leaves no run/idempotency row and calls no `execute`, `safe_state`, or
  `emergency_stop`; earlier readiness/safety-document adapter calls have occurred.
- Prepare persists the exact server-owned limits, calibration, and command-manifest
  documents plus their hashes. Admission/readiness/plan/start bind those documents
  to the device and effective config; client-supplied replacements, persisted
  tampering, or any document change before start are rejected.
- The shared pipeline requires fresh readiness, resource/capability admission,
  bounded execution time, and adapter-reported safe state. Without an independent
  hardware evidence issuer, the resulting claim is capped at `implemented`.
- A persistent software inhibit is attempted before stop dispatch and cannot be
  reset through HTTP. Durable success returns 200; persistence failure returns 503
  while preserving the volatile inhibit, persistence error, and adapter stop
  details. It is explicitly **not** a physical E-stop or safety interlock.
- Authentication, authorization, and the local audit chain cover the physical
  control routes; graceful terminate conditionally requires the same role for a
  physical run. A separate `control_auditor` role can read only the fixed,
  payload-free maintenance status. Other API routes are not globally
  authenticated, the reference server provides no TLS, and the bundled approval
  provider is process-local.
- `make_server` accepts only numeric loopback in `127.0.0.0/8` or `::1` for every
  composition and rejects hostnames including `localhost`. Remote access therefore
  requires a deployment-owned local reverse proxy that terminates TLS/network
  authentication and enforces policy across every route.
- `ApiClient` can carry a bearer token and call hardware status, prepare, start,
  software-inhibit, and durable-event helpers. JSON and SSE share a no-redirect
  opener: every 3xx is an `ApiError`, preventing cross-origin bearer forwarding
  and HTTPS-to-HTTP downgrade. Remote physical-control helpers also refuse plain
  HTTP before network I/O. The GUI exposes physical START only for a catalogued
  approval-gated QASM lane, after healthy status, exact immutable plan review,
  complete SHA confirmation, and an externally issued one-time approval. It is
  not an operator safety console, E-stop, or interlock, and no real adapter ships.
- `HardwareControlPlane` refuses construction unless its `RunManager` shares the
  exact same `SqliteControlStore`, preventing physical plan/audit intent and durable
  run/events from being split across different local stores. The physical manager
  must set `recover_incomplete=False`; the process-lifetime controller lock is
  canonically derived from the resolved store path and acquired before recovery,
  separately from the configurable per-run lease. Changing `lease_path` therefore
  cannot create a second owner. Every per-run lease is tracked; the owner must call
  `close()`, which refuses for an active run or any open/retained lease and keeps
  canonical instance ownership.
- Normal per-run lease release requires a verified atomic terminal record. The
  terminal lifecycle batch, `hardware.run.settled` audit, and terminal snapshot
  commit in one SQLite transaction and are bound by evidence/event digests. A
  failed or unreconciled commit makes the handle error/unsafe, latches inhibit,
  retains the lease, and makes close refuse. A lost commit acknowledgement is
  accepted only after exact read-back reconciliation.
- Hardware status returns a degraded HTTP 200 rather than disappearing when audit
  verification fails: `audit.verified=false`, `audit.valid=false`, `audit_error`,
  and `degraded=true` preserve the uncertainty. After durable-inhibit persistence
  failure it additionally exposes sticky `durable_inhibit_failure=true` and
  `open_run_leases`, keeping status degraded on later reads.
- After canonical controller ownership, audit hash-chain failure latches recovery
  state and blocks recovery plus every new physical PREPARE/START. A completed,
  exactly bound idempotency replay remains readback-only and returns its recorded
  response; it cannot create another run or bypass admission for a new request.
- The local `tisl control-store verify` command never creates, bootstraps, repairs,
  or migrates a missing/invalid store. Runtime/offline/backup verification checks
  canonical application rows, cross-row hashes/provenance, and the fixed-shape
  completed replay binding. Durable snapshots store principal, synthetic identity,
  and effective-config SHA, but these three fields are omitted from the public run
  API; physical control hashes remain public correlation fields. `backup` uses the
  exclusive two-artifact, manifest-last and full-post-publish verification contract
  above. There is no HTTP backup/reset, restore operation, automatic prune, or
  migration path.
- An unsafe retained per-run lease remains locked and prevents close/alternate-path
  ownership until process shutdown and out-of-band recovery. Process-crash lock
  release is not physical safe-state evidence; an independent interlock remains
  mandatory.

The repository's device-free fault campaign covers SQLite-full rollback, lease
`fsync` failure before approval consumption/execute, lease/restart/clock guards,
and WAL verification without source sidecars. It is not an exact-deployment
restore/fault-drill record: TLS/IdP, durable attributable approval, off-host audit
anchoring, real driver/interlock, and onsite evidence remain uncompleted NO-GO
gates.

This boundary has contract/integration tests with an injected physical-shaped fake
adapter that performs no external I/O. The repository still contains no real
hardware adapter. See [`PRE_HARDWARE_READINESS.md`](PRE_HARDWARE_READINESS.md) for
the deployment trust boundary and onsite gates, and
[`PRE_HARDWARE_OPERATIONS.md`](PRE_HARDWARE_OPERATIONS.md) for the exact
device-free operations/recovery acceptance contract.

### Migration compatibility (D13 + D14): shipped

D13 runs the independent ARTIQ-like API-shape lane. D14 demonstrates Raman and
MAGIC-inspired reference compilation. Neither imports ARTIQ/DAX or proves vendor
compiler, binary, gateware, private protocol, RTIO, or physical-ion compatibility.

## Reference-release baseline

The `v0.2.0` checklist below is a historical baseline, not validation of
the current pre-hardware working tree. The current merge candidate must rerun the
full suite, SSOT renderer/check, packaging checks, and independent review before
these newer control-boundary claims are treated as released.

- [x] D3/D4/D5/D6/D8/D10/D11 entry points run from a clean checkout.
- [x] Demo tests assert failure paths, artifact schemas, and non-empty limitations.
- [x] `capabilities.yaml`, generated README, and capability map are synchronized.
- [x] Full tests pass on supported Python versions with no skipped compatibility tests.
- [x] Wheel contains the desktop client and reference data.
- [x] Independent review finds no merge blocker.
- [x] GitHub Actions succeeds on the exact merge candidate.

The private development history is not a publication artifact. CI exports the
allowlisted tree into a deterministic one-root-commit snapshot, strictly scans its
current tree and every history blob, validates claim boundaries, and builds release-
candidate wheels only from that sanitized snapshot. A passing job makes an artifact
eligible for review; it does not itself publish a package or authorize changing the
private repository visibility. See [`PUBLICATION_BOUNDARY.md`](PUBLICATION_BOUNDARY.md).

## Post-release priorities

1. Real device transport/adapter plus independent E-stop, interlock, limits,
   watchdog, readback, and safe-state onsite acceptance.
2. Deployment-grade identity, authorization policy, TLS termination, credential
   rotation/revocation, secrets management, and network segmentation.
3. SQLite retention/archive and candidate-restore acceptance, future offline
   migration when a schema change exists, signed/forwarded audit custody, and
   recovery/fault drills; decide whether single-host storage remains sufficient.
4. Trusted-real AutoCal provider with approval, rollback, and persisted provenance.
5. PMT/camera acquisition and discriminator calibration.
6. D7/D9 evidence gallery and benchmark campaigns.
7. D12 persistent approval-gated automation agent.

## Shared completion rule

A feature is complete only when current code, current tests, a runnable path, and
the evidence boundary agree. A green software test never upgrades a claim into
electrical or physical evidence.
