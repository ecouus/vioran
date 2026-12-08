import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran.monitor import Monitor, release_terminal_session_name
from vioran.event_store import list_notification_entries
from vioran.release_commands import release_command_settings_for_gpu
from vioran.storage import load_config_file, save_config_file


def _write_exec(path: Path, content: str):
    path.write_text(content)
    path.chmod(0o755)


def _wait_until(predicate, timeout=5.0, interval=0.1):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError('timeout waiting for condition')


def _read_json(path: Path):
    with open(path) as f:
        return json.load(f)


def _read_log_entries(path: Path):
    database = path.parent.parent / 'vioran.db'
    if database.exists():
        return list_notification_entries(str(path))
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_release_terminal_session_name_matches_task_id_prefix():
    assert release_terminal_session_name('vioran_1a9a24eed892') == 'vioran_1a9a24eed892'
    assert release_terminal_session_name(' weird/value ') == 'weird_value'


def test_default_monitor_and_release_thresholds(tmp_path):
    from vioran.storage import default_config

    cfg = default_config()
    assert cfg['node_role'] == 'controller'
    assert cfg['node_id'] == ''
    assert isinstance(cfg['agent_host'], str)
    assert isinstance(cfg['agent_port'], int)
    assert cfg['agent_port'] > 0
    assert isinstance(cfg['agent_token'], str)
    assert cfg['controller_servers'] == []
    assert cfg['llm_base_url'] == 'https://api.deepseek.com'
    assert cfg['llm_model'] == 'deepseek-v4-flash'
    assert cfg['mem_threshold_mib'] == 5120
    assert cfg['check_interval'] == 120
    assert cfg['confirm_times'] == 3
    assert cfg['release_command_mem_threshold_mib'] == 5120
    assert cfg['release_command_check_interval'] == 120
    assert cfg['release_command_confirm_times'] == 3

    monitor = Monitor(script_dir=str(tmp_path))
    assert monitor.mem_threshold_mib == 5120
    assert monitor.check_interval == 120
    assert monitor.confirm_times == 3
    assert monitor.release_command_mem_threshold_mib == 5120
    assert monitor.release_command_check_interval == 120
    assert monitor.release_command_confirm_times == 3


def test_existing_database_is_completed_with_stable_agent_identity(tmp_path):
    from vioran.config_bootstrap import ensure_config

    save_config_file(str(tmp_path / 'config.json'), {
        'password_hash': 'existing-password-hash',
        'secret_key': 'existing-secret-key',
    })

    first, generated_password = ensure_config(str(tmp_path))
    second, second_generated_password = ensure_config(str(tmp_path))

    assert generated_password is None
    assert second_generated_password is None
    assert first['node_role'] == 'controller'
    assert first['node_id'].startswith('node_')
    assert len(first['agent_token']) >= 32
    assert first['controller_servers'] == []
    assert second['node_id'] == first['node_id']
    assert second['agent_token'] == first['agent_token']


def test_monitor_notification_config_keeps_display_hostname(tmp_path):
    cfg = {
        'display_hostname': 'gpu-b',
        'notification_channels_source': 'config',
        'serverchan_keys': ['SCTtest'],
        'bark_configs': [],
        'watch_pids': [],
        'gpus': [],
    }
    save_config_file(str(tmp_path / 'config.json'), cfg)
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.load_config()

    assert monitor._notify_cfg()['display_hostname'] == 'gpu-b'


def test_release_command_settings_are_independent_per_gpu():
    cfg = {
        'release_command_enabled': True,
        'release_command_notify_enabled': True,
        'release_command_launcher': 'detached',
        'release_command_mem_threshold_mib': 5120,
        'release_command_check_interval': 120,
        'release_command_confirm_times': 2,
        'release_command_gpu_settings': {
            '0': {
                'enabled': False,
                'notify_enabled': False,
                'launcher': 'tmux',
                'mem_threshold_mib': 4096,
                'check_interval': 60,
                'confirm_times': 1,
            },
            '1': {
                'enabled': True,
                'notify_enabled': True,
                'launcher': 'zellij',
                'mem_threshold_mib': 8192,
                'check_interval': 180,
                'confirm_times': 3,
            },
        },
    }

    gpu0 = release_command_settings_for_gpu(cfg, 0)
    gpu1 = release_command_settings_for_gpu(cfg, 1)

    assert gpu0 == {
        'enabled': False, 'notify_enabled': False, 'launcher': 'tmux',
        'mem_threshold_mib': 4096, 'check_interval': 60, 'confirm_times': 1,
    }
    assert gpu1 == {
        'enabled': True, 'notify_enabled': True, 'launcher': 'zellij',
        'mem_threshold_mib': 8192, 'check_interval': 180, 'confirm_times': 3,
    }


