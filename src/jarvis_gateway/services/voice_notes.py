"""
Voice notes into a Markdown inbox.

Two kinds of note, one file each, grouped under a ``## YYYY-MM-DD`` heading per day:

* 语音速记 (quick note): a sentence that starts with a trigger such as 「记一下」.
  Only the words after the trigger are kept.
* 录音豆 (voice bean): a long recording the board marks with ``?note=1``.
  The whole transcript is stored, with a one-line summary when it is long.

Notes are only appended, never rewritten, and the same text is stored once per day so a
retried request does not duplicate it. Write failures become a spoken reply instead of an error.
"""

from __future__ import annotations

import datetime
import re
import threading
from pathlib import Path
from typing import List, Optional, Tuple

QUICK_FILE = "语音速记.md"
BEAN_FILE = "录音豆.md"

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
    def __init__(self, notes_dir: str):
        self.dir = Path(notes_dir).expanduser()
        self._lock = threading.Lock()

    @property
    def quick_path(self) -> Path:
        return self.dir / QUICK_FILE

    @property
    def bean_path(self) -> Path:
        return self.dir / BEAN_FILE

    def _append(self, path: Path, title: str, date_str: str, entry: str, same) -> bool:
        """追加一条；当天已有 same(line) 为真的行就返回 False。写入失败抛 OSError。"""
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            text = path.read_text(encoding="utf-8") if path.exists() else title + "\n"
            lines = text.splitlines()
            span = _section(lines, date_str)
            if span and any(same(line) for line in lines[span[0] + 1:span[1]]):
                return False
            path.write_text(_insert(text, date_str, entry), encoding="utf-8")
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
                     now: Optional[datetime.datetime] = None) -> Optional[str]:
        """把一段长录音的转写存成录音豆，返回回执；内容太短返回 None。"""
        body = " ".join(str(text or "").split())
        if len(body) < BEAN_MIN_CHARS:
            return None
        now = now or datetime.datetime.now()
        chars = len(body.replace(" ", ""))
        length = "%s，" % _fmt_clock(seconds) if seconds > 0.5 else ""
        entry = "- %s（%s%d 字）%s" % (now.strftime("%H:%M"), length, chars, body)
        if len(body) > BEAN_SUMMARY_OVER:
            entry += "\n  - 摘要：" + _first_sentence(body)
        try:
            added = self._append(self.bean_path, "# 录音豆", now.strftime("%Y-%m-%d"), entry,
                                 lambda line: body in line)
        except OSError:
            print("[!] 录音豆写入失败", flush=True)
            return "录音豆没写进去，请检查笔记目录。"
        if not added:
            return "这条已经记过了。"
        print(f"[*] 录音豆: {seconds:.1f}s / {chars} 字", flush=True)
        if seconds > 0.5:
            return "已存录音豆：%s，%d 字。" % (_fmt_spoken(seconds), chars)
        return "已存录音豆：%d 字。" % chars
