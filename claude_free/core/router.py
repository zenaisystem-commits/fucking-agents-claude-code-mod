"""One short-lived authenticated loopback gateway for Claude Code. Python 3.8+.
No external libraries. Upstream responses are buffered before SSE framing so a
provider failure cannot result in replaying a partially emitted tool call.
"""
import collections
import contextlib
import email.utils
import fcntl
import hashlib
import hmac
import http.client
from itertools import groupby
import json
import math
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from claude_free.core import context_optimizer as context
from claude_free.adapters import openai_adapter
from claude_free.core import review
from claude_free.core import toolrepair

VERSION = '8.1.0'
MODEL = 'openrouter/free'  # stable virtual model for existing Claude sessions
MAX_BODY = 24 * 1024 * 1024
MAX_OUTPUT_TOKENS = 16384
UPSTREAM_TIMEOUT = 100
LOCAL_SOCKET_TIMEOUT = 20
OPENROUTER_URL = 'https://openrouter.ai/api/v1/messages'
GROK_URL = 'https://api.x.ai/v1/responses'
GROQ_URL = 'https://api.groq.com/openai/v1/chat/completions'
OLLAMA_DEFAULT_URL = 'http://127.0.0.1:11434/v1/chat/completions'
GEMINI_URL = 'https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent'

DEFAULTS = {
    'openrouter': {'model': MODEL, 'rpm': 16, 'rpd': 40, 'tpm': 0},
    'gemini': {'model': 'gemini-3.5-flash-lite', 'rpm': 4, 'rpd': 16, 'tpm': 0},
    'groq': {'model': 'llama-3.3-70b-versatile', 'rpm': 15, 'rpd': 200, 'tpm': 0},
    'ollama': {'model': 'qwen2.5-coder:14b', 'rpm': 30, 'rpd': 500, 'tpm': 0, 'base_url': OLLAMA_DEFAULT_URL},
    'grok': {'model': 'grok-4.7', 'rpm': 3, 'rpd': 12, 'tpm': 0},
}
KEYS = {
    'openrouter': 'OPENROUTER_API_KEY',
    'gemini': 'GEMINI_API_KEY',
    'groq': 'GROQ_API_KEY',
    'grok': 'XAI_API_KEY',
}
GEMINI_MODELS = {'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite', 'gemini-2.5-flash-lite'}
GEMINI_MODEL_MIGRATIONS = {'gemini-2.5-flash': 'gemini-3.5-flash-lite'}
GROQ_MODELS = {
    'llama-3.3-70b-versatile',
    'qwen/qwen3-32b',
    'openai/gpt-oss-120b',
    'openai/gpt-oss-20b',
    'moonshotai/kimi-k2-instruct',
}
OLLAMA_MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$')
STRATEGIES = ('balanced', 'speed', 'quality', 'local-first', 'free-only')

POLICY_CODES = {
    'content_filter', 'content_filtered', 'content_policy_violation', 'content_policy_error',
    'moderation_blocked', 'refusal', 'safety', 'safety_error', 'unsafe_content',
}
GEMINI_POLICY_FINISHES = {
    'SAFETY', 'RECITATION', 'BLOCKLIST', 'PROHIBITED_CONTENT', 'SPII',
    'IMAGE_SAFETY', 'IMAGE_PROHIBITED_CONTENT', 'IMAGE_RECITATION', 'MODEL_ARMOR',
}


class Failure(Exception):
    def __init__(self, status, message, retry_after=0):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


class Unsupported(Failure):
    def __init__(self, message):
        super().__init__(400, message)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def retry_seconds(value, now=None):
    try:
        delay = int(value)
    except (ValueError, TypeError):
        try:
            delay = math.ceil(email.utils.parsedate_to_datetime(value).timestamp() - (time.time() if now is None else now))
        except (ValueError, TypeError, AttributeError, OverflowError):
            return 0
    return min(86400, max(0, delay))


def policy_code(value):
    return isinstance(value, str) and value.lower() in POLICY_CODES


def upstream_error(error, status=502, retry=0):
    if isinstance(error, dict):
        if any(policy_code(error.get(field)) for field in ('code', 'type', 'status', 'reason')):
            return Failure(422, 'Anfrage vom Anbieter aus Inhaltsgründen abgelehnt')
        metadata = error.get('metadata')
        if isinstance(metadata, dict) and ('flagged_input' in metadata or 'reasons' in metadata):
            return Failure(422, 'Anfrage durch Anbietermoderation blockiert')
        code = error.get('code')
        if status == 502 and type(code) is int and code in (401, 402, 403, 404, 422, 429, 503):
            status = code
    return Failure(status, 'HTTP {}'.format(status), retry)


def wire(url, key, payload, gemini=False, local=False, timeout=UPSTREAM_TIMEOUT):
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json',
               'User-Agent': 'claude-free/' + VERSION}
    if gemini:
        headers['x-goog-api-key'] = key
    elif key:
        headers['Authorization'] = 'Bearer ' + key
        if url == OPENROUTER_URL:
            headers['anthropic-version'] = '2023-06-01'
    elif not local:
        raise Failure(401, 'API-Schlüssel fehlt')
    data = payload if isinstance(payload, bytes) else context.encoded(payload)
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=timeout) as response:
            data = response.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                raise Failure(502, 'Upstream-Antwort zu groß')
            value = context.decoded(data)
            if not isinstance(value, dict):
                raise Failure(502, 'Ungültige Upstream-Antwort')
            if value.get('error'):
                failure = upstream_error(value['error'])
                if url == OPENROUTER_URL and failure.status == 403:
                    raise Failure(422, 'OpenRouter hat die Anfrage blockiert (HTTP 403)')
                raise failure
            return value
    except urllib.error.HTTPError as exc:
        with exc:
            retry = retry_seconds(exc.headers.get('Retry-After') if exc.headers else None)
            # The Messages API uses the same 403 envelope for guardrails and permissions.
            # Keep any 403 on this path local to the provider that decided it.
            if url == OPENROUTER_URL and exc.code == 403:
                raise Failure(422, 'OpenRouter hat die Anfrage blockiert (HTTP 403)') from None
            error = None
            if exc.code in (400, 403, 422):
                try:
                    value = context.decoded(exc.read(32768))
                    if isinstance(value, dict):
                        error = value.get('error')
                except (OSError, ValueError, http.client.HTTPException, RecursionError):
                    pass
            raise upstream_error(error, exc.code, retry) from None
    except (OSError, ValueError, http.client.HTTPException, RecursionError):
        raise Failure(502, 'Netzwerk-/JSON-Fehler') from None


def valid_key(name, value):
    if not isinstance(value, str):
        return False
    if name == 'openrouter':
        pattern = r'sk-or-[A-Za-z0-9_-]+'
    elif name == 'groq':
        pattern = r'gsk_[A-Za-z0-9_-]+'
    else:
        pattern = r'[!-~]+'
    return re.fullmatch(pattern, value) is not None


def gemini_model(value):
    if not isinstance(value, str):
        raise Failure(400, 'Ungültiger Gemini-Modellname')
    return GEMINI_MODEL_MIGRATIONS.get(value, value)


def valid_ollama_model(value):
    return isinstance(value, str) and OLLAMA_MODEL_RE.fullmatch(value) is not None


