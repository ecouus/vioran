#!/usr/bin/env python3
"""Build the static online demo into demo/dist/.

The demo is the real vioran/webui.html with a fake backend (demo/mock-api.js)
loaded in front of it, so every /api request is answered inside the browser.
Each change to the page below must match exactly as many times as expected;
when webui.html changes so a patch no longer applies, the build fails instead
of shipping a demo that silently lost a piece.

Usage: python3 demo/build.py [--out DIR]
"""
import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEMO = ROOT / 'demo'

# Keep in step with _PWA_MANIFEST in vioran/webui.py (tests/test_demo.py checks it),
# but with relative paths: GitHub Pages serves the demo under /vioran/.
MANIFEST = {
    'name': 'Vioran',
    'short_name': 'Vioran',
    'description': 'GPU 服务器监控与任务队列',
    'id': './',
    'start_url': './',
    'scope': './',
    'display': 'standalone',
    'background_color': '#fcfcfd',
    'theme_color': '#fcfcfd',
    'icons': [
        {'src': 'static/icon-192.png', 'sizes': '192x192', 'type': 'image/png', 'purpose': 'any'},
        {'src': 'static/icon-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'any'},
        {'src': 'static/icon-maskable-512.png', 'sizes': '512x512', 'type': 'image/png', 'purpose': 'maskable'},
    ],
}

GITHUB_URL = 'https://github.com/ecouus/vioran'

BANNER = f'''<div class="demo-banner" role="note">
  <span class="demo-banner-tag">演示模式</span>
  <span class="demo-banner-text">数据是模拟的，你的操作只保存在这个浏览器里，不会影响任何服务器</span>
  <span class="demo-banner-links"><button type="button" onclick="vioranDemoReset()">重置演示数据</button><a href="{GITHUB_URL}" target="_blank" rel="noopener">GitHub</a></span>
</div>
'''

STYLE = '''<style>
.demo-banner { position: relative; z-index: 30; display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 6px 12px;
  padding: 7px 64px 7px 16px; font-size: 12.5px; line-height: 1.5; color: var(--fg-2, #475569);
  background: color-mix(in oklch, var(--accent, #2563eb) 9%, var(--bg-1, #fff)); border-bottom: 1px solid var(--border, rgba(0,0,0,.08)); }
.demo-banner-tag { font-weight: 600; color: var(--accent, #2563eb); padding: 1px 8px; border-radius: 999px;
  background: color-mix(in oklch, var(--accent, #2563eb) 14%, transparent); }
.demo-banner-links { display: inline-flex; gap: 12px; }
.demo-banner-links a, .demo-banner-links button { font: inherit; color: var(--accent, #2563eb); background: none; border: 0; padding: 0;
  cursor: pointer; text-decoration: underline; text-underline-offset: 2px; }
.demo-login-hint { font-size: 13px; color: var(--fg-3, #64748b); margin-top: -6px; }
.demo-login-hint code { font-family: var(--font-mono, ui-monospace, monospace); font-size: 12.5px; padding: 1px 6px; border-radius: 6px;
  background: var(--bg-2, #f1f5f9); color: var(--fg-1, #0f172a); user-select: all; }
.demo-note { font-size: 13px; color: var(--fg-3, #64748b); margin: -4px 0 12px; }
@media (max-width: 640px) { .demo-banner { padding-right: 56px; justify-content: flex-start; } .demo-banner-text { flex-basis: 100%; order: 3; } }
</style>
'''

# Lets the page's own templates call the demo reset as $demoReset().
VUE_HOOK = '''<script>
(() => {
  const createApp = Vue.createApp;
  Vue.createApp = (...args) => {
    const app = createApp(...args);
    app.config.globalProperties.$demoReset = () => window.vioranDemoReset();
    return app;
  };
})();
</script>'''

# (old, new, expected count)
PATCHES = [
    # paths: GitHub Pages serves the demo below /vioran/, so nothing may start at the site root
    ('<link rel="manifest" href="/manifest.webmanifest">', '<link rel="manifest" href="manifest.webmanifest">', 1),
    ('href="/static/', 'href="static/', 1),
    ('<script src="/vendor/vue.global.prod.js"></script>',
     '<script src="mock-api.js"></script>\n<script src="vendor/vue.global.prod.js"></script>\n' + VUE_HOOK, 1),
    ('src="/vendor/', 'src="vendor/', 2),
    # no offline cache: a stale copy would hide demo updates
    ("if ('serviceWorker' in navigator) {", 'if (false) {', 1),
    ('<title>', '<meta name="description" content="Vioran 在线演示：GPU 服务器监控与任务排队">\n<title>', 1),
    ('</head>', STYLE + '</head>', 1),
    ('<body>\n', '<body>\n' + BANNER, 1),
    # the login page tells the visitor the password
    ('    <button type="submit" class="login-btn"',
     '    <div class="demo-login-hint">演示密码：<code>vioran</code></div>\n    <button type="submit" class="login-btn"', 1),
    # the password cannot be changed
    ('<div class="modal-title">修改密码</div>',
     '<div class="modal-title">修改密码</div>\n    <div class="demo-note">演示模式下不能修改密码</div>', 1),
    ('v-model="curPwd" type="password"', 'v-model="curPwd" type="password" disabled', 1),
    ('v-model="newPwd" type="password"', 'v-model="newPwd" type="password" disabled', 1),
    ('v-model="confirmPwd" type="password"', 'v-model="confirmPwd" type="password" disabled', 1),
    ('<button class="modal-submit" :disabled="pwdChangeBusy" @click="changePassword()">',
     '<button class="modal-submit" disabled @click="changePassword()">', 1),
    ('<div class="setting-help">所有服务器共用这一个控制台密码</div>',
     '<div class="setting-help">所有服务器共用这一个控制台密码（演示模式下不能修改）</div>', 1),
    # a way back to the starting data, next to logging out
    ('''        <button type="button" class="back-btn" @click="doLogout()">退出登录</button>
      </div>
''', '''        <button type="button" class="back-btn" @click="doLogout()">退出登录</button>
      </div>
      <div class="setting-row setting-row-toggle">
        <div>
          <div class="setting-label">重置演示数据</div>
          <div class="setting-help">清掉你在演示里做的所有改动，回到初始状态</div>
        </div>
        <button type="button" class="back-btn" v-confirm="() => $demoReset()">重置</button>
      </div>
''', 1),
]


def apply_patches(html: str) -> str:
    for old, new, expected in PATCHES:
        found = html.count(old)
        if found != expected:
            raise SystemExit(f'demo build: expected {expected} match(es) of {old[:70]!r}, found {found}')
        html = html.replace(old, new)
    return html


def build(out: Path) -> None:
    html = apply_patches((ROOT / 'vioran' / 'webui.html').read_text(encoding='utf-8'))
    if out.exists():
        shutil.rmtree(out)
    (out / 'vendor').mkdir(parents=True)
    (out / 'static').mkdir()
    (out / 'index.html').write_text(html, encoding='utf-8')
    shutil.copy2(DEMO / 'mock-api.js', out / 'mock-api.js')
    for name in ('vue.global.prod.js', 'marked.min.js', 'purify.min.js'):
        shutil.copy2(ROOT / 'vendor' / name, out / 'vendor' / name)
    for path in sorted((ROOT / 'static').glob('*.png')):
        shutil.copy2(path, out / 'static' / path.name)
    (out / 'manifest.webmanifest').write_text(json.dumps(MANIFEST, ensure_ascii=False, indent=2), encoding='utf-8')
    # GitHub Pages: serve files as they are, without Jekyll
    (out / '.nojekyll').write_text('', encoding='utf-8')


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--out', type=Path, default=DEMO / 'dist')
    args = parser.parse_args(argv)
    build(args.out)
    print(f'demo built in {args.out}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
