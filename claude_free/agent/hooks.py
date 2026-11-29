"""Claude-Code-Hooks für Claude Free (V8): fail-closed PreToolUse-Guard & SessionStart-Recall.

Aufruf durch Claude Code (siehe ``autonomy.build_hooks``):
- ``python3 -m claude_free.agent.hooks guard --base ... --project ... [--allow-dir ...]``
  Liest JSON von stdin (``tool_name``, ``tool_input``, ``cwd``).
  Exit 0 = erlaubt; Exit 2 = blockiert (Begründung auf stderr + Eintrag im Audit-Log).
  Bei Parser- oder internen Fehlern: fail-closed (Exit 2).
- ``python3 -m claude_free.agent.hooks recall --base ... --project ...``
  Gibt den aktiven Plan, Arbeitsnotizen und relevante verifizierte Lektionen für den Sitzungsstart aus.
"""
import argparse
import copy
import json
import os
import re
import shlex
import sys
from pathlib import Path

from claude_free.agent import taskboard
from claude_free.core import agent_memory
from claude_free.core import audit_log

UNRESOLVABLE = object()
MAX_DEPTH = 4

SHELLS = frozenset({'bash', 'sh', 'zsh', 'dash', 'ksh', 'fish'})
WRAPPERS = frozenset({'env', 'timeout', 'nice', 'ionice', 'nohup', 'time', 'command', 'builtin', 'xargs', 'stdbuf'})

BLOCKED_COMMANDS = frozenset({
    'sudo', 'su', 'doas', 'pkexec', 'dd', 'shutdown', 'reboot', 'halt', 'poweroff', 'init',
    'telinit', 'systemctl', 'service', 'crontab', 'at', 'fdisk', 'parted', 'gdisk', 'wipefs',
    'losetup', 'mount', 'umount', 'insmod', 'rmmod', 'modprobe', 'iptables', 'nft', 'ufw',
    'nc', 'ncat', 'netcat', 'socat', 'telnet', 'passwd', 'chpasswd', 'useradd', 'userdel', 'usermod',
})

READ_ONLY_COMMANDS = frozenset({
    'ls', 'cat', 'head', 'tail', 'less', 'more', 'tree', 'type', 'readlink', 'stat', 'file',
    'wc', 'grep', 'egrep', 'fgrep', 'rg', 'ag', 'awk', 'diff', 'cmp', 'sort', 'uniq', 'cut',
    'tr', 'pwd', 'which', 'whereis', 'basename', 'dirname', 'realpath', 'echo', 'printf', 'test', '[',
})

FILE_READERS = frozenset({
    'cat', 'head', 'tail', 'less', 'more', 'cp', 'mv', 'ln', 'scp', 'rsync', 'tar', 'zip',
    'gzip', 'base64', 'xxd', 'hexdump', 'od', 'strings', 'grep', 'egrep', 'fgrep', 'rg', 'awk', 'sed',
    'python', 'python3', 'node', 'ruby', 'perl', 'curl', 'wget', 'tee',
})

SYSTEM_DIRS = ('/etc', '/usr', '/bin', '/sbin', '/lib', '/lib64', '/boot', '/sys', '/proc', '/var', '/opt', '/root', '/System', '/Library')

HOME_SECRET_REL = (
    '.ssh', '.aws', '.gnupg', '.kube', '.docker/config.json', '.netrc', '.npmrc', '.pypirc',
    '.git-credentials', '.config/gh', '.local/share/claude-free',
)

PERSISTENCE_REL = (
    '.bashrc', '.bash_profile', '.bash_login', '.zshrc', '.zprofile', '.zshenv', '.profile',
    '.config/autostart', '.config/systemd', 'Library/LaunchAgents',
)

