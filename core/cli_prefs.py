"""Per-role model and reasoning effort for the official CLIs (config.yaml `models:`).

Without this every role ran on whatever the CLI account defaulted to, so the HEAD's verdict on a finished
milestone - the largest token consumer in measured missions - cost as much as planning or building. The flags
are added at the one choke point every AI CLI call passes through (ProcessTreeRunner.run), keyed by the role and
stage the caller already put in the usage context.

    models:
      head:                       # role: head | head_decision | builder | reviewer
        claude: {model: "", effort: ""}        # provider: claude | openai | antigravity
      head_decision:              # HEAD while judging a finished milestone; falls back to `head`
        claude: {effort: low}

Empty or missing means "the CLI's own default" - exactly the behaviour before this module existed. A value the
CLI rejects is dropped for the rest of the process after the first failed call, so a typo costs one call, not
one per milestone.
"""
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("director")

PROVIDER_KEYS = {"ANTHROPIC": ("claude", "anthropic"), "OPENAI": ("openai", "codex"),
                 "GOOGLE": ("antigravity", "google")}
EFFORTS = {"ANTHROPIC": ("low", "medium", "high", "xhigh", "max"),
           "OPENAI": ("minimal", "low", "medium", "high", "xhigh"),
           "GOOGLE": ("low", "medium", "high", "xhigh", "max")}
_SAFE_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-\[\]/]{0,99}$")
_MODEL_ERROR = re.compile(
    r"(model|effort|reasoning)[^\n]{0,120}(not found|not supported|unsupported|unknown|invalid|does not exist|"
    r"not available|unavailable|no access|not allowed)|"
    r"(invalid|unknown|unsupported|unrecognized)[^\n]{0,60}(model|effort|reasoning)", re.I)

_override: Optional[Dict[str, Any]] = None       # set by configure(); tests and callers with their own config
_rejected: set = set()                           # (provider, model, effort) the CLI refused in this process


def configure(models: Optional[Dict[str, Any]]) -> None:
    """Use this `models:` mapping instead of config.yaml (None goes back to config.yaml)."""
    global _override
    _override = models
    _rejected.clear()


def _models() -> Dict[str, Any]:
    if _override is not None:
        return _override
    if os.environ.get("DIRECTOR_TESTING") == "1":
        return {}                                # stub CLIs in the test-suite never see the developer's own choices
    from core.env_utils import root_config
    return root_config().get("models") or {}


def _role_keys(role: Optional[str], stage: Optional[str]) -> List[str]:
    role = str(role or "").lower()
    if role == "head" and str(getattr(stage, "value", stage) or "").upper() == "DECIDING":
        return ["head_decision", "head"]
    return [role] if role else []


def choice(provider: str, role: Optional[str], stage: Optional[str] = None) -> Tuple[str, str]:
    """(model, effort) for this call; "" where nothing valid is configured."""
    models = _models()
    if not isinstance(models, dict):
        return "", ""
    model = effort = ""
    for key in _role_keys(role, stage):
        per_provider = models.get(key)
        if not isinstance(per_provider, dict):
            continue
        entry = next((per_provider[name] for name in PROVIDER_KEYS.get(provider, ()) if isinstance(per_provider.get(name), dict)), {})
        model = model or str(entry.get("model") or "").strip()
        effort = effort or str(entry.get("effort") or "").strip().lower()
    if model and not _SAFE_MODEL.match(model):
        logger.warning("[cli_prefs] ignoring model name with unexpected characters for %s", provider)
        model = ""
    if effort and effort not in EFFORTS.get(provider, ()):
        logger.warning("[cli_prefs] ignoring effort %r for %s (allowed: %s)", effort, provider, ", ".join(EFFORTS.get(provider, ())))
        effort = ""
    if (provider, model, effort) in _rejected:
        return "", ""
    return model, effort


