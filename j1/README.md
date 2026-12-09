# J1: three tests for "B depends on A"

**The proposal being judged:** add `depends_on` to each task, scan all tasks every minute, and start any whose dependencies are COMPLETED.

**Verdict:** reject as written. Overlapping scans start B twice, failures leave dependents waiting forever, and B starts from `main` without A's unmerged code. ABCA's orchestration engine already avoids all three, so these tests run against it and double as the acceptance bar for any replacement.

## Tests (`j1-dependency.test.ts`)
The real `releaseReadyChildren` and `computeReconcilePlan`; only DynamoDB and `createTaskCore` are faked. The fake DynamoDB enforces the real `ConditionExpression`, so a claim fails only because the other caller won.

| # | Expected | Catches | Break that fails it |
|---|---|---|---|
| 1 | Two releasers race on one ready child → exactly one task created | Duplicate starts | Remove the claim condition (`orchestration-release.ts:456`) |
| 2 | Parent FAILED, or COMPLETED with `build_passed: false` → whole chain `skipped`, nothing released | Stuck dependents; building on red | Empty the skip queue |
| 3 | B's base branch is A's branch (`bgagent/a`), not `main` | B without A's code | Force base `main` |

Also pinned: a parent with no `build_passed` still releases B. That's today's rule (`orchestration-reconcile.ts:85`), documented on purpose.

## Run
`../verify.sh` copies the file into `cdk/test/handlers/shared/` of an ABCA clone at `681770d5` and runs it with ABCA's jest, type-check and eslint. Result: 5 passed.
