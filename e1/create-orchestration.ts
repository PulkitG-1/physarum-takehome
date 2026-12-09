/**
 *  MIT No Attribution
 *
 *  Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
 *
 *  Permission is hereby granted, free of charge, to any person obtaining a copy of
 *  the Software without restriction, including without limitation the rights to
 *  use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
 *  the Software, and to permit persons to whom the Software is furnished to do so.
 *
 *  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 *  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 *  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 *  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 *  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 *  OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 *  SOFTWARE.
 */

// POST /orchestrations — E1 (update2.md). Intended path: cdk/src/handlers/create-orchestration.ts.
import type { APIGatewayProxyEvent, APIGatewayProxyResult } from 'aws-lambda';
import { ulid } from 'ulid';
import { checkBudgetAdmission } from './shared/budgets';
import { createTaskCore } from './shared/create-task-core';
import { extractUserGroups, extractUserId } from './shared/gateway';
import { logger } from './shared/logger';
import { discoverOrchestration } from './shared/orchestration-discovery';
import { declarativeGraphSource } from './shared/orchestration-graph-source';
import { applyTerminalCreateFailures, readConcurrencyBudget, releaseReadyChildren } from './shared/orchestration-release';
import { deriveOrchestrationId, loadOrchestration, type OrchestrationChildRow, type OrchestrationSnapshot } from './shared/orchestration-store';
import { lookupRepo } from './shared/repo-config';
import { ErrorCode, errorResponse, successResponse } from './shared/response';
import { makeDocClient } from './shared/ua';
import { computeTtlEpoch, isValidIdempotencyKey, isValidRepo, parseBody } from './shared/validation';

const ddb = makeDocClient();
const TABLE = process.env.ORCHESTRATION_TABLE_NAME!;
const CONCURRENCY_TABLE = process.env.USER_CONCURRENCY_TABLE_NAME;
const MAX_CONCURRENT = Number(process.env.MAX_CONCURRENT_TASKS_PER_USER ?? '10');
const KEY = /^[A-Za-z0-9-]{1,40}$/;
const RETENTION_DAYS = 30;
const MAX_TASKS = 50; // the engine has no node cap; one request must not write an unbounded graph
interface TaskSpec { key: string; description: string; depends_on?: string[] }
interface Body { repo?: string; tasks?: TaskSpec[] }

const validTask = (t: TaskSpec): boolean => KEY.test(t?.key ?? '')
  && typeof t.description === 'string' && t.description.trim() !== ''
  && (t.depends_on === undefined || (Array.isArray(t.depends_on) && t.depends_on.every((d) => typeof d === 'string')));
// The graph a request asks for, in a form that compares equal to what was stored.
const sig = (repo: string, nodes: ReadonlyArray<{ key: string; description?: string; depends_on: readonly string[] }>) =>
  JSON.stringify([repo, [...nodes].sort((a, b) => a.key.localeCompare(b.key))
    .map((n) => [n.key, n.description || '', [...n.depends_on].sort()])]);
const view = (rows: readonly OrchestrationChildRow[]) => rows.map((c) => ({
  key: c.sub_issue_id, status: c.child_status, ...(c.child_task_id && { task_id: c.child_task_id }),
}));