def _flags(provider: str, model: str, effort: str) -> List[str]:
    flags: List[str] = []
    if provider == "OPENAI":
        if model:
            flags += ["-m", model]
        if effort:
            flags += ["-c", 'model_reasoning_effort="%s"' % effort]
    else:                                        # claude and agy share the spelling
        if model:
            flags += ["--model", model]
        if effort:
            flags += ["--effort", effort]
    return flags


def _is_work_call(provider: str, argv: List[str]) -> bool:
    """Only the invocations that do AI work - never `--version`, `models`, login or health probes."""
    rest = [str(a) for a in argv[1:]]
    if provider == "OPENAI":
        return bool(rest) and rest[0] == "exec"
    if provider == "ANTHROPIC":
        return "--print" in rest or "-p" in rest
    if provider == "GOOGLE":
        return "--input-format" in rest or "-p" in rest
    return False


def apply_exec(
    argv: List[str],
    env: Optional[Dict[str, str]] = None,
    *,
    db_path: Optional[Path] = None,
) -> Tuple[List[str], Optional[Dict[str, str]]]:
    """Return (argv, env) with per-role channel (official vs cc-switch), model, and effort applied.

    - Official subscription (default): strips any third-party/billing env vars and, for Claude,
      clears lingering ~/.claude/settings.json env keys via `--settings` so subscription login is guaranteed.
    - cc-switch third-party: only when explicitly selected in `model_settings`, reads secrets live
      from ~/.cc-switch/cc-switch.db (mode=ro) and injects them into this child process memory only.
    """
    try:
        from core import cc_switch, model_settings, usage
        from core.env_utils import get_sanitized_env

        provider = usage.provider_of(argv[0] if argv else "")
        if not provider or not _is_work_call(provider, argv):
            return argv, env

        ctx = usage.context()
        role = ctx.get("role")
        stage = ctx.get("stage")
        stored = model_settings.for_role(role, stage)
        cfg_model, cfg_effort = choice(provider, role, stage)

        source = (stored.get("source") if stored else "official") or "official"
        provider_id = (stored.get("providerId") if stored else "") or ""
        model = (stored.get("model") if stored else "") or cfg_model
        effort = (stored.get("effort") if stored else "") or cfg_effort

        if model and not _SAFE_MODEL.match(model):
            logger.warning("[cli_prefs] ignoring model name with unexpected characters for %s", provider)
            model = ""
        if effort and effort not in EFFORTS.get(provider, ()):
            logger.warning("[cli_prefs] ignoring effort %r for %s (allowed: %s)", effort, provider, ", ".join(EFFORTS.get(provider, ())))
            effort = ""
        if (provider, model, effort) in _rejected:
            model, effort = "", ""

        caller_set_flags = any(str(a) in ("--model", "-m", "--effort") for a in argv[1:])

        # ---- Branch 1: explicit cc-switch third-party provider ----
        if source == "cc-switch" and provider_id:
            prov = cc_switch.find_provider(provider, provider_id, include_secrets=True, db_path=db_path)
            if prov is None:
                logger.warning("[cli_prefs] cc-switch provider %r not found for %s; falling back to official", provider_id, provider)
            else:
                child_env = dict(env) if env is not None else get_sanitized_env()
                if provider == "ANTHROPIC":
                    env_map = dict(prov.get("env") or {})
                    if model:
                        env_map["ANTHROPIC_MODEL"] = model
                    for k in cc_switch.CLAUDE_STRIP_ENV_KEYS:
                        child_env.pop(k, None)
                    child_env.update(env_map)
                    new_argv = list(argv)
                    if "--settings" not in new_argv[1:]:
                        new_argv.extend(["--settings", json.dumps({"env": env_map}, ensure_ascii=False)])
                    if not caller_set_flags:
                        new_argv.extend(_flags(provider, model, effort))
                    return new_argv, child_env

                if provider == "OPENAI":
                    effective_model = model or (prov.get("models") or [""])[0]
                    base_url = prov.get("baseUrl") or ""
                    wire_api = prov.get("wireApi") or ""
                    api_key = prov.get("apiKey") or ""
                    extra: List[str] = []
                    if base_url:
                        extra += ["-c", 'model_provider="cc_switch"']
                        extra += ["-c", f"model_providers.cc_switch.name={json.dumps(prov['name'])}"]
                        extra += ["-c", f"model_providers.cc_switch.base_url={json.dumps(base_url)}"]
                        if wire_api:
                            extra += ["-c", f"model_providers.cc_switch.wire_api={json.dumps(wire_api)}"]
                        if api_key:
                            extra += ["-c", 'model_providers.cc_switch.env_key="OPENAI_API_KEY"']
                    if not caller_set_flags:
                        extra += _flags(provider, effective_model, effort)
                    if api_key:
                        child_env["OPENAI_API_KEY"] = api_key
                    new_argv = [argv[0], argv[1], *extra, *argv[2:]] if extra else list(argv)
                    return new_argv, child_env

                if provider == "GOOGLE":
                    env_map = dict(prov.get("env") or {})
                    if env_map:
                        child_env.update(env_map)
                    effective_model = model or (prov.get("models") or [""])[0]
                    new_argv = list(argv)
                    if not caller_set_flags:
                        new_argv.extend(_flags(provider, effective_model, effort))
                    return new_argv, child_env

        # ---- Branch 2: official subscription (default) ----
        new_argv = list(argv)
        child_env = env
        enforce_official_claude = (
            provider == "ANTHROPIC"
            and "--settings" not in new_argv[1:]
            and (stored is not None or os.environ.get("DIRECTOR_TESTING") != "1")
        )
        if enforce_official_claude:
            child_env = dict(env) if env is not None else get_sanitized_env()
            empty_overrides: Dict[str, str] = {}
            for k in cc_switch.CLAUDE_STRIP_ENV_KEYS:
                child_env.pop(k, None)
                empty_overrides[k] = ""
            new_argv.extend(["--settings", json.dumps({"env": empty_overrides})])

        if not caller_set_flags:
            flags = _flags(provider, model, effort)
            if flags:
                if provider == "OPENAI":
                    new_argv = [new_argv[0], new_argv[1], *flags, *new_argv[2:]]
                else:
                    new_argv = [*new_argv, *flags]
        return new_argv, child_env
    except Exception as exc:
        logger.warning("[cli_prefs] not applied: %s", exc)
        return argv, env


