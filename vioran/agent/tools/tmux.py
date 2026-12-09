import re
import shlex
import shutil
import time
import uuid

from vioran.agent._shell import run_safe

_TARGET_RE = re.compile(r'^[a-zA-Z0-9_.:%-]{1,64}$')
_DEFAULT_SESSION = 'vioran-ai'
_MAX_READ_LINES = 500
_MAX_CMD_LEN = 2000
_MAX_OUTPUT_CHARS = 8000

# Shell operators that turn a simple command into chaining, piping, redirection, or subshell
_SHELL_META_RE = re.compile(r'(?:[;|&><`\n\r]|\$\()')

# High-risk / privileged patterns that require explicit hold-to-confirm approval
_SUDO_RE = re.compile(r'(?:^|[;&|\s(])(?:sudo|doas|pkexec|su)(?:\s|$)')
_HIGH_RISK_PATTERNS = [
    (re.compile(r'(?:^|[;&|\s(])rm(?:\s|$)'), '包含删除文件命令 rm'),
    (re.compile(r'(?:^|[;&|\s(])(?:mkfs(?:\.[a-z0-9]+)?|fdisk|parted|wipefs|shred|dd)(?:\s|$)'), '包含磁盘/底层写入命令'),
    (re.compile(r'(?:^|[;&|\s(])(?:shutdown|reboot|poweroff|halt|init)(?:\s|$)'), '包含系统重启或关机命令'),
    (re.compile(r'(?:^|[;&|\s(])(?:kill|pkill|killall)(?:\s|$)'), '包含终止进程命令'),
    (re.compile(r'(?:^|[;&|\s(])(?:chmod|chown|chgrp|chattr)(?:\s|$)'), '包含修改权限/属主命令'),
    (re.compile(r'(?:^|[;&|\s(])(?:iptables|ip6tables|ufw|nft)(?:\s|$)'), '包含防火墙配置修改'),
    (re.compile(r'(?:^|[;&|\s(])(?:useradd|userdel|usermod|passwd|visudo|crontab)(?:\s|$)'), '包含账户或定时任务修改'),
    (re.compile(r'(?:^|[;&|\s(])(?:mount|umount)(?:\s|$)'), '包含挂载/卸载文件系统命令'),
    (re.compile(r'(?:^|[;&|\s(])systemctl\s+(?:stop|restart|reload|disable|mask|enable|daemon-reload)(?:\s|$)'), '包含修改系统服务状态'),
    (re.compile(r'(?:curl|wget)[^\n|]*\|\s*(?:sh|bash|zsh|python3?)\b'), '包含远程下载并直接执行脚本'),
    (re.compile(r'>\s*/(?:etc|dev|boot|sys|proc)/'), '包含写入系统敏感路径'),
]

_SAFE_SIMPLE_CMDS = {
    'ls', 'll', 'pwd', 'whoami', 'id', 'hostname', 'uname', 'uptime', 'date',
    'df', 'du', 'free', 'ps', 'pgrep', 'nvidia-smi', 'nvcc', 'lscpu', 'lsblk',
    'lsmem', 'lsusb', 'lspci', 'which', 'whereis', 'env', 'printenv', 'wc',
    'head', 'cat', 'stat', 'file', 'readlink', 'realpath', 'nproc', 'ss',
    'netstat', 'ifconfig', 'dig', 'nslookup', 'grep', 'rg',
}

_SAFE_GIT_SUBCMDS = {'status', 'log', 'diff', 'show', 'rev-parse', 'remote', 'tag', 'branch'}
_SAFE_DOCKER_SUBCMDS = {'ps', 'images', 'info', 'version', 'logs'}
_SAFE_TMUX_SUBCMDS = {'ls', 'list-sessions', 'list-windows', 'list-panes', 'capture-pane'}
_SAFE_SYSTEMCTL_SUBCMDS = {'status', 'is-active', 'is-enabled', 'list-units', 'list-timers'}
_SAFE_IP_SUBCMDS = {'addr', 'a', 'route', 'r', 'link'}


