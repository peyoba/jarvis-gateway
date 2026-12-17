"""Poll the configured weather provider for the gateway and board."""

from __future__ import annotations

import gzip
import json
import logging
import math
import os
import re
import stat
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from time import time
from typing import Any, Dict, Optional

_LOG = logging.getLogger(__name__)
_MAX_WEATHER_BYTES = 64 * 1024
_KEY_PATTERN = re.compile(r"[\x21-\x7e]{1,256}")
_WEATHER_ERRORS = (OSError, HTTPException, ValueError, TypeError, AttributeError,
                   KeyError, IndexError, EOFError, zlib.error)


class WeatherSettingsError(ValueError):
    """A sanitized settings error safe to return to the local console."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _read_qweather_key(path: str) -> str:
    key_path = Path(path).expanduser()
    mode = key_path.stat().st_mode
    if not stat.S_ISREG(mode) or mode & 0o077:
        raise ValueError("QWeather key must be in a private regular file (chmod 600)")
    with key_path.open(encoding="ascii") as handle:
        key = handle.read(258).strip()
    if not _KEY_PATTERN.fullmatch(key):
        raise ValueError("invalid QWeather key file")
    return key


def _store_qweather_key(file: str, api_key: str) -> None:
    path = Path(file).expanduser()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = None
    try:
        # NamedTemporaryFile uses private creation mode; replacement never exposes a partial key.
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent,
                                         prefix=".qweather-", delete=False) as handle:
            tmp = Path(handle.name)
            handle.write(api_key + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


class WeatherService:
    def __init__(self, city: str = "Beijing", city_label: str = "北京", poll_interval: float = 600.0,
                 *, provider: str = "wttr", qweather: Dict[str, Any] | None = None):
        self.city = city
        self.city_label = city_label
        self.poll_interval = poll_interval
        self._qweather = qweather or {}
        self._editable = provider in ("auto", "qweather") and bool(self._qweather.get("api_host"))
        self.provider = provider
        if provider == "auto":
            try:
                _read_qweather_key(self._qweather["api_key_file"])
                self.provider = "qweather"
            except (OSError, ValueError, KeyError):
                self.provider = "wttr"
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._data = self._empty_snapshot()

    def _empty_snapshot(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "query_ok": False,
            "temperature": "--",
            "description": "--",
            "humidity": "--",
            "location": self.city_label,
        }
        if self.provider == "qweather":
            data.update(provider="qweather", status="unavailable", valid_time="",
                        valid_clock="", attributions=[])
        return data

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, daemon=True, name="WeatherService")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.ident != threading.get_ident():
            self._thread.join(timeout=6)

    def _fetch_legacy(self) -> Dict[str, Any]:
        url = f"https://wttr.in/{urllib.parse.quote(self.city, safe='')}?format=j1"
        req = urllib.request.Request(url, headers={"User-Agent": "curl/7.68.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            cur = json.load(resp)["current_condition"][0]
        return {
            "query_ok": True,
            "temperature": str(cur["temp_C"]),
            "description": cur["weatherDesc"][0]["value"],
            "humidity": str(cur["humidity"]) + "%",
            "location": self.city_label,
        }

    def _fetch_qweather(self, api_key: str | None = None) -> Dict[str, Any]:
        cfg = self._qweather
        lat, lon = cfg["latitude"], cfg["longitude"]
        host = cfg["api_host"]
        url = f"https://{host}/weather/v1/current/{lat:.2f}/{lon:.2f}?localTime=true&lang=zh"
        req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip"})
        # urllib must not forward credentials if the upstream redirects.
        key = _read_qweather_key(cfg["api_key_file"]) if api_key is None else api_key
        req.add_unredirected_header("X-QW-Api-Key", key)
        with urllib.request.urlopen(req, timeout=5) as resp:
            if resp.headers.get("Content-Encoding", "").lower() == "gzip":
                with gzip.GzipFile(fileobj=resp) as body:
                    raw = body.read(_MAX_WEATHER_BYTES + 1)
            else:
                raw = resp.read(_MAX_WEATHER_BYTES + 1)
        if len(raw) > _MAX_WEATHER_BYTES:
            raise ValueError("oversized QWeather response")
        data = json.loads(raw)
        valid_time = datetime.fromisoformat(data["validTime"])
        temp = data["temperature"]["value"]
        desc = " ".join(data["condition"]["text"].split())
        if (valid_time.utcoffset() is None or not desc or data["temperature"]["unit"] != "°C"
                or type(temp) not in (int, float) or not -100 <= temp <= 80):
            raise ValueError("invalid QWeather time, condition or temperature")
        humidity = data.get("humidity")
        valid_humidity = type(humidity) in (int, float) and 0 <= humidity <= 1
        attributions = data.get("metadata", {}).get("attributions", [])
        if not isinstance(attributions, list) or not all(isinstance(s, str) for s in attributions):
            raise ValueError("invalid QWeather attributions")
        credits = attributions if any(s in ("和风天气", "QWeather") for s in attributions) else ["和风天气", *attributions]
        return {
            "provider": "qweather",
            "status": "fresh",
            "query_ok": True,
            "temperature": f"{temp:g}",
            "description": desc,
            "humidity": f"{humidity:.0%}" if valid_humidity else "--",
            "location": self.city_label,
            "valid_time": valid_time.isoformat(),
            "valid_clock": valid_time.strftime("%H:%M"),
            "attributions": credits,
        }

    def _is_stale(self, snapshot: Dict[str, Any]) -> bool:
        age = time() - datetime.fromisoformat(snapshot["valid_time"]).timestamp()
        return not math.isfinite(age) or age < -300 or age > self._qweather["max_age_sec"]

    def settings(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "editable": self._editable,
                "api_host": self._qweather["api_host"] if self._editable else "",
                "location": self.city_label,
                "provider": self.provider,
                "valid_time": self._data.get("valid_time", ""),
            }

    def save_qweather_key(self, api_key: Any) -> Dict[str, Any]:
        if not self._editable:
            raise WeatherSettingsError(409, "网关尚未配置和风天气 API Host。")
        if not isinstance(api_key, str) or not _KEY_PATTERN.fullmatch(api_key):
            raise WeatherSettingsError(400, "请输入完整的 API Key，不要包含空格。")
        with self._refresh_lock:
            try:
                data = self._fetch_qweather(api_key)
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    raise WeatherSettingsError(422, "和风天气未通过鉴权，请检查 API Key 和所属项目。") from None
                if exc.code == 429:
                    raise WeatherSettingsError(429, "和风天气限制了请求，请检查额度或稍后再试。") from None
                raise WeatherSettingsError(502, f"和风天气请求失败（HTTP {exc.code}）。") from None
            except _WEATHER_ERRORS:
                raise WeatherSettingsError(502, "未收到有效的和风天气实况，请检查网络后重试。") from None
            if self._is_stale(data):
                raise WeatherSettingsError(502, "和风天气返回的数据已过期，未保存。")
            try:
                _store_qweather_key(self._qweather["api_key_file"], api_key)
            except OSError:
                raise WeatherSettingsError(500, "网关无法保存本机凭据，请检查文件权限。") from None
            with self._lock:
                self.provider = "qweather"
                self._data = data
            return self.settings()

    def fetch_weather(self):
        with self._refresh_lock:
            try:
                snapshot = self._fetch_qweather() if self.provider == "qweather" else self._fetch_legacy()
            except _WEATHER_ERRORS as exc:
                snapshot = self._empty_snapshot()
                if self.provider == "qweather":
                    reason = f"HTTP {exc.code}" if isinstance(exc, urllib.error.HTTPError) else type(exc).__name__
                    _LOG.warning("QWeather refresh failed (%s)", reason)
            with self._lock:
                self._data = snapshot

    def _worker(self):
        self.fetch_weather()
        while not self._stop_event.wait(self.poll_interval):
            self.fetch_weather()

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            data = dict(self._data)
        if data.get("provider") == "qweather" and data["query_ok"]:
            if self._is_stale(data):
                return dict(self._empty_snapshot(), status="stale", valid_time=data["valid_time"],
                            valid_clock=data["valid_clock"])
            data["attributions"] = list(data["attributions"])
        return data

    def get_weather_text(self) -> str:
        data = self.get_snapshot()
        if data.get("status") == "stale":
            return "天气数据未更新，请稍后再试。"
        if not data["query_ok"]:
            return "天气服务暂时不可用，请稍后再试。"
        text = f"{data['location']}当前气温 {data['temperature']}度，天气状况 {data['description']}。"
        return text + ("数据来自和风天气。" if data.get("provider") == "qweather" else "")
