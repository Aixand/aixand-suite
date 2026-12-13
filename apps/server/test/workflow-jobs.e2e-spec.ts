import { AuthModule } from '../src/auth/auth.module.js';
import { authFixture, fixtureCookie } from './auth-fixture.js';
import { Test } from '@nestjs/testing';
import type { INestApplication } from '@nestjs/common';
import { createServer, type AddressInfo, type Server } from 'node:net';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { WebSocket } from 'ws';
import { WorkflowsModule } from '../src/workflows/workflows.module.js';
import { configureApp } from '../src/configure-app.js';
import { runnerRequest } from '../src/workflows/runner-client.js';

const definitionModule = process.env.AIXAND_TEST_CONDUCTOR_DEFINITIONS_MODULE;
const irCli = process.env.AIXAND_TEST_CONDUCTOR_IR_CLI;
const runnerBinary = process.env.AIXAND_TEST_WORKFLOW_RUNNER;
const workflowModule = process.env.AIXAND_TEST_CONDUCTOR_WORKFLOW_MODULE;
const operationsModule = process.env.AIXAND_TEST_CONDUCTOR_OPERATIONS_MODULE;

describe('Durable workflow job gateway', () => {
  let app: INestApplication;
  let runner: Server;
  let home: string;
  let url: string, cookie: string;
  let fixtureAuth: Awaited<ReturnType<typeof authFixture>>;
  const requests: Record<string, unknown>[] = [];
  const clients = new Set<WebSocket>();
  beforeEach(async () => {
    fixtureAuth = await authFixture();
    requests.length = 0;
    home = await mkdtemp(join(tmpdir(), 'workflow-jobs-test-'));
    vi.stubEnv('WORKFLOW_RUNNER_HOME', home);
    vi.stubEnv('CORS_ORIGINS', 'http://localhost:5186');
    runner = createServer((socket) => {
      let buffer = '';
      socket.on('data', (chunk) => {
        buffer += chunk.toString();
        if (!buffer.includes('\n')) return;
        const request = JSON.parse(buffer) as Record<string, unknown>;
        requests.push(request);
        socket.end(
          JSON.stringify({
            ok: true,
            data:
              request.op === 'submit'
                ? { job: { id: 'retained-job', state: 'queued' } }
                : { state: 'running' },
          }) + '\n',
        );
      });
    });
    await new Promise<void>((resolve) =>
      runner.listen(join(home, 'runner.sock'), resolve),
    );
    const module = await Test.createTestingModule({
      imports: [AuthModule, WorkflowsModule],
    }).compile();
    app = module.createNestApplication();
    configureApp(app);
    await app.listen(0, '127.0.0.1');
    cookie = fixtureCookie(app);
    url = `ws://127.0.0.1:${(app.getHttpServer().address() as AddressInfo).port}/api/workflow-jobs/ws`;
  });
  afterEach(async () => {
    for (const socket of clients) socket.terminate();
    clients.clear();
    await app.close();
    await new Promise<void>((resolve) => runner.close(() => resolve()));
    await rm(home, { recursive: true, force: true });
    fixtureAuth.cleanup();
    vi.unstubAllEnvs();
  });
  function open(origin = 'http://localhost:5186', authenticated = false) {
    const socket = new WebSocket(url, { origin, headers: authenticated ? { Cookie: cookie } : {} });
    clients.add(socket);
    return socket;
  }
  async function message(socket: WebSocket): Promise<Record<string, any>> {
    const [raw] = await once(socket, 'message');
    return JSON.parse(raw.toString());
  }
  async function authenticated() {
    const socket = open(undefined, true);
    const ready = message(socket);
    expect(await ready).toEqual({ type: 'ready' });
    return socket;
  }
  it('rejects untrusted origins and unauthenticated submissions without contacting Runner', async () => {
    for (const origin of [
      'https://untrusted.example',
      'http://localhost:5186',
    ]) {
      const socket = open(origin);
      const closed = new Promise<number>((resolve) =>
        socket.once('close', resolve),
      );
      socket.on('open', () =>
        socket.send(JSON.stringify({ id: 'submit', op: 'submit', args: {} })),
      );
      expect(await closed).toBe(1008);
    }
    expect(requests).toEqual([]);
  });
  it('submits the supplied IR with Suite context and leaves the durable job running after disconnect', async () => {
    const socket = await authenticated();
    const submission = {
      key: 'stable-key',
      workflow: { ir_version: '0.1' },
      inputs: {},
      metadata: {},
    };
    const reply = message(socket);
    socket.send(
      JSON.stringify({ id: 'submit', op: 'submit', args: { submission } }),
    );
    expect(await reply).toEqual({
      type: 'result',
      id: 'submit',
      result: { job: { id: 'retained-job', state: 'queued' } },
    });
    const closed = new Promise<void>((resolve) =>
      socket.once('close', () => resolve()),
    );
    socket.close();
    await closed;
    expect(requests).toEqual([{ op: 'submit', submission: { ...submission, metadata: {
      agent_context: { labels: { app: 'aixand-suite', feature: 'workflow' }, metadata: { 'suite.submission_key': 'stable-key' } },
    } } }]);
    const recovered = await authenticated();
    const events = message(recovered);
    recovered.send(
      JSON.stringify({
        id: 'events',
        op: 'events',
        args: { id: 'retained-job', after: 10, limit: 100 },
      }),
    );
    expect((await events).type).toBe('result');
    expect(requests.at(-1)).toEqual({
      op: 'events',
      id: 'retained-job',
      after: 10,
      limit: 100,
    });
  });
  it('reconciles the retained job identity without submitting a new workflow', async () => {
    const socket = await authenticated();
    const reply = message(socket);
    socket.send(JSON.stringify({ id: 'reconcile', op: 'resume', args: { id: 'retained-job' } }));
    expect(await reply).toEqual({ type: 'result', id: 'reconcile', result: { state: 'running' } });
    expect(requests).toEqual([{ op: 'resume', id: 'retained-job' }]);
  });
  it('forwards revisions, holds, adoption and continuation controls through the authenticated transport', async () => {
    const socket = await authenticated();
    const commands = [
      { op: 'plan', args: { id: 'retained-job' } },
      { op: 'hold', args: { id: 'retained-job' } },
      { op: 'release', args: { id: 'retained-job' } },
      { op: 'amend', args: { id: 'retained-job', key: 'edit-1', expected_revision: 3,
        workflow: { format: 'aixand.workflow-graph', version: 2 }, authoring: { name: 'Revised' } } },
      { op: 'enable_edits', args: { id: 'retained-job', key: 'enable-1', groups: { node: ['old_step'] }, identities: { stable: 'old_step' } } },
      { op: 'continuations', args: { id: 'retained-job' } },
      { op: 'cancel_continuation', args: { id: 'follow-up' } },
    ];
    for (const [index, command] of commands.entries()) {
      const reply = message(socket);
      socket.send(JSON.stringify({ id: `control-${index}`, ...command }));
      expect((await reply).type).toBe('result');
      expect(requests.at(-1)).toEqual({ op: command.op, ...command.args });
    }
  });
  it('retains full continuation inputs and their result mapping while attributing the child to Suite', async () => {
    const socket = await authenticated();
    const target = { key: 'child-key', workflow: { format: 'aixand.workflow-graph', version: 2 },
      inputs: { options: { include: ['architecture', 'security'] } }, metadata: {} };
    const reply = message(socket);
    socket.send(JSON.stringify({ id: 'follow-up', op: 'continue', args: {
      id: 'retained-job', key: 'next-1', target, input_map: { previous_result: '/result' },
    } }));
    expect((await reply).type).toBe('result');
    expect(requests).toEqual([{ op: 'continue', id: 'retained-job', key: 'next-1',
      input_map: { previous_result: '/result' }, target: { ...target, metadata: {
        agent_context: { labels: { app: 'aixand-suite', feature: 'workflow' }, metadata: { 'suite.submission_key': 'child-key' } },
      } } }]);
  });
  it('rejects browser-selected socket paths and unsupported operations', async () => {
    for (const command of [
      { id: 'health', op: 'health', args: { home: '/tmp/other' } },
      { id: 'exec', op: 'exec', args: {} },
      { id: 'bad-revision', op: 'amend', args: { id: 'retained-job', key: 'change', expected_revision: 0, workflow: {} } },
      { id: 'bad-mapping', op: 'continue', args: { id: 'retained-job', key: 'next', target: { key: 'child', workflow: {} }, input_map: { previous_result: 42 } } },
      { id: 'spoofed-responder', op: 'answer_human_wait', args: { id: 'retained-job', wait_id: 'WAIT-example', key: 'answer', decision: 'approve', responder: 'suite-operator' } },
    ]) {
      const socket = await authenticated();
      const closed = new Promise<number>((resolve) =>
        socket.once('close', resolve),
      );
      socket.send(JSON.stringify(command));
      expect(await closed).toBe(1008);
    }
    expect(requests).toEqual([]);
  });

  it('returns an explicit unavailable result when the definition service is disabled', async () => {
    vi.stubEnv('SUITE_CONDUCTOR_DEFINITIONS_MODULE', undefined);
    const socket = await authenticated();
    const reply = message(socket);
    socket.send(JSON.stringify({ id: 'definitions', op: 'list_definitions', args: {} }));
    expect(await reply).toMatchObject({ type: 'error', id: 'definitions', code: 'definition_unavailable' });
    expect(requests).toEqual([]);
  });

  it.skipIf(!workflowModule || !runnerBinary)(
    'binds new jobs through Conductor and retains pre-cutover lookup, replay and job IDs',
    async () => {
      const runnerHome = join(home, 'candidate');
      vi.stubEnv('WORKFLOW_RUNNER_HOME', runnerHome);
      const child = spawn(runnerBinary!, ['--home', runnerHome, 'serve'], { stdio: 'ignore' });
      const exited = once(child, 'exit');
      void exited.catch(() => {});
      try {
        await vi.waitFor(async () => {
          expect(await runnerRequest({ op: 'health' })).toMatchObject({ protocol: 1 });
        }, { timeout: 5_000 });
        const workflow = JSON.parse(await readFile(new URL('../../../workflow/ir/examples/verifier.json', import.meta.url), 'utf8'));
        const legacy = { key: 'legacy', workflow, inputs: { title: 'Prior', body: 'A workflow.' }, metadata: {} };
        const socket = await authenticated();
        const send = (on: WebSocket, op: string, args: object) => {
          const reply = message(on);
          on.send(JSON.stringify({ id: op, op, args }));
          return reply;
        };
        const admitted = await send(socket, 'submit', { submission: legacy });
        expect(admitted.result.job.submission.key).toBe(legacy.key);
        const legacyId = admitted.result.job.id;
        expect(await send(socket, 'cancel_key', { key: 'legacy-cancelled' })).toMatchObject({ type: 'result', result: null });
        const followUp = { id: legacyId, key: 'legacy-follow-up', target: { ...legacy, key: 'follow-up-target' } };
        const registered = await send(socket, 'continue', followUp);
        expect(registered).toMatchObject({ type: 'result', result: { id: expect.any(String), key: followUp.key } });

        vi.stubEnv('SUITE_CONDUCTOR_WORKFLOW_MODULE', workflowModule);
        vi.stubEnv('SUITE_CONDUCTOR_WORKFLOW_HOME', join(home, 'operations'));
        expect((await send(socket, 'inspect', { id: legacyId })).result.id).toBe(legacyId);
        expect((await send(socket, 'lookup', { key: legacy.key })).result.id).toBe(legacyId);
        expect(await send(socket, 'adopt_activity_job', { key: 'missing', jobId: legacyId })).toMatchObject({
          type: 'error', code: 'not_found',
        });
        expect(await send(socket, 'adopt_activity_job', { key: legacy.key, jobId: legacyId })).toMatchObject({
          type: 'result', result: { reference: { key: legacy.key, jobId: legacyId } },
        });
        expect((await send(socket, 'submit', { submission: legacy })).result).toMatchObject({
          job: { id: legacyId }, replayed: true,
        });
        expect((await send(socket, 'continue', followUp)).result).toMatchObject({
          id: registered.result.id, key: followUp.key,
        });

        const submission = { ...legacy, key: 'editor', metadata: { origin: 'aixand.workflow-editor' } };
        const accepted = await send(socket, 'submit', { submission });
        expect(accepted).toMatchObject({ type: 'result', result: {
          reference: { key: 'editor', schema: 'aixand.workflow-job-ref/v1', jobId: expect.any(String) },
          job: { submission: { key: 'editor' } },
        } });
        const { jobId } = accepted.result.reference;
        const disconnected = once(socket, 'close');
        socket.close();
        await disconnected;
        const recovered = await authenticated();
        expect((await send(recovered, 'lookup', { key: 'editor' })).result.id).toBe(jobId);
        await vi.waitFor(async () => {
          expect((await send(recovered, 'result', { id: jobId })).result.state).toBe('completed');
        });
        expect((await send(recovered, 'events', { id: jobId })).result.events).toEqual(
          expect.arrayContaining([expect.objectContaining({ job_id: jobId, kind: 'finished' })]),
        );
        if (operationsModule) {
          vi.stubEnv('SUITE_CONDUCTOR_OPERATIONS_MODULE', operationsModule);
          vi.stubEnv('SUITE_CONDUCTOR_OPERATIONS_HOME', join(home, 'activity'));
          const page = await send(recovered, 'activity', { action: 'list', input: { kind: 'workflow' } });
          expect(page.result.operations).toEqual(expect.arrayContaining([
            expect.objectContaining({ key: legacy.key, externalId: legacyId }),
          ]));
          const parent = page.result.operations.find((item: { externalId: string }) => item.externalId === legacyId);
          const relation = parent.links.find(({ target }: { target: { kind: string } }) => target.kind === 'workflow_operation');
          const lineage = await send(recovered, 'activity', {
            action: 'list', input: { kind: 'workflow', related: relation.target, relation: 'parent' },
          });
          expect(lineage.result.operations).toMatchObject([{
            externalId: registered.result.id, intentKey: followUp.key,
            owner: { kind: 'runner_continuation' },
          }]);
          const continuation = lineage.result.operations[0];
          expect(await send(recovered, 'activity', { action: 'result', input: { id: continuation.id } })).toMatchObject({
            type: 'result', result: { result: { id: registered.result.id, parent_id: legacyId, key: followUp.key } },
          });
          const view = page.result.operations.find((item: { key: string }) => item.key === 'editor');
          expect(view).toMatchObject({ id: expect.stringMatching(/^op_/), externalId: jobId });
          expect(await send(recovered, 'activity', { action: 'inspect', input: { id: view.id } })).toMatchObject({
            type: 'result', result: { id: view.id, phase: 'completed', externalId: jobId },
          });
          expect(await send(recovered, 'activity', { action: 'result', input: { id: view.id } })).toMatchObject({
            type: 'result', result: { operation: { id: view.id }, result: { id: jobId, state: 'completed' } },
          });
          expect(await send(recovered, 'activity', { action: 'events', input: { id: view.id } })).toMatchObject({
            type: 'result', result: { events: expect.arrayContaining([expect.objectContaining({ operation: expect.objectContaining({ id: view.id }) })]) },
          });
          expect(await send(recovered, 'activity', { action: 'cancel', input: { id: view.id } })).toMatchObject({
            type: 'error', code: 'unsupported',
          });
        }
        expect(await send(recovered, 'cancel_key', { key: 'not-yet' })).toMatchObject({ type: 'result', result: null });
        expect(await send(recovered, 'submit', { submission: { ...submission, key: 'not-yet' } })).toMatchObject({ type: 'error', code: 'cancelled' });
        expect(await send(recovered, 'submit', { submission: { ...submission, key: 'legacy-cancelled' } })).toMatchObject({ type: 'error', code: 'cancelled' });
        await vi.waitFor(async () => {
          const { jobs } = await runnerRequest<{ jobs: { id: string }[] }>({ op: 'list' });
          expect(jobs).toHaveLength(3);
          expect(jobs).toEqual(expect.arrayContaining([expect.objectContaining({ id: legacyId }), expect.objectContaining({ id: jobId })]));
        });
      } finally {
        child.kill('SIGTERM');
        await exited;
      }
    },
  );

  it.skipIf(!definitionModule || !irCli || !runnerBinary)(
    'publishes scoped revisions and admits the exact artifact through the real Runner',
    async () => {
      const runnerHome = join(home, 'real-runner');
      vi.stubEnv('WORKFLOW_RUNNER_HOME', runnerHome);
      vi.stubEnv('SUITE_CONDUCTOR_DEFINITIONS_MODULE', definitionModule);
      vi.stubEnv('SUITE_CONDUCTOR_DEFINITIONS_HOME', join(home, 'definitions'));
      vi.stubEnv('SUITE_CONDUCTOR_IR_CLI', irCli);
      if (workflowModule) {
        vi.stubEnv('SUITE_CONDUCTOR_WORKFLOW_MODULE', workflowModule);
        vi.stubEnv('SUITE_CONDUCTOR_WORKFLOW_HOME', join(home, 'operations'));
      }
      vi.stubEnv('WORKFLOW_CATALOG_PATHS', '../../workflow/ir/crates/aixand-ir/catalogs/verifier.json');
      vi.stubEnv('WORKFLOW_CWD', process.cwd());
      const child = spawn(runnerBinary!, ['--home', runnerHome, 'serve'], { stdio: 'ignore' });
      const exited = once(child, 'exit');
      void exited.catch(() => {});
      try {
        await vi.waitFor(async () => {
          expect(await runnerRequest({ op: 'health' })).toMatchObject({ service: 'runner' });
        }, { timeout: 5_000 });
        const socket = await authenticated();
        let sequence = 0;
        function request(op: string, args: object) {
          const reply = message(socket);
          socket.send(JSON.stringify({ id: `revision-${sequence++}`, op, args }));
          return reply;
        }
        const source = await readFile(new URL('../../../workflow/ir/examples/verifier.json', import.meta.url), 'utf8');
        const draft = JSON.parse(source);
        const first = await request('publish_definition', { definitionId: 'review', source });
        expect(first.type).toBe('result');
        const reference = first.result.reference;
        const original = await request('resolve_definition', reference);
        expect(original.result.workflow).toEqual(draft);
        const inputs = { title: 'Review', body: 'This workflow is ready.' };
        const submission = { key: 'pinned-review', reference, inputs };
        const foreign = await request('submit_definition', { submission: { ...submission,
          reference: { ...reference, scope: 'unrelated-workspace' },
        } });
        expect(foreign).toMatchObject({ type: 'error', code: 'definition_scope' });
        const missing = await request('submit_definition', { submission: { ...submission,
          reference: { ...reference, digest: '0'.repeat(64) },
        } });
        expect(missing).toMatchObject({ type: 'error', code: 'definition_not_found' });
        expect((await request('lookup', { key: submission.key })).result).toBeNull();

        const admitted = await request('submit_definition', { submission });
        expect(admitted.type).toBe('result');
        const { job } = admitted.result;
        expect(job.submission.workflow).toEqual(JSON.parse(source));
        expect(job.submission.metadata['conductor.definition_ref']).toEqual(reference);

        draft.name = 'review_after_edit';
        draft.body.steps[0].inputs.required_terms.value = ['absent term'];
        const second = await request('publish_definition', { definitionId: 'review', source: JSON.stringify(draft) });
        expect(second.type).toBe('result');
        expect(second.result.reference.digest).not.toBe(reference.digest);
        const listing = await request('list_definitions', { definitionId: 'review' });
        expect(listing.result.revisions).toEqual([first.result, second.result]);
        const replay = await request('submit_definition', { submission });
        expect(replay.result).toMatchObject({ replayed: true, job: { id: job.id } });
        const conflict = await request('submit_definition', { submission: {
          ...submission, reference: second.result.reference,
        } });
        expect(conflict).toMatchObject({ type: 'error', code: 'conflict' });
        const revised = await request('submit_definition', { submission: {
          key: 'revised-review', reference: second.result.reference, inputs,
        } });
        expect(revised.type).toBe('result');
        await vi.waitFor(async () => {
          const result = await request('result', { id: job.id });
          expect(result.result).toMatchObject({ state: 'completed', result: { result: { passed: true } } });
          const changed = await request('result', { id: revised.result.job.id });
          expect(changed.result).toMatchObject({ state: 'completed', result: { result: { passed: false } } });
        }, { timeout: 5_000 });
        const retained = await request('inspect', { id: job.id });
        expect(retained.result.submission.workflow).toEqual(JSON.parse(source));

        if (workflowModule) {
          const revisedReference = second.result.reference;
          const revisedArtifact = await request('resolve_definition', revisedReference);
          const gate = await request('submit', { submission: {
            key: 'human-review', inputs, workflow: {
              schema: 'aixand.workflow-composition-prepared/v3', root: reference, diagnostics: [],
              definitions: [
                { reference: revisedReference, canonical: revisedArtifact.result.canonical, calls: [] },
                { reference, canonical: original.result.canonical, calls: [{
                  id: 'follow', child: revisedReference, results: [],
                  arguments: Object.keys(inputs).map((name) => ({ input: name, value: { source: 'parent_input', name } })),
                  humanWait: { prompt: 'Release the follow-up?', responder: 'suite-operator', timeoutMs: 10_000 },
                }] },
              ],
            },
          } });
          expect(gate, JSON.stringify(gate)).toMatchObject({ type: 'result', result: { job: { id: expect.any(String) } } });
          const id = gate.result.job.id;
          const waitId = await vi.waitFor(async () => {
            const pending = await request('human_waits', { id });
            expect(pending.result.waits[0]?.wait).toMatchObject({ state: 'pending', request: { responder: 'suite-operator' } });
            return pending.result.waits[0].wait.id;
          });
          const response = { id, wait_id: waitId, key: 'suite-approval', decision: 'approve' };
          const approved = await request('answer_human_wait', response);
          expect(approved).toMatchObject({ type: 'result', result: { state: 'approved', answer: { responder: 'suite-operator' } } });
          await vi.waitFor(async () => {
            expect(await request('result', { id })).toMatchObject({ result: { state: 'completed' } });
          });
          expect((await request('answer_human_wait', response)).result).toEqual(approved.result);
        }
      } finally {
        if (child.exitCode === null && child.signalCode === null && child.pid !== undefined) child.kill('SIGTERM');
        if (child.pid !== undefined) await exited;
      }
    },
    20_000,
  );
});
