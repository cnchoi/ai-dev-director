"""Read-only cc-switch SQLite provider reader and unified model catalog for Claude, Codex, and Antigravity.

Reads ~/.cc-switch/cc-switch.db in read-only mode (`mode=ro`) on every request so newly added
third-party providers or models appear immediately without restarting the server or mutating
any user CLI config files.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover
    tomllib = None

CC_SWITCH_DB_PATH = Path.home() / ".cc-switch" / "cc-switch.db"

MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,119}$")
PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$")

# Map Director provider keys -> cc-switch `providers.app_type` values.
APP_TYPE_BY_PROVIDER: Dict[str, str] = {
    "claude": "claude",
    "anthropic": "claude",
    "openai": "codex",
    "codex": "codex",
    "antigravity": "agy",
    "google": "agy",
    "agy": "agy",
}

CANONICAL_PROVIDER: Dict[str, str] = {
    "claude": "claude",
    "anthropic": "claude",
    "openai": "openai",
    "codex": "openai",
    "antigravity": "antigravity",
    "google": "antigravity",
    "agy": "antigravity",
}

EFFORTS_BY_PROVIDER: Dict[str, Tuple[str, ...]] = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "openai": ("minimal", "low", "medium", "high", "xhigh"),
    "antigravity": ("low", "medium", "high", "xhigh", "max"),
}

DEFAULT_OFFICIAL_MODELS: Dict[str, List[Dict[str, str]]] = {
    "claude": [
        {"model": "", "label": "구독 기본값 (자동)"},
        {"model": "opus", "label": "Claude Opus (구독)"},
        {"model": "sonnet", "label": "Claude Sonnet (구독)"},
        {"model": "haiku", "label": "Claude Haiku (구독)"},
    ],
    "openai": [
        {"model": "", "label": "구독 기본값 (OpenAI 로그인)"},
        {"model": "gpt-5.4", "label": "gpt-5.4 (구독)"},
        {"model": "gpt-5.3-codex", "label": "gpt-5.3-codex (구독)"},
        {"model": "o3", "label": "o3 (구독)"},
    ],
    "antigravity": [
        {"model": "", "label": "구독 기본값 (자동)"},
        {"model": "gemini-4-neon-high", "label": "Gemini 4 Neon (High)"},
        {"model": "gemini-4-neon-medium", "label": "Gemini 4 Neon (Medium)"},
        {"model": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)"},
        {"model": "claude-opus-5-5-high", "label": "Claude Opus 5.5 (High)"},
        {"model": "claude-sonnet-5-5-high", "label": "Claude Sonnet 5.5 (High)"},
    ],
}

CLAUDE_STRIP_ENV_KEYS: Tuple[str, ...] = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

CLAUDE_MODEL_ENV_KEYS: Tuple[str, ...] = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
)

AGY_MODELS_CACHE_TTL = 600
_AGY_CACHE_LOCK = threading.Lock()
_AGY_CACHE: Dict[str, Any] = {"ts": 0.0, "exe": None, "models": []}


def canonical_provider(name: object) -> str:
    return CANONICAL_PROVIDER.get(str(name or "").strip().lower(), "")


def app_type_for(provider: object) -> str:
    return APP_TYPE_BY_PROVIDER.get(str(provider or "").strip().lower(), "")


def _clean_model_id(raw: object) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    if text.endswith("[1M]"):
        text = text[:-4].strip()
    return text if MODEL_ID_RE.fullmatch(text) else ""


def _clean_api_key(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if not text or len(text) < 8 or len(text) > 512:
        return ""
    if any(ch.isspace() for ch in text):
        return ""
    if text.lower() in {"null", "none", "undefined", "your_api_key", "your-api-key"}:
        return ""
    return text


def _extract_api_key(value: object, *, allow_generic: bool = False, depth: int = 0) -> str:
    if depth > 6:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{") and text.endswith("}"):
            try:
                return _extract_api_key(json.loads(text), allow_generic=allow_generic, depth=depth + 1)
            except ValueError:
                return ""
        return ""
    if isinstance(value, list):
        for item in value:
            found = _extract_api_key(item, allow_generic=allow_generic, depth=depth + 1)
            if found:
                return found
        return ""
    if not isinstance(value, dict):
        return ""

    keys = ("OPENAI_API_KEY", "openai_api_key")
    if allow_generic:
        keys = keys + ("api_key", "apiKey", "token", "auth_token")
    for k in keys:
        found = _clean_api_key(value.get(k))
        if found:
            return found

    for nested in ("auth", "env", "environment", "options", "settings", "settingsConfig"):
        found = _extract_api_key(value.get(nested), allow_generic=allow_generic, depth=depth + 1)
        if found:
            return found

    if allow_generic:
        for item in value.values():
            found = _extract_api_key(item, allow_generic=True, depth=depth + 1)
            if found:
                return found
    return ""


def _parse_codex_toml(raw_toml: str) -> Dict[str, str]:
    result = {"model": "", "model_provider": "", "base_url": "", "wire_api": "", "reasoning_effort": ""}
    if not raw_toml:
        return result

    if tomllib is not None:
        try:
            parsed = tomllib.loads(raw_toml)
            if isinstance(parsed, dict):
                result["model"] = str(parsed.get("model") or "").strip()
                result["reasoning_effort"] = str(parsed.get("model_reasoning_effort") or "").strip().lower()
                mp = str(parsed.get("model_provider") or "").strip()
                result["model_provider"] = mp
                providers = parsed.get("model_providers")
                if isinstance(providers, dict):
                    section = providers.get(mp) if mp and mp in providers else next(iter(providers.values()), None)
                    if isinstance(section, dict):
                        result["base_url"] = str(section.get("base_url") or "").strip()
                        result["wire_api"] = str(section.get("wire_api") or "").strip()
                return result
        except ValueError:
            pass

    for line in raw_toml.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        k, v = [part.strip() for part in stripped.split("=", 1)]
        v = v.strip("\"'")
        if k == "model_reasoning_effort" and not result["reasoning_effort"]:
            result["reasoning_effort"] = v.lower()
        elif k in result and not result[k]:
            result[k] = v
    return result


def _extract_catalog_models(raw_catalog: object) -> List[str]:
    """Extract model IDs from cc-switch `modelCatalog` (supports list of str/dict or dict)."""
    found: List[str] = []

    def _add(candidate: object) -> None:
        cleaned = _clean_model_id(candidate)
        if cleaned and cleaned not in found:
            found.append(cleaned)

    if isinstance(raw_catalog, list):
        for item in raw_catalog:
            if isinstance(item, str):
                _add(item)
            elif isinstance(item, dict):
                for key in ("id", "model", "slug", "name"):
                    if key in item:
                        _add(item.get(key))
                        break
    elif isinstance(raw_catalog, dict):
        if isinstance(raw_catalog.get("models"), (list, dict)):
            return _extract_catalog_models(raw_catalog.get("models"))
        for k, v in raw_catalog.items():
            if isinstance(v, dict):
                _add(v.get("id") or v.get("model") or k)
            elif isinstance(v, str):
                _add(v)
            else:
                _add(k)
    return found


def read_providers(
    provider_or_app: str,
    *,
    include_secrets: bool = False,
    db_path: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Read third-party providers from ~/.cc-switch/cc-switch.db in read-only mode.

    Rows with `category == 'official'` are excluded because official subscriptions are handled
    separately without touching third-party credentials.
    """
    app_type = app_type_for(provider_or_app)
    if not app_type:
        return []

    target_db = Path(db_path) if db_path is not None else CC_SWITCH_DB_PATH
    if not target_db.is_file():
        return []

    conn = None
    try:
        uri = f"{target_db.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        rows = conn.execute(
            "SELECT id, app_type, name, category, is_current, settings_config "
            "FROM providers WHERE app_type = ? ORDER BY sort_index ASC, name ASC",
            (app_type,),
        ).fetchall()
    except (sqlite3.Error, OSError):
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    providers: List[Dict[str, Any]] = []
    for row_id, row_app, name, category, is_current, settings_raw in rows:
        cat = str(category or "").strip().lower()
        if cat == "official":
            continue
        pid = str(row_id or "").strip()
        if not pid or not PROVIDER_ID_RE.fullmatch(pid):
            continue
        pname = str(name or pid).strip()

        parsed_cfg: Dict[str, Any] = {}
        if isinstance(settings_raw, str) and settings_raw.strip().startswith("{"):
            try:
                loaded = json.loads(settings_raw)
                if isinstance(loaded, dict):
                    parsed_cfg = loaded
            except ValueError:
                parsed_cfg = {}

        entry: Dict[str, Any] = {
            "id": pid,
            "appType": str(row_app or app_type),
            "name": pname,
            "category": cat,
            "isCurrent": bool(is_current),
            "models": [],
            "baseUrl": "",
            "wireApi": "",
        }

        if app_type == "claude":
            env_cfg = parsed_cfg.get("env")
            if isinstance(env_cfg, dict):
                entry["baseUrl"] = str(env_cfg.get("ANTHROPIC_BASE_URL") or "").strip()
                seen: List[str] = []
                for key in CLAUDE_MODEL_ENV_KEYS:
                    cleaned = _clean_model_id(env_cfg.get(key))
                    if cleaned and cleaned not in seen:
                        seen.append(cleaned)
                for extra in _extract_catalog_models(parsed_cfg.get("modelCatalog")):
                    if extra not in seen:
                        seen.append(extra)
                entry["models"] = seen
                if include_secrets:
                    entry["env"] = {
                        str(k): str(v)
                        for k, v in env_cfg.items()
                        if isinstance(k, str) and v is not None
                    }
        elif app_type == "codex":
            toml_text = parsed_cfg.get("config")
            meta = _parse_codex_toml(toml_text if isinstance(toml_text, str) else "")
            entry["baseUrl"] = meta["base_url"]
            entry["wireApi"] = meta["wire_api"]
            if meta["reasoning_effort"]:
                entry["defaultEffort"] = meta["reasoning_effort"]
            seen = []
            primary = _clean_model_id(meta["model"])
            if primary:
                seen.append(primary)
            for extra in _extract_catalog_models(parsed_cfg.get("modelCatalog")):
                if extra not in seen:
                    seen.append(extra)
            entry["models"] = seen
            if include_secrets:
                auth_section = parsed_cfg.get("auth")
                entry["apiKey"] = _extract_api_key(auth_section or parsed_cfg, allow_generic=True)
        else:
            env_cfg = parsed_cfg.get("env")
            seen = []
            primary = _clean_model_id(parsed_cfg.get("model"))
            if primary:
                seen.append(primary)
            for extra in _extract_catalog_models(parsed_cfg.get("models") or parsed_cfg.get("modelCatalog")):
                if extra not in seen:
                    seen.append(extra)
            entry["models"] = seen
            if isinstance(env_cfg, dict):
                entry["baseUrl"] = str(
                    env_cfg.get("BASE_URL")
                    or env_cfg.get("GOOGLE_GEMINI_BASE_URL")
                    or env_cfg.get("ANTHROPIC_BASE_URL")
                    or ""
                ).strip()
                if include_secrets:
                    entry["env"] = {
                        str(k): str(v)
                        for k, v in env_cfg.items()
                        if isinstance(k, str) and v is not None
                    }

        providers.append(entry)
    return providers


