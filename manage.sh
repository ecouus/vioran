#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUNTIME_DIR="${SCRIPT_DIR}/runtime"
ENV_FILE="${SCRIPT_DIR}/.env"
ENV_EXAMPLE="${SCRIPT_DIR}/.env.example"
DATABASE_FILE="${SCRIPT_DIR}/vioran.db"
CONFIG_FILE="${DATABASE_FILE}"
BACKEND_PID_FILE="${RUNTIME_DIR}/vioran.pid"
WEBUI_PID_FILE="${RUNTIME_DIR}/webui.pid"
AGENT_API_PID_FILE="${RUNTIME_DIR}/agent_api.pid"
MONITOR_LOG_FILE="${RUNTIME_DIR}/monitor.log"
WEBUI_LOG_FILE="${RUNTIME_DIR}/webui.log"
AGENT_API_LOG_FILE="${RUNTIME_DIR}/agent_api.log"
STOP_CONTEXT_FILE="${RUNTIME_DIR}/stop_context.json"
SYSTEMD_UNIT_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
PLACEHOLDER_SENDKEY="SCTxxxxxxxxxxxxxxxx"
REPO_URL="https://github.com/ecouus/vioran"
REPO_ZIP_URL="${REPO_URL}/archive/refs/heads/main.zip"
PYTHON_BIN=""
LAST_GENERATED_PASSWORD=""
LAST_GENERATED_AGENT_TOKEN=""
COLOR_RESET=""
COLOR_HIGHLIGHT=""
COLOR_CYAN=""
COLOR_GREEN=""
COLOR_RED=""
COLOR_DIM=""
PORT_INSPECT_STATE="free"
declare -a PORT_INSPECT_PROJECT_PIDS=()
declare -a PORT_INSPECT_OTHER_PIDS=()
# `join` temporarily changes a node into an Agent so its health endpoint can
# prove its identity to the controller.  Keep enough state to restore the
# original local deployment if that staging step fails.
JOIN_STAGE_ACTIVE=0
JOIN_ORIGINAL_ROLE=""
JOIN_ORIGINAL_AGENT_HOST=""
JOIN_AGENT_HOST_CHANGED=0
JOIN_TAILSCALE_IP=""
JOIN_TOKEN_FILE=""
JOIN_SYSTEMD_AVAILABLE=0
JOIN_AGENT_API_WAS_RUNNING=0
JOIN_AGENT_API_STARTED=0
JOIN_AGENT_API_RESTARTED=0
JOIN_MONITOR_STARTED=0
declare -a JOIN_ENABLED_TARGETS=()
UPDATE_BACKUP_DIR=""
UPDATE_SYSTEMD_AVAILABLE=0
UPDATE_BACKEND_WAS_RUNNING=0
UPDATE_WEBUI_WAS_RUNNING=0
UPDATE_AGENT_API_WAS_RUNNING=0

need_cmd() {
  local cmd="$1"
  local hint="${2:-}"
  if command -v "${cmd}" >/dev/null 2>&1; then
    return 0
  fi

  echo "错误：未找到命令 ${cmd}"
  [ -n "${hint}" ] && echo "${hint}"
  exit 1
}

check_manage_requirements() {
  need_cmd bash "请先安装 bash。"
  need_cmd nohup "请先安装 coreutils / busybox 中的 nohup。"
  need_cmd grep
  need_cmd cut
  need_cmd tail
  need_cmd tr
  need_cmd pgrep "请先安装 procps。"
  need_cmd pkill "请先安装 procps。"
  need_cmd ps "请先安装 procps。"
}

init_colors() {
  if [ -t 1 ]; then
    COLOR_RESET=$'\033[0m'
    COLOR_HIGHLIGHT=$'\033[1;33m'
    COLOR_CYAN=$'\033[1;36m'
    COLOR_GREEN=$'\033[1;32m'
    COLOR_RED=$'\033[1;31m'
    COLOR_DIM=$'\033[2m'
  fi
}

menu_rule() {
  printf '%s────────────────────────────────────────────────────────%s\n' "${COLOR_DIM}" "${COLOR_RESET}"
}

clear_screen() {
  [ -t 1 ] || return 0
  if command -v clear >/dev/null 2>&1; then
    clear
  else
    printf '\033[2J\033[H'
  fi
}

menu_title() {
  local title="$1"
  printf '\n%s╭────────────────────────────────────────────────────────╮%s\n' "${COLOR_CYAN}" "${COLOR_RESET}"
  printf '%s│  %-54s│%s\n' "${COLOR_CYAN}" "${title}" "${COLOR_RESET}"
  printf '%s╰────────────────────────────────────────────────────────╯%s\n' "${COLOR_CYAN}" "${COLOR_RESET}"
}

menu_item() {
  printf '  %s%s%s  %s\n' "${COLOR_HIGHLIGHT}" "$1" "${COLOR_RESET}" "$2"
}

status_badge() {
  case "$1" in
    运行中*|active*) printf '%s●%s %s' "${COLOR_GREEN}" "${COLOR_RESET}" "$1" ;;
    失败*|failed*) printf '%s●%s %s' "${COLOR_RED}" "${COLOR_RESET}" "$1" ;;
    *) printf '%s○%s %s' "${COLOR_DIM}" "${COLOR_RESET}" "$1" ;;
  esac
}

find_python_bin() {
  local candidate missing pip_cmd
  if [ -n "${PYTHON_BIN}" ]; then
    return 0
  fi

  # Enrollment creates a project-local venv. Prefer it so both interactive
  # commands and generated systemd units keep using the installed packages.
  for candidate in "${SCRIPT_DIR}/.venv/bin/python" python3 python; do
    if [ ! -x "${candidate}" ] && ! command -v "${candidate}" >/dev/null 2>&1; then
      continue
    fi
    # 找到解释器，逐个检测依赖
    missing=""
    "${candidate}" -c "import werkzeug.security" >/dev/null 2>&1 || missing="${missing} flask"
    "${candidate}" -c "import psutil"            >/dev/null 2>&1 || missing="${missing} psutil"
    "${candidate}" -c "import httpx"             >/dev/null 2>&1 || missing="${missing} 'httpx[socks]' 'httpcore[socks]'"
    if [ -z "${missing}" ]; then
      PYTHON_BIN="${candidate}"
      return 0
    fi
    # 有缺失依赖，给出明确安装指引
    pip_cmd="$(command -v pip3 2>/dev/null || command -v pip 2>/dev/null || echo pip)"
    echo "错误：找到 ${candidate}，但缺少必要依赖：${missing}"
    echo "请运行：${pip_cmd} install${missing}"
    exit 1
  done

  echo "错误：未找到可用的 Python 3 解释器，请先安装 Python 3。"
  exit 1
}

check_backend_requirements() {
  need_cmd curl "请先安装 curl。"
  need_cmd xargs "请先安装 findutils。"
  find_python_bin
  if ! command -v nvidia-smi >/dev/null 2>&1; then
    echo "警告：未找到 nvidia-smi；monitor.py 将以无 GPU 模式运行。"
  fi
}

check_webui_requirements() {
  find_python_bin
}

systemd_user_available() {
  command -v systemctl >/dev/null 2>&1 || return 1
  systemctl --user show-environment >/dev/null 2>&1
}

install_systemd_units() {
  # Pass 1 while staging a `join`: install/reload unit definitions but do not
  # change the target enabled at login until the controller accepts the node.
  local preserve_enabled_target="${1:-0}"
  local python_exec target_unit legacy_target_enabled=0
  systemd_user_available || return 1
  find_python_bin
  python_exec="$(command -v "${PYTHON_BIN}")"
  mkdir -p "${SYSTEMD_UNIT_DIR}"
  sed -e "s|__SCRIPT_DIR__|${SCRIPT_DIR}|g" \
      -e "s|__PYTHON_BIN__|${python_exec}|g" \
      "${SCRIPT_DIR}/systemd/vioran-webui.service.in" \
      > "${SYSTEMD_UNIT_DIR}/vioran-webui.service"
  sed -e "s|__SCRIPT_DIR__|${SCRIPT_DIR}|g" \
      -e "s|__PYTHON_BIN__|${python_exec}|g" \
      "${SCRIPT_DIR}/systemd/vioran-monitor.service.in" \
      > "${SYSTEMD_UNIT_DIR}/vioran-monitor.service"
  sed -e "s|__SCRIPT_DIR__|${SCRIPT_DIR}|g" \
      -e "s|__PYTHON_BIN__|${python_exec}|g" \
      "${SCRIPT_DIR}/systemd/vioran-agent-api.service.in" \
      > "${SYSTEMD_UNIT_DIR}/vioran-agent-api.service"
  install -m 0644 "${SCRIPT_DIR}/systemd/vioran-controller.target" "${SYSTEMD_UNIT_DIR}/vioran-controller.target"
  install -m 0644 "${SCRIPT_DIR}/systemd/vioran-agent.target" "${SYSTEMD_UNIT_DIR}/vioran-agent.target"
  if systemctl --user is-enabled --quiet vioran.target 2>/dev/null; then
    legacy_target_enabled=1
  fi
  systemctl --user disable vioran.target >/dev/null 2>&1 || true
  rm -f "${SYSTEMD_UNIT_DIR}/vioran.target"
  systemctl --user daemon-reload
  if [ "${preserve_enabled_target}" = "1" ]; then
    if [ "${legacy_target_enabled}" = "1" ]; then
      systemctl --user enable vioran-controller.target >/dev/null
    fi
    return 0
  fi
  target_unit="$(role_target_unit)"
  systemctl --user disable vioran-controller.target vioran-agent.target >/dev/null 2>&1 || true
  if [ "${target_unit}" = "vioran-controller.target" ]; then
    systemctl --user disable --now vioran-agent-api.service >/dev/null 2>&1 || true
  else
    systemctl --user disable --now vioran-webui.service >/dev/null 2>&1 || true
  fi
  systemctl --user enable "${target_unit}" >/dev/null
}

start_systemd_target() {
  local target_unit
  install_systemd_units || return 1
  target_unit="$(role_target_unit)"
  systemctl --user start "${target_unit}"
}

stop_systemd_unit() {
  local unit="$1"
  systemd_user_available || return 1
  systemctl --user stop "${unit}"
}

systemd_unit_active() {
  local unit="$1"
  systemd_user_available || return 1
  systemctl --user is-active --quiet "${unit}"
}

ensure_runtime_dir() {
  mkdir -p "${RUNTIME_DIR}"
}

