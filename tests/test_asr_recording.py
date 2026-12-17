"""Long ASR must carry confidence and explicitly suppress resident startup prompts."""

import io
import json
import subprocess
from email import policy
from email.parser import BytesParser
from pathlib import Path

import pytest

from jarvis_gateway.asr.manager import ASRManager, is_hallucination
from jarvis_gateway.asr.recording import is_recording_hallucination, reliable_recording_text
from jarvis_gateway.asr.whisper_cli import WhisperCliASR
from jarvis_gateway.asr.whisper_server import WhisperServerASR

GOOD = "今天讨论录音样机，周五提交测试报告，并保留全部原始音频。"
PROMPT = "以下是普通话简体中文语音输入。"


def part(text=GOOD, **metrics):
    return {"text": text, "avg_logprob": -0.2, "no_speech_prob": 0.05, **metrics}


def payload(*parts):
    return {"text": "unchecked top-level output", "segments": list(parts)}


def http_response(monkeypatch, data):
    requests = []

    def urlopen(request, timeout):
        requests.append(request)
        return io.BytesIO(json.dumps(data).encode())

    monkeypatch.setattr("jarvis_gateway.asr.whisper_server.urllib.request.urlopen", urlopen)
    return requests


def form_fields(request):
    message = BytesParser(policy=policy.default).parsebytes(
        ("Content-Type: " + request.get_header("Content-type") + "\r\n\r\n").encode() + request.data
    )
    return {item.get_param("name", header="content-disposition"): item.get_payload(decode=True)
            for item in message.iter_parts()}


@pytest.mark.parametrize("configured_prompt", ["", PROMPT])
def test_long_http_explicitly_sends_empty_prompt_and_verbose_json(tmp_path, monkeypatch, configured_prompt):
    path = tmp_path / "segment.wav"
    path.write_bytes(b"wav bytes")
    requests = http_response(monkeypatch, payload(part()))
    asr = WhisperServerASR(prompt=configured_prompt, beam_size=2)
    assert asr.transcribe_recording(str(path)) == GOOD
    fields = form_fields(requests[0])
    assert fields["prompt"] == b""  # Presence matters: omission inherits the server's CLI prompt.
    assert fields["response_format"] == b"verbose_json"
    assert fields["no_timestamps"] == b"false"
    assert fields["beam_size"] == b"2" and fields["file"] == b"wav bytes"
    assert asr.prompt == configured_prompt


@pytest.mark.parametrize("configured_prompt", ["", PROMPT])
def test_short_http_retains_original_json_and_prompt_behaviour(tmp_path, monkeypatch, configured_prompt):
    path = tmp_path / "short.wav"
    path.write_bytes(b"short")
    requests = http_response(monkeypatch, {"text": " 谢谢观看 "})
    asr = WhisperServerASR(prompt=configured_prompt)
    assert asr.transcribe(str(path)) == "谢谢观看"
    fields = form_fields(requests[0])
    assert fields["response_format"] == b"json" and fields["no_timestamps"] == b"true"
    if configured_prompt:
        assert fields["prompt"] == configured_prompt.encode()
    else:
        assert "prompt" not in fields
    assert not is_hallucination("谢谢观看", audio_sec=9.0)


@pytest.mark.parametrize(("metrics", "expected"), [
    ({}, GOOD),
    ({"avg_logprob": -1.0, "no_speech_prob": 0.599}, GOOD),
    ({"avg_logprob": -1.001}, ""),
    ({"avg_logprob": -0.05, "no_speech_prob": 0.85}, ""),
    ({"no_speech_prob": 0.6}, ""),
    ({"compression_ratio": 2.5}, ""),
    ({"compression_ratio": 2.4}, GOOD),
    ({"avg_logprob": None}, None),
    ({"avg_logprob": float("nan")}, None),
    ({"avg_logprob": float("-inf")}, None),
    ({"avg_logprob": 0.1}, None),
    ({"no_speech_prob": -0.1}, None),
    ({"no_speech_prob": 1.1}, None),
    ({"no_speech_prob": True}, None),
    ({"no_speech_prob": "0.05"}, None),
    ({"compression_ratio": "1.0"}, None),
])
def test_recording_confidence_is_fail_closed(metrics, expected):
    assert reliable_recording_text(payload(part(**metrics))) == expected


@pytest.mark.parametrize("data", [None, [], {}, {"text": GOOD},
                                  {"text": GOOD, "segments": []},
                                  {"segments": [GOOD]},
                                  {"segments": [{"text": GOOD}]}])
def test_missing_verbose_confidence_cannot_become_transcribed_text(data):
    assert reliable_recording_text(data) is None


def test_empty_recognition_is_not_a_provider_failure():
    assert reliable_recording_text({"text": "", "segments": []}) == ""
    assert reliable_recording_text({"text": "", "segments": [{"text": ""}]}) == ""


@pytest.mark.parametrize("text", [PROMPT, "这些是普通话简体中文语音输入。", PROMPT * 2,
                                  "长录音测试需要保留原始音频。" * 3])
