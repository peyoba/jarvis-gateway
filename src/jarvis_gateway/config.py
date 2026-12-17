"""
Configuration management for Jarvis Gateway.
Loads JSON configuration with deep-merge support and environment fallback.
"""

from __future__ import annotations

import copy
import ipaddress
import json
import math
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict

# Detect default whisper-server binary
_WHISPER_SERVER_DEFAULT = shutil.which("whisper-server") or "/opt/homebrew/bin/whisper-server"
_WHISPER_CLI_DEFAULT = shutil.which("whisper-cli") or "/opt/homebrew/bin/whisper-cli"
_OPENTOKEN_DEFAULT = shutil.which("opentoken") or "~/.local/bin/opentoken"

DEFAULT_CONFIG: Dict[str, Any] = {
    "gateway": {
        # Loopback by default: set "0.0.0.0" to expose the gateway to your LAN.
        "host": "127.0.0.1",
        "port": 18888,
        "auth_token": "",  # Optional Bearer / X-Jarvis-Token for LAN authentication
        # Extra Host header values accepted by the DNS-rebinding guard (e.g. "jarvis.lan").
        "allowed_hosts": [],
        "enable_legacy_data_port": False,  # Deprecated alias of data_service.port (8080)
    },
    "whisper": {
        "cli_bin": _WHISPER_CLI_DEFAULT,
        "server_bin": _WHISPER_SERVER_DEFAULT,
        "model": "~/.cache/whisper/ggml-small-q5_1.bin",
        "port": 18889,
        "language": "zh",
        "prompt": "以下是普通话简体中文语音输入。",
        "beam_size": 2,
    },
    "tts": {
        "voice": "Tingting",
        "gain": 1.3,
    },
    "typing": {
        "polish_threshold_sec": 2.8,
        "speak_typed": False,
        "default_mode": "auto",  # auto | raw | polish | dialog
    },
    "memory": {
        # 对话长期记忆：记住上下文，并定期把对话提炼成事实与行为笔记。
        "enabled": True,
        "dir": "~/.jarvis/memory",
        "history_turns": 6,
        "recall_facts": 5,
        "consolidate_every": 6,
        "min_interval_sec": 20.0,
        "max_facts": 240,
        "persona_chars": 1200,
    },
    "llm": {
        "total_timeout": 16.0,
        "primary": {
            "name": "Primary",
            "api_key": "",
            "base_url": "",
            "model": "",
            "timeout": 8.0,
        },
        "fallback": {
            "name": "Fallback",
            "api_key": "",
            "base_url": "",
            "model": "",
            "timeout": 8.0,
        },
    },
    "data_service": {
        "port": 8080,
        "opentoken_bin": _OPENTOKEN_DEFAULT,
        "weather_city": "Beijing",
        "weather_label": "北京",
        "weather_provider": "wttr",
        "qweather": {
            "api_host": "",
            "latitude": None,
            "longitude": None,
            "api_key_file": "~/.config/jarvis-gateway/qweather.key",
            "max_age_sec": 1800,
        },
    },
    "board": {
        # 语音速记（「记一下……」）和录音豆（长录音）写到这个目录下的 Markdown 文件。
        "notes_dir": "~/.jarvis/notes",
        # 录音豆原始音频的副本目录；留空表示放在 notes_dir/recordings 下，方便和 Markdown 记录对照复听。
        "recordings_dir": "",
        # 语音打字/语音对话的短录音上限（秒）：板子短按只说一句，超了引导改用录音功能。
        "short_max_seconds": 60,
        # 录音豆（专门的长录音）单段上限（秒）；真正的天花板是单次 POST 8 MiB，约 262 秒。
        "bean_max_seconds": 120,
        # /record 长会话：有界 ASR 段和整场预算，原音频始终保留。
        "record_segment_seconds": 60,
        "record_max_seconds": 21600,
        "record_summary_enabled": True,
        # 增益前、去直流 RMS 的明显静音阈值；0 禁用预过滤。
        "record_silence_rms": 40,
        # 板子自动 OTA 用的固件镜像（muse-gadget.bin）；留空表示不下发固件。
        "firmware_bin": "",
    },
}


