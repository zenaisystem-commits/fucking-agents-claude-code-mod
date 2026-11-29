import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from claude_free.cli import launcher as app
from claude_free.core import context_optimizer as ctx
from claude_free.adapters import openai_adapter
from claude_free.core import review
from claude_free.core import router as r
from test_router import CONFIG, TOOL, req, or_text, gem_text, grok_text


def openai_text(text='done', finish='stop'):
    return {
        'choices': [{'finish_reason': finish, 'message': {'role': 'assistant', 'content': text}}],
        'usage': {'prompt_tokens': 11, 'completion_tokens': 5},
    }


def openai_tool(name='ping', args='{"value":"ok"}', call_id='call_oai_1', finish='tool_calls'):
    return {
        'choices': [{
            'finish_reason': finish,
            'message': {
                'role': 'assistant',
                'content': None,
                'tool_calls': [{'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': args}}],
            },
        }],
        'usage': {'prompt_tokens': 15, 'completion_tokens': 9},
    }


def provider_for_url(url):
    if 'googleapis.com' in url:
        return 'gemini'
    if 'api.x.ai' in url:
        return 'grok'
    if 'api.groq.com' in url:
        return 'groq'
    if '127.0.0.1:11434' in url or 'localhost:11434' in url:
        return 'ollama'
    return 'openrouter'


class V7ProviderAndAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.calls = []

    def test_groq_opt_in_key_and_allowlist(self):
        cfg = {'GROQ_API_KEY': 'gsk_valid_key_123'}
        self.assertEqual(r.active(cfg), {})
        cfg['groq_free_tier_confirmed'] = True
        active = r.active(cfg)
        self.assertIn('groq', active)
        self.assertEqual(active['groq']['model'], 'llama-3.3-70b-versatile')
        self.assertFalse(r.valid_key('groq', 'not-a-groq-key'))
        with self.assertRaises(r.Failure):
            r.active(dict(cfg, routing={'groq': {'model': 'paid-proprietary-model'}}))

    def test_ollama_strict_loopback_validation(self):
        cfg = {'ollama_enabled': True}
        active = r.active(cfg)
        self.assertIn('ollama', active)
        self.assertEqual(active['ollama']['base_url'], r.OLLAMA_DEFAULT_URL)
        for bad_url in (
            'https://api.openai.com/v1/chat/completions',
            'http://192.168.1.10:11434/v1/chat/completions',
            'http://user:pass@127.0.0.1:11434/v1/chat/completions',
            'file:///etc/passwd',
        ):
            with self.assertRaises(r.Failure):
                r.active(dict(cfg, routing={'ollama': {'base_url': bad_url}}))
        for good_url in (
            'http://127.0.0.1:11434/v1/chat/completions',
            'http://localhost:1234/v1/chat/completions',
            'http://[::1]:11434/v1/chat/completions',
        ):
            self.assertTrue(openai_adapter.valid_loopback_url(good_url))

    def test_groq_and_ollama_full_tool_cycle(self):
        for name, cfg in (
            ('groq', {'GROQ_API_KEY': 'gsk_test123', 'groq_free_tier_confirmed': True}),
            ('ollama', {'ollama_enabled': True}),
        ):
            with tempfile.TemporaryDirectory() as d:
                seen = []

                def transport(url, key, payload, **kw):
                    seen.append((provider_for_url(url), payload, kw))
                    if len(seen) == 1:
                        return openai_tool('ping', '{"value":"ok"}', 'call_1')
                    self.assertTrue(any(m.get('role') == 'tool' and m.get('tool_call_id') == 'call_1' for m in payload['messages']))
                    return openai_text('pong-result')

                router = r.Router(cfg, Path(d), transport=transport)
                first = req(tools=[TOOL], tool_choice={'type': 'tool', 'name': 'ping'})
                resp1 = router.route(first)
                self.assertEqual(resp1['stop_reason'], 'tool_use')
                self.assertEqual(resp1['content'][0]['input'], {'value': 'ok'})
                follow = dict(first, tool_choice={'type': 'none'}, messages=first['messages'] + [
                    {'role': 'assistant', 'content': resp1['content']},
                    {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'call_1', 'content': 'pong-result'}]},
                ])
                resp2 = router.route(follow)
                self.assertEqual(resp2['content'][0]['text'], 'pong-result')
                self.assertEqual([x[0] for x in seen], [name, name])
                if name == 'ollama':
                    self.assertTrue(seen[0][2].get('local'))

    def test_resilient_tool_argument_parsing(self):
        self.assertEqual(openai_adapter.parse_tool_arguments(None), {})
        self.assertEqual(openai_adapter.parse_tool_arguments(''), {})
        self.assertEqual(openai_adapter.parse_tool_arguments('```json\n{"a": 1}\n```'), {'a': 1})
        self.assertEqual(openai_adapter.parse_tool_arguments(json.dumps('{"a": 2}')), {'a': 2})
        self.assertIsNone(openai_adapter.parse_tool_arguments('[1, 2, 3]'))
        self.assertIsNone(openai_adapter.parse_tool_arguments('{broken'))

    def test_openai_refusal_never_retried(self):
        cfg = {'GROQ_API_KEY': 'gsk_test', 'groq_free_tier_confirmed': True, 'OPENROUTER_API_KEY': 'sk-or-test'}
        calls = []

        def transport(url, key, payload, **kw):
            calls.append(provider_for_url(url))
            return {'choices': [{'finish_reason': 'content_filter', 'message': {'role': 'assistant', 'content': ''}}]}

        router = r.Router(cfg, self.base, transport=transport, strategy='speed')
        with self.assertRaises(r.Failure) as cm:
            router.route(req())
        self.assertEqual(cm.exception.status, 422)
        self.assertEqual(len(calls), 1)


