import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from test_webui import tmp_config, app, client, auth_client, _load_config, SIGNAL_SENT  # noqa: F401,E402
from vioran.gpu_stuck import (  # noqa: E402
    gpu_stuck_settings_for_gpu,
    is_gpu_idle_occupied,
    stuck_step,
    validate_gpu_stuck_settings,
)
from vioran.monitor import Monitor  # noqa: E402
from vioran.storage import load_config_file, save_config_file  # noqa: E402
from vioran.task_log import clean_log_tail, extract_key_errors, failure_hint  # noqa: E402

ROOT_DIR = os.path.join(os.path.dirname(__file__), '..')
HTML = open(os.path.join(ROOT_DIR, 'vioran', 'webui.html'), encoding='utf-8').read()


# ── task log cleaning ──

def test_clean_log_tail_strips_ansi_and_progress_bars():
    raw = '\x1b[31mred\x1b[0m line\n\n  0%|#   | 1/10\r 50%|### | 5/10\r100%|####| 10/10\ndone\n'
    assert clean_log_tail(raw) == 'red line\n100%|####| 10/10\ndone'


def test_clean_log_tail_limits_lines_and_chars():
    raw = '\n'.join(f'line {i}' for i in range(100))
    assert clean_log_tail(raw).splitlines() == [f'line {i}' for i in range(60, 100)]
    long = '\n'.join('x' * 100 for _ in range(40))
    assert len(clean_log_tail(long)) <= 3000


def test_extract_key_errors_uses_last_traceback_exception():
    log = (
        'epoch 1\nTraceback (most recent call last):\n'
        '  File "a.py", line 1, in <module>\n    foo()\n'
        'RuntimeError: CUDA out of memory. Tried to allocate 2 GiB\n'
    )
    assert extract_key_errors(log) == ['RuntimeError: CUDA out of memory. Tried to allocate 2 GiB']


def test_extract_key_errors_falls_back_to_pattern_lines():
    log = 'start\nbash: cfg.yaml: No such file or directory\nKilled\n'
    assert extract_key_errors(log) == ['bash: cfg.yaml: No such file or directory', 'Killed']
    assert extract_key_errors('all good\n') == []
    assert len(extract_key_errors('Error one\n' * 3 + ''.join(f'Error {i}\n' for i in range(9)))) == 5


def test_failure_hint_cases():
    assert '减小 batch size' in failure_hint(1, 'RuntimeError: CUDA out of memory')
    assert '内存不足' in failure_hint(137, '')
    assert '内存不足' in failure_hint(1, 'train\nKilled\n')
    assert '手动中断' in failure_hint(130, '')
    assert '手动中断' in failure_hint(143, '')
    assert failure_hint(1, 'something odd') == ''


def _finish(tmp_path, monkeypatch, exit_code, log_text):
    (tmp_path / 'runtime').mkdir()
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': [{'id': 'cmd', 'command': 'python t.py', 'status': 'running', 'pid': 1}],
    })
    log = tmp_path / 'runtime' / 'cmd.log'
    log.write_text(log_text)
    monitor = Monitor(script_dir=str(tmp_path))
    sent = []
    monkeypatch.setattr(monitor, 'send_notification', lambda *a: sent.append(a))

    class Proc:
        pid = 1
        def wait(self):
            return exit_code

    monitor._finish_release_command('cmd', Proc(), str(log), 'python t.py')
    return sent[0]


def test_failed_task_notification_has_key_error_and_failed_title(tmp_path, monkeypatch):
    log = ('\x1b[32mtraining\x1b[0m\nTraceback (most recent call last):\n  File "t.py"\n'
           'RuntimeError: CUDA out of memory\n')
    title, content, event = _finish(tmp_path, monkeypatch, 1, log)
    assert title.endswith('-GPU任务失败') and event == 'command'
    assert '### 关键报错' in content and 'RuntimeError: CUDA out of memory' in content
    assert '减小 batch size' in content
    assert content.index('### 关键报错') < content.index('### 启动命令')
    assert '\x1b' not in content


def test_successful_task_notification_keeps_old_title_and_no_error_section(tmp_path, monkeypatch):
    title, content, _ = _finish(tmp_path, monkeypatch, 0, 'ok\n')
    assert title.endswith('-GPU任务已结束')
    assert '关键报错' not in content and '### 日志尾部' in content


# ── GPU stuck detection ──

def test_is_gpu_idle_occupied():
    assert is_gpu_idle_occupied(2000, 0, 1024, 5)
    assert is_gpu_idle_occupied(1024, 5, 1024, 5)
    assert not is_gpu_idle_occupied(1000, 0, 1024, 5)
    assert not is_gpu_idle_occupied(2000, 6, 1024, 5)
    assert not is_gpu_idle_occupied(2000, None, 1024, 5)