set_private_file_mode() {
  local path="$1"
  [ -e "${path}" ] || return 0
  chmod 600 "${path}" 2>/dev/null || true
}

mask_value() {
  local value="$1"
  local length=${#value}
  if [ "$length" -le 6 ]; then
    printf '***'
  else
    printf '%s***%s' "${value:0:3}" "${value: -3}"
  fi
}

env_value() {
  local key="$1"
  [ -f "${ENV_FILE}" ] || return 0
  grep -E "^${key}=" "${ENV_FILE}" | tail -n1 | cut -d= -f2- || true
}

set_env_value() {
  local key="$1"
  local value="$2"
  local tmp="${ENV_FILE}.tmp"
  local replaced=0

  : > "${tmp}"
  if [ -f "${ENV_FILE}" ]; then
    while IFS= read -r line || [ -n "${line}" ]; do
      if [[ "${line}" == "${key}="* ]]; then
        printf '%s=%s\n' "${key}" "${value}" >> "${tmp}"
        replaced=1
      else
        printf '%s\n' "${line}" >> "${tmp}"
      fi
    done < "${ENV_FILE}"
  fi

  if [ "${replaced}" -eq 0 ]; then
    [ -s "${tmp}" ] && printf '\n' >> "${tmp}"
    printf '%s=%s\n' "${key}" "${value}" >> "${tmp}"
  fi

  mv "${tmp}" "${ENV_FILE}"
  set_private_file_mode "${ENV_FILE}"
}

config_value() {
  local key="$1"
  local fallback="$2"
  local candidate

  for candidate in "${PYTHON_BIN}" python3 python; do
    [ -n "${candidate}" ] || continue
    command -v "${candidate}" >/dev/null 2>&1 || continue
    "${candidate}" -c "
import sys
sys.path.insert(0, sys.argv[1])
from storage import load_config_file
try:
    value = load_config_file(sys.argv[2]).get(sys.argv[3], sys.argv[4])
except Exception:
    value = sys.argv[4]
if isinstance(value, bool):
    print('true' if value else 'false')
elif isinstance(value, (str, int, float)):
    print(value)
else:
    print(sys.argv[4])
" "${SCRIPT_DIR}" "${CONFIG_FILE}" "${key}" "${fallback}"
    return 0
  done

  printf '%s\n' "${fallback}"
}

get_node_role() {
  local role
  role="$(config_value node_role controller)"
  case "${role}" in
    agent) printf 'agent\n' ;;
    standalone|controller) printf 'controller\n' ;;
    *) printf 'controller\n' ;;
  esac
}

node_role_label() {
  case "$1" in
    agent) printf '分控端 (agent)' ;;
    *) printf '主控端 (controller)' ;;
  esac
}

role_target_unit() {
  case "$(get_node_role)" in
    agent) printf 'vioran-agent.target\n' ;;
    *) printf 'vioran-controller.target\n' ;;
  esac
}

set_node_role() {
  local role="$1"
  case "${role}" in
    controller|agent) ;;
    *) echo "错误：不支持的节点角色 ${role}。" >&2; return 1 ;;
  esac
  check_webui_requirements
  LAST_GENERATED_AGENT_TOKEN="$("${PYTHON_BIN}" -c "
import secrets, sys
sys.path.insert(0, sys.argv[1])
from storage import load_config_file, save_config_file

path, role = sys.argv[2:]
cfg = load_config_file(path)
cfg['node_role'] = role
generated = ''
if role == 'agent' and not str(cfg.get('agent_token', '')).strip():
    generated = secrets.token_urlsafe(32)
    cfg['agent_token'] = generated
save_config_file(path, cfg)
print(generated)
" "${SCRIPT_DIR}" "${CONFIG_FILE}" "${role}")"
}

prompt_node_role() {
  local choice role current
  current="$(get_node_role)"
  echo "当前节点角色：$(node_role_label "${current}")"
  echo "请选择部署角色："
  echo "1. 主控端：monitor.py + WebUI"
  echo "2. 分控端：monitor.py + Agent API"
  printf '输入编号（直接回车保留当前角色）： '
  read -r choice

  case "${choice}" in
    '')
      echo "已保留：$(node_role_label "${current}")。"
      return 0
      ;;
    1) role="controller" ;;
    2) role="agent" ;;
    *)
      echo "无效输入，已保留原角色。"
      return 1
      ;;
  esac

  set_node_role "${role}"
  echo "节点角色已更新为：$(node_role_label "${role}")。"
  if [ -n "${LAST_GENERATED_AGENT_TOKEN}" ]; then
    echo "已生成 Agent 配对令牌：${LAST_GENERATED_AGENT_TOKEN}"
    echo "请妥善保存；也可稍后从 Agent API 管理菜单查看。"
  elif [ "${role}" = "agent" ]; then
    echo "Agent 配对令牌已保留，可从 Agent API 管理菜单查看。"
  fi

  if systemd_user_available; then
    install_systemd_units
    echo "已将用户级 systemd 默认启动目标切换为：$(role_target_unit)"
    echo "当前正在运行的服务不会自动重启，请使用“一键停止全部服务”后再按新角色启动。"
  fi
}

load_env_exports() {
  [ -f "${ENV_FILE}" ] || return 0
  local line key value
  while IFS= read -r line || [ -n "${line}" ]; do
    line="${line#"${line%%[![:space:]]*}"}"
    [[ -z "${line}" || "${line}" == '#'* ]] && continue
    [[ "${line}" != *=* ]] && continue
    key="${line%%=*}"
    value="${line#*=}"
    if [[ "${value}" == '"'*'"' ]]; then
      value="${value:1:${#value}-2}"
    elif [[ "${value}" == "'"*"'" ]]; then
      value="${value:1:${#value}-2}"
    fi
    export "${key}=${value}"
  done < "${ENV_FILE}"
}

has_notify_channel() {
  local sc bark sk
  sc="$(env_value SERVERCHAN_KEYS)"
  bark="$(env_value BARK_CONFIGS)"
  sk="$(env_value SENDKEY)"
  [ -n "${sc}" ] || [ -n "${bark}" ] || ([ -n "${sk}" ] && ! is_placeholder_sendkey "${sk}")
}

config_has_notify_channel() {
  find_python_bin
  "${PYTHON_BIN}" -c "
import sys
sys.path.insert(0, sys.argv[1])
from storage import load_config_file
try:
    cfg = load_config_file(sys.argv[2])
except Exception:
    raise SystemExit(1)

sendkey = str(cfg.get('sendkey', '')).strip()
serverchan_keys = [str(k).strip() for k in cfg.get('serverchan_keys', []) if str(k).strip()]
bark_configs = [
    b for b in cfg.get('bark_configs', [])
    if isinstance(b, dict) and str(b.get('url', '')).strip() and str(b.get('key', '')).strip()
]
raise SystemExit(0 if (sendkey or serverchan_keys or bark_configs) else 1)
" "${SCRIPT_DIR}" "${CONFIG_FILE}"
}

any_notify_channel_configured() {
  has_notify_channel || config_has_notify_channel
}

prompt_notify_channel() {
  ensure_env_file
  local choice bark_url bark_key value

  if has_notify_channel; then
    echo "检测到已配置推送渠道："
    local sc bark sk
    sc="$(env_value SERVERCHAN_KEYS)"
    bark="$(env_value BARK_CONFIGS)"
    sk="$(env_value SENDKEY)"
    [ -n "${sc}"   ] && echo "  SERVERCHAN_KEYS: 已配置（明文已隐藏）"
    [ -n "${bark}" ] && echo "  BARK_CONFIGS:    已配置（明文已隐藏）"
    [ -n "${sk}"   ] && ! is_placeholder_sendkey "${sk}" && echo "  SENDKEY:         $(mask_value "${sk}")"
    printf '按回车保留；输入 1 重新配置 Server Chan，输入 2 重新配置 Bark [回车保留]: '
    read -r choice
    [ -z "${choice}" ] && return 0
  else
    echo "请选择推送渠道（选 0 跳过，后续在 WebUI 设置页配置）："
    echo "1. Server Chan"
    echo "2. Bark"
    echo "0. 跳过"
    printf '输入编号： '
    read -r choice
  fi

  case "${choice}" in
    1)
      printf '请输入 Server Chan 密钥（SCTxxx 格式）： '
      read -r value
      if [ -n "${value}" ]; then
        set_env_value SERVERCHAN_KEYS "${value}"
        echo "已保存。如需配置多个密钥，请在 WebUI 设置页或直接编辑 .env 中的 SERVERCHAN_KEYS（逗号分隔）。"
      fi
      ;;
    2)
      printf '请输入 Bark 服务器地址（如 https://api.day.app）： '
      read -r bark_url
      printf '请输入 Bark 设备 Key： '
      read -r bark_key
      if [ -n "${bark_url}" ] && [ -n "${bark_key}" ]; then
        set_env_value BARK_CONFIGS "${bark_url}|${bark_key}"
        echo "已保存。如需配置多个地址，请在 WebUI 设置页或直接编辑 .env 中的 BARK_CONFIGS（逗号分隔）。"
      fi
      ;;
    0|'')
      echo "已跳过。可稍后在主控端 WebUI 设置页配置。"
      ;;
    *)
      echo "无效输入，已跳过。"
      ;;
  esac
}

is_placeholder_sendkey() {
  local value="$1"
  [ -z "${value}" ] || [ "${value}" = "${PLACEHOLDER_SENDKEY}" ]
}

ensure_env_file() {
  if [ -f "${ENV_FILE}" ]; then
    return 0
  fi
  if [ ! -f "${ENV_EXAMPLE}" ]; then
    echo "错误：未找到 ${ENV_EXAMPLE}"
    exit 1
  fi
  cp "${ENV_EXAMPLE}" "${ENV_FILE}"
  set_private_file_mode "${ENV_FILE}"
  echo "已创建 ${ENV_FILE}"
}

prompt_sendkey() {
  local current new_value
  ensure_env_file
  current="$(env_value SENDKEY)"

  if ! is_placeholder_sendkey "${current}"; then
    printf '检测到 .env 已配置 SENDKEY（%s），按回车保留或输入新值覆盖： ' "$(mask_value "${current}")"
    read -r new_value
    if [ -z "${new_value}" ]; then
      echo "保留现有 SENDKEY。"
      return 0
    fi
    current="${new_value}"
  fi

  while is_placeholder_sendkey "${current}"; do
    printf '请输入 SENDKEY： '
    read -r current
    if is_placeholder_sendkey "${current}"; then
      echo "SENDKEY 不能为空，也不能使用示例值。"
    fi
  done

  set_env_value SENDKEY "${current}"
  echo "已更新 ${ENV_FILE} 中的 SENDKEY。"
}

