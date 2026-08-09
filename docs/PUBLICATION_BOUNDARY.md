# Publication Boundary

This policy defines what may enter a public TISL distribution. It applies to
source code, documentation, generated files, screenshots, logs, release assets,
and Git history.

## Public claim boundary

TISL may be described as a clean-room reference control and verification
platform. Bundled runs are synthetic unless an independently issued evidence
record explicitly says otherwise.

Allowed claims:

- versioned HTTP/SSE and PyQt client architecture;
- typed evidence levels and fail-closed claim ceilings;
- deterministic software simulation, compiler, optimization, plugin, and
  observability behaviour covered by repository tests;
- clean-room API-shape migration support.

Disallowed claims:

- physical-ion, electrical, photon, timing, calibration, gate-fidelity, or
  hardware-safety results without the corresponding independently reviewed
  artifact;
- vendor compiler, binary, gateware, private protocol, or certification
  compatibility;
- production security, high availability, or physical interlock coverage that
  is not deployed and accepted outside this repository.

## Content policy

The public tree must contain only independently authored TISL material and
synthetic reference data.

The following are prohibited:

- credentials, access tokens, private keys, or private endpoints;
- internal hostnames, non-loopback private addresses, device mappings, or
  calibration values;
- absolute developer-machine paths;
- private repository names, commit identifiers, directory inventories, issue
  discussions, or organization-identifying planning material;
- original laboratory captures, run histories, presentations, proposals, or
  vendor documents unless separately authorized and sanitized.

Tests may contain bounded, unmistakably synthetic credentials such as
`test-token`; the publication scanner owns the exact allowlist.

## Evidence and generated data

Every published evidence item must include:

- claim level;
- source lane and synthetic flag;
- content identity or hash;
- a non-empty `does_not_prove` list.

Screenshots and example output must be generated from bundled synthetic
profiles. A visual resemblance to a laboratory workflow does not upgrade its
claim level.

## History rewrite and purge rule

Deleting a sensitive file from the working tree does not remove it from Git
history. This repository preserves a selectively rewritten legacy history:
forbidden files were removed from every reachable ref, sensitive blobs and
commit messages were replaced, and the rewritten heads and tags must be
force-updated together. A server-side cleanup is not complete until stale pull
request refs, cached views, and unreachable objects have also been purged by
the hosting provider.

Use `python tools/check_publication.py --allow-rewritten-history` to scan every
reachable blob and commit message without imposing the one-root fresh-snapshot
topology rule. The snapshot builder remains the safer alternative when a
history cannot be sanitized with confidence.

## Continuous-ingestion controls

Every contributor should install the versioned hook with
`sh tools/install_git_hooks.sh`. The hook exports the staged index into a
temporary tree and runs `tools/check_publication.py --tree-only` against that
exact tree. The pull-request workflow repeats the scanner in a clean runner and
the repository security settings add provider-level push protection when
available. A hook can be bypassed locally, and provider scanners do not detect
every confidential datum, so the review checklist and human provenance sign-off
remain mandatory.

The repository-root `AGENTS.md` is the durable project memory for automation:
before any external upload, uncertain or possibly sensitive material must be
paused for explicit user confirmation and sanitized before staging.

## v0.3.0 publication decision

The release name is **v0.3.0 — Synthetic Reference Release**.

For v0.3.0, the selectively rewritten development repository and its Git
history remain private. A GitHub Release may be created in that private
repository only after the release pull request is approved, all required
protected-main checks pass, and the human sign-off below is recorded.

Any source archive or wheel distributed outside the private repository must be
the exact artifact emitted by the protected-main `publication-readiness` job.
That job builds and verifies a deterministic one-root sanitized snapshot. A
working-tree archive, development checkout, or archive of the development Git
history is not a release asset.

Changing repository visibility or publishing the development history is a
separate decision. It remains blocked until GitHub Support confirms server-side
purge of stale pull-request refs, cached views, and unreachable objects, or an
explicit, documented risk acceptance supersedes that requirement.

The tag, GitHub Release, and passing CI do not upgrade the evidence claim. This
release remains synthetic/reference software and provides no physical-device,
timing, photon, calibration, safety, or gate-fidelity evidence.

### v0.3.0 human release sign-off

The release approver must record all of the following on the release pull
request before the tag is created:

1. the exact source, documentation, and image manifest is owned or licensed for
   the intended distribution;
2. any author identity or contact data in that manifest is intentionally
   included;
3. the GUI images, logs, changelog, and release notes were manually reviewed;
4. the synthetic/reference claim boundary and private-repository publication
   decision are accepted;
5. the protected-main commit and successful workflow run used to produce the
   release artifact are identified.

Automation may verify the manifest, digests, and checks, but it must not fill in
or impersonate this human approval.

## Required release gates

Before publication:

1. Build a snapshot from an explicit allowlist.
2. Verify no forbidden or untracked file entered the snapshot.
3. Run the strict publication scanner on the snapshot and its complete history.
4. Run the full test, SSOT, profile, wheel, external-plugin, and demo gates.
5. Verify release versions and plugin dependency ranges from installed wheels.
6. Manually review GUI images, logs, and release notes.
7. Build source archives from the verified commit with `git archive | gzip -n`;
   never tar mutable `.git` administration files.
8. Record the sanitized snapshot commit and SHA-256 digests for the source archive
   and all core/plugin wheels.
9. Repeat the snapshot, source archive, and all wheel builds from the same input;
   require identical commit IDs and byte-for-byte artifacts.
10. Obtain a human IP/licensing/provenance sign-off for the exact manifest. Pattern
   scanning can reject known leaks, but it cannot prove authorship or permission.

Report-only scans are useful while developing privately, but they are not
publication approval.

The bundled scanner is a fail-closed publication-boundary gate for the repository's
known text formats and credential/address patterns, including case-insensitive
inventory/review names, secret config files, Basic/Bearer/JWT/database-URL
credentials, internal hostnames, and IPv4/IPv6. It is
not a general proof that arbitrary prose is non-confidential; opaque formats are
rejected until a format-specific sanitizer and manual review exist.

## Physical and remote deployment

Making source public does not authorize hardware operation. Real-device
deployment additionally requires an independently owned gateway, device
allowlist, interlocks, operator authorization, credential lifecycle, network
security, recovery procedure, and staged commissioning evidence.
