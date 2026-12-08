#!/usr/bin/env python3
"""GPU 监控守护进程，替代 vioran.sh"""

import atexit
import json
import os
import queue
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from urllib.parse import quote

from vioran import PROJECT_DIR
from vioran import notifier
from vioran.event_store import record_notification_event
from vioran.metrics_store import MetricsRecorder, read_cpu_ram
from vioran.config_bootstrap import ensure_config
from vioran.gpu_stuck import (
    STUCK_DEFAULT_MEM_MIB,
    STUCK_DEFAULT_UTIL_MAX,
    gpu_stuck_settings_for_gpu,
    is_gpu_idle_occupied,
    normalize_gpu_stuck_settings,
    stuck_step,
)
from vioran.release_commands import (
    normalize_gpu_list,
    normalize_release_command_launcher,
    normalize_release_command_gpu_settings,
    normalize_release_commands,
    release_command_launch_gpus,
    release_command_matches_gpu,
    release_command_occupies_gpu,
    release_command_safe_id,
    release_command_settings_for_gpu,
    now_text,
)
from vioran.task_log import clean_log_tail, extract_key_errors, failure_hint
from vioran.storage import (
    config_path as _config_path,
    ensure_runtime_dir,
    load_config_file,
    load_dotenv as _load_dotenv,
    mutate_config_file,
    runtime_path,
)

SCRIPT_DIR = PROJECT_DIR
TITLE_PREFIX = 'GPU监控提醒'
# A boot reminder is only sent when the monitor starts this soon after boot,
# so a first install or a manual restart on a long-running machine stays quiet.
BOOT_NOTIFY_MAX_UPTIME_SECONDS = 30 * 60
BOOT_NOTIFY_ATTEMPTS = 6
BOOT_NOTIFY_RETRY_SECONDS = 30
HOSTNAME_TAG = socket.gethostname()
STATE_SAMPLE_INTERVAL_SECONDS = 5
GPU_DETECT_CACHE_SECONDS = 60
IDLE_RECONCILE_SECONDS = 5
NOTIFY_EXIT_WAIT_SECONDS = 20


def release_terminal_session_name(command_id: str) -> str:
    return release_command_safe_id(command_id)


def _display_hostname(cfg: dict) -> str:
    return str(cfg.get('display_hostname') or HOSTNAME_TAG).strip() or HOSTNAME_TAG


def _task_detail_url(cfg: dict, command_id: str, gpu: int | None = None) -> str:
    # Agent nodes do not run the WebUI, so there is nothing to link to.
    if cfg.get('node_role') == 'agent':
        return ''
    host = _display_hostname(cfg)
    port = int(cfg.get('webui_port', 6777))
    query = f'task_id={quote(str(command_id), safe="")}'
    if gpu is not None:
        query += f'&gpu={int(gpu)}'
    return f'http://{host}:{port}/?{query}'


def _task_detail_link(cfg: dict, command_id: str, gpu: int | None = None) -> str:
    url = _task_detail_url(cfg, command_id, gpu)
    return f'\n\n[点击查看详情]({url})' if url else ''


def tmux_release_session_name(command_id: str) -> str:
    return release_terminal_session_name(command_id)


def _kdl_string(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _release_launcher_label(launcher: str) -> str:
    return {'tmux': 'tmux', 'zellij': 'zellij'}.get(launcher, '后台日志模式')


_CUDA_VISIBLE_ASSIGN_RE = re.compile(r'\bCUDA_VISIBLE_DEVICES\s*=')


def _gpu_list_text(gpus) -> str:
    return ','.join(str(int(g)) for g in gpus)


def _gpu_env_script(gpus, command_text: str) -> str:
    """Shell lines that pin a task to the GPUs it was scheduled on.

    nvidia-smi numbers GPUs by PCI bus order while CUDA defaults to
    "fastest first", so the order is pinned too. A command that sets
    CUDA_VISIBLE_DEVICES itself keeps its own choice.
    """
    visible = _gpu_list_text(gpus)
    lines = [f'export VIORAN_GPU={shlex.quote(visible)}']
    # Only an assignment counts as the command choosing GPUs itself; merely
    # reading the variable (e.g. `echo $CUDA_VISIBLE_DEVICES`) does not.
    if not _CUDA_VISIBLE_ASSIGN_RE.search(command_text):
        lines.append(f'export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES={shlex.quote(visible)}')
    return '\n'.join(lines)


def _read_boot_id() -> str:
    try:
        with open('/proc/sys/kernel/random/boot_id') as f:
            return f.read().strip()
    except OSError:
        return ''


def _uptime_seconds() -> float | None:
    try:
        with open('/proc/uptime') as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _int_or_none(text):
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _int_setting(value, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _run(cmd, **kwargs):
    kwargs.setdefault('timeout', 15)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, **kwargs)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, returncode=1, stdout='', stderr='')
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, returncode=127, stdout='', stderr='command not found')


def _get_ps_info(pid):
    r = _run(['ps', '-fp', str(pid)])
    return r.stdout.strip() if r.returncode == 0 else ''


def _has_proc() -> bool:
    return os.path.exists('/proc/self/stat')


def _use_ps_only() -> bool:
    # Escape hatch for environments (tests) that fake `ps` instead of real PIDs.
    return os.environ.get('VIORAN_PID_BACKEND') == 'ps'


def _get_cmd(pid):
    if not _use_ps_only() and _has_proc():
        try:
            with open(f'/proc/{int(pid)}/cmdline', 'rb') as f:
                raw = f.read()
        except (OSError, ValueError):
            return ''
        return raw.replace(b'\0', b' ').decode('utf-8', errors='replace').strip()
    r = _run(['ps', '-o', 'args=', '-p', str(pid)])
    return r.stdout.strip() if r.returncode == 0 else ''


def _pid_alive(pid):
    if _use_ps_only():
        return _run(['ps', '-p', str(pid)]).returncode == 0
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        os.kill(pid, 0)
    except PermissionError:
        pass
    except (OSError, ValueError, OverflowError):
        return False
    # A zombie still answers kill(0) but is already finished.
    try:
        with open(f'/proc/{pid}/stat', encoding='utf-8') as f:
            return f.read().rsplit(')', 1)[1].split()[0] != 'Z'
    except (OSError, IndexError):
        return True


def _pid_start_time(pid):
    """Return Linux /proc starttime, which distinguishes reused PID numbers."""
    try:
        # comm may contain spaces and parentheses; fields after the final ')' are
        # stable, and starttime is field 22 (index 19 in this suffix).
        with open(f'/proc/{int(pid)}/stat', encoding='utf-8') as f:
            suffix = f.read().rsplit(')', 1)[1].strip().split()
        return suffix[19]
    except (OSError, ValueError, IndexError):
        return None


def _nvidia_smi_full():
    r = _run(['nvidia-smi'])
    return r.stdout.strip() if r.returncode == 0 else '（nvidia-smi 不可用）'


