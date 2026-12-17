"""全天录音的流式落盘：WAV 头、段序、封口与断电恢复。"""

import copy
import datetime
import hashlib
import http.client
import json
import os
import socket
import stat
import struct
import threading
import wave
from pathlib import Path

import pytest

from jarvis_gateway.actions.injector import CursorInjector
from jarvis_gateway.config import DEFAULT_CONFIG
from jarvis_gateway.server.server import UnifiedGatewayServer
from jarvis_gateway.services import record_storage
from jarvis_gateway.services.record_stream import (
    BYTES_PER_SECOND,
    PART_SUFFIX,
    WAV_HEADER_BYTES,
    RecordError,
    RecordStream,
)

TOKEN = "record-stream-secret"
DAY = datetime.datetime(2026, 11, 14, 9, 0)


def _pcm(seconds):
    """16 kHz / 16-bit / mono 的静音平替，长度与秒数严格对应。"""
    return b"\x01\x02" * (16000 * seconds)


def _wav_shape(path):
    with wave.open(str(path), "rb") as wf:
        return wf.getnframes(), wf.getframerate(), wf.getnchannels(), wf.getsampwidth()


def test_stream_appends_chunks_into_one_wav(tmp_path):
    store = RecordStream(tmp_path / "rec")
    opened = store.begin("bean-1", now=DAY)
    assert opened["status"] == "open"
    directory = tmp_path / "rec" / "20261114" / "bean-1"
    part = directory / ("bean-1.wav" + PART_SUFFIX)
    assert (directory / "manifest.json").exists() and opened["expected_seq"] == 0

    for seq in range(3):
        reply = store.append("bean-1", seq, _pcm(5))
        assert reply["status"] == "appended"
        assert reply["seconds"] == 5 * (seq + 1)

    done = store.finish("bean-1")
    final = directory / "bean-1.wav"
    assert done["status"] == "finalized" and done["seconds"] == 15
    assert not part.exists()
    frames, rate, channels, width = _wav_shape(final)
    assert (frames, rate, channels, width) == (16000 * 15, 16000, 1, 2)


def test_stream_accepts_the_hour_the_board_might_send(tmp_path):
    """一小时音频 = 110 MB；这里只验证按秒累加的口径不会漂。"""
    store = RecordStream(tmp_path)
    store.begin("bean-2", now=DAY)
    store.append("bean-2", 0, b"\x00" * BYTES_PER_SECOND)
    reply = store.append("bean-2", 1, b"\x00" * BYTES_PER_SECOND)
    assert reply["seconds"] == 2.0