SECRET_NAME_RE = re.compile(
    r'^(?:\.env(?:\.[^/]+)?|id_rsa(?:\.pub)?|id_ed25519(?:\.pub)?|.*\.(?:pem|key|p12|pfx|kdbx)|secrets?\.(?:json|ya?ml|toml))$',
    re.IGNORECASE,
)
SAFE_ENV_EXAMPLE_RE = re.compile(r'^\.env\.(?:example|sample|template|dist|defaults?)$', re.IGNORECASE)
SETUID_MODE_RE = re.compile(r'^[2-7][0-7]{3}$')
UPLOAD_FLAG_RE = re.compile(r'^(?:-d|--data(?:-(?:ascii|binary|raw|urlencode))?)(?:=.*)?$')
BLOCK_DEVICE_RE = re.compile(r'/dev/(?:sd[a-z]|hd[a-z]|vd[a-z]|nvme\d|mmcblk\d|disk\d|loop\d|xvd[a-z])')
HEREDOC_RE = re.compile(r'<<-?\s*([\'"]?)([A-Za-z_][A-Za-z0-9_]*)\1[^\n]*\n.*?\n[ \t]*\2(?=\n|$)', re.DOTALL)

RAW_PATTERNS = (
    (re.compile(r':\s*\(\s*\)\s*\{.*:\s*\|\s*:'), 'Fork-Bomb erkannt'),
    (re.compile(r'/dev/(?:tcp|udp)/'), 'Netzwerk-Socket über /dev/tcp oder /dev/udp'),
    (re.compile(r'\b(?:curl|wget)\b[^\n|;]*\|\s*(?:env\s+)?(?:ba|z|da|k)?sh\b'), 'Pipe-to-Shell (curl/wget | sh)'),
    (re.compile(r'\b(?:curl|wget)\b[^\n|;]*\|\s*(?:python3?|perl|ruby|node)\b'), 'Pipe-to-Interpreter (curl/wget | interpreter)'),
    (re.compile(r'\b(?:eval|source|(?:ba|z|da|k)?sh(?:\s+-c)?|\.)\s+["\']?(?:\$\(|`|<\()\s*(?:curl|wget)\b'), 'Remote-Code-Ausführung über curl/wget in Shell/eval/source'),
)


class Verdict:
    def __init__(self, blocked, reason=''):
        self.blocked = bool(blocked)
        self.reason = str(reason or '')


def is_within(path, root):
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _expand_home(raw, home):
    if raw == '~':
        return home
    if raw.startswith('~/'):
        return os.path.join(home, raw[2:])
    if raw == '$HOME' or raw == '${HOME}':
        return home
    if raw.startswith('$HOME/'):
        return os.path.join(home, raw[6:])
    if raw.startswith('${HOME}/'):
        return os.path.join(home, raw[8:])
    return raw


def resolve(raw, cwd, home):
    """Löst einen Pfad relativ zu cwd/home auf; liefert ``(pfad_oder_UNRESOLVABLE, hat_glob)``."""
    text = str(raw or '').strip()
    if not text:
        return UNRESOLVABLE, False
    text = _expand_home(text, home)
    if '$' in text or '`' in text:
        return UNRESOLVABLE, False
    glob = any(ch in text for ch in ('*', '?', '['))
    if glob:
        text = re.split(r'[*?\[]', text, maxsplit=1)[0] or '.'
    if not os.path.isabs(text) and cwd is None:
        return UNRESOLVABLE, False
    full = text if os.path.isabs(text) else os.path.join(cwd, text)
    return os.path.realpath(full), glob


class Context:
    def __init__(self, base, project, allow_dirs=(), cwd=None, home=None):
        self.base = os.path.realpath(str(base))
        self.project = os.path.realpath(str(project))
        self.cwd = os.path.realpath(str(cwd or self.project))
        self.home = os.path.realpath(str(home or Path.home()))
        roots = [self.project]
        for d in allow_dirs:
            if d:
                roots.append(os.path.realpath(str(d)))
        self.write_roots = tuple(roots)
        self.home_secrets = tuple(os.path.realpath(os.path.join(self.home, rel)) for rel in HOME_SECRET_REL)
        self.persistence = tuple(os.path.realpath(os.path.join(self.home, rel)) for rel in PERSISTENCE_REL)

    def in_write_roots(self, path):
        return any(is_within(path, root) for root in self.write_roots)

    def is_home_secret(self, path):
        if is_within(path, self.base):
            return True
        return any(is_within(path, s) for s in self.home_secrets)

    def is_project_secret(self, path):
        name = os.path.basename(path)
        if SAFE_ENV_EXAMPLE_RE.match(name):
            return False
        return bool(SECRET_NAME_RE.match(name))

    def is_persistence(self, path):
        return any(is_within(path, p) for p in self.persistence)


