import copy
import json
import os
import tempfile
import uuid

from vioran.database import connect_database, database_path, json_dumps, json_loads, transaction

DEFAULT_CONFIG = {
    'node_role': 'controller',
    'node_id': '',
    'agent_host': '0.0.0.0',
    'agent_port': 6780,
    'agent_token': '',
    'controller_poll_interval': 5,
    'controller_request_timeout': 3,
    'controller_servers': [],
    'sendkey': '',
    'serverchan_keys': [],
    'bark_configs': [],
    'webhook_configs': [],
    'notify_channels_enabled': {},
    'notification_channels_source': '',
    'check_interval': 120,
    'mem_threshold_mib': 5120,
    'confirm_times': 3,
    'log_max_size_mb': 10,
    'log_archive_keep': 5,
    'event_retention_days': 30,
    'event_retention_max_entries': 5000,
    'gpu_mem_monitor_enabled': True,
    'main_pid_monitor_enabled': True,
    'release_command_enabled': True,
    'release_command_notify_enabled': True,
    'release_command_gpus': [],
    'release_command_mem_threshold_mib': 5120,
    'release_command_check_interval': 120,
    'release_command_confirm_times': 3,
    'release_command_gpu_settings': {},
    'release_command_launcher': 'detached',
    'release_command_tmux_enabled': False,
    'release_commands': [],
    'gpu_stuck_settings': {},
    'gpu_stuck_mem_threshold_mib': 1024,
    'gpu_stuck_util_max': 5,
    'gpus': [],
    'watch_pids': [],
    'webui_host': '0.0.0.0',
    'webui_port': 6777,
    'display_hostname': '',
    'agent_enabled': False,
    'llm_base_url': 'https://api.deepseek.com',
    'llm_api_key': '',
    'llm_model': 'deepseek-v4-flash',
    'llm_max_iterations': 8,
    'llm_request_timeout': 30,
    'llm_temperature': 0.2,
}


def normalize_node_role(value) -> str:
    """Collapse legacy/invalid roles into the two supported deployment modes."""
    return 'agent' if str(value or '').strip().lower() == 'agent' else 'controller'

def config_path(script_dir: str) -> str:
    """Return the SQLite settings database for a project directory."""
    return database_path(script_dir)


def runtime_dir(script_dir: str) -> str:
    return os.path.join(script_dir, 'runtime')


def runtime_path(script_dir: str, filename: str) -> str:
    return os.path.join(runtime_dir(script_dir), filename)


def runtime_glob(script_dir: str, pattern: str) -> str:
    return os.path.join(runtime_dir(script_dir), pattern)


def ensure_runtime_dir(script_dir: str):
    os.makedirs(runtime_dir(script_dir), exist_ok=True)


def load_config_file(path: str) -> dict:
    conn = connect_database(path)
    try:
        if not _has_config(conn):
            with transaction(conn):
                if not _has_config(conn):
                    _write_config(conn, default_config())
        cfg = _read_config(conn)
        if 'node_role' in cfg:
            normalized_role = normalize_node_role(cfg['node_role'])
            if cfg['node_role'] != normalized_role:
                with transaction(conn):
                    conn.execute('''
                        INSERT INTO settings(key, value_json) VALUES ('node_role', ?)
                        ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json
                    ''', (json_dumps(normalized_role),))
                cfg['node_role'] = normalized_role
        return cfg
    finally:
        conn.close()


def ensure_private_file(path: str, mode: int = 0o600):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def atomic_write_json(path: str, data, *, mode: int = 0o600):
    """Atomically replace a JSON file without sharing a fixed ``.tmp`` name."""
    directory = os.path.dirname(os.path.abspath(path)) or '.'
    fd, tmp = tempfile.mkstemp(
        prefix=f'.{os.path.basename(path)}.', suffix='.tmp', dir=directory,
    )
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        ensure_private_file(path, mode)
        try:
            directory_fd = os.open(directory, os.O_DIRECTORY)
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def mutate_config_file(path: str, mutator):
    """Run ``mutator(config)`` and persist it as one SQLite transaction."""
    conn = connect_database(path)
    try:
        with transaction(conn):
            if not _has_config(conn):
                _write_config(conn, default_config())
            cfg = _read_config(conn)
            result = mutator(cfg)
            _write_config(conn, cfg)
        return result
    finally:
        conn.close()


def save_config_file(path: str, cfg: dict):
    conn = connect_database(path)
    try:
        with transaction(conn):
            _write_config(conn, cfg)
    finally:
        conn.close()


_NORMALIZED_KEYS = {'release_commands', 'watch_pids', 'controller_servers'}


