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

// Intended path: cdk/test/handlers/create-orchestration.test.ts. Mocks follow
// cdk/test/handlers/linear-webhook-processor-orchestration.test.ts:36-94.
import type { APIGatewayProxyEvent } from 'aws-lambda';

const ddbSend = jest.fn();
jest.mock('@aws-sdk/client-dynamodb', () => ({ DynamoDBClient: jest.fn(() => ({})) }));
jest.mock('@aws-sdk/lib-dynamodb', () => ({
  DynamoDBDocumentClient: { from: jest.fn(() => ({ send: ddbSend })) },
  GetCommand: jest.fn((input: unknown) => ({ _type: 'Get', input })),
  PutCommand: jest.fn((input: unknown) => ({ _type: 'Put', input })),
  QueryCommand: jest.fn((input: unknown) => ({ _type: 'Query', input })),
  UpdateCommand: jest.fn((input: unknown) => ({ _type: 'Update', input })),
  DeleteCommand: jest.fn((input: unknown) => ({ _type: 'Delete', input })),
  BatchWriteCommand: jest.fn((input: unknown) => ({ _type: 'BatchWrite', input })),
}));

const createTaskCoreMock = jest.fn();
jest.mock('../../src/handlers/shared/create-task-core', () => ({
  createTaskCore: (...args: unknown[]) => createTaskCoreMock(...args),
}));
jest.mock('../../src/handlers/shared/repo-config', () => ({
  lookupRepo: jest.fn().mockResolvedValue({ onboarded: true, config: null }),
}));
jest.mock('../../src/handlers/shared/budgets', () => ({
  checkBudgetAdmission: jest.fn().mockResolvedValue({ teamIds: [], period: '2026-12', blocked: null }),
}));
// Real discovery by default (so validateDag really runs); test 2 overrides it.
const discoverOrchestrationMock = jest.fn();
jest.mock('../../src/handlers/shared/orchestration-discovery', () => ({
  discoverOrchestration: (...args: unknown[]) => discoverOrchestrationMock(...args),
}));

process.env.ORCHESTRATION_TABLE_NAME = 'OrchestrationTable';

import { handler } from '../../src/handlers/create-orchestration';
import { deriveOrchestrationId } from '../../src/handlers/shared/orchestration-store';
let seeded = false;
const actualDiscovery = jest.requireActual('../../src/handlers/shared/orchestration-discovery');

function event(body: unknown, idempotencyKey?: string): APIGatewayProxyEvent {
  return {
    body: JSON.stringify(body),
    headers: idempotencyKey ? { 'Idempotency-Key': idempotencyKey } : {},
    requestContext: { authorizer: { claims: { sub: 'user-1' } } },
  } as unknown as APIGatewayProxyEvent;
}

beforeEach(() => {
  jest.clearAllMocks();
  seeded = false;
  discoverOrchestrationMock.mockImplementation(actualDiscovery.discoverOrchestration);
});

test('a cycle or more than 50 tasks is rejected with 400 and nothing is written', async () => {
  const res = await handler(event({
    repo: 'owner/repo',
    tasks: [
      { key: 'a', description: 'A', depends_on: ['b'] },
      { key: 'b', description: 'B', depends_on: ['a'] },
    ],
  }));

  expect(res.statusCode).toBe(400);

  const tooBig = await handler(event({
    repo: 'owner/repo',
    tasks: Array.from({ length: 51 }, (_, i) => ({ key: `t${i}`, description: 'x' })),
  }));
  expect(tooBig.statusCode).toBe(400);
  expect(ddbSend).not.toHaveBeenCalled();
  expect(createTaskCoreMock).not.toHaveBeenCalled();
});

