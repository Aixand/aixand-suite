import { randomUUID } from 'node:crypto';
import { agentsRequestSchema } from './protocol.js';

describe('scoped Conductor project route', () => {
  const command = {
    name: 'start',
    operationId: 'conductor-start',
    provider: 'codex',
    environmentId: 'test-environment',
  };
  const request = {
    id: randomUUID(),
    op: 'conductor-conversation',
    args: { projectId: randomUUID(), command },
  };

  it('requires a project and a supported typed operation', () => {
    expect(agentsRequestSchema.safeParse(request).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, projectId: '/unregistered/path' },
    }).success).toBe(false);
  });

  it('keeps workspace and companion configuration on the trusted route', () => {
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { ...command, cwd: '../outside' } },
    }).success).toBe(false);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, remote: true, device: 'untrusted-companion' },
    }).success).toBe(false);
    const instructions = { publisher: 'team', package: 'instructions', prompt: 'launch' };
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { ...command, resources: { instructions } } },
    }).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: {
        ...request.args,
        command: { ...command, resources: { instructions: { ...instructions, store: '/another/store' } } },
      },
    }).success).toBe(false);
  });
});

describe('Suite Chat delegation route', () => {
  it('lists worker approvals only by the owning Suite Chat', () => {
    const request = { id: randomUUID(), op: 'chat-delegated-approvals', args: { chatId: randomUUID() } };
    expect(agentsRequestSchema.safeParse(request).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, childChatId: randomUUID() },
    }).success).toBe(false);
  });

  it('accepts a chat ID and keeps parent and launch targets on the server', () => {
    const command = { name: 'assign', operationId: 'assign-once', objective: 'Summarize status', notifyParent: true };
    const request = { id: randomUUID(), op: 'chat-delegation', args: { chatId: randomUUID(), command } };
    expect(agentsRequestSchema.safeParse(request).success).toBe(true);
    for (const field of ['parentConversationId', 'cwd', 'environmentId']) {
      expect(agentsRequestSchema.safeParse({
        ...request, args: { ...request.args, command: { ...command, [field]: 'caller-supplied' } },
      }).success).toBe(false);
    }
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { name: 'notify-parent', assignmentId: randomUUID() } },
    }).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { name: 'sweep-parent-notifications', after: '' } },
    }).success).toBe(false);
    const cancel = { name: 'cancel', operationId: 'cancel-once', assignmentId: randomUUID(), attemptId: randomUUID() };
    expect(agentsRequestSchema.safeParse({ ...request, args: { ...request.args, command: cancel } }).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { ...cancel, turnId: 'caller-supplied' } },
    }).success).toBe(false);
    const reassign = { ...cancel, name: 'reassign', objective: 'Try the replacement task.' };
    expect(agentsRequestSchema.safeParse({ ...request, args: { ...request.args, command: reassign } }).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { ...reassign, environmentId: 'caller-supplied' } },
    }).success).toBe(false);
    const adopt = { ...cancel, name: 'adopt', sourceOperationId: 'original-operation' };
    expect(agentsRequestSchema.safeParse({ ...request, args: { ...request.args, command: adopt } }).success).toBe(true);
    expect(agentsRequestSchema.safeParse({
      ...request, args: { ...request.args, command: { ...adopt, parentConversationId: randomUUID() } },
    }).success).toBe(false);
  });
});
