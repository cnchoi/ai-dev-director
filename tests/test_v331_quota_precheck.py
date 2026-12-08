"""v3.3.1: subscription quota is looked up before a mission instead of being discovered by a failed call."""
import json
import os
import time

from core import quota
from core.provider_manager import ProviderManager, ProviderStatus

NOW = 1_800_000_000.0
AGY = ("Gemini Models\tWeekly Limit Remaining\t93%\t2027-01-20T18:00:11Z\n"
       "Gemini Models\tFive Hour Limit Remaining\t0%\t2027-01-15T10:00:00Z\n"
       "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n")


def _codex(primary_used, primary_reset, secondary_used=20.0, secondary_reset=NOW + 86400):
    return {"primary": {"used_percent": primary_used, "window_minutes": 300, "resets_at": primary_reset},
            "secondary": {"used_percent": secondary_used, "window_minutes": 10080, "resets_at": secondary_reset}}


def test_agy_usage_rows_are_parsed_and_the_gemini_group_is_the_main_one():
    entry = quota.parse_agy_usage(AGY, now=NOW)
    assert entry["known"] and entry["source"] == "agy usage" and entry["note"] == "Gemini Models"
    by_name = {w["name"]: w for w in entry["windows"]}
    assert by_name["week"]["remaining_pct"] == 93 and by_name["5h"]["remaining_pct"] == 0
    assert "Claude and GPT models" in entry["other"]
    assert entry["other"]["Claude and GPT models"][0]["resets_at"] is None      # 1970 = nothing used, no reset pending
    assert quota.parse_agy_usage("Usage: agy [options]\n", now=NOW) is None


def test_exhausted_needs_zero_left_in_a_window_that_has_not_reset():
    assert quota.assess(quota.parse_agy_usage(AGY, now=NOW))["level"] == "exhausted"
    spent = quota.parse_codex_rate_limits(_codex(100.0, NOW + 3600), NOW - 7200, now=NOW)
    assert quota.assess(spent)["level"] == "exhausted" and quota.assess(spent)["window"]["name"] == "5h"


def test_a_codex_record_from_a_window_that_already_reset_proves_nothing():
    stale = quota.parse_codex_rate_limits(_codex(100.0, NOW - 60, secondary_reset=NOW - 60), NOW - 30000, now=NOW)
    assert stale["known"] is False and quota.assess(stale)["level"] == "unknown"
    half = quota.parse_codex_rate_limits(_codex(100.0, NOW - 60), NOW - 30000, now=NOW)      # week still open at 80%
    assert quota.assess(half)["level"] == "ok" and half["upper_bound"] is True


def test_low_is_a_warning_level_and_the_threshold_is_configurable():
    entry = quota.parse_codex_rate_limits(_codex(90.0, NOW + 3600), NOW - 60, now=NOW)
    assert quota.assess(entry)["level"] == "low"
    assert quota.assess(entry, low_pct=5)["level"] == "ok"
    assert "최대 10% 남음" in quota.describe("OPENAI", entry)


def test_latest_codex_record_is_found_in_session_files(tmp_path):
    day = tmp_path / "sessions" / "2026" / "12" / "02"
    day.mkdir(parents=True)
    old = {"timestamp": "2026-12-01T00:00:00.000Z", "type": "event_msg", "payload": {"type": "token_count", "rate_limits": _codex(10.0, NOW)}}
    new = {"timestamp": "2026-12-02T00:00:00.000Z", "type": "event_msg", "payload": {"type": "token_count", "rate_limits": _codex(55.0, NOW)}}
    (day / "rollout-a.jsonl").write_text("not json\n" + json.dumps(old) + "\n", encoding="utf-8")
    (day / "rollout-b.jsonl").write_text(json.dumps(new) + "\n" + '{"timestamp":"x","payload":{"rate_limits":null}}\n', encoding="utf-8")
    stamp, record = quota._latest_codex_record(tmp_path)
    assert record["primary"]["used_percent"] == 55.0
    assert quota._latest_codex_record(tmp_path / "missing") is None


def test_unit_tests_never_run_agy_or_read_the_real_codex_home():
    snap = quota.snapshot(force=True)
    assert set(snap) == {"OPENAI", "GOOGLE", "ANTHROPIC"} and not any(e["known"] for e in snap.values())


def test_preflight_takes_only_a_provably_exhausted_provider_out_and_warns_about_low(monkeypatch, tmp_path):
    monkeypatch.setenv("TEST_DB_PATH", str(tmp_path / "d.db"))
    future = time.time() + 3600
    snap = {"GOOGLE": quota.parse_agy_usage(AGY.replace("2027-01-15T10:00:00Z", "2099-01-01T00:00:00Z")),
            "OPENAI": quota.parse_codex_rate_limits(_codex(92.0, future, secondary_reset=future), time.time() - 60),
            "ANTHROPIC": quota._unknown("n/a")}
    monkeypatch.setattr(quota, "snapshot", lambda force=False: snap)
    pm = ProviderManager(db_path=str(tmp_path / "d.db"))
    for domain in ("OPENAI", "GOOGLE", "ANTHROPIC"):
        pm.set_status(domain, ProviderStatus.HEALTHY)
    said = []
    levels = quota.preflight(["GOOGLE", "OPENAI", "ANTHROPIC", "google"], pm=pm, notify=said.append)
    assert levels == {"GOOGLE": "exhausted", "OPENAI": "low", "ANTHROPIC": "unknown"}
    assert pm.get_status("GOOGLE") == ProviderStatus.QUOTA_EXHAUSTED
    assert pm.get_status("OPENAI") == ProviderStatus.HEALTHY and pm.get_status("ANTHROPIC") == ProviderStatus.HEALTHY
    assert len(said) == 2 and "소진" in said[0] and "Codex" in said[1]
    assert pm._health_row("GOOGLE").get("reset_at", "").startswith("2099-01-01")


def test_preflight_never_raises(monkeypatch):
    def boom(force=False):
        raise RuntimeError("agy hung")
    monkeypatch.setattr(quota, "snapshot", boom)
    assert quota.preflight(["OPENAI"], pm=None, notify=None) == {}


def test_settings_and_role_domains():
    assert quota.settings(None) == {"precheck": True, "low_pct": 15}
    assert quota.settings({"quota": {"precheck": False, "low_pct": "40"}}) == {"precheck": False, "low_pct": 40}
    assert quota.settings({"quota": {"low_pct": "x"}})["low_pct"] == 15
    config = {"head": {"provider": "claude"}, "builder": {"provider": "codex"}, "reviewer": {"provider": "claude"}}
    assert quota.role_domains(config) == ["ANTHROPIC", "OPENAI"]


def test_preflight_for_is_silent_when_unknown_or_off(monkeypatch):
    said = []
    config = {"head": {"provider": "claude"}, "builder": {"provider": "codex"}, "reviewer": {"provider": "claude"}}
    assert set(quota.preflight_for(config, said.append).values()) == {"unknown"}     # tests never read real quota
    assert quota.preflight_for(dict(config, quota={"precheck": False}), said.append) == {}
    assert said == []
