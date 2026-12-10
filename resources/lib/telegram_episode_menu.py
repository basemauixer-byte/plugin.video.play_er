"""Watchlist commands and episode buttons for the configured private chat."""
import datetime
import html
import ipaddress
import json
import re
import time
from urllib.parse import urlencode

from resources.lib.telegram_bot import RICH_REJECTION, request
from resources.lib.telegram_templates import TEXT, language, reporter, rich_card


DEMO_EPISODE = {'tmdb_id': 1396, 'season': 1, 'episode': 1, 'name': 'Breaking Bad'}
LONG_POLL_SECONDS = 10


class EpisodeMenu:
    def __init__(self):
        self.offset = None
        self.registered = False
        self.registration_retry_at = 0
        self.retry_at = 0
        self.failure_delay = 1

    def defer(self, status=None, result=None):
        parameters = (result or {}).get('parameters') or {}
        retry_after = parameters.get('retry_after') if isinstance(parameters, dict) else None
        delay = 300 if status in (401, 403, 409) else self.failure_delay
        if type(retry_after) is int and retry_after > 0:
            delay = max(delay, retry_after)
        self.retry_at = max(self.retry_at, time.monotonic() + delay)
        self.failure_delay = min(self.failure_delay * 2, 60)

    def fetch(self, session, token):
        data = {'timeout': LONG_POLL_SECONDS, 'limit': 20,
                'allowed_updates': ['message', 'callback_query']}
        if self.offset is not None:
            data['offset'] = self.offset
        return request(session, token, 'getUpdates', **data)

    def process(self, response, session, addon, token, chat, state, settings, current, *,
             target=None, dispatch=None, checkpoint=None, player_store=None):
        status, result = response
        if not current():
            return
        updates = result.get('result')
        if status != 200 or result.get('ok') is not True or not isinstance(updates, list):
            self.defer(status, result)
            return

        def call(method, *, fallback=None, rate_limit_only=False, **data):
            if not current():
                return {}
            status, result = request(session, token, method, **data)
            if fallback and status in RICH_REJECTION:
                method, payload = fallback
                return call(method, **payload)
            if status != 200 or result.get('ok') is not True:
                if not rate_limit_only or status == 429:
                    self.defer(status, result)
                return {}
            return result

        words = TEXT[language(addon)]
        commands = {'nove': 'new', 'cekam': 'pending', 'stav': 'status'}
        if not self.registered and time.monotonic() >= self.registration_retry_at:
            status, result = request(session, token, 'setMyCommands',
                                     scope={'type': 'chat', 'chat_id': int(chat)},
                                     commands=[{'command': key, 'description': words[value]}
                                               for key, value in commands.items()])
            self.registered = status == 200 and result.get('ok') is True
            if not self.registered:
                self.registration_retry_at = time.monotonic() + 300
                if status == 429:
                    self.defer(status, result)
                    self.registration_retry_at = max(self.registration_retry_at, self.retry_at)
                    return
        for update in updates:
            if not current():
                return
            callback = update.get('callback_query')
            if callback and dispatch:
                is_selector = player_store is not None and (callback.get('data') or '').startswith('player:')
                owned_selector = is_selector and owns_callback(callback, chat)
                if owned_selector:
                    text = edit_player(call, addon, chat, callback, player_store, target, words)
                else:
                    result = self.callback(callback, chat, target, state, settings, dispatch, checkpoint)
                    text = words[result] if result else ''
                self.offset = update['update_id'] + 1
                if time.monotonic() < self.retry_at:
                    return
                if owned_selector or text:
                    # Expired callback acknowledgements must not block later updates.
                    call('answerCallbackQuery', rate_limit_only=True, callback_query_id=callback['id'],
                         **({'text': text} if text else {}))
                    if time.monotonic() < self.retry_at:
                        return
                continue
            message = update.get('message', {})
            origin = message.get('chat', {})
            text = message.get('text', '').split()
            command = text[0][1:] if text and text[0].startswith('/') else ''
            fresh = 0 <= time.time() - message.get('date', 0) <= 300
            if origin.get('type') == 'private' and str(origin.get('id')) == chat and fresh and command in commands:
                reply = self.reply(words, commands[command], state, settings)
                fallback = ('sendMessage', {'chat_id': chat, 'text': reply, 'parse_mode': 'HTML',
                                            'disable_web_page_preview': True})
                if not call('sendRichMessage', chat_id=chat, rich_message=rich_card(reply), fallback=fallback):
                    return
            self.offset = update['update_id'] + 1
        self.failure_delay = 1

    @staticmethod
    def callback(callback, chat, target, state, settings, dispatch, checkpoint):
        if not owns_callback(callback, chat):
            return None
        demo = re.fullmatch(r'ep:demo:(search|play)(?::([123]))?', callback.get('data', ''))
        if demo:
            mode, slot = demo.groups()
            if mode == 'play' and not settings.telegram_play:
                return 'play_disabled'
            args = (dict(DEMO_EPISODE), mode, settings)
            return dispatch_result(dispatch(*args, int(slot)) if slot else dispatch(*args))
        data = re.fullmatch(r'ep:(search|play):(?:([123]):)?([A-Za-z0-9_-]{16})',
                            callback.get('data', ''))
        if not data:
            return None
        mode, slot, key = data.groups()
        if mode == 'play' and not settings.telegram_play:
            return 'play_disabled'
        for item in state.get('episodes', {}).values():
            if item.get('status') != 'found' or item.get('actions', {}).get(target) != key:
                continue
            episode = item.get('data', {})
            try:
                age = (datetime.date.today() - datetime.date.fromisoformat(episode['air_date'])).days
            except (ValueError, KeyError, TypeError):
                break
            if not 0 <= age < settings.max_days:
                break
            processed = state.setdefault('processed_callbacks', [])
            if callback['id'] in processed:
                return None
            processed.append(callback['id'])
            del processed[:-100]
            checkpoint()
            args = ({**episode, **item.get('source', {})}, mode, settings)
            outcome = dispatch(*args, int(slot)) if slot else dispatch(*args)
            return dispatch_result(outcome)
        return 'unavailable'

    @staticmethod
    def reply(words, kind, state, settings):
        heading = words[kind].upper()
        if kind == 'status':
            def stamp(value):
                return datetime.datetime.fromtimestamp(value).strftime('%d.%m. %H:%M') if value else '—'
            body = '\n'.join((f'{settings.source.upper()} · {settings.provider.upper()}',
                              f"{words['last']} · {stamp(state.get('last_run'))}",
                              f"{words['next']} · {stamp(state.get('next_run'))}"))
            return reporter('📡', heading, html.escape(body))
        entries = state.get('episodes', {}).values()
        rows = []
        for entry in sorted(entries, key=lambda row: row.get('checked', 0), reverse=True):
            if (entry.get('status') == 'found') != (kind == 'new'):
                continue
            if kind == 'pending' and settings.mode == 'release':
                continue
            ep = entry['data']
            sid, season, number = (int(ep[key]) for key in ('tmdb_id', 'season', 'episode'))
            title = html.escape(ep['name'][:120])
            url = f'https://www.themoviedb.org/tv/{sid}/season/{season}/episode/{number}'
            rows.append(f'• <a href="{url}">{title} · S{season:02d}E{number:02d}</a>')
            if len(rows) == 10:
                break
        return reporter('📺', heading, '\n'.join(rows or [html.escape(words['empty'])]))


