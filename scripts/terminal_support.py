"""Terminal presentation and read-only diagnostics; lifecycle stays in the instance CLI."""
from __future__ import annotations

import argparse
from collections import deque
from contextlib import redirect_stdout, redirect_stderr
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import sys
import subprocess
import time
from contextvars import ContextVar

_RESULT = ContextVar("terminal_result", default=None)

def record_effect(step, *, unknown=False):
    current=_RESULT.get()
    if current is not None:
        current["unknown" if unknown else "steps"].append(step)

def record_instance(name):
    current=_RESULT.get()
    if current is not None:
        current["instance"] = name


def _safe(value):
    from orchestrator.bootstrap_logging import redact_log_text
    return redact_log_text(value)


def invoke(run, argv, usage_error):
    context={'steps':[], 'unknown':[], 'instance':None}
    _RESULT.set(context)
    as_json = '--json' in argv and argv[:1] != ['--complete']
    # Streaming is intentionally not captured into an unbounded StringIO.
    follow = argv[:1] != ['--complete'] and 'logs' in argv and any(x in argv for x in ('-f', '--follow'))
    if follow:
        try:
            return run(argv)
        except KeyboardInterrupt:
            return 130
        except usage_error as exc:
            print('INVALID_ARGUMENT: ' + _safe(exc), file=sys.stderr)
            return 64
    from scripts.terminal_language import resolve, localize
    language = resolve(argv)
    live = not as_json and sys.stdout.isatty()
    out, err = io.StringIO(), io.StringIO()
    class LiveOutput:
        def write(self, value):
            out.write(value)
            return actual_stdout.write(localize(value, language))
        def flush(self):
            actual_stdout.flush()
        def fileno(self):
            return actual_stdout.fileno()
        def isatty(self):
            return actual_stdout.isatty()
    actual_stdout = sys.stdout
    try:
        with redirect_stdout(LiveOutput() if live else out), redirect_stderr(err):
            result = run(argv)
    except usage_error as exc:
        result = 64
        err.write('INVALID_ARGUMENT: ' + str(exc))
    except KeyboardInterrupt:
        result = 130
        err.write('INTERRUPTED: Command interrupted; inspect status before retrying lifecycle commands.')
    except PermissionError:
        result = 77
        err.write('PERMISSION_DENIED: Check local file permissions.')
    except OSError as exc:
        result = 74
        err.write('IO_ERROR: ' + type(exc).__name__)
    except Exception as exc:
        result = 70
        err.write('INTERNAL_ERROR: ' + type(exc).__name__ + '; inspect hashi doctor.')
    except SystemExit as exc:
        result = int(exc.code or 0)
    stdout, stderr = _safe(out.getvalue()), _safe(err.getvalue())
    from scripts.terminal_language import resolve, localize
    language = resolve(argv)
    codes = {64:'INVALID_ARGUMENT',66:'INSTANCE_NOT_FOUND',69:'SERVICE_UNAVAILABLE',70:'INTERNAL_ERROR',74:'IO_ERROR',75:'INSTANCE_BUSY',77:'PERMISSION_DENIED',78:'RUNTIME_INCOMPLETE',130:'INTERRUPTED'}
    code = codes.get(result, 'INTERNAL_ERROR')
    for known in ('START_TIMEOUT','STOP_TIMEOUT','ONBOARDING_REQUIRED','UPDATE_PENDING','ACTIVITY_UNVERIFIED','PORT_CONFLICT','CONFIRMATION_REQUIRED','PURGE_DENIED'):
        if known in stderr:
            code = known
    if 'Unknown HASHI instance:' in stderr:
        code, result = 'INSTANCE_NOT_FOUND', 66
    if 'No HASHI instance' in stderr:
        code = 'INSTANCE_REQUIRED'
    if 'ambiguous' in stderr.lower() or 'Multiple HASHI' in stderr:
        code = 'INSTANCE_AMBIGUOUS'
    if 'argument command: invalid choice' in stderr:
        code = 'UNKNOWN_COMMAND'
    if 'unrecognized arguments' in stderr and result == 64:
        code = 'INVALID_ARGUMENT'
    categories = (
        ('Permanent purge requires', 'CONFIRMATION_REQUIRED', 77),
        ('Refusing to purge external', 'PURGE_DENIED', 77),
        ('Managed data path is not', 'PURGE_DENIED', 77),
        ('Managed data marker does not match', 'PURGE_DENIED', 77),
        ('cannot launch a WSL checkout', 'ENVIRONMENT_MISMATCH', 78),
        ('cannot adopt a Windows executable', 'ENVIRONMENT_MISMATCH', 78),
        ('No approved CPython', 'RUNTIME_INCOMPLETE', 78),
        ('has not adopted it', 'UPDATE_PENDING', 78),
        ('must explicitly adopt program', 'UPDATE_PENDING', 78),
        ('could not be verified', 'ACTIVITY_UNVERIFIED', 75),
        ('cannot be verified through the local API', 'ACTIVITY_UNVERIFIED', 75),
    )
    for fragment, category, exit_code in categories:
        if result and fragment in stderr:
            code, result = category, exit_code
            break
    effects = {'steps': list(context['steps']), 'unknown': list(context['unknown'])}
    if 'Start was sent' in stderr:
        effects['steps'] = list(dict.fromkeys([*effects['steps'], 'start_requested']))
        effects['unknown'].append('readiness')
    if 'Shutdown was accepted' in stderr:
        effects['steps'].append('stop_accepted')
        effects['unknown'].append('stopped')
        code = 'STOP_TIMEOUT'
    if as_json:
        try:
            data = json.loads(stdout) if stdout.strip() else None
        except ValueError:
            data = {'message': stdout.strip()}
        print(json.dumps({'schema_version':1, 'ok':result == 0, 'command':_command(argv),
                          'instance':context['instance'] or _instance(argv), 'exit_code':result, 'data':data, 'warnings':[],
                          'error':None if result == 0 else {'code':code,'message':stderr.strip(), 'next_step':'hashi help; hashi status; hashi doctor'},
                          'effects':effects}, ensure_ascii=False))
    else:
        if stdout and not live:
            print(localize(stdout, language), end='')
        if stderr:
            prefix = '' if stderr.startswith(code + ':') else code + ': '
            print(localize(prefix + stderr.rstrip() + '\nNext: hashi help; hashi status; hashi doctor', language), file=sys.stderr)
    return result


