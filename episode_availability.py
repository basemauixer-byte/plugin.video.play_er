# -*- coding: utf-8 -*-
"""Bounded episode discovery and filename checks. Kodi imports are lazy.

No provider database or stream resolution. A filename hit is only probable
availability. Delivery is at-least-once if a process dies between send and save.
"""
import datetime as dt
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from urllib.parse import quote, urlencode

STATUS_PROPERTY = 'play_er.telegram_watch_status'
EPISODE_WATCH_PATH = 'special://profile/DATA--PLAY/EPISODE-WATCH'
TRAKT_AUTH_KEYS = ('trakt_access_token', 'trakt_refresh_token', 'trakt_client_id', 'trakt_client_secret')

SOURCE_SETTINGS = ('enable_filtering', 'filter_global', 'exclude_global', 'sort_by_size_asc',
                   'show_size', 'show_duration_time', 'filter_display_title_tmdb',
                   'prehrajto_mark_multi_streams', 'prehrajto_api_sort', 'prehrajto_api_quality',
                   'prioritize_dubbing', 'sort_by_likes', 'webshare_category', 'webshare_sort')


def setting(addon, key, default=''):
    value = addon.getSetting(key)
    return value if value != '' else default


def enabled(addon):
    return setting(addon, 'episode_watch_enabled', 'false').lower() == 'true'


def source(addon):
    return 'tmdb' if setting(addon, 'episode_watch_source', 'trakt') == 'tmdb' else 'trakt'


@dataclass(frozen=True)
class Settings:
    enabled: bool
    source: str
    mode: str
    interval_hours: int
    max_days: int
    search_budget: int
    show_budget: int
    notify_budget: int
    channels: tuple
    provider: str
    pause_playing: bool
    telegram_style: str = 'quiet'
    telegram_menu: bool = False
    telegram_play: bool = False

    @classmethod
    def from_addon(cls, addon):
        def number(key, default, low, high):
            try:
                return max(low, min(high, int(setting(addon, 'episode_watch_' + key, str(default)))))
            except (ValueError, TypeError):
                return default
        mode = setting(addon, 'episode_watch_mode', 'both')
        if mode not in ('release', 'available', 'both'):
            mode = 'both'
        channels = tuple(c for c in ('kodi', 'telegram')
                         if setting(addon, 'episode_watch_' + c, 'true').lower() == 'true')
        provider = setting(addon, 'episode_watch_provider', 'active')
        if provider == 'active':
            provider = setting(addon, 'active_provider', 'prehraj.to').strip().lower()
        if provider not in ('prehraj.to', 'webshare.cz'):
            provider = 'prehraj.to'
        return cls(enabled(addon), source(addon), mode, number('interval', 12, 1, 48),
                   number('days', 7, 1, 7), number('search_budget', 3, 1, 10),
                   number('show_budget', 50, 1, 100), number('notify_budget', 5, 1, 20),
                   channels, provider,
                   setting(addon, 'episode_watch_pause', 'true').lower() == 'true',
                   'card' if setting(addon, 'episode_watch_telegram_style') == 'card' else 'quiet',
                   setting(addon, 'episode_watch_telegram_menu') == 'true',
                   setting(addon, 'episode_watch_telegram_play') == 'true')


def telegram_destination(token, chat):
    return hashlib.sha256(json.dumps([token.partition(':')[0], chat]).encode()).hexdigest()


def normalized(text):
    value = unicodedata.normalize('NFKD', str(text)).casefold()
    return ' '.join(re.findall(r'[^\W_]+', ''.join(c for c in value if not unicodedata.combining(c))))


def matches(episode, filename):
    """Conservative series + single-episode match, no numeric substring hits."""
    pattern = r'(?<![a-z0-9])(?:s(\d{1,2})[ ._-]*e(\d{1,3})|(\d{1,2})x(\d{1,3}))(?!\d)'
    markers = list(re.finditer(pattern, filename, re.I))
    if len(markers) != 1:
        return False
    marker = markers[0]
    suffix = filename[marker.end():]
    if (re.match(r'[ ._-]*(?:e\d|\d{1,2}x\d|s\d)', suffix, re.I)
            or re.match(r'[ ._]*[-+]\s*\d{1,3}(?![a-z0-9])', suffix, re.I)):
        return False  # bundles/ranges are ambiguous
    season, number = (marker.group(1), marker.group(2)) if marker.group(1) else (marker.group(3), marker.group(4))
    if (int(season), int(number)) != (episode['season'], episode['episode']):
        return False
    title = ' ' + normalized(filename[:marker.start()]) + ' '
    return any(' ' + normalized(name) + ' ' in title for name in
               (episode.get('name'), episode.get('original_name')) if name and normalized(name))


