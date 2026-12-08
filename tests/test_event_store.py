import sqlite3

from vioran import notifier
from vioran.database import connect_database, database_path
from vioran.event_store import (
    clear_events,
    list_notification_entries,
)


def test_obsolete_json_log_is_ignored(tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    log_path = runtime / 'log.json'
    original = '{"title":"obsolete","channel":"serverchan"}\n'
    log_path.write_text(original)

    assert list_notification_entries(str(tmp_path)) == []
    assert log_path.read_text() == original
    assert not (runtime / 'log.json.migrated.bak').exists()

    conn = connect_database(str(tmp_path))
    try:
        assert conn.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0
        assert conn.execute(
            'SELECT COUNT(*) FROM notification_deliveries'
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name = 'legacy_imports'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_send_all_records_one_event_with_multiple_deliveries(tmp_path, monkeypatch):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    monkeypatch.setattr(notifier, '_send_serverchan', lambda *args: {
        'channel': 'serverchan', 'channel_hint': 'Server Chan · one',
        'send_success': True, 'http_status': 200,
    })
    monkeypatch.setattr(notifier, '_send_bark', lambda *args: {
        'channel': 'bark', 'channel_hint': 'Bark · two',
        'send_success': False, 'http_status': 500,
    })

    results = notifier.send_all(
        {
            'serverchan_keys': ['one'],
            'bark_configs': [{'url': 'https://example.test', 'key': 'two'}],
        },
        'title', 'body', log_file=str(runtime / 'log.json'), event_type='found',
    )

    assert len(results) == 2
    conn = connect_database(str(tmp_path))
    try:
        assert conn.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 1
        assert conn.execute(
            'SELECT COUNT(*) FROM notification_deliveries'
        ).fetchone()[0] == 2
    finally:
        conn.close()
    entries = list_notification_entries(str(tmp_path))
    assert {entry['channel'] for entry in entries} == {'serverchan', 'bark'}
    assert all(entry['title'] == 'title' for entry in entries)


def test_no_channels_still_records_event_without_deliveries(tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    assert notifier.send_all(
        {}, 'unused', 'unused', log_file=str(runtime / 'log.json')
    ) == []
    entries = list_notification_entries(str(tmp_path))
    assert len(entries) == 1
    assert entries[0]['channel'] == ''


def test_query_paginates_and_clear_cascades(tmp_path, monkeypatch):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    counter = iter(range(3))

    def fake_send(*args):
        value = next(counter)
        return {
            'channel': 'serverchan', 'channel_hint': str(value),
            'send_success': True, 'http_status': 200,
        }

    monkeypatch.setattr(notifier, '_send_serverchan', fake_send)
    for title in ('A', 'B', 'C'):
        notifier.send_all(
            {'serverchan_keys': ['key']}, title, 'body',
            log_file=str(runtime / 'log.json'),
        )

    assert [row['title'] for row in list_notification_entries(
        str(tmp_path), limit=2, offset=1,
    )] == ['B', 'A']
    assert clear_events(str(tmp_path)) == 3
    assert list_notification_entries(str(tmp_path)) == []

    raw = sqlite3.connect(database_path(str(tmp_path)))
    try:
        assert raw.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 0
        assert raw.execute(
            'SELECT COUNT(*) FROM notification_deliveries'
        ).fetchone()[0] == 0
    finally:
        raw.close()
