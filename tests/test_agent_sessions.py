import sqlite3
import threading
import time

from vioran.agent.runner import SessionStore


def test_session_store_ignores_obsolete_json(tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    legacy = runtime / 'agent_sessions.json'
    legacy.write_text('{"session-a":{"messages":[{"content":"obsolete"}]}}')

    store = SessionStore(str(tmp_path))
    assert store.get('session-a').messages == []
    assert legacy.read_text() == '{"session-a":{"messages":[{"content":"obsolete"}]}}'


def test_two_stores_merge_concurrent_first_writes(tmp_path):
    first = SessionStore(str(tmp_path))
    second = SessionStore(str(tmp_path))
    first_session = first.get('shared')
    second_session = second.get('shared')
    first_session.messages.append({'role': 'user', 'content': 'first'})
    second_session.messages.append({'role': 'user', 'content': 'second'})
    first_session.pending_actions.append({'id': 'act-first', 'action': 'first'})
    second_session.pending_actions.append({'id': 'act-second', 'action': 'second'})

    barrier = threading.Barrier(3)

    def save(store, session):
        barrier.wait()
        store.touch(session)

    threads = [
        threading.Thread(target=save, args=(first, first_session)),
        threading.Thread(target=save, args=(second, second_session)),
    ]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()

    contents = [item['content'] for item in first.get('shared').messages]
    assert sorted(contents) == ['first', 'second']
    action_ids = [item['id'] for item in first.get('shared').pending_actions]
    assert sorted(action_ids) == ['act-first', 'act-second']


def test_confirmation_does_not_discard_action_added_by_another_store(tmp_path):
    first = SessionStore(str(tmp_path))
    seeded = first.get('shared')
    seeded.pending_actions = [{'id': 'act-old', 'action': 'old'}]
    first.touch(seeded)

    confirming = first.get('shared')
    adding = SessionStore(str(tmp_path)).get('shared')
    confirming.pending_actions = []
    adding.pending_actions.append({'id': 'act-new', 'action': 'new'})
    first.touch(confirming)
    SessionStore(str(tmp_path)).touch(adding)

    assert first.get('shared').pending_actions == [{'id': 'act-new', 'action': 'new'}]


def test_clear_is_visible_between_stores_and_stale_touch_does_not_resurrect(tmp_path):
    first = SessionStore(str(tmp_path))
    session = first.get('shared')
    session.messages.append({'role': 'user', 'content': 'saved'})
    first.touch(session)

    second = SessionStore(str(tmp_path))
    stale = first.get('shared')
    second.clear('shared')
    stale.messages.append({'role': 'assistant', 'content': 'too late'})
    first.touch(stale)

    assert second.get('shared').messages == []
    with sqlite3.connect(tmp_path / 'vioran.db') as conn:
        assert conn.execute(
            'SELECT COUNT(*) FROM agent_sessions WHERE session_id = ?', ('shared',)
        ).fetchone()[0] == 0