// Rows as the engine stores them. Nothing exists until discovery seeds the graph.
const rows = (id: string, rootStatus: string) => [
  { orchestration_id: id, sub_issue_id: '#meta', repo: 'owner/repo', platform_user_id: 'user-1', channel_source: 'api' },
  { orchestration_id: id, sub_issue_id: 'schema', repo: 'owner/repo', depends_on: [], description: 'Add the users table', child_status: rootStatus },
  { orchestration_id: id, sub_issue_id: 'api', repo: 'owner/repo', depends_on: ['schema'], description: 'CRUD', child_status: 'blocked' },
];
// As the real discovery does, the id is derived from the key (orchestration-store.ts:319).
const seed = async (p: { parentIssueRef: string }) => {
  seeded = true;
  return { kind: 'seeded', orchestrationId: deriveOrchestrationId(p.parentIssueRef), childCount: 2, rootSubIssueIds: ['schema'], alreadyExisted: false };
};
const body = {
  repo: 'owner/repo',
  tasks: [{ key: 'schema', description: 'Add the users table' }, { key: 'api', description: 'CRUD', depends_on: ['schema'] }],
};
const writes = () => ddbSend.mock.calls.filter(([c]) => c._type !== 'Query' && c._type !== 'Get');
test('the same Idempotency-Key twice gives 200 and no new task', async () => {
  let rootStatus = 'ready';
  ddbSend.mockImplementation(async (cmd: { _type: string }) => (cmd._type === 'Query' ? { Items: seeded ? rows('orch_x', rootStatus) : [] } : {}));
  createTaskCoreMock.mockImplementation(async () => {
    rootStatus = 'released';
    return { statusCode: 201, body: JSON.stringify({ data: { task_id: '01TASK', branch_name: 'bgagent/schema' } }) };
  });
  discoverOrchestrationMock.mockImplementationOnce(seed);

  const first = await handler(event(body, 'key-1'));
  const second = await handler(event(body, 'key-1'));

  expect(first.statusCode).toBe(201);
  expect(JSON.parse(first.body).data.tasks).toEqual([
    { key: 'schema', status: 'released', task_id: '01TASK' },
    { key: 'api', status: 'blocked' },
  ]);
  expect(second.statusCode).toBe(200);
  expect(JSON.parse(second.body).data.orchestration_id).toBe(JSON.parse(first.body).data.orchestration_id);
  expect(createTaskCoreMock).toHaveBeenCalledTimes(1);
  // The replay is answered from the stored graph: discovery (and its extend path) never runs again.
  expect(discoverOrchestrationMock).toHaveBeenCalledTimes(1);
  expect(discoverOrchestrationMock.mock.calls[0][0].parentIssueRef).toBe('api:user-1:key-1');
});

test('the same Idempotency-Key with a different graph gives 409 and writes nothing', async () => {
  seeded = true;
  ddbSend.mockImplementation(async (cmd: { _type: string }) => (cmd._type === 'Query' ? { Items: rows('orch_x', 'released') } : {}));
  const changed = [
    { ...body, tasks: [...body.tasks, { key: 'ui', description: 'Screens', depends_on: ['api'] }] }, // a task added
    { ...body, tasks: [body.tasks[0], { ...body.tasks[1], description: 'CRUD + auth' }] }, // a description changed
    { ...body, tasks: [body.tasks[0], { ...body.tasks[1], depends_on: [] }] }, // an edge dropped
    { ...body, repo: 'owner/other' }, // another repo
  ];

  for (const b of changed) expect((await handler(event(b, 'key-1'))).statusCode).toBe(409);

  expect(discoverOrchestrationMock).not.toHaveBeenCalled();
  expect(writes()).toEqual([]);
  expect(createTaskCoreMock).not.toHaveBeenCalled();
});

test('a root refused at release with a terminal 4xx is failed and its dependent skipped', async () => {
  ddbSend.mockImplementation(async (cmd: { _type: string }) => (cmd._type === 'Query' ? { Items: seeded ? rows('orch_y', 'ready') : [] } : {}));
  // 400 is deterministic (orchestration-release.ts:217-220): the row is failed, not rolled back to ready.
  createTaskCoreMock.mockResolvedValue({ statusCode: 400, body: JSON.stringify({ error: { message: 'Blocked by content policy' } }) });
  discoverOrchestrationMock.mockImplementationOnce(seed);

  const res = await handler(event(body, 'key-2'));

  expect(res.statusCode).toBe(201);
  expect(JSON.parse(res.body).data.tasks).toEqual([
    { key: 'schema', status: 'failed' },
    { key: 'api', status: 'skipped' },
  ]);
  expect(createTaskCoreMock).toHaveBeenCalledTimes(1);
});
