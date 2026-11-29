"""Zero-dependency OpenAI Chat Completions adapter for Groq and local Ollama/OpenAI servers.

Converts Anthropic Messages API payloads to OpenAI Chat Completions format and
back, preserving strict tool-call validation, refusal detection, and resilient
JSON argument parsing for free/local models.
"""
import re
import secrets
from urllib.parse import urlparse

from claude_free.core import context_optimizer as context

LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}
FENCE_RE = re.compile(r'^\s*```(?:json)?\s*\n(.*?)\n\s*```\s*$', re.S | re.I)


def valid_loopback_url(url):
    """Ensure local endpoints strictly point to loopback HTTP(S) without credentials."""
    if not isinstance(url, str) or not url.strip():
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ('http', 'https'):
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or '').lower()
    if host not in LOOPBACK_HOSTS:
        return False
    if parsed.port is not None and not 1 <= parsed.port <= 65535:
        return False
    return True


def sanitize_schema(schema):
    """Strip harmless top-level metadata fields rejected by strict tool validators."""
    if not isinstance(schema, dict):
        return {'type': 'object', 'properties': {}}
    out = {k: v for k, v in schema.items() if k != '$schema'}
    if 'type' not in out:
        out['type'] = 'object'
    return out


def parse_tool_arguments(raw):
    """Parse tool-call arguments strictly to a JSON object, repairing common LLM quirks.

    Handles None/empty string for zero-argument tools, single markdown JSON fences,
    and double-encoded JSON strings. Fails closed (returns None) on invalid JSON
    or non-object results.
    """
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return {}
    match = FENCE_RE.match(stripped)
    if match:
        stripped = match.group(1).strip()
    try:
        parsed = context.decoded(stripped)
    except (ValueError, TypeError, RecursionError):
        return None
    if isinstance(parsed, str):
        try:
            parsed = context.decoded(parsed)
        except (ValueError, TypeError, RecursionError):
            return None
    return parsed if isinstance(parsed, dict) else None


def strip_json_fence(raw):
    """Remove a single outer ```json ... ``` fence if present."""
    if not isinstance(raw, str):
        return raw
    match = FENCE_RE.match(raw)
    return match.group(1).strip() if match else raw


def build_payload(p, model, max_output_tokens, clean_blocks_fn, text_fn, plain_tool_result_fn, unsupported_cls):
    """Convert a validated Anthropic Messages payload to OpenAI Chat Completions format."""
    messages = []
    if p.get('system') is not None:
        sys_text = text_fn(p['system'])
        if sys_text:
            messages.append({'role': 'system', 'content': sys_text})

    for m in p['messages']:
        role = m['role']
        blocks = clean_blocks_fn(m['content'])
        if role == 'assistant':
            text_parts = []
            tool_calls = []
            for b in blocks:
                kind = b.get('type')
                if kind == 'text':
                    text_parts.append(b['text'])
                elif kind == 'tool_use':
                    tool_calls.append({
                        'id': b['id'],
                        'type': 'function',
                        'function': {
                            'name': b['name'],
                            'arguments': context.encoded(b['input']).decode('utf-8'),
                        },
                    })
                else:
                    raise unsupported_cls('OpenAI-Adapter: Inhaltsblock im Verlauf nicht unterstützt')
            entry = {'role': 'assistant'}
            if text_parts or not tool_calls:
                entry['content'] = '\n'.join(text_parts)
            else:
                entry['content'] = None
            if tool_calls:
                entry['tool_calls'] = tool_calls
            messages.append(entry)
        else:
            tool_results = []
            user_parts = []
            for b in blocks:
                kind = b.get('type')
                if kind == 'tool_result':
                    tool_results.append({
                        'role': 'tool',
                        'tool_call_id': b['tool_use_id'],
                        'content': plain_tool_result_fn(b),
                    })
                elif kind == 'text':
                    user_parts.append({'type': 'text', 'text': b['text']})
                elif kind == 'image' and b.get('source', {}).get('type') == 'base64':
                    src = b['source']
                    user_parts.append({
                        'type': 'image_url',
                        'image_url': {'url': 'data:{};base64,{}'.format(src['media_type'], src['data'])},
                    })
                else:
                    raise unsupported_cls('OpenAI-Adapter: Benutzernachricht nicht unterstützt')
            # Emit tool results first (directly following assistant tool_calls), then any user text/images.
            messages.extend(tool_results)
            if user_parts:
                if all(part['type'] == 'text' for part in user_parts):
                    messages.append({'role': 'user', 'content': '\n'.join(part['text'] for part in user_parts)})
                else:
                    messages.append({'role': 'user', 'content': user_parts})

    out = {
        'model': model,
        'messages': messages,
        'stream': False,
        'max_tokens': min(p.get('max_tokens', 4096), max_output_tokens),
    }
    for field in ('temperature', 'top_p'):
        if p.get(field) is not None:
            out[field] = p[field]
    if p.get('stop_sequences'):
        out['stop'] = p['stop_sequences']
    if p.get('tools'):
        out['tools'] = [{
            'type': 'function',
            'function': {
                'name': t['name'],
                'description': t.get('description', ''),
                'parameters': sanitize_schema(t['input_schema']),
            },
        } for t in p['tools']]
        choice = p.get('tool_choice') or {}
        kind = choice.get('type', 'auto')
        mapped = {
            'auto': 'auto',
            'none': 'none',
            'any': 'required',
            'tool': {'type': 'function', 'function': {'name': choice.get('name')}},
        }.get(kind)
        if mapped is None:
            raise unsupported_cls('OpenAI-Adapter: unbekannte Tool-Auswahl')
        out['tool_choice'] = mapped
        if choice.get('disable_parallel_tool_use'):
            out['parallel_tool_calls'] = False
    return out


