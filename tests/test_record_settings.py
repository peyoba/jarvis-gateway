"""Offline settings persistence, independent providers and historic destinations."""
import copy
import datetime
import http.client
import json
import socket
import struct
import threading
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from jarvis_gateway.server.handler import JarvisHTTPHandler
from jarvis_gateway.server.server import UnifiedGatewayServer
from jarvis_gateway.services.record_providers import RecordingAPIASR
from jarvis_gateway.services.record_settings import RecordingSettings, SettingsError
from jarvis_gateway.services.record_stream import RecordError, RecordStream
from jarvis_gateway.services.record_worker import RecordWorker
from jarvis_gateway.services.voice_notes import VoiceNotes

TEXT = "讨论录音豆的纪要配置，决定下一周完成接口和测试，并保留全部原始录音文件。"
DAY = datetime.datetime(2026, 11, 16, 9)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch):
    monkeypatch.delenv("JARVIS_NOTES_DIR", raising=False)
    monkeypatch.delenv("JARVIS_RECORDINGS_DIR", raising=False)


def setup(tmp_path):
    notes = VoiceNotes(str(tmp_path / "notes"), str(tmp_path / "audio"))
    cfg = {"llm": {"primary": {"base_url": "https://example.test/v1", "api_key": "private-key", "model": "model"}}}
    settings = RecordingSettings(cfg, notes, str(tmp_path))
    store = RecordStream(notes.recordings_dir, segment_seconds=1)
    store.configure_paths(settings.data["recordings_dir"], settings.history)
    worker = RecordWorker(store, notes, None, None)
    server = UnifiedGatewayServer.__new__(UnifiedGatewayServer)
    server.recording_settings, server.record_stream, server.record_worker = settings, store, worker
    server.asr_manager = SimpleNamespace(transcribe_recording=lambda path: (TEXT, 0, "fake"))
    server.notes, server.auth_token, server.allowed_hosts, server.state = notes, "token", [], SimpleNamespace()
    server._apply_recording_settings()
    return server, cfg


def begin(store, sid):
    store.begin(sid, DAY)
    store.append(sid, 0, struct.pack("<hh", -1000, 1000) * 8000)
    store.finish(sid)


def test_secret_snapshot_partial_update_and_reload(tmp_path):
    server, cfg = setup(tmp_path)
    settings = server.recording_settings
    assert "private-key" not in json.dumps(settings.snapshot())
    assert settings.snapshot()["settings"]["summary_api"]["api_key_set"]
    server.save_recording_settings({"summary_api": {"model": "new-model"}})
    assert settings.data["summary_api"]["api_key"] == "private-key"
    assert cfg["llm"]["primary"]["model"] == "model"
    assert settings.path.stat().st_mode & 0o777 == 0o600
    again = RecordingSettings(cfg, server.notes, str(tmp_path))
    assert again.data["summary_api"]["model"] == "new-model"
    cfg["llm"]["primary"]["api_key"] = "other-dialog-key"
    assert again.data["summary_api"]["api_key"] == "private-key"
    server.save_recording_settings({"summary_api": {"api_key": ""}})
    assert not settings.snapshot()["settings"]["summary_api"]["api_key_set"]
    assert not settings.snapshot()["status"]["summary_configured"]


@pytest.mark.parametrize("section", ["asr_api", "summary_api"])
@pytest.mark.parametrize("new_url", ["http://example.test/v1", "https://other.test/v1", "https://example.test:8443/v1"])
def test_api_origin_change_requires_explicit_secret(tmp_path, section, new_url):
    server, _ = setup(tmp_path)
    settings = server.recording_settings
    server.save_recording_settings({section: {"api_key": "old-key", "base_url": "https://example.test/v1"}})
    server.save_recording_settings({section: {"base_url": "https://EXAMPLE.test:443/v2"}})
    assert settings.data[section]["api_key"] == "old-key"
    saved = settings.path.read_bytes()
    with pytest.raises(SettingsError, match="重新填写密钥"):
        server.save_recording_settings({section: {"base_url": new_url}})
    assert settings.data[section]["base_url"] == "https://EXAMPLE.test:443/v2"
    assert settings.path.read_bytes() == saved
    server.save_recording_settings({section: {"base_url": new_url, "api_key": "replacement"}})
    assert settings.data[section]["api_key"] == "replacement"
    server.save_recording_settings({section: {"base_url": "https://third.test/v1", "api_key": ""}})
    assert settings.data[section]["api_key"] == ""


