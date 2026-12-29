// Checks browser Halo state/geometry and quality thresholds against the shared Android visual rules.
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { build } from 'vite'
import postcss from 'postcss'
import { describe, expect, it, vi } from 'vitest'
import { App } from './App'

// Supply the same controlled snapshot to React's server renderer as to the browser.
vi.mock('react', async importOriginal => {
  const react = await importOriginal<typeof import('react')>()
  return { ...react, useSyncExternalStore: <T>(subscribe: (fn: () => void) => () => void, snapshot: () => T) =>
    react.useSyncExternalStore(subscribe, snapshot, snapshot) }
})
import { ZenPttClient } from './ZenPttClient'
import { haloArcs, haloSpec, receiveQuality, uplinkQuality } from './haloSpec'

const state = new ZenPttClient('http://localhost/web/').getState()
describe('Android Halo visual contract', () => {
  it('maps offline, error, transmitting, receiving, and unavailable centers', () => {
    expect(haloSpec(state)).toMatchObject({ ring: false, icon: 'mic', filled: false })
    expect(haloSpec({ ...state, status: 'error' })).toMatchObject({ ring: false, icon: 'alert' })
    expect(haloSpec({ ...state, status: 'connected', ptt: 'transmitting' })).toMatchObject({ ring: true, filled: true, gap: 0 })
    expect(haloSpec({ ...state, status: 'connected', receiving: true })).toMatchObject({ icon: 'volume', filled: false })
    expect(haloSpec({ ...state, status: 'connected', pttError: true })).toMatchObject({ icon: 'micOff', ring: true })
  })
  it('keeps receiving center during reconnect and uses sixteen compensated sectors', () => {
    expect(haloSpec({ ...state, status: 'reconnecting', receiving: true })).toMatchObject({ rotating: true, icon: 'volume', gap: .1 })
    for (const [quality, gap] of [['fair', .25], ['poor', .5]] as const) {
      expect(haloSpec({ ...state, status: 'connected', quality }).gap).toBe(gap)
      const arc = haloArcs(186, gap)
      expect(arc).toHaveLength(16)
      expect(new Set(arc).size).toBe(16)
    }
  })
  it('honors reduced motion for both animations while exposing reconnecting state', async () => {
    const client = new ZenPttClient('http://localhost/web/')
    vi.spyOn(client, 'getState').mockReturnValue({ ...state, status: 'reconnecting', receiving: true })
    const html = renderToStaticMarkup(createElement(App, { client }))
    expect(html).toContain('halo-ring rotating')
    expect(html).toContain('connection pending')
    expect(html).toMatch(/role="status" aria-label="Connection status">Reconnecting…/)
    expect(html).toMatch(/id="audio-notice"[^>]*role="status">Receiving audio\. Reconnecting…/)

    const bundle = await build({ configFile: 'vite.config.ts', logLevel: 'silent', build: { write: false } })
    if (Array.isArray(bundle) || !('output' in bundle)) throw new Error('Expected one Web build')
    const assets = new Map(bundle.output.filter(item => item.type === 'asset').map(item => [item.fileName, item.source]))
    const index = assets.get('index.html')
    if (!index) throw new Error('Missing built index.html')
    const page = new URL('https://example.test/web/')
    const sheets: string[] = []
    for (const [tag] of String(index).matchAll(/<link\b[^>]*>/gi)) {
      if (!/\srel="stylesheet"/i.test(tag)) continue
      const href = /\shref="([^"]+)"/i.exec(tag)?.[1]
      const url = href && new URL(href, page)
      const asset = url && url.href.startsWith(page.href) && assets.get(url.pathname.slice(page.pathname.length))
      if (!asset) throw new Error(`Missing stylesheet linked by index.html: ${href}`)
      sheets.push(String(asset))
    }
    expect(sheets, 'index.html must link a built stylesheet').not.toHaveLength(0)
    const css = postcss.parse(sheets.join('\n'))
    for (const [selector, animation] of [['.halo-ring.rotating', 'rotate'], ['.connection.pending svg', 'blink']] as const) {
      for (const reduced of [false, true]) {
        let effective: string | undefined
        css.walkRules(rule => {
          if (!rule.selectors.includes(selector)) return
          const parent = rule.parent
          if (parent?.type !== 'root' && !(reduced && parent?.type === 'atrule'
            && parent.name === 'media' && /^\(prefers-reduced-motion:\s*reduce\)$/.test(parent.params))) return
          rule.walkDecls('animation', declaration => { effective = declaration.value })
        })
        if (reduced) expect(effective).toBe('none')
        else expect(effective?.split(' ')).toContain(animation)
      }
    }
  })

  it('uses audio loss and ACK age thresholds, independently of RTT', () => {
    expect([499, 500, 999, 1000].map(age => uplinkQuality(age, 5000))).toEqual(['good', 'fair', 'fair', 'poor'])
    expect([0, 1, 3, 4].map(lost => receiveQuality(lost, false))).toEqual(['good', 'fair', 'fair', 'poor'])
    expect(receiveQuality(0, true)).toBe('poor')
    expect(haloSpec({ ...state, status: 'connected', rttMs: 9000 }).gap).toBe(0)
  })
})
