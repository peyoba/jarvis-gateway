"""Durable, resumable PCM recording sessions, independent of short voice turns.

The immutable raw/seq-sha256.pcm files are the write-ahead audio journal. An ACK
is sent only after that file, the bounded WAV segments, and manifest.json have
all been fsynced. A crash before the manifest commit is rolled forward from the
journal, not handled by discarding/truncating the user's audio. Originals are
retained; WAV files are lossless, bounded-size listening/ASR copies.
"""

from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
import re
import stat
import threading
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Union

from jarvis_gateway.services.record_storage import (
    atomic_write_bytes,
    atomic_write_text,
    ensure_directory,
    fsync_directory,
)

SAMPLE_RATE = 16000
BYTES_PER_SECOND = SAMPLE_RATE * 2
WAV_HEADER_BYTES = 44
PART_SUFFIX = ".part"
MAX_CHUNK_BYTES = 8 * 1024 * 1024
_SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RAW_RE = re.compile(r"^(\d{8,})-([a-f0-9]{64})\.pcm$")
_PROCESSING_STATES = {"queued", "transcribing", "summarizing", "ready", "error"}
MAX_DOCUMENT_BYTES = 4 * 1024 * 1024


class RecordError(Exception):
    def __init__(self, status: int, message: str, *, expected_seq: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.expected_seq = expected_seq

    def as_dict(self) -> dict:
        out = {"error": self.message}
        if self.expected_seq is not None:
            out["expected_seq"] = self.expected_seq
        return out


def _header(data_bytes: int) -> bytes:
    return (
        b"RIFF" + (WAV_HEADER_BYTES - 8 + data_bytes).to_bytes(4, "little")
        + b"WAVEfmt " + (16).to_bytes(4, "little")
        + (1).to_bytes(2, "little") + (1).to_bytes(2, "little")
        + SAMPLE_RATE.to_bytes(4, "little") + BYTES_PER_SECOND.to_bytes(4, "little")
        + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
        + b"data" + data_bytes.to_bytes(4, "little")
    )


def _validate(session_id: str) -> None:
    if not _SESSION_RE.fullmatch(session_id or ""):
        raise RecordError(400, "session must be 1-64 characters of A-Za-z0-9_-")


class _Session:
    def __init__(self, path: Path, data: dict):
        self.path = path
        self.data = data
        self.lock = threading.RLock()


class RecordStream:
    def __init__(self, recordings_dir: Union[str, Path], segment_seconds: int = 60,
                 max_seconds: int = 21600):
        for value, maximum, name in ((segment_seconds, 120, "segment_seconds"),
                                      (max_seconds, 21600, "max_seconds")):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise ValueError("invalid " + name)
        if segment_seconds > max_seconds:
            raise ValueError("segment_seconds must not exceed max_seconds")
        self.dir = Path(recordings_dir).expanduser().resolve()
        self.roots = [self.dir]
        self.transcript_roots = []
        self.minutes_roots = []
        self.segment_seconds = segment_seconds
        self.segment_bytes = segment_seconds * BYTES_PER_SECOND
        self.max_seconds = max_seconds
        self._lock = threading.RLock()
        self._sessions: Dict[str, _Session] = {}
        self._broken = set()
        self._loaded = False
        self._recovered = False

    def configure_paths(self, recordings_dir, history):
        """Switch only the new-session destination; retain all trusted historic roots."""
        with self._lock:
            self.dir = Path(recordings_dir).expanduser().resolve()
            self.roots = list(dict.fromkeys([Path(p).resolve() for p in history["recordings_dir"]] + [self.dir]))
            self.transcript_roots = [Path(p).resolve() for p in history["transcripts_dir"]]
            self.minutes_roots = [Path(p).resolve() for p in history["minutes_dir"]]
            self._loaded = False
            self._recovered = False

    def document_candidates(self, session_id, kind):
        session = self._find(session_id, recover=False)
        day = session.data["started"][:10].replace("-", "")
        if kind == "transcript":
            directory = session.path.parent
            root = next(root for root in self.roots if directory.is_relative_to(root))
            return [(root, directory.relative_to(root) / (session_id + ".transcript.md"))] + [
                (root, Path(day + "-" + session_id + ".transcript.md")) for root in self.transcript_roots]
        return [(root, Path(day + "-" + session_id + ".md")) for root in self.minutes_roots]

    def output_path(self, session_id, kind, default):
        """Never follow an untrusted manifest path when resuming document writes."""
        session = self._find(session_id, recover=False)
        value = session.data["transcript_file" if kind == "transcript" else "note_file"]
        path = Path(value) if value else Path(default)
        for root, relative in self.document_candidates(session_id, kind):
            if path == root / relative and not any((root.joinpath(*relative.parts[:i])).is_symlink()
                                                  for i in range(len(relative.parts) + 1)):
                return path
        raise RecordError(400, "unsafe document output path")

    def _save(self, session: _Session, data: dict) -> None:
        atomic_write_text(session.path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        session.data = data

    def _load(self, *, recover: bool = True) -> None:
        """Load metadata once; dashboard reads never replay or hash the audio journal."""
        with self._lock:
            if not self._loaded:
                paths = sorted({path for root in self.roots for path in root.glob("*/*/manifest.json")})
                for path in paths:
                    sid = path.parent.name
                    if not _SESSION_RE.fullmatch(sid):
                        continue
                    try:
                        root = next(root for root in self.roots if path.is_relative_to(root))
                        relative = path.relative_to(root)
                        if any((root.joinpath(*relative.parts[:i])).is_symlink()
                               for i in range(1, len(relative.parts) + 1)):
                            raise ValueError("symlinked manifest")
                        data = json.loads(path.read_text(encoding="utf-8"))
                        self._validate_manifest(data, sid)
                        self._validate_recording_metadata(data)
                        if sid in self._sessions and self._sessions[sid].path == path:
                            continue
                        if sid in self._sessions:
                            raise ValueError("ambiguous session")
                        self._sessions[sid] = _Session(path, data)
                    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError, RecordError):
                        self._broken.add(sid)
                self._loaded = True
            if recover and not self._recovered:
                for sid, session in self._sessions.items():
                    if sid in self._broken:
                        continue
                    try:
                        with session.lock:
                            self._resume_journal(session)
                            self._repair_segments(session)
                    except (OSError, ValueError, KeyError, TypeError, RecordError):
                        self._broken.add(sid)
                self._recovered = True

    @staticmethod
    def _validate_manifest(data: dict, sid: str) -> None:
        if data["version"] != 1 or data["session"] != sid or data["state"] not in ("open", "finalized"):
            raise ValueError("invalid manifest")
        if data["processing_state"] not in _PROCESSING_STATES:
            raise ValueError("invalid processing state")
        segment_bytes = data["segment_bytes"]
        if not isinstance(segment_bytes, int) or not BYTES_PER_SECOND <= segment_bytes <= 120 * BYTES_PER_SECOND:
            raise ValueError("invalid segment size")
        if not isinstance(data["max_seconds"], int) or not 1 <= data["max_seconds"] <= 21600:
            raise ValueError("invalid maximum")
        total = 0
        for seq, chunk in enumerate(data["chunks"]):
            match = _RAW_RE.fullmatch(chunk["raw"])
            if (not match or int(match[1]) != seq or match[2] != chunk["sha256"]
                    or chunk["seq"] != seq or chunk["start_bytes"] != total
                    or not 0 < chunk["bytes"] <= MAX_CHUNK_BYTES or chunk["bytes"] % 2):
                raise ValueError("invalid chunk receipt")
            total += chunk["bytes"]
        if data["expected_seq"] != len(data["chunks"]) or data["bytes_total"] != total:
            raise ValueError("invalid cursor")
        if total > data["max_seconds"] * BYTES_PER_SECOND:
            raise ValueError("invalid duration")
        for index, segment in enumerate(data["segments"]):
            name = sid + ("-%d" % (index + 1) if index else "") + ".wav"
            if (segment["file"] != name or segment["offset_bytes"] != index * segment_bytes
                    or not 0 <= segment["bytes"] <= segment_bytes):
                raise ValueError("invalid audio path")

    @staticmethod
    def _validate_recording_metadata(data: dict) -> None:
        started = data["started"]
        if not isinstance(started, str) or not re.match(r"^\d{4}-\d{2}-\d{2}T", started):
            raise ValueError("invalid recording date")
        datetime.datetime.fromisoformat(started)
        for key in ("chunks", "segments", "markers", "transcription", "digest"):
            if not isinstance(data[key], list):
                raise ValueError("invalid recording metadata")
        for key in ("expected_seq", "bytes_total"):
            if type(data[key]) is not int or data[key] < 0:
                raise ValueError("invalid recording cursor")
        for key in ("error", "transcript_file", "note_file"):
            if data[key] is not None and not isinstance(data[key], str):
                raise ValueError("invalid recording metadata")
            if data[key] is not None:
                data[key].encode("utf-8")
        if any(not isinstance(line, str) for line in data["digest"]):
            raise ValueError("invalid digest")
        for row in data["transcription"]:
            if (not isinstance(row, dict) or type(row.get("segment")) is not int
                    or not 1 <= row["segment"] <= len(data["segments"])
                    or not isinstance(row.get("text"), str)):
                raise ValueError("invalid transcription")
            # JSON escape sequences can otherwise smuggle invalid Unicode into a response.
            json.dumps(row, ensure_ascii=False).encode("utf-8")
        for line in data["digest"]:
            line.encode("utf-8")

    def _find(self, sid: str, *, uploading: bool = False, recover: bool = True) -> _Session:
        _validate(sid)
        self._load(recover=recover)
        with self._lock:
            if sid in self._broken:
                raise RecordError(503, "cannot recover session manifest; audio retained")
            session = self._sessions.get(sid)
        if session is None:
            if uploading:
                raise RecordError(409, "session not open; send open=1 first", expected_seq=0)
            raise RecordError(404, "recording session not found")
        return session

    def begin(self, session_id: str, now: Optional[datetime.datetime] = None) -> dict:
        _validate(session_id)
        self._load()
        with self._lock:
            if session_id in self._broken:
                raise RecordError(503, "cannot recover session manifest; audio retained")
            session = self._sessions.get(session_id)
            if session is None:
                now = now or datetime.datetime.now()
                existing = list(self.dir.glob("*/" + session_id))
                if len(existing) > 1:
                    raise RecordError(503, "ambiguous recording session directories")
                directory = existing[0] if existing else self.dir / now.strftime("%Y%m%d") / session_id
                if directory.exists() and (not directory.is_dir() or list(directory.glob("*.wav*"))
                                           or list(directory.rglob("*.pcm")) or (directory / "manifest.json").exists()):
                    # Only an empty, unacknowledged begin may be retried without a manifest.
                    raise RecordError(503, "session directory already exists without a valid manifest")
                data = {
                    "version": 1, "session": session_id, "state": "open",
                    "started": now.isoformat(), "sample_rate": SAMPLE_RATE,
                    "channels": 1, "sample_width": 2,
                    "segment_bytes": self.segment_bytes, "max_seconds": self.max_seconds,
                    "expected_seq": 0, "bytes_total": 0, "chunks": [], "segments": [],
                    "markers": [], "processing_state": "queued", "transcription": [],
                    "digest": [], "transcript_file": None, "note_file": None, "error": None,
                }
                session = _Session(directory / "manifest.json", data)
                try:
                    ensure_directory(directory / "raw")
                    self._save(session, data)
                except OSError:
                    raise RecordError(503, "cannot persist recording session") from None
                self._sessions[session_id] = session
        with session.lock:
            try:
                self._resume_journal(session)
            except OSError:
                raise RecordError(503, "cannot persist audio; retry with the same seq") from None
            return self._snapshot(session, status=session.data["state"])

    def append(self, session_id: str, seq: int, pcm: bytes) -> dict:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise RecordError(400, "seq must be a nonnegative integer")
        if not pcm:
            raise RecordError(400, "empty audio chunk")
        if len(pcm) > MAX_CHUNK_BYTES:
            raise RecordError(413, "audio too large (max 8388608 bytes)")
        if len(pcm) % 2:
            raise RecordError(400, "16-bit PCM requires complete samples")
        session = self._find(session_id, uploading=True)
        digest = hashlib.sha256(pcm).hexdigest()
        with session.lock:
            try:
                self._resume_journal(session)
                data = session.data
                expected = data["expected_seq"]
                if seq < expected:
                    receipt = data["chunks"][seq]
                    if receipt["sha256"] != digest or receipt["bytes"] != len(pcm):
                        raise RecordError(409, "seq content conflict", expected_seq=expected)
                    return self._snapshot(session, status="duplicate", seq=seq, sha256=digest)
                if seq != expected:
                    raise RecordError(409, "chunk out of order: expected seq=%d" % expected,
                                      expected_seq=expected)
                if data["state"] != "open":
                    raise RecordError(409, "session already finalized", expected_seq=expected)
                if data["bytes_total"] + len(pcm) > data["max_seconds"] * BYTES_PER_SECOND:
                    raise RecordError(413, "recording exceeds %d seconds" % data["max_seconds"],
                                      expected_seq=expected)
                raw_name = "%08d-%s.pcm" % (seq, digest)
                atomic_write_bytes(session.path.parent / "raw" / raw_name, pcm)
                self._commit_chunk(session, seq, pcm, raw_name, digest)
                return self._snapshot(session, status="appended", seq=seq, sha256=digest)
            except OSError:
                raise RecordError(503, "cannot persist audio; retry with the same seq",
                                  expected_seq=session.data["expected_seq"]) from None

    def _commit_chunk(self, session: _Session, seq: int, pcm: bytes, raw_name: str, digest: str) -> None:
        data = copy.deepcopy(session.data)
        start = data["bytes_total"]
        position = start
        consumed = 0
        while consumed < len(pcm):
            index, offset = divmod(position, data["segment_bytes"])
            if index == len(data["segments"]):
                name = data["session"] + ("-%d" % (index + 1) if index else "") + ".wav"
                data["segments"].append({"file": name, "offset_bytes": position,
                                         "bytes": 0, "sealed": False})
            segment = data["segments"][index]
            size = min(len(pcm) - consumed, data["segment_bytes"] - offset)
            final = session.path.parent / segment["file"]
            part = final.with_name(final.name + PART_SUFFIX)
            target = part if part.exists() or not final.exists() else final
            with open(target, "r+b" if target.exists() else "w+b") as fh:
                fh.seek(WAV_HEADER_BYTES + offset)
                fh.write(pcm[consumed:consumed + size])
                segment["bytes"] = offset + size
                fh.seek(0)
                fh.write(_header(segment["bytes"]))
                fh.flush()
                os.fsync(fh.fileno())
            segment["sealed"] = segment["bytes"] == data["segment_bytes"]
            if segment["sealed"] and target == part:
                os.replace(part, final)
            fsync_directory(final.parent)
            position += size
            consumed += size
        data["chunks"].append({"seq": seq, "sha256": digest, "bytes": len(pcm),
                               "start_bytes": start, "raw": raw_name})
        data["bytes_total"] = position
        data["expected_seq"] = seq + 1
        self._save(session, data)

    def _resume_journal(self, session: _Session) -> None:
        if session.data["state"] != "open":
            return
        while True:
            expected = session.data["expected_seq"]
            pending = sorted((session.path.parent / "raw").glob("%08d-*.pcm" % expected))
            if not pending:
                return
            if len(pending) != 1:
                raise RecordError(503, "ambiguous audio journal; originals retained", expected_seq=expected)
            raw = pending[0]
            match = _RAW_RE.fullmatch(raw.name)
            if not match or raw.stat().st_size > MAX_CHUNK_BYTES:
                raise RecordError(503, "invalid audio journal; originals retained", expected_seq=expected)
            pcm = raw.read_bytes()  # at most one HTTP chunk, never the whole recording
            digest = hashlib.sha256(pcm).hexdigest()
            if not pcm or len(pcm) % 2 or digest != match[2]:
                raise RecordError(503, "damaged audio journal; originals retained", expected_seq=expected)
            if session.data["bytes_total"] + len(pcm) > session.data["max_seconds"] * BYTES_PER_SECOND:
                raise RecordError(503, "audio journal exceeds recording maximum; originals retained")
            fsync_directory(raw.parent)
            self._commit_chunk(session, expected, pcm, raw.name, digest)

    def finish(self, session_id: str) -> dict:
        session = self._find(session_id)
        with session.lock:
            try:
                self._resume_journal(session)
                if session.data["state"] == "finalized":
                    return self._snapshot(session, status="finalized")
                if not session.data["bytes_total"]:
                    raise RecordError(400, "recording is empty", expected_seq=0)
                data = copy.deepcopy(session.data)
                for segment in data["segments"]:
                    final = session.path.parent / segment["file"]
                    part = final.with_name(final.name + PART_SUFFIX)
                    target = part if part.exists() else final
                    with open(target, "r+b") as fh:
                        fh.seek(0)
                        fh.write(_header(segment["bytes"]))
                        fh.flush()
                        os.fsync(fh.fileno())
                    if target == part:
                        os.replace(part, final)
                    fsync_directory(final.parent)
                    segment["sealed"] = True
                data.update(state="finalized", processing_state="queued", error=None)
                self._save(session, data)
                return self._snapshot(session, status="finalized")
            except OSError:
                raise RecordError(503, "cannot finalize audio; originals retained",
                                  expected_seq=session.data["expected_seq"]) from None

    def status(self, session_id: str) -> dict:
        session = self._find(session_id)
        with session.lock:
            try:
                self._resume_journal(session)
                return self._snapshot(session)
            except OSError:
                raise RecordError(503, "cannot recover pending audio; originals retained") from None

    @staticmethod
    def _recording_summary(data: dict) -> dict:
        """Small, detached metadata only: no audio paths, receipts or ASR text."""
        return {
            "session": data["session"], "started": data["started"], "state": data["state"],
            "processing_state": data["processing_state"],
            "seconds": data["bytes_total"] / BYTES_PER_SECOND,
            "expected_seq": data["expected_seq"], "file_count": len(data["segments"]),
            "marker_count": len(data["markers"]),
            "transcribed_segments": len({row["segment"] for row in data["transcription"]}),
            "total_segments": len(data["segments"]), "error": data["error"],
            # List flags are manifest hints; detail checks actual document availability.
            "has_transcript": bool(data["transcript_file"]), "has_note": bool(data["note_file"]),
        }

    def list_recordings(self, limit: int = 20, offset: int = 0) -> dict:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise RecordError(400, "limit must be an integer between 1 and 100")
        if type(offset) is not int or offset < 0:
            raise RecordError(400, "offset must be a nonnegative integer")
        self._load(recover=False)
        with self._lock:
            broken = set(self._broken)
            sessions = [(sid, item) for sid, item in self._sessions.items() if sid not in broken]
        recordings = []
        counts = dict(uploading=0, processing=0, ready=0, error=0)
        for _sid, session in sessions:
            with session.lock:
                summary = self._recording_summary(session.data)
            recordings.append(summary)
            bucket = ("uploading" if summary["state"] == "open" else
                      summary["processing_state"] if summary["processing_state"] in ("ready", "error")
                      else "processing")
            counts[bucket] += 1

        def order(item):
            started = datetime.datetime.fromisoformat(item["started"])
            if started.tzinfo is None:
                started = started.replace(tzinfo=datetime.timezone.utc)
            return -started.timestamp(), item["session"]

        recordings.sort(key=order)
        return {"recordings": recordings[offset:offset + limit], "total": len(recordings),
                "limit": limit, "offset": offset, "counts": counts, "broken_count": len(broken)}

    @staticmethod
    def _read_recording_document(value, root: Path, relative: Path):
        """Only an exact generated identity, opened beneath a trusted root without symlinks."""
        if not isinstance(value, str) or not value or ".." in Path(value).parts:
            return None, None
        if relative.is_absolute() or ".." in relative.parts:
            return None, None
        expected = root / relative
        if Path(os.path.abspath(value)) != expected:
            return None, None
        directory_fd = None
        try:
            directory_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            for part in relative.parts[:-1]:
                child_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                   dir_fd=directory_fd)
                os.close(directory_fd)
                directory_fd = child_fd
            fd = os.open(relative.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=directory_fd)
            with os.fdopen(fd, "rb") as fh:
                info = os.fstat(fh.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_DOCUMENT_BYTES:
                    return None, None
                raw = fh.read(MAX_DOCUMENT_BYTES + 1)
            if len(raw) > MAX_DOCUMENT_BYTES:
                return None, None
            text = raw.decode("utf-8")
            if "\x00" in text:
                return None, None
            return str(expected), text
        except (OSError, ValueError, UnicodeError):
            return None, None
        finally:
            if directory_fd is not None:
                os.close(directory_fd)

    def recording_detail(self, session_id: str, notes_root: Union[str, Path]) -> dict:
        session = self._find(session_id, recover=False)
        with session.lock:
            summary = self._recording_summary(session.data)
            transcription = copy.deepcopy(session.data["transcription"])
            digest = list(session.data["digest"])
            transcript_value = session.data["transcript_file"]
            note_value = session.data["note_file"]
        transcript_file, transcript_content = None, None
        for root, relative in self.document_candidates(session_id, "transcript"):
            transcript_file, transcript_content = self._read_recording_document(transcript_value, root, relative)
            if transcript_content is not None:
                break
        notes_root = Path(notes_root).expanduser().resolve()
        day = summary["started"][:10].replace("-", "")
        note_file, note_content = None, None
        candidates = [(notes_root, Path("录音豆") / (day + "-" + session_id + ".md"))]
        candidates += self.document_candidates(session_id, "note")
        for root, relative in candidates:
            note_file, note_content = self._read_recording_document(note_value, root, relative)
            if note_content is not None:
                break
        if note_content is not None:
            begin = "<!-- jarvis-record:%s:begin -->" % session_id
            end = "<!-- jarvis-record:%s:end -->" % session_id
            if begin not in note_content or note_content.find(end, note_content.find(begin)) < 0:
                note_file, note_content = None, None
        summary.update(transcription=transcription, digest=digest,
                       transcript_content=transcript_content, note_content=note_content,
                       transcript_file=transcript_file, note_file=note_file,
                       has_transcript=transcript_content is not None, has_note=note_content is not None)
        return summary

    def mark(self, session_id: str, at_ms: int, label: str = "") -> dict:
        session = self._find(session_id)
        if isinstance(at_ms, bool) or not isinstance(at_ms, int) or at_ms < 0:
            raise RecordError(400, "at_ms must be a nonnegative integer")
        if not isinstance(label, str) or len(label) > 120 or any(ord(ch) < 32 for ch in label):
            raise RecordError(400, "label must be short text (max 120 characters, no control characters)")
        label = label.strip()
        with session.lock:
            if at_ms > session.data["max_seconds"] * 1000:
                raise RecordError(400, "marker exceeds recording maximum")
            marker_id = hashlib.sha256(json.dumps([at_ms, label], ensure_ascii=False).encode()).hexdigest()[:16]
            for marker in session.data["markers"]:
                if marker["at_ms"] == at_ms and marker["label"] == label:
                    return self._snapshot(session, status="duplicate", marker_id=marker_id)
            if session.data["state"] != "open":
                raise RecordError(409, "session already finalized", expected_seq=session.data["expected_seq"])
            data = copy.deepcopy(session.data)
            data["markers"].append({"id": marker_id, "at_ms": at_ms, "at_sample": at_ms * 16,
                                    "label": label})
            data["markers"].sort(key=lambda item: (item["at_ms"], item["id"]))
            try:
                self._save(session, data)
            except OSError:
                raise RecordError(503, "cannot persist marker") from None
            return self._snapshot(session, status="marked", marker_id=marker_id)

    def retry(self, session_id: str) -> dict:
        session = self._find(session_id)
        with session.lock:
            if session.data["state"] != "finalized":
                raise RecordError(409, "finalize the session before retrying", expected_seq=session.data["expected_seq"])
            if session.data["processing_state"] == "error":
                data = copy.deepcopy(session.data)
                data.update(processing_state="queued", error=None)
                try:
                    self._save(session, data)
                except OSError:
                    raise RecordError(503, "cannot queue processing retry") from None
            return self._snapshot(session, status="finalized")

    def work_item(self, session_id: str):
        session = self._find(session_id)
        with session.lock:
            return session.path.parent, copy.deepcopy(session.data)

    def update_processing(self, session_id: str, **fields) -> dict:
        allowed = {"processing_state", "transcription", "digest", "transcript_file", "note_file", "error"}
        if fields.keys() - allowed or ("processing_state" in fields and fields["processing_state"] not in _PROCESSING_STATES):
            raise ValueError("invalid processing update")
        session = self._find(session_id)
        with session.lock:
            data = copy.deepcopy(session.data)
            data.update(fields)
            self._save(session, data)
            return self._snapshot(session)

    def pending_sessions(self) -> List[str]:
        self._load()
        with self._lock:
            sessions = list(self._sessions.items())
        out = []
        for sid, session in sessions:
            with session.lock:
                if (sid not in self._broken and session.data["state"] == "finalized"
                        and session.data["processing_state"] in ("queued", "transcribing", "summarizing")):
                    out.append(sid)
        return out

    def _snapshot(self, session: _Session, **extra) -> dict:
        data = session.data
        audio = []
        for index, segment in enumerate(data["segments"]):
            final = session.path.parent / segment["file"]
            part = final.with_name(final.name + PART_SUFFIX)
            path = final if segment["sealed"] or not part.exists() else part
            audio.append({"segment": index + 1, "file": str(path), "sealed": segment["sealed"],
                          "start_ms": segment["offset_bytes"] // 32,
                          "end_ms": (segment["offset_bytes"] + segment["bytes"]) // 32,
                          "seconds": segment["bytes"] / BYTES_PER_SECOND})
        markers = copy.deepcopy(data["markers"])
        for marker in markers:
            at_bytes = marker["at_ms"] * 32
            marker["position"] = {"pending": at_bytes > data["bytes_total"], "file": None,
                                   "segment": None, "offset_ms": None, "seq": None}
            for item in audio:
                if item["start_ms"] <= marker["at_ms"] < item["end_ms"] or (
                        item == audio[-1] and marker["at_ms"] == item["end_ms"]):
                    marker["position"].update(file=item["file"], segment=item["segment"],
                                              offset_ms=marker["at_ms"] - item["start_ms"])
                    break
            for receipt in data["chunks"]:
                end = receipt["start_bytes"] + receipt["bytes"]
                if receipt["start_bytes"] <= at_bytes < end or (end == data["bytes_total"] and at_bytes == end):
                    marker["position"]["seq"] = receipt["seq"]
                    break
        out = {"session": data["session"], "state": data["state"], "started": data["started"],
               "expected_seq": data["expected_seq"], "seconds": data["bytes_total"] / BYTES_PER_SECOND,
               "files": [item["file"] for item in audio], "audio": audio, "markers": markers,
               "segments": len(audio), "file": str(session.path.parent / data["segments"][-1]["file"]) if audio else None,
               "processing_state": data["processing_state"], "transcript_file": data["transcript_file"],
               "note_file": data["note_file"], "error": data["error"],
               "max_seconds": data["max_seconds"], "segment_seconds": data["segment_bytes"] // BYTES_PER_SECOND}
        out.update(extra)
        return out

    def _repair_segments(self, session: _Session) -> None:
        """Repair interrupted headers/renames from the immutable raw journal."""
        data = session.data
        for segment in data["segments"]:
            final = session.path.parent / segment["file"]
            part = final.with_name(final.name + PART_SUFFIX)
            target = final if segment["sealed"] else part
            alternate = part if segment["sealed"] else final
            if not target.exists() and alternate.exists():
                os.replace(alternate, target)
                fsync_directory(target.parent)
            expected_header = _header(segment["bytes"])
            if target.exists():
                with open(target, "rb") as fh:
                    correct = (target.stat().st_size == WAV_HEADER_BYTES + segment["bytes"]
                               and fh.read(WAV_HEADER_BYTES) == expected_header)
                if correct:
                    continue
                # Preserve even anomalous files rather than silently truncating them.
                os.replace(target, target.with_name(target.name + ".recovered-" + uuid.uuid4().hex))
                fsync_directory(target.parent)
            start, end = segment["offset_bytes"], segment["offset_bytes"] + segment["bytes"]
            payload = bytearray()
            for receipt in data["chunks"]:
                left = max(start, receipt["start_bytes"])
                right = min(end, receipt["start_bytes"] + receipt["bytes"])
                if left >= right:
                    continue
                raw_path = session.path.parent / "raw" / receipt["raw"]
                if raw_path.stat().st_size != receipt["bytes"]:
                    raise ValueError("damaged original")
                pcm = raw_path.read_bytes()
                if len(pcm) != receipt["bytes"] or hashlib.sha256(pcm).hexdigest() != receipt["sha256"]:
                    raise ValueError("damaged original")
                payload.extend(pcm[left - receipt["start_bytes"]:right - receipt["start_bytes"]])
            if len(payload) != segment["bytes"]:
                raise ValueError("missing original")
            atomic_write_bytes(target, expected_header + payload)

    def recover(self) -> List[str]:
        """Resume managed sessions; seal legacy orphan .parts without guessing seq."""
        self._load()
        owned = {session.path.parent for session in self._sessions.values()}
        owned.update(path.parent for path in self.dir.glob("*/*/manifest.json"))
        sealed = []
        for part in sorted(self.dir.rglob("*.wav" + PART_SUFFIX)):
            if part.parent in owned:
                continue
            try:
                size = max(0, part.stat().st_size - WAV_HEADER_BYTES)
                if not size:
                    part.unlink()
                    fsync_directory(part.parent)
                    continue
                # Never discard a trailing odd byte in an old, possibly damaged recording.
                if size % 2:
                    continue
                final = part.with_name(part.name[:-len(PART_SUFFIX)])
                if final.exists():
                    final = final.with_name(final.stem + "-recovered-" + uuid.uuid4().hex[:8] + ".wav")
                with open(part, "r+b") as fh:
                    fh.seek(0)
                    fh.write(_header(size))
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(part, final)
                fsync_directory(final.parent)
                sealed.append(str(final))
            except OSError:
                print("[!] 录音残片修复失败；原文件已保留", flush=True)
        return sealed
