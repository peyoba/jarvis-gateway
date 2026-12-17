"""Offline coverage for the QWeather adapter and its display paths."""

import gzip
import json
import threading
from datetime import datetime
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from jarvis_gateway.config import DEFAULT_CONFIG, ConfigError, deep_merge, validate_config
from jarvis_gateway.server.handler import JarvisHTTPHandler
from jarvis_gateway.server.server import UnifiedGatewayServer
from jarvis_gateway.services import weather_service as weather
from jarvis_gateway.services.screen_push import idle_payload

VALID_TIME = "2026-12-05T16:37:00+08:00"
WUHAN = {
    "validTime": VALID_TIME,
    "temperature": {"value": 28, "unit": "°C"},
    "condition": {"text": "多云", "code": "101"},
    "humidity": 0.56,
    "metadata": {"attributions": []},
}
TEST_KEY = "qweather-test-key"


@pytest.fixture
def configured(tmp_path, monkeypatch):
    key_file = tmp_path / "qweather.key"
    key_file.write_text(TEST_KEY + "\n", encoding="ascii")
    key_file.chmod(0o600)
    monkeypatch.setattr(weather, "time", lambda: datetime.fromisoformat(VALID_TIME).timestamp() + 60)
    return deep_merge(DEFAULT_CONFIG, {"data_service": {
        "weather_provider": "qweather",
        "weather_label": "武汉",
        "qweather": {
            "api_host": "project.xy.qweatherapi.com",
            "latitude": 30.59,
            "longitude": 114.30,
            "api_key_file": str(key_file),
        },
    }})


def make_service(configured):
    cfg = configured["data_service"]
    return weather.WeatherService(city_label=cfg["weather_label"],
                                  provider=cfg["weather_provider"], qweather=cfg["qweather"])


def mock_response(monkeypatch, data, *, compressed=False):
    requests = []

    def urlopen(req, timeout):
        requests.append(req)
        assert timeout == 5
        raw = json.dumps(data).encode()
        response = BytesIO(gzip.compress(raw) if compressed else raw)
        response.headers = {"Content-Encoding": "gzip"} if compressed else {}
        return response

    monkeypatch.setattr(weather.urllib.request, "urlopen", urlopen)
    return requests


def dashboard_data(server):
    return server.state.build_status(
        port=18888, whisper_port=18889, whisper_online=True, data_port=8080,
        legacy_enabled=False, token_snapshot={}, weather_snapshot=server.weather_service.get_snapshot(),
    )["data"]


def test_qweather_config_and_display(configured, monkeypatch, tmp_path):
    validate_config(configured)
    requests = mock_response(monkeypatch, WUHAN, compressed=True)
    server = UnifiedGatewayServer(configured, project_root=str(tmp_path))
    server.weather_service.fetch_weather()
    data = server.weather_service.get_snapshot()

    assert len(requests) == 1
    req = requests[0]
    assert req.full_url == "https://project.xy.qweatherapi.com/weather/v1/current/30.59/114.30?localTime=true&lang=zh"
    assert req.get_header("X-qw-api-key") == TEST_KEY
    assert req.headers.get("X-qw-api-key") is None
    assert TEST_KEY not in json.dumps(data)
    assert data["query_ok"] is True
    assert data["provider"] == "qweather"
    assert data["status"] == "fresh"
    assert data["temperature"] == "28"
    assert data["humidity"] == "56%"
    assert data["valid_time"] == VALID_TIME
    assert idle_payload({}, data, 0)["weather"] == "武汉 28度 多云 16:37 和风天气"
    assert dashboard_data(server)["weather"] == "武汉 28°C 多云 16:37"
    assert dashboard_data(server)["weather_attributions"] == ["和风天气"]
    assert "和风天气" in server.weather_service.get_weather_text()


def test_same_valid_time_becomes_stale_even_after_successful_refetch(configured, monkeypatch, tmp_path):
    mock_response(monkeypatch, WUHAN)
    server = UnifiedGatewayServer(configured, project_root=str(tmp_path))
    service = server.weather_service
    service.fetch_weather()
    assert service.get_snapshot()["query_ok"] is True

    monkeypatch.setattr(weather, "time", lambda: datetime.fromisoformat(VALID_TIME).timestamp() + 1801)
    for refetch in (False, True):
        if refetch:
            service.fetch_weather()
        data = service.get_snapshot()
        assert data["status"] == "stale"
        assert data["query_ok"] is False
        assert data["temperature"] == "--"
        assert data["valid_time"] == VALID_TIME
        assert idle_payload({}, data, 0)["weather"] == "天气未更新"
        assert idle_payload({}, data, 0, weather_detail=True)["weather"] == "天气未更新"
        assert dashboard_data(server)["weather"] == "天气未更新"
        assert "未更新" in service.get_weather_text()


