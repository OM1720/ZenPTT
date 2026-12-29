// Creates the page-wide client and mounts the React UI with page-exit cleanup.
import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { App } from './App'
import { ZenPttClient } from './ZenPttClient'
import './styles.css'
import { loadPreferences } from './preferences'

// The page owns one client; React renders and screen changes never own its lifetime.
const client = new ZenPttClient(window.location.href)
// Read-only automation access to the same queue; it never enables or acknowledges logs.
Object.defineProperty(window, 'zenpttDiagnostics', { configurable: true, value: Object.freeze({
  snapshot: () => client.diagnosticSnapshot(),
}) })
Object.defineProperty(window, 'zenpttDebugTrace', { configurable: true, value: Object.freeze({
  enable: (identity: Parameters<typeof client.setDebugTraceEnabled>[1]) => client.setDebugTraceEnabled(true, identity),
  close: () => client.setDebugTraceEnabled(false),
  status: () => client.debugTraceStatus(),
  snapshot: () => client.debugTraceSnapshot(),
}) })
void client.selectMicrophone(loadPreferences().microphone)
const policy = client.diagnosticPolicy
const startPolicy = () => policy.start()
const resume = () => { if (!document.hidden) policy.refresh() }
const leave = () => { policy.stop(); void client.disconnect() }
startPolicy()
window.addEventListener('pageshow', startPolicy)
window.addEventListener('online', policy.refresh)
document.addEventListener('resume', policy.refresh)
document.addEventListener('visibilitychange', resume)
window.addEventListener('pagehide', leave)
if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    window.removeEventListener('pagehide', leave)
    window.removeEventListener('online', policy.refresh)
    window.removeEventListener('pageshow', startPolicy)
    document.removeEventListener('resume', policy.refresh)
    document.removeEventListener('visibilitychange', resume)
    policy.stop()
    delete (window as Window & { zenpttDiagnostics?: unknown }).zenpttDiagnostics
    delete (window as Window & { zenpttDebugTrace?: unknown }).zenpttDebugTrace
    void client.disconnect()
  })
}
createRoot(document.getElementById('root')!).render(<StrictMode><App client={client} /></StrictMode>)
