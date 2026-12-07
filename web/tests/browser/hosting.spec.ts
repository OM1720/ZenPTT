// Checks the production Caddy-served web build, response policies, MIME types, and asset identity.
import { attachDiagnosticSnapshot } from '../diagnosticSnapshot'
import { expect, test } from '@playwright/test'
import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const dist = process.env.ZENPTT_TEST_WEB_DIST ?? fileURLToPath(new URL('../../dist/', import.meta.url))

test('production Caddy serves the web build with scoped CSP, MIME types and caching', async ({ page, request }) => {
  test.skip(!process.env.ZENPTT_WEB_HOSTING, 'Requires production files through Caddy')
  const home = await request.get('/')
  expect(home.status()).toBe(200)
  expect(home.headers()['content-security-policy']).toContain('wasm-unsafe-eval')
  expect(home.headers()['cache-control']).toBe('no-cache')
  const redirect = await request.get('/web', { maxRedirects: 0 })
  expect(redirect.status()).toBe(308)
  expect(redirect.headers().location).toBe('/web/')
  const html = await request.get('/web/')
  expect(html.status()).toBe(200)
  const htmlText = await html.text()
  expect(await home.text()).toBe(htmlText)
  const links = await page.evaluate(source => {
    const document = new DOMParser().parseFromString(source, 'text/html')
    return ['manifest', 'apple-touch-icon'].map(rel => document.querySelector(`link[rel~="${rel}"]`)?.getAttribute('href'))
  }, htmlText)
  function assetUrl(href: unknown, base: string) {
    expect(href).toEqual(expect.any(String))
    expect(href).not.toBe('')
    const url = new URL(href as string, base)
    expect(url.origin).toBe(new URL(base).origin)
    expect(url.pathname).toMatch(/^\/web\//)
    return url
  }
  expect(html.headers()['cache-control']).toBe('no-cache')
  const policy = html.headers()['content-security-policy']!
  expect(policy).toContain("script-src 'self' 'wasm-unsafe-eval'")
  expect(policy).toContain("connect-src 'self'")
  expect(policy).toContain("style-src 'self'")
  expect(policy).toContain("manifest-src 'self'")
  expect(policy).toContain("img-src 'self'")
  expect(policy).not.toContain("'unsafe-inline'")
  expect(policy).not.toContain("'unsafe-eval'")
  const manifestUrl = assetUrl(links[0], html.url())
  const manifestResponse = await request.get(manifestUrl.href)
  expect(manifestResponse.status()).toBe(200)
  expect(manifestResponse.headers()['content-type']).toContain('application/manifest+json')
  expect(manifestResponse.headers()['cache-control']).toBe('no-cache')
  const manifest = await manifestResponse.json()
  const stagedManifest = JSON.parse(readFileSync(resolve(dist, 'manifest.webmanifest'), 'utf8'))
  expect(manifest).toEqual(stagedManifest)
  expect(manifest).toMatchObject({ name: 'ZenPTT', display: 'standalone' })
  expect(manifest.icons.length).toBeGreaterThan(0)
  const appleIcon = assetUrl(links[1], html.url())
  expect(appleIcon.pathname).toBe('/web/icons/apple-touch-icon.png')
  const icons: { url: URL; sizes?: string }[] = [{ url: appleIcon }]
  for (const icon of manifest.icons) {
    expect(icon.type).toBe('image/png')
    expect(icon.sizes).toEqual(expect.any(String))
    icons.push({ url: assetUrl(icon.src, manifestUrl.href), sizes: icon.sizes })
  }
  for (const { url, sizes } of icons) {
    const response = await request.get(url.href)
    const body = await response.body()
    expect(response.status(), url.href).toBe(200)
    expect(response.headers()['content-type']).toBe('image/png')
    expect(response.headers()['cache-control']).toBe('no-cache')
    expect(body.subarray(1, 4).toString()).toBe('PNG')
    const staged = resolve(dist, url.pathname.slice('/web/'.length))
    expect(body).toEqual(readFileSync(staged))
    const width = body.readUInt32BE(16), height = body.readUInt32BE(20)
    expect(width).toBeGreaterThan(0)
    expect(height).toBe(width)
    if (sizes !== undefined) expect(sizes.split(/\s+/)).toContain(`${width}x${height}`)
  }
  const violations: string[] = [], failures: string[] = []
  page.on('console', message => { if (message.type() === 'error' && message.text().includes('Content Security Policy')) violations.push(message.text()) })
  page.on('pageerror', error => failures.push(error.message))
  const assets = [...htmlText.matchAll(/(?:src|href)="(\/web\/assets\/[^" ]+)"/g)].map(match => match[1]!)
  expect(assets.length).toBeGreaterThanOrEqual(2)
  // The entry module references both the worklet and the WASM codec.
  const entry = await request.get(assets.find(path => path.endsWith('.js'))!)
  const bundled = [...(await entry.text()).matchAll(/\/web\/assets\/[A-Za-z0-9_-]+\.(?:js|wasm)/g)].map(match => match[0])
  expect(bundled.some(path => path.endsWith('.wasm'))).toBe(true)
  expect(bundled.some(path => path.includes('processor-'))).toBe(true)
  for (const asset of new Set([...assets, ...bundled])) {
    const response = await request.get(asset)
    expect(response.status(), asset).toBe(200)
    expect(response.headers()['cache-control']).toBe('public, max-age=31536000, immutable')
    const mime = asset.endsWith('.wasm') ? 'application/wasm' : asset.endsWith('.css') ? 'text/css' : /(?:text|application)\/javascript/
    expect(response.headers()['content-type']).toMatch(mime)
    expect(response.headers()['x-content-type-options']).toBe('nosniff')
    const etag = response.headers().etag
    expect(etag, asset).toBeTruthy()
    const cached = await request.get(asset, { headers: { 'If-None-Match': etag! } })
    expect(cached.status(), asset).toBe(304)
  }
  for (const license of ['OPUS-LICENSE.txt', 'ICONS-LICENSE.txt', 'THIRD-PARTY-NOTICES.txt']) {
    const response = await request.get(`/web/licenses/${license}`)
    expect(response.status()).toBe(200)
    const staged = readFileSync(resolve(dist, 'licenses', license))
    expect(staged.toString('utf8').trim()).not.toBe('')
    expect(await response.body()).toEqual(staged)
  }
  const missing = await request.get('/web/assets/missing-12345678.js')
  expect(missing.status()).toBe(404)
  expect(missing.headers()['cache-control'] ?? '').not.toContain('immutable')
  await page.goto('/')
  await expect(page).toHaveURL(new URL('/', page.url()).href)
  await expect(page.getByRole('heading', { name: 'ZenPTT' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Connect', exact: true })).toBeVisible()
  const metadata = await request.get('/app/latest')
  expect(metadata.status()).toBe(200)
  const releases = process.env.ZENPTT_WEB_RELEASE_DIRECTORY ?? fileURLToPath(new URL('../../../server/releases/', import.meta.url))
  const release = JSON.parse(readFileSync(resolve(releases, 'release.json'), 'utf8'))
  expect(await metadata.json()).toMatchObject(release)
  const android = page.getByRole('link', { name: `Android app · ${release.version_name}` })
  await expect(android).toHaveAttribute('href', `/app/releases/${release.version_code}/download`)
  const apkDownload = page.waitForEvent('download')
  await android.click()
  const stream = await (await apkDownload).createReadStream()
  const hash = createHash('sha256')
  let size = 0
  for await (const chunk of stream) {
    hash.update(chunk)
    size += chunk.length
  }
  expect(size).toBe(release.size_bytes)
  expect(hash.digest('hex')).toBe(release.sha256)
  await expect(page.getByRole('heading', { name: 'ZenPTT' })).toBeVisible()
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  const diagnostics = page.getByRole('region', { name: 'Diagnostics' })
  await expect(diagnostics.getByRole('status')).toHaveText('Log collection off')
  await expect(diagnostics.getByRole('switch')).toHaveCount(0)
  const diagnosticPolicy = await request.get('/diagnostics/policy')
  expect(diagnosticPolicy.status()).toBe(200)
  expect(diagnosticPolicy.headers()['cache-control']).toBe('no-store')
  expect(await diagnosticPolicy.json()).toMatchObject({ enabled: false })
  expect(violations).toEqual([])
  expect(failures).toEqual([])
})

test.afterEach(async ({ context }, testInfo) => {
  for (const page of context.pages()) await attachDiagnosticSnapshot(page, testInfo)
})
