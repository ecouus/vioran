# Vioran 项目架构与修改定位

这份文档用于后续改代码时快速定位功能板块。给 AI 或维护者上下文时，优先贴本文件中相关小节，不需要每次全仓库扫描。

## 快速结论

项目是一个 GPU 服务器监控工具。下面的模块都在 `vioran/` 包里，根目录的 `monitor.py`、`webui.py`、`agent_api.py` 只是启动入口：

- `monitor.py`：后台监控进程，轮询 `nvidia-smi`，写运行时状态，触发通知和释放队列。
- `agent_api.py`：节点 Agent API 进程，只暴露带 Bearer Token 鉴权的版本化内部接口。
- `controller.py`：主控服务器注册表、Agent HTTP 客户端、并发轮询和最新状态缓存。
- `enrollment.py`：A 端一次性令牌存储、校验、消费与 bootstrap shell 生成。
- `enroll_client.py`：B 端使用一次性令牌向主控注册节点的非交互客户端。
- `webui.py`：主控端 Flask 后端，提供本机 API、服务器管理和按节点转发。
- `webui.html`：单文件 Vue 3 前端，无构建步骤；主控模式增加全部服务器总览和服务器选择器。
- `notifier.py`：Server Chan / Bark 通知发送与日志落盘。
- `agent/`：LLM Agent 工具调用层，与节点 `agent_api.py` 不是同一功能。
- `database.py` / `storage.py`：SQLite schema、事务、默认配置和 `.env` 加载。
- `release_commands.py`：释放队列的数据结构、校验和归一化。
- `manage.sh`：交互式安装、启动、停止、更新、改密码脚本。

结构化业务数据集中在 `vioran.db`，进程快照、任务大日志和 PID/control 文件位于 `runtime/`；这些运行时数据均不提交 Git。

## 目录地图

```text
vioran/                            # 项目目录（数据库、runtime/ 也在这里）
├── manage.sh                      # 一键初始化、启停、改密码、更新脚本
├── monitor.py / webui.py / agent_api.py
│                                  # 启动入口：systemd 和 manage.sh 按这三个路径启动并识别进程，
│                                  # 文件里只调用 vioran/ 中同名模块的 main()
├── vioran/                        # 程序代码（Python 包；PROJECT_DIR 指向上一层的项目目录）
│   ├── monitor.py                 # 监控主循环、PID 监控、释放队列执行、状态写入
│   ├── agent_api.py               # 节点 Agent API 和版本化路径映射
│   ├── controller.py              # 主控注册表、轮询缓存、Agent HTTP 客户端
│   ├── enrollment.py              # 一次性接入令牌与 bootstrap 生成
│   ├── enroll_client.py           # POST /api/enroll/register 的 B 端客户端（python -m vioran.enroll_client）
│   ├── webui.py                   # Flask API、认证、配置写入、日志归档、Agent 网关
│   ├── webui.html                 # Vue 单文件前端，内嵌 CSS + JS
│   ├── notifier.py                # Server Chan / Bark 多渠道通知
│   ├── database.py                # SQLite 连接、schema migration、事务
│   ├── storage.py                 # DEFAULT_CONFIG、SQLite 配置读写、dotenv
│   ├── release_commands.py        # 释放队列校验、默认值、状态归一化
│   ├── config_bootstrap.py        # 首启初始化数据库、密码、secret_key
│   ├── event_store.py / metrics_store.py / gpu_stuck.py / task_log.py
│   └── agent/
│       ├── _shell.py              # 安全子进程封装，禁 shell=True，输出截断
│       ├── runner.py              # LLM tool-use 循环、SSE 流式、SessionStore
│       ├── schema.py              # OpenAI 兼容 tool schema 和 system prompt
│       └── tools/
│           ├── __init__.py        # READ_ONLY_TOOLS / WRITE_TOOLS / TMUX_TOOLS
│           ├── monitor.py         # GPU、PID、监控设置、释放队列、通知工具
│           ├── system.py          # systemd、端口、磁盘、系统信息、登录记录工具
│           └── tmux.py            # AI 操控终端（默认关闭）
├── static/ / vendor/              # 图标与 Service Worker / 前端运行库
├── demo/                          # 在线演示：mock-api.js 在浏览器里假装后台，build.py 生成 GitHub Pages 站点
├── systemd/                       # controller / agent 服务与 target
├── docs/                          # 本文件和 CONFIG.md
├── README.md                      # 面向用户的安装和使用说明
└── tests/
    ├── test_vioran.py          # monitor 集成行为
    ├── test_webui.py              # Flask API、认证、配置、日志压缩
    ├── test_agent_api.py          # 节点 Agent API 鉴权和能力白名单
    ├── test_controller.py         # 主控注册、轮询、超时和状态缓存
    ├── test_multi_server_webui.py # 服务器管理和节点作用域转发
    ├── test_agent_tools.py        # LLM Agent 工具层
    └── test_demo.py               # 在线演示：生成脚本仍能套用、假后台覆盖页面用到的每个接口
```

## 运行时文件

