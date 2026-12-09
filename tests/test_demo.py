"""The online demo (demo/): its build still applies to webui.html, and its fake
backend answers every API path the page calls."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'demo'))

import build as demo_build  # noqa: E402
from vioran import webui  # noqa: E402

WEBUI_HTML = (ROOT / 'vioran' / 'webui.html').read_text(encoding='utf-8')

# One sample request for every API path the page refers to, keyed by the path
# as it appears in webui.html (up to the first template or query part).
# A new path in the page fails test_every_page_api_path_has_a_sample until the
# demo backend handles it and it is listed here.
SAMPLES = {
    '/api/agent/chat': [('POST', '/api/agent/chat', {'session_id': 's1', 'message': '哪张卡空闲'})],
    '/api/agent/chat/stream': [('POST', '/api/agent/chat/stream', {'session_id': 's1', 'message': '清理已完成的任务'})],
    '/api/agent/config': [('GET', '/api/agent/config', None), ('POST', '/api/agent/config', {'agent_enabled': True})],
    '/api/agent/confirm': [('POST', '/api/agent/confirm', {'session_id': 's1', 'approved': [], 'rejected': []})],
    '/api/agent/session/': [('DELETE', '/api/agent/session/s1', None)],
    '/api/auth/login': [('POST', '/api/auth/login', {'password': 'vioran'})],
    '/api/auth/logout': [],  # covered by test_login_and_logout: logging out here would end the session
    '/api/autostart': [('GET', '/api/autostart', None), ('POST', '/api/autostart', {'enabled': False})],
    '/api/config': [('GET', '/api/config', None), ('GET', '/api/servers/srv_8a100/config', None)],
    '/api/enrollments': [('GET', '/api/enrollments', None), ('POST', '/api/enrollments', {'name': 'x'})],
    '/api/enrollments/': [('DELETE', '/api/enrollments/enr_1', None)],
    '/api/gpu/': [('GET', '/api/gpu/0/processes', None), ('GET', '/api/servers/srv_8a100/gpu/7/processes', None)],
    '/api/health/details': [('GET', '/api/health/details', None)],
    '/api/log': [('GET', '/api/log', None)],
    '/api/log/archives': [('GET', '/api/log/archives', None)],
    '/api/log/archives/': [('DELETE', '/api/log/archives/log_20261201.json.gz', None)],
    '/api/log/clear': [('POST', '/api/log/clear', {})],
    '/api/metrics/history': [('GET', f'/api/metrics/history?range={r}', None) for r in ('30m', '6h', '24h', '7d')],
    '/api/notify/test': [('POST', '/api/notify/test', {})],
    '/api/pids/add': [('POST', '/api/pids/add', {'pid': 4242, 'note': 'demo'})],
    '/api/pids/clear-dead': [('POST', '/api/pids/clear-dead', {})],
    '/api/pids/remove': [('POST', '/api/pids/remove', {'pid': 4242})],
    '/api/release-commands/': [('GET', '/api/release-commands/{running}/log?offset=-1', None),
                               ('GET', '/api/release-commands/{running}/log?download=1', None)],
    '/api/release-commands/add': [('POST', '/api/release-commands/add', {'command': 'sleep 30', 'note': 'n', 'target_gpus': [3]})],
    '/api/release-commands/cancel': [('POST', '/api/release-commands/cancel', {'id': '{running}'})],
    '/api/release-commands/clear': [('POST', '/api/release-commands/clear', {'scope': 'finished'})],
    '/api/release-commands/edit': [('POST', '/api/release-commands/edit', {'id': '{paused}', 'command': 'python bench.py'})],
    '/api/release-commands/pause': [('POST', '/api/release-commands/pause', {'id': '{paused}', 'paused': False})],
    '/api/release-commands/remove': [('POST', '/api/release-commands/remove', {'id': '{pending}'})],
    '/api/release-commands/reorder': [('POST', '/api/release-commands/reorder',
                                       {'source_id': '{pending}', 'target_id': '{paused}', 'position': 'after'})],
    '/api/release-commands/requeue': [('POST', '/api/release-commands/requeue', {'id': '{failed}'})],
    '/api/release-commands/start-now': [('POST', '/api/release-commands/start-now', {'id': '{pending}'})],
    '/api/servers': [('GET', '/api/servers', None)],
    '/api/servers/refresh': [('POST', '/api/servers/refresh', {})],
    '/api/servers/': [('PUT', '/api/servers/srv_8a100', {'name': 'a100-renamed'}), ('POST', '/api/servers/srv_8a100/test', {}),
                      ('GET', '/api/servers/srv_8a100/state', None)],
    '/api/settings': [('POST', '/api/settings', {'check_interval': 60})],
    '/api/settings/export': [('GET', '/api/settings/export', None)],
    '/api/settings/import': [('POST', '/api/settings/import?dry_run=1', {})],
    '/api/state': [('GET', '/api/state', None)],
    '/api/sysinfo': [('GET', '/api/sysinfo', None)],
    '/api/sysinfo/cpu': [('GET', '/api/sysinfo/cpu', None)],
    '/api/sysinfo/memory': [('GET', '/api/sysinfo/memory', None)],
    # path prefixes the page uses to decide which requests go to the selected server
    '/api/gpu': [], '/api/pids': [], '/api/release-commands': [],
}

# Runs demo/mock-api.js in Node with just enough of a browser around it.
HARNESS = r'''
import { readFileSync } from 'node:fs';
const store = new Map();
globalThis.window = globalThis;
globalThis.localStorage = {getItem: k => store.has(k) ? store.get(k) : null, setItem: (k, v) => store.set(k, String(v)),
  removeItem: k => store.delete(k), clear: () => store.clear()};
globalThis.location = new URL('https://demo.example/vioran/');
globalThis.location.reload = () => {};
new Function(readFileSync(process.argv[2], 'utf8'))();
const calls = JSON.parse(readFileSync(process.argv[3], 'utf8'));
const call = async (method, path, body) => {
  const r = await window.fetch(path, body == null ? {method} : {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const text = await r.text();
  let json = null; try { json = JSON.parse(text); } catch (e) {}
  return {status: r.status, json, text: text.slice(0, 300)};
};
const results = {};
results.before_login = await call('GET', '/api/state');
results.wrong_password = await call('POST', '/api/auth/login', {password: 'nope'});
results.login = await call('POST', '/api/auth/login', {password: 'vioran'});
const state = (await call('GET', '/api/state')).json;
const pick = pred => (state.release_commands.find(pred) || {}).id;
const ids = {running: pick(t => t.status === 'running'), pending: pick(t => t.status === 'pending' && !t.paused),
  paused: pick(t => t.paused), failed: pick(t => t.status === 'failed')};
const fill = v => JSON.parse(JSON.stringify(v ?? null).replace(/\{(running|pending|paused|failed)\}/g, (_, k) => ids[k]));
results.calls = [];
for (const [method, path, body] of calls) {
  const r = await call(method, fill(path), fill(body));
  results.calls.push({method, path: fill(path), status: r.status, error: r.json && r.json.error, text: r.text});
}
results.password = await call('POST', '/api/settings', {current_password: 'vioran', new_password: 'x'});
results.logout = await call('POST', '/api/auth/logout', {});
results.after_logout = await call('GET', '/api/config');
console.log(JSON.stringify(results));
'''


def _node():
    node = shutil.which('node')
    if not node:
        pytest.skip('node is not installed')
    return node


def _run_mock(tmp_path, calls):
    harness = tmp_path / 'harness.mjs'
    harness.write_text(HARNESS, encoding='utf-8')
    calls_file = tmp_path / 'calls.json'
    calls_file.write_text(json.dumps(calls, ensure_ascii=False), encoding='utf-8')
    proc = subprocess.run([_node(), str(harness), str(ROOT / 'demo' / 'mock-api.js'), str(calls_file)],
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_every_page_api_path_has_a_sample():
    paths = set(re.findall(r"""['"`](/api/[A-Za-z0-9_/\-]*)""", WEBUI_HTML))
    missing = sorted(paths - set(SAMPLES))
    assert not missing, f'webui.html calls API paths the demo does not cover: {missing}'


def test_demo_backend_answers_every_sample(tmp_path):
    calls = [list(c) for samples in SAMPLES.values() for c in samples]
    results = _run_mock(tmp_path, calls)
    for call in results['calls']:
        assert call['status'] < 500, call
        assert call.get('error') != '演示模式下没有这个接口', call
        if call['path'] in ('/api/state', '/api/config', '/api/sysinfo', '/api/servers'):
            assert call['status'] == 200, call


def test_login_and_logout(tmp_path):
    results = _run_mock(tmp_path, [])
    assert results['before_login']['status'] == 401
    assert results['wrong_password']['status'] == 401
    assert results['login']['status'] == 200
    assert results['password']['status'] == 403
    assert results['logout']['status'] == 200
    assert results['after_logout']['status'] == 401


def test_build_applies_to_current_page(tmp_path):
    out = tmp_path / 'dist'
    demo_build.build(out)
    html = (out / 'index.html').read_text(encoding='utf-8')
    assert '<script src="mock-api.js"></script>' in html
    assert html.index('mock-api.js') < html.index('vendor/vue.global.prod.js')
    assert not re.search(r'''(src|href)=["']/''', html), 'paths must be relative for GitHub Pages'
    for name in ('mock-api.js', 'vendor/vue.global.prod.js', 'static/icon-192.png', 'manifest.webmanifest', '.nojekyll'):
        assert (out / name).exists(), name


def test_manifest_matches_the_real_one():
    def relative(value):
        if isinstance(value, dict):
            return {k: relative(v) for k, v in value.items()}
        if isinstance(value, list):
            return [relative(v) for v in value]
        if isinstance(value, str) and value.startswith('/'):
            return './' if value == '/' else value[1:]
        return value
    assert demo_build.MANIFEST == relative(webui._PWA_MANIFEST)
