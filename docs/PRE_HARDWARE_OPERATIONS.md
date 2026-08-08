# Pre-Hardware Operations

This is the authoritative operations runbook for the deployment and recovery
evidence that must exist before TISL is connected to an output-capable adapter.
It covers software and host operations only. It does not replace the real-driver,
independent-interlock, electrical, or onsite acceptance gates.

> **Current decision: NO-GO for physical output.**
>
> The controls below are an acceptance contract, not evidence that they have
> already been deployed. No step in this runbook authorizes physical output or
> clears an inhibit. Return to service requires separately accepted onsite
> safe-state evidence.

## 1. Fixed deployment boundary

The TISL process is strictly local:

- Bind an authorization-enabled TISL server only to a numeric address in
  `127.0.0.0/8` or to `::1`. Hostnames, including `localhost`, are rejected.
- Never expose the stdlib HTTP server directly on a laboratory, plant, VPN, or
  public interface.
- The built-in loopback server is defense-in-depth bounded to 64 accepted
  workers and a 10-second accepted-socket read timeout. Excess connections are
  closed before a worker starts; these local bounds do not replace the proxy's
  rate limits, TLS, identity policy, or network-level connection controls.
- A deployment-owned reverse proxy is the only network-facing process. It owns
  TLS or mTLS termination, global authentication and authorization, request-rate
  limits, connection/body/time limits, access logging, and network segmentation.
- The proxy-to-TISL hop stays on loopback. Plaintext bearer credentials must
  never cross an untrusted link.
- The proxy policy is deny-by-default and accounts for every method/path in
  `GET /api/v1`, including runs, events, SSE, parameters, graceful terminate,
  synthetic/configuration routes, and hardware status/control. A newly added or
  unclassified route is a deployment failure, not an implicitly public route.

Before deployment, retain these artifacts together:

1. exact source commit and package/wheel digest;
2. TISL bind address and port;
3. reverse-proxy configuration digest;
4. the complete route authorization/data-exposure matrix;
5. certificate/identity issuer and trust roots;
6. body, rate, connection, and timeout limits;
7. network/firewall policy and time-synchronization source.

## 2. Credential rotation and revocation

The bundled static bearer authenticator is a reference mechanism, not a
production credential lifecycle. Before any physical deployment, complete and
record this checklist:

- [ ] Each operator and service has a distinct attributable identity.
- [ ] Secrets and private keys are supplied by an approved OS or secrets store;
      they are absent from the repository, command-line arguments, logs, crash
      reports, and evidence bundles.
- [ ] Credential issuance records owner, role, scope, issuer, issue time, and
      expiry.
- [ ] Rotation has been exercised without opening an anonymous or dual-validity
      gap beyond the approved overlap window.
- [ ] Revocation has been exercised and takes effect at the proxy and approval
      boundary within the accepted interval.
- [ ] Lost/compromised credential response names the revoker, escalation contact,
      evidence to preserve, and condition that latches maintenance mode.
- [ ] Stale credentials, wrong roles, expired credentials, and revoked
      credentials fail closed in automated tests.

Approval remains a separate decision. It must be attributable, plan-bound,
principal-bound, short-lived, single-use, reviewable, and durable across process
restart. Where policy requires separation of duty, requester and approver must
be distinct identities. There is deliberately no HTTP approval-grant endpoint.

## 3. Control-store verification

Set the deployment-specific path explicitly; do not rely on a developer home
directory. The containing directory and database are owned by the controller
service account and are not group/world writable. Record filesystem, free-space,
mount, durability, and time-source checks before each drill.

The following read-back is strictly read-only: it refuses a missing path, does
not create or migrate a database, and returns exit `0` only for a valid store
(`1` means verification completed but failed; `2` means unreadable/unsafe use).
Run it during a declared maintenance window before starting a new physical run:

```bash
export TISL_OPS_STORE_PATH=/var/lib/tisl/control.sqlite3
tisl control-store verify --store "$TISL_OPS_STORE_PATH" --full
```

Acceptance requires a valid audit chain, an understood inhibit state, sufficient
capacity, the expected schema, and no unexplained active/indeterminate run. The
report includes fixed schema/SQLite/FK/audit/inhibit/run/row-count and
DB/WAL/SHM/free-space fields without audit payloads or absolute paths. A
verification error is a NO-GO and must not be repaired by direct SQL editing.
An authenticated `control_auditor` can read the same sanitized status at
`GET /api/v1/maintenance/control-store/status`; authorization occurs before the
store is opened.

