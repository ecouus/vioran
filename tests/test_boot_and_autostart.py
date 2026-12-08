import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import monitor as monitor_mod  # noqa: E402
from vioran import notifier  # noqa: E402
from vioran import webui  # noqa: E402
from vioran.monitor import Monitor  # noqa: E402
from vioran.storage import load_config_file, save_config_file  # noqa: E402


# ── Webhook format detection ─────────────────────────────────────────────

@pytest.mark.parametrize('url, fmt', [
    ('https://open.feishu.cn/open-apis/bot/v2/hook/x', 'feishu'),
    ('https://open.larksuite.com/open-apis/bot/v2/hook/x', 'feishu'),
    ('https://oapi.dingtalk.com/robot/send?access_token=x', 'dingtalk'),
    ('https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x', 'wecom'),
    ('https://hooks.slack.com/services/x', 'slack'),
    ('https://discord.com/api/webhooks/1/x', 'discord'),
    ('https://example.com/hook', 'json'),
    ('https://open.feishu.cn.evil.com/x', 'json'),
])
def test_webhook_format_follows_url(url, fmt):
    assert notifier.detect_webhook_format(url) == fmt
    [entry] = notifier.webhook_entries({'webhook_configs': [{'url': url}]})
    assert entry['format'] == fmt


def test_explicit_format_still_wins():
    [entry] = notifier.webhook_entries({'webhook_configs': [{'url': 'https://proxy.local/x', 'format': 'feishu'}]})
    assert entry['format'] == 'feishu'


# ── Boot reminder ────────────────────────────────────────────────────────

@pytest.fixture
def mon(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'display_hostname': 'box'})
    m = Monitor(str(tmp_path))
    m.load_config()
    m.gpus = [0]
    m.gpu_name[0] = 'RTX 3090'
    sent = []
    monkeypatch.setattr(m, '_send_boot_notification', lambda cfg, title, content: sent.append((title, content)))
    monkeypatch.setattr(monitor_mod.threading, 'Thread',
                        lambda target, args, **kw: type('T', (), {'start': lambda self: target(*args)})())
    return m, sent


def test_boot_reminder_sent_once_per_boot(mon, monkeypatch):
    m, sent = mon
    monkeypatch.setattr(monitor_mod, '_read_boot_id', lambda: 'boot-A')
    monkeypatch.setattr(monitor_mod, '_uptime_seconds', lambda: 90.0)
    m.check_boot_notification()
    assert len(sent) == 1
    title, content = sent[0]
    assert title == '服务器已开机 [box]' and 'GPU 0 RTX 3090' in content
    m.check_boot_notification()          # service restart, same boot
    assert len(sent) == 1
    monkeypatch.setattr(monitor_mod, '_read_boot_id', lambda: 'boot-B')
    m.check_boot_notification()          # next boot
    assert len(sent) == 2


def test_boot_reminder_skipped_when_machine_was_already_up(mon, monkeypatch):
    m, sent = mon
    monkeypatch.setattr(monitor_mod, '_read_boot_id', lambda: 'boot-A')
    monkeypatch.setattr(monitor_mod, '_uptime_seconds', lambda: 3 * 3600.0)
    m.check_boot_notification()          # first install on a machine up for hours
    assert sent == []
    # A later boot is still reported: the reminder has no off switch.
    save_config_file(str(Path(m.script_dir) / 'config.json'), {'boot_notify_enabled': False})
    m.load_config()
    monkeypatch.setattr(monitor_mod, '_read_boot_id', lambda: 'boot-B')
    monkeypatch.setattr(monitor_mod, '_uptime_seconds', lambda: 60.0)
    m.check_boot_notification()
    assert len(sent) == 1


def test_boot_send_retries_until_a_channel_succeeds(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {})
    m = Monitor(str(tmp_path))
    m.load_config()
    calls = []
    outcomes = [[{'send_success': False}], [{'send_success': False}], [{'send_success': True}]]
    monkeypatch.setattr(notifier, 'send_all', lambda *a, **k: calls.append(1) or outcomes[len(calls) - 1])
    monkeypatch.setattr(monitor_mod.time, 'sleep', lambda s: None)
    recorded = []
    monkeypatch.setattr(monitor_mod, 'record_notification_event', lambda *a, **k: recorded.append(k))
    m._send_boot_notification({}, 'T', 'C')
    assert len(calls) == 3
    assert recorded[0]['event_type'] == 'boot' and recorded[0]['deliveries'] == [{'send_success': True}]