def test_release_queue_confirm_times_are_rechecks_after_first_detection(tmp_path, monkeypatch):
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_enabled = True
    monitor.release_command_gpus = [0]
    monitor.release_command_mem_threshold_mib = 5120
    monitor.release_command_check_interval = 120
    monitor.release_command_confirm_times = 2
    now = [0.0]
    starts = []

    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now[0])
    monkeypatch.setattr(monitor, 'query_gpu_info', lambda _gpus: ({}, {0: 100}))
    monkeypatch.setattr(
        monitor,
        '_start_next_release_command',
        lambda gpu, used, detected, idle_gpus=None: starts.append((gpu, used, detected)) or 'started',
    )

    monitor.check_release_commands_once()
    assert monitor.release_gpu_low_count[0] == 1
    assert starts == []

    now[0] = 120.0
    monitor.check_release_commands_once()
    assert monitor.release_gpu_low_count[0] == 2
    assert starts == []

    now[0] = 240.0
    monitor.check_release_commands_once()
    assert monitor.release_gpu_low_count[0] == 3
    assert len(starts) == 1


def test_release_queue_skips_paused_pending_task(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': [
            {'id': 'cmd_paused', 'command': 'python paused.py', 'status': 'pending', 'paused': True},
            {'id': 'cmd_next', 'command': 'python next.py', 'status': 'pending'},
        ],
    })
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_enabled = True
    monitor.release_command_notify_enabled = False
    started = []

    class FakeProc:
        pid = 12345

    class FakeThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    def fake_start(command_text, *args, **kwargs):
        started.append(command_text)
        return {'wait_proc': FakeProc(), 'pid': 12345, 'pgid': 12345, 'launcher': 'detached'}

    monkeypatch.setattr(monitor, '_start_detached_release_command', fake_start)
    monkeypatch.setattr('vioran.monitor.threading.Thread', FakeThread)

    assert monitor._start_next_release_command(0, 100, '2026-07-11 00:00:00') == 'started'
    assert started == ['python next.py']
    saved = load_config_file(str(tmp_path / 'config.json'))['release_commands']
    assert saved[0]['id'] == 'cmd_paused' and saved[0]['status'] == 'pending'
    assert saved[1]['id'] == 'cmd_next' and saved[1]['status'] == 'running'


def test_detached_release_command_records_exit_code_for_restart_recovery(tmp_path):
    (tmp_path / 'runtime').mkdir()
    monitor = Monitor(script_dir=str(tmp_path))
    log_path = monitor._release_command_log_path('restartable')

    info = monitor._start_detached_release_command(
        'printf done; exit 7', log_path, '2026-08-23 12:00:00', 0, 100
    )
    assert info['wait_proc'].wait(timeout=5) == 7
    assert Path(info['exit_code_file']).read_text().strip() == '7'
    assert 'done' in Path(log_path).read_text()


def test_release_queue_periodically_reconciles_finished_task_without_gpu(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    exit_file = tmp_path / 'runtime' / 'finished.exit'
    exit_file.write_text('0\n')
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': [{
            'id': 'finished', 'command': 'true', 'status': 'running',
            'pid': 99999999, 'exit_code_file': str(exit_file),
        }],
    })
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_gpus = []
    monkeypatch.setattr(monitor, '_detect_all_gpus', lambda: [])
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda _pid: False)

    monitor.check_release_commands_once()

    saved = load_config_file(str(tmp_path / 'config.json'))['release_commands'][0]
    assert saved['status'] == 'success'
    assert saved['exit_code'] == 0
    assert saved['finished_at']


def test_release_reconcile_waits_for_terminal_wrapper_exit_file(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    missing_exit = tmp_path / 'runtime' / 'late.exit'
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': [{
            'id': 'late', 'command': 'true', 'status': 'running', 'pid': 99999999,
            'launcher': 'tmux', 'exit_code_file': str(missing_exit),
        }],
    })
    monitor = Monitor(script_dir=str(tmp_path))
    now = [10.0]
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda _pid: False)
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now[0])

    monitor._reconcile_release_commands_locked()
    assert load_config_file(str(tmp_path / 'config.json'))['release_commands'][0]['status'] == 'running'
    missing_exit.write_text('0\n')
    now[0] += 0.1
    monitor._reconcile_release_commands_locked()
    saved = load_config_file(str(tmp_path / 'config.json'))['release_commands'][0]
    assert saved['status'] == 'success'
    assert saved['exit_code'] == 0


def test_release_queue_continues_during_same_low_memory_period(tmp_path, monkeypatch):
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_gpus = [0]
    monitor.release_command_check_interval = 1
    monitor.release_command_confirm_times = 1
    now = [0.0]
    starts = []
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now[0])
    monkeypatch.setattr(monitor, '_reconcile_release_commands_locked', lambda: None)
    monkeypatch.setattr(monitor, 'query_gpu_info', lambda _gpus: ({}, {0: 100}))
    monkeypatch.setattr(
        monitor, '_start_next_release_command',
        lambda gpu, used, detected, idle_gpus=None: starts.append((gpu, used)) or 'started',
    )

    monitor.check_release_commands_once()
    now[0] = 1.0
    monitor.check_release_commands_once()
    now[0] = 2.0
    monitor.check_release_commands_once()

    assert len(starts) == 2