read_pid_file() {
  local pid_file="$1"
  [ -f "${pid_file}" ] || return 1
  tr -d '[:space:]' < "${pid_file}"
}

is_pid_running() {
  local pid="$1"
  [ -n "${pid}" ] || return 1
  kill -0 "${pid}" >/dev/null 2>&1
}

expected_script_for_pid_file() {
  case "$1" in
    "${BACKEND_PID_FILE}") printf '%s/monitor.py\n' "${SCRIPT_DIR}" ;;
    "${WEBUI_PID_FILE}") printf '%s/webui.py\n' "${SCRIPT_DIR}" ;;
    "${AGENT_API_PID_FILE}") printf '%s/agent_api.py\n' "${SCRIPT_DIR}" ;;
    *) return 1 ;;
  esac
}

is_project_script_process() {
  local pid="$1"
  local script_path="$2"
  local arg cmd

  is_pid_running "${pid}" || return 1

  # `/proc/<pid>/cmdline` preserves argv boundaries.  Requiring the project
  # script to be an actual argv entry is deliberately stricter than merely
  # finding its text in `ps`: a recycled PID could otherwise belong to an
  # unrelated command whose argument happens to mention this path.
  if [ -r "/proc/${pid}/cmdline" ]; then
    while IFS= read -r -d '' arg; do
      [ "${arg}" = "${script_path}" ] && return 0
    done < "/proc/${pid}/cmdline"
    return 1
  fi

  # Some non-Linux platforms do not expose /proc.  Be conservative there as
  # well; this fallback is only used when argv boundaries are unavailable.
  cmd="$(process_cmdline "${pid}")"
  [[ "${cmd}" == *"${script_path}"* ]]
}

find_project_script_pids() {
  local script_path="$1"
  local line pid cmd

  while IFS= read -r line; do
    [ -n "${line}" ] || continue
    if [[ ! "${line}" =~ ^[[:space:]]*([0-9]+)[[:space:]]+(.*)$ ]]; then
      continue
    fi
    pid="${BASH_REMATCH[1]}"
    cmd="${BASH_REMATCH[2]}"
    [ "${pid}" = "$$" ] && continue
    [[ "${cmd}" == *"${script_path}"* ]] || continue
    is_project_script_process "${pid}" "${script_path}" || continue
    printf '%s\n' "${pid}"
  done < <(ps -eo pid=,args=)
}

service_running() {
  local pid_file="$1"
  local pid script_path
  pid="$(read_pid_file "${pid_file}" 2>/dev/null || true)"
  script_path="$(expected_script_for_pid_file "${pid_file}" 2>/dev/null || true)"
  if [ -n "${script_path}" ]; then
    is_project_script_process "${pid}" "${script_path}"
  else
    is_pid_running "${pid}"
  fi
}

print_recent_log() {
  local log_file="$1"
  [ -f "${log_file}" ] || return 0
  echo "最近日志（${log_file}）："
  tail -n 40 "${log_file}" || true
}

wait_for_service() {
  local pid_file="$1"
  local label="$2"
  local log_file="$3"
  local attempt=0

  while [ "${attempt}" -lt 25 ]; do
    if service_running "${pid_file}"; then
      local pid
      pid="$(read_pid_file "${pid_file}")"
      echo "${label} 已启动，PID=${pid}"
      return 0
    fi
    sleep 2
    attempt=$((attempt + 1))
  done

  echo "${label} 启动失败，请先查看日志定位问题。"
  print_recent_log "${log_file}"
  return 1
}

bootstrap_config() {
  local announce_password="${1:-1}"
  check_webui_requirements
  load_env_exports
  LAST_GENERATED_PASSWORD="$("${PYTHON_BIN}" -c "
import os, sys
sys.path.insert(0, sys.argv[1])
from config_bootstrap import ensure_config
_, password = ensure_config(sys.argv[1], initial_password=os.environ.get('VIORAN_PASSWORD') or None)
print(password or '')
" "${SCRIPT_DIR}")"

  if [ "${announce_password}" = "1" ] && [ -n "${LAST_GENERATED_PASSWORD}" ]; then
    echo
    printf '首次运行已生成 WebUI 初始密码：%s%s%s\n' \
      "${COLOR_HIGHLIGHT}" "${LAST_GENERATED_PASSWORD}" "${COLOR_RESET}"
    echo "请妥善保存，后续可在 WebUI 或本脚本中修改。"
    echo
  fi
}

start_backend() {
  local preserve_enabled_target="${2:-0}"
  check_backend_requirements
  if ! any_notify_channel_configured; then
    echo "当前未配置推送渠道；仍将启动 monitor.py，通知暂不发送。"
  fi
  if systemd_user_available; then
    install_systemd_units "${preserve_enabled_target}"
    systemctl --user start vioran-monitor.service
    return 0
  fi
  if service_running "${BACKEND_PID_FILE}"; then
    echo "monitor.py 已在运行。"
    return 0
  fi

  local -a existing_pids=()
  mapfile -t existing_pids < <(pgrep -f "${SCRIPT_DIR}/monitor.py" || true)
  if [ "${#existing_pids[@]}" -gt 0 ]; then
    echo "检测到已有 monitor.py 进程在运行（PID: ${existing_pids[*]}），跳过启动。"
    printf '%s\n' "${existing_pids[0]}" > "${BACKEND_PID_FILE}"
    return 0
  fi

  load_env_exports
  ensure_runtime_dir
  if command -v setsid >/dev/null 2>&1; then
    setsid "${PYTHON_BIN:-python3}" "${SCRIPT_DIR}/monitor.py" >> "${MONITOR_LOG_FILE}" 2>&1 < /dev/null &
  else
    echo "警告：未找到 setsid，使用 nohup 回退；Ctrl-C 隔离效果会弱一些。"
    nohup "${PYTHON_BIN:-python3}" "${SCRIPT_DIR}/monitor.py" >> "${MONITOR_LOG_FILE}" 2>&1 < /dev/null &
  fi
  wait_for_service "${BACKEND_PID_FILE}" "monitor.py" "${MONITOR_LOG_FILE}"
}

get_agent_host() {
  config_value agent_host 0.0.0.0
}

set_agent_host() {
  local host="$1"
  check_webui_requirements
  "${PYTHON_BIN}" -c "
import sys
sys.path.insert(0, sys.argv[1])
from storage import load_config_file, save_config_file

path, host = sys.argv[2:]
cfg = load_config_file(path)
cfg['agent_host'] = host
save_config_file(path, cfg)
" "${SCRIPT_DIR}" "${CONFIG_FILE}" "${host}"
}

get_agent_port() {
  config_value agent_port 6780
}

start_agent_api() {
  local preserve_enabled_target="${1:-0}"
  check_webui_requirements
  if [ ! -f "${SCRIPT_DIR}/agent_api.py" ]; then
    echo "错误：未找到 ${SCRIPT_DIR}/agent_api.py，请先拉取包含 Agent API 的完整版本。"
    return 1
  fi

  if systemd_user_available; then
    install_systemd_units "${preserve_enabled_target}"
    systemctl --user start vioran-agent-api.service
    return 0
  fi

  if service_running "${AGENT_API_PID_FILE}"; then
    echo "Agent API 已在运行。"
    return 0
  fi

  local -a existing_pids=()
  mapfile -t existing_pids < <(pgrep -f "${SCRIPT_DIR}/agent_api.py" || true)
  if [ "${#existing_pids[@]}" -gt 0 ]; then
    echo "检测到已有 Agent API 进程在运行（PID: ${existing_pids[*]}），跳过启动。"
    printf '%s\n' "${existing_pids[0]}" > "${AGENT_API_PID_FILE}"
    return 0
  fi

  load_env_exports
  ensure_runtime_dir
  nohup "${PYTHON_BIN}" "${SCRIPT_DIR}/agent_api.py" >> "${AGENT_API_LOG_FILE}" 2>&1 &
  wait_for_service "${AGENT_API_PID_FILE}" "Agent API" "${AGENT_API_LOG_FILE}"
}

get_webui_port() {
  config_value webui_port 6777
}

process_cmdline() {
  local pid="$1"
  ps -p "${pid}" -o args= 2>/dev/null || true
}

is_project_webui_process() {
  local pid="$1"
  is_project_script_process "${pid}" "${SCRIPT_DIR}/webui.py"
}

known_service_label() {
  local cmd="$1"
  if [[ "${cmd}" == *"${SCRIPT_DIR}/monitor.py"* ]]; then
    printf 'monitor.py'
  elif [[ "${cmd}" == *"${SCRIPT_DIR}/agent_api.py"* ]]; then
    printf 'Agent API'
  elif [[ "${cmd}" == *"${SCRIPT_DIR}/webui.py"* ]]; then
    printf 'webui.py'
  elif [[ "${cmd}" == *"${SCRIPT_DIR}/manage.sh"* ]]; then
    printf 'manage.sh'
  else
    printf '项目相关进程'
  fi
}

get_port_listener_pids() {
  local port="$1"
  local pid
  declare -A seen=()

  if command -v ss >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -n "${pid}" ] || continue
      [ -n "${seen[${pid}]:-}" ] && continue
      seen["${pid}"]=1
      printf '%s\n' "${pid}"
    done < <(
      ss -ltnp "( sport = :${port} )" 2>/dev/null |
        grep -oE 'pid=[0-9]+' |
        cut -d= -f2
    )
    return 0
  fi

  if command -v lsof >/dev/null 2>&1; then
    while IFS= read -r pid; do
      [ -n "${pid}" ] || continue
      [ -n "${seen[${pid}]:-}" ] && continue
      seen["${pid}"]=1
      printf '%s\n' "${pid}"
    done < <(lsof -nP -iTCP:"${port}" -sTCP:LISTEN -t 2>/dev/null || true)
    return 0
  fi

  return 1
}

