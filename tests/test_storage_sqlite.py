import json
import os
from concurrent.futures import ThreadPoolExecutor

from werkzeug.security import check_password_hash

from vioran.config_bootstrap import ensure_config
from vioran.database import SCHEMA_VERSION, connect_database, database_path, ensure_schema
from vioran.storage import DEFAULT_CONFIG, load_config_file, mutate_config_file, save_config_file


def test_first_load_initializes_defaults_and_ignores_legacy_json(tmp_path):
    path = tmp_path / 'config.json'
    legacy = {'node_role': 'controller', 'legacy_only': True}
    path.write_text(json.dumps(legacy), encoding='utf-8')

    cfg = load_config_file(str(path))
    assert cfg == DEFAULT_CONFIG
    assert 'legacy_only' not in cfg
    assert json.loads(path.read_text()) == legacy
    assert os.path.exists(database_path(str(path)))
    conn = connect_database(str(path))
    try:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert conn.execute('SELECT value_json FROM settings WHERE key = ?', (
            'node_role',
        )).fetchone()[0] == '"controller"'
        assert [row[0] for row in conn.execute(
            'SELECT version FROM schema_migrations ORDER BY version'
        )] == list(range(1, SCHEMA_VERSION + 1))
    finally:
        conn.close()


def test_save_uses_only_sqlite_and_does_not_create_config_json(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {'answer': 42, 'release_commands': []})

    assert not path.exists()
    assert load_config_file(str(path))['answer'] == 42


def test_legacy_standalone_role_is_persistently_normalized_to_controller(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {'node_role': 'controller'})
    conn = connect_database(str(path))
    try:
        conn.execute(
            'UPDATE settings SET value_json = ? WHERE key = ?',
            ('"standalone"', 'node_role'),
        )
    finally:
        conn.close()

    assert load_config_file(str(path))['node_role'] == 'controller'
    conn = connect_database(str(path))
    try:
        assert conn.execute(
            'SELECT value_json FROM settings WHERE key = ?', ('node_role',)
        ).fetchone()[0] == '"controller"'
    finally:
        conn.close()


def test_external_config_json_edit_never_overwrites_sqlite(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {'answer': 1})
    path.write_text(json.dumps({'answer': 2, 'manually_added': True}), encoding='utf-8')

    assert load_config_file(str(path)) == {
        'answer': 1,
        'release_commands': [],
        'watch_pids': [],
        'controller_servers': [],
    }


def test_concurrent_mutations_are_not_lost(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {'counter': 0})

    def increment(_):
        mutate_config_file(str(path), lambda cfg: cfg.__setitem__('counter', cfg['counter'] + 1))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(increment, range(40)))

    assert load_config_file(str(path))['counter'] == 40
    assert not path.exists()


def test_ensure_config_generates_credentials_in_database_only(tmp_path):
    first, generated_password = ensure_config(str(tmp_path), initial_password='test-pass')
    second, second_generated_password = ensure_config(str(tmp_path))

    assert generated_password == 'test-pass'
    assert second_generated_password is None
    assert check_password_hash(first['password_hash'], 'test-pass')
    assert second['password_hash'] == first['password_hash']
    assert second['secret_key'] == first['secret_key']
    assert second['agent_token'] == first['agent_token']
    assert second['node_id'] == first['node_id']
    assert not (tmp_path / 'config.json').exists()
    assert os.path.exists(database_path(str(tmp_path)))


def test_database_path_honors_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv('VIORAN_DB_PATH', 'runtime/custom.db')
    assert database_path(str(tmp_path)) == str(tmp_path / 'runtime' / 'custom.db')


def test_database_path_accepts_an_actual_database_filename(tmp_path):
    custom = tmp_path / 'state.sqlite3'
    assert database_path(str(custom)) == str(custom)


def test_schema_check_on_initialized_database_does_not_start_transaction(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {'ready': True})
    conn = connect_database(str(path))
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        ensure_schema(conn)
    finally:
        conn.close()
    assert not any(statement.upper().startswith('BEGIN') for statement in statements)


def test_normalized_command_columns_are_authoritative(tmp_path):
    path = tmp_path / 'config.json'
    save_config_file(str(path), {
        'release_commands': [{'id': 'job', 'command': 'old', 'status': 'pending'}],
    })
    conn = connect_database(str(path))
    try:
        conn.execute(
            "UPDATE release_commands SET command='new', status='running', pid=321 WHERE id='job'"
        )
    finally:
        conn.close()
    command = load_config_file(str(path))['release_commands'][0]
    assert command == {'id': 'job', 'command': 'new', 'status': 'running', 'pid': 321}
