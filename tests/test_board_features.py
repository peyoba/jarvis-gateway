"""开发板专用接口：待机页、屏上推图、OTA 固件下发、语音速记与录音豆。"""

import copy
import datetime
import hashlib
import http.client
import json
import socket
import struct
import threading
import wave

import pytest

from jarvis_gateway import ip_sync
from jarvis_gateway.actions.injector import CursorInjector
from jarvis_gateway.config import DEFAULT_CONFIG, ConfigError, validate_config
from jarvis_gateway.server.board import BoardLink
from jarvis_gateway.server.server import UnifiedGatewayServer
from jarvis_gateway.services.firmware import APP_DESC_MAGIC, BIN_URL, FirmwareStore
from jarvis_gateway.services.screen_push import (
    ScreenPush,
    idle_payload,
    token_page_payload,
    wants_chart,
    weather_brief,
)
from jarvis_gateway.services.voice_notes import VoiceNotes, split_trigger

TOKEN = "board-feature-secret"
NOON = datetime.datetime(2026, 11, 8, 12, 30)


def _image(version=b"999.0.3", body=b"\x00" * 256):
    head = bytearray(96)
    head[32:36] = APP_DESC_MAGIC.to_bytes(4, "little")
    head[48:48 + len(version)] = version
    return bytes(head) + body


# ---------- 语音速记 / 录音豆 ----------

@pytest.mark.parametrize(("text", "body", "matched"), [
    ("记一下，明天上午改原理图", "明天上午改原理图", True),
    ("帮我记下买 0603 电阻", "买 0603 电阻", True),
    ("画个用量图。", "画个用量图", False),
    ("今天记一下天气", "今天记一下天气", False),
])
def test_split_trigger(text, body, matched):
    assert split_trigger(text) == (body, matched)


