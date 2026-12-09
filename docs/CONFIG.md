# Vioran 配置说明

配置保存在 `vioran.db`。首次运行 `python webui.py` 或通过 `manage.sh` 启动时会自动创建数据库和初始配置；启动后可在 WebUI → 设置页修改大部分参数。

SQLite 是唯一权威数据源，不生成可编辑的 JSON 配置镜像。命令行自动化应调用项目 API 或项目自带的存储/管理脚本，不要直接用 `sqlite3` 修改表，以免绕过校验、事务和后续 schema 调整。

## 配置项

| 字段 | 类型 | 默认值 | WebUI 可改 | 敏感 | 说明 |
|------|------|--------|-----------|------|------|
| `node_role` | string | `"controller"` | 否（`manage.sh` 可改） | 否 | 节点角色：主控端 `controller` 或分控端 `agent` |
| `node_id` | string | 首次随机生成 | 否 | 否 | 节点稳定标识，不随主机名或显示名称变化；不要在复制配置到其他服务器时复用 |
| `agent_host` | string | `"0.0.0.0"` | 否 | 否 | 分控端 Agent API 绑定地址；一键接入会暂存并最终设置为本机 Tailscale IP，修改需重启 Agent API |
| `agent_port` | int | `6780` | 否 | 否 | 分控端 Agent API 监听端口，修改需重启 Agent API |
| `agent_token` | string | 首次随机生成 | 否 | 是 | 分控端 Agent Bearer Token；主控添加该节点时使用，API 不回显明文 |
| `controller_poll_interval` | number | `5` | 否 | 否 | 主控轮询全部启用节点的间隔（秒，运行时限制为 1-300） |
| `controller_request_timeout` | number | `3` | 否 | 否 | 主控请求单个 Agent 的超时（秒，运行时限制为 0.5-30） |
| `controller_servers` | object[] | `[]` | 是（服务器管理） | 是（含令牌） | 主控远端服务器清单；仅 `controller` 角色使用，WebUI/API 返回时移除 token |
| `password_hash` | string | 随机生成 | 是（设置页改密） | 是（哈希值） | WebUI 登录密码哈希（werkzeug pbkdf2） |
| `sendkey` | string | `""` | 是 | 是 | Server Chan 推送密钥，也可通过 `SENDKEY` 环境变量设置 |
| `notification_channels_source` | string | `""` | 是（隐式） | 否 | WebUI 保存通知渠道后写为 `"config"`，表示后续以 SQLite 渠道设置为准 |
| `check_interval` | int | `120` | 是 | 否 | 告警判定间隔（秒）；不影响 WebUI 使用的 5 秒 GPU 状态采样 |
| `mem_threshold_mib` | int | `5120` | 是 | 否 | GPU 显存低于此值触发告警（MiB） |
| `confirm_times` | int | `3` | 是 | 否 | 连续 N 次检测到才触发通知 |
| `gpus` | int[] | `[]` | 是 | 否 | 监控的 GPU 索引列表，空数组表示自动检测全部 |
| `main_pid_monitor_enabled` | bool | `true` | 是 | 否 | 主 PID 发现/消失告警开关；关闭后恢复高占用告警不附带主 PID 重识别，概览仍显示当前 top PID |
| `gpu_mem_monitor_enabled` | bool | `true` | 是 | 否 | 显存阈值告警开关，关闭后不影响主 PID 和指定 PID 监控 |
| `release_command_enabled` | bool | `true` | 是 | 否 | 是否启用 GPU 空闲后执行任务队列 |
| `release_command_notify_enabled` | bool | `true` | 是 | 否 | 是否推送任务队列检测、启动和结束通知 |
| `release_command_gpus` | int[] | `[]` | 是 | 否 | 任务队列监控的 GPU 索引列表，空数组表示自动检测全部 |
| `release_command_mem_threshold_mib` | int | `5120` | 是 | 否 | 任务队列默认空闲判定阈值（MiB） |
| `release_command_check_interval` | int | `120` | 是 | 否 | 任务队列默认检测间隔（秒） |
| `release_command_confirm_times` | int | `3` | 是 | 否 | 首次发现空闲后的复核次数；默认总计检测 4 次 |
| `release_command_gpu_settings` | object | `{}` | 是 | 否 | 每 GPU 独立任务配置，可覆盖启用、通知、启动器、阈值、间隔和复核次数 |
| `release_command_launcher` | string | `"detached"` | 是 | 否 | 任务启动器：`detached` 后台日志、`tmux` tmux 会话、`zellij` zellij 会话；启动失败时自动回退后台日志模式 |
| `release_commands` | object[] | `[]` | 是 | 否 | GPU 空闲后执行任务队列；每项可用 `target_gpus` 指定 GPU：空数组表示任意一张空闲 GPU，一张表示只等这张卡，多张表示这几张卡全部空闲后一起使用。启动时自动设置 `CUDA_VISIBLE_DEVICES`（命令中已自行设置的除外）和 `VIORAN_GPU` |
| `watch_pids` | object[] | `[]` | 是（PIDs 页） | 否 | 持久化的监控 PID 列表，格式：`[{"pid": 1234, "note": "备注"}]` |
| `webui_host` | string | `"0.0.0.0"` | 否 | 否 | WebUI 绑定地址，修改需重启 |
| `webui_port` | int | `6777` | 否 | 否 | WebUI 监听端口，修改需重启 |
| `display_hostname` | string | `""` | 是（设置页） | 否 | 通知标题使用的主机名，也用于通知中的 WebUI 详情链接；留空使用系统主机名 |
| `agent_enabled` | bool | `false` | 是（设置页） | 否 | 是否启用 LLM Agent；与多服务器节点 Agent API 无关 |
| `llm_base_url` | string | `"https://api.deepseek.com"` | 是 | 否 | LLM API 地址（OpenAI 兼容） |
| `llm_api_key` | string | `""` | 是 | 是 | LLM API Key |
| `llm_model` | string | `"deepseek-v4-flash"` | 是 | 否 | 模型名称 |
| `llm_max_iterations` | int | `8` | 是 | 否 | 最大工具调用轮次（1-20） |
| `llm_request_timeout` | int | `30` | 是 | 否 | LLM 请求超时（秒，5-120） |
| `llm_temperature` | float | `0.2` | 是 | 否 | 采样温度（0-2） |
| `agent_stream_enabled` | bool | `true` | 是 | 否 | Agent 是否使用流式输出（SSE），关闭则等待完整回复后一次性显示 |
| `agent_tmux_enabled` | bool | `false` | 是 | 否 | 是否允许 Agent 通过 tmux 在服务器终端执行命令；只读命令自动执行，其余命令需在对话中确认 |
| `agent_tmux_allow_sudo` | bool | `false` | 是 | 否 | 是否允许 Agent 执行含 sudo 的命令（仍需点两次确认）；关闭时直接拒绝 |

