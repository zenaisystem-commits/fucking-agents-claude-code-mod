#!/usr/bin/env python3
"""Main CLI launcher for Claude Free (delegates setup and formatting to dedicated modules)."""
from contextlib import contextmanager
import fcntl
import json
import os
import platform
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from claude_free.agent import autonomy
from claude_free.agent import mission
from claude_free.agent import pack
from claude_free.agent import taskboard
from claude_free.agent import workspace
from claude_free.cli import formatters
from claude_free.cli import setup_wizard
from claude_free.core import agent_memory
from claude_free.core import audit_log
from claude_free.core import eval_runner
from claude_free.core import router
from claude_free.operators import adb_operator
from claude_free.operators import firmware_analyzer
from claude_free.operators import hardware_bridge
from claude_free.operators import hardware_operator
from claude_free.operators import hw_doctor
from claude_free.operators import legacy_kiosk
from claude_free.operators import net_security_auditor
from claude_free.operators import obd_operator

VERSION = router.VERSION
BASE = Path.home() / '.local/share/claude-free'
LEGACY = Path.home() / '.local/share/claude-universal/config.json'
MODEL = router.MODEL
DEFAULT_CONTEXT_WINDOW = setup_wizard.DEFAULT_CONTEXT_WINDOW
MIN_CONTEXT_WINDOW = setup_wizard.MIN_CONTEXT_WINDOW
MAX_CONTEXT_WINDOW = setup_wizard.MAX_CONTEXT_WINDOW
OPERATOR_SYSTEM_PROMPT = formatters.OPERATOR_SYSTEM_PROMPT
ROLES = ('ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_OPUS_MODEL',
         'ANTHROPIC_DEFAULT_SONNET_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL',
         'ANTHROPIC_DEFAULT_FABLE_MODEL', 'ANTHROPIC_SMALL_FAST_MODEL',
         'CLAUDE_CODE_SUBAGENT_MODEL')


class Error(Exception):
    pass


def read_json(path):
    if path.is_symlink():
        raise Error('Symbolischer Link als Konfiguration nicht zulässig: ' + str(path))
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except (ValueError, OSError):
        raise Error('Konfiguration nicht lesbar: ' + str(path)) from None


def write_json(path, value):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.is_symlink():
        raise Error('Symbolischer Link als Konfiguration nicht zulässig: ' + str(path))
    fd, temp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            json.dump(value, out, indent=2)
            out.write('\n')
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def valid_key(value):
    return router.valid_key('openrouter', value)


def valid_context_window(value):
    return setup_wizard.valid_context_window(value)


