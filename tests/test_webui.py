import gzip
import json
import os
import shutil
import signal
import subprocess
import sys
from datetime import datetime, timedelta
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
from vioran.webui import create_app
from vioran.event_store import record_notification_event
from vioran.storage import load_config_file, save_config_file


SIGNAL_SENT = {'sent': True, 'method': 'test', 'pids': [123]}


def _load_config(root):
    return load_config_file(str(root / 'config.json'))


def _save_config(root, cfg):
    save_config_file(str(root / 'config.json'), cfg)


@pytest.fixture
def tmp_config(tmp_path):
    from werkzeug.security import generate_password_hash
    cfg = {
        'password_hash': generate_password_hash('default'),
        'sendkey': 'SCTtest',
        'check_interval': 120,
        'mem_threshold_mib': 5120,
        'confirm_times': 3,
        'log_max_size_mb': 10,
        'log_archive_keep': 5,
        'gpu_mem_monitor_enabled': True,
        'main_pid_monitor_enabled': True,
        'gpus': [],
        'watch_pids': [],
        'webui_host': '0.0.0.0',
        'webui_port': 6777,
    }
    _save_config(tmp_path, cfg)
    (tmp_path / 'runtime').mkdir()
    shutil.copyfile(
        os.path.join(os.path.dirname(__file__), '..', 'vioran', 'webui.html'),
        tmp_path / 'webui.html',
    )
    shutil.copytree(
        os.path.join(os.path.dirname(__file__), '..', 'vendor'),
        tmp_path / 'vendor',
    )
    return tmp_path


@pytest.fixture
def app(tmp_config):
    a = create_app(script_dir=str(tmp_config), start_background=False)
    a.config['TESTING'] = True
    a.config['SECRET_KEY'] = 'test-secret-key'
    return a


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def auth_client(client, tmp_config):
    from werkzeug.security import generate_password_hash
    cfg = _load_config(tmp_config)
    cfg['password_hash'] = generate_password_hash('pass')
    _save_config(tmp_config, cfg)
    client.post('/api/auth/login', json={'password': 'pass'},
                content_type='application/json')
    return client


# ── Auth tests ──────────────────────────────────────────

def test_unauthenticated_state_returns_401(client):
    assert client.get('/api/state').status_code == 401


def test_login_wrong_password(client):
    r = client.post('/api/auth/login', json={'password': 'bad'},
                    content_type='application/json')
    assert r.status_code == 401


def test_login_correct_password(auth_client):
    r = auth_client.get('/api/state')
    assert r.status_code == 200


def test_logout_clears_session(auth_client):
    auth_client.post('/api/auth/logout')
    assert auth_client.get('/api/state').status_code == 401


