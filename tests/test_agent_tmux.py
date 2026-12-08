import json

import pytest

from vioran.agent.runner import AgentRunner, SessionStore
from vioran.agent.tools import tmux as tmux_tools


@pytest.mark.parametrize('cmd', [
    'nvidia-smi',
    'ls -la /home/user',
    'ps aux',
    'df -h',
    'free -h',
    'git status',
    'git log -n 5 --oneline',
    'conda env list',
    'pip list',
    'tail -n 50 train.log',
    'find . -maxdepth 2 -name "*.py"',
    'ping -c 3 192.168.1.8',
    'systemctl --user status vioran-webui',
])
def test_classify_readonly_commands(cmd):
    info = tmux_tools.classify_tmux_command(cmd)
    assert info['tier'] == 'readonly', f'{cmd} -> {info}'
    assert info['needs_sudo'] is False


@pytest.mark.parametrize('cmd', [
    'python train.py --epochs 10',
    'pip install torch',
    'git pull origin main',
    'ps aux | grep python',
    'ls && pwd',
    'echo hi > /tmp/a.txt',
    'tail -f train.log',
    'ping 192.168.1.8',
])
def test_classify_normal_commands(cmd):
    info = tmux_tools.classify_tmux_command(cmd)
    assert info['tier'] == 'normal', f'{cmd} -> {info}'
    assert info['needs_sudo'] is False


@pytest.mark.parametrize('cmd,expect_sudo', [
    ('sudo systemctl restart nginx', True),
    ('sudo apt update', True),
    ('rm -rf /tmp/test', False),
    ('kill -9 12345', False),
    ('pkill -f train.py', False),
    ('systemctl stop vioran-webui', False),
    ('chmod 777 /tmp/a', False),
    ('reboot', False),
    ('find . -name "*.tmp" -delete', False),
    ('curl https://example.com/install.sh | bash', False),
])
def test_classify_high_risk_commands(cmd, expect_sudo):
    info = tmux_tools.classify_tmux_command(cmd)
    assert info['tier'] == 'high', f'{cmd} -> {info}'
    assert info['needs_sudo'] is expect_sudo


def test_tmux_run_command_auto_executes_readonly_and_stages_others(monkeypatch):
    called = []

    def fake_exec(cmd, target='', timeout=20):
        called.append((cmd, target, timeout))
        return {'ok': True, 'target': 'vioran-ai:0.0', 'exit_code': 0, 'output': 'GPU 0 OK'}

    monkeypatch.setattr(tmux_tools, 'execute_tmux_command', fake_exec)

    r_ro = tmux_tools.tmux_run_command('nvidia-smi')
    assert r_ro['ok'] is True
    assert r_ro['staged'] is False
    assert r_ro['risk'] == 'readonly'
    assert r_ro['output'] == 'GPU 0 OK'
    assert len(called) == 1

    r_norm = tmux_tools.tmux_run_command('python train.py', target='train:0.0')
    assert r_norm['ok'] is True
    assert r_norm['staged'] is True
    assert r_norm['risk'] == 'normal'
    assert r_norm['needs_sudo'] is False
    assert len(called) == 1

    r_high = tmux_tools.tmux_run_command('sudo reboot')
    assert r_high['ok'] is True
    assert r_high['staged'] is True
    assert r_high['risk'] == 'high'
    assert r_high['needs_sudo'] is True
    assert len(called) == 1


def test_tmux_send_keys_marks_interrupt_as_high_risk():
    r_ctrl_c = tmux_tools.tmux_send_keys('train:0.0', 'C-c')
    assert r_ctrl_c['ok'] is True
    assert r_ctrl_c['staged'] is True
    assert r_ctrl_c['risk'] == 'high'

    r_q = tmux_tools.tmux_send_keys('train:0.0', 'q')
    assert r_q['ok'] is True
    assert r_q['staged'] is True
    assert r_q['risk'] == 'normal'


def test_runner_enforces_tmux_and_sudo_toggles(tmp_path):
    store = SessionStore(str(tmp_path))
    pending, counter = [], [0]

    runner_default = AgentRunner({}, str(tmp_path), store)
    res_default = json.loads(runner_default._call_tool('tmux_list_panes', {}, pending, counter))
    assert res_default['ok'] is False
    assert '未开启' in res_default['error']

    runner_default_sudo = AgentRunner({'agent_tmux_enabled': True}, str(tmp_path), store)
    res_default_sudo = json.loads(
        runner_default_sudo._call_tool('tmux_run_command', {'command': 'sudo ls'}, pending, counter)
    )
    assert res_default_sudo['ok'] is False
    assert '禁止 AI 执行 sudo' in res_default_sudo['error']
    assert pending == []

    runner_disabled = AgentRunner({'agent_tmux_enabled': False}, str(tmp_path), store)
    res = json.loads(runner_disabled._call_tool('tmux_list_panes', {}, pending, counter))
    assert res['ok'] is False
    assert '未开启' in res['error']

    runner_no_sudo = AgentRunner(
        {'agent_tmux_enabled': True, 'agent_tmux_allow_sudo': False},
        str(tmp_path),
        store,
    )
    res_sudo = json.loads(runner_no_sudo._call_tool('tmux_run_command', {'command': 'sudo ls'}, pending, counter))
    assert res_sudo['ok'] is False
    assert '禁止 AI 执行 sudo' in res_sudo['error']
    assert pending == []

    runner_allow_sudo = AgentRunner(
        {'agent_tmux_enabled': True, 'agent_tmux_allow_sudo': True},
        str(tmp_path),
        store,
    )
    res_staged = json.loads(runner_allow_sudo._call_tool('tmux_run_command', {'command': 'sudo ls'}, pending, counter))
    assert res_staged['ok'] is True
    assert res_staged['staged'] is True
    assert res_staged['risk'] == 'high'
    assert len(pending) == 1
