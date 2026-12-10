"""Validated, atomic next-run role preferences (separate from base YAML)."""
import json
import os
import threading
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / 'data' / 'role_settings.json'
LOCK = threading.Lock()
ALIASES = {'codex': 'openai', 'openai': 'openai', 'claude': 'claude',
           'anthropic': 'claude', 'google': 'antigravity', 'antigravity': 'antigravity',
           'agy': 'antigravity'}
DOMAINS = {'openai': 'OPENAI', 'claude': 'ANTHROPIC', 'antigravity': 'GOOGLE'}

def validate(roles, allow_duplicates=False):
    if not isinstance(roles, dict) or set(roles) != {'head', 'builder', 'reviewer'}:
        raise ValueError('HEAD, BUILDER, REVIEWER 세 역할을 모두 지정해야 합니다.')
    normalized = {}
    for role, raw in roles.items():
        canon = ALIASES.get(str(raw or '').strip().lower(), '')
        if canon not in DOMAINS:
            raise ValueError('지원하지 않는 AI 공급자입니다.')
        normalized[role] = canon
    if not allow_duplicates and len(set(normalized.values())) != 3:
        raise ValueError('세 역할에는 서로 다른 AI를 지정해야 합니다.')
    return normalized

def apply(config):
    if PATH.exists():
        roles = validate(json.loads(PATH.read_text(encoding='utf-8')), allow_duplicates=True)
        for role, provider in roles.items():
            config.setdefault(role, {}).update(provider=provider, executable=None, model='cli-default')
        config['builder']['mode'] = 'proposal'
        config['manual_roles'] = True
    return config

def current(config):
    return {role: ALIASES[config[role]['provider'].lower()] for role in ('head', 'builder', 'reviewer')}

def save(roles, allow_duplicates=False):
    roles = validate(roles, allow_duplicates=allow_duplicates)
    with LOCK:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = PATH.with_suffix('.tmp')
        temp.write_text(json.dumps(roles, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, PATH)
    return roles