```text
vioran.db                 # 结构化业务数据的权威数据源
.env                         # 本地敏感环境变量，可覆盖通知渠道
runtime/
  state.json                 # monitor.py 每 5 秒采样写入，webui.py / Agent 读取
  vioran.pid              # monitor.py PID
  webui.pid                  # webui.py PID
  agent_api.pid              # agent_api.py PID
  agent_api.log              # 无 systemd 时的 Agent API 日志
  watch_pids.queue           # WebUI/CLI 追加 PID 后给 monitor.py 消费
  remove_pids.queue          # WebUI/Agent 删除 PID 后给 monitor.py 消费
  stop_context.json          # manage.sh 主动停止 monitor.py 前写入
  command_logs/*.log         # 释放队列命令的大体积输出日志
```

## 主数据流

```text
manage.sh
  ├─ controller -> vioran-controller.target -> monitor.py + webui.py
  ├─ agent -> vioran-agent.target -> monitor.py + agent_api.py
  └─ join -> 保留现有 monitor/tmux -> 启动 Agent API -> enroll_client.py -> 仅停止 WebUI

monitor.py
  ├─ nvidia-smi --query-gpu
  ├─ nvidia-smi --query-compute-apps
  ├─ 每 5 秒采样 GPU/UI 状态并写入 state.json
  ├─ 按 check_interval 检测 GPU 阈值、主 PID 和指定 PID 告警
  ├─ 每秒推进一次释放任务队列（各 GPU 仍按自身检测间隔判定）
  ├─ notifier.send_all(...) -> Server Chan / Bark
  └─ atomic write -> runtime/state.json

webui.py
  ├─ 通过 storage.py 读写主控本机 SQLite，读取 runtime 状态
  ├─ ControllerRegistry 管理本机和远端节点
  ├─ /api/servers/local/* -> WebUI 本地 API
  ├─ /api/servers/<remote_id>/* -> AgentClient -> /agent/api/v1/*
  └─ AgentRunner -> agent/tools/*

agent_api.py
  ├─ 只接受 /agent/api/v1/*
  ├─ Bearer Token 与 SQLite 中的 agent_token 常量时间比较
  └─ 复用 webui.py 的受限本机 API 实现，不提供登录页和 Session 登录

webui.html
  ├─ 登录后轮询 /api/servers，按 server_id 请求目标节点
  ├─ 设置页写 /api/settings 和 /api/agent/config
  ├─ PID 页写 /api/pids/*
  ├─ 释放队列写 /api/release-commands/*
  └─ 响应式 Agent UI 写 /api/agent/chat/stream 或 /api/agent/chat
```

## 进程和信号约定

节点角色决定是否提供 WebUI；监控和通知数据始终由各节点本地保存和执行：

| 角色 | systemd target | 服务组合 |
| --- | --- | --- |
| `controller` | `vioran-controller.target` | monitor + WebUI |
| `agent` | `vioran-agent.target` | monitor + Agent API |

`manage.sh` 安装全部 service/target 模板，但只 enable 当前角色的 target。监控服务使用 `KillMode=process`：停止或重启时只给 monitor 本身发 SIGINT。monitor 以后台方式（detached）启动的任务和 `tmux wait-for` 等待进程都在它的 cgroup 里，默认的 control-group 会打断这些任务；等待进程又不响应 SIGINT，每次停止都会等满 `TimeoutStopSec`。重启后的 monitor 会重新接管运行中的任务，等待进程在任务结束时自行退出。切换角色不会自动中断正在运行的进程，需要先停止全部服务再按新角色启动。用户级 systemd 不可用时，脚本使用 `runtime/*.pid` 和 `runtime/*.log` 回退。

### 一键更新的数据边界

`manage.sh pull_latest_scripts()` 在任何 git/zip 覆盖前先记录三个服务的运行状态，并调用 `create_update_backup()`。若根目录已有 `vioran.db`（或通过 `VIORAN_DB_PATH` 指定），备份必须走 Python `sqlite3.Connection.backup()`，由 SQLite 将主文件和 WAL 中已提交事务合并成单个经过 `quick_check` 的一致快照，禁止运行时生拷贝 `db/-wal/-shm`。备份目录和敏感文件分别使用 `0700` / `0600` 权限。

zip 的代码 allowlist 不包含数据库、`.env`、任务日志或 PID 文件。覆盖代码后执行 `bootstrap_config()` 初始化配置并升级 schema；systemd 仅刷新 unit 内容并保留原 enabled target，随后只重启更新前处于 active 的服务。数据库初始化或重启健康检查失败会返回非零并指出备份目录，但不会自动恢复数据库快照，因为更新后的进程可能已经提交了新任务数据。

`monitor.py` 的 signal handler 只设置 flag，真正 I/O 在主循环中执行，避免 signal handler 重入问题。

| 信号 | 触发来源 | monitor.py 实际处理 | 用途 |
| --- | --- | --- | --- |
| `SIGUSR1` | `webui.py` / `monitor.py add <pid>` | `_do_reload_pids()` | 消费 `watch_pids.queue`，追加指定 PID |
| `SIGUSR2` | `webui.py` / Agent 确认写操作 | `_do_reload_settings()` | 重新加载配置，消费 `remove_pids.queue` |
| `SIGTERM` / `SIGINT` | `manage.sh` 或外部停止 | `_handle_term()` + `_on_exit()` | 退出通知，区分管理员停止和外部停止 |

停止上下文由 `manage.sh record_monitor_stop_context()` 写入 `runtime/stop_context.json`，`monitor.py` 退出时读取后决定通知内容。