def find_provider(
    provider_or_app: str,
    provider_id: str,
    *,
    include_secrets: bool = False,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    pid = str(provider_id or "").strip()
    if not pid:
        return None
    for entry in read_providers(provider_or_app, include_secrets=include_secrets, db_path=db_path):
        if entry["id"] == pid:
            return entry
    return None


def parse_agy_models_output(stdout: str) -> List[Dict[str, str]]:
    """Parse `agy models` stdout lines into [{'model': id, 'label': display}, ...]."""
    parsed: List[Dict[str, str]] = []
    seen = set()
    for raw_line in (stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "\t" in line:
            model_id, display = [part.strip() for part in line.split("\t", 1)]
        else:
            parts = line.split(None, 1)
            model_id = parts[0].strip()
            display = parts[1].strip() if len(parts) > 1 else model_id
        if not MODEL_ID_RE.fullmatch(model_id) or model_id in seen:
            continue
        seen.add(model_id)
        parsed.append({"model": model_id, "label": display or model_id})
    return parsed


def list_agy_official_models(force_refresh: bool = False) -> List[Dict[str, str]]:
    """Query `agy models` for available official Antigravity models (cached 10 minutes)."""
    if os.environ.get("DIRECTOR_TESTING") == "1":
        return list(DEFAULT_OFFICIAL_MODELS["antigravity"])

    from core.env_utils import get_sanitized_env, resolve_cli

    exe = resolve_cli("agy")
    if not exe:
        return list(DEFAULT_OFFICIAL_MODELS["antigravity"])

    now = time.monotonic()
    with _AGY_CACHE_LOCK:
        if (
            not force_refresh
            and _AGY_CACHE["exe"] == exe
            and _AGY_CACHE["models"]
            and (now - float(_AGY_CACHE["ts"])) < AGY_MODELS_CACHE_TTL
        ):
            return list(_AGY_CACHE["models"])

    parsed: List[Dict[str, str]] = []
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [exe, "models"],
            capture_output=True,
            timeout=15,
            check=False,
            env=get_sanitized_env(),
            creationflags=creation_flags,
        )
        if completed.returncode == 0:
            parsed = parse_agy_models_output(completed.stdout.decode("utf-8", errors="replace"))
    except (OSError, subprocess.TimeoutExpired):
        parsed = []

    if parsed:
        result = [{"model": "", "label": "구독 기본값 (자동)"}, *parsed]
        with _AGY_CACHE_LOCK:
            _AGY_CACHE["ts"] = now
            _AGY_CACHE["exe"] = exe
            _AGY_CACHE["models"] = list(result)
        return result

    with _AGY_CACHE_LOCK:
        cached = list(_AGY_CACHE["models"])
    return cached if cached else list(DEFAULT_OFFICIAL_MODELS["antigravity"])


def get_model_catalog(
    *,
    force_refresh: bool = False,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Return secret-free catalog of official + cc-switch channels, models, and effort levels."""
    official_by_provider = {
        "claude": list(DEFAULT_OFFICIAL_MODELS["claude"]),
        "openai": list(DEFAULT_OFFICIAL_MODELS["openai"]),
        "antigravity": list_agy_official_models(force_refresh=force_refresh),
    }

    providers_out: Dict[str, Any] = {}
    for pkey in ("claude", "openai", "antigravity"):
        cc_list = read_providers(pkey, include_secrets=False, db_path=db_path)
        channels: List[Dict[str, Any]] = [
            {
                "source": "official",
                "providerId": "",
                "name": "자체 구독 (공식 로그인)",
                "models": [m["model"] for m in official_by_provider[pkey] if m["model"]],
                "modelOptions": official_by_provider[pkey],
            }
        ]
        for prov in cc_list:
            model_opts = [{"model": "", "label": f"{prov['name']} 기본 모델"}]
            for mid in prov.get("models") or []:
                model_opts.append({"model": mid, "label": mid})
            channels.append(
                {
                    "source": "cc-switch",
                    "providerId": prov["id"],
                    "name": f"cc-switch · {prov['name']}",
                    "rawName": prov["name"],
                    "category": prov.get("category", ""),
                    "baseUrl": prov.get("baseUrl", ""),
                    "models": list(prov.get("models") or []),
                    "modelOptions": model_opts,
                }
            )
        providers_out[pkey] = {
            "efforts": list(EFFORTS_BY_PROVIDER[pkey]),
            "channels": channels,
        }

    target_db = Path(db_path) if db_path is not None else CC_SWITCH_DB_PATH
    return {
        "ok": True,
        "cc_switch_db_present": target_db.is_file(),
        "providers": providers_out,
    }
