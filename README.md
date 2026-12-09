# Vioran

GPU 服务器监控工具。只有一台服务器时部署主控端即可；多台服务器可通过 Tailscale 组成“一个主控端 + 多个分控端”，只登录主控 WebUI 就能统一管理没有公网 IP 的 GPU 服务器。支持 [Server Chan](https://sct.ftqq.com/) / [Bark](https://github.com/finb/bark) / Webhook（飞书、钉钉、企业微信、Slack、Discord、自定义 JSON）通知、任务队列、日志和可选的 LLM Agent。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/dashboard-dark.png">
  <img alt="服务器详情：CPU、内存、磁盘和每张显卡的利用率、显存、温度、当前进程与任务队列" src="docs/images/dashboard-light.png">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/mobile-dark.png">
  <img alt="手机端：服务器总览、显卡历史曲线、任务队列、任务实时日志" src="docs/images/mobile-light.png">
</picture>

<sub>界面截图（演示数据）：服务器总览 · 显卡历史曲线 · 任务队列 · 任务实时日志。WebUI 有亮色 / 暗色两套主题（拉一下右上角吊灯的灯绳切换），手机上可添加到主屏幕当作 App 使用。</sub>

**在线体验**：<https://ecouus.github.io/vioran/>（演示密码 `vioran`）。数据是模拟的，在里面添加、修改任务只保存在你自己的浏览器里，不会影响任何服务器；清除网站数据或点「重置演示数据」即可恢复初始状态。

## 一键脚本

推荐直接使用项目根目录下的 `manage.sh`。支持部署最新开发版本或指定的 GitHub Release：

### 使用 latest（main 分支）

```bash
git clone https://github.com/ecouus/vioran.git && \
cd vioran && \
bash ./manage.sh
```

### 使用指定 Release 版本

将 `v0.1.3` 替换为 GitHub Releases 页面中的实际标签：

```bash
VERSION=v0.1.3
git clone --depth 1 --branch "$VERSION" https://github.com/ecouus/vioran.git vioran && \
cd vioran && \
bash ./manage.sh
```

指定 Release 部署后，请勿在 `manage.sh` 中选择“拉取最新脚本”；该操作会更新到 `main` 分支的 latest 版本。如需切换 Release，请按目标标签重新执行上述部署命令。

首次运行时会选择部署角色并自动初始化配置；后续提供交互菜单管理启停、角色、Agent API 和密码。
未配置通知渠道时 `monitor.py` 仍会正常采集状态和推进任务，只是不发送通知；之后可在主控 WebUI 或 `manage.sh` 中补充渠道。
没有 NVIDIA GPU 或暂未安装驱动时，monitor 也会以无 GPU 模式启动；CPU、内存、磁盘、节点在线状态和普通 PID 监控仍可使用，GPU 告警及 GPU 任务队列会暂停。

可选角色只有两种：

- `controller`：主控端，启动 `monitor.py` 和 WebUI；本机操作直接调用本地实现，只有一台服务器时也选择此角色
- `agent`：分控端，启动 `monitor.py` 和节点 Agent API，不启动 WebUI

菜单中的“拉取最新脚本”会先在 `runtime/backups/update-<时间>-<PID>/` 创建权限为 `0700` 的数据备份。存在 `vioran.db` 时，脚本通过 SQLite Backup API 生成一致快照（包括已提交到 WAL 的事务），不会直接复制可能不一致的 `-wal` / `-shm` 文件；同时备份 `.env` 和必要的小型运行时元数据。zip 更新只替换功能代码，明确不覆盖数据库、任务日志和 PID 文件。更新后会升级数据库结构、刷新 systemd 模板，并只重启更新前本来就在运行的服务，不切换节点角色。若初始化或健康检查失败，脚本会报告备份位置；为避免覆盖更新期间新产生的任务数据，不会自动把数据库回滚到旧快照。

## 前置条件

- Linux 系统
- 一键接入会自动通过常见系统包管理器安装 Git、Python、venv 和项目 Python 依赖；首次执行仍需要 `bash` 与 `curl`，并且当前用户需要 root 或 `sudo`（系统已有依赖时不需要提权）
- `nvidia-smi`（NVIDIA 驱动已正确安装）
- `curl`（Server Chan 推送依赖）

## 功能

- **GPU 显存监控**：低于阈值持续 N 次时推送通知；恢复后可按主 PID 开关附带重识别信息
- **主 PID 跟踪**：自动发现显存最大进程；进程消失时通知，可独立开关
- **指定 PID 监控**：手动添加要跟踪的进程，支持备注
- **多渠道推送**：Server Chan / Bark / Webhook，每种渠道支持配置多个账号，同时推送
- **WebUI**：查看 GPU 实时状态 / CPU 内存磁盘 / 管理监控 PID / 调整参数 / 浏览事件日志
- **多服务器主控**：统一显示各节点在线状态和最新快照，按服务器转发 PID、设置、日志和任务队列操作
- **节点 Agent API**：分控端只运行本机监控与受令牌保护的 HTTP API，无需开放 WebUI
- **LLM Agent**：自然语言查询 GPU、进程、systemd 服务、端口、磁盘和系统信息；添加/移除 PID 监控前需要用户确认；可选开启 tmux 终端操作（默认关闭）
- **事件日志**：事件和各通知渠道发送结果统一保存在 SQLite

## 目录结构

```
vioran/                       # 项目目录
├── manage.sh                 # 一键初始化 / 启动 / 停止 / 更新 / 改密码
├── monitor.py                # 启动入口：监控服务
├── webui.py                  # 启动入口：Web 控制台
├── agent_api.py              # 启动入口：节点 Agent API
├── vioran/                   # 程序代码
│   ├── monitor.py            # 监控主循环、PID 监控、任务队列执行
│   ├── webui.py              # Web 后端（Flask）
│   ├── webui.html            # 前端页面（单文件）
│   ├── agent_api.py          # 节点 Agent API
│   ├── controller.py         # 主控服务器清单、轮询缓存与 Agent HTTP 客户端
│   ├── enrollment.py         # 一次性令牌和 bootstrap 脚本生成
│   ├── enroll_client.py      # 分控端一次性注册客户端
│   ├── notifier.py           # 推送渠道（Server Chan / Bark / Webhook）
│   ├── database.py           # SQLite 连接与表结构
│   ├── storage.py            # 配置读写 / 路径管理
│   ├── config_bootstrap.py   # 首启自动生成配置
│   ├── release_commands.py   # 任务队列
│   ├── event_store.py        # 事件日志
│   ├── metrics_store.py      # CPU / 内存 / GPU 历史
│   ├── gpu_stuck.py          # 显卡卡死检测
│   ├── task_log.py           # 任务日志整理
│   └── agent/                # LLM Agent：tool-use 循环、工具 schema、系统工具
├── static/                   # 图标、离线页、Service Worker
├── vendor/                   # 前端运行库（不依赖外网 CDN）
├── systemd/                  # controller / agent 用户级服务单元
├── docs/
│   ├── ARCHITECTURE.md       # 架构说明
│   └── CONFIG.md             # 配置项说明
├── tests/                    # 测试
├── .env.example              # 敏感变量示例
└── README.md                 # 本文件
```

运行时生成（均在 `.gitignore`，不提交）：

```
vioran.db            # SQLite 结构化业务数据和配置的唯一权威数据源
runtime/
  state.json            # monitor 每 5 秒生成的 GPU/PID 快照
  vioran.pid         # 监控脚本 PID
  webui.pid             # WebUI 进程 PID
  agent_api.pid         # 节点 Agent API 进程 PID
  agent_api.log         # 无 systemd 时的 Agent API 日志
  watch_pids.queue      # 动态添加 PID 队列
  remove_pids.queue     # 动态删除 PID 队列
  command_logs/         # 任务的大体积标准输出/错误日志
  backups/              # 一键更新前的一致性私有备份
.env                    # 本地敏感变量（不提交）
```

## 配置推送渠道

### 方式一：通过 WebUI 设置页配置（推荐）

启动 WebUI 后，在「设置」→「通知渠道」中填写 Server Chan 密钥、Bark 地址或 Webhook，支持添加多个。

每一条都可以写备注（如「我的手机」「实验室群」），方便在通知记录里区分；每一条和整个渠道都有单独的开关，关掉后不再发送，但配置会保留。

Webhook 只需填地址，消息格式按地址自动识别：

| 地址 | 识别为 | 说明 |
|---|---|---|
| `open.feishu.cn` / `open.larksuite.com` | 飞书 | 开启了「签名校验」的话，把签名密钥也填上 |
| `oapi.dingtalk.com` | 钉钉 | 开启了「加签」的话，把 `SEC` 开头的密钥也填上；用「自定义关键词」的话，标题里要包含该关键词 |
| `qyapi.weixin.qq.com` | 企业微信 | 以 Markdown 发送，超过 4000 字节会截断 |
| `hooks.slack.com` / `discord.com` | Slack / Discord | Discord 单条超过 2000 字会截断 |
| 其他地址 | 通用 JSON | 请求体为 `{"title", "content", "event_type", "time"}` |

飞书、钉钉、企业微信出错时也会返回 HTTP 200，Vioran 会检查返回内容里的错误码来判断是否真正发送成功。Webhook 只能在 WebUI 中配置，不支持 `.env`。

### 方式二：通过 `.env` 文件配置

```bash
cp .env.example .env
```

编辑 `.env`，按需填写：

```bash
# Server Chan（支持多个密钥，逗号分隔）
SERVERCHAN_KEYS=SCTkey1,SCTkey2

# Bark（格式：URL|设备Key，多个逗号分隔）
BARK_CONFIGS=https://api.day.app|YourKey1,https://api.day.app|YourKey2

# 单个 Server Chan 密钥的简写
# SENDKEY=SCTxxxxxxxxxxxxxxxx
```

两种渠道可以同时配置，推送时会同时发送到所有渠道。

说明：

- 通过 `.env` / 环境变量提供的通知渠道只在运行时生效，不会自动写入 SQLite
- 在 WebUI 保存通知渠道后，后续通知会以 SQLite 中的设置为准，避免已运行的监控进程继续使用启动时残留的旧环境变量
- WebUI 检测到环境变量渠道时，会提示“已配置但不回显明文”；测试通知仍会按当前有效配置发送

## 多服务器部署（Tailscale）

下面以 A 为主控，B/C/D/E 为分控端。所有服务器先加入同一 Tailnet，并确认彼此可通过 Tailscale IPv4 或 MagicDNS 名称访问；可用 `tailscale ip -4` 查看本机 Tailnet 地址。

也可以用 EasyTier、ZeroTier、WireGuard 等其他组网工具：接入时没检测到 Tailscale，会自动使用 B 连接主控时走的那个内网地址（10.x、172.16–31.x、192.168.x）。自动选错时，可在执行接入命令前 `export VIORAN_AGENT_ADDRESS=<B 的组网 IP>` 手动指定。

### 1. 在 A 部署主控端

```bash
git clone https://github.com/ecouus/vioran.git
cd vioran
bash ./manage.sh
```

首次角色选择“主控端”。主控本机状态和操作由 WebUI 直接调用本地实现，不启动 Agent API；只有远端分控通过 Agent API 接入。WebUI 默认地址为 `http://<A 的 Tailscale IP>:6777`。

### 2. 在 A 生成一键接入命令

登录 A 的 WebUI，在「服务器」页点「添加服务器」，弹窗里会自动生成一次性接入命令，复制即可。不管 B 之前有没有装过 Vioran，都用这一条命令：脚本会先按 systemd 服务和正在运行的进程找到 B 上已有的安装目录，在原目录覆盖安装（代码换新，配置、任务和通知记录保留），没找到才装到默认目录；需要指定目录时可先 `export VIORAN_DIR=/绝对路径`。`CONTROLLER_URL` 必须是 B 能访问的 A 的 Tailscale 地址，例如 `http://100.64.0.10:6777` 或 MagicDNS 地址。

令牌默认 30 分钟过期，成功注册后即被消费。生成命令仍会因首次粘贴而进入 shell history，因此不要把它发送到聊天记录、终端录屏或公共日志；脚本内部已改用权限受限的临时文件，不会再把令牌传给后续 `curl`、`bash` 或 Python 进程参数。

### 3. 在 B/C/D/E 执行命令

在每台分控服务器上粘贴 A 生成的命令即可。A 返回的 bootstrap 脚本会：

- 默认安装到 root 的 `/root/vioran` 或普通用户的 `$HOME/vioran`；`VIORAN_DIR` 可指定绝对路径，但 root 模式会拒绝不安全、可被其他用户写入或符号链接的目录。
- 从 A 下载完整、固定白名单的运行包，而非从 GitHub 克隆再混合少量文件；会校验包和每个文件的 SHA-256，解压到 staging 后原子切换。B 首次接入不再依赖 GitHub 可用。
- 自动识别 `apt`、`dnf`、`yum`、`apk`、`pacman` 或 `zypper`，安装 Python/venv 所需系统包；已有 `.venv` 缺少 `ensurepip` 或 pip 时会自动丢弃并重建，再安装项目依赖，无需手工执行 `pip install`。
- 接入期间保留原版本备份；在依赖安装或注册前失败时自动恢复旧代码和配置。重复粘贴同一命令会被项目锁阻止。
- 临时把 B 的 Agent API 绑定到本机 Tailscale IPv4，随后以受限 token 文件完成注册。

`join` 是非交互、分阶段的流程。注册前的预检、Agent 启动或主控校验失败会恢复 B 原来的 `node_role`、`agent_host` 和 systemd 默认 target；已有的 `monitor.py`、WebUI、tmux/zellij 会话和 GPU 任务不会被停止。只有主控确认注册成功后，B 才永久成为 Agent 并尝试停止不再需要的 WebUI。若停止 WebUI 或写入 systemd 默认 target 失败，会明确警告，但不会回滚已经成功的注册。

需要手动排障时，也可在已更新的项目目录直接运行：

```bash
bash manage.sh join \
  --controller-url 'http://<A-Tailscale-IP>:6777' \
  --token '<ONE_TIME_TOKEN>'
```

自动生成的命令优先使用 `--token-file`；手动使用 `--token` 仍兼容，但令牌会短暂出现在这条命令的进程参数中。

完成后服务器会自动出现在 A 的服务器列表中，无需再手工复制 Agent Token。主控默认每 5 秒并发轮询所有启用节点，单次请求超时为 3 秒；某台离线不会阻塞其他节点，并会保留该节点最后一次成功快照和最后在线时间。

### 接入前提

- A 和 B 已登录同一 Tailnet，B 能访问 A 的 WebUI 地址，A 能访问 B 的 Agent 端口 `6780`。
- B 至少已有 `bash` 和 `curl`；脚本会自动准备其余系统/Python 依赖。若需要安装系统包，B 必须使用 root 或可用的 `sudo`。
- 首次部署时 B 需能访问系统软件源和 PyPI；不再要求 B 能访问 GitHub。启动监控仍需要预先可用的 NVIDIA 驱动及 `nvidia-smi`。
- 一键接入会把 B 的 Agent API 绑定为其 Tailscale IPv4。手工改角色时仍应将 `6780` 限制为仅 Tailnet 可访问，不能暴露到普通 LAN 或公网。

也可从主控机器直接验证 Agent：

```bash
curl -H 'Authorization: Bearer <配对令牌>' \
  http://<分控端-Tailscale-IP>:6780/agent/api/v1/health
```

节点 Agent API 使用 Bearer Token 鉴权。Tailscale 已提供链路加密，因此 Tailnet 内默认使用 HTTP；不要把 6780 端口直接暴露到公网。分控端通知和监控循环独立运行，主控或 Tailscale 临时中断时不会停止；离线期间的写操作会直接失败，不会在恢复后补发。

轮换令牌时，通过项目的配置 API/管理脚本更新分控端 `agent_token` 并重启 `vioran-agent-api.service`，随后在主控服务器管理中更新该节点令牌。请勿直接编辑数据库；旧令牌在 Agent 重启后立即失效。

## 启动

```bash
# 在项目目录中执行；从其他目录启动时请使用绝对路径
cd /path/to/vioran

# 启动监控脚本
nohup python "$(pwd)/monitor.py" >> "$(pwd)/runtime/monitor.log" 2>&1 &

# 启动 WebUI（可选）
nohup python "$(pwd)/webui.py" >> "$(pwd)/runtime/webui.log" 2>&1 &

# 仅分控端启动节点 Agent API
nohup python "$(pwd)/agent_api.py" >> "$(pwd)/runtime/agent_api.log" 2>&1 &
```

或直接使用 `manage.sh`，它会自动处理初始化和启停。

分控端自动接入使用 `bash manage.sh join --controller-url URL --token-file PRIVATE_TOKEN_FILE`；兼容的 `--token TOKEN` 会立即转换为权限 `0600` 的临时文件。该子命令只用于 A 生成的一次性令牌，不会进入交互菜单。

普通交互启动在尚未配置通知渠道时会跳过 `monitor.py`；可以先启动 WebUI 完成设置。`join` 是例外，它会为主控状态采集尝试启动 monitor，但不会发送通知。
分控端没有 WebUI 时，可通过 `.env` 配置通知渠道，再通过 `manage.sh` 启动监控。其他设置应由主控 WebUI、项目 API 或项目提供的管理脚本修改，不要直接编辑 SQLite。

## WebUI

GPU 概览由 monitor 每 5 秒采样，页面会显示采样时间，并在数据超过 3 个采样周期未更新时提示过期；告警仍按 `check_interval` 判定（默认 120 秒），两者互不影响。打开某张 GPU 的进程详情后，详情会每 5 秒实时刷新，离开详情后自动停止。任务状态随页面轮询约每 5 秒同步。

- 默认端口：`6777`（通过 WebUI、项目 API 或管理脚本修改 `webui_port`）
- 初始密码：首次启动时自动生成并打印到终端
- 修改密码：WebUI → 右上角菜单 → 修改密码
- Agent：WebUI → 设置 → Agent 中开启并填写 OpenAI 兼容 API Base URL、API Key 和模型名；电脑端点击右下角 AI 按钮，手机端进入 Agent 标签页
- Vue、marked 和 DOMPurify 随项目保存在 `vendor/`，登录和主界面不依赖浏览器访问外网 CDN；页面和脚本在浏览器支持时以 gzip 压缩传输
- 危险操作（删除/终止任务、清空队列、删除服务器、导入备份、清空日志等）需点两次确认：第一下按钮变红询问，3 秒内再点才执行，超时或点别处自动取消
- CPU / 内存详情页的进程排行中，CPU 一列是最近一次刷新间隔内的实际占用（所有核合计为 100%）

设置页的显存告警默认阈值为 5120 MiB、检测间隔为 120 秒、确认次数为 3。

### 忘记密码

运行 `bash manage.sh`，选择“修改 WebUI 密码”。脚本会通过项目存储接口安全更新 SQLite，无需也不应直接操作数据库。

### 用户级 systemd 管理

如果当前用户可用 `systemctl --user`，`manage.sh` 会自动安装并使用以下用户级服务：

- `vioran-webui.service`：WebUI
- `vioran-monitor.service`：GPU 监控
- `vioran-agent-api.service`：节点 Agent API
- `vioran-controller.target`：主控端目标（monitor + WebUI）
- `vioran-agent.target`：分控端目标（monitor + Agent API）

首次通过 `manage.sh` 启动后，可以使用：

```bash
systemctl --user status vioran-controller.target  # 按实际角色替换 target
systemctl --user restart vioran-controller.target
journalctl --user -u vioran-webui.service \
  -u vioran-monitor.service -u vioran-agent-api.service -f
```

如果用户级 systemd 不可用，`manage.sh` 会回退到原有的后台启动方式。

## 动态添加 PID 监控

```bash
# 命令行方式
python monitor.py add <pid>

# 或通过 WebUI → PIDs 标签页添加
```

## GPU 空闲任务队列

WebUI → 概览 → GPU 详情 → 任务队列 会把新增任务自动绑定到当前进入的 GPU，无需再手动选择目标 GPU。任务支持暂停（调度轮到时自动跳过）和拖动排序。每个 GPU 的启用状态、通知、启动器、空闲阈值、检测间隔和确认次数均独立保存，互不影响。

任务队列默认空闲阈值为 5120 MiB、检测间隔为 120 秒、确认次数为 3。确认次数表示首次发现空闲后的复核次数，因此默认会在首次发现后分别于 120 秒、240 秒和 360 秒复核，通过第 4 次检测后才启动任务。

在 GPU 详情 → 任务配置中可以选择启动器：后台日志、tmux 或 zellij。选择 tmux/zellij 后，新任务会优先在独立 session 中启动，并继续写入任务日志；如果对应命令未安装或启动失败，会自动回退到后台日志模式。

## LLM Agent

这里的 LLM Agent 与用于多服务器通信的“节点 Agent API”是两个不同功能。LLM Agent 默认关闭，只有在主控 WebUI 的设置中启用后才显示入口：电脑端显示右下角 AI 图标并打开浮窗，手机端显示独立的 Agent 标签页。对话固定绑定当前选中的服务器，查询、暂存操作和确认执行都会路由到该节点；切换服务器会切换会话，不会跨节点执行。涉及写操作时仍会先进入待确认状态，需要在对话界面中确认后才会真正执行。

Agent 还可以通过 tmux 在服务器终端里执行命令，默认关闭，需在 WebUI → 设置 → Agent 中开启“允许 AI 通过 tmux 操作终端”；“允许 sudo 提权命令审批”是另一个独立开关，同样默认关闭。开启后按风险分级：白名单里的只读命令（如 `nvidia-smi`、`ls`、`df`、`git status`）直接执行；其他命令和带管道、重定向的命令需点一下确认；`sudo`、`rm`、`kill`、`systemctl restart` 等高危命令需点两次确认。

## 测试

```bash
pytest tests/
```

## 配置说明

详见 [docs/CONFIG.md](docs/CONFIG.md)。

## 依赖

- Python 3.8+
- Flask（含 Werkzeug）
- psutil
- httpx\[socks\] + httpcore\[socks\]（Agent LLM 调用，支持系统 SOCKS 代理）
- `nvidia-smi`（NVIDIA 驱动自带）
- `curl`（Server Chan 推送使用）

## 停机通知

- 通过 `manage.sh` 主动停止 `monitor.py` 时，会发送“管理员停止”通知，并附带操作者和来源信息
- 直接向进程发送 `SIGTERM` / `SIGINT` 时，会发送“外部停止信号”通知
- 运行时异常退出会发送“异常退出”通知
- `SIGKILL`、断电、内核崩溃等无法优雅处理的场景，无法在退出前主动上报