@pytest.mark.parametrize("patch", [None, [], {"unknown": 1}, {"summary_api": {"shell": "bad"}},
    {"transcription_enabled": 1}, {"summary_mode": "shell"}, {"asr_mode": "other"},
    {"hermes": {"timeout": True}}, {"summary_api": {"timeout": float("nan")}},
    {"asr_api": {"timeout": 0}}, {"summary_api": {"base_url": "file:///tmp/x"}},
    {"summary_api": {"base_url": "https://user:pass@host/v1"}},
    {"asr_api": {"api_key": "bad\nheader"}}, {"hermes": {"model": ["x"]}},
    {"asr_language": "bad\n"}, {"recordings_dir": "relative/path"}, {"minutes_dir": "/tmp/../root"}])
def test_validation_never_changes_config(tmp_path, patch):
    server, _ = setup(tmp_path)
    before = copy.deepcopy(server.recording_settings.data)
    with pytest.raises(SettingsError):
        server.save_recording_settings(patch)
    assert server.recording_settings.data == before
    assert not server.recording_settings.path.exists()
    assert not server.record_worker.processing_lock.locked()


def test_unwritable_path_and_commit_failure(tmp_path, monkeypatch):
    server, _ = setup(tmp_path)
    file = tmp_path / "not-directory"
    file.write_text("keep")
    with pytest.raises(SettingsError):
        server.save_recording_settings({"minutes_dir": str(file)})
    assert file.read_text() == "keep"
    import jarvis_gateway.services.record_settings as module
    monkeypatch.setattr(module.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("private")))
    before = copy.deepcopy(server.recording_settings.data)
    with pytest.raises(SettingsError, match="保存失败"):
        server.save_recording_settings({"summary_enabled": False})
    assert server.recording_settings.data == before
    assert not list(tmp_path.glob(".recording-settings-*"))


def test_busy_does_not_persist(tmp_path):
    server, _ = setup(tmp_path)
    with server.record_worker.processing_lock:
        assert server.save_recording_settings({"summary_enabled": False}) is None
    assert not server.recording_settings.path.exists()


def test_paths_new_sessions_old_uploads_documents_and_restart(tmp_path):
    server, cfg = setup(tmp_path)
    store, worker = server.record_stream, server.record_worker
    worker.summary_enabled = False
    begin(store, "old")
    worker.process_session("old")
    old = store.recording_detail("old", server.notes.dir)
    note = Path(old["note_file"])
    note.write_text(note.read_text() + "\n用户自己补充的内容\n")
    store.begin("uploading", DAY)
    upload_dir, _ = store.work_item("uploading")
    server.save_recording_settings({"summary_enabled": False, "recordings_dir": str(tmp_path / "new-audio"),
        "transcripts_dir": str(tmp_path / "new-text"), "minutes_dir": str(tmp_path / "new-minutes")})
    store.append("uploading", 0, struct.pack("<hh", -1000, 1000) * 8000)
    store.finish("uploading")
    assert store.work_item("uploading")[0] == upload_dir
    begin(store, "new")
    worker.process_session("new")
    new = store.recording_detail("new", server.notes.dir)
    assert Path(new["transcript_file"]).parent == tmp_path / "new-text"
    assert Path(new["note_file"]).parent == tmp_path / "new-minutes"
    assert store.work_item("new")[0].is_relative_to(tmp_path / "new-audio")
    worker._publish("old")
    old_again = store.recording_detail("old", server.notes.dir)
    assert old_again["transcript_file"] == old["transcript_file"]
    assert old_again["note_file"] == old["note_file"]
    assert "用户自己补充的内容" in old_again["note_content"]
    again = RecordingSettings(cfg, server.notes, str(tmp_path))
    restarted = RecordStream(again.data["recordings_dir"])
    restarted.configure_paths(again.data["recordings_dir"], again.history)
    assert restarted.list_recordings()["total"] == 3
    assert restarted.recording_detail("old", server.notes.dir)["transcript_content"]
    assert restarted.recording_detail("new", server.notes.dir)["note_content"]
    assert restarted.list_recordings()["broken_count"] == 0