def _validate_target(target: str) -> str | None:
    if not isinstance(target, str):
        return 'target 必须是字符串'
    cleaned = target.strip()
    if not cleaned:
        return None
    if not _TARGET_RE.match(cleaned):
        return 'target 包含非法字符（仅允许字母、数字、_ . : % -）'
    return None


def classify_tmux_command(command: str) -> dict:
    """Classify a shell command into 'readonly', 'normal', or 'high' risk."""
    cmd = str(command or '').strip()
    if not cmd:
        return {'tier': 'normal', 'reason': '空命令', 'needs_sudo': False}

    needs_sudo = bool(_SUDO_RE.search(cmd))
    if needs_sudo:
        return {'tier': 'high', 'reason': '需要 sudo / 提权执行', 'needs_sudo': True}

    for pattern, reason in _HIGH_RISK_PATTERNS:
        if pattern.search(cmd):
            return {'tier': 'high', 'reason': reason, 'needs_sudo': False}

    # Any shell chaining, piping, redirection, or command substitution is never auto-executed
    if _SHELL_META_RE.search(cmd):
        return {'tier': 'normal', 'reason': '包含管道、重定向或复合命令', 'needs_sudo': False}

    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return {'tier': 'normal', 'reason': '命令语法无法静态判定为只读', 'needs_sudo': False}

    if not tokens:
        return {'tier': 'normal', 'reason': '空命令', 'needs_sudo': False}

    head = tokens[0]
    rest = tokens[1:]

    if head in _SAFE_SIMPLE_CMDS:
        return {'tier': 'readonly', 'reason': '只读查询白名单命令', 'needs_sudo': False}

    if head == 'tail':
        if any(t in ('-f', '-F', '--follow') or t.startswith('--follow=') for t in rest):
            return {'tier': 'normal', 'reason': 'tail 持续跟踪模式需手动确认', 'needs_sudo': False}
        return {'tier': 'readonly', 'reason': '只读日志查看命令', 'needs_sudo': False}

    if head == 'find':
        if any(t in ('-delete', '-exec', '-execdir', '-ok', '-okdir') for t in rest):
            return {'tier': 'high', 'reason': 'find 包含删除或执行参数', 'needs_sudo': False}
        return {'tier': 'readonly', 'reason': '只读文件查找命令', 'needs_sudo': False}

    if head == 'ping':
        if '-c' in rest:
            return {'tier': 'readonly', 'reason': '有限次数网络探测', 'needs_sudo': False}
        return {'tier': 'normal', 'reason': 'ping 未指定次数可能持续运行', 'needs_sudo': False}

    if head == 'git' and rest:
        sub = rest[0]
        if sub in _SAFE_GIT_SUBCMDS:
            if sub == 'branch' and any(t in ('-d', '-D', '-m', '-M', '--delete') for t in rest[1:]):
                return {'tier': 'normal', 'reason': 'git branch 修改/删除分支', 'needs_sudo': False}
            if sub == 'tag' and any(t in ('-d', '--delete') for t in rest[1:]):
                return {'tier': 'normal', 'reason': 'git tag 删除标签', 'needs_sudo': False}
            return {'tier': 'readonly', 'reason': '只读 git 查询', 'needs_sudo': False}

    if head in ('conda', 'mamba') and rest:
        if rest[0] in ('info', 'list') or (rest[0] == 'env' and len(rest) >= 2 and rest[1] == 'list'):
            return {'tier': 'readonly', 'reason': '只读 conda 环境查询', 'needs_sudo': False}

    if head in ('pip', 'pip3', 'uv') and rest:
        if rest[0] in ('list', 'show', '--version', '-V'):
            return {'tier': 'readonly', 'reason': '只读包信息查询', 'needs_sudo': False}

    if head in ('python', 'python3') and rest and all(t in ('--version', '-V') for t in rest):
        return {'tier': 'readonly', 'reason': '只读 Python 版本查询', 'needs_sudo': False}

    if head == 'docker' and rest and rest[0] in _SAFE_DOCKER_SUBCMDS:
        if rest[0] == 'logs' and any(t in ('-f', '--follow') for t in rest[1:]):
            return {'tier': 'normal', 'reason': 'docker logs 跟踪模式', 'needs_sudo': False}
        return {'tier': 'readonly', 'reason': '只读 docker 查询', 'needs_sudo': False}

    if head == 'tmux' and rest and rest[0] in _SAFE_TMUX_SUBCMDS:
        return {'tier': 'readonly', 'reason': '只读 tmux 查询', 'needs_sudo': False}

    if head == 'systemctl' and rest:
        sub = next((t for t in rest if not t.startswith('-')), '')
        if sub in _SAFE_SYSTEMCTL_SUBCMDS:
            return {'tier': 'readonly', 'reason': '只读服务状态查询', 'needs_sudo': False}

    if head == 'journalctl':
        if any(t in ('-f', '--follow') for t in rest):
            return {'tier': 'normal', 'reason': 'journalctl 跟踪模式', 'needs_sudo': False}
        return {'tier': 'readonly', 'reason': '只读系统日志查询', 'needs_sudo': False}

    if head == 'ip' and rest and rest[0] in _SAFE_IP_SUBCMDS:
        return {'tier': 'readonly', 'reason': '只读网络接口查询', 'needs_sudo': False}

    return {'tier': 'normal', 'reason': '普通执行命令，需确认后在 tmux 运行', 'needs_sudo': False}


