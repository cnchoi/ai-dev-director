"""Subscription quota, looked up BEFORE a mission spends calls on a provider that has none left.

Until now the Director learned that a subscription was exhausted only by calling it and reading the error. This
module reads what each official CLI already publishes locally - no model call, no API key:

  GOOGLE     `agy usage` prints remaining percent and reset time for the five-hour and weekly windows.
  OPENAI     Codex writes `rate_limits` (used percent, reset time) into its own session files under ~/.codex.
             They are as old as the last Codex session, so a record is only trusted for a window that has not
             reset yet: within a window usage only grows, which makes the recorded figure an upper bound on what
             is left. A window whose reset time has passed is reported as unknown.
  ANTHROPIC  Claude Code exposes nothing comparable outside its interactive screen. Reported as unknown.

A provider is called EXHAUSTED only on that sound evidence (0% left in a window that has not reset). Everything
else is a warning for the person, never a reason to skip a provider.
"""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

DOMAINS = ("OPENAI", "GOOGLE", "ANTHROPIC")
LOW_PCT_DEFAULT = 15
_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
CACHE_SEC = 120


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")


def _window(name: str, remaining: Optional[float], resets_epoch: Optional[float], now: float) -> Dict[str, Any]:
    future = bool(resets_epoch and resets_epoch > now)
    return {"name": name, "remaining_pct": None if remaining is None else max(0, min(100, int(round(remaining)))),
            "resets_at": _iso(resets_epoch) if future else None}


def _unknown(note: str) -> Dict[str, Any]:
    return {"known": False, "source": None, "windows": [], "as_of": None, "upper_bound": False, "note": note}


# ------------------------------------------------------------------ Antigravity

def parse_agy_usage(text: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """`agy usage` rows: "<group>\\t<Five Hour|Weekly> Limit Remaining\\t97%\\t<ISO reset>". The Gemini group is what
    the Director's default Antigravity calls draw on; other groups are kept under `other`."""
    now = time.time() if now is None else now
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split("\t")]
        if len(parts) < 3 or not parts[2].endswith("%"):
            continue
        try:
            pct = float(parts[2].rstrip("%"))
        except ValueError:
            continue
        label = parts[1].lower()
        name = "5h" if "five hour" in label else "week" if "week" in label else None
        if not name:
            continue
        epoch = None
        if len(parts) > 3:
            try:
                epoch = datetime.fromisoformat(parts[3].replace("Z", "+00:00")).timestamp()
            except ValueError:
                epoch = None
        groups.setdefault(parts[0], []).append(_window(name, pct, epoch, now))
    if not groups:
        return None
    main = next((g for g in groups if "gemini" in g.lower()), next(iter(groups)))
    return {"known": True, "source": "agy usage", "windows": groups[main], "as_of": _iso(now), "upper_bound": False,
            "note": main, "other": {g: w for g, w in groups.items() if g != main}}


def _google() -> Dict[str, Any]:
    from core.env_utils import antigravity_enabled, resolve_cli, run_capture, get_sanitized_env
    if not antigravity_enabled():
        return _unknown("Antigravity is disabled in config.yaml")
    exe = resolve_cli("agy")
    if not exe or not Path(exe).exists():
        return _unknown("agy CLI not found")
    try:
        res = run_capture([exe, "usage"], timeout=25, env=get_sanitized_env())
    except Exception as exc:
        return _unknown("agy usage failed: %s" % str(exc)[:120])
    parsed = parse_agy_usage(res.stdout or "")
    return parsed or _unknown("agy usage printed nothing readable")


# ------------------------------------------------------------------ Codex

