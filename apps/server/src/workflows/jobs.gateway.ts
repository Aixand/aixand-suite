import { Inject, OnApplicationShutdown } from '@nestjs/common';
import { OnGatewayConnection, WebSocketGateway } from '@nestjs/websockets';
import type { IncomingMessage } from 'node:http';
import { isAbsolute } from 'node:path';
import { pathToFileURL } from 'node:url';
import { WebSocket } from 'ws';
import { z } from 'zod';
import { AuthService } from '../auth/auth.service.js';
import { RunnerError, runnerRequest } from './runner-client.js';
import { agentContextSchema } from '../agents/protocol.js';
import { definitionReference, listDefinitions, publishDefinition, SuiteWorkflowDefinitions, suiteWorkflowScope } from './definitions.js';
import { SuiteWorkflowExecution } from './execution.js';

const id = z.string().min(1).max(100);
const job = z.object({ id }).strict();
const page = job.extend({
  after: z.number().int().nonnegative().default(0),
  limit: z.number().int().min(1).max(500).default(100),
});
const submissionFields = z.object({ key: z.string().trim().min(1).max(256),
  inputs: z.record(z.string(), z.unknown()).default({}),
  metadata: z.record(z.string(), z.unknown()).default({}).refine(
    (value) => value.agent_context === undefined || agentContextSchema.safeParse(value.agent_context).success,
  ) });
const submissionSchema = submissionFields.extend({ workflow: z.record(z.string(), z.unknown()) }).strict();
const referenceSubmission = submissionFields.extend({ reference: definitionReference }).strict();
const activityRequest = z.strictObject({
  action: z.enum(['list', 'inspect', 'result', 'events', 'follow', 'owner-events', 'wait', 'controls', 'cancel']),
  input: z.record(z.string(), z.unknown()).default({}),
});
const command = z.discriminatedUnion('op', [
  z
    .object({
      id,
      op: z.literal('health'),
      args: z.object({}).strict().default({}),
    })
    .strict(),
  z.object({ id, op: z.literal('publish_definition'), args: publishDefinition }).strict(),
  z.object({ id, op: z.literal('resolve_definition'), args: definitionReference }).strict(),
  z.object({ id, op: z.literal('list_definitions'), args: listDefinitions }).strict(),
  z.object({ id, op: z.literal('activity'), args: activityRequest }).strict(),
  z.object({ id, op: z.literal('adopt_activity_job'), args: z.strictObject({
    key: z.string().min(1).max(256), jobId: id,
  }) }).strict(),
  z.object({ id, op: z.literal('submit_definition'), args: z.strictObject({ submission: referenceSubmission }) }).strict(),
  z
    .object({
      id,
      op: z.literal('submit'),
      args: z
        .object({
          submission: submissionSchema,
        })
        .strict(),
    })
    .strict(),
  z.object({ id, op: z.literal('events'), args: page }).strict(),
  z.object({ id, op: z.literal('human_waits'), args: page }).strict(),
  z.object({ id, op: z.literal('answer_human_wait'), args: job.extend({
    wait_id: id, key: z.string().min(1).max(128), decision: z.enum(['approve', 'reject']),
    comment: z.string().max(2000).optional(),
  }).strict() }).strict(),
  ...(['result', 'cancel', 'resume', 'plan', 'hold', 'release', 'continuations', 'cancel_continuation', 'inspect'] as const).map((op) =>
    z.object({ id, op: z.literal(op), args: job }).strict(),
  ),
  z.object({ id, op: z.literal('amend'), args: job.extend({ key: z.string().min(1).max(256),
    expected_revision: z.number().int().min(1), workflow: z.record(z.string(), z.unknown()),
    authoring: z.record(z.string(), z.unknown()).optional() }).strict() }).strict(),
  z.object({ id, op: z.literal('continue'), args: job.extend({ key: z.string().min(1).max(256),
    target: submissionSchema, input_map: z.record(z.string(), z.string().max(2000)).default({}) }).strict() }).strict(),
  z.object({ id, op: z.literal('lookup'), args: z.object({ key: z.string().min(1).max(256) }).strict() }).strict(),
  z.object({ id, op: z.literal('cancel_key'), args: z.object({ key: z.string().min(1).max(256) }).strict() }).strict(),
  z.object({ id, op: z.literal('list'), args: z.object({ after: z.number().int().nonnegative().default(0),
    limit: z.number().int().min(1).max(500).default(100) }).strict() }).strict(),
  z.object({ id, op: z.literal('runs'), args: z.object({ offset: z.number().int().nonnegative().default(0),
    limit: z.number().int().min(1).max(500).default(100) }).strict() }).strict(),
  z.object({ id, op: z.literal('enable_edits'), args: job.extend({ key: z.string().min(1).max(256),
    authoring: z.record(z.string(), z.unknown()).optional(), groups: z.record(z.string(), z.array(z.string())).optional(),
    identities: z.record(z.string(), z.string()).optional() }).strict() }).strict(),
]);
type JobCommand = z.infer<typeof command>;

