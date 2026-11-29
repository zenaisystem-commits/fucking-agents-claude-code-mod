#!/usr/bin/env python3
"""Zero-dependency Model Context Protocol (MCP) stdio server for Claude Free.

Exposes opt-in local tools to Claude Code over JSON-RPC 2.0:
- Continuous self-improvement memory tools (SQLite FTS5 lesson store)
- Fail-closed hardware operator & bridge tools (read-only by default, backup-gated)
- Autonomy tools (opt-in via --agent): persistent plan board, project map, check runner, git snapshots
"""
import argparse
import json
import os
import sys
from pathlib import Path

from claude_free.agent import taskboard
from claude_free.agent import workspace
from claude_free.core import agent_memory
from claude_free.core import audit_log
from claude_free.operators import firmware_analyzer
from claude_free.operators import hardware_bridge
from claude_free.operators import adb_operator
from claude_free.operators import hardware_operator
from claude_free.operators import net_security_auditor
from claude_free.operators import obd_operator

AGENT_TOOL_NAMES = frozenset({
    'cf_plan_set', 'cf_plan_update', 'cf_plan_get', 'cf_note_add', 'cf_project_map', 'cf_checks_detect',
    'cf_checks_run', 'cf_snapshot_create', 'cf_snapshot_list', 'cf_snapshot_restore_plan',
})
PROTOCOL_VERSION = '2024-11-05'
SERVER_NAME = 'claude-free-mcp'
SERVER_VERSION = '8.1.0'


