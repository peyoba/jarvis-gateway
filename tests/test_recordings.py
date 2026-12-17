"""Offline, read-only recordings dashboard contract and document confinement."""

import datetime
import hashlib
import http.client
import json
import os
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from jarvis_gateway.server.handler import JarvisHTTPHandler
from jarvis_gateway.services.record_stream import (
    BYTES_PER_SECOND,
    MAX_DOCUMENT_BYTES,
    RecordError,
    RecordStream,
)
from jarvis_gateway.services.record_worker import RecordWorker
from jarvis_gateway.services.voice_notes import VoiceNotes

DAY = datetime.datetime(2026, 11, 14, 9)
TOKEN = "recordings-secret"
SUMMARY_KEYS = {
    "session", "started", "state", "processing_state", "seconds", "expected_seq",
    "file_count", "marker_count", "transcribed_segments", "total_segments", "error",
    "has_transcript", "has_note",
}
DETAIL_KEYS = SUMMARY_KEYS | {
    "transcription", "digest", "transcript_content", "note_content", "transcript_file", "note_file",
}
XSS = '<script>alert("private")</script> [link](javascript:alert(1)) 中文'


def make_record(store, sid="session-1", *, now=DAY, state="queued", seconds=1):
    store.begin(sid, now=now)
    if seconds:
        store.append(sid, 0, b"\x01\x02" * (16000 * seconds))
    store.finish(sid)
    store.update_processing(sid, processing_state=state)
    return store._sessions[sid].path.parent


def row(segment=1, text=XSS, status="transcribed"):
    return {"segment": segment, "start_ms": (segment - 1) * 1000,
            "end_ms": segment * 1000, "text": text, "provider": "fake", "status": status}


def publish(store, notes, sid="session-1"):
    store.update_processing(sid, transcription=[row()], digest=[XSS])
    RecordWorker(store, notes, None, None, summary_enabled=False)._publish(sid)
    return store.recording_detail(sid, notes.dir)


@pytest.fixture
def gateway(tmp_path):
    queued = []
    return SimpleNamespace(
        record_stream=RecordStream(tmp_path / "recordings", segment_seconds=1),
        notes=VoiceNotes(str(tmp_path / "notes")), auth_token=TOKEN, allowed_hosts=[],
        state=SimpleNamespace(), record_worker=SimpleNamespace(enqueue=queued.append), queued=queued,
    )


def request(gateway, path="/recordings", headers=None, method="GET"):
    """No listening sockets, live servers, worker threads or external providers."""
    headers = {"Host": "127.0.0.1", **(headers or {})}
    head = f"{method} {path} HTTP/1.1\r\nContent-Length: 0\r\nConnection: close\r\n"
    head += "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    handler = type("RecordingsHandler", (JarvisHTTPHandler,), {"gateway_server": gateway})
    client, served = socket.socketpair()
    client.settimeout(5)
    failures = []

    def serve():
        try:
            handler(served, ("127.0.0.1", 0), None)
        except Exception as exc:
            failures.append(exc)
        finally:
            served.close()

    thread = threading.Thread(target=serve)
    thread.start()
    try:
        client.sendall((head + "\r\n").encode("utf-8"))
        response = http.client.HTTPResponse(client)
        response.begin()
        body = response.read()
        status, response_headers = response.status, dict(response.getheaders())
    finally:
        client.close()
        thread.join(timeout=5)
    assert not thread.is_alive() and not failures
    return status, json.loads(body), response_headers


def authed(gateway, path="/recordings", **kwargs):
    return request(gateway, path, headers={"X-Jarvis-Token": TOKEN}, **kwargs)


