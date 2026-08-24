# Changelog

All notable public changes follow semantic versioning. Package versions for core and bundled
external-plugin examples move together for this reference release.

## [Unreleased]

### Added

- Recruiter-facing technical portfolio v3.2.0 adds a seventh `Calibration` route with separate
  interactive software-simulated Rabi and MS-gate maintain loops, the bundled ten-node calibration
  graph, fit/freshness/drift/parity failure injection and explicit staged-versus-baseline claim
  boundaries. Demo D4 now emits a cold-start dual-lane artifact: Rabi frequency → π-time, plus both
  qubits' Rabi prerequisites → MS sideband → detuning → derived gate time → parity verification.
  The public verifier requires both lanes, the route version and fail-closed evidence markers.
- Portfolio site reconciled with the live GitHub Pages build: `site/` is now byte-identical to
  the deployed artifact on all eight pages, presenting `Calibration` as a six-priority walkthrough
  with inline SVG. The site ships no binary asset; `autocalibration-flow.gif` is no longer part of
  the published artifact or the site allowlist.
- `tools/generate_autocalibration_gif.py` renders `build/autocalibration-flow.gif` with Pillow (new
  `tools` / `dev` extra): sixteen phases of 340 ms frames walking the same measure → fit → gate →
  update → verify loop the Calibration page shows, with the reject / widen / retry path and the MS
  lane. Text uses only the DejaVu 2.37 faces bundled under `tools/fonts/` (Bitstream Vera licence,
  `tools/fonts/LICENSE-DejaVu.txt`) with Pillow's basic layout engine, so the render is
  reproducible byte for byte on any host running the same Pillow release; a unit test renders twice
  and compares. The generator writes to gitignored `build/` and is a local authoring tool: nothing
  it produces is published. The publication scanner accepts the four font files only as their
  pinned SHA-256 digests, and still sanitises GIF format and metadata wherever one appears.
- A declarative AutoCal layer: calibration graphs as validated JSON documents (`tisl.autocal-graph/v1`,
  loader rules V1–V13 against the fitter, synthetic-model, adapter, strategy and profile-address
  registries), a procedure-kind registry (`scan_fit` / `check` / `derive`) behind a plan/execute contract
  the engine never special-cases (architecture rule A7), scope instances (global / per_qubit / per_pair),
  and a bundled ten-node reference graph.
- A two-tier calibration state store on stdlib SQLite (`staged` / `baseline`, append-only journal,
  one current value per key and tier, point-in-time snapshots); derived node freshness with the four
  Optimus `check_state` criteria plus `unverified` / `check_only`; a maintain planner and runner with
  bounded retries by fault kind, bounded loops, `skip_if`, `stop_on_error`, cancellation, run/shot/wall
  budgets and evidence-graded reports; the `tisl autocal` CLI; `GET /api/v1/autocalibration/status`,
  `GET …/values`, `POST …/plans` (read/compute only); a `parity_fringe` synthetic model with parity
  readout in the software simulator; fitter output descriptors; and fitter / procedure / graph
  conformance kits.  Demo D4 now closes the loop on the software-simulation lane and demonstrates drift
  and max-delta rejection.  See `docs/AUTOCAL_DESIGN.html`.
- The desktop AutoCal workspace reads the declarative layer: view / scope / target selectors drive
  `GET /autocalibration/status`, `POST …/plans` and `GET …/values` through `ApiClient`, projected into
  Graph Status / Maintain Plan / Value History tabs with a one-line freshness summary.  Every call is
  read-only — a plan is displayed, never executed from the GUI; `tisl autocal maintain` remains the
  execution path.  `GET …/values` now echoes `history` and `limit` so clients can tell a full
  history from a page that hit the limit.
- Versioned QASM and scan control-script entry points with bounded JSONL/result transports,
  canonical evidence records, deterministic replay admission, and server-owned backend manifests.
- Typed control input/event contracts and backend-onboarding examples for ARTIQ, QM, Qblox, AWG,
  and custom gateways without embedding deployment endpoints or credentials.

### Changed

- The portfolio site has one deployment path: `site/` is copied verbatim onto the `gh-pages`
  branch, which GitHub Pages serves directly. The `deploy-technical-portfolio-pages` Actions
  workflow is removed; its `tools/verify_portfolio_site.py` gate now runs in the main `ci`
  workflow on every push and pull request.
