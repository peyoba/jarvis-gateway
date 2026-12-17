"""Assistant display identity changes without renaming protocol identifiers."""
from pathlib import Path

import pytest

from jarvis_gateway.actions.system import strip_wake_word
from jarvis_gateway.llm.prompts import CHAT_SYSTEM_PROMPT
from jarvis_gateway.memory.engine import CONSOLIDATE_SYSTEM_PROMPT


@pytest.mark.parametrize("text,command", [
    ("Aistone，锁屏", "锁屏"),
    ("aistone,锁屏", "锁屏"),
    ("AISTONE：锁屏", "锁屏"),
    ("嘿，Aistone 音量调到 30", "音量调到 30"),
    ("Aistone 锁屏", "锁屏"),
    ("Aistone", ""),
    ("贾维斯，锁屏", "锁屏"),
])
def test_new_name_is_a_text_command_prefix_with_legacy_compatibility(text, command):
    assert strip_wake_word(text) == (command, True)


def test_name_in_ordinary_text_is_not_removed():
    text = "Aistone这个项目真不错"
    assert strip_wake_word(text) == (text, False)


def test_dialogue_and_memory_prompts_identify_aistone():
    assert CHAT_SYSTEM_PROMPT.startswith("你是 Aistone，")
    assert "助手 Aistone 的长期记忆" in CONSOLIDATE_SYSTEM_PROMPT


def test_visible_console_name_changes_but_auth_header_stays_compatible():
    root = Path(__file__).resolve().parents[1] / "src/jarvis_gateway"
    html = (root / "web/dashboard.html").read_text()
    assert "<title>Aistone 网关控制台</title>" in html
    assert "<h1>Aistone</h1>" in html
    assert 'headers["X-Jarvis-Token"]' in html
    assert 'headers["X-Aistone-Token"]' not in html
    push = (root / "services/screen_push.py").read_text()
    assert '"网关统计 · "' in push
    assert '"今日词元用量"' in push