@WebSocketGateway({
  path: '/api/workflow-jobs/ws',
  maxPayload: 4 * 1024 * 1024,
  perMessageDeflate: false,
})
export class WorkflowJobsGateway
  implements OnGatewayConnection, OnApplicationShutdown
{
  private readonly clients = new Set<WebSocket>();
  constructor(
    @Inject(AuthService) private readonly auth: AuthService,
    @Inject(SuiteWorkflowDefinitions) private readonly definitions: SuiteWorkflowDefinitions,
    @Inject(SuiteWorkflowExecution) private readonly execution: SuiteWorkflowExecution,
  ) {}

  private async dispatch(command: JobCommand) {
    const { op, args } = command;
    switch (op) {
      case 'activity':
        return this.activity(args);
      case 'adopt_activity_job':
        if (!this.execution.enabled)
          throw new RunnerError('Configure the Conductor workflow route to adopt a job.', 'operation_route_unavailable');
        return this.execution.use((control) => control.adoptRetained(args));
      case 'publish_definition':
        return this.definitions.use((store) => store.publish(args));
      case 'resolve_definition':
        return this.definitions.use((store) => store.resolve(args));
      case 'list_definitions':
        return this.definitions.use((store) => store.list(args));
      case 'submit_definition': {
        const { reference, ...input } = args.submission;
        const resolved = await this.definitions.use((store) => store.resolve(reference));
        return this.submit(withSuiteContext({ ...input, workflow: resolved.workflow }), reference);
      }
      case 'submit':
        return this.submit(withSuiteContext(args.submission));
      default:
        return this.execution.enabled ? this.dispatchControl(command) : this.compatibility(command);
    }
  }

  private async activity({ action, input }: z.infer<typeof activityRequest>) {
    const path = process.env.SUITE_CONDUCTOR_OPERATIONS_MODULE;
    const projectionHome = process.env.SUITE_CONDUCTOR_OPERATIONS_HOME;
    if (!this.execution.enabled || !path || !projectionHome || ![path, projectionHome].every(isAbsolute)) {
      throw new RunnerError('Configure the Conductor operation activity route on the Suite host.', 'operation_route_unavailable');
    }
    if (action === 'cancel' && process.env.SUITE_CONDUCTOR_OPERATION_CONTROLS !== '1') {
      throw new RunnerError('Cancellation is unavailable on this operation activity route.', 'unsupported');
    }
    return this.execution.use(async (workflow) => {
      const conductor: {
        executeSuiteOperationRequest(
          options: { scope: string; projectionHome: string; workflow: typeof workflow },
          action: string, input: unknown,
        ): Promise<unknown>;
      } = await import(pathToFileURL(path).href);
      return conductor.executeSuiteOperationRequest({ scope: suiteWorkflowScope(), projectionHome, workflow }, action, input);
    });
  }

  private async submit(submission: z.infer<typeof submissionSchema>, reference?: z.infer<typeof definitionReference>) {
    return this.execution.enabled
      ? this.execution.use(async (control) => {
          if (!reference) return control.submit(submission);
          const { workflow: _workflow, ...input } = submission;
          return control.submit({ ...input, reference });
        })
      : this.legacySubmit(submission, reference);
  }

  private legacySubmit(submission: z.infer<typeof submissionSchema>, reference?: z.infer<typeof definitionReference>) {
    return runnerRequest({ op: 'submit', submission: reference ? {
      ...submission, metadata: { ...submission.metadata, 'conductor.definition_ref': reference },
    } : submission });
  }

  private compatibility({ op, args }: z.infer<typeof command>) {
    if (op === 'human_waits' || op === 'answer_human_wait') {
      throw new RunnerError('Workflow approvals require a scoped Conductor job.', 'not_found');
    }
    if (op === 'continue') return runnerRequest({ op, ...args, target: withSuiteContext(args.target) });
    return runnerRequest({ op, ...args });
  }

  private async dispatchControl(command: JobCommand) {
    const { op, args } = command;
    return this.execution.use(async (control) => {
      if (op === 'health') return control.health();
      if (op === 'lookup' || op === 'cancel_key') {
        const retained = await control.lookup(args.key);
        if (op === 'lookup') return retained ? retained.job : runnerRequest({ op, ...args });
        if (!retained && await runnerRequest({ op: 'lookup', key: args.key })) return runnerRequest({ op, ...args });
        return (await control.cancel(args.key)).job;
      }
      if (!('id' in args) || op === 'cancel_continuation') return this.compatibility(command);
      let reference = control.referenceForId(args.id);
      if (!reference) {
        const job = await runnerRequest<{ submission: { key: string } }>({ op: 'inspect', id: args.id });
        const ownerKey = job.submission.key;
        reference = control.referenceForOwnerKey(ownerKey);
        if (!reference) return op === 'inspect' ? job : this.compatibility(command);
        if (!reference.jobId) {
          await control.lookup(reference.key);
          reference = control.referenceForId(args.id);
        }
        if (reference?.jobId !== args.id) throw new RunnerError('Unknown workflow job.', 'not_found');
      }
      const key = reference.key;
      switch (op) {
        case 'inspect': return (await control.inspect(key))?.job ?? null;
        case 'events': return control.events(key, { after: args.after, limit: args.limit });
        case 'human_waits': return control.humanWaits(key, { after: args.after, limit: args.limit });
        case 'answer_human_wait': {
          const { id: _id, wait_id, ...response } = args;
          return control.answerHumanWait(key, wait_id, response);
        }
        case 'result': return control.result(key);
        case 'cancel': return (await control.cancel(key)).job;
        case 'plan': return control.plan(key);
        case 'hold': return control.hold(key);
        case 'release': return control.release(key);
        case 'resume': return control.resume(key);
        case 'continuations': return control.continuations(key);
        case 'amend': {
          const { id: _id, ...patch } = args;
          return control.amend(key, patch);
        }
        case 'enable_edits': {
          const { id: _id, ...adoption } = args;
          return control.enableEdits(key, adoption);
        }
        case 'continue':
          return (await control.continue(key, {
            key: args.key, target: withSuiteContext(args.target), input_map: args.input_map,
          })).continuation;
        default: return this.compatibility(command);
      }
    });
  }
  handleConnection(socket: WebSocket, request: IncomingMessage) {
    if (!this.auth.authorizeSocket(socket, request)) return;
    if (this.clients.size >= 8) {
      socket.close(1013, 'Workflow connection limit reached');
      return;
    }
    this.clients.add(socket);
    let alive = true;
    const pending = new Set<string>();
    const send = (message: unknown) => {
      if (socket.readyState !== WebSocket.OPEN || !this.auth.canSend(socket))
        return;
      if (socket.bufferedAmount > 2 * 1024 * 1024) {
        socket.close(1013, 'Workflow client is too slow');
        return;
      }
      socket.send(JSON.stringify(message));
    };
    const heartbeat = setInterval(() => {
      if (!alive) {
        socket.terminate();
        return;
      }
      alive = false;
      socket.ping();
    }, 15_000);
    socket.on('pong', () => {
      alive = true;
    });
    socket.on('error', () => socket.terminate());
    socket.on('close', () => {
      clearInterval(heartbeat);
      this.clients.delete(socket);
      // Durable jobs keep running when their browser disconnects.
    });
    this.auth.onMessage(socket, (raw, binary) => {
      let value: unknown;
      try {
        if (binary) throw new Error();
        value = JSON.parse(raw.toString());
      } catch {
        socket.close(1008, 'Expected JSON');
        return;
      }
      const parsed = command.safeParse(value);
      if (!parsed.success) {
        socket.close(1008, 'Invalid Runner request');
        return;
      }
      const { id: requestId } = parsed.data;
      if (pending.size >= 32 || pending.has(requestId)) {
        socket.close(1008, 'Too many requests or duplicate request ID');
        return;
      }
      pending.add(requestId);
      void this.dispatch(parsed.data)
        .then(
          (result) => send({ type: 'result', id: requestId, result }),
          (error: unknown) =>
            send({
              type: 'error',
              id: requestId,
              message:
                error instanceof Error
                  ? error.message
                  : 'Runner request failed',
              code:
                error instanceof RunnerError ? error.code : 'runner_connection',
              details: error instanceof RunnerError ? error.details : undefined,
            }),
        )
        .finally(() => pending.delete(requestId));
    });
    send({ type: 'ready' });
  }
  onApplicationShutdown() {
    for (const socket of this.clients)
      socket.close(1001, 'Server is shutting down');
  }
}

function withSuiteContext(submission: z.infer<typeof submissionSchema>) {
  const inherited = agentContextSchema.parse(submission.metadata.agent_context ?? {});
  const { workflow } = submission;
  const definition = typeof workflow.workflow === 'object' && workflow.workflow !== null
    ? workflow.workflow as Record<string, unknown> : workflow;
  const labels: Record<string, string> = { app: 'aixand-suite', feature: 'workflow', ...inherited.labels };
  if (typeof definition.name === 'string' && Buffer.byteLength(definition.name) <= 256 && !/\p{Cc}/u.test(definition.name)) {
    labels['workflow.name'] ??= definition.name;
  }
  return { ...submission, metadata: { ...submission.metadata, agent_context: {
    labels,
    metadata: { 'suite.submission_key': submission.key, ...inherited.metadata },
  } } };
}
