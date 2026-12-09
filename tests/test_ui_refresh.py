import json
import subprocess
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran import monitor as monitor_mod
from vioran.monitor import Monitor

HTML = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')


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
    # The breadcrumb now lives in one server bar above the panes, shared by the
    # server's overview, PIDs, log and settings pages.
    bar = HTML[HTML.index('class="crumbs server-bar" aria-label="当前服务器"'):HTML.index('<!-- ── Controller overview pane ── -->')]
    assert 'controllerMode && inServerContext' in HTML
    assert "switchTab('home')" in bar and 'ref="serverSwitcher"' in bar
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
    # Same mark as the header brand: a small rack with two lit servers.
    assert svg.startswith('<svg') and svg.count('<rect') >= 3 and '"' not in svg
    # Encoded exactly once: a leftover %23 would leave the fills unreadable and the tab icon blank.
    assert '%' not in svg and "url(#b)" in svg
    assert 'class="brand-glyph"' in HTML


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
    assert 'history.pushState(null, \'\', location.pathname + location.search + hash);' in HTML
    assert "window.addEventListener('popstate', this.handlePopState);" in HTML
    assert "window.removeEventListener('popstate', this.handlePopState);" in HTML
    start = HTML[HTML.index('    async startApp() {'):HTML.index('    async restoreRouteFromHash() {')]
    assert 'await this.restoreRouteFromHash();' in start
    # Notification task links still take priority over the saved view.
    assert 'this.openReleaseCommandFromUrl();' in start


def test_only_the_add_button_opens_the_install_dialog():
    # "管理服务器" on the home page and deleting a server must not pop the dialog.
    assert HTML.count('startAddServer()') == 2
    assert '@click="switchTab(\'servers\')">管理服务器</button>' in HTML


def test_dashboard_rack_faceplate():
    assert 'class="card server-overview-card bp-wrap"' in HTML and 'v-notch' in HTML
    assert 'class="bp-bridge"' in HTML and 'serverHasActiveWork(server)' in HTML
    assert 'class="vendor-badge"' in HTML and 'serverGpuVendor(server)' in HTML
    assert 'seedMockHistory' not in HTML


def test_motion_tap_twice_to_confirm_save_feedback_and_reduced_motion():
    # Destructive buttons ask on the first tap and act on the second; a confirmed
    # tap skips the browser dialog once.
    for action in ("clearEventLog()", "deleteServer(server)", "clearDeadPids()", "deleteArchive(a.filename)",
                   "clearReleaseCommands('all')", "clearReleaseCommands('pending')", "clearReleaseCommands('finished')",
                   "cancelReleaseCommand(row.cmd.id)", "removeReleaseCommand(row.cmd.id)", "applyBackupImport()",
                   "agentConfirm(msg.pendingActions.map(a => a.id), [], i)"):
        assert f'v-confirm="() => {action}"' in HTML
    assert 'v-hold' not in HTML and '长按' not in HTML and '按住' not in HTML
    assert "@click=\"clearEventLog()\"" not in HTML
    directive = HTML[HTML.index('// v-confirm='):HTML.index('// v-pill on a row')]
    # second tap within 3 s; taps closer than the guard count as one
    assert 'const CONFIRM_MS = 3000;' in directive and 'const CONFIRM_GUARD_MS = 350;' in directive
    assert 'now - el._confirmArmedAt < CONFIRM_GUARD_MS' in directive
    # a tap anywhere else, or another armed button, puts it back
    assert "addEventListener('pointerdown', el._confirmOutside, true)" in directive
    assert 'armedConfirmEl?._confirmDisarm()' in directive
    # state in data-* so Vue's class patching can't wipe it
    assert 'el.dataset.armed' in directive and 'classList' not in directive
    assert "_inlineConfirmed = true" in directive and 'const confirmed = this._inlineConfirmed;' in HTML
    assert ".directive('confirm', confirmDirective)" in HTML
    assert HTML.count('!this.askConfirm(') >= 8
    # Save buttons show a spinner, then a check.
    assert "runButton('release', () => saveReleaseSettings()" in HTML
    assert "runButton('settingsBar', () => saveDirtySettings()" in HTML
    # Every new animation stops when the system asks for less motion.
    calm = HTML[HTML.index('/* ── motion ──'):HTML.index('/* ── pendant lamp')]
    assert '@media (prefers-reduced-motion: reduce)' in calm


