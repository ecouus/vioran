"""Persistent CPU / RAM / GPU metric history (30-second samples, 7 days)."""

import sys
import time

from vioran.database import connect_database, transaction


# range name -> (window seconds, bucket seconds); every range yields <= 360 points.
HISTORY_RANGES = {
    '30m': (30 * 60, 30),
    '6h': (6 * 3600, 60),
    '24h': (24 * 3600, 240),
    '7d': (7 * 24 * 3600, 1680),
}
SAMPLE_INTERVAL_SECONDS = 30
RETENTION_SECONDS = 7 * 24 * 3600
PRUNE_INTERVAL_SECONDS = 3600


def read_cpu_ram():
    """Return (cpu_percent, psutil virtual_memory); shared by /api/sysinfo and the recorder."""
    import psutil
    return psutil.cpu_percent(interval=None), psutil.virtual_memory()


def _num(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float('inf') else None


def record_sample(path_or_dir: str, ts: int, cpu_pct, ram_pct, gpus: list) -> None:
    """Insert one sample row (plus one row per GPU) at second ``ts``."""
    conn = connect_database(path_or_dir)
    try:
        with transaction(conn):
            conn.execute(
                'INSERT OR REPLACE INTO metric_samples(ts, cpu_pct, ram_pct) VALUES (?, ?, ?)',
                (int(ts), _num(cpu_pct), _num(ram_pct)),
            )
            for gpu in gpus or []:
                conn.execute('''
                    INSERT OR REPLACE INTO gpu_metric_samples(
                        ts, gpu_index, util_pct, mem_used_mib, mem_total_mib, temp_c
                    ) VALUES (?, ?, ?, ?, ?, ?)
                ''', (
                    int(ts), int(gpu['index']), _num(gpu.get('util_pct')),
                    _num(gpu.get('mem_used')), _num(gpu.get('mem_total')),
                    _num(gpu.get('temp_c')),
                ))
    finally:
        conn.close()


def prune_metrics(path_or_dir: str, *, now=None, keep_seconds: int = RETENTION_SECONDS) -> int:
    """Delete samples older than ``keep_seconds``; returns rows removed."""
    cutoff = int((time.time() if now is None else now) - keep_seconds)
    conn = connect_database(path_or_dir)
    try:
        with transaction(conn):
            deleted = conn.execute('DELETE FROM metric_samples WHERE ts < ?', (cutoff,)).rowcount
            deleted += conn.execute('DELETE FROM gpu_metric_samples WHERE ts < ?', (cutoff,)).rowcount
        return deleted
    finally:
        conn.close()


def query_history(path_or_dir: str, range_name: str, *, now=None) -> dict:
    """Bucket-average the samples of ``range_name`` (a key of HISTORY_RANGES)."""
    window, step = HISTORY_RANGES[range_name]
    now = int(time.time() if now is None else now)
    since = now - window
    conn = connect_database(path_or_dir)
    try:
        sys_rows = conn.execute('''
            SELECT ts / ? AS bucket, AVG(cpu_pct) AS cpu, AVG(ram_pct) AS ram
            FROM metric_samples WHERE ts >= ? AND ts <= ? GROUP BY bucket
        ''', (step, since, now)).fetchall()
        gpu_rows = conn.execute('''
            SELECT ts / ? AS bucket, gpu_index, AVG(util_pct) AS util,
                   AVG(CASE WHEN mem_total_mib > 0
                            THEN mem_used_mib * 100.0 / mem_total_mib END) AS mem_pct,
                   AVG(temp_c) AS temp
            FROM gpu_metric_samples WHERE ts >= ? AND ts <= ? GROUP BY bucket, gpu_index
        ''', (step, since, now)).fetchall()
    finally:
        conn.close()

    def rounded(value):
        return None if value is None else round(value, 1)

    points = {}
    for row in sys_rows:
        points[row['bucket']] = {
            't': row['bucket'] * step, 'cpu': rounded(row['cpu']),
            'ram': rounded(row['ram']), 'gpus': {},
        }
    for row in gpu_rows:
        point = points.setdefault(row['bucket'], {
            't': row['bucket'] * step, 'cpu': None, 'ram': None, 'gpus': {},
        })
        point['gpus'][str(row['gpu_index'])] = {
            'util': rounded(row['util']), 'mem_pct': rounded(row['mem_pct']),
            'temp': rounded(row['temp']),
        }
    return {
        'range': range_name,
        'step_seconds': step,
        'points': [points[key] for key in sorted(points)],
    }


class MetricsRecorder:
    """Average the monitor's 5-second samples into one stored row per interval.

    ``add`` never raises: a database problem is logged and the sample dropped,
    so metric history can never stall or crash the monitor loop.
    """

    def __init__(self, path_or_dir: str, interval: int = SAMPLE_INTERVAL_SECONDS):
        self.path = path_or_dir
        self.interval = interval
        self._window_start = None
        self._cpu = []
        self._ram = []
        self._gpus = {}
        self._last_prune = 0.0

    def add(self, gpus: list, cpu_pct=None, ram_pct=None, now=None) -> bool:
        """Accumulate a sample; flush when the interval elapsed. True if a row was written."""
        try:
            now = time.time() if now is None else now
            if self._window_start is None:
                self._window_start = now
            for value, bucket in ((cpu_pct, self._cpu), (ram_pct, self._ram)):
                if _num(value) is not None:
                    bucket.append(_num(value))
            for gpu in gpus or []:
                acc = self._gpus.setdefault(int(gpu['index']), {
                    'util_pct': [], 'mem_used': [], 'mem_total': [], 'temp_c': [],
                })
                for key, values in acc.items():
                    if _num(gpu.get(key)) is not None:
                        values.append(_num(gpu.get(key)))
            if now - self._window_start < self.interval:
                return False
            return self._flush(now)
        except Exception as exc:
            print(f'[metrics] 记录历史数据失败（已忽略）: {exc}', file=sys.stderr, flush=True)
            self._reset(now if isinstance(now, (int, float)) else None)
            return False

    def _reset(self, now):
        self._window_start = now
        self._cpu, self._ram, self._gpus = [], [], {}

    def _flush(self, now) -> bool:
        def avg(values):
            return sum(values) / len(values) if values else None

        gpus = [
            {'index': idx, **{key: avg(values) for key, values in acc.items()}}
            for idx, acc in sorted(self._gpus.items())
        ]
        cpu, ram = avg(self._cpu), avg(self._ram)
        self._reset(now)
        record_sample(self.path, int(now), cpu, ram, gpus)
        if now - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            self._last_prune = now
            prune_metrics(self.path, now=now)
        return True