def parse_codex_rate_limits(record: Dict[str, Any], as_of_epoch: float, now: Optional[float] = None) -> Dict[str, Any]:
    """One `rate_limits` object from a Codex session file. Figures are trusted only for windows still open."""
    now = time.time() if now is None else now
    windows = []
    for key in ("primary", "secondary"):
        part = record.get(key) or {}
        minutes = part.get("window_minutes")
        if minutes is None or part.get("used_percent") is None:
            continue
        name = "5h" if int(minutes) <= 360 else "week"
        resets = part.get("resets_at")
        if resets is None and part.get("resets_in_seconds") is not None:
            resets = as_of_epoch + float(part["resets_in_seconds"])
        if resets and float(resets) > now:
            windows.append(_window(name, 100 - float(part["used_percent"]), float(resets), now))
        else:
            windows.append(_window(name, None, None, now))        # that window has reset since: nothing known
    return {"known": any(w["remaining_pct"] is not None for w in windows), "source": "codex session file",
            "windows": windows, "as_of": _iso(as_of_epoch), "upper_bound": True,
            "note": "recorded by the last Codex session; real remaining quota can only be lower"}


def _latest_codex_record(home: Path, files: int = 6, tail_bytes: int = 600_000):
    sessions = home / "sessions"
    if not sessions.is_dir():
        return None
    found = []
    for root, _dirs, names in os.walk(str(sessions)):
        for name in names:
            if name.endswith(".jsonl"):
                path = os.path.join(root, name)
                try:
                    found.append((os.path.getmtime(path), path))
                except OSError:
                    pass
    best = None
    for _mtime, path in sorted(found, reverse=True)[:files]:
        try:
            with open(path, "rb") as handle:
                handle.seek(max(0, os.path.getsize(path) - tail_bytes))
                tail = handle.read().decode("utf-8", "ignore")
        except OSError:
            continue
        for line in reversed(tail.splitlines()):
            if '"rate_limits"' not in line:
                continue
            try:
                event = json.loads(line)
                payload = event.get("payload") or {}
                record = payload.get("rate_limits") or (payload.get("info") or {}).get("rate_limits")
                stamp = datetime.fromisoformat(str(event.get("timestamp")).replace("Z", "+00:00")).timestamp()
            except (ValueError, TypeError, AttributeError):
                continue
            if isinstance(record, dict) and (best is None or stamp > best[0]):
                best = (stamp, record)
            break
    return best


def _openai() -> Dict[str, Any]:
    home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    try:
        latest = _latest_codex_record(home)
    except Exception as exc:
        return _unknown("could not read Codex session files: %s" % str(exc)[:120])
    if not latest:
        return _unknown("no Codex session has recorded its limits on this PC yet")
    return parse_codex_rate_limits(latest[1], latest[0])


# ------------------------------------------------------------------ public

def snapshot(force: bool = False) -> Dict[str, Dict[str, Any]]:
    """{domain: {known, source, windows:[{name, remaining_pct, resets_at}], as_of, upper_bound, note}}. Cached
    for two minutes; never raises. Unit tests get "unknown" for everything unless they call the parsers."""
    if os.environ.get("DIRECTOR_TESTING") == "1":
        return {d: _unknown("not looked up in tests") for d in DOMAINS}
    if not force and _CACHE["data"] is not None and time.time() - _CACHE["at"] < CACHE_SEC:
        return _CACHE["data"]
    data: Dict[str, Dict[str, Any]] = {}
    for domain, reader in (("OPENAI", _openai), ("GOOGLE", _google)):
        try:
            data[domain] = reader()
        except Exception as exc:
            data[domain] = _unknown(str(exc)[:160])
    data["ANTHROPIC"] = _unknown("Claude Code does not publish remaining quota outside its interactive screen")
    _CACHE.update(at=time.time(), data=data)
    return data


_REFRESHING = {"on": False}


def cached(max_age: float = 600.0) -> Optional[Dict[str, Dict[str, Any]]]:
    """For screens that poll: the last snapshot right away (None before the first one), refreshed in the
    background when older than max_age, so a slow `agy usage` never holds up a page."""
    if os.environ.get("DIRECTOR_TESTING") == "1":
        return snapshot()
    if (_CACHE["data"] is None or time.time() - _CACHE["at"] > max_age) and not _REFRESHING["on"]:
        import threading
        _REFRESHING["on"] = True

        def work():
            try:
                snapshot(force=True)
            finally:
                _REFRESHING["on"] = False
        threading.Thread(target=work, name="quota-refresh", daemon=True).start()
    return _CACHE["data"]


