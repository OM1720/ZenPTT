/* Exposes fixed-frame libopus encoding and decoding to the browser WASM worklet. */
#include <opus.h>

enum {
    FRAME_DURATION_MS = 20,
    CAPTURE_HZ = 16000,
    PLAYBACK_HZ = 48000,
    CHANNELS = 1,
    TARGET_BITRATE = 16000,
    INPUT_SAMPLES = CAPTURE_HZ * FRAME_DURATION_MS / 1000,
    OUTPUT_SAMPLES = PLAYBACK_HZ * FRAME_DURATION_MS / 1000,
    MAX_PACKET_BYTES = 1275
};

/* Fixed buffers and resettable codec instances avoid allocation per audio frame. */
static OpusEncoder *encoder;
static OpusDecoder *decoder;
static float input[INPUT_SAMPLES];
static float output[OUTPUT_SAMPLES];
static unsigned char packet[MAX_PACKET_BYTES];

int zen_init(void) {
    int error;
    encoder = opus_encoder_create(CAPTURE_HZ, CHANNELS, OPUS_APPLICATION_VOIP, &error);
    if (!encoder || error) return -1;
    decoder = opus_decoder_create(PLAYBACK_HZ, CHANNELS, &error);
    if (!decoder || error) return -1;
    if (opus_encoder_ctl(encoder, OPUS_SET_BITRATE(TARGET_BITRATE)) ||
        opus_encoder_ctl(encoder, OPUS_SET_VBR(1)) ||
        opus_encoder_ctl(encoder, OPUS_SET_VBR_CONSTRAINT(1)) ||
        opus_encoder_ctl(encoder, OPUS_SET_DTX(0)) ||
        opus_encoder_ctl(encoder, OPUS_SET_SIGNAL(OPUS_SIGNAL_VOICE))) return -1;
    return 0;
}
float *zen_input(void) { return input; }
float *zen_output(void) { return output; }
unsigned char *zen_packet(void) { return packet; }
int zen_encoder_reset(void) { return opus_encoder_ctl(encoder, OPUS_RESET_STATE); }
int zen_decoder_reset(void) { return opus_decoder_ctl(decoder, OPUS_RESET_STATE); }
int zen_encode(void) { return opus_encode_float(encoder, input, INPUT_SAMPLES, packet, MAX_PACKET_BYTES); }
int zen_decode(int size) {
    if (size < 0 || size > MAX_PACKET_BYTES) return OPUS_BAD_ARG;
    if (size && (opus_packet_get_nb_channels(packet) != CHANNELS ||
        opus_packet_get_nb_samples(packet, size, PLAYBACK_HZ) != OUTPUT_SAMPLES)) return OPUS_INVALID_PACKET;
    return opus_decode_float(decoder, size ? packet : 0, size, output, OUTPUT_SAMPLES, 0);
}
