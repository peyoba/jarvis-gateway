"""Long recording jobs: bounded ASR, restart checkpoints, durable error/retry notes."""

import copy
import datetime
import hashlib
import io
import json
import struct
import threading
import wave
from pathlib import Path

import pytest

from jarvis_gateway.asr.manager import ASRManager
from jarvis_gateway.asr.whisper_server import WhisperServerASR
from jarvis_gateway.config import DEFAULT_CONFIG, ConfigError, validate_config
from jarvis_gateway.services.record_stream import BYTES_PER_SECOND, RecordStream
from jarvis_gateway.services.record_worker import RecordWorker, clearly_silent
from jarvis_gateway.services.voice_notes import VoiceNotes

DAY = datetime.datetime(2026, 11, 14, 12, 0)
FIRST = "第一段讨论样机散热，需要记录所有测量结果，下一步安排评审并确认负责人。"
LAST = "最后一段确定周五提交最终报告，保留原始测试数据，并核对所有待办的截止日期。"


def speech(seconds=1):
    return struct.pack("<hh", -1000, 1000) * (8000 * seconds)


class FakeASR:
    def __init__(self, *outcomes, max_seconds=1):
        self.outcomes = iter(outcomes)
        self.calls = []
        self.paths = []
        self.max_frames = max_seconds * 16000

    def transcribe(self, path):
        raise AssertionError("Long worker must not use the short text-only ASR interface")

    def transcribe_recording(self, path):
        with wave.open(path, "rb") as wf:
            # No full-session WAV may be passed to resident Whisper or CLI fallback.
            assert wf.getnframes() <= self.max_frames
        self.paths.append(Path(path))
        self.calls.append(Path(path).name)
        value = next(self.outcomes)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, tuple) else (value, 0, "fake")


def recorded(tmp_path, sid="job", chunks=2):
    store = RecordStream(tmp_path / "rec", segment_seconds=1)
    notes = VoiceNotes(str(tmp_path / "notes"), str(tmp_path / "rec"))
    store.begin(sid, now=DAY)
    for seq in range(chunks):
        store.append(sid, seq, speech())
    store.mark(sid, 1500, "最终结论")
    done = store.finish(sid)
    return store, notes, done


def test_worker_keeps_full_offset_transcript_all_links_and_one_note(tmp_path):
    store, notes, done = recorded(tmp_path)
    originals = {path: Path(path).read_bytes() for path in done["files"]}
    asr = FakeASR(FIRST, LAST)
    worker = RecordWorker(store, notes, asr, lambda *a, **kw: "结论：周五提交报告")
    worker.process_session("job")
    status = store.status("job")
    assert status["processing_state"] == "ready" and status["error"] is None
    transcript = Path(status["transcript_file"]).read_text()
    note = Path(status["note_file"]).read_text()
    assert FIRST in transcript and LAST in transcript and FIRST in note and LAST in note
    assert "00:00:00.000" in transcript and "00:00:01.000" in transcript
    assert "00:00:01.500" in note and "最终结论" in note and "seq=1" in note
    assert "结论：周五提交报告" in note
    for path in done["files"]:
        assert Path(path).name in transcript and Path(path).name in note
        assert Path(path).read_bytes() == originals[path]
    assert all(not path.exists() and not path.parent.exists() for path in asr.paths)
    assert len(list(notes.dir.rglob("*.md"))) == 1
    assert len(list(store.dir.rglob("*.pcm"))) == 2
    worker.process_session("job")
    store.finish("job")
    assert asr.calls == ["job.wav", "job-2.wav"]
    assert Path(status["note_file"]).read_text().count("<!-- jarvis-record:job:begin -->") == 1


@pytest.mark.parametrize("failure", [("", 0, "none"), RuntimeError("ASR unavailable")])
def test_asr_failure_preserves_audio_partial_transcript_and_can_resume(tmp_path, failure):
    store, notes, done = recorded(tmp_path)
    asr = FakeASR(FIRST, failure)
    worker = RecordWorker(store, notes, asr, lambda *a, **kw: "", summary_enabled=False)
    worker.process_session("job")
    status = store.status("job")
    assert status["processing_state"] == "error"
    assert status["error"] in ("asr_unavailable", "asr_failed")
    assert FIRST in Path(status["transcript_file"]).read_text()
    assert FIRST in Path(status["note_file"]).read_text()
    assert all(Path(path).exists() for path in done["files"])
    assert all(not path.exists() and not path.parent.exists() for path in asr.paths)
    assert len(list(store.dir.rglob("*.pcm"))) == 2
    restarted = RecordStream(store.dir)
    assert restarted.status("job")["error"] == status["error"]
    assert restarted.pending_sessions() == []  # errors do not cause an unbounded retry loop
    assert restarted.finish("job")["processing_state"] == "error"
    assert restarted.retry("job")["processing_state"] == "queued"
    retry_asr = FakeASR(LAST)
    RecordWorker(restarted, notes, retry_asr, lambda *a, **kw: "", summary_enabled=False).process_session("job")
    assert retry_asr.calls == ["job-2.wav"]
    assert restarted.status("job")["processing_state"] == "ready"
    assert FIRST in Path(status["transcript_file"]).read_text() and LAST in Path(status["transcript_file"]).read_text()