def test_stream_rejects_out_of_order_and_unknown_sessions(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("bean-3", now=DAY)
    with pytest.raises(RecordError) as skipped:
        store.append("bean-3", 1, _pcm(1))
    assert skipped.value.status == 409
    assert "expected seq=0" in skipped.value.message

    store.append("bean-3", 0, _pcm(1))
    duplicate = store.append("bean-3", 0, _pcm(1))
    assert duplicate["status"] == "duplicate" and duplicate["expected_seq"] == 1
    with pytest.raises(RecordError) as stale:
        store.append("bean-3", 0, bytes(BYTES_PER_SECOND))
    assert stale.value.status == 409 and stale.value.expected_seq == 1

    with pytest.raises(RecordError) as unknown:
        store.append("bean-9", 0, _pcm(1))
    assert unknown.value.status == 409


def test_stream_validates_session_ids_and_chunk_bytes(tmp_path):
    store = RecordStream(tmp_path)
    with pytest.raises(RecordError) as bad_id:
        store.begin("../../escape", now=DAY)
    assert bad_id.value.status == 400
    assert not (tmp_path / "escape").exists()

    store.begin("bean-4", now=DAY)
    with pytest.raises(RecordError) as odd:
        store.append("bean-4", 0, b"\x01\x02\x03")
    assert odd.value.status == 400
    with pytest.raises(RecordError) as empty:
        store.append("bean-4", 0, b"")
    assert empty.value.status == 400


def test_stream_open_twice_is_idempotent_and_empty_finish_keeps_cursor(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("bean-5", now=DAY)
    again = store.begin("bean-5", now=DAY + datetime.timedelta(days=1))
    assert again["state"] == "open" and again["expected_seq"] == 0

    with pytest.raises(RecordError) as empty:
        store.finish("bean-5")
    assert empty.value.status == 400
    assert list(tmp_path.rglob("*.wav*")) == []


def test_recover_seals_an_abandoned_part(tmp_path):
    """网关或板子在录制中途挂掉：启动时把残片封口，音频仍然能放。"""
    day = tmp_path / "20261114"
    day.mkdir()
    part = day / ("bean-6.wav" + PART_SUFFIX)
    part.write_bytes(b"\x00" * WAV_HEADER_BYTES + _pcm(2))

    store = RecordStream(tmp_path)
    sealed = store.recover()
    assert [p for p in sealed] == [str(day / "bean-6.wav")]
    assert not part.exists()
    frames, rate, channels, width = _wav_shape(day / "bean-6.wav")
    assert frames == 32000 and (rate, channels, width) == (16000, 1, 2)


def test_recover_ignores_a_part_with_no_audio(tmp_path):
    day = tmp_path / "20261114"
    day.mkdir()
    part = day / ("bean-7.wav" + PART_SUFFIX)
    part.write_bytes(b"\x00" * WAV_HEADER_BYTES)
    assert RecordStream(tmp_path).recover() == []
    assert list(tmp_path.rglob("*.wav*")) == []


# ---------- HTTP 路由 ----------

@pytest.fixture()
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_NOTES_DIR", str(tmp_path / "notes"))
    monkeypatch.setenv("JARVIS_RECORDINGS_DIR", str(tmp_path / "rec"))
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["gateway"].update({"host": "127.0.0.1", "auth_token": TOKEN})
    cfg["board"]["record_summary_enabled"] = False
    gateway = UnifiedGatewayServer(cfg, project_root=str(tmp_path))
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("模拟转写", 0, "fake"))
    monkeypatch.setattr(gateway.asr_manager, "transcribe_recording", lambda path: ("模拟转写", 0, "fake"))
    monkeypatch.setattr(gateway.tts, "synthesize", lambda text: bytes(3200))
    yield gateway
    gateway.record_worker.stop()


def _request(server, method, path, body=b"", headers=None):
    headers = headers or {}
    head = "%s %s HTTP/1.1\r\nHost: %s\r\nContent-Length: %s\r\nConnection: close\r\n" % (
        method, path, headers.get("Host", "127.0.0.1"), headers.get("Content-Length", len(body))
    )
    for name, value in headers.items():
        if name.lower() not in ("host", "content-length"):
            head += "%s: %s\r\n" % (name, value)
    client, served = socket.socketpair()
    handler_cls = server.create_handler_class()
    worker = threading.Thread(target=lambda: (handler_cls(served, ("127.0.0.1", 0), None), served.close()))
    worker.start()
    client.sendall(head.encode("utf-8") + b"\r\n")
    try:
        client.sendall(body)
    except (BrokenPipeError, ConnectionResetError):
        # 服务器已经表态（例如缺 seq 直接 400）并关闭连接时，音频不再往里灌。
        pass
    resp = http.client.HTTPResponse(client)
    resp.begin()
    payload = resp.read()
    client.close()
    worker.join(timeout=5)
    return resp.status, payload


def test_record_endpoint_streams_a_session_over_http(server, tmp_path):
    auth = {"X-Jarvis-Token": TOKEN}
    status, body = _request(server, "POST", "/record?session=bean-8&open=1", headers=auth)
    assert status == 200 and json.loads(body)["status"] == "open"

    for seq in range(2):
        status, body = _request(
            server, "POST", "/record?session=bean-8&seq=%d" % seq, body=_pcm(5), headers=auth
        )
        assert status == 200 and json.loads(body)["seconds"] == 5 * (seq + 1)

    status, body = _request(server, "POST", "/record?session=bean-8&final=1", headers=auth)
    assert status == 200 and json.loads(body)["seconds"] == 10

    files = sorted((tmp_path / "rec").rglob("bean-8.wav"))
    assert len(files) == 1 and _wav_shape(files[0])[0] == 16000 * 10


def test_record_endpoint_enforces_auth_and_chunk_order(server):
    status, _ = _request(server, "POST", "/record?session=bean-9&open=1")
    assert status == 401

    auth = {"X-Jarvis-Token": TOKEN}
    status, body = _request(server, "POST", "/record?session=bean-9&seq=0", body=_pcm(1), headers=auth)
    assert status == 409 and "open=1" in json.loads(body)["error"]


def test_record_endpoint_rejects_a_missing_seq(server):
    auth = {"X-Jarvis-Token": TOKEN}
    _request(server, "POST", "/record?session=bean-a&open=1", headers=auth)
    status, body = _request(server, "POST", "/record?session=bean-a", body=_pcm(1), headers=auth)
    assert status == 400 and "seq" in json.loads(body)["error"]


# ---------- 连录几天：按段长换文件 ----------


def test_stream_rolls_over_to_a_new_file_at_the_segment_length(tmp_path):
    """一天的音频 2.7 GB，几天就把 RIFF 的 4 GiB 撑爆了，所以按段长换文件。"""
    store = RecordStream(tmp_path, segment_seconds=2)
    store.begin("bean-b", now=DAY)
    for seq in range(3):
        reply = store.append("bean-b", seq, _pcm(1))
        assert reply["seconds"] == seq + 1
    assert reply["segments"] == 2
    assert Path(reply["file"]).name == "bean-b-2.wav"

    done = store.finish("bean-b")
    assert done["seconds"] == 3
    assert [Path(p).name for p in done["files"]] == ["bean-b.wav", "bean-b-2.wav"]
    day = tmp_path / "20261114" / "bean-b"
    assert _wav_shape(day / "bean-b.wav")[0] == 16000 * 2
    assert _wav_shape(day / "bean-b-2.wav")[0] == 16000


def test_stream_keeps_small_files_for_a_multi_day_press(tmp_path):
    """段长 1 秒、连传 5 段：每个文件都很小，但总时长照常累加。"""
    store = RecordStream(tmp_path, segment_seconds=1)
    store.begin("bean-c", now=DAY)
    for seq in range(5):
        reply = store.append("bean-c", seq, _pcm(1))
    assert reply["seconds"] == 5 and reply["segments"] == 5

    done = store.finish("bean-c")
    assert sorted(Path(p).name for p in done["files"]) == [
        "bean-c-2.wav", "bean-c-3.wav", "bean-c-4.wav", "bean-c-5.wav", "bean-c.wav",
    ]
    assert [_wav_shape(Path(p))[0] for p in done["files"]] == [16000] * 5


def test_restart_continues_open_cursor_and_sealed_and_unsealed_files(tmp_path):
    store = RecordStream(tmp_path, segment_seconds=2)
    store.begin("resume", now=DAY)
    store.append("resume", 0, _pcm(1))
    store.append("resume", 1, bytes(BYTES_PER_SECOND))
    store.append("resume", 2, _pcm(1))
    before = store.status("resume")
    assert [item["sealed"] for item in before["audio"]] == [True, False]
    preserved = {path: Path(path).read_bytes() for path in before["files"]}

    restarted = RecordStream(tmp_path)  # retain the session's original segment budget
    restarted.recover()
    again = restarted.begin("resume", now=DAY + datetime.timedelta(days=1))
    assert (again["state"], again["expected_seq"], again["seconds"]) == ("open", 3, 3)
    assert again["files"] == before["files"]
    assert all(Path(path).read_bytes() == content for path, content in preserved.items())
    assert restarted.append("resume", 2, _pcm(1))["status"] == "duplicate"
    restarted.append("resume", 3, _pcm(1))
    done = restarted.finish("resume")
    assert done["expected_seq"] == 4 and done["seconds"] == 4
    sealed = {path: Path(path).read_bytes() for path in done["files"]}
    after = RecordStream(tmp_path)
    assert after.finish("resume")["files"] == done["files"]
    assert after.begin("resume")["state"] == "finalized"
    assert after.append("resume", 3, _pcm(1))["status"] == "duplicate"
    assert all(Path(path).read_bytes() == content for path, content in sealed.items())
    with pytest.raises(RecordError) as closed:
        after.append("resume", 4, _pcm(1))
    assert closed.value.status == 409 and closed.value.expected_seq == 4


def test_manifest_failure_is_not_an_ack_and_restart_rolls_journal_forward(tmp_path, monkeypatch):
    import jarvis_gateway.services.record_stream as module

    store = RecordStream(tmp_path, segment_seconds=1)
    store.begin("lost-ack", now=DAY)
    real_write = module.atomic_write_text

    def fail_manifest(path, text):
        raise OSError("disk unavailable")

    monkeypatch.setattr(module, "atomic_write_text", fail_manifest)
    with pytest.raises(RecordError) as rejected:
        store.append("lost-ack", 0, _pcm(2))
    assert rejected.value.status == 503 and rejected.value.expected_seq == 0
    directory = tmp_path / "20261114" / "lost-ack"
    assert json.loads((directory / "manifest.json").read_text())["expected_seq"] == 0
    assert next((directory / "raw").glob("*.pcm")).read_bytes() == _pcm(2)
    monkeypatch.setattr(module, "atomic_write_text", real_write)

    recovered = RecordStream(tmp_path)
    assert recovered.status("lost-ack")["expected_seq"] == 1
    assert recovered.append("lost-ack", 0, _pcm(2))["status"] == "duplicate"
    done = recovered.finish("lost-ack")
    assert done["seconds"] == 2 and len(done["files"]) == 2
    assert sum(_wav_shape(path)[0] for path in done["files"]) == 32000


def test_ack_fsyncs_raw_wav_manifest_and_directories(tmp_path, monkeypatch):
    store = RecordStream(tmp_path)
    store.begin("sync", now=DAY)
    synced = []
    real_sync = record_storage.os.fsync

    def sync(fd):
        synced.append(stat.S_ISREG(os.fstat(fd).st_mode))
        real_sync(fd)

    monkeypatch.setattr(record_storage.os, "fsync", sync)
    ack = store.append("sync", 0, _pcm(1))
    assert ack["expected_seq"] == 1
    assert synced.count(True) >= 3 and synced.count(False) >= 3
    manifest = tmp_path / "20261114" / "sync" / "manifest.json"
    receipt = json.loads(manifest.read_text())["chunks"][0]
    assert receipt["sha256"] == hashlib.sha256(_pcm(1)).hexdigest()
    assert receipt["bytes"] == BYTES_PER_SECOND


def test_recovery_repairs_a_damaged_wav_without_discarding_originals(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("repair", now=DAY)
    ack = store.append("repair", 0, _pcm(1))
    part = Path(ack["files"][0])
    damaged = part.read_bytes() + b"uncommitted-tail"
    part.write_bytes(damaged)
    restarted = RecordStream(tmp_path)
    assert restarted.status("repair")["expected_seq"] == 1
    assert _wav_shape(part)[0] == 16000
    assert next(part.parent.glob("*.recovered-*")).read_bytes() == damaged
    assert next((part.parent / "raw").glob("*.pcm")).read_bytes() == _pcm(1)


def test_corrupt_manifest_never_allows_open_to_overwrite_audio(tmp_path):
    store = RecordStream(tmp_path)
    store.begin("broken", now=DAY)
    ack = store.append("broken", 0, _pcm(1))
    part = Path(ack["files"][0])
    original = part.read_bytes()
    (part.parent / "manifest.json").write_text("not json")
    restarted = RecordStream(tmp_path)
    restarted.recover()
    with pytest.raises(RecordError) as failed:
        restarted.begin("broken", now=DAY)
    assert failed.value.status == 503 and part.read_bytes() == original


def test_segments_bound_even_a_large_single_chunk_and_max_is_atomic(tmp_path):
    store = RecordStream(tmp_path, segment_seconds=1, max_seconds=2)
    store.begin("limit", now=DAY)
    ack = store.append("limit", 0, _pcm(2))
    assert len(ack["files"]) == 2 and all(item["seconds"] <= 1 for item in ack["audio"])
    with pytest.raises(RecordError) as over:
        store.append("limit", 1, _pcm(1))
    assert over.value.status == 413 and over.value.expected_seq == 1
    assert store.status("limit")["seconds"] == 2
    assert len(list(tmp_path.rglob("*.pcm"))) == 1


def test_markers_are_persistent_idempotent_and_resolve_offline_positions(tmp_path):
    store = RecordStream(tmp_path, segment_seconds=1)
    store.begin("marks", now=DAY)
    first = store.mark("marks", 1500, "关键结论")
    assert first["markers"][0]["position"]["pending"] is True
    assert store.mark("marks", 1500, "关键结论")["status"] == "duplicate"
    store.append("marks", 0, _pcm(1))
    restarted = RecordStream(tmp_path)
    assert len(restarted.status("marks")["markers"]) == 1
    restarted.append("marks", 1, _pcm(1))
    marker = restarted.status("marks")["markers"][0]
    assert marker["at_ms"] == 1500 and marker["at_sample"] == 24000
    assert marker["position"]["segment"] == 2 and marker["position"]["offset_ms"] == 500
    assert marker["position"]["seq"] == 1 and marker["position"]["pending"] is False
    restarted.finish("marks")
    assert restarted.mark("marks", 1500, "关键结论")["status"] == "duplicate"
    with pytest.raises(RecordError) as sealed:
        restarted.mark("marks", 1600)
    assert sealed.value.status == 409


def test_http_get_duplicate_conflict_skip_and_restart(server, tmp_path):
    auth = {"Authorization": "Bearer " + TOKEN}
    assert _request(server, "GET", "/record?session=wire")[0] == 401
    status, body = _request(server, "GET", "/record?session=wire", headers=auth)
    assert status == 404 and json.loads(body)["error"] == "recording session not found"
    _request(server, "POST", "/record?session=wire&open=1", headers=auth)
    _request(server, "POST", "/record?session=wire&seq=0", _pcm(1), auth)  # ACK lost on the board
    server.record_stream = RecordStream(tmp_path / "rec")
    server.record_worker.store = server.record_stream
    status, body = _request(server, "GET", "/record?session=wire", headers=auth)
    payload = json.loads(body)
    assert status == 200 and payload["expected_seq"] == 1 and payload["state"] == "open"
    assert {"files", "markers", "processing_state", "transcript_file", "note_file", "error"} <= payload.keys()
    status, body = _request(server, "POST", "/record?session=wire&seq=0", _pcm(1), auth)
    assert status == 200 and json.loads(body)["status"] == "duplicate"
    assert json.loads(body)["expected_seq"] == 1
    for seq, pcm in ((0, bytes(BYTES_PER_SECOND)), (2, _pcm(1))):
        status, body = _request(server, "POST", "/record?session=wire&seq=%d" % seq, pcm, auth)
        assert status == 409 and json.loads(body)["expected_seq"] == 1
    assert _request(server, "GET", "/record?session=wire", headers={**auth, "Host": "evil.example"})[0] == 403
    assert _request(server, "GET", "/record?session=wire", headers={**auth, "Origin": "http://evil.example"})[0] == 403
    assert _request(server, "GET", "/record?session=wire", headers={**auth, "Sec-Fetch-Site": "cross-site"})[0] == 403


@pytest.mark.parametrize("marker", [{"at_ms": -1}, {"at_ms": True}, {"at_ms": 1.5},
                                     {"at_ms": "1"}, {"at_ms": 0, "label": "x" * 121},
                                     {"at_ms": 0, "label": "a\nb"}, {"label": "missing"}, []])
def test_http_mark_rejects_invalid_json_values_without_pcm(server, marker):
    auth = {"X-Jarvis-Token": TOKEN, "Content-Type": "application/json"}
    _request(server, "POST", "/record?session=badmark&open=1", headers=auth)
    status, _body = _request(server, "POST", "/record?session=badmark&mark=1", json.dumps(marker).encode(), auth)
    assert status == 400
    status = server.record_stream.status("badmark")
    assert status["expected_seq"] == 0 and status["files"] == [] and status["markers"] == []


def test_http_mark_deduplicates_and_never_changes_upload_cursor(server):
    auth = {"X-Jarvis-Token": TOKEN}
    _request(server, "POST", "/record?session=httpmark&open=1", headers=auth)
    _request(server, "POST", "/record?session=httpmark&seq=0", _pcm(1), auth)
    marker = json.dumps({"at_ms": 500, "label": "重点"}).encode()
    status, body = _request(server, "POST", "/record?session=httpmark&mark=1", marker, auth)
    assert status == 200 and json.loads(body)["status"] == "marked"
    status, body = _request(server, "POST", "/record?session=httpmark&mark=1", marker, auth)
    assert status == 200 and json.loads(body)["status"] == "duplicate"
    assert json.loads(body)["expected_seq"] == 1 and json.loads(body)["seconds"] == 1
    assert len(list(server.notes.recordings_dir.rglob("*.pcm"))) == 1


@pytest.mark.parametrize(("query", "body", "extra", "expected"), [
    ("open=1", b"audio", {}, 400),
    ("open=1", b"", {"Content-Length": "8388609"}, 413),
    ("open=1", b"", {"Transfer-Encoding": "chunked"}, 400),
    ("seq=0", b"\x01", {}, 400),
    ("seq=0", b"RIFF" + bytes(100), {}, 415),
    ("seq=0", _pcm(1), {"Content-Type": "audio/wav"}, 415),
    ("seq=0", _pcm(1), {"Content-Type": "audio/pcm;rate=8000"}, 415),
    ("seq=0", _pcm(1), {"Content-Type": "audio/pcm;channels=2"}, 415),
    ("seq=0", b"", {"Content-Length": "8388609"}, 413),
    ("mark=1&seq=0", b"{}", {}, 400),
])
def test_record_format_control_and_body_limits_remain_enforced(server, query, body, extra, expected):
    auth = {"X-Jarvis-Token": TOKEN}
    _request(server, "POST", "/record?session=format&open=1", headers=auth)
    status, _ = _request(server, "POST", "/record?session=format&" + query, body, {**auth, **extra})
    assert status == expected
    assert server.record_stream.status("format")["expected_seq"] == 0


def test_final_is_immediate_async_and_short_turn_works_while_asr_waits(server, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    long_calls, typed = [], []

    def transcribe(path):
        if Path(path).name == "async.wav":
            long_calls.append(path)
            entered.set()
            assert release.wait(5)
            return "这是一场后台录音的完整转写", 0, "fake"
        return "普通短句", 0, "fake"

    monkeypatch.setattr(server.asr_manager, "transcribe", transcribe)
    monkeypatch.setattr(server.asr_manager, "transcribe_recording", transcribe)
    monkeypatch.setattr(CursorInjector, "inject_text", lambda text: typed.append(text) or True)
    auth = {"X-Jarvis-Token": TOKEN}
    pcm = struct.pack("<hh", -1000, 1000) * 8000
    server.turn_lock.acquire()
    try:
        assert _request(server, "POST", "/record?session=async&open=1", headers=auth)[0] == 200
        assert _request(server, "POST", "/record?session=async&seq=0", pcm, auth)[0] == 200
        status, body = _request(server, "POST", "/record?session=async&final=1", headers=auth)
        assert status == 200 and json.loads(body)["processing_state"] == "queued"
        assert json.loads(body)["state"] == "finalized" and not release.is_set()
    finally:
        server.turn_lock.release()
    try:
        assert entered.wait(2)
        status, body = _request(server, "POST", "/record?session=async&final=1", headers=auth)
        assert status == 200 and json.loads(body)["processing_state"] == "transcribing"
        status, body = _request(server, "POST", "/chat?mode=raw", pcm, auth)
        size = struct.unpack("!I", body[:4])[0]
        meta = json.loads(body[4:4 + size])
        assert status == 200 and meta["kind"] == "ok" and meta["typed"] == "普通短句"
        assert typed == ["普通短句"]
    finally:
        release.set()
    assert server.record_worker.wait(5)
    assert server.record_stream.status("async")["processing_state"] == "ready"
    assert len(long_calls) == 1
    assert not Path(long_calls[0]).exists()  # Only the ASR temp copy was removed.
    assert Path(server.record_stream.status("async")["file"]).exists()
    _request(server, "POST", "/record?session=async&final=1", headers=auth)
    assert len(long_calls) == 1


def test_http_processing_error_is_queryable_and_explicit_retry_is_async(server, monkeypatch):
    calls = []

    def unavailable(path):
        calls.append(path)
        return "", 0, "none"

    monkeypatch.setattr(server.asr_manager, "transcribe_recording", unavailable)
    pcm = struct.pack("<hh", -1000, 1000) * 8000
    auth = {"X-Jarvis-Token": TOKEN}
    _request(server, "POST", "/record?session=retryjob&open=1", headers=auth)
    _request(server, "POST", "/record?session=retryjob&seq=0", pcm, auth)
    _request(server, "POST", "/record?session=retryjob&final=1", headers=auth)
    assert server.record_worker.wait(5)
    status, body = _request(server, "GET", "/record?session=retryjob", headers=auth)
    payload = json.loads(body)
    assert status == 200 and payload["processing_state"] == "error" and payload["error"] == "asr_unavailable"
    assert all(Path(path).exists() for path in payload["files"])
    _request(server, "POST", "/record?session=retryjob&final=1", headers=auth)
    assert len(calls) == 1
    monkeypatch.setattr(server.asr_manager, "transcribe_recording", lambda path: ("重试后得到完整转写", 0, "fake"))
    status, body = _request(server, "POST", "/record?session=retryjob&retry=1", headers=auth)
    assert status == 200 and json.loads(body)["processing_state"] == "queued"
    assert server.record_worker.wait(5)
    assert server.record_stream.status("retryjob")["processing_state"] == "ready"
