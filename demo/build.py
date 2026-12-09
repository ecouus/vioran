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

# The popover a click on the "演示" badge opens; it lives outside the Vue app.
POPOVER = f'''<div id="demo-pop" class="demo-pop" role="dialog" aria-label="演示模式说明" hidden>
  <div class="demo-pop-title">演示模式</div>
  <p class="demo-pop-text">数据是模拟的。你在这里做的改动只保存在当前浏览器，不会影响任何服务器；清除网站数据后恢复初始状态。</p>
  <div class="demo-pop-actions">
    <button type="button" class="demo-pop-reset" id="demo-pop-reset">重置演示数据</button>
    <a href="{GITHUB_URL}" target="_blank" rel="noopener">GitHub ↗</a>
  </div>
</div>
<script>
(() => {{
  const pop = document.getElementById('demo-pop');
  const reset = document.getElementById('demo-pop-reset');
  let anchor = null, armTimer = null;
  const disarm = () => {{ clearTimeout(armTimer); reset.classList.remove('is-armed'); reset.textContent = '重置演示数据'; }};
  const close = () => {{ pop.hidden = true; anchor = null; disarm(); }};
  const place = () => {{
    if (!anchor) return;
    const r = anchor.getBoundingClientRect();
    const w = pop.offsetWidth;
    pop.style.left = Math.max(8, Math.min(r.left, innerWidth - w - 8)) + 'px';
    pop.style.top = (r.bottom + 8) + 'px';
  }};
  window.vioranDemoInfo = event => {{
    const target = event && event.currentTarget;
    if (!pop.hidden && anchor === target) {{ close(); return; }}
    anchor = target;
    pop.hidden = false;
    place();
  }};
  // the same two-tap confirm as the console's own dangerous buttons
  reset.addEventListener('click', () => {{
    if (reset.classList.contains('is-armed')) {{ window.vioranDemoReset(); return; }}
    reset.classList.add('is-armed');
    reset.textContent = '再点一次确认重置';
    armTimer = setTimeout(disarm, 3000);
  }});
  document.addEventListener('pointerdown', e => {{
    if (!pop.hidden && !pop.contains(e.target) && !(anchor && anchor.contains(e.target))) close();
  }}, true);
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape') close(); }});
  addEventListener('resize', close);
  addEventListener('scroll', place, {{passive: true}});
}})();
</script>
'''

BADGE = '<button type="button" class="demo-badge" title="演示模式说明" @click.stop="$demoInfo($event)">演示</button>'

STYLE = '''<style>
.demo-badge { align-self: center; font: 600 11px/1 var(--font-sans, system-ui, sans-serif); letter-spacing: .02em; padding: 3px 7px;
  border-radius: var(--radius-pill, 999px); border: 1px solid color-mix(in oklch, var(--accent, #2563eb) 30%, transparent);
  color: var(--accent, #2563eb); background: color-mix(in oklch, var(--accent, #2563eb) 8%, transparent); cursor: pointer; }
.demo-badge:hover { background: color-mix(in oklch, var(--accent, #2563eb) 14%, transparent); }
.demo-pop { position: fixed; z-index: 1000; width: min(300px, calc(100vw - 16px)); padding: 14px 16px; border-radius: var(--radius-lg, 10px);
  background: var(--bg-1, #fff); color: var(--fg-1, #0f172a); border: 1px solid var(--border-default, #e2e8f0); box-shadow: var(--shadow-lg, 0 12px 40px rgba(0,0,0,.18)); }
.demo-pop[hidden] { display: none; }
.demo-pop-title { font-weight: 700; font-size: 14px; margin-bottom: 6px; }
.demo-pop-text { font-size: 13px; line-height: 1.6; color: var(--fg-2, #475569); margin: 0 0 12px; }
.demo-pop-actions { display: flex; align-items: center; justify-content: space-between; gap: 12px; font-size: 13px; }
.demo-pop-actions a { color: var(--accent, #2563eb); text-decoration: none; }
.demo-pop-reset { font: inherit; padding: 6px 12px; border-radius: var(--radius-md, 8px); cursor: pointer;
  border: 1px solid var(--border-default, #e2e8f0); background: var(--bg-2, #f1f5f9); color: var(--fg-1, #0f172a); }
.demo-pop-reset.is-armed { background: var(--danger-fg, #dc2626); border-color: transparent; color: #fff; }
.sl-form .demo-login-hint { margin: 0 0 2px; }
.demo-login-hint { font-size: 13px; color: var(--fg-3, #64748b); margin-top: -6px; }
.demo-login-hint code { font-family: var(--font-mono, ui-monospace, monospace); font-size: 12.5px; padding: 1px 6px; border-radius: 6px;
  background: var(--bg-2, #f1f5f9); color: var(--fg-1, #0f172a); user-select: all; }
.demo-note { font-size: 13px; color: var(--fg-3, #64748b); margin: -4px 0 12px; }
</style>
'''

# Lets the page's own templates call the demo reset as $demoReset().
VUE_HOOK = '''<script>
(() => {
  const createApp = Vue.createApp;
  Vue.createApp = (...args) => {
    const app = createApp(...args);
    app.config.globalProperties.$demoReset = () => window.vioranDemoReset();
    app.config.globalProperties.$demoInfo = event => window.vioranDemoInfo(event);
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
    ('</body>', POPOVER + '</body>', 1),
    # a small "演示" badge next to every Vioran wordmark (loading skeleton, login card, header)
    ('<span class="brand-name-main">Vioran</span>', '<span class="brand-name-main">Vioran</span>' + BADGE, 3),
    # the login page tells the visitor the password
    ('    <button type="submit" class="login-btn"',
     '    <div class="demo-login-hint">演示密码：<code>vioran</code></div>\n    <button type="submit" class="login-btn"', 1),
    ('      <morph-button :mode="loginBtnMode"></morph-button>',
     '      <div class="demo-login-hint">演示密码：<code>vioran</code></div>\n      <morph-button :mode="loginBtnMode"></morph-button>', 1),
    ('        </svg>\n      </div>\n      <h1 class="sl-heading">登录控制台</h1>',
     '        </svg>\n        ' + BADGE + '\n      </div>\n      <h1 class="sl-heading">登录控制台</h1>', 1),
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