def _tmux_binary() -> str | None:
    return shutil.which('tmux')


def _ensure_target_pane(target: str) -> tuple[str | None, str | None]:
    """Resolve target pane or ensure the default vioran-ai session exists."""
    cleaned = str(target or '').strip()
    if cleaned:
        err = _validate_target(cleaned)
        if err:
            return None, err
        return cleaned, None

    check = run_safe(['tmux', 'has-session', '-t', _DEFAULT_SESSION], timeout=5)
    if not check['ok']:
        created = run_safe(['tmux', 'new-session', '-d', '-s', _DEFAULT_SESSION], timeout=5)
        if not created['ok']:
            return None, created.get('error') or created.get('stderr') or '创建默认 tmux 会话失败'
    return f'{_DEFAULT_SESSION}:0.0', None


def tmux_list_panes() -> dict:
    """List all tmux panes on this server."""
    if not _tmux_binary():
        return {'ok': False, 'error': '服务器未安装 tmux'}
    fmt = '#{session_name}:#{window_index}.#{pane_index}\t#{pane_id}\t#{pane_current_command}\t#{pane_current_path}\t#{pane_width}x#{pane_height}\t#{pane_active}'
    res = run_safe(['tmux', 'list-panes', '-a', '-F', fmt], timeout=5)
    if not res['ok']:
        stderr = (res.get('stderr') or res.get('error') or '').lower()
        if 'no server running' in stderr or 'no such file' in stderr or 'failed to connect' in stderr:
            return {'ok': True, 'count': 0, 'panes': [], 'note': '当前没有运行中的 tmux 会话'}
        return {'ok': False, 'error': res.get('stderr') or res.get('error') or '列出 tmux pane 失败'}

    panes = []
    for line in (res.get('stdout') or '').splitlines():
        parts = line.split('\t')
        if len(parts) < 4:
            continue
        panes.append({
            'target': parts[0],
            'pane_id': parts[1],
            'command': parts[2],
            'cwd': parts[3],
            'size': parts[4] if len(parts) > 4 else '',
            'active': (parts[5] == '1') if len(parts) > 5 else False,
        })
    return {'ok': True, 'count': len(panes), 'panes': panes}


def tmux_read_pane(target: str, lines: int = 80) -> dict:
    """Capture recent terminal output from a tmux pane."""
    if not _tmux_binary():
        return {'ok': False, 'error': '服务器未安装 tmux'}
    target = str(target or '').strip()
    if not target:
        return {'ok': False, 'error': 'target 不能为空（例如 vioran-ai:0.0）'}
    err = _validate_target(target)
    if err:
        return {'ok': False, 'error': err}
    if not isinstance(lines, int) or lines < 1:
        lines = 80
    lines = min(lines, _MAX_READ_LINES)

    res = run_safe(['tmux', 'capture-pane', '-p', '-J', '-t', target, '-S', f'-{lines}'], timeout=5)
    if not res['ok']:
        return {'ok': False, 'error': res.get('stderr') or res.get('error') or f'无法读取 pane {target}'}
    output = (res.get('stdout') or '').rstrip()
    if len(output) > _MAX_OUTPUT_CHARS:
        output = output[-_MAX_OUTPUT_CHARS:]
    return {'ok': True, 'target': target, 'lines': lines, 'output': output}


