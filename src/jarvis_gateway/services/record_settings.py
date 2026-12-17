"""Private, independently persisted configuration for long recordings."""
from __future__ import annotations

import copy
import json
import math
import os
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

from jarvis_gateway.services.record_storage import ensure_directory, fsync_directory


class SettingsError(ValueError):
    pass


def hermes_executable():
    from jarvis_gateway.services.record_hermes import hermes_runtime
    runtime = hermes_runtime()
    return str(runtime[0]) if runtime else None


def directory(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096 or any(ord(c) < 32 for c in value):
        raise SettingsError("保存路径必须是非空的绝对目录")
    path = Path(value).expanduser()
    if not path.is_absolute() or ".." in path.parts:
        raise SettingsError("保存路径必须是绝对目录，不能包含 ..")
    return str(path.resolve())


def validate(settings):
    for name in ("transcription_enabled", "summary_enabled"):
        if type(settings.get(name)) is not bool:
            raise SettingsError("转写和纪要开关必须为布尔值")
    if settings.get("summary_mode") not in ("api", "hermes") or settings.get("asr_mode") not in ("whisper", "api"):
        raise SettingsError("不支持的处理模式")
    for name in ("summary_api", "asr_api", "hermes"):
        item = settings.get(name)
        if not isinstance(item, dict):
            raise SettingsError("无效的接口设置")
        timeout = item.get("timeout")
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 1 <= timeout <= 3600:
            raise SettingsError("超时必须在 1–3600 秒之间")
        for key in (("model",) if name == "hermes" else ("base_url", "api_key", "model")):
            value = item.get(key)
            if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
                raise SettingsError("接口参数必须是单行文字")
        if name != "hermes" and item["base_url"]:
            try:
                url = urlsplit(item["base_url"])
                _ = url.port
                if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password or url.query or url.fragment:
                    raise ValueError()
            except ValueError:
                raise SettingsError("API 地址必须是 http(s) 的 Base URL，不含账号、查询或片段") from None
    language = settings.get("asr_language")
    if not isinstance(language, str) or len(language) > 32 or any(ord(c) < 32 for c in language):
        raise SettingsError("无效的转写语言")
    for name in ("recordings_dir", "transcripts_dir", "minutes_dir"):
        settings[name] = directory(settings.get(name))
    return settings


def _api_origin(base_url):
    if not base_url:
        return None
    url = urlsplit(base_url)  # validate() has already checked scheme, host and port.
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    return url.scheme, url.hostname, port


class RecordingSettings:
    def __init__(self, config, notes, project_root=""):
        self.lock = threading.RLock()
        self.path = Path(project_root) / "recording-settings.json" if project_root else None
        board = config.get("board", {})
        primary = config.get("llm", {}).get("primary", {})
        self.data = {
            "transcription_enabled": True,
            "summary_enabled": board.get("record_summary_enabled", True),
            "summary_mode": "api",
            "summary_api": {"base_url": primary.get("base_url", ""), "api_key": primary.get("api_key", ""),
                            "model": primary.get("model", ""), "timeout": 120},
            "asr_mode": "whisper", "asr_language": config.get("whisper", {}).get("language", "zh"),
            "asr_api": {"base_url": "", "api_key": "", "model": "whisper-1", "timeout": 120},
            "hermes": {"model": "", "timeout": 180},
            "recordings_dir": str(notes.recordings_dir),
            "transcripts_dir": str(notes.dir / "逐字稿"), "minutes_dir": str(notes.dir / "录音豆"),
        }
        self.history = {"recordings_dir": [str(notes.recordings_dir)], "transcripts_dir": [],
                        "minutes_dir": [str(notes.dir / "录音豆")]}
        if self.path and self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.data = validate(saved["settings"])
                history = saved["history"]
                self.history = {name: list(dict.fromkeys(directory(p) for p in history[name])) for name in self.history}
            except (OSError, ValueError, KeyError, TypeError):
                raise SettingsError("录音设置文件无效；未覆盖原设置") from None
        # Explicit runtime environment paths always take precedence; expose this in UI.
        self.environment_overrides = []
        for name, env in (("recordings_dir", "JARVIS_RECORDINGS_DIR"),):
            if os.environ.get(env):
                self.data[name] = directory(os.environ[env])
                self.environment_overrides.append(name)
        if os.environ.get("JARVIS_NOTES_DIR"):
            for name, subdir in (("minutes_dir", "录音豆"), ("transcripts_dir", "逐字稿")):
                self.data[name] = directory(str(Path(os.environ["JARVIS_NOTES_DIR"]).expanduser() / subdir))
                self.environment_overrides.append(name)
        validate(self.data)
        for name in self.history:
            if self.data[name] not in self.history[name]:
                self.history[name].append(self.data[name])

    def snapshot(self):
        with self.lock:
            data = copy.deepcopy(self.data)
            summary = data["summary_api"]
            asr = data["asr_api"]
            status = {
                "hermes_available": bool(hermes_executable()),
                "summary_configured": bool(hermes_executable()) if data["summary_mode"] == "hermes" else
                                      bool(summary["base_url"] and summary["model"] and summary["api_key"]),
                "asr_configured": data["asr_mode"] == "whisper" or bool(asr["base_url"] and asr["model"] and asr["api_key"]),
            }
            for name in ("summary_api", "asr_api"):
                data[name]["api_key_set"] = bool(data[name].pop("api_key"))
            return {"settings": data, "status": status, "environment_overrides": self.environment_overrides[:]}

    def prepare(self, patch):
        if not isinstance(patch, dict) or patch.keys() - self.data.keys():
            raise SettingsError("包含未知设置项")
        data = copy.deepcopy(self.data)
        for name, value in patch.items():
            if name in ("summary_api", "asr_api", "hermes"):
                if not isinstance(value, dict) or value.keys() - data[name].keys():
                    raise SettingsError("包含未知接口参数")
                data[name].update(value)
            else:
                data[name] = value
        validate(data)
        for name, label in (("asr_api", "转写"), ("summary_api", "纪要")):
            previous = self.data[name]
            if (previous["api_key"] and "api_key" not in patch.get(name, {})
                    and _api_origin(data[name]["base_url"]) != _api_origin(previous["base_url"])):
                raise SettingsError(f"{label} API 服务地址已更换，请重新填写密钥，或勾选清除旧密钥。")
        for name in self.environment_overrides:
            if data[name] != self.data[name]:
                raise SettingsError("该保存路径由环境变量控制，不能在网页修改")
        for name in self.history:
            try:
                path = Path(data[name])
                ensure_directory(path)
                with tempfile.TemporaryFile(dir=path) as fh:
                    fh.write(b"write-check")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError:
                raise SettingsError("保存目录不可创建或不可写，请检查目录权限") from None
        history = copy.deepcopy(self.history)
        for name in history:
            if data[name] not in history[name]:
                history[name].append(data[name])
        return data, history

    def commit(self, data, history):
        if self.path:
            temporary = None
            replaced = False
            try:
                ensure_directory(self.path.parent)
                fd, temporary = tempfile.mkstemp(prefix=".recording-settings-", dir=self.path.parent)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"version": 1, "settings": data, "history": history}, fh, ensure_ascii=False, indent=2)
                    fh.write("\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(temporary, self.path)
                replaced = True
                fsync_directory(self.path.parent)
            except OSError:
                if not replaced:
                    raise SettingsError("录音设置保存失败，未更改运行配置") from None
                # Rename is the commit point: keep runtime consistent with the visible file.
                print("[!] 录音设置已应用，但目录同步失败；请检查持久化存储", flush=True)
            finally:
                if temporary:
                    Path(temporary).unlink(missing_ok=True)
        self.data, self.history = data, history
