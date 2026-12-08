"""Login protection, settings backup/restore and the self health check."""
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from test_webui import tmp_config, app, client, auth_client, _load_config, _save_config, SIGNAL_SENT  # noqa: F401,E402
from vioran import webui  # noqa: E402
from vioran.event_store import list_notification_entries, record_notification_event  # noqa: E402

HTML = (Path(__file__).resolve().parent.parent / 'vioran' / 'webui.html').read_text(encoding='utf-8')


# ── login protection ──

def test_limiter_window_expires_old_failures():
    now = [0.0]
    lim = webui._LoginLimiter(clock=lambda: now[0])
    for _ in range(4):
        lim.failure('ip')
    now[0] = 901  # first four fall out of the 15 minute window
    assert lim.failure('ip') == 0
    assert lim.locked_for('ip') == 0


def test_limiter_is_per_address_and_success_clears():
    lim = webui._LoginLimiter(clock=lambda: 0.0)
    for _ in range(4):
        lim.failure('a')
    lim.success('a')
    assert lim.failure('a') == 0
    for _ in range(5):
        lim.failure('b')
    assert lim.locked_for('b') > 0 and lim.locked_for('a') == 0


def test_limiter_memory_is_bounded():
    now = [0.0]
    lim = webui._LoginLimiter(clock=lambda: now[0])
    for i in range(webui._LoginLimiter.MAX_TRACKED * 2):
        now[0] += 0.001
        lim.failure(f'10.0.{i // 250}.{i % 250}')
    assert len(lim._state) <= webui._LoginLimiter.MAX_TRACKED


def test_lock_message_rounds_minutes_up():
    assert webui._login_lock_message(900) == '密码错误次数过多，请 15 分钟后再试'
    assert webui._login_lock_message(61) == '密码错误次数过多，请 2 分钟后再试'
    assert webui._login_lock_message(1) == '密码错误次数过多，请 1 分钟后再试'


def test_lock_sends_exactly_one_notification(app, tmp_config, monkeypatch):
    monkeypatch.setattr(webui, '_run_in_background', lambda fn, *a: fn(*a))
    sent = []
    monkeypatch.setattr(webui.notifier, 'effective_channel_config', lambda cfg: {'x': 1})
    monkeypatch.setattr(webui.notifier, 'has_any_channel', lambda cfg: True)

    def fake_send(cfg, title, content, log_file=None, event_type='info'):
        sent.append((title, content, event_type))
        record_notification_event(log_file, occurred_at='2026-01-01 00:00:00', event_type=event_type,
                                  title=title, content=content, deliveries=[])
        return []

    monkeypatch.setattr(webui.notifier, 'send_all', fake_send)
    client = app.test_client()
    for _ in range(9):
        client.post('/api/auth/login', json={'password': 'bad'})
    assert len(sent) == 1
    title, content, event_type = sent[0]
    assert title.endswith('有人连续输错密码') and title.startswith('[')
    assert '127.0.0.1' in content and '5' in content
    assert event_type == 'login_lock'
    events = list_notification_entries(str(tmp_config))
    assert [e['type'] for e in events] == ['login_lock']
    assert 'bad' not in json.dumps(events)


def test_lock_records_event_without_channels(app, tmp_config, monkeypatch):
    monkeypatch.setattr(webui, '_run_in_background', lambda fn, *a: fn(*a))
    monkeypatch.setattr(webui.notifier, 'has_any_channel', lambda cfg: False)
    client = app.test_client()
    for _ in range(5):
        client.post('/api/auth/login', json={'password': 'bad'})
    assert [e['type'] for e in list_notification_entries(str(tmp_config))] == ['login_lock']


def test_locked_login_rejects_even_correct_password(app, tmp_config, monkeypatch):
    monkeypatch.setattr(webui, '_run_in_background', lambda *a: None)
    from werkzeug.security import generate_password_hash
    cfg = _load_config(tmp_config)
    cfg['password_hash'] = generate_password_hash('pass')
    _save_config(tmp_config, cfg)
    client = app.test_client()
    for _ in range(5):
        client.post('/api/auth/login', json={'password': 'bad'})
    r = client.post('/api/auth/login', json={'password': 'pass'})
    assert r.status_code == 429
    assert r.get_json()['locked'] is True and r.get_json()['retry_after'] > 0


def test_login_page_shows_lock_message():
    assert 'payload.error' in HTML and 'r.status === 429' in HTML
    assert 'login_lock:' in HTML


# ── settings export / import ──