def execute_tmux_command(command: str, target: str = '', timeout: int = 20) -> dict:
    """Actually send a command to a tmux pane and wait for its completion marker."""
    if not _tmux_binary():
        return {'ok': False, 'error': '服务器未安装 tmux'}
    cmd = str(command or '').strip()
    if not cmd:
        return {'ok': False, 'error': 'command 不能为空'}
    if len(cmd) > _MAX_CMD_LEN:
        return {'ok': False, 'error': f'command 长度超过限制（最大 {_MAX_CMD_LEN} 字符）'}

    resolved_target, err = _ensure_target_pane(target)
    if err:
        return {'ok': False, 'error': err}

    if not isinstance(timeout, int) or timeout < 1:
        timeout = 20
    timeout = max(5, min(timeout, 60))

    token = uuid.uuid4().hex[:8]
    start_mark = f'__SS_START_{token}__'
    done_prefix = f'__SS_DONE_{token}__:'
    wrapped = f"printf '\\n{start_mark}\\n'; {cmd}; printf '\\n{done_prefix}%d\\n' $?"

    send_res = run_safe(['tmux', 'send-keys', '-t', resolved_target, '-l', '--', wrapped], timeout=5)
    if not send_res['ok']:
        return {'ok': False, 'error': send_res.get('stderr') or send_res.get('error') or f'发送到 {resolved_target} 失败'}
    enter_res = run_safe(['tmux', 'send-keys', '-t', resolved_target, 'Enter'], timeout=5)
    if not enter_res['ok']:
        return {'ok': False, 'error': enter_res.get('stderr') or enter_res.get('error') or '发送回车失败'}

    deadline = time.monotonic() + timeout
    done_re = re.compile(rf'^{re.escape(done_prefix)}(\d+)\s*$', re.MULTILINE)
    last_capture = ''
    while time.monotonic() < deadline:
        time.sleep(0.25)
        cap = run_safe(['tmux', 'capture-pane', '-p', '-J', '-t', resolved_target, '-S', '-300'], timeout=5)
        if not cap['ok']:
            continue
        text = cap.get('stdout') or ''
        last_capture = text
        match = done_re.search(text)
        if match:
            exit_code = int(match.group(1))
            start_idx = text.rfind(start_mark)
            if start_idx != -1:
                body = text[start_idx + len(start_mark):match.start()].strip()
            else:
                body = text[:match.start()].strip()
            if len(body) > _MAX_OUTPUT_CHARS:
                body = body[-_MAX_OUTPUT_CHARS:]
            return {
                'ok': True,
                'target': resolved_target,
                'command': cmd,
                'exit_code': exit_code,
                'timed_out': False,
                'output': body,
                'message': f'命令执行完成（退出码 {exit_code}）',
            }

    # Still running after timeout: return recent output cleanly
    start_idx = last_capture.rfind(start_mark)
    body = last_capture[start_idx + len(start_mark):].strip() if start_idx != -1 else last_capture[-2000:].strip()
    if len(body) > _MAX_OUTPUT_CHARS:
        body = body[-_MAX_OUTPUT_CHARS:]
    return {
        'ok': True,
        'target': resolved_target,
        'command': cmd,
        'exit_code': None,
        'timed_out': True,
        'output': body,
        'message': f'命令仍在 {resolved_target} 中运行（已等待 {timeout}s），可用 tmux_read_pane 继续查看输出',
    }


