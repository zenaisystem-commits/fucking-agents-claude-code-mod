"""Publish a complete launcher package release, then switch the managed command to it."""
from contextlib import contextmanager
import fcntl
import hashlib
import os
import shlex
import shutil
import sys
import tempfile
import time
from pathlib import Path

V4 = '# claude-universal-v4 managed wrapper'
V5 = '# claude-free-v5 managed wrapper'
RELEASE_WRAPPER = '# claude-free release wrapper'
LEGACY_FLAT = ('claude_free.py', 'router.py', 'context_optimizer.py', 'review.py')
OLD = ('claude-free', 'claude-openrouter', 'claude-wend', 'claude-gemini', 'claude-vertex',
       'claude-flint', 'claude-open', 'claude-status', 'claude-setup', 'claude-models',
       'claude-test', 'claude-update', 'claude-wend-start')


def owned(path, marker):
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with path.open(encoding='utf-8') as f:
            return f.readline().strip() == '#!/bin/bash' and f.readline().strip() == marker
    except (OSError, UnicodeError):
        return False


def atomic(path, content, mode=0o700):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def private_directory(path):
    if path.is_symlink():
        raise RuntimeError('Erwarteter Installationsordner ist ein symbolischer Link: ' + str(path))
    path.mkdir(parents=True, mode=0o700, exist_ok=True)


@contextmanager
def installation_lock(base):
    private_directory(base)
    fd = os.open(str(base / 'install.lock'), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def collect_package_files(root):
    pkg_dir = Path(root) / 'claude_free'
    if not pkg_dir.is_dir():
        raise RuntimeError('Paketverzeichnis claude_free/ fehlt in ' + str(root))
    files = {}
    for path in sorted(pkg_dir.rglob('*.py')):
        if '__pycache__' in path.parts or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        files[rel] = path.read_bytes()
    if not files:
        raise RuntimeError('Keine Python-Quelldateien in claude_free/ gefunden.')
    return files


def publish_release(releases, files):
    private_directory(releases)
    digest = hashlib.sha256()
    for rel_name in sorted(files):
        data = files[rel_name]
        digest.update(rel_name.encode('ascii') + b'\0' + hashlib.sha256(data).digest())
    release = releases / digest.hexdigest()[:24]
    if release.is_symlink():
        raise RuntimeError('Programmordner ist ein symbolischer Link: ' + str(release))
    if release.exists():
        for rel_name, data in files.items():
            target = release / rel_name
            if target.is_symlink() or not target.is_file() or target.read_bytes() != data:
                raise RuntimeError('Installierter Programmstand ist beschädigt: ' + str(release))
        return release
    with tempfile.TemporaryDirectory(prefix='.install-', dir=releases) as staging:
        staged = Path(staging) / 'release'
        staged.mkdir(mode=0o700)
        for rel_name, data in files.items():
            atomic(staged / rel_name, data, mode=0o600)
        os.replace(staged, release)
    return release


def setup_path(home):
    line = 'export PATH="$HOME/.local/bin:$PATH" # claude-free-v5'
    old_line = 'export PATH="$HOME/.local/bin:$PATH" # claude-universal-v4'
    profile = next((home / name for name in ('.bash_profile', '.bash_login', '.profile') if (home / name).exists()),
                   home / '.bash_profile')
    for path in (profile, home / '.bashrc', home / '.zshrc'):
        try:
            if path.is_symlink():
                continue
            old = path.read_text(encoding='utf-8').splitlines() if path.exists() else []
            if line not in old and old_line not in old:
                with path.open('a', encoding='utf-8') as file:
                    file.write('\n' + line + '\n')
        except (OSError, UnicodeError):
            print('PATH bei Bedarf manuell ergänzen. Profil konnte nicht bearbeitet werden: ' + str(path),
                  file=sys.stderr)


def activate(base, launcher, python, files):
    releases = base / 'releases'
    has_launcher = launcher.exists() or launcher.is_symlink()
    if has_launcher and not (owned(launcher, V4) or owned(launcher, V5)):
        raise RuntimeError('An diesem Pfad liegt bereits ein anderer Launcher: ' + str(launcher))
    current = launcher.read_bytes() if has_launcher else b''
    migrate_flat = RELEASE_WRAPPER.encode() not in current and (has_launcher or not releases.exists())
    flat = []
    if migrate_flat:
        for name in LEGACY_FLAT:
            path = base / name
            if path.is_file() and not path.is_symlink():
                flat.append(path)
    legacy_wrappers = [launcher.parent / name for name in OLD
                       if name != launcher.name and owned(launcher.parent / name, V4)]
    release = publish_release(releases, files)
    wrapper = '#!/bin/bash\n{}\n{}\nPYTHONPATH={} exec {} -m claude_free "$@"\n'.format(
        V5, RELEASE_WRAPPER, shlex.quote(str(release)), shlex.quote(str(python)),
    ).encode('utf-8')
    backups = flat + legacy_wrappers
    if current and current != wrapper:
        backups.append(launcher)
    if backups:
        backup_root = base / 'backups'
        private_directory(backup_root)
        backup = backup_root / str(time.time_ns())
        backup.mkdir(mode=0o700)
        for path in backups:
            shutil.copy2(path, backup / path.name)
        print('Vorherige Programmdateien gesichert unter ' + str(backup))
    if current != wrapper:
        atomic(launcher, wrapper)
    for path in legacy_wrappers:
        try:
            if owned(path, V4):
                path.unlink()
        except OSError:
            print('Älterer Launcher konnte nicht archiviert werden: ' + str(path), file=sys.stderr)


def install(root, python, home):
    files = collect_package_files(root)
    base, bindir = home / '.local/share/claude-free', home / '.local/bin'
    launcher = bindir / 'claude-free'
    with installation_lock(base):
        bindir.mkdir(parents=True, exist_ok=True)
        activate(base, launcher, python, files)
        setup_path(home)
    print('Installiert unter ' + str(launcher))
    if not shutil.which('claude'):
        print('Claude Code separat installieren, falls der Befehl claude fehlt. Hinweise stehen in der README.')
    print('Für dieses Terminal: export PATH="$HOME/.local/bin:$PATH"')


def uninstall(home):
    launcher = home / '.local/bin/claude-free'
    base = home / '.local/share/claude-free'
    removed = False
    if base.is_dir() or owned(launcher, V5):
        with installation_lock(base):
            if owned(launcher, V5):
                launcher.unlink()
                removed = True
    print('Claude-Free-Launcher entfernt.' if removed else 'Kein verwalteter Claude-Free-Launcher gefunden.')


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--uninstall']:
            uninstall(Path.home())
        elif len(sys.argv) == 3:
            install(Path(sys.argv[1]), Path(sys.argv[2]), Path.home())
        else:
            raise RuntimeError('Bitte install.sh oder uninstall.sh verwenden.')
    except (OSError, RuntimeError) as exc:
        print('Fehler: ' + str(exc), file=sys.stderr)
        sys.exit(1)
