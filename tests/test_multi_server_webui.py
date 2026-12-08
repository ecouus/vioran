import json
import shutil
from pathlib import Path

import httpx
import pytest
from werkzeug.security import generate_password_hash

from vioran.controller import AgentRequestError
from vioran.storage import default_config, load_config_file, save_config_file
from vioran.webui import create_app


ROOT_DIR = Path(__file__).resolve().parent.parent


@pytest.fixture
def controller_dir(tmp_path):
    cfg = default_config()
    cfg.update({
        'node_role': 'controller',
        'password_hash': generate_password_hash('pass'),
        'secret_key': 'controller-test-secret',
        'agent_token': 'local-agent-secret',
        'display_hostname': 'controller-a',
    })
    save_config_file(str(tmp_path / 'config.json'), cfg)
    (tmp_path / 'runtime').mkdir()
    shutil.copyfile(ROOT_DIR / 'vioran' / 'webui.html', tmp_path / 'webui.html')
    return tmp_path


@pytest.fixture
def controller_app(controller_dir):
    app = create_app(script_dir=str(controller_dir), start_background=False)
    app.config.update(TESTING=True, SECRET_KEY='test-secret')
    return app


@pytest.fixture
def controller_client(controller_app):
    client = controller_app.test_client()
    response = client.post('/api/auth/login', json={'password': 'pass'})
    assert response.status_code == 200
    return client


def test_server_routes_require_webui_login(controller_app):
    client = controller_app.test_client()
    assert client.get('/api/servers').status_code == 401
    assert client.post('/api/servers/srv_b/test').status_code == 401
    assert client.get('/api/servers/srv_b/state').status_code == 401


def test_controller_local_node_is_served_without_agent_api(
        controller_app, controller_client, controller_dir):
    registry = controller_app.extensions['controller_registry']
    calls = []
    registry.request = lambda *args, **kwargs: calls.append((args, kwargs))

    listed = controller_client.get('/api/servers').get_json()
    local = next(server for server in listed if server['server_id'] == 'local')
    state_response = controller_client.get('/api/servers/local/state', follow_redirects=True)
    settings_response = controller_client.post(
        '/api/servers/local/settings',
        json={'check_interval': 31},
        follow_redirects=True,
    )
    test_response = controller_client.post('/api/servers/local/test')

    assert local['local'] is True
    assert local['online'] is True
    assert local['state']['server_id'] == load_config_file(
        str(controller_dir / 'config.json')
    )['node_id']
    assert state_response.status_code == 200
    assert state_response.get_json()['server_id'] == local['state']['server_id']
    assert settings_response.status_code in (200, 202)
    assert load_config_file(str(controller_dir / 'config.json'))['check_interval'] == 31
    assert test_response.status_code == 200
    assert test_response.get_json()['node_role'] == 'controller'
    assert calls == []


def test_controller_local_agent_chat_and_confirmation_execute_locally(
        controller_app, controller_client, controller_dir, monkeypatch):
    cfg = load_config_file(str(controller_dir / 'config.json'))
    cfg.update(agent_enabled=True, llm_api_key='test-key')
    save_config_file(str(controller_dir / 'config.json'), cfg)
    created = []

    class FakeRunner:
        def __init__(self, *_args, **kwargs):
            created.append(kwargs)

        def chat(self, _session_id, _message):
            return {'ok': True, 'reply': 'local'}

        def confirm(self, _session_id, _approved, _rejected, execute):
            return execute({'server_id': 'local', 'action': 'local-test-action'})

    monkeypatch.setattr('vioran.webui.AgentRunner', FakeRunner)
    registry = controller_app.extensions['controller_registry']
    registry.request = lambda *_args, **_kwargs: pytest.fail('local Agent must not use HTTP')

    chat = controller_client.post('/api/agent/chat', json={
        'session_id': 'session-1', 'server_id': 'local', 'message': 'hello',
    })
    confirm = controller_client.post('/api/agent/confirm', json={
        'session_id': 'session-1', 'server_id': 'local',
        'approved': [], 'rejected': [],
    })

    assert chat.status_code == 200
    assert chat.get_json()['reply'] == 'local'
    assert 'tool_executor' not in created[0]
    assert confirm.status_code == 200
    assert '未知动作类型' in confirm.get_json()['message']


