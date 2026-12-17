"""Daily usage persistence, collector health, and non-overlapping views."""

import json
import subprocess
import time
from datetime import date
from types import SimpleNamespace

import pytest

from jarvis_gateway.llm.client import LLMUsage
from jarvis_gateway.services.token_service import TokenService


@pytest.fixture(autouse=True)
def no_real_collector(monkeypatch):
    monkeypatch.setattr("jarvis_gateway.services.token_service.shutil.which", lambda _: None)


@pytest.fixture
def usage():
    return {
        "tools": {"TOTAL": 500, "codex": 500},
        "normalized": {"TOTAL": 400, "codex": 400},
        "totals": {"with_cache": 500, "normalized": 400, "input": 300,
                   "output": 100, "cache_read": 100, "cache_write": 0},
    }


def test_failed_installed_opentoken_uses_local_estimate():
    service = TokenService(opentoken_bin="/nonexistent")
    service.opentoken_bin = "/fake/installed-but-failing"
    service.add_local_tokens(100)
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 100
    assert snapshot["source"] == "LocalEstimator"
    assert snapshot["health"] == "degraded"
    assert snapshot["estimated"] is True
    assert snapshot["scope"] == "gateway_session"


def test_external_recovery_does_not_double_count_and_failure_keeps_cache(monkeypatch, usage):
    service = TokenService()
    service.opentoken_bin = "/fake/opentoken"
    service.add_local_tokens(100)
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 500
    assert snapshot["source"] == "OpenToken"
    assert snapshot["total_normalized"] == 400
    assert snapshot["basis"] == "with_cache"
    assert snapshot["scope"] == "today_tools"
    assert snapshot["gateway_total"] == 100
    assert not snapshot["cached"]
    snapshot["tools"]["TOTAL"] = -1
    assert service.get_snapshot()["total"] == 500
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: None)
    service._poll_once()
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 500 and snapshot["total_normalized"] == 400
    assert snapshot["health"] == "stale" and snapshot["cached"]
    assert snapshot["collection_error"] == "unavailable"
    service.add_local_tokens(20)
    assert service.get_snapshot()["total"] == 500
    assert service.get_snapshot()["gateway_total"] == 120
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    assert service.get_snapshot()["health"] == "ok"
    assert not service.get_snapshot()["cached"]


def test_expired_snapshot_remains_a_dated_stale_view(monkeypatch, usage):
    service = TokenService()
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    service._external_update = time.time() - 1000
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 500 and snapshot["cached"]
    assert snapshot["health"] == "stale" and snapshot["collection_error"] == "expired"
    assert date.today().isoformat() in service.get_stats_text()
    assert "当日缓存" in service.get_stats_text()
    assert "含缓存" in service.get_stats_text() and "非全账户账单" in service.get_stats_text()


class FakeDate:
    current = date(2026, 10, 23)

    @classmethod
    def today(cls):
        return cls.current


def test_usage_and_persisted_cache_reset_across_days(monkeypatch, tmp_path, usage):
    FakeDate.current = date(2026, 10, 23)
    monkeypatch.setattr("jarvis_gateway.services.token_service.date", FakeDate)
    path = tmp_path / "run" / "today.json"
    service = TokenService(cache_path=path)
    service.add_local_tokens(100)
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    FakeDate.current = date(2026, 10, 24)
    assert service.get_snapshot()["total"] == 0
    assert service.get_snapshot()["date"] == "2026-10-24"
    assert service.get_snapshot()["gateway_total"] == 0
    saved = json.loads(path.read_text())
    assert saved["date"] == "2026-10-24" and saved["external"] is None
    assert TokenService(cache_path=path).get_snapshot()["total"] == 0


def test_previous_day_disk_cache_is_not_relabelled_today(monkeypatch, tmp_path):
    FakeDate.current = date(2026, 10, 23)
    monkeypatch.setattr("jarvis_gateway.services.token_service.date", FakeDate)
    path = tmp_path / "today.json"
    TokenService(cache_path=path).add_local_tokens(100)
    FakeDate.current = date(2026, 10, 24)
    service = TokenService(cache_path=path)
    assert service.get_snapshot()["total"] == 0
    assert service.get_snapshot()["cache_health"] == "previous_day"
    service.add_local_tokens(7)
    assert TokenService(cache_path=path).get_snapshot()["total"] == 7


def test_collection_straddling_midnight_is_discarded(monkeypatch, tmp_path, usage):
    FakeDate.current = date(2026, 10, 23)
    monkeypatch.setattr("jarvis_gateway.services.token_service.date", FakeDate)
    service = TokenService(cache_path=tmp_path / "today.json")
    service.add_local_tokens(100)

    def fetch():
        FakeDate.current = date(2026, 10, 24)
        return usage

    monkeypatch.setattr(service, "_fetch_opentoken_usage", fetch)
    service._poll_once()
    assert service.get_snapshot()["total"] == 0
    assert service.get_snapshot()["date"] == "2026-10-24"
    assert not service.get_snapshot()["cached"]