## 功能定位表

| 要改的功能 | 先看文件和函数 | 相关前端 | 相关测试 |
| --- | --- | --- | --- |
| 默认配置、新配置项 | `storage.py DEFAULT_CONFIG`，`config_bootstrap.py ensure_config()`，`webui.py api_config()` / `api_settings()` | `webui.html loadSettings()` / 保存方法 | `tests/test_webui.py`，必要时 `tests/test_vioran.py` |
| 节点角色和部署 | `manage.sh`，`systemd/*`，`storage.py DEFAULT_CONFIG` | 无 | `bash -n manage.sh` + systemd unit 校验 |
| 一键接入 | `manage.sh join_flow()`，`enroll_client.py`，主控 `/api/enroll/bootstrap` / `/api/enroll/register` | 服务器管理中的接入命令 | join 参数、注册失败和进程保留测试 |
| 节点 Agent API | `agent_api.py`，`webui.py create_app(..., agent_api_only=True)` | 无 | Agent API 鉴权和路由测试 |
| 主控注册/轮询/转发 | `controller.py ControllerRegistry` / `AgentClient`，`webui.py api_servers_*()` | 服务器总览、选择器和管理弹窗 | `tests/test_controller.py`，`tests/test_webui.py` |
| WebUI 登录和改密码 | `webui.py login()` / `logout()` / `api_settings()` | `doLogin()` / `doLogout()` / `changePassword()` | `tests/test_webui.py` 登录和改密用例 |
| GPU 状态采样 | `monitor.py sample_state_once()` / `query_gpu_info()` / `query_compute_apps()` / `write_state_json()` | `fetchState()`，概览 `paneGpu` | `tests/test_vioran.py` |
| 显存低占用告警 | `monitor.py check_once()`，配置 `gpu_mem_monitor_enabled` / `mem_threshold_mib` / `confirm_times` | 设置页监控参数 | `tests/test_vioran.py` 阈值和恢复用例 |
| 主 PID 发现/消失告警 | `monitor.py check_once()` / `_reset_main_pid_state()`，配置 `main_pid_monitor_enabled` | 设置页主 PID 开关，概览主 PID 展示 | `tests/test_vioran.py` 主 PID 用例 |
| 指定 PID 监控 | `webui.py api_pids_add()` / `api_pids_remove()` / `api_pids_clear_dead()`，`monitor.py _do_reload_pids()` / `_do_reload_settings()` | PIDs 页 `loadPids()` / `addPid()` / `removePid()` | `tests/test_webui.py` PID 用例，`tests/test_vioran.py` signal 用例 |
| GPU 详情进程列表 | `webui.py api_gpu_processes()` | 概览详情 `showGpuDetail()` / `loadGpuDetail()` / `addGpuProcessPid()` | `tests/test_webui.py` GPU processes 用例 |
| 系统信息 | `webui.py api_sysinfo()`，`agent/tools/system.py system_info()` / `disk_usage()` | `fetchSysinfo()`，概览磁盘详情 | `tests/test_webui.py`，`tests/test_agent_tools.py` |
| 通知渠道 | `notifier.py effective_channel_config()` / `channel_summary()` / `send_all()`，`webui.py api_notify_test()` / `_effective_notify_config()` | 设置页通知渠道 `collectNotifySettings()` / `saveNotifySettings()` | `tests/test_webui.py` 通知相关用例 |
| 事件日志 | `notifier.py send_all()` 经 `event_store.py` 写 SQLite，`webui.py api_log()` | 日志页 `loadLog()` | `tests/test_event_store.py`，`tests/test_webui.py` |
| 释放队列配置 | `release_commands.py`，`webui.py api_settings()` | 设置页释放队列 `saveReleaseSettings()` | `tests/test_webui.py` release settings 用例 |
| 释放队列任务增删 | `webui.py api_release_commands_*()`，`release_commands.py make_release_command()` / `normalize_release_commands()` | `addReleaseCommand()` / `removeReleaseCommand()` / `clearReleaseCommands()` / `requeueReleaseCommand()` | `tests/test_webui.py` release command 用例 |
| 释放队列执行 | `monitor.py check_release_commands_once()` / `_start_next_release_command()` / `_finish_release_command()` / `_reconcile_release_commands_locked()` | 设置页释放队列状态展示 | `tests/test_vioran.py` release command 用例 |
| LLM Agent 配置 | `webui.py api_agent_config_get()` / `api_agent_config_post()` | `loadAgentConfig()` / `saveAgentConfig()` | `tests/test_webui.py`，必要时补 Agent 配置测试 |
| LLM Agent 对话 | `webui.py api_agent_chat()` / `api_agent_chat_stream()`，`agent/runner.py AgentRunner.chat()` / `chat_stream()` | 桌面浮窗/手机 Tab 共用 `agentSend()` / `_agentSendStream()` / `_agentSendSync()` | `tests/test_agent_tools.py`，必要时补 runner 测试 |
| LLM Agent 工具 | `agent/tools/*.py`，`agent/tools/__init__.py`，`agent/schema.py` | Agent 响应式界面工具轨迹展示 | `tests/test_agent_tools.py` |
| 启动/停止脚本 | 两个角色 target、`vioran-*.service`、`manage.sh install_systemd_units()` / `start_agent_api()`；systemd 不可用时回退 PID 文件 | 无 | `bash -n manage.sh`、unit 校验和手动验证 |