def test_all_servers_is_first_item_of_server_switcher():
    bar = HTML[HTML.index('class="crumbs server-bar"'):]
    bar = bar[:bar.index('</nav>')]
    assert 'class="crumb-link"' not in bar
    menu = bar[bar.index('class="server-switcher-menu"'):]
    assert menu.index('class="server-switcher-home"') < menu.index('v-for="server in servers"')
    assert "serverSwitcherOpen = false; goAllServers()" in menu
    assert '.server-sections.pill-track::before { transition: transform .62s' in HTML


def test_server_switcher_stays_still_during_background_refresh():
    menu = HTML[HTML.index('class="server-switcher-menu"'):]
    menu = menu[:menu.index('v-for="server in servers"')]
    assert 'v-if="serversLoading && !servers.length"' in menu
    assert '正在刷新服务器状态' not in HTML
    assert "loading: serversLoading && !servers.length" in HTML
    pick = HTML[HTML.index('async selectServerFromSwitcher(server)'):]
    pick = pick[:pick.index('openServerManagement()')]
    assert pick.index('this.serverSwitcherOpen = false') < pick.index('await this.switchSelectedServer')


def test_server_card_opens_as_a_frame_without_stretching_content():
    css = HTML[HTML.index('::view-transition-group(card-open)'):HTML.index('@keyframes open-in')]
    # Only the frame grows: the snapshots keep their own size and fade instead.
    assert '::view-transition-image-pair(card-open)' in css and 'overflow: hidden' in css
    assert 'width: auto; height: auto;' in css
    assert 'object-fit: cover' not in css
    assert "root.classList.add('vt-open')" in HTML and "root.classList.remove('vt-open', 'vt-close')" in HTML
    # Every card that opens a page goes through the same helper, and back closes into it.
    assert "@click=\"openFromCard($event.currentTarget, () => showGpuDetail(gpu.index))\"" in HTML
    assert "@click=\"openFromCard($event.currentTarget, () => g.open())\"" in HTML
    assert HTML.count('<div class="card view-card">') == 4
    assert HTML.count('@click="backToList()">返回</button>') == 4
    assert "gpuView='list'" not in HTML
    assert 'html.vt-close::view-transition-image-pair(card-open)' in HTML


def test_server_card_board_uses_split_flap_values():
    card = HTML[HTML.index('class="card server-overview-card bp-wrap"'):]
    card = card[:card.index('</article>')]
    assert card.index('class="server-card-name bp-code"') < card.index('class="bp-bridge"')
    board = card[card.index('class="bp-hero"'):card.index('class="server-metrics"')]
    assert "'DISABLED' : 'OFFLINE'" in board
    assert 'rack-bays' not in card and 'rack-vent' not in card
    assert '<flap-text class="server-board-value" :value="serverBoard(server).free"></flap-text>' in board
    for field in ('.running', '.pending'):
        assert f'<flap-text class="server-board-value bp-inline-flap" :value="serverBoard(server){field}"></flap-text>' in board
    assert ".component('flap-text', FlapText)" in HTML
    flap = HTML[HTML.index('const FlapText = {'):HTML.index('// v-confirm=')]
    assert 'FLAP_HOLD_MS' in flap and 'this.was = prev' in flap
    assert "blank(prev) || blank(next) || calmMotion.matches" in flap
    assert '.flap.is-changed .flap-ch' in HTML


def test_about_page_is_a_project_profile_card():
    menu = HTML[HTML.index('<div class="dropdown-menu" :class="{open: dropdownOpen}">'):]
    menu = menu[:menu.index('</div>')]
    assert "switchTab('about')" in menu and '关于' in menu
    pane = HTML[HTML.index('id="paneAbout"'):HTML.index('<div class="app-footer"')]
    for part in ('about-avatar', 'class="about-stats"', 'class="about-star"', 'class="about-feedback"', 'class="about-meta"'):
        assert part in pane
    assert pane.count('<roll-num :value="aboutStats.') == 3
    assert ":href=\"aboutRepo + '/issues'\"" in pane
    # the page cannot see a star, so it only thanks; the numbers roll up from 0
    assert '感谢支持' in pane and '已 Star' not in pane
    assert "if (!this.aboutShown) return {servers: 0, gpus: 0, done: 0};" in HTML
    assert "'serverSettings', 'about'];" in HTML and "'log', 'about'].includes(tab)" in HTML
    assert ".about-card.is-starred .about-star { width: calc(50% - 4px);" in HTML


