import { Injectable, type OnApplicationShutdown } from '@nestjs/common';
import { createHash } from 'node:crypto';
import { delimiter, isAbsolute, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { z } from 'zod';
import { authDatabasePath } from '../auth/config.js';
import { RunnerError } from './runner-client.js';

const definitionId = z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$/);
export const definitionReference = z.strictObject({
  schema: z.literal('aixand.workflow-definition-ref/v1'),
  scope: z.string().regex(/^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$/),
  definitionId,
  digest: z.string().regex(/^[a-f0-9]{64}$/),
});
export const publishDefinition = z.strictObject({ definitionId, source: z.string().min(1) });
export const listDefinitions = z.strictObject({
  definitionId: definitionId.optional(),
  after: z.number().int().nonnegative().optional(),
  limit: z.number().int().min(1).max(100).optional(),
});

type Reference = z.infer<typeof definitionReference>;
export function suiteWorkflowScope() {
  return `suite-workspace:${createHash('sha256').update(authDatabasePath()).digest('hex')}`;
}

type LocalDefinitions = {
  publish(request: z.infer<typeof publishDefinition>): Promise<unknown>;
  resolve(reference: Reference): Promise<{ reference: Reference; workflow: Record<string, unknown> }>;
  list(query: z.infer<typeof listDefinitions>): Promise<unknown>;
  close(): void;
};
type ConductorModule = {
  openLocalWorkflowDefinitions(options: {
    directory: string; scope: string; irCliPath: string; catalogPaths?: string[];
  }): LocalDefinitions;
};

@Injectable()
export class SuiteWorkflowDefinitions implements OnApplicationShutdown {
  private readonly scope = suiteWorkflowScope();
  private opened?: Promise<LocalDefinitions>;

  private async open() {
    const module = process.env.SUITE_CONDUCTOR_DEFINITIONS_MODULE;
    const directory = process.env.SUITE_CONDUCTOR_DEFINITIONS_HOME;
    const irCliPath = process.env.SUITE_CONDUCTOR_IR_CLI;
    if (!module || !directory || !irCliPath || ![module, directory, irCliPath].every(isAbsolute)) {
      throw new RunnerError('Configure Conductor workflow definitions on the Suite host.', 'definition_unavailable');
    }
    const service: ConductorModule = await import(pathToFileURL(module).href);
    const cwd = process.env.WORKFLOW_CWD ?? resolve('../../workflow/ir');
    const configured = process.env.WORKFLOW_CATALOG_PATHS;
    const catalogPaths = configured ? configured.split(delimiter).map((path) => resolve(cwd, path)) : undefined;
    return service.openLocalWorkflowDefinitions({ directory, scope: this.scope, irCliPath, catalogPaths });
  }

  async use<T>(action: (store: LocalDefinitions) => Promise<T>): Promise<T> {
    try {
      this.opened ??= this.open().catch((error: unknown) => {
        this.opened = undefined;
        throw error;
      });
      return await action(await this.opened);
    } catch (error) {
      if (error instanceof RunnerError) throw error;
      if (error instanceof Error && 'code' in error && typeof error.code === 'string' && error.code.startsWith('definition_')) {
        throw new RunnerError(error.message, error.code, 'details' in error ? error.details : undefined);
      }
      throw new RunnerError('Conductor workflow definitions could not complete the request.', 'definition_unavailable');
    }
  }

  async onApplicationShutdown() {
    const store = await this.opened;
    store?.close();
  }
}