def _instance(argv):
    for i, value in enumerate(argv):
        if value in ('--instance','-i') and i+1 < len(argv):
            return argv[i+1]
        if value.startswith('--instance='):
            return value.split('=',1)[1]
    return None


def _command(argv):
    skip = False
    for value in argv:
        if skip:
            skip = False
            continue
        if value in ('--instance','-i','--lang'):
            skip = True
        elif not value.startswith('-'):
            return value
    return 'tui'


def _configured_api_host(root):
    """The host recorded for peers in ``agents.json``, when the operator set one."""

    import json

    try:
        data = json.loads((Path(root) / 'agents.json').read_text(encoding='utf-8-sig'))
    except Exception:
        return None
    global_cfg = data.get('global') if isinstance(data, dict) else None
    if not isinstance(global_cfg, dict):
        return None
    value = str(global_cfg.get('api_host') or '').strip()
    if not value or value in {'0.0.0.0', '::'}:
        return None
    return value


def _is_loopback_host(value):
    """True when ``value`` is a loopback address; ``None`` when unset."""

    text = str(value or '').strip()
    if not text:
        return None
    if text.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return None


def _health_status(host, port, use_tls):
    """Return ``(reachable, detail)`` from a real ``/health`` request.

    A TCP connect only proves that something is listening: the round-2 probe
    called a port reachable while the service answered 503 to every request.
    Read the configured scheme/port and report the status the service returned.
    """

    import ssl
    import urllib.error
    import urllib.request

    scheme = 'https' if use_tls else 'http'
    url = f'{scheme}://{host}:{int(port)}/health'
    context = ssl._create_unverified_context() if use_tls else None
    try:
        with urllib.request.urlopen(url, timeout=1.5, context=context) as response:
            status = int(getattr(response, 'status', 0) or 0)
    except urllib.error.HTTPError as exc:
        return False, f'health returned HTTP {exc.code}'
    except Exception as exc:
        return False, type(exc).__name__
    if 200 <= status < 300:
        return True, ''
    return False, f'health returned HTTP {status}'