@pytest.mark.parametrize("raises", [False, True])
def test_llm_failure_keeps_full_transcript_and_retry_skips_asr_and_preserves_user_notes(tmp_path, raises):
    store, notes, done = recorded(tmp_path)

    def offline(*args, **kwargs):
        if raises:
            raise RuntimeError("private provider details must not be published")
        return ""

    asr = FakeASR(FIRST, LAST)
    worker = RecordWorker(store, notes, asr, offline)
    worker.process_session("job")
    status = store.status("job")
    assert status["processing_state"] == "error" and status["error"] == "summary_failed"
    transcript = Path(status["transcript_file"]).read_text()
    assert FIRST in transcript and LAST in transcript
    note_path = Path(status["note_file"])
    note_path.write_text("用户手写前言\n\n" + note_path.read_text() + "\n用户手写尾注\n")
    assert all(Path(path).exists() for path in done["files"])

    restarted = RecordStream(store.dir)
    assert restarted.retry("job")["processing_state"] == "queued"
    never_asr = FakeASR()
    retry = RecordWorker(restarted, notes, never_asr, lambda *a, **kw: "结论：最终报告周五提交")
    retry.start()
    try:
        assert retry.wait(5)
    finally:
        retry.stop()
    status = restarted.status("job")
    assert status["processing_state"] == "ready" and status["error"] is None
    assert never_asr.calls == []
    note = note_path.read_text()
    assert "用户手写前言" in note and "用户手写尾注" in note
    assert "结论：最终报告周五提交" in note and FIRST in note and LAST in note
    assert note.count("<!-- jarvis-record:job:begin -->") == 1
    assert len(list(notes.dir.rglob("*.md"))) == 1
    assert status["note_file"] == str(note_path)


@pytest.mark.parametrize("state", ["queued", "transcribing", "summarizing"])
def test_restart_automatically_recovers_unfinished_final_jobs(tmp_path, state):
    store, notes, done = recorded(tmp_path)
    if state != "queued":
        rows = [{"segment": 1, "start_ms": 0, "end_ms": 1000,
                 "text": FIRST, "provider": "fake", "status": "transcribed"}]
        store.update_processing("job", processing_state=state, transcription=rows)
    restarted = RecordStream(store.dir)
    restarted.recover()
    assert restarted.pending_sessions() == ["job"]
    asr = FakeASR(FIRST, LAST) if state == "queued" else FakeASR(LAST)
    worker = RecordWorker(restarted, notes, asr, lambda *a, **kw: "", summary_enabled=False)
    worker.start()
    try:
        assert worker.wait(5)
    finally:
        worker.stop()
    assert restarted.status("job")["processing_state"] == "ready"
    assert asr.calls == (["job.wav", "job-2.wav"] if state == "queued" else ["job-2.wav"])
    assert all(Path(path).exists() for path in done["files"])


def test_silence_and_stock_hallucinations_are_not_added_to_transcript(tmp_path):
    store = RecordStream(tmp_path / "rec", segment_seconds=1)
    notes = VoiceNotes(str(tmp_path / "notes"))
    store.begin("quiet", now=DAY)
    store.append("quiet", 0, bytes(BYTES_PER_SECOND))
    store.append("quiet", 1, speech())
    store.append("quiet", 2, speech())
    done = store.finish("quiet")
    assert clearly_silent(Path(done["files"][0]))
    assert not clearly_silent(Path(done["files"][1]))
    asr = FakeASR("谢谢观看", LAST)
    worker = RecordWorker(store, notes, asr, lambda *a, **kw: "", summary_enabled=False)
    worker.process_session("quiet")
    status = store.status("quiet")
    assert status["processing_state"] == "ready" and asr.calls == ["quiet-2.wav", "quiet-3.wav"]
    text = Path(status["transcript_file"]).read_text()
    assert "明显静音" in text and "谢谢观看" not in text and LAST in text
    assert len(list(store.dir.rglob("*.wav"))) == 3 and len(list(store.dir.rglob("*.pcm"))) == 3