The reference capacity contract admits at most 100,000 durable run rows,
100,000 events per run, 100,000 prepared plans, 100,000 idempotency rows,
1,000,000 audit rows, 1 MiB per event, and 16 MiB per snapshot. The 8 GiB
DB+WAL setting is a conservative write-admission estimate, not a filesystem
hard quota; deployment must add a real quota and free-space alarm. A run whose declared point
count cannot fit its per-run journal is rejected before execution. Reaching a
logical limit is fail-closed; the service never silently deletes evidence or audit rows.
Archive/export-and-delete remains a separately reviewed deployment procedure.

### 3.1 Operational observability check

Before a device-free or onsite drill, capture `GET /api/v1/observability` through
the deployment-owned authenticated loopback proxy. Verify:

- no active P0/P1 alert is unexplained;
- active/retained runs, admitted adapter ids, run/in-flight points/shots/dense
  cells/photon-histogram cells, per-qubit histogram-bin cap, subscriber queue
  depth, DB/WAL bytes and thread/RSS trends are below their declared limits;
- a canary synthetic run has one trace spanning HTTP, Pipeline, Adapter, SQLite,
  run settlement and SSE;
- structured access output contains fixed route ids and correlation ids, but no
  bearer, raw query, request payload, calibration value or database path;
- exporter/collector failure is visible as dropped operational observations and
  does not alter audit, evidence, safe-state or inhibit behavior.

The bundled in-process alert records are not a paging service. Production alert
routing, acknowledgement, time-series retention and multi-host trace propagation
must be accepted separately. See `docs/OBSERVABILITY_AND_CAPACITY.md`.

The exact required schema signature is derived from the current DDL and includes
table definitions (therefore constraints and foreign keys), implicit indexes,
and `sqlite_sequence`. Every existing store is checked through a read-only
connection before any writable open or DDL; existing files are never bootstrapped
or repaired. A latched inhibit row and exactly one canonical
`hardware.software_inhibit.latched` audit entry must imply each other and match
payload, principal, target, and timestamps. Missing/extra/mismatched state and
malformed audit/inhibit storage or JSON fail closed.

Existing-store open, runtime `verify_audit()`, this offline command, and backup
use the same application-row verifier. It rejects invalid SQLite storage types,
non-canonical JSON, prepared-plan or embedded-document hash drift, run/config/
status identity mismatch, invalid event sequence/ownership, missing lane
provenance, and a completed START replay not exactly bound across principal,
plan, idempotency key, fixed response, and durable run. Each durable run snapshot
stores a non-empty principal, strict synthetic identity, and exact effective
configuration hash; physical rows additionally require both control hashes and
synthetic rows forbid them. Those three base provenance fields are storage-only
and are not exposed by the public run API.

After canonical controller ownership, audit hash-chain verification is an
admission gate: failure latches recovery state and blocks recovery plus every
new physical PREPARE/START. An already completed request with the same exact
principal/key/plan may only replay its stored response; that readback is not a
new START and must not be used to bypass the gate.

For a new START, pre- and post-lease admission/readiness/safety-document adapter
calls occur before authorization audit. After approval is consumed, the service
hashes the exact principal + plan SHA + idempotency key and must persist
`hardware.run.start_authorized` before it reserves idempotency, records a run
intent, or creates the blocked worker. Failure of this audit append leaves the
approval consumed but creates no run/idempotency row and calls neither
`execute`, `safe_state`, nor `emergency_stop`. It is not evidence that no earlier
admission adapter method ran.

At completion, the service first writes a storage-only settlement marker while
the run remains active; that marker contains no public terminal result. It then
appends the provisional `hardware.run.settlement_staged` audit. Once policy has
chosen the final safe/unsafe outcome, the terminal lifecycle batch,
`hardware.run.settled` audit, and terminal snapshot are committed in one SQLite
transaction. The settled audit binds immutable terminal evidence and the exact
lifecycle batch by SHA-256. Durable verification cross-checks the row, audit,
event count, revisions, and both digests. After that boundary only
`settlement_warning` events may be appended.

If the atomic finalization cannot be confirmed, the live handle becomes
error/unsafe, software inhibit is latched, and the per-run lease is retained. An
ambiguous commit acknowledgement is accepted only when read-back proves the
exact expected terminal evidence and event digests; otherwise it follows the
same fail-closed path. If durable inhibit also fails, the volatile inhibit and
retained process-held lease remain authoritative. The lease is released only
after the atomic terminal record is verified.