class V7StrategyAndSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.full_cfg = dict(
            CONFIG,
            GROQ_API_KEY='gsk_test123',
            groq_free_tier_confirmed=True,
            ollama_enabled=True,
        )

    def _transport(self, calls):
        def fn(url, key, payload, **kw):
            name = provider_for_url(url)
            calls.append(name)
            return {
                'openrouter': or_text,
                'gemini': gem_text,
                'grok': grok_text,
                'groq': openai_text,
                'ollama': openai_text,
            }[name]()
        return fn

    def test_local_first_strategy_prefers_ollama_and_falls_back(self):
        calls = []

        def transport(url, key, payload, **kw):
            name = provider_for_url(url)
            calls.append(name)
            if name == 'ollama':
                raise r.Failure(502, 'ollama offline')
            return self._transport([])(url, key, payload, **kw)

        router = r.Router(self.full_cfg, self.base, transport=transport, strategy='local-first')
        router.route(req('Hallo'))
        self.assertEqual(calls[0], 'ollama')
        self.assertEqual(len(calls), 2)
        summary = router.session_summary()
        self.assertEqual(summary['failovers'], 1)

    def test_speed_strategy_prefers_groq(self):
        calls = []
        router = r.Router(self.full_cfg, self.base, transport=self._transport(calls), strategy='speed')
        router.route(req('Hallo'))
        self.assertEqual(calls, ['groq'])

    def test_free_only_strategy_excludes_grok(self):
        router = r.Router(self.full_cfg, self.base, transport=self._transport([]), strategy='free-only')
        self.assertNotIn('grok', router.providers)
        self.assertIn('groq', router.providers)
        self.assertIn('ollama', router.providers)

    def test_forced_provider_pinning(self):
        calls = []
        router = r.Router(self.full_cfg, self.base, transport=self._transport(calls), forced_provider='ollama')
        router.route(req('Review: Prüfe Architektur'))
        self.assertEqual(calls, ['ollama'])

    def test_reset_cooldowns_preserves_quotas(self):
        providers = r.active({'OPENROUTER_API_KEY': 'sk-or-test'})
        ledger = r.Ledger(self.base)
        name, ticket, _ = ledger.reserve(providers, set())
        ledger.outcome(name, r.Failure(429, 'rate limit', 300))
        self.assertGreater(ledger.status(providers)['openrouter']['cooldown_seconds'], 0)
        cleared = ledger.reset_cooldowns()
        self.assertEqual(cleared, ['openrouter'])
        status = ledger.status(providers)['openrouter']
        self.assertEqual(status['cooldown_seconds'], 0)
        self.assertEqual(status['requests_24h'], 1)