def test_quick_note_groups_by_day_and_skips_repeats(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    assert notes.capture_quick("记一下 改原理图", now=NOON) == "已记下：改原理图。"
    assert notes.capture_quick("记一下 改原理图", now=NOON) == "这条已经记过了。"
    assert notes.capture_quick("记一下 改原理图 R12", now=NOON) == "已记下：改原理图 R12。"
    assert notes.capture_quick("记一下", now=NOON) == "要记什么呢？我在听。"
    assert notes.capture_quick("今天天气不错", now=NOON) is None
    notes.capture_quick("记一下 第二天", now=NOON + datetime.timedelta(days=1))

    text = notes.quick_path.read_text(encoding="utf-8")
    assert text == (
        "# 语音速记\n\n## 2026-11-08\n- 12:30 改原理图\n- 12:30 改原理图 R12\n"
        "\n## 2026-11-09\n- 12:30 第二天\n"
    )


def test_voice_bean_adds_length_and_summary(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    long_text = "今天想到待机页可以加一行天气。" + "后面是很长的补充说明" * 6
    assert notes.capture_bean(long_text, 125, now=NOON).startswith("已存录音豆：2 分 05 秒")
    assert notes.capture_bean(long_text, 125, now=NOON) == "这条已经记过了。"
    assert notes.capture_bean("嗯", 1, now=NOON) is None

    lines = notes.bean_path.read_text(encoding="utf-8").splitlines()
    assert lines[:3] == ["# 录音豆", "", "## 2026-11-08"]
    assert lines[3].startswith("- 12:30（2:05，")
    assert lines[4] == "  - 摘要：今天想到待机页可以加一行天气。"


def test_note_write_failure_is_a_spoken_reply(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    notes = VoiceNotes(str(blocker))  # 目录位置被普通文件占了
    assert notes.capture_quick("记一下 测试") == "速记没写进去，请检查笔记目录。"


def test_bean_clip_is_saved_as_16k_mono_wav(tmp_path):
    notes = VoiceNotes(str(tmp_path), recordings_dir=str(tmp_path / "rec"))
    clip = notes.save_clip(bytes(32000 * 2), 2, now=NOON)
    assert clip is not None
    assert clip.parent == tmp_path / "rec"
    assert clip.name == "bean-" + hashlib.sha256(bytes(32000 * 2)).hexdigest() + ".wav"
    with wave.open(str(clip)) as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 16000)
        assert wf.getnframes() == 32000


def test_bean_clip_is_content_idempotent_and_rejects_odd_pcm(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    first = notes.save_clip(bytes(32000), 1, now=NOON)
    second = notes.save_clip(bytes(32000), 1, now=NOON + datetime.timedelta(days=1))
    different = notes.save_clip(b"\x01\x00" * 16000, 1, now=NOON)
    assert first.parent == tmp_path / "recordings"
    assert first == second and different != first
    assert len(list(notes.recordings_dir.glob("*.wav"))) == 2
    assert notes.save_clip(b"", 0, now=NOON) is None
    assert notes.save_clip(b"\x00\x01\x02", 0, now=NOON) is None


def test_bean_renders_audio_and_digest_lines(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    clip = notes.save_clip(bytes(32000), 1, now=NOON)
    text = "今天和供应商对齐了散热方案。" + "后面还有一段补充说明" * 8
    receipt = notes.capture_bean(text, 70, now=NOON, clip=clip,
                                 digest=["议题：散热方案选型", "待办：周五前给出样机"])
    assert receipt.startswith("已存录音豆：1 分 10 秒，")
    assert receipt.endswith("（含纪要）。")

    lines = [line for line in notes.bean_path.read_text(encoding="utf-8").splitlines()
             if not line.strip().startswith("<!-- jarvis-bean:")]
    assert lines[:3] == ["# 录音豆", "", "## 2026-11-08"]
    assert lines[3].startswith("- 12:30（1:10，")
    assert lines[4] == "  - 摘要：今天和供应商对齐了散热方案。"
    assert lines[5] == "  - 音频：recordings/" + clip.name
    assert lines[6] == "  - 纪要："
    assert lines[7] == "    - 议题：散热方案选型"
    assert lines[8] == "    - 待办：周五前给出样机"
    assert len(lines) == 9


def test_bean_without_digest_keeps_old_receipt(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    assert notes.capture_bean("记住这句话", 2, now=NOON, digest=[]) == "已存录音豆：2 秒，5 字。"


# ---------- 固件 ----------

def test_firmware_reads_version_from_image(tmp_path):
    path = tmp_path / "muse-gadget.bin"
    path.write_bytes(_image())
    info = FirmwareStore(str(path)).latest()
    assert info["version"] == "999.0.3"
    assert info["size"] == path.stat().st_size
    assert info["url"] == BIN_URL
    assert len(info["sha256"]) == 64


def test_firmware_rejects_missing_or_foreign_files(tmp_path):
    assert FirmwareStore("").latest() is None
    assert FirmwareStore(str(tmp_path / "none.bin")).latest() is None
    other = tmp_path / "other.bin"
    other.write_bytes(b"\x00" * 200)
    assert FirmwareStore(str(other)).latest() is None


def test_firmware_cache_follows_rebuilds(tmp_path):
    path = tmp_path / "muse-gadget.bin"
    path.write_bytes(_image(b"1.0.0"))
    store = FirmwareStore(str(path))
    assert store.latest()["version"] == "1.0.0"
    path.write_bytes(_image(b"1.0.1", body=b"\x01" * 300))
    assert store.latest()["version"] == "1.0.1"


# ---------- 待机页 / 屏上推图 ----------

def test_idle_payload_fields():
    payload = idle_payload(
        {"total_str": "12.3万", "total_normalized_str": "4.5万", "source": "OpenToken",
         "scope": "today_tools", "health": "partial", "basis": "with_cache"},
        {"query_ok": True, "location": "武汉", "temperature": "15", "description": "Light drizzle"},
        7, now=NOON,
    )
    assert payload == {"now": "12:30", "date": "2026-11-08", "weather": "武汉 15度 细雨",
                       "tokens": "12.3万", "tokens_norm": "4.5万", "turns": 7,
                       "token_source": "OpenToken", "token_scope": "today_tools",
                       "token_health": "partial", "token_basis": "with_cache"}
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) < 512


def test_idle_payload_bounds_utf8_and_does_not_invent_cache_breakdown():
    payload = idle_payload(
        {"total_str": "123", "total_normalized_str": "123", "source": "GatewayUsage",
         "scope": "today_gateway", "health": "degraded", "basis": "known_usage"},
        {"query_ok": True, "location": "武" * 1000, "temperature": "15", "description": "unknown" * 1000},
        99999999999999999, now=NOON,
    )
    assert payload["tokens_norm"] == ""
    assert len(payload["weather"].encode("utf-8")) <= 45
    assert len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) < 512
    assert payload["token_scope"] == "today_gateway"


def test_idle_payload_retains_the_token_snapshot_date():
    payload = idle_payload({"date": "2026-11-07", "health": "stale"}, {}, 0, now=NOON)
    assert payload["date"] == "2026-11-07" and payload["token_health"] == "stale"


def test_weather_brief_hides_failed_lookup():
    assert weather_brief({"query_ok": False, "temperature": "--", "description": "--"}) == ""


@pytest.mark.parametrize(("text", "expected"), [
    ("画个用量图", True), ("给我看下图表", True), ("画张用辆图", True),
    ("今天天气怎么样", False), ("帮我查地图", False),
])
def test_wants_chart(text, expected):
    assert wants_chart(text) is expected


def test_screen_queue_keeps_only_newest(tmp_path):
    screen = ScreenPush(tmp_path)
    assert screen.pop_image() is None
    screen.push_image("http://x/a.jpg")
    screen.push_image("http://x/b.jpg")
    assert screen.pop_image() == {"url": "http://x/b.jpg", "row": -1}
    assert screen.pop_image() is None


def test_chart_file_blocks_path_traversal(tmp_path):
    screen = ScreenPush(tmp_path / "charts")
    (tmp_path / "secret.jpg").write_bytes(b"x")
    (tmp_path / "charts").mkdir()
    (tmp_path / "charts" / "ok.jpg").write_bytes(b"x")
    assert screen.chart_file("ok.jpg") is not None
    assert screen.chart_file("../secret.jpg") is None
    assert screen.chart_file("ok.txt") is None


def test_render_tokens_writes_baseline_jpeg(tmp_path):
    image = pytest.importorskip("PIL.Image")
    path = ScreenPush(tmp_path).render_tokens(
        {"total": 123456, "total_normalized": 45678, "tools": {"Claude": 100000, "TOTAL": 1}}, now=NOON,
    )
    with image.open(path) as img:
        assert img.format == "JPEG"
        assert img.size == (320, 240)
        assert not img.info.get("progressive")


def test_config_rejects_non_string_board_fields():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["board"]["firmware_bin"] = None
    with pytest.raises(ConfigError, match="board.firmware_bin"):
        validate_config(cfg)


def test_config_accepts_recordings_dir_but_only_as_a_string():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    assert cfg["board"]["recordings_dir"] == ""
    cfg["board"]["recordings_dir"] = "/tmp/rec"
    validate_config(cfg)
    cfg["board"]["recordings_dir"] = 1
    with pytest.raises(ConfigError, match="board.recordings_dir"):
        validate_config(cfg)


def test_config_defaults_to_short_and_long_recording_budgets():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    assert cfg["board"]["short_max_seconds"] == 60
    assert cfg["board"]["bean_max_seconds"] == 120
    validate_config(cfg)
    cfg["board"]["short_max_seconds"] = 90
    cfg["board"]["bean_max_seconds"] = 180
    validate_config(cfg)


def test_config_rejects_inverted_or_non_integer_recording_budgets():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["board"]["short_max_seconds"] = 300
    cfg["board"]["bean_max_seconds"] = 60
    with pytest.raises(ConfigError, match="board.short_max_seconds"):
        validate_config(cfg)
    for bad in (0, True, "60", 601):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["board"]["short_max_seconds"] = bad
        with pytest.raises(ConfigError, match="board.short_max_seconds"):
            validate_config(cfg)


# ---------- 写开发板地址时一并写访问令牌 ----------

class _Push:
    def __init__(self, ok=True):
        self.ok = ok
        self.calls = []

    def __call__(self, ip, token="", port=None, wait=4.0):
        self.calls.append((ip, token))
        return self.ok, "cmd hatch.host -> ok", "/dev/x"


def _link(tmp_path, push, token=TOKEN):
    return BoardLink(run_dir=tmp_path, push=push, lan_ip=lambda: "10.0.0.7",
                     find_port=lambda: "/dev/x", token=token)


def test_sync_writes_token_and_records_only_a_fingerprint(tmp_path):
    push = _Push()
    link = _link(tmp_path, push)
    assert link.snapshot()["token"] == "pending"

    assert link.sync("")["started"] is True
    link.wait(2)

    assert push.calls == [("10.0.0.7", TOKEN)]
    assert link.snapshot()["token"] == "synced"
    stored = "".join(p.read_text(encoding="utf-8") for p in tmp_path.iterdir())
    assert TOKEN not in stored


def test_new_token_is_written_even_when_address_is_unchanged(tmp_path):
    ip_sync.write_applied("10.0.0.7", tmp_path)
    push = _Push()
    link = _link(tmp_path, push)

    assert link.sync("")["started"] is True  # 地址没变，但令牌还没写过
    link.wait(2)
    assert push.calls == [("10.0.0.7", TOKEN)]


def test_sync_is_skipped_once_address_and_token_are_current(tmp_path):
    ip_sync.write_applied("10.0.0.7", tmp_path)
    ip_sync.write_applied_token(ip_sync.token_fingerprint(TOKEN), tmp_path)
    push = _Push()
    link = _link(tmp_path, push)

    assert link.sync("")["skipped"] is True
    assert push.calls == []


def test_changed_token_goes_back_to_pending(tmp_path):
    ip_sync.write_applied_token(ip_sync.token_fingerprint("old-token"), tmp_path)
    assert _link(tmp_path, _Push()).snapshot()["token"] == "pending"


def test_failed_sync_does_not_record_the_token(tmp_path):
    link = _link(tmp_path, _Push(ok=False))
    link.sync("")
    link.wait(2)
    assert link.snapshot()["token"] == "pending"


def test_gateway_without_token_writes_only_the_address(tmp_path):
    push = _Push()
    link = _link(tmp_path, push, token="")
    assert link.snapshot()["token"] == "none"

    link.sync("")
    link.wait(2)
    assert push.calls == [("10.0.0.7", "")]
    assert not (tmp_path / ip_sync.TOKEN_STATE_NAME).exists()


def test_server_passes_its_auth_token_to_the_board_link(gateway):
    assert gateway.board._token == TOKEN


# ---------- 走真实的 HTTP 处理器（socketpair，不监听端口） ----------

@pytest.fixture()
def gateway(tmp_path, monkeypatch):
    firmware = tmp_path / "muse-gadget.bin"
    firmware.write_bytes(_image())
    monkeypatch.setenv("JARVIS_NOTES_DIR", str(tmp_path / "notes"))
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["gateway"].update({"host": "127.0.0.1", "auth_token": TOKEN})
    cfg["board"]["firmware_bin"] = str(firmware)
    server = UnifiedGatewayServer(cfg, project_root=str(tmp_path))
    monkeypatch.setattr(server.tts, "synthesize", lambda text: bytes(3200))
    return server


def _request(server, method, path, body=None, headers=None):
    body = body or b""
    head = "%s %s HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\nConnection: close\r\n" % (
        method, path, len(body))
    for name, value in (headers or {}).items():
        head += "%s: %s\r\n" % (name, value)
    client, served = socket.socketpair()
    handler_cls = server.create_handler_class()
    worker = threading.Thread(target=lambda: (handler_cls(served, ("127.0.0.1", 0), None), served.close()))
    worker.start()
    client.sendall(head.encode("utf-8") + b"\r\n" + body)
    resp = http.client.HTTPResponse(client)
    resp.begin()
    payload = resp.read()
    client.close()
    worker.join(timeout=5)
    return resp.status, payload


def _meta(body):
    size = struct.unpack("!I", body[:4])[0]
    return json.loads(body[4:4 + size].decode("utf-8"))


def test_board_endpoints_are_open_without_token(gateway):
    status, body = _request(gateway, "GET", "/idle")
    assert status == 200
    assert set(json.loads(body)) == {"now", "date", "weather", "tokens", "tokens_norm", "turns",
                                    "token_source", "token_scope", "token_health", "token_basis"}
    assert len(body) < 512

    status, body = _request(gateway, "GET", "/screen")
    assert (status, json.loads(body)) == (200, {"url": ""})

    status, body = _request(gateway, "GET", "/firmware/latest")
    assert status == 200
    assert json.loads(body)["version"] == "999.0.3"

    status, body = _request(gateway, "GET", BIN_URL)
    assert status == 200
    assert body == _image()


def test_screen_and_chart_download(gateway):
    gateway.screen.chart_dir.mkdir(parents=True)
    (gateway.screen.chart_dir / "tokens-1.jpg").write_bytes(b"\xff\xd8jpeg")
    gateway.screen.push_image("http://127.0.0.1/charts/tokens-1.jpg")
    status, body = _request(gateway, "GET", "/screen")
    assert json.loads(body)["url"].endswith("/charts/tokens-1.jpg")
    status, body = _request(gateway, "GET", "/charts/tokens-1.jpg")
    assert (status, body) == (200, b"\xff\xd8jpeg")
    status, _ = _request(gateway, "GET", "/charts/..%2Fmuse-gadget.bin")
    assert status == 404


def test_missing_firmware_is_503(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "firmware", FirmwareStore(""))
    assert _request(gateway, "GET", "/firmware/latest")[0] == 503
    assert _request(gateway, "GET", BIN_URL)[0] == 503


def test_voice_bean_is_stored_not_typed(gateway, monkeypatch):
    typed = []
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("一段很长的想法", 0, "fake"))
    monkeypatch.setattr(CursorInjector, "inject_text", lambda text: typed.append(text) or True)
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000), {"X-Jarvis-Token": TOKEN})
    meta = _meta(body)
    assert status == 200
    assert meta["reply"] == "已存录音豆：3 秒，7 字。"
    assert meta["typed"] == "" and typed == []
    assert "一段很长的想法" in gateway.notes.bean_path.read_text(encoding="utf-8")


