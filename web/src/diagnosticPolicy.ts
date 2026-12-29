// The page keeps permission to collect only while the server renews it.
const POLL_MS = 20_000
const TIMEOUT_MS = 5_000
const LEASE_MS = 90_000

export class DiagnosticPolicy {
  private running = false
  private request: AbortController | null = null
  private poll?: ReturnType<typeof setInterval>
  private expiry?: ReturnType<typeof setTimeout>
  private confirmedAt: number | null = null

  constructor(private readonly url: string, private readonly apply: (enabled: boolean, collectionId?: string, confirmed?: boolean) => void,
    private readonly now = () => Date.now()) {}

  start() {
    if (this.running) return
    this.running = true
    this.poll = setInterval(this.refresh, POLL_MS)
    this.refresh()
  }

  stop() {
    this.running = false
    clearInterval(this.poll)
    this.request?.abort()
    this.request = null
    this.disable()
  }

  checkExpiry() {
    if (this.confirmedAt === null) return
    const age = this.now() - this.confirmedAt
    if (age < 0 || age >= LEASE_MS) this.disable()
  }

  refresh = () => {
    this.checkExpiry()
    if (this.running && !this.request) void this.read()
  }

  private disable(confirmed = false) {
    clearTimeout(this.expiry)
    this.confirmedAt = null
    this.apply(false, undefined, confirmed)
  }

  private async read() {
    const request = new AbortController()
    this.request = request
    const startedAt = this.now()
    const timeout = setTimeout(() => request.abort(), TIMEOUT_MS)
    try {
      const response = await fetch(this.url, {
        signal: request.signal, cache: 'no-store', credentials: 'omit', redirect: 'error',
      })
      if (!response.ok) return
      const policy: unknown = await response.json()
      const now = this.now()
      if (request.signal.aborted || this.request !== request || now < startedAt || now - startedAt >= TIMEOUT_MS) return
      this.checkExpiry()
      if (typeof policy !== 'object' || policy === null || !('enabled' in policy)) return
      if (policy.enabled === false) this.disable(true)
      if (policy.enabled === true) {
        const collectionId = 'collectionId' in policy ? policy.collectionId : undefined
        if (collectionId !== undefined && (typeof collectionId !== 'string' ||
          !/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(collectionId))) return
        this.confirmedAt = now
        clearTimeout(this.expiry)
        this.expiry = setTimeout(() => this.disable(), LEASE_MS)
        this.apply(true, collectionId, true)
      }
    } catch {
      // An unavailable or incompatible endpoint cannot renew permission.
    } finally {
      clearTimeout(timeout)
      if (this.request === request) this.request = null
    }
  }
}
