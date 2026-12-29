// Defines commands, replies, and the audio interface shared across the worklet boundary.
import type { PlaybackCursor } from '../recovery'
import type { TraceValues } from '../debugTrace'

export interface AudioEvents {
  debug?: (values: TraceValues, cursor?: PlaybackCursor) => void
  debugFailed?: () => void
  transferred?: (cursor: PlaybackCursor) => void
  lost?: (cursor: PlaybackCursor, cause: string) => void
  discontinuity?: () => void
  quality: (lostFrames: number, blocked: boolean) => void
  packet: (requestId: string, packet: Uint8Array, readyAt?: number) => void
  captureStarted?: (requestId: string) => void
  captureEnded: (requestId: string) => void
  captureFailed?: (requestId: string, cause?: 'capture' | 'capacity' | 'encoding' | 'transfer') => void
  captureExpired: (requestId: string) => void
  playback: (active: boolean) => void
  played: (cursor: PlaybackCursor) => void
  error: (message: string) => void
}

export interface ClientAudio {
  setDebugTrace?(segment: string | null): Promise<void>
  prepare(deviceId?: string): Promise<void>
  resumePlayback?(deviceId?: string): Promise<void>
  changeMicrophone(deviceId: string): Promise<void>
  cue(kind: 'free' | 'rejected' | 'interrupted'): void
  startCapture(requestId: string): void
  stopCapture(requestId: string): void
  limitCapture(requestId: string, milliseconds: number | null): void
  startBurst(burstId: string): void
  play(packet: Uint8Array | null, cursor: PlaybackCursor): void
  endBurst(cursor: PlaybackCursor): void
  setQueueLimit(frames: number): void
  dispose(): void
}

export type AudioCommand =
  | { type: 'debug'; segment: string | null }
  | { type: 'capture'; requestId: string }
  | { type: 'capture_ack'; requestId: string; sequence: number }
  | { type: 'stop'; requestId: string }
  | { type: 'capture_limit'; requestId: string; milliseconds: number | null }
  | { type: 'start'; burstId: string }
  | { type: 'frame'; packet: Uint8Array | null; cursor: PlaybackCursor }
  | { type: 'end'; cursor: PlaybackCursor }
  | { type: 'limit'; frames: number }

export type AudioReply = (
  | { type: 'debug'; segment: string; ordinal: number; closed: boolean }
  | { type: 'quality'; lostFrames: number; blocked: boolean }
  | { type: 'ready' }
  | { type: 'capture_started'; requestId: string }
  | { type: 'captured'; requestId: string; samples: Float32Array; captureSequence: number }
  | { type: 'stopped'; requestId: string }
  | { type: 'capture_failed'; requestId: string; reason?: 'capture' | 'capacity' }
  | { type: 'capture_expired'; requestId: string }
  | { type: 'transferred'; cursor: PlaybackCursor; frame: boolean }
  | { type: 'lost'; cursor: PlaybackCursor; frame: boolean; cause: string }
  | { type: 'played'; cursor: PlaybackCursor; frame: boolean }
  | { type: 'playback'; active: boolean }
  | { type: 'error' }
) & { renderFrame?: number; queuedFrames?: number; captureSequence?: number; captureFrames?: number; paddedSamples?: number;
  debug?: { segment: string; ordinal: number; decoded?: number; decoder?: number; capturePending?: number } }
