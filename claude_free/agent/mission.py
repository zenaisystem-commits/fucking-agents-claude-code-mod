"""Autonomer Mission-Runner mit Verifikations- und Selbstkorrektur-Schleife (V8).

Führt einen klar formulierten Entwicklungsauftrag im Headless-Modus (``--print``) durch:
1. Erstellt (in Git-Repos) vorab einen nicht-destruktiven Snapshot als Sicherheitsnetz.
2. Analysiert Projektkarte & erkannte Checks.
3. Führt bis zu ``max_rounds`` Runden aus:
   - Runde 1 startet mit Ziel, Projektkontext und Check-Liste.
   - Nach jeder Runde werden die ausgewählten Checks real über ``workspace.run_check`` ausgeführt.
   - Bestehen alle Checks -> Mission erfolgreich beendet.
   - Schlägt ein Check fehl -> die exakte Fehlerausgabe wird in die nächste Runde eingespeist
     (``--continue``), damit der Agent den Fehler gezielt behebt.
"""
import os
import subprocess
import time
from pathlib import Path

from claude_free.agent import taskboard
from claude_free.agent import workspace
from claude_free.core import audit_log

DEFAULT_MAX_ROUNDS = 3
MAX_ALLOWED_ROUNDS = 6
DEFAULT_MAX_TURNS = 16


def select_checks(project, requested=()):
    """Wählt die zu prüfenden Checks (explizit angefordert oder automatisch primäre Tests)."""
    detected = workspace.detect_checks(project)
    by_id = {c['id']: c for c in detected}
    if requested:
        chosen = []
        for cid in requested:
            if cid not in by_id:
                raise workspace.WorkspaceError('Angeforderter Check "{}" wurde nicht erkannt. Verfügbar: {}'.format(
                    cid, ', '.join(by_id) or 'keine'))
            if not by_id[cid]['available']:
                raise workspace.WorkspaceError('Angeforderter Check "{}" ist nicht installiert.'.format(cid))
            chosen.append(cid)
        return chosen
    # Standard: verfügbare Test-Checks bevorzugen (max. 2), sonst erster verfügbarer Check.
    tests = [c['id'] for c in detected if c['available'] and c['kind'] == 'test']
    if tests:
        return tests[:2]
    any_avail = [c['id'] for c in detected if c['available']]
    return any_avail[:1]


def build_initial_prompt(goal, pmap, check_ids, board_summary=''):
    lines = [
        'AUTONOME MISSION:',
        goal.strip(),
        '',
        'Projektkontext:',
        '- Wurzel: ' + pmap['root'],
        '- Sprachen: ' + (', '.join('{}:{}'.format(k, v) for k, v in pmap['languages'].items()) or 'unbekannt'),
        '- Verifikations-Checks nach Abschluss: ' + (', '.join(check_ids) if check_ids else 'keine automatisch erkannt'),
    ]
    if board_summary:
        lines.extend(['', 'Bestehender Plan:', board_summary])
    lines.extend([
        '',
        'Arbeitsweise:',
        '1. Lege über cf_plan_set einen kurzen Plan an und aktualisiere die Schritte über cf_plan_update.',
        '2. Setze die Änderungen sauber und minimal-invasiv um.',
        '3. Prüfe deine Änderungen vor Abschluss selbst mit cf_checks_run.',
        '4. Fasse am Ende kurz zusammen, was geändert und verifiziert wurde.',
    ])
    return '\n'.join(lines)


def build_repair_prompt(round_num, goal, failed_results, agent_stderr=''):
    lines = [
        'VERIFIKATION FEHLGESCHLAGEN (Korrekturrunde {}):'.format(round_num),
        'Ursprüngliches Ziel: ' + goal.strip(),
        '',
        'Folgende Projekt-Checks sind fehlgeschlagen:',
    ]
    for res in failed_results:
        lines.append('--- Check: {} (Exitcode {}, {}s) ---'.format(res['id'], res['exit_code'], res['seconds']))
        lines.append(res['output'][-2500:] if res['output'] else '(keine Ausgabe)')
    if agent_stderr:
        lines.extend(['', 'Claude-Code stderr:', agent_stderr[-2500:]])
    lines.extend([
        '',
        'Analysiere die exakte Ursache, behebe den Fehler gezielt und verifiziere erneut über cf_checks_run.',
    ])
    return '\n'.join(lines)


