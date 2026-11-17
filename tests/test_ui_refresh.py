import json
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
import monitor as monitor_mod
from monitor import Monitor

HTML = (ROOT_DIR / 'webui.html').read_text(encoding='utf-8')


def test_monitor_records_gpu_utilization_and_temperature(tmp_path, monkeypatch):
    (tmp_path / 'runtime').mkdir()
    output = (
        '0, GPU-a, 20870, 24576, NVIDIA GeForce RTX 3090, 97, 71\n'
        '1, GPU-b, 505, 24576, NVIDIA GeForce RTX 3090, [N/A], [N/A]\n'
    )
    monkeypatch.setattr(
        monitor_mod, '_run',
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=output, stderr=''),
    )
    m = Monitor(str(tmp_path))
    m.gpus = [0, 1]
    _uuid, used = m.query_gpu_info()
    m.write_state_json('2026-10-27 00:00:00', {}, used)
    gpus = json.loads((tmp_path / 'runtime' / 'state.json').read_text())['gpus']
    assert (gpus[0]['util_pct'], gpus[0]['temp_c']) == (97, 71)
    assert (gpus[1]['util_pct'], gpus[1]['temp_c']) == (None, None)


def test_overview_uses_compact_summary_and_hides_offline_values():
    assert 'class="overview-summary"' in HTML
    assert 'server-summary-grid' not in HTML.split('</style>', 1)[1]
    assert "serverMetricText(server, 'cpu')" in HTML
    assert "if (!server.enabled || !server.online) return '—';" in HTML
    assert 'class="server-gpu-list"' in HTML


def test_server_page_puts_system_before_gpu_and_uses_breadcrumbs():
    pane = HTML[HTML.index('id="paneGpu"'):HTML.index('<!-- GPU detail -->')]
    assert pane.index('class="sysinfo-grid"') < pane.index('class="gpu-grid"')
    assert 'class="crumbs"' in pane
    assert 'server-detail-nav' not in pane
    assert '点击查看 CPU 详情' not in HTML


def test_gpu_memory_uses_neutral_color_and_shows_vitals():
    pane = HTML[HTML.index('id="paneGpu"'):HTML.index('<!-- GPU detail -->')]
    assert 'dash-bar-fill' in pane
    assert 'barColor(gpuMemPct(gpu))' not in pane
    assert 'gpu.util_pct' in pane and 'gpu.temp_c' in pane


def test_settings_mask_secrets_and_use_single_save_bar():
    pane = HTML[HTML.index('id="paneSettings"'):HTML.index('<!-- ── Log pane ── -->')]
    assert "f.secret && !secretsRevealed ? 'password' : 'text'" in pane
    assert 'class="settings-savebar"' in pane
    for removed in ('保存监控参数', '保存通知渠道', '保存 Agent 配置'):
        assert removed not in pane
    assert "this.markSettingsClean('monitor', 'notify');" in HTML
    assert "this.markSettingsClean('agent');" in HTML


def test_no_hardcoded_low_contrast_inline_grey():
    body = HTML.split('</style>', 1)[1]
    assert 'color:#94a3b8' not in body


def test_settings_sections_are_separate_pages():
    pane = HTML[HTML.index('id="paneSettings"'):HTML.index('<!-- ── Log pane ── -->')]
    for sec in ('monitor', 'notify', 'agent'):
        assert f"v-show=\"activeSettingsSection === '{sec}'\" class=\"card settings-section\"" in pane
    assert 'switchSettingsSection(s.id)' in pane
    assert 'scrollSettingSection' not in HTML
    assert 'class="settings-nav-dot"' in pane


def test_page_has_brand_favicon():
    head = HTML[:HTML.index('</head>')] if '</head>' in HTML else HTML[:HTML.index('<style>')]
    assert '<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,' in head
    import urllib.parse
    href = head.split('<link rel="icon" type="image/svg+xml" href="', 1)[1].split('"', 1)[0]
    svg = urllib.parse.unquote(href[len('data:image/svg+xml,'):])
    assert svg.startswith('<svg') and '>S</text>' in svg and '"' not in svg


def test_add_server_opens_the_install_command_dialog():
    pane = HTML[HTML.index('id="paneServers"'):]
    toolbar = pane[:pane.index('enroll-mask')]
    assert '@click="startAddServer()">添加服务器</button>' in toolbar
    assert '生成接入命令</button>' not in toolbar
    method = HTML[HTML.index('    startAddServer() {'):HTML.index('    cancelEditServer() {')]
    assert 'this.openEnrollmentPanel();' in method and 'this.generateEnrollment()' in method
    # The manual form is only for editing an existing record.
    assert '<div v-if="serverForm.server_id" class="card server-form-card"' in HTML


def test_refresh_keeps_the_current_view_via_url_hash():
    assert 'routeHash() {' in HTML
    assert 'history.replaceState(null, \'\', location.pathname + location.search + hash);' in HTML
    start = HTML[HTML.index('    async startApp() {'):HTML.index('    async restoreRouteFromHash() {')]
    assert 'await this.restoreRouteFromHash();' in start
    # Notification task links still take priority over the saved view.
    assert 'this.openReleaseCommandFromUrl();' in start


def test_only_the_add_button_opens_the_install_dialog():
    # "管理服务器" on the home page and deleting a server must not pop the dialog.
    assert HTML.count('startAddServer()') == 2
    assert '@click="switchTab(\'servers\')">管理服务器</button>' in HTML


def test_dashboard_sparklines_and_rack_faceplate():
    pane = HTML[HTML.index('id="paneGpu"'):HTML.index('<!-- GPU detail -->')]
    assert "sparkPath('gpu' + gpu.index + '.util')" in pane
    assert 'pushMetric(key, value) {' in HTML and '.slice(-360)' in HTML
    # Curves belong to one server and are cleared when switching.
    reset = HTML[HTML.index('    resetTargetData() {'):]
    assert 'this.metricHistory = {};' in reset[:reset.index('\n    },')]
    assert 'class="rack-unit"' in HTML and 'rackActivitySpeed(server)' in HTML
    assert 'seedMockHistory' not in HTML