def view(low_pct: int = LOW_PCT_DEFAULT) -> Dict[str, Dict[str, Any]]:
    """{domain: {level, text, as_of, upper_bound}} for the console; {} until the first lookup has finished."""
    data = cached() or {}
    return {domain: {"level": assess(entry, low_pct)["level"], "text": describe(domain, entry, low_pct),
                     "as_of": entry.get("as_of"), "upper_bound": bool(entry.get("upper_bound")),
                     "windows": entry.get("windows") or []} for domain, entry in data.items()}


_DOMAIN_TO_KEY = {"ANTHROPIC": "claude", "OPENAI": "openai", "GOOGLE": "antigravity"}


def dashboard_summary(low_pct: int = LOW_PCT_DEFAULT, force: bool = False) -> Dict[str, Any]:
    """Structured per-agent subscription quota summary for the dashboard UI."""
    data = (snapshot(force=True) if force else cached()) or {}
    items: List[Dict[str, Any]] = []
    for domain in ("ANTHROPIC", "GOOGLE", "OPENAI"):
        entry = data.get(domain) or _unknown("조회 중")
        verdict = assess(entry, low_pct)
        win = verdict.get("window")
        windows_out = []
        for w in entry.get("windows") or []:
            windows_out.append({
                "name": w.get("name"),
                "label": _WINDOW_KO.get(w.get("name"), w.get("name")),
                "remaining_pct": w.get("remaining_pct"),
                "resets_at": w.get("resets_at"),
                "resets_local": _local(w.get("resets_at")) if w.get("resets_at") else "",
            })
        items.append({
            "domain": domain,
            "provider": _DOMAIN_TO_KEY[domain],
            "name": _NAMES.get(domain, domain),
            "level": verdict["level"],
            "remaining_pct": win["remaining_pct"] if win else None,
            "text": describe(domain, entry, low_pct),
            "upper_bound": bool(entry.get("upper_bound")),
            "as_of": entry.get("as_of"),
            "note": entry.get("note") or "",
            "windows": windows_out,
        })
    return {"ok": True, "low_pct": low_pct, "ready": bool(data), "items": items}


def assess(entry: Dict[str, Any], low_pct: int = LOW_PCT_DEFAULT) -> Dict[str, Any]:
    """level: ok | low | exhausted | unknown, with the tightest window."""
    known = [w for w in entry.get("windows") or [] if w.get("remaining_pct") is not None]
    if not entry.get("known") or not known:
        return {"level": "unknown", "window": None}
    tightest = min(known, key=lambda w: w["remaining_pct"])
    if tightest["remaining_pct"] <= 0 and tightest.get("resets_at"):
        return {"level": "exhausted", "window": tightest}
    if tightest["remaining_pct"] <= low_pct:
        return {"level": "low", "window": tightest}
    return {"level": "ok", "window": tightest}


_NAMES = {"OPENAI": "Codex", "GOOGLE": "Antigravity", "ANTHROPIC": "Claude"}
_WINDOW_KO = {"5h": "5시간 한도", "week": "주간 한도"}


def _local(iso_utc: Optional[str]) -> str:
    if not iso_utc:
        return ""
    stamp = datetime.fromisoformat(iso_utc).replace(tzinfo=timezone.utc).astimezone()
    return stamp.strftime("%m/%d %H:%M")