def _lan_probe(root):
    """Report the address a peer would use, and whether it answers right now."""

    from orchestrator import service_endpoints
    from orchestrator.remote_lifecycle import load_settings

    report = {'bind_host': None, 'publishable_host': None, 'api_host': None,
              'api_loopback_only': None, 'target': None,
              'port': None, 'scheme': None, 'reachable': None, 'detail': ''}
    # Configuration diagnostics are recorded before the settings load: an
    # unusable config is exactly when doctor has to explain itself, so a
    # failure here must not drop them.
    report['config'] = _config_probe(root)
    try:
        settings = load_settings(root)
    except Exception as exc:
        report['detail'] = type(exc).__name__ + ': remote settings unavailable'
        try:
            report['api_host'] = _configured_api_host(root)
        except Exception:
            report['api_host'] = None
        report['api_host_state'] = _api_host_state(report['api_host'])
        return report
    report['port'] = int(settings.port)
    report['scheme'] = 'https' if settings.use_tls else 'http'
    bind_host = str(getattr(settings, 'host', '') or '').strip()
    report['bind_host'] = bind_host or None
    api_host = _configured_api_host(root)
    if api_host:
        report['api_host'] = api_host
    try:
        hosts = list(service_endpoints.discover_local_hosts())
    except Exception as exc:
        report['detail'] = type(exc).__name__ + ': interface discovery unavailable'
        hosts = []
    try:
        publishable = service_endpoints.connectable_host_for_bind(
            bind_host or '0.0.0.0', candidates=hosts,
        )
    except Exception:
        publishable = None
    report['publishable_host'] = publishable
    report['api_loopback_only'] = _is_loopback_host(api_host)
    # global.api_host is the Backend API / gateway bind, not the Remote
    # listener: probing it reported a LAN Remote as unreachable whenever the
    # API was bound to loopback.
    target = publishable or '127.0.0.1'
    report['target'] = target
    reachable, detail = _health_status(target, report['port'], settings.use_tls)
    report['reachable'] = reachable
    if detail:
        report['detail'] = detail
    report['config'] = _config_probe(root)
    report['api_host_state'] = _api_host_state(report.get('api_host'))
    return report


_FIREWALL_FIELDS = {
    'enabled': ('enabled', '已启用'),
    'action': ('action', '操作'),
    'port': ('localport', '本地端口'),
    'protocol': ('protocol', '协议'),
    'profile': ('profiles', '配置文件'),
}

_TCP_CAPABLE_PROTOCOLS = {'tcp', 'any'}
_PROFILE_ALIASES = {
    'domain': 'domain', 'private': 'private', 'public': 'public', 'any': 'any',
    '域': 'domain', '专用': 'private', '公用': 'public', '任何': 'any',
}
_ALL_PROFILES = {'domain', 'private', 'public'}


def _profile_set(value):
    """Return the profiles a rule covers, or None when its scope is unreadable."""

    text = str(value or '').strip()
    if not text:
        return None
    names = {part.strip().lower() for part in text.replace('，', ',').split(',') if part.strip()}
    mapped = {_PROFILE_ALIASES.get(name, name) for name in names}
    if 'any' in mapped:
        return set(_ALL_PROFILES)
    return mapped


def _profiles_overlap(left, right):
    """Whether a block rule covers a profile an allow rule also covers.

    True when the two provably share a profile and False when they provably
    do not. None means a scope could not be read: that is a possible
    conflict, never a confirmed one.
    """

    known_left = [item for item in left if item]
    known_right = [item for item in right if item]
    if not known_left or not known_right:
        return None
    return any(a & b for a in known_left for b in known_right)
_ENABLED_VALUES = {'yes', 'true', '是'}
_ALLOW_VALUES = {'allow', '允许'}
_BLOCK_VALUES = {'block', '阻止'}


def _netsh_field(block, field):
    """Read one field from a single netsh rule block."""

    for key in _FIREWALL_FIELDS[field]:
        for line in block:
            text = line.strip()
            for separator in (':', '：'):
                if text.lower().startswith(key + separator):
                    return text[len(key) + 1:].strip()
    return ''


def _netsh_rule_blocks(lines):
    """Split netsh output into one block per rule.

    Round 2 read a fixed window of lines after the port match, so one rule's
    Action answered for its neighbour; each rule now parses on its own.
    """

    blocks, current = [], None
    for line in lines:
        stripped = line.strip().lower()
        starts = (stripped.startswith('rule name:')
                  or stripped.startswith('规则名称:')
                  or stripped.startswith('规则名称：'))
        if starts:
            if current:
                blocks.append(current)
            current = [line]
        elif current is not None:
            if line.strip():
                current.append(line)
            else:
                blocks.append(current)
                current = None
    if current:
        blocks.append(current)
    return blocks


