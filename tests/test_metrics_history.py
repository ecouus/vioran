import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from vioran import metrics_store
from vioran import webui
from vioran.database import connect_database
from vioran.metrics_store import MetricsRecorder, prune_metrics, query_history, record_sample
from tests.test_webui import auth_client, app, client, tmp_config  # noqa: F401

NOW = 1_800_000_000


def _gpu(idx=0, util=50, used=6000, total=24000, temp=60):
    return {'index': idx, 'util_pct': util, 'mem_used': used,
            'mem_total': total, 'temp_c': temp}


def test_migration_creates_tables_and_upgrades_v1_database(tmp_path):
    conn = connect_database(str(tmp_path))
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {'metric_samples', 'gpu_metric_samples'} <= names
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 2
    # Simulate an existing v1 database and make sure reopening upgrades it.
    conn.executescript('DROP TABLE metric_samples; DROP TABLE gpu_metric_samples; PRAGMA user_version=1;')
    conn.close()
    conn = connect_database(str(tmp_path))
    assert conn.execute('SELECT COUNT(*) FROM metric_samples').fetchone()[0] == 0
    assert conn.execute('PRAGMA user_version').fetchone()[0] == 2
    conn.close()


def test_recorder_averages_samples_into_one_row(tmp_path):
    rec = MetricsRecorder(str(tmp_path), interval=30)
    assert not rec.add([_gpu(util=20)], 10, 40, now=NOW)
    assert not rec.add([_gpu(util=40)], 30, 60, now=NOW + 10)
    assert rec.add([_gpu(util=60, temp=None)], 20, 50, now=NOW + 30)
    conn = connect_database(str(tmp_path))
    rows = conn.execute('SELECT * FROM metric_samples').fetchall()
    assert len(rows) == 1 and rows[0]['cpu_pct'] == 20 and rows[0]['ram_pct'] == 50
    g = conn.execute('SELECT * FROM gpu_metric_samples').fetchone()
    assert g['util_pct'] == 40 and g['mem_total_mib'] == 24000 and g['temp_c'] == 60
    conn.close()


def test_recorder_never_raises_on_database_error(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('disk full')
    monkeypatch.setattr(metrics_store, 'record_sample', boom)
    rec = MetricsRecorder(str(tmp_path), interval=0)
    assert rec.add([_gpu()], 1, 1, now=NOW) is False


def test_prune_removes_rows_older_than_seven_days(tmp_path):
    record_sample(str(tmp_path), NOW - 8 * 86400, 1, 1, [_gpu()])
    record_sample(str(tmp_path), NOW - 3600, 2, 2, [_gpu()])
    assert prune_metrics(str(tmp_path), now=NOW) == 2
    assert [p['cpu'] for p in query_history(str(tmp_path), '7d', now=NOW)['points']] == [2.0]


def test_query_downsamples_to_at_most_360_points(tmp_path):
    for i in range(0, 7 * 86400, 30):
        record_sample(str(tmp_path), NOW - i, i % 100, 50, [_gpu(util=i % 100)])
    for name, (_window, step) in metrics_store.HISTORY_RANGES.items():
        result = query_history(str(tmp_path), name, now=NOW)
        assert result['range'] == name and result['step_seconds'] == step
        assert 0 < len(result['points']) <= 361
        ts = [p['t'] for p in result['points']]
        assert ts == sorted(ts)


def test_query_response_shape_and_gaps(tmp_path):
    record_sample(str(tmp_path), NOW - 100, 10, 20, [_gpu(0, 80, 12000, 24000, 70)])
    record_sample(str(tmp_path), NOW - 10, 30, 40, [])
    pts = query_history(str(tmp_path), '30m', now=NOW)['points']
    assert pts[0]['gpus']['0'] == {'util': 80.0, 'mem_pct': 50.0, 'temp': 70.0}
    assert pts[0]['cpu'] == 10.0 and pts[0]['ram'] == 20.0
    assert pts[-1]['gpus'] == {}
    (tmp_path / 'empty').mkdir()
    assert query_history(str(tmp_path / 'empty'), '30m', now=NOW)['points'] == []


def test_api_validates_range_and_returns_points(auth_client, tmp_config):
    record_sample(str(tmp_config), int(time.time()) - 5, 10, 20, [_gpu()])
    r = auth_client.get('/api/metrics/history?range=30m')
    body = r.get_json()
    assert r.status_code == 200 and body['range'] == '30m' and body['step_seconds'] == 30
    assert body['points'] and 'gpus' in body['points'][0]
    assert auth_client.get('/api/metrics/history').get_json()['range'] == '30m'
    bad = auth_client.get('/api/metrics/history?range=1y')
    assert bad.status_code == 400 and 'allowed' in bad.get_json()


def test_api_requires_auth(client):
    assert client.get('/api/metrics/history?range=30m').status_code == 401


def test_agent_proxy_allows_metrics_history():
    assert webui._allowed_agent_proxy_path('GET', 'metrics/history')
    assert not webui._allowed_agent_proxy_path('POST', 'metrics/history')


def test_metrics_store_is_shipped_with_updates_and_enrollment_bundle():
    root = os.path.join(os.path.dirname(__file__), '..')
    # zip updates copy the whole package; the enrollment bundle lists every file
    assert '    vioran\n' in open(os.path.join(root, 'manage.sh')).read()
    assert "'vioran/metrics_store.py'" in open(os.path.join(root, 'vioran', 'enrollment.py')).read()
