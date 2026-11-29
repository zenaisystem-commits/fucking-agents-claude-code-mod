import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from claude_free.cli import launcher as app
import install as installer

KEY = 'sk-or-v1-test'

class LauncherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        self.base = self.home/'v5'
        self.legacy = self.home/'v4.json'
        for p in (patch.object(app, 'BASE', self.base), patch.object(app, 'LEGACY', self.legacy), patch.dict(os.environ, {}, clear=True)):
            p.start(); self.addCleanup(p.stop)

    def test_key_format(self):
        self.assertTrue(app.valid_key(KEY))
        for x in ('', None, 'sk-other', 'sk-or-v1-foo\nbar'):
            self.assertFalse(app.valid_key(x))

    def test_atomic_save_and_priority(self):
        app.write_json(self.base/'config.json', {'OPENROUTER_API_KEY':KEY})
        self.assertEqual(stat.S_IMODE((self.base/'config.json').stat().st_mode), 0o600)
        os.environ['OPENROUTER_API_KEY'] = 'sk-or-v1-other'
        self.assertEqual(app.load_config()['OPENROUTER_API_KEY'], KEY)

    def test_v4_migration(self):
        app.write_json(self.legacy, {'OPENROUTER_API_KEY': KEY, 'free_model': 'paid', 'GEMINI_API_KEY': 'do-not-copy'})
        self.assertEqual(app.load_config(), {'OPENROUTER_API_KEY': KEY})
        self.assertEqual(app.read_json(self.base/'config.json'), {'OPENROUTER_API_KEY': KEY})
        self.assertIn('GEMINI_API_KEY', app.read_json(self.legacy))

    def test_disabled_key_not_reimported(self):
        os.environ['OPENROUTER_API_KEY'] = KEY
        app.write_json(self.base/'config.json', {'OPENROUTER_API_KEY':'','GEMINI_API_KEY':'fake','gemini_free_project_confirmed':True})
        self.assertEqual(app.load_config()['OPENROUTER_API_KEY'], '')

    def test_invalid_config(self):
        self.base.mkdir(); (self.base/'config.json').write_text('[]')
        with self.assertRaises(app.Error): app.load_config()

    def test_environment_clean(self):
        env = app.env_for(KEY, {'PATH':'/x', 'CLAUDE_CODE_USE_VERTEX':'1', 'ANTHROPIC_AUTH_TOKEN':'wrong', 'ANTHROPIC_API_KEY':'wrong', 'CLAUDE_CODE_SUBAGENT_MODEL':'paid', 'OPENROUTER_API_KEY':'other', 'GEMINI_API_KEY':'wrong'})
        self.assertEqual(env['PATH'], '/x')
        self.assertNotIn('CLAUDE_CODE_USE_VERTEX', env)
        self.assertNotIn('GEMINI_API_KEY', env)
        self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], KEY)
        self.assertEqual(env['ANTHROPIC_API_KEY'], '')
        self.assertEqual(env['ANTHROPIC_BASE_URL'], 'http://127.0.0.1:9')
        self.assertTrue(all(env[k] == app.MODEL for k in app.ROLES))

    def test_allowlist_and_cli(self):
        cmd = app.command('/fake/claude', app.cli_args(['-p','--model paid']))
        self.assertEqual(cmd[-3:], ['--print','--','--model paid'])
        self.assertEqual(json.loads(cmd[cmd.index('--settings')+1])['availableModels'], [app.MODEL])
        for args in (['--model','paid'], ['--settings=x'], ['--dangerously-skip-permissions'], ['--continue','--model','paid']):
            with self.assertRaises(app.Error): app.cli_args(args)

    def test_profile_conflict(self):
        app.write_json(self.base/'agent/settings.json', {'apiKeyHelper':'bad'})
        with self.assertRaises(app.Error): app.prepare_agent()

    def test_tool_call_valid(self):
        from unittest.mock import Mock
        call = {'type':'tool_use','name':'ping','id':'tool_1','input':{'value':'ok'}}
        send=Mock(side_effect=[{'content':[call]},{'content':[{'type':'text','text':'CF_abc'}]}])
        with patch.object(app.secrets,'token_hex',return_value='abc'):
            app.tool_test(send)
        self.assertEqual(send.call_count, 2)
        follow = send.call_args.args[0]
        self.assertEqual(follow['model'], app.MODEL)
        self.assertEqual(follow['messages'][-1]['content'][0]['tool_use_id'], 'tool_1')
        self.assertEqual(follow['messages'][-1]['content'][0]['content'], 'CF_abc')

    def test_tool_call_invalid(self):
        for content in ([{'type':'text','text':'ok'}], None, [{'type':'tool_use','name':'ping','input':{'value':'ok'}}]):
            with self.assertRaises(app.Error): app.tool_test(lambda p:{'content':content})

    def test_tool_result_wrong(self):
        from unittest.mock import Mock
        call = {'type':'tool_use','name':'ping','id':'tool_1','input':{'value':'ok'}}
        with self.assertRaisesRegex(app.Error,'Tool-Ergebnis'):
            app.tool_test(Mock(side_effect=[{'content':[call]},{'content':[{'type':'text','text':'incorrect'}]}]))

    def test_restrictive_project_rules(self):
        project = self.home/'project'; child = project/'src'; child.mkdir(parents=True)
        app.write_json(project/'.claude/settings.json', {'permissions':{'deny':['Read(.env)'],'allow':['Bash(*)']},'env':{'ANTHROPIC_MODEL':'paid'}})
        app.write_json(project/'.claude/settings.local.json', {'permissions':{'ask':['Bash(git push *)'],'deny':['Read(.env)']}})
        rules = app.restrictive_project_rules(child)
        self.assertEqual(rules, {'deny':['Read(.env)'],'ask':['Bash(git push *)']})
        cmd = app.command('/fake/claude',[],rules)
        settings = json.loads(cmd[cmd.index('--settings')+1])
        self.assertNotIn('allow',settings['permissions'])
        self.assertNotIn('env',settings)

    def test_sandbox_conflict(self):
        project = self.home/'project'; project.mkdir()
        app.write_json(project/'.claude/settings.json', {'sandbox':{'enabled':True}})
        with self.assertRaisesRegex(app.Error,'Sandbox'): app.restrictive_project_rules(project)

    def test_resume(self):
        self.assertEqual(app.cli_args(['--resume']),['--resume'])
        session='550e8400-e29b-41d4-a716-446655440000'
        self.assertEqual(app.cli_args(['--resume',session]),['--resume',session])
        self.assertEqual(app.cli_args(['--continue','-p','hello']),['--continue','--print','--','hello'])
        with self.assertRaises(app.Error): app.cli_args(['--resume','--model=paid'])

    def test_config_symlink_rejected(self):
        self.base.mkdir(); target=self.home/'target'; target.write_text('secret')
        (self.base/'config.json').symlink_to(target)
        with self.assertRaises(app.Error): app.load_config()
        with self.assertRaises(app.Error): app.write_json(self.base/'config.json', {'OPENROUTER_API_KEY':KEY})
        self.assertEqual(target.read_text(),'secret')

    def test_launch(self):
        app.write_json(self.base/'config.json', {'OPENROUTER_API_KEY':KEY})
        with patch.object(app,'executable',return_value='/fake/claude'), patch.object(app,'auth_hint'), patch.object(app.subprocess,'run',return_value=subprocess.CompletedProcess([],0)) as run:
            app.main([])
            args = run.call_args.args[0]; env = run.call_args.kwargs['env']
            self.assertEqual(args[0],'/fake/claude'); self.assertEqual(args[-2:],['--model',app.MODEL]); self.assertNotEqual(env['ANTHROPIC_AUTH_TOKEN'],KEY)
            self.assertTrue(env['ANTHROPIC_BASE_URL'].startswith('http://127.0.0.1:'))

    def test_doctor_checks_real_client(self):
        app.write_json(self.base/'config.json', {'OPENROUTER_API_KEY':KEY})
        with patch.object(app,'executable',return_value='/fake/claude'), patch.object(app,'auth_hint'), patch.object(app,'tool_test'), patch.object(app.platform,'platform',return_value='TestOS'), patch.object(app.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'2.1.332','')), patch.object(app,'cli_probe') as probe:
            app.doctor()
            probe.assert_called_once(); self.assertEqual(probe.call_args.args[0],'/fake/claude'); self.assertNotEqual(probe.call_args.args[1],KEY); self.assertTrue(probe.call_args.kwargs['gateway_url'].startswith('http://127.0.0.1:'))

    def test_cli_probe_read_and_isolation(self):
        def fake_run(args, **kw):
            self.assertEqual(args[args.index('--tools')+1], 'Read')
            self.assertIn('--strict-mcp-config',args)
            self.assertIn('--no-session-persistence',args)
            self.assertEqual(args[args.index('--setting-sources')+1], '')
            self.assertNotEqual(kw['env']['CLAUDE_CONFIG_DIR'],str(self.base/'agent'))
            token=(Path(kw['cwd'])/'probe.txt').read_text()
            self.assertNotIn(token,' '.join(args))
            return subprocess.CompletedProcess(args,0,json.dumps({'result':token,'is_error':False}),'')
        with patch.object(app.subprocess,'run',side_effect=fake_run): app.cli_probe('/fake/claude','local-token','http://127.0.0.1:9')

    def test_cli_probe_wrong_answer(self):
        with patch.object(app.subprocess,'run',return_value=subprocess.CompletedProcess([],0,'{"result":"wrong"}','')):
            with self.assertRaises(app.Error): app.cli_probe('/fake/claude','local-token','http://127.0.0.1:9')

    def test_cli_probe_error_sanitized(self):
        with patch.object(app.subprocess,'run',return_value=subprocess.CompletedProcess([],1,'',KEY+' HTTP 429')):
            with self.assertRaisesRegex(app.Error,'429') as ctx: app.cli_probe('/fake/claude','local-token','http://127.0.0.1:9')
            self.assertNotIn(KEY,str(ctx.exception))