def test_voice_bean_keeps_audio_copy_and_digest(gateway, monkeypatch):
    heard = "今天和供应商对齐了散热方案，先按被动散热做第一版样机，周五之前给我结论。"
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: (heard, 0, "fake"))
    monkeypatch.setattr(gateway, "bean_digest", lambda text: ["议题：散热方案", "待办：周五前给结论"])
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000),
                            {"X-Jarvis-Token": TOKEN})
    meta = _meta(body)
    assert status == 200
    assert meta["reply"].startswith("已存录音豆：3 秒，") and meta["reply"].endswith("（含纪要）。")

    clips = list(gateway.notes.recordings_dir.iterdir())
    assert len(clips) == 1 and clips[0].suffix == ".wav"
    text = gateway.notes.bean_path.read_text(encoding="utf-8")
    assert "  - 音频：recordings/" in text
    assert "    - 议题：散热方案" in text


def test_short_bean_leaves_no_orphan_audio(gateway, monkeypatch):
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("嗯", 0, "fake"))
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(32000),
                            {"X-Jarvis-Token": TOKEN})
    assert status == 200
    assert _meta(body)["kind"] == "miss"
    assert list(gateway.notes.recordings_dir.glob("*.wav")) == []


def test_bean_shorter_than_three_seconds_is_not_saved(gateway, monkeypatch):
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: pytest.fail("short bean must not call ASR"))
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(64000),
                            {"X-Jarvis-Token": TOKEN})
    meta = _meta(body)
    assert status == 200 and meta["kind"] == "miss"
    assert meta["reply"] == "录音太短，请按住说满一段再松开。"
    assert list(gateway.notes.recordings_dir.glob("*.wav")) == []
    assert not gateway.notes.bean_path.exists()


