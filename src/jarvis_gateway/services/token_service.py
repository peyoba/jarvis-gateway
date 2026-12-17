"""Today's known token usage, with a private aggregate-only restart cache.

OpenToken and the gateway's own usage are separate views, never added together.
A failed refresh keeps today's last valid tool snapshot, explicitly marked stale.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:
    from jarvis_gateway.llm.client import LLMUsage

# UI progress reference only, not an account balance. Cache reads dominate it.
REFERENCE_DAILY_TOKENS = 50_000_000
TOKEN_BASIS = "with_cache"  # input + output + cache_read + cache_write
COLLECTOR_TIMEOUT = 30.0
CACHE_VERSION = 1
CACHE_MAX_BYTES = 64 * 1024
CACHE_FIELDS = ("with_cache", "normalized", "input", "output", "cache_read", "cache_write")
COLLECTION_WARNINGS = ("auth_rejected", "http_error", "cache_stale")
LOG = logging.getLogger(__name__)


def format_tokens(n: int) -> str:
    """Format token count into a compact readable string."""
    if n >= 100_000_000:
        return f"{n / 100_000_000:.2f}亿"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    if n >= 1_000:
        return f"{n / 1_000:.1f}千"
    return str(n)


def _counts(value: Any, *, total: bool = False) -> Dict[str, int]:
    """Validate aggregate maps; reject truncated or inconsistent cache data."""
    if not isinstance(value, dict) or len(value) > 128:
        raise ValueError("invalid counts")
    for name, count in value.items():
        if (not isinstance(name, str) or not name or len(name) > 64
                or any(ord(c) < 32 for c in name)
                or type(count) is not int or not 0 <= count <= 2**63 - 1):
            raise ValueError("invalid count")
    if total:
        if value.get("TOTAL") != sum(v for k, v in value.items() if k != "TOTAL"):
            raise ValueError("inconsistent total")
    elif "TOTAL" in value:
        raise ValueError("reserved tool name")
    return dict(value)


def _timestamp(value: Any) -> float:
    if type(value) not in (int, float) or value < 0 or value > 1e12 or not math.isfinite(value):
        raise ValueError("invalid timestamp")
    return float(value)


class TokenService:
    def __init__(self, opentoken_bin: str | None = None, poll_interval: float = 5.0,
                 *, cache_path: str | Path | None = None,
                 collector_timeout: float = COLLECTOR_TIMEOUT):
        resolved = None
        if opentoken_bin:
            expanded = os.path.expanduser(opentoken_bin)
            if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
                resolved = expanded
        if not resolved:
            resolved = shutil.which("opentoken")

        self.opentoken_bin = resolved
        self.poll_interval = max(0.1, float(poll_interval))
        self.collector_timeout = max(1.0, min(60.0, float(collector_timeout)))
        # No implicit home/project path: isolated tests and standalone users are
        # memory-only unless they explicitly opt into persistence.
        self.cache_path = Path(cache_path).expanduser() if cache_path is not None else None
        self._cache_health = "empty" if self.cache_path is not None else "disabled"
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._day = date.today()
        self._clear_usage()
        self._fetch_error: Optional[str] = None
        self._collection_error: Optional[str] = None
        self._load_cache()

    def _clear_usage(self):
        self._local_tools: Dict[str, int] = {}
        self._local_update = 0.0
        self._local_estimated = False
        self._local_incomplete = False
        self._llm_calls = 0
        self._external: Optional[Dict[str, int]] = None
        self._external_normalized: Optional[Dict[str, int]] = None
        self._external_cache: Dict[str, int] = {}
        self._external_update = 0.0
        self._external_ok = False
        self._external_warnings: list[str] = []

    def _load_cache(self):
        if self.cache_path is None:
            return
        try:
            if self.cache_path.stat().st_size > CACHE_MAX_BYTES:
                raise ValueError("oversized cache")
            saved = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("version") != CACHE_VERSION:
                raise ValueError("invalid cache version")
            if saved.get("date") != self._day.isoformat():
                self._cache_health = "previous_day"
                return
            local = saved["local"]
            tools = _counts(local["tools"])
            updated = _timestamp(local["updated_at"])
            calls = local["llm_calls"]
            if type(calls) is not int or calls < 0:
                raise ValueError("invalid call count")
            if type(local["estimated"]) is not bool or type(local["incomplete"]) is not bool:
                raise ValueError("invalid usage flags")
            external = saved.get("external")
            if external is not None:
                ext_tools = _counts(external["tools"], total=True)
                normalized = _counts(external["normalized"], total=True)
                totals = external["totals"]
                if (not isinstance(totals, dict) or set(totals) != set(CACHE_FIELDS)
                        or any(type(v) is not int or v < 0 for v in totals.values())
                        or set(ext_tools) != set(normalized)
                        or totals["with_cache"] != ext_tools["TOTAL"]
                        or totals["normalized"] != normalized["TOTAL"]
                        or totals["normalized"] != totals["input"] + totals["output"]
                        or totals["with_cache"] != sum(totals[k] for k in CACHE_FIELDS[2:])):
                    raise ValueError("inconsistent cache bases")
                ext_updated = _timestamp(external["updated_at"])
                warnings = external.get("warnings", [])
                if (not isinstance(warnings, list)
                        or any(w not in COLLECTION_WARNINGS for w in warnings)):
                    raise ValueError("invalid warning categories")
                self._external = ext_tools
                self._external_normalized = normalized
                self._external_cache = dict(totals)
                self._external_update = ext_updated
                self._external_warnings = list(warnings)
            self._local_tools = tools
            self._local_update = updated
            self._llm_calls = calls
            self._local_estimated = local["estimated"]
            self._local_incomplete = local["incomplete"]
            # A disk restore is not a successful live collection.
            self._collection_error = "awaiting_refresh" if external is not None else None
            self._cache_health = "ok"
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError):
            self._clear_usage()
            self._cache_health = "invalid_cache"
            LOG.warning("Token aggregate cache is unreadable or invalid; ignored")

    def _persist_locked(self):
        """Atomic, mode-0600 JSON; only today's aggregate counts and provenance."""
        if self.cache_path is None:
            return
        external = None
        if self._external is not None:
            external = {
                "tools": self._external, "normalized": self._external_normalized,
                "totals": self._external_cache, "updated_at": self._external_update,
                "warnings": self._external_warnings,
            }
        saved = {
            "version": CACHE_VERSION, "date": self._day.isoformat(),
            "local": {"tools": self._local_tools, "updated_at": self._local_update,
                      "estimated": self._local_estimated, "incomplete": self._local_incomplete,
                      "llm_calls": self._llm_calls},
            "external": external,
        }
        temp_path = None
        try:
            self.cache_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=f".{self.cache_path.name}.", dir=self.cache_path.parent)
            temp_path = Path(name)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                os.fchmod(out.fileno(), 0o600)
                json.dump(saved, out, ensure_ascii=False, separators=(",", ":"))
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_path, self.cache_path)
            self._cache_health = "ok"
        except OSError as exc:
            self._cache_health = "write_failed"
            # Do not log raw collector output, configuration, or credentials.
            LOG.warning("Token aggregate cache write failed (%s)", type(exc).__name__)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._worker, daemon=True, name="TokenService")
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._thread and self._thread.ident != threading.get_ident():
            self._thread.join(timeout=self.collector_timeout + 2)

    def _reset_day(self):
        today = date.today()
        if today != self._day:
            self._day = today
            self._clear_usage()
            self._collection_error = None
            self._persist_locked()

    def add_local_tokens(self, count: int, tool_name: str = "Jarvis"):
        """Keep a known local estimate; an external view never adds this subset."""
        count = max(0, int(count))
        if not count:
            return
        _counts({tool_name: count})
        with self._lock:
            self._reset_day()
            self._local_tools[tool_name] = self._local_tools.get(tool_name, 0) + count
            self._local_estimated = True
            self._local_update = time.time()
            self._persist_locked()

    def add_llm_usage(self, usage: LLMUsage):
        """Record returned provider usage; failed/unknown bills stay explicit."""
        if not usage.calls:
            return
        with self._lock:
            self._reset_day()
            self._llm_calls += usage.calls
            if usage.total_tokens:
                self._local_tools["Jarvis"] = self._local_tools.get("Jarvis", 0) + usage.total_tokens
            self._local_estimated |= usage.estimated
            self._local_incomplete |= usage.incomplete
            self._local_update = time.time()
            self._persist_locked()

    def _fetch_opentoken_usage(self) -> Optional[Dict[str, Any]]:
        """One bounded JSON preview, filtered to today; no second full-history scan."""
        self._fetch_error = None
        if not self.opentoken_bin:
            self._fetch_error = "missing_binary"
            return None
        today_str = date.today().isoformat()
        try:
            result = subprocess.run(
                [self.opentoken_bin, "preview", "--since", today_str, "--json"],
                capture_output=True, text=True, timeout=self.collector_timeout,
            )
        except subprocess.TimeoutExpired:
            self._fetch_error = "timeout"
            return None
        except (OSError, UnicodeError):
            self._fetch_error = "execution_failed"
            return None
        if result.returncode != 0:
            self._fetch_error = f"exit_{result.returncode}"
            return None
        try:
            payload = json.loads(result.stdout)
        except (ValueError, TypeError):
            self._fetch_error = "invalid_json"
            return None
        rows = payload.get("rows") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            self._fetch_error = "invalid_rows"
            return None
        tools: Dict[str, int] = {}
        normalized: Dict[str, int] = {}
        totals = {k: 0 for k in CACHE_FIELDS}
        for row in rows:
            if not isinstance(row, dict):
                self._fetch_error = "invalid_rows"
                return None
            if row.get("date") != today_str:
                continue
            name = row.get("tool") or "unknown"
            try:
                inp = int(row.get("input", 0) or 0)
                out = int(row.get("output", 0) or 0)
                cache_read = int(row.get("cache_read", 0) or 0)
                cache_write = int(row.get("cache_write", 0) or 0)
                norm = int(row.get("normalized", inp + out))
                _counts({name: inp})
                if min(inp, out, cache_read, cache_write, norm) < 0 or norm != inp + out:
                    raise ValueError("inconsistent row")
            except (TypeError, ValueError):
                # Skipping a malformed row would silently undercount today's cache.
                self._fetch_error = "invalid_today_row"
                return None
            with_cache = inp + out + cache_read + cache_write
            tools[name] = tools.get(name, 0) + with_cache
            normalized[name] = normalized.get(name, 0) + norm
            for key, value in zip(CACHE_FIELDS, (with_cache, norm, inp, out, cache_read, cache_write)):
                totals[key] += value
        if not tools:
            self._fetch_error = "no_today_rows"
            return None
        tools["TOTAL"] = totals["with_cache"]
        normalized["TOTAL"] = totals["normalized"]
        # Only safe, recognized health categories; never persist raw stderr.
        stderr = getattr(result, "stderr", "") or ""
        warnings = [warning for warning in COLLECTION_WARNINGS if warning in stderr]
        return {"date": today_str, "tools": tools, "normalized": normalized,
                "totals": totals, "warnings": warnings}

    def _fetch_opentoken_stats(self) -> Optional[Dict[str, int]]:
        usage = self._fetch_opentoken_usage()
        return dict(usage["tools"]) if usage is not None else None

    def _poll_once(self):
        day = date.today()
        self._fetch_error = None
        usage = self._fetch_opentoken_usage()
        with self._lock:
            self._reset_day()
            if day != self._day or (usage and usage.get("date", day.isoformat()) != self._day.isoformat()):
                # A collection straddling midnight must not publish yesterday as today.
                return
            self._external_ok = usage is not None
            self._collection_error = None if usage is not None else (self._fetch_error or "unavailable")
            if usage is not None:
                self._external = dict(usage["tools"])
                self._external_normalized = dict(usage["normalized"])
                self._external_cache = dict(usage["totals"])
                self._external_warnings = list(usage.get("warnings", []))
                self._external_update = time.time()
                self._persist_locked()

    def _worker(self):
        while not self._stop_event.is_set():
            if self.opentoken_bin:
                self._poll_once()
            self._stop_event.wait(self.poll_interval)

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            self._reset_day()
            external = self._external is not None
            fresh = (external and self._external_ok
                     and time.time() - self._external_update <= max(90, self.collector_timeout + self.poll_interval * 3))
            tools = dict(self._external if external else self._local_tools)
            total = tools.get("TOTAL", 0) if external else sum(tools.values())
            active = sorted(((k, v) for k, v in tools.items() if k != "TOTAL" and v > 0),
                            key=lambda item: item[1], reverse=True)
            labels = [f"总计  {format_tokens(total)}"]
            labels.extend(f"{k}  {format_tokens(v)}" for k, v in active[:3])
            labels.extend(["空闲"] * (4 - len(labels)))
            normalized_tools = dict(self._external_normalized or tools) if external else dict(tools)
            cache_totals = dict(self._external_cache) if external else {}
            total_normalized = normalized_tools.get("TOTAL", total) if external else total
            scope = "today_tools" if external else (
                "today_gateway" if self.cache_path is not None else "gateway_session"
            )
            health = ("stale" if not fresh else ("partial" if self._external_warnings else "ok")) if external else (
                "degraded" if self.opentoken_bin else "local"
            )
            return copy.deepcopy({
                "total": total, "total_str": format_tokens(total),
                "total_normalized": total_normalized,
                "total_normalized_str": format_tokens(total_normalized),
                "basis": TOKEN_BASIS if external else ("known_usage" if self.cache_path is not None else "session"),
                "input": int(cache_totals.get("input", 0)),
                "output": int(cache_totals.get("output", 0)),
                "cache_read": int(cache_totals.get("cache_read", 0)),
                "cache_write": int(cache_totals.get("cache_write", 0)),
                "tools_normalized": normalized_tools,
                "pct": min(100, int(total / REFERENCE_DAILY_TOKENS * 100)),
                "line1": f"{active[0][0]}: {format_tokens(active[0][1])}" if active else "全部空闲",
                "line2": " | ".join(f"{k}: {format_tokens(v)}" for k, v in active[1:3]) or "全部空闲",
                "labels": labels, "tools": tools,
                "active_tool": active[0][0] if active else "Jarvis",
                "last_update": self._external_update if external else self._local_update,
                "is_busy": bool(active),
                "source": "OpenToken" if external else (
                    "GatewayUsage" if self._llm_calls and not self._local_estimated else "LocalEstimator"
                ),
                "scope": scope, "health": health,
                "cached": bool(external and not fresh),
                "collection_error": self._collection_error or ("expired" if external and not fresh else None),
                "collection_warnings": list(self._external_warnings) if external else [],
                "external_last_update": self._external_update,
                "estimated": not external and self._local_estimated,
                "incomplete": bool(self._external_warnings) if external else self._local_incomplete,
                # Tool logs, even when fresh, are not an entire account's bill.
                "account_complete": False,
                "llm_calls": self._llm_calls,
                "gateway_total": sum(self._local_tools.values()),
                "gateway_tools": dict(self._local_tools),
                "gateway_estimated": self._local_estimated,
                "gateway_incomplete": self._local_incomplete,
                "gateway_last_update": self._local_update,
                "persistence": "disk" if self.cache_path is not None else "memory",
                "cache_health": self._cache_health,
                "date": self._day.isoformat(),
            })

    def get_stats_text(self) -> str:
        data = self.get_snapshot()
        if data["source"] != "OpenToken":
            scope = "今日网关" if data["scope"] == "today_gateway" else "本次网关会话"
            label = "估算使用" if data["estimated"] else "已知用量"
            unknown = "失败或超时请求的额外用量未知。" if data["incomplete"] else ""
            return f"{data['date']} {scope}{label} {data['total_str']} 词元，非全账户账单。" + unknown
        state = "当日缓存，刷新未完成" if data["cached"] else "已刷新"
        if data["incomplete"]:
            state += "，部分云账户未同步"
        return (f"{data['date']} 今日已知工具用量：含缓存 {data['total_str']}、"
                f"不含缓存 {data['total_normalized_str']} 词元（本机采集，{state}），非全账户账单。")

    def get_cursor_status_payload(self) -> Dict[str, Any]:
        """Payload for ESP32 /cursor-status polling."""
        stats = self.get_snapshot()
        return {
            # No Cursor hook here; do not pretend a Cursor agent is running.
            "cursor_running": False, "mode": "gateway",
            "agent_active": stats.get("is_busy", False),
            "hook_status": "local", "hook_event": "token_update",
            "hook_message": f"今日: {stats.get('total_str', '--')}",
            "source": stats.get("source", "OpenToken"),
            "scope": stats["scope"], "health": stats["health"], "date": stats["date"],
            "ai_model": stats.get("active_tool", "Jarvis"),
            "today_tokens": stats.get("total", 0),
            "today_tokens_str": stats.get("total_str", "--"),
            "today_tokens_normalized_str": stats.get("total_normalized_str", "--"),
            "basis": stats.get("basis", TOKEN_BASIS),
            "cache_read": stats.get("cache_read", 0), "pct": stats.get("pct", 0),
            "title": "今日用量", "account_balance": "--", "deepseek_balance": "--",
            "line1": stats.get("line1", "--"), "line2": stats.get("line2", "--"),
            "labels": stats.get("labels", []),
        }

    def get_deepseek_balance_payload(self) -> Dict[str, Any]:
        """Legacy shape, but never invent an account balance."""
        stats = self.get_snapshot()
        return {
            "is_available": False, "balance_str": "--", "balance_infos": [],
            "today_tokens": stats.get("total", 0),
            "today_tokens_str": stats.get("total_str", "--"),
            "pct": stats.get("pct", 0),
            "note": "Provider balance is not exposed by Jarvis Gateway.",
        }