def test_release_start_transaction_preserves_concurrent_config_edit(tmp_path, monkeypatch):
    from vioran.storage import mutate_config_file

    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'display_hostname': 'before',
        'release_commands': [{'id': 'cmd', 'command': 'true', 'status': 'pending'}],
    })
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_notify_enabled = False

    class FakeProc:
        pid = 12345

    class FakeThread:
        def __init__(self, *args, **kwargs):
            pass
        def start(self):
            pass

    def fake_start(*args, **kwargs):
        mutate_config_file(
            str(tmp_path / 'config.json'),
            lambda cfg: cfg.update(display_hostname='concurrent'),
        )
        return {'wait_proc': FakeProc(), 'pid': 12345, 'pgid': 12345,
                'launcher': 'detached', 'exit_code_file': ''}

    monkeypatch.setattr(monitor, '_start_detached_release_command', fake_start)
    monkeypatch.setattr('vioran.monitor.threading.Thread', FakeThread)
    assert monitor._start_next_release_command(0, 100, 'ignored') == 'started'
    saved = load_config_file(str(tmp_path / 'config.json'))
    assert saved['display_hostname'] == 'concurrent'
    assert saved['release_commands'][0]['status'] == 'running'


def test_stale_finish_callback_does_not_overwrite_requeued_task(tmp_path):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'release_command_notify_enabled': False,
        'release_commands': [{
            'id': 'cmd', 'command': 'true', 'status': 'pending', 'pid': None,
        }],
    })
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.release_command_notify_enabled = False

    class FinishedProc:
        pid = 12345
        def wait(self):
            return 0

    monitor._finish_release_command(
        'cmd', FinishedProc(), str(tmp_path / 'runtime' / 'missing.log'), 'true'
    )

    saved = load_config_file(str(tmp_path / 'config.json'))['release_commands'][0]
    assert saved['status'] == 'pending'
    assert saved['exit_code'] is None


def test_watch_pid_identity_detects_pid_reuse(tmp_path, monkeypatch):
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.watch_pid_start_time[4321] = '100'
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda pid: True)
    monkeypatch.setattr('vioran.monitor._pid_start_time', lambda pid: '101')

    assert monitor._watch_pid_alive(4321) is False


def test_zellij_release_command_uses_named_session_layout(tmp_path, monkeypatch):
    monitor = Monitor(script_dir=str(tmp_path))
    (tmp_path / 'runtime').mkdir()
    log_path = monitor._release_command_log_path('vioran_test')
    captured = {}

    class FakeProc:
        returncode = None

        def poll(self):
            return None

        def terminate(self):
            self.returncode = -15

    def fake_popen(args, **kwargs):
        captured['args'] = args
        captured['kwargs'] = kwargs
        Path(monitor._release_command_aux_path('vioran_test', '.pid')).write_text('12345')
        Path(monitor._release_command_aux_path('vioran_test', '.pgid')).write_text('12345')
        return FakeProc()

    monkeypatch.setattr('vioran.monitor.shutil.which', lambda cmd: '/usr/bin/zellij' if cmd == 'zellij' else None)
    monkeypatch.setattr('vioran.monitor.subprocess.Popen', fake_popen)

    info = monitor._start_zellij_release_command('vioran_test', 'echo ok', log_path, '2026-06-11 16:00:00', 0, 0)

    assert info['launcher'] == 'zellij'
    assert info['terminal_session'] == 'vioran_test'
    assert info['zellij_session'] == 'vioran_test'
    assert captured['args'][:4] == ['/usr/bin/zellij', '--session', 'vioran_test', '--new-session-with-layout']
    layout_text = Path(captured['args'][-1]).read_text()
    assert 'pane command="/bin/bash" name="vioran_test" close_on_exit=true' in layout_text
    assert 'launcher=zellij' in layout_text


def test_monitor_notify_cfg_uses_config_source_to_ignore_stale_env(tmp_path, monkeypatch):
    cfg = {
        'sendkey': '',
        'serverchan_keys': ['SCTnew'],
        'bark_configs': [],
        'notification_channels_source': 'config',
        'check_interval': 60,
        'mem_threshold_mib': 10240,
        'confirm_times': 2,
        'gpus': [0],
        'watch_pids': [],
    }
    save_config_file(str(tmp_path / 'config.json'), cfg)
    (tmp_path / 'runtime').mkdir()
    monkeypatch.setenv('SERVERCHAN_KEYS', 'SCTold')

    monitor = Monitor(script_dir=str(tmp_path))
    monitor.load_config()

    assert monitor._notify_cfg()['serverchan_keys'] == ['SCTnew']


def _write_mock_state(path: Path, *, gpu_indices, gpus, apps, alive_pids):
    path.write_text(json.dumps({
        'gpu_indices': gpu_indices,
        'gpus': gpus,
        'apps': apps,
        'alive_pids': alive_pids,
    }))