def test_stuck_step_fires_once_per_episode():
    state = {}
    assert not stuck_step(state, True, 0, 30)
    assert not stuck_step(state, True, 29 * 60, 30)
    assert stuck_step(state, True, 30 * 60, 30)
    assert not stuck_step(state, True, 90 * 60, 30)
    assert not stuck_step(state, False, 100 * 60, 30)  # recovered
    assert not stuck_step(state, True, 101 * 60, 30)
    assert stuck_step(state, True, 131 * 60, 30)


def test_validate_gpu_stuck_settings():
    assert validate_gpu_stuck_settings({'1': {'enabled': True, 'minutes': 10}, '0': {'enabled': False}}) == {
        '0': {'enabled': False}, '1': {'enabled': True, 'minutes': 10}}
    assert gpu_stuck_settings_for_gpu({}, 0) == {'enabled': False, 'minutes': 30}
    for bad in ([], {'x': {}}, {'0': []}, {'0': {'enabled': 1}}, {'0': {'minutes': 0}},
                {'0': {'minutes': True}}, {'0': {'minutes': 99999999}}):
        with pytest.raises(ValueError):
            validate_gpu_stuck_settings(bad)


def _stuck_monitor(tmp_path, monkeypatch, enabled=True):
    (tmp_path / 'runtime').mkdir()
    m = Monitor(script_dir=str(tmp_path))
    m.gpus = [0]
    m.gpu_stuck_settings = {'0': {'enabled': enabled, 'minutes': 30}}
    m.gpu_util[0] = 0
    sent = []
    monkeypatch.setattr(m, 'send_notification', lambda *a: sent.append(a))
    clock = [1000.0]
    monkeypatch.setattr('vioran.monitor.time.monotonic', lambda: clock[0])
    monkeypatch.setattr(m, 'fill_pid_cache_if_alive', lambda *a, **k: None)
    m.pid_last_cmd[99] = 'python train.py'
    return m, sent, clock


def test_monitor_sends_one_stuck_notification(tmp_path, monkeypatch):
    m, sent, clock = _stuck_monitor(tmp_path, monkeypatch)
    m.check_gpu_stuck({0: 8000}, {0: 99})
    clock[0] += 31 * 60
    m.check_gpu_stuck({0: 8000}, {0: 99})
    m.check_gpu_stuck({0: 8000}, {0: 99})
    assert len(sent) == 1
    title, content, event = sent[0]
    assert 'GPU 0 可能卡住了' in title and event == 'gpu_stuck'
    assert '8000 MiB' in content and 'PID 99' in content and 'python train.py' in content
    assert '显存被占着但几乎没在计算' in content


def test_monitor_stuck_off_by_default_and_resets_on_activity(tmp_path, monkeypatch):
    m, sent, clock = _stuck_monitor(tmp_path, monkeypatch, enabled=False)
    m.check_gpu_stuck({0: 8000}, {})
    clock[0] += 3600
    m.check_gpu_stuck({0: 8000}, {})
    assert sent == []
    m.gpu_stuck_settings = {'0': {'enabled': True, 'minutes': 30}}
    m.check_gpu_stuck({0: 8000}, {})
    clock[0] += 20 * 60
    m.gpu_util[0] = 90
    m.check_gpu_stuck({0: 8000}, {})
    m.gpu_util[0] = 0
    clock[0] += 20 * 60
    m.check_gpu_stuck({0: 8000}, {})
    assert sent == []


def test_monitor_applies_stuck_settings_from_config(tmp_path):
    save_config_file(str(tmp_path / 'config.json'), {
        'gpu_stuck_settings': {'2': {'enabled': True, 'minutes': 5}},
        'gpu_stuck_mem_threshold_mib': 2048,
    })
    m = Monitor(script_dir=str(tmp_path))
    m._apply_config(load_config_file(str(tmp_path / 'config.json')), initial=False)
    assert m.gpu_stuck_settings == {'2': {'enabled': True, 'minutes': 5}}
    assert m.gpu_stuck_mem_threshold_mib == 2048


def test_settings_api_saves_and_validates_stuck_settings(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    assert auth_client.post('/api/settings', json={'gpu_stuck_settings': {'0': {'minutes': 0}}}).status_code == 400
    r = auth_client.post('/api/settings', json={'gpu_stuck_settings': {'0': {'enabled': True, 'minutes': 20}}})
    assert r.status_code == 200
    assert _load_config(tmp_config)['gpu_stuck_settings'] == {'0': {'enabled': True, 'minutes': 20}}
    assert auth_client.get('/api/config').get_json()['gpu_stuck_settings']['0']['minutes'] == 20


# ── frontend ──

def test_frontend_has_gpu_stuck_card_and_event_label():
    assert 'saveGpuStuckSettings' in HTML
    assert 'v-model="currentGpuStuck.enabled"' in HTML
    assert "gpu_stuck:'GPU卡住'" in HTML
    assert 'gpu_stuck_settings' in HTML
