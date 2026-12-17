"""
Local digest for voice beans.

A voice bean is a long recording; its transcript is the body and the digest is a bonus.
Everything here is best-effort: a transcript that is too short, a model that is offline,
a request that times out — all of them return an empty list, and the note is still stored
with just its transcript. The digest must never be able to block the spoken receipt.
"""

from __future__ import annotations

import re
from typing import Callable, List

MIN_DIGEST_CHARS = 30    # 再短就是一句随口话，不值得总结
MAX_INPUT_CHARS = 1500   # 一次性短豆的上下文预算；长会话使用下方全量 map/reduce
MAX_DIGEST_LINES = 4
MAX_LINE_CHARS = 60

# 纪要行的固定开头；不带这些前缀的行会被当成模型的寒暄丢掉。
PREFIXES = ("议题：", "结论：", "待办：", "风险：")

BEAN_DIGEST_PROMPT = (
    "你是会议纪要助手。用户刚录了一段口头表达，转写如下，请压缩成 1 到 4 行纪要。\n"
    "每行必须以「议题：」「结论：」「待办：」「风险：」之一开头，只写原文提到的内容；\n"
    "不要推测、不要补充原文没有的信息，不要加编号、项目符号或前后解释。\n"
    "原文没有明确的结论、待办或风险，就不要写那一行。只输出纪要行本身。"
)

_BULLETS = re.compile(r"^\s*(?:[-*•·]+|\d+\s*[.、)）]|[（(]\d+[)）])\s*")
_QUOTES = "「」『』“”\"'`"


def _clean(line: str) -> str:
    """去掉项目符号、序号、引号和代码围栏痕迹，超长截断。"""
    text = line.strip().strip("`").strip()
    text = _BULLETS.sub("", text).strip()
    text = _BULLETS.sub("", text).strip()      # 「- 1. 议题：」这种双层标记
    text = text.strip(_QUOTES).strip()
    if len(text) > MAX_LINE_CHARS:
        text = text[:MAX_LINE_CHARS].rstrip() + "…"
    return text


def parse_digest(raw: str) -> List[str]:
    """把模型的自由文本收拾成最多 4 行、每行不超过 60 字的纪要；没有可用行返回 []。"""
    if not raw:
        return []
    lines: List[str] = []
    for line in str(raw).splitlines():
        if "```" in line:      # 模型顺手包了代码块，围栏本身不算内容
            continue
        text = _clean(line)
        if text:
            lines.append(text)
    prefixed = [line for line in lines if line.startswith(PREFIXES)]
    picked = prefixed or lines      # 模型没按格式来就退一步，至少别丢掉内容
    out: List[str] = []
    for line in picked:
        if line not in out:         # 模型常把同一句复述两遍
            out.append(line)
        if len(out) >= MAX_DIGEST_LINES:
            break
    return out


def bean_digest(text: str, complete: Callable[..., str], *,
                max_tokens: int = 400, budget: float = 12.0) -> List[str]:
    """用本地/自配模型给一段转写生成纪要；任何失败都返回空列表，不抛异常。"""
    body = " ".join(str(text or "").split())
    if len(body.replace(" ", "")) < MIN_DIGEST_CHARS:
        return []
    messages = [
        {"role": "system", "content": BEAN_DIGEST_PROMPT},
        {"role": "user", "content": body[:MAX_INPUT_CHARS]},
    ]
    try:
        raw = complete(messages, max_tokens=max_tokens, temperature=0.2, budget=budget)
    except Exception:
        return []
    return parse_digest(raw or "")


class DigestError(RuntimeError):
    """A requested long-recording summary failed; audio/transcript remain valid."""


def record_digest(text: str, complete: Callable[..., str], *,
                  chunk_chars: int = 6000, max_tokens: int = 700,
                  budget: float = 20.0) -> List[str]:
    """Bounded hierarchical summaries covering ALL transcript chunks, not a prefix.

    Unlike the legacy short-bean helper, failure is explicit so the persistent
    session can expose summary_failed and be retried without repeating ASR.
    """
    body = str(text or "").strip()
    if len(body.replace(" ", "")) < MIN_DIGEST_CHARS:
        return []
    if not 500 <= chunk_chars <= 12000:
        raise ValueError("invalid summary chunk size")

    def summarize(part: str, merging: bool = False) -> str:
        prompt = BEAN_DIGEST_PROMPT
        if merging:
            prompt += "\n输入是覆盖整场录音的分段纪要；合并各段的议题、结论、待办、风险，不能只总结首段。"
        try:
            raw = complete([{"role": "system", "content": prompt},
                            {"role": "user", "content": part}],
                           max_tokens=max_tokens, temperature=0.2, budget=budget)
            lines = parse_digest(raw or "")
        except Exception:
            raise DigestError("summary_failed") from None
        if not lines:
            raise DigestError("summary_failed")
        return "\n".join(lines)

    summaries = [summarize(body[start:start + chunk_chars])
                 for start in range(0, len(body), chunk_chars)]
    while len(summaries) > 1:
        combined = "\n\n".join(summaries)
        summaries = [summarize(combined[start:start + chunk_chars], merging=True)
                     for start in range(0, len(combined), chunk_chars)]
    return parse_digest(summaries[0])
