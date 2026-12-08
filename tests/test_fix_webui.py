import os
import signal
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from test_webui import tmp_config, app, client, auth_client, _load_config, _save_config, SIGNAL_SENT  # noqa: F401,E402
from vioran import webui  # noqa: E402
from vioran.config_bootstrap import ensure_config  # noqa: E402


# ── task 1: settings type validation ──

@pytest.mark.parametrize('payload', [
    {'sendkey': 123},
    {'sendkey': None},
    {'bark_configs': [{'url': 5, 'key': 'k'}]},
    {'bark_configs': [{'url': 'u', 'key': ['k']}]},
    {'check_interval': True},
    {'check_interval': 1.5},
    {'check_interval': '5'},
    {'check_interval': 0},
    {'release_command_confirm_times': 2.2},
    {'log_archive_keep': -1},
])
def test_settings_reject_bad_types(auth_client, tmp_config, payload):
    assert auth_client.post('/api/settings', json=payload).status_code == 400


def test_settings_integral_float_becomes_int(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={'check_interval': 30.0, 'sendkey': '  abc '})
    assert r.status_code == 200
    cfg = _load_config(tmp_config)
    assert cfg['check_interval'] == 30 and isinstance(cfg['check_interval'], int)
    assert cfg['sendkey'] == 'abc'


# ── task 5: retention settings and thread ──

@pytest.mark.parametrize('payload', [
    {'event_retention_days': 0},
    {'event_retention_days': 3651},
    {'event_retention_max_entries': 99},
    {'event_retention_max_entries': 1000001},
    {'event_retention_days': 'x'},
])
def test_retention_settings_range(auth_client, payload):
    assert auth_client.post('/api/settings', json=payload).status_code == 400


def test_retention_settings_saved(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={
        'event_retention_days': 7, 'event_retention_max_entries': 200})
    assert r.status_code == 200
    cfg = _load_config(tmp_config)
    assert cfg['event_retention_days'] == 7
    assert cfg['event_retention_max_entries'] == 200


def test_retention_thread_calls_prune(tmp_config, monkeypatch):
    from vioran import event_store
    calls = []
    done = threading.Event()

    def fake_prune(path, *, keep_days, max_entries):
        calls.append((path, keep_days, max_entries))
        done.set()
        return 0

    monkeypatch.setattr(event_store, 'prune_events', fake_prune, raising=False)
    cfg = _load_config(tmp_config)
    cfg['event_retention_days'] = 9
    _save_config(tmp_config, cfg)
    webui._start_event_retention(str(tmp_config), interval=3600)
    assert done.wait(5)
    assert calls[0] == (str(tmp_config), 9, 5000)


def test_notify_test_records_event(auth_client, monkeypatch):
    seen = {}

    def fake_send_all(cfg, title, content, log_file=None, event_type='info'):
        seen.update(log_file=log_file, event_type=event_type, content=content)
        return [{'send_success': True, 'channel_hint': 'x'}]

    monkeypatch.setattr('vioran.webui.notifier.send_all', fake_send_all)
    assert auth_client.post('/api/notify/test').status_code == 200
    assert seen['log_file'].endswith('log.json') and seen['event_type'] == 'info'
    assert '事件保留天数' in seen['content']


# ── task 2: cancel ──

def _running_cfg(tmp_config, **extra):
    cfg = _load_config(tmp_config)
    task = {'id': 't1', 'command': 'sleep 1', 'status': 'running', 'pid': 4242, 'pgid': 4242}
    task.update(extra)
    cfg['release_commands'] = [task]
    _save_config(tmp_config, cfg)


def _patch_proc(monkeypatch, alive, start='111'):
    kills, killpgs = [], []

    def fake_kill(pid, sig):
        if sig == 0:
            if not alive:
                raise ProcessLookupError
            return
        kills.append((pid, sig))

    monkeypatch.setattr('vioran.webui.os.kill', fake_kill)
    monkeypatch.setattr('vioran.webui.os.killpg', lambda pg, sig: killpgs.append((pg, sig)))
    monkeypatch.setattr('vioran.webui._proc_start_time', lambda pid: start)
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    return kills, killpgs


def test_cancel_alive_matching_signals_pgid(auth_client, tmp_config, monkeypatch):
    _running_cfg(tmp_config, pid_start_time='111')
    kills, killpgs = _patch_proc(monkeypatch, True, '111')
    r = auth_client.post('/api/release-commands/cancel', json={'id': 't1'})
    assert r.status_code == 200
    assert killpgs == [(4242, signal.SIGTERM)] and kills == []
    task = _load_config(tmp_config)['release_commands'][0]
    assert task['status'] == 'failed' and task['finished_at'] and task['exit_code'] is None


def test_cancel_reused_pid_not_signalled(monkeypatch):
    kills, killpgs = _patch_proc(monkeypatch, True, '999')
    item = {'pid': 4242, 'pgid': 4242, 'pid_start_time': '111'}
    assert webui._terminate_release_command(item) is False
    assert kills == [] and killpgs == []