## Flask API 地图

浏览器 API 经 WebUI Session 登录保护。节点 Agent API 使用 `Authorization: Bearer <agent_token>`，不接受 WebUI Session。

| 路径 | 方法 | 函数 | 说明 |
| --- | --- | --- | --- |
| `/` | GET | `index()` | 返回 `webui.html`（浏览器支持时 gzip 压缩，ETag 标为弱校验以保留 304） |
| `/api/auth/login` | POST | `login()` | 密码登录 |
| `/api/auth/logout` | POST | `logout()` | 清 session |
| `/api/servers` | GET/POST | `api_servers_list()` / `api_servers_add()` | 主控列出或添加服务器；返回不含 token |
| `/api/servers/refresh` | POST | `api_servers_refresh()` | 主控立即并发轮询一次 |
| `/api/servers/<server_id>` | PUT/DELETE | `api_servers_update()` / `api_servers_delete()` | 修改、禁用或删除远端节点；本机 `local` 不可删除 |
| `/api/servers/<server_id>/test` | POST | `api_servers_test()` | 测试 Agent 鉴权、延迟和协议兼容性 |
| `/api/servers/<server_id>/<path>` | 多种 | `api_server_proxy()` | 按 `server_id` 将节点作用域请求转发到 Agent |
| `/api/enrollments` | GET/POST | enrollment list/create routes | 主控列出令牌状态或生成默认 30 分钟有效的一键接入命令 |
| `/api/enrollments/<enrollment_id>` | DELETE | enrollment revoke route | 提前撤销尚未消费的一次性令牌 |
| `/api/enroll/bootstrap` | GET | enrollment bootstrap route | Bearer 一次性令牌鉴权，返回 B 端安装与 join shell |
| `/api/enroll/bootstrap-manifest` | GET | enrollment bootstrap manifest route | 返回本次接入固定运行包的版本、文件列表和 SHA-256 清单 |
| `/api/enroll/bootstrap-bundle` | GET | enrollment bootstrap bundle route | 返回与 manifest 同一快照的完整、白名单化运行包 |
| `/api/enroll/register` | POST | enrollment register route | 接收 B 节点身份、Agent 地址和令牌，成功后消费一次性令牌 |
| `/api/state` | GET | `api_state()` | 返回 `state.json`，补 `monitor_running` 和配置中的 watch PID |
| `/api/config` | GET | `api_config()` | 返回配置，隐藏密码哈希和 API Key |
| `/api/log` | GET | `api_log()` | 最近 200 条日志，逆序 |
| `/api/log/archives` | GET | `api_log_archives()` | 列出压缩存档 |
| `/api/log/archives/<filename>` | GET | `api_log_archive_download()` | 下载存档，做路径穿越防护 |
| `/api/pids/add` | POST | `api_pids_add()` | 写配置和 `watch_pids.queue`，发 `SIGUSR1` |
| `/api/pids/remove` | POST | `api_pids_remove()` | 写配置和 `remove_pids.queue`，发 `SIGUSR2` |
| `/api/pids/clear-dead` | POST | `api_pids_clear_dead()` | 清理已消失 PID，发 `SIGUSR2` |
| `/api/release-commands/add` | POST | `api_release_commands_add()` | 添加释放队列命令 |
| `/api/release-commands/remove` | POST | `api_release_commands_remove()` | 删除非运行命令 |
| `/api/release-commands/clear` | POST | `api_release_commands_clear()` | 清理 finished / pending / all 非运行命令 |
| `/api/release-commands/requeue` | POST | `api_release_commands_requeue()` | 已完成命令重新排队 |
| `/api/sysinfo` | GET | `api_sysinfo()` | CPU、内存、磁盘 |
| `/api/gpu/<index>/processes` | GET | `api_gpu_processes()` | 指定 GPU 的进程详情 |
| `/api/notify/test` | POST | `api_notify_test()` | 测试通知 |
| `/api/settings` | POST | `api_settings()` | 保存监控、释放队列、通知、密码等设置 |
| `/api/agent/config` | GET/POST | `api_agent_config_get()` / `api_agent_config_post()` | Agent/LLM 配置 |
| `/api/agent/chat` | POST | `api_agent_chat()` | Agent 非流式对话 |
| `/api/agent/chat/stream` | POST | `api_agent_chat_stream()` | Agent SSE 流式对话 |
| `/api/agent/confirm` | POST | `api_agent_confirm()` | 执行或拒绝 Agent 暂存写操作 |
| `/api/agent/session/<session_id>` | DELETE | `api_agent_session_delete()` | 删除 Agent 会话 |

Agent 对外只暴露 `/agent/api/v1/*`，入口将版本化路径映射到受限的本机 API。允许的能力包括 health、state、config、log、PID、释放队列、sysinfo、GPU 进程、测试通知、settings、工具查询和经本机校验的 action 执行；其他路径返回 404。认证失败统一返回 401，主控把连接超时、Agent 错误和版本不兼容转换成明确的节点状态或 HTTP 错误。

## 前端结构

`webui.html` 是单文件 Vue 应用，入口是 `createApp({ data, computed, watch, methods })`。

主要 DOM 区块：

