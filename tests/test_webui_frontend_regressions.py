from pathlib import Path


WEBUI = Path(__file__).resolve().parents[1] / "vioran" / "webui.html"


def _html():
    return WEBUI.read_text(encoding="utf-8")


def test_agent_temperature_preserves_zero_and_checks_finite_numbers():
    text = _html()
    assert "llm_temperature: Number.isFinite(temperature) && temperature >= 0 ? temperature : 0.2" in text
    assert "llm_temperature: parseFloat(this.cfgLlmTemp) || 0.2" not in text
    assert "Number.isInteger(maxIterations) && maxIterations > 0" in text
    assert "Number.isFinite(requestTimeout) && requestTimeout > 0" in text


def test_core_refresh_failures_are_visible_without_polling_toasts():
    text = _html()
    assert 'class="refresh-status-banner"' in text
    assert "recordRefreshFailure('state', e)" in text
    assert "recordRefreshFailure('sysinfo', e)" in text
    assert "recordRefreshFailure('settings', e)" in text
    assert "recordRefreshFailure('log', e)" in text
    assert "最近成功刷新" in text


def test_task_polling_prevents_status_regression_and_double_actions():
    text = _html()
    assert "currentRank > incomingRank && sameRun" in text
    assert "if (this.currentTab === 'gpu')" in text
    assert "runReleaseCommandMutation" in text
    assert "finally {\n        this.setReleaseCommandBusy(key, false);" in text
    assert "moveReleaseCommand(row.cmd, -1)" in text
    assert "releaseCommandMoveBlocked(group, row.index, 1)" in text


def test_login_distinguishes_bad_password_from_backend_failure():
    text = _html()
    assert '{{ loginError }}' in text
    assert "r.status === 401" in text
    assert '登录服务异常' in text
    assert '无法连接 WebUI 服务' in text


def test_gpu_sampling_age_and_live_detail_refresh_are_visible_and_guarded():
    text = _html()
    assert 'gpuSampleStatusText' in text
    assert 'GPU 数据已过期' in text
    assert 'GPU 概览由 monitor 每 5 秒采样' in text
    assert '每 5 秒自动刷新 · 点击卡片查看进程详情' not in text
    assert "this.currentTab === 'gpu' && this.gpuView === 'detail'" in text
    assert 'this.loadGpuDetail(this.currentGpuIndex)' in text
    assert 'this._gpuDetailRequestActive' in text
    assert 'const requestIsCurrent' in text
    assert 'this.currentGpuIndex !== idx' in text
    assert '实时进程详情每 5 秒自动刷新' in text


def test_controller_local_node_uses_webui_api_without_agent_proxy():
    text = _html()
    assert "this.selectedServerId === 'local'" in text
    assert "nodeRole: 'controller'" in text
    assert "cfg.node_role || 'controller'" in text


def test_server_switcher_is_responsive_accessible_and_dismissible():
    text = _html()
    assert 'class="server-switcher-trigger"' in text
    assert 'aria-haspopup="listbox"' in text
    assert 'class="server-switcher-menu" role="listbox"' in text
    assert 'class="server-switcher-option-name"' in text
    assert 'text-overflow: ellipsis' in text
    assert 'width: min(360px, calc(100vw - 24px))' in text
    assert 'max-height: min(430px, 70vh)' in text
    assert 'min-height: 46px' in text
    assert 'z-index: 80' in text
    assert "this.serverSwitcherOpen = false" in text
    assert "document.addEventListener('click', this.handleHeaderDocumentClick)" in text
    assert "document.removeEventListener('click', this.handleHeaderDocumentClick)" in text
    assert 'class="server-select"' not in text


def test_servers_can_be_renamed_without_changing_selection():
    text = _html()
    assert '@click="renameServer(server)"' in text
    assert 'async renameServer(server)' in text
    assert "method:'PUT'" in text
    assert 'body:JSON.stringify({name})' in text
    assert 'const selectedBefore = this.selectedServerId' in text
    assert 'this.selectedServerId = selectedBefore' in text
    assert 'this._activeServerId = activeBefore' in text
    assert 'await this.loadServers()' in text
    assert "this.clearServerBusy(server.server_id)" in text


