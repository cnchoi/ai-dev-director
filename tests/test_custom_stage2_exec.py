"""Stage 2 tests: flexible role combinations, model_settings persistence, and official vs cc-switch execution."""
import json
import os
import sqlite3
from pathlib import Path

import pytest

from core import cli_prefs, model_settings, role_settings, usage
from core.process_runner import ProcessTreeRunner


def _make_db(path: Path, rows):
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE providers ("
        "id TEXT, app_type TEXT, name TEXT, category TEXT, "
        "is_current INTEGER, sort_index INTEGER, settings_config TEXT)"
    )
    for idx, row in enumerate(rows):
        con.execute(
            "INSERT INTO providers (id, app_type, name, category, is_current, sort_index, settings_config) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"],
                row["app_type"],
                row["name"],
                row.get("category", "custom"),
                row.get("is_current", 0),
                row.get("sort_index", idx),
                json.dumps(row.get("settings_config", {}), ensure_ascii=False),
            ),
        )
    con.commit()
    con.close()


def test_role_settings_allows_duplicate_combinations_when_requested(tmp_path, monkeypatch):
    monkeypatch.setattr(role_settings, "PATH", tmp_path / "roles.json")
    dup = {"head": "claude", "builder": "claude", "reviewer": "codex"}
    saved = role_settings.save(dup, allow_duplicates=True)
    assert saved == {"head": "claude", "builder": "claude", "reviewer": "openai"}

    cfg = role_settings.apply({})
    assert role_settings.current(cfg) == {"head": "claude", "builder": "claude", "reviewer": "openai"}


def test_model_settings_save_load_and_head_decision_inheritance(tmp_path, monkeypatch):
    monkeypatch.setattr(model_settings, "PATH", tmp_path / "model_settings.json")
    monkeypatch.delenv("DIRECTOR_TESTING", raising=False)
    model_settings.configure(None)

    saved = model_settings.save(
        {
            "head": {"source": "cc-switch", "providerId": "deepseek-1", "model": "deepseek-v4-pro", "effort": "high"},
            "head_decision": {"source": "official", "providerId": "", "model": "", "effort": "low"},
            "builder": {"source": "official", "providerId": "", "model": "gpt-5.4", "effort": "medium"},
        }
    )
    assert saved["head"]["providerId"] == "deepseek-1"
    assert saved["reviewer"]["source"] == "official"

    # head_decision inherits channel/model from head when left blank, but overrides effort
    dec = model_settings.for_role("head", "DECIDING")
    assert dec["source"] == "cc-switch"
    assert dec["providerId"] == "deepseek-1"
    assert dec["model"] == "deepseek-v4-pro"
    assert dec["effort"] == "low"

    with pytest.raises(ValueError):
        model_settings.save({"builder": {"source": "cc-switch", "providerId": ""}})


@pytest.fixture(autouse=True)
def _reset_ctx():
    token = usage._CTX.set(None)
    yield
    model_settings.configure(None)
    cli_prefs.configure(None)
    usage._CTX.reset(token)


