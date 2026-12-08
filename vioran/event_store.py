"""Persistent structured event and notification-delivery storage."""

import os
from datetime import datetime, timedelta

from vioran.database import connect_database, json_dumps, json_loads, transaction


_DELIVERY_KEYS = frozenset({
    'channel', 'channel_hint', 'sendkey_hint', 'send_success', 'http_status',
})


def _project_dir(path_or_dir: str) -> str:
    path = os.path.abspath(os.fspath(path_or_dir))
    if os.path.basename(path) == 'log.json' or os.path.isfile(path):
        parent = os.path.dirname(path)
        return os.path.dirname(parent) if os.path.basename(parent) == 'runtime' else parent
    return path


def _insert_event(conn, occurred_at: str, event_type: str, title: str,
                  content: str, deliveries: list, event_data=None) -> int:
    cursor = conn.execute('''
        INSERT INTO events(occurred_at, event_type, title, content, data_json)
        VALUES (?, ?, ?, ?, ?)
    ''', (occurred_at, event_type, title, content, json_dumps(event_data or {})))
    event_id = cursor.lastrowid
    for position, delivery in enumerate(deliveries):
        raw = dict(delivery)
        hint = raw.get('channel_hint') or raw.get('sendkey_hint') or ''
        extra = {key: value for key, value in raw.items() if key not in _DELIVERY_KEYS}
        status = raw.get('http_status', 0)
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 0
        conn.execute('''
            INSERT INTO notification_deliveries(
                event_id, position, channel, channel_hint, send_success,
                http_status, data_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (
            event_id, position, str(raw.get('channel') or ''), str(hint),
            int(bool(raw.get('send_success'))), status, json_dumps(extra),
        ))
    return event_id


def record_notification_event(path_or_dir: str, *, occurred_at: str,
                              event_type: str, title: str, content: str,
                              deliveries: list) -> int | None:
    """Persist one business event and all of its delivery results atomically."""
    deliveries = deliveries or []
    project_dir = _project_dir(path_or_dir)
    conn = connect_database(project_dir)
    try:
        with transaction(conn):
            return _insert_event(
                conn, occurred_at, event_type, title, content, deliveries,
            )
    finally:
        conn.close()


def list_notification_entries(path_or_dir: str, *, limit: int = 200,
                              offset: int = 0) -> list:
    """Return the flattened delivery view, newest first."""
    project_dir = _project_dir(path_or_dir)
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    conn = connect_database(project_dir)
    try:
        rows = conn.execute('''
            SELECT e.id AS event_id, e.occurred_at, e.event_type, e.title,
                   e.content, e.data_json AS event_data_json,
                   COALESCE(d.channel, '') AS channel,
                   COALESCE(d.channel_hint, '未配置通知渠道') AS channel_hint,
                   COALESCE(d.send_success, 0) AS send_success,
                   COALESCE(d.http_status, 0) AS http_status,
                   d.data_json AS delivery_data_json
            FROM events e
            LEFT JOIN notification_deliveries d ON d.event_id = e.id
            ORDER BY e.id DESC, d.position DESC, d.id DESC
            LIMIT ? OFFSET ?
        ''', (limit, offset)).fetchall()
    finally:
        conn.close()
    entries = []
    for row in rows:
        entry = {}
        entry.update(json_loads(row['event_data_json'], {}) or {})
        entry.update(json_loads(row['delivery_data_json'], {}) or {})
        entry.update({
            'time': row['occurred_at'],
            'type': row['event_type'],
            'title': row['title'],
            'content': row['content'],
            'channel': row['channel'],
            'channel_hint': row['channel_hint'],
            'send_success': bool(row['send_success']),
            'http_status': row['http_status'],
        })
        entries.append(entry)
    return entries


def clear_events(path_or_dir: str) -> int:
    """Delete structured events; deliveries are removed by foreign-key cascade."""
    project_dir = _project_dir(path_or_dir)
    conn = connect_database(project_dir)
    try:
        with transaction(conn):
            # Rows the list view shows: one per delivery, one per delivery-less event
            count = conn.execute('''
                SELECT COUNT(*) FROM events e
                LEFT JOIN notification_deliveries d ON d.event_id = e.id
            ''').fetchone()[0]
            conn.execute('DELETE FROM events')
        return count
    finally:
        conn.close()


def prune_events(path_or_dir: str, *, keep_days: int = 30,
                 max_entries: int = 5000) -> int:
    """Delete events older than keep_days and all but the newest max_entries.

    Returns the number of events deleted; deliveries go via FK cascade.
    """
    try:
        keep_days = int(keep_days)
    except (TypeError, ValueError):
        keep_days = 30
    try:
        max_entries = int(max_entries)
    except (TypeError, ValueError):
        max_entries = 5000
    keep_days = max(1, min(keep_days, 3650))
    max_entries = max(100, min(max_entries, 1000000))
    cutoff = (datetime.now() - timedelta(days=keep_days)).strftime('%Y-%m-%d %H:%M:%S')
    conn = connect_database(_project_dir(path_or_dir))
    try:
        with transaction(conn):
            deleted = conn.execute(
                'DELETE FROM events WHERE occurred_at < ?', (cutoff,)
            ).rowcount
            deleted += conn.execute('''
                DELETE FROM events WHERE id <= (
                    SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?
                )
            ''', (max_entries,)).rowcount
        return deleted
    finally:
        conn.close()