def parse_result(result, provider_label, upstream_error_fn, policy_code_fn, message_fn, failure_cls):
    """Convert an OpenAI Chat Completions response into an Anthropic Messages response."""
    if result.get('error'):
        raise upstream_error_fn(result['error'])
    choices = result.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise failure_cls(502, '{}: Antwort enthält keine Auswahl'.format(provider_label))
    choice = choices[0]
    finish = choice.get('finish_reason')
    if policy_code_fn(finish) or finish == 'content_filter':
        raise failure_cls(422, '{}: Antwort aus Inhaltsgründen blockiert'.format(provider_label))
    msg = choice.get('message')
    if not isinstance(msg, dict):
        raise failure_cls(502, '{}: ungültige Nachrichtenstruktur'.format(provider_label))
    if msg.get('refusal'):
        raise failure_cls(422, '{}: Anfrage abgelehnt'.format(provider_label))

    visible = []
    content = msg.get('content')
    if isinstance(content, str) and content:
        visible.append({'type': 'text', 'text': content})
    elif isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get('type') == 'text' and isinstance(part.get('text'), str):
                if part['text']:
                    visible.append({'type': 'text', 'text': part['text']})
            elif isinstance(part, dict) and part.get('type') == 'refusal':
                raise failure_cls(422, '{}: Anfrage abgelehnt'.format(provider_label))

    raw_calls = msg.get('tool_calls') or []
    if not isinstance(raw_calls, list):
        raise failure_cls(502, '{}: ungültige tool_calls'.format(provider_label))
    for call in raw_calls:
        if not isinstance(call, dict) or call.get('type', 'function') != 'function':
            raise failure_cls(502, '{}: nicht unterstützter Tool-Call-Typ'.format(provider_label))
        func = call.get('function')
        if not isinstance(func, dict) or not isinstance(func.get('name'), str) or not func['name']:
            raise failure_cls(502, '{}: unvollständiger Tool-Aufruf'.format(provider_label))
        args = parse_tool_arguments(func.get('arguments'))
        if args is None:
            raise failure_cls(502, '{}: ungültige Tool-Argumente'.format(provider_label))
        call_id = call.get('id') if isinstance(call.get('id'), str) and call.get('id') else (
            'toolu_{}_'.format(provider_label.lower()) + secrets.token_hex(10)
        )
        visible.append({'type': 'tool_use', 'id': call_id, 'name': func['name'], 'input': args})

    has_tools = any(b['type'] == 'tool_use' for b in visible)
    if finish == 'length' and has_tools:
        raise failure_cls(502, '{}: abgeschnittener Tool-Aufruf'.format(provider_label))
    if finish not in ('stop', 'tool_calls', 'length', 'function_call', None):
        raise failure_cls(502, '{}: unerwarteter Abschlussgrund ({})'.format(provider_label, finish))
    stop = 'max_tokens' if finish == 'length' else 'tool_use' if has_tools else 'end_turn'
    usage = result.get('usage') or {}
    return message_fn(visible, stop, usage.get('prompt_tokens'), usage.get('completion_tokens')), None
