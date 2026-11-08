"""
Board-side screens: the idle page summary and pushed pictures.

The board polls two endpoints:

* ``GET /idle``   every 20 s: a few short fields for the idle page (clock, weather, tokens).
* ``GET /screen`` every 3 s: the URL of a picture to draw, or an empty URL.

Pictures are baseline JPEGs: the board's decoder (tjpgd) reads only baseline JPEG and
raw RGB565, so a PNG would be misread as pixel data. The queue holds one picture; a newer
one replaces the older so an offline board does not come back to a pile of stale charts.

Pillow is imported only when a chart is drawn, so the gateway runs without it.
"""

from __future__ import annotations

import datetime
import os
import threading
from collections import deque
from pathlib import Path
from typing import Any, Dict, Optional

CHART_TTL_SEC = 600
CHART_KEEP = 20
CHART_SIZE = (320, 240)

BG = (245, 238, 230)
INK = (58, 48, 40)
MUTED = (140, 126, 112)
ACCENT = (198, 124, 78)
BAR = (222, 196, 168)
RULE = (224, 210, 194)

_FONT_CANDIDATES = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)

_CHART_WORDS = ("图表", "看图", "画个图", "画张图", "曲线", "用量图")

# wttr.in 给英文天气，板子待机页要中文，只挑最常见的几种。
_WEATHER_BRIEF = (
    ("thunder", "雷雨"), ("snow", "雪"), ("sleet", "雨夹雪"), ("freezing", "冻雨"),
    ("heavy rain", "大雨"), ("torrential", "暴雨"), ("drizzle", "细雨"),
    ("patchy rain", "阵雨"), ("light rain", "小雨"), ("rain", "雨"),
    ("fog", "雾"), ("mist", "薄雾"), ("haze", "霾"),
    ("overcast", "阴"), ("cloudy", "多云"), ("sunny", "晴"), ("clear", "晴"),
)


def weather_brief(weather: Dict[str, Any]) -> str:
    """把天气压成待机页一行的短句，例如「武汉 15度 细雨」。"""
    if not weather.get("query_ok"):
        return ""
    loc = str(weather.get("location") or "").strip()
    temp = str(weather.get("temperature") or "").strip()
    desc = str(weather.get("description") or "").strip()
    cond = next((label for key, label in _WEATHER_BRIEF if key in desc.lower()), desc)
    # 板子的中文字库没有「°」，用「度」代替。
    parts = [p for p in (loc, (temp + "度") if temp and temp != "--" else "", cond) if p]
    return " ".join(parts)


def idle_payload(token_snapshot: Dict[str, Any], weather_snapshot: Dict[str, Any],
                 turns: int, now: Optional[datetime.datetime] = None) -> Dict[str, Any]:
    """板子待机页要的几个短字段：几百字节，板子的接收缓冲放得下。"""
    now = now or datetime.datetime.now()
    return {
        "now": now.strftime("%H:%M"),
        "date": now.strftime("%Y-%m-%d"),
        "weather": weather_brief(weather_snapshot),
        "tokens": token_snapshot.get("total_str", ""),
        "tokens_norm": token_snapshot.get("total_normalized_str", ""),
        "turns": int(turns),
    }


def wants_chart(text: str) -> bool:
    """「画个用量图」之类的说法。Whisper 常把「用量图」听错，所以有「图」再带画/看/量/表也算。"""
    t = (text or "").strip()
    if any(k in t for k in _CHART_WORDS):
        return True
    return "图" in t and any(k in t for k in ("画", "看", "量", "表"))


def _fmt(value: Any) -> str:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return "--"
    if n >= 100_000_000:
        return f"{n / 100_000_000:.2f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return str(n)


