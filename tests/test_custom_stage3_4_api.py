"""Stage 3 & 4 tests: quota cc-switch bypass, dashboard quota summary, and companion_server HTTP APIs."""
import json
import sqlite3
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

import companion_server as comp
import dashboard_server as d
from core import cc_switch, model_settings, quota, role_settings
from core.solomon_bridge import SolomonBridge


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


def test_quota_skips_cc_switch_roles_and_builds_dashboard_summary(monkeypatch):
    try:
        model_settings.configure(
            {
                "head": {"source": "official", "model": "", "effort": ""},
                "builder": {"source": "cc-switch", "providerId": "or-codex", "model": "gpt-5.6-sol", "effort": "high"},
                "reviewer": {"source": "official", "model": "", "effort": ""},
            }
        )
        cfg = {
            "head": {"provider": "claude"},
            "builder": {"provider": "codex"},
            "reviewer": {"provider": "antigravity"},
        }
        # Builder (codex -> OPENAI) uses cc-switch, so OPENAI is skipped from subscription precheck
        domains = quota.role_domains(cfg)
        assert domains == ["ANTHROPIC", "GOOGLE"]

        fake_snap = {
            "ANTHROPIC": {"known": False, "windows": [], "note": "Claude Code exposes nothing"},
            "GOOGLE": {
                "known": True,
                "windows": [{"name": "5h", "remaining_pct": 80, "resets_at": "2099-01-01T00:00:00"}],
                "upper_bound": False,
                "as_of": "2099-01-01T00:00:00",
            },
            "OPENAI": {
                "known": True,
                "windows": [{"name": "5h", "remaining_pct": 10, "resets_at": "2099-01-01T00:00:00"}],
                "upper_bound": True,
                "as_of": "2099-01-01T00:00:00",
            },
        }
        monkeypatch.setattr(quota, "cached", lambda max_age=600.0: fake_snap)
        summary = quota.dashboard_summary(low_pct=15)
        assert summary["ok"] is True
        by_domain = {it["domain"]: it for it in summary["items"]}
        assert by_domain["ANTHROPIC"]["level"] == "unknown"
        assert by_domain["GOOGLE"]["level"] == "ok"
        assert by_domain["GOOGLE"]["remaining_pct"] == 80
        assert by_domain["OPENAI"]["level"] == "low"
        assert by_domain["OPENAI"]["remaining_pct"] == 10
        assert by_domain["OPENAI"]["upper_bound"] is True
    finally:
        model_settings.configure(None)


def test_companion_model_catalog_prefs_and_quota_endpoints(tmp_path, monkeypatch):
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
                        "ANTHROPIC_AUTH_TOKEN": "sk-secret-do-not-leak-999",
                        "ANTHROPIC_MODEL": "deepseek-v4-flash",
                    }
                },
            }
        ],
    )
    monkeypatch.setattr(cc_switch, "CC_SWITCH_DB_PATH", db)
    monkeypatch.setattr(role_settings, "PATH", tmp_path / "role_settings.json")
    monkeypatch.setattr(model_settings, "PATH", tmp_path / "model_settings.json")
    monkeypatch.delenv("DIRECTOR_TESTING", raising=False)
    model_settings.configure(None)

    server = d.DashboardServer(("127.0.0.1", 0), comp.CompanionHandler)
    server.bridge_token = "test-bridge-token-12345"
    server.bridge = SolomonBridge(d, [])
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        base = f"http://127.0.0.1:{port}"

        # 1. GET /ops/model-catalog returns cc-switch channels without secrets
        with urllib.request.urlopen(f"{base}/ops/model-catalog") as resp:
            raw = resp.read().decode("utf-8")
            assert "sk-secret-do-not-leak-999" not in raw
            cat = json.loads(raw)
        assert cat["ok"] is True
        assert any(c["providerId"] == "ds-claude" for c in cat["providers"]["claude"]["channels"])

        # 2. GET /ops/quota returns structured 3-agent list
        with urllib.request.urlopen(f"{base}/ops/quota") as resp:
            qdata = json.loads(resp.read().decode("utf-8"))
        assert qdata["ok"] is True
        assert len(qdata["items"]) == 3

        # 3. Unauthenticated POST /ops/model-prefs is rejected with 403
        req_unauth = urllib.request.Request(
            f"{base}/ops/model-prefs",
            data=json.dumps({"prefs": {"head": {"source": "official"}}}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_unauth)
        assert exc_info.value.code == 403

        # 4. Authenticated POST /ops/model-prefs saves duplicate roles + cc-switch pref + effort
        body = {
            "roles": {"head": "claude", "builder": "claude", "reviewer": "openai"},
            "prefs": {
                "head": {"source": "official", "providerId": "", "model": "sonnet", "effort": "medium"},
                "head_decision": {"source": "official", "providerId": "", "model": "", "effort": "low"},
                "builder": {"source": "cc-switch", "providerId": "ds-claude", "model": "deepseek-v4-flash", "effort": "high"},
            },
        }
        req_auth = urllib.request.Request(
            f"{base}/ops/model-prefs",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Solomon-Bridge": "test-bridge-token-12345",
            },
            method="POST",
        )
        with urllib.request.urlopen(req_auth) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        assert out["ok"] is True
        assert out["roles"] == {"head": "claude", "builder": "claude", "reviewer": "openai"}
        assert out["prefs"]["builder"]["source"] == "cc-switch"
        assert out["prefs"]["builder"]["providerId"] == "ds-claude"
        assert out["prefs"]["head_decision"]["effort"] == "low"

        # 5. GET /ops/model-prefs reflects persisted state
        with urllib.request.urlopen(f"{base}/ops/model-prefs") as resp:
            fetched = json.loads(resp.read().decode("utf-8"))
        assert fetched["roles"]["builder"] == "claude"
        assert fetched["prefs"]["builder"]["model"] == "deepseek-v4-flash"
    finally:
        server.shutdown()
        server.server_close()