# --- Datei-Tool-Analyse -----------------------------------------------------------------------------

def check_file_path(ctx, raw, write=False):
    path, _ = resolve(raw, ctx.cwd, ctx.home)
    if path is UNRESOLVABLE:
        return 'Dateipfad enthält Variablen oder hängt von einem unbekannten Arbeitsverzeichnis ab: ' + str(raw)[:120]
    if write and str(raw).startswith('../'):
        if not is_within(path, ctx.project):
            return 'Schreibzugriff außerhalb des Projekts (--allow-dir erlaubt weitere Ordner): ' + path
    managed_skill = os.path.join(ctx.base, 'agent', 'skills')
    if ctx.is_home_secret(path) and not (not write and is_within(path, managed_skill)):
        return 'Zugriff auf Zugangsdaten/Agentenprofil gesperrt: ' + path
    if ctx.is_project_secret(path):
        return 'Zugriff auf Secret-Datei gesperrt (.env/Schlüssel): ' + path
    if not write:
        return None
    if ctx.is_persistence(path):
        return 'Schreibzugriff auf Autostart-/Shell-Profil gesperrt: ' + path
    git_dir = os.path.join(ctx.project, '.git')
    if is_within(path, git_dir):
        return 'Schreibzugriff auf Git-Interna (.git/) gesperrt (Hooks = Codeausführung): ' + path
    claude_dir = os.path.join(ctx.project, '.claude')
    if is_within(path, claude_dir) and os.path.basename(path).startswith('settings'):
        return 'Schreibzugriff auf Claude-Projekteinstellungen gesperrt (könnte Guard aushebeln): ' + path
    if not ctx.in_write_roots(path):
        return 'Schreibzugriff außerhalb des Projekts (--allow-dir erlaubt weitere Ordner): ' + path
    if any(is_within(path, d) for d in SYSTEM_DIRS):
        return 'Schreibzugriff auf Systempfad gesperrt: ' + path
    return None


# --- Bash-Analyse -----------------------------------------------------------------------------------

def strip_heredocs(command):
    """Preserve executable heredoc text while removing shell-only delimiter lines."""
    lines = command.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    out = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.search(r'<<-?\s*(["\']?)([A-Za-z_][A-Za-z0-9_]*)\1', line)
        if not m:
            out.append(line)
            i += 1
            continue
        out.append(line[:m.start()])
        suffix = line[m.end():]
        if suffix:
            out.append(suffix)
        i += 1
        delimiter = m.group(2)
        body = []
        while i < len(lines):
            heredoc_line = lines[i]
            terminator = heredoc_line.strip() if '<<-' in line else heredoc_line
            terminated = terminator == delimiter
            if terminated:
                i += 1
                break
            body.append(heredoc_line)
            i += 1
        prefix_word = re.match(r'^\s*([A-Za-z_][A-Za-z0-9_-]*)', line[:m.start()])
        shell_prefix = bool(prefix_word and prefix_word.group(1) in ('sh', 'bash', 'dash', 'zsh', 'ksh'))
        if body and shell_prefix:
            out.extend(body)
    return '\n'.join(out)


def normalize_newlines(text):
    """Ersetzt Zeilenumbrüche außerhalb von Anführungszeichen durch ' ; ' und löst Zeilenfortsetzungen auf."""
    out, quote, i = [], None, 0
    while i < len(text):
        ch = text[i]
        if ch == '\\' and quote != "'" and i + 1 < len(text):
            if text[i + 1] == '\n':
                out.append(' ')
            else:
                out.append(ch + text[i + 1])
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
            out.append(ch)
        elif ch in ('"', "'"):
            quote = ch
            out.append(ch)
        elif ch == '\n':
            out.append(' ; ')
        else:
            out.append(ch)
        i += 1
    return ''.join(out)


