# E1: run tasks one after another, with dependencies

**Idea:** ABCA already runs dependency graphs for Linear and Jira sub-issues, and its engine accepts any graph through `declarativeGraphSource`. So E1 is a new API entry point to that engine, not a new scheduler.

## What the handler does (`create-orchestration.ts`)
- Validates: at most 50 tasks, key pattern, repo onboarded, budget.
- Seeds the graph with `discoverOrchestration(declarativeGraphSource(tasks))`. Cycles, dangling edges and duplicate keys get a 400 before anything is stored.
- Starts the roots with `releaseReadyChildren`. Each child is claimed with a conditional write (`blocked|ready → releasing`), so it can't start twice.
- A root refused for good becomes `failed`, and its dependents become `skipped` (`applyTerminalCreateFailures`).
- **A reused `Idempotency-Key` is a retry, not an edit.** Checked before discovery:
  - same graph → 200 with the existing orchestration;
  - different tasks, edges, descriptions or repo → 409, nothing written.

## Tests (`create-orchestration.test.ts`)
1. A cycle, or 51 tasks → 400, nothing written.
2. Same key twice → 201, then 200, one task, and discovery doesn't run again.
3. Same key, different graph (4 variants) → 409, nothing written.
4. A root refused with a terminal 4xx → root `failed`, dependent `skipped`.

Mutation check: 8 deliberate bugs, and each one fails a test.

## Run
`../verify.sh` copies both files into `cdk/src/handlers/` and `cdk/test/handlers/` of an ABCA clone and runs its type-check, eslint and jest.

**Not included:** the API Gateway route, `GET` and `cancel` endpoints, and the CLI flag.
