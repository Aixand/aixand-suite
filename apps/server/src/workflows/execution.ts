import { Inject, Injectable, type OnApplicationShutdown } from '@nestjs/common';
import { isAbsolute } from 'node:path';
import { pathToFileURL } from 'node:url';
import { SuiteWorkflowDefinitions, suiteWorkflowScope } from './definitions.js';
import { RunnerError, runnerSocketPath } from './runner-client.js';

type Definition = Parameters<Parameters<SuiteWorkflowDefinitions['use']>[0]>[0];
type Reference = { key: string; jobId: string | null };
type Submission = { key: string; inputs: object; metadata: object } & (
  { workflow: object } | { reference: object }
);
type Control = {
  health(): Promise<unknown>;
  submit(input: Submission): Promise<unknown>;
  adoptRetained(input: { key: string; jobId: string }): Promise<unknown>;
  lookup(key: string): Promise<{ job: unknown } | null>;
  cancel(key: string): Promise<{ job: unknown }>;
  referenceForId(id: string): Reference | null;
  referenceForOwnerKey(key: string): Reference | null;
  inspect(key: string): Promise<{ job: unknown } | null>;
  events(key: string, page: { after: number; limit: number }): Promise<unknown>;
  result(key: string): Promise<unknown>;
  plan(key: string): Promise<unknown>;
  hold(key: string): Promise<unknown>;
  release(key: string): Promise<unknown>;
  resume(key: string): Promise<unknown>;
  humanWaits(key: string, page: { after: number; limit: number }): Promise<unknown>;
  answerHumanWait(key: string, waitId: string, response: { key: string; decision: 'approve' | 'reject'; comment?: string }): Promise<unknown>;
  amend(key: string, request: { key: string; expected_revision: number; workflow: object; authoring?: object }): Promise<unknown>;
  enableEdits(key: string, request: { key: string; authoring?: object; groups?: Record<string, string[]>; identities?: Record<string, string> }): Promise<unknown>;
  continue(key: string, request: { key: string; target: Submission; input_map: Record<string, string> }): Promise<{ continuation: unknown }>;
  continuations(key: string): Promise<unknown>;
};
type LocalControl = { control: Control; close(): void };
type ConductorModule = {
  openLocalWorkflowControl(options: {
    directory: string;
    scope: string;
    humanResponder?: string;
    route: { id: string; socket: string; preserveSubmissionKeys: true };
    definitions: Pick<Definition, 'resolve'>;
  }): LocalControl;
};

@Injectable()
export class SuiteWorkflowExecution implements OnApplicationShutdown {
  private opened?: Promise<LocalControl>;

  constructor(@Inject(SuiteWorkflowDefinitions) private readonly definitions: SuiteWorkflowDefinitions) {}

  get enabled() {
    return Boolean(process.env.SUITE_CONDUCTOR_WORKFLOW_MODULE);
  }

  async use<T>(action: (control: Control) => Promise<T>): Promise<T> {
    try {
      this.opened ??= this.open().catch((error: unknown) => {
        this.opened = undefined;
        throw error;
      });
      return await action((await this.opened).control);
    } catch (error) {
      if (error instanceof RunnerError) throw error;
      if (error instanceof Error && 'code' in error && typeof error.code === 'string') {
        throw new RunnerError(error.message, error.code, 'details' in error ? error.details : undefined);
      }
      throw new RunnerError('Conductor workflow control is unavailable.', 'runner_route_unavailable');
    }
  }

  private async open() {
    const module = process.env.SUITE_CONDUCTOR_WORKFLOW_MODULE;
    const directory = process.env.SUITE_CONDUCTOR_WORKFLOW_HOME;
    const socket = runnerSocketPath();
    if (!module || !directory || ![module, directory, socket].every(isAbsolute)) {
      throw new RunnerError('Configure the Conductor workflow module and state home on the Suite host.', 'runner_route_unavailable');
    }
    const service: ConductorModule = await import(pathToFileURL(module).href);
    return service.openLocalWorkflowControl({
      directory, scope: suiteWorkflowScope(),
      humanResponder: 'suite-operator',
      route: {
        id: process.env.SUITE_CONDUCTOR_RUNNER_ROUTE ?? 'suite-workflow-runner',
        socket,
        preserveSubmissionKeys: true,
      },
      definitions: { resolve: (reference) => this.definitions.use((store) => store.resolve(reference)) },
    });
  }

  async onApplicationShutdown() {
    const opened = await this.opened?.catch(() => undefined);
    opened?.close();
  }
}