def test_high_confidence_prompt_echoes_and_sentence_loops_are_filtered(text):
    assert reliable_recording_text(payload(part(text, avg_logprob=-0.05, no_speech_prob=0.000001))) == ""


def test_only_reliable_segments_enter_the_body():
    data = payload(part(), part("非语音幻觉", no_speech_prob=0.85), part(PROMPT))
    assert reliable_recording_text(data) == GOOD
    assert reliable_recording_text(payload(*(part("请保存这一段录音。") for _ in range(3)))) == ""
    assert not is_recording_hallucination("我说了两次：请保存录音，请保存录音。")
    assert not is_recording_hallucination("提示词是以下是普通话简体中文语音输入，但这里还有真实的讨论。")
    assert is_recording_hallucination("定制的会议转写提示。", prompts=("定制的会议转写提示。",))


@pytest.mark.parametrize(("texts", "expected"), [
    ((GOOD, "请保存这一段录音。", "请保存这一段录音。", "请保存这一段录音。"), GOOD),
    ((GOOD + "请保存这一段录音。" * 3,), GOOD),
    (("请保存这一段录音。" * 3 + GOOD,), GOOD),
    ((GOOD, "请保存这一段录音。", " 请保存这一段录音！", "请保存这一段录音？", "负责人是张三。"),
     GOOD + "\n负责人是张三。"),
])
def test_mixed_sentence_loops_are_removed_without_losing_real_speech(texts, expected):
    assert reliable_recording_text(payload(*(part(text) for text in texts))) == expected


def test_two_repeated_sentences_can_still_be_real_speech():
    text = GOOD + "请保存这一段录音。" * 2
    assert reliable_recording_text(payload(part(text))) == text


@pytest.mark.parametrize("text", [
    "謝謝收看!", "谢谢收看。", "謝謝觀看！", "感谢观看。", "感謝觀看。",
    "Thanks for watching!", "Thank you for watching.", "字幕由 Amara.org 社區提供。",
])
def test_high_confidence_stock_phrases_are_filtered_in_long_recordings(text):
    assert is_recording_hallucination(text)
    assert reliable_recording_text(payload(part(text, avg_logprob=-0.551741,
                                               no_speech_prob=0.000000336))) == ""


@pytest.mark.parametrize(("texts", "expected"), [
    ((GOOD, "謝謝收看!"), GOOD),
    (("謝謝收看!", GOOD), GOOD),
    ((GOOD + "謝謝收看!",), GOOD),
    (("謝謝收看!" + GOOD,), GOOD),
    ((GOOD, "謝謝收看!", "负责人是张三。"), GOOD + "\n负责人是张三。"),
    ((GOOD + "謝謝收看!负责人是张三。",), GOOD + "负责人是张三。"),
    ((GOOD + "\n谢 谢 收看！？\n",), GOOD),
    ((GOOD, "Thanks for watching!"), GOOD),
])
def test_mixed_stock_phrases_are_removed_without_losing_real_speech(texts, expected):
    assert reliable_recording_text(payload(*(part(text) for text in texts))) == expected


@pytest.mark.parametrize("text", [
    "会议提到“謝謝收看”这句话，但现在继续讨论测试报告。",
    "请在视频片尾说谢谢观看，不要重复播放。",
    "这份字幕需要周五提交。",
    "谢谢大家，我们下周再见。",
])
def test_real_speech_mentioning_stock_words_is_not_removed(text):
    assert reliable_recording_text(payload(part(text))) == text


def test_board_tail_shape_keeps_recognized_body_and_removes_only_stock_hallucination():
    # Compact shape/metrics observed on the retained 47-second board recording.
    # Existing recognition errors are deliberately not rewritten to the target.
    first = ("今天测试录音豆的常录音功能,请完整保留原始音频。"
             "项目决定在周五下午三点提交测试报告。负责人士张三,下一步检查暂停,标记合")
    data = payload(
        part(first, start=0.0, end=19.56, avg_logprob=-0.007740073837339878,
             no_speech_prob=7.154702643674682e-7),
        part("同步功能。", start=19.56, end=21.0, avg_logprob=0.0, no_speech_prob=0.0),
        part("謝謝收看!", start=30.0, end=32.0, avg_logprob=-0.5517410039901733,
             no_speech_prob=3.360499931659433e-7),
    )
    data["text"] = first + "\n同步功能。\n謝謝收看!"
    assert reliable_recording_text(data) == first + "\n同步功能。"


@pytest.mark.parametrize("data", [None, [], {"text": GOOD}, payload(part(no_speech_prob=0.8))])
def test_http_client_never_falls_back_to_unchecked_text(tmp_path, monkeypatch, data):
    path = tmp_path / "segment.wav"
    path.write_bytes(b"wav")
    http_response(monkeypatch, data)
    expected = "" if isinstance(data, dict) and "segments" in data else None
    assert WhisperServerASR().transcribe_recording(str(path)) == expected