class Monitor:
    def __init__(self, script_dir=None):
        self.script_dir = script_dir or SCRIPT_DIR
        self.pid_file = runtime_path(self.script_dir, 'vioran.pid')
        self.state_file = runtime_path(self.script_dir, 'state.json')
        self.metrics_recorder = MetricsRecorder(self.script_dir)
        self._cpu_baseline_ready = False
        self.log_file = runtime_path(self.script_dir, 'log.json')
        self.watch_queue_file = runtime_path(self.script_dir, 'watch_pids.queue')
        self.remove_queue_file = runtime_path(self.script_dir, 'remove_pids.queue')
        self.stop_context_file = runtime_path(self.script_dir, 'stop_context.json')
        self.config_file = _config_path(self.script_dir)

        # 运行参数（从 SQLite 加载）
        self.check_interval = 120
        self.confirm_times = 3
        self.mem_threshold_mib = 5120
        self.gpu_mem_monitor_enabled = True
        self.main_pid_monitor_enabled = True
        self.release_command_enabled = True
        self.release_command_notify_enabled = True
        self.release_command_launcher = 'detached'
        self.release_command_tmux_enabled = False
        self.release_command_gpus: list[int] = []
        self.release_command_mem_threshold_mib = 5120
        self.release_command_check_interval = 120
        self.release_command_confirm_times = 3
        self.release_command_gpu_settings: dict[str, dict] = {}
        self.release_commands: list[dict] = []
        self.gpu_stuck_settings: dict[str, dict] = {}
        self.gpu_stuck_mem_threshold_mib = STUCK_DEFAULT_MEM_MIB
        self.gpu_stuck_util_max = STUCK_DEFAULT_UTIL_MAX
        self.gpu_stuck_state: dict[int, dict] = {}
        self.gpus: list[int] = []
        self.sendkey = ''
        self.serverchan_keys: list = []
        self.bark_configs: list = []
        self.webhook_configs: list = []
        self.notify_channels_enabled: dict = {}
        self.notification_channels_source = ''
        self.display_hostname = ''
        self.node_role = 'controller'

        # GPU 状态
        self.gpu_low_count: dict[int, int] = {}
        self.gpu_high_count: dict[int, int] = {}
        self.gpu_low_alerted: dict[int, bool] = {}
        self.gpu_need_rearm_notify: dict[int, bool] = {}
        self.gpu_mem_total: dict[int, int] = {}
        self.gpu_name: dict[str, str] = {}
        self.gpu_util: dict[int, int | None] = {}
        self.gpu_temp: dict[int, int | None] = {}

        # 任务队列的独立显存检测状态
        self.release_gpu_low_count: dict[int, int] = {}
        self.release_gpu_next_check: dict[int, float] = {}
        self.release_command_dead_since: dict[str, float] = {}

        # GPU 进程状态
        self.pid_seen_notified: dict[int, bool] = {}
        self.pid_disappear_notified: dict[int, bool] = {}
        self.pid_miss_count: dict[int, int] = {}
        self.prev_pid_present: set[int] = set()
        self.pid_last_psfp: dict[int, str] = {}
        self.pid_last_cmd: dict[int, str] = {}
        self.pid_last_gpus: dict[int, str] = {}
        self.pid_last_maxmem: dict[int, int] = {}

        # 指定 PID 监控状态
        self.watch_pids: list[int] = []
        self.watch_pid_miss_count: dict[int, int] = {}
        self.watch_pid_notified: dict[int, bool] = {}
        self.watch_pid_last_psfp: dict[int, str] = {}
        self.watch_pid_last_cmd: dict[int, str] = {}
        self.watch_pid_note: dict[int, str] = {}
        self.watch_pid_start_time: dict[int, str] = {}

        self._running = True
        self._exit_sent = False
        self._pending_reload_pids = False
        self._pending_reload_settings = False
        self._exit_reason = 'unknown'
        self._exit_detail = ''
        self._received_signal = None
        self._release_command_lock = threading.Lock()
        self._settings_reloaded = False
        self._exit_code = None
        # Cached nvidia-smi GPU list for the release queue tick.
        self._detected_gpus_cache: list[int] | None = None
        self._detected_gpus_at = 0.0
        self._last_reconcile_read = None
        # Background notification worker (started lazily on first send).
        self._notify_queue: queue.Queue = queue.Queue()
        self._notify_cond = threading.Condition()
        self._notify_pending = 0
        self._notify_thread = None

    # ── 配置加载 ──────────────────────────────────────────────────────────────

    def _detect_all_gpus(self):
        r = _run(['nvidia-smi', '--query-gpu=index', '--format=csv,noheader,nounits'])
        if r.returncode != 0:
            return []
        return [int(line.strip()) for line in r.stdout.splitlines() if line.strip().isdigit()]

    def _sync_gpu_state_arrays(self):
        for gpu in self.gpus:
            self.gpu_low_count.setdefault(gpu, 0)
            self.gpu_high_count.setdefault(gpu, 0)
            self.gpu_low_alerted.setdefault(gpu, False)
            self.gpu_need_rearm_notify.setdefault(gpu, False)
            self.gpu_mem_total.setdefault(gpu, 0)
            self.gpu_name.setdefault(gpu, '')
        for gpu in list(self.gpu_low_count):
            if gpu not in self.gpus:
                for d in (self.gpu_low_count, self.gpu_high_count, self.gpu_low_alerted,
                          self.gpu_need_rearm_notify, self.gpu_mem_total, self.gpu_name,
                          self.gpu_util, self.gpu_temp):
                    d.pop(gpu, None)

    def _reset_gpu_mem_alert_state(self):
        for gpu in self.gpus:
            self.gpu_low_count[gpu] = 0
            self.gpu_high_count[gpu] = 0
            self.gpu_low_alerted[gpu] = False
            self.gpu_need_rearm_notify[gpu] = False

    def _detected_gpus(self, force=False):
        now = time.monotonic()
        if (
            force
            or self._detected_gpus_cache is None
            or now - self._detected_gpus_at >= GPU_DETECT_CACHE_SECONDS
        ):
            self._detected_gpus_cache = list(self._detect_all_gpus())
            self._detected_gpus_at = now
        return list(self._detected_gpus_cache)

    def _release_target_gpus(self):
        return list(self.release_command_gpus) if self.release_command_gpus else self._detected_gpus()

    def _sync_release_gpu_state_arrays(self, gpus=None):
        gpus = self._release_target_gpus() if gpus is None else list(gpus)
        for gpu in gpus:
            self.release_gpu_low_count.setdefault(gpu, 0)
            self.release_gpu_next_check.setdefault(gpu, 0.0)
            self.gpu_mem_total.setdefault(gpu, 0)
            self.gpu_name.setdefault(gpu, '')
        for gpu in list(self.release_gpu_low_count):
            if gpu not in gpus:
                self.release_gpu_low_count.pop(gpu, None)
                self.release_gpu_next_check.pop(gpu, None)

    def _reset_release_command_alert_state(self):
        for gpu in self._release_target_gpus():
            self.release_gpu_low_count[gpu] = 0
            self.release_gpu_next_check[gpu] = 0.0

    def _release_command_cfg(self) -> dict:
        return {
            'release_command_enabled': self.release_command_enabled,
            'release_command_notify_enabled': self.release_command_notify_enabled,
            'release_command_launcher': self.release_command_launcher,
            'release_command_tmux_enabled': self.release_command_tmux_enabled,
            'release_command_mem_threshold_mib': self.release_command_mem_threshold_mib,
            'release_command_check_interval': self.release_command_check_interval,
            'release_command_confirm_times': self.release_command_confirm_times,
            'release_command_gpu_settings': self.release_command_gpu_settings,
        }

    def _release_settings_for_gpu(self, gpu: int) -> dict:
        return release_command_settings_for_gpu(self._release_command_cfg(), gpu)

    def _apply_config(self, cfg: dict, initial: bool):
        """Shared config -> attribute assignment for startup and SIGUSR2 reload."""
        self.check_interval = cfg.get('check_interval', self.check_interval)
        self.confirm_times = cfg.get('confirm_times', self.confirm_times)
        self.mem_threshold_mib = cfg.get('mem_threshold_mib', self.mem_threshold_mib)
        self.gpu_mem_monitor_enabled = cfg.get('gpu_mem_monitor_enabled', True)
        self.main_pid_monitor_enabled = cfg.get('main_pid_monitor_enabled', True)
        self.display_hostname = str(cfg.get('display_hostname') or '').strip()
        self.node_role = str(cfg.get('node_role') or 'controller')
        self.release_command_enabled = cfg.get('release_command_enabled', True)
        self.release_command_notify_enabled = cfg.get('release_command_notify_enabled', True)
        self.release_command_launcher = normalize_release_command_launcher(cfg)
        self.release_command_tmux_enabled = self.release_command_launcher == 'tmux'
        raw_release_gpus = cfg.get('release_command_gpus', [])
        self.release_command_gpus = [int(g) for g in raw_release_gpus] if raw_release_gpus else []
        self.release_command_mem_threshold_mib = cfg.get(
            'release_command_mem_threshold_mib',
            cfg.get('mem_threshold_mib', self.release_command_mem_threshold_mib),
        )
        self.release_command_check_interval = cfg.get(
            'release_command_check_interval',
            cfg.get('check_interval', self.release_command_check_interval),
        )
        self.release_command_confirm_times = cfg.get(
            'release_command_confirm_times',
            cfg.get('confirm_times', self.release_command_confirm_times),
        )
        self.release_command_gpu_settings = normalize_release_command_gpu_settings(
            cfg.get('release_command_gpu_settings', {})
        )
        self.release_commands = normalize_release_commands(cfg.get('release_commands', []))
        self.gpu_stuck_settings = normalize_gpu_stuck_settings(cfg.get('gpu_stuck_settings', {}))
        self.gpu_stuck_mem_threshold_mib = _int_setting(
            cfg.get('gpu_stuck_mem_threshold_mib'), STUCK_DEFAULT_MEM_MIB)
        self.gpu_stuck_util_max = _int_setting(
            cfg.get('gpu_stuck_util_max'), STUCK_DEFAULT_UTIL_MAX)
        raw_gpus = cfg.get('gpus', [])
        self.gpus = [int(g) for g in raw_gpus] if raw_gpus else self._detected_gpus(force=True)
        if initial:
            # Environment-provided channels (loaded earlier) win over config.
            if not self.sendkey:
                self.sendkey = cfg.get('sendkey', '')
            if not self.serverchan_keys:
                self.serverchan_keys = cfg.get('serverchan_keys', [])
            if not self.bark_configs:
                self.bark_configs = cfg.get('bark_configs', [])
            self.webhook_configs = cfg.get('webhook_configs', [])
            self.notify_channels_enabled = cfg.get('notify_channels_enabled', {})
            self.notification_channels_source = cfg.get('notification_channels_source', '')
        else:
            self.sendkey = cfg.get('sendkey', self.sendkey)
            self.serverchan_keys = cfg.get('serverchan_keys', self.serverchan_keys)
            self.bark_configs = cfg.get('bark_configs', self.bark_configs)
            self.webhook_configs = cfg.get('webhook_configs', self.webhook_configs)
            self.notify_channels_enabled = cfg.get('notify_channels_enabled', self.notify_channels_enabled)
            self.notification_channels_source = cfg.get(
                'notification_channels_source',
                self.notification_channels_source,
            )

    def load_config(self):
        cfg = load_config_file(self.config_file)
        self._apply_config(cfg, initial=True)
        watch_pids_cfg = cfg.get('watch_pids', [])
        for wp in watch_pids_cfg:
            pid = int(wp['pid'])
            if pid not in self.watch_pid_miss_count:
                self.watch_pids.append(pid)
                self.watch_pid_miss_count[pid] = 0
                self.watch_pid_notified[pid] = False
        self._load_pid_notes_from_config(cfg)
        self._sync_gpu_state_arrays()
        self._sync_release_gpu_state_arrays()

    def _load_pid_notes_from_config(self, cfg: dict = None):
        if cfg is None:
            cfg = load_config_file(self.config_file)
        self.watch_pid_note = {
            int(wp['pid']): wp.get('note', '')
            for wp in cfg.get('watch_pids', [])
        }

    # ── 信号处理 ──────────────────────────────────────────────────────────────

    def _reload_pids(self, signum, frame):
        self._pending_reload_pids = True

    def _reload_settings(self, signum, frame):
        self._pending_reload_settings = True

    def _consume_queue_file(self, path: str) -> list[str]:
        """Atomically take ownership of a queue file, then read and delete it."""
        tmp = f'{path}.{os.getpid()}.consume'
        try:
            os.replace(path, tmp)
        except OSError:
            return []
        try:
            with open(tmp, encoding='utf-8', errors='replace') as f:
                return f.readlines()
        except OSError:
            return []
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass

    def _add_watch_pid(self, pid: int):
        self.watch_pids.append(pid)
        self.watch_pid_miss_count[pid] = 0
        self.watch_pid_notified[pid] = False
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        print(f'[{ts}] 动态加入 WATCH_PID: {pid}', flush=True)

    def _remove_watch_pid(self, pid: int):
        if pid in self.watch_pids:
            self.watch_pids.remove(pid)
        for d in (self.watch_pid_miss_count, self.watch_pid_notified,
                  self.watch_pid_last_psfp, self.watch_pid_last_cmd,
                  self.watch_pid_note, self.watch_pid_start_time):
            d.pop(pid, None)
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        print(f'[{ts}] 已移除 WATCH_PID: {pid}', flush=True)

    def _sync_watch_pids_with_config(self, cfg: dict):
        """SQLite is authoritative: add missing and drop no-longer-configured PIDs."""
        configured = []
        for wp in cfg.get('watch_pids', []):
            try:
                pid = int(wp['pid'])
            except (KeyError, TypeError, ValueError):
                continue
            if pid not in configured:
                configured.append(pid)
        for pid in configured:
            if pid not in self.watch_pid_miss_count:
                self._add_watch_pid(pid)
        for pid in list(self.watch_pids):
            if pid not in configured:
                self._remove_watch_pid(pid)

    def _do_reload_pids(self):
        for line in self._consume_queue_file(self.watch_queue_file):
            line = line.strip()
            if not line.isdigit():
                continue
            pid = int(line)
            if pid in self.watch_pid_miss_count:
                continue
            self._add_watch_pid(pid)
        cfg = load_config_file(self.config_file)
        self._sync_watch_pids_with_config(cfg)
        self._load_pid_notes_from_config(cfg)

    def _do_reload_settings(self):
        cfg = load_config_file(self.config_file)
        if cfg is not None:
            prev_mem_threshold = self.mem_threshold_mib
            prev_check_interval = self.check_interval
            prev_confirm_times = self.confirm_times
            prev_enabled = self.gpu_mem_monitor_enabled
            prev_main_pid_enabled = self.main_pid_monitor_enabled
            prev_release_command_enabled = self.release_command_enabled
            prev_release_notify_enabled = self.release_command_notify_enabled
            prev_release_launcher = self.release_command_launcher
            prev_release_tmux_enabled = self.release_command_tmux_enabled
            prev_release_gpus = list(self.release_command_gpus)
            prev_release_mem_threshold = self.release_command_mem_threshold_mib
            prev_release_check_interval = self.release_command_check_interval
            prev_release_confirm_times = self.release_command_confirm_times
            prev_release_gpu_settings = dict(self.release_command_gpu_settings)
            prev_release_commands = list(self.release_commands)
            prev_gpus = list(self.gpus)
            self._apply_config(cfg, initial=False)
            self._sync_gpu_state_arrays()
            self._sync_release_gpu_state_arrays()
            if (
                prev_enabled != self.gpu_mem_monitor_enabled
                or prev_mem_threshold != self.mem_threshold_mib
                or prev_confirm_times != self.confirm_times
                or prev_check_interval != self.check_interval
                or prev_gpus != self.gpus
            ):
                self._reset_gpu_mem_alert_state()
            if (
                prev_release_command_enabled != self.release_command_enabled
                or prev_release_notify_enabled != self.release_command_notify_enabled
                or prev_release_launcher != self.release_command_launcher
                or prev_release_tmux_enabled != self.release_command_tmux_enabled
                or prev_release_gpus != self.release_command_gpus
                or prev_release_mem_threshold != self.release_command_mem_threshold_mib
                or prev_release_confirm_times != self.release_command_confirm_times
                or prev_release_check_interval != self.release_command_check_interval
                or prev_release_gpu_settings != self.release_command_gpu_settings
                or prev_release_commands != self.release_commands
            ):
                self._reset_release_command_alert_state()
            if prev_main_pid_enabled != self.main_pid_monitor_enabled or prev_gpus != self.gpus:
                self._reset_main_pid_state()
            self._settings_reloaded = True
            ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            release_gpu_text = self.release_command_gpus if self.release_command_gpus else '全部'
            print(
                f'[{ts}] 已重新加载配置: GPUs={self.gpus} 阈值={self.mem_threshold_mib} '
                f'间隔={self.check_interval} 确认={self.confirm_times} '
                f'显存监控={self.gpu_mem_monitor_enabled} 主PID监控={self.main_pid_monitor_enabled} '
                f'任务队列={self.release_command_enabled} 任务GPU={release_gpu_text} '
                f'启动器={self.release_command_launcher} tmux={self.release_command_tmux_enabled} '
                f'空闲阈值={self.release_command_mem_threshold_mib} '
                f'任务间隔={self.release_command_check_interval} '
                f'空闲确认={self.release_command_confirm_times} '
                f'任务GPU预设={len(self.release_command_gpu_settings)} '
                f'任务通知={self.release_command_notify_enabled}',
                flush=True,
            )
            if prev_release_command_enabled != self.release_command_enabled:
                print(
                    f'[{ts}] 任务队列已{"启用" if self.release_command_enabled else "停用"}',
                    flush=True,
                )

        for line in self._consume_queue_file(self.remove_queue_file):
            line = line.strip()
            if not line.isdigit():
                continue
            self._remove_watch_pid(int(line))

        if cfg is None:
            cfg = load_config_file(self.config_file)
        self._sync_watch_pids_with_config(cfg)
        self._load_pid_notes_from_config(cfg)

    def _handle_term(self, signum, frame):
        self._running = False
        self._exit_reason = 'signal'
        self._received_signal = signum
        self._exit_detail = signal.Signals(signum).name
        self._exit_code = 143 if signum == signal.SIGTERM else 130

    def _notify_cfg(self) -> dict:
        return notifier.effective_channel_config({
            'sendkey': self.sendkey,
            'serverchan_keys': self.serverchan_keys,
            'bark_configs': self.bark_configs,
            'webhook_configs': self.webhook_configs,
            'notify_channels_enabled': self.notify_channels_enabled,
            'notification_channels_source': self.notification_channels_source,
            'display_hostname': self.display_hostname,
        })

    def _clear_stop_context(self):
        try:
            os.remove(self.stop_context_file)
        except OSError:
            pass

    def _load_stop_context(self):
        try:
            with open(self.stop_context_file, encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            data = None
        self._clear_stop_context()
        if not isinstance(data, dict):
            return None
        if data.get('pid') not in (None, os.getpid()):
            return None
        return data

    def mark_abnormal_exit(self, detail: str):
        self._exit_reason = 'abnormal_exit'
        self._exit_detail = detail.strip()

    def _on_exit(self):
        if self._exit_sent:
            return
        self._exit_sent = True
        try:
            os.remove(self.pid_file)
        except OSError:
            pass
        stop_context = self._load_stop_context()
        if stop_context and stop_context.get('silent') is True:
            # A planned restart (e.g. deploying an upgrade) asked not to push.
            return
        title = None
        content = None
        event_type = 'info'
        host_label = _display_hostname(self._notify_cfg())
        if stop_context:
            operator = stop_context.get('operator') or '未知'
            source = stop_context.get('source') or '未知来源'
            requested_at = stop_context.get('requested_at') or '未知时间'
            tty = stop_context.get('tty') or '无 TTY'
            title = f'监控脚本被管理员停止 [{host_label}]'
            content = (
                f'## 监控脚本被主动停止 — {host_label}\n\n'
                f'- PID: `{os.getpid()}`\n'
                f'- 操作者: `{operator}`\n'
                f'- 来源: `{source}`\n'
                f'- TTY: `{tty}`\n'
                f'- 请求时间: `{requested_at}`\n'
                f'- 信号: `{self._exit_detail or "未知"}`\n'
            )
            event_type = 'admin_stop'
        elif self._exit_reason == 'signal':
            title = f'监控脚本收到外部停止信号 [{host_label}]'
            content = (
                f'## 监控脚本收到外部停止信号 — {host_label}\n\n'
                f'- PID: `{os.getpid()}`\n'
                f'- 信号: `{self._exit_detail or "未知"}`\n'
                f'- 说明: `未检测到来自 manage.sh 的停机上下文，操作者未知`\n'
            )
            event_type = 'stop'
        elif self._exit_reason == 'abnormal_exit':
            title = f'监控脚本异常退出 [{host_label}]'
            content = (
                f'## 监控脚本异常退出 — {host_label}\n\n'
                f'- PID: `{os.getpid()}`\n'
                f'- 时间: `{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}`\n\n'
                f'### 错误信息\n```\n{self._exit_detail or "未知异常"}\n```'
            )
            event_type = 'crash'
        else:
            title = f'监控脚本已退出 [{host_label}]'
            content = (
                f'## 监控脚本已退出 — {host_label}\n\n'
                f'- PID: `{os.getpid()}`\n'
                f'- 退出原因: `{self._exit_reason}`\n'
            )
        self.send_notification(title, content, event_type)
        # Flush earlier pending jobs plus this one within one bounded wait.
        self._drain_notifications(NOTIFY_EXIT_WAIT_SECONDS)

    # ── 通知 ──────────────────────────────────────────────────────────────────

    def _notify_worker(self):
        while True:
            job = self._notify_queue.get()
            try:
                cfg, title, content, event_type = job
                notifier.send_all(
                    cfg, title, content,
                    log_file=self.log_file, event_type=event_type,
                )
            except Exception:
                print(
                    f'[{now_text()}] 通知发送异常:\n{traceback.format_exc()}',
                    file=sys.stderr, flush=True,
                )
            finally:
                with self._notify_cond:
                    self._notify_pending -= 1
                    self._notify_cond.notify_all()

    def send_notification(self, title: str, content: str, event_type: str = 'info'):
        # Channels can take ~15s each; never block the main loop on them.
        job = (self._notify_cfg(), title, content, event_type)
        with self._notify_cond:
            self._notify_pending += 1
            if self._notify_thread is None or not self._notify_thread.is_alive():
                self._notify_thread = threading.Thread(
                    target=self._notify_worker, name='notify-worker', daemon=True,
                )
                self._notify_thread.start()
        self._notify_queue.put(job)

    def check_boot_notification(self):
        """Send a reminder once per boot, when the monitor starts right after it."""
        boot_id = _read_boot_id()
        if not boot_id:
            return
        marker = runtime_path(self.script_dir, 'last_boot_id')
        try:
            with open(marker) as f:
                if f.read().strip() == boot_id:
                    return
        except OSError:
            pass
        tmp = marker + '.tmp'
        with open(tmp, 'w') as f:
            f.write(boot_id + '\n')
        os.replace(tmp, marker)
        uptime = _uptime_seconds()
        if uptime is None or uptime > BOOT_NOTIFY_MAX_UPTIME_SECONDS:
            return
        host_label = _display_hostname({'display_hostname': self.display_hostname})
        booted_at = datetime.fromtimestamp(time.time() - uptime).strftime('%Y-%m-%d %H:%M:%S')
        gpu_text = '、'.join(
            f'GPU {g}' + (f' {self.gpu_name[g]}' if self.gpu_name.get(g) else '') for g in self.gpus
        ) or '未检测到'
        pending = sum(1 for c in self.release_commands if c.get('status') == 'pending')
        interrupted = sum(1 for c in self.release_commands if c.get('status') == 'running')
        content = (
            f'## 服务器已开机 — {host_label}\n\n'
            f'- 开机时间: `{booted_at}`\n'
            f'- 显卡: {gpu_text}\n'
            f'- 排队中的任务: {pending} 个\n'
        )
        if interrupted:
            content += f'- 关机前仍在运行的任务: {interrupted} 个（已随关机中断，请检查）\n'
        job = (self._notify_cfg(), f'服务器已开机 [{host_label}]', content)
        threading.Thread(target=self._send_boot_notification, args=job,
                         name='boot-notify', daemon=True).start()

    def _send_boot_notification(self, cfg, title, content):
        # The network is often not up yet right after boot; retry while every
        # channel fails, and record only the final outcome.
        results = []
        for attempt in range(BOOT_NOTIFY_ATTEMPTS):
            try:
                results = notifier.send_all(cfg, title, content)
            except Exception:
                results = []
            if not results or any(r.get('send_success') for r in results):
                break
            if attempt + 1 < BOOT_NOTIFY_ATTEMPTS:
                time.sleep(BOOT_NOTIFY_RETRY_SECONDS)
        try:
            record_notification_event(
                self.log_file, occurred_at=now_text(), event_type='boot',
                title=title, content=content, deliveries=results,
            )
        except Exception:
            print(f'[{now_text()}] 开机提醒记录失败:\n{traceback.format_exc()}', file=sys.stderr, flush=True)

    def _drain_notifications(self, timeout: float = NOTIFY_EXIT_WAIT_SECONDS) -> bool:
        """Wait until queued notifications are sent; False if the wait timed out."""
        deadline = time.monotonic() + timeout
        with self._notify_cond:
            while self._notify_pending > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._notify_cond.wait(remaining)
        return True

    # ── GPU 空闲任务队列 ────────────────────────────────────────────────────

    def _release_command_log_path(self, command_id: str) -> str:
        safe_id = release_command_safe_id(command_id)
        log_dir = runtime_path(self.script_dir, 'command_logs')
        os.makedirs(log_dir, exist_ok=True)
        return os.path.join(log_dir, f'{safe_id}.log')

    def _tail_file(self, path: str, limit: int = 4000) -> str:
        try:
            with open(path, 'rb') as f:
                f.seek(0, os.SEEK_END)
                size = f.tell()
                f.seek(max(0, size - limit))
                data = f.read().decode('utf-8', errors='replace')
            return data[-limit:].strip()
        except OSError:
            return ''

    def _watch_pid_alive(self, pid: int) -> bool:
        if not _pid_alive(pid):
            return False
        expected = self.watch_pid_start_time.get(pid)
        current = _pid_start_time(pid)
        return expected is None or current == expected

    def _release_command_aux_path(self, command_id: str, suffix: str) -> str:
        return self._release_command_log_path(command_id) + suffix

    def _read_int_file(self, path: str):
        try:
            with open(path, encoding='utf-8') as f:
                value = f.read().strip()
            return int(value) if value else None
        except (OSError, ValueError):
            return None

    def _start_detached_release_command(self, command_text: str, log_path: str,
                                        started_at: str, gpu: int, used_mib: int,
                                    gpus: list[int] | None = None) -> dict:
        exit_code_file = log_path + '.exit'
        try:
            os.remove(exit_code_file)
        except OSError:
            pass
        wrapper = f"""
set +e
COMMAND={shlex.quote(command_text)}
EXIT_FILE={shlex.quote(exit_code_file)}
cd {shlex.quote(self.script_dir)}
{_gpu_env_script(gpus or [gpu], command_text)}
/bin/bash -lc "$COMMAND"
code=$?
tmp="$EXIT_FILE.tmp.$$"
printf '%s\n' "$code" > "$tmp"
mv -f "$tmp" "$EXIT_FILE"
exit "$code"
""".strip()
        with open(log_path, 'a', encoding='utf-8', buffering=1) as log:
            log.write(f'\n===== vioran task start {started_at} =====\n')
            log.write(f'launcher=detached host={HOSTNAME_TAG} gpu={gpu} visible={_gpu_list_text(gpus or [gpu])} used_mib={used_mib}\n')
            log.write(command_text + '\n\n')
            proc = subprocess.Popen(
                ['/bin/bash', '-lc', wrapper],
                cwd=self.script_dir,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                pgid = os.getpgid(proc.pid)
            except OSError:
                pgid = None
        return {
            'wait_proc': proc,
            'pid': proc.pid,
            'pgid': pgid,
            'launcher': 'detached',
            'terminal_session': '',
            'terminal_pane': '',
            'tmux_session': '',
            'tmux_pane': '',
            'zellij_session': '',
            'zellij_pane': '',
            'exit_code_file': exit_code_file,
        }

    def _start_tmux_release_command(self, command_id: str, command_text: str, log_path: str,
                                    started_at: str, gpu: int, used_mib: int,
                                gpus: list[int] | None = None) -> dict:
        tmux = shutil.which('tmux')
        if not tmux:
            raise FileNotFoundError('tmux not found')

        session = release_terminal_session_name(command_id)
        safe_id = session.removeprefix('vioran_')
        channel = f'vioran_done_{safe_id}_{int(time.time())}'
        pid_file = self._release_command_aux_path(command_id, '.pid')
        pgid_file = self._release_command_aux_path(command_id, '.pgid')
        exit_code_file = self._release_command_aux_path(command_id, '.exit')
        for path in (pid_file, pgid_file, exit_code_file):
            try:
                os.remove(path)
            except OSError:
                pass

        wrapper = f"""
set -u
LOG={shlex.quote(log_path)}
PID_FILE={shlex.quote(pid_file)}
PGID_FILE={shlex.quote(pgid_file)}
EXIT_FILE={shlex.quote(exit_code_file)}
CHANNEL={shlex.quote(channel)}
COMMAND={shlex.quote(command_text)}
TMUX={shlex.quote(tmux)}
cd {shlex.quote(self.script_dir)}
{_gpu_env_script(gpus or [gpu], command_text)}
exec > >(tee -a "$LOG") 2>&1
echo
echo "===== vioran task start {started_at} ====="
echo "launcher=tmux host={HOSTNAME_TAG} gpu={gpu} visible={_gpu_list_text(gpus or [gpu])} used_mib={used_mib}"
echo "$COMMAND"
echo
/bin/bash -lc "$COMMAND" &
child=$!
echo "$child" > "$PID_FILE"
pgid="$(ps -o pgid= -p "$child" 2>/dev/null | tr -d '[:space:]' || true)"
if [ -n "$pgid" ]; then echo "$pgid" > "$PGID_FILE"; fi
wait "$child"
code=$?
echo "$code" > "$EXIT_FILE"
"$TMUX" wait-for -S "$CHANNEL" >/dev/null 2>&1 || true
exit "$code"
""".strip()

        subprocess.run(
            [tmux, 'new-session', '-d', '-s', session, '-c', self.script_dir,
             f'/bin/bash -lc {shlex.quote(wrapper)}'],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        pane_result = subprocess.run(
            [tmux, 'display-message', '-p', '-t', session, '#{pane_id}'],
            capture_output=True,
            text=True,
            timeout=5,
        )
        pane = pane_result.stdout.strip() if pane_result.returncode == 0 else ''
        wait_proc = subprocess.Popen(
            [tmux, 'wait-for', channel],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        pid = None
        pgid = None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            pid = self._read_int_file(pid_file)
            pgid = self._read_int_file(pgid_file)
            if pid:
                break
            time.sleep(0.05)
        if pid and pgid is None:
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None

        return {
            'wait_proc': wait_proc,
            'pid': pid,
            'pgid': pgid,
            'launcher': 'tmux',
            'terminal_session': session,
            'terminal_pane': pane,
            'tmux_session': session,
            'tmux_pane': pane,
            'zellij_session': '',
            'zellij_pane': '',
            'exit_code_file': exit_code_file,
        }

    def _start_zellij_release_command(self, command_id: str, command_text: str, log_path: str,
                                      started_at: str, gpu: int, used_mib: int,
                                  gpus: list[int] | None = None) -> dict:
        zellij = shutil.which('zellij')
        if not zellij:
            raise FileNotFoundError('zellij not found')

        session = release_terminal_session_name(command_id)
        pid_file = self._release_command_aux_path(command_id, '.pid')
        pgid_file = self._release_command_aux_path(command_id, '.pgid')
        exit_code_file = self._release_command_aux_path(command_id, '.exit')
        layout_file = self._release_command_aux_path(command_id, '.zellij.kdl')
        for path in (pid_file, pgid_file, exit_code_file, layout_file):
            try:
                os.remove(path)
            except OSError:
                pass

        wrapper = f"""
set -u
LOG={shlex.quote(log_path)}
PID_FILE={shlex.quote(pid_file)}
PGID_FILE={shlex.quote(pgid_file)}
EXIT_FILE={shlex.quote(exit_code_file)}
COMMAND={shlex.quote(command_text)}
cd {shlex.quote(self.script_dir)}
{_gpu_env_script(gpus or [gpu], command_text)}
exec > >(tee -a "$LOG") 2>&1
echo
echo "===== vioran task start {started_at} ====="
echo "launcher=zellij host={HOSTNAME_TAG} gpu={gpu} visible={_gpu_list_text(gpus or [gpu])} used_mib={used_mib}"
echo "$COMMAND"
echo
/bin/bash -lc "$COMMAND" &
child=$!
echo "$child" > "$PID_FILE"
pgid="$(ps -o pgid= -p "$child" 2>/dev/null | tr -d '[:space:]' || true)"
if [ -n "$pgid" ]; then echo "$pgid" > "$PGID_FILE"; fi
wait "$child"
code=$?
echo "$code" > "$EXIT_FILE"
exit "$code"
""".strip()
        layout = (
            'layout {\n'
            f'  pane command="/bin/bash" name={_kdl_string(command_id)} close_on_exit=true {{\n'
            f'    cwd {_kdl_string(self.script_dir)}\n'
            f'    args "-lc" {_kdl_string(wrapper)}\n'
            '  }\n'
            '}\n'
        )
        with open(layout_file, 'w', encoding='utf-8') as f:
            f.write(layout)
        os.chmod(layout_file, 0o600)

        wait_proc = subprocess.Popen(
            [zellij, '--session', session, '--new-session-with-layout', layout_file],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        pid = None
        pgid = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            pid = self._read_int_file(pid_file)
            pgid = self._read_int_file(pgid_file)
            if pid:
                break
            if wait_proc.poll() is not None:
                raise RuntimeError(f'zellij exited before task started: code={wait_proc.returncode}')
            time.sleep(0.05)
        if not pid:
            try:
                wait_proc.terminate()
            except OSError:
                pass
            raise RuntimeError('zellij session did not start task before timeout')
        if pgid is None:
            try:
                pgid = os.getpgid(pid)
            except OSError:
                pgid = None

        return {
            'wait_proc': wait_proc,
            'pid': pid,
            'pgid': pgid,
            'launcher': 'zellij',
            'terminal_session': session,
            'terminal_pane': '',
            'tmux_session': '',
            'tmux_pane': '',
            'zellij_session': session,
            'zellij_pane': '',
            'exit_code_file': exit_code_file,
        }

    def _release_task_state(self, item: dict) -> str:
        """Return 'exited' (exit code recorded), 'alive' or 'dead' for a running task."""
        exit_code_file = item.get('exit_code_file', '')
        if exit_code_file and self._read_int_file(exit_code_file) is not None:
            return 'exited'
        pid = item.get('pid')
        if pid and _pid_alive(pid):
            expected = item.get('pid_start_time') or ''
            if not expected or _pid_start_time(pid) == expected:
                return 'alive'
        return 'dead'

    def _reconcile_release_commands_locked(self, force=False):
        now_mono = time.monotonic()
        # Re-reading the config every tick is only needed while a task may be
        # finishing; when nothing is running, refresh at a slower pace.
        if (
            not force
            and self._last_reconcile_read is not None
            and not any(i.get('status') == 'running' for i in self.release_commands)
            and now_mono - self._last_reconcile_read < IDLE_RECONCILE_SECONDS
        ):
            return
        self._last_reconcile_read = now_mono
        snapshot = normalize_release_commands(
            load_config_file(self.config_file).get('release_commands', [])
        )
        eligible_ids = set()
        running_ids = set()
        for item in snapshot:
            if item.get('status') != 'running':
                continue
            command_id = item.get('id', '')
            running_ids.add(command_id)
            task_state = self._release_task_state(item)
            if task_state == 'alive':
                self.release_command_dead_since.pop(command_id, None)
                continue
            if task_state == 'exited' or not item.get('exit_code_file', ''):
                eligible_ids.add(command_id)
                continue
            # tmux/zellij's child can disappear just before its wrapper writes
            # the exit file. Require a short stable-dead period before failure.
            dead_since = self.release_command_dead_since.setdefault(command_id, now_mono)
            if now_mono - dead_since >= 2.0:
                eligible_ids.add(command_id)
        for command_id in list(self.release_command_dead_since):
            if command_id not in running_ids:
                self.release_command_dead_since.pop(command_id, None)
        # The queue tick runs every second. Avoid rewriting/fsyncing config when
        # every running process is still alive.
        if not eligible_ids:
            self.release_commands = snapshot
            return

        def reconcile(cfg):
            queue = normalize_release_commands(cfg.get('release_commands', []))
            for item in queue:
                if item.get('status') != 'running':
                    continue
                if item.get('id') not in eligible_ids:
                    continue
                if self._release_task_state(item) == 'alive':
                    continue
                exit_code = self._read_int_file(item.get('exit_code_file', ''))
                item['status'] = 'success' if exit_code == 0 else 'failed'
                item['finished_at'] = item.get('finished_at') or now_text()
                item['exit_code'] = exit_code if exit_code is not None else item.get('exit_code')
                self.release_command_dead_since.pop(item.get('id', ''), None)
            cfg['release_commands'] = queue
            return queue

        queue = mutate_config_file(self.config_file, reconcile)
        self.release_commands = queue

    def _finish_release_command(self, command_id: str, proc: subprocess.Popen, log_path: str,
                                command_text: str, display_pid=None, exit_code_file: str = ''):
        if exit_code_file:
            exit_code = None
            while True:
                recorded_exit = self._read_int_file(exit_code_file)
                if recorded_exit is not None:
                    exit_code = recorded_exit
                    if proc.poll() is None:
                        try:
                            proc.terminate()
                        except OSError:
                            pass
                    break
                if proc.poll() is not None:
                    exit_code = proc.returncode
                    break
                time.sleep(0.5)
            if exit_code is None:
                exit_code = 1
        else:
            exit_code = proc.wait()
        finished_at = now_text()
        status = 'success' if exit_code == 0 else 'failed'
        pgid = None
        launcher = 'detached'
        terminal_session = ''
        terminal_pane = ''
        tmux_session = ''
        tmux_pane = ''
        zellij_session = ''
        zellij_pane = ''
        trigger_gpu = None
        trigger_mem_mib = None
        started_at = ''
        detail_cfg = {}
        notify_enabled = self.release_command_notify_enabled
        display_pid = display_pid or proc.pid
        with self._release_command_lock:
            result = {}

            def finish(cfg):
                nonlocal notify_enabled
                queue = normalize_release_commands(cfg.get('release_commands', []))
                result['queue'] = queue
                result['cfg'] = dict(cfg)
                for item in queue:
                    if item.get('id') == command_id:
                        result['item'] = dict(item)
                        # A user may have explicitly requeued/changed the task
                        # while its old process was exiting; never overwrite that
                        # newer state with the stale completion callback.
                        if item.get('status') == 'running':
                            item['status'] = status
                            item['exit_code'] = exit_code
                            item['finished_at'] = finished_at
                        break
                cfg['release_commands'] = queue
                result['cfg'] = dict(cfg)
                return queue

            queue = mutate_config_file(self.config_file, finish)
            saved_item = result.get('item', {})
            pgid = saved_item.get('pgid')
            launcher = saved_item.get('launcher') or launcher
            terminal_session = saved_item.get('terminal_session') or ''
            terminal_pane = saved_item.get('terminal_pane') or ''
            tmux_session = saved_item.get('tmux_session') or ''
            tmux_pane = saved_item.get('tmux_pane') or ''
            zellij_session = saved_item.get('zellij_session') or ''
            zellij_pane = saved_item.get('zellij_pane') or ''
            trigger_gpu = saved_item.get('trigger_gpu')
            trigger_mem_mib = saved_item.get('trigger_mem_mib')
            started_at = saved_item.get('started_at') or ''
            detail_cfg = result.get('cfg', {})
            self.release_commands = queue
            if isinstance(trigger_gpu, int) and not isinstance(trigger_gpu, bool):
                notify_enabled = release_command_settings_for_gpu(detail_cfg, trigger_gpu)['notify_enabled']

        # Read extra bytes: progress bars can fill the last few KB with noise.
        raw_tail = self._tail_file(log_path, 65536)
        tail = clean_log_tail(raw_tail)
        title = f'{_display_hostname(detail_cfg)}-GPU任务{"已结束" if status == "success" else "失败"}'
        content = (
            f'## {title}\n\n'
            f'- 显卡 ID: `{trigger_gpu if trigger_gpu is not None else "未知"}`\n'
            f'- 任务 ID: `{command_id}`\n'
            f'- 进程 ID: `{display_pid}`\n'
            f'- 启动时间: `{started_at or "未知"}`\n'
            f'- 结束时间: `{finished_at}`\n'
            f'- 启动前显存占用: `{trigger_mem_mib if trigger_mem_mib is not None else "未知"} MiB`\n'
            f'- 启动方式: `{_release_launcher_label(launcher)}`\n'
            f'- 进程组 PGID: `{pgid if pgid is not None else "未知"}`\n'
            f'- 退出码: `{exit_code}`\n'
            f'- 状态: `{"成功" if status == "success" else "失败"}`\n'
            f'- 日志文件: `{log_path}`\n\n'
        )
        if status != 'success':
            key_errors = extract_key_errors(raw_tail)
            hint = failure_hint(exit_code, raw_tail)
            if key_errors:
                content += '### 关键报错\n```\n' + '\n'.join(key_errors) + '\n```\n\n'
            if hint:
                content += f'**可能原因：** {hint}\n\n'
        content += (
            f'### 启动命令\n```\n{command_text}\n```'
        ) + _task_detail_link(detail_cfg, command_id, trigger_gpu)
        if tmux_session:
            content += f'\n\n### tmux\n```\ntmux attach -t {tmux_session}\n```'
        if tmux_pane:
            content += f'\n\n- tmux pane: `{tmux_pane}`'
        if zellij_session:
            content += f'\n\n### zellij\n```\nzellij attach {zellij_session}\n```'
        if zellij_pane:
            content += f'\n\n- zellij pane: `{zellij_pane}`'
        if terminal_session and launcher not in ('tmux', 'zellij'):
            content += f'\n\n- terminal session: `{terminal_session}`'
        if terminal_pane and launcher not in ('tmux', 'zellij'):
            content += f'\n\n- terminal pane: `{terminal_pane}`'
        if tail:
            content += f'\n\n### 日志尾部\n```\n{tail}\n```'
        if notify_enabled:
            self.send_notification(title, content, 'command')
        print(
            f'[{finished_at}] 任务结束: id={command_id} pid={display_pid} exit={exit_code}',
            flush=True,
        )

    def _start_next_release_command(self, gpu: int, used_mib: int, detected_at: str,
                                    idle_gpus=None, command_id: str | None = None,
                                    bypass_enabled: bool = False):
        idle_gpus = set(idle_gpus or ()) | {gpu}
        settings = self._release_settings_for_gpu(gpu)
        if not bypass_enabled and not settings['enabled']:
            return 'disabled'

        with self._release_command_lock:
            self._reconcile_release_commands_locked(force=True)
            started_at = now_text()
            claim = {}

            def claim_next(cfg):
                queue = normalize_release_commands(cfg.get('release_commands', []))
                claim['queue'] = queue
                claim['cfg'] = dict(cfg)
                running = [item for item in queue if item.get('status') == 'running']

                def busy(g):
                    return any(release_command_occupies_gpu(item, g) for item in running)

                def launchable(item):
                    # A multi-GPU task waits until every one of its GPUs is idle.
                    launch_gpus = release_command_launch_gpus(item, gpu)
                    return all(g in idle_gpus and not busy(g) for g in launch_gpus)

                if command_id is not None:
                    item = next((item for item in queue if item.get('id') == command_id), None)
                    if item is not None:
                        item['start_now'] = False
                        item['start_now_gpu'] = None
                    if item is None or item.get('status', 'pending') != 'pending':
                        claim['result'] = 'no_pending'
                        cfg['release_commands'] = queue
                        return
                    if busy(gpu) or not launchable(item):
                        item['start_now_error'] = (
                            f'{detected_at} 立即开始未执行：目标 GPU 上已有其他任务先启动了，'
                            '任务继续排队'
                        )
                        claim['result'] = 'running'
                        cfg['release_commands'] = queue
                        return
                else:
                    if busy(gpu):
                        claim['result'] = 'running'
                        cfg['release_commands'] = queue
                        return
                    item = next((item for item in queue
                                 if item.get('status', 'pending') == 'pending'
                                 and item.get('paused') is not True
                                 and release_command_matches_gpu(item, gpu)
                                 and launchable(item)), None)
                    if item is None:
                        claim['result'] = 'no_pending'
                        cfg['release_commands'] = queue
                        return
                # Claim atomically before starting the process. This keeps a second
                # monitor/config writer from selecting the same pending task.
                item['status'] = 'running'
                item['paused'] = False
                item['start_now'] = False
                item['start_now_gpu'] = None
                item['start_now_error'] = ''
                item['started_at'] = started_at
                item['finished_at'] = ''
                # The monitor PID is a short-lived lease during process launch.
                # Another monitor can reconcile it if this process crashes.
                item['pid'] = os.getpid()
                item['pid_start_time'] = _pid_start_time(os.getpid()) or ''
                item['exit_code_file'] = ''
                item['exit_code'] = None
                item['trigger_gpu'] = gpu
                item['trigger_mem_mib'] = used_mib
                item['assigned_gpus'] = release_command_launch_gpus(item, gpu)
                claim['item'] = dict(item)
                claim['result'] = 'claimed'
                cfg['release_commands'] = queue
                claim['cfg'] = dict(cfg)

            mutate_config_file(self.config_file, claim_next)
            queue = claim.get('queue', [])
            self.release_commands = queue
            if claim.get('result') != 'claimed':
                return claim.get('result', 'no_pending')

            cfg = claim['cfg']
            item = claim['item']
            command_id = item['id']
            command_text = item['command']
            assigned_gpus = item.get('assigned_gpus') or [gpu]
            log_path = self._release_command_log_path(command_id)
            launcher_warning = ''
            launcher_mode = settings['launcher']
            try:
                if launcher_mode == 'tmux':
                    if shutil.which('tmux'):
                        try:
                            start_info = self._start_tmux_release_command(
                                command_id, command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                            )
                        except Exception as tmux_exc:
                            launcher_warning = f'tmux 启动失败，已回退后台日志模式：{tmux_exc}'
                            start_info = self._start_detached_release_command(
                                command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                            )
                    else:
                        launcher_warning = 'tmux 未安装，已回退后台日志模式'
                        start_info = self._start_detached_release_command(
                            command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                        )
                elif launcher_mode == 'zellij':
                    if shutil.which('zellij'):
                        try:
                            start_info = self._start_zellij_release_command(
                                command_id, command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                            )
                        except Exception as zellij_exc:
                            launcher_warning = f'zellij 启动失败，已回退后台日志模式：{zellij_exc}'
                            start_info = self._start_detached_release_command(
                                command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                            )
                    else:
                        launcher_warning = 'zellij 未安装，已回退后台日志模式'
                        start_info = self._start_detached_release_command(
                            command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                        )
                else:
                    start_info = self._start_detached_release_command(
                        command_text, log_path, started_at, gpu, used_mib,
                                gpus=assigned_gpus,
                    )
            except Exception as exc:
                def fail_claim(current_cfg):
                    current_queue = normalize_release_commands(current_cfg.get('release_commands', []))
                    for current in current_queue:
                        if current.get('id') == command_id and current.get('status') == 'running':
                            current.update({
                                'status': 'failed', 'started_at': started_at,
                                'finished_at': now_text(), 'launcher': 'detached',
                                'pid': None, 'pid_start_time': '', 'pgid': None,
                                'terminal_session': '',
                                'terminal_pane': '', 'tmux_session': '', 'tmux_pane': '',
                                'zellij_session': '', 'zellij_pane': '', 'exit_code': None,
                                'exit_code_file': '', 'trigger_gpu': gpu,
                                'trigger_mem_mib': used_mib, 'log_file': log_path,
                            })
                            break
                    current_cfg['release_commands'] = current_queue
                    return current_queue, dict(current_cfg)

                queue, cfg = mutate_config_file(self.config_file, fail_claim)
                self.release_commands = queue
                content = (
                    f'## {_display_hostname(cfg)}-GPU任务启动失败\n\n'
                    f'- 显卡 ID: `{gpu}`\n'
                    f'- 任务 ID: `{command_id}`\n'
                    f'- 进程 ID: `未知`\n'
                    f'- 启动时间: `{started_at}`\n'
                    f'- 启动前显存占用: `{used_mib} MiB`\n'
                    f'- 日志文件: `{log_path}`\n\n'
                    f'### 错误\n```\n{exc}\n```\n\n'
                    f'### 启动命令\n```\n{command_text}\n```'
                ) + _task_detail_link(cfg, command_id, gpu)
                if settings['notify_enabled']:
                    self.send_notification(
                        f'{_display_hostname(cfg)}-GPU任务启动失败',
                        content,
                        'command',
                    )
                return 'failed'

            proc = start_info['wait_proc']
            launcher = start_info.get('launcher') or 'detached'
            display_pid = start_info.get('pid')
            pgid = start_info.get('pgid')
            terminal_session = start_info.get('terminal_session', '')
            terminal_pane = start_info.get('terminal_pane', '')
            tmux_session = start_info.get('tmux_session', '')
            tmux_pane = start_info.get('tmux_pane', '')
            zellij_session = start_info.get('zellij_session', '')
            zellij_pane = start_info.get('zellij_pane', '')
            exit_code_file = start_info.get('exit_code_file', '')
            pid_start_time = (_pid_start_time(display_pid) if display_pid else None) or ''

            def record_started(current_cfg):
                current_queue = normalize_release_commands(current_cfg.get('release_commands', []))
                for current in current_queue:
                    if current.get('id') == command_id and current.get('status') == 'running':
                        current.update({
                            'started_at': started_at, 'finished_at': '', 'launcher': launcher,
                            'pid': display_pid, 'pid_start_time': pid_start_time, 'pgid': pgid,
                            'terminal_session': terminal_session, 'terminal_pane': terminal_pane,
                            'tmux_session': tmux_session, 'tmux_pane': tmux_pane,
                            'zellij_session': zellij_session, 'zellij_pane': zellij_pane,
                            'exit_code': None, 'exit_code_file': exit_code_file,
                            'trigger_gpu': gpu, 'trigger_mem_mib': used_mib,
                            'log_file': log_path,
                        })
                        break
                current_cfg['release_commands'] = current_queue
                return current_queue, dict(current_cfg)

            try:
                queue, cfg = mutate_config_file(self.config_file, record_started)
            except Exception as record_exc:
                # Do not leave an untracked process running if publishing its
                # real PID fails after the atomic claim.
                try:
                    if pgid:
                        os.killpg(pgid, signal.SIGTERM)
                    else:
                        proc.terminate()
                except OSError:
                    pass
                try:
                    with open(log_path, 'a', encoding='utf-8') as log:
                        log.write(f'\n[vioran] failed to persist running task: {record_exc}\n')
                except OSError:
                    pass
                try:
                    def mark_publish_failed(current_cfg):
                        current_queue = normalize_release_commands(
                            current_cfg.get('release_commands', [])
                        )
                        for current in current_queue:
                            if current.get('id') == command_id:
                                current['status'] = 'failed'
                                current['finished_at'] = now_text()
                                current['pid'] = None
                                current['pid_start_time'] = ''
                                break
                        current_cfg['release_commands'] = current_queue
                    mutate_config_file(self.config_file, mark_publish_failed)
                except Exception:
                    pass
                print(
                    f'[{now_text()}] 任务启动记录失败，已终止进程: '
                    f'id={command_id} error={record_exc}',
                    file=sys.stderr, flush=True,
                )
                return 'failed'
            self.release_commands = queue

        content = (
            f'## {_display_hostname(cfg)}-GPU任务已启动\n\n'
            f'- 显卡 ID: `{gpu}`\n'
            f'- 可用显卡: `{_gpu_list_text(assigned_gpus)}`\n'
            f'- 任务 ID: `{command_id}`\n'
            f'- 进程 ID: `{display_pid if display_pid is not None else "未知"}`\n'
            f'- 启动时间: `{started_at}`\n'
            f'- 启动前显存占用: `{used_mib} MiB`\n'
            f'- 启动方式: `{_release_launcher_label(launcher)}`\n'
            f'- 进程组 PGID: `{pgid if pgid is not None else "未知"}`\n'
            f'- 日志文件: `{log_path}`\n\n'
            f'### 启动命令\n```\n{command_text}\n```'
        ) + _task_detail_link(cfg, command_id, gpu)
        if launcher_warning:
            content += f'\n\n### 启动提示\n```\n{launcher_warning}\n```'
        if tmux_session:
            content += f'\n\n### tmux\n```\ntmux attach -t {tmux_session}\n```'
        if tmux_pane:
            content += f'\n\n- tmux pane: `{tmux_pane}`'
        if zellij_session:
            content += f'\n\n### zellij\n```\nzellij attach {zellij_session}\n```'
        if zellij_pane:
            content += f'\n\n- zellij pane: `{zellij_pane}`'
        if terminal_session and launcher not in ('tmux', 'zellij'):
            content += f'\n\n- terminal session: `{terminal_session}`'
        if terminal_pane and launcher not in ('tmux', 'zellij'):
            content += f'\n\n- terminal pane: `{terminal_pane}`'
        if settings['notify_enabled']:
            self.send_notification(
                f'{_display_hostname(cfg)}-GPU任务已启动',
                content,
                'command',
            )
        print(
            f'[{started_at}] 任务启动: id={command_id} gpu={gpu} '
            f'launcher={launcher} pid={display_pid} pgid={pgid}',
            flush=True,
        )
        t = threading.Thread(
            target=self._finish_release_command,
            args=(command_id, proc, log_path, command_text, display_pid, exit_code_file),
            daemon=True,
        )
        t.start()
        return 'started'

    # ── GPU 查询 ──────────────────────────────────────────────────────────────

    def query_gpu_info(self, target_gpus=None):
        """返回 (uuid_to_gpu, gpu_mem_used) 两个字典"""
        target = set(self.gpus if target_gpus is None else target_gpus)
        r = _run([
            'nvidia-smi',
            '--query-gpu=index,uuid,memory.used,memory.total,name,utilization.gpu,temperature.gpu',
            '--format=csv,noheader,nounits',
        ])
        uuid_to_gpu: dict[str, int] = {}
        gpu_mem_used: dict[int, int] = {}
        if r.returncode != 0:
            return uuid_to_gpu, gpu_mem_used
        for line in r.stdout.splitlines():
            parts = [p.strip() for p in line.split(',')]
            if len(parts) < 5:
                continue
            idx_s, uuid, mem_s, total_s, name = parts[0], parts[1], parts[2], parts[3], parts[4]
            if not idx_s.isdigit():
                continue
            idx = int(idx_s)
            if idx not in target:
                continue
            uuid_to_gpu[uuid] = idx
            try:
                gpu_mem_used[idx] = int(mem_s)
                self.gpu_mem_total[idx] = int(total_s)
                self.gpu_name[idx] = name
            except ValueError:
                pass
            # Utilization/temperature are optional: "[N/A]" on some boards.
            self.gpu_util[idx] = _int_or_none(parts[5]) if len(parts) > 5 else None
            self.gpu_temp[idx] = _int_or_none(parts[6]) if len(parts) > 6 else None
        return uuid_to_gpu, gpu_mem_used

    def query_compute_apps(self, uuid_to_gpu: dict):
        """返回 (current_gpu_top_pid, current_gpu_top_mem) 字典"""
        r = _run([
            'nvidia-smi',
            '--query-compute-apps=gpu_uuid,pid,used_memory',
            '--format=csv,noheader,nounits',
        ])
        top_pid: dict[int, int] = {}
        top_mem: dict[int, int] = {}
        if r.returncode != 0:
            return top_pid, top_mem
        for line in r.stdout.splitlines():
            parts = [p.strip() for p in line.split(',')]
            if len(parts) < 3:
                continue
            uuid, pid_s, used_s = parts[0], parts[1], parts[2]
            gpu = uuid_to_gpu.get(uuid)
            if gpu is None:
                continue
            try:
                pid = int(pid_s)
                used = int(used_s)
            except ValueError:
                continue
            if used > top_mem.get(gpu, -1):
                top_mem[gpu] = used
                top_pid[gpu] = pid
        return top_pid, top_mem

    # ── pid 缓存 ──────────────────────────────────────────────────────────────

    def fill_pid_cache_if_alive(self, pid: int, refresh_psfp: bool = True):
        # `ps -fp` text is only shown in notifications, so the 5s state sample
        # skips it and only check_once refreshes it.
        if _pid_alive(pid):
            fp = _get_ps_info(pid) if refresh_psfp else ''
            cmd = _get_cmd(pid)
            if fp:
                self.pid_last_psfp[pid] = fp
            if cmd:
                self.pid_last_cmd[pid] = cmd

    # ── state.json ────────────────────────────────────────────────────────────

    def write_state_json(self, ts: str, gpu_top_pid: dict, gpu_mem_used: dict):
        gpus = []
        for gpu in self.gpus:
            top_pid = gpu_top_pid.get(gpu)
            top_cmd = self.pid_last_cmd.get(top_pid, '') if top_pid else ''
            gpus.append({
                'index': gpu,
                'mem_used': gpu_mem_used.get(gpu, 0),
                'mem_total': self.gpu_mem_total.get(gpu, 0),
                'name': self.gpu_name.get(gpu, ''),
                'util_pct': self.gpu_util.get(gpu),
                'temp_c': self.gpu_temp.get(gpu),
                'top_pid': top_pid,
                'top_cmd': top_cmd,
            })
        watch_pids = []
        for pid in self.watch_pids:
            watch_pids.append({
                'pid': pid,
                'alive': self._watch_pid_alive(pid),
                'cmd': self.watch_pid_last_cmd.get(pid, ''),
                'note': self.watch_pid_note.get(pid, ''),
            })
        state = {
            'timestamp': ts,
            'sample_interval_seconds': STATE_SAMPLE_INTERVAL_SECONDS,
            'running': True,
            'gpu_available': bool(self.gpus),
            'gpu_status': 'available' if self.gpus else 'unavailable',
            'gpus': gpus,
            'watch_pids': watch_pids,
            'release_command_enabled': self.release_command_enabled,
            'release_command_notify_enabled': self.release_command_notify_enabled,
            'release_command_launcher': self.release_command_launcher,
            'release_command_tmux_enabled': self.release_command_tmux_enabled,
            'release_command_gpus': self.release_command_gpus,
            'release_command_mem_threshold_mib': self.release_command_mem_threshold_mib,
            'release_command_check_interval': self.release_command_check_interval,
            'release_command_confirm_times': self.release_command_confirm_times,
            'release_command_gpu_settings': self.release_command_gpu_settings,
            'release_commands': self.release_commands,
        }
        tmp = self.state_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(tmp, self.state_file)
        self._record_metrics(gpus)

    def _record_metrics(self, gpus: list):
        # History is best-effort: never let it break or slow the sampling loop.
        try:
            cpu_pct, vm = read_cpu_ram()
            # psutil's first non-blocking cpu_percent() has no baseline and reads 0.
            if not self._cpu_baseline_ready:
                self._cpu_baseline_ready = True
                cpu_pct = None
            self.metrics_recorder.add(gpus, cpu_pct, vm.percent)
        except Exception as exc:
            print(f'[metrics] 采集历史数据失败（已忽略）: {exc}', file=sys.stderr, flush=True)

    # ── 清理过期 PID ──────────────────────────────────────────────────────────

    def purge_stale_pids(self):
        stale_threshold = self.confirm_times * 10
        for pid in list(self.pid_miss_count):
            if self.pid_miss_count[pid] >= stale_threshold:
                for d in (self.pid_seen_notified, self.pid_disappear_notified,
                          self.pid_miss_count, self.pid_last_psfp,
                          self.pid_last_cmd, self.pid_last_gpus, self.pid_last_maxmem):
                    d.pop(pid, None)
                self.prev_pid_present.discard(pid)

    def _reset_main_pid_state(self):
        for d in (self.pid_seen_notified, self.pid_disappear_notified,
                  self.pid_miss_count, self.pid_last_psfp,
                  self.pid_last_cmd, self.pid_last_gpus, self.pid_last_maxmem):
            d.clear()
        self.prev_pid_present.clear()

    def check_gpu_stuck(self, gpu_mem_used: dict, top_pid: dict):
        """Notify once per episode when a GPU holds memory but barely computes."""
        now_mono = time.monotonic()
        for gpu in self.gpus:
            settings = gpu_stuck_settings_for_gpu(self.gpu_stuck_settings, gpu)
            if not settings['enabled']:
                self.gpu_stuck_state.pop(gpu, None)
                continue
            mem = gpu_mem_used.get(gpu)
            util = self.gpu_util.get(gpu)
            occupied = is_gpu_idle_occupied(
                mem, util, self.gpu_stuck_mem_threshold_mib, self.gpu_stuck_util_max)
            state = self.gpu_stuck_state.setdefault(gpu, {'since': None, 'notified': False})
            if not stuck_step(state, occupied, now_mono, settings['minutes']):
                continue
            pid = top_pid.get(gpu)
            if pid:
                self.fill_pid_cache_if_alive(pid, refresh_psfp=False)
            cmd = self.pid_last_cmd.get(pid, '') if pid else ''
            host_label = _display_hostname(self._notify_cfg())
            content = (
                f'## [{host_label}] GPU {gpu} 可能卡住了\n\n'
                f'- 已持续: `{settings["minutes"]} 分钟`\n'
                f'- 显存占用: `{mem} MiB`\n'
                f'- GPU 利用率: `{util}%`\n'
                f'- 主要进程: `{f"PID {pid}" if pid else "未知"}`\n'
            )
            if cmd:
                content += f'- 进程命令: `{cmd}`\n'
            content += '\n显存被占着但几乎没在计算，可能程序卡死或在等待。'
            self.send_notification(f'[{host_label}] GPU {gpu} 可能卡住了', content, 'gpu_stuck')
            print(
                f'[{now_text()}] GPU 卡住提醒: gpu={gpu} mem={mem}MiB util={util}%',
                flush=True,
            )

    def _clear_start_now_flag(self, command_id: str, error: str = ''):
        def clear(cfg):
            queue = normalize_release_commands(cfg.get('release_commands', []))
            for item in queue:
                if item.get('id') == command_id:
                    item['start_now'] = False
                    item['start_now_gpu'] = None
                    if error:
                        item['start_now_error'] = error
                    break
            cfg['release_commands'] = queue
            return queue
        self.release_commands = mutate_config_file(self.config_file, clear)

    def _process_start_now_release_commands(self):
        cfg = load_config_file(self.config_file)
        queue = normalize_release_commands(cfg.get('release_commands', []))
        requested = [
            item for item in queue
            if item.get('status', 'pending') == 'pending' and item.get('start_now') is True
        ]
        if not requested:
            return
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        for item in requested:
            command_id = item['id']
            target_gpus = normalize_gpu_list(item.get('target_gpus', []))
            hint_gpu = item.get('start_now_gpu')
            if target_gpus:
                launch_gpus = target_gpus
                trigger_gpu = hint_gpu if hint_gpu in target_gpus else target_gpus[0]
            elif isinstance(hint_gpu, int) and hint_gpu >= 0:
                launch_gpus = [hint_gpu]
                trigger_gpu = hint_gpu
            elif self.gpus:
                launch_gpus = [self.gpus[0]]
                trigger_gpu = self.gpus[0]
            else:
                self._clear_start_now_flag(
                    command_id, f'{now} 立即开始未执行：没有可用的 GPU，任务继续排队')
                continue

            _uuid_to_gpu, gpu_mem_used = self.query_gpu_info(launch_gpus)
            ok = True
            error = ''
            for g in launch_gpus:
                threshold = self._release_settings_for_gpu(g)['mem_threshold_mib']
                used = gpu_mem_used.get(g)
                if used is None or used >= threshold:
                    error = (
                        f'{now} 立即开始未执行：读取不到 GPU {g} 的显存，任务继续排队'
                        if used is None else
                        f'{now} 立即开始未执行：GPU {g} 显存 {used} MiB，'
                        f'已不低于阈值 {threshold} MiB，任务继续排队'
                    )
                    print(
                        f'[{now}] 立即启动校验未通过，已跳过: id={command_id} '
                        f'gpu={g} used={used}MiB threshold={threshold}MiB',
                        flush=True,
                    )
                    ok = False
                    break
            if not ok:
                self._clear_start_now_flag(command_id, error)
                continue

            used = gpu_mem_used[trigger_gpu]
            result = self._start_next_release_command(
                trigger_gpu, used, now,
                idle_gpus=set(launch_gpus),
                command_id=command_id,
                bypass_enabled=True,
            )
            if result in ('started', 'failed'):
                print(
                    f'[{now}] 任务队列立即启动: id={command_id} gpu={trigger_gpu} '
                    f'used={used}MiB result={result}',
                    flush=True,
                )

    def check_release_commands_once(self):
        # Reconcile independently of GPU sampling so detached tasks that finish
        # after a monitor restart are reflected on the very next queue tick.
        with self._release_command_lock:
            self._reconcile_release_commands_locked()
        self._process_start_now_release_commands()
        target_gpus = self._release_target_gpus()
        if not target_gpus:
            return
        self._sync_release_gpu_state_arrays(target_gpus)
        now_mono = time.monotonic()
        due_gpus = []
        for gpu in target_gpus:
            settings = self._release_settings_for_gpu(gpu)
            if not settings['enabled']:
                self.release_gpu_low_count[gpu] = 0
                continue
            if now_mono < self.release_gpu_next_check.get(gpu, 0.0):
                continue
            due_gpus.append(gpu)
            self.release_gpu_next_check[gpu] = now_mono + max(1, int(settings['check_interval']))
        if not due_gpus:
            return
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _uuid_to_gpu, gpu_mem_used = self.query_gpu_info(due_gpus)

        for gpu in due_gpus:
            settings = self._release_settings_for_gpu(gpu)
            used = gpu_mem_used.get(gpu, 0)
            if used < settings['mem_threshold_mib']:
                self.release_gpu_low_count[gpu] = self.release_gpu_low_count.get(gpu, 0) + 1
            else:
                self.release_gpu_low_count[gpu] = 0
        # confirm_times 表示首次发现之后需要完成的复核次数。
        # 例如间隔 120 秒、确认次数 2：t=0 首次发现，t=120/t=240
        # 各复核一次，直到第 3 次采样才触发任务。
        idle_gpus = {
            g for g in target_gpus
            if self._release_settings_for_gpu(g)['enabled']
            and self.release_gpu_low_count.get(g, 0) > self._release_settings_for_gpu(g)['confirm_times']
        }

        for gpu in due_gpus:
            if gpu in idle_gpus:
                used = gpu_mem_used.get(gpu, 0)
                result = self._start_next_release_command(gpu, used, now, idle_gpus)
                if result in ('started', 'failed'):
                    print(
                        f'[{now}] 任务队列触发: gpu={gpu} used={used}MiB result={result}',
                        flush=True,
                    )

    # ── 主检测循环 ────────────────────────────────────────────────────────────

    def sample_state_once(self):
        """Refresh the UI heartbeat without advancing any alert counters."""
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        uuid_to_gpu, gpu_mem_used = self.query_gpu_info()
        top_pid, _top_mem = self.query_compute_apps(uuid_to_gpu)
        for gpu in self.gpus:
            pid = top_pid.get(gpu)
            if pid:
                self.fill_pid_cache_if_alive(pid, refresh_psfp=False)
        self.write_state_json(now, top_pid, gpu_mem_used)
        self.check_gpu_stuck(gpu_mem_used, top_pid)

    def check_once(self):
        now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        host_label = _display_hostname(self._notify_cfg())
        nvs_full = None  # 懒加载 nvidia-smi 全量输出

        def get_nvs():
            nonlocal nvs_full
            if nvs_full is None:
                nvs_full = _nvidia_smi_full()
            return nvs_full

        uuid_to_gpu, gpu_mem_used = self.query_gpu_info()
        top_pid, top_mem = self.query_compute_apps(uuid_to_gpu)
        self.check_gpu_stuck(gpu_mem_used, top_pid)

        # 聚合主 PID 集合（一个 PID 可能同时占多张卡）
        current_pid_present: set[int] = set()
        current_pid_gpus: dict[int, str] = {}
        current_pid_maxmem: dict[int, int] = {}
        for gpu in self.gpus:
            pid = top_pid.get(gpu)
            if pid is None:
                continue
            current_pid_present.add(pid)
            if pid in current_pid_gpus:
                current_pid_gpus[pid] += f',{gpu}'
            else:
                current_pid_gpus[pid] = str(gpu)
            mem = top_mem.get(gpu, 0)
            if mem > current_pid_maxmem.get(pid, 0):
                current_pid_maxmem[pid] = mem

        if self.main_pid_monitor_enabled:
            # ── 事件 1：首次发现主 PID ────────────────────────────────────────
            for pid in current_pid_present:
                self.pid_miss_count[pid] = 0
                self.prev_pid_present.add(pid)
                if self.pid_disappear_notified.get(pid):
                    self.pid_disappear_notified[pid] = False
                self.pid_last_gpus[pid] = current_pid_gpus[pid]
                self.pid_last_maxmem[pid] = current_pid_maxmem[pid]

                if self.pid_seen_notified.get(pid):
                    continue

                self.fill_pid_cache_if_alive(pid)
                psfp = self.pid_last_psfp.get(pid, '（进程已退出，无法获取）')
                cmd = self.pid_last_cmd.get(pid, '（进程已退出，无法获取）')
                pid_gpus = self.pid_last_gpus.get(pid, '未知')
                pid_mem = self.pid_last_maxmem.get(pid, '未知')

                content = (
                    f'## 发现新的主PID — {host_label}\n\n'
                    f'- PID: `{pid}`\n'
                    f'- GPU: `{pid_gpus}`\n'
                    f'- 显存占用: `{pid_mem} MiB`\n'
                    f'- 检测时间: `{now}`\n\n'
                    f'### ps -fp {pid}\n```\n{psfp}\n```\n\n'
                    f'### 完整启动命令\n```\n{cmd}\n```\n\n'
                    f'### nvidia-smi\n```\n{get_nvs()}\n```'
                )
                self.send_notification(f'{TITLE_PREFIX} - 发现主PID [{host_label}]', content, 'found')
                self.pid_seen_notified[pid] = True
                print(f'[{now}] 发现主PID: pid={pid} gpus={pid_gpus}', flush=True)

            # ── 事件 2：主 PID 连续消失 ───────────────────────────────────────
            for pid in list(self.prev_pid_present):
                if pid in current_pid_present:
                    self.pid_miss_count[pid] = 0
                    continue
                self.pid_miss_count[pid] = self.pid_miss_count.get(pid, 0) + 1
                miss = self.pid_miss_count[pid]
                if miss < self.confirm_times:
                    continue
                if self.pid_disappear_notified.get(pid):
                    continue

                content = (
                    f'## 主PID已消失 — {host_label}\n\n'
                    f'- PID: `{pid}`\n'
                    f'- GPU: `{self.pid_last_gpus.get(pid, "未知")}`\n'
                    f'- 最大显存: `{self.pid_last_maxmem.get(pid, "未知")} MiB`\n'
                    f'- 检测时间: `{now}`\n'
                    f'- 判定: 连续 {self.confirm_times} 次未出现\n\n'
                    f'### 最后记录的 ps -fp {pid}\n```\n'
                    f'{self.pid_last_psfp.get(pid, "（进程已退出，无法获取）")}\n```\n\n'
                    f'### 最后记录的完整命令\n```\n'
                    f'{self.pid_last_cmd.get(pid, "（进程已退出，无法获取）")}\n```\n\n'
                    f'### nvidia-smi\n```\n{get_nvs()}\n```'
                )
                self.send_notification(f'{TITLE_PREFIX} - 主PID消失 [{host_label}]', content, 'warn')
                self.pid_disappear_notified[pid] = True
                print(f'[{now}] 主PID消失: pid={pid}', flush=True)

        # ── 事件 3/4：GPU 显存跌破 / 恢复阈值 ────────────────────────────────
        if self.gpu_mem_monitor_enabled:
            for gpu in self.gpus:
                used = gpu_mem_used.get(gpu, 0)

                if used < self.mem_threshold_mib:
                    self.gpu_low_count[gpu] = self.gpu_low_count.get(gpu, 0) + 1
                    self.gpu_high_count[gpu] = 0
                    low = self.gpu_low_count[gpu]

                    if self.gpu_low_alerted.get(gpu):
                        continue
                    if low < self.confirm_times:
                        continue

                    content = (
                        f'## GPU 显存低于阈值 — {host_label}\n\n'
                        f'- GPU: `{gpu}`\n'
                        f'- 当前显存: `{used} MiB`\n'
                        f'- 阈值: `{self.mem_threshold_mib} MiB`\n'
                        f'- 检测时间: `{now}`\n'
                        f'- 判定: 连续 {self.confirm_times} 次低于阈值\n\n'
                        f'### nvidia-smi\n```\n{get_nvs()}\n```'
                    )
                    self.send_notification(
                        f'{_display_hostname(self._notify_cfg())}-GPU显存提醒', content, 'warn'
                    )
                    self.gpu_low_alerted[gpu] = True
                    self.gpu_need_rearm_notify[gpu] = True
                    print(f'[{now}] GPU低显存: gpu={gpu} used={used}MiB', flush=True)

                else:
                    self.gpu_low_count[gpu] = 0

                    if not self.gpu_need_rearm_notify.get(gpu):
                        self.gpu_high_count[gpu] = 0
                        continue

                    self.gpu_high_count[gpu] = self.gpu_high_count.get(gpu, 0) + 1
                    high = self.gpu_high_count[gpu]
                    if high < self.confirm_times:
                        continue

                    if self.main_pid_monitor_enabled:
                        t_pid = top_pid.get(gpu)
                        t_mem = top_mem.get(gpu, '')
                        if t_pid:
                            self.fill_pid_cache_if_alive(t_pid)
                            psfp = self.pid_last_psfp.get(t_pid, '（进程已退出，无法获取）')
                            cmd = self.pid_last_cmd.get(t_pid, '（进程已退出，无法获取）')
                        else:
                            psfp = '当前无计算PID'
                            cmd = '当前无计算PID'

                        content = (
                            f'## GPU 已恢复高占用，重新识别主PID — {host_label}\n\n'
                            f'- GPU: `{gpu}`\n'
                            f'- 当前显存: `{used} MiB`\n'
                            f'- 阈值: `{self.mem_threshold_mib} MiB`\n'
                            f'- 检测时间: `{now}`\n'
                            f'- 判定: 连续 {self.confirm_times} 次恢复到阈值以上\n\n'
                            f'- 主PID: `{t_pid or "无"}`\n'
                            f'- 显存占用: `{t_mem or "无"} MiB`\n\n'
                            f'### ps -fp {t_pid or "无"}\n```\n{psfp}\n```\n\n'
                            f'### 完整启动命令\n```\n{cmd}\n```\n\n'
                            f'### nvidia-smi\n```\n{get_nvs()}\n```'
                        )
                    else:
                        content = (
                            f'## GPU 已恢复高占用 — {host_label}\n\n'
                            f'- GPU: `{gpu}`\n'
                            f'- 当前显存: `{used} MiB`\n'
                            f'- 阈值: `{self.mem_threshold_mib} MiB`\n'
                            f'- 检测时间: `{now}`\n'
                            f'- 判定: 连续 {self.confirm_times} 次恢复到阈值以上\n\n'
                            f'### nvidia-smi\n```\n{get_nvs()}\n```'
                        )
                    self.send_notification(
                        f'{_display_hostname(self._notify_cfg())}-GPU显存提醒', content, 'recover'
                    )
                    self.gpu_low_alerted[gpu] = False
                    self.gpu_need_rearm_notify[gpu] = False
                    self.gpu_high_count[gpu] = 0
                    if self.main_pid_monitor_enabled:
                        print(f'[{now}] GPU恢复高占用: gpu={gpu} pid={t_pid or "none"}', flush=True)
                    else:
                        print(f'[{now}] GPU恢复高占用: gpu={gpu}', flush=True)

        # ── 事件 5：指定 PID 消失 ─────────────────────────────────────────────
        for pid in list(self.watch_pids):
            alive = _pid_alive(pid)
            current_start_time = _pid_start_time(pid) if alive else None
            expected_start_time = self.watch_pid_start_time.get(pid)
            if alive and expected_start_time is None:
                self.watch_pid_start_time[pid] = current_start_time
                expected_start_time = current_start_time
            same_process = alive and (
                expected_start_time is None or current_start_time == expected_start_time
            )
            if same_process:
                fp = _get_ps_info(pid)
                cmd = _get_cmd(pid)
                if fp:
                    self.watch_pid_last_psfp[pid] = fp
                if cmd:
                    self.watch_pid_last_cmd[pid] = cmd
                self.watch_pid_miss_count[pid] = 0
            else:
                self.watch_pid_miss_count[pid] = self.watch_pid_miss_count.get(pid, 0) + 1
                miss = self.watch_pid_miss_count[pid]
                if miss < self.confirm_times:
                    continue
                if self.watch_pid_notified.get(pid):
                    continue

                content = (
                    f'## 指定监控的 PID 已消失 — {host_label}\n\n'
                    f'- PID: `{pid}`\n'
                    f'- 备注: {self.watch_pid_note.get(pid, "（无）")}\n'
                    f'- 检测时间: `{now}`\n'
                    f'- 判定: 连续 {self.confirm_times} 次未出现\n\n'
                    f'### 最后记录的 ps -fp {pid}\n```\n'
                    f'{self.watch_pid_last_psfp.get(pid, "（进程已退出，无法获取）")}\n```\n\n'
                    f'### 最后记录的完整命令\n```\n'
                    f'{self.watch_pid_last_cmd.get(pid, "（进程已退出，无法获取）")}\n```\n\n'
                    f'### nvidia-smi\n```\n{get_nvs()}\n```'
                )
                self.send_notification(
                    f'{TITLE_PREFIX} - 指定PID消失 [{host_label}]', content, 'pid'
                )
                self.watch_pid_notified[pid] = True
                print(f'[{now}] 指定PID消失: pid={pid}', flush=True)

        self.purge_stale_pids()

        # 更新 top_pid 的 cmd 缓存（供 state.json 写入）
        for gpu in self.gpus:
            pid = top_pid.get(gpu)
            if pid:
                self.fill_pid_cache_if_alive(pid)

        self.write_state_json(now, top_pid, gpu_mem_used)

    # ── 启动初始化 ────────────────────────────────────────────────────────────

    def _init_watch_pids(self):
        for pid in self.watch_pids:
            if _pid_alive(pid):
                start_time = _pid_start_time(pid)
                if start_time is not None:
                    self.watch_pid_start_time[pid] = start_time
                fp = _get_ps_info(pid)
                cmd = _get_cmd(pid)
                if fp:
                    self.watch_pid_last_psfp[pid] = fp
                if cmd:
                    self.watch_pid_last_cmd[pid] = cmd
            else:
                ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                print(f'警告：WATCH_PIDS 中的 PID {pid} 不存在，将持续监控直到出现或超时', flush=True)
            self.watch_pid_miss_count.setdefault(pid, 0)
            self.watch_pid_notified.setdefault(pid, False)

    def run(self):
        _load_dotenv(self.script_dir)

        initial_password = os.environ.get('VIORAN_PASSWORD') or None
        ensure_config(self.script_dir, initial_password=initial_password)
        ensure_runtime_dir(self.script_dir)
        self._clear_stop_context()

        self.load_config()

        if not notifier.has_any_channel(self._notify_cfg()):
            print('警告：当前未配置推送渠道；继续采集状态，但不会发送通知。', file=sys.stderr)

        if not self.gpus:
            self.gpus = self._detect_all_gpus()
        if not self.gpus:
            print(
                '警告：nvidia-smi 不可用或未检测到 NVIDIA GPU；'
                '继续以无 GPU 模式运行，系统信息与 PID 状态仍可用。',
                file=sys.stderr,
            )

        self._init_watch_pids()

        # 防止重复启动：检查 PID 文件中的进程是否仍在运行且确实是 monitor.py
        if os.path.exists(self.pid_file):
            try:
                with open(self.pid_file) as f:
                    existing_pid = int(f.read().strip())
                os.kill(existing_pid, 0)
                cmd = _get_cmd(existing_pid)
                if 'monitor.py' in cmd:
                    print(f'错误：monitor.py 已在运行（PID {existing_pid}），退出。', file=sys.stderr)
                    sys.exit(1)
            except (OSError, ValueError):
                pass

        # 写 PID 文件
        with open(self.pid_file, 'w') as f:
            f.write(str(os.getpid()))

        atexit.register(self._on_exit)
        signal.signal(signal.SIGUSR1, self._reload_pids)
        signal.signal(signal.SIGUSR2, self._reload_settings)
        signal.signal(signal.SIGTERM, self._handle_term)
        signal.signal(signal.SIGINT, self._handle_term)

        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        print(f'开始监控... [机器: {HOSTNAME_TAG}]', flush=True)
        if self.gpus:
            print(
                f'GPUs: {self.gpus}  CHECK_INTERVAL={self.check_interval}s  '
                f'CONFIRM_TIMES={self.confirm_times}  MEM_THRESHOLD_MIB={self.mem_threshold_mib}',
                flush=True,
            )
        else:
            print('GPUs: 无（GPU 告警与 GPU 任务队列暂停）', flush=True)
        release_gpu_text = self.release_command_gpus if self.release_command_gpus else '全部'
        print(
            f'任务队列: enabled={self.release_command_enabled} notify={self.release_command_notify_enabled} '
            f'launcher={self.release_command_launcher} tmux={self.release_command_tmux_enabled} '
            f'GPUs={release_gpu_text} interval={self.release_command_check_interval}s '
            f'confirm={self.release_command_confirm_times} threshold={self.release_command_mem_threshold_mib}MiB '
            f'gpu_presets={len(self.release_command_gpu_settings)}',
            flush=True,
        )

        self._guarded('query_gpu_names', lambda: self.query_gpu_info(self.gpus) if self.gpus else None)
        self._guarded('boot_notification', self.check_boot_notification)

        next_main_check = 0.0
        next_state_sample = 0.0
        next_release_check = 0.0
        while self._running:
            if self._pending_reload_pids:
                self._pending_reload_pids = False
                self._guarded('reload_pids', self._do_reload_pids)
            if self._pending_reload_settings:
                self._pending_reload_settings = False
                self._guarded('reload_settings', self._do_reload_settings)
                if self._settings_reloaded:
                    next_main_check = 0.0
                    next_state_sample = 0.0
                    next_release_check = 0.0
                    self._settings_reloaded = False

            now_mono = time.monotonic()
            # The schedule advances even when a step raises, so a persistent
            # error is logged once per interval instead of spinning.
            if now_mono >= next_main_check:
                self._guarded('check_once', self.check_once)
                completed_at = time.monotonic()
                next_main_check = completed_at + max(1, int(self.check_interval))
                next_state_sample = completed_at + STATE_SAMPLE_INTERVAL_SECONDS
            elif now_mono >= next_state_sample:
                self._guarded('sample_state_once', self.sample_state_once)
                next_state_sample = time.monotonic() + STATE_SAMPLE_INTERVAL_SECONDS
            if now_mono >= next_release_check:
                self._guarded('check_release_commands_once', self.check_release_commands_once)
                next_release_check = time.monotonic() + 1

            now_mono = time.monotonic()
            sleep_for = min(
                max(0.0, next_main_check - now_mono),
                max(0.0, next_state_sample - now_mono),
                max(0.0, next_release_check - now_mono),
                1.0,
            )
            self._interruptible_sleep(max(0.1, sleep_for))

        if self._exit_code is not None:
            sys.exit(self._exit_code)

    def _guarded(self, name: str, func) -> bool:
        try:
            func()
            return True
        except Exception:
            print(
                f'[{now_text()}] 主循环步骤 {name} 异常（已忽略，继续运行）:\n'
                f'{traceback.format_exc()}',
                file=sys.stderr, flush=True,
            )
            return False

    def _interruptible_sleep(self, seconds: float):
        # Signal handlers only set flags; wake in short slices to notice them.
        deadline = time.monotonic() + seconds
        while self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.2, remaining))


def _cmd_add(pid_str: str):
    """子命令：动态添加监控 PID"""
    _load_dotenv(SCRIPT_DIR)
    if not pid_str.isdigit():
        print(f'错误：无效的 PID: {pid_str}', file=sys.stderr)
        sys.exit(1)
    pid_file = runtime_path(SCRIPT_DIR, 'vioran.pid')
    queue_file = runtime_path(SCRIPT_DIR, 'watch_pids.queue')
    # Persist to SQLite first: the monitor treats it as the source of truth.
    try:
        def add_watch(cfg):
            watch = cfg.setdefault('watch_pids', [])
            if not any(wp.get('pid') == int(pid_str) for wp in watch):
                watch.append({'pid': int(pid_str), 'note': ''})
        mutate_config_file(_config_path(SCRIPT_DIR), add_watch)
    except Exception as exc:
        print(f'警告：写入配置失败: {exc}', file=sys.stderr)
    with open(queue_file, 'a') as f:
        f.write(pid_str + '\n')
    if os.path.exists(pid_file):
        monitor_pid = int(open(pid_file).read().strip())
        try:
            os.kill(monitor_pid, signal.SIGUSR1)
        except ProcessLookupError:
            print('错误：monitor.py 未在运行', file=sys.stderr)
            sys.exit(1)
    else:
        print('错误：monitor.py 未在运行', file=sys.stderr)
        sys.exit(1)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == 'add':
        _cmd_add(sys.argv[2])
    else:
        monitor = Monitor()
        try:
            monitor.run()
        except SystemExit:
            raise
        except Exception as exc:
            monitor.mark_abnormal_exit(traceback.format_exc() or repr(exc))
            raise


if __name__ == '__main__':
    main()
