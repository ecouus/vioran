import os
import signal
import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import monitor as monitor_mod
from vioran.monitor import Monitor
from vioran.release_commands import make_release_command, normalize_release_command
from vioran.storage import load_config_file, save_config_file


def _running_cfg(tmp_path, **extra):
    (tmp_path / 'runtime').mkdir(exist_ok=True)
    item = {'id': 'job', 'command': 'true', 'status': 'running', 'pid': 4242,
            'exit_code_file': str(tmp_path / 'runtime' / 'job.exit')}
    item.update(extra)
    save_config_file(str(tmp_path / 'config.json'), {'release_commands': [item]})


def _saved(tmp_path):
    return load_config_file(str(tmp_path / 'config.json'))['release_commands'][0]


# ── task 1 ───────────────────────────────────────────────────────────────────

def test_release_command_new_fields_defaults_and_normalization():
    made = make_release_command('echo hi')
    assert made['pid_start_time'] == '' and made['cancelled'] is False
    norm = normalize_release_command({'command': 'x', 'pid_start_time': 123, 'cancelled': 'yes'})
    assert norm['pid_start_time'] == '123'
    assert norm['cancelled'] is False
    assert normalize_release_command({'command': 'x', 'cancelled': True})['cancelled'] is True


def test_reused_pid_with_exit_file_is_finished(tmp_path, monkeypatch):
    _running_cfg(tmp_path)
    (tmp_path / 'runtime' / 'job.exit').write_text('0\n')
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda _pid: True)
    monkeypatch.setattr('vioran.monitor._pid_start_time', lambda _pid: '1')
    Monitor(script_dir=str(tmp_path))._reconcile_release_commands_locked()
    assert _saved(tmp_path)['status'] == 'success'


def test_reused_pid_with_different_start_time_is_dead(tmp_path, monkeypatch):
    _running_cfg(tmp_path, pid_start_time='100', exit_code_file='')
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda _pid: True)
    monkeypatch.setattr('vioran.monitor._pid_start_time', lambda _pid: '999')
    Monitor(script_dir=str(tmp_path))._reconcile_release_commands_locked()
    assert _saved(tmp_path)['status'] == 'failed'


def test_same_start_time_stays_running(tmp_path, monkeypatch):
    _running_cfg(tmp_path, pid_start_time='100')
    monkeypatch.setattr('vioran.monitor._pid_alive', lambda _pid: True)
    monkeypatch.setattr('vioran.monitor._pid_start_time', lambda _pid: '100')
    Monitor(script_dir=str(tmp_path))._reconcile_release_commands_locked()
    assert _saved(tmp_path)['status'] == 'running'


def test_started_task_records_pid_start_time(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': [{'id': 'a', 'command': 'true', 'status': 'pending'}],
    })
    mon = Monitor(script_dir=str(tmp_path))
    mon.release_command_notify_enabled = False

    class FakeProc:
        pid = 777

    class FakeThread:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

    monkeypatch.setattr(mon, '_start_detached_release_command',
                        lambda *a, **k: {'wait_proc': FakeProc(), 'pid': 777, 'pgid': 777})
    monkeypatch.setattr('vioran.monitor._pid_start_time', lambda pid: f'st{pid}')
    monkeypatch.setattr('vioran.monitor.threading.Thread', FakeThread)
    assert mon._start_next_release_command(0, 1, 'x') == 'started'
    assert _saved(tmp_path)['pid_start_time'] == 'st777'


# ── task 2 ───────────────────────────────────────────────────────────────────

def test_main_loop_survives_exceptions(tmp_path, monkeypatch, capsys):
    mon = Monitor(script_dir=str(tmp_path))
    calls = {'check': 0}

    def boom():
        calls['check'] += 1
        if calls['check'] >= 3:
            mon._running = False
        raise RuntimeError('boom')

    monkeypatch.setattr(mon, 'check_once', boom)
    monkeypatch.setattr(mon, 'sample_state_once', lambda: (_ for _ in ()).throw(ValueError('x')))
    monkeypatch.setattr(mon, 'check_release_commands_once', lambda: (_ for _ in ()).throw(OSError('y')))
    monkeypatch.setattr(mon, '_interruptible_sleep', lambda s: None)
    mon.check_interval = 1
    mon._pending_reload_pids = True
    monkeypatch.setattr(mon, '_do_reload_pids', lambda: (_ for _ in ()).throw(KeyError('z')))
    now = [0.0]
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now.__setitem__(0, now[0] + 1.5) or now[0])
    monkeypatch.setattr('vioran.monitor.signal.signal', lambda *a: None)
    monkeypatch.setattr('vioran.monitor.atexit.register', lambda *a: None)
    monkeypatch.setattr(mon, '_detect_all_gpus', lambda: [])
    mon.run()
    err = capsys.readouterr().err
    assert calls['check'] == 3
    assert 'RuntimeError: boom' in err and 'KeyError' in err and 'OSError' in err


# ── task 3 ───────────────────────────────────────────────────────────────────

def test_term_handler_only_sets_flags(tmp_path):
    mon = Monitor(script_dir=str(tmp_path))
    mon._handle_term(signal.SIGTERM, None)  # must not raise SystemExit
    assert mon._running is False
    assert mon._exit_reason == 'signal' and mon._exit_detail == 'SIGTERM'
    assert mon._exit_code == 143
    mon._handle_term(signal.SIGINT, None)
    assert mon._exit_code == 130


def test_interruptible_sleep_returns_quickly_when_stopped(tmp_path):
    mon = Monitor(script_dir=str(tmp_path))
    mon._running = False
    start = time.monotonic()
    mon._interruptible_sleep(5)
    assert time.monotonic() - start < 0.5