def test_index_contains_project_links(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'https://github.com/ecouus/vioran' in text
    assert 'aria-label="打开 GitHub 项目仓库"' in text
    assert '.app-footer { position: fixed;' not in text
    assert 'viewBox="0 0 24 24"' in text
    assert '官方文档' not in text


def test_index_contains_gpu_detail_quick_pid_monitor(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert '添加监控' in text
    assert 'isPidWatched(p.pid)' in text
    assert 'addGpuProcessPid(p)' in text
    assert '/api/pids/add' in text


def test_index_contains_v1_ui_theme_controls(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'data-theme="light"' in text
    assert '--gradient-mem' in text
    assert "localStorage.getItem('vioran.theme')" in text
    # Light/dark is switched only by the pull cord; the Glass surface is gone.
    assert 'id="cord"' in text
    assert 'vioranVm.setUiTheme(next)' in text
    assert 'data-glass' not in text
    assert 'setUiSurface' not in text


def test_index_uses_core_brand_only(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'Vioran' in text
    assert 'brand-core' in text
    assert 'BRAND_OPTIONS' not in text
    assert "localStorage.getItem('vioran.brand')" not in text
    assert "setBrandStyle" not in text


def test_index_uses_single_panel_login(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    # One centred panel: no fake status console, Chinese copy throughout.
    # the classic card is the alternative to the split page (设置 → 账户 → 登录页样式)
    assert '<div class="login-wrap" v-else :class="{\'is-leaving\': loginLeaving}">' in text
    for gone in ('login-console', '$ vioran status', 'Secure Shell', 'access token', '>Login<'):
        assert gone not in text
    assert '<form class="login-card"' in text and '@submit.prevent="doLogin"' in text
    assert 'autocomplete="current-password"' in text and 'autocomplete="username"' in text
    assert 'class="login-eye"' in text
    assert ':disabled="loginBusy"' in text
    # motion: a door reader scans and unlocks, the button text decodes, the tagline types itself
    assert "class=\"login-lock\" :class=\"['is-' + loginStage, {'is-shake': loginShake}]\"" in text
    assert "{scan: '验证中', ok: '已解锁'}[this.loginStage] || '登录'" in text
    assert '<decode-text :value="loginBtnText"></decode-text>' in text
    assert '<type-line class="login-tagline" :phrases="loginPhrases"></type-line>' in text
    assert "['suoyou', '所有']" in text and "['beijiezhu', '被接住']" in text
    assert "html.app-unlock body::after" in text and "this.loginLeaving = true" in text
    assert 'read-along' not in text and 'roll-word' not in text
    # the keyhole's draw-in fade must not keep it showing behind the check
    assert '.login-lock.is-ok .lk-key { animation: none; opacity: 0; }' in text
    assert 'grid-template-columns: minmax(0, 1fr); place-items: start center' in text
    assert 'failLogin(message, clear = true)' in text
    # behind it a faint wall of racks; the lamp hangs over the card and lights it
    assert 'class="login-room" aria-hidden="true"' in text and 'const LOGIN_RACKS' in text
    # the lamp stays in its top-right corner and lights the room from there
    assert 'html:has(.login-wrap) .lamp' not in text
    assert 'at calc(100% - 54px) 24px, rgba(255, 214, 130, calc(.3 * var(--glow-on)))' in text


def test_index_defaults_to_split_login_with_classic_fallback(client):
    text = client.get('/').get_data(as_text=True)
    # the split page is the default; the classic card stays one setting away, per browser
    assert '<template v-if="!isLoggedIn">' in text
    assert ('<div class="split-login" v-if="loginStyle !== \'classic\'" '
            ':class="{\'is-leaving\': loginLeaving, \'kb-open\': loginKeyboard}">') in text
    # on a phone the keyboard would push the orb off the screen: the rack wall shrinks instead
    assert "const touchPhone = matchMedia('(max-width: 860px) and (pointer: coarse)');" in text
    assert '.split-login.kb-open { grid-template-rows: 140px 1fr; }' in text
    assert 'if (!this.loginPwdFocused) this.loginKeyboard = false;' in text
    assert "const LOGIN_STYLE_KEY = 'vioran.loginStyle';" in text
    assert "localStorage.getItem(LOGIN_STYLE_KEY) === 'classic' ? 'classic' : 'split'" in text
    assert "@click=\"setLoginStyle('split')\">新版</button>" in text
    assert "@click=\"setLoginStyle('classic')\">经典</button>" in text
    # both pages share the same login flow
    assert text.count('@submit.prevent="doLogin"') == 2
    assert text.count('id="loginPwd" ref="loginPwd"') == 2
    # the orb: shuts its eyes while the password is typed, peeks when it is shown, reacts to the answer
    assert '<login-orb :mood="loginOrbMood" :racks="loginRacks"></login-orb>' in text
    assert "if (this.loginPwdFocused) return this.loginShowPwd ? 'peek' : 'cover';" in text
    assert '<morph-button :mode="loginBtnMode"></morph-button>' in text
    assert "return {scan: 'load', ok: 'done'}[this.loginStage] || 'idle';" in text
    assert ".component('login-orb', LoginOrb).component('morph-button', MorphButton).component('fade-line', FadeLine)" in text
    # no autofocus on the split page: the orb should be seen looking around before it shuts its eyes
    assert "if (this.loginStyle === 'classic') this.$nextTick(() => this.$refs.loginPwd?.focus());" in text
    split = text[text.index('<div class="split-login"'):text.index('<div class="login-wrap" v-else')]
    assert 'autofocus' not in split


def test_index_uses_local_vendor_assets(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'https://unpkg.com/' not in text
    assert 'https://cdn.jsdelivr.net/' not in text
    for filename in ('vue.global.prod.js', 'marked.min.js', 'purify.min.js'):
        assert f'src="/vendor/{filename}"' in text
        asset = client.get(f'/vendor/{filename}')
        assert asset.status_code == 200
        assert asset.mimetype in ('text/javascript', 'application/javascript')
        assert asset.headers['Cache-Control'].endswith('max-age=31536000')


def test_vendor_route_rejects_unknown_files(client):
    assert client.get('/vendor/unknown.js').status_code == 404


@pytest.mark.parametrize('path', ['/', '/vendor/vue.global.prod.js'])
def test_page_and_vendor_assets_are_gzipped_when_accepted(client, path):
    plain = client.get(path)
    assert plain.status_code == 200
    assert 'Content-Encoding' not in plain.headers
    assert 'Accept-Encoding' in plain.headers['Vary']

    packed = client.get(path, headers={'Accept-Encoding': 'gzip, deflate, br'})
    assert packed.status_code == 200
    assert packed.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in packed.headers['Vary']
    assert 'Accept-Ranges' not in packed.headers
    body = packed.get_data()
    assert int(packed.headers['Content-Length']) == len(body)
    assert len(body) * 2 < len(plain.get_data())
    assert gzip.decompress(body) == plain.get_data()

    # A gzip body carries a weak ETag; revalidating with it still gets a 304.
    etag = packed.headers['ETag']
    assert etag.startswith('W/') and etag[2:] == plain.headers['ETag']
    again = client.get(path, headers={'Accept-Encoding': 'gzip', 'If-None-Match': etag})
    assert again.status_code == 304
    assert again.get_data() == b''


def test_gzip_cache_refreshes_when_file_changes(tmp_path):
    from vioran import webui

    target = tmp_path / 'page.html'
    target.write_text('<p>old</p>' * 300)
    first = webui._gzipped_file(str(target))
    target.write_text('<p>new</p>' * 400)
    second = webui._gzipped_file(str(target))
    assert gzip.decompress(first) == b'<p>old</p>' * 300
    assert gzip.decompress(second) == b'<p>new</p>' * 400
    assert webui._gzipped_file(str(target)) is second


def test_top_processes_ranks_then_details_only_the_winners(monkeypatch):
    from types import SimpleNamespace
    import psutil
    from vioran import webui

    detailed = []

    class FakeProc:
        def __init__(self, pid, rss_mib):
            self.pid = pid
            self.info = {'memory_info': SimpleNamespace(rss=rss_mib * 1024 * 1024)}

        def as_dict(self, attrs):
            detailed.append(self.pid)
            if self.pid == 3:
                raise psutil.NoSuchProcess(self.pid)
            return {
                'pid': self.pid, 'name': f'p{self.pid}', 'username': 'u',
                'cmdline': ['run', str(self.pid)],
                'memory_info': self.info['memory_info'], 'memory_percent': 1.0,
            }

    class FakeSampler:
        def __init__(self):
            self.asked = []

        def percents(self, procs, cpu_count):
            procs = list(procs)
            self.asked.append([p.pid for p in procs])
            # current usage falls as the pid grows; pid 20 has no reading yet
            return {p.pid: float(100 - p.pid) for p in procs if p.pid != 20}

    procs = [FakeProc(pid, rss_mib=pid * 10) for pid in range(1, 21)]
    monkeypatch.setattr(psutil, 'process_iter', lambda attrs=None: iter(procs))

    sampler = FakeSampler()
    by_memory = webui._top_processes('memory', cpu_count=1, limit=3, sampler=sampler)
    assert [r['pid'] for r in by_memory] == [20, 19, 18]
    assert detailed == [20, 19, 18]
    # Only the winners are sampled, and a process without a reading shows 0 %.
    assert sampler.asked == [[20, 19, 18]]
    assert [r['cpu_pct'] for r in by_memory] == [0.0, 81.0, 82.0]

    detailed.clear()
    by_cpu = webui._top_processes('cpu', cpu_count=1, limit=3, sampler=sampler)
    # pid 3 vanished between ranking and reading details: the next one fills in
    assert [r['pid'] for r in by_cpu] == [1, 2, 4]
    assert detailed == [1, 2, 3, 4]
    assert by_cpu[0] == {
        'pid': 1, 'name': 'p1', 'user': 'u', 'cmd': 'run 1',
        'cpu_pct': 99.0, 'rss_mib': 10, 'mem_pct': 1.0,
    }


class _FakeCpuProc:
    """Stands in for psutil.Process.  CPU seconds grow at ``rate`` per second of
    the fake clock, so ``rate=2`` on 4 cores is 50 % usage."""

    def __init__(self, pid, create_time, rate, clock):
        self.pid, self._create, self.rate, self._clock = pid, create_time, rate, clock
        self._seconds, self._at = 0.0, clock['now']

    def oneshot(self):
        import contextlib
        return contextlib.nullcontext()

    def cpu_times(self):
        from types import SimpleNamespace
        self._seconds += self.rate * (self._clock['now'] - self._at)
        self._at = self._clock['now']
        return SimpleNamespace(user=self._seconds, system=0.0)

    def create_time(self):
        return self._create


def _fake_clock(monkeypatch):
    from vioran import webui

    clock = {'now': 100.0, 'slept': 0.0}

    def sleep(seconds):
        clock['now'] += seconds
        clock['slept'] += seconds

    monkeypatch.setattr(webui.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(webui.time, 'sleep', sleep)
    return clock


def test_cpu_sampler_reports_current_usage_between_readings(monkeypatch):
    from vioran import webui

    clock = _fake_clock(monkeypatch)
    busy = _FakeCpuProc(1, 10.0, rate=2.0, clock=clock)
    idle = _FakeCpuProc(2, 10.0, rate=0.0, clock=clock)
    sampler = webui._CpuUsageSampler()

    # First sight: read twice, PRIME_SECONDS apart.
    assert sampler.percents([busy, idle], cpu_count=4) == {1: 50.0, 2: 0.0}
    assert clock['slept'] == sampler.PRIME_SECONDS

    # Next poll uses the reading kept from last time, with no extra wait, and
    # reflects only what happened since then: busy calmed down, idle woke up.
    busy.rate, idle.rate = 0.4, 4.0
    clock['now'] += 5.0
    assert sampler.percents([busy, idle], cpu_count=4) == {1: 10.0, 2: 100.0}
    assert clock['slept'] == sampler.PRIME_SECONDS


def test_cpu_sampler_does_not_reuse_a_recycled_pid(monkeypatch):
    from vioran import webui

    clock = _fake_clock(monkeypatch)
    sampler = webui._CpuUsageSampler()
    old = _FakeCpuProc(7, 10.0, rate=1.0, clock=clock)
    assert sampler.percents([old], cpu_count=1) == {7: 100.0}

    # Same pid, different process: it gets its own two readings.
    clock['now'] += 5.0
    new = _FakeCpuProc(7, 50.0, rate=0.25, clock=clock)
    slept_before = clock['slept']
    assert sampler.percents([new], cpu_count=1) == {7: 25.0}
    assert clock['slept'] == slept_before + sampler.PRIME_SECONDS

def test_index_contains_system_gauges(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'v-for="g in systemGauges"' in text
    # A big figure that fills with a moving wave to its level, plus a bar.
    assert 'class="sysinfo-meter-v liquid"' in text
    assert 'class="liq-fill" aria-hidden="true"' in text
    assert '@property --liq' in text and 'animation: liq-wave' in text
    assert 'meterLevel(pct)' in text
    # GPU utilisation and memory figures fill the same way.
    assert '<div class="dash-stat-v liquid" :style="{\'--liq\': gpuMemPct(gpu) / 100}">' in text
    assert text.count('class="dash-stat-v liquid"') == 2
    assert 'class="sysinfo-gauge"' not in text and 'gaugeDash' not in text
    assert "label: '内存'" in text and "label: '磁盘'" in text
    assert 'v-for="g in diskGroups"' in text
    assert "Number(d.pct) >= 90" in text
    assert 'class="sysinfo-gauge-warn"' in text
    assert 'class="sysinfo-more"' in text


def test_index_contains_responsive_agent_chat(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    # On a controller the assistant works on one server, so it only shows inside one.
    assert 'v-show="agentEnabled && (!controllerMode || inServerContext)" class="agent-floating"' in text
    assert 'id="agentChatPanel"' in text
    assert 'aria-controls="agentChatPanel"' in text
    assert 'v-for="t in visibleTabs"' in text
    assert "this.isMobileAgent && this.agentEnabled" in text
    assert "tabs.push({id:'agent', label:'Agent'})" in text
    assert 'v-show="!isMobileAgent" ref="agentLauncher"' in text
    assert '.agent-floating { position: static;' in text
    assert '.agent-launcher { display: none !important; }' in text
    assert 'agentPanelVisible' in text
    assert 'agentChatOpen' in text
    assert 'agentUnread' in text
    assert 'agentMessages.length === 0' in text
    assert '你可以向我提问' in text
    tabs_block = text.split('tabs: [', 1)[1].split('],', 1)[0]
    assert "id:'agent'" not in tabs_block
    assert 'id="paneAgent"' not in text


def test_index_contains_cpu_and_memory_detail_views(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert "showCpuDetail()" in text
    assert "showMemoryDetail()" in text
    assert "gpuView === 'cpu'" in text
    assert "gpuView === 'memory'" in text
    assert 'CPU 占用进程排行' in text
    assert '内存占用进程排行' in text


def test_index_contains_gpu_detail_task_queue_and_tmux_controls(client):
    r = client.get('/')
    text = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'settings-nav' in text
    assert 'settingsSections' in text
    assert "{id:'release', label:'任务队列'}" not in text
    assert "gpuDetailTab === 'tasks'" in text
    assert "gpuDetailTab === 'taskSettings'" in text
    assert 'tmuxStatus.installed' in text
    assert 'zellijStatus.installed' in text
    assert 'cfgReleaseCommandLauncher' in text
    assert "setCurrentGpuReleaseLauncher('zellij')" in text
    assert 'cmd.tmux_session' in text
    assert 'cmd-attach-chip' in text
    assert 'tmux 连接指令（单击复制）' not in text
    assert 'copyReleaseCommandAttach' in text
    assert 'toggleReleaseCommandPaused' in text
    assert 'dropReleaseCommand' in text
    assert 'cfgReleaseCommandTmuxEnabled' in text
    assert 'cfgReleaseCommandGpus' in text
    assert 'cfgReleaseCommandThreshold' in text
    assert 'cfgReleaseCommandInterval' in text
    assert 'cfgReleaseCommandConfirm' in text
    assert 'cfgReleaseCommandNotify' in text
    assert 'newReleaseCommandGpus' not in text
    assert 'const target_gpus = [Number(this.currentGpuIndex)]' in text
    assert 'GPU {{ currentGpuIndex }} 独立任务配置' in text
    assert 'currentGpuReleasePreset.notify_enabled' in text
    assert 'saveMonitorSettings' in text
    assert 'saveReleaseSettings' in text
    assert 'saveNotifySettings' in text


# ── State / Config ──────────────────────────────────────

def test_state_no_file(auth_client):
    data = auth_client.get('/api/state').get_json()
    assert data['monitor_running'] is False
    assert data['gpus'] == []
    assert data['sample_age_seconds'] is None
    assert data['sample_stale'] is True


def test_state_release_commands_keep_log_tail_for_auto_refresh(auth_client, tmp_config):
    log_path = tmp_config / 'runtime' / 'command_logs' / 'vioran_test.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text('task output\n', encoding='utf-8')
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [{
        'id': 'vioran_test',
        'command': 'cd ~/project && ls -al',
        'status': 'success',
        'log_file': str(log_path),
    }]
    _save_config(tmp_config, cfg)

    data = auth_client.get('/api/state').get_json()

    assert data['release_commands'][0]['log_tail'] == 'task output'


def test_state_uses_config_release_status_instead_of_stale_runtime_snapshot(auth_client, tmp_config):
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [{
        'id': 'task_1', 'command': 'python train.py', 'status': 'running', 'pid': 123,
    }]
    _save_config(tmp_config, cfg)
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps({
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'release_commands': [{
            'id': 'task_1', 'command': 'python train.py', 'status': 'pending', 'pid': None,
        }],
    }))

    command = auth_client.get('/api/state').get_json()['release_commands'][0]

    assert command['status'] == 'running'
    assert command['pid'] == 123


def test_state_reports_tmux_status(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._terminal_status_cache', {})
    monkeypatch.setattr(
        'vioran.webui.shutil.which',
        lambda cmd: {'tmux': '/usr/bin/tmux', 'zellij': '/usr/bin/zellij'}.get(cmd),
    )
    monkeypatch.setattr(
        'vioran.webui.subprocess.run',
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout='tmux 3.4\n' if args[0][0].endswith('tmux') else 'zellij 0.44.1\n', stderr=''
        ),
    )

    data = auth_client.get('/api/state').get_json()

    assert data['tmux_status']['installed'] is True
    assert data['tmux_status']['path'] == '/usr/bin/tmux'
    assert data['tmux_status']['version'] == 'tmux 3.4'
    assert data['zellij_status']['installed'] is True
    assert data['zellij_status']['path'] == '/usr/bin/zellij'
    assert data['zellij_status']['version'] == 'zellij 0.44.1'


def test_state_no_file_includes_configured_watch_pids(auth_client, tmp_config):
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 12345, 'note': 'train job'}]
    _save_config(tmp_config, cfg)
    data = auth_client.get('/api/state').get_json()
    assert data['watch_pids'] == [{
        'pid': 12345,
        'alive': False,
        'cmd': '',
        'note': 'train job',
    }]


def test_state_with_recent_file(auth_client, tmp_config):
    state = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'running': True,
        'gpus': [{'index': 0, 'mem_used': 8000, 'mem_total': 10240,
                  'name': 'A100', 'top_pid': 1234, 'top_cmd': 'python train.py'}],
        'watch_pids': [],
    }
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps(state))
    data = auth_client.get('/api/state').get_json()
    assert data['monitor_running'] is True
    assert data['gpus'][0]['mem_used'] == 8000
    assert data['sampled_at'] == state['timestamp']
    assert 0 <= data['sample_age_seconds'] < 5
    assert data['sample_stale'] is False


def test_state_marks_old_gpu_snapshot_stale(auth_client, tmp_config):
    timestamp = (datetime.now() - timedelta(seconds=20)).strftime('%Y-%m-%d %H:%M:%S')
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps({
        'timestamp': timestamp,
        'gpus': [{'index': 0, 'mem_used': 1, 'mem_total': 10}],
        'watch_pids': [],
    }))

    data = auth_client.get('/api/state').get_json()

    assert data['sample_age_seconds'] >= 19
    assert data['sample_stale'] is True
    assert data['monitor_running'] is False


def test_state_staleness_uses_monitor_sample_interval(auth_client, tmp_config):
    timestamp = (datetime.now() - timedelta(seconds=20)).strftime('%Y-%m-%d %H:%M:%S')
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps({
        'timestamp': timestamp,
        'sample_interval_seconds': 10,
        'gpus': [],
        'watch_pids': [],
    }))

    data = auth_client.get('/api/state').get_json()

    assert data['sample_interval_seconds'] == 10
    assert data['sample_stale'] is False
    assert data['monitor_running'] is True


def test_state_prefers_config_watch_pids_over_stale_runtime(auth_client, tmp_config):
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 12345, 'note': 'train job'}]
    _save_config(tmp_config, cfg)
    state = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'running': True,
        'gpus': [],
        'watch_pids': [
            {'pid': 12345, 'alive': True, 'cmd': 'python train.py', 'note': ''},
            {'pid': 99999, 'alive': True, 'cmd': 'python stale.py', 'note': 'stale job'},
        ],
    }
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps(state))
    data = auth_client.get('/api/state').get_json()
    assert data['watch_pids'] == [{
        'pid': 12345,
        'alive': True,
        'cmd': 'python train.py',
        'note': 'train job',
    }]