def test_short_budget_rejects_long_typing_but_the_bean_accepts_it(gateway, monkeypatch):
    monkeypatch.setattr(gateway, "short_max_seconds", 2)
    monkeypatch.setattr(gateway, "bean_max_seconds", 6)
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("一段很长的想法", 0, "fake"))
    typed = []
    monkeypatch.setattr(CursorInjector, "inject_text", lambda text: typed.append(text) or True)
    status, body = _request(gateway, "POST", "/chat?mode=raw", bytes(32000 * 5),
                            {"X-Jarvis-Token": TOKEN})
    assert status == 413
    assert json.loads(body)["error"] == "decoded audio exceeds 2 seconds (short recording limit)"
    assert typed == []
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(32000 * 5),
                            {"X-Jarvis-Token": TOKEN})
    assert status == 200
    assert _meta(body)["reply"] == "已存录音豆：5 秒，7 字。"


def test_digest_failure_never_blocks_the_receipt(gateway, monkeypatch):
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("一段很长的想法", 0, "fake"))
    monkeypatch.setattr(gateway, "bean_digest", lambda text: [])
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000),
                            {"X-Jarvis-Token": TOKEN})
    assert status == 200
    assert _meta(body)["reply"] == "已存录音豆：3 秒，7 字。"


def test_quick_note_wins_over_typing(gateway, monkeypatch):
    typed = []
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("记一下，周五寄板子", 0, "fake"))
    monkeypatch.setattr(CursorInjector, "inject_text", lambda text: typed.append(text) or True)
    status, body = _request(gateway, "POST", "/chat?mode=raw", bytes(32000), {"X-Jarvis-Token": TOKEN})
    assert _meta(body)["reply"] == "已记下：周五寄板子。"
    assert typed == []
    assert "周五寄板子" in gateway.notes.quick_path.read_text(encoding="utf-8")