def test_note_failure_never_marks_ready_and_does_not_remove_audio_or_transcript(tmp_path, monkeypatch):
    store, notes, done = recorded(tmp_path)

    def fail(*args, **kwargs):
        raise OSError("note directory unavailable")

    monkeypatch.setattr(notes, "write_record", fail)
    worker = RecordWorker(store, notes, FakeASR(FIRST, LAST), lambda *a, **kw: "", summary_enabled=False)
    worker.process_session("job")
    status = store.status("job")
    assert status["processing_state"] == "error" and status["error"] == "note_write_failed"
    assert Path(status["transcript_file"]).exists() and status["note_file"] is None
    assert all(Path(path).exists() for path in done["files"])
    assert len(list(store.dir.rglob("*.pcm"))) == 2


def test_worker_uses_existing_resident_asr_then_cli_fallback(tmp_path):
    store, notes, _done = recorded(tmp_path)
    calls = []

    class Provider:
        def __init__(self, name, text):
            self.name, self.text = name, text

        def is_available(self):
            return True

        def transcribe_recording(self, path):
            calls.append(self.name)
            return self.text

    manager = ASRManager(Provider("resident", None), Provider("cli", FIRST))
    worker = RecordWorker(store, notes, manager, lambda *a, **kw: "", summary_enabled=False)
    worker.process_session("job")
    assert store.status("job")["processing_state"] == "ready"
    assert calls == ["resident", "cli", "resident", "cli"]


def test_old_configuration_needs_no_new_record_fields():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    for key in ("record_segment_seconds", "record_max_seconds", "record_summary_enabled", "record_silence_rms"):
        cfg["board"].pop(key)
    validate_config(cfg)
    assert DEFAULT_CONFIG["board"]["record_segment_seconds"] == 60
    assert DEFAULT_CONFIG["board"]["record_max_seconds"] == 21600


@pytest.mark.parametrize(("key", "value"), [
    ("record_segment_seconds", 0), ("record_segment_seconds", 121),
    ("record_segment_seconds", True), ("record_segment_seconds", "60"),
    ("record_max_seconds", 0), ("record_max_seconds", 21601), ("record_max_seconds", 1.5),
    ("record_max_seconds", float("inf")), ("record_summary_enabled", "true"),
    ("record_silence_rms", -1), ("record_silence_rms", 1001), ("record_silence_rms", True),
])
def test_long_record_config_is_safely_validated(key, value):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["board"][key] = value
    with pytest.raises(ConfigError, match="board." + key):
        validate_config(cfg)


def test_segment_budget_cannot_exceed_whole_record_budget():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["board"]["record_max_seconds"] = 30
    with pytest.raises(ConfigError, match="record_segment_seconds"):
        validate_config(cfg)


def test_retry_during_error_note_write_is_not_lost(tmp_path, monkeypatch):
    store, notes, _done = recorded(tmp_path)
    worker = RecordWorker(store, notes, FakeASR(FIRST, ("", 0, "none")),
                          lambda *a, **kw: "", summary_enabled=False)
    entered, release = threading.Event(), threading.Event()
    real_publish = worker._publish

    def slow_error_note(sid, **kwargs):
        if store.status(sid)["processing_state"] == "error":
            entered.set()
            assert release.wait(5)
        real_publish(sid, **kwargs)

    monkeypatch.setattr(worker, "_publish", slow_error_note)
    worker.start()
    try:
        assert entered.wait(3)
        store.retry("job")
        worker.asr = FakeASR(LAST)
        worker.enqueue("job")
        release.set()
        assert worker.wait(5)
        assert store.status("job")["processing_state"] == "ready"
        assert worker.asr.calls == ["job-2.wav"]
    finally:
        release.set()
        worker.stop()