inspect_port_usage() {
  local port="$1"
  local pid listener_output
  PORT_INSPECT_STATE="free"
  PORT_INSPECT_PROJECT_PIDS=()
  PORT_INSPECT_OTHER_PIDS=()

  if ! listener_output="$(get_port_listener_pids "${port}")"; then
    PORT_INSPECT_STATE="unknown"
    return 0
  fi

  while IFS= read -r pid; do
    [ -n "${pid}" ] || continue
    if is_project_webui_process "${pid}"; then
      PORT_INSPECT_PROJECT_PIDS+=("${pid}")
    else
      PORT_INSPECT_OTHER_PIDS+=("${pid}")
    fi
  done <<< "${listener_output}"

  if [ "${#PORT_INSPECT_PROJECT_PIDS[@]}" -eq 0 ] && [ "${#PORT_INSPECT_OTHER_PIDS[@]}" -eq 0 ]; then
    PORT_INSPECT_STATE="free"
  elif [ "${#PORT_INSPECT_PROJECT_PIDS[@]}" -gt 0 ] && [ "${#PORT_INSPECT_OTHER_PIDS[@]}" -eq 0 ]; then
    PORT_INSPECT_STATE="project"
  elif [ "${#PORT_INSPECT_PROJECT_PIDS[@]}" -eq 0 ] && [ "${#PORT_INSPECT_OTHER_PIDS[@]}" -gt 0 ]; then
    PORT_INSPECT_STATE="external"
  else
    PORT_INSPECT_STATE="mixed"
  fi

  return 0
}

show_pid_details() {
  local pid="$1"
  local cmd
  cmd="$(process_cmdline "${pid}")"
  if [ -n "${cmd}" ]; then
    printf 'PID %s: %s\n' "${pid}" "${cmd}"
  else
    printf 'PID %s: <命令行不可用>\n' "${pid}"
  fi
}

cleanup_pid_files_for_pid() {
  local pid="$1"
  local recorded_pid pid_file
  for pid_file in "${BACKEND_PID_FILE}" "${WEBUI_PID_FILE}" "${AGENT_API_PID_FILE}"; do
    recorded_pid="$(read_pid_file "${pid_file}" 2>/dev/null || true)"
    if [ -n "${recorded_pid}" ] && [ "${recorded_pid}" = "${pid}" ]; then
      rm -f "${pid_file}"
    fi
  done
}

stop_pid_gracefully() {
  local pid="$1"
  local label="$2"
  local attempt=0

  if ! is_pid_running "${pid}"; then
    cleanup_pid_files_for_pid "${pid}"
    echo "${label} 不在运行。"
    return 0
  fi

  kill "${pid}" >/dev/null 2>&1 || true
  while [ "${attempt}" -lt 5 ]; do
    if ! is_pid_running "${pid}"; then
      cleanup_pid_files_for_pid "${pid}"
      echo "${label} 已停止。"
      return 0
    fi
    sleep 1
    attempt=$((attempt + 1))
  done

  kill -9 "${pid}" >/dev/null 2>&1 || true
  sleep 1
  cleanup_pid_files_for_pid "${pid}"
  if is_pid_running "${pid}"; then
    echo "${label} 停止失败，请手动处理。"
    return 1
  fi

  echo "${label} 已强制停止。"
  return 0
}

check_webui_port() {
  local port="$1"
  local pid

  inspect_port_usage "${port}"

  case "${PORT_INSPECT_STATE}" in
    free)
      return 0
      ;;
    project)
      echo "检测到端口 ${port} 已被本项目之前启动的 WebUI 占用。"
      for pid in "${PORT_INSPECT_PROJECT_PIDS[@]}"; do
        show_pid_details "${pid}"
      done
      if ! prompt_yes_no "是否终止旧实例并覆盖启动？"; then
        echo "已取消启动。"
        return 1
      fi
      for pid in "${PORT_INSPECT_PROJECT_PIDS[@]}"; do
        stop_pid_gracefully "${pid}" "旧 WebUI 进程(PID ${pid})" || return 1
      done
      inspect_port_usage "${port}"
      if [ "${PORT_INSPECT_STATE}" = "free" ]; then
        return 0
      fi
      echo "错误：端口 ${port} 仍未释放，请稍后重试。"
      return 1
      ;;
    external)
      echo "错误：端口 ${port} 已被其他进程占用，WebUI 无法启动。"
      for pid in "${PORT_INSPECT_OTHER_PIDS[@]}"; do
        show_pid_details "${pid}"
      done
      return 1
      ;;
    mixed)
      echo "错误：端口 ${port} 同时被本项目和其他进程占用，未自动覆盖。"
      for pid in "${PORT_INSPECT_PROJECT_PIDS[@]}"; do
        show_pid_details "${pid}"
      done
      for pid in "${PORT_INSPECT_OTHER_PIDS[@]}"; do
        show_pid_details "${pid}"
      done
      return 1
      ;;
  esac

  echo "错误：无法确认端口 ${port} 的占用状态。"
  return 1
}

start_webui() {
  check_webui_requirements

  if systemd_user_available; then
    install_systemd_units
    systemctl --user start vioran-webui.service
    return 0
  fi

  local port
  port="$(get_webui_port)"
  check_webui_port "${port}" || return 1

  ensure_runtime_dir
  nohup "${PYTHON_BIN}" "${SCRIPT_DIR}/webui.py" >> "${WEBUI_LOG_FILE}" 2>&1 &
  wait_for_service "${WEBUI_PID_FILE}" "WebUI" "${WEBUI_LOG_FILE}"
}

record_monitor_stop_context() {
  local pid="$1"
  local source="$2"
  local operator requester tty_name python_cmd=""
  if [ -n "${PYTHON_BIN}" ] && command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    python_cmd="${PYTHON_BIN}"
  elif command -v python3 >/dev/null 2>&1; then
    python_cmd="python3"
  elif command -v python >/dev/null 2>&1; then
    python_cmd="python"
  else
    return 0
  fi
  operator="${SUDO_USER:-${USER:-unknown}}"
  requester="${USER:-unknown}"
  tty_name="$(tty 2>/dev/null || true)"
  "${python_cmd}" -c "
import json, os, sys
path, pid, operator, requester, source, tty_name = sys.argv[1:]
data = {
    'pid': int(pid),
    'operator': operator,
    'requester': requester,
    'source': source,
    'tty': tty_name,
    'requested_at': __import__('datetime').datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
}
tmp = path + '.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    json.dump(data, f, indent=2, ensure_ascii=False)
    f.write('\\n')
os.chmod(tmp, 0o600)
os.replace(tmp, path)
" "${STOP_CONTEXT_FILE}" "${pid}" "${operator}" "${requester}" "${source}" "${tty_name}"
}

stop_service() {
  local label="$1"
  local pid_file="$2"
  local script_path="$3"
  local pid cmd
  local -a matched_pids=()

  pid="$(read_pid_file "${pid_file}" 2>/dev/null || true)"
  if is_pid_running "${pid}"; then
    if is_project_script_process "${pid}" "${script_path}"; then
      if [ "${pid_file}" = "${BACKEND_PID_FILE}" ]; then
        record_monitor_stop_context "${pid}" "manage.sh stop_service:${label}"
      fi
      stop_pid_gracefully "${pid}" "${label}" || return 1
      rm -f "${pid_file}"
      return 0
    fi

    # PID files survive crashes.  A recycled PID must never be trusted just
    # because it is alive: it may now belong to tmux, a training task, or an
    # unrelated service.
    cmd="$(process_cmdline "${pid}")"
    echo "警告：${pid_file} 中的 PID ${pid} 不属于 ${script_path}，已忽略并清理陈旧 PID 文件。" >&2
    [ -n "${cmd}" ] && echo "当前命令：${cmd}" >&2
    rm -f "${pid_file}"
  fi

  mapfile -t matched_pids < <(find_project_script_pids "${script_path}")
  if [ "${#matched_pids[@]}" -gt 0 ]; then
    for pid in "${matched_pids[@]}"; do
      if [ "${pid_file}" = "${BACKEND_PID_FILE}" ]; then
        record_monitor_stop_context "${pid}" "manage.sh stop_service:${label}"
      fi
      stop_pid_gracefully "${pid}" "${label} (PID ${pid})" || return 1
    done
    rm -f "${pid_file}"
    return 0
  fi

  rm -f "${pid_file}"
  echo "${label} 当前未运行。"
}

stop_all_services() {
  if systemd_user_available; then
    systemctl --user stop \
      vioran-monitor.service \
      vioran-webui.service \
      vioran-agent-api.service \
      vioran.target \
      vioran-controller.target \
      vioran-agent.target || true
    echo "monitor.py、Agent API 和 WebUI 已停止。"
    return 0
  fi

  stop_service "monitor.py" "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py"
  stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"
  stop_service "WebUI" "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py"
  echo "monitor.py、Agent API 和 WebUI 已停止。"
}

webui_status_summary() {
  local state="$1"
  local mode="$2"
  local port="$3"
  local service_pid="${4:-}"

  inspect_port_usage "${port}"
  printf '%s · %s · :%s' "${state}" "${mode}" "${port}"
  case "${PORT_INSPECT_STATE}" in
    project)
      printf ' PID %s' "${PORT_INSPECT_PROJECT_PIDS[*]}"
      ;;
    external)
      printf ' 其他进程占用 (PID %s)' "${PORT_INSPECT_OTHER_PIDS[*]}"
      if [ -n "${service_pid}" ]; then
        printf ' · 服务 PID %s' "${service_pid}"
      fi
      ;;
    mixed)
      printf ' 本项目 PID %s / 其他进程 PID %s' \
        "${PORT_INSPECT_PROJECT_PIDS[*]}" "${PORT_INSPECT_OTHER_PIDS[*]}"
      ;;
    free)
      if [ -n "${service_pid}" ]; then
        printf ' PID %s · 未监听' "${service_pid}"
      else
        printf ' 未监听'
      fi
      ;;
    *)
      if [ -n "${service_pid}" ]; then
        printf ' PID %s · 端口状态未知' "${service_pid}"
      else
        printf ' 端口状态未知'
      fi
      ;;
  esac
}

collect_project_processes() {
  local line pid cmd label

  while IFS= read -r line; do
    [ -n "${line}" ] || continue
    if [[ ! "${line}" =~ ^[[:space:]]*([0-9]+)[[:space:]]+(.*)$ ]]; then
      continue
    fi
    pid="${BASH_REMATCH[1]}"
    cmd="${BASH_REMATCH[2]}"

    [ "${pid}" = "$$" ] && continue
    [[ "${cmd}" == *"${SCRIPT_DIR}/"* ]] || continue

    label="$(known_service_label "${cmd}")"
    printf '%s\t%s\t%s\n' "${pid}" "${label}" "${cmd}"
  done < <(ps -eo pid=,args=)
}