def queries(episode):
    variants = []
    for name in (episode.get('name'), episode.get('original_name')):
        if not name:
            continue
        for marker in (f"S{episode['season']:02d}E{episode['episode']:02d}",
                       f"{episode['season']}x{episode['episode']:02d}"):
            query = f'{name} {marker}'
            if query not in variants:
                variants.append(query)
    return variants


class JsonStore:
    def __init__(self, path):
        self.path = Path(path)

    def load(self):
        try:
            value = json.loads(self.path.read_text(encoding='utf-8'))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(suffix='.tmp', dir=str(self.path.parent))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                json.dump(state, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)


@dataclass(frozen=True)
class SearchHit:
    title: str
    page_url: str = ''
    raw: dict = field(default_factory=dict, compare=False, repr=False)
    label: str = ''


PREHRAJ_VIDEO_LINK = re.compile(r'https://prehraj\.to/[a-z0-9-]{1,220}/[a-f0-9]{8,16}')


class Engine:
    def run(self, state, settings, candidates, search, notify, current, checkpoint, now=None,
            telegram_target=None):
        if not settings.enabled:
            return
        now = time.time() if now is None else now
        if not current():
            return
        entries = state.setdefault('episodes', {})
        today = dt.date.fromtimestamp(now)
        for key, entry in list(entries.items()):
            try:
                age = (today - dt.date.fromisoformat(entry['data']['air_date'])).days
                if age < 0 or age >= settings.max_days:
                    del entries[key]
            except (KeyError, TypeError, ValueError):
                del entries[key]
        for candidate in candidates:
            try:
                age = (today - dt.date.fromisoformat(candidate['air_date'])).days
                if not 0 <= age < settings.max_days:
                    continue
                if (candidate['season'] < 0 or candidate['episode'] < 1
                        or int(candidate['tmdb_id']) < 1 or not queries(candidate)):
                    continue
                key = f"{int(candidate['tmdb_id'])}:{int(candidate['season'])}:{int(candidate['episode'])}"
                entry = entries.setdefault(key, dict(status='pending', attempts=0, checked=0, sent={}))
                entry['data'] = candidate
            except (KeyError, ValueError, TypeError):
                continue
        # Persist the queue before any external side effects. Oldest checks first
        # provide fairness even for a watchlist larger than a cycle's budget.
        checkpoint()
        sends = 0
        searches = 0
        for entry in sorted(entries.values(), key=lambda e: (e.get('notify_checked', 0), e.get('checked', 0), e['data']['air_date'])):
            if not current():
                break
            ep = entry['data']
            if settings.mode != 'release' and entry['status'] != 'found' and searches < settings.search_budget:
                if not entry['checked'] or now - entry['checked'] >= settings.interval_hours * 3600:
                    variants = queries(ep)
                    query = variants[entry['attempts'] % len(variants)]
                    searches += 1
                    result = search(query)
                    if not current():
                        break
                    entry['checked'] = now
                    entry['attempts'] += 1
                    if result is None:
                        entry['status'] = 'unknown'
                    else:
                        hits = (hit if isinstance(hit, SearchHit) else SearchHit(hit) for hit in result)
                        matching = [hit for hit in hits if matches(ep, hit.title)]
                        entry['status'] = 'found' if matching else 'pending'
                        if matching:
                            page_url = next((hit.page_url for hit in matching if hit.page_url), '')
                            if settings.provider == 'prehraj.to':
                                page_url = next((hit.page_url for hit in matching
                                                 if PREHRAJ_VIDEO_LINK.fullmatch(hit.page_url)), page_url)
                            entry['source'] = {'server_url': page_url, 'share_query': query}
                            labels = [hit.label for hit in matching if hit.label][:3]
                            if labels:
                                entry['source']['source_labels'] = labels
                    checkpoint()
            phases = []
            if settings.mode in ('release', 'both'):
                phases.append('release')
            if settings.mode in ('available', 'both') and entry['status'] == 'found':
                phases.append('available')
            for channel in settings.channels:
                for phase in phases:
                    key = phase + ':' + channel
                    if channel == 'telegram' and telegram_target:
                        key += ':' + telegram_target
                    if entry['sent'].get(key):
                        continue
                    if sends >= settings.notify_budget or not current():
                        break
                    sends += 1
                    entry['notify_checked'] = now
                    try:
                        notice = {**ep, **entry.get('source', {})} if phase == 'available' else ep
                        if channel == 'telegram' and phase == 'available':
                            release_key = key.replace('available:', 'release:', 1)
                            notice['telegram_receipt'] = entry.get('telegram_receipts', {}).get(release_key)
                            if settings.telegram_menu and telegram_target:
                                keys = entry.setdefault('actions', {})
                                if telegram_target not in keys:
                                    keys[telegram_target] = secrets.token_urlsafe(12)
                                    checkpoint()
                                notice['telegram_action_key'] = keys[telegram_target]
                        delivered = notify(notice, phase, channel)
                    except Exception:
                        delivered = False
                    if delivered:
                        entry['sent'][key] = True
                        if channel == 'telegram' and phase == 'release' and isinstance(delivered, dict):
                            entry.setdefault('telegram_receipts', {})[key] = delivered
                        checkpoint()
                    else:
                        checkpoint()
                        break  # don't deliver availability ahead of release on this channel