def execute_tmux_send_keys(target: str, keys: str, enter: bool = False) -> dict:
    """Actually send keystrokes or special tmux key names to a pane."""
    if not _tmux_binary():
        return {'ok': False, 'error': '服务器未安装 tmux'}
    target = str(target or '').strip()
    if not target:
        return {'ok': False, 'error': 'target 不能为空'}
    err = _validate_target(target)
    if err:
        return {'ok': False, 'error': err}
    keys = str(keys or '')
    if not keys and not enter:
        return {'ok': False, 'error': 'keys 不能为空'}

    special_keys = {'C-c', 'C-d', 'C-z', 'C-\\', 'Enter', 'Escape', 'Tab', 'Up', 'Down', 'Left', 'Right', 'BSpace', 'Space'}
    if keys:
        if keys in special_keys:
            res = run_safe(['tmux', 'send-keys', '-t', target, keys], timeout=5)
        else:
            res = run_safe(['tmux', 'send-keys', '-t', target, '-l', '--', keys], timeout=5)
        if not res['ok']:
            return {'ok': False, 'error': res.get('stderr') or res.get('error') or '发送按键失败'}
    if enter:
        res = run_safe(['tmux', 'send-keys', '-t', target, 'Enter'], timeout=5)
        if not res['ok']:
            return {'ok': False, 'error': res.get('stderr') or res.get('error') or '发送回车失败'}
    return {'ok': True, 'target': target, 'keys': keys, 'enter': bool(enter), 'message': f'已向 {target} 发送按键'}


def tmux_run_command(command: str, target: str = '', timeout: int = 20) -> dict:
    """Run a read-only whitelisted command immediately, or stage normal/high-risk commands for approval."""
    cmd = str(command or '').strip()
    if not cmd:
        return {'ok': False, 'error': 'command 不能为空'}
    if len(cmd) > _MAX_CMD_LEN:
        return {'ok': False, 'error': f'command 长度超过限制（最大 {_MAX_CMD_LEN} 字符）'}
    err = _validate_target(target)
    if err:
        return {'ok': False, 'error': err}
    if not isinstance(timeout, int) or timeout < 1:
        timeout = 20
    timeout = max(5, min(timeout, 60))

    info = classify_tmux_command(cmd)
    if info['tier'] == 'readonly':
        res = execute_tmux_command(cmd, target=target, timeout=timeout)
        res['staged'] = False
        res['risk'] = 'readonly'
        res['risk_reason'] = info['reason']
        return res

    target_label = target.strip() or f'{_DEFAULT_SESSION}:0.0（默认会话）'
    prefix = '⚠ 高危操作，需在 WebUI 点两次确认' if info['tier'] == 'high' else '已暂存，等待用户在 WebUI 确认'
    return {
        'ok': True,
        'staged': True,
        'action': 'tmux_run_command',
        'command': cmd,
        'target': target.strip(),
        'timeout': timeout,
        'risk': info['tier'],
        'risk_reason': info['reason'],
        'needs_sudo': info['needs_sudo'],
        'message': f"{prefix}：在 {target_label} 执行 `{cmd}`（{info['reason']}）",
    }


def tmux_send_keys(target: str, keys: str, enter: bool = False) -> dict:
    """Stage sending keys to a tmux pane (interrupt keys like C-c require high-risk confirmation)."""
    target = str(target or '').strip()
    if not target:
        return {'ok': False, 'error': 'target 不能为空'}
    err = _validate_target(target)
    if err:
        return {'ok': False, 'error': err}
    keys = str(keys or '')
    if not keys and not enter:
        return {'ok': False, 'error': 'keys 不能为空'}

    high = keys in ('C-c', 'C-d', 'C-\\', 'C-z')
    risk = 'high' if high else 'normal'
    reason = '会中断或挂起当前终端进程' if high else '向交互式终端发送按键'
    prefix = '⚠ 高危操作，需在 WebUI 点两次确认' if high else '已暂存，等待用户在 WebUI 确认'
    return {
        'ok': True,
        'staged': True,
        'action': 'tmux_send_keys',
        'target': target,
        'keys': keys,
        'enter': bool(enter),
        'risk': risk,
        'risk_reason': reason,
        'needs_sudo': False,
        'message': f'{prefix}：向 {target} 发送按键 {keys or "Enter"}',
    }
