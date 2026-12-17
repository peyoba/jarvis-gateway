"""Fail-closed confidence and prompt/repetition checks for long recordings only."""

from __future__ import annotations

import math
import re

_RECORDING_PROMPT_ECHOES = (
    "以下是普通话简体中文语音输入。",
    "这些是普通话简体中文语音输入。",
    "这是普通话简体中文语音输入。",
)

# Standalone broadcast/subtitle artefacts, including observed traditional output.
# Do not match substrings: real speech can discuss these words or quote a closing.
_RECORDING_STOCK_PHRASES = {
    "字幕由amaraorg社区提供", "字幕由amaraorg社區提供",
    "谢谢收看", "謝謝收看", "谢谢观看", "謝謝觀看", "感谢观看", "感謝觀看",
    "请不吝点赞订阅", "請不吝點贊訂閱",
    "请不吝点赞订阅转发打赏支持明镜与点点栏目",
    "請不吝點贊訂閱轉發打賞支持明鏡與點點欄目",
    "thanksforwatching", "thankyouforwatching", "pleasesubscribe",
}

# Explicit non-speech rejection for segments without local timing evidence.
_NON_SPEECH_LIMIT = 0.6


def _metric(value) -> float | None:
    # JSON booleans and numeric strings are not decoder confidence evidence.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _normalize(text: str) -> str:
    return re.sub(r"[\W_]+", "", text).lower()


def is_recording_hallucination(text: str | None, *, prompts: tuple[str, ...] = ()) -> bool:
    """Reject whole prompt/stock echoes and three or more whole-phrase repetitions.

    Unlike short-turn filtering, duration never bypasses these checks. Matching
    whole normalized phrases still permits real speech that mentions a prompt.
    """
    if not text:
        return True
    normalized = _normalize(text)
    if not normalized:
        return True
    period = (normalized + normalized).find(normalized, 1)
    if len(normalized) // period >= 3:
        return True
    root = normalized[:period]
    if root in _RECORDING_STOCK_PHRASES:
        return True
    return any(root == _normalize(prompt) for prompt in (*_RECORDING_PROMPT_ECHOES, *prompts)
               if prompt)


def _without_sentence_artifacts(text: str) -> str:
    """Remove standalone stock sentences and loops, retaining surrounding speech."""
    phrases = [match for match in re.finditer(r"[^。！？.!?\n]+[。！？.!?]*[ \t]*\n*", text)
               if _normalize(match.group())]
    kept = []
    cursor = index = 0
    while index < len(phrases):
        end = index + 1
        normalized = _normalize(phrases[index].group())
        while end < len(phrases) and _normalize(phrases[end].group()) == normalized:
            end += 1
        if normalized in _RECORDING_STOCK_PHRASES or end - index >= 3:
            kept.append(text[cursor:phrases[index].start()])
            cursor = phrases[end - 1].end()
        index = end
    kept.append(text[cursor:])
    return "".join(kept).strip()


def clean_recording_text(text: str | None, *, prompts: tuple[str, ...] = ()) -> str:
    """Content-only long-recording guard; never rewrites recognized body words."""
    if not text:
        return ""
    text = _without_sentence_artifacts(text)
    return "" if is_recording_hallucination(text, prompts=prompts) else text


def reliable_recording_text(data, *, prompts: tuple[str, ...] = ()) -> str | None:
    """Extract only reliable verbose_json segments, never its unchecked top-level text.

    Empty/low-confidence recognition returns "" (no retry). Missing or malformed
    confidence returns None (provider unavailable; retain the normal retry path).
    Both decoder confidence and non-speech probability must pass independently:
    a fluent hallucination can have a good avg_logprob on non-speech audio.
    """
    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        return None
    raw_text = data.get("text") or ""
    if not isinstance(raw_text, str):
        return None
    segments = data["segments"]
    if not segments:
        return "" if not raw_text.strip() else None
    accepted = []
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("text"), str):
            return None
        text = segment["text"].strip()
        if not text:
            continue
        logprob = _metric(segment.get("avg_logprob"))
        no_speech = _metric(segment.get("no_speech_prob"))
        if logprob is None or no_speech is None or logprob > 0 or not 0 <= no_speech <= 1:
            return None
        compression = _metric(segment["compression_ratio"]) if "compression_ratio" in segment else 0.0
        if compression is None or compression < 0:
            return None
        if logprob < -1.0 or no_speech >= _NON_SPEECH_LIMIT or compression > 2.4:
            continue
        if not is_recording_hallucination(text, prompts=prompts):
            accepted.append(text)
    return clean_recording_text("\n".join(accepted), prompts=prompts)
