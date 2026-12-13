import { readFile } from 'node:fs/promises'
import { expect, test } from './fixtures'

test('observes the same job after closing the editor before its acceptance arrives', async ({ page, context }) => {
  test.skip(!process.env.SUITE_CONDUCTOR_WORKFLOW_MODULE, 'Requires the configured Conductor workflow candidate')
  const accepted = Promise.withResolvers<string>()
  const submissions: string[] = []
  await page.routeWebSocket('**/api/workflow-jobs/ws', (browser) => {
    const server = browser.connectToServer()
    const pending = new Set<string>()
    browser.onMessage((data) => {
      const request = JSON.parse(String(data))
      if (request.op === 'submit') {
        pending.add(request.id)
        submissions.push(request.args.submission.key)
      }
      server.send(data)
    })
    server.onMessage((data) => {
      const message = JSON.parse(String(data))
      if (!pending.delete(message.id)) {
        browser.send(data)
      } else if (message.type === 'result') {
        accepted.resolve(message.result.job.id)
      } else {
        accepted.reject(new Error(message.message))
      }
    })
  })
  await page.goto('/#/workflows')
  await page.getByRole('button', { name: 'IR editor', exact: true }).click()
  await expect(page.getByText('Connected to workspace', { exact: true })).toBeVisible()
  const source = await readFile('../../workflow/ir/examples/verifier.json', 'utf-8')
  await page.getByRole('button', { name: 'Import IR', exact: true }).click()
  await page.getByLabel('Workflow IR to import').fill(source)
  await page.getByRole('button', { name: 'Load document', exact: true }).click()
  const panel = page.getByRole('region', { name: 'Workflow execution' })
  await panel.getByLabel('Provide title', { exact: true }).check()
  await panel.getByLabel('Run title', { exact: true }).fill('Architecture')
  await panel.getByLabel('Provide body', { exact: true }).check()
  await panel.getByLabel('Run body', { exact: true }).fill('A workflow invokes versioned operations.')
  await panel.getByRole('button', { name: 'Run Workflow', exact: true }).click()
  const id = await accepted.promise
  expect(submissions).toHaveLength(1)
  await page.close()

  const reopened = await context.newPage()
  const replayedSubmits: string[] = []
  reopened.on('websocket', (socket) => {
    if (socket.url().includes('/api/workflow-jobs/ws')) socket.on('framesent', ({ payload }) => {
      const request = JSON.parse(String(payload))
      if (request.op === 'submit') replayedSubmits.push(request.args.submission.key)
    })
  })
  await reopened.goto('/#/workflows/authoring/ir')
  const resumed = reopened.getByRole('region', { name: 'Workflow execution' })
  await expect(resumed.getByRole('heading', { name: 'Workflow completed' })).toBeVisible()
  await expect(resumed.getByLabel('Runner events').locator('li')).toHaveText([
    'Prepared', 'verify · Running', 'verify · Completed', 'Workflow body completed',
  ])
  expect(replayedSubmits).toEqual([])
  const ownerResult = await reopened.evaluate((id) => new Promise((resolve, reject) => {
    const protocol = location.protocol === 'https:' ? 'wss:' : 'ws:'
    const socket = new WebSocket(`${protocol}//${location.host}/api/workflow-jobs/ws`)
    socket.onerror = reject
    socket.onmessage = ({ data }) => {
      const message = JSON.parse(data)
      if (message.type === 'ready') {
        socket.send(JSON.stringify({ id: 'inspect', op: 'result', args: { id } }))
      } else {
        socket.close()
        if (message.type === 'result') resolve(message.result)
        else reject(new Error(message.message))
      }
    }
  }), id)
  expect(ownerResult).toMatchObject({
    id, state: 'completed', result: JSON.parse((await resumed.getByLabel('Workflow run outputs').textContent())!),
  })
})

test('the editor cancels a submission by key before Runner accepts it', async ({ page }) => {
  test.skip(!process.env.SUITE_CONDUCTOR_WORKFLOW_MODULE, 'Requires the configured Conductor workflow candidate')
  const delayed = Promise.withResolvers<string>()
  const blocked = Promise.withResolvers<string>()
  let cancelledKey: string | undefined
  await page.routeWebSocket('**/api/workflow-jobs/ws', (browser) => {
    const server = browser.connectToServer()
    let retained: { data: string | Buffer; id: string } | undefined
    let cancelId: string | undefined
    browser.onMessage((data) => {
      const request = JSON.parse(String(data))
      if (request.op === 'submit') {
        retained = { data, id: request.id }
        delayed.resolve(request.args.submission.key)
      } else {
        if (request.op === 'cancel_key') {
          cancelId = request.id
          cancelledKey = request.args.key
        }
        server.send(data)
      }
    })
    server.onMessage((data) => {
      const reply = JSON.parse(String(data))
      browser.send(data)
      if (reply.id === cancelId && retained) server.send(retained.data)
      if (retained && reply.id === retained.id) blocked.resolve(reply.code)
    })
  })
  await page.goto('/#/workflows/authoring/ir')
  await expect(page.getByText('Connected to workspace', { exact: true })).toBeVisible()
  const panel = page.getByRole('region', { name: 'Workflow execution' })
  await panel.getByRole('button', { name: 'Run Workflow', exact: true }).click()
  const key = await delayed.promise
  await panel.getByRole('button', { name: 'Cancel run', exact: true }).click()
  await expect(panel.getByRole('alert')).toContainText('Submission cancelled.')
  expect(cancelledKey).toBe(key)
  await expect(blocked.promise).resolves.toBe('cancelled')
})
