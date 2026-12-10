"""Stage 1 tests for core/cc_switch.py: read-only SQLite parsing, secret redaction, live updates, agy models."""
import json
import sqlite3
from pathlib import Path

from core import cc_switch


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


def test_missing_db_returns_empty_and_catalog_still_works(tmp_path):
    missing = tmp_path / "nope.db"
    assert cc_switch.read_providers("claude", db_path=missing) == []
    cat = cc_switch.get_model_catalog(db_path=missing)
    assert cat["ok"] is True
    assert cat["cc_switch_db_present"] is False
    for pkey in ("claude", "openai", "antigravity"):
        assert cat["providers"][pkey]["channels"][0]["source"] == "official"
        assert len(cat["providers"][pkey]["channels"]) == 1


def test_reads_claude_codex_agy_and_never_leaks_secrets(tmp_path):
    db = tmp_path / "cc-switch.db"
    secret_claude = "sk-ant-secret-token-999999"
    secret_codex = "sk-openai-secret-key-888888"
    secret_agy = "sk-agy-secret-key-777777"

    _make_db(
        db,
        [
            {
                "id": "claude-official",
                "app_type": "claude",
                "name": "Claude Official",
                "category": "official",
                "is_current": 1,
                "settings_config": {"env": {}},
            },
            {
                "id": "deepseek-claude",
                "app_type": "claude",
                "name": "DeepSeek",
                "category": "cn_official",
                "settings_config": {
                    "env": {
                        "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
                        "ANTHROPIC_AUTH_TOKEN": secret_claude,
                        "ANTHROPIC_MODEL": "deepseek-v4-flash",
                        "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-v4-pro[1M]",
                    }
                },
            },
            {
                "id": "codex-official",
                "app_type": "codex",
                "name": "OpenAI Official",
                "category": "official",
                "is_current": 1,
                "settings_config": {"auth": {}, "config": ""},
            },
            {
                "id": "openrouter-codex",
                "app_type": "codex",
                "name": "OpenRouter",
                "category": "aggregator",
                "settings_config": {
                    "auth": {"OPENAI_API_KEY": secret_codex},
                    "config": (
                        'model = "gpt-5.6-sol"\n'
                        'model_provider = "custom"\n'
                        'model_reasoning_effort = "high"\n'
                        "[model_providers.custom]\n"
                        'base_url = "https://openrouter.ai/api/v1"\n'
                        'wire_api = "responses"\n'
                    ),
                    "modelCatalog": [
                        {"id": "anthropic/claude-sonnet-4.6"},
                        "deepseek/deepseek-r1",
                    ],
                },
            },
            {
                "id": "agy-thirdparty",
                "app_type": "agy",
                "name": "CustomAGY",
                "category": "custom",
                "settings_config": {
                    "model": "gemini-custom-pro",
                    "models": ["gemini-custom-flash"],
                    "env": {
                        "BASE_URL": "https://proxy.example.com",
                        "API_KEY": secret_agy,
                    },
                },
            },
        ],
    )

    # 1. Public catalog must never contain any secret strings
    cat = cc_switch.get_model_catalog(db_path=db)
    serialized = json.dumps(cat, ensure_ascii=False)
    assert secret_claude not in serialized
    assert secret_codex not in serialized
    assert secret_agy not in serialized
    assert cat["cc_switch_db_present"] is True

    # 2. Claude third-party models (official excluded, [1M] stripped)
    claude_channels = cat["providers"]["claude"]["channels"]
    assert len(claude_channels) == 2
    assert claude_channels[1]["providerId"] == "deepseek-claude"
    assert claude_channels[1]["models"] == ["deepseek-v4-flash", "deepseek-v4-pro"]

    # 3. Codex third-party models (primary + modelCatalog merged)
    codex_channels = cat["providers"]["openai"]["channels"]
    assert len(codex_channels) == 2
    assert codex_channels[1]["providerId"] == "openrouter-codex"
    assert codex_channels[1]["baseUrl"] == "https://openrouter.ai/api/v1"
    assert codex_channels[1]["models"] == [
        "gpt-5.6-sol",
        "anthropic/claude-sonnet-4.6",
        "deepseek/deepseek-r1",
    ]

    # 4. Antigravity third-party models
    agy_channels = cat["providers"]["antigravity"]["channels"]
    assert len(agy_channels) == 2
    assert agy_channels[1]["providerId"] == "agy-thirdparty"
    assert agy_channels[1]["models"] == ["gemini-custom-pro", "gemini-custom-flash"]

    # 5. include_secrets=True returns secrets for execution layer only
    c_sec = cc_switch.find_provider("claude", "deepseek-claude", include_secrets=True, db_path=db)
    assert c_sec["env"]["ANTHROPIC_AUTH_TOKEN"] == secret_claude

    o_sec = cc_switch.find_provider("openai", "openrouter-codex", include_secrets=True, db_path=db)
    assert o_sec["apiKey"] == secret_codex
    assert o_sec["wireApi"] == "responses"

    a_sec = cc_switch.find_provider("antigravity", "agy-thirdparty", include_secrets=True, db_path=db)
    assert a_sec["env"]["API_KEY"] == secret_agy


def test_newly_added_provider_and_model_appear_immediately(tmp_path):
    db = tmp_path / "cc-switch.db"
    _make_db(db, [])
    assert len(cc_switch.get_model_catalog(db_path=db)["providers"]["claude"]["channels"]) == 1

    # Simulate user adding a brand-new provider in cc-switch while server is running
    con = sqlite3.connect(str(db))
    con.execute(
        "INSERT INTO providers (id, app_type, name, category, is_current, sort_index, settings_config) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "zhipu-new",
            "claude",
            "Zhipu GLM",
            "cn_official",
            0,
            1,
            json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://open.bigmodel.cn/api/anthropic", "ANTHROPIC_MODEL": "glm-5"}}),
        ),
    )
    con.commit()
    con.close()

    cat = cc_switch.get_model_catalog(db_path=db)
    channels = cat["providers"]["claude"]["channels"]
    assert len(channels) == 2
    assert channels[1]["providerId"] == "zhipu-new"
    assert "glm-5" in channels[1]["models"]


def test_parse_agy_models_output():
    raw = (
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "claude-opus-5-5-high   Claude Opus 5.5 (High)\n"
        "gemini-4-neon-high\tDuplicate Should Skip\n"
    )
    parsed = cc_switch.parse_agy_models_output(raw)
    assert parsed == [
        {"model": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
        {"model": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
    ]
