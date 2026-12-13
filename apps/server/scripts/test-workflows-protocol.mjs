// Exercise the actual gateway and Rust bridge with a deterministic local binding.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { randomBytes } from 'node:crypto';
import { readFile, mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { initializeAuthDatabase, AuthStore, tokenHash } from '../dist/auth/store.js';
import { hashPassword } from '../dist/auth/password.js';
import { createServer } from 'node:net';
import { resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { setTimeout as delay } from 'node:timers/promises';
import WebSocket from 'ws';

const root = fileURLToPath(new URL('..', import.meta.url));
const ir = resolve(root, '../../workflow/ir');
const reservation = createServer();
await new Promise((done) => reservation.listen(0, '127.0.0.1', done));
const port = reservation.address().port;
await new Promise((done) => reservation.close(done));
const origin = `http://127.0.0.1:${port}`;
const work = await mkdtemp(resolve(tmpdir(), 'aixand-workflow-auth-'));
const database = resolve(work, 'auth.db');
const token = randomBytes(32).toString('base64url');
initializeAuthDatabase(database);
const auth = new AuthStore(database);
auth.db.prepare("UPDATE workspace_auth SET state='configured', password_hash=?, credential_version=1 WHERE id=1").run(await hashPassword('workflow fixture passphrase 739!'));
const now = Date.now();
auth.db.prepare('INSERT INTO auth_sessions VALUES (?, 1, ?, ?, ?, ?)').run(tokenHash(token), 'workflow-csrf-fixture', now, now, now+3600000);
auth.close();
const child = spawn(process.execPath, ['dist/main.js'], {
  cwd: root,
  env: {
    ...process.env,
    HOST: '127.0.0.1', PORT: String(port), CORS_ORIGINS: origin,
    AIXAND_AUTH_DATABASE: database, AIXAND_AUTH_DEV_HTTP: '1', AIXAND_TRUST_PROXY: '',
    WORKFLOW_BRIDGE_PATH: resolve(root, 'workflow-bridge/target/debug/aixand-workflow-bridge'),
    WORKFLOW_CWD: ir, WORKFLOW_SDK_CONFIG: '', WORKFLOW_CATALOG_PATHS: '',
    WORKFLOW_PYTHON_BIN: '',
  },
  stdio: 'ignore',
});
let socket;
const pending = new Map();
function request(op, args) {
  const id = randomBytes(8).toString('hex');
  return new Promise((done, reject) => {
    const timeout = setTimeout(() => {
      pending.delete(id);
      reject(new Error(`Timed out waiting for ${op}`));
    }, 15000);
    pending.set(id, {
      done: (value) => { clearTimeout(timeout); done(value); },
      reject: (error) => { clearTimeout(timeout); reject(error); },
    });
    socket.send(JSON.stringify({ id, op, args }));
  });
}
try {
  const deadline = Date.now() + 20000;
  while (true) {
    if (child.exitCode !== null) throw new Error('Test server exited during startup');
    const health = await fetch(`${origin}/api/health`).catch(() => null);
    if (health?.ok) {
      assert.equal((await health.json()).service, 'aixand-server');
      break;
    }
    if (Date.now() >= deadline) throw new Error('Test server did not become ready');
    await delay(100);
  }
  socket = new WebSocket(`ws://127.0.0.1:${port}/api/workflows/ws`, { origin, headers: { Cookie: `aixand-dev-session=${token}` } });
  await new Promise((done, reject) => {
    const timeout = setTimeout(() => reject(new Error('Bridge startup timeout')), 15000);
    socket.on('error', (error) => { clearTimeout(timeout); reject(error); });
    socket.on('close', () => {
      clearTimeout(timeout);
      const error = new Error('Workflow connection closed');
      reject(error);
      for (const entry of pending.values()) entry.reject(error);
      pending.clear();
    });
    socket.on('message', (raw) => {
      const message = JSON.parse(raw.toString());
      if (message.type === 'ready') { clearTimeout(timeout); done(); }
      if (message.type === 'fatal') { clearTimeout(timeout); reject(new Error(message.message)); }
      if (message.id && message.type !== 'run-event') {
        pending.get(message.id)?.done(message);
        pending.delete(message.id);
      }
    });
  });
  const catalog = await request('catalogs', {});
  assert.ok(catalog.result.catalogs.some((entry) => entry.package.id === 'aixand'));
  const schema = 'aixand.workflow-authoring/v1';
  const author = async (operation) => {
    const message = await request('author', { schema, operation });
    assert.equal(message.type, 'result');
    assert.equal(message.result.schema, schema);
    assert.equal(message.result.status, 'ok');
    return message.result.result;
  };
  assert.deepEqual((await author({ op: 'catalogs' })).catalogs, catalog.result.catalogs);
  for (const variant of ['hand', 'python', 'branch', 'branch-python']) {
    const legacy = await request('example', { variant });
    const document = (await author({ op: 'example', variant })).document;
    assert.deepEqual(document, legacy.result.document);
    const fixture = JSON.stringify(document);
    const validated = await author({ op: 'validate', source: fixture });
    assert.equal(validated.valid, true);
    assert.deepEqual(validated, (await request('validate', { source: fixture })).result);
  }
  const branch = await readFile(resolve(ir, 'examples/branching/workflow.json'), 'utf8');
  const position = { source: branch, expected: { kind: 'boolean' }, before: 1, sequence: '/body/steps/1/then' };
  const references = await author({ op: 'references', ...position });
  assert.deepEqual(references, (await request('references', position)).result);
  assert.deepEqual(references.map((entry) => entry.label), ['verify_1.result.passed', 'verify_2.result.passed']);
  const compiled = await author({ op: 'compile', language: 'python', filename: 'example.py',
    source: await readFile(resolve(ir, 'examples/branching/workflow.py'), 'utf8') });
  assert.deepEqual(compiled.document, (await author({ op: 'example', variant: 'branch-python' })).document);
  assert.equal(compiled.source_map['/body/steps/1/then/steps/0'].file, 'example.py');
  const unsupported = await request('author', { schema: 'aixand.workflow-authoring/v2', operation: { op: 'catalogs' } });
  assert.equal(unsupported.result.error.code, 'request');
  const source = await readFile(resolve(ir, 'examples/verifier.json'), 'utf8');
  const inputs = JSON.parse(await readFile(resolve(ir, 'examples/verifier-inputs.json'), 'utf8'));
  const result = await request('run', { source, inputs });
  assert.equal(result.type, 'run-result');
  assert.equal(result.outputs.result.passed, true);

  if (process.env.AIXAND_TEST_WORKFLOW_AUTHORING_SDK) {
    const sdk = await import(pathToFileURL(resolve(process.env.AIXAND_TEST_WORKFLOW_AUTHORING_SDK)).href);
    const editor = await import(new URL('../../web/src/workflows/ir.ts', import.meta.url));
    const client = new sdk.WorkflowAuthoring(async (envelope) => (await request('author', envelope)).result);
    const verifier = sdk.findOperation(await client.catalogs(), { id: 'verifier.verify', version: '1.0.0' });
    assert.ok(verifier);

    const workflowInputs = { body: { type: { kind: 'string' } } };
    const base = { ...editor.emptyWorkflow(), name: 'verify_review', inputs: workflowInputs };
    const editorDraft = editor.addOperation(base, verifier);
    const editorStep = editorDraft.body.steps[0];
    editorStep.inputs.document = { kind: 'object', fields: {
      title: { kind: 'literal', value: 'Review' },
      body: { kind: 'ref', source: 'input', name: 'body' },
      labels: { kind: 'array', items: [] },
    } };
    editorDraft.outputs.passed = {
      type: { kind: 'boolean' },
      value: { kind: 'ref', source: 'step', step: editorStep.id, output: 'result', path: ['passed'] },
    };
    const editorExport = (await request('validate', { source: JSON.stringify(editorDraft) })).result;
    assert.equal(editorExport.valid, true);

    const input = sdk.inputReferences(workflowInputs);
    const invoke = sdk.invoke(editorStep.id, verifier, { document: sdk.expression.object({
      title: sdk.expression.literal('Review'), body: input('body'), labels: sdk.expression.array(),
    }) });
    const sdkExport = await client.exportWorkflow({
      ir_version: '0.1', name: 'verify_review', inputs: workflowInputs, body: sdk.sequence(invoke.step),
      outputs: { passed: { type: { kind: 'boolean' }, value: invoke.output('result', 'passed') } },
    });
    assert.equal(sdkExport.valid, true);
    assert.equal(sdkExport.canonical, editorExport.canonical);
    const imported = await client.importWorkflow(editorExport.canonical);
    assert.deepEqual(imported.validation.document, editorDraft);

    for (const exportResult of [editorExport, sdkExport]) {
      const executed = await request('run', { source: exportResult.canonical, inputs: { body: 'workflow review' } });
      assert.equal(executed.type, 'run-result');
      assert.deepEqual(executed.outputs, { passed: true });
    }
    console.log('PASS: SDK and Suite editor produce and execute the same canonical definition.');
  }
  console.log('PASS: authenticated gateway, editor compatibility, versioned authoring, and real Rust workflow execution.');
} finally {
  socket?.close();
  if (child.exitCode === null) {
    const exited = new Promise((done) => child.once('exit', done));
    child.kill('SIGTERM');
    const force = setTimeout(() => child.kill('SIGKILL'), 5000);
    await exited;
    clearTimeout(force);
  }
  await rm(work, { recursive: true, force: true });
}