def test_state_includes_new_configured_watch_pid_before_runtime_updates(auth_client, tmp_config):
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 12345, 'note': 'new job'}]
    _save_config(tmp_config, cfg)
    state = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'running': True,
        'gpus': [],
        'watch_pids': [],
    }
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps(state))
    data = auth_client.get('/api/state').get_json()
    assert data['watch_pids'] == [{
        'pid': 12345,
        'alive': False,
        'cmd': '',
        'note': 'new job',
    }]


def test_config_hides_password_hash(auth_client):
    data = auth_client.get('/api/config').get_json()
    assert 'password_hash' not in data
    assert 'check_interval' in data
    assert 'gpus' in data
    assert 'webui_port' in data


def test_config_reports_env_channel_summary(auth_client, monkeypatch):
    monkeypatch.setenv('SERVERCHAN_KEYS', 'SCTenv1,SCTenv2')
    monkeypatch.setenv('BARK_CONFIGS', 'https://api.day.app|env-key')
    data = auth_client.get('/api/config').get_json()
    assert data['env_channel_summary']['env_active'] is True
    assert data['env_channel_summary']['env_serverchan_count'] == 2
    assert data['env_channel_summary']['env_bark_count'] == 1
    assert data['env_channel_summary']['env_channel_details'] == [
        {'channel': 'serverchan', 'label': 'Server Chan · SCT···nv1'},
        {'channel': 'serverchan', 'label': 'Server Chan · SCT···nv2'},
        {'channel': 'bark', 'label': 'Bark · api.day.app · ***key'},
    ]


