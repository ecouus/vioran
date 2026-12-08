import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import monitor as monitor_mod
from vioran.monitor import Monitor
from vioran.release_commands import (
    make_release_command,
    normalize_release_command,
    release_command_launch_gpus,
    release_command_occupies_gpu,
)
from vioran.storage import load_config_file, save_config_file


def _monitor(tmp_path, commands):
    (tmp_path / 'runtime').mkdir(exist_ok=True)
    save_config_file(str(tmp_path / 'config.json'), {
        'release_commands': commands, 'release_command_launcher': 'detached',
    })
    m = Monitor(str(tmp_path))
    m.load_config()
    return m


def _queue(tmp_path):
    return {c['id']: c for c in load_config_file(str(tmp_path / 'config.json'))['release_commands']}


def _wait_for(path, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(0.05)
    raise AssertionError(f'{path} was not written')


def test_env_script_pins_gpus_unless_command_chooses_its_own():
    assert monitor_mod._gpu_env_script([1], 'python train.py').splitlines() == [
        'export VIORAN_GPU=1',
        'export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES=1',
    ]
    own = monitor_mod._gpu_env_script([0, 1], 'CUDA_VISIBLE_DEVICES=0 python x.py')
    assert own == 'export VIORAN_GPU=0,1'
    exported = monitor_mod._gpu_env_script([1], 'export CUDA_VISIBLE_DEVICES=3; python x.py')
    assert exported == 'export VIORAN_GPU=1'
    reads_only = monitor_mod._gpu_env_script([1], 'echo $CUDA_VISIBLE_DEVICES')
    assert 'CUDA_VISIBLE_DEVICES=1' in reads_only


def test_launch_and_occupancy_rules():
    any_gpu = normalize_release_command({'command': 'x', 'target_gpus': []})
    multi = normalize_release_command({'command': 'x', 'target_gpus': [0, 1]})
    assert release_command_launch_gpus(any_gpu, 1) == [1]
    assert release_command_launch_gpus(multi, 1) == [0, 1]
    running_any = normalize_release_command(
        {'command': 'x', 'status': 'running', 'trigger_gpu': 1, 'assigned_gpus': [1]})
    assert release_command_occupies_gpu(running_any, 1)
    assert not release_command_occupies_gpu(running_any, 0)
    assert make_release_command('x')['assigned_gpus'] == []


def test_detached_task_sees_only_the_triggering_gpu(tmp_path):
    out = tmp_path / 'visible.txt'
    m = _monitor(tmp_path, [])
    info = m._start_detached_release_command(
        f'echo "$CUDA_VISIBLE_DEVICES|$VIORAN_GPU|$CUDA_DEVICE_ORDER" > {out}',
        str(tmp_path / 'task.log'), 'now', 1, 0, gpus=[1])
    info['wait_proc'].wait(timeout=10)
    assert _wait_for(out) == '1|1|PCI_BUS_ID'


def test_running_any_gpu_task_does_not_block_other_gpus(tmp_path):
    running = {**make_release_command('sleep 30'), 'id': 'run', 'status': 'running',
               'pid': 999999, 'trigger_gpu': 1, 'assigned_gpus': [1]}
    pending = {**make_release_command(f'echo "$CUDA_VISIBLE_DEVICES" > {tmp_path / "out"}'), 'id': 'next'}
    m = _monitor(tmp_path, [running, pending])
    # Keep the running record alive for reconcile: pretend its PID exists.
    m._release_task_state = lambda item: 'alive'
    assert m._start_next_release_command(0, 0, 'now', {0}) == 'started'
    queue = _queue(tmp_path)
    assert queue['next']['status'] == 'running'
    assert queue['next']['assigned_gpus'] == [0]
    assert _wait_for(tmp_path / 'out') == '0'
    assert m._start_next_release_command(1, 0, 'now', {1}) == 'running'


def test_multi_gpu_task_waits_for_all_of_its_gpus(tmp_path):
    out = tmp_path / 'out'
    multi = {**make_release_command(f'echo "$CUDA_VISIBLE_DEVICES" > {out}', target_gpus=[0, 1]), 'id': 'multi'}
    m = _monitor(tmp_path, [multi])
    assert m._start_next_release_command(0, 0, 'now', {0}) == 'no_pending'
    assert _queue(tmp_path)['multi']['status'] == 'pending'
    assert m._start_next_release_command(0, 0, 'now', {0, 1}) == 'started'
    assert _queue(tmp_path)['multi']['assigned_gpus'] == [0, 1]
    assert _wait_for(out) == '0,1'


def test_queue_tick_starts_multi_gpu_task_only_when_all_gpus_confirmed_idle(tmp_path):
    out = tmp_path / 'out'
    multi = {**make_release_command(f'echo "$CUDA_VISIBLE_DEVICES" > {out}', target_gpus=[0, 1]), 'id': 'multi'}
    m = _monitor(tmp_path, [multi])
    m.release_command_gpus = [0, 1]
    m.release_command_confirm_times = 1
    m.release_command_check_interval = 1
    usage = {0: 100, 1: 20000}
    m.query_gpu_info = lambda gpus=None: ({}, {g: usage[g] for g in gpus})

    def tick():
        m.release_gpu_next_check = {0: 0.0, 1: 0.0}
        m.check_release_commands_once()

    tick(); tick(); tick()          # GPU 0 confirmed idle, GPU 1 still busy
    assert _queue(tmp_path)['multi']['status'] == 'pending'
    usage[1] = 100
    tick(); tick()                  # GPU 1 now confirmed idle too
    assert _queue(tmp_path)['multi']['status'] in ('running', 'success')
    assert _wait_for(out) == '0,1'
