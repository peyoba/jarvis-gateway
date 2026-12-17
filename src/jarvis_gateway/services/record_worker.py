"""Persistent long-recording ASR/Markdown jobs; never acquire the dialog turn lock."""

from __future__ import annotations

import array
import math
import queue
import sys
import threading
import time
import wave
from pathlib import Path

from jarvis_gateway.asr.manager import is_hallucination
from jarvis_gateway.asr.recording import clean_recording_text
from jarvis_gateway.audio.recording import temporary_recording_wav
from jarvis_gateway.services.bean_digest import DigestError, record_digest
from jarvis_gateway.services.record_storage import atomic_write_text
from jarvis_gateway.services.voice_notes import audio_link, record_clock


class ProcessingError(RuntimeError):
    pass


def clearly_silent(path: Path, threshold: int = 40) -> bool:
    """All one-second windows must be DC-corrected quiet BEFORE any gain.

    Whole-segment RMS would dilute a short real utterance with long pauses.
    This is only a conservative silence gate; ASR still checks speech confidence.
    """
    with wave.open(str(path), "rb") as wf:
        if (wf.getframerate(), wf.getnchannels(), wf.getsampwidth()) != (16000, 1, 2):
            raise ProcessingError("audio_format_error")
        for block in iter(lambda: wf.readframes(16000), b""):
            samples = array.array("h")
            samples.frombytes(block)
            if sys.byteorder != "little":
                samples.byteswap()
            count = len(samples)
            if not count:
                continue
            if threshold <= 0:
                return False
            total = sum(samples)
            squares = sum(value * value for value in samples)
            rms = math.sqrt(max(0.0, squares / count - (total / count) ** 2))
            if rms > threshold:
                return False
    return True


def transcript_body(rows: list) -> str:
    lines = []
    for row in rows:
        lines.append("### [%s — %s] 第 %d 段" %
                     (record_clock(row["start_ms"]), record_clock(row["end_ms"]), row["segment"]))
        text = row["text"]
        if not text:
            text = "（明显静音，未调用 ASR）" if row["status"] == "silence" else "（未识别出可靠文字，原音频保留）"
        lines.extend(["", text, ""])
    return "\n".join(lines).strip()


