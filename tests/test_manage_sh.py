"""Regression coverage for the non-interactive safety paths in manage.sh."""

from __future__ import annotations

import functools
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MANAGE_SH = ROOT / 'manage.sh'


@functools.cache
def _modern_bash() -> str | None:
    """Return a bash >= 4; manage.sh relies on mapfile and associative arrays.

    macOS ships bash 3.2, which also cannot ``source`` a process substitution.
    """
    candidates = [shutil.which('bash'), '/opt/homebrew/bin/bash', '/usr/local/bin/bash']
    for path in dict.fromkeys(c for c in candidates if c):
        try:
            major = subprocess.run(
                [path, '-c', 'echo "${BASH_VERSINFO[0]}"'],
                text=True, capture_output=True, check=False, timeout=5,
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            continue
        if major.isdigit() and int(major) >= 4:
            return path
    return None


def test_zip_update_includes_event_store_runtime_dependency():
    source = MANAGE_SH.read_text()
    update_block = source.split('update_from_zip() {', 1)[1].split(
        'need_cmd unzip', 1
    )[0]
    # the whole package (event_store.py included) is copied as one folder
    assert '    vioran\n' in update_block
    assert (ROOT / 'vioran' / 'event_store.py').exists()


def _run_shell(body: str) -> subprocess.CompletedProcess[str]:
    # The final line of manage.sh invokes main().  Source every preceding line
    # so these tests can exercise individual helpers without touching the
    # checkout's real config, runtime files, or services.
    bash = _modern_bash()
    if bash is None:
        pytest.skip('manage.sh 需要 bash 4 以上（macOS 自带 3.2，可用 brew install bash）')
    script = textwrap.dedent(f'''\
        source <(sed '$d' "$1")
        {body}
    ''')
    return subprocess.run(
        [bash, '-c', script, '_', str(MANAGE_SH), str(ROOT)],
        text=True,
        capture_output=True,
        check=False,
    )


def test_stop_service_ignores_recycled_pid_file():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'kill "$sleep_pid" 2>/dev/null || true; rm -rf "$TMP"' EXIT
        SCRIPT_DIR="$2"
        RUNTIME_DIR="$TMP"
        WEBUI_PID_FILE="$RUNTIME_DIR/webui.pid"
        BACKEND_PID_FILE="$RUNTIME_DIR/vioran.pid"
        AGENT_API_PID_FILE="$RUNTIME_DIR/agent_api.pid"
        sleep 30 &
        sleep_pid=$!
        printf '%s\n' "$sleep_pid" > "$WEBUI_PID_FILE"

        stop_service 'WebUI' "$WEBUI_PID_FILE" "$SCRIPT_DIR/webui.py"
        kill -0 "$sleep_pid"
        [ ! -e "$WEBUI_PID_FILE" ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert '不属于' in result.stderr


def test_webui_status_summary_combines_service_port_and_pid():
    result = _run_shell(r'''
        inspect_port_usage() {
          PORT_INSPECT_STATE=project
          PORT_INSPECT_PROJECT_PIDS=(271800)
          PORT_INSPECT_OTHER_PIDS=()
        }
        webui_status_summary '运行中' systemd 6777 271800
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout == '运行中 · systemd · :6777 PID 271800'


def test_webui_status_summary_handles_external_free_mixed_and_unknown_ports():
    result = _run_shell(r'''
        inspect_port_usage() {
          PORT_INSPECT_PROJECT_PIDS=()
          PORT_INSPECT_OTHER_PIDS=()
          case "$1" in
            6001) PORT_INSPECT_STATE=external; PORT_INSPECT_OTHER_PIDS=(88) ;;
            6002) PORT_INSPECT_STATE=free ;;
            6003) PORT_INSPECT_STATE=mixed; PORT_INSPECT_PROJECT_PIDS=(11); PORT_INSPECT_OTHER_PIDS=(22) ;;
            *) PORT_INSPECT_STATE=unknown ;;
          esac
        }
        printf '<%s>\n' "$(webui_status_summary '未运行' systemd 6001 '')"
        printf '<%s>\n' "$(webui_status_summary '运行中' '直接启动' 6002 77)"
        printf '<%s>\n' "$(webui_status_summary '运行中' systemd 6003 11)"
        printf '<%s>\n' "$(webui_status_summary '未运行' systemd 6004 '')"
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.splitlines() == [
        '<未运行 · systemd · :6001 其他进程占用 (PID 88)>',
        '<运行中 · 直接启动 · :6002 PID 77 · 未监听>',
        '<运行中 · systemd · :6003 本项目 PID 11 / 其他进程 PID 22>',
        '<未运行 · systemd · :6004 端口状态未知>',
    ]