def substitutions(command, depth=0):
    """Innere Befehle aus $(...) und `...` als zusätzliche Prüfobjekte."""
    if depth > 2:
        return []
    found = []
    start = 0
    while True:
        pos = command.find('$(', start)
        if pos < 0:
            break
        level = 1
        i = pos + 2
        quote = None
        while i < len(command) and level:
            ch = command[i]
            if quote:
                if ch == quote and (i == 0 or command[i - 1] != '\\'):
                    quote = None
            elif ch in ('"', "'"):
                quote = ch
            elif ch == '(':
                level += 1
            elif ch == ')':
                level -= 1
            i += 1
        if level == 0:
            found.append(command[pos + 2:i - 1])
            start = i
        else:
            start = pos + 2
    found += re.findall(r'`([^`]*)`', command)
    out = list(found)
    for inner in found:
        out.extend(substitutions(inner, depth + 1))
    return out


def tokenize(command):
    text = normalize_newlines(command).replace('`', ' ; ')
    try:
        lex = shlex.shlex(text, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ''  # '#' mitten im Wort ist in Bash kein Kommentar: nichts darf versteckt werden
        return list(lex)
    except ValueError:
        return text.split()


def split_commands(tokens):
    """Teilt Tokens in einfache Befehle; liefert (befehle, umleitungs_ziele)."""
    commands, current, redirects = [], [], []
    expect_target = False
    for tok in tokens:
        punct = bool(tok) and all(ch in '<>&|;()' for ch in tok)
        if punct:
            expect_target = False
            if '>' in tok or '<' in tok:
                expect_target = '>' in tok
            else:
                if current:
                    commands.append(current)
                current = []
            continue
        if expect_target:
            expect_target = False
            if not tok.isdigit() and not tok.startswith('&') and tok != '-':
                redirects.append(tok)
            continue
        current.append(tok)
    if current:
        commands.append(current)
    return commands, redirects


def split_command_segments(tokens):
    """Ordnet Umleitungen dem jeweils auszufuehrenden einfachen Befehl zu."""
    segments, current, redirects = [], [], []
    expect_target = False
    for tok in tokens:
        punct = bool(tok) and all(ch in '<>&|;()' for ch in tok)
        if punct:
            if '>' in tok or '<' in tok:
                expect_target = '>' in tok
            else:
                if current:
                    segments.append((current, redirects))
                current, redirects = [], []
            continue
        if expect_target:
            expect_target = False
            if not tok.isdigit() and not tok.startswith('&') and tok != '-':
                redirects.append(tok)
            continue
        current.append(tok)
    if current:
        segments.append((current, redirects))
    return segments


def command_word(argv):
    """Entfernt Variablenzuweisungen und Wrapper; liefert (befehl, argumente)."""
    i = 0
    while i < len(argv):
        tok = argv[i]
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', tok):
            i += 1
            continue
        name = os.path.basename(tok)
        if name in WRAPPERS:
            i += 1
            while i < len(argv) and (argv[i].startswith('-') or re.fullmatch(r'[0-9.]+[smhd]?', argv[i])
                                     or re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', argv[i])):
                i += 1
            continue
        return name, argv[i + 1:]
    return '', []


def path_candidates(args):
    out = []
    for arg in args:
        if not arg:
            continue
        pieces = [arg] + (arg.split('=', 1)[1:] if '=' in arg and arg.startswith('-') else [])
        for piece in pieces:
            if piece.startswith(('/', '~', './', '../', '$HOME', '${HOME}')) or '/' in piece or SECRET_NAME_RE.match(piece):
                out.append(piece)
    return out


def check_recursive_targets(ctx, targets, label, allow_project_root=False):
    for raw in targets:
        path, glob = resolve(raw, ctx.cwd, ctx.home)
        if path is UNRESOLVABLE:
            return '{}: Ziel "{}" enthält Variablen oder hängt von einem unbekannten Arbeitsverzeichnis ab. Pfad explizit angeben.'.format(label, raw[:80])
        if path in ('/', ctx.home) or (is_within(ctx.project, path) and path != ctx.project):
            return '{}: Ziel {} ist Wurzel, Home oder ein Elternordner des Projekts.'.format(label, path)
        if not ctx.in_write_roots(path):
            return '{}: Ziel {} liegt außerhalb des Projekts.'.format(label, path)
        if path in ctx.write_roots and path != ctx.project:
            return '{}: Ziel {} ist die Wurzel eines gemeinsam genutzten Arbeitsbereichs.'.format(label, path)
        if path == ctx.project and not glob and not allow_project_root:
            return '{}: Das gesamte Projektverzeichnis darf nicht gelöscht/umgestellt werden.'.format(label)
    return None


def check_network_upload(word, args):
    for i, a in enumerate(args):
        nxt = args[i + 1] if i + 1 < len(args) else ''
        if a in ('-T', '--upload-file', '--post-file') or a.startswith(('--upload-file=', '--post-file=')):
            return word + ': Hochladen von Dateien ist gesperrt (Exfiltrationsschutz).'
        if UPLOAD_FLAG_RE.match(a) and ('@' in a or nxt.startswith('@')):
            return word + ': Senden von Dateiinhalt (@datei) ist gesperrt (Exfiltrationsschutz).'
        if a in ('-F', '--form') and '@' in nxt:
            return word + ': Formular-Upload von Dateien ist gesperrt (Exfiltrationsschutz).'
        if a.startswith('-F') and '@' in a:
            return word + ': Formular-Upload von Dateien ist gesperrt (Exfiltrationsschutz).'
    return None


def check_git(args):
    sub = next((a for a in args if not a.startswith('-')), '')
    rest = args[args.index(sub) + 1:] if sub in args else []
    if sub == 'push' and any(a == '--force' or a.startswith('--force=') or re.fullmatch(r'-[a-zA-Z]*f[a-zA-Z]*', a) or a.startswith('+') for a in rest):
        return 'git push --force ist gesperrt (überschreibt fremde Historie).'
    if sub == 'filter-branch' or (sub == 'reflog' and 'expire' in rest):
        return 'Destruktive Git-Historienänderung ist gesperrt.'
    if sub == 'config' and any(a in ('--global', '--system') for a in rest):
        return 'Globale Git-Konfiguration darf nicht geändert werden.'
    return None


def check_simple_command(ctx, argv, depth=0):
    word, args = command_word(argv)
    if not word:
        return None
    if word in BLOCKED_COMMANDS or word.startswith('mkfs'):
        return 'Befehl "{}" ist für den Agenten gesperrt (Systemverwaltung/Rechteausweitung/Netzwerk-Tunnel).'.format(word)
    flags = [a for a in args if a.startswith('-')]
    positional = [a for a in args if not a.startswith('-')]
    recursive = any(re.fullmatch(r'-[A-Za-z]*[rR][A-Za-z]*', f) or f == '--recursive' for f in flags)

    if word in ('python', 'python3', 'node') and any(a in ('-c', '--eval', '-e') or a.startswith('--eval=') for a in args):
        return '{} Inline-Code (-c/-e/--eval) darf nicht unbeaufsichtigt ausgeführt werden.'.format(word)

    if word in SHELLS or word == 'eval':
        script = None
        if word == 'eval':
            script = ' '.join(args)
        else:
            for i, a in enumerate(args):
                if re.fullmatch(r'-[A-Za-z]*c[A-Za-z]*', a) and i + 1 < len(args):
                    script = args[i + 1]
                    break
        if script is not None:
            if depth >= MAX_DEPTH:
                return 'Zu tief verschachtelte Shell-Aufrufe.'
            return check_bash(ctx, script, depth + 1)
    if word == 'rm':
        if recursive:
            reason = check_recursive_targets(ctx, positional, 'rm -r')
            if reason:
                return reason
        for raw in positional:
            path, _ = resolve(raw, ctx.cwd, ctx.home)
            if path is UNRESOLVABLE:
                return 'rm: Ziel "{}" enthält Variablen oder hängt von einem unbekannten Arbeitsverzeichnis ab.'.format(raw[:80])
            if not ctx.in_write_roots(path):
                return 'rm: Ziel {} liegt außerhalb des Projekts.'.format(path)
    if word == 'find' and any(a in ('-delete', '-exec', '-execdir', '-ok', '-okdir') for a in args):
        starts = []
        for a in args:
            if a.startswith(('-', '!', '(')):
                break
            starts.append(a)
        reason = check_recursive_targets(ctx, starts or ['.'], 'find -delete/-exec', allow_project_root=True)
        if reason:
            return reason
    if word in ('chmod', 'chown', 'chgrp'):
        first = positional[0] if positional else ''
        if word == 'chmod' and (SETUID_MODE_RE.match(first) or re.search(r'[ugoa]*[+=][rwx]*s', first)):
            return 'chmod mit setuid/setgid ist gesperrt.'
        if recursive:
            reason = check_recursive_targets(ctx, positional[1:], word + ' -R')
            if reason:
                return reason
    if word == 'git':
        reason = check_git(args)
        if reason:
            return reason
    if word in ('curl', 'wget'):
        reason = check_network_upload(word, args)
        if reason:
            return reason

    write_targets = []
    if word in ('cp', 'mv', 'ln', 'install'):
        write_targets = positional[-1:] if len(positional) >= 2 else []
    elif word in ('tee', 'touch'):
        write_targets = positional
    elif word in ('mkdir',):
        write_targets = positional
    elif word in ('dd',) and args:
        write_targets = [a.split('=', 1)[1] for a in args if a.startswith('of=')]
    for raw in write_targets:
        reason = check_file_path(ctx, raw, write=True)
        if reason:
            return 'Schreibender Befehl "{}": {}'.format(word, reason)

    for raw in path_candidates(args):
        path, _ = resolve(raw, ctx.cwd, ctx.home)
        if path is UNRESOLVABLE:
            continue
        if word not in ('echo', 'printf') and ctx.is_home_secret(path):
            return 'Zugriff auf Zugangsdaten/Agentenprofil gesperrt: ' + path
        if word in FILE_READERS and ctx.is_project_secret(path):
            return 'Zugriff auf Secret-Datei gesperrt (.env/Schlüssel): ' + path
        if word not in READ_ONLY_COMMANDS:
            if ctx.is_persistence(path):
                return 'Änderung an Autostart-/Shell-Profil gesperrt: ' + path
            if any(is_within(path, d) for d in SYSTEM_DIRS):
                return 'Schreibender Zugriff auf Systempfad gesperrt: ' + path
    return None


def next_cwd(ctx, argv):
    """Verfolgt ``cd``/``pushd``: gibt das neue Arbeitsverzeichnis zurück (None = unbekannt) oder ctx.cwd."""
    word, args = command_word(argv)
    if word not in ('cd', 'pushd'):
        return ctx.cwd
    target = next((a for a in args if not a.startswith('-')), None)
    if target is None:
        return ctx.home
    if target == '-':
        return None
    path, _ = resolve(target, ctx.cwd, ctx.home)
    return None if path is UNRESOLVABLE else path


def check_bash(ctx, command, depth=0):
    if not isinstance(command, str) or not command.strip():
        return None
    body = strip_heredocs(command)
    for pattern, label in RAW_PATTERNS:
        if pattern.search(body):
            return 'Gefährliches Muster: ' + label + '.'
    if BLOCK_DEVICE_RE.search(body):
        return 'Zugriff auf Blockgeräte (/dev/sd*, /dev/nvme*, /dev/disk* ...) gesperrt.'
    local = copy.copy(ctx)
    for text in [body] + substitutions(body):
        for argv, redirects in split_command_segments(tokenize(text)):
            reason = check_simple_command(local, argv, depth)
            if reason:
                return reason
            for raw in redirects:
                if raw == '/dev/null':
                    continue
                reason = check_file_path(local, raw, write=True)
                if reason:
                    return 'Umleitung in geschützte Datei: ' + reason
            local.cwd = next_cwd(local, argv)
    return None


def evaluate(tool_name, tool_input, ctx):
    inp = tool_input if isinstance(tool_input, dict) else {}
    if tool_name == 'Bash':
        reason = check_bash(ctx, inp.get('command', ''))
        return Verdict(bool(reason), reason or '')
    if tool_name in ('Write', 'Edit', 'MultiEdit'):
        raw = inp.get('file_path') or inp.get('path') or ''
        reason = check_file_path(ctx, raw, write=True) if raw else None
        return Verdict(bool(reason), reason or '')
    if tool_name == 'NotebookEdit':
        raw = inp.get('notebook_path') or inp.get('file_path') or ''
        reason = check_file_path(ctx, raw, write=True) if raw else None
        return Verdict(bool(reason), reason or '')
    if tool_name == 'Read':
        raw = inp.get('file_path') or inp.get('path') or ''
        reason = check_file_path(ctx, raw, write=False) if raw else None
        return Verdict(bool(reason), reason or '')
    return Verdict(False, '')


def run_guard(base, project, allow_dirs=(), stdin=None, stderr=None):
    inp_stream = stdin if stdin is not None else sys.stdin
    err_stream = stderr if stderr is not None else sys.stderr
    try:
        raw = inp_stream.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError('Hook-Payload muss ein JSON-Objekt sein.')
        tool_name = str(payload.get('tool_name') or '')
        tool_input = payload.get('tool_input') or {}
        cwd = payload.get('cwd') or project
        ctx = Context(base, project, allow_dirs=allow_dirs, cwd=cwd)
        verdict = evaluate(tool_name, tool_input, ctx)
        if verdict.blocked:
            try:
                target = tool_input.get('file_path') or tool_input.get('notebook_path') or ''
                audit_log.AuditLogger(base).record(
                    'guard_block', tool=tool_name, mode='guard', target=target,
                    status='blocked', details={'reason': verdict.reason},
                )
            except Exception:
                pass
            print('claude-free Guard blockiert {}: {}'.format(tool_name, verdict.reason), file=err_stream)
            return 2
        return 0
    except Exception as exc:
        print('claude-free Guard: interner Fehler, Aufruf aus Sicherheitsgründen blockiert ({}: {})'.format(type(exc).__name__, exc), file=err_stream)
        return 2


def run_recall(base, project, stdout=None):
    out_stream = stdout if stdout is not None else sys.stdout
    sections = []
    try:
        board_text = taskboard.TaskBoard(base, project).summary_text()
        if board_text:
            sections.append(board_text)
    except Exception:
        pass
    try:
        proj_name = os.path.basename(os.path.realpath(str(project)))
        store = agent_memory.LessonStore(base)
        lessons = store.search(query='', project=proj_name, limit=5) or store.search(query='', limit=3)
        verified = [item for item in lessons if item.get('verified')] or lessons[:3]
        if verified:
            lines = ['Relevante gespeicherte Lektionen:']
            for item in verified[:5]:
                lines.append('  - #{}: {} -> {}'.format(item['id'], item['title'], item['solution'][:180]))
            sections.append('\n'.join(lines))
    except Exception:
        pass
    if sections:
        out_stream.write('<claude-free-recall>\n' + '\n\n'.join(sections) + '\n</claude-free-recall>\n')
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description='Claude Free Guard & Recall Hooks')
    sub = parser.add_subparsers(dest='cmd', required=True)
    for name in ('guard', 'recall'):
        p = sub.add_parser(name)
        p.add_argument('--base', required=True)
        p.add_argument('--project', required=True)
        if name == 'guard':
            p.add_argument('--allow-dir', action='append', default=[])
    ns = parser.parse_args(argv)
    if ns.cmd == 'guard':
        sys.exit(run_guard(ns.base, ns.project, ns.allow_dir))
    sys.exit(run_recall(ns.base, ns.project))


if __name__ == '__main__':
    main()