def test_chart_request_pushes_to_screen(gateway, monkeypatch):
    calls = []
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("画个用量图", 0, "fake"))
    monkeypatch.setattr(gateway.screen, "show_tokens",
                        lambda stats, ip, port: calls.append((ip, port)) or "图表已推到屏幕上了。")
    status, body = _request(gateway, "POST", "/chat?mode=dialog", bytes(32000), {"X-Jarvis-Token": TOKEN})
    meta = _meta(body)
    assert meta["reply"] == "图表已推到屏幕上了。"
    assert meta["kind"] == "ok"
    assert calls == [("127.0.0.1", gateway.port)]


@pytest.mark.parametrize("failure", [("", 0, "none"), RuntimeError("ASR offline"), ("", 0, "fake")])
def test_once_bean_asr_failure_preserves_raw_audio_and_retry_reuses_archive(gateway, monkeypatch, failure):
    pcm = bytes(96000)

    def fail_asr(path):
        clips = list(gateway.notes.recordings_dir.glob("*.wav"))
        assert len(clips) == 1  # persisted BEFORE invoking ASR
        with wave.open(str(clips[0])) as wf:
            assert wf.readframes(wf.getnframes()) == pcm
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(gateway.asr_manager, "transcribe", fail_asr)
    auth = {"X-Jarvis-Token": TOKEN}
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", pcm, auth)
    assert status == 200 and _meta(body)["kind"] != "ok"
    assert "录音已保留" in _meta(body)["reply"]
    clips = list(gateway.notes.recordings_dir.glob("*.wav"))
    assert len(clips) == 1
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("恢复后的用户录音正文", 0, "fake"))
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", pcm, auth)
    assert status == 200 and _meta(body)["kind"] == "ok"
    assert list(gateway.notes.recordings_dir.glob("*.wav")) == clips
    old_notes = gateway.notes
    gateway.notes = VoiceNotes(str(old_notes.dir), str(old_notes.recordings_dir))  # restart
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: pytest.fail("duplicate archive must not redo ASR"))
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", pcm, auth)
    assert status == 200 and _meta(body)["reply"] == "这条已经记过了。"
    assert gateway.notes.bean_path.read_text().count("恢复后的用户录音正文") == 1


