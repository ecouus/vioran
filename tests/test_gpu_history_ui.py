from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
HTML = (ROOT_DIR / 'webui.html').read_text(encoding='utf-8')


def test_dashboard_sparklines_are_prefilled_from_server_history():
    assert "/api/metrics/history?range=30m" in HTML
    assert 'async loadMetricHistory()' in HTML
    assert 'prefillMetricHistory(data)' in HTML
    # app start, polling start and server switch all load the history
    assert "this.fetchSysinfo(), this.loadMetricHistory()" in HTML
    assert 'sparkPath(key, area = false)' in HTML


def test_gpu_detail_has_history_chart_with_ranges_and_tooltip():
    assert 'id="gpuHistoryChart"' in HTML
    for label in ('30分钟', '6小时', '24小时', '7天'):
        assert f"label:'{label}'" in HTML
    assert 'class="gpu-chart-svg"' in HTML
    assert 'gpu-chart-tip' in HTML
    assert '@pointermove="onGpuChartMove"' in HTML
    assert '暂无历史数据' in HTML
    assert 'async loadGpuHistory()' in HTML
    assert 'setGpuHistoryRange(key)' in HTML
    # refetch is throttled while the page stays open
    assert 'Date.now() - this.gpuHistoryAt > 30000' in HTML


def test_gpu_detail_processes_show_memory_share_bar():
    assert 'class="proc-mem-bar"' in HTML
    assert 'procMemShare(p)' in HTML
    assert 'gpuDetailProcessesSorted' in HTML
