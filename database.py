"""SQLite primitives shared by vioran processes.

The database lives in the project directory. Connections are deliberately
short lived: monitor, WebUI and helper processes must never share a sqlite3
connection across processes (or threads).
"""

from contextlib import contextmanager
import json
import os
import sqlite3
import threading
import time


DATABASE_FILENAME = 'vioran.db'
SCHEMA_VERSION = 2
BUSY_TIMEOUT_MS = 10_000
_SCHEMA_SETUP_LOCK = threading.RLock()


def database_path(path_or_dir: str) -> str:
    """Return the database path for a project directory or config path."""
    absolute = os.path.abspath(os.fspath(path_or_dir))
    if absolute.endswith(('.db', '.sqlite', '.sqlite3')):
        return absolute
    directory = absolute if os.path.isdir(absolute) else os.path.dirname(absolute)
    override = os.environ.get('VIORAN_DB_PATH', '').strip()
    if override:
        return override if os.path.isabs(override) else os.path.join(directory, override)
    return os.path.join(directory, DATABASE_FILENAME)


def json_dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True)


def json_loads(value, default=None):
    if value is None:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def connect_database(path_or_dir: str) -> sqlite3.Connection:
    """Open a configured connection and ensure the schema exists."""
    path = database_path(path_or_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute(f'PRAGMA busy_timeout={BUSY_TIMEOUT_MS}')
    conn.execute('PRAGMA foreign_keys=ON')
    # ``PRAGMA journal_mode=WAL`` may fail immediately (without honoring
    # busy_timeout) when two fresh processes initialize the same database.
    # Serialize local threads and retry the complete idempotent setup for the
    # cross-process case, which is common when systemd starts monitor/WebUI
    # together after an upgrade.
    deadline = time.monotonic() + BUSY_TIMEOUT_MS / 1000
    with _SCHEMA_SETUP_LOCK:
        while True:
            try:
                if conn.execute('PRAGMA journal_mode').fetchone()[0].lower() != 'wal':
                    conn.execute('PRAGMA journal_mode=WAL')
                ensure_schema(conn)
                break
            except sqlite3.OperationalError as exc:
                if 'locked' not in str(exc).lower() or time.monotonic() >= deadline:
                    conn.close()
                    raise
                conn.rollback()
                time.sleep(0.05)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    for suffix in ('-wal', '-shm'):
        try:
            os.chmod(path + suffix, 0o600)
        except OSError:
            pass
    return conn


def ensure_database(path_or_dir: str) -> str:
    """Initialize the database and return its resolved filesystem path."""
    conn = connect_database(path_or_dir)
    conn.close()
    return database_path(path_or_dir)


@contextmanager
def transaction(conn: sqlite3.Connection, *, immediate: bool = True):
    """Run a short transaction, rolling back on every exceptional exit."""
    conn.execute('BEGIN IMMEDIATE' if immediate else 'BEGIN')
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    else:
        conn.commit()


def ensure_schema(conn: sqlite3.Connection) -> None:
    version = conn.execute('PRAGMA user_version').fetchone()[0]
    if version >= SCHEMA_VERSION:
        return
    if version < 1:
        _migrate_v1(conn)
    _migrate_v2(conn)


def _migrate_v1(conn: sqlite3.Connection) -> None:
    try:
        conn.executescript('''
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS release_commands (
                id TEXT PRIMARY KEY,
                position INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                command TEXT NOT NULL DEFAULT '',
                pid INTEGER,
                paused INTEGER NOT NULL DEFAULT 0,
                log_file TEXT,
                data_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_release_commands_queue
                ON release_commands(status, paused, position);
            CREATE TABLE IF NOT EXISTS watch_pids (
                id TEXT PRIMARY KEY,
                position INTEGER NOT NULL,
                pid INTEGER,
                name TEXT,
                data_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_watch_pids_position ON watch_pids(position);
            CREATE TABLE IF NOT EXISTS controller_servers (
                id TEXT PRIMARY KEY,
                position INTEGER NOT NULL,
                name TEXT,
                url TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                data_json TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_controller_servers_position
                ON controller_servers(position);
            CREATE TABLE IF NOT EXISTS enrollment_tokens (
                enrollment_id TEXT PRIMARY KEY,
                token_hash TEXT NOT NULL UNIQUE,
                controller_url TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                claimed_at REAL,
                consumed_at REAL,
                revoked_at REAL
            );
            CREATE INDEX IF NOT EXISTS idx_enrollment_tokens_created
                ON enrollment_tokens(created_at);
            CREATE INDEX IF NOT EXISTS idx_enrollment_tokens_status_expires
                ON enrollment_tokens(status, expires_at);
            CREATE TABLE IF NOT EXISTS agent_sessions (
                session_id TEXT PRIMARY KEY,
                messages_json TEXT NOT NULL DEFAULT '[]',
                updated_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_sessions_updated
                ON agent_sessions(updated_at);
            CREATE TABLE IF NOT EXISTS agent_pending_actions (
                session_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                action_json TEXT NOT NULL,
                PRIMARY KEY (session_id, position),
                FOREIGN KEY (session_id) REFERENCES agent_sessions(session_id)
                    ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL DEFAULT 'info',
                title TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                data_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_events_occurred
                ON events(occurred_at DESC, id DESC);
            CREATE TABLE IF NOT EXISTS notification_deliveries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id INTEGER NOT NULL,
                position INTEGER NOT NULL DEFAULT 0,
                channel TEXT NOT NULL DEFAULT '',
                channel_hint TEXT NOT NULL DEFAULT '',
                send_success INTEGER NOT NULL DEFAULT 0,
                http_status INTEGER NOT NULL DEFAULT 0,
                data_json TEXT NOT NULL DEFAULT '{}',
                FOREIGN KEY (event_id) REFERENCES events(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_notification_deliveries_event
                ON notification_deliveries(event_id, position, id);
            INSERT OR IGNORE INTO schema_migrations(version) VALUES (1);
            PRAGMA user_version=1;
            COMMIT;
        ''')
    except BaseException:
        conn.rollback()
        raise


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Metric history: one row per 30 s sample, GPUs in a child table."""
    try:
        conn.executescript('''
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS metric_samples (
                ts INTEGER PRIMARY KEY,
                cpu_pct REAL,
                ram_pct REAL
            );
            CREATE TABLE IF NOT EXISTS gpu_metric_samples (
                ts INTEGER NOT NULL,
                gpu_index INTEGER NOT NULL,
                util_pct REAL,
                mem_used_mib REAL,
                mem_total_mib REAL,
                temp_c REAL,
                PRIMARY KEY (ts, gpu_index)
            ) WITHOUT ROWID;
            INSERT OR IGNORE INTO schema_migrations(version) VALUES (2);
            PRAGMA user_version=2;
            COMMIT;
        ''')
    except BaseException:
        conn.rollback()
        raise