_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ConfigError(ValueError):
    """Raised when configuration would be unsafe or internally inconsistent."""


def expand_env(value: Any, *, strict: bool = False, path: str = "") -> Any:
    """Expand ``${VAR}`` references without ever printing their values.

    ``strict`` is used for security-sensitive fields such as the gateway token.
    Optional provider credentials may continue to use the historical empty-value
    fallback, but an explicitly requested security variable must never silently
    disable protection.
    """
    if isinstance(value, str):

        def replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name in os.environ and (os.environ[name].strip() or not strict):
                return os.environ[name]
            if strict:
                field = path or "configuration"
                raise ConfigError(f"missing environment variable for {field}: {name}")
            return ""

        return _ENV_PATTERN.sub(replace, value)
    if isinstance(value, dict):
        return {
            k: expand_env(v, strict=strict, path=f"{path}.{k}" if path else str(k))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [
            expand_env(v, strict=strict, path=f"{path}[{i}]")
            for i, v in enumerate(value)
        ]
    return value


def validate_config(cfg: Dict[str, Any]) -> None:
    """Fail closed before binding a non-loopback gateway socket."""
    for section in DEFAULT_CONFIG:
        if not isinstance(cfg.get(section), dict):
            raise ConfigError(f"{section} must be an object")
    gateway = cfg.get("gateway", {})
    host = gateway.get("host", "127.0.0.1")
    token = gateway.get("auth_token", "")
    if not isinstance(host, str) or not host or host != host.strip() or any(c.isspace() for c in host):
        raise ConfigError("gateway.host must be a nonempty string")
    if not isinstance(token, str) or (token and not re.fullmatch(r"[\x21-\x7e]+", token)):
        raise ConfigError("gateway.auth_token must contain only visible ASCII characters without whitespace")
    host = host.strip().lower()
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback and not token:
        raise ConfigError(
            "gateway.auth_token is required when gateway.host is not loopback; "
            "refusing to expose an unauthenticated gateway"
        )

    if _ENV_PATTERN.search(token):
        raise ConfigError(
            "gateway.auth_token still contains an unresolved environment placeholder"
        )
    for section in ("gateway", "whisper", "data_service"):
        port = cfg[section].get("port")
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ConfigError(f"{section}.port must be an integer between 1 and 65535")
    if cfg["gateway"]["port"] == cfg["whisper"]["port"]:
        raise ConfigError("gateway.port and whisper.port must be different")
    if gateway.get("enable_legacy_data_port") and cfg["data_service"]["port"] in (
        gateway["port"], cfg["whisper"]["port"]
    ):
        raise ConfigError("enabled data_service.port must differ from gateway.port and whisper.port")
    for section, key in (("gateway", "enable_legacy_data_port"), ("typing", "speak_typed")):
        if not isinstance(cfg[section].get(key), bool):
            raise ConfigError(f"{section}.{key} must be a boolean")
    allowed = gateway.get("allowed_hosts", [])
    if not isinstance(allowed, list) or not all(isinstance(h, str) for h in allowed):
        raise ConfigError("gateway.allowed_hosts must be a list of strings")
    if cfg["typing"].get("default_mode") not in ("auto", "raw", "polish", "dialog"):
        raise ConfigError("typing.default_mode must be auto, raw, polish or dialog")
    for section, keys in (
        ("whisper", ("cli_bin", "server_bin", "model", "language", "prompt")),
        ("tts", ("voice",)),
        ("data_service", ("opentoken_bin", "weather_city", "weather_label")),
        ("board", ("notes_dir", "recordings_dir", "firmware_bin")),
    ):
        for key in keys:
            if not isinstance(cfg[section].get(key), str):
                raise ConfigError(f"{section}.{key} must be a string")
    data_service = cfg["data_service"]
    provider = data_service.get("weather_provider", "wttr")
    if provider not in ("wttr", "qweather", "auto"):
        raise ConfigError("data_service.weather_provider must be wttr, qweather or auto")
    if provider in ("qweather", "auto"):
        weather = data_service.get("qweather")
        if not isinstance(weather, dict):
            raise ConfigError("data_service.qweather must be an object")
        api_host = weather.get("api_host")
        if (not isinstance(api_host, str) or len(api_host) > 253 or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+qweatherapi\.com", api_host, re.I
        )):
            raise ConfigError("data_service.qweather.api_host must be the assigned qweatherapi.com hostname")
        for coord, limit in (("latitude", 90), ("longitude", 180)):
            value = weather.get(coord)
            if type(value) not in (int, float) or not -limit <= value <= limit:
                raise ConfigError(f"data_service.qweather.{coord} must be a number between {-limit} and {limit}")
        key_file = weather.get("api_key_file")
        if not isinstance(key_file, str) or not key_file.strip():
            raise ConfigError("data_service.qweather.api_key_file must be a nonempty path")
        max_age = weather.get("max_age_sec")
        if type(max_age) is not int or not 60 <= max_age <= 86400:
            raise ConfigError("data_service.qweather.max_age_sec must be an integer between 60 and 86400")
    beam = cfg["whisper"].get("beam_size")
    if isinstance(beam, bool) or not isinstance(beam, int) or not 0 <= beam <= 128:
        raise ConfigError("whisper.beam_size must be an integer between 0 and 128")
    # 短录音（语音打字/对话）和长录音（录音豆）各有自己的时长预算，短的必须不大于长的。
    board_cfg = cfg["board"]
    for key in ("short_max_seconds", "bean_max_seconds"):
        value = board_cfg.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 600:
            raise ConfigError(f"board.{key} must be an integer between 1 and 600 seconds")
    if board_cfg["short_max_seconds"] > board_cfg["bean_max_seconds"]:
        raise ConfigError("board.short_max_seconds must not exceed board.bean_max_seconds")
    for key, low, high in (("record_segment_seconds", 1, 120),
                           ("record_max_seconds", 1, 21600),
                           ("record_silence_rms", 0, 1000)):
        value = board_cfg.get(key, DEFAULT_CONFIG["board"][key])
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"board.{key} must be an integer between {low} and {high}")
    if board_cfg.get("record_segment_seconds", 60) > board_cfg.get("record_max_seconds", 21600):
        raise ConfigError("board.record_segment_seconds must not exceed board.record_max_seconds")
    if not isinstance(board_cfg.get("record_summary_enabled", True), bool):
        raise ConfigError("board.record_summary_enabled must be a boolean")

    memory = cfg.get("memory", {})
    if not isinstance(memory.get("enabled"), bool):
        raise ConfigError("memory.enabled must be a boolean")
    if not isinstance(memory.get("dir"), str) or not memory["dir"].strip():
        raise ConfigError("memory.dir must be a nonempty string")
    for key, low, high in (
        ("history_turns", 0, 40),
        ("recall_facts", 0, 20),
        ("consolidate_every", 1, 100),
        ("max_facts", 10, 5000),
        ("persona_chars", 100, 8000),
    ):
        value = memory.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise ConfigError(f"memory.{key} must be an integer between {low} and {high}")
    interval = memory.get("min_interval_sec")
    if isinstance(interval, bool) or not isinstance(interval, (int, float)) or not 0 <= interval <= 86400:
        raise ConfigError("memory.min_interval_sec must be a number between 0 and 86400")

    def number(value: Any, field: str, maximum: float, *, allow_zero: bool = False):
        if (
            isinstance(value, bool) or not isinstance(value, (int, float))
            or value > maximum or not math.isfinite(value)
            or (value < 0 if allow_zero else value <= 0)
        ):
            raise ConfigError(f"{field} must be a finite number in the supported range")

    number(cfg["typing"].get("polish_threshold_sec"), "typing.polish_threshold_sec", 120)
    number(cfg["tts"].get("gain"), "tts.gain", 10, allow_zero=True)
    number(cfg["llm"].get("total_timeout", 16), "llm.total_timeout", 300)
    for channel in ("primary", "fallback"):
        if not isinstance(cfg["llm"].get(channel), dict):
            raise ConfigError(f"llm.{channel} must be an object")
        for key in ("api_key", "base_url", "model", "name"):
            if not isinstance(cfg["llm"][channel].get(key), str):
                raise ConfigError(f"llm.{channel}.{key} must be a string")
        number(cfg["llm"][channel].get("timeout"), f"llm.{channel}.timeout", 300)


