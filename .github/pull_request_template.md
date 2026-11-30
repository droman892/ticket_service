## What changed and why

<!-- A few sentences on the change and the problem or requirement it addresses. Link the issue if there is one (Closes #123). -->

## How it was tested

<!-- New or changed tests, and anything checked by hand against a running app. -->

- [ ] The push hook passed, or each gate passes locally with `python scripts/repo_checks.py <gate>` (terms, secrets, lint, typecheck, build, docs, audit and tests)
- [ ] Branch is up to date with `main` through "Update with rebase", not a merge, because pull requests are rebase-merged
- [ ] Tests added or updated for the new behaviour, or a regression test for the bug

## Database migrations

- [ ] No schema change
- [ ] New migration included, and it upgrades and downgrades cleanly (the build gate checks for a single head)

## Security-relevant changes

<!-- Tick any area this touches and say what changed and how it is protected. -->

- [ ] None
- [ ] Authentication, tokens or passwords
- [ ] Roles or permission checks
- [ ] CSV import or other external input
- [ ] Settings or environment variables (`.env.example` updated)
- [ ] SQL queries or data access

## Docs

- [ ] `docs/requirements.md` updated if behaviour changed
- [ ] README updated if setup, usage or limitations changed
- [ ] ADR added in `docs/adr/` for a significant decision
- [ ] Not needed