def test_once_bean_note_failure_is_error_and_audio_is_not_removed(gateway, monkeypatch):
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("一段应该持久保存的用户录音", 0, "fake"))
    real_append = gateway.notes._append

    def fail(*args, **kwargs):
        raise OSError("note persistence failed")

    monkeypatch.setattr(gateway.notes, "_append", fail)
    auth = {"X-Jarvis-Token": TOKEN}
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000), auth)
    assert status == 200 and _meta(body)["kind"] == "error" and _meta(body)["error"] == "note_write_failed"
    clips = list(gateway.notes.recordings_dir.glob("*.wav"))
    assert len(clips) == 1
    monkeypatch.setattr(gateway.notes, "_append", real_append)
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000), auth)
    assert status == 200 and _meta(body)["kind"] == "ok"
    assert list(gateway.notes.recordings_dir.glob("*.wav")) == clips


def test_once_bean_audio_persistence_failure_is_not_ok_and_skips_asr(gateway, tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("keep")
    gateway.notes.recordings_dir = blocker
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: pytest.fail("archive failed before ASR"))
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(96000), {"X-Jarvis-Token": TOKEN})
    assert status == 200 and _meta(body)["kind"] == "error" and _meta(body)["error"] == "audio_archive_failed"
    assert blocker.read_text() == "keep" and not gateway.notes.bean_path.exists()


