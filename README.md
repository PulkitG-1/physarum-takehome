# Physarum take-home: code

Standalone code for my answers. The write-ups (PDF and markdown) are sent by email; this repo is the code and how to run it.

Built against two public AWS samples, without modifying them:
- **ABCA:** [`sample-autonomous-cloud-coding-agents`](https://github.com/aws-samples/sample-autonomous-cloud-coding-agents) @ `681770d5`
- **agentic-platform:** [`sample-agentic-platform`](https://github.com/aws-samples/sample-agentic-platform) @ `d94cc2f`

| Item | Folder | What it is | Tests |
|---|---|---|---|
| E1 | [`e1/`](e1/) | `POST /orchestrations`: run tasks in dependency order on ABCA's existing DAG engine | 4 jest + ABCA's 98 orchestration tests |
| E6 | [`e6/`](e6/) | billing-MCP: a read-only `get_invoice` tool, scoped to the caller's own invoices | 18 pytest |
| D2 | [`d2/`](d2/) | PR checks for agentic-platform, CODEOWNERS, and an ABCA patch that drafts a PR when the agent breaks the build | 57 pytest (5 new) |

## Run everything

```bash
./verify.sh
```

- E6 runs on its own.
- E1 and D2 are copied into a fresh clone of ABCA at `681770d5` (under `.work/`) and run with ABCA's own type-check, lint and tests.
- Needs `git`, Node 22 or 24 with corepack, Python 3.11+, and `uv`.

Each folder's README says what the code does, how to run it alone, and what it doesn't cover.