## 节点角色

两种角色对应的进程组合：

| `node_role` | monitor.py | agent_api.py | webui.py |
| --- | --- | --- | --- |
| `controller` | 是 | 否 | 是 |
| `agent` | 是 | 是 | 否 |

建议通过 `manage.sh` 选择或切换角色，它会同步配置和用户级 systemd 默认 target。通过项目 API 修改 `node_role` 后，需要重启服务才会按新角色生效；不要直接修改数据库。

### 非交互接入

主控生成的 bootstrap 脚本最终调用：

```bash
bash manage.sh join --controller-url URL --token-file /path/to/private-token
```

该命令先暂存 `node_role=agent` 并把 Agent API 绑定到 B 的 Tailscale IPv4，只有主控注册成功后才永久生效。注册前失败会恢复原 `node_role`、`agent_host` 和 systemd 默认 target；既有的监控阈值、PID、释放队列、启动器和 tmux/zellij 任务配置都会保留。bootstrap 从 A 获取完整、校验过的运行包，不要求 B clone GitHub；它会在必要时通过系统包管理器准备 Python/venv，并在项目目录重建缺少 `ensurepip`/pip 的 `.venv` 后安装 Python 依赖。`agent_token` / `node_id` 缺失时仍由正常配置初始化流程生成。一次性接入令牌默认 30 分钟过期，只传给 `enroll_client.py` 的受限临时文件，不会持久化到 B 的本机配置；A 只在 SQLite `enrollment_tokens` 表保存令牌哈希和状态。

