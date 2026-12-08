import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import httpx

from vioran import controller
from vioran import notifier
from vioran.agent.runner import AgentRunner
from vioran.controller import AgentClient, ControllerRegistry
from vioran.database import connect_database
from vioran.event_store import (
    clear_events, list_notification_entries, prune_events,
    record_notification_event,
)

HTML = (Path(__file__).resolve().parents[1] / 'vioran' / 'webui.html').read_text(encoding='utf-8')


# 1. Server Chan via urllib
def test_serverchan_uses_urllib_not_subprocess(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen.update(url=req.full_url, body=req.data, headers=dict(req.header_items()),
                    method=req.get_method(), timeout=timeout)
        return Resp()

    def boom(*a, **k):
        raise AssertionError('subprocess must not be used')

    monkeypatch.setattr(notifier.urllib.request, 'urlopen', fake_urlopen)
    monkeypatch.setattr(subprocess, 'run', boom)
    monkeypatch.setattr(subprocess, 'Popen', boom)
    r = notifier._send_serverchan('SCTkey', 'T 标题', 'a&b')
    assert seen['url'] == 'https://sctapi.ftqq.com/SCTkey.send'
    assert seen['method'] == 'POST' and seen['timeout'] == 15
    assert seen['headers']['Content-type'] == 'application/x-www-form-urlencoded'
    assert b'title=T+%E6%A0%87%E9%A2%98' in seen['body'] and b'desp=a%26b' in seen['body']
    assert r['send_success'] is True and r['http_status'] == 200 and r['channel'] == 'serverchan'


def test_serverchan_error_codes(monkeypatch):
    def http_err(req, timeout=None):
        raise HTTPError(req.full_url, 403, 'no', {}, None)

    monkeypatch.setattr(notifier.urllib.request, 'urlopen', http_err)
    r = notifier._send_serverchan('k', 't', 'c')
    assert (r['send_success'], r['http_status']) == (False, 403)

    def other(req, timeout=None):
        raise OSError('down')

    monkeypatch.setattr(notifier.urllib.request, 'urlopen', other)
    r = notifier._send_serverchan('k', 't', 'c')
    assert (r['send_success'], r['http_status']) == (False, 0)


# 2. events without deliveries, prune
def _rec(tmp_path, when, deliveries=()):
    return record_notification_event(
        str(tmp_path), occurred_at=when, event_type='info', title='t',
        content='c', deliveries=list(deliveries))


def test_event_without_deliveries_is_listed_and_counted(tmp_path):
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    assert _rec(tmp_path, now) is not None
    _rec(tmp_path, now, [{'channel': 'bark', 'channel_hint': 'h', 'send_success': True,
                          'http_status': 200}])
    entries = list_notification_entries(str(tmp_path))
    assert len(entries) == 2
    bare = entries[1]
    assert bare['channel'] == '' and bare['channel_hint'] == '未配置通知渠道'
    assert bare['send_success'] is False and bare['http_status'] == 0
    assert len(list_notification_entries(str(tmp_path), limit=1, offset=1)) == 1
    assert clear_events(str(tmp_path)) == 2
    assert list_notification_entries(str(tmp_path)) == []


def test_prune_by_age_and_count_cascades(tmp_path):
    fmt = '%Y-%m-%d %H:%M:%S'
    old = (datetime.now() - timedelta(days=40)).strftime(fmt)
    now = datetime.now().strftime(fmt)
    d = {'channel': 'bark', 'channel_hint': 'h', 'send_success': True, 'http_status': 200}
    _rec(tmp_path, old, [d])
    for _ in range(105):
        _rec(tmp_path, now, [d])
    assert prune_events(str(tmp_path), keep_days=30, max_entries=100) == 1 + 5
    conn = connect_database(str(tmp_path))
    try:
        assert conn.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 100
        assert conn.execute('SELECT COUNT(*) FROM notification_deliveries').fetchone()[0] == 100
    finally:
        conn.close()
    assert prune_events(str(tmp_path), keep_days='bad', max_entries=-5) == 0


# 3. shared HTTP client
def test_agent_client_reuses_shared_http_client(monkeypatch):
    calls = []

    class Fake:
        def request(self, method, url, **kw):
            calls.append((method, url, kw))
            return httpx.Response(200, json={})

    fake = Fake()
    monkeypatch.setattr(controller, '_http_client', fake)
    for t in (1, 2):
        AgentClient({'url': 'http://a:1', 'token': 't'}, timeout=t).request('GET', 'health')
    assert len(calls) == 2 and [c[2]['timeout'] for c in calls] == [1, 2]
    assert controller._shared_http_client() is fake


def test_shared_client_disables_env_and_redirects(monkeypatch):
    monkeypatch.setattr(controller, '_http_client', None)
    client = controller._shared_http_client()
    try:
        assert client.follow_redirects is False
        assert client._trust_env is False
        assert controller._shared_http_client() is client
    finally:
        client.close()
        monkeypatch.setattr(controller, '_http_client', None)


def test_poll_once_loads_config_at_most_twice(tmp_path):
    from vioran.storage import default_config, save_config_file
    cfg = default_config()
    cfg['node_role'] = 'controller'
    cfg['controller_servers'] = [
        {'server_id': f's{i}', 'name': f's{i}', 'url': f'http://100.64.0.{i}:6780',
         'token': 'x', 'enabled': False} for i in range(1, 4)]
    save_config_file(str(tmp_path / 'config.json'), cfg)
    reg = ControllerRegistry(str(tmp_path))
    loads = []
    orig = reg._config
    reg._config = lambda: loads.append(1) or orig()
    reg.poll_once()
    assert len(loads) <= 2


# 4. runner robustness
def _runner(store=None, **kw):
    return AgentRunner({}, '.', store or SimpleNamespace(), **kw)


def test_call_tool_handles_bad_args_and_exceptions():
    def boom(name, args):
        raise TypeError('unexpected kwarg')

    r = _runner(tool_executor=boom)
    out = json.loads(r._call_tool('gpu_state', ['x'], [], [0]))
    assert out['ok'] is False
    out = json.loads(r._call_tool('gpu_state', {'a': 1}, [], [0]))
    assert out['ok'] is False and 'unexpected kwarg' in out['error']


def test_chat_malformed_llm_response_returns_error(monkeypatch):
    store = SimpleNamespace(
        get=lambda sid: SimpleNamespace(messages=[], pending_actions=[]),
        touch=lambda s: None)
    resp = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {'choices': []})
    monkeypatch.setattr('vioran.agent.runner.httpx.post', lambda *a, **k: resp)
    assert _runner(store).chat('s', 'hi')['ok'] is False


