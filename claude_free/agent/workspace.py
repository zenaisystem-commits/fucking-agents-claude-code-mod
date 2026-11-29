"""Workspace-Intelligenz für Claude Free (V8): Projektkarte, sichere Check-Ausführung, Git-Snapshots.

Keine externen Abhängigkeiten (Python 3.8+ stdlib).
- ``project_map``: kompakte Übersicht (Sprachen, Ordner, Schlüsseldateien, Checks, Git-Status).
- ``detect_checks`` / ``run_check``: führt nur erkannte Projekt-Checks aus (kein freies Shell-Ausführen),
  entfernt Secrets aus der Umgebung und begrenzt Laufzeit & Ausgabe.
- ``snapshot_create`` / ``snapshot_list`` / ``snapshot_restore_plan``: erstellt nicht-destruktive
  Git-Snapshots unter ``refs/claude-free/snapshots/<name>`` über eine temporäre Index-Datei.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from claude_free.core.agent_memory import redact_secrets

MAX_FILES_SCAN = 4000
MAX_SNAPSHOTS = 20
MAX_OUTPUT_CHARS = 8000
SNAPSHOT_PREFIX = 'refs/claude-free/snapshots/'

SKIP_DIRS = frozenset({
    '.git', '.hg', '.svn', 'node_modules', '__pycache__', '.pytest_cache', '.mypy_cache',
    '.ruff_cache', '.venv', 'venv', 'env', '.tox', 'dist', 'build', 'target', '.next', '.nuxt',
    'coverage', '.idea', '.vscode', 'vendor',
})

KEY_FILES = (
    'pyproject.toml', 'setup.py', 'setup.cfg', 'requirements.txt', 'Pipfile',
    'package.json', 'tsconfig.json', 'Cargo.toml', 'go.mod', 'Makefile', 'CMakeLists.txt',
    'pom.xml', 'build.gradle', 'build.gradle.kts', 'Dockerfile', 'docker-compose.yml', 'README.md',
)

EXT_LANG = {
    '.py': 'Python', '.js': 'JavaScript', '.mjs': 'JavaScript', '.cjs': 'JavaScript',
    '.ts': 'TypeScript', '.tsx': 'TypeScript', '.jsx': 'JavaScript', '.rs': 'Rust',
    '.go': 'Go', '.c': 'C', '.h': 'C/C++', '.cpp': 'C++', '.hpp': 'C++', '.cc': 'C++',
    '.java': 'Java', '.kt': 'Kotlin', '.cs': 'C#', '.rb': 'Ruby', '.php': 'PHP',
    '.sh': 'Shell', '.bash': 'Shell', '.sql': 'SQL', '.html': 'HTML', '.css': 'CSS',
    '.json': 'JSON', '.yaml': 'YAML', '.yml': 'YAML', '.toml': 'TOML', '.md': 'Markdown',
}

SECRET_ENV_RE = re.compile(r'(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|AUTH|CREDENTIAL|COOKIE|PRIVATE)', re.IGNORECASE)
SAFE_NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


class WorkspaceError(Exception):
    pass


def _root(project):
    p = Path(os.path.realpath(str(project or os.getcwd())))
    if not p.is_dir():
        raise WorkspaceError('Projektverzeichnis existiert nicht: ' + str(p))
    return p


def _clean_env():
    env = {}
    for k, v in os.environ.items():
        if SECRET_ENV_RE.search(k):
            continue
        if k.startswith('GIT_CONFIG_'):
            continue
        env[k] = v
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    return env


def _git(root, args, env=None, timeout=30):
    return subprocess.run(
        ['git', '-C', str(root)] + list(args),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        env=env if env is not None else _clean_env(), timeout=timeout,
    )


def _is_git_repo(root):
    if not shutil.which('git'):
        return False
    res = _git(root, ['rev-parse', '--is-inside-work-tree'])
    return res.returncode == 0 and res.stdout.strip() == 'true'


def _truncate_output(text):
    clean = redact_secrets(text or '')
    if len(clean) <= MAX_OUTPUT_CHARS:
        return clean
    half = MAX_OUTPUT_CHARS // 2 - 40
    return clean[:half] + '\n... [Ausgabe gekürzt: {} Zeichen] ...\n'.format(len(clean)) + clean[-half:]


def detect_checks(project):
    """Erkennt Test-, Lint-, Typecheck- und Build-Befehle eines Projekts (ohne sie auszuführen)."""
    root = _root(project)
    checks = []

    def add(cid, kind, argv, why, accepts_target=False):
        if any(c['id'] == cid for c in checks):
            return
        exe = argv[0]
        available = os.path.isabs(exe) and os.access(exe, os.X_OK) or bool(shutil.which(exe))
        checks.append({
            'id': cid, 'kind': kind, 'argv': list(argv),
            'available': available, 'why': why, 'accepts_target': accepts_target,
        })

    py = sys.executable or 'python3'
    has_py = any((root / f).exists() for f in ('pyproject.toml', 'setup.py', 'setup.cfg', 'requirements.txt')) or any(root.glob('*.py'))
    has_tests_dir = (root / 'tests').is_dir()
    pyproject_text = (root / 'pyproject.toml').read_text(encoding='utf-8', errors='replace') if (root / 'pyproject.toml').is_file() else ''

    if has_py or has_tests_dir:
        if (root / 'pytest.ini').is_file() or '[tool.pytest' in pyproject_text or shutil.which('pytest'):
            if shutil.which('pytest'):
                add('pytest', 'test', ['pytest', '-q'], 'Python-Tests (pytest)', accepts_target=True)
        if has_tests_dir:
            add('unittest', 'test', [py, '-m', 'unittest', 'discover', '-s', 'tests'], 'Python-Tests (unittest)')
        if '[tool.ruff' in pyproject_text or (root / 'ruff.toml').is_file() or (root / '.ruff.toml').is_file():
            add('ruff', 'lint', ['ruff', 'check', '.'], 'Python-Linter (ruff)')
        if '[tool.mypy' in pyproject_text or (root / 'mypy.ini').is_file():
            add('mypy', 'typecheck', ['mypy', '.'], 'Python-Typprüfung (mypy)')
        if (root / '.flake8').is_file():
            add('flake8', 'lint', ['flake8', '.'], 'Python-Linter (flake8)')

    pkg_path = root / 'package.json'
    if pkg_path.is_file():
        try:
            pkg = json.loads(pkg_path.read_text(encoding='utf-8'))
            scripts = pkg.get('scripts') if isinstance(pkg.get('scripts'), dict) else {}
        except ValueError:
            scripts = {}
        pm = 'pnpm' if (root / 'pnpm-lock.yaml').is_file() else 'yarn' if (root / 'yarn.lock').is_file() else 'npm'
        for script_name, kind in (('test', 'test'), ('lint', 'lint'), ('typecheck', 'typecheck'), ('build', 'build')):
            if script_name in scripts:
                argv = [pm, 'test'] if script_name == 'test' else [pm, 'run', script_name]
                add('{}-{}'.format(pm, script_name), kind, argv, 'package.json script "{}"'.format(script_name))
        if (root / 'tsconfig.json').is_file():
            add('tsc', 'typecheck', ['npx', 'tsc', '--noEmit'], 'TypeScript-Typprüfung (tsconfig.json)')

    if (root / 'Cargo.toml').is_file():
        add('cargo-test', 'test', ['cargo', 'test'], 'Rust-Tests (Cargo.toml)')
        add('cargo-check', 'build', ['cargo', 'check'], 'Rust-Check (Cargo.toml)')
        add('cargo-clippy', 'lint', ['cargo', 'clippy', '--all-targets'], 'Rust-Linter (clippy)')

    if (root / 'go.mod').is_file():
        add('go-test', 'test', ['go', 'test', './...'], 'Go-Tests (go.mod)')
        add('go-vet', 'lint', ['go', 'vet', './...'], 'Go-Analyse (go vet)')
        add('go-build', 'build', ['go', 'build', './...'], 'Go-Build (go.mod)')

    makefile = root / 'Makefile'
    if makefile.is_file():
        mk = makefile.read_text(encoding='utf-8', errors='replace')
        for target, kind in (('test', 'test'), ('check', 'test'), ('lint', 'lint')):
            if re.search(r'(?m)^' + target + r'\s*:', mk):
                add('make-' + target, kind, ['make', target], 'Makefile-Ziel "{}"'.format(target))

    return checks


def run_check(project, check_id, target=None, timeout=300):
    """Führt genau einen erkannten Check aus (kein freier Shell-Befehl)."""
    root = _root(project)
    checks = detect_checks(root)
    match = next((c for c in checks if c['id'] == check_id), None)
    if match is None:
        allowed = ', '.join(c['id'] for c in checks) or 'keine erkannt'
        raise WorkspaceError('Unbekannter Check "{}". Erlaubt: {}'.format(check_id, allowed))
    if not match['available']:
        raise WorkspaceError('Check "{}" ist erkannt, aber das Werkzeug "{}" ist nicht installiert.'.format(check_id, match['argv'][0]))

    argv = list(match['argv'])
    if target:
        if not match['accepts_target']:
            raise WorkspaceError('Check "{}" unterstützt keinen target-Parameter.'.format(check_id))
        if str(target).startswith('-'):
            raise WorkspaceError('target darf keine Befehlsoption sein.')
        target_path = Path(os.path.realpath(str(root / str(target))))
        try:
            if os.path.commonpath([str(target_path), str(root)]) != str(root):
                raise WorkspaceError('target liegt außerhalb des Projekts.')
        except ValueError:
            raise WorkspaceError('target liegt außerhalb des Projekts.') from None
        argv.extend(['--', str(target)])

    bound_timeout = max(5, min(1800, int(timeout)))
    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            argv, cwd=str(root), env=_clean_env(),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            universal_newlines=True, timeout=bound_timeout,
        )
        exit_code = proc.returncode
        raw_out = proc.stdout or ''
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        raw_out = (exc.stdout or '') if isinstance(exc.stdout, str) else ''

    elapsed = round(time.monotonic() - started, 2)
    return {
        'id': match['id'],
        'kind': match['kind'],
        'command': ' '.join(argv),
        'exit_code': exit_code,
        'passed': (exit_code == 0 and not timed_out),
        'timed_out': timed_out,
        'seconds': elapsed,
        'output': _truncate_output(raw_out),
    }


def project_map(project):
    """Kompakte Orientierungskarte eines Projekts."""
    root = _root(project)
    langs = Counter()
    top_counts = Counter()
    scanned = 0
    truncated = False

    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith('.git'))
        rel_dir = os.path.relpath(dirpath, str(root))
        top_key = '.' if rel_dir == '.' else rel_dir.split(os.sep, 1)[0]
        for fname in filenames:
            scanned += 1
            if scanned > MAX_FILES_SCAN:
                truncated = True
                break
            top_counts[top_key] += 1
            ext = os.path.splitext(fname)[1].lower()
            if ext in EXT_LANG:
                langs[EXT_LANG[ext]] += 1
        if truncated:
            break

    key_files = [name for name in KEY_FILES if (root / name).is_file()]
    checks = [
        {'id': c['id'], 'kind': c['kind'], 'command': ' '.join(c['argv']), 'available': c['available']}
        for c in detect_checks(root)
    ]

    git_info = {'is_repo': False}
    if _is_git_repo(root):
        branch = _git(root, ['rev-parse', '--abbrev-ref', 'HEAD']).stdout.strip()
        porcelain = _git(root, ['status', '--porcelain']).stdout.splitlines()
        untracked = sum(1 for line in porcelain if line.startswith('??'))
        changed = len(porcelain) - untracked
        log = _git(root, ['log', '-n', '5', '--oneline']).stdout.splitlines()
        git_info = {
            'is_repo': True,
            'branch': branch,
            'changed_files': changed,
            'untracked_files': untracked,
            'recent_commits': log,
        }

    return {
        'root': str(root),
        'languages': dict(langs.most_common(10)),
        'top_level': [{'path': k, 'files': v} for k, v in top_counts.most_common(12)],
        'key_files': key_files,
        'checks': checks,
        'files_scanned': min(scanned, MAX_FILES_SCAN),
        'scan_truncated': truncated,
        'git': git_info,
    }


def _prune_snapshots(root):
    res = _git(root, ['for-each-ref', '--sort=-creatordate', '--format=%(refname)', SNAPSHOT_PREFIX])
    if res.returncode != 0:
        return
    refs = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    for old_ref in refs[MAX_SNAPSHOTS:]:
        _git(root, ['update-ref', '-d', old_ref])


def snapshot_create(project, name=None):
    """Erstellt einen nicht-destruktiven Git-Snapshot unter ``refs/claude-free/snapshots/<name>``."""
    root = _root(project)
    if not _is_git_repo(root):
        raise WorkspaceError('Kein Git-Repository: Snapshots erfordern ein initialisiertes Git-Repo.')
    snap_name = name.strip() if isinstance(name, str) and name.strip() else time.strftime('snap-%Y%m%d-%H%M%S')
    if not SAFE_NAME_RE.match(snap_name):
        raise WorkspaceError('Ungültiger Snapshot-Name (erlaubt: Buchstaben, Ziffern, . _ -).')

    head_res = _git(root, ['rev-parse', '--verify', 'HEAD'])
    parent_args = ['-p', head_res.stdout.strip()] if head_res.returncode == 0 else []

    fd, tmp_index = tempfile.mkstemp(prefix='cf_git_idx_')
    os.close(fd)
    os.unlink(tmp_index)
    env = _clean_env()
    env['GIT_INDEX_FILE'] = tmp_index
    env.setdefault('GIT_AUTHOR_NAME', 'claude-free')
    env.setdefault('GIT_AUTHOR_EMAIL', 'claude-free@local')
    env.setdefault('GIT_COMMITTER_NAME', 'claude-free')
    env.setdefault('GIT_COMMITTER_EMAIL', 'claude-free@local')
    try:
        if head_res.returncode == 0:
            _git(root, ['read-tree', 'HEAD'], env=env)
        add_res = _git(root, ['add', '-A'], env=env)
        if add_res.returncode != 0:
            raise WorkspaceError('Snapshot konnte Dateien nicht erfassen: ' + add_res.stderr.strip())
        tree_res = _git(root, ['write-tree'], env=env)
        if tree_res.returncode != 0:
            raise WorkspaceError('Snapshot konnte Tree nicht schreiben: ' + tree_res.stderr.strip())
        tree_sha = tree_res.stdout.strip()
        commit = _git(root, ['commit-tree', tree_sha] + parent_args + ['-m', 'claude-free snapshot: ' + snap_name], env=env)
        if commit.returncode != 0:
            raise WorkspaceError('Snapshot-Commit fehlgeschlagen: ' + commit.stderr.strip())
    finally:
        if os.path.exists(tmp_index):
            os.unlink(tmp_index)
        env.pop('GIT_INDEX_FILE', None)

    sha = commit.stdout.strip()
    ref = SNAPSHOT_PREFIX + snap_name
    upd = _git(root, ['update-ref', ref, sha])
    if upd.returncode != 0:
        raise WorkspaceError('Snapshot-Ref konnte nicht gespeichert werden: ' + upd.stderr.strip())
    _prune_snapshots(root)

    diff_summary = ''
    if head_res.returncode == 0:
        d = _git(root, ['diff', '--shortstat', 'HEAD', sha])
        diff_summary = d.stdout.strip()

    return {
        'name': snap_name,
        'ref': ref,
        'commit': sha[:12],
        'changes_vs_head': diff_summary or 'keine Änderungen gegenüber HEAD',
        'note': 'Arbeitsverzeichnis und Index wurden nicht verändert.',
    }


def snapshot_list(project):
    root = _root(project)
    if not _is_git_repo(root):
        return {'snapshots': [], 'note': 'Kein Git-Repository.'}
    res = _git(root, ['for-each-ref', '--sort=-creatordate', '--format=%(refname:short)\t%(objectname:short)\t%(creatordate:iso8601)', SNAPSHOT_PREFIX])
    items = []
    if res.returncode == 0:
        for line in res.stdout.splitlines():
            parts = line.split('\t')
            if len(parts) == 3:
                short_name = parts[0].split('snapshots/', 1)[-1]
                items.append({'name': short_name, 'commit': parts[1], 'created': parts[2]})
    return {'snapshots': items}


def snapshot_restore_plan(project, name):
    """Zeigt Diff und Wiederherstellungsbefehl für einen Snapshot — führt NIEMALS automatisch aus."""
    root = _root(project)
    if not _is_git_repo(root):
        raise WorkspaceError('Kein Git-Repository.')
    if not isinstance(name, str) or not SAFE_NAME_RE.match(name.strip()):
        raise WorkspaceError('Ungültiger Snapshot-Name.')
    ref = SNAPSHOT_PREFIX + name.strip()
    verify = _git(root, ['rev-parse', '--verify', ref])
    if verify.returncode != 0:
        raise WorkspaceError('Snapshot nicht gefunden: ' + name.strip())
    diff = _git(root, ['diff', '--stat', ref])
    return {
        'executed': False,
        'snapshot': name.strip(),
        'ref': ref,
        'commit': verify.stdout.strip()[:12],
        'diff_vs_snapshot': _truncate_output(diff.stdout),
        'restore_commands': [
            'git checkout {} -- .'.format(ref),
            '# Hinweis: Untracked-Dateien, die nach dem Snapshot neu entstanden sind, bleiben erhalten.',
        ],
    }
