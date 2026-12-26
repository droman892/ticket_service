# ADR 0008: Merge reviewed branches automatically

**Status:** Accepted

## Context

`main` accepts only pull requests with green checks. Opening and merging each one by hand needs a signed-in browser, so finished work waited for someone to be at a computer.

## Options considered

- **A personal access token stored as a secret.** Pull requests opened with it start the checks by themselves. But it can write to the repository from anywhere if it leaks, and it expires.
- **GitHub's auto-merge setting.** Merges when the checks pass, but knows nothing about a security review unless that is also a required check.
- **Two workflows using the built-in token.** The token lasts for one job and works only in this repository. GitHub holds back the checks on a pull request opened with it, so the checks also run on every push.

## Decision

Two workflows with the built-in token. `open-pr.yml` opens the pull request, and the checks run on the push. `auto-merge.yml` merges once a `Security review` status set by the repository owner's account is on the exact commit and every required check passes. It runs from `main`, checks out no code, and refuses changes to `.github/`, `.githooks/`, `scripts/repo_checks.py`, `mypy.ini` and gitleaks files.

## Consequences

- Changes to the workflows, hooks or gate script still need a person to merge them.
- The status shows that a review was recorded, not how good it was. Anyone with the owner's account can set it.
- Merging does not start the checks on `main` by itself, so the workflow starts them.
- A branch that falls behind `main` must be rebased, checked and reviewed again.