class InstallTests(unittest.TestCase):
    def test_migration_idempotence_and_uninstall(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d); bin = home/'.local/bin'; bin.mkdir(parents=True)
            for name in ('claude-free','claude-setup','claude-wend'):
                (bin/name).write_text('#!/bin/bash\n'+installer.V4+'\n')
            (bin/'claude-gemini').write_text('unrelated')
            installer.install(ROOT,Path(sys.executable),home)
            self.assertFalse((bin/'claude-setup').exists())
            self.assertFalse((bin/'claude-wend').exists())
            self.assertEqual((bin/'claude-gemini').read_text(),'unrelated')
            self.assertTrue(installer.owned(bin/'claude-free',installer.V5))
            self.assertEqual(len(list((home/'.local/share/claude-free/backups').glob('*/claude-wend'))),1)
            installer.install(ROOT,Path(sys.executable),home)
            self.assertEqual((home/'.bashrc').read_text().count('claude-free-v5'),1)
            env=dict(os.environ,HOME=str(home))
            result=subprocess.check_output([str(bin/'claude-free'),'--version'],env=env,text=True)
            self.assertEqual(result.strip(),app.VERSION)
            subprocess.run(['bash',str(ROOT/'uninstall.sh')],env=env,check=True)
            self.assertFalse((bin/'claude-free').exists())
            self.assertTrue((bin/'claude-gemini').exists())

    def test_upgrade_preserves_data_and_backs_up_code(self):
        with tempfile.TemporaryDirectory() as d:
            home=Path(d); base=home/'.local/share/claude-free'; base.mkdir(parents=True)
            (base/'claude_free.py').write_text('# old v5')
            app.write_json(base/'config.json', {'OPENROUTER_API_KEY':KEY})
            session=base/'agent/projects/test.jsonl'; session.parent.mkdir(parents=True); session.write_text('old-session')
            installer.install(ROOT,Path(sys.executable),home)
            self.assertEqual(app.read_json(base/'config.json')['OPENROUTER_API_KEY'],KEY)
            self.assertEqual(session.read_text(),'old-session')
            backups=list((base/'backups').glob('*/claude_free.py'))
            self.assertEqual(len(backups),1)
            self.assertEqual(backups[0].read_text(),'# old v5')
            installer.install(ROOT,Path(sys.executable),home)
            self.assertEqual(len(list((base/'backups').glob('*/claude_free.py'))),1)

    def test_installed_exec_with_fake_claude(self):
        with tempfile.TemporaryDirectory() as d:
            home=Path(d); bin=home/'.local/bin'; bin.mkdir(parents=True)
            fake=bin/'claude'
            fake.write_text('#!/bin/sh\nprintf "%s\\n" "$ANTHROPIC_BASE_URL" "$ANTHROPIC_MODEL" "${CLAUDE_CODE_USE_VERTEX-unset}" "$@"\n'); fake.chmod(0o700)
            installer.install(ROOT,Path(sys.executable),home)
            app.write_json(home/'.local/share/claude-free/config.json',{'OPENROUTER_API_KEY':KEY})
            env=dict(os.environ,HOME=str(home),PATH=str(bin)+':'+os.environ['PATH'],CLAUDE_CODE_USE_VERTEX='1')
            result=subprocess.check_output([str(bin/'claude-free'),'-p','hello'],env=env,text=True)
            self.assertRegex(result, r'http://127\.0\.0\.1:\d+\n'+app.MODEL+r'\nunset\n')
            self.assertTrue(result.endswith('--print\n--\nhello\n'))
            self.assertNotIn(KEY,result)

if __name__ == '__main__': unittest.main()