注册成功后，主控保存该节点的 Agent 地址和 `agent_token`，B 端保持 monitor、Agent API 和现有任务运行，并尝试停止 WebUI、启用 Agent systemd target；后两步失败只警告，不会回滚已经成功的注册。注册前失败时不停止 WebUI，也会恢复角色和启动配置。没有通知渠道时，join 仍会尝试启动 monitor 供主控采集状态，只是不发送通知。

`controller_servers` 中每项的持久化格式为：

```json
{
  "server_id": "srv_0123456789ab",
  "name": "gpu-b",
  "url": "http://100.64.0.12:6780",
  "token": "分控端的 agent_token",
  "enabled": true
}
```

- `server_id` 由主控添加服务器时生成，是主控路由使用的稳定标识。
- `url` 必须包含 `http://` 或 `https://`，不要在 URL 中携带用户名、密码、查询参数或片段。
- `token` 只保存在主控的私有 SQLite 数据库中；`GET /api/servers` 和 `/api/config` 都不会返回它。
- 主控本机节点不写入该数组，而是以固定 `server_id=local` 动态加入服务器列表；本机请求直接调用 WebUI 和本地工具实现。
- Agent 离线时主控保留最后成功快照，但写操作立即失败，不会排队。

分控端默认 `agent_host=0.0.0.0` 便于首次接入，但也会监听其他网卡。一键接入会把它改为本机 Tailscale IP；手工配置分控端时也应优先绑定该地址，或用防火墙将 6780 端口限制为仅 Tailnet 可访问。主控端不启动 Agent API，也不监听 6780。Tailnet 内可使用 HTTP，因为链路由 Tailscale 加密；不要把 Agent API 直接暴露到公网。

## 敏感配置

通知密钥和 `agent_token` / `controller_servers[*].token` 都是敏感信息。通知密钥可通过以下方式注入；Agent 配对令牌由首次初始化自动生成并保存在 SQLite，不支持环境变量覆盖：

```bash
# 方式 A（推荐）：写入 .env，自动被 monitor.py / webui.py 加载
echo "SENDKEY=SCTxxx" >> .env

# 方式 B：直接传环境变量
SENDKEY=SCTxxx python monitor.py
```

通过 WebUI 设置页保存的渠道配置会写入 SQLite，并让后续通知以数据库设置为准；通过 `.env` / 环境变量提供的渠道配置只在运行时生效，不会自动写入数据库。

## 优先级

monitor.py 在启动时按以下顺序确定 SENDKEY（先找到则使用）：
1. 环境变量 `SENDKEY`（含从 `.env` 加载的）
2. SQLite 设置中的 `sendkey` 字段

`SERVERCHAN_KEYS`、`BARK_CONFIGS` 也遵循同样的优先级：环境变量优先于 SQLite 设置。但一旦通过 WebUI 保存过通知渠道，配置会标记为以数据库设置为准，避免已经运行的监控进程继续使用启动时残留的旧环境变量。

节点角色、Agent 监听参数、主控服务器清单和其他监控参数均从 SQLite 加载，无法通过环境变量覆盖。

## 文件权限

- `vioran.db`、`.env` 等敏感文件会尽量以 `0600` 权限写入
- 如果你手动编辑或拷贝这些文件，建议自行确认权限仍然合适

## 更新备份

`manage.sh` 拉取代码前会把数据快照写入 `runtime/backups/update-<时间>-<PID>/`，目录权限为 `0700`。SQLite 必须使用该脚本生成的 `vioran.db` 快照或 SQLite 自带的在线备份方式；服务运行时不要只复制数据库主文件，也不要自行拼接 `vioran.db-wal` / `vioran.db-shm`，否则备份可能缺少已提交事务或无法恢复。

代码更新不会覆盖 `vioran.db`、`.env`、`runtime/command_logs/` 或 `runtime/*.pid`。更新后的初始化会自动升级数据库 schema；systemd 模板会刷新，但保持原节点角色和原服务启停状态。健康检查失败时请先查看脚本给出的备份目录和服务日志，数据库不会自动回退，以免覆盖更新过程中已经创建或变更的任务。