def apply(argv: List[str]) -> List[str]:
    """argv with the configured model/effort flags for the current role, or argv unchanged."""
    new_argv, _ = apply_exec(argv, None)
    return new_argv


def describe(argv: List[str]) -> Optional[str]:
    """"model/effort" as passed on this command line, for the ledger; None when the CLI default was used."""
    args = [str(a) for a in argv]
    model = effort = ""
    for i, arg in enumerate(args[:-1]):
        if arg in ("--model", "-m"):
            model = args[i + 1]
        elif arg == "--effort":
            effort = args[i + 1]
        elif arg == "-c" and args[i + 1].startswith("model_reasoning_effort="):
            effort = args[i + 1].split("=", 1)[1].strip('"')
    if not model and not effort:
        return None
    return "%s/%s" % (model or "default", effort or "default")


def note_result(argv: List[str], exit_code: Optional[int], stdout: Optional[str], stderr: Optional[str]) -> None:
    """After a call: when the CLI refused the configured model or effort, stop passing it in this process."""
    try:
        if not exit_code or describe(argv) is None:
            return
        text = ((stderr or "")[-4000:] + "\n" + (stdout or "")[-4000:])
        if not _MODEL_ERROR.search(text):
            return
        from core import usage
        provider = usage.provider_of(argv[0])
        model, effort = (describe(argv) or "/").split("/", 1)
        key = (provider, "" if model == "default" else model, "" if effort == "default" else effort)
        if key not in _rejected:
            _rejected.add(key)
            logger.warning("[cli_prefs] %s refused model=%s effort=%s; falling back to the CLI default for this "
                           "process. Fix `models:` in config.yaml.", provider, model, effort)
    except Exception:
        pass