def test_config_reports_tmux_status(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._terminal_status_cache', {})
    monkeypatch.setattr(
        'vioran.webui.shutil.which',
        lambda cmd: {'tmux': '/usr/bin/tmux', 'zellij': '/usr/bin/zellij'}.get(cmd),
    )
    monkeypatch.setattr(
        'vioran.webui.subprocess.run',
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 0, stdout='tmux 3.4\n' if args[0][0].endswith('tmux') else 'zellij 0.44.1\n', stderr=''
        ),
    )

    data = auth_client.get('/api/config').get_json()

    assert data['tmux_status']['installed'] is True
    assert data['tmux_status']['path'] == '/usr/bin/tmux'
    assert data['tmux_status']['version'] == 'tmux 3.4'
    assert data['zellij_status']['installed'] is True
    assert data['zellij_status']['path'] == '/usr/bin/zellij'
    assert data['zellij_status']['version'] == 'zellij 0.44.1'


def test_sysinfo_reports_lightweight_overview(auth_client):
    r = auth_client.get('/api/sysinfo')
    data = r.get_json()

    assert r.status_code == 200
    assert 'cpu_pct' in data
    assert 'cpu_count_logical' in data
    assert 'ram_used_mib' in data
    assert 'ram_total_mib' in data
    assert 'disks' in data
    assert 'top_cpu_processes' not in data
    assert 'top_memory_processes' not in data
    assert 'cpu_per_core' not in data
    assert 'ram_cached_mib' not in data


def test_sysinfo_cpu_reports_detail_only(auth_client):
    r = auth_client.get('/api/sysinfo/cpu')
    data = r.get_json()

    assert r.status_code == 200
    assert 'cpu_count_physical' in data
    assert isinstance(data['cpu_per_core'], list)
    assert isinstance(data['cpu_times_percent'], dict)
    assert isinstance(data['cpu_freq_mhz'], dict)
    assert isinstance(data['load_avg'], list)
    assert isinstance(data['top_cpu_processes'], list)


def test_sysinfo_memory_reports_detail_only(auth_client):
    r = auth_client.get('/api/sysinfo/memory')
    data = r.get_json()

    assert r.status_code == 200
    assert 'ram_available_mib' in data
    assert 'ram_cached_mib' in data
    assert 'swap_total_mib' in data
    assert isinstance(data['top_memory_processes'], list)


def test_config_source_ignores_stale_env_channels(monkeypatch):
    from vioran import notifier

    monkeypatch.setenv('SERVERCHAN_KEYS', 'SCTold')
    monkeypatch.setenv('BARK_CONFIGS', 'https://api.day.app|old-key')

    cfg = {
        'notification_channels_source': 'config',
        'sendkey': '',
        'serverchan_keys': ['SCTnew'],
        'bark_configs': [{'url': 'https://api.day.app', 'key': 'new-key'}],
    }
    effective = notifier.effective_channel_config(cfg)

    assert effective['serverchan_keys'] == ['SCTnew']
    assert effective['bark_configs'] == [{'url': 'https://api.day.app', 'key': 'new-key'}]


# ── Log ─────────────────────────────────────────────────

def test_log_empty(auth_client):
    assert auth_client.get('/api/log').get_json() == []


def test_log_returns_reversed_entries(auth_client, tmp_config):
    entries = [
        {'time': '2026-04-12 14:00:00', 'type': 'warn', 'title': 'A',
         'content': 'body', 'sendkey_hint': 'SCT···abc', 'send_success': True, 'http_status': 200},
        {'time': '2026-04-12 14:01:00', 'type': 'found', 'title': 'B',
         'content': 'body', 'sendkey_hint': 'SCT···abc', 'send_success': True, 'http_status': 200},
    ]
    for entry in entries:
        record_notification_event(
            str(tmp_config), occurred_at=entry['time'], event_type=entry['type'],
            title=entry['title'], content=entry['content'], deliveries=[{
                'channel': 'serverchan', 'channel_hint': entry['sendkey_hint'],
                'send_success': entry['send_success'], 'http_status': entry['http_status'],
            }],
        )
    data = auth_client.get('/api/log').get_json()
    assert len(data) == 2
    assert data[0]['title'] == 'B'


def test_log_clear_removes_structured_events(auth_client, tmp_config):
    for title in ('A', 'B'):
        record_notification_event(
            str(tmp_config), occurred_at='now', event_type='info', title=title,
            content='', deliveries=[{'channel': 'test', 'send_success': True}],
        )

    r = auth_client.post('/api/log/clear')
    data = r.get_json()

    assert r.status_code == 200
    assert data['ok'] is True
    assert data['removed_count'] == 2
    assert auth_client.get('/api/log').get_json() == []


# ── Archives ────────────────────────────────────────────

def test_archives_empty(auth_client):
    assert auth_client.get('/api/log/archives').get_json() == []


def test_archives_lists_gz_files(auth_client, tmp_config):
    gz = tmp_config / 'runtime' / 'log_20260411_235959.json.gz'
    with gzip.open(str(gz), 'wt') as f:
        f.write('{"time":"old"}\n')
    data = auth_client.get('/api/log/archives').get_json()
    assert len(data) == 1
    assert data[0]['filename'] == 'log_20260411_235959.json.gz'


def test_archive_delete_removes_gz_file(auth_client, tmp_config):
    gz = tmp_config / 'runtime' / 'log_20260411_235959.json.gz'
    with gzip.open(str(gz), 'wt') as f:
        f.write('{"time":"old"}\n')

    r = auth_client.delete('/api/log/archives/log_20260411_235959.json.gz')

    assert r.status_code == 200
    assert r.get_json()['ok'] is True
    assert not gz.exists()
    assert auth_client.get('/api/log/archives').get_json() == []


def test_archive_delete_rejects_invalid_filename(auth_client):
    r = auth_client.delete('/api/log/archives/not-a-log.json.gz')
    assert r.status_code == 400


# ── PID add/remove ──────────────────────────────────────

