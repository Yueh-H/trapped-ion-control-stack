# Repository instructions

## Sensitive-data gate

Before staging, committing, pushing, opening a pull request, creating a release,
uploading an artifact, or posting repository content to any external service:

1. Treat credentials, tokens, private keys, private endpoints, internal
   hostnames, non-loopback infrastructure addresses, machine-specific absolute
   paths, device maps, calibration captures, source inventories, and
   confidential documents as sensitive.
2. If any candidate content might be sensitive or its publication authority is
   unclear, stop and obtain explicit user confirmation for the exact files and
   destination during the current task. Never infer approval from an earlier
   task or from repository access.
3. Confirmation does not authorize publishing a raw credential. Revoke or
   rotate exposed credentials, then redact or replace the value with an
   unmistakably synthetic fixture.
4. Inspect `git diff --cached`, then run
   `python tools/check_publication.py --tree-only` before every commit or push.
5. Install the versioned hook with `sh tools/install_git_hooks.sh`. Do not use
   `--no-verify` to bypass the sensitive-data gate.

When in doubt, pause the upload and ask. Repository availability is less
important than preventing an irreversible disclosure.