def test_list_sort_pagination_global_counts_and_upload_priority(tmp_path):
    store = RecordStream(tmp_path / "recordings", segment_seconds=1)
    for sid, state in (("a-ready", "ready"), ("b-error", "error"), ("c-queued", "queued"),
                       ("d-transcribing", "transcribing"), ("e-summarizing", "summarizing")):
        make_record(store, sid, state=state)
    make_record(store, "old", now=DAY - datetime.timedelta(days=1))
    store.begin("new-upload", now=DAY + datetime.timedelta(days=1))
    store.begin("open-error", now=DAY)
    store.update_processing("open-error", processing_state="error", error="upload-still-open")
    store.mark("new-upload", 0, "重点")
    page = store.list_recordings(limit=2, offset=1)
    assert [item["session"] for item in page["recordings"]] == ["a-ready", "b-error"]
    assert page["counts"] == {"uploading": 2, "processing": 4, "ready": 1, "error": 1}
    assert (page["total"], page["limit"], page["offset"], page["broken_count"]) == (8, 2, 1, 0)
    assert all(set(item) == SUMMARY_KEYS for item in page["recordings"])
    full = store.list_recordings()
    assert [item["session"] for item in full["recordings"]] == [
        "new-upload", "a-ready", "b-error", "c-queued", "d-transcribing",
        "e-summarizing", "open-error", "old",
    ]
    assert full["recordings"][0]["marker_count"] == 1
    assert full["recordings"][0]["processing_state"] == "queued"
    assert store.list_recordings(offset=100)["recordings"] == []
    assert store.list_recordings(limit=100)["total"] == 8


