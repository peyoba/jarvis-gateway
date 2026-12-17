"""
Audio utilities: PCM to WAV conversion and temporary file helpers.
"""

from __future__ import annotations

import array
import io
import os
import sys
import tempfile
import wave
from contextlib import contextmanager
from typing import Generator

from jarvis_gateway.audio.agc import apply_adaptive_gain

MAX_AUDIO_SECONDS = 120
MAX_PCM_BYTES = MAX_AUDIO_SECONDS * 16000 * 2
MAX_WAV_BYTES = 8 * 1024 * 1024
# 单次 POST 的理论上限（16 kHz/16-bit/单声道裸 PCM 塞满 8 MiB）；超过它必须分段上传。
MAX_UPLOAD_AUDIO_SECONDS = MAX_WAV_BYTES // (16000 * 2)


class AudioLimitError(ValueError):
    """音频声明或解码输出超出资源上限（HTTP 413）。"""


def pcm_to_wav_bytes(
    pcm_data: bytes,
    sample_rate: int = 16000,
    channels: int = 1,
    sample_width: int = 2,
) -> bytes:
    """Pack raw PCM samples into standard RIFF WAV bytes in-memory."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def wav_bytes_to_pcm16(
    data: bytes, sample_rate: int = 16000, max_seconds: int = MAX_AUDIO_SECONDS
) -> bytes:
    """
    Decode a RIFF/WAVE byte string into mono 16-bit PCM at sample_rate.

    ``max_seconds`` 由调用方传入：语音打字/对话用短录音上限，录音豆用长录音上限，
    时长预算属于业务配置，不写死在本模块。

    Never assume a 44-byte header: `say` and other encoders emit LIST/fact chunks,
    so the data chunk can start at byte 4096 or later. Returns b"" on bad input.
    """
    if not data:
        return b""
    if len(data) > MAX_WAV_BYTES:
        raise AudioLimitError("WAV input exceeds 8 MiB")
    try:
        with wave.open(io.BytesIO(data), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.getnframes()
            if channels not in (1, 2) or not 8000 <= rate <= 192000:
                raise AudioLimitError("WAV requires 1–2 channels and an 8–192 kHz sample rate")
            if width != 2:
                return b""
            predicted_bytes = ((frames * sample_rate + rate - 1) // rate) * 2
            if (
                frames > rate * max_seconds
                or predicted_bytes > max_seconds * sample_rate * 2
                or frames * channels * width > MAX_WAV_BYTES
            ):
                raise AudioLimitError(
                    f"decoded audio exceeds {max_seconds} seconds or resource limit"
                )
            raw = wf.readframes(frames)
            if len(raw) != frames * channels * width:
                return b""
    except (wave.Error, EOFError, OSError, ValueError) as exc:
        if isinstance(exc, AudioLimitError):
            raise
        return b""
    if not raw or width != 2:
        return b""

    samples = array.array("h")
    samples.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if sys.byteorder != "little":
        samples.byteswap()
    if channels > 1:
        # 使用 Python 整数求均值，避免 int16 相加溢出；两侧任一声道的语音都保留。
        samples = array.array("h", (
            (samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples), 2)
        ))
    if rate != sample_rate and rate > 0 and len(samples) > 1:
        ratio = sample_rate / float(rate)
        n_out = max(1, int(len(samples) * ratio))
        last = len(samples) - 1
        samples = array.array("h", (samples[min(last, int(i / ratio))] for i in range(n_out)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


@contextmanager
def temporary_wav_file(
    audio_data: bytes,
    apply_gain: bool = True,
    sample_rate: int = 16000,
) -> Generator[str, None, None]:
    """
    Context manager that writes already-decoded PCM samples to a temporary WAV.

    The input contract is deliberately PCM-only.  Container detection belongs to
    the caller's validation boundary; re-sniffing sample bytes here could treat a
    legitimate PCM payload beginning with ``RIFF`` as a nested WAV and bypass the
    caller's container checks.
    Guarantees clean removal on exit.
    """
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = tf.name

    try:
        processed = apply_adaptive_gain(audio_data) if apply_gain else audio_data
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(processed)
        yield wav_path
    finally:
        if os.path.exists(wav_path):
            try:
                os.remove(wav_path)
            except OSError:
                pass