def dispatch_result(outcome):
    if outcome == 'rpc_failed':
        return outcome
    return 'opened' if outcome else 'busy'


def owns_callback(callback, chat):
    origin = callback.get('message', {}).get('chat', {})
    return (origin.get('type') == 'private' and str(origin.get('id')) == chat
            and str(callback.get('from', {}).get('id')) == chat)


def selected_player(store, destination, targets):
    slot = store.load().get(destination)
    if type(slot) is int and (slot == 0 or slot in targets):
        return slot
    return 1 if 1 in targets else 0


def player_rows(addon, targets, selected, *, expanded=False):
    labels = {slot: f'KODI-{slot:02d}' for slot in targets}
    if 1 in targets:
        labels[0] = addon.getLocalizedString(35677) or 'KODI LOCAL'
    else:
        labels = {0: 'KODI-01', **labels}
    template = addon.getLocalizedString(35676) or ''
    if '  ::  {target}' not in template:
        template = '[ SELECT PLAYER  ::  {target} ]'
    rows = [[{'text': template.replace('{target}', labels[selected]), 'callback_data': 'player:toggle'}]]
    if expanded:
        rows.append([{'text': f'✓ {label}' if slot == selected else label,
                      'callback_data': f'player:set:{slot}'} for slot, label in labels.items()])
    return rows