SECRETS_CFG = {
    'serverchan_keys': ['SCTsecret1', {'key': 'SCTsecret2', 'note': '备用'}],
    'bark_configs': [{'url': 'https://api.day.app', 'key': 'barksecret'}],
    'webhook_configs': [{'url': 'https://hooks.example.com/x', 'secret': 'whsecret'}],
    'notify_channels_enabled': {'bark': False},
    'check_interval': 77,
    'release_command_gpu_settings': {'0': {'mem_threshold_mib': 2048}},
    'llm_api_key': 'sk-supersecret',
    'llm_model': 'my-model',
}


def _seed(tmp_config, **extra):
    cfg = _load_config(tmp_config)
    cfg.update(SECRETS_CFG)
    cfg.update({
        'agent_token': 'AGENT-TOKEN', 'secret_key': 'SESSION-SECRET', 'node_id': 'node-xyz',
        'watch_pids': [{'pid': 4242, 'name': 'train'}],
        'release_commands': [{'id': 't1', 'command': 'python x.py', 'status': 'pending'}],
        'controller_servers': [{'server_id': 's1', 'name': 'n', 'token': 'CTRL-TOKEN'}],
    })
    cfg.update(extra)
    _save_config(tmp_config, cfg)


def test_export_requires_auth(client):
    assert client.get('/api/settings/export').status_code == 401
    assert client.post('/api/settings/import', data='{}').status_code == 401


def test_export_includes_channels_and_excludes_runtime(auth_client, tmp_config):
    _seed(tmp_config)
    r = auth_client.get('/api/settings/export')
    assert r.status_code == 200
    disposition = r.headers['Content-Disposition']
    assert disposition.startswith('attachment; filename="vioran-settings-') and disposition.endswith('.json"')
    body = json.loads(r.data)
    assert body['format'] == 'vioran-settings' and body['version'] == 1 and body['exported_at']
    settings = body['settings']
    assert settings['check_interval'] == 77
    assert 'SCTsecret1' in json.dumps(settings['serverchan_keys'])
    assert settings['bark_configs'][0]['key'] == 'barksecret'
    assert settings['webhook_configs'][0]['secret'] == 'whsecret'
    assert settings['notify_channels_enabled'] == {'bark': False}
    assert settings['release_command_gpu_settings'] == {'0': {'mem_threshold_mib': 2048}}
    assert body['agent']['llm_api_key'] == 'sk-supersecret'
    text = r.data.decode()
    for forbidden in ('AGENT-TOKEN', 'SESSION-SECRET', 'node-xyz', 'CTRL-TOKEN', 'python x.py', 'password_hash', 'watch_pids'):
        assert forbidden not in text
    assert 'release_commands' not in settings and 'controller_servers' not in settings


