import { accessSync, constants, readFileSync } from 'node:fs'
import { createHash } from 'node:crypto'
import { isAbsolute, join } from 'node:path'
import { nodePath } from './platform.mjs'

export function automationFile(base) {
  return join(base, 'config/automation.json')
}

function absolute(value) {
  return typeof value === 'string' && isAbsolute(value) && !value.includes('\0')
}

function fields(value, keys) {
  return value && typeof value === 'object' && !Array.isArray(value) &&
    Object.keys(value).every(key => keys.includes(key))
}

function uuid(value) {
  return typeof value === 'string' && /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)
}

function readOptions(config) {
  if (!config.model.headless || !config.automationEnabled) {
    throw new Error('Configure this Server workspace in config/automation.json to use Automation.')
  }
  let options
  try { options = JSON.parse(readFileSync(automationFile(config.base), 'utf8')) }
  catch (error) { throw new Error('Could not read the workspace Automation configuration.', { cause: error }) }
  if (!fields(options, ['schema', 'irCli', 'workManager']) || options.schema !== 1 || !absolute(options.irCli)) {
    throw new Error('Automation requires a schema 1 configuration with an absolute irCli executable path.')
  }
  const work = options.workManager
  if (work !== undefined && (!fields(work, ['python', 'database', 'workspaceId', 'actorId']) ||
      !absolute(work.python) || !absolute(work.database) || !uuid(work.workspaceId) || !uuid(work.actorId))) {
    throw new Error('Automation workManager requires absolute python and database paths and workspaceId and actorId UUIDs.')
  }
  return options
}

export function automationDefinitions(config, env, options = readOptions(config)) {
  if (!config.conductorRoot) throw new Error('Install the selected Conductor product before starting Automation.')
  return {
    SUITE_CONDUCTOR_DEFINITIONS_MODULE: env.SUITE_CONDUCTOR_DEFINITIONS_MODULE ||
      join(config.conductorRoot, 'packages/workflow/definitions/dist/local.js'),
    SUITE_CONDUCTOR_DEFINITIONS_HOME: env.SUITE_CONDUCTOR_DEFINITIONS_HOME || join(config.base, 'workflow-definitions'),
    SUITE_CONDUCTOR_IR_CLI: env.SUITE_CONDUCTOR_IR_CLI || options.irCli,
  }
}

export function automationCommand(config, group, args, serviceEnv) {
  const options = readOptions(config)
  const work = options.workManager
  if (group === 'work' && !work) throw new Error('Configure workManager for this Server workspace to use Work dispatch.')
  const definitions = automationDefinitions(config, serviceEnv, options)
  try {
    accessSync(definitions.SUITE_CONDUCTOR_IR_CLI, constants.X_OK)
    if (work) accessSync(work.python, constants.X_OK)
  } catch (error) { throw new Error('The configured Automation executable is unavailable.', { cause: error }) }

  const scope = 'suite-workspace:' + createHash('sha256').update(config.env.AIXAND_AUTH_DATABASE).digest('hex')
  const env = {
    ...config.env,
    CONDUCTOR_STATE_DIR: join(config.base, 'conductor-automation'),
    CONDUCTOR_AUTOMATION_SCOPE: scope,
    CONDUCTOR_WORK_SCOPE: scope,
    CONDUCTOR_WORKFLOW_SCOPE: scope,
    CONDUCTOR_WORKFLOW_ROUTE: serviceEnv.SUITE_CONDUCTOR_RUNNER_ROUTE || 'suite-workflow-runner',
    CONDUCTOR_WORKFLOW_DEFINITIONS_HOME: definitions.SUITE_CONDUCTOR_DEFINITIONS_HOME,
    CONDUCTOR_IR_CLI: definitions.SUITE_CONDUCTOR_IR_CLI,
  }
  if (work) Object.assign(env, {
    CONDUCTOR_WORK_MANAGER_PYTHON: work.python,
    CONDUCTOR_WORK_MANAGER_DATABASE: work.database,
    CONDUCTOR_WORK_MANAGER_WORKSPACE: work.workspaceId,
    CONDUCTOR_WORK_MANAGER_ACTOR: work.actorId,
  })
  const name = group === 'work' ? 'work' : 'automation-host'
  return { program: nodePath(config.root), args: [join(config.conductorRoot, 'packages/orchestration', name, 'dist/cli.js'), ...args], env }
}