def test_controller_navigation_uses_home_with_nested_server_details():
    text = _html()
    tabs_block = text.split('tabs: [', 1)[1].split('],', 1)[0]
    assert "{id:'home', label:'主页'}" in tabs_block
    assert "{id:'settings', label:'设置'}" in tabs_block
    assert "{id:'gpu', label:'概览'}" not in tabs_block
    assert "{id:'pids', label:'PIDs'}" not in tabs_block
    assert "{id:'log', label:'日志'}" not in tabs_block
    # A controller has no top tabs: the brand goes home, the gear menu opens
    # system settings, and the chosen server's pages live in the server bar.
    assert '<div v-if="!controllerMode" class="tabs" ref="tabsBar">' in text
    assert "@click=\"controllerMode && goAllServers()\"" in text
    assert "switchTab('settings')\">" in text and '系统设置</button>' in text
    assert "['overview', 'gpu', 'pids', 'log', 'serverSettings'].includes(this.currentTab)" in text
    bar = text[text.index('class="crumbs server-bar" aria-label="当前服务器"'):text.index('<!-- ── Controller overview pane ── -->')]
    for target in ("returnToServerOverview()", "openServerSection('pids')", "openServerSection('log')", "switchTab('serverSettings')"):
        assert target in bar
    assert "await Promise.all([this.loadPids(), this.loadLog()]);" in text


def _method_source(text, name, next_name):
    start = text.index(f"    async {name}(")
    end = text.index(f"    async {next_name}(", start)
    return text[start:end]


def test_scoped_gets_discard_responses_after_any_target_change():
    text = _html()
    assert "_targetRevision: 0" in text
    assert "captureRequestTarget()" in text
    assert "target.serverId === this.selectedServerId" in text
    assert "target.revision === this._targetRevision" in text
    assert "this._targetRevision += 1" in text

    # The API-level guard covers both proxied agents and the controller's local
    # node.  The revision also rejects an A -> B -> A response, where comparing
    # only server IDs would incorrectly accept the old A response.
    api = text[text.index("    async api("):text.index("    // ── Auth", text.index("    async api("))]
    assert "this.controllerMode && scoped && this.isScopedOperationalPath(path)" in api
    assert "!this.isRequestTargetCurrent(requestTarget)" in api
    assert "scopedAgentRequest && method === 'GET'" not in api

    pairs = [
        ("fetchState", "fetchSysinfo"),
        ("fetchSysinfo", "fetchCpuDetail"),
        ("fetchCpuDetail", "fetchMemoryDetail"),
        ("fetchMemoryDetail", "loadGpuDetail"),
        ("loadPids", "loadSettings"),
        ("loadSettings", "saveMonitorSettings"),
        ("refreshReleaseCommands", "loadAgentConfig"),
        ("loadAgentConfig", "saveAgentConfig"),
        ("loadLog", "loadArchives"),
        ("loadArchives", "deleteArchive"),
    ]
    for name, next_name in pairs:
        method = _method_source(text, name, next_name)
        assert "const requestTarget = this.captureRequestTarget();" in method, name
        assert "if (!this.isRequestTargetCurrent(requestTarget)) return;" in method, name


def test_stale_payload_is_checked_before_mutating_visible_state():
    text = _html()
    state = _method_source(text, "fetchState", "fetchSysinfo")
    assert state.index("if (!this.isRequestTargetCurrent(requestTarget)) return;") < state.index("this.gpus =")

    sysinfo = _method_source(text, "fetchSysinfo", "fetchCpuDetail")
    assert sysinfo.index("if (!this.isRequestTargetCurrent(requestTarget)) return;") < sysinfo.index("this.cpuPct =")

    settings = _method_source(text, "loadSettings", "saveMonitorSettings")
    assert settings.index("if (!this.isRequestTargetCurrent(requestTarget)) return;") < settings.index("this.cfgThreshold =")

    log = _method_source(text, "loadLog", "loadArchives")
    assert log.index("if (!this.isRequestTargetCurrent(requestTarget)) return;") < log.index("this.logEntries =")

    archives = _method_source(text, "loadArchives", "deleteArchive")
    assert archives.index("if (!this.isRequestTargetCurrent(requestTarget)) return;") < archives.index("this.archives =")


