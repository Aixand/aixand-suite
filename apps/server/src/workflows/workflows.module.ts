import { Module } from '@nestjs/common';
import { WorkflowsGateway } from './workflows.gateway.js';
import { WorkflowJobsGateway } from './jobs.gateway.js';
import { SuiteWorkflowDefinitions } from './definitions.js';
import { SuiteWorkflowExecution } from './execution.js';
@Module({ providers: [WorkflowsGateway, WorkflowJobsGateway, SuiteWorkflowDefinitions, SuiteWorkflowExecution] })
export class WorkflowsModule {}