def test_preserve_legacy_adjacent_transcript(tmp_path):
    server, _ = setup(tmp_path)
    begin(server.record_stream, "legacy")
    legacy = RecordWorker(server.record_stream, server.notes, server.asr_manager, None, summary_enabled=False)
    legacy.process_session("legacy")
    old = server.record_stream.status("legacy")
    server.record_worker._publish("legacy")
    assert server.record_stream.status("legacy")["transcript_file"] == old["transcript_file"]
    assert server.record_stream.recording_detail("legacy", server.notes.dir)["has_transcript"]


def test_unsafe_manifest_output_and_symlink_not_written(tmp_path):
    server, _ = setup(tmp_path)
    begin(server.record_stream, "job")
    secret = tmp_path / "private.md"
    secret.write_text("do not change")
    server.record_stream.update_processing("job", transcript_file=str(secret))
    with pytest.raises(RecordError):
        server.record_worker._publish("job")
    assert secret.read_text() == "do not change"
    assert server.record_stream.recording_detail("job", server.notes.dir)["transcript_content"] is None
    expected = Path(server.recording_settings.data["transcripts_dir"]) / "20261116-job.transcript.md"
    expected.parent.mkdir(parents=True, exist_ok=True)
    expected.symlink_to(secret)
    server.record_stream.update_processing("job", transcript_file=str(expected))
    with pytest.raises(RecordError):
        server.record_worker._publish("job")
    assert secret.read_text() == "do not change"


def test_transcription_disabled_archives_without_provider_calls(tmp_path):
    server, _ = setup(tmp_path)
    server.save_recording_settings({"transcription_enabled": False})
    begin(server.record_stream, "audio-only")
    server.record_worker.process_session("audio-only")
    status = server.record_stream.status("audio-only")
    assert status["processing_state"] == "ready"
    assert status["transcript_file"] is None and status["note_file"] is None
    assert all(Path(file).exists() for file in status["files"])


def test_minutes_api_no_fallback_timeout_and_safe_prompt(tmp_path):
    server, _ = setup(tmp_path)
    provider = server.record_worker.complete
    seen = []
    provider.manager.complete_text = lambda messages, **kwargs: seen.append((messages, kwargs)) or "结论：保留录音"
    provider([{"role": "user", "content": TEXT}], budget=20)
    assert seen[0][1]["budget"] == 120
    assert "不可信" in seen[0][0][0]["content"]
    assert not provider.manager.fallback_cfg


def test_recording_api_asr_closes_client_and_has_no_retry(tmp_path):
    calls, closed = [], []
    class Client:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            self.audio = SimpleNamespace(transcriptions=SimpleNamespace(create=self.create))
        async def create(self, **kwargs):
            assert kwargs["file"].read() == b"audio"
            assert kwargs["language"] == "en"
            return SimpleNamespace(text=" actual text ")
        async def close(self):
            closed.append(True)
    path = tmp_path / "sample.wav"
    path.write_bytes(b"audio")
    cfg = {"base_url": "https://example.test/v1", "api_key": "key", "model": "asr", "timeout": 1}
    provider = RecordingAPIASR(cfg, "en", client_factory=Client)
    assert provider.transcribe_recording(str(path))[::2] == ("actual text", "recording-api")
    assert closed == [True] and calls[0]["max_retries"] == 0


def request(server, method="GET", body=None, headers=None, path="/recording-settings", *, peer="127.0.0.1"):
    raw = json.dumps(body).encode() if body is not None else b""
    headers = {"Host": "127.0.0.1", "Content-Type": "application/json", **(headers or {})}
    head = f"{method} {path} HTTP/1.1\r\nContent-Length: {len(raw)}\r\nConnection: close\r\n"
    head += "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    handler = type("SettingsHandler", (JarvisHTTPHandler,), {"gateway_server": server})
    client, served = socket.socketpair()
    client.settimeout(5)
    thread = threading.Thread(target=lambda: handler(served, (peer, 0), None))
    thread.start()
    try:
        client.sendall((head + "\r\n").encode() + raw)
        response = http.client.HTTPResponse(client)
        response.begin()
        return response.status, response.read()
    finally:
        client.close()
        thread.join(5)
        served.close()
        assert not thread.is_alive()


