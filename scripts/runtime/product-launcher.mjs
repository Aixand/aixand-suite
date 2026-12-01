import { launchComponentWorker } from './component-launcher.mjs'
import { userEnvironment } from './installation-plan.mjs'
import { windows } from './platform.mjs'
import { productUpdateAction } from './product-updates.mjs'

function launchProductWorker(job) {
  if (!windows) return launchComponentWorker(job)
  // The API service uses a workspace-local temp directory. A native product
  // verifier can create deep paths below it, so the external installer uses
  // the Windows user's original temp settings.
  const { TMPDIR, TMP, TEMP } = userEnvironment(job.config.input)
  const config = { ...job.config, input: { ...job.config.input, TMPDIR, TMP, TEMP } }
  return launchComponentWorker({ ...job, config })
}

export function productAction(config, action, input = {}, dependencies = {}) {
  return productUpdateAction(config, action, input, { launchWorker: launchProductWorker, ...dependencies })
}
