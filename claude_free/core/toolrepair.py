"""Tool-Call-Schema-Reparatur und Anti-Loop-Steuerung für den Router (V8).

Verbessert die Zuverlässigkeit kostenloser und offener Modelle (z. B. OpenRouter/Groq/Gemini/Ollama):
- Repariert typische Typfehler in ``tool_use``-Argumenten strikt anhand von ``input_schema``
  (z. B. JSON-Strings statt Listen/Objekten, ``"true"`` statt ``True``, ``"42"`` statt ``42``).
- Injiziert einen nicht-mutierenden Anti-Loop-Hinweis in den System-Kontext, wenn ein Tool
  wiederholt identisch fehlschlägt.
"""
import json
import math
import re

LOOP_NOTE = (
    '[claude-free Anti-Loop] Das Tool "{tool}" ist zuletzt mehrfach mit identischem Fehler '
    'fehlgeschlagen. Wiederhole denselben Aufruf nicht unverändert: lies zuerst die genaue '
    'Fehlermeldung, prüfe Dateipfade/Parameter/Vorbedingungen und wähle einen geänderten Ansatz.'
)

_INT_RE = re.compile(r'^[+-]?\d+$')
_FLOAT_RE = re.compile(r'^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$')


def with_guidance(payload, note):
    """Gibt eine flache Kopie von ``payload`` mit angehängtem Systemhinweis zurück (ohne Mutation)."""
    if not isinstance(payload, dict) or not note:
        return payload
    updated = dict(payload)
    system = payload.get('system')
    if system is None:
        updated['system'] = note
    elif isinstance(system, str):
        updated['system'] = (system + '\n\n' + note) if system else note
    elif isinstance(system, list):
        updated['system'] = list(system) + [{'type': 'text', 'text': note}]
    return updated


def _schema_types(schema):
    if not isinstance(schema, dict):
        return set()
    t = schema.get('type')
    if isinstance(t, str):
        return {t}
    if isinstance(t, list):
        return {x for x in t if isinstance(x, str)}
    types = set()
    for key in ('anyOf', 'oneOf'):
        variants = schema.get(key)
        if isinstance(variants, list):
            for v in variants:
                types |= _schema_types(v)
    return types


def _coerce_value(value, schema):
    """Passt ``value`` an ``schema`` an; liefert ``(neuer_wert, anzahl_reparaturen)``."""
    if not isinstance(schema, dict):
        return value, 0
    types = _schema_types(schema)
    if not types:
        return value, 0
    if value is None and 'null' in types:
        return value, 0
    effective_types = types - {'null'}
    if not effective_types:
        return value, 0

    repaired = 0

    # 1) Stringified JSON für object / array
    if isinstance(value, str) and ('object' in effective_types or 'array' in effective_types) and 'string' not in effective_types:
        stripped = value.strip()
        if (stripped.startswith('{') and stripped.endswith('}')) or (stripped.startswith('[') and stripped.endswith(']')):
            try:
                parsed = json.loads(stripped)
                if (isinstance(parsed, dict) and 'object' in effective_types) or (isinstance(parsed, list) and 'array' in effective_types):
                    value = parsed
                    repaired += 1
            except ValueError:
                pass

    # 2) Einzelwert in Liste einpacken, wenn Schema strikt array erwartet
    if 'array' in effective_types and not isinstance(value, list) and value is not None and not (effective_types - {'array'}):
        item_schema = schema.get('items') if isinstance(schema.get('items'), dict) else {}
        item_types = _schema_types(item_schema)
        if not item_types or (isinstance(value, str) and 'string' in item_types) or (
            isinstance(value, bool) and 'boolean' in item_types
        ) or (isinstance(value, int) and not isinstance(value, bool) and ('integer' in item_types or 'number' in item_types)):
            value = [value]
            repaired += 1

    # 3) Boolean aus String
    if effective_types == {'boolean'} and isinstance(value, str):
        low = value.strip().lower()
        if low in ('true', '1', 'yes'):
            return True, repaired + 1
        if low in ('false', '0', 'no'):
            return False, repaired + 1

    # 4) Integer aus String oder ganzzahligem Float
    if effective_types == {'integer'}:
        if isinstance(value, str) and _INT_RE.match(value.strip()):
            return int(value.strip()), repaired + 1
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value), repaired + 1

    # 5) Number aus String
    if effective_types == {'number'} and isinstance(value, str) and _FLOAT_RE.match(value.strip()):
        num = float(value.strip())
        if math.isfinite(num):
            return num, repaired + 1

    # 6) String aus Zahl/Bool (nur wenn Schema strikt string verlangt)
    if effective_types == {'string'} and not isinstance(value, str):
        if isinstance(value, bool):
            return ('true' if value else 'false'), repaired + 1
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
            return str(value), repaired + 1

    # 7) Rekursive Reparatur für Objekte und Arrays
    if isinstance(value, dict) and isinstance(schema.get('properties'), dict):
        props = schema['properties']
        for k, prop_schema in props.items():
            if k in value:
                new_v, cnt = _coerce_value(value[k], prop_schema)
                if cnt:
                    value[k] = new_v
                    repaired += cnt
    elif isinstance(value, list) and isinstance(schema.get('items'), dict):
        item_schema = schema['items']
        for idx, elem in enumerate(value):
            new_e, cnt = _coerce_value(elem, item_schema)
            if cnt:
                value[idx] = new_e
                repaired += cnt

    return value, repaired


def repair_response(request_payload, response):
    """Repariert ``tool_use``-Eingaben in ``response`` anhand der Tool-Schemata aus ``request_payload``.

    Gibt die Anzahl reparierter Felder zurück.
    """
    tools = request_payload.get('tools') if isinstance(request_payload, dict) else None
    blocks = response.get('content') if isinstance(response, dict) else None
    if not isinstance(tools, list) or not isinstance(blocks, list):
        return 0
    schemas = {
        t['name']: t.get('input_schema')
        for t in tools
        if isinstance(t, dict) and isinstance(t.get('name'), str) and isinstance(t.get('input_schema'), dict)
    }
    if not schemas:
        return 0

    total = 0
    for block in blocks:
        if not isinstance(block, dict) or block.get('type') != 'tool_use':
            continue
        schema = schemas.get(block.get('name'))
        inp = block.get('input')
        if not isinstance(schema, dict) or not isinstance(inp, dict):
            continue
        new_inp, cnt = _coerce_value(inp, schema)
        if cnt and isinstance(new_inp, dict):
            block['input'] = new_inp
            total += cnt
    return total