def test_full_attribution_preserved_in_dashboard(configured, monkeypatch, tmp_path):
    credit = "数据来自某观测站 https://example.test/weather-attribution"
    mock_response(monkeypatch, {**WUHAN, "metadata": {"attributions": [credit]}})
    server = UnifiedGatewayServer(configured, project_root=str(tmp_path))
    server.weather_service.fetch_weather()
    assert dashboard_data(server)["weather_attributions"] == ["和风天气", credit]
    assert idle_payload({}, server.weather_service.get_snapshot(), 0)["weather"] == "天气见控制台"
    snapshot = server.weather_service.get_snapshot()
    snapshot["attributions"] = ["和风天气", "https://developer.qweather.com/attribution.html"]
    wide = idle_payload({}, snapshot, 0, now=datetime(2026, 12, 5, 16, 45), weather_detail=True)
    assert wide["now"] == "16:45"
    assert wide["weather"] == "武汉 28度 多云\n和风天气 https://developer.qweather.com/attribution.html"
    assert len(wide["weather"].encode()) <= 143
    assert len(json.dumps(wide, ensure_ascii=False).encode()) < 1024
    snapshot["attributions"].append("来源声明" * 40)
    assert idle_payload({}, snapshot, 0, weather_detail=True)["weather"] == "天气见控制台"


@pytest.mark.parametrize("extra", [
    {"validTime": "2026-12-05T16:37:00"},
    {"temperature": {"unit": "°F", "value": 82}},
    {"temperature": {"unit": "°C", "value": True}},
    {"condition": {"text": " "}},
])
def test_malformed_data_does_not_display_a_reading(configured, monkeypatch, extra):
    requests = mock_response(monkeypatch, {**WUHAN, **extra})
    service = make_service(configured)
    service.fetch_weather()
    assert len(requests) == 1
    assert service.get_snapshot()["status"] == "unavailable"
    assert idle_payload({}, service.get_snapshot(), 0)["weather"] == "天气暂不可用"


def test_authentication_error_uses_no_fallback_and_redacts_logs(configured, monkeypatch, caplog):
    urls = []

    def rejected(req, timeout):
        urls.append(req.full_url)
        raise HTTPError(req.full_url, 401, TEST_KEY, {}, None)

    monkeypatch.setattr(weather.urllib.request, "urlopen", rejected)
    service = make_service(configured)
    service.fetch_weather()
    assert len(urls) == 1 and "qweatherapi.com/" in urls[0]
    assert service.get_snapshot()["status"] == "unavailable"
    assert "HTTP 401" in caplog.text
    assert TEST_KEY not in caplog.text


def test_nonprivate_key_file_does_not_send_request(configured, monkeypatch):
    from pathlib import Path

    Path(configured["data_service"]["qweather"]["api_key_file"]).chmod(0o644)
    requests = mock_response(monkeypatch, WUHAN)
    service = make_service(configured)
    service.fetch_weather()
    assert not requests
    assert service.get_snapshot()["status"] == "unavailable"


@pytest.mark.parametrize(("key", "value"), [
    ("api_host", "qweatherapi.com.other.example"),
    ("api_host", "https://project.xy.qweatherapi.com"),
    ("api_host", "project.xy.qweatherapi.com/path"),
    ("latitude", 90.01),
    ("longitude", True),
    ("max_age_sec", 0),
])
def test_rejects_invalid_qweather_config(configured, key, value):
    configured["data_service"]["qweather"][key] = value
    with pytest.raises(ConfigError, match=f"qweather\\.{key}"):
        validate_config(configured)


def test_legacy_configs_still_use_wttr(monkeypatch):
    requests = mock_response(monkeypatch, {"current_condition": [{
        "temp_C": "25", "humidity": "66", "weatherDesc": [{"value": "Patchy rain nearby"}],
    }]})
    service = weather.WeatherService(city="Wuhan", city_label="武汉")
    service.fetch_weather()
    assert requests[0].full_url == "https://wttr.in/Wuhan?format=j1"
    assert idle_payload({}, service.get_snapshot(), 0)["weather"] == "武汉 25度 阵雨"