def _stable_row_id(prefix: str, position: int, item: dict) -> str:
    explicit = item.get('id') if isinstance(item, dict) else None
    if prefix == 'server' and isinstance(item, dict):
        explicit = item.get('server_id') or explicit
    if prefix == 'watch' and isinstance(item, dict):
        explicit = item.get('id') or (
            f"pid_{item.get('pid')}" if item.get('pid') is not None else None
        )
    if explicit is not None and str(explicit).strip():
        return str(explicit)
    payload = json_dumps(item)
    return f'{prefix}_{uuid.uuid5(uuid.NAMESPACE_URL, f"{position}:{payload}").hex}'


def _write_config(conn, cfg: dict) -> None:
    if not isinstance(cfg, dict):
        raise TypeError('config must be a dict')
    cfg = dict(cfg)
    if 'node_role' in cfg:
        cfg['node_role'] = normalize_node_role(cfg['node_role'])
    conn.execute('DELETE FROM settings')
    conn.executemany(
        'INSERT INTO settings(key, value_json) VALUES (?, ?)',
        [(str(key), json_dumps(value)) for key, value in cfg.items() if key not in _NORMALIZED_KEYS],
    )

    conn.execute('DELETE FROM release_commands')
    for position, raw in enumerate(cfg.get('release_commands') or []):
        item = dict(raw) if isinstance(raw, dict) else {'command': str(raw)}
        item_id = _stable_row_id('command', position, item)
        item.setdefault('id', item_id)
        conn.execute('''
            INSERT INTO release_commands
                (id, position, status, command, pid, paused, log_file, data_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            item_id, position, str(item.get('status') or 'pending'),
            str(item.get('command') or ''), item.get('pid'), bool(item.get('paused', False)),
            item.get('log_file'), json_dumps(item),
        ))

    conn.execute('DELETE FROM watch_pids')
    for position, raw in enumerate(cfg.get('watch_pids') or []):
        item = dict(raw) if isinstance(raw, dict) else {'pid': raw}
        item_id = _stable_row_id('watch', position, item)
        conn.execute('''
            INSERT INTO watch_pids(id, position, pid, name, data_json)
            VALUES (?, ?, ?, ?, ?)
        ''', (item_id, position, item.get('pid'), item.get('name'), json_dumps(item)))

    conn.execute('DELETE FROM controller_servers')
    for position, raw in enumerate(cfg.get('controller_servers') or []):
        item = dict(raw) if isinstance(raw, dict) else {'url': str(raw)}
        item_id = _stable_row_id('server', position, item)
        conn.execute('''
            INSERT INTO controller_servers(id, position, name, url, enabled, data_json)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (
            item_id, position, item.get('name'), item.get('url') or item.get('base_url'),
            bool(item.get('enabled', True)), json_dumps(item),
        ))


def _read_config(conn) -> dict:
    cfg = {
        row['key']: json_loads(row['value_json'])
        for row in conn.execute('SELECT key, value_json FROM settings')
    }
    cfg['release_commands'] = []
    for row in conn.execute('SELECT * FROM release_commands ORDER BY position, id'):
        item = json_loads(row['data_json'], {})
        item.update(id=row['id'], status=row['status'], command=row['command'])
        if 'pid' in item or row['pid'] is not None:
            item['pid'] = row['pid']
        if 'paused' in item or row['paused']:
            item['paused'] = bool(row['paused'])
        if 'log_file' in item or row['log_file'] is not None:
            item['log_file'] = row['log_file']
        cfg['release_commands'].append(item)
    cfg['watch_pids'] = []
    for row in conn.execute('SELECT * FROM watch_pids ORDER BY position, id'):
        item = json_loads(row['data_json'], {})
        if 'pid' in item or row['pid'] is not None:
            item['pid'] = row['pid']
        if 'name' in item or row['name'] is not None:
            item['name'] = row['name']
        cfg['watch_pids'].append(item)
    cfg['controller_servers'] = []
    for row in conn.execute('SELECT * FROM controller_servers ORDER BY position, id'):
        item = json_loads(row['data_json'], {})
        if 'name' in item or row['name'] is not None:
            item['name'] = row['name']
        url_key = 'base_url' if 'base_url' in item and 'url' not in item else 'url'
        if url_key in item or row['url'] is not None:
            item[url_key] = row['url']
        if 'enabled' in item or not row['enabled']:
            item['enabled'] = bool(row['enabled'])
        cfg['controller_servers'].append(item)
    return cfg


def _has_config(conn) -> bool:
    return any(conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in (
        'settings', 'release_commands', 'watch_pids', 'controller_servers',
    ))


def default_config() -> dict:
    return copy.deepcopy(DEFAULT_CONFIG)


def load_dotenv(script_dir: str):
    path = os.path.join(script_dir, '.env')
    if not os.path.exists(path):
        return
    with open(path) as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)