def test_json_preview_aggregates_with_and_without_cache(monkeypatch):
    service = TokenService()
    service.opentoken_bin = "/fake/opentoken"
    today = date.today().isoformat()
    payload = {
        "rows": [
            {"date": today, "tool": "codex", "input": 100, "output": 20,
             "cache_read": 800, "cache_write": 5, "normalized": 120},
            {"date": today, "tool": "hermes", "input": 50, "output": 10,
             "cache_read": 0, "cache_write": 0, "normalized": 60},
            {"date": "2000-01-01", "tool": "codex", "input": 9, "output": 9,
             "cache_read": 9, "cache_write": 9, "normalized": 18},
        ]
    }
    calls = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr("jarvis_gateway.services.token_service.subprocess.run", run)
    usage = service._fetch_opentoken_usage()
    assert calls[0][0] == ["/fake/opentoken", "preview", "--since", today, "--json"]
    assert calls[0][1]["timeout"] == 30
    assert usage["tools"] == {"codex": 925, "hermes": 60, "TOTAL": 985}
    assert usage["normalized"] == {"codex": 120, "hermes": 60, "TOTAL": 180}
    assert usage["totals"]["cache_read"] == 800
    assert service._fetch_opentoken_stats()["TOTAL"] == 985
    service._poll_once()
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 985 and snapshot["total_normalized"] == 180
    assert snapshot["basis"] == "with_cache" and snapshot["cache_read"] == 800
    assert snapshot["tools_normalized"]["TOTAL"] == 180


@pytest.mark.parametrize(("stdout", "code", "error"), [
    ("truncated", 0, "invalid_json"), ("{}", 0, "invalid_rows"),
    ('{"rows":[]}', 0, "no_today_rows"), ('{"rows":[]}', 1, "exit_1"),
])
def test_failed_output_is_diagnostic_and_does_not_retry_text(monkeypatch, stdout, code, error):
    service = TokenService()
    service.opentoken_bin = "/fake/opentoken"
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=code, stdout=stdout, stderr="private diagnostic")

    monkeypatch.setattr("jarvis_gateway.services.token_service.subprocess.run", run)
    service._poll_once()
    assert service.get_snapshot()["collection_error"] == error
    assert len(calls) == 1 and "--since" in calls[0]


def test_timeout_keeps_today_cache_and_records_reason(monkeypatch, usage):
    service = TokenService()
    service.opentoken_bin = "/fake/opentoken"
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    monkeypatch.setattr(service, "_fetch_opentoken_usage", TokenService._fetch_opentoken_usage.__get__(service))

    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr("jarvis_gateway.services.token_service.subprocess.run", timeout)
    service._poll_once()
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 500 and snapshot["health"] == "stale"
    assert snapshot["collection_error"] == "timeout"


def test_partial_cloud_sync_is_not_reported_as_complete_or_logged_raw(monkeypatch, tmp_path):
    service = TokenService(cache_path=tmp_path / "today.json")
    service.opentoken_bin = "/fake/opentoken"
    payload = {"rows": [{"date": date.today().isoformat(), "tool": "codex", "input": 2, "output": 3}]}
    monkeypatch.setattr(
        "jarvis_gateway.services.token_service.subprocess.run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(payload),
                                        stderr='private-key-value {"status":"auth_rejected","source":"cache_stale"}'),
    )
    service._poll_once()
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 5 and snapshot["health"] == "partial"
    assert snapshot["incomplete"] and not snapshot["account_complete"]
    assert snapshot["collection_warnings"] == ["auth_rejected", "cache_stale"]
    assert "部分云账户未同步" in service.get_stats_text()
    assert "private-key-value" not in (tmp_path / "today.json").read_text()
    restored = TokenService(cache_path=tmp_path / "today.json").get_snapshot()
    assert restored["total"] == 5 and restored["incomplete"] and restored["cached"]


def test_bad_today_row_does_not_silently_drop_a_tool(monkeypatch, usage):
    service = TokenService()
    service.opentoken_bin = "/fake/opentoken"
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    monkeypatch.setattr(service, "_fetch_opentoken_usage", TokenService._fetch_opentoken_usage.__get__(service))
    payload = {"rows": [{"date": date.today().isoformat(), "tool": "codex", "input": "bad"}]}
    monkeypatch.setattr("jarvis_gateway.services.token_service.subprocess.run",
                        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(payload)))
    service._poll_once()
    assert service.get_snapshot()["total"] == 500
    assert service.get_snapshot()["collection_error"] == "invalid_today_row"


def test_default_service_has_no_implicit_disk_path(monkeypatch):
    def forbid_write(*args, **kwargs):
        raise AssertionError("memory-only service must not create a cache")

    monkeypatch.setattr("jarvis_gateway.services.token_service.tempfile.mkstemp", forbid_write)
    service = TokenService()
    service.add_local_tokens(100)
    assert service.cache_path is None
    assert service.get_snapshot()["persistence"] == "memory"
    assert service.get_snapshot()["scope"] == "gateway_session"


