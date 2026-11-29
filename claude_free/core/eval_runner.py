"""Lightweight local provider evaluation suite for claude-free --eval.

Measures real tool-calling accuracy, structured reasoning precision, and latency
across active providers while strictly respecting local Ledger quotas.
"""
import time

from claude_free.core import router


EVAL_CASES = (
    {
        'id': 'tool_precision',
        'description': 'Exakter Tool-Aufruf mit JSON-Parametern',
        'payload': {
            'model': router.MODEL,
            'max_tokens': 512,
            'messages': [{'role': 'user', 'content': 'Call inspect_port with port="/dev/ttyUSB0" and baud=115200.'}],
            'tools': [{
                'name': 'inspect_port',
                'description': 'Inspect a serial port configuration',
                'input_schema': {
                    'type': 'object',
                    'properties': {
                        'port': {'type': 'string'},
                        'baud': {'type': 'integer'},
                    },
                    'required': ['port', 'baud'],
                },
            }],
            'tool_choice': {'type': 'tool', 'name': 'inspect_port'},
        },
        'check': lambda resp: any(
            b.get('type') == 'tool_use'
            and b.get('name') == 'inspect_port'
            and b.get('input') == {'port': '/dev/ttyUSB0', 'baud': 115200}
            for b in resp.get('content', [])
        ),
    },
    {
        'id': 'bug_diagnosis',
        'description': 'Präzise Fehleranalyse ohne Tool-Halluzination',
        'payload': {
            'model': router.MODEL,
            'max_tokens': 256,
            'messages': [{
                'role': 'user',
                'content': 'In Python: def avg(xs): return sum(xs)/len(xs). What exception occurs for avg([])? Reply with only the exact exception class name.',
            }],
        },
        'check': lambda resp: any(
            b.get('type') == 'text' and 'ZeroDivisionError' in b.get('text', '')
            for b in resp.get('content', [])
        ),
    },
)


def run_eval(r, providers=None):
    """Run all eval cases against each target provider, returning structured metrics."""
    targets = list(providers) if providers else list(r.providers)
    results = {}
    for name in targets:
        if name not in r.providers:
            continue
        passed = 0
        total_seconds = 0.0
        total_tokens = 0
        case_details = []
        for case in EVAL_CASES:
            started = time.monotonic()
            try:
                resp = r.route(case['payload'], forced=name)
                ok = bool(case['check'](resp))
                elapsed = round(time.monotonic() - started, 3)
                usage = resp.get('usage') or {}
                tok = (usage.get('input_tokens', 0) or 0) + (usage.get('output_tokens', 0) or 0)
                total_seconds += elapsed
                total_tokens += tok
                if ok:
                    passed += 1
                case_details.append({'id': case['id'], 'passed': ok, 'seconds': elapsed, 'tokens': tok})
            except Exception as exc:
                elapsed = round(time.monotonic() - started, 3)
                case_details.append({'id': case['id'], 'passed': False, 'seconds': elapsed, 'error': str(exc)})
        results[name] = {
            'model': r.providers[name]['model'],
            'passed': passed,
            'total': len(EVAL_CASES),
            'pass_rate': round(passed / len(EVAL_CASES), 3) if EVAL_CASES else 0.0,
            'mean_seconds': round(total_seconds / len(EVAL_CASES), 3) if EVAL_CASES else None,
            'total_tokens': total_tokens,
            'cases': case_details,
        }
    return results


def format_eval_report(results):
    if not results:
        return 'Keine aktiven Provider für --eval gefunden.'
    lines = ['Claude Free V{} — Provider-Eval-Ergebnisse'.format(router.VERSION), '']
    for name, info in results.items():
        lines.append('{} ({}): {}/{} bestanden ({:.0%}) | Ø {}s | {} Tokens'.format(
            name, info['model'], info['passed'], info['total'],
            info['pass_rate'], info['mean_seconds'], info['total_tokens'],
        ))
        for c in info['cases']:
            status = 'OK' if c['passed'] else ('FEHLER: ' + c['error'] if 'error' in c else 'NICHT BESTANDEN')
            lines.append('  - {}: {} ({}s)'.format(c['id'], status, c['seconds']))
    return '\n'.join(lines)
