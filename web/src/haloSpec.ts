// Maps connection, PTT, and audio quality state to Halo visuals and arc geometry.
import type { ClientState } from './ZenPttClient'

const HALO_SECTORS = 16
const SECTOR_ANGLE = 360 / HALO_SECTORS
const HALO_TRANSITION_GAP = 0.10
const HALO_FAIR_GAP = 0.25
const HALO_POOR_GAP = 0.50
const UPLINK_FAIR_AGE_RATIO = 0.10
const UPLINK_POOR_AGE_RATIO = 0.20
const INCOMING_FAIR_MAX_LOSSES = 3
export const HALO_RING_PX = 2
export const HALO_INSET_PX = 4
export const HALO_CORE_INSET_PX = 24

export type Quality = 'good' | 'fair' | 'poor'
export type HaloIcon = 'mic' | 'volume' | 'alert' | 'micOff'
export function haloSpec(state: ClientState) {
  const mode = state.status === 'error' ? 'error' : state.status === 'offline' ? 'offline'
    : state.pttError || (state.remoteTransmitting && !state.receiving) ? 'unavailable'
    : ['connecting', 'reconnecting'].includes(state.status) || ['requesting', 'ending'].includes(state.ptt) ? 'transition'
    : state.ptt === 'transmitting' ? 'transmitting' : state.receiving ? 'receiving' : 'ready'
  const rotating = mode === 'transition'
  const gap = state.quality === 'poor' ? HALO_POOR_GAP : state.quality === 'fair' ? HALO_FAIR_GAP : rotating ? HALO_TRANSITION_GAP : 0
  const icon: HaloIcon = mode === 'error' ? 'alert' : mode === 'unavailable' ? 'micOff'
    : mode === 'receiving' || (mode === 'transition' && state.status === 'reconnecting' && state.receiving) ? 'volume' : 'mic'
  return { mode, rotating, gap, icon, ring: mode !== 'offline' && mode !== 'error', filled: mode === 'transmitting' }
}

// Compensate rounded caps to retain the specified visible white gap in each sector.
export function haloArcs(radius: number, gap: number): string[] {
  const sweep = Math.max(0.1, SECTOR_ANGLE * (1 - gap) - HALO_RING_PX / radius * 180 / Math.PI)
  const center = radius + HALO_INSET_PX
  const point = (angle: number) => `${center + radius * Math.cos(angle * Math.PI / 180)} ${center + radius * Math.sin(angle * Math.PI / 180)}`
  return Array.from({ length: HALO_SECTORS }, (_, i) => {
    const middle = -90 + i * SECTOR_ANGLE
    return `M ${point(middle - sweep / 2)} A ${radius} ${radius} 0 0 1 ${point(middle + sweep / 2)}`
  })
}

export const uplinkQuality = (age: number, horizon: number): Quality => age >= horizon * UPLINK_POOR_AGE_RATIO ? 'poor' : age >= horizon * UPLINK_FAIR_AGE_RATIO ? 'fair' : 'good'
export const receiveQuality = (lost: number, blocked: boolean): Quality => blocked || lost > INCOMING_FAIR_MAX_LOSSES ? 'poor' : lost > 0 ? 'fair' : 'good'