def get_watchlist_shows(addon, session=None, max_items=20, fetch=None):
    """Shared Watchlist selector. None = failure; [] = a valid empty watchlist.

    fetch(source, page, limit) is a replaceable network boundary for tests.
    Background runtime supplies quiet, bounded authenticated requests.
    """
    selected = source(addon)
    if fetch is None:
        if selected == 'tmdb':
            from resources.lib import tmdb_account
            fetch = lambda src, page, limit: tmdb_account.tmdb_get_watchlist('tv', page=page)
        else:
            from resources.lib import trakt
            def fetch(src, page, limit):
                response = trakt.handle_trakt_401(
                    f'https://api.trakt.tv/users/me/watchlist/shows?extended=full&page={page}&limit={limit}',
                    addon, session=session)
                if response is None or response.status_code != 200:
                    return None
                return {'results': response.json(), 'total_pages': response.headers.get('X-Pagination-Page-Count', 1)}
    rows, seen = [], set()
    limit = min(100, max_items)
    for page in range(1, 26):  # hard ceiling independent of server pagination
        try:
            data = fetch(selected, page, limit)
            if not isinstance(data, dict) or not isinstance(data.get('results'), list):
                return None
            total_pages = int(data.get('total_pages') or 1)
        except (OSError, ValueError, TypeError):
            return None  # don't treat partial data as authoritative membership
        for item in data['results']:
            if not isinstance(item, dict):
                return None
            show = item.get('show', {}) if selected == 'trakt' else item
            if not isinstance(show, dict):
                return None
            if selected == 'trakt':
                ids = show.get('ids') or {}
                if not isinstance(ids, dict):
                    return None
                ident = ids.get('tmdb')
            else:
                ident = show.get('id')
            if not str(ident).isascii() or not str(ident).isdecimal() or int(ident) < 1:
                continue
            ident = int(ident)
            if ident in seen:
                continue
            seen.add(ident)
            rows.append({'id': ident, 'name': show.get('title') or show.get('name', '')})
            if len(rows) >= max_items:
                return rows
        if page >= total_pages:
            return rows
    return rows