def test_confirm_survives_executor_exception():
    session = SimpleNamespace(pending_actions=[{'id': 'a'}, {'id': 'b'}])
    store = SimpleNamespace(get=lambda sid: session, touch=lambda s: None)

    def exec_fn(action):
        if action['id'] == 'a':
            raise RuntimeError('bad')
        return {'ok': True, 'message': 'done'}

    out = _runner(store).confirm('s', ['a', 'b'], [], exec_fn)
    assert out['executed'][0]['ok'] is False and 'bad' in out['executed'][0]['message']
    assert out['executed'][1]['ok'] is True
    assert session.pending_actions == []


# 5. frontend source checks
def test_pending_release_command_is_shown_in_full():
    assert '.slice(0, 120)' not in HTML
    assert 'white-space:pre-wrap;word-break:break-all' in HTML


def test_state_refresh_pauses_when_hidden():
    assert "document.addEventListener('visibilitychange', this.handleStateVisibilityChange)" in HTML
    assert "document.removeEventListener('visibilitychange', this.handleStateVisibilityChange)" in HTML
    assert 'document.hidden' in HTML


def test_running_release_command_can_be_cancelled():
    assert 'cancelReleaseCommand(row.cmd.id)' in HTML
    assert '/api/release-commands/cancel' in HTML
    assert 'SIGTERM' in HTML
    assert 'cmd?.cancelled === true' in HTML and "'已终止'" in HTML


def test_settings_use_event_retention_inputs():
    assert 'cfgLogMb' not in HTML and 'cfgLogKeep' not in HTML
    assert 'event_retention_days' in HTML and 'event_retention_max_entries' in HTML
    assert '事件保留天数' in HTML and '事件最多保留条数' in HTML
    assert '3650' in HTML and '1000000' in HTML