def _prepare_project(tmp_path: Path):
    project_dir = tmp_path / 'project'
    project_dir.mkdir()
    # the entry script plus the package, laid out like an install
    shutil.copy2(ROOT_DIR / 'monitor.py', project_dir / 'monitor.py')
    shutil.copytree(ROOT_DIR / 'vioran', project_dir / 'vioran',
                    ignore=shutil.ignore_patterns('__pycache__'))
    (project_dir / 'runtime').mkdir()
    fakebin = project_dir / 'bin'
    fakebin.mkdir()
    mock_state_path = project_dir / 'mock_state.json'

    _write_exec(fakebin / 'nvidia-smi', f"""#!/usr/bin/env python3
import json
import sys
from pathlib import Path

state = json.loads(Path({str(mock_state_path)!r}).read_text())
query = next((arg for arg in sys.argv[1:] if arg.startswith('--query-')), '')
if query == '--query-gpu=index':
    for idx in state['gpu_indices']:
        print(idx)
elif query == '--query-gpu=index,uuid,memory.used,memory.total,name,utilization.gpu,temperature.gpu':
    for gpu in state['gpus']:
        print(f"{{gpu['index']}}, {{gpu['uuid']}}, {{gpu['mem_used']}}, {{gpu['mem_total']}}, {{gpu['name']}}")
elif query == '--query-compute-apps=gpu_uuid,pid,used_memory':
    for app in state['apps']:
        print(f"{{app['gpu_uuid']}}, {{app['pid']}}, {{app['used_memory']}}")
else:
    print('mock nvidia-smi')
""")

    _write_exec(fakebin / 'curl', """#!/usr/bin/env bash
printf '200'
""")

    _write_exec(fakebin / 'hostname', """#!/usr/bin/env bash
printf 'test-host\n'
""")

    _write_exec(fakebin / 'pgrep', """#!/usr/bin/env bash
exit 1
""")

    _write_exec(fakebin / 'ps', f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

state = json.loads(Path({str(mock_state_path)!r}).read_text())
alive = {{str(pid): cmd for pid, cmd in state.get('alive_pids', {{}}).items()}}
args = sys.argv[1:]

if len(args) >= 2 and args[0] == '-p':
    sys.exit(0 if args[1] in alive else 1)
if len(args) >= 2 and args[0] == '-fp':
    pid = args[1]
    if pid in alive:
        print('UID PID CMD')
        print(f'user {{pid}} {{alive[pid]}}')
        sys.exit(0)
    sys.exit(1)
if len(args) >= 4 and args[0] == '-o' and args[1] == 'args=' and args[2] == '-p':
    pid = args[3]
    if pid in alive:
        print(alive[pid])
        sys.exit(0)
    sys.exit(1)

os.execv('/usr/bin/ps', ['/usr/bin/ps', *args])
""")

    return project_dir, mock_state_path


def _start_monitor(project_dir: Path, config: dict = None, extra_env: dict = None):
    if config is not None:
        save_config_file(str(project_dir / 'config.json'), config)
    env = {
        **os.environ,
        'PATH': f"{project_dir / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        # The fake PIDs only exist in the mock `ps`, not in the kernel.
        'VIORAN_PID_BACKEND': 'ps',
    }
    # Notifications go out through urllib, so the fake `curl` cannot catch them.
    # Point every proxy variable at a closed local port: outbound requests fail
    # at once instead of reaching the real Server Chan API, and the monitor's
    # exit-time notification drain no longer waits on the network.
    for name in ('http_proxy', 'https_proxy', 'all_proxy'):
        env[name] = env[name.upper()] = 'http://127.0.0.1:9'
    env['no_proxy'] = env['NO_PROXY'] = 'localhost,127.0.0.1'
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        [sys.executable, 'monitor.py'],
        cwd=project_dir,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    _wait_until(lambda: (project_dir / 'runtime' / 'vioran.pid').exists())
    return proc


def _stop_monitor(proc: subprocess.Popen):
    if proc.poll() is None:
        proc.terminate()
        proc.wait(timeout=5)


def _state_if_matches(project_dir: Path, expected_gpu_indices):
    state_path = project_dir / 'runtime' / 'state.json'
    if not state_path.exists():
        return None
    state = _read_json(state_path)
    if [gpu['index'] for gpu in state['gpus']] == expected_gpu_indices:
        return state
    return None


def test_vioran_writes_state_from_mocked_commands(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0, 1],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 4000, 'mem_total': 10000, 'name': 'GPU Zero'},
            {'index': 1, 'uuid': 'GPU-1', 'mem_used': 9000, 'mem_total': 12000, 'name': 'GPU One'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 3500},
            {'gpu_uuid': 'GPU-1', 'pid': 222, 'used_memory': 8800},
        ],
        alive_pids={
            111: 'python train_zero.py',
            222: 'python train_one.py',
            333: 'python watcher.py',
        },
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0, 1],
        'watch_pids': [{'pid': 333, 'note': 'watch job'}],
        'sendkey': 'SCTtest',
    })

    try:
        state = _wait_until(lambda: _state_if_matches(project_dir, [0, 1]))
        assert state['gpus'][0]['mem_used'] == 4000
        assert state['gpus'][0]['top_pid'] == 111
        assert state['gpus'][0]['top_cmd'] == 'python train_zero.py'
        assert state['gpus'][1]['mem_total'] == 12000
        assert state['gpus'][1]['top_pid'] == 222
        assert state['gpus'][1]['top_cmd'] == 'python train_one.py'
        assert state['watch_pids'] == [{
            'pid': 333,
            'alive': True,
            'cmd': 'python watcher.py',
            'note': 'watch job',
        }]
    finally:
        _stop_monitor(proc)


def test_vioran_main_pid_monitor_can_be_disabled(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    log_path = project_dir / 'runtime' / 'log.json'
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 4000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 3500},
        ],
        alive_pids={111: 'python train_zero.py'},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpu_mem_monitor_enabled': False,
        'main_pid_monitor_enabled': False,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        state = _wait_until(lambda: _state_if_matches(project_dir, [0]))
        assert state['gpus'][0]['top_pid'] == 111
        assert state['gpus'][0]['top_cmd'] == 'python train_zero.py'
        assert not any('主PID' in e['title'] for e in _read_log_entries(log_path))

        _write_mock_state(
            mock_state_path,
            gpu_indices=[0],
            gpus=[
                {'index': 0, 'uuid': 'GPU-0', 'mem_used': 0, 'mem_total': 10000, 'name': 'GPU Zero'},
            ],
            apps=[],
            alive_pids={111: 'python train_zero.py'},
        )
        state = _wait_until(
            lambda: _read_json(project_dir / 'runtime' / 'state.json')
            if (project_dir / 'runtime' / 'state.json').exists()
            and _read_json(project_dir / 'runtime' / 'state.json')['gpus'][0]['top_pid'] is None
            else None
        )
        assert state['gpus'][0]['top_pid'] is None
        assert not any('主PID' in e['title'] for e in _read_log_entries(log_path))
    finally:
        _stop_monitor(proc)


def test_vioran_starts_without_notification_channels(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[{
            'index': 0, 'uuid': 'GPU-0', 'mem_used': 1000,
            'mem_total': 10000, 'name': 'GPU Zero',
        }],
        apps=[],
        alive_pids={},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': '',
        'serverchan_keys': [],
        'bark_configs': [],
    })

    try:
        assert _wait_until(lambda: _state_if_matches(project_dir, [0]))
        assert proc.poll() is None
    finally:
        _stop_monitor(proc)


def test_vioran_runs_without_nvidia_gpu_or_driver(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[],
        gpus=[],
        apps=[],
        alive_pids={},
    )
    _write_exec(project_dir / 'bin' / 'nvidia-smi', '#!/usr/bin/env bash\nexit 127\n')
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'gpus': [],
        'watch_pids': [],
        'release_commands': [],
    })

    try:
        state = _wait_until(lambda: _state_if_matches(project_dir, []))
        assert proc.poll() is None
        assert state['running'] is True
        assert state['gpu_available'] is False
        assert state['gpu_status'] == 'unavailable'
        assert state['gpus'] == []
    finally:
        _stop_monitor(proc)


def test_state_sampling_is_independent_from_alert_interval(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[{
            'index': 0, 'uuid': 'GPU-0', 'mem_used': 1000,
            'mem_total': 10000, 'name': 'GPU Zero',
        }],
        apps=[],
        alive_pids={},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 60,
        'confirm_times': 3,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
    })

    try:
        first = _wait_until(lambda: _state_if_matches(project_dir, [0]))
        assert first['gpus'][0]['mem_used'] == 1000
        _write_mock_state(
            mock_state_path,
            gpu_indices=[0],
            gpus=[{
                'index': 0, 'uuid': 'GPU-0', 'mem_used': 2000,
                'mem_total': 10000, 'name': 'GPU Zero',
            }],
            apps=[],
            alive_pids={},
        )
        refreshed = _wait_until(
            lambda: (
                state if (state := _state_if_matches(project_dir, [0]))
                and state['gpus'][0]['mem_used'] == 2000 else None
            ),
            timeout=8,
        )
        assert refreshed['gpus'][0]['mem_used'] == 2000
    finally:
        _stop_monitor(proc)


def test_vioran_recovery_alert_omits_main_pid_when_disabled(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    monitor = Monitor(script_dir=str(tmp_path))
    monitor.gpus = [0]
    monitor.gpu_mem_monitor_enabled = True
    monitor.main_pid_monitor_enabled = False
    monitor.mem_threshold_mib = 3000
    monitor.confirm_times = 1
    monitor.gpu_mem_total[0] = 10000
    monitor.gpu_name[0] = 'GPU Zero'
    monitor.gpu_low_alerted[0] = True
    monitor.gpu_need_rearm_notify[0] = True
    monitor.gpu_low_count[0] = 1
    monitor.gpu_high_count[0] = 0
    sent = []

    monkeypatch.setattr(monitor, 'query_gpu_info', lambda: ({'GPU-0': 0}, {0: 4000}))
    monkeypatch.setattr(monitor, 'query_compute_apps', lambda _uuid_to_gpu: ({0: 111}, {0: 3500}))
    monkeypatch.setattr('vioran.monitor._nvidia_smi_full', lambda: 'mock nvidia-smi')
    monkeypatch.setattr(
        monitor,
        'send_notification',
        lambda title, content, event_type='info': sent.append({
            'title': title,
            'content': content,
            'type': event_type,
        }),
    )

    monitor.check_once()

    assert sent[0]['type'] == 'recover'
    assert '重新识别主PID' not in sent[0]['content']
    assert '主PID' not in sent[0]['content']


def test_vioran_usr1_and_usr2_update_watch_pid_state(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 6000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 5000},
        ],
        alive_pids={
            111: 'python train_zero.py',
            444: 'python queued_watch.py',
        },
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        pid = int((project_dir / 'runtime' / 'vioran.pid').read_text().strip())
        # Like the WebUI: commit to SQLite first, then queue + signal.
        db_cfg = load_config_file(str(project_dir / 'config.json'))
        db_cfg['watch_pids'] = [{'pid': 444, 'note': ''}]
        save_config_file(str(project_dir / 'config.json'), db_cfg)
        (project_dir / 'runtime' / 'watch_pids.queue').write_text('444\n')
        os.kill(pid, signal.SIGUSR1)
        state = _wait_until(
            lambda: _read_json(project_dir / 'runtime' / 'state.json')
            if (project_dir / 'runtime' / 'state.json').exists()
            and any(wp['pid'] == 444 for wp in _read_json(project_dir / 'runtime' / 'state.json')['watch_pids'])
            else None
        )
        assert state['watch_pids'][0]['alive'] is True

        db_cfg = load_config_file(str(project_dir / 'config.json'))
        db_cfg['watch_pids'] = []
        save_config_file(str(project_dir / 'config.json'), db_cfg)
        (project_dir / 'runtime' / 'remove_pids.queue').write_text('444\n')
        os.kill(pid, signal.SIGUSR2)
        state = _wait_until(
            lambda: _read_json(project_dir / 'runtime' / 'state.json')
            if (project_dir / 'runtime' / 'state.json').exists()
            and not _read_json(project_dir / 'runtime' / 'state.json')['watch_pids']
            else None
        )
        assert state['watch_pids'] == []
    finally:
        _stop_monitor(proc)


def test_vioran_usr2_reloads_gpu_selection(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0, 1],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 1000, 'mem_total': 10000, 'name': 'GPU Zero'},
            {'index': 1, 'uuid': 'GPU-1', 'mem_used': 9000, 'mem_total': 10000, 'name': 'GPU One'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 1000},
            {'gpu_uuid': 'GPU-1', 'pid': 222, 'used_memory': 9000},
        ],
        alive_pids={
            111: 'python train_zero.py',
            222: 'python train_one.py',
        },
    )
    config_path = project_dir / 'config.json'
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        state = _wait_until(lambda: _state_if_matches(project_dir, [0]))
        assert [gpu['index'] for gpu in state['gpus']] == [0]

        config = load_config_file(str(config_path))
        config['gpus'] = [1]
        save_config_file(str(config_path), config)
        pid = int((project_dir / 'runtime' / 'vioran.pid').read_text().strip())
        os.kill(pid, signal.SIGUSR2)

        state = _wait_until(lambda: _state_if_matches(project_dir, [1]))
        assert state['gpus'][0]['mem_used'] == 9000
        assert state['gpus'][0]['top_pid'] == 222
    finally:
        _stop_monitor(proc)


def test_vioran_usr2_resets_gpu_alert_state_after_threshold_change(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 7000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 6800},
        ],
        alive_pids={
            111: 'python train_zero.py',
        },
    )
    config_path = project_dir / 'config.json'
    log_path = project_dir / 'runtime' / 'log.json'
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 10240,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        warn_entries = _wait_until(
            lambda: [e for e in _read_log_entries(log_path) if e['type'] == 'warn']
        )
        assert any('阈值: `10240 MiB`' in e['content'] for e in warn_entries)

        config = load_config_file(str(config_path))
        config['mem_threshold_mib'] = 512
        save_config_file(str(config_path), config)
        pid = int((project_dir / 'runtime' / 'vioran.pid').read_text().strip())
        os.kill(pid, signal.SIGUSR2)

        time.sleep(2.5)
        entries = _read_log_entries(log_path)
        assert not any(e['type'] == 'recover' for e in entries)
    finally:
        _stop_monitor(proc)


def test_vioran_runs_release_command_after_low_memory_alert(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    ran_path = project_dir / 'ran_release_command.txt'
    command = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'Path({str(ran_path)!r}).write_text('
        f'{repr("ok")})"'
    )
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 0, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[],
        alive_pids={},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 512,
        'gpu_mem_monitor_enabled': True,
        'main_pid_monitor_enabled': False,
        'release_command_enabled': True,
        'release_command_notify_enabled': True,
        'release_command_gpus': [0],
        'release_command_mem_threshold_mib': 512,
        'release_command_check_interval': 1,
        'release_command_confirm_times': 1,
        'release_commands': [{
            'id': 'cmd_test',
            'command': command,
            'note': 'release job',
            'status': 'pending',
        }],
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        _wait_until(lambda: ran_path.exists())
        cfg = _wait_until(
            lambda: load_config_file(str(project_dir / 'config.json'))
            if load_config_file(str(project_dir / 'config.json'))['release_commands'][0]['status'] == 'success'
            else None,
            timeout=8.0,
        )
        item = cfg['release_commands'][0]
        assert item['id'] == 'cmd_test'
        assert item['exit_code'] == 0
        assert item['launcher'] == 'detached'
        assert isinstance(item['pgid'], int)
        assert item['trigger_gpu'] == 0
        assert item['trigger_mem_mib'] == 0
        assert (project_dir / 'runtime' / 'command_logs' / 'cmd_test.log').exists()
    finally:
        _stop_monitor(proc)


def test_vioran_runs_reloaded_release_command_while_gpu_stays_low(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    config_path = project_dir / 'config.json'
    ran_first = project_dir / 'ran_release_first.txt'
    ran_second = project_dir / 'ran_release_second.txt'
    command_first = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'Path({str(ran_first)!r}).write_text('
        f'{repr("first")})"'
    )
    command_second = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'Path({str(ran_second)!r}).write_text('
        f'{repr("second")})"'
    )
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 0, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[],
        alive_pids={},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 512,
        'gpu_mem_monitor_enabled': True,
        'main_pid_monitor_enabled': False,
        'release_command_enabled': True,
        'release_command_notify_enabled': False,
        'release_command_gpus': [0],
        'release_command_mem_threshold_mib': 512,
        'release_command_check_interval': 1,
        'release_command_confirm_times': 1,
        'release_commands': [{
            'id': 'cmd_first',
            'command': command_first,
            'target_gpus': [0],
            'status': 'pending',
        }],
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        _wait_until(lambda: ran_first.exists(), timeout=8.0)
        _wait_until(
            lambda: load_config_file(str(config_path))
            if load_config_file(str(config_path))['release_commands'][0]['status'] == 'success'
            else None,
            timeout=8.0,
        )

        cfg = load_config_file(str(config_path))
        cfg['release_commands'].append({
            'id': 'cmd_second',
            'command': command_second,
            'target_gpus': [0],
            'status': 'pending',
        })
        save_config_file(str(config_path), cfg)
        pid = int((project_dir / 'runtime' / 'vioran.pid').read_text().strip())
        os.kill(pid, signal.SIGUSR2)

        _wait_until(lambda: ran_second.exists(), timeout=8.0)
        cfg = _wait_until(
            lambda: load_config_file(str(config_path))
            if next(
                item for item in load_config_file(str(config_path))['release_commands']
                if item['id'] == 'cmd_second'
            )['status'] == 'success'
            else None,
            timeout=8.0,
        )
        by_id = {item['id']: item for item in cfg['release_commands']}
        assert by_id['cmd_second']['trigger_gpu'] == 0
        assert by_id['cmd_second']['trigger_mem_mib'] == 0
    finally:
        _stop_monitor(proc)


def test_vioran_runs_release_commands_for_matching_gpu_queues(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    ran_zero = project_dir / 'ran_release_gpu0.txt'
    ran_one = project_dir / 'ran_release_gpu1.txt'
    command_zero = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'Path({str(ran_zero)!r}).write_text('
        f'{repr("gpu0")})"'
    )
    command_one = (
        f'{sys.executable} -c "from pathlib import Path; '
        f'Path({str(ran_one)!r}).write_text('
        f'{repr("gpu1")})"'
    )
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0, 1],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 0, 'mem_total': 10000, 'name': 'GPU Zero'},
            {'index': 1, 'uuid': 'GPU-1', 'mem_used': 0, 'mem_total': 10000, 'name': 'GPU One'},
        ],
        apps=[],
        alive_pids={},
    )
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 512,
        'gpu_mem_monitor_enabled': True,
        'main_pid_monitor_enabled': False,
        'release_command_enabled': True,
        'release_command_notify_enabled': False,
        'release_command_gpus': [0, 1],
        'release_command_mem_threshold_mib': 512,
        'release_command_check_interval': 1,
        'release_command_confirm_times': 1,
        'release_command_gpu_settings': {
            '0': {'mem_threshold_mib': 512, 'check_interval': 1, 'confirm_times': 1},
            '1': {'mem_threshold_mib': 512, 'check_interval': 1, 'confirm_times': 1},
        },
        'release_commands': [
            {
                'id': 'cmd_gpu1',
                'command': command_one,
                'note': 'gpu one job',
                'target_gpus': [1],
                'status': 'pending',
            },
            {
                'id': 'cmd_gpu0',
                'command': command_zero,
                'note': 'gpu zero job',
                'target_gpus': [0],
                'status': 'pending',
            },
        ],
        'gpus': [0, 1],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        _wait_until(lambda: ran_zero.exists() and ran_one.exists(), timeout=8.0)
        cfg = _wait_until(
            lambda: load_config_file(str(project_dir / 'config.json'))
            if all(item['status'] == 'success' for item in load_config_file(str(project_dir / 'config.json'))['release_commands'])
            else None,
            timeout=8.0,
        )
        by_id = {item['id']: item for item in cfg['release_commands']}
        assert by_id['cmd_gpu0']['trigger_gpu'] == 0
        assert by_id['cmd_gpu1']['trigger_gpu'] == 1
    finally:
        _stop_monitor(proc)


def test_vioran_bootstraps_database_when_missing(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 4000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 3500},
        ],
        alive_pids={
            111: 'python train_zero.py',
        },
    )
    proc = _start_monitor(
        project_dir,
        config=None,
        extra_env={'SENDKEY': 'SCTtest', 'VIORAN_PASSWORD': 'boot-pass'},
    )

    try:
        state = _wait_until(lambda: _state_if_matches(project_dir, [0]))
        assert state['gpus'][0]['top_cmd'] == 'python train_zero.py'
        cfg = load_config_file(str(project_dir / 'config.json'))
        assert cfg['node_role'] == 'controller'
        assert cfg['node_id'].startswith('node_')
        assert cfg['agent_host'] == '0.0.0.0'
        assert cfg['agent_port'] == 6780
        assert len(cfg['agent_token']) >= 32
        assert cfg['controller_servers'] == []
        assert cfg['sendkey'] == ''
        assert cfg['mem_threshold_mib'] == 5120
        assert cfg['check_interval'] == 120
        assert cfg['confirm_times'] == 3
        assert cfg['release_command_mem_threshold_mib'] == 5120
        assert cfg['release_command_check_interval'] == 120
        assert cfg['release_command_confirm_times'] == 3
        assert 'password_hash' in cfg
        assert 'secret_key' in cfg
        assert oct((project_dir / 'vioran.db').stat().st_mode & 0o777) == '0o600'
        assert not (project_dir / 'config.json').exists()
    finally:
        _stop_monitor(proc)


def test_vioran_external_stop_signal_logs_stop_event(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 4000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 3500},
        ],
        alive_pids={111: 'python train_zero.py'},
    )
    log_path = project_dir / 'runtime' / 'log.json'
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        _wait_until(lambda: _state_if_matches(project_dir, [0]))
    finally:
        _stop_monitor(proc)

    entries = _wait_until(lambda: _read_log_entries(log_path))
    assert any(e['type'] == 'stop' and '外部停止信号' in e['title'] for e in entries)


def test_vioran_admin_stop_context_logs_admin_stop_event(tmp_path):
    project_dir, mock_state_path = _prepare_project(tmp_path)
    _write_mock_state(
        mock_state_path,
        gpu_indices=[0],
        gpus=[
            {'index': 0, 'uuid': 'GPU-0', 'mem_used': 4000, 'mem_total': 10000, 'name': 'GPU Zero'},
        ],
        apps=[
            {'gpu_uuid': 'GPU-0', 'pid': 111, 'used_memory': 3500},
        ],
        alive_pids={111: 'python train_zero.py'},
    )
    log_path = project_dir / 'runtime' / 'log.json'
    proc = _start_monitor(project_dir, {
        'check_interval': 1,
        'confirm_times': 1,
        'mem_threshold_mib': 3000,
        'gpus': [0],
        'watch_pids': [],
        'sendkey': 'SCTtest',
    })

    try:
        _wait_until(lambda: _state_if_matches(project_dir, [0]))
        pid = int((project_dir / 'runtime' / 'vioran.pid').read_text().strip())
        (project_dir / 'runtime' / 'stop_context.json').write_text(json.dumps({
            'pid': pid,
            'operator': 'alice',
            'requester': 'alice',
            'source': 'manage.sh stop_service:monitor.py',
            'tty': '/dev/pts/1',
            'requested_at': '2026-04-19 12:00:00',
        }))
    finally:
        _stop_monitor(proc)

    entries = _wait_until(lambda: _read_log_entries(log_path))
    assert any(
        e['type'] == 'admin_stop'
        and '管理员停止' in e['title']
        and 'alice' in e['content']
        for e in entries
    )