def test_bean_deduplication_uses_audio_not_text_substrings(gateway, monkeypatch):
    monkeypatch.setattr(gateway.asr_manager, "transcribe", lambda path: ("两个不同录音恰好得到相同的转写", 0, "fake"))
    auth = {"X-Jarvis-Token": TOKEN}
    for pcm in (bytes(96000), b"\x01\x00" * 48000):
        status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", pcm, auth)
        assert status == 200 and _meta(body)["kind"] == "ok"
    assert len(list(gateway.notes.recordings_dir.glob("*.wav"))) == 2
    assert gateway.notes.bean_path.read_text().count("两个不同录音恰好得到相同的转写") == 2


def test_text_only_bean_fallback_dedupes_exact_text_not_substrings(tmp_path):
    notes = VoiceNotes(str(tmp_path))
    assert notes.capture_bean("明天改原理图 R12", now=NOON).startswith("已存录音豆")
    assert notes.capture_bean("改原理图", now=NOON).startswith("已存录音豆")
    assert notes.capture_bean("改原理图", now=NOON) == "这条已经记过了。"


def test_record_device_compact_ack_and_pcm_media_type(gateway, monkeypatch):
    headers = {"X-Jarvis-Token": TOKEN}
    monkeypatch.setattr(gateway.record_worker, "enqueue", lambda session: True)
    status, body = _request(gateway, "POST", "/record?session=compact-device&open=1&compact=1", headers=headers)
    assert status == 200
    assert json.loads(body)["expected_seq"] == 0
    pcm_headers = {**headers, "Content-Type": "audio/pcm; rate=16000; channels=1; format=s16le"}
    status, body = _request(gateway, "POST", "/record?session=compact-device&seq=0&compact=1", b"\x01\x00" * 16000, pcm_headers)
    assert status == 200 and json.loads(body)["expected_seq"] == 1
    assert "files" not in json.loads(body) and "markers" not in json.loads(body)
    status, body = _request(gateway, "POST", "/record?session=compact-device&mark=1&compact=1",
                            json.dumps({"at_ms": 500, "label": "重点"}).encode(), {**headers, "Content-Type": "application/json"})
    assert status == 200 and json.loads(body)["marker_count"] == 1
    status, body = _request(gateway, "POST", "/record?session=compact-device&final=1&compact=1", headers=headers)
    assert status == 200 and json.loads(body)["state"] == "finalized"
    status, full = _request(gateway, "GET", "/record?session=compact-device", headers=headers)
    assert status == 200 and len(json.loads(full)["files"]) == 1 and len(json.loads(full)["markers"]) == 1
    status, compact = _request(gateway, "GET", "/record?session=compact-device&compact=1", headers=headers)
    assert status == 200 and len(compact) < 2048
    assert json.loads(compact)["file_count"] == 1
    assert "audio" not in json.loads(compact)