stop_project_process_from_menu() {
  local choice selected pid label cmd
  local -a processes=()
  local index=1

  mapfile -t processes < <(collect_project_processes)
  if [ "${#processes[@]}" -eq 0 ]; then
    echo "当前没有检测到可停止的项目相关进程。"
    return 0
  fi

  echo "当前项目相关进程："
  for selected in "${processes[@]}"; do
    IFS=$'\t' read -r pid label cmd <<< "${selected}"
    printf '%s. [%s] PID %s - %s\n' "${index}" "${label}" "${pid}" "${cmd}"
    index=$((index + 1))
  done
  echo "0. 返回上一级"
  printf '输入要停止的编号： '
  read -r choice

  if [ -z "${choice}" ] || [ "${choice}" = "0" ]; then
    echo "已取消。"
    return 0
  fi

  if ! [[ "${choice}" =~ ^[0-9]+$ ]] || [ "${choice}" -lt 1 ] || [ "${choice}" -gt "${#processes[@]}" ]; then
    echo "无效输入，请重试。"
    return 1
  fi

  selected="${processes[$((choice - 1))]}"
  IFS=$'\t' read -r pid label cmd <<< "${selected}"

  if ! prompt_yes_no "确认停止 ${label} (PID ${pid})？"; then
    echo "已取消。"
    return 0
  fi

  if [ "${label}" = "monitor.py" ]; then
    record_monitor_stop_context "${pid}" "manage.sh menu:${label}"
  fi
  stop_pid_gracefully "${pid}" "${label} (PID ${pid})"
}

