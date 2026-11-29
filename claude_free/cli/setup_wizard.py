"""Interactive setup wizard for Claude Free providers, Ollama, quotas, and options."""
from copy import deepcopy
import getpass
import os
import re
import sys

from claude_free.adapters import openai_adapter
from claude_free.core import router

DEFAULT_CONTEXT_WINDOW = 32768
MIN_CONTEXT_WINDOW = 16384
MAX_CONTEXT_WINDOW = 262144


def valid_context_window(value):
    return type(value) is int and MIN_CONTEXT_WINDOW <= value <= MAX_CONTEXT_WINDOW


def ask_yes_no(prompt, error_cls, default=False):
    label = 'ja' if default else 'nein'
    value = input('{} [ja/nein; {}]: '.format(prompt, label)).strip().lower() or label
    if value not in ('ja', 'nein'):
        raise error_cls('Bitte ja oder nein eingeben.')
    return value == 'ja'


def _ask_limits(settings, defaults, name, error_cls):
    for field, label, lower, upper in (
        ('rpm', 'Anfragen je 60 Sekunden', 1, 100000),
        ('rpd', 'Anfragen je rollierende 24 Stunden', 1, 100000),
        ('tpm', 'Geschätzte Tokens je 60 Sekunden (0 = aus)', 0, 10000000),
    ):
        default = settings.get(field, defaults[field])
        answer = input('{} [{}]: '.format(label, default)).strip()
        if not answer:
            continue
        if not re.fullmatch(r'[0-9]{1,8}', answer) or not lower <= int(answer) <= upper:
            raise error_cls('Ungültiges Limit für ' + name)
        settings[field] = int(answer)


def setup_provider(config, legacy, routing, name, keyname, error_cls):
    existing = config.get(keyname)
    candidate = existing if keyname in config else os.environ.get(keyname) or legacy.get(keyname)
    if name == 'gemini' and not candidate and keyname not in config:
        candidate = os.environ.get('GOOGLE_API_KEY')
    raw = getpass.getpass('{} API-Key{}: '.format(name, ' (vorhanden)' if candidate else '')).strip()
    opt_in = {
        'gemini': 'gemini_free_project_confirmed',
        'groq': 'groq_free_tier_confirmed',
        'grok': 'grok_credit_opt_in',
    }.get(name)
    if raw == '-':
        config[keyname] = ''
        if opt_in:
            config[opt_in] = False
        return
    key = raw or candidate
    if not key:
        return
    if not router.valid_key(name, key):
        raise error_cls('Ungültiger API-Key für ' + name)
    if opt_in:
        keep = key == existing and config.get(opt_in) is True
        if name == 'gemini':
            config[opt_in] = ask_yes_no('Gemini-Projekt ohne aktivierte Abrechnung bestätigt?', error_cls, keep)
        elif name == 'groq':
            config[opt_in] = ask_yes_no('Groq Free Tier ohne bezahlten Plan bestätigt?', error_cls, keep)
        else:
            print('xAI rechnet API-Aufrufe ab. Prüfe Guthaben und deaktiviere automatisches Aufladen.')
            config[opt_in] = ask_yes_no('Grok-Aufrufe mit vorhandenem API-Guthaben freigeben?', error_cls, keep)
    config[keyname] = key
    if opt_in and not config[opt_in]:
        return
    settings = routing.setdefault(name, {})
    if not isinstance(settings, dict):
        raise error_cls('Ungültige Router-Einstellungen für ' + name)
    defaults = router.DEFAULTS[name]
    if name == 'gemini':
        selected = settings.get('model', defaults['model'])
        default = router.gemini_model(selected)
        if default != selected:
            print('Google ersetzt {} durch {}.'.format(selected, default))
        print('Gemini-Modelloptionen: ' + ', '.join(sorted(router.GEMINI_MODELS)))
        value = input('Gemini-Modell [{}]: '.format(default)).strip() or default
        if value not in router.GEMINI_MODELS:
            raise error_cls('Gemini-Modell nicht freigegeben.')
        settings['model'] = value
    elif name == 'groq':
        default = settings.get('model', defaults['model'])
        print('Groq-Modelloptionen: ' + ', '.join(sorted(router.GROQ_MODELS)))
        value = input('Groq-Modell [{}]: '.format(default)).strip() or default
        if value not in router.GROQ_MODELS:
            raise error_cls('Groq-Modell nicht freigegeben.')
        settings['model'] = value
    _ask_limits(settings, defaults, name, error_cls)