def test_import_round_trip(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    _seed(tmp_config)
    exported = auth_client.get('/api/settings/export').data
    _save_config(tmp_config, {**_load_config(tmp_config), 'check_interval': 10, 'bark_configs': [],
                              'serverchan_keys': [], 'llm_model': 'other', 'llm_api_key': 'old',
                              'release_command_gpu_settings': {}})
    r = auth_client.post('/api/settings/import', data=exported, content_type='application/json')
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    keys = {c['key'] for c in body['changes']}
    assert {'check_interval', 'bark_configs', 'serverchan_keys', 'llm_model', 'llm_api_key'} <= keys
    assert 'barksecret' not in json.dumps(body) and 'sk-supersecret' not in json.dumps(body)
    cfg = _load_config(tmp_config)
    assert cfg['check_interval'] == 77
    assert cfg['bark_configs'][0]['key'] == 'barksecret'
    assert cfg['serverchan_keys'] == ['SCTsecret1', {'key': 'SCTsecret2', 'note': '备用'}]
    assert cfg['llm_model'] == 'my-model' and cfg['llm_api_key'] == 'sk-supersecret'
    assert cfg['release_command_gpu_settings'] == {'0': {'mem_threshold_mib': 2048}}
    # runtime state untouched
    assert cfg['release_commands'][0]['command'] == 'python x.py'
    assert cfg['watch_pids'][0]['pid'] == 4242
    assert cfg['agent_token'] == 'AGENT-TOKEN'
    # importing the same file again is a no-op
    again = auth_client.post('/api/settings/import', data=exported, content_type='application/json').get_json()
    assert again['changes'] == []


def test_import_dry_run_changes_nothing(auth_client, tmp_config):
    _seed(tmp_config)
    exported = json.loads(auth_client.get('/api/settings/export').data)
    exported['settings']['check_interval'] = 33
    r = auth_client.post('/api/settings/import?dry_run=1', data=json.dumps(exported), content_type='application/json')
    assert r.status_code == 200 and r.get_json()['dry_run'] is True
    assert r.get_json()['changes'] == [{'key': 'check_interval', 'label': '检查间隔', 'before': '77', 'after': '33'}]
    assert _load_config(tmp_config)['check_interval'] == 77


def _export_with(auth_client, mutate):
    data = json.loads(auth_client.get('/api/settings/export').data)
    mutate(data)
    return json.dumps(data)


@pytest.mark.parametrize('mutate,needle', [
    (lambda d: d['settings'].update(check_interval=-5), '检查间隔'),
    (lambda d: d['settings'].update(bark_configs=[{'url': 5}]), 'Bark'),
    (lambda d: d['settings'].update(webhook_configs=[{'url': 'ftp://x'}]), 'Webhook'),
    (lambda d: d['settings'].update(notify_channels_enabled={'nope': True}), '通知渠道开关'),
    (lambda d: d['agent'].update(llm_temperature=9), 'AI 温度'),
    (lambda d: d['settings'].update(password_hash='x'), '不认识'),
    (lambda d: d['settings'].update(release_commands=[]), '不认识'),
    (lambda d: d['agent'].update(agent_token='x'), '不认识'),
    (lambda d: d.update(format='other'), '不是 vioran'),
    (lambda d: d.update(version=99), '升级'),
    (lambda d: d.update(version='1'), '版本号'),
])
def test_import_rejects_invalid_atomically(auth_client, tmp_config, mutate, needle):
    _seed(tmp_config)
    before = _load_config(tmp_config)
    body = _export_with(auth_client, lambda d: (d['settings'].update(mem_threshold_mib=9999), mutate(d)))
    r = auth_client.post('/api/settings/import', data=body, content_type='application/json')
    assert r.status_code == 400
    assert needle in r.get_json()['error']
    after = _load_config(tmp_config)
    assert after == before  # the valid mem_threshold_mib change was not applied either


def test_import_rejects_garbage_and_oversize(auth_client):
    assert auth_client.post('/api/settings/import', data='not json', content_type='application/json').status_code == 400
    assert auth_client.post('/api/settings/import', data='[1]', content_type='application/json').status_code == 400
    big = 'x' * (webui._SETTINGS_IMPORT_MAX_BYTES + 10)
    assert auth_client.post('/api/settings/import', data=big, content_type='application/json').status_code == 413


def test_import_masked_api_key_is_ignored(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    _seed(tmp_config)
    body = _export_with(auth_client, lambda d: d['agent'].update(llm_api_key='sk-s****cret', llm_model='m2'))
    assert auth_client.post('/api/settings/import', data=body, content_type='application/json').status_code == 200
    cfg = _load_config(tmp_config)
    assert cfg['llm_api_key'] == 'sk-supersecret' and cfg['llm_model'] == 'm2'


def test_backup_routes_are_proxy_allowed():
    assert webui._allowed_agent_proxy_path('GET', 'settings/export')
    assert webui._allowed_agent_proxy_path('POST', 'settings/import')
    assert webui._allowed_agent_proxy_path('GET', 'health/details')
    assert not webui._allowed_agent_proxy_path('POST', 'settings/export')


def test_backup_ui_strings():
    for text in ('备份与恢复', '导出设置', '导入设置', '文件里包含通知密钥，请妥善保管',
                 '/api/settings/export', '/api/settings/import?dry_run=1'):
        assert text in HTML


# ── self health check ──

NOW = datetime(2026, 10, 27, 12, 0, 0)


def _write_state(tmp_config, age_seconds):
    ts = (NOW - timedelta(seconds=age_seconds)).strftime('%Y-%m-%d %H:%M:%S')
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps({'timestamp': ts}))


def _keys(problems):
    return {p['key'] for p in problems}


def test_health_monitor_fresh_state_is_healthy(tmp_config):
    _write_state(tmp_config, 100)
    cfg = {'check_interval': 120}
    assert webui._health_monitor_problems(str(tmp_config), cfg, NOW) == []


def test_health_monitor_down_without_state_or_pid(tmp_config):
    problems = webui._health_monitor_problems(str(tmp_config), {'check_interval': 120}, NOW)
    assert _keys(problems) == {'monitor_down'}
    assert problems[0]['level'] == 'error' and './manage.sh restart' in problems[0]['hint']


def test_health_monitor_stale_after_three_intervals(tmp_config, monkeypatch):
    cfg = {'check_interval': 100}
    _write_state(tmp_config, 299)
    assert webui._health_monitor_problems(str(tmp_config), cfg, NOW) == []
    _write_state(tmp_config, 301)
    assert _keys(webui._health_monitor_problems(str(tmp_config), cfg, NOW)) == {'monitor_down'}
    (tmp_config / 'runtime' / 'vioran.pid').write_text(str(os.getpid()))
    monkeypatch.setattr(webui, '_is_project_monitor_process', lambda d, pid: True)
    assert _keys(webui._health_monitor_problems(str(tmp_config), cfg, NOW)) == {'monitor_stale'}


def test_health_disk_thresholds(tmp_config, monkeypatch):
    import collections
    usage = collections.namedtuple('usage', 'total used free')
    monkeypatch.setattr(webui.shutil, 'disk_usage', lambda p: usage(100, 89, 11))
    assert webui._health_disk_problems(str(tmp_config)) == []
    monkeypatch.setattr(webui.shutil, 'disk_usage', lambda p: usage(100, 90, 10))
    problems = webui._health_disk_problems(str(tmp_config))
    assert problems and all(p['level'] == 'warn' for p in problems)
    monkeypatch.setattr(webui.shutil, 'disk_usage', lambda p: usage(100, 97, 3))
    assert all(p['level'] == 'error' for p in webui._health_disk_problems(str(tmp_config)))


def _delivery(tmp_config, channel, ok, minutes_ago):
    when = (NOW - timedelta(minutes=minutes_ago)).strftime('%Y-%m-%d %H:%M:%S')
    record_notification_event(
        str(tmp_config / 'runtime' / 'log.json'), occurred_at=when, event_type='info', title='t', content='c',
        deliveries=[{'channel': channel, 'channel_hint': 'Bark SECRETHINT', 'send_success': ok, 'http_status': 200 if ok else 500}],
    )


def test_health_delivery_failures(tmp_config):
    _delivery(tmp_config, 'bark', True, 50)
    _delivery(tmp_config, 'bark', False, 10)
    _delivery(tmp_config, 'webhook', False, 90)  # older than an hour: ignored
    _delivery(tmp_config, 'serverchan', False, 30)
    _delivery(tmp_config, 'serverchan', True, 20)  # recovered
    problems = webui._health_delivery_problems(str(tmp_config), NOW)
    assert _keys(problems) == {'notify_failed_bark'}
    assert problems[0]['level'] == 'warn'
    assert 'SECRETHINT' not in json.dumps(problems, ensure_ascii=False)
    for minutes in (9, 8):
        _delivery(tmp_config, 'bark', False, minutes)
    assert webui._health_delivery_problems(str(tmp_config), NOW)[0]['level'] == 'error'


def test_health_database_readonly(tmp_config, monkeypatch):
    assert webui._health_database_problems(str(tmp_config)) == []
    monkeypatch.setattr(webui.os, 'access', lambda *a, **k: False)
    assert _keys(webui._health_database_problems(str(tmp_config))) == {'database_readonly'}


def test_health_details_route(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr(webui, '_health_disk_problems', lambda d: [])
    body = auth_client.get('/api/health/details').get_json()
    assert body['healthy'] is False
    assert _keys(body['problems']) == {'monitor_down'}
    for problem in body['problems']:
        assert set(problem) == {'key', 'level', 'message', 'hint'}
        assert problem['level'] in ('warn', 'error')
    # the minimal health endpoint used by the controller is unchanged
    assert set(auth_client.get('/api/health').get_json()) >= {'ok', 'server_id', 'protocol_version'}


def test_health_details_requires_auth(client):
    assert client.get('/api/health/details').status_code == 401


def test_health_banner_ui_strings():
    for text in ('/health/details', 'health-banner', 'dismissHealth', 'healthProblems'):
        assert text in HTML


def test_backup_carries_gpu_stuck_settings(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    _seed(tmp_config)
    _save_config(tmp_config, {**_load_config(tmp_config),
                              'gpu_stuck_settings': {'1': {'enabled': True, 'minutes': 45}}})
    exported = auth_client.get('/api/settings/export').data
    assert json.loads(exported)['settings']['gpu_stuck_settings'] == {'1': {'enabled': True, 'minutes': 45}}
    _save_config(tmp_config, {**_load_config(tmp_config), 'gpu_stuck_settings': {}})
    r = auth_client.post('/api/settings/import', data=exported, content_type='application/json')
    assert r.status_code == 200, r.get_json()
    assert _load_config(tmp_config)['gpu_stuck_settings'] == {'1': {'enabled': True, 'minutes': 45}}
