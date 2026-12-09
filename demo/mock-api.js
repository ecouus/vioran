/*
 * Vioran online demo: a fake backend that runs entirely in the visitor's browser.
 *
 * It replaces window.fetch for /api/* requests before the app starts.  Nothing
 * is sent to any server.  What the visitor changes (tasks, settings, watched
 * PIDs, servers) is kept in localStorage, so it survives a reload and is gone
 * once the site data is cleared.  GPU load, logs and charts are derived from
 * the task timeline, so they stay consistent with what the queue shows.
 */
(() => {
  'use strict';

  const STORE_KEY = 'vioran-demo.v2';
  const DEMO_PASSWORD = 'vioran';
  const AGENT_VERSION = '1.0';
  const PROTOCOL_VERSION = 1;
  const START_DELAY_MS = 30 * 1000;   // a free GPU is "confirmed idle" after this long
  const LOG_LINE_MS = 2000;           // one training log line every two seconds
  const LOG_CHUNK_LINES = 400;
  const MAX_EVENTS = 300;

  // ── small helpers ────────────────────────────────────────────────
  const pad = n => String(n).padStart(2, '0');
  const fmt = ms => {
    const d = new Date(ms);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  };
  const isoLocal = ms => {
    const d = new Date(ms);
    const off = -d.getTimezoneOffset();
    const sign = off >= 0 ? '+' : '-';
    const abs = Math.abs(off);
    return `${fmt(ms).replace(' ', 'T')}${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
  };
  const hhmmss = ms => fmt(ms).slice(11);
  // the `ps -o lstart` format, e.g. "Wed Dec  9 05:30:00 2026"
  const lstart = ms => {
    const d = new Date(ms);
    const [wd, mon] = d.toString().split(' ');
    return `${wd} ${mon} ${String(d.getDate()).padStart(2, ' ')} ${hhmmss(ms)} ${d.getFullYear()}`;
  };
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const round1 = v => Math.round(v * 10) / 10;
  const clone = v => JSON.parse(JSON.stringify(v));
  const randHex = n => Array.from({length: n}, () => Math.floor(Math.random() * 16).toString(16)).join('');

  // Deterministic noise in [-1, 1] for a (seed, time-bucket) pair.
  function hashNoise(seed, bucket) {
    let h = (seed * 374761393 + bucket * 668265263) | 0;
    h = Math.imul(h ^ (h >>> 13), 1274126177);
    h ^= h >>> 16;
    return ((h >>> 0) / 4294967295) * 2 - 1;
  }
  // Smooth noise: interpolates hashNoise across buckets of `span` ms.
  function smooth(seed, t, span) {
    const x = t / span;
    const i = Math.floor(x);
    const f = x - i;
    const k = f * f * (3 - 2 * f);
    return hashNoise(seed, i) * (1 - k) + hashNoise(seed, i + 1) * k;
  }

  // ── static description of the demo machines ──────────────────────
  const MACHINES = {
    local: {
      name: 'gpu-01', node_id: 'node_4f1c2a9e7b3d5a60', url: 'http://127.0.0.1:6780', local: true,
      gpu_name: 'NVIDIA GeForce RTX 4090', gpu_mem: 24564, gpu_count: 4,
      cpu_logical: 32, cpu_physical: 16, cpu_mhz: 4200, ram_mib: 128 * 1024, swap_mib: 8 * 1024,
      disks: [
        {mountpoint: '/', device: '/dev/nvme0n1p2', fstype: 'ext4', disk_type: 'SSD', used_gb: 612.4, total_gb: 1830.7},
        {mountpoint: '/data', device: '/dev/sda1', fstype: 'xfs', disk_type: 'HDD', used_gb: 9120.6, total_gb: 14901.2},
      ],
      // processes that are not in the queue: someone's own training run
      external: [
        {gpus: [0], pid: 74774, user: 'alice', mem: 21300, util: 93, temp: 67,
         cmd: 'python train.py --config configs/qwen2-7b-lora.yaml', since_h: 9.5},
      ],
      cpu_base: 34, ram_base: 46,
    },
    srv_8a100: {
      name: 'gpu-02', node_id: 'node_8b2e61f0c94d7a15', url: 'http://100.64.0.12:6780', local: false,
      gpu_name: 'NVIDIA A100-SXM4-80GB', gpu_mem: 81920, gpu_count: 8,
      cpu_logical: 128, cpu_physical: 64, cpu_mhz: 3100, ram_mib: 1024 * 1024, swap_mib: 0,
      disks: [
        {mountpoint: '/', device: '/dev/nvme0n1p1', fstype: 'ext4', disk_type: 'SSD', used_gb: 401.8, total_gb: 1787.9},
        {mountpoint: '/mnt/nvme', device: '/dev/nvme1n1', fstype: 'xfs', disk_type: 'SSD', used_gb: 5308.2, total_gb: 7153.6},
      ],
      external: [
        {gpus: [7], pid: 52210, user: 'bob', mem: 30500, util: 41, temp: 55,
         cmd: 'jupyter-lab --no-browser --port 8890', since_h: 30},
      ],
      cpu_base: 22, ram_base: 38,
    },
  };
  const SERVER_ORDER = ['local', 'srv_8a100'];

  // ── commands: how a task of each kind behaves ────────────────────
  function profileFor(command) {
    const c = String(command || '');
    const sleep = /\bsleep\s+(\d+(?:\.\d+)?)/.exec(c);
    if (sleep) return {kind: 'sleep', dur: clamp(Number(sleep[1]) * 1000, 1000, 6 * 3600 * 1000), mem: 300, util: 0, ok: true};
    if (/--opset\s+99|\bfail\b|exit\s+1/.test(c)) return {kind: 'fail', dur: 40 * 1000, mem: 3200, util: 35, ok: false};
    if (/\beval|bench|test\b/i.test(c)) return {kind: 'eval', dur: (3 + Math.random() * 3) * 60 * 1000, mem: 9000 + Math.random() * 6000, util: 70 + Math.random() * 20, ok: true};
    if (/preprocess|tokeniz|prepare/i.test(c)) return {kind: 'prep', dur: (2 + Math.random() * 2) * 60 * 1000, mem: 1800, util: 18, ok: true};
    return {kind: 'train', dur: (4 + Math.random() * 4) * 60 * 1000, mem: 15000 + Math.random() * 6000, util: 88 + Math.random() * 10, ok: true};
  }

  // ── the persistent store ─────────────────────────────────────────
  let db = null;

  function baseConfig(id) {
    const m = MACHINES[id];
    return {
      agent_enabled: id === 'local', agent_host: '0.0.0.0', agent_port: 6780,
      bark_configs: id === 'local' ? [{url: 'https://api.day.app', key: 'demoKey7Qx', note: '我的手机', enabled: true}] : [],
      check_interval: 120, confirm_times: 3, controller_poll_interval: 5, controller_request_timeout: 3,
      controller_servers: [], display_hostname: m.name,
      env_channel_summary: {effective_bark_count: 0, effective_serverchan_count: 0, effective_webhook_count: 0, env_active: false,
        env_bark_configs: [], env_bark_count: 0, env_channel_details: [], env_serverchan_count: 0, env_serverchan_keys: []},
      event_retention_days: 30, event_retention_max_entries: 5000, gpu_mem_monitor_enabled: true,
      gpu_stuck_mem_threshold_mib: 1024, gpu_stuck_settings: {}, gpu_stuck_util_max: 5, gpus: [],
      llm_base_url: 'https://api.deepseek.com', llm_max_iterations: 8, llm_model: 'deepseek-v4-flash',
      llm_request_timeout: 30, llm_temperature: 0.2, llm_api_key: 'sk-demo-••••••••',
      agent_stream_enabled: true, agent_tmux_enabled: false, agent_tmux_allow_sudo: false,
      log_archive_keep: 5, log_max_size_mb: 10, main_pid_monitor_enabled: true, mem_threshold_mib: 5120,
      node_id: m.node_id, node_role: id === 'local' ? 'controller' : 'agent',
      notification_channels_source: '', notify_channels_enabled: {},
      release_command_check_interval: 120, release_command_confirm_times: 3, release_command_enabled: true,
      release_command_gpu_settings: {}, release_command_gpus: [], release_command_launcher: 'detached',
      release_command_mem_threshold_mib: 5120, release_command_notify_enabled: true, release_command_tmux_enabled: false,
      sendkey: '', serverchan_keys: [], webhook_configs: [], webui_host: '0.0.0.0', webui_port: 6777,
    };
  }

  function newTask(srv, {command, note = '', target_gpus = [], created, profile}) {
    const p = profile || profileFor(command);
    const id = 'vioran_' + randHex(12);
    return {
      id, command, note, target_gpus: target_gpus.slice(), status: 'pending', paused: false,
      created_at: fmt(created), started_at: '', finished_at: '', exit_code: null, cancelled: false,
      pid: null, pgid: null, pid_start_time: '', assigned_gpus: [], trigger_gpu: null, trigger_mem_mib: null,
      start_now: false, start_now_gpu: null, start_now_error: '', launcher: 'detached',
      log_file: `/home/user/vioran/runtime/command_logs/${id}.log`, exit_code_file: '',
      terminal_session: '', terminal_pane: '', tmux_session: '', tmux_pane: '', zellij_session: '', zellij_pane: '',
      _dur: Math.round(p.dur), _mem: Math.round(p.mem), _util: Math.round(p.util), _ok: p.ok, _kind: p.kind,
      _t0: null, _t1: null, _created: created,
    };
  }

  // A task that already ran (or is running) when the demo starts.
  function seedTask(srv, now, spec) {
    const t = newTask(srv, {
      command: spec.command, note: spec.note, target_gpus: spec.gpus, created: now - spec.created_ago,
      profile: {kind: spec.kind || 'train', dur: spec.dur, mem: spec.mem, util: spec.util, ok: spec.ok !== false},
    });
    if (spec.started_ago != null) {
      t._t0 = now - spec.started_ago;
      startFields(srv, t, t._t0, spec.gpus);
      if (t._t0 + t._dur <= now) finishFields(t, t._t0 + t._dur, t._ok);
    }
    if (spec.paused) t.paused = true;
    return t;
  }

  function seedServer(id, now) {
    const H = 3600 * 1000, M = 60 * 1000;
    const srv = {id, config: baseConfig(id), tasks: [], watch_pids: [], events: [], nextPid: 80000 + Math.floor(Math.random() * 9000),
      name: MACHINES[id].name, enabled: true, deleted: false, seededAt: now, lastTick: now};
    const T = spec => srv.tasks.push(seedTask(srv, now, spec));
    if (id === 'local') {
      srv.watch_pids = [{pid: 74774, note: 'alice 的 Qwen2 训练'}];
      T({command: 'python preprocess.py --data data/raw --out data/tokenized', note: '数据预处理', gpus: [2], kind: 'prep',
         created_ago: 6 * H, started_ago: 5.5 * H, dur: 24 * M, mem: 1800, util: 18});
      T({command: 'python export_onnx.py --ckpt runs/vit-l/best.pt --opset 99', note: '导出 ONNX', gpus: [2], kind: 'fail',
         created_ago: 5.2 * H, started_ago: 5 * H, dur: 40 * 1000, mem: 3200, util: 35, ok: false});
      T({command: 'python finetune.py --model qwen2-7b --lora-r 16 --epochs 3', note: 'Qwen2 LoRA 微调', gpus: [1],
         created_ago: 3 * H, started_ago: 2.2 * H, dur: 6 * H, mem: 19100, util: 91});
      T({command: 'python train.py --config configs/sd-xl-dreambooth.yaml', note: 'SDXL DreamBooth', gpus: [2],
         created_ago: 4.8 * H, started_ago: 48 * M, dur: 3 * H, mem: 15600, util: 78});
      T({command: 'python eval.py --suite gsm8k --ckpt runs/qwen2-7b-lora/ckpt-2', note: 'GSM8K 评测', gpus: [3], kind: 'eval',
         created_ago: 20 * M, started_ago: 7 * M, dur: 16 * M, mem: 11200, util: 74});
      T({command: 'python finetune.py --model llama3-8b --epochs 2 --bf16', note: 'Llama3 全量微调', gpus: [1], created_ago: 2 * H,
         dur: 5 * H, mem: 22400, util: 96});
      T({command: 'python eval.py --suite mmlu --ckpt runs/qwen2-7b-lora', note: 'MMLU 评测', gpus: [1], kind: 'eval', created_ago: 1.9 * H,
         dur: 25 * M, mem: 12000, util: 80});
      T({command: 'python benchmark.py --batch-sizes 1,8,32', note: '推理压测', gpus: [3], kind: 'eval', created_ago: 50 * M,
         dur: 6 * M, mem: 9800, util: 85, paused: true});
    } else if (id === 'srv_8a100') {
      T({command: 'torchrun --nproc_per_node 4 pretrain.py --model llama3-70b --data /mnt/nvme/corpus', note: 'Llama3-70B 继续预训练',
         gpus: [0, 1, 2, 3], created_ago: 22 * H, started_ago: 21 * H, dur: 3 * 24 * H, mem: 76800, util: 97});
      T({command: 'python -m vllm.entrypoints.openai.api_server --model mixtral-8x7b --tensor-parallel-size 2', note: 'Mixtral 推理服务',
         gpus: [4, 5], created_ago: 26 * H, started_ago: 26 * H, dur: 7 * 24 * H, mem: 70200, util: 46});
      T({command: 'python train_rm.py --base qwen2-72b --data data/prefs', note: 'RLHF 奖励模型', gpus: [6], created_ago: 12 * H,
         started_ago: 11 * H, dur: 4.5 * H, mem: 64000, util: 93});
      T({command: 'python dpo.py --policy runs/sft-72b --ref runs/sft-72b', note: 'DPO 对齐', gpus: [0, 1, 2, 3], created_ago: 3 * H,
         dur: 9 * H, mem: 72000, util: 95});
    }
    // what the monitor would have recorded so far
    for (const t of srv.tasks.slice().sort((a, b) => (a._t0 || 0) - (b._t0 || 0))) {
      if (t._t0 == null) continue;
      pushEvent(srv, taskStartEvent(srv, t), t._t0);
      if (t._t1 != null) pushEvent(srv, taskEndEvent(srv, t), t._t1);
    }
    for (const ext of MACHINES[id].external) {
      pushEvent(srv, foundPidEvent(srv, ext, now - ext.since_h * H + 3 * M), now - ext.since_h * H + 3 * M);
    }
    if (id === 'local') {
      pushEvent(srv, memLowEvent(srv, 3, now - 7 * M - START_DELAY_MS), now - 7 * M - START_DELAY_MS);
    }
    srv.events.sort((a, b) => b._ts - a._ts);
    return srv;
  }

  function freshDb() {
    const now = Date.now();
    const servers = {};
    for (const id of SERVER_ORDER) servers[id] = seedServer(id, now);
    return {version: 2, authed: false, createdAt: now, servers, agentSessions: {}};
  }

  function loadDb() {
    try {
      const raw = localStorage.getItem(STORE_KEY);
      if (raw) {
        const parsed = JSON.parse(raw);
        if (parsed && parsed.version === 2 && parsed.servers) return parsed;
      }
    } catch (e) { /* fall through to a fresh demo */ }
    return freshDb();
  }
  function saveDb() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify(db)); } catch (e) { /* storage full or blocked: keep in memory */ }
  }
  db = loadDb();
  saveDb();

  window.vioranDemoReset = () => {
    const authed = db.authed;
    db = freshDb();
    db.authed = authed;
    saveDb();
    location.reload();
  };

  // ── task lifecycle ───────────────────────────────────────────────
  function gpuIndexes(srv) {
    return Array.from({length: MACHINES[srv.id].gpu_count}, (_, i) => i);
  }
  function idleMem(srv, g) { return 380 + (g * 37) % 90; }

  function externalOn(srv, g, t) {
    return MACHINES[srv.id].external.filter(e => e.gpus.includes(g) && t >= srv.seededAt - e.since_h * 3600 * 1000);
  }
  function tasksOn(srv, g, t) {
    return srv.tasks.filter(x => x._t0 != null && x._t0 <= t && (x._t1 == null || x._t1 > t)
      && (x.assigned_gpus || []).includes(g));
  }

  function startFields(srv, t, at, gpus) {
    t._t0 = at;
    t.status = 'running';
    t.paused = false;
    t.started_at = fmt(at);
    t.assigned_gpus = gpus.slice();
    t.trigger_gpu = gpus[0];
    t.trigger_mem_mib = idleMem(srv, gpus[0]);
    t.pid = srv.nextPid++;
    t.pgid = t.pid;
    t.start_now = false;
    t.start_now_gpu = null;
    t.exit_code_file = t.log_file + '.exit';
  }
  function finishFields(t, at, ok, cancelled = false) {
    t._t1 = at;
    t.finished_at = fmt(at);
    t.status = ok ? 'success' : 'failed';
    t.exit_code = cancelled ? null : (ok ? 0 : 1);
    t.cancelled = cancelled;
    t.start_now = false;
    t.start_now_gpu = null;
  }

  function thresholdFor(srv, g) {
    const per = (srv.config.release_command_gpu_settings || {})[String(g)];
    return (per && per.mem_threshold_mib) || srv.config.release_command_mem_threshold_mib || 5120;
  }
  function gpuBusy(srv, g, at) {
    return srv.tasks.some(x => x.status === 'running' && x.assigned_gpus.includes(g))
      || externalOn(srv, g, at).some(e => e.mem >= thresholdFor(srv, g));
  }
  // When a GPU last became free (the end of the last task that used it).
  function freeSince(srv, g) {
    let last = srv.seededAt - 3600 * 1000;
    for (const x of srv.tasks) if (x._t1 != null && x.assigned_gpus.includes(g)) last = Math.max(last, x._t1);
    return last;
  }
  // The earliest moment a pending task can start given what is running now,
  // as {at, gpus}, or null while one of its GPUs is still busy.  Like the real
  // monitor, a GPU has to stay free for a little while before a task goes on it.
  function startPlan(srv, t, now) {
    const floor = Math.max(t._created + START_DELAY_MS, srv.lastTick);
    if (t.target_gpus.length) {
      if (t.target_gpus.some(g => gpuBusy(srv, g, now))) return null;
      return {at: Math.max(floor, ...t.target_gpus.map(g => freeSince(srv, g) + START_DELAY_MS)), gpus: t.target_gpus.slice()};
    }
    const allowed = (srv.config.release_command_gpus || []).length ? srv.config.release_command_gpus : gpuIndexes(srv);
    let best = null;
    for (const g of allowed) {
      if (g >= MACHINES[srv.id].gpu_count || gpuBusy(srv, g, now)) continue;
      const at = Math.max(floor, freeSince(srv, g) + START_DELAY_MS);
      if (!best || at < best.at) best = {at, gpus: [g]};
    }
    return best;
  }

  // Moves the machine forward to `now`, one event at a time in time order:
  // a running task finishing, or a waiting task starting.  A visitor who comes
  // back hours later sees what the machine would have done meanwhile.
  function advance(srv, now) {
    if (MACHINES[srv.id].offline) return;
    for (let guard = 0; guard < 1000; guard++) {
      let event = null;
      for (const t of srv.tasks) {
        if (t.status === 'running' && t._t0 + t._dur <= now && (!event || t._t0 + t._dur < event.at)) {
          event = {kind: 'finish', task: t, at: t._t0 + t._dur};
        }
      }
      if (srv.config.release_command_enabled !== false) {
        for (const t of srv.tasks) {
          if (t.status !== 'pending' || t.paused) continue;
          const plan = startPlan(srv, t, now);
          // list order breaks ties, so the task higher in the queue goes first
          if (plan && plan.at <= now && (!event || plan.at < event.at)) event = {kind: 'start', task: t, at: plan.at, gpus: plan.gpus};
        }
      }
      if (!event) break;
      if (event.kind === 'finish') {
        finishFields(event.task, event.at, event.task._ok);
        pushEvent(srv, taskEndEvent(srv, event.task), event.at);
      } else {
        startFields(srv, event.task, event.at, event.gpus);
        pushEvent(srv, taskStartEvent(srv, event.task), event.at);
      }
      srv.lastTick = event.at;
    }
    srv.lastTick = now;
  }

  function tickAll() {
    const now = Date.now();
    for (const id of SERVER_ORDER) advance(db.servers[id], now);
    saveDb();
    return now;
  }

  // ── simulated readings ───────────────────────────────────────────
  function gpuReading(srv, g, t) {
    const m = MACHINES[srv.id];
    const seed = (srv.id.length * 131 + g * 17) | 0;
    let mem = idleMem(srv, g), util = 0, temp = 31 + g % 3, top = null;
    for (const e of externalOn(srv, g, t)) {
      mem += e.mem + smooth(seed + 3, t, 90 * 1000) * 250;
      util = Math.max(util, e.util + smooth(seed + 5, t, 20 * 1000) * 5);
      temp = Math.max(temp, e.temp + smooth(seed + 7, t, 60 * 1000) * 2);
      top = top || {pid: e.pid, cmd: e.cmd};
    }
    for (const x of tasksOn(srv, g, t)) {
      const warm = clamp((t - x._t0) / 45000, 0, 1);
      mem += x._mem * (0.3 + 0.7 * warm) + smooth(seed + 11, t, 60 * 1000) * 200;
      util = Math.max(util, x._util * warm + smooth(seed + 13, t, 15 * 1000) * 5);
      temp = Math.max(temp, 40 + x._util * 0.3 * warm + smooth(seed + 17, t, 60 * 1000) * 2);
      top = top || {pid: x.pid, cmd: x.command};
    }
    return {
      index: g, name: m.gpu_name, mem_total: m.gpu_mem,
      mem_used: Math.round(clamp(mem, 0, m.gpu_mem - 64)),
      util_pct: Math.round(clamp(util, 0, 100)),
      temp_c: Math.round(temp),
      top_pid: top ? top.pid : null, top_cmd: top ? top.cmd : '',
    };
  }
  function cpuPct(srv, t) {
    const m = MACHINES[srv.id];
    const running = srv.tasks.filter(x => x._t0 != null && x._t0 <= t && (x._t1 == null || x._t1 > t)).length;
    return clamp(m.cpu_base + running * 6 + smooth(srv.id.length * 7, t, 40 * 1000) * 9 + hashNoise(5, Math.floor(t / 5000)) * 2, 1, 99);
  }
  function ramPct(srv, t) {
    const m = MACHINES[srv.id];
    const running = srv.tasks.filter(x => x._t0 != null && x._t0 <= t && (x._t1 == null || x._t1 > t)).length;
    return clamp(m.ram_base + running * 3 + smooth(srv.id.length * 3, t, 600 * 1000) * 3, 2, 97);
  }

  // ── events (the notification log) ────────────────────────────────
  function channelFields(srv) {
    const bark = (srv.config.bark_configs || []).find(b => b.enabled !== false);
    if (!bark) return {channel: '', channel_hint: '未配置通知渠道', send_success: false, http_status: 0};
    const domain = bark.url.replace(/\/+$/, '').split('//').pop();
    return {channel: 'bark', channel_hint: `Bark · ${bark.note ? bark.note + ' · ' : ''}${domain} · ***${bark.key.slice(-3)}`,
      send_success: true, http_status: 200};
  }
  function pushEvent(srv, ev, ts) {
    srv.events.unshift({...ev, ...channelFields(srv), time: fmt(ts), _ts: ts});
    if (srv.events.length > MAX_EVENTS) srv.events.length = MAX_EVENTS;
  }
  function taskLink(srv, t) {
    return `[点击查看详情](http://${srv.name}:6777/?task_id=${t.id}&gpu=${t.assigned_gpus[0]})`;
  }
  function taskStartEvent(srv, t) {
    const host = srv.name;
    return {type: 'command', title: `${host}-GPU任务已启动`, content: [
      `## ${host}-GPU任务已启动`, '',
      `- 显卡 ID: \`${t.assigned_gpus.join(', ')}\``, `- 可用显卡: \`${t.assigned_gpus.join(', ')}\``,
      `- 任务 ID: \`${t.id}\``, `- 进程 ID: \`${t.pid}\``, `- 启动时间: \`${t.started_at}\``,
      `- 启动前显存占用: \`${t.trigger_mem_mib} MiB\``, '- 启动方式: `后台日志模式`', `- 进程组 PGID: \`${t.pgid}\``,
      `- 日志文件: \`${t.log_file}\``, '', '### 启动命令', '```', t.command, '```', '', taskLink(srv, t)].join('\n')};
  }
  function taskEndEvent(srv, t) {
    const host = srv.name;
    const ok = t.status === 'success';
    const word = t.cancelled ? '已终止' : ok ? '已结束' : '失败';
    const lines = [
      `## ${host}-GPU任务${word}`, '',
      `- 显卡 ID: \`${t.assigned_gpus.join(', ')}\``, `- 任务 ID: \`${t.id}\``, `- 进程 ID: \`${t.pid}\``,
      `- 启动时间: \`${t.started_at}\``, `- 结束时间: \`${t.finished_at}\``, `- 启动前显存占用: \`${t.trigger_mem_mib} MiB\``,
      '- 启动方式: `后台日志模式`', `- 进程组 PGID: \`${t.pgid}\``,
      `- 退出码: \`${t.exit_code == null ? '无' : t.exit_code}\``, `- 状态: \`${t.cancelled ? '已终止' : ok ? '成功' : '失败'}\``,
      `- 日志文件: \`${t.log_file}\``, ''];
    if (!ok && !t.cancelled) lines.push('### 关键报错', '```', failureLine(t), '```', '');
    lines.push('### 启动命令', '```', t.command, '```', '', taskLink(srv, t));
    return {type: 'command', title: `${host}-GPU任务${word}`, content: lines.join('\n')};
  }
  function foundPidEvent(srv, ext, ts) {
    const host = srv.name;
    return {type: 'found', title: `GPU监控提醒 - 发现主PID [${host}]`, content: [
      `## 发现新的主PID — ${host}`, '', `- PID: \`${ext.pid}\``, `- GPU: \`${ext.gpus.join(', ')}\``,
      `- 显存占用: \`${ext.mem} MiB\``, `- 检测时间: \`${fmt(ts)}\``, '', `### ps -fp ${ext.pid}`, '```',
      'UID          PID    PPID  C STIME TTY          TIME CMD',
      `${ext.user.padEnd(8)} ${String(ext.pid).padStart(7)}       1 97 ${hhmmss(ts).slice(0, 5)} ?        08:41:17 ${ext.cmd}`,
      '```', '', '### 完整启动命令', '```', ext.cmd, '```'].join('\n')};
  }
  function memLowEvent(srv, g, ts) {
    const host = srv.name;
    return {type: 'warn', title: `${host}-GPU显存提醒`, content: [
      `## GPU 显存低于阈值 — ${host}`, '', `- GPU: \`${g}\``, `- 当前显存: \`${idleMem(srv, g)} MiB\``,
      `- 阈值: \`${srv.config.mem_threshold_mib} MiB\``, `- 检测时间: \`${fmt(ts)}\``, `- 判定: 连续 ${srv.config.confirm_times} 次低于阈值`].join('\n')};
  }

  // ── task logs ────────────────────────────────────────────────────
  function failureLine(t) {
    if (/--opset\s+99/.test(t.command)) return 'RuntimeError: Unsupported ONNX opset version: 99 (max supported: 20)';
    return 'torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2.00 GiB (GPU 0; 23.99 GiB total capacity)';
  }
  function logHeader(srv, t) {
    const g = t.assigned_gpus.join(',');
    return [
      `===== vioran task start ${t.started_at} =====`,
      `launcher=detached host=${srv.name} gpu=${t.assigned_gpus[0]} visible=${g} used_mib=${t.trigger_mem_mib}`,
      t.command, '',
      `[${hhmmss(t._t0 + 1000)}] launching: ${t.command}`,
    ];
  }
  function stepLine(t, k, total) {
    const ts = t._t0 + 3000 + k * LOG_LINE_MS;
    if (t._kind === 'sleep') return `[${hhmmss(ts)}] waiting… ${Math.round((k + 1) * LOG_LINE_MS / 1000)}s`;
    if (t._kind === 'eval') {
      const acc = (0.42 + 0.35 * (1 - Math.exp(-k / 60)) + hashNoise(k, 3) * 0.01).toFixed(4);
      return `[${hhmmss(ts)}] eval batch ${k + 1}/${total}  acc ${acc}  ${(18 + hashNoise(k, 9) * 2).toFixed(1)} samples/s`;
    }
    if (t._kind === 'prep') return `[${hhmmss(ts)}] tokenized shard ${k + 1}/${total}  ${(52000 * (k + 1) / total).toFixed(0)} samples`;
    const perEpoch = Math.max(1, Math.ceil(total / 3));
    const epoch = Math.floor(k / perEpoch) + 1;
    const step = (k % perEpoch) + 1;
    const loss = (2.1 / (1 + 0.035 * k) + 0.05 + hashNoise(k, 7) * 0.03).toFixed(4);
    return `[${hhmmss(ts)}] epoch ${epoch}/3  step ${step}/${perEpoch}  loss ${loss}  lr 2.0e-05  ${(3.1 + hashNoise(k, 11) * 0.2).toFixed(2)} it/s`;
  }
  // The log is a pure function of the task and the clock: line i is always the same text.
  function logLines(srv, t, now, from, to) {
    if (t._t0 == null) return {count: 0, lines: []};
    const end = t._t1 != null ? t._t1 : now;
    const header = logHeader(srv, t);
    const totalSteps = Math.max(1, Math.floor((t._dur - 3000) / LOG_LINE_MS));
    const steps = clamp(Math.floor((end - t._t0 - 3000) / LOG_LINE_MS), 0, totalSteps);
    const footer = [];
    if (t._t1 != null) {
      if (t.cancelled) footer.push(`[${hhmmss(t._t1)}] received SIGTERM, exiting`);
      else if (t.status === 'success') footer.push(t._kind === 'train' ? 'saved checkpoint runs/final.pt' : 'done', 'training finished'.replace('training', t._kind === 'train' ? 'training' : 'job'));
      else footer.push('Traceback (most recent call last):', '  File "main.py", line 88, in <module>', failureLine(t));
      footer.push(`===== vioran task end ${t.finished_at} exit=${t.exit_code == null ? 'none' : t.exit_code} =====`);
    }
    const count = header.length + steps + footer.length;
    from = clamp(from, 0, count);
    to = clamp(to, from, count);
    const lines = [];
    for (let i = from; i < to; i++) {
      if (i < header.length) lines.push(header[i]);
      else if (i < header.length + steps) lines.push(stepLine(t, i - header.length, totalSteps));
      else lines.push(footer[i - header.length - steps]);
    }
    return {count, lines};
  }
  function logTail(srv, t, now) {
    const {count} = logLines(srv, t, now, 0, 0);
    return logLines(srv, t, now, Math.max(0, count - 12), count).lines.join('\n');
  }

  // ── views returned by the API ────────────────────────────────────
  function publicTask(srv, t, now, withTail) {
    const out = {};
    for (const [k, v] of Object.entries(t)) if (!k.startsWith('_')) out[k] = v;
    if (withTail && t._t0 != null) out.log_tail = logTail(srv, t, now);
    return out;
  }
  function watchPidsView(srv, now) {
    return srv.watch_pids.map(wp => {
      const ext = MACHINES[srv.id].external.find(e => e.pid === wp.pid);
      const task = srv.tasks.find(t => t.pid === wp.pid && t.status === 'running');
      return {pid: wp.pid, alive: !!(ext || task), cmd: ext ? ext.cmd : task ? task.command : '', note: wp.note || ''};
    });
  }
  function stateView(srv, now) {
    const c = srv.config;
    const gpus = gpuIndexes(srv).map(g => gpuReading(srv, g, now));
    const free = gpus.some(g => g.mem_used < c.mem_threshold_mib);
    return {
      agent_version: AGENT_VERSION, display_name: c.display_hostname || srv.name,
      gpu_available: free, gpu_status: free ? 'available' : 'busy', gpus, hostname: srv.name,
      monitor_running: true, protocol_version: PROTOCOL_VERSION,
      release_command_check_interval: c.release_command_check_interval,
      release_command_confirm_times: c.release_command_confirm_times,
      release_command_enabled: c.release_command_enabled,
      release_command_gpu_settings: c.release_command_gpu_settings,
      release_command_gpus: c.release_command_gpus,
      release_command_launcher: c.release_command_launcher,
      release_command_mem_threshold_mib: c.release_command_mem_threshold_mib,
      release_command_notify_enabled: c.release_command_notify_enabled,
      release_command_tmux_enabled: c.release_command_launcher === 'tmux',
      release_commands: srv.tasks.map(t => publicTask(srv, t, now, true)),
      running: true, sample_age_seconds: round1((now % 5000) / 1000), sample_interval_seconds: 5.0,
      sample_stale: false, sampled_at: fmt(now - now % 5000), server_id: c.node_id, timestamp: fmt(now - now % 5000),
      tmux_status: {installed: true, path: '/usr/bin/tmux', version: 'tmux 3.4'},
      watch_pids: watchPidsView(srv, now),
      zellij_status: {installed: false, path: '', version: ''},
    };
  }
  function configView(srv, now) {
    const out = clone(srv.config);
    out.release_commands = srv.tasks.map(t => publicTask(srv, t, now, false));
    out.watch_pids = srv.watch_pids.map(wp => ({pid: wp.pid, note: wp.note}));
    out.tmux_status = {installed: true, path: '/usr/bin/tmux', version: 'tmux 3.4'};
    out.zellij_status = {installed: false, path: '', version: ''};
    delete out.llm_api_key;
    delete out.agent_stream_enabled;
    delete out.agent_tmux_enabled;
    delete out.agent_tmux_allow_sudo;
    if (srv.id === 'local') out.controller_servers = SERVER_ORDER.filter(id => id !== 'local' && !db.servers[id].deleted);
    return out;
  }
  function sysinfoView(srv, now) {
    const m = MACHINES[srv.id];
    const ram = ramPct(srv, now);
    let used = 0, total = 0;
    const disks = m.disks.map(d => {
      used += d.used_gb; total += d.total_gb;
      return {...d, pct: round1(d.used_gb / d.total_gb * 100)};
    });
    return {
      cpu_pct: round1(cpuPct(srv, now)), cpu_count_logical: m.cpu_logical,
      ram_used_mib: Math.round(m.ram_mib * ram / 100), ram_total_mib: m.ram_mib, ram_pct: round1(ram),
      disk_used_gb: round1(used), disk_total_gb: round1(total), disk_pct: total ? round1(used / total * 100) : 0, disks,
    };
  }
  function processRows(srv, now) {
    const m = MACHINES[srv.id];
    const rows = [];
    for (const e of m.external) {
      rows.push({pid: e.pid, name: 'python', user: e.user, cmd: e.cmd, rss_mib: 23800, cpu_pct: 100 + smooth(e.pid, now, 8000) * 12});
    }
    for (const t of srv.tasks.filter(x => x.status === 'running')) {
      const name = t.command.split(/\s+/)[0].split('/').pop();
      rows.push({pid: t.pid, name, user: 'user', cmd: t.command, rss_mib: 6000 + (t._mem % 9000),
        cpu_pct: (t._kind === 'sleep' ? 0.1 : 96) + smooth(t.pid, now, 8000) * 10});
      if (t._kind === 'train') {
        for (let w = 0; w < 2; w++) rows.push({pid: t.pid + 1 + w, name, user: 'user', cmd: t.command + ' (dataloader worker)',
          rss_mib: 2100 + w * 150, cpu_pct: 38 + smooth(t.pid + w, now, 6000) * 9});
      }
    }
    const daemons = [
      {pid: 1408, name: 'dockerd', user: 'root', cmd: '/usr/bin/dockerd -H fd://', rss_mib: 182, base: 1.2},
      {pid: 2210, name: 'python3', user: 'user', cmd: 'python3 -m vioran.monitor', rss_mib: 96, base: 0.8},
      {pid: 2214, name: 'python3', user: 'user', cmd: 'python3 webui.py', rss_mib: 118, base: 0.5},
      {pid: 911, name: 'sshd', user: 'root', cmd: 'sshd: /usr/sbin/sshd -D', rss_mib: 9, base: 0.1},
      {pid: 3377, name: 'tensorboard', user: 'user', cmd: 'tensorboard --logdir runs --port 6006', rss_mib: 640, base: 2.4},
      {pid: 1290, name: 'nvidia-persiste', user: 'root', cmd: '/usr/bin/nvidia-persistenced --user nvidia-persistenced', rss_mib: 4, base: 0.0},
    ];
    for (const d of daemons) rows.push({pid: d.pid, name: d.name, user: d.user, cmd: d.cmd, rss_mib: d.rss_mib,
      cpu_pct: Math.max(0, d.base + smooth(d.pid, now, 7000) * d.base * 0.6)});
    // like the real ranking: all cores together count as 100 %
    return rows.map(r => ({...r, cpu_pct: round1(r.cpu_pct / m.cpu_logical), mem_pct: round1(r.rss_mib / m.ram_mib * 100)}));
  }
  function cpuView(srv, now) {
    const m = MACHINES[srv.id];
    const pct = cpuPct(srv, now);
    const per = Array.from({length: m.cpu_logical}, (_, i) =>
      round1(clamp(pct + smooth(i * 13 + 1, now, 6000) * 30 + (i < 4 ? 30 : 0), 0, 100)));
    const top = processRows(srv, now).sort((a, b) => b.cpu_pct - a.cpu_pct).slice(0, 8);
    return {
      cpu_pct: round1(pct), cpu_count_logical: m.cpu_logical, cpu_count_physical: m.cpu_physical, cpu_per_core: per,
      cpu_times_percent: {user: round1(pct * 0.82), system: round1(pct * 0.15), idle: round1(100 - pct), iowait: round1(pct * 0.03)},
      cpu_freq_mhz: {current: round1(m.cpu_mhz * (0.82 + smooth(9, now, 5000) * 0.08)), min: 800.0, max: m.cpu_mhz * 1.0},
      load_avg: [round1(pct * m.cpu_logical / 100 * 1.02), round1(pct * m.cpu_logical / 100 * 0.97), round1(pct * m.cpu_logical / 100 * 0.93)],
      top_cpu_processes: top,
    };
  }
  function memoryView(srv, now) {
    const m = MACHINES[srv.id];
    const ram = ramPct(srv, now);
    const used = Math.round(m.ram_mib * ram / 100);
    const cached = Math.round((m.ram_mib - used) * 0.55);
    return {
      ram_used_mib: used, ram_total_mib: m.ram_mib, ram_available_mib: m.ram_mib - used, ram_free_mib: m.ram_mib - used - cached,
      ram_cached_mib: cached, ram_buffers_mib: Math.round(cached * 0.04), ram_shared_mib: 2140, ram_pct: round1(ram),
      swap_used_mib: m.swap_mib ? 312 : 0, swap_total_mib: m.swap_mib, swap_pct: m.swap_mib ? round1(312 / m.swap_mib * 100) : 0,
      top_memory_processes: processRows(srv, now).sort((a, b) => b.rss_mib - a.rss_mib).slice(0, 8),
    };
  }
  function gpuProcessesView(srv, g, now) {
    const r = gpuReading(srv, g, now);
    const procs = [];
    for (const e of externalOn(srv, g, now)) {
      procs.push({pid: e.pid, type: 'C', mem_mib: Math.round(e.mem), user: e.user,
        start_time: lstart(srv.seededAt - e.since_h * 3600 * 1000), cmd: e.cmd});
    }
    for (const t of tasksOn(srv, g, now)) {
      procs.push({pid: t.pid, type: 'C', mem_mib: Math.round(t._mem), user: 'user', start_time: lstart(t._t0), cmd: t.command});
    }
    return {gpu_index: g, gpu_name: r.name, mem_used: r.mem_used, mem_total: r.mem_total, util_pct: r.util_pct, temp_c: r.temp_c, processes: procs};
  }
  const HISTORY = {'30m': [30 * 60, 30], '6h': [6 * 3600, 60], '24h': [24 * 3600, 240], '7d': [7 * 24 * 3600, 1680]};
  function historyView(srv, range, now) {
    const [span, step] = HISTORY[range];
    const points = [];
    const end = Math.floor(now / 1000 / step) * step;
    for (let ts = end - span + step; ts <= end; ts += step) {
      const t = ts * 1000;
      const gpus = {};
      for (const g of gpuIndexes(srv)) {
        const r = gpuReading(srv, g, t);
        gpus[String(g)] = {util: round1(r.util_pct), mem_pct: round1(r.mem_used / r.mem_total * 100), temp: round1(r.temp_c)};
      }
      points.push({t: ts, cpu: round1(cpuPct(srv, t)), ram: round1(ramPct(srv, t)), gpus});
    }
    return {range, step_seconds: step, points};
  }
  function serverEntry(id, now) {
    const srv = db.servers[id];
    const m = MACHINES[id];
    const base = {server_id: id, node_id: m.node_id, name: srv.name, url: m.url, enabled: srv.enabled, local: !!m.local};
    if (m.offline || !srv.enabled) {
      return {...base, online: false, last_seen_at: isoLocal(srv.seededAt - 3 * 3600 * 1000 - 17 * 60 * 1000),
        last_checked_at: isoLocal(now - now % 5000), latency_ms: null,
        connection_error: srv.enabled ? '无法连接 Agent：连接超时' : '服务器已禁用', partial_error: '', compatible: true, stale: true,
        agent_version: AGENT_VERSION, protocol_version: PROTOCOL_VERSION, sampled_at: '', state: null};
    }
    const state = stateView(srv, now);
    state.sysinfo = sysinfoView(srv, now);
    return {...base, online: true, last_seen_at: isoLocal(now - now % 5000), last_checked_at: isoLocal(now - now % 5000),
      latency_ms: m.local ? 0 : 18 + Math.round(smooth(id.length, now, 9000) * 6), connection_error: '', partial_error: '',
      compatible: true, stale: false, agent_version: AGENT_VERSION, protocol_version: PROTOCOL_VERSION,
      sampled_at: state.sampled_at, state};
  }

  // ── responses ────────────────────────────────────────────────────
  const jsonResponse = (body, status = 200, headers = {}) =>
    new Response(JSON.stringify(body), {status, headers: {'Content-Type': 'application/json', ...headers}});
  const ok = (message, extra = {}) => jsonResponse({ok: true, runtime_applied: true, message, ...extra});
  const fail = (error, status = 400) => jsonResponse({error}, status);
  const delay = ms => new Promise(done => setTimeout(done, ms));

  async function readBody(init) {
    const body = init && init.body;
    if (body == null) return {};
    if (typeof body === 'string') { try { return JSON.parse(body); } catch (e) { return {}; } }
    if (body instanceof Blob) { try { return JSON.parse(await body.text()); } catch (e) { return {}; } }
    return {};
  }

  // Routes for one machine (what /api/... returns on that server).
  async function serverApi(srv, method, path, query, init, now) {
    const body = method === 'GET' ? {} : await readBody(init);
    const find = id => srv.tasks.find(t => t.id === String(id || '').trim());
    const save = () => { saveDb(); };
    let m;

    if (method === 'GET' && path === 'state') return jsonResponse(stateView(srv, now));
    if (method === 'GET' && path === 'config') return jsonResponse(configView(srv, now));
    if (method === 'GET' && path === 'sysinfo') return jsonResponse(sysinfoView(srv, now));
    if (method === 'GET' && path === 'sysinfo/cpu') return jsonResponse(cpuView(srv, now));
    if (method === 'GET' && path === 'sysinfo/memory') return jsonResponse(memoryView(srv, now));
    if (method === 'GET' && path === 'health/details') {
      return jsonResponse({checked_at: fmt(now), healthy: true, ok: true, problems: []});
    }
    if (method === 'GET' && path === 'metrics/history') {
      const range = query.get('range') || '30m';
      if (!HISTORY[range]) return jsonResponse({error: 'invalid range', allowed: Object.keys(HISTORY)}, 400);
      return jsonResponse(historyView(srv, range, now));
    }
    if (method === 'GET' && (m = /^gpu\/(\d+)\/processes$/.exec(path))) {
      const g = Number(m[1]);
      if (g >= MACHINES[srv.id].gpu_count) return fail(`GPU ${g} not found`, 404);
      return jsonResponse(gpuProcessesView(srv, g, now));
    }
    if (method === 'GET' && path === 'log') {
      const limit = Number(query.get('limit') || 200), offset = Number(query.get('offset') || 0);
      return jsonResponse(srv.events.slice(offset, offset + limit).map(e => {
        const out = {...e}; delete out._ts; return out;
      }));
    }
    if (method === 'POST' && path === 'log/clear') {
      const n = srv.events.length; srv.events = []; save();
      return jsonResponse({ok: true, removed_count: n});
    }
    if (method === 'GET' && path === 'log/archives') return jsonResponse([]);
    if (path.startsWith('log/archives/')) return fail('not found', 404);

    if (method === 'GET' && path === 'autostart') {
      return jsonResponse({enabled: srv.autostart !== false, linger: true, message: '', supported: true,
        target: srv.id === 'local' ? 'vioran-controller.target' : 'vioran-agent.target', user: 'user'});
    }
    if (method === 'POST' && path === 'autostart') {
      if (typeof body.enabled !== 'boolean') return fail('invalid enabled');
      srv.autostart = body.enabled; save();
      return jsonResponse({enabled: body.enabled, linger: true, supported: true, user: 'user',
        target: srv.id === 'local' ? 'vioran-controller.target' : 'vioran-agent.target',
        message: body.enabled ? '已开启开机自启，服务器开机后会自动启动' : '已关闭开机自启；当前正在运行的服务不受影响'});
    }
    if (method === 'POST' && path === 'notify/test') {
      const ch = channelFields(srv);
      if (!ch.channel) return fail('未配置任何推送渠道，请先在设置页填写');
      pushEvent(srv, {type: 'info', title: `[${srv.name}] vioran 测试通知`,
        content: `## vioran 测试通知\n\n- 机器: \`${srv.name}\`\n- 时间: \`${fmt(now)}\`\n\n（演示模式：通知没有真正发出）`}, now);
      save();
      return jsonResponse({ok: true, message: '测试通知已发送（共 1 个渠道）（演示模式下不会真正推送）'});
    }

    // watched PIDs
    if (method === 'POST' && path === 'pids/add') {
      const pid = body.pid;
      if (!Number.isInteger(pid) || pid <= 0) return fail('invalid pid');
      const note = String(body.note || '').trim();
      const existing = srv.watch_pids.find(w => w.pid === pid);
      if (existing) existing.note = note; else srv.watch_pids.push({pid, note});
      save();
      return ok('PID 已加入监控列表');
    }
    if (method === 'POST' && path === 'pids/remove') {
      const pid = body.pid;
      if (!Number.isInteger(pid) || pid <= 0) return fail('invalid pid');
      srv.watch_pids = srv.watch_pids.filter(w => w.pid !== pid); save();
      return ok('PID 已从监控列表移除');
    }
    if (method === 'POST' && path === 'pids/clear-dead') {
      const view = watchPidsView(srv, now);
      const dead = view.filter(w => !w.alive).map(w => w.pid);
      if (!dead.length) return jsonResponse({ok: true, runtime_applied: true, removed_count: 0, message: '没有可移除的已消失 PID'});
      srv.watch_pids = srv.watch_pids.filter(w => !dead.includes(w.pid)); save();
      return ok(`已移除 ${dead.length} 个已消失的 PID`, {removed_count: dead.length});
    }

    // the task queue
    if (method === 'POST' && path === 'release-commands/add') {
      const command = String(body.command || '').trim();
      if (!command) return fail('command must be non-empty');
      if (command.length > 4000) return fail('command is too long (max 4000 chars)');
      const gpus = Array.isArray(body.target_gpus) ? body.target_gpus.map(Number).filter(g => Number.isInteger(g) && g >= 0) : [];
      const bad = gpus.find(g => g >= MACHINES[srv.id].gpu_count);
      if (bad != null) return fail(`GPU ${bad} 不存在`);
      const t = newTask(srv, {command, note: String(body.note || '').trim().slice(0, 200), target_gpus: [...new Set(gpus)].sort((a, b) => a - b), created: now});
      srv.tasks.push(t); save();
      return ok('任务已加入队列', {command: publicTask(srv, t, now, false)});
    }
    if (method === 'GET' && (m = /^release-commands\/([^/]+)\/log$/.exec(path))) {
      const t = find(decodeURIComponent(m[1]));
      if (!t || t._t0 == null) return fail('not found', 404);
      const running = t.status === 'running';
      const {count} = logLines(srv, t, now, 0, 0);
      if (query.get('download')) {
        const text = logLines(srv, t, now, Math.max(0, count - 20000), count).lines.join('\n') + '\n';
        return new Response(text, {status: 200, headers: {'Content-Type': 'text/plain',
          'Content-Disposition': `attachment; filename="${t.id}.log"`}});
      }
      let offset = Number(query.get('offset'));
      if (!Number.isFinite(offset)) offset = -1;
      let start, truncated = false;
      if (offset < 0 || offset > count) {
        start = Math.max(0, count - LOG_CHUNK_LINES); truncated = start > 0;
      } else {
        start = offset;
        if (count - start > LOG_CHUNK_LINES) { start = count - LOG_CHUNK_LINES; truncated = true; }
      }
      const {lines} = logLines(srv, t, now, start, count);
      return jsonResponse({offset: count, size: count, text: lines.length ? lines.join('\n') + '\n' : '', truncated_head: truncated, running});
    }
    if (method === 'POST' && path === 'release-commands/remove') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      if (t.status === 'running') return fail('任务正在运行，不能从队列移除', 409);
      srv.tasks = srv.tasks.filter(x => x !== t); save();
      return ok('任务已移除');
    }
    if (method === 'POST' && path === 'release-commands/clear') {
      const scope = String(body.scope || 'finished');
      if (!['finished', 'pending', 'all'].includes(scope)) return fail('invalid scope');
      const drop = scope === 'finished' ? t => ['success', 'failed'].includes(t.status)
        : scope === 'pending' ? t => t.status === 'pending' : t => t.status !== 'running';
      const before = srv.tasks.length;
      srv.tasks = srv.tasks.filter(t => !drop(t)); save();
      const n = before - srv.tasks.length;
      return ok(`已清理 ${n} 条任务`, {removed_count: n});
    }
    if (method === 'POST' && path === 'release-commands/requeue') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      if (t.status === 'running') return fail('任务正在运行，不能重新排队', 409);
      const p = profileFor(t.command);
      Object.assign(t, {status: 'pending', paused: false, start_now: false, start_now_gpu: null, start_now_error: '',
        started_at: '', finished_at: '', pid: null, pgid: null, exit_code: null, exit_code_file: '', trigger_gpu: null,
        trigger_mem_mib: null, pid_start_time: '', cancelled: false, assigned_gpus: [],
        _t0: null, _t1: null, _created: now, _dur: Math.round(p.dur), _ok: p.ok, _kind: p.kind});
      save();
      return ok('任务已重新排队');
    }
    if (method === 'POST' && path === 'release-commands/cancel') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      if (t.status !== 'running') return fail('只有运行中的任务可以终止', 409);
      finishFields(t, now, false, true);
      pushEvent(srv, taskEndEvent(srv, t), now);
      save();
      return ok('任务已终止');
    }
    if (method === 'POST' && path === 'release-commands/pause') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      if (t.status !== 'pending') return fail('只有待执行任务可以暂停或恢复', 409);
      if (body.paused != null && typeof body.paused !== 'boolean') return fail('paused must be boolean');
      t.paused = body.paused == null ? !t.paused : body.paused;
      if (t.paused) { t.start_now = false; t.start_now_gpu = null; }
      else t._created = Math.max(t._created, now - START_DELAY_MS + 3000);
      save();
      return ok(`任务已${t.paused ? '暂停' : '恢复'}`, {paused: t.paused});
    }
    if (method === 'POST' && path === 'release-commands/start-now') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      if (t.status !== 'pending') return fail('只有待执行任务可以立即开始', 409);
      let gpus;
      const requested = body.gpu === '' || body.gpu == null ? null : Number(body.gpu);
      if (t.target_gpus.length) gpus = t.target_gpus.slice();
      else if (requested != null && Number.isInteger(requested)) gpus = [requested];
      else return fail('未指定目标 GPU，无法立即开始', 400);
      for (const g of gpus) {
        if (srv.tasks.some(x => x.status === 'running' && x.assigned_gpus.includes(g))) {
          return fail(`GPU ${g} 上已有任务正在运行，无法立即开始`, 409);
        }
        const used = gpuReading(srv, g, now).mem_used;
        const threshold = thresholdFor(srv, g);
        if (used >= threshold) return fail(`GPU ${g} 当前显存 ${used} MiB，未低于阈值 ${threshold} MiB，无法立即开始`, 409);
      }
      if (requested != null && gpus.includes(requested)) gpus = [requested, ...gpus.filter(g => g !== requested)];
      startFields(srv, t, now, gpus.slice().sort((a, b) => a - b));
      t.trigger_gpu = gpus[0];
      pushEvent(srv, taskStartEvent(srv, t), now);
      save();
      return jsonResponse({ok: true, applied: true, launch_gpus: t.assigned_gpus,
        message: `已确认 ${t.assigned_gpus.map(g => 'GPU ' + g).join(', ')} 空闲，任务正在立即启动`});
    }
    if (method === 'POST' && path === 'release-commands/edit') {
      const t = find(body.id);
      if (!t) return fail('command not found', 404);
      const command = String(body.command || '').trim();
      if (!command) return fail('command must be non-empty');
      if (t.status !== 'pending' || t.paused !== true) return fail('只有已暂停的待执行任务可以编辑', 409);
      t.command = command;
      t.note = String(body.note || '').trim().slice(0, 200);
      const p = profileFor(command);
      Object.assign(t, {_dur: Math.round(p.dur), _mem: Math.round(p.mem), _util: Math.round(p.util), _ok: p.ok, _kind: p.kind});
      save();
      return ok('任务已更新', {command: publicTask(srv, t, now, false)});
    }
    if (method === 'POST' && path === 'release-commands/reorder') {
      const source = find(body.source_id), target = find(body.target_id);
      if (!source || !target) return fail('command not found', 404);
      if (source.status === 'running') return fail('运行中的任务不能调整顺序', 409);
      if (source !== target) {
        const rest = srv.tasks.filter(x => x !== source);
        let i = rest.indexOf(target);
        if (body.position === 'after') i += 1;
        rest.splice(i, 0, source);
        srv.tasks = rest;
        save();
      }
      return ok('任务顺序已更新');
    }

    // settings
    if (method === 'POST' && path === 'settings') {
      if ('new_password' in body || 'current_password' in body) return fail('演示模式下不能修改密码', 403);
      const c = srv.config;
      const changed = [];
      for (const [k, v] of Object.entries(body)) {
        if (k.startsWith('_') || ['node_id', 'node_role'].includes(k)) continue;
        if (JSON.stringify(c[k]) !== JSON.stringify(v)) changed.push(k);
        c[k] = clone(v);
      }
      if ('display_hostname' in body && body.display_hostname) srv.name = String(body.display_hostname);
      if ('release_command_launcher' in body) c.release_command_tmux_enabled = body.release_command_launcher === 'tmux';
      save();
      return ok('设置已保存并通知监控脚本重载');
    }
    if (method === 'GET' && path === 'settings/export') {
      const c = srv.config;
      const payload = {format: 'vioran-settings', version: 1, exported_at: fmt(now), hostname: srv.name,
        warning: '此文件包含通知密钥，请妥善保管（演示数据）', settings: {}, agent: {}};
      for (const k of Object.keys(c)) {
        if (/^(llm_|agent_)/.test(k)) payload.agent[k] = c[k];
        else if (!['node_id', 'node_role', 'env_channel_summary', 'controller_servers'].includes(k)) payload.settings[k] = c[k];
      }
      return new Response(JSON.stringify(payload, null, 2), {status: 200, headers: {'Content-Type': 'application/octet-stream',
        'Content-Disposition': `attachment; filename="vioran-settings-${srv.name}-${fmt(now).slice(0, 10).replace(/-/g, '')}.json"`}});
    }
    if (method === 'POST' && path === 'settings/import') return fail('演示模式下不支持导入设置文件');

    // the AI assistant
    if (method === 'GET' && path === 'agent/config') {
      const c = srv.config;
      return jsonResponse({agent_enabled: c.agent_enabled, agent_stream_enabled: c.agent_stream_enabled,
        agent_tmux_allow_sudo: c.agent_tmux_allow_sudo, agent_tmux_enabled: c.agent_tmux_enabled,
        llm_api_key: c.llm_api_key ? 'sk-d…demo' : '', llm_base_url: c.llm_base_url, llm_max_iterations: c.llm_max_iterations,
        llm_model: c.llm_model, llm_request_timeout: c.llm_request_timeout, llm_temperature: c.llm_temperature});
    }
    if (method === 'POST' && path === 'agent/config') {
      const c = srv.config;
      for (const k of ['agent_enabled', 'agent_stream_enabled', 'agent_tmux_enabled', 'agent_tmux_allow_sudo', 'llm_base_url',
        'llm_model', 'llm_max_iterations', 'llm_request_timeout', 'llm_temperature']) if (k in body) c[k] = body[k];
      if (body.llm_api_key && !String(body.llm_api_key).includes('…')) c.llm_api_key = 'sk-demo-••••••••';
      save();
      return jsonResponse({ok: true});
    }
    if (method === 'POST' && (path === 'agent/chat' || path === 'agent/chat/stream')) {
      const plan = agentPlan(srv, String(body.message || ''), now);
      db.agentSessions[String(body.session_id || 'default')] = {server: srv.id, actions: plan.pending_actions};
      save();
      if (path === 'agent/chat') {
        await delay(700);
        return jsonResponse({ok: true, reply: plan.reply, tool_trace: plan.tool_trace, pending_actions: plan.pending_actions});
      }
      return streamResponse(plan, init && init.signal);
    }
    if (method === 'POST' && path === 'agent/confirm') {
      const session = db.agentSessions[String(body.session_id || 'default')];
      const approved = Array.isArray(body.approved) ? body.approved : [];
      const executed = [];
      for (const action of (session && session.actions) || []) {
        if (!approved.includes(action.id)) continue;
        executed.push(await executeAgentAction(srv, action, now));
      }
      if (session) session.actions = [];
      save();
      return jsonResponse({ok: true, executed});
    }
    if (method === 'DELETE' && path.startsWith('agent/session/')) return jsonResponse({ok: true});

    return fail('演示模式下没有这个接口', 404);
  }

  // ── the canned AI assistant ──────────────────────────────────────
  function agentPlan(srv, message, now) {
    const state = stateView(srv, now);
    const trace = [];
    const call = (name, args, summary) => trace.push({type: 'tool_call', name, args, ok: true, summary});
    const msg = message.trim();
    const running = srv.tasks.filter(t => t.status === 'running');
    const pending = srv.tasks.filter(t => t.status === 'pending');
    const gpuLine = g => `| GPU ${g.index} | ${g.util_pct}% | ${(g.mem_used / 1024).toFixed(1)} / ${(g.mem_total / 1024).toFixed(0)} GB | ${g.temp_c}°C |`;
    let reply, actions = [];

    if (/清理|清除|删除.*(完成|结束)|finished/i.test(msg)) {
      const done = srv.tasks.filter(t => ['success', 'failed'].includes(t.status));
      call('get_release_commands', {}, `共 ${srv.tasks.length} 条任务，其中已结束 ${done.length} 条`);
      if (!done.length) {
        reply = '队列里没有已结束的任务，不需要清理。';
      } else {
        actions = [{id: 'act_' + randHex(8), action: 'clear_release_commands', scope: 'finished', risk: 'normal'}];
        reply = `队列里有 **${done.length}** 条已结束的任务（${done.map(t => t.note || t.id).join('、')}）。\n\n我准备把它们清理掉，运行中和排队中的任务不受影响。请在下方确认。`;
      }
    } else if (/(添加|新增|加一个|排队|提交).*(任务|评测|训练)|add/i.test(msg)) {
      const gpuMatch = /(?:GPU|卡)\s*(\d+)/i.exec(msg);
      const g = gpuMatch ? Number(gpuMatch[1]) : null;
      const target = g != null && g < MACHINES[srv.id].gpu_count ? [g] : [];
      const command = 'python eval.py --suite ceval --ckpt runs/qwen2-7b-lora';
      call('get_gpu_status', {}, `${state.gpus.length} 张显卡，${state.gpus.filter(x => x.mem_used < 5120).length} 张空闲`);
      actions = [{id: 'act_' + randHex(8), action: 'add_release_command', command, target_gpus: target, note: 'C-Eval 评测（AI 添加）', risk: 'normal'}];
      reply = `好的，我会把下面这个评测任务加入队列${target.length ? `，指定在 GPU ${target[0]} 上运行` : '，哪张卡先空出来就用哪张'}：\n\n\`\`\`\n${command}\n\`\`\`\n\n确认后它会排在队尾，等显卡空闲后自动开始。`;
    } else if (/磁盘|硬盘|df|disk|tmux|终端|命令|执行|sudo/i.test(msg)) {
      call('tmux_list_panes', {}, '找到 1 个窗格：vioran-ai:0.0');
      actions = [{id: 'act_' + randHex(8), action: 'tmux_run_command', command: 'sudo du -sh /data/* | sort -rh | head -5',
        target: 'vioran-ai:0.0', risk: 'high', needs_sudo: true, risk_reason: '需要 sudo 权限'}];
      reply = '要查看具体是哪些目录占了空间，需要在服务器终端里用 sudo 执行一条命令（/data 下有其他用户的目录）。\n\n这是**高危操作**，需要你点两次「确认执行」。演示模式下不会真的执行，会返回一段示例输出。';
    } else if (/空闲|哪张|可用|free|idle/i.test(msg)) {
      call('get_gpu_status', {}, `读取了 ${state.gpus.length} 张显卡的状态`);
      const free = state.gpus.filter(g => g.mem_used < srv.config.mem_threshold_mib);
      reply = free.length
        ? `目前 **${free.map(g => 'GPU ' + g.index).join('、')}** 是空闲的（显存低于 ${srv.config.mem_threshold_mib} MiB）。\n\n| 显卡 | 利用率 | 显存 | 温度 |\n|---|---|---|---|\n${state.gpus.map(gpuLine).join('\n')}\n\n要我往空闲的卡上排一个任务吗？可以说「在 GPU ${free[0].index} 上添加一个评测任务」。`
        : `现在 ${state.gpus.length} 张卡都在忙，没有空闲的。\n\n| 显卡 | 利用率 | 显存 | 温度 |\n|---|---|---|---|\n${state.gpus.map(gpuLine).join('\n')}\n\n排队中的 ${pending.length} 个任务会在显卡空出来后自动开始。`;
    } else if (/队列|任务|进度|queue|task/i.test(msg)) {
      call('get_release_commands', {}, `运行中 ${running.length} 个，排队 ${pending.length} 个`);
      const rows = srv.tasks.map(t => `| ${t.note || t.id} | ${({pending: t.paused ? '已暂停' : '排队中', running: '运行中', success: '成功', failed: t.cancelled ? '已终止' : '失败'})[t.status]} | ${t.assigned_gpus.length ? t.assigned_gpus.join(',') : (t.target_gpus.join(',') || '任意')} |`);
      reply = `当前队列共 ${srv.tasks.length} 个任务：\n\n| 任务 | 状态 | GPU |\n|---|---|---|\n${rows.join('\n')}\n\n${running.length ? `正在运行的「${running[0].note || running[0].id}」已经跑了 ${Math.round((now - running[0]._t0) / 60000)} 分钟。` : ''}`;
    } else {
      call('get_gpu_status', {}, `读取了 ${state.gpus.length} 张显卡的状态`);
      call('get_system_info', {}, 'CPU、内存、磁盘');
      const si = sysinfoView(srv, now);
      reply = `**${srv.name}** 的整体情况：\n\n| 显卡 | 利用率 | 显存 | 温度 |\n|---|---|---|---|\n${state.gpus.map(gpuLine).join('\n')}\n\n- CPU ${si.cpu_pct}%，内存 ${si.ram_pct}%\n- 队列：运行中 ${running.length} 个，排队 ${pending.length} 个\n\n这是演示版，回答是预先写好的模板。可以试试问我：\n- 「哪张卡空闲？」\n- 「看看任务队列」\n- 「在 GPU 3 上添加一个评测任务」\n- 「清理已完成的任务」\n- 「查一下磁盘被谁占满了」（会演示高危命令的二次确认）`;
    }
    return {reply, tool_trace: trace, pending_actions: actions};
  }

  async function executeAgentAction(srv, action, now) {
    if (action.action === 'clear_release_commands') {
      const before = srv.tasks.length;
      srv.tasks = srv.tasks.filter(t => !['success', 'failed'].includes(t.status));
      return {ok: true, action: action.action, message: `已清理 ${before - srv.tasks.length} 条任务`};
    }
    if (action.action === 'add_release_command') {
      const t = newTask(srv, {command: action.command, note: action.note, target_gpus: action.target_gpus || [], created: now});
      srv.tasks.push(t);
      return {ok: true, action: action.action, message: '任务已加入队列'};
    }
    if (action.action === 'tmux_run_command') {
      await delay(900);
      return {ok: true, action: action.action, target: action.target, exit_code: 0,
        output: '$ ' + action.command + '\n3.1T\t/data/datasets\n2.4T\t/data/checkpoints\n1.2T\t/data/alice\n640G\t/data/hf_cache\n212G\t/data/bob\n\n（演示输出，没有真正执行）'};
    }
    return {ok: false, action: action.action, error: '演示模式下不支持这个操作'};
  }

  function streamResponse(plan, signal) {
    const encoder = new TextEncoder();
    const send = (controller, event) => controller.enqueue(encoder.encode('data: ' + JSON.stringify(event) + '\n\n'));
    const stream = new ReadableStream({
      async start(controller) {
        try {
          await delay(450);
          for (const step of plan.tool_trace) {
            if (signal && signal.aborted) throw new DOMException('aborted', 'AbortError');
            send(controller, step);
            await delay(380);
          }
          const text = plan.reply;
          for (let i = 0; i < text.length;) {
            if (signal && signal.aborted) throw new DOMException('aborted', 'AbortError');
            const n = 2 + Math.floor(Math.random() * 5);
            send(controller, {type: 'text_delta', delta: text.slice(i, i + n)});
            i += n;
            await delay(22);
          }
          send(controller, {type: 'done', reply: plan.reply, tool_trace: plan.tool_trace, pending_actions: plan.pending_actions});
          controller.close();
        } catch (e) {
          controller.error(e);
        }
      },
    });
    return new Response(stream, {status: 200, headers: {'Content-Type': 'text/event-stream'}});
  }

  // ── controller-level routes and dispatch ─────────────────────────
  async function handle(method, url, init) {
    const now = tickAll();
    const path = url.pathname.replace(/^.*?\/api\//, '');
    const query = url.searchParams;
    let m;

    if (method === 'POST' && path === 'auth/login') {
      const body = await readBody(init);
      await delay(120);
      if (String(body.password || '') !== DEMO_PASSWORD) return fail('密码错误', 401);
      db.authed = true; saveDb();
      return jsonResponse({ok: true});
    }
    if (method === 'POST' && path === 'auth/logout') {
      db.authed = false; saveDb();
      return jsonResponse({ok: true});
    }
    if (!db.authed) return fail('unauthorized', 401);

    const local = db.servers.local;
    if (path === 'servers' && method === 'GET') {
      return jsonResponse(SERVER_ORDER.filter(id => !db.servers[id].deleted).map(id => serverEntry(id, now)));
    }
    if (path === 'servers' && method === 'POST') return fail('演示模式下不能添加服务器');
    if (path === 'servers/refresh' && method === 'POST') {
      return jsonResponse(SERVER_ORDER.filter(id => !db.servers[id].deleted).map(id => serverEntry(id, now)));
    }
    if (path === 'enrollments' && method === 'GET') return jsonResponse([]);
    if (path.startsWith('enrollments')) return fail('演示模式下不能添加服务器');
    if ((m = /^servers\/([^/]+)$/.exec(path))) {
      const id = decodeURIComponent(m[1]);
      const srv = db.servers[id];
      if (!srv || srv.deleted) return fail('服务器不存在', 404);
      if (method === 'PUT') {
        const body = await readBody(init);
        if (body.name != null) {
          const name = String(body.name).trim();
          if (!name) return fail('名称不能为空');
          srv.name = name;
        }
        if (typeof body.enabled === 'boolean' && !MACHINES[id].local) srv.enabled = body.enabled;
        saveDb();
        return jsonResponse({ok: true, server: {server_id: id, name: srv.name, url: MACHINES[id].url, enabled: srv.enabled, local: !!MACHINES[id].local}});
      }
      if (method === 'DELETE') {
        if (MACHINES[id].local) return fail('不能删除本机');
        srv.deleted = true; saveDb();
        return jsonResponse({ok: true});
      }
    }
    if ((m = /^servers\/([^/]+)\/test$/.exec(path)) && method === 'POST') {
      const id = decodeURIComponent(m[1]);
      const srv = db.servers[id];
      if (!srv || srv.deleted) return fail('服务器不存在', 404);
      await delay(300);
      if (MACHINES[id].offline || !srv.enabled) return fail('无法连接 Agent：连接超时', 504);
      return jsonResponse({ok: true, server_id: MACHINES[id].node_id, display_name: srv.name, node_role: MACHINES[id].local ? 'controller' : 'agent',
        agent_version: AGENT_VERSION, protocol_version: PROTOCOL_VERSION, compatible: true, latency_ms: MACHINES[id].local ? 0 : 19});
    }
    if ((m = /^servers\/([^/]+)\/(.+)$/.exec(path))) {
      const id = decodeURIComponent(m[1]);
      const srv = db.servers[id];
      if (!srv || srv.deleted) return fail('服务器不存在', 404);
      if (MACHINES[id].offline || !srv.enabled) {
        await delay(250);
        return fail(srv.enabled ? '无法连接 Agent：连接超时' : '服务器已禁用', 504);
      }
      const res = await serverApi(srv, method, m[2], query, init, now);
      if (m[2] === 'config' && res.ok) {
        const payload = await res.json();
        payload.controller_server_id = id;
        payload.controller_server_name = srv.name;
        payload.notification_secrets_redacted = true;
        delete payload.bark_configs; delete payload.serverchan_keys; delete payload.webhook_configs; delete payload.sendkey;
        return jsonResponse(payload);
      }
      return res;
    }
    return serverApi(local, method, path, query, init, now);
  }

  const realFetch = window.fetch.bind(window);
  window.fetch = async function demoFetch(input, init = {}) {
    const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    const url = new URL(raw, location.href);
    if (url.origin !== location.origin || !/\/api\//.test(url.pathname)) return realFetch(input, init);
    const method = String(init.method || (input instanceof Request ? input.method : 'GET')).toUpperCase();
    if (init.signal && init.signal.aborted) throw new DOMException('aborted', 'AbortError');
    await delay(40 + Math.random() * 80);
    try {
      return await handle(method, url, init);
    } catch (e) {
      if (e && e.name === 'AbortError') throw e;
      console.error('[vioran demo]', e);
      return fail('演示后台出错：' + (e && e.message || e), 500);
    }
  };

  window.vioranDemo = {db: () => db, reset: window.vioranDemoReset, password: DEMO_PASSWORD};
})();