class V7ContextAndReviewTests(unittest.TestCase):
    def _make_history(self, pairs):
        msgs = [{'role': 'user', 'content': 'Initial prompt'}]
        for idx, (tool_name, tool_input, tool_output) in enumerate(pairs):
            cid = 'call_{}'.format(idx)
            msgs.append({'role': 'assistant', 'content': [{'type': 'tool_use', 'id': cid, 'name': tool_name, 'input': tool_input}]})
            msgs.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': cid, 'content': tool_output}]})
        # Append recent protected turns
        msgs.extend([
            {'role': 'user', 'content': 'Turn A'},
            {'role': 'assistant', 'content': 'Reply A'},
            {'role': 'user', 'content': 'Turn B'},
            {'role': 'assistant', 'content': 'Reply B'},
            {'role': 'user', 'content': 'Turn C'},
            {'role': 'assistant', 'content': 'Reply C'},
            {'role': 'user', 'content': 'Turn D'},
        ])
        return {'model': r.MODEL, 'max_tokens': 512, 'messages': msgs}

    def test_stale_read_compaction(self):
        old_text = 'v1 ' * 1200
        new_text = 'v2 ' * 1200
        payload = self._make_history([
            ('Read', {'file_path': '/app/main.py'}, old_text),
            ('Edit', {'file_path': '/app/main.py'}, 'edited'),
            ('Read', {'file_path': '/app/main.py'}, new_text),
        ])
        updated, count, saved = ctx.optimize_context(payload, compact_stale_reads=True)
        self.assertEqual(count, 1)
        self.assertGreater(saved, 2500)
        first_result = updated['messages'][2]['content'][0]['content']
        third_result = updated['messages'][6]['content'][0]['content']
        self.assertIn('superseded by a newer Read', first_result)
        self.assertEqual(third_result, new_text)

    def test_grep_and_glob_duplicate_compaction(self):
        blob = 'match line\n' * 300
        payload = self._make_history([
            ('Grep', {'pattern': 'TODO', 'path': '.'}, blob),
            ('Grep', {'pattern': 'TODO', 'path': '.'}, blob),
        ])
        updated, count, saved = ctx.optimize_context(payload, compact_tool_duplicates=True)
        self.assertEqual(count, 1)
        self.assertGreater(saved, 2000)
        self.assertIn('historical Grep result', updated['messages'][4]['content'][0]['content'])

    def test_historical_bash_trimming(self):
        huge = 'HEAD_MARKER\n' + ('x' * 15000) + '\nTAIL_MARKER'
        payload = self._make_history([('Bash', {'command': 'pytest'}, huge)])
        updated, count, saved = ctx.optimize_context(payload, trim_old_bash=True)
        self.assertEqual(count, 1)
        self.assertGreater(saved, 8000)
        trimmed = updated['messages'][2]['content'][0]['content']
        self.assertTrue(trimmed.startswith('HEAD_MARKER'))
        self.assertTrue(trimmed.endswith('TAIL_MARKER'))
        self.assertIn('middle characters of historical Bash output omitted', trimmed)

    def test_review_accepts_fenced_json_but_still_rejects_invalid(self):
        fenced = '```json\n{"findings": ["Randfall bei leerer Eingabe fehlt."]}\n```'
        msg = r.message([{'type': 'text', 'text': fenced}], 'end_turn')
        self.assertEqual(review.findings(msg), ['Randfall bei leerer Eingabe fehlt.'])
        bad = '```json\n{"findings": ["ok"], "extra": true}\n```'
        self.assertIsNone(review.findings(r.message([{'type': 'text', 'text': bad}], 'end_turn')))


class V7CliTests(unittest.TestCase):
    def test_parse_launch_options(self):
        opts, rest = app.parse_launch_options([
            '--provider', 'groq', '--strategy', 'speed', '--context', '65536', '--review', '-p', 'Test'
        ])
        for k, v in {'provider': 'groq', 'strategy': 'speed', 'context_window': 65536, 'review': True}.items():
            self.assertEqual(opts[k], v)
        self.assertEqual(app.cli_args(rest), ['--print', '--', 'Test'])
        with self.assertRaises(app.Error):
            app.parse_launch_options(['--context', '1000'])
        with self.assertRaises(app.Error):
            app.parse_launch_options(['--strategy', 'unknown'])

    def test_env_for_custom_context_and_cleans_groq_ollama(self):
        env = app.env_for('tok', {'GROQ_API_KEY': 'gsk_secret', 'OLLAMA_HOST': 'bad'}, 'http://127.0.0.1:9999', context_window=65536)
        self.assertNotIn('GROQ_API_KEY', env)
        self.assertNotIn('OLLAMA_HOST', env)
        self.assertEqual(env['CLAUDE_CODE_MAX_CONTEXT_TOKENS'], '65536')
        self.assertEqual(env['CLAUDE_CODE_AUTO_COMPACT_WINDOW'], '65536')

    def test_pretty_status_and_models_output(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            app.write_json(base / 'config.json', {'OPENROUTER_API_KEY': 'sk-or-test', 'ollama_enabled': True})
            buf = io.StringIO()
            with patch.object(app, 'BASE', base), redirect_stdout(buf):
                app.main(['--models'])
                app.main(['--status', '--pretty'])
            out = buf.getvalue()
            self.assertIn('[aktiv]  openrouter', out)
            self.assertIn('[aktiv]  ollama', out)
            self.assertIn('Anbieterstatus', out)


if __name__ == '__main__':
    unittest.main()