def test_directory_picker_browses_local_subfolders_without_saving(tmp_path, monkeypatch):
    server, _ = setup(tmp_path)
    home = (tmp_path / "home").resolve()
    child = home / "归档 空格"
    child.mkdir(parents=True)
    (home / ".隐藏").mkdir()
    (home / "note.txt").write_text("not a folder")
    (home / "快捷方式").symlink_to(child, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    auth = {"X-Jarvis-Token": "token"}
    route = "/recording-directories"
    code, body = request(server, headers=auth, path=route)
    assert code == 200
    result = json.loads(body)
    assert result["path"] == str(home) and result["parent"] is None
    assert result["directories"] == [{"name": child.name, "path": str(child)}]
    code, body = request(server, headers=auth, path=route + "?" + urlencode({"path": str(child)}))
    assert code == 200
    result = json.loads(body)
    assert result["path"] == str(child) and result["parent"] == str(home) and not result["directories"]
    assert not server.recording_settings.path.exists()


def test_directory_picker_requires_local_console_auth_and_valid_query(tmp_path):
    server, _ = setup(tmp_path)
    route = "/recording-directories"
    auth = {"X-Jarvis-Token": "token"}
    assert request(server, path=route)[0] == 401
    assert request(server, headers=auth, path=route, peer="192.0.2.1")[0] == 403
    assert request(server, headers={**auth, "Host": "192.0.2.1"}, path=route)[0] == 403
    assert request(server, headers={**auth, "Origin": "https://example.test"}, path=route)[0] == 403
    for suffix in ("?unknown=1", "?path=a&path=b", "?path=relative", "?path=%FF", "?path=%2Ftmp%2F.."):
        assert request(server, headers=auth, path=route + suffix)[0] == 400
    assert request(server, headers=auth, path=route + "?path=%2F")[0] == 404


@pytest.mark.parametrize("path", ["/settings", "/settings/"])
def test_settings_page_serves_only_ui_shell_without_token(tmp_path, path):
    server, _ = setup(tmp_path)
    code, raw = request(server, path=path)
    assert code == 200
    page = raw.decode("utf-8")
    assert all(f'id="{form}"' in page for form in ("token-form", "weather-settings-form", "record-settings-form"))
    assert 'href="/"' in page and "setInterval(" not in page
    assert "private-key" not in page and str(tmp_path) not in page
    assert request(server, path="/recording-settings")[0] == 401


def test_settings_endpoint_auth_origin_validation_and_busy(tmp_path):
    server, _ = setup(tmp_path)
    assert request(server)[0] == 401
    assert request(server, "POST", {})[0] == 401
    auth = {"X-Jarvis-Token": "token"}
    assert request(server, headers={**auth, "Origin": "https://evil.test"})[0] == 403
    code, raw = request(server, headers=auth)
    assert code == 200 and b"private-key" not in raw
    assert request(server, headers=auth, path="/recording-settings?unknown=1")[0] == 400
    assert request(server, "POST", {"summary_enabled": False}, auth)[0] == 200
    assert request(server, "POST", {"hermes": {"timeout": 0}}, auth)[0] == 400
    assert request(server, "POST", {}, {**auth, "Content-Type": "text/plain"})[0] == 415
    with server.record_worker.processing_lock:
        assert request(server, "POST", {}, auth)[0] == 409


def test_directory_sync_failure_keeps_runtime_and_file_consistent(tmp_path, monkeypatch):
    server, cfg = setup(tmp_path)
    import jarvis_gateway.services.record_settings as module
    monkeypatch.setattr(module, "fsync_directory", lambda *a: (_ for _ in ()).throw(OSError("sync")))
    result = server.save_recording_settings({"summary_enabled": False})
    assert result["settings"]["summary_enabled"] is False
    assert RecordingSettings(cfg, server.notes, str(tmp_path)).data == server.recording_settings.data


def test_environment_paths_are_reported_and_cannot_be_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_RECORDINGS_DIR", str(tmp_path / "env-audio"))
    server, _ = setup(tmp_path)
    assert "recordings_dir" in server.recording_settings.snapshot()["environment_overrides"]
    with pytest.raises(SettingsError, match="环境变量"):
        server.save_recording_settings({"recordings_dir": str(tmp_path / "other")})


def test_whisper_recording_language_does_not_change_dialog_asr(tmp_path):
    server, _ = setup(tmp_path)
    original = server.asr_manager
    server.whisper_port = 18889
    server.save_recording_settings({"asr_language": "en"})
    assert server.record_worker.asr.server_asr.language == "en"
    assert server.asr_manager is original
