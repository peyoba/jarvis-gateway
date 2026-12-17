"""录音豆的本地纪要：解析清理、长度上限和失败降级。"""

import pytest

from jarvis_gateway.services.bean_digest import (
    BEAN_DIGEST_PROMPT,
    MAX_DIGEST_LINES,
    MAX_INPUT_CHARS,
    MIN_DIGEST_CHARS,
    DigestError,
    bean_digest,
    parse_digest,
    record_digest,
)

LONG_TEXT = "今天和供应商对齐了散热方案，先按被动散热做第一版样机，周五之前给出结论和样机测试数据。"


def test_parse_keeps_prefixed_lines_and_drops_chatter():
    raw = "好的，以下是这段录音的纪要：\n- 议题：散热方案选型\n1. 待办：周五前给出样机\n以上。"
    assert parse_digest(raw) == ["议题：散热方案选型", "待办：周五前给出样机"]


def test_parse_falls_back_when_model_ignores_the_format():
    assert parse_digest("散热方案先按被动散热做") == ["散热方案先按被动散热做"]


def test_parse_skips_code_fence_and_blanks():
    assert parse_digest("```\n\n结论：先做被动散热\n```\n") == ["结论：先做被动散热"]


def test_parse_dedupes_and_caps_lines():
    raw = "\n".join(["议题：A"] * 2 + ["结论：B", "待办：C", "风险：D", "结论：E"])
    assert parse_digest(raw) == ["议题：A", "结论：B", "待办：C", "风险：D"]
    assert len(parse_digest(raw)) == MAX_DIGEST_LINES


def test_parse_truncates_overlong_line():
    line = "结论：" + "很长" * 60
    out = parse_digest(line)
    assert len(out) == 1
    assert out[0].endswith("…") and len(out[0]) <= 61


def test_short_text_is_not_sent_to_the_model():
    calls = []
    assert bean_digest("太短了", lambda messages, **kw: calls.append(messages) or "结论：x") == []
    assert calls == []


def test_model_failure_returns_empty_list():
    def boom(messages, **kwargs):
        raise RuntimeError("llm offline")

    assert bean_digest(LONG_TEXT, boom) == []


def test_empty_model_reply_returns_empty_list():
    assert bean_digest(LONG_TEXT, lambda messages, **kw: "") == []
    assert bean_digest(LONG_TEXT, lambda messages, **kw: None) == []


def test_digest_sends_bounded_prompt_and_parses_reply():
    seen = {}

    def complete(messages, *, max_tokens, temperature, budget):
        seen.update(messages=messages, max_tokens=max_tokens, temperature=temperature, budget=budget)
        return "议题：散热方案\n待办：周五给结论"

    out = bean_digest(LONG_TEXT, complete, max_tokens=300, budget=5.0)
    assert out == ["议题：散热方案", "待办：周五给结论"]
    assert seen["max_tokens"] == 300 and seen["budget"] == 5.0
    assert seen["messages"][0]["content"] == BEAN_DIGEST_PROMPT
    assert seen["messages"][1]["content"] == LONG_TEXT

    long_body = "散热" * 2000
    bean_digest(long_body, complete)
    assert len(seen["messages"][1]["content"]) == MAX_INPUT_CHARS
    assert len(long_body) > MIN_DIGEST_CHARS


def test_record_digest_covers_the_tail_and_merges_all_bounded_chunks():
    text = "开场议题。" + "完整正文" * 4000 + "终场结论：周五提交所有数据。"
    map_inputs, reduce_inputs = [], []

    def complete(messages, **kwargs):
        body = messages[1]["content"]
        assert len(body) <= 6000
        if "分段纪要；合并" in messages[0]["content"]:
            reduce_inputs.append(body)
            return "结论：已合并全场，包括周五提交数据"
        map_inputs.append(body)
        return "结论：周五提交数据" if "终场结论" in body else "议题：完整正文"

    digest = record_digest(text, complete)
    assert "".join(map_inputs) == text  # not just the first 1500 characters
    assert len(map_inputs) > 1 and reduce_inputs
    assert "结论：周五提交数据" in "\n".join(reduce_inputs)
    assert digest == ["结论：已合并全场，包括周五提交数据"]


@pytest.mark.parametrize("raw", ["", None])
def test_record_digest_empty_reply_is_explicit_retryable_error(raw):
    with pytest.raises(DigestError, match="summary_failed"):
        record_digest(LONG_TEXT, lambda *a, **kw: raw)


def test_record_digest_exception_does_not_expose_provider_details():
    def fail(*args, **kwargs):
        raise RuntimeError("private provider details")

    with pytest.raises(DigestError) as error:
        record_digest(LONG_TEXT, fail)
    assert str(error.value) == "summary_failed"