export async function handler(event: APIGatewayProxyEvent): Promise<APIGatewayProxyResult> {
  const requestId = ulid();
  try {
    const userId = extractUserId(event);
    if (!userId) return errorResponse(401, ErrorCode.UNAUTHORIZED, 'Missing or invalid authentication.', requestId);
    const body = parseBody<Body>(event.body);
    if (!body?.repo || !isValidRepo(body.repo) || !Array.isArray(body.tasks) || body.tasks.length === 0
      || body.tasks.length > MAX_TASKS
      || !body.tasks.every(validTask)) {
      return errorResponse(400, ErrorCode.VALIDATION_ERROR, `Need repo "owner/name" and 1-${MAX_TASKS} tasks of {key, description, depends_on?}.`, requestId);
    }
    const idem = event.headers['Idempotency-Key'] ?? event.headers['idempotency-key'];
    if (idem && !isValidIdempotencyKey(idem)) return errorResponse(400, ErrorCode.VALIDATION_ERROR, 'Invalid Idempotency-Key.', requestId);

    // Same gates as create-task-core (:204-206, :463-515), checked once before anything is stored.
    if (!(await lookupRepo(body.repo)).onboarded) {
      return errorResponse(422, ErrorCode.REPO_NOT_ONBOARDED, `Repository '${body.repo}' is not onboarded.`, requestId);
    }
    let budget;
    try {
      budget = await checkBudgetAdmission(userId, extractUserGroups(event));
    } catch (err) { // as create-task-core.ts:466-479
      if (err instanceof Error && err.name === 'BudgetScopeLimitError') return errorResponse(400, ErrorCode.VALIDATION_ERROR, err.message, requestId);
      throw err;
    }
    if (budget.blocked) return errorResponse(429, ErrorCode.BUDGET_EXCEEDED, 'Monthly budget exhausted.', requestId);

    const parentIssueRef = `api:${userId}:${idem ?? ulid()}`;
    // A reused Idempotency-Key is a retry, never an edit. Check it BEFORE discovery: discovery would otherwise
    // extend the stored graph (orchestration-discovery.ts:203-232) and rewrite unstarted text (orchestration-store.ts:659).
    const existing = idem ? await loadOrchestration(ddb, TABLE, deriveOrchestrationId(parentIssueRef)) : null;
    const asked = sig(body.repo, body.tasks.map((t) => ({ key: t.key, description: t.description, depends_on: t.depends_on ?? [] })));
    const stored = existing && sig(existing.meta.repo,
      existing.children.map((c) => ({ key: c.sub_issue_id, description: c.description, depends_on: c.depends_on })));
    if (existing && asked !== stored) {
      // As create-task-core.ts:440 does for a reused task key.
      return errorResponse(409, ErrorCode.DUPLICATE_TASK, 'This Idempotency-Key was used with a different request.', requestId);
    }

    let snap: OrchestrationSnapshot | null = existing;
    let created = false;
    if (!snap) {
      const discovery = await discoverOrchestration({
        ddb,
        tableName: TABLE,
        repo: body.repo,
        now: new Date().toISOString(),
        ttl: computeTtlEpoch(RETENTION_DAYS),
        parentIssueRef,
        credentialsRef: `user:${userId}`,
        releaseContext: { platform_user_id: userId, channel_source: 'api' },
        graphSource: declarativeGraphSource(body.tasks.map((t) => ({ id: t.key, description: t.description, depends_on: t.depends_on ?? [] }))),
      });
      if (discovery.kind === 'rejected') return errorResponse(400, ErrorCode.VALIDATION_ERROR, discovery.message, requestId);
      // 'extended' only if a concurrent first request with the same key seeded it a moment ago.
      created = discovery.kind === 'seeded' && !discovery.alreadyExisted;
      snap = discovery.kind === 'seeded' || discovery.kind === 'extended'
        ? await loadOrchestration(ddb, TABLE, discovery.orchestrationId) : null;
    }
    if (!snap) return errorResponse(500, ErrorCode.INTERNAL_ERROR, 'Could not create the orchestration.', requestId);
    // On a replay, release whatever is 'ready' now, as Linear does (linear-webhook-processor.ts:1341): roots a
    // crashed first attempt left behind. The claim prevents a double start.

    const slots = CONCURRENCY_TABLE ? await readConcurrencyBudget(ddb, CONCURRENCY_TABLE, userId, MAX_CONCURRENT) : undefined;
    // 'main' is the default base for roots and diamonds, as Linear passes (linear-webhook-processor.ts:1269).
    const results = await releaseReadyChildren(ddb, TABLE, snap.children, snap.meta.release_context, createTaskCore,
      new Date().toISOString(), snap.children, 'main', slots);
    // As linear-webhook-processor.ts:1281-1283: a root refused for good becomes failed and its dependents skipped.
    const patched = await applyTerminalCreateFailures(
      ddb, TABLE, snap.meta.orchestration_id, snap.children, results, new Date().toISOString(),
    );
    const started = new Map(results.flatMap((r) => (r.kind === 'released' ? [[r.subIssueId, r.taskId] as const] : [])));
    const rows = patched.map((c) => (started.has(c.sub_issue_id)
      ? { ...c, child_status: 'released' as const, child_task_id: started.get(c.sub_issue_id) } : c));
    return successResponse(created ? 201 : 200, { orchestration_id: snap.meta.orchestration_id, tasks: view(rows) }, requestId);
  } catch (err) {
    logger.error('Failed to create orchestration', { error: String(err), request_id: requestId });
    return errorResponse(500, ErrorCode.INTERNAL_ERROR, 'Internal server error.', requestId);
  }
}