def deep_merge(base: Dict[str, Any], override: Dict[str, Any] | None) -> Dict[str, Any]:
    """Recursively merge override dictionary into base dictionary."""
    out = copy.deepcopy(base)
    if not override:
        return out
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def find_config_file(explicit_path: str | Path | None = None) -> Path | None:
    """Find configuration file from explicit path, env var, or standard locations."""
    if explicit_path:
        p = Path(explicit_path).expanduser().resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(f"config file not found: {p}")

    env_path = os.getenv("JARVIS_CONFIG")
    if env_path:
        p = Path(env_path).expanduser().resolve()
        if p.is_file():
            return p
        raise FileNotFoundError(f"config file not found: {p}")

    # Standard search paths
    search_dirs = [
        Path.cwd(),
        Path(__file__).resolve().parent.parent.parent,  # Jarvis-Gateway root
        Path.home() / ".config" / "jarvis-gateway",
    ]
    for d in search_dirs:
        cfg = d / "config.json"
        if cfg.is_file():
            return cfg
    return None


def load_config(config_path: str | Path | None = None) -> Dict[str, Any]:
    """
    Load configuration with deep merge over DEFAULT_CONFIG.
    Expands user home ~ paths automatically.
    """
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    target = find_config_file(config_path)

    if target and target.is_file():
        try:
            with open(target, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if not isinstance(user_cfg, dict):
                raise ConfigError("configuration root must be an object")
            # A missing token variable is a configuration error even when the
            # host is loopback: the operator explicitly requested a secret.
            gateway_cfg = user_cfg.get("gateway", {}) if isinstance(user_cfg, dict) else {}
            raw_token = gateway_cfg.get("auth_token") if isinstance(gateway_cfg, dict) else None
            expanded = expand_env(user_cfg)
            if isinstance(raw_token, str) and _ENV_PATTERN.search(raw_token):
                expanded["gateway"]["auth_token"] = expand_env(
                    raw_token, strict=True, path="gateway.auth_token"
                )
            cfg = deep_merge(cfg, expanded)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            # JSON errors may contain private source text; never echo the parser
            # exception or silently replace an explicitly supplied configuration.
            raise ConfigError("cannot read configuration: invalid JSON or unreadable file") from exc
    else:
        # Check if config.example.json exists
        example = Path.cwd() / "config.example.json"
        if example.is_file() and not (Path.cwd() / "config.json").is_file():
            print("[i] 未找到 config.json，正在以默认配置启动。可参考 config.example.json 自定义。", flush=True)

    if os.environ.get("JARVIS_AUTH_TOKEN"):
        cfg["gateway"]["auth_token"] = os.environ["JARVIS_AUTH_TOKEN"]
    validate_config(cfg)

    # Normalize expanded paths
    if "whisper" in cfg:
        for k in ("cli_bin", "server_bin", "model"):
            if k in cfg["whisper"] and isinstance(cfg["whisper"][k], str):
                cfg["whisper"][k] = os.path.expanduser(cfg["whisper"][k])

    if "data_service" in cfg and "opentoken_bin" in cfg["data_service"]:
        cfg["data_service"]["opentoken_bin"] = os.path.expanduser(
            str(cfg["data_service"]["opentoken_bin"])
        )

    return cfg