def test_add_pid_writes_queue_file(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    auth_client.post('/api/pids/add', json={'pid': 12345},
                     content_type='application/json')
    assert '12345' in (tmp_config / 'runtime' / 'watch_pids.queue').read_text()


def test_add_pid_persists_to_config(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    auth_client.post('/api/pids/add', json={'pid': 12345, 'note': 'train job'},
                     content_type='application/json')
    cfg = _load_config(tmp_config)
    assert any(wp['pid'] == 12345 and wp['note'] == 'train job'
               for wp in cfg['watch_pids'])


def test_add_pid_rejects_invalid(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/pids/add', json={'pid': -1},
                         content_type='application/json')
    assert r.status_code == 400


def test_add_pid_reports_pending_when_monitor_not_running(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: {'sent': False, 'reason': 'not_running'})
    r = auth_client.post('/api/pids/add', json={'pid': 12345},
                         content_type='application/json')
    data = r.get_json()
    assert r.status_code == 202
    assert data['runtime_applied'] is False
    assert '监控脚本未运行' in data['warning']


def test_remove_pid_writes_queue_file(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    auth_client.post('/api/pids/remove', json={'pid': 99999},
                     content_type='application/json')
    assert '99999' in (tmp_config / 'runtime' / 'remove_pids.queue').read_text()


def test_remove_pid_persists_to_config(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 99999, 'note': ''}]
    _save_config(tmp_config, cfg)
    auth_client.post('/api/pids/remove', json={'pid': 99999},
                     content_type='application/json')
    cfg2 = _load_config(tmp_config)
    assert not any(wp['pid'] == 99999 for wp in cfg2['watch_pids'])


def test_clear_dead_pids_removes_only_dead_entries(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 111, 'note': 'alive'}, {'pid': 222, 'note': 'dead'}]
    _save_config(tmp_config, cfg)
    state = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'running': True,
        'gpus': [],
        'watch_pids': [
            {'pid': 111, 'alive': True, 'cmd': 'python alive.py', 'note': ''},
            {'pid': 222, 'alive': False, 'cmd': 'python dead.py', 'note': ''},
        ],
    }
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps(state))

    r = auth_client.post('/api/pids/clear-dead')
    data = r.get_json()
    cfg2 = _load_config(tmp_config)

    assert r.status_code == 200
    assert data['removed_count'] == 1
    assert [wp['pid'] for wp in cfg2['watch_pids']] == [111]
    assert (tmp_config / 'runtime' / 'remove_pids.queue').read_text() == '222\n'


def test_clear_dead_pids_noop_when_no_dead_entries(auth_client, tmp_config, monkeypatch):
    signal_called = {'value': False}

    def fake_signal(*_args):
        signal_called['value'] = True
        return SIGNAL_SENT

    monkeypatch.setattr('vioran.webui._signal_vioran', fake_signal)
    cfg = _load_config(tmp_config)
    cfg['watch_pids'] = [{'pid': 111, 'note': 'alive'}]
    _save_config(tmp_config, cfg)
    state = {
        'timestamp': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'running': True,
        'gpus': [],
        'watch_pids': [{'pid': 111, 'alive': True, 'cmd': 'python alive.py', 'note': ''}],
    }
    (tmp_config / 'runtime' / 'state.json').write_text(json.dumps(state))

    r = auth_client.post('/api/pids/clear-dead')
    data = r.get_json()

    assert r.status_code == 200
    assert data['removed_count'] == 0
    assert signal_called['value'] is False


# ── Release command queue ───────────────────────────────

def test_release_command_add_persists_to_config(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/release-commands/add', json={
        'command': 'PYTORCH_ALLOC_CONF=expandable_segments:True python train.py',
        'note': 'train job',
    }, content_type='application/json')
    cfg = _load_config(tmp_config)

    assert r.status_code == 200
    assert len(cfg['release_commands']) == 1
    assert cfg['release_commands'][0]['status'] == 'pending'
    assert cfg['release_commands'][0]['note'] == 'train job'


def test_release_command_add_persists_target_gpus(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/release-commands/add', json={
        'command': 'python train_gpu1.py',
        'note': 'gpu 1 train job',
        'target_gpus': [1],
    }, content_type='application/json')
    cfg = _load_config(tmp_config)

    assert r.status_code == 200
    assert cfg['release_commands'][0]['target_gpus'] == [1]


def test_release_command_add_rejects_empty_command(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/release-commands/add', json={'command': '   '},
                         content_type='application/json')
    assert r.status_code == 400