def token_matches(binding, token, credentials):
    identity = json.dumps(credentials, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    key = token.encode('utf-8')
    expected = {'credentials': hmac.new(key, identity, hashlib.sha256).hexdigest(),
                'token_hash': hashlib.sha256(key).hexdigest()}
    return all(isinstance(binding.get(name), str) and hmac.compare_digest(binding[name], value)
               for name, value in expected.items())


def prehraj_token(addon):
    credentials = [setting(addon, 'email').strip(), setting(addon, 'password').strip()]
    if not all(credentials):
        return None
    from resources.lib.data_paths import data_path
    state = JsonStore(data_path('PREHRAJTO_COOKIES.JSON')).load()
    tokens = state.get('token') or state.get('tokens') or state
    if not isinstance(tokens, dict):
        return None
    token = tokens.get('access') or tokens.get('access_token')
    if isinstance(token, str) and token:
        binding = JsonStore(data_path('PREHRAJTO_AUTH_BINDING.JSON')).load()
        if token_matches(binding, token, credentials):
            return token
    return None


def search_provider(addon, session, provider, query, token=None):
    """One quiet first-page request with public detail URLs, None on failure."""
    try:
        if provider == 'prehraj.to':
            headers = {'User-Agent': 'Kodi/PLAY.ER'}
            access = prehraj_token(addon)
            if access:
                headers['Authorization'] = 'Bearer ' + access
            from resources.lib.provider_query import prehraj_preferences
            smart_query = re.sub(r'\s+', ' ', re.sub(r'[:\-]', ' ', query)).strip()
            params = {'phrase': smart_query, 'limit': 32, 'offset': 0}
            params.update(prehraj_preferences(addon, setting(addon, 'enable_filtering') == 'true'))
            response = session.get('https://prehrajto.cz/api/v2/videos/search',
                                   params=params,
                                   headers=headers, timeout=(5, 10))
            if response.status_code != 200:
                return None
            data = response.json()
            for _ in range(6):
                if isinstance(data, list):
                    hits = []
                    for row in data:
                        if not isinstance(row, dict):
                            continue
                        title = str(row.get('title') or row.get('name') or '')
                        slug = str(row.get('slug') or '')
                        public_id = str(row.get('hash') or '')
                        if (re.fullmatch(r'[a-z0-9-]{1,220}', slug) and
                                re.fullmatch(r'[a-f0-9]{8,16}', public_id)):
                            public_url = f'https://prehraj.to/{slug}/{public_id}'
                        else:
                            public_url = 'https://prehraj.to/hledej/' + quote(title, safe='') if title else ''
                        hits.append(SearchHit(title, public_url, row))
                    return hits
                if not isinstance(data, dict):
                    return None
                if not data:
                    return []
                key = next((key for key in ('data', 'items', 'results', 'payload') if data.get(key) is not None), None)
                if key is None:
                    return None
                data = data[key]
            return None
        if provider == 'webshare.cz':
            if token is None:
                # Reuse the existing account/token binding, but never log in or
                # show a login dialog from the service.
                from resources.lib.data_paths import data_path
                saved = setting(addon, 'webshare_token')
                if not saved:
                    return None
                binding_path = Path(data_path('WEBSHARE_TOKEN_BINDING.JSON'))
                if binding_path.exists():
                    binding = JsonStore(binding_path).load()
                    credentials = [setting(addon, key).strip() for key in ('webshare_username', 'webshare_password')]
                    if not token_matches(binding, saved, credentials):
                        return None
                token = saved
            from resources.lib.provider_query import webshare_preferences
            preferences = webshare_preferences(addon)
            if not preferences['sort']:
                del preferences['sort']
            response = session.post('https://webshare.cz/api/search/',
                                    data={'what': query, **preferences, 'limit': 32,
                                          'offset': 0, 'wst': token, 'maybe_removed': 'true'}, timeout=(5, 10))
            if response.status_code != 200:
                return None
            import xml.etree.ElementTree as ET
            root = ET.fromstring(response.text)
            if root.findtext('status') != 'OK':
                return None
            return [
                SearchHit(row.findtext('name') or '',
                          'https://webshare.cz/#/file/' + ident + '/' if re.fullmatch(r'[A-Za-z0-9_-]{1,64}', ident) else '',
                          {child.tag: child.text for child in row})
                for row in root.iter('file') if (ident := (row.findtext('ident') or '').strip()) or row.findtext('name')
            ]
    except Exception:
        return None
    return None


def filtered_search(addon, session, provider, query):
    hits = search_provider(addon, session, provider, query)
    if not hits or not any(isinstance(hit, SearchHit) and hit.raw for hit in hits):
        return hits

    from resources.lib.source_labels import plain_source_label
    from resources.lib.utils_filter import FilterUtils
    from resources.lib.utils import convert_size

    videos = []
    for hit in hits:
        if not hit.title:
            continue
        if provider == 'prehraj.to':
            from resources.lib.provider_prehrajto import prehraj_multi_title, prehraj_search_video
            title = prehraj_multi_title(hit.raw, hit.title,
                                        setting(addon, 'prehrajto_mark_multi_streams', 'true') == 'true')
            video = prehraj_search_video(hit.raw, hit.title, title, hit.page_url)
        else:
            try:
                size = convert_size(int(hit.raw.get('size') or 0))
            except (ValueError, TypeError, OverflowError):
                size = ''
            video = {'title': hit.title, 'provider': provider, 'size_str': size,
                     'extension': hit.title.rpartition('.')[2].lower() if '.' in hit.title else '', 'tags': []}
        video['notice_hit'] = hit
        videos.append(video)
    ordered = FilterUtils(addon).apply_filters(videos, 'enable_filtering', ['filter_global'], ['exclude_global'])
    return [replace(video['notice_hit'], label=plain_source_label(addon, video)) for video in ordered]


def recent_episodes(get_json, show, params, today, max_days):
    show_id = int(show['id'])
    url = f'https://api.themoviedb.org/3/tv/{show_id}'
    data = get_json(url, params=params)
    if not isinstance(data, dict):
        return
    last = data.get('last_episode_to_air')
    if not isinstance(last, dict):
        return
    season = last.get('season_number')
    if not isinstance(season, int) or season < 0:
        return

    def within_window(value):
        try:
            age = (today - dt.date.fromisoformat(value)).days
        except (TypeError, ValueError):
            return False
        return 0 <= age < max_days

    if not within_window(last.get('air_date')):
        return
    seasons = {season: [last]}
    # During a season premiere, the previous season can still be in the
    # release window. Limit the work to at most two season requests per show.
    if season > 1 and (last.get('episode_number') == 1 or any(
            row.get('season_number') == season and within_window(row.get('air_date'))
            for row in (data.get('seasons') or []) if isinstance(row, dict))):
        seasons[season - 1] = []
    for number, episodes in seasons.items():
        details = get_json(f'{url}/season/{number}', params=params)
        if isinstance(details, dict) and isinstance(details.get('episodes'), list):
            episodes = [*episodes, *details['episodes']]
        seen = set()
        for episode in episodes:
            if not isinstance(episode, dict):
                continue
            episode_number = episode.get('episode_number')
            air_date = episode.get('air_date')
            if (not isinstance(episode_number, int) or episode_number < 1
                    or episode_number in seen or not within_window(air_date)):
                continue
            seen.add(episode_number)
            yield dict(tmdb_id=show_id, name=data.get('name') or show['name'],
                       original_name=data.get('original_name', ''), season=number,
                       episode=episode_number, air_date=air_date, title=episode.get('name', ''),
                       still_path=episode.get('still_path') or '', backdrop_path=data.get('backdrop_path') or '',
                       poster_path=data.get('poster_path') or '')


class Runtime:
    """Lazy Kodi adapter. Disabled calls do not import API/Kodi modules or touch disk."""
    def __init__(self, addon, aborted, folder, publish_status=None):
        self.addon = addon
        self.aborted = aborted
        self.folder = folder
        self.player_store = JsonStore(Path(folder) / 'TELEGRAM-PLAYER.JSON')
        self.next_run = 0
        self.last_context = None
        self.menu = None
        self.menu_executor = None
        self.menu_session = None
        self.menu_future = None
        self.menu_config = None
        self.menu_stale = False
        self.menu_state = None
        self.menu_store = None
        self.publish_status = publish_status

    def _publish_status(self, settings, state):
        if self.publish_status is None:
            return
        pending = sum(entry.get('status') in ('pending', 'unknown')
                      for entry in state.get('episodes', {}).values()) if settings.mode != 'release' else 0
        self.publish_status(json.dumps({'config': repr(settings), 'pending': pending,
                                        'last_run': state.get('last_run'), 'next_run': state.get('next_run')}))

    def _credentials(self):
        # Used only in memory for cancellation; never persisted or logged.
        keys = (*TRAKT_AUTH_KEYS, 'api_key', 'telegram_bot_token',
                'telegram_chat_id', 'enable_telegram_notifications', 'webshare_username',
                'webshare_password', 'webshare_token', 'email', 'password', *SOURCE_SETTINGS)
        return tuple(setting(self.addon, key) for key in keys)

    def run_due(self):
        configured = Settings.from_addon(self.addon)
        if not configured.enabled or self.aborted():
            self.last_context = None
            return False
        account = {}
        if configured.source == 'tmdb':
            from resources.lib import tmdb_account
            account = tmdb_account.load_account_data()
            if not isinstance(account, dict):
                self.menu_state = None
                return False
        credentials = self._credentials()
        context = (configured, credentials, account)
        if context != self.last_context:
            self.next_run = 0
            self.last_context = context
            self.menu_state = None
            if self.publish_status is not None:
                self.publish_status('')
        if time.time() < self.next_run:
            return False
        import xbmc
        settings = configured
        telegram_target = None
        if 'telegram' in settings.channels:
            token, chat = self._telegram_credentials()
            if token and chat:
                telegram_target = telegram_destination(token, chat)
            else:
                settings = replace(settings, channels=tuple(c for c in settings.channels if c != 'telegram'))
        if settings.pause_playing and xbmc.Player().isPlayingVideo():
            return False
        import requests
        def current():
            return (not self.aborted() and Settings.from_addon(self.addon) == configured
                    and self._credentials() == credentials
                    and (not settings.pause_playing or not xbmc.Player().isPlayingVideo())
                    and (settings.source != 'tmdb' or tmdb_account.load_account_data() == account))
        self.next_run = time.time() + 300  # failures retry quietly, no tight loop
        try:
            with requests.Session() as session:
                api_key = setting(self.addon, 'api_key')
                from resources.lib.utils_settings import get_tmdb_language
                language = get_tmdb_language(self.addon)
                def get_json(url, **kwargs):
                    if not current():
                        return None
                    try:
                        response = session.get(url, timeout=(5, 10), **kwargs)
                        if current() and response.status_code == 200:
                            return response.json()
                    except (OSError, ValueError):
                        return None
                    return None

                if settings.source == 'trakt':
                    client = setting(self.addon, 'trakt_client_id').strip()
                    if not client:
                        return False
                    token = setting(self.addon, 'trakt_access_token').strip()
                    if not token:
                        from resources.lib import trakt
                        token = trakt._get_trakt_access_token(self.addon)
                    if not token:
                        self._refresh_trakt(session, current)
                        return False
                    headers = {'trakt-api-version': '2', 'trakt-api-key': client,
                               'Authorization': 'Bearer ' + token}

                    def get_trakt(url, **kwargs):
                        if not current():
                            return None
                        response = session.get(url, headers=headers, timeout=(5, 10), **kwargs)
                        if not current():
                            return None
                        if response.status_code == 401:
                            self._refresh_trakt(session, current)
                        return response if response.status_code == 200 else None

                    response = get_trakt('https://api.trakt.tv/users/settings')
                    user = response.json() if response is not None else None
                    identity = ((user or {}).get('user', {}).get('ids') or {}).get('slug')
                else:
                    identity = account.get('id') if account.get('session_id') else None
                if not identity or not api_key or not current():
                    return False
                provider_account = 'webshare_username' if settings.provider == 'webshare.cz' else 'email'
                scope = [settings.source, str(identity), settings.provider, setting(self.addon, provider_account)]
                scope_hash = hashlib.sha256(json.dumps(scope).encode()).hexdigest()
                store = JsonStore(Path(self.folder) / (scope_hash + '.json'))
                state = store.load()
                filter_hash = hashlib.sha256(repr(credentials[-len(SOURCE_SETTINGS):]).encode()).hexdigest()
                if state.get('filter_hash') != filter_hash:
                    for entry in state.get('episodes', {}).values():
                        entry.update(status='pending', checked=0)
                        entry.pop('source', None)
                    state.update(filter_hash=filter_hash, next_run=0)
                if settings.telegram_menu:
                    self.menu_state = state
                    self.menu_store = store
                config = hashlib.sha256(repr((settings, telegram_target)).encode()).hexdigest()
                if state.get('next_run', 0) > time.time() and state.get('config') == config:
                    self.next_run = min(state['next_run'], time.time() + settings.interval_hours * 3600)
                    self._publish_status(configured, state)
                    return False
                def fetch(src, page, limit):
                    if src == 'trakt':
                        response = get_trakt('https://api.trakt.tv/users/me/watchlist/shows',
                                             params={'extended': 'full', 'page': page, 'limit': limit})
                        if response is None:
                            return None
                        return {'results': response.json(),
                                'total_pages': response.headers.get('X-Pagination-Page-Count', 1)}
                    return get_json(f'https://api.themoviedb.org/3/account/{identity}/watchlist/tv',
                                    params={'api_key': api_key, 'session_id': account['session_id'],
                                            'language': language, 'page': page})
                shows = get_watchlist_shows(self.addon, max_items=500, fetch=fetch)
                if shows is None or not current():
                    return False
                members = {str(show['id']) for show in shows}
                state['episodes'] = {key: value for key, value in state.get('episodes', {}).items()
                                     if str(value.get('data', {}).get('tmdb_id')) in members}
                cursor = int(state.get('cursor', 0)) % max(1, len(shows))
                candidates = []
                count = min(settings.show_budget, len(shows))
                cycle_started = time.time()
                today = dt.date.fromtimestamp(cycle_started)
                params = {'api_key': api_key, 'language': language}
                for offset in range(count):
                    if not current():
                        return False
                    show = shows[(cursor + offset) % len(shows)]
                    candidates.extend(recent_episodes(get_json, show, params, today, settings.max_days))
                if not current():
                    return False
                state['cursor'] = (cursor + count) % max(1, len(shows))
                Engine().run(state, settings, candidates,
                             lambda query: filtered_search(self.addon, session, settings.provider, query),
                             lambda ep, phase, channel: self.notify(session, ep, phase, channel, settings, current),
                             current, lambda: store.save(state), now=cycle_started,
                             telegram_target=telegram_target)
                if not current():
                    return False
                self.next_run = time.time() + settings.interval_hours * 3600
                state.update(next_run=self.next_run, config=config, last_run=time.time())
                store.save(state)
                self._publish_status(configured, state)
                return True
        except Exception as exc:
            # Never log URLs, account identifiers, tokens or server filenames.
            xbmc.log('[PLAY.ER] Episode watch: ' + type(exc).__name__, xbmc.LOGWARNING)
            return False

    def _refresh_trakt(self, session, current):
        import xbmcgui
        from resources.lib import trakt

        window = xbmcgui.Window(10000)
        lock = 'play_er.trakt_refreshing'
        if window.getProperty(lock) == 'true' or not current():
            return
        def account_settings():
            return tuple(setting(self.addon, key) for key in TRAKT_AUTH_KEYS)

        account = account_settings()
        window.setProperty(lock, 'true')
        try:
            # An in-flight OAuth rotation must be stored for the same account
            # even when playback or a notification setting cancels the cycle.
            if current():
                trakt.trakt_refresh_token(self.addon, session, current=lambda: account_settings() == account)
        finally:
            window.clearProperty(lock)

    def _telegram_credentials(self):
        from resources.lib.telegram_bot import credentials
        return credentials(self.addon)

    def close_menu(self):
        if self.menu_executor is not None:
            # requests cannot cancel a read in flight. Join before closing the session.
            self.menu_executor.shutdown(wait=True, cancel_futures=True)
            self.menu_executor = None
        if self.menu_session is not None:
            self.menu_session.close()
            self.menu_session = None
        self.menu_future = None
        self.menu_config = None
        self.menu_stale = False
        self.menu = None

    def poll_menu(self):
        settings = Settings.from_addon(self.addon)
        token, chat = self._telegram_credentials()
        active = (settings.enabled and settings.telegram_menu and 'telegram' in settings.channels
                  and token and chat.isascii() and chat.isdecimal() and int(chat) > 0)
        config = (token, chat, settings) if active else None

        if self.menu_future is not None:
            self.menu_stale |= config != self.menu_config
            if not self.menu_future.done():
                return
        if self.menu_stale or config != self.menu_config:
            # Keep the offset across settings changes for the same destination.
            old_menu = self.menu
            old_config = self.menu_config
            self.close_menu()
            if config is not None and old_config is not None and config[:2] == old_config[:2]:
                self.menu = old_menu
        if config is None or self.aborted():
            return

        from resources.lib.telegram_episode_menu import EpisodeMenu, dispatch_to_kodi, kodi_targets, selected_player
        import requests

        if self.menu is None:
            self.menu = EpisodeMenu()
        if self.menu_session is None:
            self.menu_session = requests.Session()
            self.menu_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='play-er-telegram')
            self.menu_config = config

        def current():
            if (self.aborted() or Settings.from_addon(self.addon) != settings
                    or self._telegram_credentials() != (token, chat)):
                return False
            if self.menu_state is None:
                return True
            if self.last_context is None or (settings, self._credentials()) != self.last_context[:2]:
                return False
            if settings.source == 'tmdb':
                from resources.lib import tmdb_account
                return tmdb_account.load_account_data() == self.last_context[2]
            return True

        if self.menu_future is not None:
            future, self.menu_future = self.menu_future, None
            try:
                response = future.result()
                if not current():
                    return
                destination = telegram_destination(token, chat)
                targets = kodi_targets(self.addon)

                def dispatch(episode, mode, settings, slot=None):
                    if not current():
                        return None
                    if slot is None:
                        slot = selected_player(self.player_store, destination, targets)
                    target = targets.get(slot)
                    if slot and target is None:
                        return 'rpc_failed'
                    return dispatch_to_kodi(episode, mode, settings, target=target)

                state = self.menu_state if self.menu_state is not None else {}
                self.menu.process(response, self.menu_session, self.addon, token, chat, state, settings, current,
                                  target=destination, dispatch=dispatch, player_store=self.player_store,
                                  checkpoint=lambda: self.menu_store.save(state))
            except (requests.RequestException, ValueError):
                self.menu.defer()
        if time.monotonic() >= self.menu.retry_at and current():
            self.menu_future = self.menu_executor.submit(self.menu.fetch, self.menu_session, token)

    def notify(self, session, ep, phase, channel, settings, current):
        if not current():
            return False
        show_id, season, episode = int(ep['tmdb_id']), int(ep['season']), int(ep['episode'])
        marker = f'S{season:02d}E{episode:02d}'
        url = f'https://www.themoviedb.org/tv/{show_id}/season/{season}/episode/{episode}'
        if channel == 'kodi':
            if phase == 'release':
                label = self.addon.getLocalizedString(35620) or 'TMDB - NEW EPISODE RELEASED !'
            else:
                label = self.addon.getLocalizedString(35621) or 'SERVER - EPISODE AVAILABLE !'
            import xbmcgui
            xbmcgui.Dialog().notification('[ PLAY.ER ] :: ' + label, f"{ep['name']} {marker}", time=6000)
            return True
        token, chat = self._telegram_credentials()
        if not token or not chat:
            return False
        from resources.lib.telegram_templates import TEXT, episode_buttons, language, render, rich_card
        words = TEXT[language(self.addon)]
        labels = episode_buttons(self.addon)
        message = render(words, ep, marker, phase, settings.provider)
        moviebase_url = f'https://moviebase.app/show/{show_id}/s{season}e{episode}'
        query = ep.get('share_query') or f"{ep['name']} {marker}"
        share_url = url + '#' + urlencode({'play-er-sources': settings.provider, 'q': query})
        forward = urlencode({'url': url, 'text': f"{ep['name']} {marker}"})
        info = [{'text': labels['tmdb'], 'url': url},
                {'text': labels['moviebase'], 'url': moviebase_url}]
        sharing = [{'text': labels['share'], 'url': f'https://t.me/share/url?{forward}'},
                   {'text': labels['share_url'], 'url': share_url}]
        selector, playback, search = [], [], []
        if phase == 'available':
            server_url = ep.get('server_url')
            if not server_url and settings.provider == 'prehraj.to':
                server_url = 'https://prehraj.to/hledej/' + quote(query, safe='')
            if server_url:
                playback.append({'text': labels['play_server'], 'url': server_url})
            action_key = ep.get('telegram_action_key')
            demo = ep.get('test')
            demo_enabled = demo and settings.enabled and 'telegram' in settings.channels
            if (settings.telegram_menu and (action_key or demo_enabled)
                    and chat.isascii() and chat.isdecimal() and int(chat) > 0):
                from resources.lib.telegram_episode_menu import kodi_targets, player_rows, selected_player

                def kodi_button(mode):
                    callback = f'ep:demo:{mode}' if demo else f'ep:{mode}:{action_key}'
                    return {'text': labels['kodi_' + mode], 'callback_data': callback}

                if settings.telegram_play:
                    playback.append(kodi_button('play'))
                search = [[kodi_button('search')]]
                targets = kodi_targets(self.addon)
                selected = selected_player(self.player_store, telegram_destination(token, chat), targets)
                selector = player_rows(self.addon, targets, selected)
        buttons = selector + ([playback] if playback else []) + [sharing, info] + search
        from resources.lib.telegram_bot import RICH_REJECTION, request
        payload = {'chat_id': chat, 'reply_markup': {'inline_keyboard': buttons}}

        def post(method, **data):
            if not current():
                return None, {}
            return request(session, token, method, **{**payload, **data})

        photos = list(dict.fromkeys('https://image.tmdb.org/t/p/w500' + path
                                   for path in (ep.get('still_path'), ep.get('backdrop_path'), ep.get('poster_path'))
                                   if isinstance(path, str)
                                   and re.fullmatch(r'/[\w-]+\.(?:jpe?g|png|webp)', path, re.ASCII | re.I)))
        photo_url = photos[0] if photos else ''
        rich_message = rich_card(message, photo_url=photo_url)
        receipt = ep.get('telegram_receipt')
        if phase == 'available' and settings.telegram_style == 'card' and isinstance(receipt, dict):
            message_id = receipt['message_id']
            if receipt.get('rich'):
                status, result = post('editMessageText', message_id=message_id, rich_message=rich_message)
            elif receipt.get('photo'):
                status, result = post('editMessageCaption', message_id=message_id, caption=message, parse_mode='HTML')
            else:
                status, result = post('editMessageText', message_id=message_id, text=message, parse_mode='HTML')
            description = str(result.get('description', '')).lower()
            if result.get('ok') or (status == 400 and 'message is not modified' in description):
                return True
            if status != 400 or 'message to edit not found' not in description:
                return False

        silent = bool(ep.get('test')) or (phase == 'release' and settings.telegram_style == 'quiet')
        status, result = post('sendRichMessage', rich_message=rich_message, disable_notification=silent)
        format_receipt = {'rich': True}
        if status in RICH_REJECTION:
            format_receipt = {'photo': False}
            status = 400
            for photo in photos:
                status, result = post('sendPhoto', photo=photo, caption=message, parse_mode='HTML',
                                      disable_notification=silent)
                if status != 400:
                    format_receipt['photo'] = True
                    break
            if status == 400:
                format_receipt['photo'] = False
                status, result = post('sendMessage', text=message, parse_mode='HTML',
                                      disable_web_page_preview=True, disable_notification=silent)
        if status != 200 or result.get('ok') is not True:
            return False
        message_id = (result.get('result') or {}).get('message_id')
        if phase == 'release' and settings.telegram_style == 'card' and type(message_id) is int:
            return {'message_id': message_id, **format_receipt}
        return True



def run_service(stop_event=None):
    import xbmc
    import xbmcaddon
    import xbmcvfs
    import xbmcgui
    monitor = xbmc.Monitor()
    addon = xbmcaddon.Addon('plugin.video.play_er')
    def aborted():
        return monitor.abortRequested() or (stop_event is not None and stop_event.is_set())
    window = xbmcgui.Window(10000)

    def publish_status(value):
        if value:
            window.setProperty(STATUS_PROPERTY, value)
        else:
            window.clearProperty(STATUS_PROPERTY)

    runtime = Runtime(addon, aborted,
                      xbmcvfs.translatePath(EPISODE_WATCH_PATH),
                      publish_status=publish_status)
    armed = None
    next_poll = 0
    publish_status('')
    try:
        while not aborted():
            runtime.poll_menu()
            if time.monotonic() >= next_poll:
                next_poll = time.monotonic() + 30
                if enabled(addon):
                    if armed is None:
                        armed = time.monotonic() + 180
                    if time.monotonic() >= armed:
                        runtime.run_due()
                else:
                    armed = None
                    runtime.last_context = None
                    publish_status('')
            if monitor.waitForAbort(1):
                break
    finally:
        runtime.close_menu()
        publish_status('')


if __name__ == '__main__':
    run_service()