def test_agent_confirmation_failure_keeps_pending_actions():
    text = _html()
    assert "if (!r.ok || d.ok === false || d.error)" in text
    assert "throw new Error(d.error || `请求失败（HTTP ${r.status}）`)" in text
    assert "const failed = d.executed?.filter(e => !e.ok).length || 0" in text
    assert "⚠ 已成功 ${succeeded} 项，失败 ${failed} 项" in text


def test_gpu_process_failure_does_not_hide_task_tabs():
    text = _html()
    assert '<div class="detail-tabs" v-pill>' in text
    assert '<template v-else-if="gpuDetail">' not in text
    assert '任务队列和任务配置仍可正常使用' in text
    assert '实时进程刷新失败，当前显示上次成功数据' in text
    assert 'v-else-if="gpuDetail && gpuDetail.processes && gpuDetail.processes.length"' in text
    method = _method_source(text, "loadGpuDetail", "loadPids")
    assert method.index("this.gpuDetail = detail;") < method.index("this.gpuDetailError = '';")


def test_password_dialog_clears_secrets_and_prevents_duplicate_submit():
    text = _html()
    assert 'closePasswordModal()' in text
    assert "this.curPwd = ''" in text
    assert "this.newPwd = ''" in text
    assert "this.confirmPwd = ''" in text
    assert 'pwdChangeBusy: false' in text
    assert "pwdChangeBusy ? '修改中…'" in text


def test_long_mobile_toasts_wrap_inside_viewport():
    text = _html()
    toast_rule = next(line for line in text.splitlines() if line.startswith('.toast {'))
    assert 'max-width: calc(100vw - 32px)' in toast_rule
    assert 'overflow-wrap: anywhere' in toast_rule
    assert 'white-space: nowrap' not in toast_rule


def test_settings_and_new_task_drafts_are_bound_to_selected_server():
    text = _html()
    assert "settingsLoadedTarget: null" in text
    assert "loadedTarget.serverId !== requestTarget.serverId" in text
    assert "loadedTarget.revision !== requestTarget.revision" in text
    assert "当前服务器的设置尚未加载完成，请稍后再保存" in text
    assert "this.newReleaseCommand.trim() || this.newReleaseCommandNote.trim()" in text
    assert "this.newReleaseCommand = '';\n      this.newReleaseCommandNote = '';" in text
    assert "if (!this.isRequestTargetCurrent(requestTarget)) return;" in text


def test_task_deep_link_without_gpu_uses_task_target_instead_of_gpu_zero():
    text = _html()
    assert "const gpuParam = params.get('gpu');" in text
    assert "gpuParam !== null && /^\\d+$/.test(gpuParam)" in text
    assert "Number(params.get('gpu'))" not in text


def test_boot_skeleton_hides_uninitialized_offline_flash():
    text = _html()
    assert 'class="boot-skeleton" v-if="!authChecked || (isLoggedIn && !appReady)"' in text
    assert 'v-else-if="monitorRunning === false && !healthShowsMonitorProblem"' in text
    assert 'monitorRunning: null,' in text
    assert 'authChecked: false,' in text
    assert 'appReady: false,' in text
    assert '@media (prefers-reduced-motion: reduce) { .boot-skel::after { animation: none; display: none; } }' in text
    check_auth = _method_source(text, "checkAuth", "startApp")
    assert "fetch('/api/config')" in check_auth
    assert "this.authChecked = true;" in check_auth
    start_app = _method_source(text, "startApp", "restoreRouteFromHash")
    assert "finally {" in start_app and "this.appReady = true;" in start_app
