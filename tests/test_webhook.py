import base64
import hashlib
import hmac
import json
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import notifier  # noqa: E402
from vioran.storage import load_config_file, save_config_file  # noqa: E402
from vioran.webui import _redact_notification_secrets, create_app  # noqa: E402


@pytest.fixture
def hook_server():
    """Local HTTP server that records requests and replies with a set body."""
    received = []
    reply = {'status': 200, 'body': b'{}'}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get('Content-Length', 0))
            received.append({'path': self.path, 'body': json.loads(self.rfile.read(length))})
            self.send_response(reply['status'])
            self.end_headers()
            self.wfile.write(reply['body'])

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_port}', received, reply
    server.shutdown()


def test_payload_shapes():
    _, body = notifier._webhook_request('feishu', 'u', '', 'T', '## T — host\n\n- PID: `1`\n\n### 错误\nboom', 'warn')
    card = body['card']
    assert body['msg_type'] == 'interactive'
    assert card['header'] == {'title': {'tag': 'plain_text', 'content': 'T'}, 'template': 'red'}
    assert card['elements'] == [{'tag': 'markdown', 'content': '- PID: `1`\n\n**错误**\nboom'}]
    _, body = notifier._webhook_request('feishu', 'u', '', 'T', 'plain', 'boot')
    assert body['card']['header']['template'] == 'green'
    assert body['card']['elements'][0]['content'] == 'plain'
    _, body = notifier._webhook_request('dingtalk', 'u', '', 'T', 'C', 'warn')
    assert body['msgtype'] == 'markdown' and body['markdown']['title'] == 'T'
    _, body = notifier._webhook_request('wecom', 'u', '', 'T', 'x' * 9000, 'warn')
    assert len(body['markdown']['content'].encode()) <= 4000
    _, body = notifier._webhook_request('discord', 'u', '', 'T', 'x' * 5000, 'warn')
    assert len(body['content']) == 2000
    _, body = notifier._webhook_request('slack', 'u', '', 'T', 'C', 'warn')
    assert body == {'text': '*T*\nC'}
    _, body = notifier._webhook_request('slack', 'u', '', 'T', '## Head\n**b** x', 'warn')
    assert body == {'text': '*T*\n*Head*\n*b* x'}
    _, body = notifier._webhook_request('json', 'u', '', 'T', 'C', 'warn')
    assert body['title'] == 'T' and body['content'] == 'C' and body['event_type'] == 'warn' and body['time']


def test_feishu_and_dingtalk_signatures():
    _, body = notifier._webhook_request('feishu', 'u', 'sec', 'T', 'C', 'info')
    expected = hmac.new(f'{body["timestamp"]}\nsec'.encode(), b'', hashlib.sha256).digest()
    assert body['sign'] == base64.b64encode(expected).decode()

    url, _ = notifier._webhook_request('dingtalk', 'https://x/robot/send?access_token=t', 'SEC1', 'T', 'C', 'info')
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    ts = query['timestamp'][0]
    expected = hmac.new(b'SEC1', f'{ts}\nSEC1'.encode(), hashlib.sha256).digest()
    assert query['sign'][0] == base64.b64encode(expected).decode()
    assert query['access_token'] == ['t']


def test_hint_never_shows_the_token():
    hint = notifier._webhook_hint('https://oapi.dingtalk.com/robot/send?access_token=SECRET123', 'dingtalk')
    assert hint == 'Webhook · 钉钉 · oapi.dingtalk.com'
    assert 'SECRET' not in notifier._webhook_hint('https://hooks.slack.com/services/SECRET/ABC', 'slack')


def test_send_all_posts_to_webhook_and_checks_body_errors(hook_server):
    base, received, reply = hook_server
    cfg = {'webhook_configs': [{'url': f'{base}/generic', 'format': 'json'}]}
    assert notifier.has_any_channel(cfg)
    [result] = notifier.send_all(cfg, '标题', '正文', event_type='warn')
    assert result['send_success'] and result['channel'] == 'webhook'
    assert received[-1] == {'path': '/generic', 'body': {**received[-1]['body'], 'title': '标题', 'content': '正文'}}

    # Feishu reports failures with HTTP 200 and a non-zero code.
    reply['body'] = b'{"code": 19001, "msg": "param invalid"}'
    [result] = notifier.send_all({'webhook_configs': [{'url': base, 'format': 'feishu'}]}, 'T', 'C')
    assert not result['send_success'] and result['http_status'] == 200
    reply['body'] = b'{"errcode": 0, "errmsg": "ok"}'
    [result] = notifier.send_all({'webhook_configs': [{'url': base, 'format': 'wecom'}]}, 'T', 'C')
    assert result['send_success']

    reply['status'] = 500
    [result] = notifier.send_all({'webhook_configs': [{'url': base, 'format': 'slack'}]}, 'T', 'C')
    assert not result['send_success'] and result['http_status'] == 500


def test_effective_config_and_public_summary_keep_webhooks_private():
    cfg = {'webhook_configs': [{'url': 'https://h/x?key=SECRET', 'format': 'wecom'}]}
    assert notifier.effective_channel_config(cfg)['webhook_configs'] == cfg['webhook_configs']
    public = notifier.public_channel_summary(cfg, environ={})
    assert public['effective_webhook_count'] == 1
    assert 'SECRET' not in json.dumps(public)
    redacted = _redact_notification_secrets({'webhook_configs': cfg['webhook_configs'], 'x': 1})
    assert 'webhook_configs' not in redacted and redacted['x'] == 1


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


def test_settings_api_validates_and_saves_webhooks(auth_client):
    client, tmp_path = auth_client
    bad = client.post('/api/settings', json={'webhook_configs': [{'url': 'ftp://x', 'format': 'json'}]})
    assert bad.status_code == 400
    bad = client.post('/api/settings', json={'webhook_configs': [{'url': 'https://x', 'format': 'telegram'}]})
    assert bad.status_code == 400

    ok = client.post('/api/settings', json={'webhook_configs': [
        {'url': ' https://open.feishu.cn/open-apis/bot/v2/hook/abc ', 'format': 'feishu', 'secret': 's1'},
        {'url': 'https://example.com/hook', 'format': 'json', 'secret': ''},
    ]})
    assert ok.status_code in (200, 202)  # 202: saved, monitor not running
    saved = load_config_file(str(tmp_path / 'config.json'))['webhook_configs']
    assert saved == [
        {'url': 'https://open.feishu.cn/open-apis/bot/v2/hook/abc', 'format': 'feishu', 'secret': 's1'},
        {'url': 'https://example.com/hook', 'format': 'json'},
    ]
    assert client.get('/api/config').get_json()['webhook_configs'] == saved


def test_settings_page_has_unified_channel_editor():
    html = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')
    assert 'v-for="ch in notifyChannelDefs"' in html
    for channel in ("id: 'serverchan'", "id: 'bark'", "id: 'webhook'"):
        assert channel in html
    assert 'v-model="channelEnabled[ch.id]"' in html and 'v-model="e.enabled"' in html
    assert 'v-model="e.note"' in html
    assert 'webhookKind(e.url)' in html and 'options: this.webhookFormats' not in html
    assert 'notify_channels_enabled' in html
    assert "env.effective_webhook_count" in html