# ── Autostart ────────────────────────────────────────────────────────────

@pytest.fixture
def auth_client(tmp_path, monkeypatch):
    from werkzeug.security import generate_password_hash
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'password_hash': generate_password_hash('pass')})
    app = webui.create_app(script_dir=str(tmp_path), start_background=False)
    app.config.update(TESTING=True, SECRET_KEY='test')
    client = app.test_client()
    client.post('/api/auth/login', json={'password': 'pass'})

    state = {'enabled': True, 'linger': 'yes', 'calls': []}

    def fake_systemctl(args, timeout=10):
        state['calls'].append(args)
        if args[0] == 'is-enabled':
            return (0 if state['enabled'] else 1), ('enabled' if state['enabled'] else 'disabled')
        state['enabled'] = args[0] == 'enable'
        return 0, ''

    monkeypatch.setattr(webui.shutil, 'which', lambda name: f'/usr/bin/{name}')
    monkeypatch.setattr(webui, '_run_user_systemctl', fake_systemctl)
    monkeypatch.setattr(webui.subprocess, 'run',
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=state['linger'] + '\n', stderr=''))
    return client, state


def test_autostart_status_and_toggle(auth_client):
    client, state = auth_client
    d = client.get('/api/autostart').get_json()
    assert d['supported'] and d['enabled'] and d['linger'] and d['target'] == 'vioran-controller.target'

    d = client.post('/api/autostart', json={'enabled': False}).get_json()
    assert not d['enabled'] and state['calls'][-2] == ['disable', 'vioran-controller.target']
    assert '不受影响' in d['message']

    state['linger'] = 'no'
    d = client.post('/api/autostart', json={'enabled': True}).get_json()
    assert d['enabled'] and d['warning'] and 'enable-linger' in d['warning']
    assert client.post('/api/autostart', json={'enabled': 'yes'}).status_code == 400


def test_autostart_unsupported_without_units(auth_client, monkeypatch):
    client, _ = auth_client
    monkeypatch.setattr(webui, '_run_user_systemctl', lambda args, timeout=10: (1, 'not-found'))
    d = client.get('/api/autostart').get_json()
    assert not d['supported'] and 'manage.sh' in d['message']
    assert client.post('/api/autostart', json={'enabled': True}).status_code == 409


def test_boot_reminder_has_no_setting():
    html = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')
    assert 'boot_notify_enabled' not in html and '开机提醒</div>' not in html
    assert 'boot_notify_enabled' not in (ROOT_DIR / 'vioran' / 'webui.py').read_text(encoding='utf-8')


def test_autostart_is_reachable_through_the_controller_proxy():
    assert 'autostart' in webui._AGENT_PROXY_STATIC_PATHS['GET']
    assert 'autostart' in webui._AGENT_PROXY_STATIC_PATHS['POST']
    html = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')
    assert "'/api/notify/test', '/api/autostart'" in html


def test_silent_stop_context_skips_exit_notification(tmp_path, monkeypatch):
    import json, os
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {})
    m = Monitor(str(tmp_path))
    m.load_config()
    sent = []
    monkeypatch.setattr(m, 'send_notification', lambda *a, **k: sent.append(a))
    monkeypatch.setattr(m, '_drain_notifications', lambda *a, **k: True)
    with open(m.stop_context_file, 'w') as f:
        json.dump({'pid': os.getpid(), 'source': 'deploy', 'silent': True}, f)
    m._exit_reason = 'signal'
    m._on_exit()
    assert sent == []

    m2 = Monitor(str(tmp_path))
    m2.load_config()
    monkeypatch.setattr(m2, 'send_notification', lambda *a, **k: sent.append(a))
    monkeypatch.setattr(m2, '_drain_notifications', lambda *a, **k: True)
    m2._exit_reason = 'signal'
    m2._on_exit()
    assert len(sent) == 1
