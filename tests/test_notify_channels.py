import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import notifier  # noqa: E402
from vioran.storage import load_config_file, save_config_file  # noqa: E402
from vioran.webui import create_app  # noqa: E402


def test_old_and_new_entry_formats_both_read():
    cfg = {
        'sendkey': 'SCTlegacy',
        'serverchan_keys': ['SCTplain', {'key': 'SCTnoted', 'note': '手机'}, {'key': 'SCToff', 'enabled': False}],
        'bark_configs': [{'url': 'https://api.day.app', 'key': 'k1'}],
    }
    entries = notifier.serverchan_entries(cfg)
    assert [e['key'] for e in entries] == ['SCTlegacy', 'SCTplain', 'SCTnoted', 'SCToff']
    assert entries[2]['note'] == '手机' and not entries[3]['enabled']
    assert notifier.bark_entries(cfg) == [{'url': 'https://api.day.app', 'key': 'k1', 'note': '', 'enabled': True}]
    assert [e['key'] for e in notifier._serverchan_keys(cfg)] == ['SCTlegacy', 'SCTplain', 'SCTnoted']


def test_disabled_entries_and_channels_are_not_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(notifier, '_send_serverchan',
                        lambda key, t, c, note='': sent.append(('sc', key, note)) or {'send_success': True})
    monkeypatch.setattr(notifier, '_send_bark',
                        lambda url, key, t, c, note='': sent.append(('bark', key, note)) or {'send_success': True})
    monkeypatch.setattr(notifier, '_send_webhook',
                        lambda item, t, c, ev: sent.append(('hook', item['url'], item['note'])) or {'send_success': True})
    cfg = {
        'serverchan_keys': [{'key': 'SCTa', 'note': '我'}, {'key': 'SCTb', 'enabled': False}],
        'bark_configs': [{'url': 'https://b', 'key': 'k'}],
        'webhook_configs': [{'url': 'https://h', 'format': 'json', 'note': '群'}],
        'notify_channels_enabled': {'bark': False},
    }
    notifier.send_all(cfg, 'T', 'C')
    assert sent == [('sc', 'SCTa', '我'), ('hook', 'https://h', '群')]

    assert not notifier.has_any_channel({**cfg, 'notify_channels_enabled': {
        'serverchan': False, 'bark': False, 'webhook': False}})
    summary = notifier.channel_summary(cfg, environ={})
    assert (summary['effective_serverchan_count'], summary['effective_bark_count'],
            summary['effective_webhook_count']) == (1, 0, 1)


def test_note_shows_in_delivery_hint():
    assert notifier._with_note('Bark', '我的手机', 'api.day.app · ***key') == 'Bark · 我的手机 · api.day.app · ***key'
    assert notifier._with_note('Bark', '', 'api.day.app') == 'Bark · api.day.app'
    assert notifier._webhook_hint('https://h.example/x?t=SECRET', 'feishu', '实验室群') == 'Webhook · 飞书 · 实验室群 · h.example'


@pytest.fixture
def auth_client(tmp_path):
    from werkzeug.security import generate_password_hash
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {'password_hash': generate_password_hash('pass')})
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config.update(TESTING=True, SECRET_KEY='test')
    client = app.test_client()
    client.post('/api/auth/login', json={'password': 'pass'})
    return client, tmp_path


def test_settings_api_saves_notes_switches_compactly(auth_client):
    client, tmp_path = auth_client
    r = client.post('/api/settings', json={
        'serverchan_keys': [{'key': 'SCTa', 'note': '', 'enabled': True},
                            {'key': 'SCTb', 'note': ' 手机 ', 'enabled': False}],
        'bark_configs': [{'url': 'https://api.day.app', 'key': 'k', 'note': 'iPad', 'enabled': True}],
        'webhook_configs': [{'url': 'https://h', 'format': 'slack', 'note': '', 'enabled': False}],
        'notify_channels_enabled': {'serverchan': True, 'bark': False, 'webhook': True},
    })
    assert r.status_code in (200, 202)
    cfg = load_config_file(str(tmp_path / 'config.json'))
    # Entries without a note that are switched on stay in the old shape.
    assert cfg['serverchan_keys'] == ['SCTa', {'key': 'SCTb', 'note': '手机', 'enabled': False}]
    assert cfg['bark_configs'] == [{'url': 'https://api.day.app', 'key': 'k', 'note': 'iPad'}]
    assert cfg['webhook_configs'] == [{'url': 'https://h', 'format': 'slack', 'enabled': False}]
    assert cfg['notify_channels_enabled'] == {'serverchan': True, 'bark': False, 'webhook': True}


@pytest.mark.parametrize('payload', [
    {'serverchan_keys': [{'key': 'SCTa', 'enabled': 'yes'}]},
    {'serverchan_keys': [{'key': 'SCTa', 'note': 'x' * 65}]},
    {'bark_configs': [{'url': 'https://b', 'key': ''}]},
    {'notify_channels_enabled': {'email': True}},
    {'notify_channels_enabled': {'bark': 1}},
])
def test_settings_api_rejects_bad_channel_data(auth_client, payload):
    client, _ = auth_client
    assert client.post('/api/settings', json=payload).status_code == 400
