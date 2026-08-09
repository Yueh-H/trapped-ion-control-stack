## Publication and safety checklist

- [ ] I ran `python tools/check_publication.py --tree-only`.
- [ ] The staged tree contains no credentials, private endpoints, internal hostnames, or machine-specific absolute paths.
- [ ] Any new example data is synthetic, bounded, and covered by an explicit claim boundary.
- [ ] New binary assets have a format-specific sanitizer and a documented provenance review.
- [ ] Runtime secrets are supplied by an approved secret store or environment at deployment time; they are not committed.
- [ ] I inspected `git diff --cached`; any possibly sensitive input was paused for explicit confirmation and then sanitized before staging.
- [ ] I did not bypass the local hook with `--no-verify`.

## Change summary

Describe the user-visible or contract-level change, the tests run, and any
follow-up commissioning work that remains outside this synthetic repository.
