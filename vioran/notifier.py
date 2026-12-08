import base64
import hashlib
import hmac
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from vioran.event_store import record_notification_event
from vioran.storage import ensure_private_file


CHANNELS = ('serverchan', 'bark', 'webhook')

WEBHOOK_FORMAT_LABELS = {
    'json': '通用 JSON',
    'feishu': '飞书',
    'dingtalk': '钉钉',
    'wecom': '企业微信',
    'slack': 'Slack',
    'discord': 'Discord',
}
WEBHOOK_FORMATS = tuple(WEBHOOK_FORMAT_LABELS)
# Each service needs its own message shape, but their webhook hosts are
# fixed, so the shape is picked from the URL; anything else gets plain JSON.
_WEBHOOK_HOSTS = {
    'feishu': ('open.feishu.cn', 'open.larksuite.com'),
    'dingtalk': ('oapi.dingtalk.com',),
    'wecom': ('qyapi.weixin.qq.com',),
    'slack': ('hooks.slack.com',),
    'discord': ('discord.com', 'discordapp.com'),
}


def detect_webhook_format(url: str) -> str:
    host = (urllib.parse.urlsplit(str(url).strip()).hostname or '').lower()
    for fmt, hosts in _WEBHOOK_HOSTS.items():
        if any(host == h or host.endswith('.' + h) for h in hosts):
            return fmt
    return 'json'


# Each channel entry may carry a note and an on/off switch.  Older configs
# store Server Chan keys as bare strings and Bark/Webhook entries without
# those fields; both mean "enabled, no note".

def _entry_meta(item: dict) -> dict:
    return {
        'note': str(item.get('note') or '').strip(),
        'enabled': item.get('enabled', True) is not False,
    }


def serverchan_entries(cfg: dict) -> list:
    raw = list(cfg.get('serverchan_keys', []))
    legacy = str(cfg.get('sendkey', '') or '').strip()
    if legacy:
        raw.insert(0, legacy)
    entries, seen = [], set()
    for item in raw:
        item = {'key': item} if isinstance(item, str) else item
        if not isinstance(item, dict):
            continue
        key = str(item.get('key', '')).strip()
        if key and key not in seen:
            seen.add(key)
            entries.append({'key': key, **_entry_meta(item)})
    return entries


def bark_entries(cfg: dict) -> list:
    entries = []
    for item in cfg.get('bark_configs', []):
        if not isinstance(item, dict):
            continue
        url, key = str(item.get('url', '')).strip(), str(item.get('key', '')).strip()
        if url and key:
            entries.append({'url': url, 'key': key, **_entry_meta(item)})
    return entries


def webhook_entries(cfg: dict) -> list:
    entries = []
    for item in cfg.get('webhook_configs', []):
        if not isinstance(item, dict):
            continue
        url = str(item.get('url', '')).strip()
        fmt = item.get('format') or 'auto'
        if fmt == 'auto':
            fmt = detect_webhook_format(url)
        if url and fmt in WEBHOOK_FORMATS:
            entries.append({'url': url, 'format': fmt,
                            'secret': str(item.get('secret', '') or '').strip(), **_entry_meta(item)})
    return entries


def channel_enabled(cfg: dict, channel: str) -> bool:
    switches = cfg.get('notify_channels_enabled')
    return not isinstance(switches, dict) or switches.get(channel, True) is not False


def _active(cfg: dict, channel: str, entries: list) -> list:
    return [e for e in entries if e['enabled']] if channel_enabled(cfg, channel) else []


def _serverchan_keys(cfg: dict) -> list:
    return _active(cfg, 'serverchan', serverchan_entries(cfg))


def _bark_configs(cfg: dict) -> list:
    return _active(cfg, 'bark', bark_entries(cfg))


def _webhook_configs(cfg: dict) -> list:
    return _active(cfg, 'webhook', webhook_entries(cfg))


def _with_note(label: str, note: str, detail: str) -> str:
    return f'{label} · {note} · {detail}' if note else f'{label} · {detail}'


def _mask_tail(value: str, *, keep: int = 3) -> str:
    value = value.strip()
    if not value:
        return ''
    if len(value) <= keep:
        return '***'
    return f'***{value[-keep:]}'


def _serverchan_hint(key: str) -> str:
    return 'SCT···' + key[-3:] if len(key) >= 3 else key


def _bark_hint(url: str, key: str) -> str:
    domain = url.rstrip('/').split('//')[-1]
    return f'{domain} · {_mask_tail(key)}'


def _webhook_hint(url: str, fmt: str, note: str = '') -> str:
    # Webhook URLs usually embed the token in the path or query, so only the
    # host is ever shown.
    host = urllib.parse.urlsplit(url.strip()).netloc or '?'
    return _with_note(f'Webhook · {WEBHOOK_FORMAT_LABELS.get(fmt, fmt)}', note, host)


def _serverchan_keys_from_env(environ: dict = None) -> list:
    environ = os.environ if environ is None else environ
    keys = [k.strip() for k in environ.get('SERVERCHAN_KEYS', '').split(',') if k.strip()]
    legacy = environ.get('SENDKEY', '').strip()
    if legacy and legacy not in keys:
        keys.insert(0, legacy)
    return keys