| 区块 | DOM id / class | 主要 JS 方法 |
| --- | --- | --- |
| 应用根 | `#app` | `checkAuth()` / `startApp()` |
| 服务器总览/管理 | 主控专用服务器卡片、选择器和管理弹窗 | 加载 `/api/servers`，以当前 `server_id` 生成节点作用域 API |
| 概览 | `#paneGpu` | `fetchState()` / `fetchSysinfo()` / `showGpuDetail()` / `loadGpuDetail()` |
| PIDs | `#panePids` | `loadPids()` / `addPid()` / `removePid()` / `clearDeadPids()` |
| 设置 | `#paneSettings` | `loadSettings()` / `saveMonitorSettings()` / `saveReleaseSettings()` / `saveNotifySettings()` / `saveAgentConfig()` |
| 日志 | `#paneLog` | `loadLog()` / `loadArchives()` |
| Agent | `#agentChatPanel` / `.agent-launcher` / 动态 Agent Tab | `handleViewportChange()` / `openAgentChat()` / `agentSend()` / `_agentSendStream()` / `_agentSendSync()` / `agentConfirm()` / `agentClear()` |
| 密码弹窗 | `.modal-overlay` | `changePassword()` |
| Toast | `.toast` | `showToast()` |

前端没有本地构建流程，依赖 Vue 3、marked.js、DOMPurify CDN。改前端时直接改 `webui.html`，测试主要用 `tests/test_webui.py` 检查 HTML 关键结构和 API 行为。

## 配置来源和优先级

默认配置定义在 `storage.py DEFAULT_CONFIG`。首启初始化和 schema 补齐由 `config_bootstrap.py ensure_config()` 与 `database.py` 负责。SQLite 是唯一权威数据源；外部自动化应调用 WebUI/Agent API 或项目存储接口，不直接更新表。

通知渠道特殊：

1. 如果 SQLite 设置 `notification_channels_source == "config"`，通知渠道只用数据库设置。
2. 否则环境变量或 `.env` 中的 `SERVERCHAN_KEYS`、`BARK_CONFIGS`、`SENDKEY` 会覆盖 SQLite 中的通知渠道。
3. WebUI 保存通知渠道后会写入 `notification_channels_source: "config"`，避免旧环境变量继续覆盖。

其他监控参数只从 SQLite 加载，不通过环境变量覆盖。

常见配置键：

| 类别 | 配置键 |
| --- | --- |
| 节点身份 | `node_role`，`node_id`，`agent_host`，`agent_port`，`agent_token` |
| 主控 | `controller_poll_interval`，`controller_request_timeout`，`controller_servers` |
| 通知 | `sendkey`，`serverchan_keys`，`bark_configs`，`notification_channels_source` |
| 监控 | `check_interval`，`mem_threshold_mib`，`confirm_times`，`gpus` |
| 开关 | `gpu_mem_monitor_enabled`，`main_pid_monitor_enabled` |
| 指定 PID | `watch_pids` |
| 释放队列 | `release_command_enabled`，`release_command_notify_enabled`，`release_command_launcher`，`release_command_tmux_enabled`，`release_command_gpus`，`release_command_mem_threshold_mib`，`release_command_check_interval`，`release_command_confirm_times`，`release_command_gpu_settings`，`release_commands` |
| WebUI | `webui_host`，`webui_port`，`password_hash`，`secret_key` |
| LLM Agent | `agent_enabled`，`agent_stream_enabled`，`llm_base_url`，`llm_api_key`，`llm_model`，`llm_max_iterations`，`llm_request_timeout`，`llm_temperature` |

## 状态文件契约

`runtime/state.json` 由 `monitor.py write_state_json()` 原子写入，本机 WebUI、节点 Agent API 和 LLM Agent 只读。常见字段：

- `time`：状态生成时间。
- `timestamp`：`YYYY-MM-DD HH:MM:SS` 格式的状态生成时间，供 WebUI 计算数据年龄。
- `sample_interval_seconds`：状态采样周期，当前为 5 秒。
- `hostname`：主机名。
- `gpus`：GPU 列表，包含 index、uuid、name、mem_used、mem_total、top_pid 等。
- `watch_pids`：指定 PID 监控状态，包含 pid、note、alive、cmd 等。
- `release_commands`：释放队列归一化后的任务状态。

通知记录以 SQLite 的 `events`（一次业务事件）和
`notification_deliveries`（各渠道发送结果）为权威数据源。
`notifier.send_all()` 会先完成网络发送，再用短事务一次写入事件及全部发送结果，
不会在数据库事务内等待网络。WebUI 日志页默认读取最近 200 条发送结果，
并支持 `limit` / `offset` 分页。

`watch_pids.queue` / `remove_pids.queue` 是进程间通信文件。WebUI 先提交 SQLite，再写 queue 并发信号；如果 monitor 不在运行，WebUI 会返回 warning，配置仍已保存，monitor 下次启动会读取。

## 多服务器主控 / 节点 Agent 架构

主控采用主动轮询，没有 Agent 主动注册或消息队列；结构化业务数据使用本机 SQLite：

```text
browser -> controller WebUI
               ├─ ControllerRegistry cache
               ├─ local -> WebUI 本地 API / agent.tools
               ├─ gpu-b -> http://<tailscale-ip>:6780/agent/api/v1/*
               └─ gpu-c -> http://<tailscale-ip>:6780/agent/api/v1/*
```