def test_phone_cards_keep_one_line_labels():
    # the GPU card shows the model only, so the status chips still fit beside it
    assert '<span class="gpu-model" :title="gpu.name">{{ gpuShortName(gpu.name) }}</span>' in HTML
    assert "replace(/^\\s*NVIDIA\\s+/i, '').replace(/^GeForce\\s+/i, '')" in HTML
    # a nearly full disk is one short line ("/home 92%"); the sentence is the tooltip
    assert '{{ g.warnShort }}</div>' in HTML and "warnShort: full.join(' ')" in HTML
    phone = HTML[HTML.index('.sysinfo-gauge-sub { font-size: 10px; line-height: 1.3;'):]
    assert phone.index('.sysinfo-gauge-warn { font-size: 10px; line-height: 1.3; }') < phone.index('}\n\n')
    # the digit drums fade their edges so the neighbouring digit never peeks in
    assert '.roll-col.digit { -webkit-mask-image: linear-gradient(transparent, #000 .09em' in HTML


def test_phone_shows_status_and_leaves_the_rest_for_when_it_matters():
    card = HTML[HTML.index('class="card server-overview-card bp-wrap"'):]
    card = card[:card.index('</article>')]
    # no version line on the card (the management page has it); time only when stale/offline
    assert 'Agent {{' not in card and '协议 {{' not in card
    assert 'serverFootTime(server)' in card
    assert "Date.now() - at < 90 * 1000) return '';" in HTML
    assert "'最后在线 ' + this.formatLastSeen(server.last_seen_at)" in HTML
    # phones: no address/subtitle, one line of CPU/memory/disk, short GPU memory, warm temps only
    phone = HTML[HTML.index('/* phones: the address lives on the management page'):]
    phone = phone[:phone.index('\n}\n')]
    for rule in ('.server-card-url, .controller-subtitle { display: none; }',
                 '.server-metrics { display: flex;', '.mem-short { display: inline; }',
                 '.server-gpu-temp.is-normal { display: none; }'):
        assert rule in phone
    # GPU cards: only non-zero task counts, no PID dash or "空闲" box for an idle GPU
    assert ".filter(([, n]) => n).map(([label, n]) => `${label} ${n}`).join(' · ')" in HTML
    assert '<div v-if="gpu.top_cmd" class="gpu-cmd dash-cmd"' in HTML
    assert "'空闲'" not in HTML[HTML.index('class="gpu-card dash-gpu"'):HTML.index('class="gpu-card dash-gpu"') + 4000]
    # fresh data just says so; the clock time appears once it is stale
    assert "return age < 10 ? '刚刚更新' : `${age} 秒前更新`;" in HTML


def test_task_queue_lists_running_and_queued_first_and_folds_finished():
    pane = HTML[HTML.index('<div v-for="group in currentGpuReleaseCommandGroups"'):HTML.index('''<template v-else-if="gpuDetailTab === 'taskSettings'">''')]
    # finished tasks fold into one line, shown 10 at a time
    assert '<template v-for="row in releaseGroupRows(group)" :key="row.key">' in pane
    assert '已完成 {{ row.count }} 条' in pane and '再显示 {{ Math.min(10, row.remaining) }} 条' in pane
    assert "if (cmd.status === 'success' || cmd.status === 'failed') finished.push(" in HTML
    # each task is a one-line summary; command, PIDs and log path open on click
    assert '{{ releaseCommandSummary(row.cmd) }}' in pane
    assert pane.index('<template v-if="releaseCmdExpanded(row.cmd)">') < pane.index('class="cmd-meta"')
    assert "`${hhmm(cmd.started_at)} 开始 · 已运行 ${this.formatTaskDuration(Date.now() - started)}`" in HTML
    assert ":class=\"{'is-clamped': !releaseCmdFullText[row.cmd.id]}\"" in pane
    # one log button; arrows only for queued tasks
    assert '查看日志内容' not in HTML and '>日志</button>' in pane
    assert pane.index('<template v-if="row.cmd.status === \'pending\'">') < pane.index('aria-label="向上移动任务"')
    # group stats and settings in the short form
    assert '{{ releaseGroupStatsText(group) }}' in pane
    assert "MiB · ${settings.check_interval} 秒 · 复核 ${settings.confirm_times} 次" in HTML
    # phones: rows never get wider than the screen, buttons stay small
    assert '.cmd-row { flex-direction: column; align-items: stretch; }' in HTML
    assert '.cmd-actions > :is(.add-btn, .back-btn) { width: auto; flex: none;' in HTML
    assert '.cmd-code { min-width: 0; font-size: 14px; color: var(--fg-1, #1e293b);' in HTML