@contextmanager
def config_lock():
    if BASE.is_symlink():
        raise Error('Konfigurationsordner ist ein symbolischer Link: ' + str(BASE))
    BASE.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = os.open(str(BASE / 'config.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def legacy_config():
    try:
        return read_json(LEGACY)
    except Error as exc:
        print('Hinweis zur bisherigen Version: ' + str(exc), file=sys.stderr)
        return {}


def env_for(key, source=None, gateway_url=None, context_window=DEFAULT_CONTEXT_WINDOW):
    env = dict(os.environ if source is None else source)
    for name in list(env):
        if (name.startswith(('ANTHROPIC_', 'CLAUDE_CODE_', 'OPENCLAUDE_', 'OPENAI_',
                             'OPENROUTER_', 'GEMINI_', 'ROUTER_', 'XAI_', 'GROK_', 'GROQ_', 'OLLAMA_')) or
                name in ('CLAUDE_CONFIG_DIR', 'API_KEY_HELPER', 'GOOGLE_API_KEY',
                         'GOOGLE_CLOUD_PROJECT', 'GCLOUD_PROJECT', 'GOOGLE_PROJECT_ID',
                         'DISABLE_PROMPT_CACHING', 'MAX_THINKING_TOKENS', 'CLAUDECODE')):
            del env[name]
    ctx = str(context_window if valid_context_window(context_window) else DEFAULT_CONTEXT_WINDOW)
    env.update({'ANTHROPIC_BASE_URL': gateway_url or 'http://127.0.0.1:9', 'ANTHROPIC_AUTH_TOKEN': key,
                'ANTHROPIC_API_KEY': '', 'CLAUDE_CONFIG_DIR': str(BASE / 'agent'),
                'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
                'CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY': '0',
                'CLAUDE_CODE_DISABLE_FAST_MODE': '1',
                'CLAUDE_CODE_AUTO_COMPACT_WINDOW': ctx,
                'CLAUDE_CODE_MAX_CONTEXT_TOKENS': ctx,
                'MAX_THINKING_TOKENS': '0', 'DISABLE_PROMPT_CACHING': '1',
                'ENABLE_TOOL_SEARCH': 'false', 'API_TIMEOUT_MS': '600000',
                'CLAUDE_STREAM_IDLE_TIMEOUT_MS': '600000'})
    env.update({name: MODEL for name in ROLES})
    if gateway_url:
        for var in ('NO_PROXY', 'no_proxy'):
            env[var] = ','.join(filter(None, [env.get(var, ''), '127.0.0.1', 'localhost']))
    return env


def executable():
    path = shutil.which('claude')
    if not path:
        for candidate in (Path.home() / '.local/bin/claude', Path('/usr/local/bin/claude'), Path('/opt/homebrew/bin/claude')):
            if candidate.is_file() and os.access(candidate, os.X_OK):
                path = str(candidate)
                break
    if not path:
        raise Error('Original Claude Code fehlt im PATH. Installationshinweise: https://code.claude.com/docs/en/setup')
    return path


def restrictive_project_rules(cwd):
    project = Path(cwd).resolve()
    home = Path.home().resolve()
    lists = {'deny': [], 'ask': []}
    modes = {}
    directories = [project]
    for directory in project.parents:
        if directory == home:
            break
        directories.append(directory)
    for directory in directories:
        for name in ('settings.local.json', 'settings.json'):
            path = directory / '.claude' / name
            if not path.exists() and not path.is_symlink():
                continue
            data = read_json(path)
            permissions = data.get('permissions', {})
            if not isinstance(permissions, dict):
                raise Error('Ungültige Projektberechtigungen: ' + str(path))
            if data.get('sandbox'):
                raise Error('Projekt enthält Sandbox-Regeln, die dieses isolierte Profil nicht übernehmen kann: ' + str(path))
            for kind in ('disableBypassPermissionsMode', 'disableAutoMode'):
                value = permissions.get(kind)
                if value == 'disable':
                    modes[kind] = value
                elif value:
                    raise Error('Ungültige Einstellung für Berechtigungsmodus: ' + str(path))
            mode = permissions.get('defaultMode')
            if mode in ('plan', 'dontAsk'):
                modes.setdefault('defaultMode', mode)
            if permissions.get('denyInsteadOfPrompting') is True:
                modes['denyInsteadOfPrompting'] = True
            for kind, rules in lists.items():
                values = permissions.get(kind, [])
                if not isinstance(values, list) or not all(isinstance(v, str) for v in values):
                    raise Error('Ungültige Projektberechtigungen: ' + str(path))
                rules.extend(values)
    return {**{kind: list(dict.fromkeys(rules)) for kind, rules in lists.items() if rules}, **modes}


def build_mcp_config(enable_memory=False, enable_hardware=False, hw_mode='read-only', hw_allow=(),
                     enable_agent=False, project=None):
    if not (enable_memory or enable_hardware or enable_agent):
        return None
    pkg_root = str(Path(__file__).resolve().parents[2])
    mcp_args = ['-m', 'claude_free.mcp.mcp_server', '--base', str(BASE)]
    if enable_memory:
        mcp_args.append('--memory')
    if enable_agent:
        mcp_args.append('--agent')
        if project:
            mcp_args.extend(['--project', str(project)])
    if enable_hardware:
        mcp_args.extend(['--hardware', '--hw-mode', hw_mode])
        for dev in hw_allow:
            mcp_args.extend(['--hw-allow', dev])
    return {
        'mcpServers': {
            'claude-free-local': {
                'command': sys.executable,
                'args': mcp_args,
                'env': {'PYTHONPATH': pkg_root},
            }
        }
    }


def command(exe, args, rules=None, diagnostic=False, mcp_config=None, hooks=None, system_prompt=None):
    settings = {'availableModels': [MODEL], 'model': MODEL, 'alwaysThinkingEnabled': False,
                'permissions': {'defaultMode': 'default', **(rules or {})}, 'fastMode': False}
    sources = 'user'
    if diagnostic:
        sources = ''
        settings['disableAllHooks'] = True
    elif hooks:
        settings['hooks'] = hooks
    cmd = [exe, '--setting-sources', sources, '--settings', json.dumps(settings), '--model', MODEL]
    if mcp_config and not diagnostic:
        prompt = system_prompt if system_prompt is not None else OPERATOR_SYSTEM_PROMPT
        cmd.extend(['--mcp-config', json.dumps(mcp_config), '--append-system-prompt', prompt])
    return cmd + args


def parse_launch_options(args):
    opts = {
        'provider': None, 'strategy': None, 'context_window': None, 'review': None,
        'memory': None, 'hardware_bridge': False, 'hw_mode': 'read-only', 'hw_allow': [],
        'autonomy': None, 'allow_dirs': [], 'recall': True, 'agent_mcp': None,
    }
    rest = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == '--provider':
            if i + 1 >= len(args) or args[i + 1] not in router.DEFAULTS:
                raise Error('Ungültiger Provider. Erlaubt: ' + ', '.join(router.DEFAULTS))
            opts['provider'] = args[i + 1]; i += 2
        elif arg == '--strategy':
            if i + 1 >= len(args) or args[i + 1] not in router.STRATEGIES:
                raise Error('Ungültige Strategie. Erlaubt: ' + ', '.join(router.STRATEGIES))
            opts['strategy'] = args[i + 1]; i += 2
        elif arg == '--context':
            if i + 1 >= len(args) or not re.fullmatch(r'[0-9]{5,6}', args[i + 1]) or not valid_context_window(int(args[i + 1])):
                raise Error('Kontextfenster muss zwischen {} und {} Tokens liegen.'.format(MIN_CONTEXT_WINDOW, MAX_CONTEXT_WINDOW))
            opts['context_window'] = int(args[i + 1]); i += 2
        elif arg == '--review':
            opts['review'] = True; i += 1
        elif arg == '--no-review':
            opts['review'] = False; i += 1
        elif arg == '--memory':
            opts['memory'] = True; i += 1
        elif arg == '--no-memory':
            opts['memory'] = False; i += 1
        elif arg == '--hw-operator':
            opts['memory'] = True; opts['hardware_bridge'] = True; i += 1
        elif arg == '--hardware-bridge':
            opts['hardware_bridge'] = True; i += 1
        elif arg == '--hw-mode':
            if i + 1 >= len(args) or args[i + 1] not in hardware_bridge.MODES:
                raise Error('Ungültiger Hardware-Modus. Erlaubt: ' + ', '.join(hardware_bridge.MODES))
            opts['hw_mode'] = args[i + 1]; opts['hardware_bridge'] = True; i += 2
        elif arg == '--autonomy':
            if i + 1 >= len(args) or not autonomy.valid_level(args[i + 1]):
                raise Error('Ungültige Autonomiestufe. Erlaubt: ' + ', '.join(autonomy.LEVELS))
            opts['autonomy'] = args[i + 1]; i += 2
        elif arg == '--assisted':
            opts['autonomy'] = 'assisted'; i += 1
        elif arg == '--autonomous':
            opts['autonomy'] = 'autonomous'; i += 1
        elif arg == '--allow-dir':
            if i + 1 >= len(args) or not args[i + 1].strip():
                raise Error('Bitte einen Verzeichnispfad nach --allow-dir angeben.')
            opts['allow_dirs'].append(os.path.realpath(args[i + 1].strip())); i += 2
        elif arg == '--no-recall':
            opts['recall'] = False; i += 1
        elif arg == '--agent-mcp':
            opts['agent_mcp'] = True; i += 1
        elif arg == '--no-agent-mcp':
            opts['agent_mcp'] = False; i += 1
        elif arg == '--hw-allow':
            if i + 1 >= len(args) or not args[i + 1].strip():
                raise Error('Bitte einen Gerätepfad oder eine Geräte-ID nach --hw-allow angeben.')
            dev = args[i + 1].strip()
            if hardware_bridge.is_forbidden_block_device(dev):
                raise Error('System-/Blockgerät darf nicht freigegeben werden: ' + dev)
            opts['hw_allow'].append(dev); opts['hardware_bridge'] = True; i += 2
        else:
            rest.append(arg); i += 1
    return opts, rest


def cli_args(args):
    if not args or args in (['--continue'], ['--resume']):
        return args
    if len(args) == 2 and args[0] == '--resume':
        try:
            return ['--resume', str(uuid.UUID(args[1]))]
        except ValueError:
            raise Error('Bitte eine gültige Sitzungs-ID (UUID) angeben.') from None
    if len(args) == 2 and args[0] in ('-p', '--print') and args[1].strip():
        return ['--print', '--', args[1]]
    if len(args) == 3 and args[:2] in (['--continue', '-p'], ['--continue', '--print']) and args[2].strip():
        return ['--continue', '--print', '--', args[2]]
    raise Error('Nutzung: claude-free [--setup | --doctor | --hw-doctor | --eval | --status [--pretty] | --models | --lessons [Suche] | --audit-log [N] | --hw-discover | --hw-scan | --hw-operator | --kiosk | --continue | --resume [ID] | -p "Auftrag"]')


def prepare_agent():
    dest = BASE / 'agent'
    if BASE.is_symlink() or dest.is_symlink():
        raise Error('Agentenprofil darf kein symbolischer Link sein: ' + str(dest))
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    current = read_json(dest / 'settings.json')
    if any(k in current for k in ('apiKeyHelper', 'env', 'modelOverrides', 'forceLoginMethod', 'forceLoginOrgUUID')):
        raise Error('Provider-Override im isolierten Agent-Profil gefunden: ' + str(dest / 'settings.json') + '. Bitte die Provider-/Login-Overrides prüfen und entfernen.')


def auth_hint():
    if platform.system() == 'Darwin' and shutil.which('security'):
        try:
            result = subprocess.run(['security', 'find-generic-password', '-s', 'Claude Code-credentials'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if result.returncode == 0:
                print('Hinweis: macOS-Keychain enthält einen Claude-Login. Bei Auth-Konflikt laut OpenRouter /logout, dann neu starten. Keine Zugangsdaten wurden gelöscht.', file=sys.stderr)
        except (OSError, subprocess.SubprocessError):
            pass


def content_blocks(result):
    blocks = result.get('content')
    if not isinstance(blocks, list) or not all(isinstance(c, dict) for c in blocks):
        raise Error('Ungültige Messages-API-Antwort: content fehlt oder ist fehlerhaft.')
    return blocks


def tool_test(send):
    token = 'CF_' + secrets.token_hex(8)
    payload = {'model': MODEL, 'max_tokens': 1024,
               'messages': [{'role': 'user', 'content': 'Call ping with value ok. After receiving the result, reply with only that result.'}],
               'tools': [{'name': 'ping', 'description': 'Return a test value',
                          'input_schema': {'type': 'object', 'properties': {'value': {'type': 'string'}}, 'required': ['value']}}],
               'tool_choice': {'type': 'tool', 'name': 'ping'}}
    result = send(payload)
    blocks = content_blocks(result)
    calls = [c for c in blocks if c.get('type') == 'tool_use']
    if len(calls) != 1 or calls[0].get('name') != 'ping' or calls[0].get('input') != {'value': 'ok'} or not isinstance(calls[0].get('id'), str) or not calls[0]['id']:
        raise Error('API antwortet, aber Tool-Calling-Test ist fehlgeschlagen.')
    follow = dict(payload, tool_choice={'type': 'none'}, messages=payload['messages'] + [
        {'role': 'assistant', 'content': blocks},
        {'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': calls[0]['id'], 'content': token}]}])
    answer = content_blocks(send(follow))
    if not any(c.get('type') == 'text' and isinstance(c.get('text'), str) and token in c['text'] for c in answer):
        raise Error('Tool-Aufruf OK, aber das Modell konnte das Tool-Ergebnis nicht korrekt weiterverarbeiten.')
    print('Anthropic Messages API + vollständiger Tool-Zyklus: OK')


def cli_probe(exe, key, gateway_url):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        profile = root / 'profile'; profile.mkdir(mode=0o700)
        work = root / 'work'; work.mkdir(mode=0o700)
        token = 'CF_' + secrets.token_hex(12)
        (work / 'probe.txt').write_text(token, encoding='utf-8')
        env = env_for(key, gateway_url=gateway_url)
        env['CLAUDE_CONFIG_DIR'] = str(profile)
        args = ['--print', '--tools', 'Read', '--allowedTools', 'Read',
                '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                '--no-session-persistence', '--max-turns', '4', '--output-format', 'json',
                '--', 'Use the Read tool to read probe.txt in the working directory. Return only the exact file content.']
        result = subprocess.run(command(exe, args, diagnostic=True), cwd=str(work), env=env,
                                timeout=180, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        output = result.stdout + '\n' + result.stderr
        for code in ('401', '402', '403', '404', '429', '503'):
            if re.search(r'(?<!\d)' + code + r'(?!\d)', output):
                raise Error('Claude-Code-Test fehlgeschlagen (möglicher HTTP ' + code + '). /status und Provider-Dashboard prüfen.')
        raise Error('Claude-Code-Test fehlgeschlagen (Exitcode {}). /status und Client-Version prüfen.'.format(result.returncode))
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise Error('Claude-Code-Test lieferte kein gültiges JSON.') from None
    if not isinstance(data, dict) or data.get('is_error') or not isinstance(data.get('result'), str) or data['result'].strip() != token:
        raise Error('Claude Code konnte die zufällige Testdatei nicht korrekt lesen und wiedergeben.')
    print('Claude-Code-End-to-End (echter Read-Auftrag): OK')


def configure():
    return setup_wizard.run_configure(BASE, read_json, write_json, legacy_config, config_lock, Error)


def load_config():
    path = BASE / 'config.json'
    config = read_json(path)
    if router.active(config):
        return config
    if 'OPENROUTER_API_KEY' not in config:
        candidate = os.environ.get('OPENROUTER_API_KEY')
        if not valid_key(candidate):
            candidate = legacy_config().get('OPENROUTER_API_KEY')
        if valid_key(candidate):
            with config_lock():
                config = read_json(path)
                if 'OPENROUTER_API_KEY' not in config and not router.active(config):
                    config['OPENROUTER_API_KEY'] = candidate
                    router.active(config)
                    write_json(path, config)
                    print('OpenRouter-Key aus V4/Umgebung übernommen.', file=sys.stderr)
            if router.active(config):
                return config
    return configure()


def doctor():
    print('Claude Free V{} | {} | Python {}'.format(VERSION, platform.platform(), platform.python_version()), flush=True)
    exe = executable()
    result = subprocess.run([exe, '--version'], env=env_for(''), timeout=15, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    version = re.search(r'\b\d+\.\d+\.\d+\b', result.stdout)
    print('Claude Code: ' + (version.group(0) if version else 'startbar; Version nicht erkannt'))
    config = load_config()
    r = router.Router(config, BASE)
    prepare_agent()
    restrictive_project_rules(Path.cwd())
    auth_hint()
    failed, passed = [], []
    for name in r.providers:
        print('Prüfe {} (2 API-Anfragen; bei Grok können Credits verbraucht werden)'.format(name), flush=True)
        try:
            tool_test(lambda p, n=name: r.route(p, forced=n))
            passed.append(name)
        except (Error, router.Failure) as exc:
            failed.append(name)
            print('{}: FEHLER: {}'.format(name, str(exc)))
    if not passed:
        raise Error('Kein Provider hat den vollständigen Tool-Test bestanden.')
    r.providers = {name: r.providers[name] for name in passed}
    r.second_opinion = False
    with router.gateway(r) as (url, token):
        cli_probe(exe, token, gateway_url=url)
    if failed:
        raise Error('Mindestens ein Anbieter nicht einsatzbereit: ' + ', '.join(failed))


def main(args):
    if args in (['--help'], ['-h']):
        print(
            'claude-free [--autonomy guarded|assisted|autonomous | --assisted | --autonomous | --allow-dir PFAD | '
            '--autonomy-profile [Stufe] | --mission "Ziel" [--max-rounds N] [--verify CHECK] [--dry-run] | '
            '--plan [show|clear] | --project-map | --checks [run ID] | --snapshot [create [Name]|list|restore-plan Name] | '
            '--install-pack [--force] | --setup | --doctor | --hw-doctor [--json] | --eval [--json] | '
            '--status [--pretty] | --models | --lessons [Suche] | --audit-log [N] | --hw-operator | --kiosk | '
            '--reset-cooldowns | --version | --continue | --resume [ID] | -p "Auftrag"]'
        )
        return
    if args == ['--version']:
        print(VERSION); return
    if args == ['--setup']:
        configure(); return
    if args == ['--doctor']:
        doctor(); return
    if args in (['--hw-doctor'], ['--hw-doctor', '--json']):
        report = hw_doctor.run_hw_doctor(BASE)
        print(json.dumps(report, indent=2, ensure_ascii=False) if '--json' in args else hw_doctor.format_hw_doctor(report))
        return
    if args and args[0] == '--audit-log' and len(args) <= 2:
        limit = int(args[1]) if len(args) == 2 and re.fullmatch(r'[0-9]{1,3}', args[1]) else 25
        print(json.dumps(audit_log.AuditLogger(BASE).tail(limit), indent=2, ensure_ascii=False))
        return
    if args in (['--eval'], ['--eval', '--json']):
        config = load_config(); r = router.Router(config, BASE)
        results = eval_runner.run_eval(r)
        print(json.dumps(results, indent=2, ensure_ascii=False) if '--json' in args else eval_runner.format_eval_report(results))
        return
    if args == ['--hw-discover']:
        print(json.dumps({
            'lan_ssdp_devices': net_security_auditor.discover_ssdp_devices(),
            'ios': adb_operator.inspect_ios_devices(),
            'local_interfaces': hardware_operator.scan_all_interfaces(BASE, mode='read-only'),
        }, indent=2, ensure_ascii=False))
        return
    if args == ['--hw-audit-local']:
        print(json.dumps(net_security_auditor.audit_local_host_autostart(), indent=2, ensure_ascii=False)); return
    if len(args) == 2 and args[0] == '--hw-audit-ip':
        print(json.dumps(net_security_auditor.audit_local_ip_security(args[1]), indent=2, ensure_ascii=False)); return
    if len(args) == 2 and args[0] == '--hw-xbox':
        print(json.dumps(adb_operator.probe_xbox_device_portal(args[1]), indent=2, ensure_ascii=False)); return
    if args == ['--hw-ios']:
        print(json.dumps(adb_operator.inspect_ios_devices(), indent=2, ensure_ascii=False)); return
    if len(args) == 3 and args[0] == '--hw-adb-plan':
        pkgs = [p.strip() for p in args[2].split(',') if p.strip()]
        print(json.dumps(adb_operator.build_reversible_debloat_plan(BASE, args[1], pkgs), indent=2, ensure_ascii=False)); return
    if len(args) == 2 and args[0] == '--hw-obd-decode':
        print(json.dumps(obd_operator.decode_mode03_response(args[1]), indent=2, ensure_ascii=False)); return
    if args and args[0] == '--kiosk':
        port, bind, i = 8765, '127.0.0.1', 1
        while i < len(args):
            if args[i] == '--kiosk-port' and i + 1 < len(args) and re.fullmatch(r'[0-9]{2,5}', args[i + 1]):
                port = int(args[i + 1]); i += 2
            elif args[i] == '--kiosk-bind' and i + 1 < len(args) and args[i + 1] in ('127.0.0.1', '0.0.0.0'):
                bind = args[i + 1]; i += 2
            else:
                raise Error('Nutzung: claude-free --kiosk [--kiosk-port PORT] [--kiosk-bind 127.0.0.1|0.0.0.0]')
        srv = legacy_kiosk.create_kiosk_server(BASE, bind=bind, port=port)
        print('Legacy-Kiosk-Dashboard läuft auf http://{}:{}/ (Strg+C zum Beenden)'.format(bind, port), flush=True)
        try:
            srv.serve_forever()
        finally:
            srv.server_close()
        return
    if args == ['--hw-scan']:
        print(json.dumps(hardware_operator.scan_all_interfaces(BASE, mode='read-only'), indent=2, ensure_ascii=False)); return
    if len(args) == 2 and args[0] == '--hw-probe':
        print(json.dumps(hardware_operator.probe_local_network_device(args[1]), indent=2, ensure_ascii=False)); return
    if len(args) == 2 and args[0] == '--hw-analyze':
        print(json.dumps(firmware_analyzer.analyze_firmware(args[1]), indent=2, ensure_ascii=False)); return
    if args == ['--hw-devices']:
        print(json.dumps(hardware_operator.DeviceDossierStore(BASE).list_all(), indent=2, ensure_ascii=False)); return
    if args and args[0] == '--lessons' and len(args) <= 2:
        store = agent_memory.LessonStore(BASE)
        items = store.search(query=args[1] if len(args) == 2 else '', limit=15)
        if not items:
            print('Keine gespeicherten Lektionen gefunden.'); return
        for item in items:
            badge = '[verifiziert]' if item['verified'] else '[entwurf]'
            print('#{} {} {} (+{}/-{})'.format(item['id'], badge, item['title'], item['success_count'], item['failure_count']))
            print('  Lösung: ' + item['solution'])
        return
    if args == ['--models']:
        print(formatters.format_models_overview(read_json(BASE / 'config.json'), VERSION)); return
    if args == ['--reset-cooldowns']:
        cleared = router.Ledger(BASE).reset_cooldowns()
        print('Cooldowns zurückgesetzt: ' + (', '.join(cleared) if cleared else 'keine aktiv')); return
    if args in (['--status'], ['--status', '--pretty']):
        config = read_json(BASE / 'config.json'); providers = router.active(config)
        status = router.Ledger(BASE).status(providers) if providers else {}
        for name, entry in status.items():
            entry['model'] = providers[name]['model']
        print(formatters.format_pretty_status(status, VERSION) if '--pretty' in args else json.dumps(status, indent=2))
        return

    if args and args[0] == '--autonomy-profile' and len(args) <= 2:
        lvl = args[1] if len(args) == 2 else (read_json(BASE / 'config.json').get('autonomy_level') or autonomy.DEFAULT_LEVEL)
        if not autonomy.valid_level(lvl):
            raise Error('Ungültige Autonomiestufe. Erlaubt: ' + ', '.join(autonomy.LEVELS))
        print(autonomy.describe(lvl, restrictive_project_rules(Path.cwd())))
        return
    if args and args[0] == '--plan' and len(args) <= 2:
        board = taskboard.TaskBoard(BASE, Path.cwd())
        if len(args) == 2 and args[1] == 'clear':
            board.clear(); print('Projekt-Plan gelöscht.'); return
        if len(args) == 2 and args[1] != 'show':
            raise Error('Nutzung: claude-free --plan [show | clear]')
        text = board.summary_text()
        print(text if text else 'Kein aktiver Plan für dieses Projekt.')
        return
    if args == ['--project-map']:
        print(json.dumps(workspace.project_map(Path.cwd()), indent=2, ensure_ascii=False)); return
    if args and args[0] == '--checks':
        if len(args) == 1:
            print(json.dumps(workspace.detect_checks(Path.cwd()), indent=2, ensure_ascii=False)); return
        if len(args) == 3 and args[1] == 'run':
            res = workspace.run_check(Path.cwd(), args[2])
            print(json.dumps(res, indent=2, ensure_ascii=False))
            if not res['passed']:
                raise SystemExit(1)
            return
        raise Error('Nutzung: claude-free --checks [run CHECK_ID]')
    if args and args[0] == '--snapshot':
        if len(args) == 1 or (len(args) == 2 and args[1] == 'list'):
            print(json.dumps(workspace.snapshot_list(Path.cwd()), indent=2, ensure_ascii=False)); return
        if args[1] == 'create' and len(args) in (2, 3):
            print(json.dumps(workspace.snapshot_create(Path.cwd(), args[2] if len(args) == 3 else None), indent=2, ensure_ascii=False)); return
        if args[1] == 'restore-plan' and len(args) == 3:
            print(json.dumps(workspace.snapshot_restore_plan(Path.cwd(), args[2]), indent=2, ensure_ascii=False)); return
        raise Error('Nutzung: claude-free --snapshot [create [Name] | list | restore-plan Name]')
    if args in (['--install-pack'], ['--install-pack', '--force']):
        prepare_agent()
        res = pack.install_pack(BASE / 'agent', force='--force' in args)
        print(json.dumps(res, indent=2, ensure_ascii=False)); return
    if args and args[0] == '--mission':
        if len(args) < 2 or not args[1].strip():
            raise Error('Nutzung: claude-free --mission "Ziel" [--max-rounds N] [--verify CHECK_ID] [--allow-dir PFAD] [--dry-run]')
        goal = args[1]
        max_rounds, max_turns, verify, allow_dirs, dry_run = mission.DEFAULT_MAX_ROUNDS, mission.DEFAULT_MAX_TURNS, [], [], False
        provider, strategy, context_window = None, None, None
        i = 2
        while i < len(args):
            if args[i] == '--max-rounds' and i + 1 < len(args) and re.fullmatch(r'[1-9]', args[i + 1]):
                max_rounds = int(args[i + 1]); i += 2
            elif args[i] == '--max-turns' and i + 1 < len(args) and re.fullmatch(r'[0-9]{1,2}', args[i + 1]):
                max_turns = int(args[i + 1]); i += 2
            elif args[i] == '--verify' and i + 1 < len(args):
                verify.append(args[i + 1]); i += 2
            elif args[i] == '--allow-dir' and i + 1 < len(args):
                allow_dirs.append(os.path.realpath(args[i + 1])); i += 2
            elif args[i] == '--provider' and i + 1 < len(args) and args[i + 1] in router.DEFAULTS:
                provider = args[i + 1]; i += 2
            elif args[i] == '--strategy' and i + 1 < len(args) and args[i + 1] in router.STRATEGIES:
                strategy = args[i + 1]; i += 2
            elif args[i] == '--context' and i + 1 < len(args) and re.fullmatch(r'[0-9]{5,6}', args[i + 1]):
                context_window = int(args[i + 1]); i += 2
            elif args[i] == '--dry-run':
                dry_run = True; i += 1
            else:
                raise Error('Unbekannte Mission-Option: ' + args[i])
        cwd_path = Path.cwd().resolve()
        if dry_run:
            report = mission.run_mission(goal, BASE, cwd_path, lambda *_: {'returncode': 0}, verify_checks=verify,
                                         max_rounds=max_rounds, max_turns=max_turns, dry_run=True)
            print(json.dumps(report, indent=2, ensure_ascii=False)); return
        exe = executable(); rules = autonomy.merge_rules('autonomous', restrictive_project_rules(cwd_path))
        config = load_config(); ctx_window = context_window or config.get('context_window', DEFAULT_CONTEXT_WINDOW)
        mcp_cfg = build_mcp_config(enable_memory=True, enable_agent=True, project=cwd_path)
        hooks_cfg = autonomy.build_hooks('autonomous', BASE, cwd_path, allow_dirs=allow_dirs, recall=True)
        prepare_agent(); pack.install_pack(BASE / 'agent', force=False)
        r = router.Router(config, BASE, forced_provider=provider, strategy=strategy)
        with router.gateway(r) as (url, token):
            def _invoke(prompt_text, cont, turns):
                c_args = (['--continue'] if cont else []) + ['--print', '--max-turns', str(turns), '--', prompt_text]
                cmd = command(exe, c_args, rules, mcp_config=mcp_cfg, hooks=hooks_cfg, system_prompt=pack.AGENT_SYSTEM_PROMPT)
                proc = subprocess.run(cmd, cwd=str(cwd_path), env=env_for(token, gateway_url=url, context_window=ctx_window),
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                if proc.stdout:
                    print(proc.stdout, flush=True)
                if proc.stderr:
                    print(proc.stderr, file=sys.stderr, flush=True)
                return {'returncode': proc.returncode, 'stdout': proc.stdout, 'stderr': proc.stderr}
            report = mission.run_mission(goal, BASE, cwd_path, _invoke, verify_checks=verify,
                                         max_rounds=max_rounds, max_turns=max_turns)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        if not report['passed']:
            raise SystemExit(1)
        return

    opts, remaining = parse_launch_options(args)
    args = cli_args(remaining)
    cwd_path = Path.cwd().resolve()
    exe = executable(); project_rules = restrictive_project_rules(cwd_path)
    config = load_config()
    level = opts['autonomy'] or config.get('autonomy_level') or autonomy.DEFAULT_LEVEL
    if not autonomy.valid_level(level):
        raise Error('Ungültige Autonomiestufe in Konfiguration: ' + str(level))
    rules = autonomy.merge_rules(level, project_rules)
    ctx_window = opts['context_window'] or config.get('context_window', DEFAULT_CONTEXT_WINDOW)
    use_agent = (level != 'guarded' or config.get('agent_mcp') is True) if opts['agent_mcp'] is None else bool(opts['agent_mcp'])
    use_memory = (True if level != 'guarded' else config.get('agent_memory_mcp') is True) if opts['memory'] is None else bool(opts['memory'])
    mcp_cfg = build_mcp_config(use_memory, opts['hardware_bridge'], opts['hw_mode'], opts['hw_allow'],
                               enable_agent=use_agent, project=cwd_path)
    hooks_cfg = autonomy.build_hooks(level, BASE, cwd_path, allow_dirs=opts['allow_dirs'], recall=opts['recall'])
    prompts = []
    if use_agent:
        prompts.append(pack.AGENT_SYSTEM_PROMPT)
    if opts['hardware_bridge']:
        prompts.append(OPERATOR_SYSTEM_PROMPT)
    sys_prompt = '\n\n'.join(prompts) if prompts else None
    r = router.Router(config, BASE, forced_provider=opts['provider'], strategy=opts['strategy'], review_override=opts['review'])
    prepare_agent()
    if level != 'guarded' or use_agent:
        pack.install_pack(BASE / 'agent', force=False)
    auth_hint()
    extras = []
    if level != 'guarded': extras.append('Autonomie: ' + level)
    if r.strategy != 'balanced': extras.append('Strategie: ' + r.strategy)
    if opts['provider']: extras.append('fixiert: ' + opts['provider'])
    if ctx_window != DEFAULT_CONTEXT_WINDOW: extras.append('Kontext: ' + str(ctx_window))
    if use_agent: extras.append('Agent-MCP')
    if use_memory: extras.append('Memory-MCP')
    if opts['hardware_bridge']: extras.append('HW-Operator:' + opts['hw_mode'])
    suffix = (' | ' + ', '.join(extras)) if extras else ''
    print('Claude Free | aktive Anbieter: ' + ', '.join(r.providers) + suffix, file=sys.stderr, flush=True)
    with router.gateway(r) as (url, token):
        result = subprocess.run(
            command(exe, args, rules, mcp_config=mcp_cfg, hooks=hooks_cfg, system_prompt=sys_prompt),
            env=env_for(token, gateway_url=url, context_window=ctx_window),
        )
    summary = r.session_summary()
    if summary['requests']:
        parts = [', '.join('{}×{}'.format(k, v) for k, v in summary['requests'].items())]
        if summary['failovers']: parts.append('{} Failover'.format(summary['failovers']))
        if summary['context_bytes_saved']: parts.append('{} Bytes Kontext gespart'.format(summary['context_bytes_saved']))
        if summary['reviews']: parts.append('{} Zweitmeinungen'.format(summary['reviews']))
        if summary.get('tool_repairs'): parts.append('{} Tool-Reparaturen'.format(summary['tool_repairs']))
        if summary.get('loop_guards'): parts.append('{} Anti-Loop-Hinweise'.format(summary['loop_guards']))
        print('[claude-free] Sitzung: ' + ' | '.join(parts), file=sys.stderr, flush=True)
    if result.returncode:
        raise SystemExit(result.returncode if result.returncode > 0 else 128 - result.returncode)


def cli_entry():
    try:
        main(sys.argv[1:])
    except (Error, router.Failure, hardware_bridge.HardwareError, workspace.WorkspaceError, ValueError, OSError, subprocess.SubprocessError, EOFError) as exc:
        print('Fehler: ' + (str(exc) if isinstance(exc, (Error, router.Failure, hardware_bridge.HardwareError, workspace.WorkspaceError, ValueError)) else type(exc).__name__), file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == '__main__':
    cli_entry()