def test_on_exit_sends_stop_notification_and_flushes(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    mon = Monitor(script_dir=str(tmp_path))
    sent = []
    monkeypatch.setattr('vioran.monitor.notifier.send_all',
                        lambda cfg, title, content, **kw: sent.append((title, kw['event_type'])))
    mon._handle_term(signal.SIGTERM, None)
    mon.send_notification('earlier', 'c')
    mon._on_exit()
    assert [t for t, _ in sent][0] == 'earlier'
    assert sent[-1][1] == 'stop'


# ── task 4 ───────────────────────────────────────────────────────────────────

def test_queue_consumption_moves_file_and_keeps_late_appends(tmp_path):
    (tmp_path / 'runtime').mkdir()
    mon = Monitor(script_dir=str(tmp_path))
    queue_file = Path(mon.watch_queue_file)
    queue_file.write_text('101\n102\n')
    assert mon._consume_queue_file(str(queue_file)) == ['101\n', '102\n']
    assert not queue_file.exists()
    assert not list(queue_file.parent.glob('*.consume'))
    # A line appended after consumption starts a fresh file instead of being truncated.
    queue_file.write_text('103\n')
    assert mon._consume_queue_file(str(queue_file)) == ['103\n']


def test_reload_pids_reconciles_with_database(tmp_path):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'watch_pids': [{'pid': 501, 'note': 'a'}, {'pid': 502, 'note': 'b'}],
    })
    mon = Monitor(script_dir=str(tmp_path))
    mon.watch_pids = [900]
    mon.watch_pid_miss_count[900] = 0
    mon.watch_pid_last_cmd[900] = 'old'
    Path(mon.watch_queue_file).write_text('503\n')
    mon._do_reload_pids()
    # 501/502 added from DB; 503 (queued, not in DB) and 900 dropped by the DB sync.
    assert sorted(mon.watch_pids) == [501, 502]
    assert 900 not in mon.watch_pid_last_cmd
    assert mon.watch_pid_note == {501: 'a', 502: 'b'}


def test_reload_settings_drops_pid_removed_from_database(tmp_path):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'watch_pids': [{'pid': 501}], 'gpus': [0]})
    mon = Monitor(script_dir=str(tmp_path))
    mon.load_config()
    assert mon.watch_pids == [501]
    cfg = load_config_file(str(tmp_path / 'config.json'))
    cfg['watch_pids'] = []
    save_config_file(str(tmp_path / 'config.json'), cfg)
    mon._do_reload_settings()
    assert mon.watch_pids == []
    assert 501 not in mon.watch_pid_miss_count


# ── task 5 ───────────────────────────────────────────────────────────────────

def test_agent_node_has_no_detail_link():
    assert monitor_mod._task_detail_url({'node_role': 'agent'}, 'x') == ''
    assert monitor_mod._task_detail_link({'node_role': 'agent'}, 'x') == ''
    assert 'task_id=x' in monitor_mod._task_detail_url({'node_role': 'controller'}, 'x')


# ── task 6 ───────────────────────────────────────────────────────────────────

def test_release_target_gpus_are_cached(tmp_path, monkeypatch):
    mon = Monitor(script_dir=str(tmp_path))
    mon.release_command_gpus = []
    calls = []
    now = [100.0]
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now[0])
    monkeypatch.setattr(mon, '_detect_all_gpus', lambda: calls.append(1) or [0, 1])
    for _ in range(10):
        assert mon._release_target_gpus() == [0, 1]
    assert len(calls) == 1
    now[0] += 61
    mon._release_target_gpus()
    assert len(calls) == 2


def test_idle_reconcile_does_not_reread_config_every_tick(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'release_commands': []})
    mon = Monitor(script_dir=str(tmp_path))
    reads = []
    real = monitor_mod.load_config_file
    monkeypatch.setattr('vioran.monitor.load_config_file', lambda p: reads.append(1) or real(p))
    now = [10.0]
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: now[0])
    for _ in range(4):
        mon._reconcile_release_commands_locked()
        now[0] += 1
    assert len(reads) == 1
    now[0] += 10
    mon._reconcile_release_commands_locked()
    assert len(reads) == 2


# ── task 7 / 8 / 9 ───────────────────────────────────────────────────────────

def test_pid_alive_uses_kill_without_spawning_ps(monkeypatch):
    def no_ps(*a, **k):
        raise AssertionError('ps spawned')

    monkeypatch.setattr('vioran.monitor._run', no_ps)
    monkeypatch.delenv('VIORAN_PID_BACKEND', raising=False)
    assert monitor_mod._pid_alive(os.getpid()) is True
    assert monitor_mod._pid_alive(0) is False
    assert monitor_mod._pid_alive(2 ** 22 + 12345678) is False


def test_notifications_are_async_and_drainable(tmp_path, monkeypatch):
    mon = Monitor(script_dir=str(tmp_path))
    sent = []

    def slow(cfg, title, content, **kw):
        time.sleep(0.3)
        sent.append(title)

    monkeypatch.setattr('vioran.monitor.notifier.send_all', slow)
    start = time.monotonic()
    mon.send_notification('t1', 'c')
    mon.send_notification('t2', 'c')
    assert time.monotonic() - start < 0.2
    assert mon._drain_notifications(5) is True
    assert sent == ['t1', 't2']


def test_load_config_keeps_env_channels_but_reload_overwrites(tmp_path):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'sendkey': 'cfgkey', 'gpus': [0]})
    mon = Monitor(script_dir=str(tmp_path))
    mon.sendkey = 'envkey'
    mon.load_config()
    assert mon.sendkey == 'envkey'
    mon._do_reload_settings()
    assert mon.sendkey == 'cfgkey'