@pytest.mark.parametrize("hallucination", [
    "这些是普通话简体中文语音输入。",
    "以下是普通话简体中文语音输入。" * 3,
    "本次长录音测试需要保存所有原始音频，并在周五提交完整测试报告。" * 3,
    "謝謝收看!",
    "Thanks for watching!",
])
def test_six_second_non_speech_echo_or_sentence_loop_never_reaches_body_or_digest(tmp_path, hallucination):
    store = RecordStream(tmp_path / "rec", segment_seconds=6)
    notes = VoiceNotes(str(tmp_path / "notes"), str(tmp_path / "rec"))
    store.begin("noise", now=DAY)
    store.append("noise", 0, struct.pack("<hh", -100, 100) * (8000 * 6))
    done = store.finish("noise")
    originals = {path: hashlib.sha256(path.read_bytes()).digest()
                 for path in store.dir.rglob("*") if path.suffix in (".pcm", ".wav")}
    assert not clearly_silent(Path(done["files"][0]))  # Reproduces the old RMS-only leak.
    asr = FakeASR(hallucination, max_seconds=6)
    completions = []
    worker = RecordWorker(store, notes, asr, lambda *a, **kw: completions.append(a))
    worker.process_session("noise")
    status = store.status("noise")
    _, data = store.work_item("noise")
    assert status["processing_state"] == "ready" and status["error"] is None
    assert data["transcription"][0]["status"] == "filtered" and data["transcription"][0]["text"] == ""
    assert data["digest"] == [] and completions == []
    for file in (status["transcript_file"], status["note_file"]):
        text = Path(file).read_text()
        assert hallucination not in text and "未识别出可靠文字" in text
    assert all(hashlib.sha256(path.read_bytes()).digest() == digest for path, digest in originals.items())
    assert all(not path.exists() and not path.parent.exists() for path in asr.paths)


def test_low_confidence_verbose_result_never_reaches_long_digest(tmp_path, monkeypatch):
    store, notes, done = recorded(tmp_path, chunks=1)
    response = {"text": FIRST, "segments": [{"text": FIRST, "avg_logprob": -0.05,
                                             "no_speech_prob": 0.85}]}
    monkeypatch.setattr("jarvis_gateway.asr.whisper_server.urllib.request.urlopen",
                        lambda *a, **kw: io.BytesIO(json.dumps(response).encode()))
    manager = ASRManager(WhisperServerASR(prompt="以下是普通话简体中文语音输入。"))
    completions = []
    RecordWorker(store, notes, manager, lambda *a, **kw: completions.append(a)).process_session("job")
    _, data = store.work_item("job")
    assert data["processing_state"] == "ready"
    assert data["transcription"][0]["text"] == "" and data["transcription"][0]["status"] == "filtered"
    assert data["digest"] == [] and completions == []
    assert FIRST not in Path(data["transcript_file"]).read_text()
    assert all(Path(file).exists() for file in done["files"])


def test_mixed_verbose_sentence_loop_never_enters_transcript_or_digest(tmp_path, monkeypatch):
    store, notes, _done = recorded(tmp_path, chunks=1)
    loop = "请保存这一段录音。"
    response = {"text": FIRST + loop * 3, "segments": [
        {"text": text, "avg_logprob": -0.2, "no_speech_prob": 0.05}
        for text in (FIRST, loop, loop, loop)
    ]}
    monkeypatch.setattr("jarvis_gateway.asr.whisper_server.urllib.request.urlopen",
                        lambda *a, **kw: io.BytesIO(json.dumps(response).encode()))
    completions = []

    def complete(*args, **kwargs):
        completions.append((args, kwargs))
        return "结论：保留原始测量结果。"

    manager = ASRManager(WhisperServerASR())
    RecordWorker(store, notes, manager, complete).process_session("job")
    _, data = store.work_item("job")
    assert data["processing_state"] == "ready"
    assert data["transcription"][0]["text"] == FIRST
    assert completions and FIRST in str(completions) and loop not in str(completions)
    for file in (data["transcript_file"], data["note_file"]):
        text = Path(file).read_text()
        assert FIRST in text and loop not in text


def test_original_dc_silence_check_still_runs_before_gain(tmp_path):
    store = RecordStream(tmp_path / "rec", segment_seconds=1)
    notes = VoiceNotes(str(tmp_path / "notes"))
    store.begin("dc", now=DAY)
    store.append("dc", 0, struct.pack("<h", 1000) * 16000)
    store.finish("dc")
    asr = FakeASR()
    RecordWorker(store, notes, asr, lambda *a, **kw: "", summary_enabled=False).process_session("dc")
    _, data = store.work_item("dc")
    assert data["transcription"][0]["status"] == "silence" and asr.calls == []


@pytest.mark.parametrize(("seconds", "speech_start_ms", "speech_ms"), [
    (47, 4000, 1000),
    (60, 0, 1000),
    (60, 29500, 1000),
    (60, 59000, 1000),
    (60, 59500, 500),
    (120, 119000, 1000),
])
def test_sparse_speech_is_not_diluted_into_whole_segment_silence(
    tmp_path, seconds, speech_start_ms, speech_ms,
):
    pcm = bytearray(BYTES_PER_SECOND * seconds)
    start = speech_start_ms * 32
    voiced = struct.pack("<hh", -60, 60) * (speech_ms * 8)
    pcm[start:start + len(voiced)] = voiced
    path = tmp_path / "sparse.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wf.writeframes(pcm)
    # Every whole-segment RMS is below 40; one-second speech windows are not.
    assert not clearly_silent(path, threshold=40)