class RecordWorker:
    def __init__(self, store, notes, asr_manager, complete, *,
                 summary_enabled: bool = True, silence_rms: int = 40,
                 transcription_enabled: bool = True, transcripts_dir=None, minutes_dir=None):
        self.store = store
        self.notes = notes
        self.asr = asr_manager
        self.complete = complete
        self.summary_enabled = summary_enabled
        self.silence_rms = silence_rms
        self.transcription_enabled = transcription_enabled
        self.transcripts_dir = Path(transcripts_dir) if transcripts_dir else None
        self.minutes_dir = Path(minutes_dir) if minutes_dir else None
        self.processing_lock = threading.Lock()
        self._queue = queue.Queue()
        self._pending = set()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def _schedule(self, sid: str) -> None:
        with self._lock:
            if sid not in self._pending and not self._stop.is_set():
                self._pending.add(sid)
                self._queue.put(sid)

    def start(self) -> None:
        # Called after HTTP bind (and lazily by final). Construction makes no ASR calls.
        for sid in self.store.pending_sessions():
            self._schedule(sid)
        with self._lock:
            if self._stop.is_set() or (self._thread is not None and self._thread.is_alive()):
                return
            self._thread = threading.Thread(target=self._loop, name="JarvisRecordWorker", daemon=True)
            self._thread.start()

    def enqueue(self, sid: str) -> None:
        self._schedule(sid)
        self.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.ident != threading.get_ident():
            thread.join(timeout=2)
        # In-flight checkpoints remain transcribing/summarizing and resume at next startup.

    def wait(self, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._queue.all_tasks_done:
                if not self._queue.unfinished_tasks:
                    return True
            time.sleep(0.01)
        return False

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                sid = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            try:
                self.process_session(sid)
            except Exception:
                # Never log transcript/provider exceptions that could contain private data.
                print("[!] 长录音后台任务失败；原音频已保留", flush=True)
            finally:
                with self._lock:
                    self._pending.discard(sid)
                try:
                    # An explicit retry can race the failing job's final error-note write.
                    # Do not lose that queued retry merely because the old job was active.
                    _directory, current = self.store.work_item(sid)
                    if current["state"] == "finalized" and current["processing_state"] == "queued":
                        self._schedule(sid)
                except Exception:
                    pass
                self._queue.task_done()

    def _publish(self, sid: str, *, display_state: str = "") -> None:
        directory, data = self.store.work_item(sid)
        record = self.store.status(sid)
        if display_state:
            record["processing_state"] = display_state
        path = directory / (sid + ".transcript.md")
        if self.transcripts_dir:
            day = data["started"][:10].replace("-", "")
            path = self.store.output_path(sid, "transcript", self.transcripts_dir / (day + "-" + sid + ".transcript.md"))
        body = transcript_body(data["transcription"])
        links = ["- [%s](<%s>) · %s — %s" %
                 (Path(item["file"]).name, audio_link(Path(item["file"]), path.parent),
                  record_clock(item["start_ms"]), record_clock(item["end_ms"]))
                 for item in record["audio"]]
        text = "# 录音逐字稿 " + sid + "\n\n## 原音频\n" + "\n".join(links)
        text += "\n\n## 全文（时间为录音相对偏移，精度为分段级）\n\n" + (body or "（等待转写）") + "\n"
        try:
            atomic_write_text(path, text)
        except OSError:
            raise ProcessingError("transcript_write_failed") from None
        self.store.update_processing(sid, transcript_file=str(path))
        try:
            note_path = None
            if self.minutes_dir:
                day = data["started"][:10].replace("-", "")
                note_path = self.store.output_path(sid, "note", self.minutes_dir / (day + "-" + sid + ".md"))
            note = self.notes.write_record(record, body, data["digest"], path=note_path)
        except OSError:
            raise ProcessingError("note_write_failed") from None
        self.store.update_processing(sid, note_file=str(note))

    def process_session(self, sid: str) -> None:
        with self.processing_lock:
            self._process_session(sid)

    def _process_session(self, sid: str) -> None:
        """Resume segment checkpoints. A ready/error job is not implicitly rerun."""
        directory, data = self.store.work_item(sid)
        if data["state"] != "finalized" or data["processing_state"] in ("ready", "error"):
            return
        if not self.transcription_enabled:
            self.store.update_processing(sid, processing_state="ready", error=None)
            return
        error = "manifest_write_failed"
        try:
            self.store.update_processing(sid, processing_state="transcribing", error=None)
            self._publish(sid)
            rows = list(data["transcription"])
            completed = {row["segment"] for row in rows}
            for index, segment in enumerate(data["segments"]):
                if self._stop.is_set():
                    return
                if index + 1 in completed:
                    continue
                path = directory / segment["file"]
                error = "audio_read_failed"
                silent = clearly_silent(path, self.silence_rms)
                text, provider, status = "", "none", "silence"
                if not silent:
                    error = "audio_prepare_failed"
                    with temporary_recording_wav(path) as asr_path:
                        error = "asr_failed"
                        text, _latency, provider = self.asr.transcribe_recording(str(asr_path))
                    if provider == "none":
                        raise ProcessingError("asr_unavailable")
                    text = clean_recording_text(str(text or "").strip())
                    # Unlike short-turn filtering, a long silent segment must not bypass
                    # stock-phrase/repetition checks simply because it exceeds 5 seconds.
                    if is_hallucination(text):
                        text, status = "", "filtered"
                    else:
                        status = "transcribed"
                rows.append({"segment": index + 1, "start_ms": segment["offset_bytes"] // 32,
                             "end_ms": (segment["offset_bytes"] + segment["bytes"]) // 32,
                             "text": text, "provider": provider, "status": status})
                rows.sort(key=lambda row: row["segment"])
                error = "manifest_write_failed"
                self.store.update_processing(sid, transcription=rows)
                self._publish(sid)
            if self._stop.is_set():
                return
            _directory, current = self.store.work_item(sid)
            if self.summary_enabled and not current["digest"]:
                self.store.update_processing(sid, processing_state="summarizing")
                all_text = "\n".join("[%s] %s" % (record_clock(row["start_ms"]), row["text"])
                                     for row in rows if row["text"])
                error = "summary_failed"
                digest = record_digest(all_text, self.complete)
                error = "manifest_write_failed"
                self.store.update_processing(sid, digest=digest)
            if self._stop.is_set():
                return
            self._publish(sid, display_state="ready")
            self.store.update_processing(sid, processing_state="ready", error=None)
        except (ProcessingError, DigestError) as exc:
            self._fail(sid, str(exc))
        except Exception:
            self._fail(sid, error)

    def _fail(self, sid: str, code: str) -> None:
        try:
            self.store.update_processing(sid, processing_state="error", error=code)
            self._publish(sid)
        except Exception:
            print("[!] 长录音状态/笔记持久化失败；原音频和检查点已保留", flush=True)