def active(config):
    """Explicit billing opt-in for each direct provider; never trust model aliases."""
    result = {}
    routing = config.get('routing', {})
    if not isinstance(routing, dict):
        raise Failure(400, 'Ungültige Router-Konfiguration')
    for name, defaults in DEFAULTS.items():
        if name == 'ollama':
            if config.get('ollama_enabled') is not True:
                continue
            key = ''
        else:
            key = config.get(KEYS[name])
            if not valid_key(name, key):
                continue
            if name == 'gemini' and config.get('gemini_free_project_confirmed') is not True:
                continue
            if name == 'groq' and config.get('groq_free_tier_confirmed') is not True:
                continue
            if name == 'grok' and config.get('grok_credit_opt_in') is not True:
                continue
        settings = routing.get(name, {})
        if not isinstance(settings, dict):
            raise Failure(400, 'Ungültige Router-Konfiguration')
        p = dict(defaults, **{k: v for k, v in settings.items() if k in defaults}, key=key)
        if name == 'openrouter' and p['model'] != MODEL:
            raise Failure(400, 'OpenRouter erlaubt ausschließlich openrouter/free')
        if name == 'gemini':
            p['model'] = gemini_model(p['model'])
            if p['model'] not in GEMINI_MODELS:
                raise Failure(400, 'Gemini-Modell nicht in Gratis-Allowlist')
        if name == 'groq' and p['model'] not in GROQ_MODELS:
            raise Failure(400, 'Groq-Modell nicht in Gratis-Allowlist')
        if name == 'ollama':
            if not valid_ollama_model(p['model']):
                raise Failure(400, 'Ungültiger Ollama-Modellname')
            if not openai_adapter.valid_loopback_url(p.get('base_url', '')):
                raise Failure(400, 'Ollama-Endpunkt muss lokal auf Loopback liegen (127.0.0.1/localhost)')
        if name == 'grok' and p['model'] != DEFAULTS['grok']['model']:
            raise Failure(400, 'Grok-Modell nicht freigegeben')
        for field in ('rpm', 'rpd'):
            if type(p[field]) is not int or not 1 <= p[field] <= 100000:
                raise Failure(400, 'Ungültiges lokales Anfragelimit')
        if type(p['tpm']) is not int or not 0 <= p['tpm'] <= 10000000:
            raise Failure(400, 'Ungültiges lokales Tokenlimit')
        result[name] = p
    return result


# Fixed buckets and bounded history; never persist prompts, keys, or tool contents.
TASKS = ('implementation', 'analysis', 'review')
PHASES = ('plain', 'tools', 'continuation')
BUCKETS = tuple(task + ':' + phase for task in TASKS for phase in PHASES)
WINDOW = 14 * 86400
SAMPLE_LIMIT = 48
OUTCOMES = ('ok', 'tool', 'truncated', 'error')


def samples(state, model, bucket, now):
    """Optional telemetry must never prevent quota enforcement on legacy data."""
    metrics = state.get('performance', {})
    by_model = metrics.get(model, {}) if isinstance(metrics, dict) else {}
    rows = by_model.get(bucket, []) if isinstance(by_model, dict) else []
    if not isinstance(rows, list):
        return []
    return [v for v in rows[-SAMPLE_LIMIT:] if isinstance(v, list) and len(v) == 3
            and type(v[0]) in (int, float) and now - WINDOW < v[0] <= now
            and v[1] in OUTCOMES and type(v[2]) in (int, float)
            and 0 <= v[2] <= 600]


def summarize(rows):
    counts = collections.Counter(v[1] for v in rows)
    successful = [v[2] for v in rows if v[1] in ('ok', 'tool')]
    return {'samples': len(rows), 'validated_responses': len(successful),
            'tool_responses': counts['tool'], 'truncated': counts['truncated'],
            'technical_errors': counts['error'],
            'mean_success_seconds': round(sum(successful) / len(successful), 3) if successful else None}


def adaptive_bonus(rows):
    """Bounded operational signal, not a semantic quality score."""
    stats = summarize(rows)
    good, bad = stats['validated_responses'], stats['technical_errors']
    if good + bad < 4:
        return 0.0
    # Beta prior shrinks tiny samples toward neutral; truncation is not a failure.
    reliability = (good + 3) / (good + bad + 4)
    latency = stats['mean_success_seconds']
    speed = 0 if latency is None else 0.025 * (1 - min(latency, 60) / 30)
    return max(-0.15, min(0.15, 0.24 * (reliability - 0.75) + speed))


def _model_allowed_for_perf(model, extra_allowed=None):
    allowed = {MODEL, DEFAULTS['grok']['model']} | GEMINI_MODELS | GROQ_MODELS
    if extra_allowed:
        allowed |= set(extra_allowed)
    return model in allowed or (isinstance(model, str) and model.startswith('ollama:') and valid_ollama_model(model[7:]))


def record_performance(state, model, bucket, now, result, elapsed, extra_allowed=None):
    if bucket not in BUCKETS or result not in OUTCOMES:
        return
    if not isinstance(state.get('performance'), dict):
        state['performance'] = {}
    metrics = state['performance']
    for old in list(metrics):
        if not _model_allowed_for_perf(old, extra_allowed):
            del metrics[old]
    if not _model_allowed_for_perf(model, extra_allowed):
        return
    if not isinstance(metrics.get(model), dict):
        metrics[model] = {}
    data = metrics[model]
    for key in list(data):
        if key not in BUCKETS:
            del data[key]
            continue
        data[key] = samples(state, model, key, now)
        if not data[key]:
            del data[key]
    data[bucket] = (samples(state, model, bucket, now) + [[now, result, round(max(0, min(600, elapsed)), 3)]])[-SAMPLE_LIMIT:]


def perf_model_key(provider_name, model):
    return ('ollama:' + model) if provider_name == 'ollama' else model