def setup_ollama(config, routing, error_cls):
    enabled = ask_yes_no('Lokales Ollama / OpenAI-Loopback-Modell aktivieren?', error_cls, config.get('ollama_enabled') is True)
    config['ollama_enabled'] = enabled
    if not enabled:
        return
    settings = routing.setdefault('ollama', {})
    if not isinstance(settings, dict):
        raise error_cls('Ungültige Router-Einstellungen für ollama')
    defaults = router.DEFAULTS['ollama']
    default_model = settings.get('model', defaults['model'])
    model = input('Ollama-Modell [{}]: '.format(default_model)).strip() or default_model
    if not router.valid_ollama_model(model):
        raise error_cls('Ungültiger Ollama-Modellname.')
    settings['model'] = model
    default_url = settings.get('base_url', defaults['base_url'])
    url = input('Lokale Loopback-URL [{}]: '.format(default_url)).strip() or default_url
    if not openai_adapter.valid_loopback_url(url):
        raise error_cls('Ollama-URL muss lokal auf 127.0.0.1 oder localhost liegen.')
    settings['base_url'] = url
    _ask_limits(settings, defaults, 'ollama', error_cls)


def run_configure(base, read_json_fn, write_json_fn, legacy_config_fn, config_lock_fn, error_cls):
    if not sys.stdin.isatty():
        raise error_cls('Führe claude-free --setup in einem interaktiven Terminal aus.')
    path = base / 'config.json'
    previous = read_json_fn(path)
    config = deepcopy(previous)
    routing = config.setdefault('routing', {})
    if not isinstance(routing, dict):
        raise error_cls('Ungültige Router-Konfiguration in ' + str(path))
    legacy = legacy_config_fn() if any(key not in config for key in router.KEYS.values()) else {}
    print('Ein Agent, mehrere Anbieter. Enter = behalten/überspringen; - = entfernen.')
    print('OpenRouter: https://openrouter.ai/keys | Gemini: https://aistudio.google.com/apikey | Groq: https://console.groq.com/keys | Grok: https://console.x.ai/')
    for name, keyname in router.KEYS.items():
        setup_provider(config, legacy, routing, name, keyname, error_cls)
    setup_ollama(config, routing, error_cls)
    providers = router.active(config)
    if not providers:
        raise error_cls('Gib mindestens einen Anbieter frei, um das Setup zu speichern.')
    default_strategy = config.get('routing_strategy', 'balanced')
    print('Routing-Strategien: ' + ', '.join(router.STRATEGIES))
    strategy = input('Standard-Strategie [{}]: '.format(default_strategy)).strip() or default_strategy
    if strategy not in router.STRATEGIES:
        raise error_cls('Ungültige Routing-Strategie.')
    config['routing_strategy'] = strategy
    default_ctx = config.get('context_window', DEFAULT_CONTEXT_WINDOW)
    ctx_answer = input('Kontextfenster in Tokens ({}-{}) [{}]: '.format(MIN_CONTEXT_WINDOW, MAX_CONTEXT_WINDOW, default_ctx)).strip()
    if ctx_answer:
        if not re.fullmatch(r'[0-9]{5,6}', ctx_answer) or not valid_context_window(int(ctx_answer)):
            raise error_cls('Ungültiges Kontextfenster.')
        config['context_window'] = int(ctx_answer)
    print('Die Kontextverdichtung spart Tokens bei wiederholten/überholten Tool-Ausgaben.')
    config['compact_historical_reads'] = ask_yes_no(
        'Read-Kontextverdichtung aktivieren?', error_cls, config.get('compact_historical_reads') is True)
    config['compact_stale_reads'] = ask_yes_no(
        'Überholte historische Reads (nach neuerem Read) kompaktieren?', error_cls, config.get('compact_stale_reads') is True)
    config['compact_tool_duplicates'] = ask_yes_no(
        'Identische historische Glob/Grep/LS-Duplikate kompaktieren?', error_cls, config.get('compact_tool_duplicates') is True)
    config['trim_old_bash'] = ask_yes_no(
        'Sehr lange historische Bash-Ausgaben (>12 KB) auf Kopf+Ende kürzen?', error_cls, config.get('trim_old_bash') is True)
    config['agent_memory_mcp'] = ask_yes_no(
        'Lokales Erfahrungsgedächtnis (SQLite-MCP-Tool) standardmäßig aktivieren?',
        error_cls, config.get('agent_memory_mcp') is True)
    print('Für eine Zweitmeinung gehen Auftrag und Antwort an einen weiteren Anbieter.')
    config['second_opinion'] = ask_yes_no('Gezielte Zweitmeinungen aktivieren?', error_cls, config.get('second_opinion') is True)
    review_grok = False
    if config['second_opinion'] and 'grok' in providers:
        same_key = config['XAI_API_KEY'] == previous.get('XAI_API_KEY')
        review_grok = ask_yes_no('Grok-Guthaben auch für Zweitmeinungen verwenden?',
                                 error_cls, same_key and previous.get('review_allow_grok') is True)
    config['review_allow_grok'] = review_grok
    with config_lock_fn():
        if read_json_fn(path) != previous:
            raise error_cls('Konfiguration wurde parallel geändert. Starte das Setup erneut.')
        write_json_fn(path, config)
    print('Konfiguration gespeichert (0600). claude-free --doctor prüft die APIs.')
    return config
