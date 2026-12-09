# D2: quality gates for human and agent code

| File | For | What it does |
|---|---|---|
| `pr-checks.yml` | agentic-platform (`.github/workflows/`) | On every PR and in the merge queue: `ruff`, unit tests, and gitleaks on the new commits. Pinned action SHAs and tool versions, read-only permissions, superseded runs cancelled |
| `CODEOWNERS` | agentic-platform (`.github/`) | An owner must review changes to CI, `AGENTS.md`, `CLAUDE.md`, `.claude/` and lockfiles, so an agent can't quietly change its own rules. The team name is a placeholder |
| `abca-draft-on-red-build.patch` | ABCA (`agent/src/post_hooks.py`) | When the agent turns a green build red, its PR opens as a draft. Already-red repos get normal PRs; if a draft can't be created, it falls back to a normal PR |

## Checked
- **Patch:** 57/57 `test_post_hooks.py` (5 new). The full agent suite has no new failures. Mutation check: 4 deliberate bugs, each fails a test.
- **Workflow:** `actionlint` and `zizmor` are clean. Every step was run locally with the pinned versions:
  - the secret scan catches a planted fake token;
  - lint and tests fail on agentic-platform today (119 lint errors, 4 broken test imports), so **a baseline-fix PR has to land before this check is made required.**
- **Not tested:** the workflow running on GitHub itself.

## Run
`../verify.sh` applies the patch to an ABCA clone and runs its agent tests.
