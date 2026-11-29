"""Local context budgeting and opt-in historical tool-output compaction.

No summary model, no disk content cache, no modification of Claude sessions.
"""
import hashlib
import json
import math
from collections import Counter


INPUT_FIELDS = ('messages', 'system', 'tools', 'tool_choice', 'thinking', 'output_config', 'output_format')
MIN_DUPLICATE_BYTES = 2048
MIN_STALE_READ_BYTES = 2048
MIN_BASH_TRIM_BYTES = 12000
BASH_HEAD_CHARS = 3000
BASH_TAIL_CHARS = 3000
PROTECTED_MESSAGES = 6
DEDUP_READ_ONLY_TOOLS = frozenset({'Read', 'Glob', 'Grep', 'LS'})


def encoded(value, sort_keys=False):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'),
                      sort_keys=sort_keys).encode('utf-8')


def finite_float(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('Non-finite JSON number')
    return result


def decoded(data):
    return json.loads(data, parse_float=finite_float, parse_constant=finite_float)


def byte_tokens(size):
    """Byte-based budgeting heuristic, not a provider tokenizer."""
    return max(1, (size + 2) // 3)


def input_tokens(value):
    return byte_tokens(len(encoded(value)))


def client_tokens(payload):
    # Count the original visible context so native Claude compaction is not delayed
    # by optional wire-only deduplication. Ignore non-context transport metadata.
    return input_tokens({k: payload[k] for k in INPUT_FIELDS if k in payload})


def provider_tokens(payload, size=None):
    """Estimate the adapted request plus its actual requested output allowance."""
    if 'generationConfig' in payload:
        output = payload['generationConfig'].get('maxOutputTokens', 4096)
    else:
        output = payload.get('max_output_tokens', payload.get('max_tokens', 4096))
    return (input_tokens(payload) if size is None else byte_tokens(size)) + output


def parts(content):
    return content if isinstance(content, list) else []


def text_result(block):
    # Exact text only; never flatten mixed media, metadata, or failed tool calls.
    if block.get('is_error') is not None and block.get('is_error') is not False:
        return None
    if set(block) - {'type', 'tool_use_id', 'content', 'is_error', 'cache_control'}:
        return None
    content = block.get('content')
    if isinstance(content, str):
        return content
    if (isinstance(content, list) and len(content) == 1 and
            isinstance(content[0], dict) and set(content[0]) == {'type', 'text'} and
            content[0]['type'] == 'text' and isinstance(content[0]['text'], str)):
        return content[0]['text']
    return None


def _protected_cutoff(messages):
    cutoff = max(0, len(messages) - PROTECTED_MESSAGES)
    user_turns = [i for i, m in enumerate(messages) if m['role'] == 'user' and
                  (isinstance(m['content'], str) or any(b.get('type') == 'text' for b in parts(m['content'])))]
    if user_turns:
        cutoff = min(cutoff, user_turns[max(0, len(user_turns) - 2)])
    return cutoff


def _unique_tool_maps(messages):
    ids = Counter(b.get('id') for m in messages if m['role'] == 'assistant'
                  for b in parts(m['content']) if b.get('type') == 'tool_use' and isinstance(b.get('id'), str))
    results = Counter(b.get('tool_use_id') for m in messages if m['role'] == 'user'
                      for b in parts(m['content']) if b.get('type') == 'tool_result' and isinstance(b.get('tool_use_id'), str))
    return ids, results


def deduplicate_reads(payload):
    """Only replace older repeated, identical successful Read results.

    Keep an earlier literal anchor and all recent messages; match exact arguments
    as well as result. Recompute from the original transcript on every request.
    Returns a new request only when something actually changes.
    """
    return optimize_context(payload, compact_reads=True)


def _read_scope_key(args):
    """Return a canonical key for a Read call's file path and slice range."""
    path = args.get('file_path')
    if not isinstance(path, str) or not path:
        return None
    offset = args.get('offset')
    limit = args.get('limit')
    if offset is None and limit is None:
        return (path, None, None)
    return (path, offset, limit)


def optimize_context(payload, compact_reads=False, compact_stale_reads=False,
                     compact_tool_duplicates=False, trim_old_bash=False):
    """Apply opt-in wire-only context optimizations outside the protected recent window.

    Never mutates the original payload or Claude session transcript.
    Returns (updated_payload, compacted_block_count, saved_json_bytes).
    """
    if not (compact_reads or compact_stale_reads or compact_tool_duplicates or trim_old_bash):
        return payload, 0, 0

    messages = payload['messages']
    cutoff = _protected_cutoff(messages)
    if cutoff <= 0:
        return payload, 0, 0

    ids, results = _unique_tool_maps(messages)
    allowed_dedup_tools = DEDUP_READ_ONLY_TOOLS if compact_tool_duplicates else ({'Read'} if compact_reads else set())

    # Collect all unique tool_use metadata across the full transcript so stale-read
    # detection can verify that a newer full Read of the same file/range exists later.
    all_calls = {}
    newer_read_by_scope = {}
    newer_full_read_by_path = {}
    for i, m in enumerate(messages):
        if m['role'] == 'assistant':
            for b in parts(m['content']):
                if b.get('type') != 'tool_use':
                    continue
                ident = b.get('id')
                name = b.get('name')
                args = b.get('input')
                if isinstance(ident, str) and ids[ident] == 1 and isinstance(name, str) and isinstance(args, dict):
                    all_calls[ident] = (name, args)
        elif compact_stale_reads and m['role'] == 'user':
            for b in parts(m['content']):
                if b.get('type') != 'tool_result':
                    continue
                ident = b.get('tool_use_id')
                if not isinstance(ident, str) or ident not in all_calls or results[ident] != 1:
                    continue
                name, args = all_calls[ident]
                if name != 'Read':
                    continue
                raw = text_result(b)
                if raw is None:
                    continue
                scope = _read_scope_key(args)
                if scope is not None:
                    newer_read_by_scope[scope] = (i, ident)
                    if scope[1] is None and scope[2] is None:
                        newer_full_read_by_path[scope[0]] = (i, ident)

    anchors = {}
    changes = {}
    saved = 0

    for i, m in enumerate(messages[:cutoff]):
        if m['role'] != 'user':
            continue
        for j, b in enumerate(parts(m['content'])):
            if b.get('type') != 'tool_result':
                continue
            ident = b.get('tool_use_id')
            if not isinstance(ident, str) or ident not in all_calls or results[ident] != 1:
                continue
            tool_name, args = all_calls[ident]
            raw = text_result(b)
            if raw is None:
                continue
            data = raw.encode('utf-8')
            replacement = None

            # 1. Exact deduplication for Read (and optionally Glob/Grep/LS).
            if tool_name in allowed_dedup_tools and len(data) >= MIN_DUPLICATE_BYTES:
                if tool_name != 'Read' or isinstance(args.get('file_path'), str):
                    args_key = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
                    signature = (tool_name, args_key, hashlib.sha256(data).digest())
                    if signature not in anchors:
                        anchors[signature] = (ident, raw)
                    else:
                        anchor, original = anchors[signature]
                        if raw == original:
                            marker = (
                                '[claude-free: historical {} result was byte-for-byte identical '
                                'to the earlier full tool_result with tool_use_id {}; '
                                'use that earlier result as the content of this result.]'
                            ).format(tool_name, json.dumps(anchor))
                            replacement = dict(b, content=marker)

            # 2. Stale-Read compaction: an older Read superseded by a newer Read of the same scope/full file.
            if replacement is None and compact_stale_reads and tool_name == 'Read' and len(data) >= MIN_STALE_READ_BYTES:
                scope = _read_scope_key(args)
                if scope is not None:
                    latest = newer_read_by_scope.get(scope)
                    latest_full = newer_full_read_by_path.get(scope[0])
                    superseding = None
                    if latest and latest[0] > i and latest[1] != ident:
                        superseding = latest[1]
                    elif latest_full and latest_full[0] > i and latest_full[1] != ident:
                        superseding = latest_full[1]
                    if superseding is not None:
                        marker = (
                            '[claude-free: historical Read of {} was superseded by a newer '
                            'Read in tool_use_id {}; refer to that newer result.]'
                        ).format(json.dumps(scope[0], ensure_ascii=False), json.dumps(superseding))
                        replacement = dict(b, content=marker)

            # 3. Historical Bash output trimming (head + tail preserved, middle omitted).
            if replacement is None and trim_old_bash and tool_name == 'Bash' and len(data) >= MIN_BASH_TRIM_BYTES:
                if len(raw) > BASH_HEAD_CHARS + BASH_TAIL_CHARS + 200:
                    omitted = len(raw) - BASH_HEAD_CHARS - BASH_TAIL_CHARS
                    trimmed = (
                        raw[:BASH_HEAD_CHARS]
                        + '\n[claude-free: {} middle characters of historical Bash output omitted]\n'.format(omitted)
                        + raw[-BASH_TAIL_CHARS:]
                    )
                    replacement = dict(b, content=trimmed)

            if replacement is not None:
                delta = len(encoded(b)) - len(encoded(replacement))
                if delta > 0:
                    changes.setdefault(i, {})[j] = replacement
                    saved += delta

    if not changes:
        return payload, 0, 0
    updated = list(messages)
    for i, replacements in changes.items():
        content = list(messages[i]['content'])
        for j, replacement in replacements.items():
            content[j] = replacement
        updated[i] = dict(messages[i], content=content)
    return dict(payload, messages=updated), sum(map(len, changes.values())), saved