def test_release_command_remove_rejects_running(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [{
        'id': 'cmd_running',
        'command': 'python train.py',
        'status': 'running',
        'pid': 12345,
    }]
    _save_config(tmp_config, cfg)

    r = auth_client.post('/api/release-commands/remove', json={'id': 'cmd_running'},
                         content_type='application/json')

    assert r.status_code == 409


def test_release_command_requeue_resets_status(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [{
        'id': 'cmd_failed',
        'command': 'python train.py',
        'status': 'failed',
        'started_at': '2026-04-12 10:00:00',
        'finished_at': '2026-04-12 10:01:00',
        'pid': 12345,
        'pgid': 12345,
        'exit_code': 1,
        'trigger_gpu': 0,
        'trigger_mem_mib': 0,
    }]
    _save_config(tmp_config, cfg)

    r = auth_client.post('/api/release-commands/requeue', json={'id': 'cmd_failed'},
                         content_type='application/json')
    cfg2 = _load_config(tmp_config)
    item = cfg2['release_commands'][0]

    assert r.status_code == 200
    assert item['status'] == 'pending'
    assert item['pid'] is None
    assert item['pgid'] is None
    assert item['exit_code'] is None
    assert item['trigger_gpu'] is None


def test_release_command_pause_and_resume(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [
        {'id': 'cmd_first', 'command': 'python first.py', 'status': 'pending'},
    ]
    _save_config(tmp_config, cfg)

    paused = auth_client.post('/api/release-commands/pause', json={
        'id': 'cmd_first', 'paused': True,
    }, content_type='application/json')
    assert paused.status_code == 200
    assert _load_config(tmp_config)['release_commands'][0]['paused'] is True

    resumed = auth_client.post('/api/release-commands/pause', json={
        'id': 'cmd_first', 'paused': False,
    }, content_type='application/json')
    assert resumed.status_code == 200
    assert _load_config(tmp_config)['release_commands'][0]['paused'] is False


def test_release_command_edit_requires_paused_pending_task(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [
        {'id': 'cmd_first', 'command': 'python first.py', 'note': 'old', 'status': 'pending', 'paused': False},
    ]
    _save_config(tmp_config, cfg)

    rejected = auth_client.post('/api/release-commands/edit', json={
        'id': 'cmd_first', 'command': 'python updated.py', 'note': 'new',
    }, content_type='application/json')
    assert rejected.status_code == 409

    paused = auth_client.post('/api/release-commands/pause', json={
        'id': 'cmd_first', 'paused': True,
    }, content_type='application/json')
    assert paused.status_code == 200

    edited = auth_client.post('/api/release-commands/edit', json={
        'id': 'cmd_first', 'command': 'python updated.py', 'note': 'new',
    }, content_type='application/json')
    item = _load_config(tmp_config)['release_commands'][0]
    assert edited.status_code == 200
    assert item['command'] == 'python updated.py'
    assert item['note'] == 'new'
    assert item['paused'] is True


def test_release_command_edit_rejects_malformed_input(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [
        {'id': 'cmd_first', 'command': 'python first.py', 'status': 'pending', 'paused': True},
    ]
    _save_config(tmp_config, cfg)

    for payload in (
        [],
        {'id': 'cmd_first', 'command': None},
        {'id': 'cmd_first', 'command': 'python updated.py', 'note': None},
    ):
        response = auth_client.post('/api/release-commands/edit', json=payload,
                                    content_type='application/json')
        assert response.status_code == 400


def test_release_command_reorder_persists_queue_order(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [
        {'id': 'cmd_first', 'command': 'python first.py', 'status': 'pending'},
        {'id': 'cmd_second', 'command': 'python second.py', 'status': 'pending'},
        {'id': 'cmd_third', 'command': 'python third.py', 'status': 'pending'},
    ]
    _save_config(tmp_config, cfg)

    response = auth_client.post('/api/release-commands/reorder', json={
        'source_id': 'cmd_third', 'target_id': 'cmd_first', 'position': 'before',
    }, content_type='application/json')

    assert response.status_code == 200
    saved = _load_config(tmp_config)['release_commands']
    assert [item['id'] for item in saved] == ['cmd_third', 'cmd_first', 'cmd_second']


def test_release_command_clear_finished(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [
        {'id': 'cmd_pending', 'command': 'python pending.py', 'status': 'pending'},
        {'id': 'cmd_success', 'command': 'python done.py', 'status': 'success'},
        {'id': 'cmd_failed', 'command': 'python failed.py', 'status': 'failed'},
    ]
    _save_config(tmp_config, cfg)

    r = auth_client.post('/api/release-commands/clear', json={'scope': 'finished'},
                         content_type='application/json')
    cfg2 = _load_config(tmp_config)

    assert r.status_code == 200
    assert r.get_json()['removed_count'] == 2
    assert [item['id'] for item in cfg2['release_commands']] == ['cmd_pending']


# ── Settings ────────────────────────────────────────────

def test_save_settings_updates_config(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    auth_client.post('/api/settings', json={
        'mem_threshold_mib': 8192, 'check_interval': 10,
        'confirm_times': 3, 'log_max_size_mb': 5, 'log_archive_keep': 2,
        'gpu_mem_monitor_enabled': False, 'main_pid_monitor_enabled': False,
        'release_command_enabled': False,
        'release_command_notify_enabled': False,
        'release_command_tmux_enabled': True,
        'release_command_gpus': [0],
        'release_command_mem_threshold_mib': 512,
        'release_command_check_interval': 120,
        'release_command_confirm_times': 3,
        'release_command_gpu_settings': {
            '0': {'mem_threshold_mib': 256, 'check_interval': 30, 'confirm_times': 1},
        },
    }, content_type='application/json')
    cfg = _load_config(tmp_config)
    assert cfg['mem_threshold_mib'] == 8192
    assert cfg['check_interval'] == 10
    assert cfg['gpu_mem_monitor_enabled'] is False
    assert cfg['main_pid_monitor_enabled'] is False
    assert cfg['release_command_enabled'] is False
    assert cfg['release_command_notify_enabled'] is False
    assert cfg['release_command_launcher'] == 'tmux'
    assert cfg['release_command_tmux_enabled'] is True
    assert cfg['release_command_gpus'] == [0]
    assert cfg['release_command_mem_threshold_mib'] == 512
    assert cfg['release_command_check_interval'] == 120
    assert cfg['release_command_confirm_times'] == 3
    assert cfg['release_command_gpu_settings'] == {
        '0': {'mem_threshold_mib': 256, 'check_interval': 30, 'confirm_times': 1},
    }


def test_save_settings_updates_release_command_launcher_zellij(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={
        'release_command_launcher': 'zellij',
        'release_command_tmux_enabled': False,
    }, content_type='application/json')
    assert r.status_code == 200
    cfg = _load_config(tmp_config)
    assert cfg['release_command_launcher'] == 'zellij'
    assert cfg['release_command_tmux_enabled'] is False


def test_save_settings_updates_gpus(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    auth_client.post('/api/settings', json={'gpus': [0, 1]},
                     content_type='application/json')
    cfg = _load_config(tmp_config)
    assert cfg['gpus'] == [0, 1]


def test_save_settings_log_only_does_not_signal_monitor(auth_client, tmp_config, monkeypatch):
    signal_called = {'value': False}

    def fake_signal(*_args):
        signal_called['value'] = True
        return SIGNAL_SENT

    monkeypatch.setattr('vioran.webui._signal_vioran', fake_signal)
    r = auth_client.post('/api/settings', json={'log_max_size_mb': 5, 'log_archive_keep': 2},
                         content_type='application/json')
    cfg = _load_config(tmp_config)

    assert r.status_code == 200
    assert cfg['log_max_size_mb'] == 5
    assert cfg['log_archive_keep'] == 2
    assert signal_called['value'] is False


def test_save_settings_serverchan_keys_clear_legacy_sendkey(auth_client, tmp_config, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={'serverchan_keys': ['SCTnew']},
                         content_type='application/json')
    cfg = _load_config(tmp_config)

    assert r.status_code == 200
    assert cfg['serverchan_keys'] == ['SCTnew']
    assert cfg['sendkey'] == ''
    assert cfg['notification_channels_source'] == 'config'


def test_save_settings_marks_config_source_so_runtime_env_no_longer_overrides(
        auth_client, tmp_config, monkeypatch):
    from vioran import notifier

    monkeypatch.setenv('SERVERCHAN_KEYS', 'SCTold')
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)

    r = auth_client.post('/api/settings', json={'serverchan_keys': ['SCTnew']},
                         content_type='application/json')
    cfg = _load_config(tmp_config)
    effective = notifier.effective_channel_config(cfg, environ={'SERVERCHAN_KEYS': 'SCTold'})

    assert r.status_code == 200
    assert effective['serverchan_keys'] == ['SCTnew']


def test_save_settings_rejects_invalid_gpus(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={'gpus': [-1]},
                         content_type='application/json')
    assert r.status_code == 400


def test_save_settings_rejects_bool_numeric_values(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={'check_interval': True},
                         content_type='application/json')
    assert r.status_code == 400


def test_save_settings_rejects_invalid_main_pid_monitor_toggle(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings', json={'main_pid_monitor_enabled': 'no'},
                         content_type='application/json')
    assert r.status_code == 400


def test_settings_does_not_overwrite_concurrent_task_status(auth_client, tmp_config, monkeypatch):
    from vioran import storage
    from vioran import webui

    cfg = _load_config(tmp_config)
    cfg['release_commands'] = [{
        'id': 'task_1', 'command': 'python train.py', 'status': 'pending',
    }]
    _save_config(tmp_config, cfg)
    real_mutate = storage.mutate_config_file

    def monitor_wins_before_webui_transaction(path, mutator):
        def mark_running(latest):
            latest['release_commands'][0]['status'] = 'running'
            latest['release_commands'][0]['pid'] = 4321
        real_mutate(path, mark_running)
        return real_mutate(path, mutator)

    monkeypatch.setattr(webui, 'mutate_config_file', monitor_wins_before_webui_transaction)

    response = auth_client.post('/api/settings', json={'check_interval': 30})

    saved = _load_config(tmp_config)
    assert response.status_code in (200, 202)
    assert saved['check_interval'] == 30
    assert saved['release_commands'][0]['status'] == 'running'
    assert saved['release_commands'][0]['pid'] == 4321


@pytest.mark.parametrize(('payload', 'field'), [
    ({'agent_enabled': 'false'}, 'agent_enabled'),
    ({'agent_stream_enabled': 1}, 'agent_stream_enabled'),
    ({'llm_max_iterations': True}, 'llm_max_iterations'),
    ({'llm_max_iterations': 21}, 'llm_max_iterations'),
    ({'llm_request_timeout': '30'}, 'llm_request_timeout'),
    ({'llm_request_timeout': 4}, 'llm_request_timeout'),
    ({'llm_temperature': '0.2'}, 'llm_temperature'),
    ({'llm_temperature': 2.1}, 'llm_temperature'),
    ({'llm_model': 123}, 'llm_model'),
])
def test_agent_config_rejects_invalid_types_and_ranges(auth_client, payload, field):
    response = auth_client.post('/api/agent/config', json=payload)

    assert response.status_code == 400
    assert field in response.get_json()['error']


def test_agent_config_accepts_zero_temperature_and_strict_booleans(auth_client, tmp_config):
    response = auth_client.post('/api/agent/config', json={
        'agent_enabled': False,
        'agent_stream_enabled': True,
        'llm_temperature': 0,
    })

    saved = _load_config(tmp_config)
    assert response.status_code == 200
    assert saved['agent_enabled'] is False
    assert saved['agent_stream_enabled'] is True
    assert saved['llm_temperature'] == 0.0


def test_change_password_requires_current(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings',
                         json={'new_password': 'hunter2'},
                         content_type='application/json')
    assert r.status_code == 401


def test_change_password_wrong_current(auth_client, monkeypatch):
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *a: SIGNAL_SENT)
    r = auth_client.post('/api/settings',
                         json={'current_password': 'WRONG', 'new_password': 'hunter2'},
                         content_type='application/json')
    assert r.status_code == 401


def test_change_password_success(auth_client, tmp_config, monkeypatch):
    from werkzeug.security import check_password_hash
    signal_called = {'value': False}

    def fake_signal(*_args):
        signal_called['value'] = True
        return SIGNAL_SENT

    monkeypatch.setattr('vioran.webui._signal_vioran', fake_signal)
    r = auth_client.post('/api/settings',
                         json={'current_password': 'pass', 'new_password': 'hunter2'},
                         content_type='application/json')
    assert r.status_code == 200
    cfg = _load_config(tmp_config)
    assert check_password_hash(cfg['password_hash'], 'hunter2')
    assert signal_called['value'] is False
    auth_client.post('/api/auth/logout')
    assert auth_client.post('/api/auth/login', json={'password': 'pass'}).status_code == 401
    assert auth_client.post('/api/auth/login', json={'password': 'hunter2'}).status_code == 200


def test_signal_vioran_uses_pid_file_only_for_current_project_monitor(tmp_config, monkeypatch):
    from vioran.webui import _signal_vioran

    pid_file = tmp_config / 'runtime' / 'vioran.pid'
    pid_file.write_text('4321\n')

    killed = []

    def fake_kill(pid, sig):
        killed.append((pid, sig))

    monkeypatch.setattr('vioran.webui.os.kill', fake_kill)
    monkeypatch.setattr('vioran.webui._process_cmdline',
                        lambda pid: f'python {tmp_config / "monitor.py"}')

    result = _signal_vioran(str(tmp_config), signal.SIGUSR2)

    assert result == {'sent': True, 'method': 'pid_file', 'pids': [4321]}
    assert killed == [(4321, 0), (4321, signal.SIGUSR2)]


def test_signal_vioran_does_not_signal_other_project_monitors(tmp_config, monkeypatch):
    from vioran.webui import _signal_vioran

    pid_file = tmp_config / 'runtime' / 'vioran.pid'
    pid_file.write_text('4321\n')

    killed = []

    def fake_kill(pid, sig):
        killed.append((pid, sig))

    class DummyCompletedProcess:
        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(cmd, capture_output=None, text=None):
        assert cmd == ['pgrep', '-f', str(tmp_config / 'monitor.py')]
        return DummyCompletedProcess('5678\n')

    monkeypatch.setattr('vioran.webui.os.kill', fake_kill)
    monkeypatch.setattr('vioran.webui._process_cmdline',
                        lambda pid: 'python /tmp/other-project/monitor.py')
    monkeypatch.setattr('vioran.webui.subprocess.run', fake_run)

    result = _signal_vioran(str(tmp_config), signal.SIGUSR2)

    assert result == {'sent': False, 'reason': 'not_running'}
    assert killed == [(4321, 0)]


# ── Log compression ─────────────────────────────────────

def test_webui_pid_file_write_and_cleanup(tmp_config, monkeypatch):
    from vioran.webui import _cleanup_webui_pid, _write_webui_pid

    monkeypatch.setattr('vioran.webui.os.getpid', lambda: 4321)
    pid_path = _write_webui_pid(str(tmp_config))
    assert (tmp_config / 'runtime' / 'webui.pid').read_text() == '4321\n'

    _cleanup_webui_pid(pid_path)
    assert not (tmp_config / 'runtime' / 'webui.pid').exists()


# ── Notify test ──────────────────────────────────────────

def test_notify_test_requires_auth(client):
    assert client.post('/api/notify/test').status_code == 401


def test_notify_test_no_sendkey(auth_client, tmp_config):
    cfg = _load_config(tmp_config)
    cfg['sendkey'] = ''
    cfg['serverchan_keys'] = []
    cfg['bark_configs'] = []
    _save_config(tmp_config, cfg)
    r = auth_client.post('/api/notify/test')
    assert r.status_code == 400
    assert '推送渠道' in r.get_json()['error']


def test_notify_test_sends_request(auth_client, monkeypatch):
    captured = {}

    def fake_send_all(cfg, title, content, **kw):
        captured['cfg'] = cfg
        captured['title'] = title
        captured['content'] = content
        return [
            {'channel': 'serverchan', 'channel_hint': 'Server Chan · est',
             'send_success': True, 'http_status': 200}
        ]

    monkeypatch.setattr(
        'vioran.notifier.send_all',
        fake_send_all,
    )
    r = auth_client.post('/api/notify/test')
    assert r.status_code == 200
    data = r.get_json()
    assert data['ok'] is True
    assert 'message' in data
    assert captured['title'].endswith('vioran 测试通知')
    assert captured['title'].startswith('[')
    assert '## 当前监控参数' in captured['content']
    assert '- 显存告警阈值: 5120 MiB' in captured['content']
    assert '- 检测间隔: 120 秒' in captured['content']
    assert '- 确认次数: 3' in captured['content']


def test_notify_test_uses_env_channels_without_persisting(auth_client, tmp_config, monkeypatch):
    cfg = _load_config(tmp_config)
    cfg['sendkey'] = ''
    cfg['serverchan_keys'] = []
    cfg['bark_configs'] = []
    _save_config(tmp_config, cfg)
    monkeypatch.setenv('SERVERCHAN_KEYS', 'SCTenv')

    captured = {}

    def fake_send_all(cfg, title, content, **kw):
        captured['cfg'] = cfg
        captured['content'] = content
        return [{
            'channel': 'serverchan',
            'channel_hint': 'Server Chan · env',
            'send_success': True,
            'http_status': 200,
        }]

    monkeypatch.setattr('vioran.notifier.send_all', fake_send_all)
    r = auth_client.post('/api/notify/test')

    assert r.status_code == 200
    assert captured['cfg']['serverchan_keys'] == ['SCTenv']
    assert '## 本次测试使用的通知渠道' in captured['content']
    assert 'Server Chan · SCT···env（env/.env）' in captured['content']
    stored_cfg = _load_config(tmp_config)
    assert stored_cfg['serverchan_keys'] == []


def test_gpu_processes_invalid_gpu_returns_404(auth_client, monkeypatch):
    monkeypatch.setattr(
        'vioran.webui.subprocess.run',
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], returncode=1, stdout='', stderr='Invalid GPU 9 specified',
        ),
    )
    r = auth_client.get('/api/gpu/9/processes')
    assert r.status_code == 404
    assert 'GPU 9 not found' in r.get_json()['error']


def test_gpu_processes_command_failure_returns_503(auth_client, monkeypatch):
    monkeypatch.setattr(
        'vioran.webui.subprocess.run',
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], returncode=1, stdout='', stderr='driver communication failed',
        ),
    )
    r = auth_client.get('/api/gpu/0/processes')
    assert r.status_code == 503
    assert 'driver communication failed' in r.get_json()['error']


def test_gpu_processes_fetches_all_process_metadata_with_one_ps_call(
        auth_client, monkeypatch):
    calls = []
    xml = '''
    <nvidia_smi_log><gpu>
      <product_name>Test GPU</product_name>
      <fb_memory_usage><total>24576 MiB</total><used>1024 MiB</used></fb_memory_usage>
      <utilization><gpu_util>42 %</gpu_util></utilization>
      <temperature><gpu_temp>51 C</gpu_temp></temperature>
      <processes>
        <process_info><pid>123</pid><type>C</type><used_memory>1024 MiB</used_memory></process_info>
        <process_info><pid>456</pid><type>C</type><used_memory>512 MiB</used_memory></process_info>
      </processes>
    </gpu></nvidia_smi_log>
    '''

    def fake_run(command, **_kwargs):
        calls.append(command)
        if command[0] == 'nvidia-smi':
            return subprocess.CompletedProcess(command, 0, stdout=xml, stderr='')
        assert command[:5] == ['ps', '-ww', '-o', 'pid=,user=,lstart=,args=', '-p']
        return subprocess.CompletedProcess(
            command, 0,
            stdout=(
                '123 alice Sun Aug 23 15:20:00 2026 python train.py --gpu 0\n'
                '456 bob Sun Aug 23 15:21:00 2026 python eval.py\n'
            ),
            stderr='',
        )

    monkeypatch.setattr('vioran.webui.subprocess.run', fake_run)
    response = auth_client.get('/api/gpu/0/processes')

    assert response.status_code == 200
    processes = response.get_json()['processes']
    assert len(calls) == 2
    assert calls[1][-1] == '123,456'
    assert processes[0]['user'] == 'alice'
    assert processes[0]['start_time'] == 'Sun Aug 23 15:20:00 2026'
    assert processes[0]['cmd'] == 'python train.py --gpu 0'
    assert processes[1]['user'] == 'bob'


def test_create_app_bootstraps_config_from_dotenv(tmp_path, capsys):
    (tmp_path / '.env').write_text('VIORAN_PASSWORD=dotenv-pass\n')
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config['TESTING'] = True

    out = capsys.readouterr().out
    assert '已自动初始化 SQLite' in out
    assert 'dotenv-pass' in out
    assert (tmp_path / 'vioran.db').exists()
    assert not (tmp_path / 'config.json').exists()
    assert (tmp_path / 'runtime').exists()

    client = app.test_client()
    r = client.post('/api/auth/login', json={'password': 'dotenv-pass'},
                    content_type='application/json')
    assert r.status_code == 200


def test_release_command_start_now_validates_memory_running_and_monitor(auth_client, tmp_config, monkeypatch):
    from vioran.storage import config_path, load_config_file, mutate_config_file
    tmp_dir = str(tmp_config)

    r_add = auth_client.post('/api/release-commands/add', json={
        'command': 'echo immediate', 'note': 'manual-run', 'target_gpus': [0, 1],
    })
    assert r_add.status_code in (200, 202)
    cmd_id = r_add.get_json()['command']['id']
    # Pause it first to verify start-now also unpauses on success.
    assert auth_client.post('/api/release-commands/pause', json={'id': cmd_id, 'paused': True}).status_code in (200, 202)

    # 1) Memory above threshold on one of the target GPUs -> 409
    monkeypatch.setattr('vioran.webui._query_gpu_memory_used', lambda: {0: 400, 1: 8000})
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *_a, **_k: {'sent': True})
    r = auth_client.post('/api/release-commands/start-now', json={'id': cmd_id, 'gpu': 0})
    assert r.status_code == 409
    assert '未低于阈值' in r.get_json()['error']

    # 2) Monitor not running -> 409 and start_now reverted
    monkeypatch.setattr('vioran.webui._query_gpu_memory_used', lambda: {0: 400, 1: 300})
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *_a, **_k: {'sent': False})
    r = auth_client.post('/api/release-commands/start-now', json={'id': cmd_id, 'gpu': 0})
    assert r.status_code == 409
    assert '监控服务未运行' in r.get_json()['error']
    cfg = load_config_file(config_path(tmp_dir))
    item = next(c for c in cfg['release_commands'] if c['id'] == cmd_id)
    assert item['start_now'] is False

    # 3) Another task running on GPU 1 -> 409
    def add_running(c):
        c['release_commands'].append({
            'id': 'running_on_1', 'command': 'sleep 60', 'target_gpus': [1],
            'assigned_gpus': [1], 'status': 'running', 'trigger_gpu': 1,
        })
    mutate_config_file(config_path(tmp_dir), add_running)
    monkeypatch.setattr('vioran.webui._signal_vioran', lambda *_a, **_k: {'sent': True})
    r = auth_client.post('/api/release-commands/start-now', json={'id': cmd_id, 'gpu': 0})
    assert r.status_code == 409
    assert '已有任务正在运行' in r.get_json()['error']

    # Remove the running conflict -> 200, start_now=True and unpaused
    def clear_running(c):
        c['release_commands'] = [x for x in c['release_commands'] if x['id'] != 'running_on_1']
    mutate_config_file(config_path(tmp_dir), clear_running)
    r = auth_client.post('/api/release-commands/start-now', json={'id': cmd_id, 'gpu': 0})
    assert r.status_code == 200
    assert r.get_json()['launch_gpus'] == [0, 1]
    cfg = load_config_file(config_path(tmp_dir))
    item = next(c for c in cfg['release_commands'] if c['id'] == cmd_id)
    assert item['start_now'] is True
    assert item['paused'] is False
    assert item['start_now_gpu'] == 0


def test_monitor_start_now_launches_without_waiting_and_rechecks_threshold(tmp_path, monkeypatch):
    from vioran import monitor as monitor_mod
    from vioran.monitor import Monitor
    from vioran.release_commands import make_release_command
    from vioran.storage import config_path, load_config_file, mutate_config_file

    (tmp_path / 'runtime').mkdir()
    m = Monitor(str(tmp_path))
    m.gpus = [0]

    cmd = make_release_command('echo hi', note='now', target_gpus=[0])
    cmd['start_now'] = True
    cmd['start_now_gpu'] = 0

    def seed(cfg):
        cfg['gpus'] = [0]
        cfg['release_command_enabled'] = False
        cfg['release_command_mem_threshold_mib'] = 5120
        cfg['release_command_confirm_times'] = 3
        cfg['release_commands'] = [cmd]
    mutate_config_file(config_path(str(tmp_path)), seed)
    m._do_reload_settings()

    started = []
    monkeypatch.setattr(m, '_start_next_release_command', lambda *a, **kw: (started.append((a, kw)), 'started')[1])

    # Live memory >= threshold -> skipped and start_now cleared
    monkeypatch.setattr(m, 'query_gpu_info', lambda gpus=None: ({}, {0: 6000}))
    m.check_release_commands_once()
    assert started == []
    cfg = load_config_file(config_path(str(tmp_path)))
    assert cfg['release_commands'][0]['start_now'] is False
    assert '已不低于阈值' in cfg['release_commands'][0]['start_now_error']
    assert cfg['release_commands'][0]['status'] == 'pending'

    # Re-arm start_now with live memory < threshold -> launched immediately even though enabled=False and confirm_times=3
    def rearm(c):
        c['release_commands'][0]['start_now'] = True
        c['release_commands'][0]['start_now_gpu'] = 0
    mutate_config_file(config_path(str(tmp_path)), rearm)
    monkeypatch.setattr(m, 'query_gpu_info', lambda gpus=None: ({}, {0: 200}))
    m.check_release_commands_once()
    assert len(started) == 1
    args, kwargs = started[0]
    assert args[0] == 0 and args[1] == 200
    assert kwargs['command_id'] == cmd['id']
    assert kwargs['bypass_enabled'] is True


def test_monitor_start_now_records_reason_when_gpu_taken_meanwhile(tmp_path, monkeypatch):
    from vioran.monitor import Monitor
    from vioran.release_commands import make_release_command
    from vioran.storage import config_path, load_config_file, mutate_config_file

    (tmp_path / 'runtime').mkdir()
    m = Monitor(str(tmp_path))
    m.gpus = [0]
    cmd = make_release_command('echo hi', note='now', target_gpus=[0])
    cmd['start_now'] = True
    cmd['start_now_gpu'] = 0
    other = make_release_command('sleep 60', note='other', target_gpus=[0])
    other.update({'status': 'running', 'assigned_gpus': [0], 'trigger_gpu': 0})

    def seed(cfg):
        cfg['gpus'] = [0]
        cfg['release_commands'] = [cmd, other]
    mutate_config_file(config_path(str(tmp_path)), seed)
    m._do_reload_settings()
    # Keep the fake running task as is (it has no real process behind it).
    monkeypatch.setattr(m, '_reconcile_release_commands_locked', lambda *a, **k: None)

    result = m._start_next_release_command(
        0, 100, '2026-12-08 10:00:00', idle_gpus={0},
        command_id=cmd['id'], bypass_enabled=True)
    assert result == 'running'
    item = next(c for c in load_config_file(config_path(str(tmp_path)))['release_commands']
                if c['id'] == cmd['id'])
    assert item['status'] == 'pending'
    assert item['start_now'] is False
    assert '已有其他任务先启动' in item['start_now_error']


def test_start_now_failure_reason_is_shown_and_followed(client):
    text = client.get('/').get_data(as_text=True)
    assert 'class="cmd-start-now-error"' in text
    assert 'this.followStartNow(cmd.id)' in text
