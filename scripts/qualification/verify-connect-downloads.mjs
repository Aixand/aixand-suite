// Check the final installed application's authenticated downloads against the
// three native Connect artifacts from the same Actions run.
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'

const downloads = {
  'linux-x86_64': 'aixand-connect-managed-linux-x86_64.tar.gz',
  'macos-arm64': 'aixand-connect-managed-macos-arm64.tar.gz',
  'windows-x86_64': 'aixand-connect-managed-windows-x86_64.zip',
}

export async function verifyConnectDownloads(address, cookie) {
  const expected = JSON.parse(await readFile(process.env.SUITE_CONNECT_RECEIPTS, 'utf8'))
  const url = address + '/api/connect/companion/managed'
  const denied = await fetch(url)
  assert.equal(denied.status, 401)
  await denied.body.cancel()
  const options = { headers: { Origin: address, Cookie: cookie }, redirect: 'error' }
  const availability = await fetch(url, options)
  assert.equal(availability.status, 200)
  assert.deepEqual(await availability.json(), {
    available: true, macosArm64: true, windowsX64: true, installers: Object.keys(downloads),
  })
  for (const [target, filename] of Object.entries(downloads)) {
    const response = await fetch(url + '/' + target, options)
    assert.equal(response.status, 200)
    assert.equal(response.headers.get('content-disposition'), 'attachment; filename="' + filename + '"')
    const hash = createHash('sha256')
    for await (const data of response.body) hash.update(data)
    assert.equal(hash.digest('hex'), expected[filename], filename)
  }
  console.log('Verified three authenticated Connect downloads')
}
