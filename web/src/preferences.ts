// Validates and persists the browser's channel draft, history, and microphone choice.
import { ECHO_CHANNEL, normalizeChannel } from './protocol'

export const PREFERENCES_KEY = 'zenptt.web.preferences.v1'
const ORDINARY_HISTORY_LIMIT = 4
const MAX_PREFERENCES_CHARS = 8192
const MAX_MICROPHONE_ID_CHARS = 512
export interface Preferences { channel: string; history: string[]; microphone: string }
const defaults = (): Preferences => ({ channel: '', history: [ECHO_CHANNEL], microphone: '' })

export function loadPreferences(storage?: Pick<Storage, 'getItem'>): Preferences {
  try {
    const raw = (storage ?? localStorage).getItem(PREFERENCES_KEY)
    if (!raw || raw.length > MAX_PREFERENCES_CHARS) return defaults()
    const value = JSON.parse(raw) as Partial<Preferences>
    const history: string[] = []
    if (Array.isArray(value.history)) for (const item of value.history.slice(0, ORDINARY_HISTORY_LIMIT + 1)) {
      try { const channel = normalizeChannel(item); if (channel !== ECHO_CHANNEL && !history.includes(channel)) history.push(channel) } catch { /* Ignore invalid saved entries. */ }
    }
    let channel = ''
    try { channel = normalizeChannel(value.channel ?? '') } catch { /* Keep an empty draft. */ }
    return { channel, history: [...history.slice(0, ORDINARY_HISTORY_LIMIT), ECHO_CHANNEL],
      microphone: typeof value.microphone === 'string' && value.microphone.length <= MAX_MICROPHONE_ID_CHARS ? value.microphone : '' }
  } catch { return defaults() }
}

export function savePreferences(value: Preferences, storage?: Pick<Storage, 'setItem'>): boolean {
  try { (storage ?? localStorage).setItem(PREFERENCES_KEY, JSON.stringify(value)); return true } catch { return false }
}

export function rememberChannel(value: Preferences, channel: string): Preferences {
  return { ...value, channel, history: [
    ...[channel, ...value.history].filter((item, index, all) => item !== ECHO_CHANNEL && all.indexOf(item) === index).slice(0, ORDINARY_HISTORY_LIMIT), ECHO_CHANNEL,
  ] }
}
