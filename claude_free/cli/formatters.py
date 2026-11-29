"""Terminal formatters and operator playbook prompt for Claude Free CLI."""
from claude_free.core import router

DEFAULT_CONTEXT_WINDOW = 32768

OPERATOR_SYSTEM_PROMPT = (
    'Claude Free Hardware-Operator-Playbook: '
    '1) Prüfe zuerst cf_memory_search und cf_hw_dossier_list nach vorhandenem Wissen. '
    '2) Analysiere Hardware zuerst rein lesend (cf_hw_list_devices, cf_hw_discover_lan, cf_hw_adb_list_packages, cf_hw_analyze_firmware). '
    '3) Vor jeder Modifikation zwingend ein verifiziertes Backup (cf_hw_register_backup) oder ein 1-Klick-Restore-Skript (cf_hw_adb_debloat_plan) erstellen; '
    'führe niemals destruktive Schreib- oder Flash-Befehle ohne ausdrückliche Benutzerbestätigung aus. '
    '4) Speichere neue verifizierte Erkenntnisse am Ende über cf_hw_dossier_save und cf_memory_record.'
)


def format_pretty_status(status, version=router.VERSION):
    if not status:
        return 'Keine aktiven Anbieter konfiguriert. Führe claude-free --setup aus.'
    lines = ['Claude Free V{} — Anbieterstatus'.format(version), '']
    for name, info in status.items():
        cooldown = '{}s Cooldown'.format(info['cooldown_seconds']) if info['cooldown_seconds'] else 'bereit'
        lines.append('{} ({}) [{}]'.format(name, info.get('model', '?'), cooldown))
        lines.append('  60s: {}/{} | 24h: {}/{} (Reviews: {}) | Tokens 24h: {} in / {} out'.format(
            info['requests_60s'], info['limit_60s'],
            info['requests_24h'], info['limit_24h'], info['review_requests_24h'],
            info['reported_input_tokens_24h'], info['reported_output_tokens_24h'],
        ))
        perf = info.get('performance_14d') or {}
        if perf:
            summary = ', '.join('{}={}x ({}s, bonus {:+.3f})'.format(
                b, d['samples'], d['mean_success_seconds'] if d['mean_success_seconds'] is not None else '-', d['routing_bonus'])
                for b, d in perf.items())
            lines.append('  14d: ' + summary)
    return '\n'.join(lines)


def format_models_overview(config, version=router.VERSION):
    active_providers = router.active(config)
    lines = ['Claude Free V{} — Provider & Modelle'.format(version)]
    lines.append('Strategie: {} | Autonomie: {} | Kontextfenster: {} Tokens | Erfahrungsgedächtnis: {}'.format(
        config.get('routing_strategy', 'balanced'),
        config.get('autonomy_level', 'guarded'),
        config.get('context_window', DEFAULT_CONTEXT_WINDOW),
        'an' if config.get('agent_memory_mcp') is True else 'aus',
    ))
    lines.append('')
    for name, defaults in router.DEFAULTS.items():
        if name in active_providers:
            p = active_providers[name]
            lines.append('[aktiv]  {:10s}  {}  (rpm={}, rpd={}, tpm={})'.format(
                name, p['model'], p['rpm'], p['rpd'], p['tpm']))
        else:
            lines.append('[inaktiv] {:9s}  Standard: {}'.format(name, defaults['model']))
    return '\n'.join(lines)