- The legacy AutoCal recipe and dependency-graph surfaces (`GET /autocalibration/recipes`,
  `GET /autocalibration/graph`, `POST /autocalibration/previews`) are now projected from the bundled
  declarative graph instead of a separate two-recipe list: recipes are the run-submitting,
  parameter-producing nodes in dependency order (with `scope`, `graph_id`, `graph_sha256`), the graph
  route serves the reference graph in the legacy shape plus its identity, and previews accept optional
  `qubit` / `pair` to bind a per_qubit / per_pair recipe's key template (`scoped=false` otherwise).
- `tisl.calibration.CalibrationNode` is now a constructor for the contracts-level `NodeSpec`; its
  keyword arguments are `depends_on` / `valid_hours` (formerly `dependencies` / `ttl_hours`), and
  `NodeSpec` carries scope, produces and an optional procedure.  The legacy `GET /autocalibration/graph`
  and recipe surfaces keep their shapes; the graph route now uses wall-clock time.
- Stateful bundled adapters now declare single-run concurrency, while stateless simulation keeps
  parallel execution.
- Public HTTP, asynchronous run, hardware safe-state, lifecycle, and durable error projections no
  longer expose unexpected exception messages.
- Source provenance is accepted only from the Git checkout that actually contains the executing
  tracked module; non-editable wheels without build provenance remain explicitly untraceable.
- Control-event streams require a finite reservation before publication, including memory sinks
  and pre-execution rejection paths.

## [0.3.0] — 2026-08-09

Release title: **v0.3.0 — Synthetic Reference Release**

### Added

- Versioned execution-plugin discovery, trusted subprocess seam, and bounded remote-bridge client.
- Complete Draft 2020-12 request/response/error schema catalog for every `/api/v1` route.
- Registry-driven parameter workspace, multi-qubit telemetry, parity/joint-population analysis, and
  PyQt LivePoint visualizations.
- Repository-wide correctness lint, strict typing baseline, branch coverage floor, Ubuntu
  CPython 3.11–3.14 full-suite CI, and macOS 15 arm64 CPython 3.11/3.14 targeted smoke.
- Strict fresh-history publication exporter/scanner with file hashes, claim-boundary checks,
  deterministic source archive, and core/plugin artifact digests.
- Dedicated run-admission/execution, five HTTP route families, control-store
  backend/records/journal/capacity/validation/recovery, and cohesive PyQt tab modules with
  compatibility-focused architecture tests.
- Case-insensitive publication path filtering and adversarial secret detection for secret config,
  Basic/Bearer/JWT/database URL credentials, internal hostnames, and numeric IP addresses.

### Changed

- New Run IDs use a 96-bit random suffix; legacy 4-hex IDs remain readable.
- Run submission retries bounded ID collisions across memory, durable precheck, and SQLite insert
  races while rolling back broker, claim, and admission reservations.
- Core, `tisl-script-example`, and `tisl-artiq-bridge` distribution/descriptor versions are 0.3.0;
  plugin packages require `tisl>=0.3,<0.4`.
- Supported package Python range is CPython 3.11–3.14. Ubuntu 24.04 x64 runs the full suite on
  every minor; macOS 15 arm64 release-gates targeted smoke on 3.11 and 3.14 only. Other
  OS/architectures and macOS 3.12/3.13 are not release-gated.
- Release CI pins GitHub Actions by commit and setuptools exactly, then byte-compares two sanitized
  snapshots, deterministic source archives, and all three wheels before isolated installation.

### Fixed

- Run record, raw artifact, and calibration writes now use POSIX per-file atomic replacement,
  file/directory fsync, ancestor-directory durability attempts, bounded failure semantics, and
  permission preservation for existing files. Final power-loss behavior still depends on the
  filesystem, mount options, and storage controller.
- Private source inventory, derived requirement inventory, and identifiable provenance were removed
  from the public candidate tree; the capability SSOT now cites only reproducible local sources.
- MS phase-closure optimization evaluates the same midpoint-rule endpoint as a finite geometric
  series, eliminating repeated trajectory allocation while preserving deterministic results.

### Claim and deployment boundary

- This release is synthetic/reference software. It does not establish real-time hardware
  timing, physical device behavior, photon statistics, physical parameters, or gate/state fidelity.
- The remote bridge is a client seam, not an ARTIQ gateway or commissioned hardware integration.
- TLS/Auth lifecycle, interlock, network policy, and physical commissioning remain deployment work.
- The GitHub Release may be created in the private development repository after protected-main CI
  and human release sign-off pass. Any source or wheel distributed outside that repository must be
  taken only from the deterministic one-root snapshot artifact produced by the
  `publication-readiness` job; the development checkout and its Git history are not release assets.
- Changing repository visibility is a separate publication decision. The repository remains private
  until GitHub Support confirms server-side purge or an explicit, documented risk acceptance
  supersedes that requirement.