class ScreenPush:
    """把图表画成 JPEG，放进只有一格的队列，等板子来取。"""

    def __init__(self, chart_dir: Path):
        self.chart_dir = Path(chart_dir)
        self._queue: deque = deque(maxlen=1)
        self._lock = threading.Lock()
        self._fonts: Dict[int, Any] = {}

    @staticmethod
    def _pil():
        try:
            from PIL import Image, ImageDraw, ImageFont
        except ImportError as exc:
            raise RuntimeError("屏上推送需要 Pillow：pip install 'jarvis-gateway[screen]'") from exc
        return Image, ImageDraw, ImageFont

    def _font(self, size: int):
        if size not in self._fonts:
            _, _, image_font = self._pil()
            font = None
            for path in _FONT_CANDIDATES:
                if os.path.exists(path):
                    try:
                        font = image_font.truetype(path, size)
                        break
                    except OSError:
                        continue
            self._fonts[size] = font or image_font.load_default()
        return self._fonts[size]

    def render_tokens(self, stats: Dict[str, Any], now: Optional[datetime.datetime] = None) -> Path:
        """把今日用量画成 320x240 的 JPEG，返回文件路径。"""
        image, image_draw, _ = self._pil()
        now = now or datetime.datetime.now()
        width, height = CHART_SIZE
        total = int(stats.get("total", 0) or 0)
        normalized = int(stats.get("total_normalized", 0) or 0)

        img = image.new("RGB", CHART_SIZE, BG)
        d = image_draw.Draw(img)
        d.text((14, 10), "今日 Token", font=self._font(15), fill=MUTED)
        d.text((14, 30), _fmt(total), font=self._font(34), fill=INK)
        d.text((14, 70), "含缓存口径", font=self._font(13), fill=MUTED)
        d.line((14, 90, width - 14, 90), fill=RULE)

        rows = [("含缓存", total), ("不含缓存", normalized)]
        tools = stats.get("tools") or {}
        busiest = sorted(((k, int(v or 0)) for k, v in tools.items() if k != "TOTAL" and v),
                         key=lambda item: item[1], reverse=True)
        rows.extend(busiest[:2])
        top, row_h, bar_x, bar_w = 102, 27, 88, 138
        peak = max([v for _, v in rows] + [1])
        for i, (label, value) in enumerate(rows):
            y = top + i * row_h
            d.text((14, y), str(label)[:8], font=self._font(14), fill=INK)
            d.rounded_rectangle((bar_x, y + 2, bar_x + bar_w, y + 14), radius=6, fill=BAR)
            filled = int(bar_w * value / peak) if value else 0
            if filled > 4:
                d.rounded_rectangle((bar_x, y + 2, bar_x + filled, y + 14), radius=6, fill=ACCENT)
            d.text((width - 14, y), _fmt(value), font=self._font(13), fill=MUTED, anchor="ra")

        d.line((14, height - 30, width - 14, height - 30), fill=RULE)
        d.text((14, height - 23), "贾维斯 · " + now.strftime("%m-%d %H:%M"), font=self._font(12), fill=MUTED)

        self.chart_dir.mkdir(parents=True, exist_ok=True)
        path = self.chart_dir / ("tokens-%s.jpg" % now.strftime("%Y%m%d-%H%M%S"))
        img.save(path, "JPEG", quality=88, optimize=True, progressive=False)
        self._sweep(now)
        return path

    def _sweep(self, now: datetime.datetime):
        """删掉过期的图，最多留 CHART_KEEP 张。"""
        try:
            files = sorted(p for p in self.chart_dir.iterdir() if p.is_file())
        except OSError:
            return
        keep = set(files[-CHART_KEEP:])
        for path in files:
            if path in keep:
                continue
            try:
                if now.timestamp() - path.stat().st_mtime > CHART_TTL_SEC:
                    path.unlink()
            except OSError:
                pass

    def chart_file(self, name: str) -> Optional[Path]:
        """板子来下载的图；只认图表目录里的 jpg/png，挡掉路径穿越。"""
        name = os.path.basename(name or "")
        if not name or name.rsplit(".", 1)[-1].lower() not in ("jpg", "jpeg", "png"):
            return None
        path = self.chart_dir / name
        return path if path.is_file() else None

    def push_image(self, url: str, row: int = -1):
        if url:
            with self._lock:
                self._queue.append({"url": url, "row": row})

    def pop_image(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._queue.popleft() if self._queue else None

    def show_tokens(self, stats: Dict[str, Any], lan_ip: str, port: int) -> str:
        """画今日用量并推到板子，返回要念的一句话。"""
        path = self.render_tokens(stats)
        self.push_image("http://%s:%d/charts/%s" % (lan_ip, port, path.name))
        return "图表已推到屏幕上了。含缓存 %s，不含缓存 %s。" % (
            stats.get("total_str") or _fmt(stats.get("total")),
            stats.get("total_normalized_str") or _fmt(stats.get("total_normalized")),
        )