- SQLite `controller_servers` 表持久化远端节点；主控本机以 `server_id=local` 动态加入，不重复存储，也不经过 `AgentClient`。
- `ControllerRegistry` 最多使用 8 个线程并发轮询；默认 5 秒一次、单节点 3 秒超时。
- 缓存只在内存中保存最新连接元数据和状态。失败时保留上次成功状态，更新 `online=false`、检查时间和错误原因。
- `AgentClient` 给每个请求附加 Bearer Token，固定拼接 `/agent/api/v1/`，不跟随重定向。
- 协议版本不一致时健康检查可达但标记 `compatible=false`；主控 UI 应阻止不安全的写操作。
- 服务器新增/编辑要求名称、合法 HTTP(S) URL、非空 token；URL 中禁止认证信息、查询参数和片段。
- 节点写操作仍由目标 Agent 在本机校验、落盘和发信号。离线操作不排队，也不会落到主控或其他节点。
- Agent API 响应包含稳定节点身份、主机名、显示名称、Agent/协议版本和采样时间；主控返回时补充自己的 `controller_server_id` / `controller_server_name`。

### 一键接入数据流

```text
A WebUI 生成一次性令牌和 curl 命令
  -> B: GET /api/enroll/bootstrap (Bearer one-time token)
  -> bootstrap: 下载 manifest + 完整白名单 bundle，并校验包/每个文件 SHA-256
  -> bootstrap: staging 原子切换，保留 vioran.db/.env/runtime 及可回滚旧版本
  -> bootstrap: 自动准备系统包、重建损坏 .venv、安装 Python 依赖
  -> bash manage.sh join --controller-url A --token-file <0600 file>
       ├─ 预检 Tailscale，暂存 agent_host 为 B 的 Tailnet IP
       ├─ 暂存 node_role=agent，保留已有 monitor.py / tmux / zellij
       ├─ install/start Agent API，必要时启动 monitor
       └─ enroll_client.py -> POST A /api/enroll/register
            ├─ 注册前失败：恢复 role、agent_host、systemd 默认 target 和旧 bundle
            └─ 成功：永久启用 agent target，按需停止本项目 WebUI
```

bootstrap 默认使用 root 的 `/root/vioran` 或普通用户的 `$HOME/vioran`；可用绝对路径 `$VIORAN_DIR` 覆盖。它拒绝 root 从不受信任/可写/符号链接目录执行，并以项目锁避免并发安装。新节点不再 clone GitHub：主控按固定 allowlist 构建完整 bundle，B 校验 manifest、压缩包和逐文件哈希后才原子部署。已有项目会保留配置、环境文件和 runtime；依赖安装或注册前失败会恢复旧版本。已有 `.venv` 没有 pip/ensurepip 时会自动用系统包管理器补齐 venv 支持并重建，不要求用户手工安装项目 Python 依赖。

`join` 参数解析完全非交互，要求 HTTP(S) `--controller-url` 与 `--token` 或 `--token-file` 之一。自动 bootstrap 使用 0600 token 文件；`enroll_client.py` 打开后立即删除它，因此一次性明文令牌不写入数据库、日志或后续进程参数。一次性令牌默认 1800 秒过期、持久化只保存 SHA-256 哈希；claimed 状态不可撤销，避免注册中途出现 A/B 状态不一致。Agent API 是注册的前置条件；monitor 启动失败只告警，不阻止节点注册。

安全边界：`agent_token`、`controller_servers[*].token` 和通知密钥不得从 Agent/远程配置 API 返回；Agent API 不提供 WebUI 登录、静态页面或任意文件/命令接口。主控代理只允许明确的远端 Agent 路径/方法，手工节点地址限 Tailscale IP，防止其成为 HTTP 隧道或 SSRF。接入会将分控 Agent 绑定到其 Tailscale IP；主控端不启动 Agent API。

## LLM Agent 架构

LLM Agent 默认关闭，未启用时桌面入口和手机 Tab 都不渲染。启用后，桌面端通过右下角按钮打开固定浮窗，移动端在顶部导航中增加独立 Agent 标签；两种布局共用同一套消息和会话状态。前端请求：

```text
webui.html
  -> /api/agent/chat/stream  默认 SSE 流式
  -> /api/agent/chat         关闭流式后的同步响应
  -> /api/agent/confirm      确认写操作
```

后端路径：

```text
webui.py
  -> AgentRunner(cfg, script_dir, SessionStore)
  -> server_id=local 时直接调用本地 agent.tools / WebUI 操作实现
  -> 远端 server_id 才将只读/暂存工具路由到节点 Agent API
  -> OpenAI 兼容 LLM API
  -> agent.schema.TOOL_SCHEMAS + SYSTEM_PROMPT
  -> agent.tools.READ_ONLY_TOOLS / WRITE_TOOLS
```

工具分类：

