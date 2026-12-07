// Combines mouse, keyboard, and accessibility sources into one hold with first-down/last-up edges.
// Page cancellation releases every source; isTyping excludes editable controls from keyboard PTT.
export class PttHold {
  private readonly sources = new Set<string>()
  constructor(private readonly down: (source: string) => boolean, private readonly up: (reason?: string) => void) {}
  press(source: string) {
    if (this.sources.has(source)) return
    this.sources.add(source)
    if (this.sources.size === 1) this.down(source)
  }
  release(source: string) {
    if (this.sources.delete(source) && this.sources.size === 0) this.up()
  }
  cancel(reason = 'system_cancel') { this.sources.clear(); this.up(reason) }
}

export function isTyping(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])') !== null
}
