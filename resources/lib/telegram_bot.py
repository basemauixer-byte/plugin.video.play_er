"""Bot configuration shared by notifications, backup and command handling."""

import json
from pathlib import Path


RICH_REJECTION = (400, 404)


def card_banner(addon):
    import xbmcvfs

    root = Path(xbmcvfs.translatePath(addon.getAddonInfo('path')))
    path = root / 'resources' / 'icons' / 'TELE-ACC.webp'
    try:
        data = path.read_bytes()
    except OSError:
        return None
    return (path.name, data, 'image/webp') if data else None


def credentials(addon):
    if addon.getSetting('enable_telegram_notifications').strip().lower() not in ('true', '1', 'yes', 'on'):
        return '', ''
    return (addon.getSetting('telegram_bot_token').strip(),
            addon.getSetting('telegram_chat_id').strip())


def endpoint(token, method):
    return f'https://api.telegram.org/bot{token}/{method}'


def request(session, token, method, *, files=None, **data):
    read_timeout = max(10, data.get('timeout', 0) + 3) if method == 'getUpdates' else 10
    http_timeout = (5, read_timeout)
    if files:
        form = {key: value if isinstance(value, str) else json.dumps(value) for key, value in data.items()}
        response = session.post(endpoint(token, method), data=form, files=files, timeout=http_timeout)
    else:
        response = session.post(endpoint(token, method), json=data, timeout=http_timeout)
    try:
        result = response.json()
    except ValueError:
        result = None
    return response.status_code, result if isinstance(result, dict) else {}