def run_mission(goal, base, project, invoke_round, verify_checks=(), max_rounds=DEFAULT_MAX_ROUNDS,
                max_turns=DEFAULT_MAX_TURNS, dry_run=False, create_snapshot=True):
    """Führt eine autonome Mission mit Verifikationsschleife aus.

    ``invoke_round(prompt, continue_session, max_turns)`` ruft Claude Code für eine Runde auf
    und gibt ein ``dict`` mit ``{'returncode': int, 'stdout': str, 'stderr': str}`` zurück.
    """
    clean_goal = str(goal or '').strip()
    if not clean_goal:
        raise ValueError('Mission benötigt eine nicht-leere Zielbeschreibung.')
    rounds_limit = max(1, min(MAX_ALLOWED_ROUNDS, int(max_rounds)))
    turns_limit = max(2, min(60, int(max_turns)))
    root = os.path.realpath(str(project))
    pmap = workspace.project_map(root)
    check_ids = select_checks(root, verify_checks)
    board = taskboard.TaskBoard(base, root)
    initial_prompt = build_initial_prompt(clean_goal, pmap, check_ids, board.summary_text())

    if dry_run:
        return {
            'dry_run': True,
            'goal': clean_goal,
            'project': root,
            'max_rounds': rounds_limit,
            'max_turns': turns_limit,
            'verify_checks': check_ids,
            'git_repo': pmap['git']['is_repo'],
            'initial_prompt': initial_prompt,
        }

    audit = audit_log.AuditLogger(base)
    snapshot_info = None
    if create_snapshot and pmap['git']['is_repo']:
        try:
            snap_name = 'mission-' + time.strftime('%Y%m%d-%H%M%S')
            snapshot_info = workspace.snapshot_create(root, snap_name)
        except workspace.WorkspaceError:
            snapshot_info = None

    audit.record('mission_start', tool='mission', mode='autonomous', target=root,
                 status='started', details={'goal': clean_goal[:200], 'checks': check_ids, 'max_rounds': rounds_limit})

    rounds = []
    passed = False
    prompt = initial_prompt
    started = time.monotonic()

    for idx in range(1, rounds_limit + 1):
        res = invoke_round(prompt, idx > 1, turns_limit)
        rc = int(res.get('returncode', 1))
        agent_stdout = str(res.get('stdout') or '')
        agent_stderr = str(res.get('stderr') or '')
        check_results = [workspace.run_check(root, cid) for cid in check_ids]
        failed = [c for c in check_results if not c['passed']]
        round_entry = {
            'round': idx,
            'agent_returncode': rc,
            'agent_stdout': agent_stdout[-4000:],
            'agent_stderr': agent_stderr[-4000:],
            'checks': [{k: c[k] for k in ('id', 'passed', 'exit_code', 'seconds')} for c in check_results],
            'all_checks_passed': (len(failed) == 0),
        }
        rounds.append(round_entry)

        if rc == 0 and not failed:
            passed = True
            break
        if rc != 0 and not check_ids:
            break
        if idx < rounds_limit:
            if failed:
                prompt = build_repair_prompt(idx + 1, clean_goal, failed, agent_stderr)
            else:
                prompt = (
                    'Die vorherige Runde endete mit Exitcode {}. '
                    'Prüfe den aktuellen Stand über cf_plan_get und schließe das Ziel vollständig ab: {}'
                ).format(rc, clean_goal)

    elapsed = round(time.monotonic() - started, 2)
    status = 'passed' if passed else 'failed'
    audit.record('mission_end', tool='mission', mode='autonomous', target=root,
                 status=status, details={'rounds': len(rounds), 'seconds': elapsed})
    try:
        board.add_note('Mission {} nach {} Runde(n) ({}s): {}'.format(
            'erfolgreich' if passed else 'nicht vollständig verifiziert', len(rounds), elapsed, clean_goal[:140]))
    except Exception:
        pass

    return {
        'dry_run': False,
        'passed': passed,
        'goal': clean_goal,
        'project': root,
        'snapshot': snapshot_info,
        'verify_checks': check_ids,
        'rounds': rounds,
        'seconds': elapsed,
    }
