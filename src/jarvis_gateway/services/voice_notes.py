"""
Voice notes into a Markdown inbox.

Two kinds of note, one file each, grouped under a ``## YYYY-MM-DD`` heading per day:

* 语音速记 (quick note): a sentence that starts with a trigger such as 「记一下」.
  Only the words after the trigger are kept.
* 录音豆 (voice bean): a long recording the board marks with ``?note=1``.
  The transcript is stored with a one-line summary, an optional audio copy under
  ``recordings/`` and the local digest lines when the model produced any.

Quick notes deduplicate exact text per day. Audio beans deduplicate their raw
audio identity across days, and never discard audio because a model/note failed.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import re
import threading
import wave
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
from urllib.parse import quote

from jarvis_gateway.audio.converter import pcm_to_wav_bytes
from jarvis_gateway.services.record_storage import atomic_write_bytes, atomic_write_text


class NoteWriteError(OSError):
    """An archive receipt must not claim success when Markdown was not persisted."""


def record_clock(at_ms: int) -> str:
    seconds, millis = divmod(at_ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return "%02d:%02d:%02d.%03d" % (hours, minutes, seconds, millis)


def audio_link(path: Path, base: Path) -> str:
    return quote(os.path.relpath(path, base), safe="/._-")

QUICK_FILE = "语音速记.md"
BEAN_FILE = "录音豆.md"
# 录音豆是长录音：短按一下（不足 3 秒）几乎必然是误触，不存档、不生成纪要。
BEAN_MIN_SECONDS = 3.0

TRIGGERS = (
    "帮我记一下", "帮我记一笔", "帮我记下", "帮我记录", "帮我记",
    "记录一下", "记一下", "记下来", "记一笔", "记个事", "记到",
    "速记", "记下",
)
# 长词优先：「帮我记下」必须先于「帮我记」匹配，否则会吃掉「下」字。
_TRIGGERS_BY_LEN = tuple(sorted(TRIGGERS, key=len, reverse=True))
_LEAD = re.compile(r"^[\s，,。.、：:；;—-]+")

BEAN_MIN_CHARS = 2       # 再短就是噪声，不是话
BEAN_SUMMARY_OVER = 60   # 超过这个字数才补一行摘要


def split_trigger(text: str) -> Tuple[str, bool]:
    """剥掉开头的触发词和标点，并返回有没有触发词。

    不能只看「剥完和原文不一样」：句末的「。」也会被剥掉，「画个用量图。」就会被误判成速记。
    """
    rest = (text or "").strip()
    matched = False
    while True:
        for trig in _TRIGGERS_BY_LEN:
            if rest.startswith(trig):
                rest = _LEAD.sub("", rest[len(trig):])
                matched = True
                break
        else:
            break
    return rest.strip(" ，,。.、；;"), matched


def _section(lines: List[str], date_str: str) -> Optional[Tuple[int, int]]:
    """当天小节的 (标题行, 结束行)；没有返回 None。"""
    marker = "## " + date_str
    if marker not in lines:
        return None
    start = lines.index(marker)
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return start, end


def _insert(text: str, date_str: str, entry: str) -> str:
    """把 entry 追加到当天小节末尾；没有当天小节就在文末新建。"""
    lines = text.splitlines()
    span = _section(lines, date_str)
    if span is None:
        while lines and not lines[-1].strip():
            lines.pop()
        lines.extend(["", "## " + date_str, entry])
    else:
        start, end = span
        body = lines[start + 1:end]
        while body and not body[-1].strip():
            body.pop()
        lines = lines[:start + 1] + body + [entry] + lines[end:]
    return "\n".join(lines).rstrip("\n") + "\n"


def _fmt_clock(seconds: float) -> str:
    total = int(round(seconds))
    return "%d:%02d" % (total // 60, total % 60)


def _fmt_spoken(seconds: float) -> str:
    total = int(round(seconds))
    return "%d 秒" % total if total < 60 else "%d 分 %02d 秒" % (total // 60, total % 60)


def _first_sentence(text: str, cap: int = 80) -> str:
    for i, ch in enumerate(text[:cap + 1]):
        if ch in "。！？!?；;" and i >= 4:
            return text[:i + 1]
    return text[:cap] + ("…" if len(text) > cap else "")


class VoiceNotes:
    def __init__(self, notes_dir: str, recordings_dir: str = ""):
        self.dir = Path(notes_dir).expanduser()
        # 音频副本目录；留空就跟 Markdown 放在一起，方便对照复听。
        self.recordings_dir = (
            Path(recordings_dir).expanduser() if recordings_dir else self.dir / "recordings"
        )
        self._lock = threading.Lock()

    @property
    def quick_path(self) -> Path:
        return self.dir / QUICK_FILE

    @property
    def bean_path(self) -> Path:
        return self.dir / BEAN_FILE

    def _clip_label(self, clip: Path) -> str:
        """Markdown 里引用的音频路径；目录外的位置只写文件名，别把宿主绝对路径写进笔记。"""
        try:
            return str(clip.relative_to(self.dir))
        except ValueError:
            return clip.name

    def save_clip(self, pcm: bytes, seconds: float = 0.0,
                  now: Optional[datetime.datetime] = None,
                  sample_rate: int = 16000) -> Optional[Path]:
        """Durably archive raw audio before ASR; identical PCM retries reuse one WAV."""
        if not pcm or len(pcm) % 2:
            return None
        digest = hashlib.sha256(pcm).hexdigest()
        stem = "bean-" + digest + ("-%dhz" % sample_rate if sample_rate != 16000 else "")
        clip = self.recordings_dir / (stem + ".wav")
        try:
            with self._lock:
                if clip.exists():
                    # Do not silently overwrite a damaged or manually replaced original.
                    with wave.open(str(clip), "rb") as wf:
                        if (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) != (1, 2, sample_rate):
                            return None
                        saved = hashlib.sha256()
                        for block in iter(lambda: wf.readframes(16000), b""):
                            saved.update(block)
                        if saved.hexdigest() != digest:
                            return None
                else:
                    atomic_write_bytes(clip, pcm_to_wav_bytes(pcm, sample_rate=sample_rate))
        except (OSError, wave.Error, EOFError):
            print("[!] 录音豆音频存档失败", flush=True)
            return None
        return clip

    def _append(self, path: Path, title: str, date_str: str, entry: str, same,
                *, global_dedupe: bool = False) -> bool:
        """Atomic, fsynced append; False means the exact identity already exists."""
        with self._lock:
            text = path.read_text(encoding="utf-8") if path.exists() else title + "\n"
            lines = text.splitlines()
            span = _section(lines, date_str)
            candidates = lines if global_dedupe else lines[span[0] + 1:span[1]] if span else []
            if any(same(line) for line in candidates):
                return False
            atomic_write_text(path, _insert(text, date_str, entry))
            return True

    def capture_quick(self, text: str, now: Optional[datetime.datetime] = None) -> Optional[str]:
        """以触发词开头就记下来，返回要念的回执；不是速记请求返回 None。"""
        body, triggered = split_trigger(text)
        if not triggered:
            return None
        if not body:
            return "要记什么呢？我在听。"
        now = now or datetime.datetime.now()
        entry = "- %s %s" % (now.strftime("%H:%M"), body)
        try:
            added = self._append(self.quick_path, "# 语音速记", now.strftime("%Y-%m-%d"), entry,
                                 lambda line: line.split(" ", 2)[-1].strip() == body)
        except OSError:
            print("[!] 语音速记写入失败", flush=True)
            return "速记没写进去，请检查笔记目录。"
        if not added:
            return "这条已经记过了。"
        print(f"[*] 语音速记: {len(body)} 字", flush=True)
        return "已记下：" + body + "。"

    def capture_bean(self, text: str, seconds: float = 0.0,
                     now: Optional[datetime.datetime] = None,
                     digest: Optional[Sequence[str]] = None,
                     clip: Optional[Path] = None, *, raise_on_error: bool = False) -> Optional[str]:
        """Store a bean; optional digest failure never invalidates a durable archive.

        HTTP callers use raise_on_error so a failed Markdown write is not kind=ok.
        """
        body = " ".join(str(text or "").split())
        if len(body) < BEAN_MIN_CHARS:
            return None
        now = now or datetime.datetime.now()
        chars = len(body.replace(" ", ""))
        length = "%s，" % _fmt_clock(seconds) if seconds > 0.5 else ""
        entry = "- %s（%s%d 字）%s" % (now.strftime("%H:%M"), length, chars, body)
        if len(body) > BEAN_SUMMARY_OVER:
            entry += "\n  - 摘要：" + _first_sentence(body)
        if clip is not None:
            entry += "\n  - 音频：" + self._clip_label(clip)
        identity = "<!-- jarvis-bean:%s -->" % clip.stem if clip is not None else ""
        if identity:
            entry += "\n  " + identity
        lines = [str(line).strip() for line in (digest or ()) if str(line).strip()]
        if lines:
            entry += "\n  - 纪要："
            entry += "".join("\n    - " + line for line in lines)
        try:
            added = self._append(self.bean_path, "# 录音豆", now.strftime("%Y-%m-%d"), entry,
                                 (lambda line: line.strip() == identity) if identity else
                                 (lambda line: re.sub(r"^- \d{2}:\d{2}(?:（[^）]*）)?", "", line).strip() == body),
                                 global_dedupe=bool(identity))
        except (OSError, UnicodeError):
            print("[!] 录音豆写入失败", flush=True)
            if raise_on_error:
                raise NoteWriteError("note_write_failed") from None
            return "录音豆没写进去，请检查笔记目录。"
        if not added:
            return "这条已经记过了。"
        print(f"[*] 录音豆: {seconds:.1f}s / {chars} 字 / 纪要 {len(lines)} 行", flush=True)
        tail = "（含纪要）" if lines else ""
        if seconds > 0.5:
            return "已存录音豆：%s，%d 字%s。" % (_fmt_spoken(seconds), chars, tail)
        return "已存录音豆：%d 字%s。" % (chars, tail)

    def bean_recorded(self, clip: Path) -> bool:
        identity = "<!-- jarvis-bean:%s -->" % clip.stem
        with self._lock:
            if not self.bean_path.exists():
                return False
            try:
                text = self.bean_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                raise NoteWriteError("note_read_failed") from None
            return any(line.strip() == identity for line in text.splitlines())

    def record_path(self, record: dict) -> Path:
        day = record["started"][:10].replace("-", "")
        return self.dir / "录音豆" / (day + "-" + record["session"] + ".md")

    def write_record(self, record: dict, transcript: str, digest: Sequence[str] = (), *, path=None) -> Path:
        """One dedicated note per session. Replace only our machine-generated block."""
        path = Path(path) if path is not None else self.record_path(record)
        sid = record["session"]
        begin = "<!-- jarvis-record:%s:begin -->" % sid
        end = "<!-- jarvis-record:%s:end -->" % sid
        lines = [begin, "录制时间：" + record["started"],
                 "会话：`%s` · 时长：%s · 上传块：%d" %
                 (sid, record_clock(int(record["seconds"] * 1000)), record["expected_seq"]),
                 "处理状态：`%s`" % record["processing_state"]]
        if record.get("error"):
            lines.append("处理错误：`%s`（原音频/已有转写保留，可重试）" % record["error"])
        lines.extend(["", "## 音频", "原始 PCM 和下列无损 WAV 默认保留，不自动删除。"])
        for item in record["audio"]:
            clip = Path(item["file"])
            lines.append("- [%s](<%s>) · %s — %s" %
                         (clip.name, audio_link(clip, path.parent),
                          record_clock(item["start_ms"]), record_clock(item["end_ms"])))
        lines.extend(["", "## 重点标记"])
        for marker in record["markers"]:
            position = marker["position"]
            where = "待上传位置"
            if position["file"] is not None:
                where = ("[第 %d 段](<%s>) +%s · seq=%s" %
                         (position["segment"], audio_link(Path(position["file"]), path.parent),
                          record_clock(position["offset_ms"]), position["seq"]))
            lines.append("- [%s] %s · %s · 标记 `%s`" %
                         (record_clock(marker["at_ms"]), marker["label"] or "重点", where, marker["id"]))
        if not record["markers"]:
            lines.append("（无标记）")
        lines.extend(["", "## 结构化纪要"])
        lines.extend(["- " + str(line) for line in digest] or ["（可选纪要未生成；以原音频和全文为准）"])
        lines.extend(["", "## 全文转写", transcript or "（等待转写）", end])
        block = "\n".join(lines) + "\n"
        with self._lock:
            try:
                text = path.read_text(encoding="utf-8") if path.exists() else "# 录音豆 " + sid + "\n\n"
            except (OSError, UnicodeError):
                raise NoteWriteError("note_read_failed") from None
            if begin in text:
                start = text.index(begin)
                finish = text.find(end, start)
                if finish < 0:
                    raise NoteWriteError("incomplete generated note block")
                text = text[:start] + block.rstrip("\n") + text[finish + len(end):]
            else:
                text = text.rstrip() + "\n\n" + block
            atomic_write_text(path, text)
        return path