def _port_in_localports(value, wanted):
    """True when netsh's LocalPort covers ``wanted`` (single, list or range)."""

    for token in value.replace('，', ',').split(','):
        token = token.strip()
        if not token:
            continue
        if token.lower() in {'any', '*'}:
            # "LocalPort: Any" covers every port, including the Remote one.
            return True
        if token == wanted:
            return True
        low, _, high = token.partition('-')
        if high:
            try:
                if int(low) <= int(wanted) <= int(high):
                    return True
            except (TypeError, ValueError):
                continue
    return False


def _firewall_probe(port):
    """Read-only Windows inbound-rule check for the Remote port."""

    report = {'checked': False, 'rule_present': None, 'blocked': None,
              'detail': 'not a Windows host'}
    if os.name != 'nt':
        return report
    try:
        completed = subprocess.run(
            ['netsh', 'advfirewall', 'firewall', 'show', 'rule', 'name=all', 'dir=in'],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        report.update(checked=True, detail=type(exc).__name__)
        return report
    report['checked'] = True
    if completed.returncode != 0:
        # A failed query proves nothing: report unknown, not 'no rules'.
        report['detail'] = ('netsh query failed (exit ' + str(completed.returncode)
                            + '); firewall state unknown')
        return report
    wanted = str(int(port or 0))
    allow = block = uncertain = False
    allow_profiles = []
    block_profiles = []
    for rule in _netsh_rule_blocks((completed.stdout or '').splitlines()):
        if _netsh_field(rule, 'enabled').lower() not in _ENABLED_VALUES:
            continue
        protocol = _netsh_field(rule, 'protocol').lower()
        if protocol and protocol not in _TCP_CAPABLE_PROTOCOLS:
            # A UDP-only rule cannot open or close the Remote's TCP listener.
            continue
        action = _netsh_field(rule, 'action').lower()
        if action not in _ALLOW_VALUES and action not in _BLOCK_VALUES:
            continue
        if not _port_in_localports(_netsh_field(rule, 'port'), wanted):
            continue
        profiles = _profile_set(_netsh_field(rule, 'profile'))
        if action in _ALLOW_VALUES:
            allow = True
            allow_profiles.append(profiles)
        elif protocol in {'tcp', 'any'}:
            block = True
            block_profiles.append(profiles)
        else:
            # The rule names no protocol, so it may or may not cover TCP: that
            # is not enough to report the port as blocked.
            uncertain = True
    overlap = True if not allow else _profiles_overlap(allow_profiles, block_profiles)
    if overlap is None:
        uncertain = True
    report['rule_present'] = allow
    report['uncertain'] = uncertain
    report['blocked'] = bool(block and overlap is True)
    if allow and block and overlap is True:
        report['detail'] = (f'port {wanted} has both Allow and Block inbound rules; '
                            'Block wins')
    elif allow and block and overlap is False:
        report['detail'] = ('port ' + wanted + ' has an allow rule and a block rule for '
                            'different profiles; the port is not blocked there')
    elif allow and uncertain:
        report['detail'] = ('port ' + wanted + ' has an allow rule and a block rule whose '
                            'scope is unconfirmed; possible conflict')
    elif allow:
        report['detail'] = 'inbound allow rule mentions port ' + wanted
    elif block and uncertain:
        report['detail'] = ('inbound block rule mentions port ' + wanted
                            + '; a rule without a protocol leaves the scope unconfirmed')
    elif block:
        report['detail'] = 'inbound block rule mentions port ' + wanted + '; no allow rule'
    elif uncertain:
        report['detail'] = ('a block rule without a protocol may mention port ' + wanted
                            + '; possible conflict')
    else:
        report['detail'] = 'no enabled inbound rule mentions port ' + wanted
    return report


def _config_probe(root):
    """Report whether the Remote config file is missing, unusable or fine.

    load_settings falls back to defaults, so a broken remote/config.yaml
    produces a healthy probe outcome on its own.
    """

    path = Path(root) / 'remote' / 'config.yaml'
    report = {'path': str(path), 'state': 'missing', 'error': None}
    if not path.is_file():
        return report
    try:
        import yaml

        parsed = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    except ImportError:
        parsed = {}
    except Exception as exc:
        report['state'] = 'invalid'
        report['error'] = type(exc).__name__ + ': ' + str(exc)[:160]
        return report
    if parsed is not None and not isinstance(parsed, dict):
        report['state'] = 'invalid'
        report['error'] = 'config root is ' + type(parsed).__name__ + ', expected a mapping'
        return report
    problem = _config_server_problem(parsed or {})
    if problem:
        report['state'] = 'invalid'
        report['error'] = problem
        return report
    report['state'] = 'valid'
    return report


def _config_server_problem(config):
    """Describe an unusable ``server`` section, or None when it is readable.

    YAML parses ``server: 1`` into an int, so the file looks loadable while
    load_settings cannot read it; doctor has to call that invalid.
    """

    server = config.get('server')
    if server is None:
        return None
    if not isinstance(server, dict):
        return 'server must be a mapping, found ' + type(server).__name__
    port = server.get('port')
    if port is not None and not isinstance(port, bool):
        try:
            number = int(port)
        except (TypeError, ValueError):
            return 'server.port is not a number: ' + repr(port)[:40]
        if not 0 < number <= 65535:
            return 'server.port is out of range: ' + repr(port)[:20]
    use_tls = server.get('use_tls')
    if use_tls is not None and not isinstance(use_tls, bool):
        spelling = str(use_tls).strip().lower()
        if spelling not in {'true', 'false', 'yes', 'no', 'on', 'off', '1', '0'}:
            return 'server.use_tls is not a boolean: ' + repr(use_tls)[:40]
    return None


def _api_host_state(value):
    """True for a bare bind address, False for a malformed one, None when unset."""

    text = str(value or '').strip()
    if not text:
        return None
    if '://' in text or '/' in text or ' ' in text or '\\' in text:
        return False
    if text.count(':') == 1:
        return False
    return True


def doctor(registry, inspect):
    entries = []
    for folder in os.get_exec_path():
        for suffix in ('.ps1','.cmd','.exe','') if os.name == 'nt' else ('',):
            path = Path(folder) / ('hashi' + suffix)
            if path.is_file() and str(path) not in entries:
                entries.append(str(path))
    from scripts.hashi_instance_cli import _select_runtime
    try:
        runtime = _select_runtime(registry.program_root, full=True)
        missing = []
    except Exception as exc:
        runtime = None
        missing = [type(exc).__name__ + ': approved runtime/dependencies unavailable']
    records = registry.records()
    probe_root = registry.resolved_code_root(records[0]) if records else registry.program_root
    if records:
        home = str(records[0].get('bridge_home') or '').strip()
        if home:
            # The Remote config (agents.json / instances.json / remote/config.yaml)
            # lives in the instance home; probing the program directory misread
            # installs where program and instance directories differ.
            probe_root = Path(home)
    lan = _lan_probe(probe_root)
    return {'environment':registry.environment_id, 'entry':str(registry.program_root / 'cli.js'),
            'path_entries':entries,'runtime':runtime,'missing':missing,
            'instances':[inspect(r, registry.resolved_code_root(r)) for r in records],
            'lan':lan,'firewall':_firewall_probe(lan.get('port')),
            'effects':[]}


def _open_log_reader(path):
    """Allow Windows writers to rotate a log while a terminal follows it."""
    if os.name != 'nt':
        return path.open(encoding='utf-8', errors='replace')
    import ctypes
    from ctypes import wintypes
    import msvcrt
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                  ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    # GENERIC_READ, FILE_SHARE_READ | WRITE | DELETE, OPEN_EXISTING.
    handle = kernel.CreateFileW(str(path), 0x80000000, 7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, encoding='utf-8', errors='replace')


def stream_logs(record, root, args):
    home = Path(record['bridge_home'])
    if args.agent:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}',args.agent):
            from scripts.hashi_instance_cli import TerminalUsageError
            raise TerminalUsageError('Invalid agent ID')
        config = json.loads((home / 'agents.json').read_text(encoding='utf-8-sig'))
        agents = config.get('agents',{})
        names = set(agents) if isinstance(agents,dict) else {a.get('name') for a in agents}
        if args.agent not in names:
            from scripts.hashi_instance_cli import TerminalUsageError
            raise TerminalUsageError('Unknown agent ID')
    path = home / 'logs' / 'bridge.log'
    if not path.is_file():
        path = home / 'logs' / 'hashi-cli.log'
    if not path.is_file():
        print('No runtime log exists.')
        return 0
    def filtered(line):
        if args.agent and not re.search(r'(?<![\w-])' + re.escape(args.agent) + r'(?![\w-])',line):
            return
        line = _safe(line.rstrip())
        # Do not project content-bearing diagnostic records into ordinary logs.
        if re.search(r'(?i)(system.prompt|transcript|chat.content|request.body|response.body)',line):
            line = '[content record omitted]'
        return line
    def emit(line):
        line = filtered(line)
        if line is None:
            return
        if args.json:
            print(json.dumps({'schema_version':1,'ok':True,'command':'logs','instance':record['name'], 'data':{'line':line}},ensure_ascii=False),flush=True)
        else:
            print(line,flush=True)
    handle = _open_log_reader(path)
    try:
        tail = deque(handle,maxlen=args.lines)
        if args.json and not args.follow:
            print(json.dumps({'lines':[value for x in tail if (value := filtered(x)) is not None]},ensure_ascii=False))
        else:
            for line in tail:
                emit(line)
        while args.follow:
            line = handle.readline()
            if line:
                emit(line)
            else:
                time.sleep(.2)
                try:
                    current = path.stat()
                except FileNotFoundError:
                    # Rotation may leave a short gap before the replacement exists.
                    continue
                opened = os.fstat(handle.fileno())
                if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                    try:
                        replacement = _open_log_reader(path)
                    except FileNotFoundError:
                        continue
                    handle.close()
                    handle = replacement
                elif current.st_size < handle.tell():
                    handle.seek(0)
    finally:
        handle.close()
    return 0


