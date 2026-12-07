// A checkpoint belongs to a single browser tab at a time. A new tab can
// claim an abandoned checkpoint without replaying another active tab's queue.
export class DiagnosticJournal<T extends { collectionId: string; session: string }> {
  private database?: Promise<IDBDatabase>

  private open() {
    return this.database ??= new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open('zenptt-diagnostics', 1)
      request.onupgradeneeded = () => request.result.createObjectStore('sessions', { keyPath: 'session' })
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => { this.database = undefined; reject(request.error) }
    })
  }

  private async run<R>(mode: IDBTransactionMode, operation: (store: IDBObjectStore) => IDBRequest<R>) {
    const database = await this.open()
    return new Promise<R>((resolve, reject) => {
      const transaction = database.transaction('sessions', mode)
      const request = operation(transaction.objectStore('sessions'))
      transaction.oncomplete = () => resolve(request.result)
      transaction.onabort = () => reject(transaction.error)
    })
  }

  save(checkpoint: T) { return this.run('readwrite', store => store.put(checkpoint)) }
  remove(session: string) { return this.run('readwrite', store => store.delete(session)) }

  async claim(collectionId: string, session: string, valid: () => boolean) {
    const candidates = await this.run<IDBValidKey[]>('readonly', store => store.getAllKeys())
    for (const candidate of [...candidates, session]) {
      if (!valid()) return
      const key = String(candidate)
      const owned = await new Promise<{ checkpoint?: T; release: () => void } | undefined>((resolve, reject) => {
        void navigator.locks.request('zenptt-diagnostics-' + key, { ifAvailable: true }, async lock => {
          if (!lock || !valid()) { resolve(undefined); return }
          const checkpoint = await this.run<T | undefined>('readonly', store => store.get(key))
          if (checkpoint && checkpoint.collectionId !== collectionId) {
            await this.remove(key)
            resolve(undefined)
            return
          }
          if (!checkpoint && key !== session || !valid()) { resolve(undefined); return }
          await new Promise<void>(release => resolve({ checkpoint, release }))
        }).catch(reject)
      })
      if (owned) return owned
    }
  }

  async clearClosed(collectionId?: string) {
    const keys = await this.run<IDBValidKey[]>('readonly', store => store.getAllKeys())
    await Promise.all(keys.map(id => navigator.locks.request('zenptt-diagnostics-' + id, { ifAvailable: true }, async lock => {
      if (!lock) return
      const checkpoint = await this.run<T | undefined>('readonly', store => store.get(id))
      if (checkpoint && (collectionId === undefined || checkpoint.collectionId !== collectionId)) await this.remove(String(id))
    })))
  }
}