@pytest.mark.parametrize("amplitude", [0, 10, 40])
def test_windowed_silence_keeps_original_threshold_and_dc_correction(tmp_path, amplitude):
    path = tmp_path / "quiet.wav"
    pcm = struct.pack("<hh", 1000 - amplitude, 1000 + amplitude) * (8000 * 3 + 800)
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wf.writeframes(pcm)
    assert clearly_silent(path, threshold=40)


def test_windowed_silence_respects_custom_and_disabled_thresholds(tmp_path):
    path = tmp_path / "custom.wav"
    pcm = bytes(BYTES_PER_SECOND * 59) + struct.pack("<hh", -50, 50) * 8000
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wf.writeframes(pcm)
    assert not clearly_silent(path, threshold=40)
    assert clearly_silent(path, threshold=60)
    assert not clearly_silent(path, threshold=0)


def test_windowed_silence_keeps_empty_audio_silent(tmp_path):
    path = tmp_path / "empty.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
    assert clearly_silent(path) and clearly_silent(path, threshold=0)


def test_sparse_speech_reaches_long_asr_and_digest_without_changing_originals(tmp_path):
    store = RecordStream(tmp_path / "rec", segment_seconds=60)
    notes = VoiceNotes(str(tmp_path / "notes"), str(tmp_path / "rec"))
    store.begin("sparse", now=DAY)
    pcm = (bytes(BYTES_PER_SECOND * 4) + struct.pack("<hh", -60, 60) * 8000
           + bytes(BYTES_PER_SECOND * 42))
    store.append("sparse", 0, pcm)
    store.finish("sparse")
    originals = {path: hashlib.sha256(path.read_bytes()).digest()
                 for path in store.dir.rglob("*") if path.suffix in (".pcm", ".wav")}
    asr = FakeASR(FIRST, max_seconds=60)
    completions = []

    def complete(*args, **kwargs):
        completions.append((args, kwargs))
        return "结论：保留原始测量结果。"

    RecordWorker(store, notes, asr, complete).process_session("sparse")
    _, data = store.work_item("sparse")
    assert data["processing_state"] == "ready"
    assert data["transcription"][0]["status"] == "transcribed"
    assert data["transcription"][0]["text"] == FIRST and asr.calls == ["sparse.wav"]
    assert completions and FIRST in str(completions)
    assert FIRST in Path(data["transcript_file"]).read_text()
    assert FIRST in Path(data["note_file"]).read_text()
    assert all(hashlib.sha256(path.read_bytes()).digest() == digest for path, digest in originals.items())
    assert all(not path.exists() and not path.parent.exists() for path in asr.paths)


@pytest.mark.parametrize("channel", ["verbose", "text"])
def test_high_confidence_stock_tail_never_reaches_transcript_or_digest(tmp_path, monkeypatch, channel):
    store, notes, _done = recorded(tmp_path, chunks=1)
    originals = {path: hashlib.sha256(path.read_bytes()).digest()
                 for path in store.dir.rglob("*") if path.suffix in (".pcm", ".wav")}
    stock = "謝謝收看!"
    if channel == "verbose":
        response = {"text": FIRST + "\n" + stock, "segments": [
            {"text": FIRST, "avg_logprob": -0.00774, "no_speech_prob": 0.000000715},
            {"text": stock, "avg_logprob": -0.551741, "no_speech_prob": 0.000000336},
        ]}
        monkeypatch.setattr("jarvis_gateway.asr.whisper_server.urllib.request.urlopen",
                            lambda *a, **kw: io.BytesIO(json.dumps(response).encode()))
        asr = ASRManager(WhisperServerASR())
    else:
        # Worker content guard must also protect against a provider returning mixed text.
        asr = FakeASR(FIRST + "\n" + stock)
    completions = []

    def complete(*args, **kwargs):
        completions.append((args, kwargs))
        return "结论：保留原始测量结果。"

    RecordWorker(store, notes, asr, complete).process_session("job")
    _, data = store.work_item("job")
    assert data["processing_state"] == "ready" and data["error"] is None
    assert data["transcription"][0]["status"] == "transcribed"
    assert data["transcription"][0]["text"] == FIRST
    assert completions and FIRST in str(completions) and stock not in str(completions)
    for file in (data["transcript_file"], data["note_file"]):
        text = Path(file).read_text()
        assert FIRST in text and stock not in text
    assert all(hashlib.sha256(path.read_bytes()).digest() == digest for path, digest in originals.items())
    if channel == "text":
        assert all(not path.exists() and not path.parent.exists() for path in asr.paths)