def test_local_provider_usage_survives_restart_as_known_daily_subset(tmp_path):
    path = tmp_path / "run" / "today.json"
    service = TokenService(cache_path=path)
    service.add_llm_usage(LLMUsage(calls=1, total_tokens=17))
    service.add_llm_usage(LLMUsage(calls=1, incomplete=True))
    restored = TokenService(cache_path=path)
    snapshot = restored.get_snapshot()
    assert snapshot["total"] == 17 and snapshot["llm_calls"] == 2
    assert snapshot["source"] == "GatewayUsage" and snapshot["scope"] == "today_gateway"
    assert snapshot["basis"] == "known_usage" and snapshot["incomplete"]
    assert "今日网关已知用量" in restored.get_stats_text()
    assert "非全账户账单" in restored.get_stats_text()
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not list(path.parent.glob(".today.json.*"))


def test_external_and_local_restore_without_double_counting(monkeypatch, tmp_path, usage):
    path = tmp_path / "today.json"
    service = TokenService(cache_path=path)
    service.add_local_tokens(100)
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    restored = TokenService(cache_path=path)
    snapshot = restored.get_snapshot()
    assert snapshot["total"] == 500 and snapshot["total_normalized"] == 400
    assert snapshot["gateway_total"] == 100 and snapshot["gateway_estimated"]
    assert snapshot["cached"] and snapshot["collection_error"] == "awaiting_refresh"
    assert snapshot["source"] == "OpenToken" and snapshot["cache_health"] == "ok"


@pytest.mark.parametrize("content", ["truncated", "{}", "[]", '{"version":999}', "x" * 65537])
def test_corrupt_cache_is_ignored_without_breaking_usage(tmp_path, content):
    path = tmp_path / "today.json"
    path.write_text(content)
    service = TokenService(cache_path=path)
    assert service.get_snapshot()["total"] == 0
    assert service.get_snapshot()["cache_health"] == "invalid_cache"
    service.add_local_tokens(3)
    assert TokenService(cache_path=path).get_snapshot()["total"] == 3


def test_inconsistent_cache_total_is_rejected(monkeypatch, tmp_path, usage):
    path = tmp_path / "today.json"
    service = TokenService(cache_path=path)
    monkeypatch.setattr(service, "_fetch_opentoken_usage", lambda: usage)
    service._poll_once()
    saved = json.loads(path.read_text())
    saved["external"]["tools"]["TOTAL"] = 999
    path.write_text(json.dumps(saved))
    restored = TokenService(cache_path=path).get_snapshot()
    assert restored["total"] == 0 and restored["cache_health"] == "invalid_cache"


def test_failed_atomic_write_preserves_previous_file(monkeypatch, tmp_path):
    path = tmp_path / "today.json"
    service = TokenService(cache_path=path)
    service.add_local_tokens(10)
    previous = path.read_bytes()

    def failed_replace(*args):
        raise OSError("simulated write failure")

    monkeypatch.setattr("jarvis_gateway.services.token_service.os.replace", failed_replace)
    service.add_local_tokens(5)
    assert service.get_snapshot()["total"] == 15
    assert service.get_snapshot()["cache_health"] == "write_failed"
    assert path.read_bytes() == previous
    assert TokenService(cache_path=path).get_snapshot()["total"] == 10
    assert not list(tmp_path.glob(".today.json.*"))


def test_zero_llm_calls_do_not_create_estimated_usage():
    service = TokenService()
    service.add_llm_usage(LLMUsage())
    service.add_local_tokens(0)
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 0 and snapshot["tools"] == {}
    assert snapshot["last_update"] == 0 and snapshot["llm_calls"] == 0
    assert not snapshot["estimated"] and not snapshot["incomplete"]


def test_provider_reported_tokens_keep_session_scope_and_unknown_failed_usage():
    service = TokenService()
    service.add_llm_usage(LLMUsage(calls=1, total_tokens=17))
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 17 and snapshot["source"] == "GatewayUsage"
    assert not snapshot["estimated"] and snapshot["llm_calls"] == 1
    assert "非全账户账单" in service.get_stats_text()
    service.add_llm_usage(LLMUsage(calls=1, incomplete=True))
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 17 and snapshot["llm_calls"] == 2
    assert snapshot["incomplete"]
    assert "用量未知" in service.get_stats_text()


def test_mixed_reported_and_estimated_tokens_are_labelled_estimated():
    service = TokenService()
    service.add_llm_usage(LLMUsage(calls=1, total_tokens=17))
    service.add_llm_usage(LLMUsage(calls=1, total_tokens=50, estimated=True))
    snapshot = service.get_snapshot()
    assert snapshot["total"] == 67 and snapshot["estimated"]
    assert snapshot["source"] == "LocalEstimator"