def describe(domain: str, entry: Dict[str, Any], low_pct: int = LOW_PCT_DEFAULT) -> str:
    """One Korean line for the console and mission notices."""
    verdict = assess(entry, low_pct)
    if verdict["level"] == "unknown":
        return "%s 한도: 알 수 없음" % _NAMES.get(domain, domain)
    parts = []
    for w in entry["windows"]:
        if w["remaining_pct"] is None:
            continue
        parts.append("%s %s%d%% 남음%s" % (_WINDOW_KO.get(w["name"], w["name"]), "최대 " if entry.get("upper_bound") else "",
                                          w["remaining_pct"], " (%s 초기화)" % _local(w["resets_at"]) if w.get("resets_at") else ""))
    return "%s %s" % (_NAMES.get(domain, domain), ", ".join(parts))


def preflight(domains: List[str], pm: Any = None, notify: Any = None, low_pct: int = LOW_PCT_DEFAULT) -> Dict[str, Any]:
    """Before a mission: warn about low quota and take a provider with provably nothing left out of rotation, so
    its role fails over without a wasted call. Returns {domain: level}. Never raises."""
    levels: Dict[str, Any] = {}
    try:
        snap = snapshot()
        for domain in dict.fromkeys(d.upper() for d in domains):
            entry = snap.get(domain) or _unknown("")
            verdict = assess(entry, low_pct)
            levels[domain] = verdict["level"]
            window = verdict["window"]
            if verdict["level"] == "exhausted":
                if pm is not None:
                    from core.provider_manager import ProviderStatus
                    pm.set_status(domain, ProviderStatus.QUOTA_EXHAUSTED,
                                  "QUOTA precheck: %s window has 0%% left, resets %s" % (window["name"], window["resets_at"]))
                if notify:
                    notify("[한도 확인] %s의 %s가 모두 소진됐습니다. %s에 초기화됩니다. 이 AI는 건너뛰고 다른 AI가 대신합니다."
                           % (_NAMES.get(domain, domain), _WINDOW_KO.get(window["name"], window["name"]), _local(window["resets_at"])))
            elif verdict["level"] == "low" and notify:
                notify("[한도 확인] %s. 미션 도중 한도가 끝날 수 있습니다." % describe(domain, entry, low_pct))
    except Exception:
        pass
    return levels


def settings(config: Optional[dict]) -> Dict[str, Any]:
    """config `quota: {precheck: true, low_pct: 15}`; both optional."""
    raw = (config or {}).get("quota") or {}
    try:
        low = max(0, min(100, int(raw.get("low_pct", LOW_PCT_DEFAULT))))
    except (TypeError, ValueError):
        low = LOW_PCT_DEFAULT
    return {"precheck": raw.get("precheck", True) is not False, "low_pct": low}


_ROLE_DOMAIN = {"openai": "OPENAI", "codex": "OPENAI", "claude": "ANTHROPIC", "anthropic": "ANTHROPIC",
                "antigravity": "GOOGLE", "google": "GOOGLE"}


def role_domains(config: Optional[dict]) -> List[str]:
    """The subscription providers the configured HEAD, BUILDER and REVIEWER run on.
    Roles explicitly routed through cc-switch third-party providers are excluded from subscription precheck."""
    from core import model_settings

    found: List[str] = []
    for role in ("head", "builder", "reviewer"):
        if model_settings.uses_cc_switch(role):
            continue
        provider = str(((config or {}).get(role) or {}).get("provider") or "").lower()
        domain = _ROLE_DOMAIN.get(provider)
        if domain and domain not in found:
            found.append(domain)
    return found


def preflight_for(config: Optional[dict], notify: Any = None) -> Dict[str, Any]:
    """preflight for the providers of this config. Touches the provider table only when something is exhausted.
    Never raises."""
    try:
        opts = settings(config)
        domains = role_domains(config)
        if not opts["precheck"] or not domains:
            return {}
        levels = preflight(domains, None, None, opts["low_pct"])
        if any(level in ("exhausted", "low") for level in levels.values()):
            pm = None
            if "exhausted" in levels.values():
                from core.provider_manager import ProviderManager
                pm = ProviderManager(timeouts=(config or {}).get("timeouts"))
            preflight(domains, pm, notify, opts["low_pct"])
        return levels
    except Exception:
        return {}