@pytest.mark.parametrize(("segments", "expected"), [
    ([part()], GOOD),
    ([part(no_speech_prob=0.9)], ""),
    ([{"text": GOOD, "tokens": [{"p": 0.99}]}], None),
])
def test_cli_long_fallback_clears_prompt_requires_metadata_and_cleans_output(tmp_path, monkeypatch,
                                                                          segments, expected):
    asr = WhisperCliASR("/unused/whisper-cli", "/unused/model.bin", prompt=PROMPT)
    monkeypatch.setattr(asr, "is_available", lambda: True)
    outputs = []

    def run(cmd, **kwargs):
        assert cmd[cmd.index("--prompt") + 1] == "" and PROMPT not in cmd
        assert "-ojf" in cmd and kwargs["timeout"] == 120
        output = Path(cmd[cmd.index("-of") + 1] + ".json")
        outputs.append(output)
        output.write_text(json.dumps({"transcription": segments}))
        return subprocess.CompletedProcess(cmd, 0, stdout="forged text-only output")

    monkeypatch.setattr("jarvis_gateway.asr.whisper_cli.subprocess.run", run)
    assert asr.transcribe_recording(str(tmp_path / "audio.wav")) == expected
    assert len(outputs) == 1 and not outputs[0].parent.exists()
    assert asr.prompt == PROMPT


def test_cli_short_fallback_remains_text_only_with_its_original_prompt(monkeypatch):
    asr = WhisperCliASR("/unused/whisper-cli", "/unused/model.bin", prompt=PROMPT)
    monkeypatch.setattr(asr, "is_available", lambda: True)

    def run(cmd, **kwargs):
        assert cmd[cmd.index("--prompt") + 1] == PROMPT
        assert "-ojf" not in cmd and kwargs["timeout"] == 30
        return subprocess.CompletedProcess(cmd, 0, stdout="[metadata]\n" + GOOD)

    monkeypatch.setattr("jarvis_gateway.asr.whisper_cli.subprocess.run", run)
    assert asr.transcribe("short.wav") == GOOD


def test_cli_failure_cleans_private_output_directory(monkeypatch):
    asr = WhisperCliASR("/unused/whisper-cli", "/unused/model.bin")
    monkeypatch.setattr(asr, "is_available", lambda: True)
    directories = []

    def run(cmd, **kwargs):
        directories.append(Path(cmd[cmd.index("-of") + 1]).parent)
        raise subprocess.TimeoutExpired(cmd, 120)

    monkeypatch.setattr("jarvis_gateway.asr.whisper_cli.subprocess.run", run)
    assert asr.transcribe_recording("segment.wav") is None
    assert directories and all(not directory.exists() for directory in directories)


class Provider:
    def __init__(self, name, text, calls):
        self.name, self.text, self.calls = name, text, calls

    def is_available(self):
        return True

    def transcribe(self, path):
        self.calls.append(self.name + "-short")
        return self.text

    def transcribe_recording(self, path):
        self.calls.append(self.name + "-long")
        return self.text


@pytest.mark.parametrize("text", ["", PROMPT, "请保留原始录音。" * 3])
def test_filtered_long_result_does_not_trigger_unsafe_cli_retry(text):
    calls = []
    manager = ASRManager(Provider("resident", text, calls), Provider("cli", GOOD, calls))
    result, _, provider = manager.transcribe_recording("segment.wav")
    assert result == "" and provider == "whisper-server"
    assert calls == ["resident-long"]


def test_long_unavailable_provider_uses_only_confidence_capable_fallback():
    calls = []
    manager = ASRManager(Provider("resident", None, calls), Provider("cli", GOOD, calls))
    text, _, provider = manager.transcribe_recording("segment.wav")
    assert text == GOOD and provider == "whisper-cli"
    assert calls == ["resident-long", "cli-long"]


def test_short_manager_dispatch_is_unchanged():
    calls = []
    manager = ASRManager(Provider("resident", None, calls), Provider("cli", GOOD, calls))
    text, _, provider = manager.transcribe("short.wav")
    assert text == GOOD and provider == "whisper-cli"
    assert calls == ["resident-short", "cli-short"]


@pytest.mark.parametrize(("text", "expected"), [
    ("謝謝收看!", ""),
    (GOOD + "\n謝謝收看!", GOOD),
    ("謝謝收看!\n" + GOOD, GOOD),
])
def test_long_manager_removes_stock_artifacts_without_retry_or_losing_body(text, expected):
    calls = []
    manager = ASRManager(Provider("resident", text, calls), Provider("cli", GOOD, calls))
    result, _, provider = manager.transcribe_recording("segment.wav")
    assert result == expected and provider == "whisper-server"
    assert calls == ["resident-long"]
    # The short-turn heuristic is intentionally unchanged, including its duration bypass.
    assert is_hallucination("谢谢收看。", audio_sec=1.0)
    assert not is_hallucination("谢谢收看。", audio_sec=60.0)
    assert not is_hallucination("謝謝收看!", audio_sec=1.0)
