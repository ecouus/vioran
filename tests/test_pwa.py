import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))
from vioran.enrollment import BOOTSTRAP_BUNDLE_FILES
from vioran.webui import create_app

HTML = (ROOT_DIR / 'vioran' / 'webui.html').read_text(encoding='utf-8')
ICON_FILES = ('icon-192.png', 'icon-512.png', 'icon-maskable-512.png', 'apple-touch-icon.png')


@pytest.fixture
def client(tmp_path):
    (tmp_path / 'runtime').mkdir()
    shutil.copyfile(ROOT_DIR / 'vioran' / 'webui.html', tmp_path / 'webui.html')
    shutil.copytree(ROOT_DIR / 'vendor', tmp_path / 'vendor')
    shutil.copytree(ROOT_DIR / 'static', tmp_path / 'static')
    app = create_app(script_dir=str(tmp_path), start_background=False)
    app.config['TESTING'] = True
    app.config['SECRET_KEY'] = 'test-secret-key'
    return app.test_client()


def test_manifest_is_public_and_describes_the_app(client):
    r = client.get('/manifest.webmanifest')
    assert r.status_code == 200
    assert r.mimetype == 'application/manifest+json'
    data = json.loads(r.get_data(as_text=True))
    assert data['name'] == 'Vioran'
    assert data['short_name'] == 'Vioran'
    assert data['start_url'] == '/'
    assert data['display'] == 'standalone'
    sizes = {(i['sizes'], i['purpose']) for i in data['icons']}
    assert ('192x192', 'any') in sizes
    assert ('512x512', 'any') in sizes
    assert ('512x512', 'maskable') in sizes
    for icon in data['icons']:
        assert client.get(icon['src']).status_code == 200


def test_icons_are_public_pngs_with_long_cache(client):
    for name in ICON_FILES:
        r = client.get(f'/static/{name}')
        assert r.status_code == 200
        assert r.mimetype == 'image/png'
        assert r.data.startswith(b'\x89PNG')
        assert r.headers['Cache-Control'].endswith('max-age=31536000')


def test_static_route_only_serves_listed_files(client):
    assert client.get('/static/unknown.png').status_code == 404
    assert client.get('/static/sw.js').status_code == 404
    assert client.get('/static/../webui.py').status_code == 404


def test_service_worker_is_served_at_root_scope(client):
    r = client.get('/sw.js')
    assert r.status_code == 200
    assert r.mimetype in ('text/javascript', 'application/javascript')
    assert r.headers['Service-Worker-Allowed'] == '/'
    assert 'no-cache' in r.headers['Cache-Control']


def test_service_worker_never_touches_api_calls():
    source = (ROOT_DIR / 'static' / 'sw.js').read_text(encoding='utf-8')
    assert "startsWith('/api/')" in source
    # The /api/ bypass must come before any respondWith, so nothing is cached.
    assert source.index("startsWith('/api/')") < source.index('respondWith')
    assert 'cache.put' not in source
    assert '连不上服务器' in (ROOT_DIR / 'static' / 'offline.html').read_text(encoding='utf-8')


def test_offline_page_is_public(client):
    r = client.get('/static/offline.html')
    assert r.status_code == 200
    assert '连不上服务器，请检查网络' in r.get_data(as_text=True)


def test_packaging_includes_pwa_files():
    for name in (*ICON_FILES, 'offline.html', 'sw.js'):
        assert f'static/{name}' in BOOTSTRAP_BUNDLE_FILES
        assert (ROOT_DIR / 'static' / name).is_file()
    assert '    static\n' in (ROOT_DIR / 'manage.sh').read_text(encoding='utf-8')


def test_head_has_install_tags():
    assert '<link rel="manifest" href="/manifest.webmanifest">' in HTML
    assert 'viewport-fit=cover' in HTML
    assert 'name="theme-color"' in HTML and '(prefers-color-scheme: dark)' in HTML
    assert 'name="apple-mobile-web-app-capable"' in HTML
    assert 'name="apple-mobile-web-app-status-bar-style"' in HTML
    assert 'name="apple-mobile-web-app-title"' in HTML
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">' in HTML
    assert "navigator.serviceWorker.register('/sw.js'" in HTML


def test_mobile_bottom_tab_bar_markup():
    assert 'class="tab-icon"' in HTML
    assert 'class="tab-label"' in HTML
    assert '--tabbar-h' in HTML
    assert 'env(safe-area-inset-bottom)' in HTML
    assert 'ref="tabsBar"' in HTML
    assert "getComputedStyle(bar).position === 'fixed'" in HTML