def test_record_compact_reply_is_bounded_with_many_files_and_markers():
    from jarvis_gateway.server.handler import JarvisHTTPHandler
    handler = object.__new__(JarvisHTTPHandler)
    sent = []
    handler._send_json = sent.append
    snapshot = {"session": "six-hour", "expected_seq": 720, "seconds": 21600,
                "state": "finalized", "processing_state": "ready", "error": None,
                "files": ["a" * 200] * 720, "markers": [{"label": "x" * 120}] * 10000,
                "audio": [{"file": "a" * 200}] * 720}
    handler._send_record_json(snapshot, {"compact": ["1"]})
    assert len(json.dumps(sent[0])) < 2048
    assert sent[0]["file_count"] == 720 and sent[0]["marker_count"] == 10000
    handler._send_record_json(snapshot, {})
    assert sent[1] is snapshot


def test_token_cache_is_project_scoped_and_status_includes_provenance(gateway):
    assert gateway.token_service.cache_path == gateway.run_dir / "token-usage-today.json"
    gateway.token_service.add_local_tokens(17)
    assert gateway.token_service.cache_path.is_file()
    status, body = _request(gateway, "GET", "/status?summary=1")
    assert status == 200
    data = json.loads(body)["data"]
    assert data["tokens_total"] == 17
    assert data["tokens_source"] == "LocalEstimator"
    assert data["tokens_scope"] == "today_gateway"
    assert data["tokens_basis"] == "known_usage"
    assert data["tokens_date"] == gateway.token_service.get_snapshot()["date"]


def test_rootless_server_does_not_use_the_real_runtime_token_cache():
    server = UnifiedGatewayServer(copy.deepcopy(DEFAULT_CONFIG), project_root="")
    assert server.token_service.cache_path is None
    assert server.token_service.get_snapshot()["scope"] == "gateway_session"


def test_token_page_compact_payload_keeps_count_and_provenance_not_large_maps():
    snapshot = {"total": 188459, "total_str": "18.8万", "total_normalized": 43179,
                "total_normalized_str": "4.3万", "date": "2026-11-16", "source": "OpenToken",
                "scope": "today_tools", "basis": "with_cache", "health": "partial",
                "cached": False, "estimated": False, "incomplete": True, "pct": 0,
                "tools": {str(i): i for i in range(10000)}, "gateway_tools": {"Jarvis": 10},
                "labels": ["总计  18.8万", "hermes  18.8万", "空闲", "空闲"]}
    compact = token_page_payload(snapshot)
    assert compact["total"] == 188459 and compact["total_normalized"] == 43179
    assert compact["date"] == "2026-11-16" and compact["health"] == "partial"
    assert compact["source"] == "OpenToken" and compact["scope"] == "today_tools"
    assert "tools" not in compact and "gateway_tools" not in compact
    assert len(json.dumps(compact, ensure_ascii=False).encode()) < 2048


def test_token_page_long_label_preserves_numeric_suffix_and_utf8():
    compact = token_page_payload({"total": 1, "labels": ["工具" * 100 + "  123.4万"] * 8})
    assert len(compact["labels"]) == 4
    for label in compact["labels"]:
        assert label.endswith("  123.4万") and len(label.encode()) <= 47
        assert "�" not in label


def test_token_page_compact_route_and_full_route_keep_their_contracts(gateway):
    gateway.token_service.add_local_tokens(17)
    for route in ("/token-stats?compact=1", "/api/v1/token-stats?compact=1"):
        code, body = _request(gateway, "GET", route)
        assert code == 200 and len(body) < 2048
        payload = json.loads(body)
        assert payload["total"] == 17 and payload["scope"] == "today_gateway"
        assert payload["basis"] == "known_usage" and "gateway_tools" not in payload
    code, body = _request(gateway, "GET", "/token-stats")
    assert code == 200 and json.loads(body)["gateway_tools"] == {"Jarvis": 17}