def test_server_crud_routes_persist_secret_without_returning_it(
        controller_client, controller_dir):
    response = controller_client.post('/api/servers', json={
        'name': 'GPU-B',
        'url': 'http://100.64.0.2:6780/',
        'token': 'pairing-secret-b',
    })

    assert response.status_code == 201
    added = response.get_json()['server']
    server_id = added['server_id']
    assert 'token' not in added
    persisted = load_config_file(str(controller_dir / 'config.json'))
    assert persisted['controller_servers'][0]['token'] == 'pairing-secret-b'

    listed = controller_client.get('/api/servers').get_json()
    remote = next(server for server in listed if server['server_id'] == server_id)
    assert remote['name'] == 'GPU-B'
    assert 'token' not in remote

    response = controller_client.put(
        f'/api/servers/{server_id}', json={'name': 'GPU-B-renamed', 'enabled': False}
    )
    assert response.status_code == 200
    assert response.get_json()['server']['name'] == 'GPU-B-renamed'
    persisted = load_config_file(str(controller_dir / 'config.json'))
    assert persisted['controller_servers'][0]['token'] == 'pairing-secret-b'

    response = controller_client.delete(f'/api/servers/{server_id}')
    assert response.status_code == 200
    listed_ids = {server['server_id'] for server in controller_client.get('/api/servers').get_json()}
    assert listed_ids == {'local'}


def test_local_server_name_can_be_changed_without_exposing_agent_token(
        controller_client, controller_dir):
    response = controller_client.put('/api/servers/local', json={'name': '训练主机 A'})

    assert response.status_code == 200
    server = response.get_json()['server']
    assert server['server_id'] == 'local'
    assert server['name'] == '训练主机 A'
    assert 'token' not in server
    cfg = load_config_file(str(controller_dir / 'config.json'))
    assert cfg['display_hostname'] == '训练主机 A'
    assert cfg['agent_token'] == 'local-agent-secret'
    listed = controller_client.get('/api/servers').get_json()
    assert next(item for item in listed if item['server_id'] == 'local')['name'] == '训练主机 A'


@pytest.mark.parametrize('name', ['', '   ', 'bad\nname', 'bad\x00name', 'x' * 81])
def test_server_name_validation_rejects_invalid_local_and_remote_names(
        controller_client, name):
    local = controller_client.put('/api/servers/local', json={'name': name})
    remote = controller_client.post('/api/servers', json={
        'name': name,
        'url': 'http://100.64.0.20:6780',
        'token': 'secret-token',
    })

    assert local.status_code == 400
    assert remote.status_code == 400


def test_local_server_update_rejects_fields_other_than_name(
        controller_client, controller_dir):
    response = controller_client.put('/api/servers/local', json={
        'name': 'renamed', 'token': 'replacement',
    })

    assert response.status_code == 400
    cfg = load_config_file(str(controller_dir / 'config.json'))
    assert cfg['display_hostname'] == 'controller-a'
    assert cfg['agent_token'] == 'local-agent-secret'


