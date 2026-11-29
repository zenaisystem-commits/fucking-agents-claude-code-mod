"""Autonomie-Profile: wie viel der Agent ohne Rückfrage darf, und welche Hooks ihn absichern.

Drei Stufen (Standard bleibt ``guarded`` = Verhalten von V7.5, nichts ändert sich):

- ``guarded``    Claude Code fragt wie gewohnt bei jeder Aktion nach.
- ``assisted``   Lesen, Git-Status/Diff und Projekt-Checks (Tests/Lint/Build) laufen ohne Rückfrage;
                 Dateiänderungen werden weiterhin bestätigt.
- ``autonomous`` Zusätzlich werden Dateiänderungen im Projekt automatisch akzeptiert
                 (``acceptEdits``), lokale Git-Commits und Skriptläufe sind erlaubt.

Für ``assisted``/``autonomous`` gilt immer:

- Es wird NIEMALS ``bypassPermissions`` verwendet.
- Projekt-Regeln (``deny``/``ask`` aus ``.claude/settings*.json``) bleiben bestehen und haben Vorrang.
  Verlangt ein Projekt ``plan`` oder ``dontAsk``, fügt dieses Modul keine Erlaubnisse hinzu.
- Ein PreToolUse-Guard (``claude_free.agent.hooks``) blockiert gefährliche Befehle und Pfade hart.
- Riskante Aktionen (``git push``, ``pip install``, ``rm``, ``curl`` ...) bleiben bei ``ask``.
"""
import shlex
import sys
from pathlib import Path

LEVELS = ('guarded', 'assisted', 'autonomous')
DEFAULT_LEVEL = 'guarded'
SERVER_NAME = 'claude-free-local'
MCP_PREFIX = 'mcp__' + SERVER_NAME + '__'

# MCP-Tools, die nur lokalen Agentenzustand oder das Projekt (lesend / kontrolliert) betreffen.
AGENT_MCP_TOOLS = (
    'cf_memory_search', 'cf_memory_record', 'cf_memory_feedback',
    'cf_plan_set', 'cf_plan_update', 'cf_plan_get', 'cf_note_add',
    'cf_project_map', 'cf_checks_detect', 'cf_checks_run',
    'cf_snapshot_create', 'cf_snapshot_list', 'cf_snapshot_restore_plan',
)

READ_ONLY_BASH = (
    'ls', 'pwd', 'wc', 'head', 'tail', 'which',
    'git status', 'git diff', 'git log', 'git show', 'git rev-parse', 'git ls-files', 'git blame',
    'git branch --list', 'git branch --show-current', 'git branch -a', 'git stash list',
)

CHECK_BASH = (
    'pytest', 'python -m pytest', 'python3 -m pytest', 'python -m unittest', 'python3 -m unittest',
    'ruff check', 'flake8', 'mypy', 'npm test', 'npm run test', 'npm run lint', 'npm run build',
    'npm run typecheck', 'pnpm test', 'pnpm run test', 'pnpm run lint', 'pnpm run build',
    'yarn test', 'yarn lint', 'yarn build', 'npx tsc', 'tsc', 'eslint',
    'cargo test', 'cargo check', 'cargo build', 'cargo clippy', 'go test', 'go build', 'go vet',
    'make test', 'make check', 'make lint', 'mvn test', 'gradle test',
)

WORK_BASH = (
    'git add', 'git commit', 'git switch -c', 'git checkout -b', 'git stash push',
    'mkdir', 'touch',
)

# Muss immer nachgefragt werden (im Headless-/Mission-Modus bedeutet das: abgelehnt).
ASK_BASH = (
    'git push', 'git reset', 'git rebase', 'git clean', 'git checkout --', 'git restore',
    'pip install', 'pip3 install', 'python -m pip', 'python3 -m pip', 'npm install', 'npm i',
    'pnpm add', 'pnpm install', 'yarn add', 'cargo install', 'go install',
    'rm', 'curl', 'wget', 'ssh', 'scp', 'rsync', 'docker', 'kubectl',
    'python -c', 'python3 -c', 'node -e',
)

# Wird nie ausgeführt (zusätzlich zum Guard-Hook als zweite Verteidigungslinie).
DENY_RULES = (
    'Bash(sudo:*)', 'Bash(su:*)', 'Bash(doas:*)', 'Bash(mkfs:*)', 'Bash(dd:*)',
    'Bash(shutdown:*)', 'Bash(reboot:*)', 'Bash(git push --force:*)', 'Bash(git push -f:*)',
    'Read(~/.ssh/**)', 'Read(~/.aws/**)', 'Read(~/.gnupg/**)', 'Read(~/.kube/**)',
    'Read(~/.local/share/claude-free/config.json)', 'Read(./.env)', 'Read(./.env.*)',
    'Edit(~/.ssh/**)', 'Edit(~/.aws/**)', 'Edit(~/.bashrc)', 'Edit(~/.zshrc)', 'Edit(~/.profile)',
    'Edit(./.env)', 'Edit(./.env.*)',
)