Sticky durable-inhibit failure is sampled before the settled audit payload is
built. If already present, the audit, run snapshot, durable lifecycle, and live
SSE all carry the same failed/unsafe decision and the lease stays held. A later
concurrent inhibit is a separate operation; its process-local latch cannot be
bypassed because controller close refuses whenever durable inhibit persistence
has failed. The run remains controller-active until settlement metadata and
terminal fan-out finish, even if its per-run descriptor has already closed.

After those durable gates pass, descriptor ownership is transferred to the OS
`close()` operation. A close error is ambiguous and must not be retried because
the descriptor number may already have been reused. It is reported as
`cleanup_warning`, sticky hardware status `lease_release_degraded=true`, and a
P2 operational alert; it does not retroactively rewrite the already safe,
durable terminal result. If the kernel retained the descriptor, its `flock`
continues rejecting a contender; if it released the descriptor, a subsequent
owner can enter only after the previous durable terminal lifecycle. This rule
does not turn either outcome into evidence of physical safe state.

The process-lifetime controller lock follows the same no-retry rule. Before its
descriptor is passed to OS close, the old `HardwareControlPlane` is permanently
marked closed. Thus an ambiguous close can reduce availability but cannot leave
the old plane callable while another process acquires canonical ownership. The
caller receives a sanitized error and observability raises a P1 controller-close
degradation; recovery means constructing a new process/control plane, not
retrying the old descriptor.

Both lease primitives serialize the fd ownership exchange with an object-local
lock and perform the one OS close attempt after the exchange. Concurrent callers
therefore cannot close a descriptor number that has already been reused.

Passing verification proves that every finalized physical row is bound to one
matching settled audit and its terminal lifecycle batch. This remains
storage-integrity evidence only: it does not establish physical safe state,
release a retained lease, clear an inhibit, or independently turn the NO-GO
decision into GO.

## 4. Consistent backup

Do not copy the live database, `-wal`, and `-shm` files independently. Quiesce
new START/PREPARE requests and use the local CLI's SQLite online-backup path.
It first verifies the source, then writes a temporary candidate and verifies
schema/integrity/FK/audit/inhibit plus
canonical prepared/idempotency/run/event rows and their cross-row bindings, and
fsyncs it. Publication exclusively reserves a new `0700` directory without
replacement, creates both `0600` artifacts with `O_EXCL`, and copies exactly
`control.sqlite3` followed by `manifest.json`; the manifest is deliberately last.
The destination and its parent policy are explicit and the destination must not
already exist. Full verification is repeated after publication. Any partial,
missing, or extra artifact set is invalid, not a completed backup.

```bash
export TISL_OPS_STORE_PATH=/var/lib/tisl/control.sqlite3
export TISL_OPS_BACKUP_DIR=/srv/tisl-backups/control-20260808T120000Z
tisl control-store backup \
  --store "$TISL_OPS_STORE_PATH" \
  --output "$TISL_OPS_BACKUP_DIR"
tisl control-store verify --store "$TISL_OPS_BACKUP_DIR" --full
```

The exact-field manifest records a UTC creation timestamp, database SHA-256,
size, schema version, audit head, inhibit state, and the explicit facts
`volatile_state_included=false` and
`backup_is_not_hardware_permission=true`. Record it with the source commit,
configuration digest, operator and storage destination. A backup is not accepted
until its offline restore drill passes. There is deliberately no HTTP backup
route, restore command, or prune operation. Hard capacity stops admission; it is
not an authorization to delete or rotate verified history automatically.

## 5. Offline restore drill — candidate only

Restore never means replacing the live control store. The drill creates a new
candidate path on an isolated host or temporary directory with no device access.

1. Verify the backup digest against the recorded manifest.
2. Copy it through SQLite's backup API to a new, non-existing candidate path.
3. Run `tisl control-store verify --store CANDIDATE --full`.
4. Open the candidate with the exact deployment package and read back schema,
   inhibit state, prepared plans/idempotency metadata, run snapshots/events, and
   `verify_audit()`.
5. Compare row counts, audit entry count/head, inhibit record, and selected run
   hashes against the backup manifest.
6. Start only a device-free verification process. It must not resolve a real
   adapter, bind a network-facing socket, or modify the live store.
7. Preserve the transcript and destroy or archive the candidate under the
   deployment retention policy.

The drill must never rename, copy, or mount the candidate over the live path.
Live replacement requires a separately reviewed maintenance procedure and, for
return to service, accepted onsite safe-state evidence.

## 6. Unknown schema and rollback

