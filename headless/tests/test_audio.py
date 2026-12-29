# Checks prepared PCM bounds and offline FFmpeg conversion, including invalid MP3 input.
import math
from pathlib import Path
import subprocess

import pytest

from zenptt_headless import audio as audio_module
from zenptt_headless.audio import MAX_PCM_BYTES, load_mp3, load_pcm


@pytest.mark.parametrize(
    "data", [b"", b"x", bytes(MAX_PCM_BYTES + 2)], ids=["empty", "partial-sample", "oversized"]
)
def test_prepared_pcm_rejects_invalid_size(tmp_path: Path, data: bytes) -> None:
    source = tmp_path / "audio.pcm"
    source.write_bytes(data)
    with pytest.raises(ValueError):
        load_pcm(source)


def test_ffmpeg_decodes_stereo_mp3_to_16khz_mono() -> None:
    # 100 ms of 700 Hz, stereo at 44.1 kHz; freeze the encoder output for every executor.
    source = Path(__file__).with_name("fixtures") / "stereo-44100-100ms.mp3"
    audio = load_mp3(source)
    assert audio.sample_rate == 16_000
    assert len(audio.data) == audio.sample_rate * 100 // 1000 * 2  # 100 ms of mono s16le


def test_missing_mp3_is_rejected_before_decoder_launch(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(audio_module.subprocess, "run", lambda *a, **kw: pytest.fail("Decoder started"))
    with pytest.raises(ValueError, match="MP3 file does not exist"):
        load_mp3(tmp_path / "missing.mp3")


def test_ffmpeg_rejects_corrupt_mp3(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad.mp3"
    corrupt.write_bytes(b"not audio")
    with pytest.raises(ValueError, match="FFmpeg rejected the MP3"):
        load_mp3(corrupt)


@pytest.mark.parametrize("size", [0, MAX_PCM_BYTES + 2], ids=["empty", "too-long"])
def test_empty_and_too_long_decoded_audio_are_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    source = tmp_path / "source.mp3"
    source.write_bytes(b"placeholder")
    result = subprocess.CompletedProcess([], 0, bytes(size), b"")
    monkeypatch.setattr(audio_module.subprocess, "run", lambda *args, **kwargs: result)
    with pytest.raises(ValueError):
        load_mp3(source)

@pytest.mark.parametrize("returncode", [0, 1], ids=["decoded-bytes", "decoder-error"])
def test_mp3_adapter_preserves_decoder_contract(tmp_path, monkeypatch, returncode):
    source = tmp_path / "input with spaces.mp3"
    source.write_bytes(b"input")
    pcm = bytes(range(64))

    def run(command, *, capture_output, timeout, check):
        assert command == [
            "ffmpeg", "-v", "error", "-nostdin", "-i", str(source),
            "-t", str(MAX_PCM_BYTES // 32000 + 1), "-f", "s16le",
            "-acodec", "pcm_s16le", "-ac", "1", "-ar", "16000", "pipe:1",
        ]
        assert capture_output is True and check is False
        assert math.isfinite(timeout) and timeout > 0
        return subprocess.CompletedProcess(command, returncode, pcm, b"decoder diagnostics")

    monkeypatch.setattr(audio_module.subprocess, "run", run)
    if returncode:
        with pytest.raises(ValueError, match="FFmpeg rejected the MP3"):
            load_mp3(source)
    else:
        assert load_mp3(source).data == pcm
