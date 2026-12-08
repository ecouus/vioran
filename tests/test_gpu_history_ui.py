from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
HTML = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')


def test_overview_has_no_sparklines_history_lives_in_gpu_detail():
    # The overview shows current figures only; curves are on the GPU detail page.
    for gone in ('loadMetricHistory', 'prefillMetricHistory', 'sparkPath', 'pushMetric', 'metricHistory', 'dash-spark'):
        assert gone not in HTML
    assert "/api/metrics/history?range=${range}" in HTML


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


def test_gpu_detail_opens_on_task_queue_with_a_short_chart():
    show = HTML[HTML.index('async showGpuDetail(idx) {'):]
    show = show[:show.index('\n\t    },')]
    assert "this.gpuDetailTab = 'tasks';" in show
    assert 'this.refreshReleaseCommands()' in show
    # A saved link to the processes tab still opens it.
    assert "if (['processes', 'tasks', 'taskSettings'].includes(sub2))" in HTML
    assert 'h = w < 480 ? 130 : 150;' in HTML