def completion_candidates(parser, words):
    tokens = list(words)
    prefix = tokens.pop() if tokens else ""
    root_options = {option:action for action in parser._actions for option in action.option_strings}
    selected = parser
    expecting = None
    for token in tokens:
        if expecting is not None:
            expecting = None
            continue
        options = {**root_options, **{option:action for action in selected._actions for option in action.option_strings}}
        option = options.get(token.split("=", 1)[0])
        if option is not None:
            if option.nargs != 0 and "=" not in token:
                expecting = option
            continue
        sub = next((action for action in selected._actions if isinstance(action, argparse._SubParsersAction)), None)
        if sub is not None and token in sub.choices:
            selected = sub.choices[token]
    if expecting is not None:
        values = [str(value) for value in (expecting.choices or [])]
    else:
        values = list(root_options)
        for action in selected._actions:
            if action.help == argparse.SUPPRESS:
                continue
            values.extend(action.option_strings)
            if isinstance(action, argparse._SubParsersAction):
                values.extend(action.choices)
    return sorted({value for value in values if value != "--complete" and value.startswith(prefix)})


def completion_script(parser, shell):
    # Query the actual parser at completion time; no copied command/flag table.
    if shell == 'bash':
        return '''_hashi_complete() {
  local choices
  choices=$(hashi --complete "${COMP_WORDS[@]:1:$COMP_CWORD}" 2>/dev/null)
  COMPREPLY=($(compgen -W "$choices" -- "${COMP_WORDS[COMP_CWORD]}"))
}
complete -F _hashi_complete hashi'''
    if shell == 'zsh':
        return '''#compdef hashi
_hashi_complete() {
  local -a matches
  matches=("${(@f)$(hashi --complete "${words[@]:1:$((CURRENT-1))}" 2>/dev/null)}")
  compadd -a matches
}
compdef _hashi_complete hashi'''
    if shell == 'fish':
        return '''function __hashi_complete
  set -l parts (commandline -opc)
  hashi --complete $parts[2..-1] (commandline -ct) 2>/dev/null
end
complete -c hashi -f -a '(__hashi_complete)'
'''
    return '''Register-ArgumentCompleter -Native -CommandName hashi -ScriptBlock {
  param($wordToComplete, $commandAst, $cursorPosition)
  $parts = @($commandAst.CommandElements | Select-Object -Skip 1 | ForEach-Object { $_.Extent.Text })
  if (-not $wordToComplete) { $parts += '' }
  & hashi --complete @parts 2>$null
}'''
