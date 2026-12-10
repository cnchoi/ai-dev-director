"""Validated, atomic per-role channel/model/effort preferences (data/model_settings.json).

Stores ONLY non-sensitive selectors (`source`, `providerId`, `model`, `effort`) per role
(`head`, `head_decision`, `builder`, `reviewer`). Secrets are never stored here; they are
read live from ~/.cc-switch/cc-switch.db in memory at execution time only when `source == 'cc-switch'`.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from core.cc_switch import EFFORTS_BY_PROVIDER, MODEL_ID_RE, PROVIDER_ID_RE

PATH = Path(__file__).resolve().parent.parent / "data" / "model_settings.json"
LOCK = threading.Lock()

ROLES = ("head", "head_decision", "builder", "reviewer")
ALLOWED_SOURCES = {"", "official", "cc-switch"}
ALL_EFFORTS = set().union(*EFFORTS_BY_PROVIDER.values())

_override: Optional[Dict[str, Dict[str, str]]] = None


def configure(prefs: Optional[Dict[str, Any]]) -> None:
    """Test hook: override persisted model_settings.json (None restores file reading)."""
    global _override
    _override = validate(prefs) if prefs is not None else None


def default_entry() -> Dict[str, str]:
    return {"source": "official", "providerId": "", "model": "", "effort": ""}


def validate_entry(raw: Any, role: str = "") -> Dict[str, str]:
    if raw is None:
        return default_entry()
    if not isinstance(raw, dict):
        raise ValueError(f"{role or 'role'} 설정은 객체여야 합니다.")

    source = str(raw.get("source") or "").strip().lower()
    if source not in ALLOWED_SOURCES:
        raise ValueError("연결 채널(source)은 official 또는 cc-switch만 허용됩니다.")
    if not source:
        source = "official"

    provider_id = str(raw.get("providerId") or raw.get("provider_id") or "").strip()
    if source == "official":
        provider_id = ""
    else:
        if not provider_id or not PROVIDER_ID_RE.fullmatch(provider_id):
            raise ValueError("cc-switch 제3자 채널 선택 시 올바른 providerId가 필요합니다.")

    model = str(raw.get("model") or "").strip()
    if model and not MODEL_ID_RE.fullmatch(model):
        raise ValueError("모델 이름 형식이 올바르지 않습니다.")

    effort = str(raw.get("effort") or "").strip().lower()
    if effort and effort not in ALL_EFFORTS:
        raise ValueError(f"추론 강도(effort)가 올바르지 않습니다: {effort}")

    return {
        "source": source,
        "providerId": provider_id,
        "model": model,
        "effort": effort,
    }


def validate(prefs: Any) -> Dict[str, Dict[str, str]]:
    if not isinstance(prefs, dict):
        raise ValueError("모델 설정은 JSON 객체여야 합니다.")
    unknown = set(prefs) - set(ROLES)
    if unknown:
        raise ValueError(f"알 수 없는 역할 키입니다: {', '.join(sorted(unknown))}")
    out: Dict[str, Dict[str, str]] = {}
    for role in ROLES:
        if role in prefs:
            out[role] = validate_entry(prefs[role], role=role)
    return out


def load() -> Dict[str, Dict[str, str]]:
    if _override is not None:
        return {k: dict(v) for k, v in _override.items()}
    if os.environ.get("DIRECTOR_TESTING") == "1":
        return {}
    if not PATH.is_file():
        return {}
    try:
        raw = json.loads(PATH.read_text(encoding="utf-8"))
        return validate(raw)
    except Exception:
        return {}


def current() -> Dict[str, Dict[str, str]]:
    """Return full map for all 4 roles with official defaults filled in."""
    stored = load()
    return {role: stored.get(role, default_entry()) for role in ROLES}


def save(prefs: Any) -> Dict[str, Dict[str, str]]:
    cleaned = validate(prefs)
    merged = current()
    merged.update(cleaned)
    with LOCK:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PATH)
    return merged


def for_role(role: Optional[str], stage: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Resolve effective stored entry for (role, stage). Returns None if nothing persisted."""
    stored = load()
    if not stored:
        return None
    role_key = str(role or "").strip().lower()
    if not role_key:
        return None
    stage_val = str(getattr(stage, "value", stage) or "").strip().upper()
    if role_key == "head" and stage_val == "DECIDING":
        head_entry = stored.get("head")
        dec_entry = stored.get("head_decision")
        if dec_entry is None:
            return dict(head_entry) if head_entry else None
        # head_decision inherits channel/model/effort from head when left blank/default
        merged = dict(head_entry) if head_entry else default_entry()
        if dec_entry.get("source") == "cc-switch" and dec_entry.get("providerId"):
            merged["source"] = "cc-switch"
            merged["providerId"] = dec_entry["providerId"]
        if dec_entry.get("model"):
            merged["model"] = dec_entry["model"]
        if dec_entry.get("effort"):
            merged["effort"] = dec_entry["effort"]
        return merged
    entry = stored.get(role_key)
    return dict(entry) if entry else None


def uses_cc_switch(role: Optional[str], stage: Optional[str] = None) -> bool:
    entry = for_role(role, stage)
    return bool(entry and entry.get("source") == "cc-switch" and entry.get("providerId"))