An unknown schema version must stop startup. Do not edit `metadata`, downgrade
rows, or run an in-place migration.

1. Keep the live store untouched and preserve its digest plus filesystem metadata.
2. Record the binary/source version that rejected it and the observed schema.
3. In an isolated candidate, select the previously approved package that supports
   that schema, or run a reviewed forward migration on a copy.
4. Repeat integrity, audit, inhibit, idempotency, run/event, and restore checks.
5. Treat rollback as a candidate exercise until change review approves a live
   maintenance action. A successful candidate rollback does not clear NO-GO.

## 7. Required device-free fault drills

Run every drill with a fake/non-I/O adapter and a disposable control store. Each
case must show an operator-visible terminal or indeterminate state, no silent
resume, and denial of new physical START until the recovery decision is recorded.

| Drill | Injection | Required evidence |
|---|---|---|
| Storage full | Exhaust or quota-limit the disposable store filesystem before intent, event, final snapshot, and inhibit writes | HTTP/API error, sticky degraded/inhibit state where possible, no unreported success, retained ownership/lease when uncertainty exists |
| `fsync`/durability failure | Fault-inject lease/store synchronization or I/O completion | No launch after pre-output failure; post-output uncertainty is visible and blocks return to service |
| SQLite corruption | Corrupt/truncate a candidate copy, never the live store | Initialization, read-back, audit, or status fails closed; corruption is not auto-repaired |
| START authorization audit failure | Fail only the `hardware.run.start_authorized` append after approval consumption | No run/idempotency row or worker; no `execute`/`safe_state`/`emergency_stop`; approval is consumed, the per-run lease is released, and lifetime ownership/inhibit remains fail-closed. Earlier admission adapter calls are expected |
| Atomic settlement failure | Fail `finalize_hardware_run` before commit, then inject an ambiguous commit acknowledgement after a real commit | Before-commit failure leaves no terminal claim and produces live error/unsafe, inhibit, retained lease, and refused close. Lost acknowledgement succeeds only after exact read-back reconciliation; a mismatch follows the fail-closed path |
| Unconfirmed safe state | Return a matching `HardwareStopReport` with `safe_state_confirmed=false` (and separately wrong identity / not inhibited) | Failed terminal with `unsafe=true`, durable inhibit, `hardware_cleanup_complete=false`, retained per-run lease, raw peer rejected, and controller close refused |
| Safe-state journal failure | Return a confirmed report, then fail only the durable `hardware_safe_state` run-event write | Sanitized failed/unsafe terminal, durable inhibit, no false safe-state journal record, retained per-run lease, raw peer rejected, and controller close refused |
| Durable inhibit write failure | Fail `latch_inhibit` while idle and while stopping an active run | Sticky process-local degraded state; idle close/reopen is refused; active run audit/snapshot/durable lifecycle/live SSE agree on failed/unsafe; per-run and controller-instance ownership remain held |
| Settlement metadata delay | Block the post-release snapshot enrichment after terminal lifecycle is durable | Run remains not-done and controller-active; lifetime close and a second controller are rejected until metadata and terminal fan-out complete |
| Ambiguous lease close | Let the real close release `flock`, then inject a userspace `OSError` before callback return and reuse the descriptor number | Previous run remains completed/not unsafe; durable snapshot has `cleanup_warning`; status is degraded; P2 alert is present; no close retry; a peer can enter only because durable terminal state already exists |
| Application-row/replay tamper | Mutate each JSON/storage/cross-row binding on a disposable candidate | Runtime verify, offline verify, and backup all reject it; completed replay returns no forged or cross-bound response and starts no adapter |
| Clock jump | Move the injected clock forward past readiness/approval expiry and backward before acquisition time | Stale, expired, future-dated, or untrusted time is rejected; no approval window is extended silently |
| Crash/restart | Terminate at each durable transition around intent, idempotency, launch, staged settlement, atomic finalization, cleanup enrichment, and inhibit | No hardware I/O resumes. Pre-finalization active physical rows become indeterminate and receive a failed supersession lifecycle under canonical ownership. Post-finalization rows keep their terminal claim, but missing cleanup enrichment adds a durable warning and latches restart-recovery. Both paths block new physical work; missing/malformed provenance invalidates the store before recovery |
| Lease contention | Compete from threads and a second process, including an alternate lease path | Exactly one canonical owner; close refuses active/open/retained leases |

Save the exact fault point, expected invariant, observed status/events/database
rows, process exit, and acceptance decision. A mocked exception alone is not
sufficient evidence for filesystem capacity, corruption, or clock-discipline
acceptance.