- `READ_ONLY_TOOLS`：立即执行，例如 `gpu_state`、`search_processes`、`service_status`、`disk_usage`。
- `TMUX_TOOLS`（`agent/tools/tmux.py`）：`tmux_list_panes`、`tmux_read_pane` 只读；`tmux_run_command`、`tmux_send_keys` 先暂存。`classify_tmux_command()` 把命令分为 `readonly`（白名单，自动执行）、`normal`（点一下确认）、`high`（sudo / rm / kill 等，前端点两次确认）。整组工具受 `agent_tmux_enabled` 控制，sudo 另受 `agent_tmux_allow_sudo` 控制，暂存和执行两处都会检查，默认均关闭。
- `WRITE_TOOLS`：不直接改系统，先生成 pending action，例如 `add_watch_pid`、`set_monitor_settings`、`add_release_command`、`send_notification_message`。
- 主控端的 pending action 记录 `server_id`；本机目标由 WebUI 直接执行本地实现，远端目标才经 `/agent/api/v1/actions/execute` 执行。
- 主控会话在存储层使用 `server_id:session_id` 隔离；切换服务器时前端清理旧会话，第一版不支持跨服务器对话或批量操作。

新增 LLM Agent 工具的最小改动路径：

1. 在 `agent/tools/monitor.py` 或 `agent/tools/system.py` 实现函数。
2. 在 `agent/tools/__init__.py` 注册到 `READ_ONLY_TOOLS` 或 `WRITE_TOOLS`。
3. 在 `agent/schema.py TOOL_SCHEMAS` 增加 OpenAI 兼容 schema。
4. 如果是写工具，确认 `webui.py _exec_pending_action()` 能执行对应动作。
5. 在 `tests/test_agent_tools.py` 增加工具测试。

## 释放队列架构

释放队列用于“显存低于阈值并确认 N 次后执行命令”。

数据结构由 `release_commands.py` 管：

- `make_release_command()`：创建任务，生成 `cmd_<uuid>`。
- `normalize_release_command()` / `normalize_release_commands()`：校验字段并修正非法状态。
- `release_command_settings_for_gpu()`：全局默认值 + 单 GPU 覆盖。
- `release_command_matches_gpu()`：判断任务是否匹配触发 GPU。

执行由 `monitor.py` 管：

- `check_release_commands_once()`：独立于主显存告警，按释放队列自己的 GPU、阈值、间隔、确认次数检测。
- `_start_next_release_command()`：选出匹配 GPU 的 pending 命令并启动；启动器支持后台日志、tmux 和 zellij，失败时回退后台日志模式。
- `_finish_release_command()`：收集退出码、日志尾部、写状态、可选通知。
- `_reconcile_release_commands_locked()`：处理运行中子进程状态和配置同步。

WebUI 只负责配置和展示，不直接执行命令：

- API：`api_release_commands_add/remove/clear/requeue()`。
- 前端：`addReleaseCommand()`、`removeReleaseCommand()`、`clearReleaseCommands()`、`requeueReleaseCommand()`。

## 常见修改路径

### 新增一个配置项

1. `storage.py DEFAULT_CONFIG` 加默认值。
2. `config_bootstrap.py ensure_config()` 会初始化默认值，通常不用改。
3. `webui.py api_config()` 确认返回时是否需要隐藏或加工。
4. `webui.py api_settings()` 增加保存、校验和必要信号。
5. `webui.html data()` 增加状态，`loadSettings()` 读取，保存方法提交。
6. 如果 monitor 需要实时应用，在 `monitor.py load_config()` 增加读取，必要时重置内部状态。
7. 更新 `CONFIG.md` 和本文件。
8. 补 `tests/test_webui.py`，涉及监控行为再补 `tests/test_vioran.py`。

### 新增一个 WebUI API

1. 在 `webui.py create_app()` 内新增 route，默认需要 `@require_auth`。
2. 复用 `storage.py` 的路径和写入函数，避免手写不一致路径。
3. 前端在 `webui.html methods` 里通过 `api()` 调用。
4. 增加 `tests/test_webui.py` 认证、成功、失败路径测试。
5. 在 `demo/mock-api.js` 里给在线演示补上这个接口，并在 `tests/test_demo.py` 的 `SAMPLES` 里加一条样例；漏了的话 `test_demo.py` 会失败。

### 修改主控或节点 Agent API

1. 节点允许暴露的本机能力先在 `webui.py` 中实现并保持本机校验。
2. 在 `agent_api.py` / `create_app(agent_api_only=True)` 的允许路径中显式开放，不能直接暴露整个 WebUI。
3. 主控注册、URL/token 校验、轮询缓存或错误映射改 `controller.py`。
4. 浏览器侧服务器 CRUD 和节点转发入口改 `webui.py /api/servers/*`。
5. 补 Agent 无/错/正确令牌、单节点超时、多节点隔离和 token 不回显测试。

### 修改一键接入

1. A 端一次性令牌、bootstrap shell 和注册 API 改主控 enrollment 模块及 WebUI 路由。
2. B 端注册请求和节点信息收集改 `enroll_client.py`。
3. 仓库更新、角色切换和进程保留语义改 `manage.sh join_flow()`。
4. 测试必须证明注册失败不停止 WebUI，注册成功只停止 WebUI，monitor/target/tmux 全程不被停止。

### 修改监控检测逻辑

1. 先看 `monitor.py check_once()` 的事件顺序。
2. GPU 原始数据来自 `query_gpu_info()` 和 `query_compute_apps()`。
3. 状态输出统一在 `write_state_json()`。
4. 通知统一走 `send_notification()`，不要直接调用渠道。
5. 注意 `SIGUSR2` 后 `_do_reload_settings()` 可能需要重置状态，避免旧阈值或旧 GPU 选择影响新配置。
6. 用 `tests/test_vioran.py` 的 mock `nvidia-smi` 模式补集成测试。

