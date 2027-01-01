import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { createServer } from 'node:http'
import { setTimeout as delay } from 'node:timers/promises'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const host = '127.0.0.1'

async function listen(server) {
  server.listen(0, host)
  await once(server, 'listening')
  return server.address().port
}

test('the built proxy streams responses and rejects oversized writes before forwarding', { timeout: 20000 }, async (t) => {
  let finishStream
  let writes = 0
  const upstream = createServer((request, response) => {
    if (request.url === '/api/live') {
      response.end('ready')
      return
    }
    writes++
    if (request.url === '/api/chat/stream') {
      response.writeHead(200, { 'Content-Type': 'application/x-ndjson' })
      response.write('{"type":"first"}\n')
      finishStream = () => response.end('{"type":"last"}\n')
      return
    }
    request.resume()
    request.once('end', () => response.writeHead(201).end())
  })
  const apiPort = await listen(upstream)
  t.after(() => new Promise(resolve => {
    upstream.close(resolve)
    upstream.closeAllConnections()
  }))

  const probe = createServer()
  const port = await listen(probe)
  await new Promise(resolve => probe.close(resolve))
  const base = `http://${host}:${port}`
  const child = spawn(process.execPath, [fileURLToPath(new URL('../.next/standalone/server.js', import.meta.url))], {
    env: {
      ...process.env, HOSTNAME: host, PORT: String(port), NEXT_TELEMETRY_DISABLED: '1',
      API_INTERNAL_BASE_URL: `http://${host}:${apiPort}`, HEYBROSKI_WEB_BASE_URL: base,
    },
    stdio: 'inherit',
  })
  const childExited = once(child, 'exit')
  t.after(async () => {
    child.kill()
    await childExited
  })
  let ready = false
  for (let attempt = 0; attempt < 100 && child.exitCode === null; attempt++) {
    const health = await fetch(base + '/api/live', { signal: AbortSignal.timeout(500) }).catch(() => null)
    if (health?.ok && await health.text() === 'ready') {
      ready = true
      break
    }
    await delay(100)
  }
  assert.ok(ready, 'Build the web app before running the proxy test')

  const stream = await fetch(base + '/api/chat/stream', {
    method: 'POST', body: '{}', signal: AbortSignal.timeout(5000),
  })
  assert.equal(stream.status, 200)
  assert.equal(stream.headers.get('cache-control'), 'no-store')
  const reader = stream.body.pipeThrough(new TextDecoderStream()).getReader()
  let first = ''
  while (!first.includes('\n')) {
    const { done, value } = await reader.read()
    assert.equal(done, false)
    first += value
  }
  assert.equal(first, '{"type":"first"}\n')
  finishStream()
  let last = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    last += value
  }
  assert.equal(last, '{"type":"last"}\n')

  const documentPath = base + '/api/documents'
  const upload = length => fetch(documentPath, {
    method: 'POST',
    body: new Blob([new Uint8Array(length)]),
    signal: AbortSignal.timeout(5000),
  })
  const envelopeLimit = 11 * 1024 * 1024
  assert.equal((await upload(envelopeLimit)).status, 201)
  assert.equal((await upload(envelopeLimit + 1)).status, 413)
  const chunked = new ReadableStream({
    start(controller) {
      for (let i = 0; i < 5; i++) controller.enqueue(new Uint8Array(64 * 1024))
      controller.close()
    },
  })
  const rejected = await fetch(base + '/api/chat', {
    method: 'POST', body: chunked, duplex: 'half', signal: AbortSignal.timeout(5000),
  })
  assert.equal(rejected.status, 413)
  assert.equal(writes, 2)
})