def test_scoped_proxy_forwards_to_exact_server_and_adds_target_metadata(
        controller_app, controller_client):
    registry = controller_app.extensions['controller_registry']
    server = registry.add_server({
        'name': 'GPU-C',
        'url': 'http://100.64.0.3:6780',
        'token': 'token-c',
    })
    calls = []

    def fake_request(server_id, method, path, **kwargs):
        calls.append((server_id, method, path, kwargs))
        return httpx.Response(200, json={'ok': True, 'watch_pids': []})

    registry.request = fake_request
    response = controller_client.post(
        f"/api/servers/{server['server_id']}/pids/add?source=ui",
        json={'pid': 4321, 'note': 'remote job'},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload['controller_server_id'] == server['server_id']
    assert payload['controller_server_name'] == 'GPU-C'
    assert calls == [(
        server['server_id'],
        'POST',
        'pids/add',
        {
            'json_body': {'pid': 4321, 'note': 'remote job'},
            'params': [('source', 'ui')],
            'content': None,
            'headers': {},
        },
    )]


def test_remote_write_does_not_mutate_controller_local_monitor_files(
        controller_app, controller_client, controller_dir):
    registry = controller_app.extensions['controller_registry']
    server = registry.add_server({
        'name': 'GPU-D',
        'url': 'http://100.64.0.4:6780',
        'token': 'token-d',
    })
    registry.request = lambda *_args, **_kwargs: httpx.Response(
        200, json={'ok': True, 'runtime_applied': True}
    )

    response = controller_client.post(
        f"/api/servers/{server['server_id']}/pids/add", json={'pid': 9876}
    )

    assert response.status_code == 200
    assert not (controller_dir / 'runtime' / 'watch_pids.queue').exists()
    cfg = load_config_file(str(controller_dir / 'config.json'))
    assert cfg['watch_pids'] == []


def test_scoped_proxy_maps_offline_agent_error_to_gateway_status(
        controller_app, controller_client):
    registry = controller_app.extensions['controller_registry']
    server = registry.add_server({
        'name': 'Offline',
        'url': 'http://100.64.0.5:6780',
        'token': 'offline-token',
    })

    def fail(*_args, **_kwargs):
        raise AgentRequestError('无法连接 Agent', status_code=502)

    registry.request = fail
    response = controller_client.post(
        f"/api/servers/{server['server_id']}/settings", json={'check_interval': 30}
    )

    assert response.status_code == 502
    assert response.get_json() == {'error': '无法连接 Agent'}


def test_server_connection_test_reports_compatibility_and_offline_status(
        controller_app, controller_client):
    registry = controller_app.extensions['controller_registry']
    server = registry.add_server({
        'name': 'GPU-E',
        'url': 'http://100.64.0.6:6780',
        'token': 'token-e',
    })
    calls = []

    def compatible(server_id):
        calls.append(server_id)
        return {
            'ok': True,
            'compatible': True,
            'protocol_version': 1,
            'agent_version': '1.0',
            'latency_ms': 12,
        }

    registry.test_server = compatible
    response = controller_client.post(f"/api/servers/{server['server_id']}/test")
    assert response.status_code == 200
    assert response.get_json()['compatible'] is True
    assert calls == [server['server_id']]

    registry.test_server = lambda _server_id: {
        'ok': True, 'compatible': False, 'protocol_version': 999,
    }
    response = controller_client.post(f"/api/servers/{server['server_id']}/test")
    assert response.status_code == 409
    assert response.get_json()['compatible'] is False

    def offline(_server_id):
        raise AgentRequestError('Agent 请求超时', status_code=504)

    registry.test_server = offline
    response = controller_client.post(f"/api/servers/{server['server_id']}/test")
    assert response.status_code == 504
    assert response.get_json() == {'error': 'Agent 请求超时'}


def test_server_refresh_runs_controller_poll(controller_app, controller_client):
    registry = controller_app.extensions['controller_registry']
    called = []
    registry.poll_once = lambda: called.append(True) or []

    response = controller_client.post('/api/servers/refresh')

    assert response.status_code == 200
    assert called == [True]


def test_scoped_proxy_does_not_turn_bad_agent_token_into_webui_401(
        controller_app, controller_client):
    registry = controller_app.extensions['controller_registry']
    server = registry.add_server({
        'name': 'Bad token',
        'url': 'http://100.64.0.8:6780',
        'token': 'wrong-token',
    })
    registry.request = lambda *_args, **_kwargs: httpx.Response(
        401, json={'error': 'unauthorized'}
    )

    response = controller_client.get(f"/api/servers/{server['server_id']}/state")

    assert response.status_code == 502
    assert response.get_json()['error'] == 'Agent 配对令牌无效'


def test_agent_node_rejects_controller_routes(tmp_path):
    cfg = default_config()
    cfg.update({
        'node_role': 'agent',
        'password_hash': generate_password_hash('pass'),
        'secret_key': 'agent-test-secret',
        'agent_token': 'agent-secret',
    })
    save_config_file(str(tmp_path / 'config.json'), cfg)
    (tmp_path / 'runtime').mkdir()
    shutil.copyfile(ROOT_DIR / 'vioran' / 'webui.html', tmp_path / 'webui.html')
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config.update(TESTING=True, SECRET_KEY='test-secret')
    client = app.test_client()
    client.post('/api/auth/login', json={'password': 'pass'})

    response = client.get('/api/servers')

    assert response.status_code == 409
    assert '不是主控端' in response.get_json()['error']
