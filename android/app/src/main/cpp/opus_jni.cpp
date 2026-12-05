// Bridges Kotlin encoder/decoder calls to the pinned mono libopus implementation.
#include <jni.h>
#include <opus.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

namespace {

constexpr int kChannels = 1;
constexpr int kPlaybackSampleRate = 48000;

void throw_illegal_state(JNIEnv* env, const char* operation, int error) {
    char message[128];
    std::snprintf(message, sizeof(message), "%s failed: %s", operation, opus_strerror(error));
    jclass type = env->FindClass("java/lang/IllegalStateException");
    if (type != nullptr) {
        env->ThrowNew(type, message);
    }
}

template <typename T>
T* handle(jlong value) {
    return reinterpret_cast<T*>(static_cast<intptr_t>(value));
}

}  // namespace

extern "C" JNIEXPORT jlong JNICALL
Java_app_zenptt_NativeOpus_encoderCreate(JNIEnv* env, jobject, jint sample_rate) {
    int error = OPUS_OK;
    OpusEncoder* encoder = opus_encoder_create(
        sample_rate,
        kChannels,
        OPUS_APPLICATION_VOIP,
        &error
    );
    if (encoder == nullptr || error != OPUS_OK) {
        throw_illegal_state(env, "opus_encoder_create", error);
        return 0;
    }
    opus_encoder_ctl(encoder, OPUS_SET_DTX(0));
    opus_encoder_ctl(encoder, OPUS_SET_SIGNAL(OPUS_SIGNAL_VOICE));
    return static_cast<jlong>(reinterpret_cast<intptr_t>(encoder));
}

extern "C" JNIEXPORT void JNICALL
Java_app_zenptt_NativeOpus_encoderConfigure(
    JNIEnv* env,
    jobject,
    jlong encoder_handle,
    jint bitrate,
    jboolean constrained_vbr
) {
    OpusEncoder* encoder = handle<OpusEncoder>(encoder_handle);
    if (encoder == nullptr) {
        throw_illegal_state(env, "encoder handle", OPUS_BAD_ARG);
        return;
    }
    int result = opus_encoder_ctl(encoder, OPUS_SET_BITRATE(bitrate));
    if (result == OPUS_OK) result = opus_encoder_ctl(encoder, OPUS_SET_VBR(1));
    if (result == OPUS_OK) {
        result = opus_encoder_ctl(
            encoder,
            OPUS_SET_VBR_CONSTRAINT(constrained_vbr == JNI_TRUE ? 1 : 0)
        );
    }
    if (result != OPUS_OK) throw_illegal_state(env, "opus_encoder_ctl", result);
}

extern "C" JNIEXPORT jbyteArray JNICALL
Java_app_zenptt_NativeOpus_encoderEncode(
    JNIEnv* env,
    jobject,
    jlong encoder_handle,
    jbyteArray pcm_array, jint frame_samples, jint max_packet_bytes
) {
    OpusEncoder* encoder = handle<OpusEncoder>(encoder_handle);
    if (encoder == nullptr || env->GetArrayLength(pcm_array) != frame_samples * 2) {
        throw_illegal_state(env, "opus_encode input", OPUS_BAD_ARG);
        return nullptr;
    }
    std::vector<opus_int16> pcm(frame_samples);
    env->GetByteArrayRegion(
        pcm_array,
        0,
        frame_samples * 2,
        reinterpret_cast<jbyte*>(pcm.data())
    );
    std::vector<unsigned char> packet(max_packet_bytes);
    int size = opus_encode(encoder, pcm.data(), frame_samples, packet.data(), max_packet_bytes);
    if (size < 0) {
        throw_illegal_state(env, "opus_encode", size);
        return nullptr;
    }
    jbyteArray result = env->NewByteArray(size);
    if (result != nullptr) {
        env->SetByteArrayRegion(result, 0, size, reinterpret_cast<const jbyte*>(packet.data()));
    }
    return result;
}

extern "C" JNIEXPORT void JNICALL
Java_app_zenptt_NativeOpus_encoderDestroy(JNIEnv*, jobject, jlong encoder_handle) {
    OpusEncoder* encoder = handle<OpusEncoder>(encoder_handle);
    if (encoder != nullptr) opus_encoder_destroy(encoder);
}

extern "C" JNIEXPORT jlong JNICALL
Java_app_zenptt_NativeOpus_decoderCreate(JNIEnv* env, jobject, jint sample_rate) {
    int error = OPUS_OK;
    OpusDecoder* decoder = opus_decoder_create(sample_rate, kChannels, &error);
    if (decoder == nullptr || error != OPUS_OK) {
        throw_illegal_state(env, "opus_decoder_create", error);
        return 0;
    }
    return static_cast<jlong>(reinterpret_cast<intptr_t>(decoder));
}

extern "C" JNIEXPORT jbyteArray JNICALL
Java_app_zenptt_NativeOpus_decoderDecode(
    JNIEnv* env,
    jobject,
    jlong decoder_handle,
    jbyteArray packet_array, jint frame_samples, jint max_packet_bytes
) {
    OpusDecoder* decoder = handle<OpusDecoder>(decoder_handle);
    if (decoder == nullptr) {
        throw_illegal_state(env, "decoder handle", OPUS_BAD_ARG);
        return nullptr;
    }
    std::vector<unsigned char> packet;
    const unsigned char* data = nullptr;
    int size = 0;
    if (packet_array != nullptr) {
        size = env->GetArrayLength(packet_array);
        if (size <= 0 || size > max_packet_bytes) {
            throw_illegal_state(env, "opus_decode input", OPUS_BAD_ARG);
            return nullptr;
        }
        packet.resize(size);
        env->GetByteArrayRegion(
            packet_array,
            0,
            size,
            reinterpret_cast<jbyte*>(packet.data())
        );
        data = packet.data();
        if (opus_packet_get_nb_samples(data, size, kPlaybackSampleRate) != frame_samples) {
            return nullptr;
        }
    }
    std::vector<opus_int16> pcm(frame_samples);
    int samples = opus_decode(decoder, data, size, pcm.data(), frame_samples, 0);
    if (data != nullptr && samples == OPUS_INVALID_PACKET) return nullptr;
    if (samples < 0) {
        throw_illegal_state(env, "opus_decode", samples);
        return nullptr;
    }
    const int byte_count = samples * static_cast<int>(sizeof(opus_int16));
    jbyteArray result = env->NewByteArray(byte_count);
    if (result != nullptr) {
        env->SetByteArrayRegion(
            result,
            0,
            byte_count,
            reinterpret_cast<const jbyte*>(pcm.data())
        );
    }
    return result;
}

extern "C" JNIEXPORT void JNICALL
Java_app_zenptt_NativeOpus_decoderReset(JNIEnv* env, jobject, jlong decoder_handle) {
    OpusDecoder* decoder = handle<OpusDecoder>(decoder_handle);
    if (decoder == nullptr) {
        throw_illegal_state(env, "decoder handle", OPUS_BAD_ARG);
        return;
    }
    int result = opus_decoder_ctl(decoder, OPUS_RESET_STATE);
    if (result != OPUS_OK) throw_illegal_state(env, "opus_decoder_ctl", result);
}

extern "C" JNIEXPORT void JNICALL
Java_app_zenptt_NativeOpus_decoderDestroy(JNIEnv*, jobject, jlong decoder_handle) {
    OpusDecoder* decoder = handle<OpusDecoder>(decoder_handle);
    if (decoder != nullptr) opus_decoder_destroy(decoder);
}
