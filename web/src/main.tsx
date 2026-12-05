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
const leave = () => { client.setDiagnosticsEnabled(false); void client.disconnect() }
window.addEventListener('pagehide', leave)
if (import.meta.hot) {
  import.meta.hot.dispose(() => {
    window.removeEventListener('pagehide', leave)
    client.setDiagnosticsEnabled(false)
    delete (window as Window & { zenpttDiagnostics?: unknown }).zenpttDiagnostics
    delete (window as Window & { zenpttDebugTrace?: unknown }).zenpttDebugTrace
    void client.disconnect()
  })
}
createRoot(document.getElementById('root')!).render(<StrictMode><App client={client} /></StrictMode>)