class McpServer:
    def __init__(self, base, enable_memory=False, enable_hardware=False,
                 hw_mode='read-only', hw_allow=(), enable_agent=False, project=None):
        self.base = Path(base)
        self.project = os.path.realpath(str(project or os.getcwd()))
        self.board = taskboard.TaskBoard(self.base, self.project) if enable_agent else None
        self.audit = audit_log.AuditLogger(self.base)
        self.hw_mode = hw_mode
        self.memory = agent_memory.LessonStore(self.base) if enable_memory else None
        self.hw = hardware_bridge.HardwareBridge(self.base, mode=hw_mode, allowed_devices=hw_allow) if enable_hardware else None
        self.dossiers = hardware_operator.DeviceDossierStore(self.base) if enable_hardware else None

    def tool_definitions(self):
        tools = []
        if self.memory is not None:
            tools.extend([
                {
                    'name': 'cf_memory_search',
                    'description': 'Search the local verified lesson database (SQLite FTS5) for past bug fixes, project conventions, or hardware quirks.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'query': {'type': 'string', 'description': 'Search terms (error message, topic, device name).'},
                            'project': {'type': 'string', 'description': 'Optional project name filter.'},
                            'device': {'type': 'string', 'description': 'Optional hardware device identifier filter.'},
                            'limit': {'type': 'integer', 'description': 'Max results (1-10, default 5).'},
                        },
                        'required': ['query'],
                    },
                },
                {
                    'name': 'cf_memory_record',
                    'description': 'Save a concise, verified lesson (symptom -> cause -> solution) so future sessions avoid repeating mistakes. Secrets are redacted automatically.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'title': {'type': 'string'},
                            'symptom': {'type': 'string'},
                            'cause': {'type': 'string'},
                            'solution': {'type': 'string'},
                            'tags': {'type': 'array', 'items': {'type': 'string'}},
                            'project': {'type': 'string'},
                            'device': {'type': 'string'},
                            'verified': {'type': 'boolean'},
                        },
                        'required': ['title', 'symptom', 'cause', 'solution'],
                    },
                },
                {
                    'name': 'cf_memory_feedback',
                    'description': 'Record whether a previously retrieved lesson worked or failed so ranking improves over time.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'lesson_id': {'type': 'integer'},
                            'worked': {'type': 'boolean'},
                        },
                        'required': ['lesson_id', 'worked'],
                    },
                },
            ])
        if self.hw is not None:
            tools.extend([
                {
                    'name': 'cf_hw_list_devices',
                    'description': 'Read-only scan of connected serial ports, USB VID/PID fingerprints, ADB devices, I2C/SPI/GPIO/Bluetooth buses, installed tools, and verified backups.',
                    'inputSchema': {'type': 'object', 'properties': {}},
                },
                {
                    'name': 'cf_hw_serial_read',
                    'description': 'Read-only capture from a whitelisted serial/UART port (e.g. U-Boot console or legacy controller).',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'port': {'type': 'string'},
                            'baud': {'type': 'integer'},
                            'duration': {'type': 'number'},
                        },
                        'required': ['port'],
                    },
                },
                {
                    'name': 'cf_hw_serial_autobaud',
                    'description': 'Read-only auto-baud scan across common legacy baud rates on a whitelisted serial port, scoring ASCII readability and detecting bootloader prompts.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'port': {'type': 'string'},
                            'sample_seconds': {'type': 'number'},
                        },
                        'required': ['port'],
                    },
                },
                {
                    'name': 'cf_hw_probe_local_net',
                    'description': 'Non-destructive legacy service & banner discovery (SSH, Telnet, HTTP, JetDirect, ADB) strictly limited to private RFC1918 / link-local / loopback IPs.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'host': {'type': 'string'},
                            'timeout': {'type': 'number'},
                        },
                        'required': ['host'],
                    },
                },
                {
                    'name': 'cf_hw_analyze_firmware',
                    'description': 'Zero-dependency forensic analysis of a firmware or flash dump: magic-byte signatures, Shannon entropy profile, CPU architecture, bootloader/OS detection, and repurpose ideas.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {'path': {'type': 'string'}},
                        'required': ['path'],
                    },
                },
                {
                    'name': 'cf_hw_register_backup',
                    'description': 'Verify two independent firmware/flash dump files match byte-for-byte (SHA-256) and register the mandatory backup.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'device_id': {'type': 'string'},
                            'dump_path_1': {'type': 'string'},
                            'dump_path_2': {'type': 'string'},
                            'notes': {'type': 'string'},
                        },
                        'required': ['device_id', 'dump_path_1', 'dump_path_2'],
                    },
                },
                {
                    'name': 'cf_hw_plan_modification',
                    'description': 'Validate write-mode, whitelist, and verified backup gate, then return a human-confirmable flash/modification command preview without executing it.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'device_id': {'type': 'string'},
                            'tool': {'type': 'string'},
                            'image_path': {'type': 'string'},
                            'extra_args': {'type': 'array', 'items': {'type': 'string'}},
                        },
                        'required': ['device_id', 'tool', 'image_path'],
                    },
                },
                {
                    'name': 'cf_hw_legacy_ssh_plan',
                    'description': 'Generate a safe, quoted SSH command for legacy embedded devices (supporting older Kex/RSA algorithms) without executing it.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'host': {'type': 'string'},
                            'user': {'type': 'string'},
                            'remote_command': {'type': 'string'},
                            'allow_legacy_kex': {'type': 'boolean'},
                        },
                        'required': ['host', 'user', 'remote_command'],
                    },
                },
                {
                    'name': 'cf_hw_dossier_save',
                    'description': 'Create or update a persistent hardware dossier for a legacy device (interfaces, bootloader, flash size, repurpose ideas, notes).',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'device_id': {'type': 'string'},
                            'data': {'type': 'object'},
                        },
                        'required': ['device_id', 'data'],
                    },
                },
                {
                    'name': 'cf_hw_adb_list_packages',
                    'description': 'Read-only live query of installed packages on a connected ADB device (Fire TV / Android TV), automatically classified into protected system packages vs known bloatware.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {'device_id': {'type': 'string'}},
                        'required': ['device_id'],
                    },
                },
                {
                    'name': 'cf_hw_obd_query',
                    'description': 'Read-only live OBD-II / ELM327 serial query (Mode 03 DTCs + Mode 01 sensors) on a whitelisted serial port. Never clears DTCs.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'port': {'type': 'string'},
                            'baud': {'type': 'integer'},
                        },
                        'required': ['port'],
                    },
                },
                {
                    'name': 'cf_hw_adb_classify_packages',
                    'description': 'Classify Android/Fire TV/Google TV packages into protected system packages (never disable), known ad/bloatware, and review_required.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {'packages': {'type': 'array', 'items': {'type': 'string'}}},
                        'required': ['packages'],
                    },
                },
                {
                    'name': 'cf_hw_adb_debloat_plan',
                    'description': 'Generate a reversible `pm disable-user --user 0` plan for Fire TV / Android TV and save a 1-click restore script. Rejects critical system packages and never executes autonomously.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'device_id': {'type': 'string'},
                            'packages': {'type': 'array', 'items': {'type': 'string'}},
                        },
                        'required': ['device_id', 'packages'],
                    },
                },
                {
                    'name': 'cf_hw_probe_xbox',
                    'description': 'Read-only check for Xbox One / Series S Windows Device Portal (Dev Mode, ports 11443/11444) on a private RFC1918 LAN IP.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {'host': {'type': 'string'}},
                        'required': ['host'],
                    },
                },
                {
                    'name': 'cf_hw_inspect_ios',
                    'description': 'Read-only discovery of connected iPhones/iPads via libimobiledevice and legacy Safari kiosk repurpose options.',
                    'inputSchema': {'type': 'object', 'properties': {}},
                },
                {
                    'name': 'cf_hw_obd_decode',
                    'description': 'Decode OBD-II Mode 03 DTC hex responses or Mode 01 live sensor PID responses (strictly read-only).',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {
                            'raw_hex': {'type': 'string'},
                            'pid': {'type': 'string', 'description': 'Optional Mode 01 PID such as 0105, 010C, 010D, 0142.'},
                        },
                        'required': ['raw_hex'],
                    },
                },
                {
                    'name': 'cf_hw_discover_lan',
                    'description': 'Read-only SSDP/UPnP discovery of local smart TVs, Fire TVs, Xbox consoles, routers, printers, and cameras on the private LAN.',
                    'inputSchema': {
                        'type': 'object',
                        'properties': {'timeout': {'type': 'number'}},
                    },
                },
                {
                    'name': 'cf_hw_audit_host',
                    'description': 'Read-only audit of local user autostart entries and suspicious high-CPU/miner processes on old PCs or Macs.',
                    'inputSchema': {'type': 'object', 'properties': {}},
                },
                {
                    'name': 'cf_hw_dossier_list',
                    'description': 'List all saved legacy hardware dossiers.',
                    'inputSchema': {'type': 'object', 'properties': {}},
                },
            ])
        if self.board is not None:
            tools.extend(self.agent_tool_definitions())
        return tools

    @staticmethod
    def agent_tool_definitions():
        def tool(name, description, props=None, required=()):
            return {'name': name, 'description': description,
                    'inputSchema': {'type': 'object', 'properties': props or {}, 'required': list(required)}}
        return [
            tool('cf_plan_set', 'Create or replace the persistent plan for this project (goal + 3-8 concrete, verifiable steps). '
                 'The plan survives context compaction and new sessions.',
                 {'goal': {'type': 'string'}, 'steps': {'type': 'array', 'items': {'type': 'string'}}}, ('goal', 'steps')),
            tool('cf_plan_update', 'Update one plan step (status: pending|in_progress|done|blocked|skipped, optional note), '
                 'or insert a new step after another one via add_after + title.',
                 {'step_id': {'type': 'string', 'description': 'e.g. s2'},
                  'status': {'type': 'string', 'enum': list(taskboard.STATUSES)},
                  'note': {'type': 'string'}, 'title': {'type': 'string'},
                  'add_after': {'type': 'string', 'description': 'Step id after which a new step (title) is inserted.'}}),
            tool('cf_plan_get', 'Return the current plan with progress, current/next step and recent working notes.'),
            tool('cf_note_add', 'Append a short working note (decision, finding, open question) to the project board.',
                 {'text': {'type': 'string'}}, ('text',)),
            tool('cf_project_map', 'Compact overview of the project: languages, top-level layout, key files, detected checks, git state.'),
            tool('cf_checks_detect', 'List detected test/lint/build/typecheck commands of the project and whether their tools are installed.'),
            tool('cf_checks_run', 'Run exactly one detected check (see cf_checks_detect) with timeout and secret-free environment; '
                 'returns exit code and shortened output. Use it to verify your work before claiming success.',
                 {'check_id': {'type': 'string'}, 'target': {'type': 'string', 'description': 'Optional test path (pytest only).'},
                  'timeout': {'type': 'integer', 'description': 'Seconds (5-1800, default 300).'}}, ('check_id',)),
            tool('cf_snapshot_create', 'Save the current working state (including new files) as a git ref before risky edits. '
                 'Does not touch the working tree or index.', {'name': {'type': 'string'}}),
            tool('cf_snapshot_list', 'List saved snapshots of this project.'),
            tool('cf_snapshot_restore_plan', 'Show diff and the restore command for a snapshot. NEVER executes the restore; '
                 'the user must confirm it.', {'name': {'type': 'string'}}, ('name',)),
        ]

    def call_agent_tool(self, name, args):
        if name == 'cf_plan_set':
            return self.board.set_plan(args.get('goal', ''), args.get('steps') or [])
        if name == 'cf_plan_update':
            if args.get('add_after') is not None:
                return self.board.update_step(None, title=args.get('title'), add_after=str(args['add_after']))
            if not args.get('step_id'):
                raise ValueError('step_id ist erforderlich.')
            return self.board.update_step(str(args['step_id']), status=args.get('status'), note=args.get('note', ''), title=args.get('title'))
        if name == 'cf_plan_get':
            return self.board.get()
        if name == 'cf_note_add':
            return self.board.add_note(args.get('text', ''))
        if name == 'cf_project_map':
            return workspace.project_map(self.project)
        if name == 'cf_checks_detect':
            out = []
            for check in workspace.detect_checks(self.project):
                item = {k: check[k] for k in ('id', 'kind', 'available', 'why', 'accepts_target')}
                item['command'] = ' '.join(check['argv'])
                out.append(item)
            return out
        if name == 'cf_checks_run':
            return workspace.run_check(self.project, args['check_id'], target=args.get('target'), timeout=int(args.get('timeout', 300)))
        if name == 'cf_snapshot_create':
            return workspace.snapshot_create(self.project, args.get('name') or None)
        if name == 'cf_snapshot_list':
            return workspace.snapshot_list(self.project)
        if name == 'cf_snapshot_restore_plan':
            return workspace.snapshot_restore_plan(self.project, args['name'])
        raise KeyError(name)

    def call_tool(self, name, arguments):
        args = arguments if isinstance(arguments, dict) else {}
        if name in AGENT_TOOL_NAMES and self.board is not None:
            return self.call_agent_tool(name, args)
        if name == 'cf_memory_search' and self.memory is not None:
            return self.memory.search(
                query=args.get('query', ''),
                project=args.get('project', ''),
                device=args.get('device', ''),
                limit=args.get('limit', 5),
            )
        if name == 'cf_memory_record' and self.memory is not None:
            return self.memory.record(
                title=args.get('title', ''),
                symptom=args.get('symptom', ''),
                cause=args.get('cause', ''),
                solution=args.get('solution', ''),
                tags=args.get('tags', ()),
                project=args.get('project', ''),
                device=args.get('device', ''),
                verified=bool(args.get('verified', False)),
            )
        if name == 'cf_memory_feedback' and self.memory is not None:
            return self.memory.record_outcome(args['lesson_id'], worked=bool(args.get('worked', True)))
        if name == 'cf_hw_list_devices' and self.hw is not None:
            return hardware_operator.scan_all_interfaces(self.base, mode=self.hw.mode, allowed_devices=self.hw.allowed_devices)
        if name == 'cf_hw_serial_read' and self.hw is not None:
            return self.hw.serial_read(
                port=args['port'],
                baud=int(args.get('baud', 115200)),
                duration=float(args.get('duration', 2.0)),
            )
        if name == 'cf_hw_serial_autobaud' and self.hw is not None:
            return hardware_operator.serial_autobaud(
                self.hw,
                port=args['port'],
                sample_seconds=float(args.get('sample_seconds', 0.8)),
            )
        if name == 'cf_hw_probe_local_net' and self.hw is not None:
            return hardware_operator.probe_local_network_device(
                host=args['host'],
                timeout=float(args.get('timeout', 1.5)),
            )
        if name == 'cf_hw_analyze_firmware' and self.hw is not None:
            return firmware_analyzer.analyze_firmware(args['path'])
        if name == 'cf_hw_register_backup' and self.hw is not None:
            return self.hw.register_verified_backup(
                device_id=args['device_id'],
                dump_path_1=args['dump_path_1'],
                dump_path_2=args['dump_path_2'],
                notes=args.get('notes', ''),
            )
        if name == 'cf_hw_plan_modification' and self.hw is not None:
            return self.hw.plan_modification(
                device_id=args['device_id'],
                tool=args['tool'],
                image_path=args['image_path'],
                extra_args=args.get('extra_args', ()),
            )
        if name == 'cf_hw_legacy_ssh_plan' and self.hw is not None:
            return self.hw.legacy_ssh_command(
                host=args['host'],
                user=args['user'],
                remote_command=args['remote_command'],
                allow_legacy_kex=bool(args.get('allow_legacy_kex', True)),
            )
        if name == 'cf_hw_dossier_save' and self.dossiers is not None:
            return self.dossiers.save(args['device_id'], args.get('data') or {})
        if name == 'cf_hw_adb_list_packages' and self.hw is not None:
            return adb_operator.adb_list_packages(args['device_id'])
        if name == 'cf_hw_obd_query' and self.hw is not None:
            return obd_operator.obd_query_serial(self.hw, port=args['port'], baud=int(args.get('baud', 38400)))
        if name == 'cf_hw_adb_classify_packages' and self.hw is not None:
            return adb_operator.classify_packages(args.get('packages') or [])
        if name == 'cf_hw_adb_debloat_plan' and self.hw is not None:
            return adb_operator.build_reversible_debloat_plan(self.base, args['device_id'], args.get('packages') or [])
        if name == 'cf_hw_probe_xbox' and self.hw is not None:
            return adb_operator.probe_xbox_device_portal(args['host'])
        if name == 'cf_hw_inspect_ios' and self.hw is not None:
            return adb_operator.inspect_ios_devices()
        if name == 'cf_hw_obd_decode' and self.hw is not None:
            if args.get('pid'):
                return obd_operator.decode_pid_response(args['pid'], args['raw_hex'])
            return obd_operator.decode_mode03_response(args['raw_hex'])
        if name == 'cf_hw_discover_lan' and self.hw is not None:
            return net_security_auditor.discover_ssdp_devices(timeout=float(args.get('timeout', 2.0)))
        if name == 'cf_hw_audit_host' and self.hw is not None:
            return net_security_auditor.audit_local_host_autostart()
        if name == 'cf_hw_dossier_list' and self.dossiers is not None:
            return self.dossiers.list_all()
        raise KeyError('Unbekanntes oder deaktiviertes MCP-Tool: ' + str(name))

    def handle_request(self, req):
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params') or {}
        if method == 'notifications/initialized':
            return None
        if method == 'ping':
            return {'jsonrpc': '2.0', 'id': req_id, 'result': {}}
        if method == 'initialize':
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'protocolVersion': PROTOCOL_VERSION,
                    'capabilities': {'tools': {}},
                    'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
                },
            }
        if method == 'tools/list':
            return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': self.tool_definitions()}}
        if method == 'tools/call':
            tool_name = params.get('name')
            tool_args = params.get('arguments') or {}
            try:
                data = self.call_tool(tool_name, tool_args)
                self.audit.record('mcp_tool_call', tool=tool_name, mode=self.hw_mode, target=tool_args.get('device_id') or tool_args.get('port') or tool_args.get('host') or tool_args.get('check_id') or tool_args.get('name') or '', status='ok')
                return {
                    'jsonrpc': '2.0',
                    'id': req_id,
                    'result': {
                        'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False, indent=2)}],
                        'isError': False,
                    },
                }
            except Exception as exc:
                self.audit.record('mcp_tool_call', tool=tool_name, mode=self.hw_mode, status='error', details={'error': str(exc)})
                return {
                    'jsonrpc': '2.0',
                    'id': req_id,
                    'result': {
                        'content': [{'type': 'text', 'text': 'Fehler: ' + str(exc)}],
                        'isError': True,
                    },
                }
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'error': {'code': -32601, 'message': 'Method not found: ' + str(method)},
        }

    def serve_stdio(self, inp=None, out=None):
        inp = inp or sys.stdin
        out = out or sys.stdout
        for line in inp:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except ValueError:
                resp = {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'Parse error'}}
            else:
                resp = self.handle_request(req)
            if resp is not None:
                out.write(json.dumps(resp, ensure_ascii=False) + '\n')
                out.flush()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Claude Free local MCP server')
    parser.add_argument('--base', required=True)
    parser.add_argument('--memory', action='store_true')
    parser.add_argument('--hardware', action='store_true')
    parser.add_argument('--hw-mode', default='read-only', choices=hardware_bridge.MODES)
    parser.add_argument('--hw-allow', action='append', default=[])
    parser.add_argument('--agent', action='store_true')
    parser.add_argument('--project', default=None)
    ns = parser.parse_args(argv)
    server = McpServer(
        Path(ns.base),
        enable_memory=ns.memory,
        enable_hardware=ns.hardware,
        hw_mode=ns.hw_mode,
        hw_allow=ns.hw_allow,
        enable_agent=ns.agent,
        project=ns.project,
    )
    server.serve_stdio()


if __name__ == '__main__':
    main()