DEFAULT_MODES = {'guarded': 'default', 'assisted': 'default', 'autonomous': 'acceptEdits'}
RESTRICTIVE_PROJECT_MODES = ('plan', 'dontAsk')
GUARDED_TOOLS = 'Bash|Write|Edit|MultiEdit|NotebookEdit|Read'


def valid_level(value):
    return value in LEVELS


def _bash(prefixes):
    return ['Bash({}:*)'.format(p) for p in prefixes]


def profile(level):
    """Rohprofil einer Stufe als dict mit allow/ask/deny/defaultMode (ohne Projektregeln)."""
    if level not in LEVELS:
        raise ValueError('Ungültige Autonomiestufe: ' + str(level))
    if level == 'guarded':
        return {'allow': [], 'ask': [], 'deny': [], 'defaultMode': 'default'}
    allow = [MCP_PREFIX + name for name in AGENT_MCP_TOOLS]
    allow += _bash(READ_ONLY_BASH) + _bash(CHECK_BASH)
    if level == 'autonomous':
        allow += _bash(WORK_BASH)
    return {
        'allow': allow,
        'ask': _bash(ASK_BASH),
        'deny': list(DENY_RULES),
        'defaultMode': DEFAULT_MODES[level],
    }


def merge_rules(level, project_rules=None):
    """Verbindet das Stufenprofil mit den restriktiven Projektregeln (Projekt hat Vorrang)."""
    project = dict(project_rules or {})
    if level == 'guarded':
        return project
    prof = profile(level)
    deny = list(dict.fromkeys(list(project.get('deny', [])) + prof['deny']))
    ask = list(dict.fromkeys(list(project.get('ask', [])) + prof['ask']))
    out = dict(project)
    out['deny'] = deny
    out['ask'] = ask
    mode = project.get('defaultMode')
    if mode in RESTRICTIVE_PROJECT_MODES:
        # Projekt verlangt einen strengen Modus: keine zusätzlichen Erlaubnisse.
        out['defaultMode'] = mode
        return out
    blocked = set(deny) | set(ask)
    out['allow'] = [rule for rule in prof['allow'] if rule not in blocked]
    out['defaultMode'] = prof['defaultMode']
    return out


def describe(level, project_rules=None):
    """Menschenlesbare Zusammenfassung dessen, was ohne Rückfrage erlaubt ist (für --autonomy-profile)."""
    merged = merge_rules(level, project_rules)
    lines = ['Autonomiestufe: ' + level, 'Berechtigungsmodus: ' + str(merged.get('defaultMode', 'default'))]
    if level == 'guarded':
        lines.append('Keine zusätzlichen Erlaubnisse: Claude Code fragt wie gewohnt nach.')
        return '\n'.join(lines)
    lines.append('')
    lines.append('Ohne Rückfrage erlaubt ({}):'.format(len(merged.get('allow', []))))
    lines.extend('  + ' + rule for rule in merged.get('allow', []))
    lines.append('')
    lines.append('Immer mit Rückfrage ({}; im Headless-Modus abgelehnt):'.format(len(merged.get('ask', []))))
    lines.extend('  ? ' + rule for rule in merged.get('ask', []))
    lines.append('')
    lines.append('Nie erlaubt ({}):'.format(len(merged.get('deny', []))))
    lines.extend('  - ' + rule for rule in merged.get('deny', []))
    lines.append('')
    lines.append('Zusätzlich blockiert der Guard-Hook gefährliche Befehle/Pfade (Secrets, Systempfade, Force-Push, Pipe-to-Shell ...).')
    return '\n'.join(lines)


def build_hooks(level, base, project, allow_dirs=(), recall=True, python=None):
    """Claude-Code-Hooks (settings.json-Format) für die Stufe; ``None`` bei ``guarded``."""
    if level == 'guarded':
        return None
    pkg_root = str(Path(__file__).resolve().parents[2])
    prefix = 'PYTHONPATH={} {} -m claude_free.agent.hooks'.format(shlex.quote(pkg_root), shlex.quote(python or sys.executable))
    common = ' --base {} --project {}'.format(shlex.quote(str(base)), shlex.quote(str(project)))
    guard = prefix + ' guard' + common + ''.join(' --allow-dir ' + shlex.quote(str(d)) for d in allow_dirs)
    hooks = {'PreToolUse': [{'matcher': GUARDED_TOOLS, 'hooks': [{'type': 'command', 'command': guard, 'timeout': 10}]}]}
    if recall:
        hooks['SessionStart'] = [{'hooks': [{'type': 'command', 'command': prefix + ' recall' + common, 'timeout': 10}]}]
    return hooks
