"""ASR gain copies are bounded, private, conservative and never alter the archive."""

import hashlib
import stat
import struct
import wave

import pytest

from jarvis_gateway.audio.recording import temporary_recording_wav


def wav(path, data, *, rate=16000, channels=1, width=2):
    with wave.open(str(path), "wb") as wf:
        wf.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        wf.writeframes(data)
    return path


def test_gain_copy_uses_consistent_capped_gain_and_preserves_original_hash(tmp_path, monkeypatch):
    pcm = struct.pack("<hh", -100, 100) * 8000 + struct.pack("<hh", -1000, 1000) * 16000
    original = wav(tmp_path / "segment.wav", pcm)
    digest = hashlib.sha256(original.read_bytes()).digest()
    reads = []
    readframes = wave.Wave_read.readframes

    def bounded_read(wf, frames):
        reads.append(frames)
        assert 0 < frames <= 16000
        return readframes(wf, frames)

    monkeypatch.setattr(wave.Wave_read, "readframes", bounded_read)
    with temporary_recording_wav(original) as copy:
        assert copy != original and copy.name == original.name
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert stat.S_IMODE(copy.parent.stat().st_mode) == 0o700
        with wave.open(str(copy), "rb") as wf:
            assert wf.getparams()[:4] == (1, 2, 16000, 48000)
            assert wf.readframes(16000) == struct.pack("<hh", -280, 280) * 8000
            assert wf.readframes(16000) == struct.pack("<hh", -2800, 2800) * 8000
            assert wf.readframes(16000) == struct.pack("<hh", -2800, 2800) * 8000
        assert hashlib.sha256(original.read_bytes()).digest() == digest
    assert not copy.exists() and not copy.parent.exists() and reads
    assert hashlib.sha256(original.read_bytes()).digest() == digest


@pytest.mark.parametrize("pcm", [bytes(32000), struct.pack("<hh", -32768, 32767) * 8000,
                                     struct.pack("<h", 100) * 15999 + struct.pack("<h", 16000)])
def test_silence_loud_audio_and_loud_transients_are_not_amplified(tmp_path, pcm):
    original = wav(tmp_path / "segment.wav", pcm)
    with temporary_recording_wav(original) as copy:
        with wave.open(str(copy), "rb") as wf:
            assert wf.readframes(wf.getnframes()) == pcm


def test_gain_copy_cleans_up_when_provider_raises(tmp_path):
    original = wav(tmp_path / "segment.wav", struct.pack("<hh", -100, 100) * 8000)
    before = original.read_bytes()
    with pytest.raises(RuntimeError, match="provider unavailable"):
        with temporary_recording_wav(original) as copy:
            raise RuntimeError("provider unavailable")
    assert not copy.exists() and not copy.parent.exists()
    assert original.read_bytes() == before


@pytest.mark.parametrize("params", [{"rate": 8000}, {"channels": 2}, {"width": 1}])
def test_gain_copy_rejects_wrong_audio_format(tmp_path, params):
    original = wav(tmp_path / "wrong.wav", bytes(32000), **params)
    with pytest.raises(ValueError, match="audio_format_error"), temporary_recording_wav(original):
        pass


def test_full_recording_cannot_be_prepared_as_one_asr_segment(tmp_path):
    original = wav(tmp_path / "whole.wav", bytes(32000 * 121))
    with pytest.raises(ValueError, match="audio_segment_too_long"), temporary_recording_wav(original):
        pass