def edit_player(call, addon, chat, callback, store, destination, words):
    message = callback['message']
    keyboard = message.get('reply_markup', {}).get('inline_keyboard', [])
    selector = [row for row in keyboard if row and (row[0].get('callback_data') or '').startswith('player:')]
    if not selector or not message.get('message_id'):
        return words['unavailable']

    targets = kodi_targets(addon)
    selected = selected_player(store, destination, targets)
    data = callback['data']
    choice = re.fullmatch(r'player:set:([0-3])', data)
    if choice:
        slot = int(choice[1])
        if slot != 0 and slot not in targets:
            return words['unavailable']
        values = store.load()
        values[destination] = slot
        try:
            store.save(values)
        except OSError:
            return words['unavailable']
        selected = slot
    elif data != 'player:toggle':
        return words['unavailable']

    rows = player_rows(addon, targets, selected, expanded=not choice and len(selector) == 1)
    position = keyboard.index(selector[0])
    keyboard = keyboard[:position] + rows + [row for row in keyboard[position:] if row not in selector]
    result = call('editMessageReplyMarkup', rate_limit_only=True, chat_id=chat,
                  message_id=message['message_id'], reply_markup={'inline_keyboard': keyboard})
    if choice:
        return rows[0][0]['text']
    return '' if result else words['unavailable']


def kodi_targets(addon):
    """Return configured LAN endpoints, with stable slot numbers."""
    targets = {}
    for slot in (1, 2, 3):
        prefix = f'episode_watch_kodi_{slot}_'
        value = addon.getSetting(prefix + 'address').strip()
        host, _, port = value.rpartition(':')
        try:
            address = ipaddress.IPv4Address(host)
            number = int(port)
        except ValueError:
            continue
        if address.is_private and not address.is_loopback and 1 <= number <= 65535:
            targets[slot] = (f'http://{address}:{number}/jsonrpc',
                             addon.getSetting(prefix + 'user').strip(),
                             addon.getSetting(prefix + 'password'))
    return targets


def dispatch_to_kodi(episode, mode, _settings, *, target=None):
    import xbmc

    def payload(method, arguments):
        return {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': arguments}

    if mode == 'play':
        params = {'action': 'tmdbh_bridge', 'mode': mode, 'media_type': 'episode',
                  'tmdb_id': episode['tmdb_id'], 'season': episode['season'], 'episode': episode['episode']}
    else:
        params = {'action': 'tmdb_tv_season', 'tmdb_id': episode['tmdb_id'], 'season': episode['season']}
    url = 'plugin://plugin.video.play_er/?' + urlencode(params)
    request_data = (
        payload('Player.Open', {'item': {'file': url}}) if mode == 'play'
        else payload('GUI.ActivateWindow', {'window': 'videos', 'parameters': [url, 'return']})
    )
    try:
        if target is None:
            if mode == 'play' and xbmc.Player().isPlayingVideo():
                return False
            response = json.loads(xbmc.executeJSONRPC(json.dumps(request_data)))
        else:
            import requests
            endpoint, user, password = target
            with requests.Session() as session:
                session.trust_env = False
                def rpc(data):
                    reply = session.post(endpoint, json=data, auth=(user, password) if user else None,
                                         timeout=(2, 3), allow_redirects=False)
                    return reply.json() if reply.status_code == 200 else {}
                if mode == 'play':
                    players = rpc(payload('Player.GetActivePlayers', {})).get('result')
                    if not isinstance(players, list):
                        return 'rpc_failed'
                    if any(player.get('type') == 'video' for player in players):
                        return False
                response = rpc(request_data)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        return 'rpc_failed'
    return True if isinstance(response, dict) and response.get('result') == 'OK' else 'rpc_failed'