def test_sort_normalizes_timezone_instants(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("earlier", now=datetime.datetime.fromisoformat("2026-11-14T10:00:00+02:00"))
    store.begin("later", now=datetime.datetime.fromisoformat("2026-11-14T09:00:00+00:00"))
    assert [item["session"] for item in store.list_recordings()["recordings"]] == ["later", "earlier"]


def test_progress_metadata_is_small_and_detached(tmp_path, monkeypatch):
    store = RecordStream(tmp_path, segment_seconds=1)
    directory = make_record(store, seconds=3, state="transcribing")
    rows = [row(1, "", "silence"), row(2, "", "filtered")]
    store.update_processing("session-1", transcription=rows, digest=[XSS],
                            transcript_file=str(directory / "session-1.transcript.md"),
                            note_file="not-read-on-list")

    def forbidden(*args, **kwargs):
        pytest.fail("list must not read/hash audio, docs, or call the device status API")

    monkeypatch.setattr(store, "status", forbidden)
    monkeypatch.setattr(store, "_resume_journal", forbidden)
    monkeypatch.setattr(store, "_repair_segments", forbidden)
    monkeypatch.setattr(store, "_read_recording_document", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    for _ in range(2):
        item = store.list_recordings()["recordings"][0]
        assert set(item) == SUMMARY_KEYS
        assert (item["transcribed_segments"], item["total_segments"], item["file_count"]) == (2, 3, 3)
        assert (item["expected_seq"], item["seconds"]) == (1, 3.0)
        assert item["has_transcript"] and item["has_note"]
        assert XSS not in json.dumps(item)
    item["processing_state"] = "error"
    assert store.list_recordings()["recordings"][0]["processing_state"] == "transcribing"


def test_list_uses_session_lock(tmp_path, monkeypatch):
    store = RecordStream(tmp_path)
    store.begin("locked", now=DAY)
    session = store._sessions["locked"]
    original = store._recording_summary

    def checked(data):
        assert session.lock._is_owned()
        return original(data)

    monkeypatch.setattr(store, "_recording_summary", checked)
    assert store.list_recordings()["total"] == 1


def test_durable_reload_reads_metadata_and_docs_without_audio_recovery(tmp_path, monkeypatch):
    store = RecordStream(tmp_path / "rec", segment_seconds=1)
    notes = VoiceNotes(str(tmp_path / "notes"))
    make_record(store, state="ready")
    detail = publish(store, notes)
    reloaded = RecordStream(store.dir, segment_seconds=1)

    def forbidden(*args, **kwargs):
        pytest.fail("read-only cold load must not recover or hash audio")

    monkeypatch.setattr(reloaded, "_resume_journal", forbidden)
    monkeypatch.setattr(reloaded, "_repair_segments", forbidden)
    monkeypatch.setattr(reloaded, "status", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    assert reloaded.list_recordings()["counts"]["ready"] == 1
    assert reloaded.recording_detail("session-1", notes.dir) == detail
    assert not reloaded._recovered


def test_metadata_only_load_does_not_disable_later_journal_recovery(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("pending", now=DAY)
    store.append("pending", 0, bytes(BYTES_PER_SECOND))
    session = store._sessions["pending"]
    pcm = b"\x01\x02" * 16000
    name = "00000001-" + hashlib.sha256(pcm).hexdigest() + ".pcm"
    (session.path.parent / "raw" / name).write_bytes(pcm)
    before = session.path.read_bytes()
    reloaded = RecordStream(tmp_path)
    assert reloaded.list_recordings()["recordings"][0]["expected_seq"] == 1
    assert reloaded.recording_detail("pending", tmp_path / "notes")["seconds"] == 1
    assert session.path.read_bytes() == before
    assert reloaded.status("pending")["expected_seq"] == 2
    assert reloaded.list_recordings()["recordings"][0]["seconds"] == 2


def test_detail_generated_documents_and_xss_remain_plain_json(gateway):
    make_record(gateway.record_stream, state="ready")
    expected = publish(gateway.record_stream, gateway.notes)
    status, detail, headers = authed(gateway, "/recordings?session=session-1")
    assert status == 200 and detail == expected and set(detail) == DETAIL_KEYS
    assert XSS in detail["transcript_content"] and XSS in detail["note_content"]
    assert detail["transcription"][0]["text"] == XSS and detail["digest"] == [XSS]
    assert detail["transcript_file"].endswith("/session-1/session-1.transcript.md")
    assert detail["note_file"].endswith("/录音豆/20261114-session-1.md")
    assert headers["Content-Type"] == "application/json; charset=utf-8"
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["Cache-Control"] == "no-store"
    assert "Access-Control-Allow-Origin" not in headers
    detail["transcription"][0]["text"] = "changed"
    detail["digest"].append("changed")
    assert gateway.record_stream.recording_detail("session-1", gateway.notes.dir) == expected


def test_missing_documents_are_null(gateway):
    directory = make_record(gateway.record_stream)
    gateway.record_stream.update_processing(
        "session-1", transcript_file=str(directory / "session-1.transcript.md"),
        note_file=str(gateway.notes.record_path({"session": "session-1", "started": DAY.isoformat()})),
    )
    status, detail, _ = authed(gateway, "/recordings?session=session-1")
    assert status == 200
    assert all(detail[key] is None for key in ("transcript_file", "note_file", "transcript_content", "note_content"))
    assert not detail["has_transcript"] and not detail["has_note"]


@pytest.mark.parametrize("kind", ["outside", "other-session", "wrong-name", "traversal", "wrong-note-day"])
def test_malicious_manifest_document_paths_are_not_exposed(tmp_path, kind):
    store = RecordStream(tmp_path / "rec")
    notes = VoiceNotes(str(tmp_path / "notes"))
    directory = make_record(store)
    other = make_record(store, "other")
    expected_note = notes.record_path({"started": DAY.isoformat(), "session": "session-1"})
    if kind == "outside":
        transcript = note = tmp_path / "secret.md"
    elif kind == "other-session":
        transcript = other / "other.transcript.md"
        note = expected_note.with_name("20261114-other.md")
    elif kind == "wrong-name":
        transcript = directory / "config.md"
        note = notes.dir / "private.md"
    elif kind == "wrong-note-day":
        transcript = directory / "wrong.transcript.md"
        note = expected_note.with_name("20261115-session-1.md")
    else:
        transcript = directory / ".." / "session-1" / "session-1.transcript.md"
        note = notes.dir / "录音豆" / ".." / "录音豆" / expected_note.name
    transcript.parent.mkdir(parents=True, exist_ok=True)
    note.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text("PRIVATE CONFIG CONTENT", encoding="utf-8")
    note.write_text("PRIVATE CONFIG CONTENT", encoding="utf-8")
    store.update_processing("session-1", transcript_file=str(transcript), note_file=str(note))
    detail = RecordStream(store.dir).recording_detail("session-1", notes.dir)
    assert detail["transcript_content"] is None and detail["note_content"] is None
    assert detail["transcript_file"] is None and detail["note_file"] is None
    assert "PRIVATE CONFIG CONTENT" not in json.dumps(detail)


@pytest.mark.parametrize("kind", ["transcript-file", "note-file", "note-directory", "session-directory"])
def test_document_symlink_escape_is_rejected(tmp_path, kind):
    store = RecordStream(tmp_path / "rec")
    notes = VoiceNotes(str(tmp_path / "notes"))
    directory = make_record(store)
    detail = publish(store, notes)
    transcript, note = Path(detail["transcript_file"]), Path(detail["note_file"])
    outside = tmp_path / "outside"
    outside.mkdir()
    if kind in ("transcript-file", "note-file"):
        target = transcript if kind == "transcript-file" else note
        secret = outside / target.name
        target.rename(secret)
        target.symlink_to(secret)
    elif kind == "note-directory":
        note.parent.rename(outside / "notes")
        note.parent.symlink_to(outside / "notes", target_is_directory=True)
    else:
        directory.rename(outside / "session")
        directory.symlink_to(outside / "session", target_is_directory=True)
    detail = store.recording_detail("session-1", notes.dir)
    key = "transcript" if kind in ("transcript-file", "session-directory") else "note"
    assert detail[key + "_file"] is None and detail[key + "_content"] is None


@pytest.mark.parametrize("payload", [b"\xff\xfe", b"binary\x00content", b"x" * (MAX_DOCUMENT_BYTES + 1)],
                         ids=["invalid-utf8", "nul-binary", "oversize"])
def test_documents_reject_non_utf8_binary_and_oversize(tmp_path, payload):
    store = RecordStream(tmp_path / "rec")
    notes = VoiceNotes(str(tmp_path / "notes"))
    make_record(store)
    detail = publish(store, notes)
    Path(detail["transcript_file"]).write_bytes(payload)
    Path(detail["note_file"]).write_bytes(payload)
    result = store.recording_detail("session-1", notes.dir)
    assert result["transcript_content"] is None and result["note_content"] is None
    assert result["transcript_file"] is None and result["note_file"] is None


def test_document_exact_size_limit_and_nonregular_file(tmp_path):
    store = RecordStream(tmp_path / "rec")
    directory = make_record(store)
    path = directory / "session-1.transcript.md"
    path.write_bytes(b"x" * MAX_DOCUMENT_BYTES)
    store.update_processing("session-1", transcript_file=str(path))
    assert len(store.recording_detail("session-1", tmp_path / "notes")["transcript_content"]) == MAX_DOCUMENT_BYTES
    path.unlink()
    os.mkfifo(path)
    assert store.recording_detail("session-1", tmp_path / "notes")["transcript_content"] is None


def test_note_requires_its_generated_session_identity(tmp_path):
    store = RecordStream(tmp_path / "rec")
    notes = VoiceNotes(str(tmp_path / "notes"))
    make_record(store)
    detail = publish(store, notes)
    path = Path(detail["note_file"])
    path.write_text("<!-- jarvis-record:other:begin -->\nsecret\n<!-- jarvis-record:other:end -->", encoding="utf-8")
    assert store.recording_detail("session-1", notes.dir)["note_content"] is None


@pytest.mark.parametrize("data", [None, [], {}, {"version": 1}, "not-json", {"started": None},
                                  {"markers": None}, {"transcription": [None]}, {"digest": [3]},
                                  {"expected_seq": False}, {"bytes_total": 0.0},
                                  {"error": "\ud800"}, {"digest": ["\ud800"]}])
def test_broken_manifests_are_skipped_and_detail_is_503(tmp_path, data):
    store = RecordStream(tmp_path / "rec")
    store.begin("good", now=DAY)
    store.begin("broken", now=DAY)
    manifest = store._sessions["broken"].path
    if isinstance(data, dict) and data and "version" not in data:
        original = json.loads(manifest.read_text(encoding="utf-8"))
        original.update(data)
        data = original
    manifest.write_text(data if data == "not-json" else json.dumps(data), encoding="utf-8")
    loaded = RecordStream(store.dir)
    listing = loaded.list_recordings()
    assert listing["total"] == 1 and listing["broken_count"] == 1
    assert listing["counts"] == {"uploading": 1, "processing": 0, "ready": 0, "error": 0}
    with pytest.raises(RecordError) as exc:
        loaded.recording_detail("broken", tmp_path / "notes")
    assert exc.value.status == 503


def test_ambiguous_and_symlinked_manifests_are_broken(tmp_path):
    store = RecordStream(tmp_path / "rec")
    store.begin("duplicate", now=DAY)
    manifest = store._sessions["duplicate"].path
    other = store.dir / "20261115" / "duplicate" / "manifest.json"
    other.parent.mkdir(parents=True)
    other.write_text(manifest.read_text(encoding="utf-8"), encoding="utf-8")
    linked = store.dir / "20261114" / "linked" / "manifest.json"
    linked.parent.mkdir(parents=True)
    linked.symlink_to(manifest)
    loaded = RecordStream(store.dir)
    assert loaded.list_recordings()["broken_count"] == 2
    assert loaded.list_recordings()["recordings"] == []


@pytest.mark.parametrize("path", ["/recordings", "/recordings?session=session-1"])
@pytest.mark.parametrize("headers,status", [
    ({}, 401), ({"X-Jarvis-Token": "wrong"}, 401),
    ({"X-Jarvis-Token": TOKEN, "Host": "attacker.example"}, 403),
    ({"X-Jarvis-Token": TOKEN, "Origin": "http://attacker.example"}, 403),
    ({"X-Jarvis-Token": TOKEN, "Origin": "http://127.0.0.1:8080"}, 403),
    ({"X-Jarvis-Token": TOKEN, "Origin": "null"}, 403),
    ({"X-Jarvis-Token": TOKEN, "Sec-Fetch-Site": "cross-site"}, 403),
    ({"Authorization": "Bearer " + TOKEN, "Origin": "http://127.0.0.1"}, 200),
])
def test_auth_host_and_same_origin_policy(gateway, path, headers, status):
    gateway.record_stream.begin("session-1", now=DAY)
    actual, body, _ = request(gateway, path, headers=headers)
    assert actual == status
    if status != 200:
        assert set(body) == {"error"}


@pytest.mark.parametrize("query", [
    "limit=", "limit", "limit=0", "limit=101", "limit=-1", "limit=1.5", "limit=true",
    "limit=%2B1", "limit=%201", "limit=١", "offset=", "offset=-1", "offset=1.0",
    "offset=nan", "limit=2&limit=3", "offset=0&offset=1", "session=one&session=two",
    "session=&session=one", "session=", "session=..", "session=..%2Fescape", "session=a%00b",
    "session=" + "x" * 65, "session=one&limit=20", "session=one&offset=0",
    "retry=1", "limit=%XX", "session=%FF", "limit=2&&offset=0",
])
def test_invalid_and_duplicate_query_params_are_json_400(gateway, query):
    # Raw unicode is percent encoded just as a browser URL would be.
    from urllib.parse import quote
    path = "/recordings?" + quote(query, safe="=&%")
    status, body, _ = authed(gateway, path)
    assert status == 400 and set(body) == {"error"}


def test_endpoint_defaults_pagination_unknown_and_broken(gateway):
    gateway.record_stream.begin("good", now=DAY)
    status, body, _ = authed(gateway)
    assert status == 200 and (body["limit"], body["offset"], body["total"]) == (20, 0, 1)
    status, body, _ = authed(gateway, "/recordings?limit=100&offset=1")
    assert status == 200 and body["recordings"] == [] and body["counts"]["uploading"] == 1
    status, body, _ = authed(gateway, "/recordings?session=unknown")
    assert status == 404 and set(body) == {"error"}
    gateway.record_stream._broken.add("broken")
    status, body, _ = authed(gateway, "/recordings?session=broken")
    assert status == 503 and set(body) == {"error"}
    assert authed(gateway)[1]["broken_count"] == 1


@pytest.mark.parametrize("limit,offset", [(0, 0), (101, 0), (True, 0), ("20", 0),
                                          (20, -1), (20, True), (20, "0")])
def test_helper_rejects_invalid_pagination(tmp_path, limit, offset):
    with pytest.raises(RecordError) as exc:
        RecordStream(tmp_path).list_recordings(limit, offset)
    assert exc.value.status == 400


def test_existing_record_get_and_post_retry_contract_is_unchanged(gateway):
    make_record(gateway.record_stream, state="error")
    gateway.record_stream.update_processing("session-1", error="asr_failed")
    status, old, _ = authed(gateway, "/record?session=session-1")
    assert status == 200 and old["processing_state"] == "error"
    assert "audio" in old and "files" in old and "markers" in old
    status, retried, _ = authed(gateway, "/record?session=session-1&retry=1", method="POST")
    assert status == 200 and retried["processing_state"] == "queued" and retried["error"] is None
    assert gateway.queued == ["session-1"]
    status, listing, _ = authed(gateway)
    assert status == 200 and listing["counts"]["processing"] == 1
