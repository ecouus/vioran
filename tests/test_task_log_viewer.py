import shutil
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

from vioran.release_commands import make_release_command
from vioran.storage import default_config, mutate_config_file, save_config_file
from vioran.webui import _allowed_agent_proxy_path, create_app

ROOT_DIR = Path(__file__).resolve().parent.parent
HTML = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')


@pytest.fixture
def env(tmp_path):
    task = make_release_command('echo hi', '', [0])
    task['id'] = 'vioran_abc123'
    task['status'] = 'running'
    done = make_release_command('echo done', '', [0])
    done['id'] = 'vioran_done01'
    done['status'] = 'done'
    cfg = default_config()
    cfg.update({
        'node_role': 'controller',
        'node_id': 'node_log_test',
        'password_hash': generate_password_hash('pass'),
        'secret_key': 'log-test-secret',
        'release_commands': [task, done],
    })
    save_config_file(str(tmp_path / 'config.json'), cfg)
    logs = tmp_path / 'runtime' / 'command_logs'
    logs.mkdir(parents=True)
    shutil.copyfile(ROOT_DIR / 'vioran' / 'webui.html', tmp_path / 'webui.html')
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config.update(TESTING=True)
    client = app.test_client()
    assert client.post('/api/auth/login', json={'password': 'pass'}).status_code == 200
    return client, logs, tmp_path


def test_requires_login(env):
    _client, _logs, tmp_path = env
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config.update(TESTING=True)
    assert app.test_client().get('/api/release-commands/vioran_abc123/log').status_code == 401


def test_default_returns_tail_and_incremental_offset(env):
    client, logs, _ = env
    (logs / 'vioran_abc123.log').write_bytes(b'x' * (300 * 1024) + b'END')
    r = client.get('/api/release-commands/vioran_abc123/log').get_json()
    assert r['truncated_head'] is True
    assert len(r['text']) == 256 * 1024 and r['text'].endswith('END')
    assert r['offset'] == r['size'] == 300 * 1024 + 3
    assert r['running'] is True
    with open(logs / 'vioran_abc123.log', 'ab') as f:
        f.write('更多\n'.encode())
    r2 = client.get(f"/api/release-commands/vioran_abc123/log?offset={r['offset']}").get_json()
    assert r2['text'] == '更多\n' and r2['truncated_head'] is False
    assert r2['offset'] == r2['size']


def test_offset_beyond_size_restarts_from_tail_and_negative_is_tail(env):
    client, logs, _ = env
    (logs / 'vioran_abc123.log').write_text('hello\n')
    r = client.get('/api/release-commands/vioran_abc123/log?offset=9999').get_json()
    assert r['text'] == 'hello\n' and r['offset'] == 6
    r = client.get('/api/release-commands/vioran_abc123/log?offset=-5').get_json()
    assert r['text'] == 'hello\n'
    r = client.get('/api/release-commands/vioran_abc123/log?offset=abc').get_json()
    assert r['text'] == 'hello\n'


def test_backlog_is_capped_and_marked_truncated(env):
    client, logs, _ = env
    (logs / 'vioran_abc123.log').write_bytes(b'a' * (400 * 1024))
    r = client.get('/api/release-commands/vioran_abc123/log?offset=10').get_json()
    assert r['truncated_head'] is True
    assert len(r['text']) == 256 * 1024
    assert r['offset'] == 400 * 1024


def test_partial_utf8_is_not_split(env):
    client, logs, _ = env
    data = '好'.encode()
    (logs / 'vioran_abc123.log').write_bytes(b'ab' + data[:2])
    r = client.get('/api/release-commands/vioran_abc123/log?offset=0').get_json()
    assert r['text'] == 'ab' and r['offset'] == 2
    (logs / 'vioran_abc123.log').write_bytes(b'ab' + data)
    r = client.get(f"/api/release-commands/vioran_abc123/log?offset={r['offset']}").get_json()
    assert r['text'] == '好'


def test_missing_file_and_finished_task(env):
    client, _logs, _ = env
    r = client.get('/api/release-commands/vioran_done01/log')
    assert r.status_code == 200
    assert r.get_json()['text'] == '' and r.get_json()['running'] is False


def test_unknown_and_unsafe_ids_are_404(env):
    client, _logs, tmp_path = env
    (tmp_path / 'secret.log').write_text('secret')
    for bad in ('nope', '..', '%2e%2e', 'vioran_abc123%2f..%2fsecret'):
        assert client.get(f'/api/release-commands/{bad}/log').status_code == 404


def test_log_path_ignores_task_log_file_field(env):
    client, logs, tmp_path = env
    def mutate(cfg):
        cfg['release_commands'][0]['log_file'] = str(tmp_path / 'secret.log')
    mutate_config_file(str(tmp_path / 'config.json'), mutate)
    (tmp_path / 'secret.log').write_text('secret')
    (logs / 'vioran_abc123.log').write_text('real')
    assert client.get('/api/release-commands/vioran_abc123/log').get_json()['text'] == 'real'


def test_download_streams_whole_file(env):
    client, logs, _ = env
    (logs / 'vioran_abc123.log').write_bytes(b'z' * (300 * 1024))
    r = client.get('/api/release-commands/vioran_abc123/log?download=1')
    assert r.status_code == 200
    assert len(r.data) == 300 * 1024
    assert 'attachment' in r.headers['Content-Disposition']
    assert client.get('/api/release-commands/vioran_done01/log?download=1').status_code == 404


def test_proxy_allowlist_accepts_log_path_and_rejects_traversal():
    assert _allowed_agent_proxy_path('GET', 'release-commands/vioran_abc123/log')
    assert not _allowed_agent_proxy_path('POST', 'release-commands/vioran_abc123/log')
    for bad in ('release-commands/../log', 'release-commands/../../state/log',
                'release-commands//log', 'release-commands/a/b/log',
                'release-commands/a%2f..%2fb/log', 'release-commands/.x/log/extra'):
        assert not _allowed_agent_proxy_path('GET', bad)


def test_frontend_has_log_viewer():
    for needle in ('class="log-viewer"', 'openTaskLog(', 'parseLogChunk(', 'closeTaskLog(',
                   '下载完整日志', '回到底部', '实时更新中', '任务已结束',
                   '更早的内容已省略，可下载完整日志', '/log?offset='):
        assert needle in HTML
