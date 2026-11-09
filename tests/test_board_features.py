"""开发板专用接口：待机页、屏上推图、OTA 固件下发、语音速记与录音豆。"""

import copy
import datetime
import http.client
import json
import socket
import struct
import threading

import pytest

from jarvis_gateway import ip_sync
from jarvis_gateway.actions.injector import CursorInjector
from jarvis_gateway.config import DEFAULT_CONFIG, ConfigError, validate_config
from jarvis_gateway.server.board import BoardLink
from jarvis_gateway.server.server import UnifiedGatewayServer
from jarvis_gateway.services.firmware import APP_DESC_MAGIC, BIN_URL, FirmwareStore
from jarvis_gateway.services.screen_push import ScreenPush, idle_payload, wants_chart, weather_brief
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
        {"total_str": "12.3万", "total_normalized_str": "4.5万"},
        {"query_ok": True, "location": "武汉", "temperature": "15", "description": "Light drizzle"},
        7, now=NOON,
    )
    assert payload == {"now": "12:30", "date": "2026-11-08", "weather": "武汉 15度 细雨",
                       "tokens": "12.3万", "tokens_norm": "4.5万", "turns": 7}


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
    assert set(json.loads(body)) == {"now", "date", "weather", "tokens", "tokens_norm", "turns"}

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
    status, body = _request(gateway, "POST", "/chat?mode=raw&note=1", bytes(64000), {"X-Jarvis-Token": TOKEN})
    meta = _meta(body)
    assert status == 200
    assert meta["reply"] == "已存录音豆：2 秒，7 字。"
    assert meta["typed"] == "" and typed == []
    assert "一段很长的想法" in gateway.notes.bean_path.read_text(encoding="utf-8")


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
