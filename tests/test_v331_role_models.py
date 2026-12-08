"""v3.3.1: per-role model and reasoning effort (config.yaml `models:`), applied at the ProcessTreeRunner choke point."""
import sqlite3

import pytest

from core import cli_prefs, usage
from core.process_runner import ProcessTreeRunner, ProcessResult

CLAUDE = ["C:/bin/claude.exe", "--print", "--output-format", "json"]
CODEX = ["C:/bin/codex.exe", "exec", "--sandbox", "read-only", "-"]
AGY = ["C:/bin/agy.exe", "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox"]


@pytest.fixture(autouse=True)
def _reset():
    token = usage._CTX.set(None)
    yield
    cli_prefs.configure(None)
    usage._CTX.reset(token)


def test_nothing_configured_leaves_every_command_untouched():
    cli_prefs.configure({})
    usage.set_context(role="HEAD", stage="DECIDING")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE
    assert cli_prefs.apply(list(CODEX)) == CODEX
    assert cli_prefs.apply(list(AGY)) == AGY


def test_unit_tests_never_read_the_developers_config_yaml():
    cli_prefs.configure(None)                    # DIRECTOR_TESTING=1 in this suite
    usage.set_context(role="HEAD")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE


def test_each_cli_gets_its_own_spelling_and_codex_keeps_stdin_marker_last():
    cli_prefs.configure({"reviewer": {"claude": {"model": "sonnet", "effort": "low"},
                                      "codex": {"model": "gpt-x", "effort": "minimal"},
                                      "google": {"model": "gemini-4-carbon-low", "effort": "low"}}})
    usage.set_context(role="REVIEWER", stage="REVIEWING")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE + ["--model", "sonnet", "--effort", "low"]
    assert cli_prefs.apply(list(CODEX)) == ["C:/bin/codex.exe", "exec", "-m", "gpt-x", "-c",
                                            'model_reasoning_effort="minimal"', "--sandbox", "read-only", "-"]
    assert cli_prefs.apply(list(AGY)) == AGY + ["--model", "gemini-4-carbon-low", "--effort", "low"]


def test_roles_are_separate_and_a_role_without_settings_is_untouched():
    cli_prefs.configure({"head": {"claude": {"effort": "high"}}})
    usage.set_context(role="BUILDER", stage="BUILDING")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE
    usage.set_context(role="HEAD", stage="MISSION_PLANNING")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE + ["--effort", "high"]


def test_head_decision_overrides_head_only_while_deciding_and_inherits_the_rest():
    cli_prefs.configure({"head": {"claude": {"model": "opus", "effort": "high"}},
                         "head_decision": {"claude": {"effort": "low"}}})
    usage.set_context(role="HEAD", stage="MISSION_PLANNING")
    assert cli_prefs.choice("ANTHROPIC", "HEAD", "MISSION_PLANNING") == ("opus", "high")
    assert cli_prefs.choice("ANTHROPIC", "HEAD", "DECIDING") == ("opus", "low")


def test_invalid_values_are_ignored_not_passed_to_the_cli():
    cli_prefs.configure({"head": {"claude": {"model": "sonnet; rm -rf /", "effort": "turbo"}}})
    usage.set_context(role="HEAD")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE
    cli_prefs.configure({"head": {"openai": {"effort": "max"}}})          # not a Codex level
    assert cli_prefs.apply(list(CODEX)) == CODEX


def test_probes_and_callers_with_their_own_flags_are_left_alone():
    cli_prefs.configure({"head": {"claude": {"model": "sonnet"}, "openai": {"model": "gpt-x"},
                                  "antigravity": {"model": "gemini-4-carbon-low"}}})
    usage.set_context(role="HEAD")
    for probe in (["claude", "--version"], ["codex", "--version"], ["codex", "login", "status"], ["agy", "models"]):
        assert cli_prefs.apply(list(probe)) == probe
    own = CLAUDE + ["--model", "haiku"]
    assert cli_prefs.apply(list(own)) == own
    assert cli_prefs.apply(["python", "-m", "pytest"]) == ["python", "-m", "pytest"]


def test_a_model_the_cli_refuses_is_dropped_after_one_failed_call():
    cli_prefs.configure({"head": {"claude": {"model": "no-such-model"}}})
    usage.set_context(role="HEAD")
    argv = cli_prefs.apply(list(CLAUDE))
    assert "no-such-model" in argv
    cli_prefs.note_result(argv, 1, "", "API Error: model no-such-model not found")
    assert cli_prefs.apply(list(CLAUDE)) == CLAUDE


def test_an_ordinary_failure_does_not_drop_the_setting():
    cli_prefs.configure({"head": {"claude": {"model": "sonnet"}}})
    usage.set_context(role="HEAD")
    argv = cli_prefs.apply(list(CLAUDE))
    cli_prefs.note_result(argv, 1, "", "You have hit your usage limit. Resets at 9pm.")
    cli_prefs.note_result(argv, 0, "the model was not found in the diff", "")       # success: never inspected
    assert cli_prefs.apply(list(CLAUDE)) == argv


def test_runner_passes_the_flags_and_the_ledger_records_them(monkeypatch, tmp_path):
    monkeypatch.setenv("TEST_DB_PATH", str(tmp_path / "d.db"))
    monkeypatch.setenv("DIRECTOR_ALLOW_REAL_CLI", "1")
    seen = {}

    def fake(cls, argv, **kwargs):
        seen["argv"] = list(argv)
        return ProcessResult(exit_code=0, stdout="ok", stderr="", duration_sec=0.1, timed_out=False, pid=0)
    monkeypatch.setattr(ProcessTreeRunner, "_run_process", classmethod(fake))
    cli_prefs.configure({"head_decision": {"openai": {"effort": "low"}}})
    usage.set_context(role="HEAD", stage="DECIDING")
    ProcessTreeRunner.run(argv=list(CODEX), stdin_data="judge this")
    assert seen["argv"][2:4] == ["-c", 'model_reasoning_effort="low"'] and seen["argv"][-1] == "-"
    from core.db_path import get_db_path
    row = sqlite3.connect(str(get_db_path())).execute("select model from ai_usage order by id desc limit 1").fetchone()
    assert row[0] == "default/low"
