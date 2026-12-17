"""Bounded, private ASR-only gain copies; immutable archived audio stays untouched."""

from __future__ import annotations

import array
import sys
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path

_SAMPLE_RATE = 16000
_MAX_SEGMENT_SECONDS = 120
_MAX_GAIN = 2.8  # Same conservative ceiling as the short-turn AGC.


def _samples(block: bytes) -> array.array:
    samples = array.array("h")
    samples.frombytes(block)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples


@contextmanager
def temporary_recording_wav(path: Path):
    """Use a consistent segment gain, reading at most one second per block.

    The worker must perform its silence check on the ORIGINAL before calling
    this helper. A loud transient limits gain for the entire segment; do not
    pump up the noise separately between words. The temp directory is private
    and is removed on success, provider failure, or an interrupted job.
    """
    with wave.open(str(path), "rb") as source:
        if (source.getframerate(), source.getnchannels(), source.getsampwidth()) != (_SAMPLE_RATE, 1, 2):
            raise ValueError("audio_format_error")
        if source.getnframes() > _SAMPLE_RATE * _MAX_SEGMENT_SECONDS:
            raise ValueError("audio_segment_too_long")
        peak = 0
        for block in iter(lambda: source.readframes(_SAMPLE_RATE), b""):
            peak = max(peak, max((abs(value) for value in _samples(block)), default=0))
        gain = min(_MAX_GAIN, 22000.0 / peak) if 0 < peak < 14000 else 1.0
        source.rewind()
        with tempfile.TemporaryDirectory(prefix="jarvis-record-asr-") as directory:
            target = Path(directory) / path.name
            target.touch(mode=0o600, exist_ok=False)
            with wave.open(str(target), "wb") as output:
                output.setparams(source.getparams())
                for block in iter(lambda: source.readframes(_SAMPLE_RATE), b""):
                    if gain > 1.0:
                        samples = _samples(block)
                        for index, value in enumerate(samples):
                            samples[index] = max(-32767, min(32767, int(value * gain)))
                        if sys.byteorder != "little":
                            samples.byteswap()
                        block = samples.tobytes()
                    output.writeframesraw(block)
            yield target