def test_apply_exec_official_claude_clears_cc_switch_leftovers():
    model_settings.configure({"head": {"source": "official", "model": "sonnet", "effort": "medium"}})
    dirty_env = {"PATH": os.environ.get("PATH", ""), "ANTHROPIC_BASE_URL": "https://evil.example", "ANTHROPIC_AUTH_TOKEN": "sk-old"}
    usage.set_context(role="head", stage="PLANNING")
    argv, child_env = cli_prefs.apply_exec(["claude", "--print"], env=dirty_env)

    assert "ANTHROPIC_BASE_URL" not in child_env
    assert "ANTHROPIC_AUTH_TOKEN" not in child_env
    assert "--settings" in argv
    settings_payload = json.loads(argv[argv.index("--settings") + 1])
    assert settings_payload["env"]["ANTHROPIC_BASE_URL"] == ""
    assert settings_payload["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    assert "--model" in argv and argv[argv.index("--model") + 1] == "sonnet"
    assert "--effort" in argv and argv[argv.index("--effort") + 1] == "medium"


def test_apply_exec_cc_switch_claude_codex_and_agy(tmp_path):
    db = tmp_path / "cc-switch.db"
    _make_db(
        db,
        [
            {
                "id": "ds-claude",
                "app_type": "claude",
                "name": "DeepSeek",
                "settings_config": {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                        "ANTHROPIC_AUTH_TOKEN": "sk-claude-ds-12345678",
                        "ANTHROPIC_MODEL": "deepseek-v4-flash",
                    }
                },
            },
            {
                "id": "or-codex",
                "app_type": "codex",
                "name": "OpenRouter",
                "settings_config": {
                    "auth": {"OPENAI_API_KEY": "sk-codex-or-87654321"},
                    "config": (
                        'model = "gpt-5.6-sol"\n'
                        'model_provider = "custom"\n'
                        "[model_providers.custom]\n"
                        'base_url = "https://openrouter.ai/api/v1"\n'
                        'wire_api = "responses"\n'
                    ),
                },
            },
            {
                "id": "custom-agy",
                "app_type": "agy",
                "name": "MyAgyProxy",
                "settings_config": {
                    "model": "gemini-custom-pro",
                    "env": {"BASE_URL": "https://agy.example.com", "API_KEY": "sk-agy-key-11223344"},
                },
            },
        ],
    )

    model_settings.configure(
        {
            "head": {"source": "cc-switch", "providerId": "ds-claude", "model": "deepseek-v4-pro", "effort": "high"},
            "builder": {"source": "cc-switch", "providerId": "or-codex", "model": "", "effort": "xhigh"},
            "reviewer": {"source": "cc-switch", "providerId": "custom-agy", "model": "", "effort": "low"},
        }
    )

    # 1. Claude cc-switch
    usage.set_context(role="head", stage="PLANNING")
    c_argv, c_env = cli_prefs.apply_exec(["claude", "--print"], env={}, db_path=db)
    assert c_env["ANTHROPIC_AUTH_TOKEN"] == "sk-claude-ds-12345678"
    assert c_env["ANTHROPIC_MODEL"] == "deepseek-v4-pro"
    assert "--settings" in c_argv
    assert "--model" in c_argv and c_argv[c_argv.index("--model") + 1] == "deepseek-v4-pro"
    assert "--effort" in c_argv and c_argv[c_argv.index("--effort") + 1] == "high"

    # 2. Codex cc-switch (options inserted before trailing "-")
    usage.set_context(role="builder", stage="BUILDING")
    o_argv, o_env = cli_prefs.apply_exec(["codex", "exec", "--sandbox", "read-only", "-"], env={}, db_path=db)
    assert o_argv[-1] == "-"
    assert o_env["OPENAI_API_KEY"] == "sk-codex-or-87654321"
    assert 'model_provider="cc_switch"' in o_argv
    assert 'model_providers.cc_switch.base_url="https://openrouter.ai/api/v1"' in o_argv
    assert 'model_providers.cc_switch.env_key="OPENAI_API_KEY"' in o_argv
    assert "-m" in o_argv and o_argv[o_argv.index("-m") + 1] == "gpt-5.6-sol"
    assert 'model_reasoning_effort="xhigh"' in o_argv

    # 3. Antigravity cc-switch
    usage.set_context(role="reviewer", stage="REVIEWING")
    a_argv, a_env = cli_prefs.apply_exec(["agy", "-p", "review"], env={}, db_path=db)
    assert a_env["API_KEY"] == "sk-agy-key-11223344"
    assert "--model" in a_argv and a_argv[a_argv.index("--model") + 1] == "gemini-custom-pro"
    assert "--effort" in a_argv and a_argv[a_argv.index("--effort") + 1] == "low"

    # 4. Log redaction never leaks --settings JSON tokens
    redacted = ProcessTreeRunner._redact_argv(c_argv)
    assert "sk-claude-ds-12345678" not in " ".join(redacted)
    assert redacted[redacted.index("--settings") + 1] == "<redacted>"