def quota_time(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('Invalid quota timestamp')
    return value


def quota_rows(rows, cutoff, count_fields, allow_ticket=False):
    if not isinstance(rows, list):
        raise ValueError('Invalid quota records')
    lengths = (1 + count_fields, 2 + count_fields) if allow_ticket else (1 + count_fields,)
    active_rows = []
    for row in rows:
        if not isinstance(row, list) or len(row) not in lengths:
            raise ValueError('Invalid quota record')
        if any(type(n) is not int or n < 0 for n in row[1:1 + count_fields]):
            raise ValueError('Invalid quota counts')
        if len(row) == 2 + count_fields and not isinstance(row[-1], str):
            raise ValueError('Invalid reservation ticket')
        if quota_time(row[0]) > cutoff:
            active_rows.append(row)
    return active_rows


def _strategy_adjustment(strategy, name, preferred):
    """Return (priority_tier, score_bias) for the active routing strategy."""
    if strategy == 'local-first':
        return (-1 if name == 'ollama' else 0, 0.0)
    if strategy == 'speed':
        bias = {'groq': 0.18, 'ollama': 0.10, 'gemini': 0.06}.get(name, 0.0)
        return (0, bias)
    if strategy == 'quality':
        bias = {'grok': 0.18, 'gemini': 0.10, 'groq': 0.05}.get(name, 0.0)
        return (0, bias)
    return (0, 0.12 if name == preferred else 0.0)


class Ledger:
    """Process-safe rolling quotas across sessions, including failed attempts."""
    def __init__(self, base, clock=time.time):
        self.base, self.clock = Path(base), clock
        self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.base / 'routing-usage.json'
        self.lock = self.base / 'routing-usage.lock'

    @contextlib.contextmanager
    def transaction(self):
        try:
            fd = os.open(str(self.lock), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            with os.fdopen(fd, 'r+') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                now = self.clock()
                state = self.load(now)
                yield state, now
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise Failure(500, 'Quota-Datei kann nicht sicher verarbeitet werden: ' + str(self.path)) from None

    def load(self, now):
        if self.path.is_symlink():
            raise Failure(500, 'Quota-Datei ist ein symbolischer Link')
        state = context.decoded(self.path.read_bytes()) if self.path.exists() else {}
        if not isinstance(state, dict):
            raise ValueError('Invalid quota state')
        for name in DEFAULTS:
            provider = state.setdefault(name, {'calls': [], 'cooldown': 0, 'failures': 0})
            if not isinstance(provider, dict) or not isinstance(provider.get('calls'), list):
                raise ValueError('Invalid provider quota')
            quota_time(provider['cooldown'])
            if type(provider['failures']) is not int or provider['failures'] < 0:
                raise ValueError('Invalid failure count')
            reviews = provider.get('review_calls', [])
            if not isinstance(reviews, list):
                raise ValueError('Invalid review quota')
            provider['calls'] = sorted(t for t in provider['calls'] if quota_time(t) > now - 86400)
            provider['review_calls'] = [t for t in reviews if quota_time(t) > now - 86400]
            provider['reservations'] = quota_rows(provider.get('reservations', []), now - 60, 1, allow_ticket=True)
            provider['usage'] = quota_rows(provider.get('usage', []), now - 86400, 2)
        return state

    def save(self, state):
        fd, temp = tempfile.mkstemp(dir=self.base)
        try:
            with os.fdopen(fd, 'wb') as file:
                file.write(context.encoded(state))
            os.replace(temp, self.path)
        finally:
            if os.path.exists(temp):
                os.unlink(temp)

    def reset_cooldowns(self, names=None):
        """Clear local backoff cooldowns without touching quota counters or usage history."""
        targets = set(names) if names else set(DEFAULTS)
        with self.transaction() as (state, now):
            cleared = []
            for name in sorted(targets):
                if name in state and (state[name]['cooldown'] > now or state[name]['failures'] > 0):
                    state[name]['cooldown'] = 0
                    state[name]['failures'] = 0
                    cleared.append(name)
            if cleared:
                self.save(state)
            return cleared

    def reserve(self, providers, excluded, affinity=None, forced=None, preferred=None, estimate=0,
                probe=False, bucket=None, secondary=False, strategy='balanced'):
        with self.transaction() as (state, now):
            options = []
            waits = []
            if secondary:
                reviews = [t for n in DEFAULTS for t in state[n]['review_calls']]
                if len(reviews) >= review.DAILY_LIMIT or any(t > now - review.MIN_INTERVAL for t in reviews):
                    return None, None, 0
            for name, p in providers.items():
                if name in excluded or (forced and name != forced):
                    continue
                amount = estimate[name] if isinstance(estimate, dict) else estimate
                s = state[name]
                calls = s['calls']
                recent = [t for t in calls if t > now - 60]
                minute = len(recent)
                wait = max(0, s['cooldown'] - now)
                # Reviews never consume the last half of the daily budget or last minute slot.
                if secondary and (len(calls) + 1 > p['rpd'] // 2 or minute + 1 >= p['rpm']):
                    continue
                if len(calls) >= p['rpd']:
                    wait = max(wait, calls[-p['rpd']] + 86400 - now)
                if minute >= p['rpm']:
                    wait = max(wait, recent[-p['rpm']] + 60 - now)
                tokens_used = sum(v[1] for v in s['reservations'])
                cap = p.get('tpm', 0)
                if cap and amount > cap:
                    continue  # waiting cannot make this request fit
                if cap and tokens_used + amount > cap:
                    remaining = tokens_used
                    for t, count, *_ in sorted(s['reservations'], key=lambda v: v[0]):
                        remaining -= count
                        if remaining + amount <= cap:
                            wait = max(wait, t + 60 - now)
                            break
                if wait > 0:
                    waits.append(math.ceil(wait))
                    continue
                pressure = max(len(calls) / p['rpd'], minute / p['rpm'], tokens_used / cap if cap else 0)
                model_key = perf_model_key(name, p['model'])
                bonus = adaptive_bonus(samples(s, model_key, bucket, now)) if bucket and not forced else 0
                tier, strat_bias = _strategy_adjustment(strategy, name, preferred)
                affinity_rank = 0 if name == affinity else 1
                score = (affinity_rank, tier, pressure - strat_bias - bonus, calls[-1] if calls else 0, name)
                options.append((score, name))
            if not options:
                return None, None, min(waits) if waits else 0
            if probe:
                return min(options)[1], None, 0
            name = min(options)[1]
            ticket = secrets.token_hex(12)
            state[name]['calls'].append(now)
            if secondary:
                state[name]['review_calls'].append(now)
            state[name]['reservations'].append([now, estimate[name] if isinstance(estimate, dict) else estimate, ticket])
            self.save(state)
            return name, ticket, 0

    def outcome(self, name, failure=None, usage=None, ticket=None, performance=None):
        if isinstance(failure, Unsupported) or (failure is not None and failure.status == 422):
            return
        with self.transaction() as (state, now):
            s = state[name]
            if performance is not None:
                record_performance(s, performance[0], performance[1], now, performance[2], performance[3])
            if failure is None:
                s['failures'] = 0
                if usage:
                    inp, out = usage.get('input_tokens', 0), usage.get('output_tokens', 0)
                    s['usage'].append([now, inp, out])
                    # Reconcile a unique reservation, never another concurrent request.
                    # Missing/zero usage is not proof of zero consumption.
                    if ticket and inp + out > 0:
                        for entry in s['reservations']:
                            if len(entry) == 3 and entry[2] == ticket:
                                entry[1] = inp + out
                                break
                        else:
                            s['reservations'].append([now, inp + out, ticket])
            else:
                s['failures'] += 1
                code = failure.status
                if code in (401, 402, 403, 404):
                    delay = 3600
                elif code == 429:
                    delay = min(1800, 60 * 2 ** min(5, s['failures'] - 1))
                elif code >= 500:
                    delay = min(300, 10 * 2 ** min(5, s['failures'] - 1))
                else:
                    delay = 30
                s['cooldown'] = max(s['cooldown'], now + max(delay, failure.retry_after))
            self.save(state)

    def status(self, providers):
        with self.transaction() as (state, now):
            result = {}
            for name, settings in providers.items():
                saved = state[name]
                model_key = perf_model_key(name, settings['model'])
                result[name] = {
                    'requests_24h': len(saved['calls']),
                    'review_requests_24h': len(saved['review_calls']),
                    'limit_24h': settings['rpd'],
                    'requests_60s': sum(t > now - 60 for t in saved['calls']),
                    'limit_60s': settings['rpm'],
                    'cooldown_seconds': max(0, math.ceil(saved['cooldown'] - now)),
                    'estimated_reserved_tokens_60s': sum(row[1] for row in saved['reservations']),
                    'limit_tokens_60s': settings.get('tpm', 0),
                    'reported_input_tokens_24h': sum(row[1] for row in saved['usage']),
                    'reported_output_tokens_24h': sum(row[2] for row in saved['usage']),
                    'performance_14d': {
                        bucket: dict(summarize(rows), routing_bonus=round(adaptive_bonus(rows), 4))
                        for bucket in BUCKETS
                        if (rows := samples(saved, model_key, bucket, now))
                    },
                }
            return result


def blocks(value):
    if isinstance(value, str):
        return [{'type': 'text', 'text': value}]
    if isinstance(value, list) and all(isinstance(x, dict) for x in value):
        return value
    raise Unsupported('Ungültiger Nachrichteninhalt')


def text(value):
    parts = blocks(value)
    if any(x.get('type') != 'text' or not isinstance(x.get('text'), str) for x in parts):
        raise Unsupported('Nichttext-Inhalt für diesen Adapter nicht unterstützt')
    return '\n'.join(x['text'] for x in parts)


def clean_blocks(value):
    """Canonical visible transcript, not vendor-specific private reasoning."""
    out = []
    for b in blocks(value):
        if b.get('type') in ('thinking', 'redacted_thinking'):
            continue
        out.append({k: v for k, v in b.items() if k not in ('cache_control', 'citations')})
    return out


def fingerprint(value):
    body = json.dumps(clean_blocks(value), sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def tokens(value):
    return value if type(value) is int and value >= 0 else 0


def message(content, stop, inp=0, out=0, stop_sequence=None):
    if not content:
        raise Failure(502, 'Provider lieferte keinen verwendbaren Inhalt')
    return {'id': 'msg_' + secrets.token_hex(12), 'type': 'message', 'role': 'assistant', 'model': MODEL,
            'content': content, 'stop_reason': stop, 'stop_sequence': stop_sequence,
            'usage': {'input_tokens': tokens(inp), 'output_tokens': tokens(out)}}


def validate(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('messages'), list) or not payload['messages']:
        raise Unsupported('Messages fehlen')
    if payload.get('model') != MODEL:
        raise Unsupported('Nur das virtuelle Gratis-Modell ist freigegeben')
    n = payload.get('max_tokens', 4096)
    if type(n) is not int or n < 1:
        raise Unsupported('max_tokens ungültig')
    if type(payload.get('stream', False)) is not bool:
        raise Unsupported('stream muss ein boolescher Wert sein')
    if not isinstance(payload.get('tools', []), list):
        raise Unsupported('Tools ungültig')
    names = set()
    for t in payload.get('tools', []):
        if not isinstance(t, dict) or not isinstance(t.get('input_schema'), dict) or not isinstance(t.get('name'), str) or t.get('type', 'custom') != 'custom':
            raise Unsupported('Nur lokale Client-Tools erlaubt; keine kostenpflichtigen Server-Tools')
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', t['name']) or t['name'] in names:
            raise Unsupported('Ungültiger oder doppelter Tool-Name')
        if 'description' in t and not isinstance(t['description'], str):
            raise Unsupported('Ungültige Tool-Beschreibung')
        names.add(t['name'])
    choice = payload.get('tool_choice')
    if choice is None:
        choice = {}
    if not isinstance(choice, dict) or choice.get('type', 'auto') not in ('auto', 'any', 'tool', 'none'):
        raise Unsupported('Ungültige Tool-Auswahl')
    if type(choice.get('disable_parallel_tool_use', False)) is not bool:
        raise Unsupported('Ungültige Einstellung für parallele Tools')
    if choice.get('type') == 'tool' and (not isinstance(choice.get('name'), str) or choice['name'] not in names):
        raise Unsupported('Erzwungenes Tool nicht vorhanden')
    if choice.get('type') == 'any' and not names:
        raise Unsupported('Keine Tools für erzwungene Tool-Auswahl')
    for m in payload['messages']:
        if not isinstance(m, dict) or m.get('role') not in ('user', 'assistant'):
            raise Unsupported('Ungültige Nachrichtenrolle')
        for block in blocks(m.get('content')):
            kind = block.get('type')
            if not isinstance(kind, str) or (kind == 'text' and not isinstance(block.get('text'), str)):
                raise Unsupported('Ungültiger Nachrichteninhalt')
            if kind == 'tool_use' and (m['role'] != 'assistant' or not isinstance(block.get('id'), str)
                                       or not block['id'] or not isinstance(block.get('name'), str)
                                       or not isinstance(block.get('input'), dict)):
                raise Unsupported('Ungültiger Tool-Aufruf im Verlauf')
            if kind == 'tool_result' and (m['role'] != 'user' or not isinstance(block.get('tool_use_id'), str)
                                          or not block['tool_use_id']):
                raise Unsupported('Ungültiges Tool-Ergebnis im Verlauf')
    if payload.get('system') is not None:
        text(payload['system'])
    output_config = payload.get('output_config')
    if output_config is not None and not isinstance(output_config, dict):
        raise Unsupported('output_config ungültig')
    if (output_config or {}).get('format') is not None or payload.get('output_format') is not None:
        raise Unsupported('Strukturierte serverseitige Ausgabe nicht unterstützt')
    for name in ('temperature', 'top_p'):
        value = payload.get(name)
        if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1):
            raise Unsupported(name + ' ungültig')
    top_k = payload.get('top_k')
    if top_k is not None and (type(top_k) is not int or top_k < 0):
        raise Unsupported('top_k ungültig')
    stops = payload.get('stop_sequences')
    if stops is not None and (not isinstance(stops, list) or not all(isinstance(s, str) and s for s in stops)):
        raise Unsupported('stop_sequences ungültig')
    return names


def validate_response(payload, response, tool_names):
    calls = [b for b in response['content'] if b['type'] == 'tool_use']
    if bool(calls) != (response['stop_reason'] == 'tool_use'):
        raise Failure(502, 'Tool-Aufruf und Abschlussgrund widersprechen sich')
    choice = payload.get('tool_choice') or {}
    kind = choice.get('type', 'auto')
    if kind == 'none' and calls:
        raise Failure(502, 'Tool-Aufruf trotz tool_choice none')
    if kind in ('any', 'tool') and not calls:
        raise Failure(502, 'Erforderlicher Tool-Aufruf fehlt')
    if kind == 'tool' and any(b.get('name') != choice.get('name') for b in calls):
        raise Failure(502, 'Falsches erzwungenes Tool')
    if choice.get('disable_parallel_tool_use') and len(calls) > 1:
        raise Failure(502, 'Unerlaubte parallele Tool-Aufrufe')
    ids = set()
    for call in calls:
        ident = call.get('id')
        name = call.get('name')
        if (not isinstance(ident, str) or not ident or not isinstance(name, str)
                or not isinstance(call.get('input'), dict)):
            raise Failure(502, 'Ungültiger Tool-Aufruf')
        if name not in tool_names or ident in ids:
            raise Failure(502, 'Unbekanntes Tool oder doppelte Tool-ID')
        ids.add(ident)
    for block in response['content']:
        if block['type'] == 'text' and not isinstance(block.get('text'), str):
            raise Failure(502, 'Ungültige Textantwort')
    # Check wire encodability before accepting a tool invocation.
    context.encoded(response)
    return calls


def plain_tool_result(b):
    s = text(b.get('content', ''))
    return ('Tool-Fehler: ' if b.get('is_error') else '') + s


def gemini_payload(p, cache, model='gemini-3.5-flash-lite'):
    names = {}
    contents = []
    for role, messages in groupby(p['messages'], key=lambda m: m['role']):
        history = [b for m in messages for b in clean_blocks(m['content'])]
        model_turn = role == 'assistant'
        calls = [b for b in history if b['type'] == 'tool_use'] if model_turn else []
        native = cache.get(('gemini', fingerprint(history))) if calls else None
        parts = []
        if model_turn:
            names = {}
        if native is not None:
            parts = list(native)
            native_calls = (part['functionCall'] for part in parts if 'functionCall' in part)
            for index, (block, call) in enumerate(zip(calls, native_calls)):
                names[block['id']] = (index, block['name'], call.get('id'))
        else:
            responses = []
            for b in history:
                kind = b.get('type')
                if kind == 'text':
                    parts.append({'text': b['text']})
                elif kind == 'image' and b.get('source', {}).get('type') == 'base64':
                    src = b['source']
                    parts.append({'inlineData': {'mimeType': src['media_type'], 'data': src['data']}})
                elif kind == 'tool_use' and model_turn:
                    part = {'functionCall': {'name': b['name'], 'args': b['input']}}
                    if not names and model.startswith('gemini-3'):
                        part['thoughtSignature'] = 'skip_thought_signature_validator'
                    names[b['id']] = (len(names), b['name'], None)
                    parts.append(part)
                elif kind == 'tool_result' and not model_turn and b['tool_use_id'] in names:
                    index, tool_name, native_id = names.pop(b['tool_use_id'])
                    response = {'name': tool_name, 'response': {'result': plain_tool_result(b)}}
                    if native_id:
                        response['id'] = native_id
                    responses.append((index, {'functionResponse': response}))
                else:
                    raise Unsupported('Gemini: Inhaltsblock oder Tool-Zuordnung nicht unterstützt')
            if responses:
                parts = [result for _, result in sorted(responses)] + parts
        if parts:
            target_role = 'model' if model_turn else 'user'
            if contents and contents[-1]['role'] == target_role:
                contents[-1]['parts'].extend(parts)
            else:
                contents.append({'role': target_role, 'parts': parts})
    out = {'contents': contents, 'generationConfig': {'maxOutputTokens': min(p.get('max_tokens', 4096), MAX_OUTPUT_TOKENS)}}
    if p.get('system'):
        out['systemInstruction'] = {'parts': [{'text': text(p['system'])}]}
    if p.get('temperature') is not None:
        out['generationConfig']['temperature'] = p['temperature']
    if p.get('top_p') is not None:
        out['generationConfig']['topP'] = p['top_p']
    if p.get('top_k') is not None:
        out['generationConfig']['topK'] = p['top_k']
    if p.get('stop_sequences'):
        out['generationConfig']['stopSequences'] = p['stop_sequences']
    if p.get('tools'):
        out['tools'] = [{'functionDeclarations': [{
            'name': t['name'],
            'description': t.get('description', ''),
            'parametersJsonSchema': openai_adapter.sanitize_schema(t['input_schema']),
        } for t in p['tools']]}]
        choice = p.get('tool_choice') or {}
        mode = {'auto': 'AUTO', 'any': 'ANY', 'tool': 'ANY', 'none': 'NONE'}.get(choice.get('type', 'auto'))
        if not mode:
            raise Unsupported('Gemini: Tool-Auswahl unbekannt')
        fc = {'mode': mode}
        if choice.get('type') == 'tool':
            fc['allowedFunctionNames'] = [choice['name']]
        out['toolConfig'] = {'functionCallingConfig': fc}
    return out


def gemini_result(result):
    if result.get('error'):
        raise upstream_error(result['error'])
    feedback = result.get('promptFeedback') or {}
    block_reason = feedback.get('blockReason')
    if block_reason and block_reason != 'BLOCK_REASON_UNSPECIFIED':
        raise Failure(422, 'Gemini: Anfrage blockiert')
    candidates = result.get('candidates', [])
    if not candidates:
        raise Failure(502, 'Gemini: Antwort enthält keine Kandidaten')
    candidate = candidates[0]
    finish = candidate.get('finishReason')
    if finish in GEMINI_POLICY_FINISHES:
        raise Failure(422, 'Gemini: Antwort blockiert')
    if finish not in ('STOP', 'MAX_TOKENS'):
        raise Failure(502, 'Gemini: Generierung oder Tool-Aufruf fehlgeschlagen')
    native = candidate.get('content', {}).get('parts', [])
    visible = []
    for part in native:
        if part.get('thought'):
            continue
        if 'functionCall' in part:
            f = part['functionCall']
            args = openai_adapter.parse_tool_arguments(f.get('args'))
            if args is None:
                raise Failure(502, 'Gemini: ungültige Tool-Argumente')
            visible.append({'type': 'tool_use', 'id': 'toolu_gemini_' + secrets.token_hex(12), 'name': f['name'], 'input': args})
        elif part.get('text'):
            visible.append({'type': 'text', 'text': part['text']})
        else:
            raise Failure(502, 'Gemini: unbekannter Ausgabeinhalt')
    if finish == 'MAX_TOKENS' and any(b['type'] == 'tool_use' for b in visible):
        raise Failure(502, 'Gemini: möglicherweise unvollständiger Tool-Aufruf')
    usage = result.get('usageMetadata') or {}
    stop = 'max_tokens' if finish == 'MAX_TOKENS' else 'tool_use' if any(b['type'] == 'tool_use' for b in visible) else 'end_turn'
    output = tokens(usage.get('candidatesTokenCount')) + tokens(usage.get('thoughtsTokenCount'))
    return message(visible, stop, usage.get('promptTokenCount'), output), native


def grok_payload(p, cache, model):
    inputs = []
    for m in p['messages']:
        role = m['role']
        history = clean_blocks(m['content'])
        native = cache.get(('grok', fingerprint(history))) if role == 'assistant' and any(b.get('type') == 'tool_use' for b in history) else None
        if native is not None:
            inputs.extend(native)
            continue
        for b in history:
            kind = b.get('type')
            if kind == 'text':
                inputs.append({'role': role, 'content': b['text']})
            elif kind == 'image' and role == 'user' and b.get('source', {}).get('type') == 'base64':
                src = b['source']
                inputs.append({'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'data:' + src['media_type'] + ';base64,' + src['data']}]})
            elif kind == 'tool_use' and role == 'assistant':
                inputs.append({'type': 'function_call', 'call_id': b['id'], 'name': b['name'], 'arguments': context.encoded(b['input']).decode('utf-8')})
            elif kind == 'tool_result' and role == 'user':
                inputs.append({'type': 'function_call_output', 'call_id': b['tool_use_id'], 'output': plain_tool_result(b)})
            else:
                raise Unsupported('Grok: Inhaltsblock nicht unterstützt')
    out = {'model': model, 'input': inputs, 'store': False, 'include': ['reasoning.encrypted_content'],
           'max_output_tokens': min(p.get('max_tokens', 4096), MAX_OUTPUT_TOKENS)}
    if p.get('system'):
        out['instructions'] = text(p['system'])
    for field in ('temperature', 'top_p'):
        if p.get(field) is not None:
            out[field] = p[field]
    if p.get('top_k') is not None:
        raise Unsupported('Grok: top_k nicht unterstützt')
    if p.get('tools'):
        out['tools'] = [{'type': 'function', 'name': t['name'], 'description': t.get('description', ''),
                         'parameters': openai_adapter.sanitize_schema(t['input_schema']), 'strict': False} for t in p['tools']]
        choice = (p.get('tool_choice') or {}).get('type', 'auto')
        out['tool_choice'] = {'auto': 'auto', 'none': 'none', 'any': 'required',
                              'tool': {'type': 'function', 'name': (p.get('tool_choice') or {}).get('name')}}.get(choice)
        if out['tool_choice'] is None:
            raise Unsupported('Grok: unbekannte Tool-Auswahl')
        if (p.get('tool_choice') or {}).get('disable_parallel_tool_use'):
            out['parallel_tool_calls'] = False
    if p.get('stop_sequences'):
        raise Unsupported('Grok: stop_sequences nicht unterstützt')
    return out


def grok_result(result):
    status = result.get('status')
    native = result.get('output', [])
    visible = []
    if result.get('error'):
        raise upstream_error(result['error'])
    incomplete_reason = (result.get('incomplete_details') or {}).get('reason')
    if policy_code(incomplete_reason):
        raise Failure(422, 'Grok: Antwort blockiert')
    for item in native:
        if item.get('type') == 'reasoning':
            continue
        if item.get('type') == 'function_call':
            args = openai_adapter.parse_tool_arguments(item.get('arguments'))
            if args is None or not item.get('call_id'):
                raise Failure(502, 'Grok: ungültiger Tool-Aufruf')
            visible.append({'type': 'tool_use', 'id': item['call_id'], 'name': item['name'], 'input': args})
        elif item.get('type') == 'message':
            for part in item.get('content', []):
                if part.get('type') == 'output_text':
                    visible.append({'type': 'text', 'text': part['text']})
                elif part.get('type') == 'refusal':
                    raise Failure(422, 'Grok: Anfrage abgelehnt')
                else:
                    raise Failure(502, 'Grok: unbekannter Ausgabeinhalt')
        else:
            raise Failure(502, 'Grok: unbekannter Ausgabeinhalt')
    if status not in ('completed', 'incomplete') or (status == 'incomplete' and (
            incomplete_reason != 'max_output_tokens' or any(b['type'] == 'tool_use' for b in visible))):
        raise Failure(502, 'Grok: unvollständige Antwort')
    stop = 'max_tokens' if status == 'incomplete' else 'tool_use' if any(b['type'] == 'tool_use' for b in visible) else 'end_turn'
    u = result.get('usage') or {}
    return message(visible, stop, u.get('input_tokens'), u.get('output_tokens')), native


def openrouter_result(result):
    if result.get('error'):
        failure = upstream_error(result['error'])
        if failure.status == 403:
            raise Failure(422, 'OpenRouter hat die Anfrage blockiert (HTTP 403)')
        raise failure
    reason = result.get('stop_reason')
    details = result.get('stop_details') or {}
    if policy_code(reason) or policy_code(details.get('type')):
        raise Failure(422, 'OpenRouter: Anfrage abgelehnt')
    if reason not in ('end_turn', 'tool_use', 'max_tokens', 'stop_sequence'):
        raise Failure(502, 'OpenRouter: nicht unterstützter Abschlussgrund')
    raw = result.get('content')
    if not isinstance(raw, list) or not all(isinstance(block, dict) for block in raw):
        raise Failure(502, 'OpenRouter: nicht unterstützte Antwort')
    if any(policy_code(block.get('type')) for block in raw):
        raise Failure(422, 'OpenRouter: Anfrage abgelehnt')
    visible = []
    for block in clean_blocks(raw):
        if block['type'] == 'text':
            visible.append({'type': 'text', 'text': block['text']})
        elif block['type'] == 'tool_use' and reason == 'tool_use':
            args = openai_adapter.parse_tool_arguments(block.get('input'))
            if args is None:
                raise Failure(502, 'OpenRouter: ungültige Tool-Argumente')
            visible.append({'type': 'tool_use', 'id': block['id'], 'name': block['name'], 'input': args})
        else:
            raise Failure(502, 'OpenRouter: ungültiger Ausgabeinhalt oder unvollständiger Tool-Aufruf')
    usage = result.get('usage') or {}
    stop_sequence = result.get('stop_sequence')
    if stop_sequence is not None and not isinstance(stop_sequence, str):
        raise Failure(502, 'OpenRouter: ungültige Stoppsequenz')
    return message(visible, reason, usage.get('input_tokens'), usage.get('output_tokens'), stop_sequence), None


class Cache:
    def __init__(self):
        self.data = collections.OrderedDict()
        self.lock = threading.Lock()

    def get(self, key):
        with self.lock:
            value = self.data.get(key)
            if value is not None:
                self.data.move_to_end(key)
            return value

    def put(self, key, value):
        if not isinstance(value, str):
            try:
                if len(context.encoded(value)) > 512 * 1024:
                    return
            except (TypeError, ValueError, RecursionError):
                return
        with self.lock:
            self.data[key] = value
            self.data.move_to_end(key)
            if len(self.data) > 128:
                self.data.popitem(last=False)


class Router:
    def __init__(self, config, base, transport=wire, forced_provider=None, strategy=None, review_override=None):
        self.compact_reads = config.get('compact_historical_reads') is True
        self.compact_stale_reads = config.get('compact_stale_reads') is True
        self.compact_tool_duplicates = config.get('compact_tool_duplicates') is True
        self.trim_old_bash = config.get('trim_old_bash') is True
        self.second_opinion = config.get('second_opinion') is True if review_override is None else bool(review_override)
        self.review_allow_grok = config.get('review_allow_grok') is True
        self.strategy = strategy or config.get('routing_strategy', 'balanced')
        if self.strategy not in STRATEGIES:
            raise Failure(400, 'Ungültige Routing-Strategie: ' + str(self.strategy))
        self.providers = active(config)
        if self.strategy == 'free-only':
            self.providers = {k: v for k, v in self.providers.items() if k != 'grok'}
        if not self.providers:
            raise Failure(400, 'Keine freigegebenen API-Anbieter; claude-free --setup')
        if forced_provider is not None and forced_provider not in self.providers:
            raise Failure(400, 'Provider nicht aktiv oder nicht konfiguriert: ' + str(forced_provider))
        self.forced_provider = forced_provider
        self.ledger = Ledger(base)
        self.transport = transport
        self.cache = Cache()
        self.affinity = Cache()
        self._session_lock = threading.Lock()
        self._session = {
            'requests': collections.Counter(),
            'failovers': 0,
            'context_bytes_saved': 0,
            'reviews': 0,
            'tool_repairs': 0,
            'loop_guards': 0,
        }

    def session_summary(self):
        with self._session_lock:
            return {
                'requests': dict(self._session['requests']),
                'failovers': self._session['failovers'],
                'context_bytes_saved': self._session['context_bytes_saved'],
                'reviews': self._session['reviews'],
                'tool_repairs': self._session['tool_repairs'],
                'loop_guards': self._session['loop_guards'],
            }

    def prepare(self, name, p):
        if name == 'gemini':
            return gemini_payload(p, self.cache, self.providers[name]['model'])
        if name == 'grok':
            return grok_payload(p, self.cache, self.providers[name]['model'])
        if name in ('groq', 'ollama'):
            return openai_adapter.build_payload(
                p, self.providers[name]['model'], MAX_OUTPUT_TOKENS,
                clean_blocks, text, plain_tool_result, Unsupported,
            )
        # Fail closed on provider extensions that could select paid models or tools.
        out = {key: p[key] for key in ('temperature', 'top_p', 'top_k', 'stop_sequences') if p.get(key) is not None}
        out.update(model=MODEL, stream=False, max_tokens=min(p.get('max_tokens', 4096), MAX_OUTPUT_TOKENS))
        out['messages'] = [{'role': msg['role'], 'content': clean_blocks(msg['content'])} for msg in p['messages']]
        if p.get('tools'):
            out['tools'] = [{k: v for k, v in tool.items() if k in ('name', 'description', 'input_schema')}
                            for tool in p['tools']]
        if p.get('tool_choice'):
            out['tool_choice'] = {k: v for k, v in p['tool_choice'].items()
                                  if k in ('type', 'name', 'disable_parallel_tool_use')}
        if p.get('system') is not None:
            out['system'] = clean_blocks(p['system'])
        return out

    def prepare_candidates(self, payload, names):
        prepared, estimates, errors = {}, {}, []
        for name in names:
            try:
                adapted = self.prepare(name, payload)
                body = context.encoded(adapted)
                if len(body) > MAX_BODY:
                    raise Unsupported('Konvertierte Anfrage zu groß')
                estimates[name] = context.provider_tokens(adapted, len(body))
                prepared[name] = body if self.transport is wire else adapted
            except Unsupported as exc:
                errors.append(name + ': ' + str(exc))
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                errors.append(name + ': ungültiger oder nicht unterstützter Inhaltsblock')
        return prepared, estimates, errors

    def invoke(self, name, payload, **options):
        provider = self.providers[name]
        key = provider['key']
        if name == 'gemini':
            result = self.transport(GEMINI_URL.format(provider['model']), key, payload, gemini=True, **options)
            return gemini_result(result)
        if name == 'grok':
            return grok_result(self.transport(GROK_URL, key, payload, **options))
        if name == 'groq':
            result = self.transport(GROQ_URL, key, payload, **options)
            return openai_adapter.parse_result(result, 'Groq', upstream_error, policy_code, message, Failure)
        if name == 'ollama':
            result = self.transport(provider['base_url'], key, payload, local=True, **options)
            return openai_adapter.parse_result(result, 'Ollama', upstream_error, policy_code, message, Failure)
        return openrouter_result(self.transport(OPENROUTER_URL, key, payload, **options))

    def route(self, p, forced=None):
        tool_names = validate(p)
        effective_forced = forced or self.forced_provider
        is_diagnostic_forced = forced is not None
        affinity = None
        # Tool result belongs to an already-running loop; avoid needless cross-model handoffs.
        for b in clean_blocks(p['messages'][-1]['content']):
            if b.get('type') == 'tool_result':
                affinity = self.affinity.get(b.get('tool_use_id')) or affinity
        repeated_err_tool = detect_repeated_tool_errors(p['messages'])
        if repeated_err_tool and not is_diagnostic_forced:
            print('[claude-free] Hinweis: Tool {} ist wiederholt identisch fehlgeschlagen (Anti-Loop-Diagnose empfohlen).'.format(repeated_err_tool), file=sys.stderr, flush=True)
        preferred = task_preference(p)
        bucket = performance_bucket(p, preferred)
        wire_request, compacted, saved = context.optimize_context(
            p,
            compact_reads=self.compact_reads,
            compact_stale_reads=self.compact_stale_reads,
            compact_tool_duplicates=self.compact_tool_duplicates,
            trim_old_bash=self.trim_old_bash,
        )
        if repeated_err_tool and not is_diagnostic_forced:
            wire_request = toolrepair.with_guidance(wire_request, toolrepair.LOOP_NOTE.format(tool=repeated_err_tool))
            with self._session_lock:
                self._session['loop_guards'] += 1
        prepared, estimate, errors = self.prepare_candidates(
            wire_request, (name for name in self.providers if not effective_forced or name == effective_forced))
        if not prepared:
            raise Unsupported('; '.join(errors) or 'Anbieter nicht aktiv')
        candidates = {name: self.providers[name] for name in prepared}
        excluded = set()
        failures = []
        while True:
            name, ticket, retry = self.ledger.reserve(
                candidates, excluded, affinity, effective_forced, preferred,
                estimate, bucket=bucket, strategy=self.strategy,
            )
            if name is None:
                break
            excluded.add(name)
            model = self.providers[name]['model']
            model_key = perf_model_key(name, model)
            started = time.monotonic()
            try:
                response, native = self.invoke(name, prepared[name])
                calls = validate_response(p, response, tool_names)
                repaired = toolrepair.repair_response(p, response) if calls and not is_diagnostic_forced else 0
            except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError, RecursionError):
                failure = Failure(502, 'Ungültiges Provider-Antwortformat')
            except Failure as exc:
                failure = exc
            else:
                result = 'tool' if calls else 'truncated' if response['stop_reason'] == 'max_tokens' else 'ok'
                perf = None if is_diagnostic_forced else (model_key, bucket, result, time.monotonic() - started)
                self.ledger.outcome(name, usage=response['usage'], ticket=ticket, performance=perf)
                for block in calls:
                    self.affinity.put(block['id'], name)
                if calls and native is not None:
                    self.cache.put((name, fingerprint(response['content'])), native)
                with self._session_lock:
                    self._session['requests'][name] += 1
                    self._session['tool_repairs'] += repaired
                    if failures:
                        self._session['failovers'] += 1
                    self._session['context_bytes_saved'] += saved
                print('[claude-free] {} · {}'.format(name, model), file=sys.stderr, flush=True)
                if repaired:
                    print('[claude-free] Tool-Aufruf repariert ({} Feld(er) an das Schema angepasst).'.format(repaired), file=sys.stderr, flush=True)
                if compacted:
                    only_reads = self.compact_reads and not (self.compact_stale_reads or self.compact_tool_duplicates or self.trim_old_bash)
                    label = 'historische Read-Duplikate' if only_reads else 'optimierte historische Tool-Blöcke'
                    print('[claude-free] Kontext: {} {}, {} JSON-Bytes gespart (vor Adapter)'.format(compacted, label, saved), file=sys.stderr, flush=True)
                if self.second_opinion and not is_diagnostic_forced:
                    try:
                        return self.maybe_review(p, response, name)
                    except Exception:
                        # Optional review must never invalidate a successful primary response.
                        print('[claude-free] Zweitmeinung übersprungen (lokaler Fehler).', file=sys.stderr, flush=True)
                return response
            if failure.status == 422:
                print('[claude-free] {} hat die Anfrage abgelehnt.'.format(name), file=sys.stderr, flush=True)
                raise failure
            perf = (model_key, bucket, 'error', time.monotonic() - started) if not is_diagnostic_forced and failure.status >= 500 else None
            self.ledger.outcome(name, failure, performance=perf)
            failures.append(failure.status)
            errors.append(name + ': ' + str(failure))
            print('[claude-free] {} nicht verfügbar ({}).'.format(name, failure.status), file=sys.stderr, flush=True)
        if not excluded:
            detail = '; erneut frühestens in {} s'.format(retry) if retry else '; Anfrage passt ggf. nicht ins lokale Tokenbudget'
            raise Failure(429, 'Lokales Limit oder Cooldown: ' + ', '.join(prepared) + detail, retry)

        _, _, wait = self.ledger.reserve(candidates, set(), estimate=estimate, probe=True)
        status = 429 if failures and all(code == 429 for code in failures) else 503
        raise Failure(status, 'Alle verfügbaren Anbieter fehlgeschlagen: ' + '; '.join(errors), wait)

    def maybe_review(self, p, response, primary):
        request = review.request_for(p, response, MODEL)
        if request is None:
            return response
        # Keep room for a supplemental note within the client's output allowance.
        used = max(response['usage']['output_tokens'], context.input_tokens(response['content']))
        budget = min(p.get('max_tokens', 4096), MAX_OUTPUT_TOKENS)
        if budget - used < 128:
            return response
        prepared, estimates, _ = self.prepare_candidates(
            request, (name for name in self.providers if name != primary and (name != 'grok' or self.review_allow_grok)))
        if not prepared:
            return response
        name, ticket, _ = self.ledger.reserve({n: self.providers[n] for n in prepared}, set(),
                                              preferred='grok', estimate=estimates, secondary=True)
        if name is None:
            return response
        try:
            result, _ = self.invoke(name, prepared[name], timeout=review.HTTP_TIMEOUT)
            validate_response(request, result, set())
        except Failure as exc:
            self.ledger.outcome(name, exc)
            print('[claude-free] Zweitmeinung nicht verfügbar ({}).'.format(exc.status), file=sys.stderr, flush=True)
            return response
        except (KeyError, ValueError, TypeError, IndexError, AttributeError, OverflowError):
            self.ledger.outcome(name, Failure(502, 'Ungültiges Reviewer-Antwortformat'))
            return response
        # Bookkeep independently; never train primary routing on a different task.
        self.ledger.outcome(name, usage=result['usage'], ticket=ticket)
        items = review.findings(result)
        if items is None:
            print('[claude-free] Zweitmeinung verworfen (Antwortformat).', file=sys.stderr, flush=True)
            return response
        with self._session_lock:
            self._session['reviews'] += 1
        print('[claude-free] Zweitmeinung: {} · {} Hinweise'.format(name, len(items)), file=sys.stderr, flush=True)
        if not items:
            return response
        note = '\n\n---\nOptionale Zweitmeinung ({}; ungeprüfte Hinweise, nur Auftrag und Antwortentwurf, kein Dateizugriff):\n'.format(name)
        note += '\n'.join('- ' + item for item in items)
        extra = context.input_tokens(note)
        if used + extra > budget:
            return response
        # Preserve every primary block and its identity. Only append labelled text.
        return dict(response, content=response['content'] + [{'type': 'text', 'text': note}],
                    usage=dict(response['usage'], output_tokens=response['usage']['output_tokens'] + extra))



def detect_repeated_tool_errors(messages):
    """Detect when the agent repeats the exact same failing tool call consecutively."""
    calls = {}
    failing_signatures = []
    for m in messages:
        role = m.get('role')
        for b in clean_blocks(m.get('content', [])):
            kind = b.get('type')
            if role == 'assistant' and kind == 'tool_use':
                calls[b.get('id')] = (
                    b.get('name'),
                    context.encoded(b.get('input', {}), sort_keys=True),
                )
            elif role == 'user' and kind == 'tool_result':
                sig = calls.get(b.get('tool_use_id'))
                if sig is not None and b.get('is_error') is True:
                    failing_signatures.append(sig)
                elif sig is not None:
                    failing_signatures.append(None)
    if len(failing_signatures) >= 2 and failing_signatures[-1] is not None and failing_signatures[-1] == failing_signatures[-2]:
        return failing_signatures[-1][0]
    return None


def task_preference(p):
    # Heuristic, not a benchmark. Inspect only the latest user text, never tool output.
    recent = []
    for m in reversed(p['messages']):
        if m['role'] == 'user':
            recent = [b.get('text', '') for b in clean_blocks(m['content']) if b.get('type') == 'text']
            if recent:
                break
    prompt = ' '.join(recent).lower()
    if re.search(r'\b(review|audit|debug\w*|security|sicherheit|architektur|architecture|prüf\w*|refactor\w*|traceback|exception)\b', prompt):
        return 'grok'
    if len(prompt) > 4000 or re.search(r'\b(plan\w*|analyse|analy[sz]\w*|zusammenfass\w*|summari[sz]\w*|erklär\w*|explain)\b', prompt):
        return 'gemini'
    return 'openrouter'


def performance_bucket(p, preferred):
    last = clean_blocks(p['messages'][-1]['content'])
    phase = 'continuation' if any(b.get('type') == 'tool_result' for b in last) else 'tools' if p.get('tools') else 'plain'
    return {'openrouter': 'implementation', 'gemini': 'analysis', 'grok': 'review'}.get(preferred, 'implementation') + ':' + phase


def events(msg):
    start = dict(msg, content=[], stop_reason=None, stop_sequence=None, usage=dict(msg['usage'], output_tokens=0))
    yield {'type': 'message_start', 'message': start}
    for i, b in enumerate(msg['content']):
        if b['type'] == 'text':
            yield {'type': 'content_block_start', 'index': i, 'content_block': {'type': 'text', 'text': ''}}
            if b['text']:
                yield {'type': 'content_block_delta', 'index': i, 'delta': {'type': 'text_delta', 'text': b['text']}}
        elif b['type'] == 'tool_use':
            yield {'type': 'content_block_start', 'index': i, 'content_block': dict(b, input={})}
            yield {'type': 'content_block_delta', 'index': i, 'delta': {'type': 'input_json_delta', 'partial_json': json.dumps(b['input'], ensure_ascii=False)}}
        yield {'type': 'content_block_stop', 'index': i}
    yield {'type': 'message_delta', 'delta': {'stop_reason': msg['stop_reason'], 'stop_sequence': msg['stop_sequence']}, 'usage': {'output_tokens': msg['usage']['output_tokens']}}
    yield {'type': 'message_stop'}


@contextlib.contextmanager
def gateway(router):
    token = secrets.token_urlsafe(32)
    token_bytes = token.encode('ascii')
    auth_value = b'Bearer ' + token_bytes

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(LOCAL_SOCKET_TIMEOUT)
            super().setup()

        def log_message(self, *args):
            pass

        def reply(self, status, data, retry=0):
            self.send_body(status, 'application/json', context.encoded(data), retry)

        def send_body(self, status, content_type, body, retry=0):
            self.send_response(status)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(body)))
            if content_type == 'text/event-stream':
                self.send_header('Cache-Control', 'no-cache')
            if retry:
                self.send_header('Retry-After', str(retry))
            self.end_headers()
            self.wfile.write(body)

        def parse_request_body(self):
            if self.headers.get_all('Transfer-Encoding'):
                raise Unsupported('Transfer-Encoding wird für lokale Anfragen nicht unterstützt')
            lengths = self.headers.get_all('Content-Length') or []
            if len(lengths) != 1 or not re.fullmatch(r'[0-9]+', lengths[0]):
                raise Unsupported('Ungültiger Content-Length-Header')
            try:
                size = int(lengths[0])
            except ValueError:
                raise Failure(413, 'Request-Größe unzulässig') from None
            if not 0 < size <= MAX_BODY:
                raise Failure(413, 'Request-Größe unzulässig')
            body = self.rfile.read(size)
            if len(body) != size:
                raise Unsupported('Unvollständiger Request-Body')
            try:
                return context.decoded(body.decode('utf-8'))
            except (ValueError, RecursionError):
                raise Unsupported('Ungültiges JSON in lokaler Anfrage') from None

        def handle_messages(self):
            auth = self.headers.get('Authorization', '').encode('latin-1')
            key = self.headers.get('x-api-key', '').encode('latin-1')
            if not (hmac.compare_digest(auth, auth_value) or hmac.compare_digest(key, token_bytes)):
                raise Failure(401, 'Lokale Authentifizierung fehlgeschlagen')
            path = self.path.partition('?')[0]
            if path not in ('/v1/messages', '/v1/messages/count_tokens'):
                raise Failure(404, 'Unbekannter Endpoint')
            payload = self.parse_request_body()
            if path == '/v1/messages/count_tokens':
                validate(payload)
                self.reply(200, {'input_tokens': context.client_tokens(payload)})
                return
            response = router.route(payload)
            if not payload.get('stream'):
                self.reply(200, response)
                return
            frames = b''.join(b'event: ' + frame['type'].encode('ascii') + b'\ndata: ' +
                              context.encoded(frame) + b'\n\n' for frame in events(response))
            self.send_body(200, 'text/event-stream', frames)

        def do_POST(self):
            try:
                try:
                    self.handle_messages()
                except Failure as exc:
                    error_types = {
                        400: 'invalid_request_error', 401: 'authentication_error',
                        404: 'not_found_error', 413: 'request_too_large',
                        422: 'invalid_request_error', 429: 'rate_limit_error', 503: 'overloaded_error',
                    }
                    error = {'type': error_types.get(exc.status, 'api_error'), 'message': str(exc)}
                    self.reply(exc.status, {'type': 'error', 'error': error}, exc.retry_after)
                except (UnicodeError, RecursionError):
                    error = {'type': 'invalid_request_error', 'message': 'Ungültige lokale Anfrage'}
                    self.reply(400, {'type': 'error', 'error': error})
            except (ConnectionError, TimeoutError):
                return

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
        thread.start()
        try:
            yield 'http://127.0.0.1:' + str(server.server_port), token
        finally:
            server.shutdown()
            thread.join()