update_database_path() {
  local path="${VIORAN_DB_PATH:-${DATABASE_FILE}}"
  if [[ "${path}" != /* ]]; then
    path="${SCRIPT_DIR}/${path}"
  fi
  printf '%s\n' "${path}"
}

create_update_backup() {
  local timestamp backup_dir db_path python_cmd item
  # Allow deployments to keep the database at an explicit path configured in
  # .env. Loading it here happens before any code file is replaced.
  load_env_exports
  timestamp="$(date '+%Y%m%d-%H%M%S')"
  backup_dir="${RUNTIME_DIR}/backups/update-${timestamp}-$$"
  (umask 077; mkdir -p "${backup_dir}/runtime-metadata")
  chmod 700 "${RUNTIME_DIR}/backups" "${backup_dir}" "${backup_dir}/runtime-metadata" 2>/dev/null || true

  for item in "${ENV_FILE}"; do
    [ -f "${item}" ] || continue
    cp -p "${item}" "${backup_dir}/$(basename "${item}")"
    chmod 600 "${backup_dir}/$(basename "${item}")" 2>/dev/null || true
  done

  # These small transient files help diagnose/recover process state. Raw task
  # output and pid files remain in runtime/ and are never copied by an update,
  # so a backup does not grow with training logs.
  for item in \
    "${RUNTIME_DIR}/state.json" \
    "${RUNTIME_DIR}/stop_context.json" \
    "${RUNTIME_DIR}/watch_pids.queue" \
    "${RUNTIME_DIR}/remove_pids.queue"; do
    [ -f "${item}" ] || continue
    cp -p "${item}" "${backup_dir}/runtime-metadata/$(basename "${item}")"
    chmod 600 "${backup_dir}/runtime-metadata/$(basename "${item}")" 2>/dev/null || true
  done

  db_path="$(update_database_path)"
  if [ -f "${db_path}" ]; then
    python_cmd="${PYTHON_BIN:-}"
    if [ -z "${python_cmd}" ] || ! command -v "${python_cmd}" >/dev/null 2>&1; then
      python_cmd="$(command -v python3 2>/dev/null || command -v python 2>/dev/null || true)"
    fi
    if [ -z "${python_cmd}" ]; then
      echo "错误：发现 SQLite 数据库，但没有 Python，无法创建一致性更新备份。" >&2
      return 1
    fi
    # Never cp vioran.db/-wal/-shm: doing so while services are writing can
    # produce an unusable combination. sqlite3.backup() takes one consistent
    # snapshot and includes every transaction already committed in WAL.
    if ! "${python_cmd}" -c '
import os, sqlite3, sys
from urllib.parse import quote
source_path, backup_path = sys.argv[1:]
source = sqlite3.connect("file:" + quote(source_path, safe="/") + "?mode=ro", uri=True, timeout=30)
target = sqlite3.connect(backup_path)
try:
    source.backup(target)
    result = target.execute("PRAGMA quick_check").fetchone()
    if not result or result[0] != "ok":
        raise RuntimeError("SQLite quick_check failed: %r" % (result,))
finally:
    target.close()
    source.close()
os.chmod(backup_path, 0o600)
' "${db_path}" "${backup_dir}/vioran.db"; then
      echo "错误：SQLite 一致性备份失败，已取消更新；原数据库未被修改。" >&2
      return 1
    fi
  fi

  UPDATE_BACKUP_DIR="${backup_dir}"
  echo "更新前数据备份已保存：${UPDATE_BACKUP_DIR}"
}

snapshot_update_services() {
  UPDATE_SYSTEMD_AVAILABLE=0
  UPDATE_BACKEND_WAS_RUNNING=0
  UPDATE_WEBUI_WAS_RUNNING=0
  UPDATE_AGENT_API_WAS_RUNNING=0
  if systemd_user_available; then
    UPDATE_SYSTEMD_AVAILABLE=1
    if systemd_unit_active vioran-monitor.service; then UPDATE_BACKEND_WAS_RUNNING=1; fi
    if systemd_unit_active vioran-webui.service; then UPDATE_WEBUI_WAS_RUNNING=1; fi
    if systemd_unit_active vioran-agent-api.service; then UPDATE_AGENT_API_WAS_RUNNING=1; fi
  else
    if project_script_running "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py"; then UPDATE_BACKEND_WAS_RUNNING=1; fi
    if project_script_running "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py"; then UPDATE_WEBUI_WAS_RUNNING=1; fi
    if project_script_running "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"; then UPDATE_AGENT_API_WAS_RUNNING=1; fi
  fi
}

finalize_script_update() {
  local failed=0 role
  echo "正在初始化配置并更新数据库结构……"
  if ! bootstrap_config 0; then
    echo "错误：更新后的数据库初始化失败。代码已更新，但数据库和任务数据未回滚。" >&2
    echo "可用更新前只读备份排障：${UPDATE_BACKUP_DIR}" >&2
    return 1
  fi
  role="$(get_node_role)"

  if [ "${UPDATE_SYSTEMD_AVAILABLE}" = "1" ]; then
    # Refresh unit templates and normalize the former standalone target to the
    # controller target. Services that do not belong to the role are stopped.
    if ! install_systemd_units; then
      echo "错误：systemd 模板更新失败；未切换节点角色或默认 target。" >&2
      return 1
    fi
    [ "${UPDATE_BACKEND_WAS_RUNNING}" = "0" ] || systemctl --user restart vioran-monitor.service || failed=1
    [ "${UPDATE_BACKEND_WAS_RUNNING}" = "0" ] || systemd_unit_active vioran-monitor.service || failed=1
    if [ "${role}" = "agent" ]; then
      [ "${UPDATE_AGENT_API_WAS_RUNNING}" = "0" ] || systemctl --user restart vioran-agent-api.service || failed=1
      [ "${UPDATE_AGENT_API_WAS_RUNNING}" = "0" ] || systemd_unit_active vioran-agent-api.service || failed=1
    else
      [ "${UPDATE_WEBUI_WAS_RUNNING}" = "0" ] || systemctl --user restart vioran-webui.service || failed=1
      [ "${UPDATE_WEBUI_WAS_RUNNING}" = "0" ] || systemd_unit_active vioran-webui.service || failed=1
    fi
  else
    if [ "${UPDATE_BACKEND_WAS_RUNNING}" = "1" ]; then
      stop_service "monitor.py" "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py" || failed=1
      start_backend 1 1 || failed=1
    fi
    if [ "${role}" = "agent" ]; then
      if [ "${UPDATE_WEBUI_WAS_RUNNING}" = "1" ]; then
        stop_service "WebUI" "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py" || failed=1
      fi
      if [ "${UPDATE_AGENT_API_WAS_RUNNING}" = "1" ]; then
        stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py" || failed=1
        start_agent_api 1 || failed=1
      fi
    else
      if [ "${UPDATE_AGENT_API_WAS_RUNNING}" = "1" ]; then
        stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py" || failed=1
      fi
      if [ "${UPDATE_WEBUI_WAS_RUNNING}" = "1" ]; then
        stop_service "WebUI" "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py" || failed=1
        start_webui || failed=1
      fi
    fi
  fi

  if [ "${failed}" != "0" ]; then
    echo "错误：脚本和数据库更新已完成，但至少一个原运行服务未通过重启健康检查。" >&2
    echo "任务数据库和更新后产生的数据不会自动回滚。备份位于：${UPDATE_BACKUP_DIR}" >&2
    return 1
  fi
  echo "数据库结构已更新；服务已按当前节点角色完成重启和清理。"
}

update_from_zip() {
  local tmpdir archive extracted_dir item
  local -a update_items=(
    manage.sh
    agent_api.py
    controller.py
    enrollment.py
    enroll_client.py
    monitor.py
    notifier.py
    webui.py
    webui.html
    config_bootstrap.py
    database.py
    event_store.py
    metrics_store.py
    release_commands.py
    gpu_stuck.py
    task_log.py
    storage.py
    agent
    static
    systemd
    vendor
    .env.example
    README.md
    CONFIG.md
    ARCHITECTURE.md
    LICENSE
    tests
  )

  need_cmd unzip "请先安装 unzip。"

  tmpdir="$(mktemp -d)"
  archive="${tmpdir}/vioran.zip"

  if command -v wget >/dev/null 2>&1; then
    if ! wget -O "${archive}" "${REPO_ZIP_URL}"; then
      echo "错误：下载最新脚本失败。"
      rm -rf "${tmpdir}"
      return 1
    fi
  elif command -v curl >/dev/null 2>&1; then
    if ! curl -fL -o "${archive}" "${REPO_ZIP_URL}"; then
      echo "错误：下载最新脚本失败。"
      rm -rf "${tmpdir}"
      return 1
    fi
  else
    echo "错误：未找到 wget 或 curl，无法下载最新脚本。"
    rm -rf "${tmpdir}"
    return 1
  fi

  if ! unzip -q "${archive}" -d "${tmpdir}"; then
    echo "错误：解压下载的脚本包失败。"
    rm -rf "${tmpdir}"
    return 1
  fi
  extracted_dir=""
  for item in "${tmpdir}"/vioran-*; do
    [ -d "${item}" ] || continue
    extracted_dir="${item}"
    break
  done

  if [ -z "${extracted_dir}" ]; then
    echo "错误：未找到下载后的脚本目录。"
    rm -rf "${tmpdir}"
    return 1
  fi

  for item in "${update_items[@]}"; do
    if [ -d "${extracted_dir}/${item}" ]; then
      rm -rf "${SCRIPT_DIR:?}/${item}"
      cp -R "${extracted_dir}/${item}" "${SCRIPT_DIR}/${item}"
    elif [ -f "${extracted_dir}/${item}" ]; then
      cp -f "${extracted_dir}/${item}" "${SCRIPT_DIR}/${item}"
    fi
  done

  chmod +x "${SCRIPT_DIR}/manage.sh"
  rm -rf "${tmpdir}"
  echo "已通过 zip 包更新脚本。"
}

pull_latest_scripts() {
  local updated=0
  if ! prompt_yes_no "将拉取最新功能代码（保留 SQLite、.env、任务日志和 PID 文件），是否继续？"; then
    echo "已取消拉取。"
    return 0
  fi

  snapshot_update_services
  if ! create_update_backup; then
    echo "错误：未能创建安全备份，已取消拉取。" >&2
    return 1
  fi

  if command -v git >/dev/null 2>&1 && git -C "${SCRIPT_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    if git -C "${SCRIPT_DIR}" pull --ff-only; then
      echo "已通过 git 拉取最新脚本。"
      updated=1
    else
      echo "git 拉取失败，改为尝试 README 中的 zip 地址。"
    fi
  fi

  if [ "${updated}" = "0" ]; then
    update_from_zip || return 1
  fi
  finalize_script_update
}

show_status() {
  local backend_pid webui_pid agent_api_pid backend_state webui_state webui_mode agent_api_state port role agent_host agent_port
  port="$(get_webui_port)"
  role="$(get_node_role)"
  agent_host="$(get_agent_host)"
  agent_port="$(get_agent_port)"

  if systemd_user_available; then
    if systemd_unit_active vioran-monitor.service; then
      backend_state="运行中 · systemd"
    elif systemctl --user is-failed --quiet vioran-monitor.service; then
      backend_state="失败 · systemd"
    else
      backend_state="未运行 · systemd"
    fi
    if systemd_unit_active vioran-webui.service; then
      webui_state="运行中"
    elif systemctl --user is-failed --quiet vioran-webui.service; then
      webui_state="失败"
    else
      webui_state="未运行"
    fi
    webui_mode="systemd"
    webui_pid="$(systemctl --user show vioran-webui.service --property MainPID --value 2>/dev/null || true)"
    if [[ ! "${webui_pid}" =~ ^[1-9][0-9]*$ ]]; then webui_pid=""; fi
    if systemd_unit_active vioran-agent-api.service; then
      agent_api_state="运行中 · systemd"
    elif systemctl --user is-failed --quiet vioran-agent-api.service; then
      agent_api_state="失败 · systemd"
    else
      agent_api_state="未运行 · systemd"
    fi
  else
    backend_pid="$(read_pid_file "${BACKEND_PID_FILE}" 2>/dev/null || true)"
    webui_pid="$(read_pid_file "${WEBUI_PID_FILE}" 2>/dev/null || true)"
    agent_api_pid="$(read_pid_file "${AGENT_API_PID_FILE}" 2>/dev/null || true)"
    if is_pid_running "${backend_pid}"; then backend_state="运行中 (PID ${backend_pid})"; else backend_state="未运行"; fi
    if is_pid_running "${webui_pid}"; then webui_state="运行中"; else webui_state="未运行"; webui_pid=""; fi
    webui_mode="直接启动"
    if is_pid_running "${agent_api_pid}"; then agent_api_state="运行中 (PID ${agent_api_pid})"; else agent_api_state="未运行"; fi
  fi

  menu_rule
  printf '  %s运行状态%s\n' "${COLOR_CYAN}" "${COLOR_RESET}"
  printf '  %-12s %s\n' '节点角色' "$(node_role_label "${role}")"
  printf '  %-12s %s\n' 'monitor.py' "$(status_badge "${backend_state}")"
  if [ "${role}" = "agent" ]; then
    printf '  %-12s %s\n' 'Agent API' "$(status_badge "${agent_api_state}")"
    printf '  %-12s %s:%s\n' 'Agent 监听' "${agent_host}" "${agent_port}"
  else
    printf '  %-12s %s\n' 'WebUI' "$(status_badge "$(webui_status_summary "${webui_state}" "${webui_mode}" "${port}" "${webui_pid}")")"
  fi
  menu_rule
}

prompt_yes_no() {
  local prompt="$1"
  local answer
  while true; do
    printf '%s [y/N]: ' "${prompt}"
    read -r answer
    case "${answer}" in
      y|Y|yes|YES) return 0 ;;
      ''|n|N|no|NO) return 1 ;;
      *) echo "请输入 y 或 n。" ;;
    esac
  done
}

read_secret_input() {
  local prompt="$1"
  printf '%s' "${prompt}"
  IFS= read -r -s REPLY
  printf '\n'
}

change_webui_password() {
  local new_password confirm_password
  check_webui_requirements
  bootstrap_config >/dev/null

  while true; do
    read_secret_input '请输入新的 WebUI 密码： '
    new_password="${REPLY}"
    if [ -z "${new_password}" ]; then
      echo "密码不能为空。"
      continue
    fi
    read_secret_input '请再次输入新的 WebUI 密码： '
    confirm_password="${REPLY}"
    if [ "${new_password}" != "${confirm_password}" ]; then
      echo "两次输入不一致，请重试。"
      continue
    fi
    break
  done

  printf '%s' "${new_password}" | "${PYTHON_BIN}" -c "
import sys
from werkzeug.security import generate_password_hash
from storage import load_config_file, save_config_file
path = sys.argv[1]
password = sys.stdin.read()
cfg = load_config_file(path)
cfg['password_hash'] = generate_password_hash(password)
save_config_file(path, cfg)
" "${CONFIG_FILE}"

  echo "WebUI 密码已更新。"
}

quick_start_flow() {
  local webui_port role initial_setup="${1:-0}" agent_host agent_port
  bootstrap_config

  if [ "${initial_setup}" = "1" ]; then
    prompt_node_role || true
  fi

  role="$(get_node_role)"
  prompt_notify_channel

  case "${role}" in
    controller)
      if prompt_yes_no "是否按主控端角色启动 monitor.py 和 WebUI？"; then
        if systemd_user_available; then
          start_systemd_target
        else
          start_backend
          start_webui
        fi
        webui_port="$(get_webui_port)"
        echo "WebUI 默认地址：http://127.0.0.1:${webui_port}"
      else
        echo "已跳过主控端服务启动。"
      fi
      ;;
    agent)
      if prompt_yes_no "是否按分控端角色启动 monitor.py 和 Agent API？"; then
        if systemd_user_available; then
          start_systemd_target
        else
          start_backend
          start_agent_api
        fi
        agent_host="$(get_agent_host)"
        agent_port="$(get_agent_port)"
        echo "Agent API 监听地址：${agent_host}:${agent_port}"
      else
        echo "已跳过分控端服务启动。"
      fi
      ;;
  esac

  if [ -n "${LAST_GENERATED_PASSWORD}" ]; then
    echo
    echo "WebUI 初始密码：${LAST_GENERATED_PASSWORD}"
  fi

  show_status
}

join_usage() {
  cat <<'EOF'
用法：
  bash manage.sh join --controller-url <主控地址> --token <一次性接入令牌>
  bash manage.sh join --controller-url <主控地址> --token-file <受限令牌文件>

说明：
  接入会先暂存角色变更并验证 Agent API；只有主控注册成功后才永久切换为 agent。
  注册或预检失败会恢复原节点角色和 systemd 默认 target，且不会停止已有
  monitor.py、WebUI、tmux 或 zellij 任务。--token-file 会由接入客户端安全读取并立即删除。
EOF
}

project_script_running() {
  local pid_file="$1"
  local script_path="$2"
  local -a matched_pids=()

  if service_running "${pid_file}"; then
    return 0
  fi
  mapfile -t matched_pids < <(find_project_script_pids "${script_path}")
  [ "${#matched_pids[@]}" -gt 0 ]
}

snapshot_join_systemd_targets() {
  local target
  JOIN_SYSTEMD_AVAILABLE=0
  JOIN_ENABLED_TARGETS=()
  systemd_user_available || return 0

  JOIN_SYSTEMD_AVAILABLE=1
  if systemctl --user is-enabled --quiet vioran.target 2>/dev/null; then
    JOIN_ENABLED_TARGETS+=("vioran-controller.target")
  fi
  for target in vioran-controller.target vioran-agent.target; do
    if systemctl --user is-enabled --quiet "${target}" 2>/dev/null; then
      if [ "${target}" = "vioran-controller.target" ] \
        && [[ " ${JOIN_ENABLED_TARGETS[*]} " == *" ${target} "* ]]; then
        continue
      fi
      JOIN_ENABLED_TARGETS+=("${target}")
    fi
  done
}

restore_join_systemd_targets() {
  local target
  local legacy_target_enabled=0
  local -a current_targets=()

  [ "${JOIN_SYSTEMD_AVAILABLE}" = "1" ] || return 0
  if ! systemd_user_available; then
    echo "警告：无法连接用户级 systemd，未能确认恢复原默认 target。" >&2
    return 1
  fi

  if systemctl --user is-enabled --quiet vioran.target 2>/dev/null; then
    legacy_target_enabled=1
    current_targets+=("vioran-controller.target")
  fi
  for target in vioran-controller.target vioran-agent.target; do
    if systemctl --user is-enabled --quiet "${target}" 2>/dev/null; then
      if [ "${target}" = "vioran-controller.target" ] \
        && [[ " ${current_targets[*]} " == *" ${target} "* ]]; then
        continue
      fi
      current_targets+=("${target}")
    fi
  done
  if [ "${legacy_target_enabled}" = "0" ] \
    && [ "${current_targets[*]}" = "${JOIN_ENABLED_TARGETS[*]}" ]; then
    return 0
  fi

  systemctl --user disable \
    vioran.target \
    vioran-controller.target \
    vioran-agent.target >/dev/null 2>&1 || true
  for target in "${JOIN_ENABLED_TARGETS[@]}"; do
    if ! systemctl --user enable "${target}" >/dev/null; then
      echo "警告：未能恢复 systemd target ${target}。" >&2
      return 1
    fi
  done
}

restore_join_config() {
  check_webui_requirements
  "${PYTHON_BIN}" -c "
import sys
sys.path.insert(0, sys.argv[1])
from storage import load_config_file, save_config_file

path, role, agent_host = sys.argv[2:]
cfg = load_config_file(path)
cfg['node_role'] = role
cfg['agent_host'] = agent_host
save_config_file(path, cfg)
" "${SCRIPT_DIR}" "${CONFIG_FILE}" "${JOIN_ORIGINAL_ROLE}" "${JOIN_ORIGINAL_AGENT_HOST}"
}

get_join_tailscale_ipv4() {
  "${PYTHON_BIN}" -c "
import sys
sys.path.insert(0, sys.argv[1])
from enroll_client import EnrollmentClientError, node_ipv4

try:
    print(node_ipv4(sys.argv[2]))
except (EnrollmentClientError, OSError, ValueError) as exc:
    print(f'组网地址预检失败：{exc}', file=sys.stderr)
    raise SystemExit(1)
" "${SCRIPT_DIR}" "${1:-}"
}

is_loopback_agent_host() {
  "${PYTHON_BIN}" -c "
import ipaddress
import sys

host = sys.argv[1].strip()
if host.startswith('[') and host.endswith(']'):
    host = host[1:-1]
if not host or host.lower() in {'localhost', 'localhost.'}:
    raise SystemExit(0)
try:
    raise SystemExit(0 if ipaddress.ip_address(host).is_loopback else 1)
except ValueError:
    raise SystemExit(1)
" "$1"
}

prepare_join_agent_host() {
  local host
  if ! JOIN_TAILSCALE_IP="$(get_join_tailscale_ipv4 "${1:-}")"; then
    echo "错误：未找到可用的组网地址（Tailscale / EasyTier 等），未开始切换节点角色。" >&2
    return 1
  fi

  host="$(get_agent_host)"
  if [ "${host}" = "${JOIN_TAILSCALE_IP}" ]; then
    return 0
  fi

  if is_loopback_agent_host "${host}"; then
    echo "检测到 Agent API 当前只绑定 ${host:-localhost}；接入主控前自动改为本机组网地址 ${JOIN_TAILSCALE_IP}。"
  else
    echo "将 Agent API 监听地址从 ${host:-0.0.0.0} 暂存为本机组网地址 ${JOIN_TAILSCALE_IP}，使接入成功后仅通过组网内网可达。"
  fi
  if ! set_agent_host "${JOIN_TAILSCALE_IP}"; then
    echo "错误：无法更新 Agent API 监听地址。" >&2
    return 1
  fi
  JOIN_AGENT_HOST_CHANGED=1
}

join_agent_api_was_running() {
  project_script_running "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"
}

stop_join_temporary_agent_api() {
  if systemd_user_available && systemd_unit_active vioran-agent-api.service; then
    stop_systemd_unit vioran-agent-api.service || return 1
  fi
  stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"
}

restart_join_agent_api_for_host_change() {
  # A pre-existing Agent API may still be bound to 127.0.0.1.  Restart only
  # that component so the temporary Tailscale binding is actually applied.
  if systemd_user_available && systemd_unit_active vioran-agent-api.service; then
    systemctl --user restart vioran-agent-api.service
    return $?
  fi

  stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py" || return 1
  start_agent_api 1
}

restart_original_join_agent_api() {
  if systemd_user_available && systemd_unit_active vioran-agent-api.service; then
    systemctl --user restart vioran-agent-api.service
    return $?
  fi

  # In a non-systemd deployment, this is the same process type that was
  # present before staging.  Do not touch monitor.py or WebUI here.
  stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py" || return 1
  start_agent_api 1
}

ensure_join_agent_api() {
  if project_script_running "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"; then
    echo "Agent API 已在运行，保留现有进程。"
    return 0
  fi

  JOIN_AGENT_API_STARTED=1
  start_agent_api 1
}

ensure_join_monitor() {
  if project_script_running "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py"; then
    echo "monitor.py 已在运行，保留现有监控和任务队列。"
    return 0
  fi

  JOIN_MONITOR_STARTED=1
  # start_backend's prerequisite helpers intentionally use `exit` for the
  # interactive monitor command.  Run that optional path in a subshell so a
  # missing GPU/monitor dependency only fails the monitor attempt, rather
  # than terminating `join` and firing its rollback trap.
  if ! ( start_backend 1 1 ); then
    echo "警告：monitor.py 当前无法启动；节点仍会继续注册，可在修复依赖后从 manage.sh 菜单启动。"
  fi
  # monitor.py is optional while a node is being enrolled: the Agent API is
  # sufficient for the controller's identity/health validation.  Make that
  # contract explicit so `set -e` cannot turn an expected monitor failure
  # into a failed registration.
  return 0
}

stop_join_webui_only() {
  local result=0
  if systemd_user_available; then
    if systemd_unit_active vioran-webui.service \
      && ! systemctl --user stop vioran-webui.service; then
      result=1
    fi
  fi
  stop_service "WebUI" "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py" || result=1
  return "${result}"
}

stop_join_temporary_monitor() {
  if systemd_user_available && systemd_unit_active vioran-monitor.service; then
    stop_systemd_unit vioran-monitor.service || return 1
  fi
  stop_service "monitor.py" "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py"
}

create_join_token_file() {
  local token="$1"
  local token_file

  if ! command -v mktemp >/dev/null 2>&1; then
    echo "错误：未找到 mktemp，无法安全传递一次性令牌。" >&2
    return 1
  fi
  ensure_runtime_dir
  if ! token_file="$(umask 077; mktemp "${RUNTIME_DIR}/.enroll-token.XXXXXX")"; then
    echo "错误：无法创建受限的一次性令牌文件。" >&2
    return 1
  fi
  if ! printf '%s\n' "${token}" > "${token_file}"; then
    rm -f "${token_file}" || true
    echo "错误：无法写入一次性令牌文件。" >&2
    return 1
  fi
  chmod 600 "${token_file}" 2>/dev/null || true
  JOIN_TOKEN_FILE="${token_file}"
}

cleanup_join_token_file() {
  if [ -n "${JOIN_TOKEN_FILE}" ]; then
    rm -f "${JOIN_TOKEN_FILE}" || true
    JOIN_TOKEN_FILE=""
  fi
}

rollback_join_stage() {
  local failed=0
  if [ "${JOIN_STAGE_ACTIVE}" != "1" ]; then
    cleanup_join_token_file
    return 0
  fi

  echo "接入未完成，正在恢复原节点角色和服务启动配置……" >&2

  if [ "${JOIN_AGENT_API_STARTED}" = "1" ] && ! stop_join_temporary_agent_api; then
    failed=1
  fi
  if [ "${JOIN_MONITOR_STARTED}" = "1" ] && ! stop_join_temporary_monitor; then
    failed=1
  fi
  if ! restore_join_config; then
    echo "警告：未能恢复原 node_role / agent_host。" >&2
    failed=1
  fi
  if [ "${JOIN_AGENT_API_RESTARTED}" = "1" ] && ! restart_original_join_agent_api; then
    echo "警告：未能按原监听地址重启 Agent API。" >&2
    failed=1
  fi
  if ! restore_join_systemd_targets; then
    failed=1
  fi

  JOIN_STAGE_ACTIVE=0
  cleanup_join_token_file
  return "${failed}"
}

join_exit_handler() {
  local status="$?"
  if [ "${JOIN_STAGE_ACTIVE}" = "1" ]; then
    echo "接入流程异常退出，正在回滚临时角色切换……" >&2
    rollback_join_stage || true
  fi
  cleanup_join_token_file
  return "${status}"
}

join_signal_handler() {
  local signal_name="$1"
  echo "收到 ${signal_name}，正在回滚临时角色切换……" >&2
  rollback_join_stage || true
  cleanup_join_token_file
  trap - EXIT INT TERM HUP
  exit 130
}

install_join_rollback_traps() {
  trap 'join_exit_handler' EXIT
  trap 'join_signal_handler INT' INT
  trap 'join_signal_handler TERM' TERM
  trap 'join_signal_handler HUP' HUP
}

clear_join_rollback_traps() {
  trap - EXIT INT TERM HUP
}

join_flow() {
  local controller_url="" token="" token_file="" commit_failed=0 webui_stop_failed=0

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --controller-url)
        if [ "$#" -lt 2 ] || [ -z "$2" ]; then
          echo "错误：--controller-url 缺少参数。" >&2
          join_usage >&2
          return 2
        fi
        controller_url="$2"
        shift 2
        ;;
      --controller-url=*)
        controller_url="${1#*=}"
        shift
        ;;
      --token)
        if [ "$#" -lt 2 ] || [ -z "$2" ]; then
          echo "错误：--token 缺少参数。" >&2
          join_usage >&2
          return 2
        fi
        token="$2"
        shift 2
        ;;
      --token=*)
        token="${1#*=}"
        shift
        ;;
      --token-file)
        if [ "$#" -lt 2 ] || [ -z "$2" ]; then
          echo "错误：--token-file 缺少参数。" >&2
          join_usage >&2
          return 2
        fi
        token_file="$2"
        shift 2
        ;;
      --token-file=*)
        token_file="${1#*=}"
        shift
        ;;
      -h|--help)
        join_usage
        return 0
        ;;
      --)
        shift
        if [ "$#" -gt 0 ]; then
          echo "错误：join 不接受位置参数。" >&2
          join_usage >&2
          return 2
        fi
        ;;
      *)
        echo "错误：join 不支持参数 $1。" >&2
        join_usage >&2
        return 2
        ;;
    esac
  done

  if [ -n "${token}" ] && [ -n "${token_file}" ]; then
    echo "错误：--token 与 --token-file 不能同时使用。" >&2
    return 2
  fi
  if [ -n "${token_file}" ] && [ ! -f "${token_file}" ]; then
    echo "错误：一次性令牌文件不存在或不是普通文件。" >&2
    return 2
  fi

  if [ -z "${controller_url}" ] || { [ -z "${token}" ] && [ -z "${token_file}" ]; }; then
    echo "错误：join 必须同时提供 --controller-url 和 --token（或 --token-file）。" >&2
    join_usage >&2
    return 2
  fi
  case "${controller_url}" in
    http://*|https://*) ;;
    *)
      echo "错误：主控地址必须以 http:// 或 https:// 开头。" >&2
      return 2
      ;;
  esac
  if [ ! -f "${SCRIPT_DIR}/enroll_client.py" ]; then
    echo "错误：未找到 ${SCRIPT_DIR}/enroll_client.py，请先更新到支持一键接入的完整版本。" >&2
    return 1
  fi
  if [ ! -f "${SCRIPT_DIR}/agent_api.py" ]; then
    echo "错误：未找到 ${SCRIPT_DIR}/agent_api.py，请先更新到支持一键接入的完整版本。" >&2
    return 1
  fi

  echo "正在初始化分控端配置……"
  # A bootstrap wrapper may roll the whole staged project back after a failed
  # join. Do not show a newly generated password until registration is durable:
  # otherwise users could save a password for a staged database that is about
  # to disappear during rollback.
  if ! bootstrap_config 0; then
    echo "错误：无法初始化分控端配置，未开始切换节点角色。" >&2
    return 1
  fi

  JOIN_ORIGINAL_ROLE="$(get_node_role)"
  JOIN_ORIGINAL_AGENT_HOST="$(get_agent_host)"
  JOIN_AGENT_HOST_CHANGED=0
  JOIN_AGENT_API_WAS_RUNNING=0
  JOIN_AGENT_API_STARTED=0
  JOIN_AGENT_API_RESTARTED=0
  JOIN_MONITOR_STARTED=0
  snapshot_join_systemd_targets
  if join_agent_api_was_running; then
    JOIN_AGENT_API_WAS_RUNNING=1
  fi
  JOIN_STAGE_ACTIVE=1
  install_join_rollback_traps

  if [ -n "${token}" ]; then
    if ! create_join_token_file "${token}"; then
      token=""
      rollback_join_stage || true
      clear_join_rollback_traps
      return 1
    fi
    token_file="${JOIN_TOKEN_FILE}"
    token=""
  fi

  if ! prepare_join_agent_host "${controller_url}"; then
    rollback_join_stage || true
    clear_join_rollback_traps
    return 1
  fi
  if ! set_node_role agent; then
    echo "错误：无法暂存 agent 角色，已取消接入。" >&2
    rollback_join_stage || true
    clear_join_rollback_traps
    return 1
  fi
  echo "节点角色已暂存为：$(node_role_label agent)（主控注册成功后生效）。"

  if [ "${JOIN_AGENT_HOST_CHANGED}" = "1" ] && [ "${JOIN_AGENT_API_WAS_RUNNING}" = "1" ]; then
    JOIN_AGENT_API_RESTARTED=1
    if ! restart_join_agent_api_for_host_change; then
      echo "错误：无法按组网地址重启 Agent API，已取消接入。" >&2
      rollback_join_stage || true
      clear_join_rollback_traps
      return 1
    fi
  fi

  if ! ensure_join_agent_api; then
    echo "错误：Agent API 无法启动，已取消接入。" >&2
    rollback_join_stage || true
    clear_join_rollback_traps
    return 1
  fi
  ensure_join_monitor

  echo "正在向主控注册节点……"
  if ! "${PYTHON_BIN}" "${SCRIPT_DIR}/enroll_client.py" \
    --controller-url "${controller_url}" \
    --token-file "${token_file}"; then
    echo "错误：主控注册失败；现有 monitor.py、tmux 任务和 WebUI 均未停止，正在恢复原角色。" >&2
    rollback_join_stage || true
    clear_join_rollback_traps
    return 1
  fi
  cleanup_join_token_file

  # Registration is now durable on A.  Do not roll back the local Agent role
  # if persisting the login target fails, otherwise A and B would disagree.
  JOIN_STAGE_ACTIVE=0
  clear_join_rollback_traps
  if systemd_user_available && ! install_systemd_units; then
    commit_failed=1
    echo "警告：节点已注册成功，但未能将 agent target 设为开机默认。请修复用户级 systemd 后执行 manage.sh 再次确认。" >&2
  fi

  echo "节点注册成功，正在关闭分控端不需要的 WebUI……"
  if ! stop_join_webui_only; then
    webui_stop_failed=1
    echo "警告：节点已注册成功，但 WebUI 未能完全停止；请检查后手动停止。" >&2
  fi
  echo "接入完成：monitor.py 和 Agent API 保持运行，现有 tmux/zellij 任务未受影响。"
  if [ -n "${LAST_GENERATED_PASSWORD}" ]; then
    echo
    printf '本次接入已生效；该节点配置的初始密码：%s%s%s\n' \
      "${COLOR_HIGHLIGHT}" "${LAST_GENERATED_PASSWORD}" "${COLOR_RESET}"
    echo "请妥善保存；它仅在未来启用该节点 WebUI 时使用。"
  fi
  if ! show_status; then
    echo "警告：节点已注册成功，但无法刷新本地状态摘要。" >&2
  fi
  if [ "${commit_failed}" = "1" ] || [ "${webui_stop_failed}" = "1" ]; then
    # A has already consumed the one-time token and persisted this node.  A
    # non-zero exit here would make the bootstrapper roll B's files back and
    # leave A/B inconsistent, so surface the warning but keep this a success.
    echo "接入已完成；请根据上方警告补做本地 systemd/WebUI 处理。" >&2
  fi
  return 0
}

agent_api_menu() {
  local choice agent_host agent_port
  if [ "$(get_node_role)" != "agent" ]; then
    echo "Agent API 仅在分控端 (agent) 模式下使用。"
    return 0
  fi
  while true; do
    clear_screen
    show_status
    menu_title '节点 Agent API 服务管理'
    menu_item '1.' '启动 Agent API'
    menu_item '2.' '停止 Agent API'
    menu_item '3.' '显示监听地址和配对令牌'
    menu_item '0.' '返回上一级'
    menu_rule
    printf '  请选择操作： '
    read -r choice
    clear_screen

    case "${choice}" in
      1)
        bootstrap_config
        start_agent_api
        ;;
      2)
        if systemd_user_available; then
          stop_systemd_unit vioran-agent-api.service
        else
          stop_service "Agent API" "${AGENT_API_PID_FILE}" "${SCRIPT_DIR}/agent_api.py"
        fi
        ;;
      3)
        bootstrap_config >/dev/null
        agent_host="$(get_agent_host)"
        agent_port="$(get_agent_port)"
        echo "Agent API：${agent_host}:${agent_port}"
        echo "配对令牌：$(config_value agent_token '')"
        echo "请仅通过 Tailscale 等可信网络传递令牌。"
        ;;
      0) return 0 ;;
      *) echo "无效输入，请重试。" ;;
    esac
  done
}

backend_menu() {
  local choice
  while true; do
    clear_screen
    show_status
    menu_title 'monitor.py 监控服务'
    menu_item '1.' '启动监控'
    menu_item '2.' '停止监控'
    menu_item '0.' '返回上一级'
    menu_rule
    printf '  请选择操作： '
    read -r choice
    clear_screen

    case "${choice}" in
      1)
        bootstrap_config
        start_backend
        ;;
      2)
        if systemd_user_available; then stop_systemd_unit vioran-monitor.service; else stop_service "monitor.py" "${BACKEND_PID_FILE}" "${SCRIPT_DIR}/monitor.py"; fi
        ;;
      0) return 0 ;;
      *) echo "无效输入，请重试。" ;;
    esac
  done
}

webui_menu() {
  local choice webui_port
  if [ "$(get_node_role)" = "agent" ]; then
    echo "WebUI 仅在主控端 (controller) 模式下使用。"
    return 0
  fi
  while true; do
    clear_screen
    show_status
    menu_title 'WebUI 服务管理'
    menu_item '1.' '启动 WebUI'
    menu_item '2.' '停止 WebUI'
    menu_item '3.' '修改访问密码'
    menu_item '0.' '返回上一级'
    menu_rule
    printf '  请选择操作： '
    read -r choice
    clear_screen

    case "${choice}" in
      1)
        bootstrap_config
        start_webui
        webui_port="$(get_webui_port)"
        echo "WebUI 默认地址：http://127.0.0.1:${webui_port}"
        ;;
      2)
        if systemd_user_available; then stop_systemd_unit vioran-webui.service; else stop_service "WebUI" "${WEBUI_PID_FILE}" "${SCRIPT_DIR}/webui.py"; fi
        ;;
      3) change_webui_password ;;
      0) return 0 ;;
      *) echo "无效输入，请重试。" ;;
    esac
  done
}

menu_loop() {
  local choice role
  while true; do
    clear_screen
    show_status
    role="$(get_node_role)"
    menu_title 'vioran 本地控制台'
    printf '  %s服务操作%s\n' "${COLOR_CYAN}" "${COLOR_RESET}"
    menu_item '1.' '一键初始化并启动'
    menu_item '2.' '管理 monitor.py'
    if [ "${role}" = "controller" ]; then
      menu_item '3.' '管理 WebUI'
    fi
    menu_item '4.' '一键停止全部服务'
    printf '\n  %s维护工具%s\n' "${COLOR_CYAN}" "${COLOR_RESET}"
    menu_item '5.' '查看并停止项目相关进程'
    menu_item '6.' '配置推送渠道'
    menu_item '7.' '拉取最新脚本'
    if [ "${role}" = "agent" ]; then
      menu_item '8.' '管理节点 Agent API'
    fi
    menu_item '9.' '配置节点角色'
    menu_item '0.' '退出'
    menu_rule
    printf '  请选择操作： '
    read -r choice
    clear_screen

    case "${choice}" in
      1) quick_start_flow ;;
      2) backend_menu ;;
      3)
        if [ "${role}" = "controller" ]; then webui_menu; else echo "分控端不提供 WebUI。"; fi
        ;;
      4) stop_all_services ;;
      5) stop_project_process_from_menu ;;
      6) prompt_notify_channel ;;
      7) pull_latest_scripts ;;
      8)
        if [ "${role}" = "agent" ]; then agent_api_menu; else echo "主控端不运行 Agent API。"; fi
        ;;
      9)
        bootstrap_config
        prompt_node_role || true
        ;;
      0) exit 0 ;;
      *) echo "无效输入，请重试。" ;;
    esac
  done
}

main() {
  check_manage_requirements
  init_colors
  ensure_runtime_dir
  load_env_exports

  if [ "${1:-}" = "join" ]; then
    shift
    join_flow "$@"
    return $?
  fi

  if [ ! -f "$(update_database_path)" ] \
    && ! service_running "${BACKEND_PID_FILE}" \
    && ! service_running "${WEBUI_PID_FILE}" \
    && ! service_running "${AGENT_API_PID_FILE}"; then
    echo "检测到当前目录尚未初始化，进入一键初始化流程。"
    quick_start_flow 1
    exit 0
  fi

  menu_loop
}

main "$@"