@pytest.fixture
def weather_settings_http(configured):
    ds = configured["data_service"]
    ds["weather_provider"] = "auto"
    key_file = Path(ds["qweather"]["api_key_file"])
    key_file.unlink()
    service = make_service(configured)

    class Handler(JarvisHTTPHandler):
        gateway_server = SimpleNamespace(weather_service=service, state=None, auth_token="local-auth")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()

        def request(method="GET", *, headers=None, body=None):
            conn = HTTPConnection("127.0.0.1", httpd.server_port, timeout=3)
            origin = f"http://127.0.0.1:{httpd.server_port}"
            base = {"X-Jarvis-Token": "local-auth", "Origin": origin, "Content-Type": "application/json"}
            base.update(headers or {})
            try:
                conn.request(method, "/weather-settings", body, base)
                response = conn.getresponse()
                assert response.getheader("Cache-Control") == "no-store"
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        try:
            yield service, key_file, request
        finally:
            httpd.shutdown()
            worker.join(timeout=1)


def test_weather_settings_verify_persist_and_hot_switch(weather_settings_http, configured, monkeypatch):
    service, key_file, request = weather_settings_http
    assert request()[1]["provider"] == "wttr"
    assert not key_file.exists()
    calls = mock_response(monkeypatch, WUHAN)
    code, settings = request("POST", body=json.dumps({"api_key": TEST_KEY}))
    assert code == 200 and settings["provider"] == "qweather"
    assert settings["valid_time"] == VALID_TIME
    assert TEST_KEY not in json.dumps(settings)
    assert TEST_KEY not in json.dumps(request()[1])
    assert key_file.read_text().strip() == TEST_KEY
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert calls[0].get_header("X-qw-api-key") == TEST_KEY
    assert service.get_snapshot()["temperature"] == "28"
    assert make_service(configured).settings()["provider"] == "qweather"


def test_unverified_key_preserves_previous_settings(weather_settings_http, monkeypatch):
    service, key_file, request = weather_settings_http
    mock_response(monkeypatch, WUHAN)
    assert request("POST", body=json.dumps({"api_key": TEST_KEY}))[0] == 200
    replacement = "invalid-replacement-test-key"

    def rejected(req, timeout):
        raise HTTPError(req.full_url, 403, replacement, {}, None)

    monkeypatch.setattr(weather.urllib.request, "urlopen", rejected)
    code, result = request("POST", body=json.dumps({"api_key": replacement}))
    assert code == 422
    assert replacement not in json.dumps(result)
    assert key_file.read_text().strip() == TEST_KEY
    assert service.get_snapshot()["temperature"] == "28"


def test_weather_settings_reject_stale_data(weather_settings_http, monkeypatch):
    service, key_file, request = weather_settings_http
    mock_response(monkeypatch, {**WUHAN, "validTime": "2026-12-05T15:30:00+08:00"})
    assert request("POST", body=json.dumps({"api_key": TEST_KEY}))[0] == 502
    assert not key_file.exists()
    assert service.settings()["provider"] == "wttr"


@pytest.mark.parametrize(("method", "headers", "body", "expected"), [
    ("GET", {"Host": "192.168.0.115:18888"}, None, 403),
    ("GET", {"X-Jarvis-Token": ""}, None, 401),
    ("POST", {"X-Jarvis-Token": ""}, "{}", 401),
    ("POST", {"Origin": "https://elsewhere.invalid"}, "{}", 403),
    ("POST", {"Origin": ""}, "{}", 403),
    ("POST", {"Content-Type": "text/plain"}, "{}", 415),
    ("POST", {}, " " * 1025, 413),
    ("POST", {}, '{"api_key":"a", "api_host":"other.invalid"}', 400),
])
def test_weather_settings_guard(weather_settings_http, method, headers, body, expected, monkeypatch):
    service, key_file, request = weather_settings_http
    calls = mock_response(monkeypatch, WUHAN)
    assert request(method, headers=headers, body=body)[0] == expected
    assert not calls and not key_file.exists()
    assert service.settings()["provider"] == "wttr"
