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

## Fresh-history rule

Deleting a sensitive file from the working tree does not remove it from Git
history. A public repository must therefore be created from the sanitized
snapshot builder as a new root history. It must not publish this private
development repository's existing `.git` directory or hidden branches.

The private repository remains the engineering workspace. The generated public
snapshot is the only candidate for changing visibility or pushing to a public
remote.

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