Repository coverage is narrower than deployment acceptance: the current
device-free campaign tests SQLite-full rollback, lease `fsync` failure before
approval consumption or execute, START/atomic-settlement persistence failure,
ambiguous commit reconciliation, pre/post-finalization restart recovery,
canonical application-row and completed-replay tamper, lease/restart/clock guards,
and WAL verification without creating source sidecars. The exact deployment must
still record its own restore drill and each fault drill under its filesystem,
clock, proxy, identity, and operator controls; none is presently accepted.

## 8. Reserved idempotency escalation

A reservation without a committed response is indeterminate. Operators must not
retry with a new idempotency key merely to bypass the conflict.

The request digest binds exactly the principal identity, plan SHA, and
idempotency key. A stored completed response has exactly `run_id`, `plan_sha256`,
`idempotent_replay=false`, and `execution_timeout_s`; replay synthesizes the same
shape with `idempotent_replay=true`. Verification binds that response to the
prepared plan and the unique durable run snapshot's principal and control
request/plan hashes. Missing, extra, malformed, non-canonical, forged, or
cross-bound data is corruption, not a replay.

1. Enter maintenance mode and block new PREPARE/START requests at the proxy.
2. Preserve the store, audit head, server logs, exact principal + plan SHA +
   idempotency-key request digest, run rows, and durable events.
3. Determine whether a run intent exists and whether restart recovery latched an
   inhibit. Do not infer physical outcome from the absence of an HTTP response.
4. Escalate to the commissioning owner. Reuse, replacement, or retirement of the
   key requires a recorded recovery decision.
5. Keep the system NO-GO until the normal return-to-service conditions are met.

Never delete or rewrite an idempotency row with direct SQL.

## 9. Inhibit and return to service

- Software inhibit is not a physical E-stop.
- No HTTP or CLI route may reset, clear, acknowledge away, or override an inhibit.
- Backup, restore, process restart, successful health/status response, adapter
  self-report, and valid local audit chain do not clear an inhibit.
- Direct database edits are prohibited.
- Recovery tooling may inspect and assemble evidence, but it must not clear the
  latch automatically.
- Return to service requires an identified commissioning owner, incident/recovery
  record, independently accepted onsite safe-state evidence, audit verification,
  credential/policy verification, control-store verification, and explicit
  approval under the controlled maintenance procedure.

Until those conditions exist, the decision remains **NO-GO**.

## 10. Off-host audit-head anchoring contract

The local hash chain is unkeyed, so a writer able to rewrite the complete
database can recompute it; it is not independent custody. A deployment must export each
accepted audit head to an append-only, access-controlled system outside the
controller host. Each anchor record contains at least:

- schema id and deployment/controller identity;
- source commit, package digest, and effective deployment-config digest;
- control-store schema version;
- audit entry count and lowercase SHA-256 head;
- observation time from the approved time source;
- triggering event (`startup`, `prepare`, `start`, `settled`, `inhibit`,
  `recovery`, or periodic checkpoint);
- exporter identity and signature or equivalent authenticated write receipt;
- remote object/sequence id and acknowledgement time.

The exporter must not send credentials, plan bodies, calibration documents, or
personal data unless the approved audit policy explicitly requires them. The
remote system must reject head regression, conflicting records for one sequence,
invalid signatures, and unapproved deployment identities. Loss of export,
signature verification failure, head mismatch, or remote rollback is degraded
NO-GO and blocks new physical START under the deployment policy.

Acceptance evidence is a device-free drill that anchors a known head, reads it
back independently, detects local tampering and remote regression, and records
the resulting inhibit/maintenance decision.

## 11. Pre-connection acceptance record

The commissioning owner records one decision for each row. Empty evidence means
NO-GO.

| Area | Evidence | Owner/reviewer | Decision/date |
|---|---|---|---|
| Loopback + proxy TLS/global policy/rate limits | none | unassigned | NO-GO |
| Credential rotation/revocation/secrets | none | unassigned | NO-GO |
| Durable attributable approval | none | unassigned | NO-GO |
| Store permissions/capacity/verify/backup/restore/schema | none | unassigned | NO-GO |
| Storage/fsync/corruption/clock/idempotency drills | none | unassigned | NO-GO |
| Recovery and return-to-service runbook drill | none | unassigned | NO-GO |
| Off-host audit anchoring/read-back | none | unassigned | NO-GO |

This table cannot be upgraded by unit tests alone. It requires the named,
deployment-specific artifacts and independent review described above.