def test_cancel_dead_pid_marks_only(auth_client, tmp_config, monkeypatch):
    _running_cfg(tmp_config)
    kills, killpgs = _patch_proc(monkeypatch, False)
    r = auth_client.post('/api/release-commands/cancel', json={'id': 't1'})
    assert r.status_code == 200
    assert kills == [] and killpgs == []
    assert _load_config(tmp_config)['release_commands'][0]['status'] == 'failed'


def test_cancel_never_signals_own_group(auth_client, tmp_config, monkeypatch):
    _running_cfg(tmp_config)
    kills, killpgs = _patch_proc(monkeypatch, True)
    monkeypatch.setattr('vioran.webui.os.getpgrp', lambda: 4242)
    auth_client.post('/api/release-commands/cancel', json={'id': 't1'})
    assert killpgs == [] and kills == [(4242, signal.SIGTERM)]


def test_cancel_not_running_and_missing(auth_client, tmp_config, monkeypatch):
    _running_cfg(tmp_config, status='pending')
    _patch_proc(monkeypatch, True)
    assert auth_client.post('/api/release-commands/cancel', json={'id': 't1'}).status_code == 409
    assert auth_client.post('/api/release-commands/cancel', json={'id': 'nope'}).status_code == 404
    assert auth_client.post('/api/release-commands/cancel', json={}).status_code == 400


def test_proxy_allows_cancel():
    assert webui._allowed_agent_proxy_path('POST', 'release-commands/cancel')
    assert not webui._allowed_agent_proxy_path('GET', 'release-commands/cancel')


def test_requeue_resets_cancel_fields(auth_client, tmp_config, monkeypatch):
    _running_cfg(tmp_config, status='failed', pid_start_time='5', cancelled=True)
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    assert auth_client.post('/api/release-commands/requeue', json={'id': 't1'}).status_code == 200
    task = _load_config(tmp_config)['release_commands'][0]
    assert task['status'] == 'pending'
    assert task.get('pid_start_time', '') == '' and not task.get('cancelled')


# ── task 3: sign-in limiter ──

def test_login_lockout_after_five_failures(client):
    for _ in range(4):
        assert client.post('/api/auth/login', json={'password': 'bad'}).status_code == 401
    r = client.post('/api/auth/login', json={'password': 'bad'})
    assert r.status_code == 429
    assert '密码错误次数过多，请 15 分钟后再试' in r.get_json()['error']
    assert client.post('/api/auth/login', json={'password': 'bad'}).status_code == 429


def test_login_success_resets_counter(client, tmp_config):
    from werkzeug.security import generate_password_hash
    cfg = _load_config(tmp_config)
    cfg['password_hash'] = generate_password_hash('pass')
    _save_config(tmp_config, cfg)
    for _ in range(4):
        client.post('/api/auth/login', json={'password': 'bad'})
    assert client.post('/api/auth/login', json={'password': 'pass'}).status_code == 200
    for _ in range(4):
        assert client.post('/api/auth/login', json={'password': 'bad'}).status_code == 401


def test_login_limiter_locks_for_fifteen_minutes():
    now = [0.0]
    lim = webui._LoginLimiter(clock=lambda: now[0])
    for _ in range(4):
        assert lim.failure('a') == 0
    assert lim.failure('a') == 5
    assert lim.locked_for('a') == 900
    assert lim.locked_for('b') == 0
    now[0] = 899
    assert lim.locked_for('a') == 1
    now[0] = 901
    assert lim.locked_for('a') == 0
    lim.success('a')
    assert lim.locked_for('a') == 0


# ── task 4: status cache ──

def test_terminal_status_cached(monkeypatch):
    webui._terminal_status_cache.clear()
    calls = []
    monkeypatch.setattr('vioran.webui._terminal_status', lambda c, a: calls.append(c) or {'installed': False})
    webui._tmux_status()
    webui._tmux_status()
    assert calls == ['tmux']


# ── task 6: bootstrap ──

def test_ensure_config_fills_missing_keys_in_one_transaction(tmp_path):
    cfg, pw = ensure_config(str(tmp_path), initial_password='pw123456')
    assert pw == 'pw123456'
    path = str(tmp_path / 'config.json')
    from vioran.storage import mutate_config_file, load_config_file

    def strip(c):
        c.pop('secret_key', None)
        c.pop('event_retention_days', None)
        c['release_commands'] = [{'id': 'x', 'command': 'c', 'status': 'running'}]
    mutate_config_file(path, strip)
    cfg2, pw2 = ensure_config(str(tmp_path))
    assert pw2 is None
    assert cfg2['secret_key'] and cfg2['event_retention_days'] == 30
    assert load_config_file(path)['release_commands'][0]['status'] == 'running'
