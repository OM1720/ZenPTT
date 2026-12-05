// Defines shared browser audio frame, burst, and Opus packet limits.
export const FRAME_DURATION_MS = 20
export const CAPTURE_SAMPLE_RATE = 16_000
export const PLAYBACK_SAMPLE_RATE = 48_000
export const CAPTURE_FRAME_SAMPLES = CAPTURE_SAMPLE_RATE * FRAME_DURATION_MS / 1000
export const PLAYBACK_FRAME_SAMPLES = PLAYBACK_SAMPLE_RATE * FRAME_DURATION_MS / 1000
export const MAX_BURST_FRAMES = 3000
export const MAX_PACKET_BYTES = 1275