### 新增通知渠道

1. 在 `notifier.py` 增加渠道配置解析、hint、发送函数。
2. `effective_channel_config()` 和 `channel_summary()` 要同步支持环境变量和 config 两类来源。
3. `send_all()` 中追加发送结果，并写入统一日志字段。
4. `webui.py api_config()` / `api_settings()` 加读取和保存。
5. `webui.html` 设置页增加输入和保存。
6. 补 `tests/test_webui.py` 的配置和测试通知用例。

### 新增前端 Tab 或设置分区

1. `webui.html data().tabs` 增加 tab。
2. 增加一个 `.pane` 区块。
3. 在 `switchTab()` 中补首次加载逻辑。
4. 如果是设置页子分区，更新 `settingsSections`、`scrollSettingSection()` 的 `refMap`。
5. 后端 route 和测试放在 `webui.py` / `tests/test_webui.py`。

### 修改释放队列行为

1. 数据字段和校验逻辑先改 `release_commands.py`。
2. API 写入和返回改 `webui.py api_release_commands_*()` 或 `api_settings()`。
3. 真正执行逻辑改 `monitor.py check_release_commands_once()` 和 `_start_next_release_command()`。
4. 前端展示和操作改 `webui.html` 释放队列相关方法。
5. 测试至少覆盖 `tests/test_webui.py` 和 `tests/test_vioran.py`。

### 修改 LLM Agent 行为

1. Prompt 或工具 schema：改 `agent/schema.py`。
2. 工具执行：改 `agent/tools/*.py` 和注册表。
3. LLM 循环、流式事件、pending action：改 `agent/runner.py`。
4. Agent API 和真实写操作：改 `webui.py`。
5. 前端消息、流式展示、确认卡片：改 `webui.html`。
6. 测试优先补 `tests/test_agent_tools.py`，必要时补 WebUI API 测试。

## 关键不变量

- 缺少或无法识别的 `node_role` 必须按 `controller` 处理，保证新安装始终具有可管理入口。
- 主控端不得启动或依赖 Agent API；`server_id=local` 必须直接调用 WebUI/本地工具实现，只有远端分控使用 Agent API。
- Agent API 必须同时满足版本化路径白名单和 Bearer Token 鉴权，不能接受 WebUI Session 作为替代。
- `agent_token`、`controller_servers[*].token` 和通知渠道密钥不得由 Agent/远程 WebUI API 回显；日志中也不能打印完整令牌。
- 节点离线时写操作立即失败，不得在主控排队或重定向到其他节点。
- 一台 Agent 超时或报错不能阻塞其他节点轮询，失败节点保留最后成功快照并显式标离线。
- `join` 不得调用 `stop_all_services()`、停止/重启已有 monitor，或操作 tmux/zellij 会话；注册前的临时 service/role 变更必须可回滚。
- `join` 只有在 `enroll_client.py` 成功返回后才能启用 Agent 默认 target 和停止 WebUI；注册失败必须恢复原 role/host/target，并保留 WebUI 供排障。
- 一次性 enrollment token 不得写入配置或输出日志，成功注册后应由主控消费失效；自动接入应通过受限 token 文件而非后续进程 argv 传递。
- `monitor.py` signal handler 不做文件 I/O，只设 flag。
- 结构化配置只能通过 `storage.py` 的 SQLite 接口写入；`runtime/state.json` 这类瞬时快照由 `monitor.py write_state_json()` 先写临时文件再 `os.replace()` 原子替换。
- WebUI 保存 PID 或设置时，先提交 SQLite，再发信号；monitor 不运行时不能丢配置。
- 通知渠道如果由 WebUI 保存，必须设置 `notification_channels_source: "config"`。
- LLM Agent 写工具必须 pending confirmation，不能在 LLM tool call 阶段直接修改系统。
- LLM Agent shell 工具必须走 `agent/_shell.py run_safe()`，禁止 `shell=True`。
- `webui.py _signal_vioran()` 只应给当前项目的 `monitor.py` 发信号，避免误伤其他项目进程。
- 日志存档下载必须保留路径穿越防护。
- `release_commands` 中 running 任务不能被普通 remove/clear 删除。

## 验证命令

```bash
pytest tests/
```

局部验证：

```bash
pytest tests/test_controller.py
pytest tests/test_agent_api.py
pytest tests/test_multi_server_webui.py
pytest tests/test_webui.py
pytest tests/test_vioran.py
pytest tests/test_agent_tools.py
```

启动验证：

```bash
bash ./manage.sh
bash ./manage.sh join --help
```

手动启动：

```bash
python webui.py
python monitor.py
python agent_api.py
python monitor.py add <pid>
```

## 给 AI 的低 token 提示模板

改某个功能时，可以只给下面格式的上下文：

```text
请基于 ARCHITECTURE.md 的「功能定位表」和「常见修改路径」处理：
目标：<一句话描述>
相关模块：<例如 指定 PID 监控 / 释放队列 / Agent 工具>
优先文件：<从表里复制文件名和函数名>
要求：实现后运行相关 pytest。
```

如果只改一个板块，通常不需要提供整个仓库结构，只提供本文件对应小节、目标文件和相关测试即可。