def test_show_status_prints_only_one_webui_line():
    result = _run_shell(r'''
        get_webui_port() { printf '6777\n'; }
        get_node_role() { printf 'controller\n'; }
        get_agent_host() { printf '127.0.0.1\n'; }
        get_agent_port() { printf '6780\n'; }
        systemd_user_available() { return 0; }
        systemd_unit_active() { [ "$1" = vioran-webui.service ]; }
        systemctl() {
          if [ "${1:-}" = --user ] && [ "${2:-}" = show ]; then
            printf '271800\n'
          fi
          return 1
        }
        inspect_port_usage() {
          PORT_INSPECT_STATE=project
          PORT_INSPECT_PROJECT_PIDS=(271800)
          PORT_INSPECT_OTHER_PIDS=()
        }
        show_status
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    webui_lines = [line for line in result.stdout.splitlines() if line.strip().startswith('WebUI')]
    assert len(webui_lines) == 1
    assert '● 运行中 · systemd · :6777 PID 271800' in webui_lines[0]


def test_legacy_standalone_role_is_normalized_to_controller():
    result = _run_shell(r'''
        config_value() { printf '%s\n' "${ROLE_VALUE}"; }
        ROLE_VALUE=standalone
        [ "$(get_node_role)" = controller ]
        [ "$(role_target_unit)" = vioran-controller.target ]
        ROLE_VALUE=unexpected
        [ "$(get_node_role)" = controller ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_systemd_targets_keep_controller_and_agent_services_separate():
    controller_target = (ROOT / 'systemd/vioran-controller.target').read_text()
    agent_target = (ROOT / 'systemd/vioran-agent.target').read_text()
    agent_api_unit = (ROOT / 'systemd/vioran-agent-api.service.in').read_text()
    monitor_unit = (ROOT / 'systemd/vioran-monitor.service.in').read_text()
    webui_unit = (ROOT / 'systemd/vioran-webui.service.in').read_text()

    assert 'vioran-monitor.service' in controller_target
    assert 'vioran-webui.service' in controller_target
    assert 'vioran-agent-api.service' not in controller_target
    assert 'vioran-monitor.service' in agent_target
    assert 'vioran-agent-api.service' in agent_target
    assert 'vioran-webui.service' not in agent_target
    assert 'vioran-controller.target' not in agent_api_unit
    assert 'SuccessExitStatus=130' in monitor_unit
    assert 'vioran-agent.target' not in webui_unit
    assert not (ROOT / 'systemd/vioran.target').exists()


def test_stopping_the_monitor_leaves_its_tasks_running():
    # The default KillMode (control-group) signals every process in the unit:
    # background ("detached") tasks would be interrupted on each restart, and the
    # tmux wait-for helpers ignore SIGINT, so each stop waited out the timeout.
    monitor_unit = (ROOT / 'systemd/vioran-monitor.service.in').read_text()
    settings = [line.strip() for line in monitor_unit.splitlines() if not line.lstrip().startswith('#')]
    assert 'KillMode=process' in settings
    assert 'KillSignal=SIGINT' in settings


def test_installing_controller_units_stops_legacy_agent_api():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        SYSTEMD_UNIT_DIR="$TMP/units"
        SCRIPT_DIR="$2"
        calls=""
        systemd_user_available() { return 0; }
        find_python_bin() { PYTHON_BIN=python3; }
        get_node_role() { printf 'controller\n'; }
        systemctl() {
          calls="${calls}|$*"
          if [ "${2:-}" = is-enabled ]; then return 1; fi
          return 0
        }

        install_systemd_units
        [[ "$calls" == *'disable --now vioran-agent-api.service'* ]]
        [[ "$calls" != *'disable --now vioran-webui.service'* ]]
        [ ! -e "$SYSTEMD_UNIT_DIR/vioran.target" ]
        [ -e "$SYSTEMD_UNIT_DIR/vioran-controller.target" ]
        [ -e "$SYSTEMD_UNIT_DIR/vioran-agent.target" ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_quick_start_controller_does_not_start_agent_api():
    result = _run_shell(r'''
        bootstrap_config() { :; }
        get_node_role() { printf 'controller\n'; }
        prompt_notify_channel() { :; }
        prompt_yes_no() { return 0; }
        systemd_user_available() { return 1; }
        start_backend() { backend_started=1; }
        start_webui() { webui_started=1; }
        start_agent_api() { agent_started=1; }
        get_webui_port() { printf '6777\n'; }
        show_status() { :; }

        quick_start_flow
        [ "$backend_started" = 1 ]
        [ "$webui_started" = 1 ]
        [ -z "${agent_started:-}" ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_quick_start_agent_does_not_start_webui():
    result = _run_shell(r'''
        bootstrap_config() { :; }
        get_node_role() { printf 'agent\n'; }
        prompt_notify_channel() { :; }
        prompt_yes_no() { return 0; }
        systemd_user_available() { return 1; }
        start_backend() { backend_started=1; }
        start_webui() { webui_started=1; }
        start_agent_api() { agent_started=1; }
        get_agent_host() { printf '0.0.0.0\n'; }
        get_agent_port() { printf '6780\n'; }
        show_status() { :; }

        quick_start_flow
        [ "$backend_started" = 1 ]
        [ "$agent_started" = 1 ]
        [ -z "${webui_started:-}" ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_monitor_start_does_not_require_nvidia_smi_or_notification_channel():
    text = MANAGE_SH.read_text()
    assert 'need_cmd nvidia-smi' not in text
    assert '已跳过 monitor.py 启动' not in text
    assert 'monitor.py 将以无 GPU 模式运行' in text


def test_join_failure_rolls_back_and_cleans_legacy_token_file():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        SCRIPT_DIR="$2"
        RUNTIME_DIR="$TMP/runtime"
        CONFIG_FILE="$TMP/config.json"
        PYTHON_BIN=record_failed_enroll

        record_failed_enroll() {
          [ "${1:-} ${2:-}" = '-m vioran.enroll_client' ] || return 2
          [ "${5:-}" = '--token-file' ] || return 2
          seen_token_file="${6:-}"
          [ -f "$seen_token_file" ] || return 2
          enroll_called=1
          return 1
        }
        systemd_user_available() { return 1; }
        bootstrap_config() { :; }
        get_node_role() { printf 'controller\n'; }
        get_agent_host() { printf '127.0.0.1\n'; }
        snapshot_join_systemd_targets() { JOIN_SYSTEMD_AVAILABLE=0; }
        join_agent_api_was_running() { return 1; }
        project_script_running() { return 1; }
        prepare_join_agent_host() { JOIN_AGENT_HOST_CHANGED=1; }
        set_node_role() { staged_role="$1"; }
        ensure_join_agent_api() { :; }
        ensure_join_monitor() { :; }
        restore_join_config() {
          restored_role="$JOIN_ORIGINAL_ROLE"
          restored_host="$JOIN_ORIGINAL_AGENT_HOST"
        }
        restore_join_systemd_targets() { :; }
        stop_join_webui_only() { :; }
        show_status() { :; }

        if join_flow --controller-url http://100.64.0.1:6777 --token secret-token; then
          exit 1
        fi
        [ "$enroll_called" = 1 ]
        [ -n "$seen_token_file" ]
        [ "$staged_role" = agent ]
        [ "$restored_role" = controller ]
        [ "$restored_host" = 127.0.0.1 ]
        [ ! -e "$seen_token_file" ]
        [ -z "$JOIN_TOKEN_FILE" ]
        [ "$JOIN_STAGE_ACTIVE" = 0 ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert '正在恢复原角色' in result.stderr


def test_join_registers_when_monitor_requirements_are_unavailable():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        SCRIPT_DIR="$2"
        RUNTIME_DIR="$TMP/runtime"
        CONFIG_FILE="$TMP/config.json"
        PYTHON_BIN=record_successful_enroll

        # Simulate a non-GPU agent while exercising the real prerequisite
        # check. Avoid launching a background monitor from this shell test.
        command() {
          if [ "${1:-}" = '-v' ] && [ "${2:-}" = 'nvidia-smi' ]; then
            return 1
          fi
          builtin command "$@"
        }
        record_successful_enroll() {
          [ "${1:-} ${2:-}" = '-m vioran.enroll_client' ] || return 2
          [ "${3:-}" = '--controller-url' ] || return 2
          [ "${4:-}" = 'http://100.64.0.1:6777' ] || return 2
          [ "${5:-}" = '--token-file' ] || return 2
          registered_token_file="${6:-}"
          [ -f "$registered_token_file" ] || return 2
          registered=1
        }
        systemd_user_available() { return 1; }
        bootstrap_config() { :; }
        get_node_role() { printf 'controller\n'; }
        get_agent_host() { printf '127.0.0.1\n'; }
        snapshot_join_systemd_targets() { JOIN_SYSTEMD_AVAILABLE=0; }
        join_agent_api_was_running() { return 1; }
        project_script_running() { return 1; }
        prepare_join_agent_host() { JOIN_AGENT_HOST_CHANGED=0; }
        set_node_role() { staged_role="$1"; }
        ensure_join_agent_api() { :; }
        start_backend() { check_backend_requirements; : > "$TMP/monitor-started"; }
        stop_join_webui_only() { :; }
        show_status() { :; }

        join_flow --controller-url http://100.64.0.1:6777 --token secret-token
        [ "$staged_role" = agent ]
        [ "$registered" = 1 ]
        [ -f "$TMP/monitor-started" ]
        [ ! -e "$registered_token_file" ]
        [ "$JOIN_STAGE_ACTIVE" = 0 ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert 'monitor.py 将以无 GPU 模式运行' in result.stdout
    assert '正在向主控注册节点' in result.stdout
    assert '正在恢复原节点角色' not in result.stderr


def test_update_backup_uses_sqlite_backup_and_private_permissions():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        SCRIPT_DIR="$TMP/project"
        RUNTIME_DIR="$SCRIPT_DIR/runtime"
        ENV_FILE="$SCRIPT_DIR/.env"
        CONFIG_FILE="$SCRIPT_DIR/config.json"
        DATABASE_FILE="$SCRIPT_DIR/vioran.db"
        mkdir -p "$RUNTIME_DIR"
        printf 'SECRET=value\n' > "$ENV_FILE"
        printf '{"obsolete": true}\n' > "$CONFIG_FILE"
        printf '{"time": "old"}\n' > "$RUNTIME_DIR/state.json"
        printf '{}\n' > "$RUNTIME_DIR/log.json"
        printf '{}\n' > "$RUNTIME_DIR/agent_sessions.json"
        printf '{}\n' > "$RUNTIME_DIR/enrollment_tokens.json"
        python3 - "$DATABASE_FILE" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('CREATE TABLE jobs (id INTEGER PRIMARY KEY, name TEXT)')
db.execute('INSERT INTO jobs(name) VALUES (?)', ('kept-task',))
db.commit()
db.close()
PY

        create_update_backup
        [ -f "$UPDATE_BACKUP_DIR/vioran.db" ]
        [ -f "$UPDATE_BACKUP_DIR/.env" ]
        [ -f "$UPDATE_BACKUP_DIR/runtime-metadata/state.json" ]
        [ ! -e "$UPDATE_BACKUP_DIR/config.json" ]
        [ ! -e "$UPDATE_BACKUP_DIR/runtime-metadata/log.json" ]
        [ ! -e "$UPDATE_BACKUP_DIR/runtime-metadata/agent_sessions.json" ]
        [ ! -e "$UPDATE_BACKUP_DIR/runtime-metadata/enrollment_tokens.json" ]
        [ "$(stat -c '%a' "$UPDATE_BACKUP_DIR" 2>/dev/null || stat -f '%Lp' "$UPDATE_BACKUP_DIR")" = 700 ]
        [ "$(stat -c '%a' "$UPDATE_BACKUP_DIR/vioran.db" 2>/dev/null || stat -f '%Lp' "$UPDATE_BACKUP_DIR/vioran.db")" = 600 ]
        [ "$(python3 - "$UPDATE_BACKUP_DIR/vioran.db" <<'PY'
import sqlite3, sys
print(sqlite3.connect(sys.argv[1]).execute('SELECT name FROM jobs').fetchone()[0])
PY
)" = kept-task ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert '更新前数据备份已保存' in result.stdout


def test_update_service_snapshot_handles_all_services_stopped():
    result = _run_shell(r'''
        systemd_user_available() { return 1; }
        project_script_running() { return 1; }
        snapshot_update_services
        [ "$UPDATE_SYSTEMD_AVAILABLE" = 0 ]
        [ "$UPDATE_BACKEND_WAS_RUNNING" = 0 ]
        [ "$UPDATE_WEBUI_WAS_RUNNING" = 0 ]
        [ "$UPDATE_AGENT_API_WAS_RUNNING" = 0 ]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr


def test_update_finalize_normalizes_controller_services():
    result = _run_shell(r'''
        TMP="$(mktemp -d)"
        trap 'rm -rf "$TMP"' EXIT
        UPDATE_BACKUP_DIR="$TMP/backup"
        UPDATE_SYSTEMD_AVAILABLE=1
        UPDATE_BACKEND_WAS_RUNNING=1
        UPDATE_WEBUI_WAS_RUNNING=0
        UPDATE_AGENT_API_WAS_RUNNING=1
        restarted=""
        bootstrap_config() { migrated=1; }
        get_node_role() { printf 'controller\n'; }
        install_systemd_units() { [ "$#" = 0 ] && normalized=1; }
        systemctl() {
          [ "$1" = --user ] && [ "$2" = restart ] || return 2
          restarted="${restarted} $3"
        }
        systemd_unit_active() { return 0; }

        finalize_script_update
        [ "$migrated" = 1 ]
        [ "$normalized" = 1 ]
        [[ "$restarted" == *vioran-monitor.service* ]]
        [[ "$restarted" != *vioran-agent-api.service* ]]
        [[ "$restarted" != *vioran-webui.service* ]]
    ''')

    assert result.returncode == 0, result.stdout + result.stderr
    assert '按当前节点角色' in result.stdout
