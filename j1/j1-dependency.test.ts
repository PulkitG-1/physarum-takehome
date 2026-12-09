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

/**
 * J1 — dependency gating tests against the REAL orchestration engine.
 *
 * Runs from abca/cdk/test/handlers/shared/ (imports are relative to there).
 * Only DynamoDB and createTaskCore are faked, as in orchestration-release.test.ts.
 */

import type { UpdateCommand } from '@aws-sdk/lib-dynamodb';
import {
  computeReconcilePlan,
  type ReconcileChild,
  type TerminalOutcome,
} from '../../../src/handlers/shared/orchestration-reconcile';
import { releaseReadyChildren } from '../../../src/handlers/shared/orchestration-release';
import type { ChildStatus, OrchestrationChildRow } from '../../../src/handlers/shared/orchestration-store';

jest.mock('../../../src/handlers/shared/logger', () => ({
  logger: { info: jest.fn(), warn: jest.fn(), error: jest.fn() },
}));

const NOW = '2026-12-09T12:00:00.000Z';
const CTX = { platform_user_id: 'u1' } as never;

function makeRow(overrides: Partial<OrchestrationChildRow> = {}): OrchestrationChildRow {
  return {
    orchestration_id: 'orch_j1',
    sub_issue_id: 'B',
    parent_issue_ref: 'PARENT',
    credentials_ref: 'WS',
    repo: 'owner/repo',
    depends_on: [],
    child_status: 'ready',
    display_id: 'ENG-1',
    title: 'Task',
    created_at: NOW,
    updated_at: NOW,
    ...overrides,
  };
}

/**
 * A stateful fake DynamoDB that honours the two ConditionExpressions
 * releaseChild uses. State changes synchronously inside send(), so two
 * releasers interleaving through Promise.all see each other's claim exactly
 * as they would against a real table. A write with NO ConditionExpression is
 * applied unconditionally (which is what a real table would do too).
 */
function fakeDdb(initial: Record<string, ChildStatus>) {
  const status = new Map(Object.entries(initial));
  const send = jest.fn((cmd: UpdateCommand) => {
    const input = cmd.input;
    const id = (input.Key as { sub_issue_id: string }).sub_issue_id;
    const vals = input.ExpressionAttributeValues ?? {};
    const cond = input.ConditionExpression;
    const cur = status.get(id);
    let ok = true;
    if (cond === 'child_status IN (:blocked, :ready)') ok = cur === 'blocked' || cur === 'ready';
    else if (cond === 'child_status = :releasing') ok = cur === 'releasing';
    else if (cond !== undefined) throw new Error(`fake ddb: unhandled condition ${cond}`);
    if (!ok) {
      return Promise.reject(Object.assign(new Error('conditional'), { name: 'ConditionalCheckFailedException' }));
    }
    const m = /child_status = (:\w+)/.exec(input.UpdateExpression ?? '');
    if (m) status.set(id, vals[m[1]] as ChildStatus);
    return Promise.resolve({});
  });
  return { ddb: { send }, status };
}

function createOk(branch = 'bgagent/b') {
  let i = 0;
  return jest.fn().mockImplementation(() =>
    Promise.resolve({ statusCode: 201, body: JSON.stringify({ data: { task_id: `T-${i++}`, branch_name: branch } }) }));
}

describe('J1 dependency gating', () => {
  // Risk: overlapping scheduler runs both start B (new ulid per call defeats attribute_not_exists).
  test('two racing releasers of the same ready child create exactly one task', async () => {
    const { ddb, status } = fakeDdb({ B: 'ready' });
    const createTaskCore = createOk();
    const rows = [makeRow({ sub_issue_id: 'B', child_status: 'ready' })];

    // Exactly two calls, on purpose: the race under test.
    // eslint-disable-next-line @cdklabs/promiseall-no-unbounded-parallelism
    const [r1, r2] = await Promise.all([
      releaseReadyChildren(ddb as never, 'OrchTable', rows, CTX, createTaskCore as never, NOW, rows, 'main'),
      releaseReadyChildren(ddb as never, 'OrchTable', rows, CTX, createTaskCore as never, NOW, rows, 'main'),
    ]);

    expect(createTaskCore).toHaveBeenCalledTimes(1);
    expect([r1[0].kind, r2[0].kind].sort()).toEqual(['already_released', 'released']);
    expect(status.get('B')).toBe('released');
  });

  // Risk: a failed/cancelled or broken-build parent leaves dependents waiting forever (or starts them on broken code).
  describe('parent outcome decides whether dependents start', () => {
    const chain: ReconcileChild[] = [
      { sub_issue_id: 'A', depends_on: [], child_status: 'released' },
      { sub_issue_id: 'B', depends_on: ['A'], child_status: 'blocked' },
      { sub_issue_id: 'C', depends_on: ['B'], child_status: 'blocked' },
    ];
    const statusById = (outcome: TerminalOutcome) => {
      const plan = computeReconcilePlan(outcome, chain);
      return { plan, s: Object.fromEntries(plan.statusUpdates.map((u) => [u.sub_issue_id, u.child_status])) };
    };

    test.each<[string, TerminalOutcome]>([
      ['A FAILED', { sub_issue_id: 'A', status: 'FAILED' }],
      ['A COMPLETED with build_passed false', { sub_issue_id: 'A', status: 'COMPLETED', build_passed: false }],
    ])('%s → B and C skipped, nothing released', (_name, outcome) => {
      const { plan, s } = statusById(outcome);
      expect(plan.terminalSucceeded).toBe(false);
      expect(s).toEqual({ A: 'failed', B: 'skipped', C: 'skipped' });
      expect(plan.toRelease).toEqual([]);
      expect(plan.orchestrationComplete).toBe(true);
    });

    test('A COMPLETED with build_passed undefined → B released (today\'s rule: unknown counts as pass)', () => {
      const { plan, s } = statusById({ sub_issue_id: 'A', status: 'COMPLETED' });
      expect(plan.terminalSucceeded).toBe(true);
      expect(plan.toRelease).toEqual(['B']);
      expect(s).toEqual({ A: 'succeeded', B: 'released' });
    });
  });

  // Risk: B starts from main without A's unmerged work.
  test('dependent B is based on its predecessor\'s branch, not main', async () => {
    const { ddb } = fakeDdb({ A: 'succeeded', B: 'ready' });
    const createTaskCore = createOk();
    const a = makeRow({ sub_issue_id: 'A', child_status: 'succeeded', child_branch_name: 'bgagent/a' });
    const b = makeRow({ sub_issue_id: 'B', child_status: 'ready', depends_on: ['A'] });

    await releaseReadyChildren(ddb as never, 'OrchTable', [b], CTX, createTaskCore as never, NOW, [a, b], 'main');

    expect(createTaskCore).toHaveBeenCalledTimes(1);
    const meta = createTaskCore.mock.calls[0][1].channelMetadata as Record<string, string>;
    expect(meta.orchestration_base_branch).toBe('bgagent/a');
    expect(meta.orchestration_base_branch).not.toBe('main');
  });
});
