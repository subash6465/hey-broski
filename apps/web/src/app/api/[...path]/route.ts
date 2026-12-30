import { NextRequest } from 'next/server'

export const dynamic = 'force-dynamic'

const excludedRequestHeaders = new Set(['connection', 'content-length', 'host'])
const excludedResponseHeaders = new Set(['connection', 'content-encoding', 'content-length', 'transfer-encoding'])
const localHosts = new Set(['localhost', '127.0.0.1', '[::1]'])

function problem(detail: string, status: number) {
  return Response.json({ detail }, { status, headers: { 'Cache-Control': 'no-store' } })
}

async function proxy(request: NextRequest, context: { params: Promise<{ path: string[] }> }) {
  const { path } = await context.params
  const host = request.headers.get('host')?.toLowerCase().replace(/:\d+$/, '') ?? ''
  const webBase = process.env.HEYBROSKI_WEB_BASE_URL
  let configuredHost: string | undefined
  if (webBase) {
    try { configuredHost = new URL(webBase).hostname } catch {
      console.error('invalid_web_base_url')
      return problem('The Hey Broski web address is misconfigured', 503)
    }
  }
  if (!localHosts.has(host) && host !== configuredHost) return problem('Invalid host', 400)
  if (path.some(segment => segment === '.' || segment === '..' || segment.includes('/') || segment.includes('\\'))) {
    return problem('Invalid API path', 400)
  }
  const apiBase = (
    process.env.API_INTERNAL_BASE_URL ||
    process.env.API_BASE_URL ||
    process.env.HEYBROSKI_API_BASE_URL ||
    'http://127.0.0.1:8000'
  ).replace(/\/$/, '')
  const headers = new Headers()
  request.headers.forEach((value, key) => {
    if (!excludedRequestHeaders.has(key.toLowerCase())) headers.set(key, value)
  })

  try {
    const target = new URL(`${apiBase}/api/${path.map(encodeURIComponent).join('/')}`)
    target.search = request.nextUrl.search
    const hasBody = request.method !== 'GET' && request.method !== 'HEAD'
    let body: ArrayBuffer | undefined
    if (hasBody && request.body) {
      const limit = path.length === 1 && path[0] === 'documents' ? 11 * 1024 * 1024 : 256 * 1024
      if (Number(request.headers.get('content-length')) > limit) return problem('Request is too large', 413)
      const reader = request.body.getReader()
      const chunks: Uint8Array[] = []
      let bytes = 0
      try {
        while (true) {
          const { done, value } = await reader.read()
          if (done) break
          bytes += value.byteLength
          if (bytes > limit) {
            await reader.cancel()
            return problem('Request is too large', 413)
          }
          chunks.push(value)
        }
      } finally {
        reader.releaseLock()
      }
      const payload = new Uint8Array(bytes)
      let offset = 0
      for (const chunk of chunks) {
        payload.set(chunk, offset)
        offset += chunk.byteLength
      }
      body = payload.buffer
    }
    const upstream = await fetch(target, {
      method: request.method,
      headers,
      body,
      cache: 'no-store',
      redirect: 'manual',
      // Chat streams may last longer than a non-streaming request on a CPU model.
      signal: path.at(-1) === 'stream' ? request.signal : AbortSignal.timeout(70_000),
    })
    const responseHeaders = new Headers()
    upstream.headers.forEach((value, key) => {
      if (!excludedResponseHeaders.has(key.toLowerCase())) responseHeaders.set(key, value)
    })
    responseHeaders.set('Cache-Control', 'no-store')
    return new Response(upstream.body, {
      status: upstream.status,
      statusText: upstream.statusText,
      headers: responseHeaders,
    })
  } catch {
    console.error('api_proxy_failed', { method: request.method })
    return problem('The Hey Broski API is unavailable', 503)
  }
}

export const GET = proxy
export const POST = proxy
export const PUT = proxy
export const PATCH = proxy
export const DELETE = proxy