def _bark_configs_from_env(environ: dict = None) -> list:
    environ = os.environ if environ is None else environ
    configs = []
    for item in environ.get('BARK_CONFIGS', '').split(','):
        parts = item.strip().split('|', 1)
        if len(parts) != 2:
            continue
        url, key = parts[0].strip(), parts[1].strip()
        if url and key:
            configs.append({'url': url, 'key': key})
    return configs


def effective_channel_config(cfg: dict, *, environ: dict = None) -> dict:
    """Merge runtime environment channels over persisted SQLite settings."""
    environ = os.environ if environ is None else environ
    effective = {
        'sendkey': cfg.get('sendkey', ''),
        'serverchan_keys': list(cfg.get('serverchan_keys', [])),
        'bark_configs': list(cfg.get('bark_configs', [])),
        'webhook_configs': list(cfg.get('webhook_configs', [])),
        'notify_channels_enabled': dict(cfg.get('notify_channels_enabled') or {}),
        'display_hostname': str(cfg.get('display_hostname') or '').strip(),
    }
    if cfg.get('notification_channels_source') == 'config':
        return effective

    env_serverchan = _serverchan_keys_from_env(environ)
    env_bark = _bark_configs_from_env(environ)

    if env_serverchan:
        effective['sendkey'] = ''
        effective['serverchan_keys'] = env_serverchan
    if env_bark:
        effective['bark_configs'] = env_bark
    return effective


def channel_summary(cfg: dict, *, environ: dict = None) -> dict:
    environ = os.environ if environ is None else environ
    env_serverchan = _serverchan_keys_from_env(environ)
    env_bark = _bark_configs_from_env(environ)
    effective = effective_channel_config(cfg, environ=environ)
    return {
        'env_serverchan_count': len(env_serverchan),
        'env_bark_count': len(env_bark),
        'env_active': bool(env_serverchan or env_bark),
        'effective_serverchan_count': len(_serverchan_keys(effective)),
        'effective_bark_count': len(_bark_configs(effective)),
        'effective_webhook_count': len(_webhook_configs(effective)),
        'env_serverchan_keys': env_serverchan,
        'env_bark_configs': env_bark,
        'env_channel_details': [
            {'channel': 'serverchan', 'label': f'Server Chan · {_serverchan_hint(key)}'}
            for key in env_serverchan
        ] + [
            {'channel': 'bark', 'label': f'Bark · {_bark_hint(item["url"], item["key"])}'}
            for item in env_bark
        ],
    }


def public_channel_summary(cfg: dict, *, environ: dict = None) -> dict:
    """Return notification state without credentials or identifying key fragments.

    This is for data that crosses an Agent/controller or LLM boundary.  The
    richer ``channel_summary`` remains available to the local, authenticated
    configuration UI, but must not be used by Agent tools or remote APIs.
    """
    summary = channel_summary(cfg, environ=environ)
    return {
        key: summary[key]
        for key in (
            'env_active',
            'env_serverchan_count',
            'env_bark_count',
            'effective_serverchan_count',
            'effective_bark_count',
            'effective_webhook_count',
        )
    }


def has_any_channel(cfg: dict) -> bool:
    return bool(_serverchan_keys(cfg) or _bark_configs(cfg) or _webhook_configs(cfg))


def _send_serverchan(key: str, title: str, content: str, note: str = '') -> dict:
    hint = _serverchan_hint(key)
    # urllib instead of curl: the key must not appear in the process list
    url = f'https://sctapi.ftqq.com/{key}.send'
    try:
        body = urllib.parse.urlencode({'title': title, 'desp': content}).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={'Content-Type': 'application/x-www-form-urlencoded'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            http_status = resp.status
        success = (http_status == 200)
    except urllib.error.HTTPError as e:
        http_status = e.code
        success = False
    except Exception:
        http_status = 0
        success = False
    return {
        'channel': 'serverchan',
        'channel_hint': _with_note('Server Chan', note, hint),
        'send_success': success,
        'http_status': http_status,
    }


def _send_bark(url: str, key: str, title: str, content: str, note: str = '') -> dict:
    base = url.rstrip('/')
    hint = _with_note('Bark', note, _bark_hint(base, key))
    try:
        post_data = json.dumps({
            'device_key': key,
            'title': title,
            'body': content,
        }).encode()
        req = urllib.request.Request(
            f'{base}/push',
            data=post_data,
            headers={'Content-Type': 'application/json'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            http_status = resp.status
        success = (http_status == 200)
    except urllib.error.HTTPError as e:
        http_status = e.code
        success = False
    except Exception:
        http_status = 0
        success = False
    return {
        'channel': 'bark',
        'channel_hint': hint,
        'send_success': success,
        'http_status': http_status,
    }


_HEADING_RE = re.compile(r'^[ \t]{0,3}#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$', re.MULTILINE)
_CARD_COLORS = {
    'warn': 'red', 'crash': 'red', 'stop': 'orange', 'admin_stop': 'orange', 'pid': 'orange',
    'found': 'orange', 'recover': 'green', 'boot': 'green',
}


def _card_markdown(content: str) -> str:
    """Fit our Markdown to Feishu card markdown, which has no '#' headings.

    The leading heading repeats the title shown in the card header, so it is
    dropped; other headings become bold lines.
    """
    body = content.lstrip('\n')
    first = body.split('\n', 1)
    if first and _HEADING_RE.fullmatch(first[0]):
        body = first[1].lstrip('\n') if len(first) > 1 else ''
    return _HEADING_RE.sub(r'**\1**', body).strip()


def _slack_mrkdwn(content: str) -> str:
    # Slack uses *bold* and has no headings.
    text = _HEADING_RE.sub(r'**\1**', content)
    return re.sub(r'\*\*(.+?)\*\*', r'*\1*', text)


def _webhook_request(fmt: str, url: str, secret: str, title: str, content: str,
                     event_type: str) -> tuple:
    """Return (url, json body) in the shape each service expects."""
    if fmt == 'feishu':
        body = {
            'msg_type': 'interactive',
            'card': {
                'config': {'wide_screen_mode': True},
                'header': {
                    'title': {'tag': 'plain_text', 'content': title},
                    'template': _CARD_COLORS.get(event_type, 'blue'),
                },
                'elements': [{'tag': 'markdown', 'content': _card_markdown(content) or title}],
            },
        }
        if secret:
            ts = str(int(time.time()))
            sign = hmac.new(f'{ts}\n{secret}'.encode(), b'', hashlib.sha256).digest()
            body.update(timestamp=ts, sign=base64.b64encode(sign).decode())
        return url, body
    if fmt == 'dingtalk':
        if secret:
            ts = str(int(time.time() * 1000))
            sign = hmac.new(secret.encode(), f'{ts}\n{secret}'.encode(), hashlib.sha256).digest()
            sep = '&' if '?' in url else '?'
            url = f'{url}{sep}timestamp={ts}&sign={urllib.parse.quote_plus(base64.b64encode(sign).decode())}'
        return url, {'msgtype': 'markdown', 'markdown': {'title': title, 'text': f'### {title}\n\n{content}'}}
    if fmt == 'wecom':
        # WeCom rejects markdown bodies over 4096 bytes.
        text = f'### {title}\n\n{content}'.encode()[:4000].decode(errors='ignore')
        return url, {'msgtype': 'markdown', 'markdown': {'content': text}}
    if fmt == 'slack':
        return url, {'text': f'*{title}*\n{_slack_mrkdwn(content)}'}
    if fmt == 'discord':
        return url, {'content': f'**{title}**\n{content}'[:2000]}
    return url, {
        'title': title,
        'content': content,
        'event_type': event_type,
        'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
    }


def _webhook_body_ok(fmt: str, raw: bytes) -> bool:
    # Feishu, DingTalk and WeCom answer HTTP 200 even on errors and put the
    # real result in the body.
    if fmt not in ('feishu', 'dingtalk', 'wecom'):
        return True
    try:
        data = json.loads(raw.decode('utf-8', errors='replace') or '{}')
    except ValueError:
        return False
    if fmt == 'feishu':
        return data.get('code', data.get('StatusCode', -1)) == 0
    return data.get('errcode', -1) == 0


def _send_webhook(item: dict, title: str, content: str, event_type: str) -> dict:
    fmt = item.get('format', 'json')
    url = str(item.get('url', '')).strip()
    hint = _webhook_hint(url, fmt, str(item.get('note') or '').strip())
    try:
        target, body = _webhook_request(
            fmt, url, str(item.get('secret', '') or '').strip(), title, content, event_type)
        req = urllib.request.Request(
            target,
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json; charset=utf-8', 'User-Agent': 'vioran'},
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            http_status = resp.status
            raw = resp.read(65536)
        success = 200 <= http_status < 300 and _webhook_body_ok(fmt, raw)
    except urllib.error.HTTPError as e:
        http_status = e.code
        success = False
    except Exception:
        http_status = 0
        success = False
    return {
        'channel': 'webhook',
        'channel_hint': hint,
        'send_success': success,
        'http_status': http_status,
    }


def sync_env_to_config(config_path: str) -> None:
    """Backward-compatible no-op: env channels are runtime-only and are not persisted."""
    ensure_private_file(config_path)


def send_all(cfg: dict, title: str, content: str,
             log_file: str = None, event_type: str = 'info') -> list:
    """Send notifications, then persist their results outside the network calls."""
    now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    results = []

    for e in _serverchan_keys(cfg):
        results.append(_send_serverchan(e['key'], title, content, e['note']))

    for b in _bark_configs(cfg):
        results.append(_send_bark(b['url'], b['key'], title, content, b['note']))

    for w in _webhook_configs(cfg):
        results.append(_send_webhook(w, title, content, event_type))

    if log_file:
        record_notification_event(
            log_file,
            occurred_at=now,
            event_type=event_type,
            title=title,
            content=content,
            deliveries=results,
        )

    return results
