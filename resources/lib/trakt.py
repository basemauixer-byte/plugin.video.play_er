# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: trakt.py
# Author: Mau!X ER
# Created on: 20.11.2025
# Last edit on: 17.10.2026 (Fix: Trakt API OAuth, JSON payload, On-the-fly ID fallback, Kodi 22 Scrobble Guard)
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
##############################################################################

from resources.lib.data_paths import data_path
from resources.lib.sf_context_style import items as _sf_cm_items, labels as _sf_cm_labels, label as _sf_cm_label
import re
import hashlib
import time
import json
import requests
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, date
from urllib.parse import parse_qsl, urlparse, quote, urlencode

import xbmc
import xbmcgui
import xbmcaddon
import xbmcplugin

from resources.lib.monitor_orchestrator import get_orchestrator
from resources.lib.player_callbacks import PlayerCallbacks
from resources.lib.list_context import positive_id, watch_actions
from resources.lib.utils_logging import log
from resources.lib.stream_state import get_streams, attach_subtitles, publish_active_streams, source_video_id
from resources.lib.stream_quality import stream_quality
from resources.lib.playback_identity import (EXPECTED_OWNER, EXPECTED_URL, EXPECTED_SOURCE, EXPECTED_PROVIDER,
                                              EXPECTED_VIEW_ID, EXPECTED_VIEW_BINDING, VIEW_ID, VIEW_BINDING,
                                              expect_stream, stream_key)
from resources.lib import cache_manager
from resources.lib.utils_files import SafeVFSFile
from resources.lib.utils_notification import (
    notify_error,
    notify_info,
    notify_ok
)
from resources.lib.skip_intro import prompt_bounds
from resources.lib.utils_settings import (
    get_setting_int_with_bounds,
    get_setting_str,
    get_setting_bool,
    get_setting_int,
    get_setting_str
)
from resources.lib.utils_theme import (
    Colors,
    Icons
)
from resources.lib.utils import (
    add_next_page_item,
    safe_post,
    safe_get,
    get_url
)

TRAKT_OAUTH_URL = "https://api.trakt.tv/oauth/"
TRAKT_AUTHORIZE_URL = TRAKT_OAUTH_URL + "authorize"
TRAKT_TOKEN_URL = TRAKT_OAUTH_URL + "token"
TRAKT_DEVICE_CODE_URL = TRAKT_OAUTH_URL + "device/code"
TRAKT_DEVICE_TOKEN_URL = TRAKT_OAUTH_URL + "device/token"

_addon = xbmcaddon.Addon(id="plugin.video.play_er")
_session = requests.Session()
_handle = None

TRAKT_LOCK = threading.Lock()

# SCROBBLING & MONITOR SETUP
TRAKT_SCROBBLE_URL = "https://api.trakt.tv/scrobble/"
TRAKT_SCROBBLE_TIMEOUT = 10
TRAKT_SCROBBLE_MAX_RETRIES = 2
TRAKT_SCROBBLE_RATE_LIMIT_WAIT = 1
TRAKT_TOKEN_REFRESH_TIMEOUT = 15

_GLOBAL_PLAYER_MONITOR = None


def _next_lower_stream(streams, playing_file):
    """Find a lower stream, retaining the fallback for unknown redirects."""
    if not isinstance(playing_file, str) or not playing_file:
        return None

    ordered = []
    for label, url in streams.items():
        if not isinstance(label, str) or not stream_key(url):
            continue
        if 'ORIGINAL' in label.upper():
            quality = 9999
        else:
            quality = stream_quality(label) or 0
        ordered.append((quality, url, label))
    ordered.sort(key=lambda entry: entry[0], reverse=True)
    if len({stream_key(url) for _, url, _ in ordered}) < 2:
        return None

    current_key = stream_key(playing_file)
    matches = [index for index, (_, url, _) in enumerate(ordered) if stream_key(url) == current_key]
    if not matches:
        current_base = playing_file.split('|', 1)[0].split('?', 1)[0]
        if not current_base:
            return None
        matches = [index for index, (_, url, _) in enumerate(ordered)
                   if url.split('|', 1)[0].split('?', 1)[0] == current_base]
        if len({stream_key(ordered[index][1]) for index in matches}) > 1:
            return None
        if not matches:
            # Preserve the existing lowest-quality fallback for unknown redirects.
            return ordered[-1][1], ordered[-1][2]

    current_index = max(matches)
    current_quality = ordered[current_index][0]
    for quality, url, label in ordered[current_index + 1:]:
        if quality < current_quality and stream_key(url) != current_key:
            return url, label
    return None


def _trakt_set_globals(addon=None, session=None, handle=None):
    global _addon, _session, _handle
    with TRAKT_LOCK:
        if addon is not None:
            _addon = addon
        if session is not None:
            _session = session
        elif _session is None:
            _session = requests.Session()
        if handle is not None:
            _handle = handle


def save_trakt_cache(cache_name, data, section="TRAKT"):
    cache_manager.cache_set(section, cache_name, data)


def load_trakt_cache(cache_name, ttl_hours=None, section="TRAKT"):
    return cache_manager.cache_get(section, cache_name)


def _widget_credential_binding(access, refresh):
    return hashlib.sha256(json.dumps([access, refresh]).encode()).hexdigest()


def _widget_account(addon):
    access = addon.getSetting('trakt_access_token').strip()
    refresh = addon.getSetting('trakt_refresh_token').strip()
    if not (access or refresh):
        return None
    binding = _widget_credential_binding(access, refresh)
    current, _, stable = addon.getSetting('af3_trakt_account_key').partition(':')
    return stable if current == binding and re.fullmatch(r'[0-9a-f]{64}', stable) else binding


def _widget_cache(addon):
    from resources.lib.trakt_widget_cache import WidgetCache

    return WidgetCache(data_path('TRAKT-WIDGETS.db'))


def _widget_data(addon, key, ttl, loader, stale_for=86400):
    account = _widget_account(addon)
    if not account:
        return None
    def load_for_account():
        if account != _widget_account(addon):
            return None
        data = loader()
        return data if account == _widget_account(addon) else None

    try:
        cache = _widget_cache(addon)
    except OSError:
        return load_for_account()
    result = cache.get(account, key, load_for_account, ttl, stale_for=stale_for)
    return result if account == _widget_account(addon) else None


def _public_widget_account(client_id):
    return 'public:' + hashlib.sha256(client_id.encode()).hexdigest()


def _widget_trakt_request(addon, path, expected=list, *, public_client=None):
    import sqlite3

    account = _public_widget_account(public_client) if public_client else _widget_account(addon)
    try:
        cache = _widget_cache(addon)
    except OSError:
        cache = None
    if cache and cache.rate_limited(account):
        return None
    try:
        url = 'https://api.trakt.tv/' + path
        if public_client:
            response = _session.get(url, headers={'trakt-api-version': '2', 'trakt-api-key': public_client},
                                    timeout=5)
        else:
            response = handle_trakt_401(url, addon=addon, session=_session, retry_rate_limit=False)
        if response is None:
            return None
        if response.status_code == 429:
            try:
                delay = max(1, int(response.headers.get('Retry-After', 60)))
            except (TypeError, ValueError):
                delay = 60
            if cache:
                try:
                    cache.defer_requests(account, delay)
                except sqlite3.Error:
                    pass
            return None
        if response.status_code != 200:
            return None
        data = response.json()
        if not isinstance(data, expected):
            return None
        return data, {key: value for key, value in response.headers.items()
                      if key.lower() == 'x-pagination-page-count'}
    except (ValueError, requests.exceptions.RequestException):
        return None


def _is_trakt_widget(params):
    from resources.lib.catalog_widgets import is_widget
    return is_widget(params)


def _trakt_feed_page(addon, params):
    try:
        page = min(1000, max(1, int(params.get('page', 1))))
    except (TypeError, ValueError):
        page = 1
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20, 1, 100)
    if _is_trakt_widget(params):
        from resources.lib.af3_widgets import widget_limit

        limit = widget_limit() or get_setting_int_with_bounds(addon, 'af3_widget_items', 20, 6, 40)
    return page, limit


def _trakt_progress_ttl(addon):
    return get_setting_int_with_bounds(addon, 'af3_trakt_progress_ttl', 45, 15, 180)


def _trakt_recommendation_ttl(addon):
    return 3600 * get_setting_int_with_bounds(addon, 'af3_trakt_recommendation_hours', 6, 1, 24)


def _feed_image(item, key):
    images = item.get('images') or {}
    urls = images.get(key) if isinstance(images, dict) else None
    if not isinstance(urls, list) or not urls or not isinstance(urls[0], str):
        return ''
    url = urls[0].strip()
    return (url if url.startswith(('http://', 'https://')) else 'https://' + url.lstrip('/')) if url else ''


def _widget_media_fields(media):
    runtime = str(media.get('runtime') or '')
    return {
        'duration': int(runtime) * 60 if runtime.isdecimal() else 0,
        'genre': media.get('genres') or [],
        'studio': media.get('network') or '',
        'premiered': (media.get('released') or media.get('first_aired') or '')[:10],
        'mpaa': media.get('certification') or '',
        'imdb_id': (media.get('ids') or {}).get('imdb') or '',
    }


def _set_widget_art(item, media, progress=0, duration=0):
    art = {key: value for key, value in {
        'clearlogo': _feed_image(media, 'clearlogo') or _feed_image(media, 'logo'),
        'banner': _feed_image(media, 'banner'),
        'landscape': _feed_image(media, 'landscape') or _feed_image(media, 'fanart'),
    }.items() if value}
    if art:
        item.setArt(art)
    if not 0 < progress < 100:
        return
    item.setProperty('WatchedProgress', str(min(99, max(1, round(progress)))))
    try:
        duration = float(duration)
    except (TypeError, ValueError, OverflowError):
        return
    if 0 < duration < float('inf'):
        item.getVideoInfoTag().setResumePoint(duration * progress / 100, duration)


def _widget_play_url(meta):
    # Kodi paths stay compact. The source picker and player hydrate full details on demand.
    fields = ('title', 'tv_show_title', 'tmdb_id', 'media_type', 'season', 'episode',
              'year', 'poster', 'fanart', 'thumb', 'progress')
    payload = json.dumps({key: meta[key] for key in fields if key in meta},
                         ensure_ascii=False, separators=(',', ':'))
    if meta.get('media_type') == 'tv' and meta.get('tmdb_id'):
        return get_url(action='listing_tmdb_tv', tmdb_id=meta['tmdb_id'], meta=payload)
    if meta.get('media_type') != 'tv':
        return get_url(action='find_sources', meta=payload)
    return get_url(action='listing_search', name=meta.get('title'))


def _invalidate_trakt_widgets(addon, media_type, watched, meta=None):
    import sqlite3

    account = _widget_account(addon)
    if not account:
        return
    kind = 'movies' if media_type == 'movie' else 'episodes'
    try:
        cache = _widget_cache(addon)
        cache.invalidate(account, f'resume:{kind}:')
        if kind == 'episodes':
            cache.invalidate(account, 'next:list')
        if watched:
            cache.invalidate(account, f'history:{kind}')
            cache.invalidate(account, f'catalog:history:{kind}:')
            cache.invalidate(account, 'catalog:watchlist:')
            cache.invalidate(account, f'because:{kind}:')
            cache.invalidate(account, f'recommended:{"movies" if kind == "movies" else "shows"}:')
            if kind == 'episodes':
                if (meta or {}).get('tmdb_id'):
                    cache.invalidate(account, f'next:show:{meta["tmdb_id"]}:')
                    cache.invalidate(account, f'progress:show:{meta["tmdb_id"]}:')
                else:
                    cache.invalidate(account, 'next:show:')
                    cache.invalidate(account, 'progress:show:')
        win = xbmcgui.Window(10000)
        win.setProperty(f'play_er.trakt_widget_resume_{kind}', str(time.time_ns()))
        if watched:
            win.setProperty(f'play_er.trakt_widget_watched_{kind}', str(time.time_ns()))
    except (OSError, sqlite3.Error):
        pass


def _personal_list_cache_key(addon, section, key):
    """Keep cached pages specific to an account and Kodi session."""
    token = addon.getSetting("trakt_access_token").strip() or _get_trakt_access_token()
    if not token:
        return None
    identity = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"{key}_{identity}_{cache_manager.personal_cache_epoch(section)}"


def _invalidate_personal_list(section):
    # Leave the public Trakt catalogue and persistent user data intact.
    cache_manager.cache_clear(section, notify_success=False)
    import sqlite3
    key = {'TRAKT_WATCHLIST': 'watchlist', 'TRAKT_FAVORITES': 'favorites'}.get(section)
    account = _widget_account(_addon)
    if key and account:
        try:
            _widget_cache(_addon).invalidate(account, f'catalog:{key}:')
        except (OSError, sqlite3.Error):
            pass


def _get_trakt_access_token(addon=None):
    try:
        token = (addon or _addon).getSetting("trakt_access_token").strip()
        if token:
            return token
    except Exception:
        pass
    try:
        cached = cache_manager.user_data_get("trakt_access_token")
        if cached:
            return str(cached).strip()
    except Exception:
        pass
    return ""


def _get_trakt_refresh_token(addon=None):
    try:
        token = (addon or _addon).getSetting("trakt_refresh_token").strip()
        if token:
            return token
    except Exception:
        pass
    try:
        cached = cache_manager.user_data_get("trakt_refresh_token")
        if cached:
            return str(cached).strip()
    except Exception:
        pass
    return ""


def _tmdb_show_art(tmdb_client, tmdb_id):
    if not tmdb_id:
        return {}
    try:
        details = tmdb_client.get_full_details("tv", tmdb_id)
        if not details:
            return {}
        poster = details.get("poster_path")
        backdrop = details.get("backdrop_path")
        return {
            "poster": f"{tmdb_client.image_base_url}w500{poster}" if poster else "",
            "fanart": f"{tmdb_client.image_base_url}original{backdrop}" if backdrop else "",
            "thumb": f"{tmdb_client.image_base_url}w500{poster}" if poster else "",
        }
    except Exception as exc:
        log(f"TRAKT ART - TMDB show {tmdb_id}: {exc}", xbmc.LOGWARNING)
        return {}


def process_and_add_item(handle, addon, tmdb_client, media, media_type, tmdb_id, extra_context=None, label_suffix=None, ensure_art=False, *, lightweight=False, resume_progress=0, item_url=None, localized=None, list_properties=None):
    use_tmdb = not lightweight and addon.getSettingBool('trakt_prefer_czech_search') and tmdb_id
    tmdb_checked = bool(use_tmdb)
    props = {}

    if use_tmdb:
        t_type = "tv" if media_type == "show" else "movie"
        details = tmdb_client.get_full_details(t_type, tmdb_id, lang='cs-CZ')

        if not details:
            t_type_alt = "movie" if t_type == "tv" else "tv"
            details = tmdb_client.get_full_details(t_type_alt, tmdb_id, lang='cs-CZ')
            if details:
                media_type = "show" if t_type_alt == "tv" else "movie"

        if details:
            props = tmdb_client._build_metadata_props(details, "tv" if media_type == "show" else "movie")
        else:
            use_tmdb = False

    if not props:
        props = {
            "tmdb_id": tmdb_id,
            "media_type": "tv" if media_type == "show" else "movie",
            "title": media.get("title", "Neznámý"),
            "original_title": media.get("title"),
            "year": str(media.get("year", "")),
            "plot": media.get("overview", ""),
            "rating": f"{media.get('rating', 0):.1f}" if media.get('rating') else "",
            "votes": str(media.get('votes', "")),
        }

        if isinstance(media.get("images"), dict):
            imgs = media["images"]
            if imgs.get("poster") and isinstance(imgs["poster"], list) and imgs["poster"]:
                props["poster"] = imgs["poster"][0]
            if imgs.get("fanart") and isinstance(imgs["fanart"], list) and imgs["fanart"]:
                props["fanart"] = imgs["fanart"][0]

        for k in ["poster", "fanart"]:
            val = props.get(k)
            if val and isinstance(val, str) and not val.startswith("http"):
                props[k] = "https://" + val

    if lightweight:
        props.update(_widget_media_fields(media))
        props['thumb'] = _feed_image(media, 'thumb') or props.get('poster') or ''
        if resume_progress:
            props['progress'] = resume_progress
    if localized:
        props.update(localized)
    if ensure_art and not lightweight and not use_tmdb:
        props["poster"] = ""
        props["fanart"] = ""
    if ensure_art and not lightweight and tmdb_id and not use_tmdb and not tmdb_checked:
        try:
            details = tmdb_client.get_full_details("tv" if media_type == "show" else "movie", tmdb_id)
            if details:
                poster = details.get("poster_path")
                backdrop = details.get("backdrop_path")
                if poster:
                    props["poster"] = f"{tmdb_client.image_base_url}w500{poster}"
                    props["thumb"] = props["poster"]
                if backdrop:
                    props["fanart"] = f"{tmdb_client.image_base_url}original{backdrop}"
        except Exception as exc:
            log(f"TRAKT ART - TMDB {media_type} {tmdb_id}: {exc}", xbmc.LOGWARNING)

    title = props.get('title')
    year = props.get('year')
    label = f"{title} ({year})" if year else title
    if label_suffix:
        label += label_suffix

    li = xbmcgui.ListItem(label=label)
    fill_type = "movie" if media_type == "movie" else "tvshow"
    tmdb_client.fill_list_item(li, props, fill_type)
    for key, value in (list_properties or {}).items():
        li.setProperty(key, str(value))
    if lightweight:
        _set_widget_art(li, media, resume_progress, props['duration'])
    if ensure_art and not props.get("poster"):
        li.setArt({"icon": Icons.MOVIE if media_type == "movie" else Icons.TVSHOW})

    ids = media.get('ids') or {}
    trakt_id = ids.get('trakt')
    card = dict(props, imdb_id=ids.get('imdb') or props.get('imdb_id'))
    actions = watch_actions(card, tmdb_id, media_type, trakt_id=trakt_id)
    context = list(extra_context or ())
    if any('action=trakt_watchlist&' in url and 'remove=' in url for _, url in context):
        actions.pop('trakt_watchlist', None)
    context.extend(actions.values())

    try:
        media_type_param = "movie" if media_type == "movie" else "tv"
        player_menu_params = {
            'action': 'show_player_menu',
            'tmdb_id': tmdb_id or "",
            'media_type': media_type_param,
            'title': title,
            'context': 'trakt',
            'props': json.dumps({}),
        }
        context.append((f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(**player_menu_params)})"))
    except Exception:
        pass

    if media.get("trailer"):
        tr = media["trailer"]
        if "youtube" in tr or "youtu.be" in tr:
            try:
                vid = tr.split("v=")[-1].split("&")[0] if "v=" in tr else tr.split("/")[-1]
                url = f"plugin://plugin.video.tube_er/?action=play&videoId={vid}"
                context.append((f"[COLOR {Colors.ORANGE}]► PŘEHRÁT TRAILER[/COLOR]", f"PlayMedia({url})"))
            except Exception:
                pass

    context.append((f"[COLOR {Colors.ORANGE}]► VYHLEDAT TITUL[/COLOR]", f"RunPlugin({get_url(action='search_title', name=title)})"))

    context.append((f"[COLOR {Colors.LIMEGREEN}][ MENU NASTAVENÍ ][/COLOR]", "Addon.OpenSettings(plugin.video.play_er)"))
    li.addContextMenuItems(_sf_cm_items(context))

    action_props = props if use_tmdb else {
        "tmdb_id": tmdb_id,
        "title": title,
        "year": year,
        "plot": props.get('plot'),
        "media_type": "tv" if media_type == "show" else "movie",
        "poster": props.get("poster"),
        "fanart": props.get("fanart")
    }

    if lightweight:
        url = item_url or _widget_play_url(props)
    else:
        from resources.lib.utils import store_meta_in_cache
        meta_key = store_meta_in_cache(action_props)
        if media_type == "movie":
            url = get_url(action="find_sources", meta=meta_key)
        else:
            url = get_url(action="listing_tmdb_tv", tmdb_id=tmdb_id, meta=meta_key)

    xbmcplugin.addDirectoryItem(handle, url, li, True)


def trakt_refresh_token(addon, session=None, *, current=None):
    if current is None:
        _trakt_set_globals(addon=addon, session=session)
        addon, session = _addon, _session
    elif not current():
        return False
    trakt_client_id = addon.getSetting("trakt_client_id").strip()
    trakt_client_secret = addon.getSetting("trakt_client_secret").strip()
    trakt_refresh_token_str = _get_trakt_refresh_token(addon)

    if not all([trakt_client_id, trakt_client_secret, trakt_refresh_token_str]):
        log("TRAKT REFRESH - Chybí přihlašovací údaje nebo refresh_token", xbmc.LOGWARNING)
        return False

    headers = {
        "Content-Type": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": trakt_client_id
    }
    payload = {
        "client_id": trakt_client_id,
        "client_secret": trakt_client_secret,
        "refresh_token": trakt_refresh_token_str,
        "grant_type": "refresh_token",
        "redirect_uri": "urn:ietf:wg:oauth:2.0:oob",
    }

    try:
        response = safe_post(session, TRAKT_TOKEN_URL, headers=headers, json=payload, timeout=TRAKT_TOKEN_REFRESH_TIMEOUT)
        if response is None or response.status_code != 200:
            log(f"TRAKT REFRESH - Obnova selhala (Status {getattr(response, 'status_code', 'None')})", xbmc.LOGWARNING)
            return False

        token_data = response.json()
        new_access_token = token_data.get("access_token", "")
        new_refresh_token = token_data.get("refresh_token", "")

        if new_access_token and new_refresh_token and (current is None or current()):
            widget_account = _widget_account(addon)
            if widget_account:
                binding = _widget_credential_binding(new_access_token, new_refresh_token)
                addon.setSetting('af3_trakt_account_key', f'{binding}:{widget_account}')
            addon.setSetting("trakt_access_token", new_access_token)
            addon.setSetting("trakt_refresh_token", new_refresh_token)

            try:
                cache_manager.user_data_set("trakt_access_token", new_access_token)
                cache_manager.user_data_set("trakt_refresh_token", new_refresh_token)
            except Exception:
                pass

            log("TRAKT REFRESH - Token úspěšně obnoven", xbmc.LOGINFO)
            return True
        return False
    except Exception as e:
        log(f"TRAKT REFRESH - Výjimka při obnově tokenu: {str(e)}", xbmc.LOGERROR)
        return False


def trakt_authenticate(addon, session=None):
    _trakt_set_globals(addon=addon, session=session)
    fresh_addon = xbmcaddon.Addon(id="plugin.video.play_er")
    trakt_client_id = fresh_addon.getSetting("trakt_client_id").strip()
    trakt_client_secret = fresh_addon.getSetting("trakt_client_secret").strip()

    if not trakt_client_id or not trakt_client_secret:
        notify_error("CONFIG Vyplňte osobní CLIENT ID a SECRET v nastavení!", category="TRAKT", sound=True)
        fresh_addon.openSettings()
        return False

    headers = {
        "Content-Type": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": trakt_client_id
    }
    data_code = {"client_id": trakt_client_id}

    try:
        response = safe_post(_session, TRAKT_DEVICE_CODE_URL, headers=headers, json=data_code, timeout=30)
        if response is None:
            notify_error("AUTH Trakt API neodpovědělo. Zkontrolujte připojení.", category="TRAKT")
            return False

        if response.status_code == 401:
            notify_error("AUTH API Klíč je neplatný! Zkontrolujte zadané Client ID.", category="TRAKT", time=6000)
            return False

        response.raise_for_status()
        device_data = response.json()

        dialog = xbmcgui.Dialog()
        auth_url = f"https://trakt.tv/activate?code={device_data['user_code']}"

        dialog.textviewer(
            "| TRAKT.TV CONNECT : OVĚŘENÍ ÚČTU |",
            f"\n"
            f" 1. OTEVŘETE URL VE WEBOVÉM PROHLÍŽEČI (MOBIL/PC) :\n"
            f"    [B][COLOR orange]{auth_url}[/COLOR][/B]\n\n"
            f" 2. NEBO JDĚTE NA  :  [B]{device_data['verification_url']}[/B]\n"
            f"    A ZADEJTE KÓD  :  [B][COLOR orange]{device_data['user_code']}[/COLOR][/B]\n\n"
            f"========================================\n"
            f" [B][ TENTO KÓD JE PLATNÝ {device_data['expires_in']//60} MINUT ][/B]\n"
            f" [B][COLOR {Colors.ORANGE}][ PO OVĚŘENÍ STISKNĚTE ESC/ZPĚT ][/COLOR][/B]\n"
            f"========================================\n",
        )

        data_token = {
            "client_id": trakt_client_id,
            "client_secret": trakt_client_secret,
            "code": device_data["device_code"],
        }

        interval = device_data.get("interval", 5)
        expires_in = device_data.get("expires_in", 600)
        start_time = time.time()

        progress = xbmcgui.DialogProgress()
        progress.create(f"[B][COLOR {Colors.ORANGE}]○ TRAKT.TV OVĚŘENÍ ○[/COLOR][/B]", "Čekání na uživatelské ověření ...")

        while (time.time() - start_time) < expires_in:
            if progress.iscanceled():
                break
            progress.update(int(((time.time() - start_time) / expires_in) * 100))
            try:
                response = safe_post(_session, TRAKT_DEVICE_TOKEN_URL, headers=headers, json=data_token, timeout=30)
                if response is None:
                    xbmc.sleep(interval * 1000)
                    continue

                if response.status_code == 200:
                    token_data = response.json()
                    fresh_addon.setSetting("trakt_access_token", token_data["access_token"])
                    fresh_addon.setSetting("trakt_refresh_token", token_data["refresh_token"])
                    try:
                        cache_manager.user_data_set("trakt_access_token", token_data["access_token"])
                        cache_manager.user_data_set("trakt_refresh_token", token_data["refresh_token"])
                    except Exception:
                        pass
                    progress.close()
                    notify_ok("AUTH Úspěšně připojeno k TRAKT.TV", category="TRAKT", time=5000)
                    return True
                elif response.status_code in (400, 404):
                    xbmc.sleep(interval * 1000)
                else:
                    break
            except Exception as e:
                log(f"TRAKT - Authentication loop error: {str(e)}", xbmc.LOGERROR)
                break
        progress.close()
        notify_error("TIMEOUT Čas na ověření vypršel nebo došlo k chybě", category="TRAKT")
    except Exception as e:
        log(f"TRAKT - Authentication failed: {str(e)}", xbmc.LOGERROR)
        notify_error("ERROR Chyba při připojování ke TRAKT.TV", category="TRAKT")
    return False


def trakt_get_headers(addon=None, write=False):
    target_addon = addon or _addon
    _trakt_set_globals(addon=target_addon)
    headers = {
        "Content-Type": "application/json",
        "trakt-api-version": "2",
        "trakt-api-key": get_setting_str(target_addon, "trakt_client_id", ""),
        "Accept-Language": get_setting_str(target_addon, "trakt_language", "cs") or "cs",
    }

    access_token = ""
    if write:
        access_token = _get_trakt_access_token()
        if not access_token and "_session" in globals() and _session is not None:
            try:
                win = xbmcgui.Window(10000)
                if win.getProperty("play_er.trakt_refreshing") != "true":
                    win.setProperty("play_er.trakt_refreshing", "true")
                    trakt_refresh_token(addon=target_addon, session=_session)
                    win.clearProperty("play_er.trakt_refreshing")
                access_token = _get_trakt_access_token()
            except Exception as e:
                log(f"TRAKT HEADERS - Refresh error: {e}", xbmc.LOGWARNING)

    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"

    return headers


def handle_trakt_401(url, addon, session=None, method="GET", data=None, *, retry_rate_limit=True):
    _trakt_set_globals(addon=addon, session=session)
    win = xbmcgui.Window(10000)

    refresh_waits = 0
    while win.getProperty("play_er.trakt_refreshing") == "true":
        if not retry_rate_limit and refresh_waits >= 4:
            return None
        xbmc.sleep(250)
        refresh_waits += 1

    headers = trakt_get_headers(addon=_addon, write=True)
    timeout = 15 if retry_rate_limit else 5
    try:
        response = _session.request(method, url, headers=headers, json=data, timeout=timeout)
    except requests.exceptions.RequestException as e:
        log(f"TRAKT - Connection Error: {e}", xbmc.LOGERROR)
        return None

    if retry_rate_limit and response is not None and response.status_code == 429:
        try:
            retry_after = int(response.headers.get("Retry-After", 1))
        except Exception:
            retry_after = 1
        xbmc.sleep(retry_after * 1000)
        try:
            response = _session.request(method, url, headers=headers, json=data, timeout=timeout)
        except requests.exceptions.RequestException:
            return None

    if response is not None and response.status_code == 401:
        log("TRAKT - 401 Unauthorized, zkouším refresh tokenu...", xbmc.LOGINFO)
        win.setProperty("play_er.trakt_refreshing", "true")
        refresh_success = trakt_refresh_token(addon=_addon, session=_session)
        win.clearProperty("play_er.trakt_refreshing")

        if refresh_success:
            headers = trakt_get_headers(addon=_addon, write=True)
            response = _session.request(method, url, headers=headers, json=data, timeout=timeout)
            if response and response.status_code == 401:
                notify_error("AUTH API klíče nebo token jsou neplatné, reautorizujte", category="TRAKT")
                return None
        else:
            notify_error("AUTH Obnova tokenu selhala, zkontrolujte přihlášení Trakt", category="TRAKT")
            return None

    return response


def get_tmdb_id(trakt_id, media_type):
    cache_key = f"trakt_to_tmdb_{media_type}_{trakt_id}"
    cached_id = load_trakt_cache(cache_key)
    if cached_id is not None:
        return cached_id

    url = f"https://api.trakt.tv/{media_type}s/{trakt_id}"
    try:
        response = safe_get(_session, url, headers=trakt_get_headers(addon=_addon), timeout=10)
        if response is not None and response.status_code == 200:
            data = response.json()
            tmdb_id = data.get("ids", {}).get("tmdb")
            if tmdb_id:
                save_trakt_cache(cache_key, tmdb_id)
                return tmdb_id
    except Exception:
        pass
    return None


def get_trakt_id(tmdb_id, media_type, session, addon):
    cache_key = f"tmdb_to_trakt_id_{media_type}_{tmdb_id}"
    cached_id = load_trakt_cache(cache_key)
    if cached_id is not None:
        return cached_id

    url = f"https://api.trakt.tv/search/tmdb/{tmdb_id}?type={media_type}"
    try:
        response = safe_get(session, url, headers=trakt_get_headers(addon=addon), timeout=10)
        if response is not None and response.status_code == 200:
            data = response.json()
            if data and len(data) > 0:
                target_block = data[0].get(media_type, {})
                trakt_id = target_block.get("ids", {}).get("trakt")
                if trakt_id:
                    save_trakt_cache(cache_key, trakt_id)
                    return trakt_id
    except Exception as e:
        log(f"TRAKT get_trakt_id error: {e}", xbmc.LOGWARNING)
    return None


def get_trakt_episode_id(show_tmdb_id, season_num, episode_num, session, addon):
    if not all([show_tmdb_id, season_num is not None, episode_num is not None]):
        return None

    cache_key = f"trakt_episode_id_{show_tmdb_id}_{season_num}_{episode_num}"
    cached_id = load_trakt_cache(cache_key)
    if cached_id:
        return cached_id

    show_trakt_id = get_trakt_id(show_tmdb_id, "show", session, addon)
    if not show_trakt_id:
        return None

    episode_url = f"https://api.trakt.tv/shows/{show_trakt_id}/seasons/{season_num}/episodes/{episode_num}"
    try:
        response = handle_trakt_401(episode_url, addon=addon, session=session, method="GET")
        if response and response.status_code == 200:
            episode_data = response.json()
            trakt_episode_id = episode_data.get("ids", {}).get("trakt")
            if trakt_episode_id:
                save_trakt_cache(cache_key, trakt_episode_id)
                return trakt_episode_id
    except Exception as e:
        log(f"TRAKT get_trakt_episode_id error: {e}", xbmc.LOGWARNING)
    return None


def _czech_widget_key(kind, ident, episode=None):
    tmdb_id = str(ident or '')
    if not re.fullmatch(r'[1-9][0-9]*', tmdb_id):
        return None
    if episode is not None:
        try:
            season, number = int(episode['season']), int(episode['number'])
            if season >= 0 and number > 0:
                return f'tv/{tmdb_id}/season/{season}/episode/{number}'
        except (TypeError, KeyError, ValueError):
            pass
        return None
    return f'{"tv" if kind == "show" else "movie"}/{tmdb_id}'


def _czech_widget_metadata(addon, cards):
    if not addon.getSettingBool('trakt_prefer_czech_search') or not addon.getSetting('api_key').strip():
        return {}
    keys = set()
    for row, kind in cards:
        if kind == 'episode':
            show = row.get('show') or {}
            show_id = (show.get('ids') or {}).get('tmdb')
            keys.add(_czech_widget_key('show', show_id))
            keys.add(_czech_widget_key('show', show_id, row.get('episode') or {}))
        else:
            keys.add(_czech_widget_key(kind, (row.get('ids') or {}).get('tmdb')))
    keys.discard(None)
    if not keys:
        return {}
    try:
        cached = _widget_cache(addon).peek('tmdb-cs-widget-v1', sorted(keys))
    except OSError:
        return {}
    missing = sorted(keys - cached.keys())[:12]
    if missing:
        stamp = hashlib.sha256(json.dumps(missing).encode()).hexdigest()
        win = xbmcgui.Window(10000)
        prop = 'play_er.trakt_widget_cz_pending.' + stamp
        if not win.getProperty(prop):
            win.setProperty(prop, str(time.time() + 120))
            url = get_url(action='trakt_widget_localize', paths=json.dumps(missing), stamp=stamp)
            xbmc.executebuiltin(f'RunPlugin({url})')
        else:
            try:
                if float(win.getProperty(prop)) < time.time():
                    win.clearProperty(prop)
            except ValueError:
                win.clearProperty(prop)
    return cached


def localize_widget_metadata(params, addon, handle, session=None):
    try:
        candidates = json.loads(params.get('paths', '[]'))
    except (ValueError, TypeError):
        return
    if not isinstance(candidates, list):
        return
    paths = list(dict.fromkeys(path for path in candidates[:12] if isinstance(path, str)
                              and re.fullmatch(r'(?:movie|tv)/[1-9][0-9]*(?:/season/[0-9]+/episode/[1-9][0-9]*)?', path)))
    if not paths or not addon.getSettingBool('trakt_prefer_czech_search'):
        return
    stamp = hashlib.sha256(json.dumps(paths).encode()).hexdigest()
    if params.get('stamp') != stamp:
        return
    win = xbmcgui.Window(10000)
    from resources.lib.tmdb import TMDB
    client = TMDB(addon, handle, session)
    if not client.api_key:
        win.clearProperty('play_er.trakt_widget_cz_pending.' + stamp)
        return
    try:
        cache = _widget_cache(addon)

        def load(path):
            def fetch():
                row = client._fetch(path, language_override='cs-CZ', skip_filter=True, cache_key='')
                if not isinstance(row, dict) or not row.get('id'):
                    return None
                kind = 'episode' if '/episode/' in path else path.split('/')[0]
                genres = {entry['id']: entry['name'] for entry in row.get('genres', [])
                          if isinstance(entry, dict) and 'id' in entry and 'name' in entry}
                props = client._build_metadata_props(row, kind, genre_names=genres)
                fields = ('title', 'plot', 'genre', 'studio', 'duration', 'premiered',
                          'fanart', 'poster', 'thumb')
                return {key: props[key] for key in fields if props.get(key)}

            return cache.get('tmdb-cs-widget-v1', path, fetch, 604800, stale_for=1209600)

        with ThreadPoolExecutor(max_workers=min(2, len(paths))) as pool:
            updated = any(list(pool.map(load, paths)))
        if updated:
            win.setProperty('play_er.trakt_widget_metadata_revision', str(time.time_ns()))
    except (OSError, ValueError):
        pass
    finally:
        win.setProperty('play_er.trakt_widget_cz_pending.' + stamp, str(time.time() + 30))


def _catalog_widget_spec(action, params, page, limit):
    category = params.get('category')
    query = {'extended': 'full,images', 'page': page, 'limit': limit}
    private = action in ('watchlist', 'favorites', 'list_items', 'history', 'calendar')
    ttl = 90 if private else 900
    if action == 'boxoffice':
        path, category = 'movies/boxoffice', 'movies'
    elif action == 'list_items':
        list_id = str(params.get('list_id') or '')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', list_id):
            return None
        path, category = f'users/me/lists/{list_id}/items', 'mixed'
    elif action == 'history':
        if category == 'shows':
            category = 'episodes'
        if category not in ('movies', 'episodes'):
            return None
        path = f'users/me/history/{category}'
    elif category not in ('movies', 'shows'):
        return None
    elif action == 'genres':
        genre = params.get('genre')
        if not genre:
            return None
        path = f'{category}/popular'
        query['genres'] = genre
        if params.get('year'):
            query['years'] = params['year']
    elif action == 'calendar':
        try:
            days = min(30, max(1, int(params.get('days', 14))))
        except (TypeError, ValueError):
            days = 14
        path = f'calendars/my/{category}/{date.today().isoformat()}/{days}'
    elif action in ('watchlist', 'favorites'):
        path = f'users/me/{action}/{category}'
    else:
        path = f'{category}/{action}'
    return path + '?' + urlencode(query), category, private, ttl


def _widget_cards(rows, category):
    for row in rows:
        if not isinstance(row, dict):
            continue
        if category == 'episodes':
            yield row, row, 'episode'
            continue
        kind = row.get('type') if category == 'mixed' else ('movie' if category == 'movies' else 'show')
        if kind not in ('movie', 'show'):
            continue
        media = row.get(kind) or row
        if isinstance(media, dict) and media.get('title'):
            yield row, media, kind


def _catalog_rank(section, row):
    property_name = {'watchlist': 'watchlist_rank', 'favorites': 'favorites_rank'}.get(section)
    return {property_name: row['rank']} if property_name and row.get('rank') is not None else {}


def _catalog_removal(section, row, media, kind, *, list_id=None):
    ident = positive_id(row.get('id') if section == 'history' else (media.get('ids') or {}).get('trakt'))
    if not ident:
        return []
    if section == 'watchlist':
        category = 'movies' if kind == 'movie' else 'shows'
        url = get_url(action='trakt_watchlist', category=category, remove=ident)
    elif section in ('favorites', 'history', 'list_items'):
        params = {'list_id': list_id} if section == 'list_items' else {}
        url = get_url(action='trakt_remove_catalog_item', section=section, media_id=ident,
                      media_type=kind, **params)
    else:
        return []
    return [(f'[COLOR {Colors.RED}]► ODEBRAT POLOŽKU[/COLOR]', f'RunPlugin({url})')]


def _display_catalog_widget(action, params, addon, handle, session):
    if not _is_trakt_widget(params) or any(key in params for key in ('remove', 'reauth', 'show_id')):
        return False
    page, limit = _trakt_feed_page(addon, params)
    spec = _catalog_widget_spec(action, params, page, limit)
    if not spec:
        return False
    path, category, private, ttl = spec
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    key = f'catalog:{action}:{category}:{path}'
    if private:
        data = _widget_data(addon, key, ttl, lambda: _widget_trakt_request(addon, path))
    else:
        client_id = addon.getSetting('trakt_client_id').strip()
        data = None
        if client_id:
            def request():
                return _widget_trakt_request(addon, path, public_client=client_id)
            try:
                data = _widget_cache(addon).get(_public_widget_account(client_id), key, request, ttl)
            except OSError:
                data = request()
    from resources.lib.tmdb import TMDB
    client = TMDB(addon, handle, _session)
    cards = list(_widget_cards(data[0][:limit] if data is not None else [], category))
    localized = _czech_widget_metadata(addon, [(media, kind) for _, media, kind in cards])
    for row, media, kind in cards:
        context = _catalog_removal(action, row, media, kind, list_id=params.get('list_id'))
        if kind == 'episode':
            _render_trakt_episode(handle, client, row, localized=localized, extra_context=context)
            continue
        ids = media.get('ids') or {}
        suffix = ''
        if action == 'calendar' and row.get('first_aired'):
            suffix = f" [{row['first_aired'][:10]}]"
        elif action == 'boxoffice' and isinstance(row.get('revenue'), (int, float)):
            suffix = f" [${row['revenue']:,.0f}]"
        process_and_add_item(handle, addon, client, media, kind, ids.get('tmdb'),
                             extra_context=context, label_suffix=suffix, ensure_art=True, lightweight=True,
                             localized=localized.get(_czech_widget_key(kind, ids.get('tmdb'))),
                             list_properties=_catalog_rank(action, row))
    content = {'movies': 'movies', 'shows': 'tvshows', 'episodes': 'episodes', 'mixed': 'videos'}
    xbmcplugin.setContent(handle, content[category])
    from resources.lib.af3_widgets import add_more

    add_more(handle, len(cards))
    xbmcplugin.endOfDirectory(handle, succeeded=data is not None, cacheToDisc=False)
    return True


def trakt_trending(params, addon, handle, session=None):
    if _display_catalog_widget('trending', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    xbmcplugin.setPluginCategory(_handle, "Trakt Trending")

    if not addon.getSetting("trakt_client_id").strip():
        notify_error("CONFIG Chybí Client ID v nastavení (Osobní API klíč)", category="TRAKT", sound=True)
        addon.openSettings()
        xbmcplugin.endOfDirectory(handle)
        return

    if "category" not in params:
        for cat, label, icon in [("movies", "FILMY", Icons.MOVIE), ("shows", "SERIÁLY", Icons.TVSHOW)]:
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]TRENDY : {label}")
            li.setArt({"icon": icon})
            xbmcplugin.addDirectoryItem(_handle, get_url(action="trakt_trending", category=cat), li, True)
        xbmcplugin.endOfDirectory(_handle)
        return

    category = params.get("category", "movies")
    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)

    use_czech = addon.getSettingBool('trakt_prefer_czech_search')
    lang_suffix = "_cs" if use_czech else ""
    cache_key = f"trakt_trending_{category}_{page}{lang_suffix}_limit_{limit}"

    cached_content = load_trakt_cache(cache_key)
    if cached_content and isinstance(cached_content, (tuple, list)) and len(cached_content) == 2:
        items_data, headers = cached_content
    else:
        items_data, headers = None, None

    if not items_data:
        url = f"https://api.trakt.tv/{category}/trending?extended=full,images&page={page}&limit={limit}"
        response = safe_get(_session, url, headers=trakt_get_headers(addon=_addon), timeout=10)
        if not response or response.status_code != 200:
            notify_error("ERROR Chyba při načítání trendů", category="TRAKT")
            return
        items_data = response.json()
        headers = dict(response.headers)
        save_trakt_cache(cache_key, (items_data, headers))

    for item in items_data:
        media_type_key = "movie" if category == "movies" else "show"
        if media_type_key not in item:
            continue
        media = item[media_type_key]
        tmdb_id = media.get("ids", {}).get("tmdb")
        process_and_add_item(_handle, _addon, tmdb_client, media, media_type_key, tmdb_id)

    add_next_page_item(_handle, "trakt_trending", headers, page, category=category)
    xbmcplugin.setContent(_handle, "movies" if category == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(_handle)


def trakt_anticipated(params, addon, handle, session=None):
    if _display_catalog_widget('anticipated', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    category = params.get("category", "movies")
    xbmcplugin.setPluginCategory(_handle, f"OČEKÁVANÉ : {category.capitalize()}")

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)

    use_czech = addon.getSettingBool('trakt_prefer_czech_search')
    lang_suffix = "_cs" if use_czech else ""
    cache_key = f"trakt_anticipated_{category}_{page}{lang_suffix}_limit_{limit}"

    cached_content = load_trakt_cache(cache_key)
    if cached_content and isinstance(cached_content, (tuple, list)) and len(cached_content) == 2:
        items_data, headers = cached_content
    else:
        items_data, headers = None, None

    if not items_data:
        url = f"https://api.trakt.tv/{category}/anticipated?extended=full,images&page={page}&limit={limit}"
        response = safe_get(_session, url, headers=trakt_get_headers(addon), timeout=10)
        if not response or response.status_code != 200:
            notify_error("ERROR Chyba při načítání - ANTICIPATED", category="TRAKT")
            xbmcplugin.endOfDirectory(_handle)
            return
        items_data = response.json()
        headers = dict(response.headers)
        save_trakt_cache(cache_key, (items_data, headers))

    for item in items_data:
        media_type_key = "movie" if category == "movies" else "show"
        if media_type_key not in item:
            continue
        media = item[media_type_key]
        tmdb_id = media.get("ids", {}).get("tmdb")
        list_count = item.get('list_count', 0)
        suffix = f"[I][COLOR {Colors.ORANGE}][ {list_count} sleduje ][/COLOR][/I]" if addon.getSettingBool('trakt_show_info') else ""
        process_and_add_item(_handle, _addon, tmdb_client, media, media_type_key, tmdb_id, label_suffix=suffix)

    add_next_page_item(_handle, "trakt_anticipated", headers, page, category=category)
    xbmcplugin.setContent(_handle, "movies" if category == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(_handle)


def trakt_boxoffice(params, addon, handle, session=None):
    if _display_catalog_widget('boxoffice', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    xbmcplugin.setPluginCategory(_handle, "Trakt Box Office")
    cache_key = "trakt_boxoffice_top10"
    items_data = load_trakt_cache(cache_key)
    if isinstance(items_data, tuple):
        items_data = items_data[0]

    if not items_data:
        url = "https://api.trakt.tv/movies/boxoffice?extended=full,images"
        response = safe_get(_session, url, headers=trakt_get_headers(addon), timeout=10)
        if not response or response.status_code != 200:
            xbmcplugin.endOfDirectory(_handle)
            return
        items_data = response.json()
        save_trakt_cache(cache_key, items_data)

    for item in items_data:
        media = item.get('movie')
        if not media:
            continue
        tmdb_id = media.get("ids", {}).get("tmdb")
        revenue = item.get('revenue', 0)
        suffix = f" [I][COLOR {Colors.LIMEGREEN}][ ${revenue:,.0f} ][/COLOR][/I]"
        process_and_add_item(_handle, _addon, tmdb_client, media, "movie", tmdb_id, label_suffix=suffix)

    xbmcplugin.setContent(_handle, "movies")
    xbmcplugin.endOfDirectory(_handle)


def trakt_popular_lists(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    xbmcplugin.setPluginCategory(handle, "Trakt Popular Lists")
    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)

    if "list_id" not in params:
        use_czech = addon.getSettingBool('trakt_prefer_czech_search')
        lang_suffix = "_cs" if use_czech else ""
        cache_key = f"trakt_popular_lists_{page}{lang_suffix}_limit_{limit}"
        cached_content = load_trakt_cache(cache_key)

        if cached_content and isinstance(cached_content, (tuple, list)) and len(cached_content) == 2:
            lists_data, headers = cached_content
        else:
            lists_data, headers = None, None

        if not lists_data:
            url = f"https://api.trakt.tv/lists/popular?extended=full&page={page}&limit={limit}"
            response = safe_get(_session, url, headers=trakt_get_headers(addon=addon), timeout=10)
            if not response or response.status_code != 200:
                return
            lists_data = response.json()
            headers = dict(response.headers)
            save_trakt_cache(cache_key, (lists_data, headers))

        for item in lists_data:
            list_data = item["list"]
            title = list_data.get("name", "Neznámý seznam")
            list_id = list_data["ids"]["trakt"]
            label = f"[UPPERCASE]{title}[/UPPERCASE]"
            if addon.getSettingBool('trakt_show_info'):
                likes = list_data.get("likes", 0)
                item_count = list_data.get("item_count", 0)
                label += f" [I][COLOR {Colors.ORANGE}][ {item_count} položek | {likes} likes ][/COLOR][/I]"

            listitem = xbmcgui.ListItem(label=label)
            listitem.setArt({"icon": Icons.FOLDER})
            video_info = listitem.getVideoInfoTag()
            video_info.setTitle(title)
            video_info.setPlot(list_data.get("description", ""))
            xbmcplugin.addDirectoryItem(handle, get_url(action="trakt_popular_lists", list_id=list_id), listitem, True)

        add_next_page_item(handle, "trakt_popular_lists", headers, page)
        xbmcplugin.endOfDirectory(handle)
        return

    list_id = params["list_id"]
    use_czech = addon.getSettingBool('trakt_prefer_czech_search')
    lang_suffix = "_cs" if use_czech else ""
    cache_key = f"trakt_list_items_{list_id}_{page}{lang_suffix}_limit_{limit}"
    cached_content = load_trakt_cache(cache_key)

    if cached_content and isinstance(cached_content, (tuple, list)) and len(cached_content) == 2:
        items_data, headers = cached_content
    else:
        items_data, headers = None, None

    if not items_data:
        url = f"https://api.trakt.tv/lists/{list_id}/items?extended=full,images&page={page}&limit={limit}"
        response = safe_get(_session, url, headers=trakt_get_headers(addon=addon), timeout=10)
        if not response or response.status_code != 200:
            return
        items_data = response.json()
        headers = dict(response.headers)
        save_trakt_cache(cache_key, (items_data, headers))

    for item in items_data:
        media_type = item.get("type")
        if media_type not in ["movie", "show"]:
            continue
        media = item[media_type]
        tmdb_id = media.get("ids", {}).get("tmdb")
        process_and_add_item(handle, addon, tmdb_client, media, media_type, tmdb_id)

    add_next_page_item(handle, "trakt_popular_lists", headers, page, list_id=list_id)
    xbmcplugin.setContent(handle, "movies")
    xbmcplugin.endOfDirectory(handle)


def trakt_list_items(params, addon, handle, session=None):
    if _display_catalog_widget('list_items', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    list_id = params.get("list_id")
    if not list_id:
        return

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)
    spec = _catalog_widget_spec('list_items', params, page, limit)
    if not spec:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    path, category, _, ttl = spec
    data = _widget_data(addon, f'catalog:list_items:{category}:{path}', ttl,
                        lambda: _widget_trakt_request(addon, path))
    if data is None:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    items, headers = data

    for item in items:
        media_type = item.get("type")
        if media_type not in ["movie", "show"]:
            continue
        media = item[media_type]
        tmdb_id = media.get("ids", {}).get("tmdb")
        extra = _catalog_removal('list_items', item, media, media_type, list_id=list_id)
        process_and_add_item(_handle, _addon, tmdb_client, media, media_type, tmdb_id, extra_context=extra)

    add_next_page_item(_handle, "trakt_list_items", headers, page, list_id=list_id)
    xbmcplugin.setContent(_handle, "videos")
    xbmcplugin.endOfDirectory(_handle, cacheToDisc=False)


def trakt_genres(params, addon, handle, session=None):
    if _display_catalog_widget('genres', params, addon, handle, session):
        return
    _trakt_set_globals(session=session)
    category = params.get("category", "movies")

    if "genre" not in params:
        xbmcplugin.setPluginCategory(handle, f"Genres: {category}")
        cache_key = f"trakt_genres_{category}"
        genres = load_trakt_cache(cache_key)
        if not genres:
            url = f"https://api.trakt.tv/genres/{category}"
            resp = safe_get(_session, url, headers=trakt_get_headers(addon))
            if not resp or resp.status_code != 200:
                xbmcplugin.endOfDirectory(handle)
                return
            genres = resp.json()
            save_trakt_cache(cache_key, genres)
        for g in genres:
            li = xbmcgui.ListItem(label=g['name'])
            li.setArt({"icon": Icons.FOLDER})
            url = get_url(action="trakt_genres", category=category, genre=g['slug'])
            xbmcplugin.addDirectoryItem(handle, url, li, True)
        xbmcplugin.endOfDirectory(handle)
        return

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)
    genre = params["genre"]
    year = params.get("year", "")

    if not year and page == 1:
        kb = xbmc.Keyboard("", "○ ROK NEBO ROZSAH (2000-2025) ○")
        kb.doModal()
        if kb.isConfirmed():
            year = kb.getText()

    cache_key = f"trakt_g_{category}_{genre}_{year}_{page}_limit_{limit}"
    cached = load_trakt_cache(cache_key)
    if cached and isinstance(cached, (tuple, list)) and len(cached) == 2:
        items, headers = cached
    else:
        items, headers = None, None

    if not items:
        q = f"genres={genre}"
        if year:
            q += f"&years={year}"
        url = f"https://api.trakt.tv/{category}/popular?extended=full,images&{q}&page={page}&limit={limit}"
        resp = safe_get(_session, url, headers=trakt_get_headers(addon))
        if not resp or resp.status_code != 200:
            xbmcplugin.endOfDirectory(handle)
            return
        items = resp.json()
        headers = dict(resp.headers)
        save_trakt_cache(cache_key, (items, headers))

    from resources.lib.tmdb import TMDB
    tmdb = TMDB(addon, handle, _session)

    xbmcplugin.setPluginCategory(handle, f"{genre.capitalize()} {year}")
    for media in items:
        key = "movie" if category == "movies" else "show"
        target = media[key] if key in media else media
        tmdb_id = target.get("ids", {}).get("tmdb")
        process_and_add_item(handle, addon, tmdb, target, key, tmdb_id)

    add_next_page_item(handle, "trakt_genres", headers, page, category=category, genre=genre, year=year)
    xbmcplugin.setContent(handle, "movies" if category == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(handle)


def trakt_recommended(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    xbmcplugin.setPluginCategory(_handle, "Trakt Recommended")

    if not _widget_account(addon):
        if not _is_trakt_widget(params):
            notify_error("AUTH Nutné přihlášení k TRAKT.TV", category="TRAKT")
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return

    if "category" not in params:
        for cat, label, icon in [("movies", "FILMY", Icons.MOVIE), ("shows", "SERIÁLY", Icons.TVSHOW)]:
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]DOPORUČENÉ : {label}")
            li.setArt({"icon": icon})
            xbmcplugin.addDirectoryItem(_handle, get_url(action="trakt_recommended", category=cat), li, True)
        xbmcplugin.endOfDirectory(_handle)
        return

    category = params['category']
    if category not in ('movies', 'shows'):
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    widget = _is_trakt_widget(params)
    page, limit = _trakt_feed_page(addon, params)
    data = _widget_data(addon, f'recommended:{category}:{page}:{limit}', _trakt_recommendation_ttl(addon),
                        lambda: _widget_trakt_request(addon,
                            f'recommendations/{category}?extended=full,images&page={page}&limit={limit}'))
    if data is None:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    items, headers = data
    kind = 'movie' if category == 'movies' else 'show'
    localized = _czech_widget_metadata(addon, [(item, kind) for item in items[:limit] if isinstance(item, dict)])
    for media in items[:limit]:
        if isinstance(media, dict):
            tmdb_id = (media.get('ids') or {}).get('tmdb')
            process_and_add_item(handle, addon, tmdb_client, media, kind, tmdb_id, lightweight=True,
                                 localized=localized.get(_czech_widget_key(kind, tmdb_id)))
    if not widget:
        add_next_page_item(handle, 'trakt_recommended', headers, page, category=category)
    xbmcplugin.setContent(handle, 'movies' if category == 'movies' else 'tvshows')
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def _recent_trakt_history(addon, kind):
    data = _widget_data(addon, f'history:{kind}', 300, lambda: _widget_trakt_request(
        addon, f'sync/history/{kind}?page=1&limit=30&extended=full,images'))
    return data[0] if data is not None else None


def _recommendations_after_history(addon, client, kind, limit):
    history = _recent_trakt_history(addon, kind)
    if history is None:
        return None
    key = 'movie' if kind == 'movies' else 'show'
    seen = dict.fromkeys(str(tmdb_id) for row in history if isinstance(row, dict)
                         if (tmdb_id := ((row.get(key) or {}).get('ids') or {}).get('tmdb')))
    seeds = list(seen)[:3]

    def fetch(tmdb_id):
        return client._fetch(f'{"movie" if kind == "movies" else "tv"}/{tmdb_id}/recommendations',
                             params={'page': 1})

    if not seeds:
        return []
    with ThreadPoolExecutor(max_workers=len(seeds)) as pool:
        results = [result for result in pool.map(fetch, seeds) if result is not None]
    if not results:
        return None
    candidate_lists = [result.get('results') or [] for result in results]
    from itertools import zip_longest

    items = []
    for group in zip_longest(*candidate_lists):
        for media in group:
            if not isinstance(media, dict) or not media.get('id'):
                continue
            ident = str(media['id'])
            if ident in seen:
                continue
            seen[ident] = None
            images = {key: [f'{client.image_base_url}{size}{media[field]}']
                      for key, size, field in (('poster', 'w500', 'poster_path'),
                                               ('fanart', 'w780', 'backdrop_path')) if media.get(field)}
            items.append({'ids': {'tmdb': media['id']}, 'title': media.get('title') or media.get('name'),
                          'year': (media.get('release_date') or media.get('first_air_date') or '')[:4],
                          'overview': media.get('overview'), 'rating': media.get('vote_average'),
                          'votes': media.get('vote_count'), 'images': images})
            if len(items) >= limit:
                return items
    return items


def trakt_because_watched(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    category = params.get('category')
    if category not in ('movies', 'shows'):
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    from resources.lib.tmdb import TMDB
    client = TMDB(addon, handle, _session)
    _, limit = _trakt_feed_page(addon, params)
    kind = 'movies' if category == 'movies' else 'episodes'
    variant = f'{client.language}:{client._get_language_filter_mode()}:{addon.getSettingBool("trakt_prefer_czech_search")}'
    items = _widget_data(addon, f'because:{kind}:{variant}:{limit}', _trakt_recommendation_ttl(addon),
                         lambda: _recommendations_after_history(addon, client, kind, limit))
    xbmcplugin.setPluginCategory(handle, 'TRAKT.TV : PODLE ZHLÉDNUTÝCH')
    for item in items or []:
        process_and_add_item(handle, addon, client, item, 'movie' if category == 'movies' else 'show',
                             item['ids']['tmdb'], ensure_art=True, lightweight=True)
    xbmcplugin.setContent(handle, 'movies' if category == 'movies' else 'tvshows')
    xbmcplugin.endOfDirectory(handle, succeeded=items is not None, cacheToDisc=False)


def trakt_watchlist(params, addon, handle, session=None):
    if _display_catalog_widget('watchlist', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session)
    xbmcplugin.setPluginCategory(handle, "Watchlist")

    if "reauth" in params:
        trakt_authenticate(addon, _session)
        return

    if "remove" in params:
        handle_watchlist_remove(params, _session, addon)
        return

    if "show_id" in params:
        if "season" not in params:
            return list_seasons(params, addon, handle, _session)
        else:
            return list_episodes(params, addon, handle, _session)

    if "category" not in params:
        for cat, label in [("movies", "FILMY"), ("shows", "SERIÁLY")]:
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]WATCHLIST : {label}")
            li.setArt({"icon": Icons.WATCH_LATER})
            xbmcplugin.addDirectoryItem(handle, get_url(action="trakt_watchlist", category=cat), li, True)
        xbmcplugin.endOfDirectory(handle)
        return

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)
    category = params["category"]
    use_czech = addon.getSettingBool('trakt_prefer_czech_search')
    cache_key = f"trakt_wl_{category}_{page}{'_cs' if use_czech else ''}_limit_{limit}"

    cache_key = _personal_list_cache_key(addon, "TRAKT_WATCHLIST", cache_key)
    cached = load_trakt_cache(cache_key, section="TRAKT_WATCHLIST") if cache_key else None
    if cached and isinstance(cached, (tuple, list)) and len(cached) == 2:
        items, headers = cached
    else:
        items, headers = None, None

    if items is None:
        url = f"https://api.trakt.tv/users/me/watchlist/{category}?extended=full,images&page={page}&limit={limit}"
        resp = handle_trakt_401(url, addon, _session)
        if not resp or resp.status_code != 200:
            xbmcplugin.endOfDirectory(handle)
            return
        items = resp.json()
        headers = dict(resp.headers)
        if cache_key:
            save_trakt_cache(cache_key, (items, headers), section="TRAKT_WATCHLIST")

    items = sorted(items, key=lambda x: x.get("movie", x.get("show", {})).get("title", ""))

    from resources.lib.tmdb import TMDB
    tmdb = TMDB(addon, handle, _session)

    for item in items:
        key = "movie" if category == "movies" else "show"
        if key not in item:
            continue
        media = item[key]
        tmdb_id = media.get("ids", {}).get("tmdb")
        extra = _catalog_removal('watchlist', item, media, key)
        process_and_add_item(handle, addon, tmdb, media, key, tmdb_id, extra_context=extra,
                             list_properties=_catalog_rank('watchlist', item))

    add_next_page_item(handle, "trakt_watchlist", headers, page, category=category)
    xbmcplugin.setContent(handle, "movies" if category == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(handle)


def trakt_favorites(params, addon, handle, session=None):
    if _display_catalog_widget('favorites', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session)
    xbmcplugin.setPluginCategory(handle, "Favorites")

    if "reauth" in params:
        if trakt_authenticate(addon, _session):
            try:
                cache_manager.safe_refresh()
            except Exception:
                pass
        return

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)

    if "category" not in params:
        return
    if "show_id" in params:
        if "season" not in params:
            return list_seasons(params, addon, handle, _session)
        else:
            return list_episodes(params, addon, handle, _session)

    use_czech = addon.getSettingBool('trakt_prefer_czech_search')
    cache_key = f"trakt_fav_{params['category']}_{page}{'_cs' if use_czech else ''}_limit_{limit}"

    cache_key = _personal_list_cache_key(addon, "TRAKT_FAVORITES", cache_key)
    cached = load_trakt_cache(cache_key, section="TRAKT_FAVORITES") if cache_key else None
    if cached and isinstance(cached, (tuple, list)) and len(cached) == 2:
        items, headers = cached
    else:
        items, headers = None, None

    if items is None:
        url = f"https://api.trakt.tv/users/me/favorites/{params['category']}?extended=full,images&page={page}&limit={limit}"
        resp = handle_trakt_401(url, addon, _session)
        if not resp or resp.status_code != 200:
            xbmcplugin.endOfDirectory(handle)
            return
        items = resp.json()
        headers = dict(resp.headers)
        if cache_key:
            save_trakt_cache(cache_key, (items, headers), section="TRAKT_FAVORITES")

    from resources.lib.tmdb import TMDB
    tmdb = TMDB(addon, handle, _session)

    for item in items:
        key = "movie" if params['category'] == "movies" else "show"
        if key not in item:
            continue
        media = item[key]
        tmdb_id = media.get("ids", {}).get("tmdb")
        extra = _catalog_removal('favorites', item, media, key)
        process_and_add_item(handle, addon, tmdb, media, key, tmdb_id, extra_context=extra,
                             list_properties=_catalog_rank('favorites', item))

    add_next_page_item(handle, "trakt_favorites", headers, page, category=params['category'])
    xbmcplugin.setContent(handle, "movies" if params['category'] == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(handle)


def get_watched_history(media_type, page=1, limit=20):
    url = f'https://api.trakt.tv/users/me/history/{media_type}?page={page}&limit={limit}&extended=full,images'
    response = handle_trakt_401(url, addon=_addon, session=_session)
    if not response or response.status_code != 200:
        return None, None
    return response.json(), {k: v for k, v in response.headers.items()}


def trakt_personal_lists(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    xbmcplugin.setPluginCategory(_handle, "Trakt Personal Lists")

    if not _addon.getSetting("trakt_access_token"):
        notify_error("AUTH Pro zobrazení osobních seznamů je třeba se připojit", category="TRAKT")
        return

    url = 'https://api.trakt.tv/users/me/lists'
    response = handle_trakt_401(url, addon=_addon, session=_session)
    if not response or response.status_code != 200:
        return

    lists = response.json()
    for personal_list in lists:
        list_name = personal_list.get('name')
        list_id = personal_list.get('ids', {}).get('trakt')
        if not list_name or not list_id:
            continue

        listitem = xbmcgui.ListItem(label=list_name)
        listitem.setArt({"icon": Icons.TRAKT_WHITE})
        video_info = listitem.getVideoInfoTag()
        video_info.setTitle(list_name)
        video_info.setPlot(personal_list.get('description', ''))
        url = get_url(action="trakt_list_items", list_id=list_id)
        xbmcplugin.addDirectoryItem(_handle, url, listitem, True)

    xbmcplugin.endOfDirectory(_handle)


def trakt_my_calendar(params, addon, handle, session=None):
    if _display_catalog_widget('calendar', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    category = params.get("category")
    if not category:
        xbmcplugin.setPluginCategory(_handle, "TRAKT.TV : KALENDÁŘ")
        for media_type, label, icon in (
            ("shows", "SERIÁLY", Icons.TVSHOW),
            ("movies", "FILMY", Icons.MOVIE),
        ):
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]KALENDÁŘ : {label}")
            li.setArt({"icon": icon, "thumb": icon, "poster": icon})
            xbmcplugin.addDirectoryItem(_handle, get_url(action="trakt_calendar", category=media_type), li, True)
        xbmcplugin.endOfDirectory(_handle)
        return

    if category not in ("shows", "movies"):
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return

    xbmcplugin.setPluginCategory(_handle, params.get("title") or f"KALENDÁŘ : {'SERIÁLY' if category == 'shows' else 'FILMY'}")

    if not _get_trakt_access_token() and not _get_trakt_refresh_token():
        notify_error("AUTH Pro kalendář je nutné přihlášení", category="TRAKT")
        xbmcplugin.endOfDirectory(_handle)
        return

    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        days = max(1, min(int(params.get("days", 14)), 30))
    except (TypeError, ValueError):
        days = 14
    cache_key = f"trakt_calendar_my_{category}_{today}_{days}"

    items_data = cache_manager.window_cache_get(cache_key)
    if not items_data:
        items_data = load_trakt_cache(cache_key)
        if isinstance(items_data, tuple):
            items_data = items_data[0]
        if items_data:
            cache_manager.window_cache_set(cache_key, items_data)

    if not items_data:
        url = f"https://api.trakt.tv/calendars/my/{category}/{today}/{days}?extended=full"
        response = handle_trakt_401(url, addon=_addon, session=_session)
        if not response or response.status_code != 200:
            xbmcplugin.endOfDirectory(_handle)
            return
        items_data = response.json()
        save_trakt_cache(cache_key, items_data)
        cache_manager.window_cache_set(cache_key, items_data)

    for item in items_data:
        if category == "movies":
            movie = item.get("movie") or {}
            if not movie:
                continue
            released = str(item.get("released") or "")
            date_label = f" [COLOR {Colors.YELLOW}]|{released[8:10]}.{released[5:7]}|[/COLOR]" if len(released) >= 10 else ""
            process_and_add_item(_handle, _addon, tmdb_client, movie, "movie", movie.get("ids", {}).get("tmdb"), label_suffix=date_label, ensure_art=True)
            continue

        show = item.get("show") or {}
        episode = item.get("episode") or {}
        if not show or not episode:
            continue
        aired_str = str(item.get("first_aired") or "")
        date_label = f" [COLOR {Colors.YELLOW}]|{aired_str[8:10]}.{aired_str[5:7]}|[/COLOR]" if len(aired_str) >= 10 else ""
        try:
            ep_code = f"S{int(episode.get('season')):02d}E{int(episode.get('number')):02d}"
        except (TypeError, ValueError):
            ep_code = ""
        suffix = f" {date_label} [B]{ep_code}[/B] - {episode.get('title') or ''}"
        process_and_add_item(_handle, _addon, tmdb_client, show, "show", show.get("ids", {}).get("tmdb"), label_suffix=suffix, ensure_art=True)

    xbmcplugin.setContent(_handle, "movies" if category == "movies" else "tvshows")
    xbmcplugin.endOfDirectory(_handle)


def _in_progress_show_link(show, page, limit):
    ids = show.get('ids') or {}
    tmdb_id = str(ids.get('tmdb') or '')
    if not re.fullmatch(r'[1-9][0-9]*', tmdb_id):
        return None
    trakt_id = str(ids.get('trakt') or '0')
    if not re.fullmatch(r'[0-9]+', trakt_id):
        trakt_id = '0'
    meta = dict(tmdb_id=tmdb_id, title=show.get('title'), media_type='tv',
                year=show.get('year'), poster=_feed_image(show, 'poster'),
                fanart=_feed_image(show, 'fanart'))
    return dict(action='listing_tmdb_tv', tmdb_id=tmdb_id,
                meta=json.dumps(meta, ensure_ascii=False, separators=(',', ':')),
                trakt_progress=f'{trakt_id}:{page}:{limit}')


def _in_progress_show_url(show, page, limit):
    link = _in_progress_show_link(show, page, limit)
    return get_url(**link) if link else None


def _trakt_watched_coordinates(data):
    watched = set()
    for season in data.get('seasons') or []:
        if not isinstance(season, dict) or not isinstance(season.get('number'), int):
            continue
        for episode in season.get('episodes') or []:
            if (isinstance(episode, dict) and isinstance(episode.get('number'), int)
                    and episode.get('completed') is True):
                watched.add((season['number'], episode['number']))
    return watched


def _trakt_resume_page(addon, category, page, limit):
    return _widget_data(addon, f'resume:{category}:{page}:{limit}', _trakt_progress_ttl(addon),
                        lambda: _widget_trakt_request(addon,
                            f'sync/playback/{category}?page={page}&limit={limit}&extended=full,images'),
                        stale_for=900)


def show_state_for_catalog(tmdb_id, scope, addon, session):
    match = re.fullmatch(r'([0-9]+):([0-9]+):([0-9]+)', str(scope))
    tmdb_id = str(tmdb_id or '')
    if not match or not re.fullmatch(r'[1-9][0-9]*', tmdb_id) or not _widget_account(addon):
        return set(), {}
    trakt_id, page, limit = map(int, match.groups())
    page, limit = min(1000, max(1, page)), min(100, max(1, limit))
    _trakt_set_globals(addon=addon, session=session)
    ttl = _trakt_progress_ttl(addon)

    def load_watched():
        ident = trakt_id or get_trakt_id(tmdb_id, 'show', session, addon)
        if not ident or not str(ident).isdecimal():
            return None
        data = _widget_trakt_request(
            addon, f'shows/{ident}/progress/watched?hidden=true&specials=true&count_specials=true', dict)
        return sorted(_trakt_watched_coordinates(data[0])) if data is not None else None

    cached_watched = _widget_data(addon, f'progress:show:{tmdb_id}:watched', ttl,
                                  load_watched, stale_for=900)
    watched = {tuple(pair) for pair in cached_watched or []}
    def page_count(payload):
        if not payload:
            return 0
        try:
            return int(next(value for key, value in payload[1].items()
                            if key.lower() == 'x-pagination-page-count'))
        except (TypeError, ValueError, StopIteration):
            return 1

    current = _trakt_resume_page(addon, 'episodes', page, limit)
    paused_rows = list(current[0]) if current else []
    if page_count(current) > 1:
        # Start with the current widget's rows, then fill gaps using larger pages.
        first = _trakt_resume_page(addon, 'episodes', 1, 100) if (page, limit) != (1, 100) else current
        if first and first is not current:
            paused_rows.extend(first[0])
        for number in range(2, min(20, page_count(first)) + 1):
            if number == page and limit == 100:
                continue
            payload = _trakt_resume_page(addon, 'episodes', number, 100)
            if not payload:
                break
            paused_rows.extend(payload[0])

    resume = {}
    for row, percent in _trakt_resume_entries(paused_rows):
        ids = (row.get('show') or {}).get('ids') or {}
        if str(ids.get('tmdb')) != tmdb_id and (not trakt_id or str(ids.get('trakt')) != str(trakt_id)):
            continue
        episode = row.get('episode') or {}
        try:
            coordinates = int(episode['season']), int(episode['number'])
        except (TypeError, KeyError, ValueError):
            continue
        resume.setdefault(coordinates, percent)
    return watched, resume


def trakt_in_progress(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    category = params.get("category")
    if not category:
        xbmcplugin.setPluginCategory(_handle, "TRAKT.TV : IN-PROGRESS")
        for media_type, label, icon in (
            ("movies", "FILMY", Icons.MOVIE),
            ("episodes", "SERIÁLY", Icons.TVSHOW),
        ):
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]IN-PROGRESS : {label}")
            li.setArt({"icon": icon, "thumb": icon, "poster": icon})
            xbmcplugin.addDirectoryItem(_handle, get_url(action="trakt_in_progress", category=media_type), li, True)
        xbmcplugin.endOfDirectory(_handle)
        return

    if category not in ("movies", "episodes"):
        xbmcplugin.endOfDirectory(_handle, succeeded=False)
        return
    xbmcplugin.setPluginCategory(_handle, f"IN-PROGRESS : {'FILMY' if category == 'movies' else 'SERIÁLY'}")
    if not _widget_account(addon):
        if not _is_trakt_widget(params):
            notify_error("AUTH Pro IN-PROGRESS je nutné přihlášení", category="TRAKT")
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return

    selected_show = params.get('show') if category == 'episodes' else None
    if category == 'episodes' and not selected_show and params.get('view') != 'episodes':
        return trakt_next_to_watch(params, addon, handle, session)

    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)
    widget = _is_trakt_widget(params)
    page, limit = _trakt_feed_page(addon, params)
    if selected_show:
        try:
            limit = min(100, max(1, int(params.get('batch', limit))))
        except (TypeError, ValueError):
            pass
    data = _trakt_resume_page(addon, category, page, limit)
    if data is None:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    items, headers = data
    entries = list(_trakt_resume_entries(items[:limit]))
    if category == 'movies':
        entries.sort(key=lambda entry: _trakt_activity_timestamp(entry[0].get('paused_at')), reverse=True)
        xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_UNSORTED)
    if selected_show:
        entries = _trakt_resume_groups(entries).get(selected_show, [])
        if entries:
            show = dict(entries[0][0]['show'])
            ids = dict(show.get('ids') or {})
            if not ids.get('tmdb') and re.fullmatch(r'[1-9][0-9]*', str(ids.get('trakt') or '')):
                ids['tmdb'] = get_tmdb_id(ids['trakt'], 'show')
                show['ids'] = ids
            link = _in_progress_show_link(show, page, limit)
            if link:
                tmdb_client.show_tv_detail(link['tmdb_id'], link['meta'],
                                           trakt_progress=link['trakt_progress'])
                return

    localized = _czech_widget_metadata(addon, [
        (item.get('movie') or {}, 'movie') if category == 'movies' else (item, 'episode')
        for item, _ in entries])
    for item, progress in entries:
        progress_label = f" [I][COLOR {Colors.ORANGE}][{progress:.0f}%][/COLOR][/I]"
        if category == 'movies':
            movie = item.get('movie') or {}
            if movie:
                process_and_add_item(handle, addon, tmdb_client, movie, 'movie',
                                     (movie.get('ids') or {}).get('tmdb'),
                                     label_suffix=progress_label, ensure_art=True, lightweight=True, resume_progress=progress,
                                     localized=localized.get(_czech_widget_key('movie', (movie.get('ids') or {}).get('tmdb'))))
        else:
            _render_trakt_episode(handle, tmdb_client, item, progress, localized=localized)
    if widget and not selected_show:
        from resources.lib.af3_widgets import add_more

        add_more(handle, len(items))
    if not widget and not selected_show:
        add_next_page_item(handle, 'trakt_in_progress', headers, page, category=category,
                           view=params.get('view', ''))
    xbmcplugin.setContent(handle, 'movies' if category == 'movies' else 'episodes')
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)



def _trakt_resume_entries(items):
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            progress = float(item.get('progress', 0))
        except (TypeError, ValueError):
            continue
        if 0 < progress < 100:
            yield item, progress


def _trakt_resume_groups(entries):
    groups = {}
    for item, progress in entries:
        show = item.get('show')
        if not isinstance(show, dict) or not item.get('episode'):
            continue
        ids = show.get('ids') or {}
        trakt_id, tmdb_id = ids.get('trakt'), ids.get('tmdb')
        if trakt_id or tmdb_id:
            key = f'trakt:{trakt_id}' if trakt_id else f'tmdb:{tmdb_id}'
            groups.setdefault(key, []).append((item, progress))
    return groups


def _render_trakt_episode(handle, client, item, progress=0, localized=None, extra_context=()):
    episode, show = item.get('episode') or {}, item.get('show') or {}
    try:
        season, number = int(episode['season']), int(episode['number'])
    except (KeyError, TypeError, ValueError):
        return
    show_id = (show.get('ids') or {}).get('tmdb')
    show_title = show.get('title') or 'Neznámý seriál'
    title = episode.get('title') or f'Epizoda {number}'
    label = f'{show_title} - S{season:02d}E{number:02d} - {title}'
    if progress:
        label += f' [I][COLOR {Colors.ORANGE}][{progress:.0f}%][/COLOR][/I]'
    poster = _feed_image(show, 'poster')
    props = dict(tmdb_id=show_id, title=title, tv_show_title=show_title, media_type='episode',
                 season=season, episode=number, plot=episode.get('overview') or '', progress=progress,
                 poster=poster, fanart=_feed_image(show, 'fanart'),
                 thumb=_feed_image(episode, 'screenshot') or _feed_image(episode, 'thumb') or poster)
    props.update(_widget_media_fields(show))
    episode_fields = _widget_media_fields(episode)
    for key in ('duration', 'premiered', 'imdb_id'):
        if episode_fields[key]:
            props[key] = episode_fields[key]
    props.update(rating=episode.get('rating'), votes=episode.get('votes'))
    if localized:
        show_props = localized.get(_czech_widget_key('show', show_id), {})
        props.update({key: show_props[key] for key in ('genre', 'studio', 'poster', 'fanart') if key in show_props})
        if show_props.get('title'):
            props['tv_show_title'] = show_props['title']
        episode_props = localized.get(_czech_widget_key('show', show_id, episode), {})
        props.update({key: value for key, value in episode_props.items() if key not in ('poster', 'fanart')})
        label = f"{props['tv_show_title']} - S{season:02d}E{number:02d} - {props['title']}"
        if progress:
            label += f' [I][COLOR {Colors.ORANGE}][{progress:.0f}%][/COLOR][/I]'
    li = xbmcgui.ListItem(label=label)
    client.fill_list_item(li, props, 'episode')
    _set_widget_art(li, show, progress, props['duration'])
    if not props.get('poster'):
        li.setArt({'icon': Icons.TVSHOW})
    show_ids = show.get('ids') or {}
    props['show_imdb_id'] = show_ids.get('imdb')
    props['show_year'] = show.get('year')
    actions = watch_actions(props, show_id, 'episode', trakt_id=show_ids.get('trakt'))
    li.addContextMenuItems(_sf_cm_items(list(actions.values()) + list(extra_context)))
    xbmcplugin.addDirectoryItem(handle, _widget_play_url(props), li, True)


def _trakt_activity_timestamp(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, OverflowError, OSError):
        return 0


def _trakt_next_from_history(addon, *, candidate_limit=6):
    history = _recent_trakt_history(addon, 'episodes')
    resume_page = _trakt_resume_page(addon, 'episodes', 1, 100)
    if history is None and resume_page is None:
        return None

    recent, paused = {}, set()

    def collect(rows, timestamp_key):
        for row in rows:
            if not isinstance(row, dict):
                continue
            show = row.get('show') or {}
            ids = show.get('ids') or {}
            show_id = str(ids.get('trakt') or '')
            if not show_id.isascii() or not show_id.isdecimal() or not ids.get('tmdb'):
                continue
            if timestamp_key == 'paused_at':
                paused.add(show_id)
            timestamp = _trakt_activity_timestamp(row.get(timestamp_key))
            if show_id not in recent or timestamp > recent[show_id][0]:
                recent[show_id] = (timestamp, show)

    collect(history or [], 'watched_at')
    if resume_page is not None:
        collect((row for row, _ in _trakt_resume_entries(resume_page[0]) if row.get('episode')), 'paused_at')
    candidates = sorted(recent, key=lambda show_id: recent[show_id][0], reverse=True)[:candidate_limit]
    if not candidates:
        return []

    def lookup(show_id):
        show = recent[show_id][1]
        if show_id in paused:
            return {'show': show}
        data = _widget_data(addon, f'next:show:{show["ids"]["tmdb"]}:', 180, lambda: _widget_trakt_request(
            addon, f'shows/{show_id}/progress/watched?hidden=false&specials=false&count_specials=false', dict),
            stale_for=900)
        if data is None:
            return None
        return {'show': show} if isinstance(data[0].get('next_episode'), dict) else {}

    with ThreadPoolExecutor(max_workers=min(2, len(candidates))) as pool:
        results = list(pool.map(lookup, candidates))
    if all(result is None for result in results):
        return None
    return [result for result in results if result]


def trakt_next_to_watch(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.af3_widgets import widget_limit
    from resources.lib.tmdb import TMDB

    client = TMDB(addon, handle, _session)
    _, limit = _trakt_feed_page(addon, params)
    full_list = params.get('full_list') == 'true'
    # Preserve the requested widget size and bound the regular directory.
    candidate_limit = 30 if full_list else widget_limit() or min(30, limit)
    cache_key = f'next:list:shows:{candidate_limit}'
    items = _widget_data(addon, cache_key, _trakt_progress_ttl(addon),
                         lambda: _trakt_next_from_history(addon, candidate_limit=candidate_limit), stale_for=900)
    xbmcplugin.setPluginCategory(handle, 'IN-PROGRESS : SERIÁLY')
    page = (items or [])[:candidate_limit if full_list else limit]
    localized = _czech_widget_metadata(addon, [(item['show'], 'show') for item in page])
    for item in page:
        show = item['show']
        url = _in_progress_show_url(show, 1, 100)
        if url:
            tmdb_id = (show.get('ids') or {}).get('tmdb')
            process_and_add_item(handle, addon, client, show, 'show', tmdb_id,
                                 ensure_art=True, lightweight=True, item_url=url,
                                 localized=localized.get(_czech_widget_key('show', tmdb_id)))
    if _is_trakt_widget(params):
        from resources.lib.af3_widgets import add_more

        add_more(handle, len(page))
    xbmcplugin.setContent(handle, 'tvshows')
    xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(handle, succeeded=items is not None, cacheToDisc=False)


def trakt_watched_history(params, addon, handle, session=None):
    if _display_catalog_widget('history', params, addon, handle, session):
        return
    _trakt_set_globals(addon=addon, session=session)
    xbmcplugin.setPluginCategory(handle, "History")

    if "reauth" in params:
        if trakt_authenticate(addon, _session):
            try:
                cache_manager.safe_refresh()
            except Exception:
                pass
        return

    if "category" not in params:
        for cat, label, icon in [("movies", "FILMY", Icons.MOVIE), ("shows", "SERIÁLY", Icons.TVSHOW)]:
            api_cat = "movies" if cat == "movies" else "episodes"
            li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]HISTORIE : {label}")
            li.setArt({"icon": icon, "thumb": icon, "poster": icon})
            xbmcplugin.addDirectoryItem(handle, get_url(action="trakt_history", category=api_cat), li, True)
        xbmcplugin.endOfDirectory(handle)
        return

    page = int(params.get("page", 1))
    limit = get_setting_int_with_bounds(addon, 'trakt_page_limit', 20)
    category = "episodes" if params["category"] == "shows" else params["category"]
    spec = _catalog_widget_spec('history', params, page, limit)
    if not spec:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    path, category, _, ttl = spec
    data = _widget_data(addon, f'catalog:history:{category}:{path}', ttl,
                        lambda: _widget_trakt_request(addon, path))
    if data is None:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return
    items, headers = data


    from resources.lib.tmdb import TMDB
    tmdb = TMDB(addon, handle, _session)

    for item in items:
        m_type = item.get("type")
        watched_at_str = item.get('watched_at', '')
        suffix = ""
        if watched_at_str and addon.getSettingBool('trakt_show_time'):
            try:
                dt = datetime.strptime(watched_at_str, '%Y-%m-%dT%H:%M:%S.%fZ')
                suffix = f" [I][COLOR {Colors.GREY}][ {dt.strftime('%d.%m %H:%M')} ][/I][/COLOR]"
            except Exception:
                pass

        if m_type == "movie" and "movie" in item:
            media = item['movie']
            tmdb_id = media.get("ids", {}).get("tmdb")
            extra = _catalog_removal('history', item, media, 'movie')
            process_and_add_item(handle, addon, tmdb, media, "movie", tmdb_id,
                                 extra_context=extra, label_suffix=suffix, ensure_art=True)

        elif m_type == "episode" and "episode" in item:
            media = item['episode']
            show = item.get('show', {})
            show_tmdb = show.get("ids", {}).get("tmdb")
            show_title = show.get('title', 'Neznámý')

            ep_title_full = f"{show_title} - S{media.get('season',0):02d}E{media.get('number',0):02d} - {media.get('title','')}" + suffix
            li = xbmcgui.ListItem(label=ep_title_full)

            props = {
                "tmdb_id": show_tmdb,
                "media_type": "episode",
                "tv_show_title": show_title,
                "season": media.get('season'),
                "episode": media.get('number'),
                "title": media.get('title'),
                "plot": media.get('overview'),
                "rating": media.get('rating'),
                "votes": media.get('votes')
            }
            props.update(_tmdb_show_art(tmdb, show_tmdb))

            tmdb.fill_list_item(li, props, 'episode')

            if not props.get("thumb"):
                li.setArt({"icon": Icons.TVSHOW})

            meta = {
                "tmdb_id": show_tmdb,
                "media_type": "episode",
                "season": props['season'],
                "episode": props['episode'],
                "title": ep_title_full,
                "tv_show_title": show_title
            }
            from resources.lib.utils import store_meta_in_cache
            meta_key = store_meta_in_cache(meta)
            url = get_url(action="find_sources", meta=meta_key)

            try:
                player_menu_params = {
                    'action': 'show_player_menu',
                    'tmdb_id': show_tmdb or "",
                    'media_type': 'tv',
                    'title': show_title,
                    'context': 'trakt',
                    'props': json.dumps({}),
                }
                play_item = (f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(**player_menu_params)})")
            except Exception:
                play_item = None

            show_ids = show.get('ids') or {}
            props.update(show_imdb_id=show_ids.get('imdb'), show_year=show.get('year'))
            items_menu = list(watch_actions(props, show_tmdb, 'episode',
                                            trakt_id=show_ids.get('trakt')).values())
            items_menu.extend(_catalog_removal('history', item, media, 'episode'))
            if show_tmdb:
                tmdb_detail_url = get_url(action="listing_tmdb_tv", tmdb_id=show_tmdb, meta=meta_key)
                items_menu.append((f"[COLOR {Colors.YELLOW}]► INFORMACE SERIÁLU[/COLOR]", f"RunPlugin({tmdb_detail_url})"))

            items_menu.append((f"[COLOR {Colors.ORANGE}]► VYHLEDAT TITUL[/COLOR]", f"RunPlugin({get_url(action='search_title', name=show_title)})"))

            if play_item:
                items_menu.append(play_item)

            items_menu.append((f"[COLOR {Colors.LIMEGREEN}][ MENU NASTAVENÍ ][/COLOR]", "Addon.OpenSettings(plugin.video.play_er)"))
            li.addContextMenuItems(_sf_cm_items(items_menu))
            xbmcplugin.addDirectoryItem(handle, url, li, True)

    add_next_page_item(handle, "trakt_history", headers, page, category=category)
    xbmcplugin.setContent(handle, "movies" if category == "movies" else "episodes")
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def trakt_user_history(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    username = params.get("username")
    category = params.get("media_type")
    if not username or not category:
        xbmcplugin.endOfDirectory(_handle)
        return

    api_category = "movies" if category == "movies" else "episodes"
    xbmcplugin.setPluginCategory(_handle, f"Social Feed: {username} - {category.capitalize()}")

    page = int(params.get("page", "1"))
    limit = get_setting_int_with_bounds(addon, 'trakt_social_feed_limit', 20)
    cache_key = f"trakt_social_feed_{username}_{category}_{page}_limit_{limit}"
    cached_content = load_trakt_cache(cache_key)

    if cached_content and isinstance(cached_content, (tuple, list)) and len(cached_content) == 2:
        items_data, headers = cached_content
    else:
        items_data, headers = None, None

    if not items_data:
        url = f"https://api.trakt.tv/users/{quote(username, safe='')}/history/{api_category}?extended=full&page={page}&limit={limit}"
        response = handle_trakt_401(url, addon=_addon, session=_session)
        if not response or response.status_code != 200:
            xbmcplugin.endOfDirectory(_handle)
            return
        items_data = response.json()
        if not items_data:
            xbmcplugin.endOfDirectory(_handle)
            return
        headers = dict(response.headers)
        save_trakt_cache(cache_key, (items_data, headers))

    for item in items_data:
        media_type = item.get("type")
        watched_at_str = item.get('watched_at')
        date_suffix = ""
        if watched_at_str:
            try:
                watched_date = datetime.strptime(watched_at_str, '%Y-%m-%dT%H:%M:%S.%fZ')
                date_suffix = f" [I][COLOR {Colors.GREY}][ {watched_date.strftime('%d.%m.%Y %H:%M')} ][/COLOR][/I]"
            except Exception:
                pass

        if media_type == 'movie' and 'movie' in item:
            media = item['movie']
            tmdb_id = media.get("ids", {}).get("tmdb")
            process_and_add_item(_handle, _addon, tmdb_client, media, 'movie', tmdb_id, label_suffix=date_suffix, ensure_art=True)

        elif media_type == 'episode' and 'episode' in item:
            media = item['episode']
            show = item.get('show', {})
            show_tmdb_id = show.get("ids", {}).get("tmdb")
            show_title = show.get('title', 'Neznámý seriál')

            ep_title_core = media.get('title', '')
            label = f"{show_title} - S{media.get('season'):02d}E{media.get('number'):02d} - {ep_title_core}" + date_suffix

            li = xbmcgui.ListItem(label=label)
            props = {
                "tmdb_id": show_tmdb_id,
                "title": ep_title_core,
                "tv_show_title": show_title,
                "season": media.get('season'),
                "episode": media.get('number'),
                "media_type": "episode",
                "plot": media.get('overview'),
                "rating": media.get('rating')
            }
            props.update(_tmdb_show_art(tmdb_client, show_tmdb_id))

            tmdb_client.fill_list_item(li, props, 'episode')

            if not props.get("thumb"):
                li.setArt({"icon": Icons.TVSHOW})

            meta = {
                "tmdb_id": show_tmdb_id,
                "title": label,
                "tv_show_title": show_title,
                "season": media.get('season'),
                "episode": media.get('number'),
                "media_type": "episode"
            }
            from resources.lib.utils import store_meta_in_cache
            meta_key = store_meta_in_cache(meta)
            url = get_url(action="find_sources", meta=meta_key)
            show_ids = show.get('ids') or {}
            props.update(show_imdb_id=show_ids.get('imdb'), show_year=show.get('year'))
            context = watch_actions(props, show_tmdb_id, 'episode', trakt_id=show_ids.get('trakt'))
            li.addContextMenuItems(_sf_cm_items(list(context.values())))
            xbmcplugin.addDirectoryItem(_handle, url, li, True)

    add_next_page_item(_handle, "trakt_user_history", headers, page, username=username, media_type=category)
    xbmcplugin.setContent(_handle, "movies" if category == "movies" else "episodes")
    xbmcplugin.endOfDirectory(_handle)


def list_seasons(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    show_id = params["show_id"]
    cache_key = f"trakt_show_seasons_{show_id}"
    show_details = load_trakt_cache(cache_key)

    if not show_details:
        show_url = f"https://api.trakt.tv/shows/{show_id}?extended=full,images"
        show_response = safe_get(_session, show_url, headers=trakt_get_headers(addon=_addon), timeout=10)
        if not show_response or show_response.status_code != 200:
            return
        show = show_response.json()
        seasons_url = f"https://api.trakt.tv/shows/{show_id}/seasons?extended=full,images,episodes"
        seasons_response = safe_get(_session, seasons_url, headers=trakt_get_headers(addon=_addon), timeout=10)
        if not seasons_response or seasons_response.status_code != 200:
            return
        seasons = seasons_response.json()
        show_details = {"show": show, "seasons": seasons}
        save_trakt_cache(cache_key, show_details)

    show = show_details["show"]
    seasons = show_details["seasons"]
    tmdb_show_id = show.get("ids", {}).get("tmdb")

    show_props = {}
    if tmdb_show_id:
        try:
            raw_show = tmdb_client.get_full_details("tv", tmdb_show_id)
            if raw_show:
                show_props = tmdb_client._build_metadata_props(raw_show, "tv")
        except Exception:
            pass

    xbmcplugin.setPluginCategory(_handle, f"{show.get('title', 'Neznámý název')}")

    for season in sorted(seasons, key=lambda x: x["number"]):
        season_num = season["number"]
        if season_num == 0:
            continue
        episode_count = len(season.get("episodes", []))
        label = f"Sezóna {season_num} ({episode_count} epizod)"
        listitem = xbmcgui.ListItem(label=label)

        poster_url = ""
        if isinstance(season.get("images"), dict):
            images = season["images"]
            if isinstance(images.get("poster"), list) and images["poster"]:
                poster_url = images["poster"][0]
                if poster_url and not poster_url.startswith("http"):
                    poster_url = f"https://{poster_url}"

        if not poster_url:
            poster_url = show_props.get("poster")

        fanart_url = show_props.get("fanart")

        props = {
            "tmdb_id": tmdb_show_id,
            "media_type": "season",
            "title": f"Sezóna {season_num}",
            "tv_show_title": show.get("title"),
            "season": season_num,
            "plot": season.get("overview") or f"Počet epizod: {episode_count}",
            "poster": poster_url,
            "fanart": fanart_url,
            "thumb": poster_url
        }

        tmdb_client.fill_list_item(listitem, props, "season")
        context = watch_actions(dict(show_props, title=show.get('title') or label),
                                tmdb_show_id, 'tv', trakt_id=show_id)
        listitem.addContextMenuItems(_sf_cm_items(list(context.values())))
        url = get_url(action="trakt_watchlist", show_id=show_id, season=season_num, series_title=show.get("title"), category="shows")
        xbmcplugin.addDirectoryItem(_handle, url, listitem, True)

    xbmcplugin.setContent(_handle, "seasons")
    xbmcplugin.endOfDirectory(_handle)


def list_episodes(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session, handle=handle)
    from resources.lib.tmdb import TMDB
    tmdb_client = TMDB(addon, handle, _session)

    show_id = params["show_id"]
    season_num = params["season"]
    series_title = params["series_title"]

    xbmcplugin.setPluginCategory(_handle, f"{_addon.getAddonInfo('name')} / Sezóna {season_num}")

    if not _addon.getSetting("trakt_access_token").strip():
        trakt_refresh_token(addon=_addon, session=_session)

    tmdb_show_id = get_tmdb_id(show_id, "show")
    if not tmdb_show_id:
        notify_error("ERROR Nepodařilo se nalézt TMDB ID seriálu", category="TMDB")
        xbmcplugin.endOfDirectory(_handle)
        return

    cache_key = f"trakt_season_episodes_{show_id}_{season_num}"
    episodes_data = load_trakt_cache(cache_key)
    if not episodes_data:
        seasons_url = f"https://api.trakt.tv/shows/{show_id}/seasons/{season_num}?extended=full,images,episodes"
        seasons_response = handle_trakt_401(seasons_url, addon=_addon, session=_session)
        if not seasons_response or seasons_response.status_code != 200:
            xbmcplugin.endOfDirectory(_handle)
            return
        episodes_data = seasons_response.json()
        save_trakt_cache(cache_key, episodes_data)

    episodes = episodes_data if isinstance(episodes_data, list) else []
    tmdb_season_data = {}
    tmdb_show_props = {}

    if tmdb_client:
        try:
            season_raw = tmdb_client.get_season_details_raw(tmdb_show_id, season_num)
            if season_raw and "episodes" in season_raw:
                tmdb_season_data = {ep['episode_number']: ep for ep in season_raw['episodes']}

            show_raw = tmdb_client.get_full_details("tv", tmdb_show_id)
            if show_raw:
                tmdb_show_props = tmdb_client._build_metadata_props(show_raw, "tv")
        except Exception as e:
            log(f"TRAKT LIST EPISODES - Chyba TMDB sync: {e}", xbmc.LOGWARNING)

    today = datetime.now().date()

    for episode in episodes:
        ep_num = episode.get("number")
        tmdb_ep_data = tmdb_season_data.get(ep_num)
        props = {}
        if tmdb_ep_data:
            props = tmdb_client._build_metadata_props(tmdb_ep_data, "episode")
            props['tv_show_title'] = series_title
            if not props.get('cast_full') and tmdb_show_props.get('cast_full'):
                props['cast_full'] = tmdb_show_props['cast_full']
            if not props.get('poster'): props['poster'] = tmdb_show_props.get('poster')
            if not props.get('fanart'): props['fanart'] = tmdb_show_props.get('fanart')
        else:
            ep_title = episode.get("title", f"Epizoda {ep_num}")
            props = {
                "tmdb_id": tmdb_show_id,
                "media_type": "episode",
                "title": ep_title,
                "original_title": ep_title,
                "tv_show_title": series_title,
                "season": season_num,
                "episode": ep_num,
                "plot": episode.get("overview", ""),
                "rating": episode.get("rating", 0.0),
                "premiered": episode.get("first_aired", ""),
                "poster": tmdb_show_props.get("poster", ""),
                "fanart": tmdb_show_props.get("fanart", "")
            }
            if isinstance(episode.get("images"), dict):
                screenshot = episode["images"].get("screenshot", {}).get("full")
                if screenshot:
                    props["thumb"] = screenshot

        ep_air_date = props.get("premiered")
        air_date_str = ""
        is_future = False

        if ep_air_date:
            try:
                date_part = ep_air_date.split("T")[0]
                year, month, day = list(map(int, date_part.split("-")))
                air_date_obj = date(year, month, day)
                if air_date_obj > today:
                    is_future = True
                    air_date_str = f" ({day:02d}.{month:02d}.{year})"
            except Exception:
                pass

        label = props.get("title")
        if is_future:
            label += f"[COLOR {Colors.RED}]{air_date_str}[/COLOR]"
        elif air_date_str:
            label += f"[COLOR {Colors.GRAY}]{air_date_str}[/COLOR]"

        listitem = xbmcgui.ListItem(label=label)
        tmdb_client.fill_list_item(listitem, props, 'episode')

        meta = {
            "tmdb_id": tmdb_show_id,
            "title": f"{series_title} S{int(season_num):02d}E{int(ep_num):02d}",
            "tv_show_title": series_title,
            "season": int(season_num),
            "episode": int(ep_num),
            "plot": props.get("plot", ""),
            "media_type": "episode",
            "poster": props.get("poster"),
            "fanart": props.get("fanart")
        }

        from resources.lib.utils import store_meta_in_cache
        meta_key = store_meta_in_cache(meta)
        url = get_url(action="find_sources", meta=meta_key)

        player_params = {
            'action': 'show_player_menu',
            'tmdb_id': tmdb_show_id,
            'media_type': 'tv',
            'title': series_title,
            'context': 'trakt',
            'props': json.dumps({})
        }
        context_menu = list(watch_actions(meta, tmdb_show_id, 'episode', trakt_id=show_id).values()) + [
            (f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(**player_params)})")
        ]

        listitem.addContextMenuItems(_sf_cm_items(context_menu))
        listitem.setProperty("IsPlayable", "true")
        xbmcplugin.addDirectoryItem(_handle, url, listitem, True)

    xbmcplugin.addSortMethod(_handle, xbmcplugin.SORT_METHOD_EPISODE)
    xbmcplugin.endOfDirectory(_handle)


def trakt_scrobble(media_id, media_type, progress, action, _addon, _session, meta=None):
    """
    TRAKT SCROBBLE :: Odeslání dat na Trakt API s plnou podporou Trakt ID i přímého TMDB ID.
    """
    if media_type not in ["movie", "episode"]:
        return

    access_token = _get_trakt_access_token()
    if not access_token:
        _trakt_set_globals(addon=_addon, session=_session)
        win = xbmcgui.Window(10000)
        if win.getProperty("play_er.trakt_refreshing") != "true":
            win.setProperty("play_er.trakt_refreshing", "true")
            trakt_refresh_token(addon=_addon, session=_session)
            win.clearProperty("play_er.trakt_refreshing")
        access_token = _get_trakt_access_token()
        if not access_token:
            log("TRAKT SCROBBLE - Chybí platný access token!", xbmc.LOGWARNING)
            return

    try:
        progress = float(progress)
    except Exception:
        progress = 0.0

    progress = round(max(0.0, min(100.0, progress)), 2)
    url = f"https://api.trakt.tv/scrobble/{action}"

    # Sestavení těla dotazu: Pokud máme trakt_id, použijeme jej. Pokud ne, použijeme TMDB ID z meta!
    item_payload = {}
    if media_id and str(media_id).isdigit() and int(media_id) > 0:
        item_payload = {"ids": {"trakt": int(media_id)}}
    elif meta and meta.get("tmdb_id"):
        try:
            tmdb_val = int(meta["tmdb_id"])
            if media_type == "movie":
                item_payload = {"ids": {"tmdb": tmdb_val}}
            else:
                # Pro epizodu Trakt podporuje show ident + season + episode
                s = int(meta.get("season", 1))
                e = int(meta.get("episode", 1))
                data = {
                    "show": {"ids": {"tmdb": tmdb_val}},
                    "episode": {"season": s, "number": e},
                    "progress": progress,
                    "app_version": _addon.getAddonInfo("version"),
                    "app_date": datetime.now().strftime("%Y-%m-%d")
                }
                item_payload = None  # Speciální struktura pro epizodu
        except Exception:
            pass

    if item_payload is not None:
        if not item_payload:
            log(f"TRAKT SCROBBLE - Chybí identifikátor pro {media_type}, nelze scroblovat.", xbmc.LOGWARNING)
            return
        data = {
            media_type: item_payload,
            "progress": progress,
            "app_version": _addon.getAddonInfo("version"),
            "app_date": datetime.now().strftime("%Y-%m-%d")
        }

    attempt = 0
    while attempt < TRAKT_SCROBBLE_MAX_RETRIES:
        attempt += 1
        try:
            headers = trakt_get_headers(addon=_addon, write=True)
            response = safe_post(_session, url, headers=headers, json=data, timeout=TRAKT_SCROBBLE_TIMEOUT)
            if response is None:
                break

            if response.status_code == 401:
                log(f"TRAKT SCROBBLE - 401 Unauthorized při {action}, obnovuji token (Pokus {attempt})...", xbmc.LOGWARNING)
                if attempt < TRAKT_SCROBBLE_MAX_RETRIES:
                    win = xbmcgui.Window(10000)
                    if win.getProperty("play_er.trakt_refreshing") != "true":
                        win.setProperty("play_er.trakt_refreshing", "true")
                        trakt_refresh_token(addon=_addon, session=_session)
                        win.clearProperty("play_er.trakt_refreshing")
                    continue
                else:
                    break

            if response.status_code in [201, 200]:
                if action in ('pause', 'stop'):
                    _invalidate_trakt_widgets(_addon, media_type, action == 'stop' and progress >= 80, meta)
                log(f"TRAKT SCROBBLE - {action.upper()} OK [ ID/Payload: {media_id or meta.get('tmdb_id')} | {progress}% ]", xbmc.LOGINFO)
                return
            elif response.status_code == 409:
                log(f"TRAKT SCROBBLE - 409 Konflikt (scrobble již probíhá), ignoruji.", xbmc.LOGDEBUG)
                break
            elif response.status_code == 429:
                retry_after = int(response.headers.get("Retry-After", TRAKT_SCROBBLE_RATE_LIMIT_WAIT))
                xbmc.sleep(retry_after * 1000)
            else:
                log(f"TRAKT SCROBBLE - Neočekávaný status: {response.status_code} - {response.text}", xbmc.LOGWARNING)
                break
        except Exception as e:
            log(f"TRAKT SCROBBLE - Výjimka: {e}", xbmc.LOGWARNING)
            break


def trakt_scrobble_start(media_id, media_type, progress, addon, session, meta=None):
    trakt_scrobble(media_id, media_type, progress, "start", addon, session, meta=meta)


def trakt_scrobble_pause(media_id, media_type, progress, addon, session, meta=None):
    trakt_scrobble(media_id, media_type, progress, "pause", addon, session, meta=meta)


def trakt_scrobble_stop(media_id, media_type, progress, addon, session, meta=None):
    trakt_scrobble(media_id, media_type, progress, "stop", addon, session, meta=meta)


class KodiPlayerMonitor:
    """
    CLASS :: KODI PLAYER MONITOR
    -- Sledování přehrávání, scrobble pro Trakt a event-driven refresh pro Kodi 22.
    """

    def __init__(self, *args, **kwargs):
        self.session = kwargs.get("session") or requests.Session()
        self.addon = kwargs.get("addon") or xbmcaddon.Addon(id="plugin.video.play_er")
        self.tmdb_client = kwargs.get("tmdb_client")
        self.save_playback_history_func = kwargs.get("save_playback_history_func")
        self.remove_from_watch_later_func = kwargs.get("remove_from_watch_later_func")
        self.mark_watched_func = kwargs.get("mark_watched_func")
        self.track_prehraj_view_func = kwargs.get("track_prehraj_view_func")
        self.load_prehraj_subtitle_func = kwargs.get("load_prehraj_subtitle_func")
        self.scrobbling_in_progress = False
        self.media_id = None
        self.media_type = None
        self.last_known_progress = 0.0
        self._progress_known = False
        self._progress_sample_lock = threading.RLock()
        self._pending_seek = None
        self._seek_was_paused = False
        self._progress_seek_revision = 0
        self.progress_update_timer = None
        self._progress_timer_revision = 0
        self._progress_recheck_on_resume = False
        self.progress_lock = threading.Lock()
        self._playback_action_lock = threading.RLock()
        self._scrobble_executor = None
        self._downgrade_generation = 0
        self._playback_item_generation = 0
        self._intro = None
        self._smart_skip = None
        self._smart_decisions = None
        self._episode_marks = {}
        self._credits_successor = None
        self._credits_sample = None
        self.scrobble_start_timer = None
        self.subtitle_timer = None
        self.current_meta = None
        self._last_av_started_key = None
        self._last_av_started_at = 0.0
        self._last_prehraj_view = None
        self.pre_emptive_triggered = False
        self.skip_credits_triggered = False
        self.play_key = None
        self.downgrade_timer = None
        self.is_buffering_since = 0
        # FIX PRE-EMPTIVE AND FILTERS [SINGLE ACTIVE PLAYBACK INVOCATION]
        self._playback_owner = None
        self._playback_confirmed = False
        self._last_owned_meta = None
        # FIX PRE-EMPTIVE AND FILTERS [COALESCE SEEK SCROBBLES]
        self.seek_scrobble_timer = None
        self._seek_generation = 0

        try:
            self.orchestrator = get_orchestrator()
        except Exception:
            self.orchestrator = None

        self._player = PlayerCallbacks(self)

    def __getattr__(self, name):
        # Keep Kodi methods available to the existing playback controller.
        return getattr(object.__getattribute__(self, '_player'), name)

    # FIX PRE-EMPTIVE AND FILTERS [MONITOR HANDOFF BETWEEN PLUGIN INVOCATIONS]
    def claim_playback(self):
        self._playback_owner = f"{id(self)}:{time.time_ns()}"
        self._playback_confirmed = False
        self._last_owned_meta = None
        self._last_av_started_key = None
        self._last_av_started_at = 0.0
        self._last_prehraj_view = None
        xbmcgui.Window(10000).setProperty('play_er.monitor_owner', self._playback_owner)

    def owns_playback(self):
        return bool(self._playback_owner) and (
            xbmcgui.Window(10000).getProperty('play_er.monitor_owner') == self._playback_owner
        )

    def _reset_progress(self):
        with self._progress_sample_lock:
            self.last_known_progress = 0.0
            self._progress_known = False
            self._pending_seek = None
            self._seek_was_paused = False

    def _set_seek_progress(self, position, duration, paused=False):
        with self._progress_sample_lock:
            target = max(0.0, min(duration, position))
            self.last_known_progress = target / duration * 100.0
            self._progress_known = True
            self._pending_seek = (target, time.monotonic())
            self._seek_was_paused = paused

    def _sample_progress(self, position, duration, paused=False):
        """Ignore the old player clock briefly while a seek is still settling."""
        with self._progress_sample_lock:
            if self._pending_seek:
                target, started = self._pending_seek
                elapsed = max(0.0, time.monotonic() - started)
                if paused:
                    self._seek_was_paused = True
                tolerance = 1.0 if paused else 1.0 + min(elapsed, 3.0)
                if abs(position - target) <= tolerance:
                    self._pending_seek = None
                    self._seek_was_paused = False
                elif paused or elapsed < 3.0 or xbmc.getCondVisibility('Player.Caching'):
                    self.last_known_progress = max(0.0, min(100.0, target / duration * 100.0))
                    self._progress_known = True
                    return self.last_known_progress, False
                else:
                    self._pending_seek = None
                    self._seek_was_paused = False
            self.last_known_progress = max(0.0, min(100.0, position / duration * 100.0))
            self._progress_known = True
            return self.last_known_progress, True

    def _resume_pending_seek(self):
        with self._progress_sample_lock:
            if self._pending_seek and self._seek_was_paused:
                self._pending_seek = (self._pending_seek[0], time.monotonic())
                self._seek_was_paused = False

    def _schedule_progress_update_locked(self, delay, generation):
        self._progress_timer_revision += 1
        self.progress_update_timer = threading.Timer(
            delay, self._update_progress, args=(generation, self._progress_timer_revision))
        self.progress_update_timer.start()

    def _queue_scrobble(self, action, media_id, media_type, progress, meta=None,
                        expected_generation=None):
        """Serialize network events; a stale timer cannot restart a stopped item."""
        with self._playback_action_lock:
            generation = self._playback_item_generation if expected_generation is None else expected_generation
            snapshot = dict(meta) if meta else None
            if action != "stop" and (
                not self.owns_playback() or not self.scrobbling_in_progress
                or generation != self._playback_item_generation
            ):
                return None
            if self._scrobble_executor is None:
                self._scrobble_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="player-scrobble")

            def send():
                if action != "stop":
                    with self._playback_action_lock:
                        if (not self.owns_playback() or not self.scrobbling_in_progress
                                or generation != self._playback_item_generation
                                or (action == "start" and not get_setting_bool(self.addon, "enable_trakt_scrobbling"))):
                            return
                request = {"start": trakt_scrobble_start, "pause": trakt_scrobble_pause,
                           "stop": trakt_scrobble_stop}[action]
                try:
                    request(media_id, media_type, progress, self.addon, self.session, meta=snapshot)
                except Exception as e:
                    log(f"TRAKT - Queued {action} failed: {e}", xbmc.LOGWARNING)

            return self._scrobble_executor.submit(send)

    def _close_scrobble_queue(self):
        # Drain already submitted final stops; never wait for HTTP on a Kodi callback.
        with self._playback_action_lock:
            executor = self._scrobble_executor
            self._scrobble_executor = None
        if executor is not None:
            executor.shutdown(wait=False)

    def _report_started_prehraj_view(self, playing_item, source_key, provider, video_id, binding):
        """Submit a verified view asynchronously, once per active source."""
        if not self.track_prehraj_view_func:
            return
        if not isinstance(provider, str) or not provider:
            return
        if provider.lower() != 'prehraj.to':
            with self._playback_action_lock:
                self._last_prehraj_view = None
            return
        if (not source_key or not isinstance(video_id, str) or not video_id.isascii() or not video_id.isdigit()
                or not isinstance(binding, str) or not binding):
            return
        key = (video_id, source_key)
        paths = []
        for getter in (self.getPlayingFile, playing_item.getPath):
            try:
                path = getter()
                if stream_key(path) and all(stream_key(path) != stream_key(p) for p in paths):
                    paths.append(path)
            except Exception:
                pass
        if not paths:
            return
        with self._playback_action_lock:
            if not self.owns_playback() or not self.isPlayingVideo() or key == self._last_prehraj_view:
                return
            self._last_prehraj_view = key
        callback = self.track_prehraj_view_func

        def send():
            try:
                for path in paths:
                    if callback(video_id, path, binding):
                        break
            except Exception as exc:
                log(f'PREHRAJTO :: Nelze zaznamenat zhlédnutí: {type(exc).__name__}', xbmc.LOGWARNING)

        try:
            threading.Thread(target=send, daemon=True).start()
        except Exception as exc:
            with self._playback_action_lock:
                if self._last_prehraj_view == key:
                    self._last_prehraj_view = None
            log(f'PREHRAJTO :: Nelze spustit záznam zhlédnutí: {type(exc).__name__}', xbmc.LOGWARNING)

    def _start_prehraj_subtitle(self, provider, source_link, view_id):
        if (provider.lower() != 'prehraj.to' or not self.load_prehraj_subtitle_func
                or not self.addon.getSettingBool('prehrajto_load_subtitles')
                or not self.addon.getSettingBool('prehrajto_subtitles_after_start')):
            return
        video_id = source_video_id(source_link) if source_link else view_id
        if not isinstance(video_id, str) or not video_id.isascii() or not video_id.isdigit():
            return
        stream = stream_key(self.getPlayingFile())
        if not stream:
            return
        generation = self._playback_item_generation
        owner = self._playback_owner
        callback = self.load_prehraj_subtitle_func

        def is_current():
            return (
                generation == self._playback_item_generation and owner == self._playback_owner
                and self.owns_playback() and self.isPlayingVideo()
                and stream == stream_key(self.getPlayingFile())
                and self.addon.getSettingBool('prehrajto_load_subtitles')
                and self.addon.getSettingBool('prehrajto_subtitles_after_start')
            )

        def load():
            started = time.monotonic()
            try:
                path = callback(video_id, is_current)
                if path:
                    with self._playback_action_lock:
                        if is_current():
                            self.setSubtitles(path)
                            xbmcgui.Window(10000).setProperty(
                                f'play_er.subtitles.{video_id}', json.dumps([path]))
                            log(f'PREHRAJTO - České titulky připojeny po startu za '
                                f'{time.monotonic() - started:.2f} s', xbmc.LOGINFO)
            except Exception as exc:
                log(f'PREHRAJTO - Titulky po startu nelze připojit ({type(exc).__name__})', xbmc.LOGWARNING)

        threading.Thread(target=load, name='play-er-subtitle', daemon=True).start()

    def release_playback(self, current_item_changed=False):
        try:
            with self._playback_action_lock:
                self._release_playback_locked(current_item_changed)
        finally:
            self._close_scrobble_queue()

    def _release_playback_locked(self, current_item_changed=False):
        self._cancel_pending_scrobble_start()
        self._cancel_pending_subtitles()
        self._cancel_seek_scrobble()
        owns_playback = self.owns_playback()
        # A superseded invoker must not clear the new owner's state/triggers.
        if owns_playback:
            win = xbmcgui.Window(10000)
            if self.scrobbling_in_progress:
                mid = self.media_id
                mtype = self.media_type
                with self._progress_sample_lock:
                    progress = self.last_known_progress
                    progress_known = self._progress_known
                if progress == 0.0 and not progress_known and not current_item_changed and self.isPlaying():
                    try:
                        total = self.getTotalTime()
                        if total > 0:
                            progress = max(0.0, min(100.0, self.getTime() / total * 100.0))
                    except Exception:
                        pass

                if mid or (self.current_meta and self.current_meta.get("tmdb_id")):
                    meta_copy = dict(self.current_meta) if self.current_meta else None
                    try:
                        self._queue_scrobble("stop", mid, mtype, progress, meta_copy)
                    except Exception as e:
                        log(f"TRAKT - Failed to stop scrobble while releasing playback: {e}", xbmc.LOGWARNING)
            try:
                if self.play_key and self.orchestrator:
                    self.orchestrator.clear_triggers(self.play_key)
            except Exception:
                pass
            win.clearProperty("play_er.seamless_switching")
            if current_item_changed and win.getProperty(EXPECTED_OWNER) == self._playback_owner:
                for key in ('play_er.current_meta', 'play_er.current_meta_uuid',
                            'play_er.current_media_type', 'play_er.current_trakt_id',
                            'play_er.current_stream_qualities', EXPECTED_URL, EXPECTED_OWNER,
                            EXPECTED_SOURCE, EXPECTED_PROVIDER, EXPECTED_VIEW_ID, EXPECTED_VIEW_BINDING):
                    win.clearProperty(key)
            win.clearProperty('play_er.monitor_owner')
        self._playback_owner = None
        self._playback_confirmed = False
        self._last_owned_meta = None
        self._last_prehraj_view = None
        self._close_intro()
        self.play_key = None
        with self.progress_lock:
            for timer in (self.progress_update_timer, self.downgrade_timer):
                if timer:
                    timer.cancel()
            self.progress_update_timer = None
            self._progress_timer_revision += 1
            self._progress_recheck_on_resume = False
            self.downgrade_timer = None
            self._downgrade_generation += 1
        self.scrobbling_in_progress = False
        self.current_meta = None
        self._reset_progress()

    # FIX PRE-EMPTIVE AND FILTERS [SEEK PROGRESS WITHOUT FALSE HISTORY ENTRIES]
    def _cancel_seek_scrobble(self):
        self._seek_generation = getattr(self, '_seek_generation', 0) + 1
        timer = getattr(self, 'seek_scrobble_timer', None)
        if timer:
            timer.cancel()
        self.seek_scrobble_timer = None

    def _cancel_pending_scrobble_start(self):
        timer = self.scrobble_start_timer
        if timer:
            timer.cancel()
        self.scrobble_start_timer = None

    def _cancel_pending_subtitles(self):
        timer = self.subtitle_timer
        if timer:
            timer.cancel()
        self.subtitle_timer = None

    def onPlayBackSeek(self, time, seekOffset):
        if not self.owns_playback():
            return
        with self._progress_sample_lock:
            self._progress_seek_revision += 1
        paused = xbmc.getCondVisibility('Player.Paused')
        total = 0
        try:
            total = self.getTotalTime()
            if total > 0:
                # Kodi's callback position is milliseconds; getTotalTime is seconds.
                self._set_seek_progress(float(time) / 1000.0, total, paused)
        except Exception as e:
            total = 0
            log(f'TRAKT - Seek callback failed: {e}', xbmc.LOGWARNING)
        intro = self._intro
        if intro is not None:
            intro.on_seek(float(time) / 1000.0, float(seekOffset) / 1000.0)
        # A seek can jump across the entire credits window between the normal
        # 15-second ticks. Check local features promptly, independently of Trakt.
        with self.progress_lock:
            if self.progress_update_timer:
                self.progress_update_timer.cancel()
            if not paused:
                self._progress_recheck_on_resume = False
                self._schedule_progress_update_locked(0.25, self._playback_item_generation)
            else:
                self.progress_update_timer = None
                self._progress_timer_revision += 1
                self._progress_recheck_on_resume = True
        if total <= 0 or not self.scrobbling_in_progress or self.addon.getSetting('enable_trakt_scrobbling') != 'true':
            return
        try:
            self._cancel_seek_scrobble()
            generation = self._seek_generation
            item_generation = self._playback_item_generation
            started_at = self._last_av_started_at
            meta = dict(self.current_meta or {})
            media_id, media_type = self.media_id, self.media_type

            def sync_seek():
                if (
                    not self.owns_playback() or not self.scrobbling_in_progress
                    or generation != self._seek_generation
                    or started_at != self._last_av_started_at
                    or meta != self.current_meta
                ):
                    return
                try:
                    duration = self.getTotalTime()
                    if duration <= 0:
                        return
                    paused = xbmc.getCondVisibility('Player.Paused')
                    progress, _ = self._sample_progress(self.getTime(), duration, paused)
                    action = 'pause' if paused else 'start'
                    self._queue_scrobble(action, media_id, media_type, progress, meta, item_generation)
                except Exception as e:
                    log(f'TRAKT - Seek progress sync failed: {e}', xbmc.LOGWARNING)

            self.seek_scrobble_timer = threading.Timer(1.0, sync_seek)
            self.seek_scrobble_timer.start()
        except Exception as e:
            log(f'TRAKT - Seek callback failed: {e}', xbmc.LOGWARNING)

    def _close_intro(self):
        self._smart_skip = None
        self._smart_decisions = None
        self._episode_marks = {}
        self._credits_successor = None
        self._credits_sample = None
        intro, self._intro = self._intro, None
        if intro is not None:
            intro.close()

    def _start_intro(self):
        meta = self.current_meta or {}
        series_id = positive_id(meta.get('tmdb_id'))
        if meta.get('media_type') != 'episode' or not series_id:
            return
        kinds = tuple(kind for kind, setting in (('intro', 'intro'), ('outro', 'credits'))
                      if self.addon.getSettingBool('enable_skip_' + setting)
                      and self.addon.getSetting('skip_' + setting + '_mode') == 'AUTOMATIC')
        intro_enabled = self.addon.getSettingBool('enable_skip_intro')
        recap_enabled = self.addon.getSettingBool('enable_skip_recap')
        if recap_enabled and self.addon.getSetting('skip_recap_mode') != 'MANUAL':
            kinds += ('recap',)
        from resources.lib.dialog_skip_intro import IntroSession, load_episode_marks
        from resources.lib.skip_intro import episode_mark, seek_payload
        self._episode_marks = load_episode_marks(
            meta, recap=recap_enabled, credits=self.addon.getSettingBool('enable_skip_credits'),
        )
        if kinds:
            from resources.lib.smart_skip import PlaybackLookup
            self._smart_skip = PlaybackLookup(meta, self.tmdb_client, kinds)
        if not (intro_enabled or recap_enabled):
            return

        generation = self._playback_item_generation
        owner = self._playback_owner
        path = stream_key(self.getPlayingFile())

        def current():
            try:
                return (generation == self._playback_item_generation and owner == self._playback_owner
                        and self.owns_playback() and self.isPlayingVideo()
                        and path and stream_key(self.getPlayingFile()) == path
                        and (self.addon.getSettingBool('enable_skip_intro')
                             or self.addon.getSettingBool('enable_skip_recap')))
            except RuntimeError:
                return False

        def seek(intro, automatic, before, after):
            with self._playback_action_lock:
                if not current() or intro.end >= self.getTotalTime():
                    return False
                position = self.getTime()
                if not max(0, intro.start - before) <= position < intro.end:
                    return False
                if automatic and (position < intro.start + after or xbmc.getCondVisibility('Player.Paused')):
                    return False
                request = {'jsonrpc': '2.0', 'id': 1, 'method': 'Player.Seek',
                           'params': seek_payload(intro.end)}
                mode = 'AUTO' if automatic else 'MANUAL'
                log(f'SKIP INTRO - {mode} requesting seek at {position:.2f} s to {intro.end:.2f} s', xbmc.LOGINFO)
                reply = json.loads(xbmc.executeJSONRPC(json.dumps(request)))
                if 'result' not in reply:
                    code = reply.get('error', {}).get('code')
                    log(f'SKIP INTRO - Kodi rejected {mode} seek, code={code}', xbmc.LOGWARNING)
                    return False
                return True

        def rewind(intro):
            with self._playback_action_lock:
                if not current():
                    return
                position = self.getTime()
                target = max(0, intro.start - 5)
                if target < position:
                    self.seekTime(target)

        art = meta.get('art') or {}
        if not isinstance(art, dict):
            art = {}
        image = (art.get('tvshow.landscape') or art.get('landscape') or meta.get('landscape')
                 or art.get('thumb') or meta.get('thumb') or art.get('fanart') or meta.get('fanart')
                 or art.get('poster') or meta.get('poster') or '')
        with self._playback_action_lock:
            if not current():
                return
            intro = self._intro = IntroSession(
                self.addon, self, series_id,
                meta.get('tv_show_title') or meta.get('showtitle') or series_id,
                image, current, seek, rewind, intro_enabled=intro_enabled, episode=episode_mark(meta),
                metadata=meta,
            )
        intro.begin(defer='intro' in kinds or recap_enabled)

    def _update_progress(self, generation=None, timer_revision=None):
        if not self.owns_playback():
            return
        pending_actions = []
        intro_sample = None
        credits_delay = 15
        smart_pending = False
        with self.progress_lock:
            if generation is None:
                generation = self._playback_item_generation
            if (generation != self._playback_item_generation
                    or (timer_revision is not None and timer_revision != self._progress_timer_revision)):
                return
            active_timer = self.progress_update_timer
            if not self.isPlaying():
                return
            with self._progress_sample_lock:
                seek_revision = self._progress_seek_revision
            owner = self._playback_owner
            try:
                current_time = self.getTime()
                total_time = self.getTotalTime()
                if total_time > 0:
                    _, settled = self._sample_progress(current_time, total_time)
                    if not settled:
                        self._schedule_progress_update_locked(1, generation)
                        return
                    if seek_revision != self._progress_seek_revision:
                        return
                    previous_credit_sample = self._credits_sample
                    self._credits_sample = generation, seek_revision, current_time
                    remaining = total_time - current_time
                    smart = self._smart_skip
                    if smart is not None and self._smart_decisions is None:
                        self._smart_decisions = smart.poll(total_time, current_time)
                        smart_pending = self._smart_decisions is None
                        if smart_pending:
                            credits_delay = .5
                    decisions = self._smart_decisions or {}
                    if smart is not None and abs(smart.duration - total_time * 1000) > 2000:
                        decisions = {}
                    credits = decisions.get('outro') or self._episode_marks.get('outro')
                    if self._episode_marks.get('outro') and self._episode_marks['outro'].kind == 'protected':
                        credits = self._episode_marks['outro']
                    intro = self._intro
                    if intro is not None:
                        intro_sample = intro, current_time, total_time

                    if self.addon.getSettingBool("enable_pre_emptive_scrape"):
                        try:
                            play_key = self.play_key
                            if not play_key and self.current_meta and self.orchestrator:
                                play_key = self.orchestrator.get_play_key(self.current_meta)
                                self.play_key = play_key
                            if play_key and not self.orchestrator.has_triggered(play_key, 'preemptive') and (self.last_known_progress > 80 or remaining < 300):
                                self.orchestrator.set_triggered(play_key, 'preemptive')
                                pending_actions.append((self._trigger_pre_emptive_scrape, play_key, 'preemptive'))
                        except Exception:
                            pass

                    manual_fallback = not (credits and credits.kind in ('exact', 'estimate')
                                           and 0 <= credits.start < 1000 * total_time)
                    if (self.addon.getSettingBool("enable_skip_credits")
                            and not (smart_pending and 'outro' in smart.kinds)
                            and not (credits and credits.kind in ('absent', 'protected'))
                            and (not manual_fallback
                                 or get_setting_bool(self.addon, 'skip_credits_manual_fallback', True))):
                        addon = self.addon
                        manual_timing = (manual_fallback
                                         or get_setting_str(addon, 'skip_credits_mode', 'AUTOMATIC') == 'MANUAL')
                        estimated = not manual_fallback and credits.kind == 'estimate'
                        estimated_auto = estimated and addon.getSettingBool('skip_credits_estimate_auto')
                        if manual_fallback:
                            offset = get_setting_int_with_bounds(addon, 'skip_credits_trigger', 120, 10, 600)
                            start = total_time - offset
                        else:
                            start = credits.start / 1000
                            if estimated_auto:
                                # Keep an extra margin before leaving the episode.
                                start += 8
                        if manual_timing:
                            before = 0
                            after = get_setting_int_with_bounds(addon, 'skip_credits_manual_timeout', 5, 0, 60)
                        else:
                            before = get_setting_int_with_bounds(addon, 'skip_credits_before', 5, 0, 60)
                            after = get_setting_int_with_bounds(addon, 'skip_credits_autoclose', 0, 0, 60)
                        opening, deadline = prompt_bounds(start, total_time, before, after)
                        crossed = (after == 0 and previous_credit_sample is not None
                                   and previous_credit_sample[:2] == (generation, seek_revision)
                                   and previous_credit_sample[2] < deadline <= current_time < total_time)
                        try:
                            play_key = self.play_key
                            if not play_key and self.current_meta and self.orchestrator:
                                play_key = self.orchestrator.get_play_key(self.current_meta)
                                self.play_key = play_key
                            if play_key and 0 <= start < total_time and not self.orchestrator.has_triggered(play_key, 'skip_credits'):
                                if opening - 45 <= current_time < deadline or crossed:
                                    successor = self._prime_credits_successor()
                                if opening <= current_time < deadline or crossed:
                                    confirm = not estimated_auto if estimated else (
                                        not manual_fallback and credits.confirm)
                                    def credit_action(valid):
                                        return self._trigger_skip_credits(
                                            valid, confirm_only=confirm, estimated=estimated,
                                            deadline=deadline, window_length=deadline - opening,
                                            successor=successor, timeout=after, manual_fallback=manual_fallback,
                                        )
                                    self.orchestrator.set_triggered(play_key, 'skip_credits')
                                    pending_actions.append((credit_action, play_key, 'skip_credits'))
                                elif current_time < opening:
                                    credits_delay = min(credits_delay, max(0.1, opening - current_time))
                        except Exception:
                            pass
            except Exception:
                pass

        def is_current():
            return (generation == self._playback_item_generation
                    and seek_revision == self._progress_seek_revision
                    and owner == self._playback_owner and self.owns_playback()
                    and self.isPlayingVideo())

        def rearm_after_seek(actions):
            # The flags prevent overlapping ticks while an action is running.
            # Only the same owner and item may clear flags after a seek.
            with self.progress_lock:
                if (generation != self._playback_item_generation or owner != self._playback_owner
                        or not self.owns_playback() or seek_revision == self._progress_seek_revision):
                    return
                for _, play_key, trigger in actions:
                    self.orchestrator.clear_trigger(play_key, trigger)
                if actions and self.isPlayingVideo() and not xbmc.getCondVisibility('Player.Paused'):
                    if self.progress_update_timer:
                        self.progress_update_timer.cancel()
                    self._schedule_progress_update_locked(0.25, generation)

        delay = credits_delay
        if (intro_sample is not None and is_current()
                and not any(trigger == 'skip_credits' for _, _, trigger in pending_actions)):
            intro, _, duration = intro_sample
            try:
                position = self.getTime()
                if intro.check_reset(owner, position):
                    delay = min(delay, 1)
                elif (not intro.done and not (
                        intro.deferred and smart_pending and {'intro', 'recap'}.intersection(smart.kinds))):
                    if intro.deferred:
                        recap = self._episode_marks.get('recap')
                        if not recap or recap.kind != 'protected':
                            recap = decisions.get('recap') or recap
                        initial_position = smart.initial_position if smart is not None and not smart_pending else position
                        intro.use_automatic(decisions.get('intro'), position, initial_position, recap=recap)
                    delay = min(delay, intro.update(position, duration))
            except Exception as exc:
                log(f'SKIP INTRO - Progress update failed: {exc}', xbmc.LOGWARNING)
                intro.close()

        if any(trigger == 'skip_credits' for _, _, trigger in pending_actions):
            pending_actions.reverse()
        # Metadata lookup and modal dialogs must not block Stop/Pause cleanup.
        for index, (action, play_key, trigger) in enumerate(pending_actions):
            if not is_current():
                rearm_after_seek(pending_actions[index:])
                return
            try:
                if trigger == 'skip_credits' and intro_sample is not None and not intro_sample[0].done:
                    intro_sample[0].close()
                    intro_sample = None
                completed = action(is_current)
                if completed is False:
                    rearm_after_seek([(action, play_key, trigger)])
                elif completed == 'retry' and trigger == 'preemptive':
                    # Keep the in-flight flag until the throttle check finishes.
                    # The normal progress timer will retry without overlapping ticks.
                    with self.progress_lock:
                        if is_current():
                            self.orchestrator.clear_trigger(play_key, trigger)
                    rearm_after_seek([(action, play_key, trigger)])
            except Exception as e:
                log(f"PLAYBACK - Progress action failed: {e}", xbmc.LOGWARNING)
                if not is_current():
                    rearm_after_seek([(action, play_key, trigger)])


        with self.progress_lock:
            if (generation != self._playback_item_generation or not self.owns_playback()
                    or (timer_revision is not None and timer_revision != self._progress_timer_revision)
                    or self.progress_update_timer is not active_timer or not self.isPlaying()):
                return
            self._schedule_progress_update_locked(delay, generation)

    def _schedule_downgrade_check(self, generation):
        with self.progress_lock:
            if generation != self._downgrade_generation or not self.owns_playback():
                return
            timer = threading.Timer(
                2.0,
                self._check_buffering_and_downgrade,
                args=(generation,),
            )
            self.downgrade_timer = timer
            timer.start()

    def _start_downgrade_check(self, expected_generation=None):
        with self.progress_lock:
            if (
                expected_generation is not None
                and expected_generation != self._downgrade_generation
            ):
                return
            if not self.owns_playback() or not self.isPlayingVideo():
                return
            if self.downgrade_timer:
                self.downgrade_timer.cancel()
            self._downgrade_generation += 1
            self.is_buffering_since = 0
            timer = threading.Timer(
                2.0,
                self._check_buffering_and_downgrade,
                args=(self._downgrade_generation,),
            )
            self.downgrade_timer = timer
            timer.start()

    def _check_buffering_and_downgrade(self, generation=None):
        try:
            self._run_downgrade_check(generation)
        except RuntimeError as e:
            log(f"AUTO-DOWNGRADE - Playback changed during check: {e}", xbmc.LOGDEBUG)

    def _run_downgrade_check(self, generation=None):
        if not self.owns_playback():
            return
        with self.progress_lock:
            if generation is None:
                generation = self._downgrade_generation
            elif generation != self._downgrade_generation:
                return
        if not self.isPlayingVideo():
            return

        try:
            enable_downgrade = self.addon.getSettingBool("enable_auto_downgrade")
            tolerance = int(self.addon.getSetting("downgrade_tolerance") or "5")
        except Exception:
            enable_downgrade = False
            tolerance = 5

        if not enable_downgrade:
            self._schedule_downgrade_check(generation)
            return

        is_caching = xbmc.getCondVisibility('Player.Caching')
        if is_caching:
            if self.is_buffering_since == 0:
                self.is_buffering_since = time.time()
            buffering_duration = time.time() - self.is_buffering_since

            if buffering_duration >= tolerance:
                log("AUTO-DOWNGRADE - Tolerance bufferu překročena! Snižuji kvalitu...", xbmc.LOGINFO)
                self.is_buffering_since = 0

                win = xbmcgui.Window(10000)
                playing_item = self.getPlayingItem()
                current_link = playing_item.getProperty("play_er.link")

                streams = get_streams(playing_item)
                if not streams:
                    return
                playing_file = self.getPlayingFile()
                next_stream = _next_lower_stream(streams, playing_file)
                if next_stream:
                    next_url, next_label = next_stream

                    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"
                    referer = "https://prehraj.to/"
                    accept = "video/mp4,video/*,*/*"
                    clean_next_url = next_url.split('|')[0]
                    final_url = "{0}|User-Agent={1}&Referer={2}&Accept={3}".format(clean_next_url, quote(ua), quote(referer), quote(accept))

                    title = self.current_meta.get('title', '') if self.current_meta else ''
                    li = xbmcgui.ListItem(title, path=final_url)
                    li.setContentLookup(False)
                    current_time = self.getTime()
                    li.setProperty('StartOffset', str(current_time))

                    if self.current_meta and self.tmdb_client:
                        try:
                            self.tmdb_client.fill_list_item(li, self.current_meta, self.current_meta.get('media_type', 'movie'))
                        except Exception:
                            pass

                    li.setProperty('play_er.meta_id', playing_item.getProperty('play_er.meta_id'))
                    li.setProperty('play_er.link', playing_item.getProperty('play_er.link'))
                    li.setProperty('play_er.provider', playing_item.getProperty('play_er.provider'))
                    li.setProperty(VIEW_ID, playing_item.getProperty(VIEW_ID))
                    li.setProperty(VIEW_BINDING, playing_item.getProperty(VIEW_BINDING))
                    li.setProperty('play_er.media_type', playing_item.getProperty('play_er.media_type'))
                    li.setProperty('play_er.trakt_id', playing_item.getProperty('play_er.trakt_id'))

                    attach_subtitles(li, playing_item)

                    stream_changed = False
                    with self._playback_action_lock:
                        if generation != self._downgrade_generation or not self.owns_playback() or not self.isPlayingVideo():
                            return
                        if self.getPlayingItem().getProperty("play_er.link") != current_link:
                            return
                        if stream_key(self.getPlayingFile()) != stream_key(playing_file):
                            stream_changed = True
                        else:
                            win.setProperty("play_er.seamless_switching", "true")
                            switch_count = int(win.getProperty("play_er.switch_count") or "0")
                            win.setProperty("play_er.switch_count", str(switch_count + 1))
                            playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
                            pos = playlist.getposition()

                            try:
                                if pos >= 0:
                                    playlist.add(url=final_url, listitem=li, index=pos + 1)
                                    xbmc.executebuiltin("PlayerControl(Next)")
                                else:
                                    playlist.add(url=final_url, listitem=li)
                                    self.play(playlist, windowed=False, startpos=max(0, playlist.size() - 1))
                            except Exception:
                                win.clearProperty("play_er.seamless_switching")
                                raise

                    if stream_changed:
                        self._schedule_downgrade_check(generation)
                        return
                    notify_info(f"Pomalá síť: Přepínám na {next_label}", category="STREAM", time=5000)

                    for _ in range(50):
                        with self._playback_action_lock:
                            if generation != self._downgrade_generation or not self.owns_playback():
                                return
                            if self.isPlayingVideo():
                                if self.getTime() < 5.0 and current_time > 10.0:
                                    self.seekTime(current_time)
                                break
                        xbmc.sleep(100)
        else:
            self.is_buffering_since = 0

        self._schedule_downgrade_check(generation)

    def _trigger_pre_emptive_scrape(self, is_current=None):
        if not self.current_meta or self.current_meta.get("media_type") != "episode":
            return True
        try:
            generation = self._playback_item_generation
            seek_revision = self._progress_seek_revision
            is_current = is_current or (lambda: generation == self._playback_item_generation
                                        and seek_revision == self._progress_seek_revision
                                        and self.owns_playback() and self.isPlayingVideo())
            if not is_current():
                return False
            meta = dict(self.current_meta)
            tmdb_id = meta.get("tmdb_id")
            if not tmdb_id:
                return True

            from resources.lib.generator import get_preemptive_episode_target
            target = get_preemptive_episode_target(meta, self.tmdb_client)
            if not is_current():
                return False
            if not target:
                return True

            if self.orchestrator:
                should, reason = self.orchestrator.should_trigger_preemptive(
                    meta, self.tmdb_client, self.addon, target=target)
                if not is_current():
                    return False
                if not should:
                    return 'retry' if reason == 'throttled' else True

            next_ep_meta = meta.copy()
            next_ep_meta["season"], next_ep_meta["episode"] = target
            url = get_url(action="pre_emptive_search", meta=json.dumps(next_ep_meta))
            if not is_current():
                return False
            xbmc.executebuiltin(f"RunPlugin({url})")
            if self.orchestrator:
                self.orchestrator.record_preemptive(tmdb_id, target[0])
            return True
        except Exception:
            return bool(is_current()) if is_current else True

    def _prime_credits_successor(self):
        generation = self._playback_item_generation
        if self._credits_successor is not None and self._credits_successor[0] == generation:
            return self._credits_successor[1]
        meta = dict(self.current_meta or {})
        from resources.lib.generator import _next_episode_info, get_episode_queue_remaining

        future = Future()
        self._credits_successor = generation, future

        def load():
            try:
                tmdb_id = meta.get('tmdb_id')
                season, episode = int(meta.get('season', 1)), int(meta.get('episode', 0))
                if get_episode_queue_remaining(meta) == 0:
                    coordinates, title, still = None, '', ''
                elif tmdb_id and self.tmdb_client:
                    coordinates, title, still = _next_episode_info(tmdb_id, season, episode, self.tmdb_client)
                else:
                    coordinates, title, still = (season, episode + 1), '', ''
                future.set_result((coordinates or (), title, still))
            except Exception as exc:
                future.set_exception(exc)

        threading.Thread(target=load, name='play-er-credits-next', daemon=True).start()
        return future

    def _trigger_skip_credits(self, is_current=None, *, confirm_only=False, estimated=False,
                              deadline, window_length, successor, timeout, manual_fallback):
        if not self.current_meta or self.current_meta.get("media_type") != "episode":
            return True
        try:
            if self.orchestrator:
                generation = self._playback_item_generation
                seek_revision = self._progress_seek_revision
                is_current = is_current or (lambda: generation == self._playback_item_generation
                                            and seek_revision == self._progress_seek_revision
                                            and self.owns_playback() and self.isPlayingVideo())
                if not is_current():
                    return False
                meta = dict(self.current_meta)

                def playback_remaining():
                    return deadline - self.getTime()

                def credit_current():
                    return (is_current() and self.addon.getSettingBool('enable_skip_credits')
                            and (not manual_fallback
                                 or get_setting_bool(self.addon, 'skip_credits_manual_fallback', True)))

                coordinates, title, still = successor.result(
                    timeout=max(0, min(1, playback_remaining() - .25)),
                )
                if not credit_current():
                    return False
                action, reason = self.orchestrator.handle_skip_credits(
                    meta, self.tmdb_client, self.addon, is_current=credit_current,
                    next_coordinates=coordinates, next_title=title, next_still=still,
                    confirm_only=confirm_only, estimated=estimated, playback_remaining=playback_remaining,
                    window_length=window_length, timeout=timeout, manual_fallback=manual_fallback,
                )
                log(f"SKIP CREDITS - RESULT: {action}; REASON: {reason}; "
                    f"S{meta.get('season')}E{meta.get('episode')}", xbmc.LOGINFO)
                return reason != 'playback_changed' and (action in ('next', 'runplugin') or is_current())
        except Exception as exc:
            log(f'SKIP CREDITS - Successor or playback unavailable: {type(exc).__name__}', xbmc.LOGWARNING)
            return bool(is_current()) if is_current else True
        return True

    def _legacy_episode_matches_playlist(self, key, record):
        """Recognize pre-update queue records only in the active series playlist."""
        previous = self._last_owned_meta or {}
        meta = record.get('meta') or {}
        show_id = previous.get('tmdb_id')
        if (not self._playback_confirmed or previous.get('media_type') != 'episode'
                or meta.get('media_type') != 'episode' or not show_id
                or str(meta.get('tmdb_id')) != str(show_id)):
            return False, False
        try:
            position = xbmc.PlayList(xbmc.PLAYLIST_VIDEO).getposition()
            request = json.dumps({'jsonrpc': '2.0', 'method': 'Playlist.GetItems',
                                  'params': {'playlistid': 1, 'properties': ['file']}, 'id': 1})
            response = json.loads(xbmc.executeJSONRPC(request) or '{}')
            items = response.get('result', {}).get('items', [])
            if isinstance(position, int) and 0 <= position < len(items):
                return stream_key(items[position].get('file', '')) == key, True
        except (TypeError, ValueError, AttributeError, RuntimeError):
            pass
        # A Kodi callback can precede the playlist position update. Wait for a
        # later callback instead of treating a plausible legacy item as foreign.
        return False, True

    def _identify_playback(self, playing_item, win):
        """Identify this owner's item without trusting stale global metadata."""
        paths = []
        try:
            paths.append(self.getPlayingFile())
        except Exception:
            pass
        try:
            paths.append(playing_item.getPath())
        except Exception:
            pass
        keys = {stream_key(path) for path in paths} - {''}
        try:
            records = json.loads(win.getProperty('play_er.episode_queue_metadata') or '{}')
        except (TypeError, ValueError):
            records = {}
        queue_record = None
        legacy_pending = False
        if isinstance(records, dict):
            for key in keys:
                candidate = records.get(key)
                if not (isinstance(candidate, dict) and isinstance(candidate.get('meta'), dict)
                        and candidate['meta']):
                    continue
                if candidate.get('owner') == self._playback_owner:
                    queue_record = candidate
                    break
                if 'owner' not in candidate:
                    matched, related = self._legacy_episode_matches_playlist(key, candidate)
                    legacy_pending = legacy_pending or related
                    if matched:
                        queue_record = candidate
                        break
        item_meta = playing_item.getProperty('play_er.meta_id')
        item_link = playing_item.getProperty('play_er.link')
        item_type = playing_item.getProperty('play_er.media_type')
        if queue_record and ((item_meta and item_meta != queue_record.get('meta_id', ''))
                             or (item_link and item_link != queue_record.get('link', ''))):
            queue_record = None
        expected = (win.getProperty(EXPECTED_OWNER) == self._playback_owner
                    and win.getProperty(EXPECTED_URL) in keys)
        def is_own_plugin(path):
            if not isinstance(path, str):
                return False
            try:
                parsed = urlparse(path)
                return parsed.scheme == 'plugin' and parsed.netloc == 'plugin.video.play_er'
            except ValueError:
                return False

        plugin_item = any(is_own_plugin(path) for path in paths)
        switched = False
        if win.getProperty('play_er.seamless_switching') == 'true' and self._playback_confirmed:
            try:
                switched = any(stream_key(url) in keys for url in get_streams(playing_item).values())
            except Exception:
                pass
        owned = bool(item_meta or item_link or item_type or queue_record or expected or plugin_item or switched)
        return owned, queue_record, bool(keys) and not legacy_pending

    # FIX PRE-EMPTIVE AND FILTERS [HANDLE PLAYLIST AV CHANGE]
    def onAVChange(self):
        """Handle playlist item transitions, which Kodi can report via onAVChange."""
        if not self.owns_playback():
            return
        try:
            if not self.isPlayingVideo():
                return

            playing_item = self.getPlayingItem()
            win = xbmcgui.Window(10000)
            owned, queue_record, identifiable = self._identify_playback(playing_item, win)
            if not owned:
                if identifiable and self._playback_confirmed:
                    self.release_playback(current_item_changed=True)
                return
            candidate_meta = {}
            meta_id = playing_item.getProperty("play_er.meta_id")
            if meta_id:
                try:
                    from resources.lib.utils import get_meta_from_cache
                    candidate_meta = get_meta_from_cache(meta_id)
                except Exception:
                    candidate_meta = {}

            if not candidate_meta and queue_record:
                candidate_meta = queue_record.get("meta", {})

            if not candidate_meta or candidate_meta.get("media_type") != "episode":
                return

            candidate_key = (
                f"{candidate_meta.get('tmdb_id')}:"
                f"{candidate_meta.get('season')}:"
                f"{candidate_meta.get('episode')}"
            )
            active_key = ""
            if self.current_meta:
                active_key = (
                    f"{self.current_meta.get('tmdb_id')}:"
                    f"{self.current_meta.get('season')}:"
                    f"{self.current_meta.get('episode')}"
                )
            if candidate_key == active_key:
                return

            log(
                f"TRAKT - Playlist item transition via onAVChange: "
                f"S{candidate_meta.get('season', 0)}E{candidate_meta.get('episode', 0)}",
                xbmc.LOGWARNING
            )
            self.onAVStarted()
        except Exception as e:
            log(f"TRAKT onAVChange error: {e}", xbmc.LOGWARNING)


    def onAVStarted(self):
        if not self.owns_playback():
            return
        with self.progress_lock:
            start_generation = self._downgrade_generation
        previous_meta = dict(self.current_meta) if self.current_meta else None
        with self._progress_sample_lock:
            previous_progress = self.last_known_progress
        try:
            playing_item = self.getPlayingItem()
            win = xbmcgui.Window(10000)
            owned, queue_record, identifiable = self._identify_playback(playing_item, win)
            if not owned:
                if identifiable and self._playback_confirmed:
                    self.release_playback(current_item_changed=True)
                return
            self._playback_confirmed = True
            expected_source = ''
            expected_provider = ''
            if not queue_record and win.getProperty(EXPECTED_OWNER) == self._playback_owner:
                paths = []
                for getter in (self.getPlayingFile, playing_item.getPath):
                    try:
                        paths.append(getter())
                    except Exception:
                        pass
                if win.getProperty(EXPECTED_URL) in {stream_key(path) for path in paths} - {''}:
                    expected_source = win.getProperty(EXPECTED_SOURCE)
                    expected_provider = win.getProperty(EXPECTED_PROVIDER)
            try:
                expect_stream(win, self.getPlayingFile())
            except Exception:
                pass
            # Consume only a verified switch so an unrelated item cannot inherit it.
            is_seamless = win.getProperty("play_er.seamless_switching") == "true"
            if is_seamless:
                win.clearProperty("play_er.seamless_switching")

            item_meta_id = playing_item.getProperty('play_er.meta_id')
            item_trakt_id = playing_item.getProperty('play_er.trakt_id')
            if queue_record:
                # Direct playlist URLs may omit ListItem properties; use the record for this URL.
                new_trakt_id = item_trakt_id or queue_record.get("trakt_id", "")
                meta_uuid = item_meta_id or queue_record.get("meta_id", "")
                new_media_type = playing_item.getProperty('play_er.media_type') or queue_record.get("media_type", "episode")
                link_history = playing_item.getProperty('play_er.link') or queue_record.get("link", "")
                metadata_source = "queue-url"
            else:
                new_trakt_id = item_trakt_id or win.getProperty("play_er.current_trakt_id")
                meta_uuid = item_meta_id or win.getProperty("play_er.current_meta_uuid")
                new_media_type = playing_item.getProperty('play_er.media_type') or win.getProperty("play_er.current_media_type")
                link_history = playing_item.getProperty('play_er.link')
                metadata_source = "item-properties" if (item_meta_id or item_trakt_id) else "window-fallback"
            source_list = playing_item.getProperty('play_er.source_list')
            provider = playing_item.getProperty('play_er.provider') or (queue_record.get('provider', '') if queue_record else '')
            if not provider and expected_provider and (not link_history or stream_key(link_history) == expected_source):
                provider = expected_provider
            publish_active_streams(link_history or playing_item, provider=provider or None)
            source_key = stream_key(link_history) if link_history else expected_source
            if link_history:
                win.setProperty(EXPECTED_SOURCE, source_key)
                win.setProperty(EXPECTED_PROVIDER, provider or '')
            view_id, view_binding = playing_item.getProperty(VIEW_ID), playing_item.getProperty(VIEW_BINDING)
            if not view_id and not view_binding and queue_record:
                view_id, view_binding = queue_record.get('view_id', ''), queue_record.get('view_binding', '')
            if not view_id and not view_binding and expected_source and source_key == expected_source:
                view_id, view_binding = win.getProperty(EXPECTED_VIEW_ID), win.getProperty(EXPECTED_VIEW_BINDING)
            self._report_started_prehraj_view(playing_item, source_key, provider, view_id, view_binding)

            queued_meta = queue_record.get("meta") if queue_record else None
            if isinstance(queued_meta, dict) and queued_meta:
                self.current_meta = queued_meta
            elif meta_uuid:
                from resources.lib.utils import get_meta_from_cache
                self.current_meta = get_meta_from_cache(meta_uuid)
            elif win.getProperty("play_er.current_meta"):
                try:
                    self.current_meta = json.loads(win.getProperty("play_er.current_meta"))
                except Exception:
                    self.current_meta = {}
            else:
                self.current_meta = {}

            if not new_media_type and self.current_meta:
                new_media_type = self.current_meta.get("media_type", "movie")

            if self.current_meta:
                self._last_owned_meta = dict(self.current_meta)
                # Keep global fallback properties in sync as Kodi advances playlist items.
                win.setProperty("play_er.current_meta", json.dumps(self.current_meta, ensure_ascii=False))
                win.setProperty("play_er.current_meta_uuid", str(meta_uuid or ""))
                win.setProperty("play_er.current_media_type", str(new_media_type or self.current_meta.get("media_type", "")))
                win.setProperty("play_er.current_trakt_id", str(new_trakt_id or ""))
                try:
                    info_title = playing_item.getVideoInfoTag().getTitle()
                except Exception:
                    info_title = ""
                has_artwork = bool(
                    playing_item.getProperty("poster")
                    or playing_item.getProperty("thumb")
                    or playing_item.getProperty("fanart")
                )
                log(
                    f"TRAKT - PLAYBACK METADATA : source={metadata_source}, "
                    f"S{self.current_meta.get('season', 0)}E{self.current_meta.get('episode', 0)}, "
                    f"trakt_id={'yes' if new_trakt_id else 'lookup'}, "
                    f"item_title={'yes' if info_title else 'no'}, art={'yes' if has_artwork else 'no'}",
                    xbmc.LOGWARNING
                )

                # Kodi can call onAVChange and onAVStarted for the same item. Process
                # an episode only once, so scrobbling/history timers are not restarted.
                episode_key = (
                    f"{self.current_meta.get('tmdb_id')}:"
                    f"{self.current_meta.get('season')}:"
                    f"{self.current_meta.get('episode')}"
                ) if self.current_meta.get("media_type") == "episode" else ""
                now = time.monotonic()
                if (
                    episode_key
                    and episode_key == self._last_av_started_key
                    and now - self._last_av_started_at < 5.0
                ):
                    return
                if episode_key:
                    self._last_av_started_key = episode_key
                    self._last_av_started_at = now

                # A plugin-resolved URL can have correct ListItem tags while Kodi's
                # active-player tag remains the TMDBHelper placeholder. Push the
                # resolved ListItem tags onto the active player for remote clients.
                if metadata_source != "window-fallback":
                    try:
                        self.updateInfoTag(playing_item)
                    except Exception as e:
                        log(f"TRAKT - Nepodařilo se aktualizovat InfoTag přehrávané položky: {e}", xbmc.LOGWARNING)

            # The duplicate callback returns above, preserving the active start
            # timer; a genuine item transition cancels the previous pending one.
            had_pending_start = self.scrobble_start_timer is not None
            with self._playback_action_lock:
                self._cancel_pending_scrobble_start()
                self._cancel_pending_subtitles()
                self._playback_item_generation += 1
                self._close_intro()
                self._reset_progress()
                with self.progress_lock:
                    self._downgrade_generation += 1
                    start_generation = self._downgrade_generation
                    if self.downgrade_timer:
                        self.downgrade_timer.cancel()
                        self.downgrade_timer = None

            try:
                self._start_prehraj_subtitle(provider, link_history, view_id)
            except Exception as exc:
                log(f'PREHRAJTO - Nelze spustit načítání titulků ({type(exc).__name__})', xbmc.LOGWARNING)

            try:
                self._start_intro()
            except Exception as exc:
                log(f'SKIP INTRO - Playback setup failed: {exc}', xbmc.LOGWARNING)

            # On-the-fly Trakt ID fallback záchrana, pokud ID nebylo získáno dříve
            tmdb_id = self.current_meta.get("tmdb_id")
            scrobbling_enabled = get_setting_bool(self.addon, "enable_trakt_scrobbling")
            if scrobbling_enabled and (not new_trakt_id or str(new_trakt_id) in ("0", "")) and tmdb_id:
                try:
                    m_type_test = "episode" if "episode" in str(new_media_type).lower() else "movie"
                    if m_type_test == "episode":
                        new_trakt_id = get_trakt_episode_id(tmdb_id, self.current_meta.get("season"), self.current_meta.get("episode"), self.session, self.addon)
                    else:
                        new_trakt_id = get_trakt_id(tmdb_id, "movie", self.session, self.addon)
                    if new_trakt_id:
                        win.setProperty("play_er.current_trakt_id", str(new_trakt_id))
                except Exception as e:
                    log(f"TRAKT onAVStarted on-the-fly lookup error: {e}", xbmc.LOGWARNING)

            if self.addon.getSettingBool("auto_subtitles"):
                has_dubbing = playing_item.getProperty('play_er.has_dubbing')
                if has_dubbing == 'false':
                    item_generation = self._playback_item_generation
                    item_meta = dict(self.current_meta or {})

                    def _enable_subs():
                        if (
                            item_generation == self._playback_item_generation
                            and self.owns_playback()
                            and item_meta == self.current_meta
                            and self.isPlayingVideo()
                        ):
                            try:
                                self.showSubtitles(True)
                            except Exception:
                                pass
                    self.subtitle_timer = threading.Timer(2.0, _enable_subs)
                    self.subtitle_timer.start()

            self.pre_emptive_triggered = False
            self.skip_credits_triggered = False
            try:
                next_play_key = self.orchestrator.get_play_key(self.current_meta) if self.orchestrator else None
                if (self.play_key and next_play_key and self.play_key != next_play_key
                        and self.owns_playback()):
                    try:
                        self.orchestrator.clear_triggers(self.play_key)
                    except Exception:
                        pass
                self.play_key = next_play_key
            except Exception:
                self.play_key = None

            if source_list == 'watch_later' and self.remove_from_watch_later_func:
                if self.current_meta.get('tmdb_id'):
                    remove_params = {
                        'tmdb_id': self.current_meta.get('tmdb_id'),
                        'media_type': self.current_meta.get('media_type')
                    }
                    if remove_params['media_type'] == 'episode':
                        remove_params['season'] = self.current_meta.get('season')
                        remove_params['episode'] = self.current_meta.get('episode')
                    threading.Thread(target=self.remove_from_watch_later_func, args=(remove_params,)).start()

            if self.current_meta and self.save_playback_history_func:
                final_link = link_history if link_history else self.getPlayingFile().split('|')[0]
                try:
                    self.save_playback_history_func(self.current_meta, final_link, skip_refresh=True)
                except cache_manager.CacheStorageError as e:
                    log(f"PLAYBACK - History not saved: {e}", xbmc.LOGWARNING)

            # The verified queue record also identifies a managed episode when
            # Kodi omits the current ListItem's custom properties.
            queue_managed = playing_item.getProperty("play_er.queue_managed")
            propertyless_queue_item = not queue_managed and bool(queue_record)
            if (
                self.current_meta
                and self.current_meta.get("media_type") == "episode"
                and (queue_managed == "true" or propertyless_queue_item)
                and self.current_meta.get('_play_er_queue_remaining') != 0
            ):
                queue_refill_key = (
                    f"{self.current_meta.get('tmdb_id')}:"
                    f"{self.current_meta.get('season')}:"
                    f"{self.current_meta.get('episode')}"
                )
                if win.getProperty("play_er.queue_refill_requested") != queue_refill_key:
                    win.setProperty("play_er.queue_refill_requested", queue_refill_key)
                    refill_url = get_url(action="refill_episode_queue", meta=json.dumps(self.current_meta))
                    xbmc.executebuiltin(f"RunPlugin({refill_url})")

            if scrobbling_enabled and (new_trakt_id or tmdb_id):
                identity_fields = ("media_type", "tmdb_id", "season", "episode")
                item_changed = any((previous_meta or {}).get(key) != self.current_meta.get(key)
                                   for key in identity_fields)
                if self.scrobbling_in_progress and (str(self.media_id) != str(new_trakt_id) or item_changed):
                    self._queue_scrobble("stop", self.media_id, self.media_type, previous_progress, previous_meta)

                need_start = had_pending_start or not (is_seamless and str(self.media_id) == str(new_trakt_id))
                self.media_id = new_trakt_id
                self.media_type = "episode" if "episode" in str(new_media_type).lower() else "movie"
                self.scrobbling_in_progress = True

                if need_start:
                    # FIX PRE-EMPTIVE AND FILTERS [NO DELAYED START FOR OLD EPISODE]
                    start_meta = dict(self.current_meta)
                    start_id, start_type = self.media_id, self.media_type
                    scrobble_generation = self._playback_item_generation
                    start_at = self._last_av_started_at
                    def delayed_start():
                        try:
                            # Original timer read mutable IDs after another episode started:
                            # trakt_scrobble_start(self.media_id, self.media_type, 0.0,
                            #     self.addon, self.session, meta=self.current_meta)
                            if (
                                self.owns_playback() and self.scrobbling_in_progress
                                and self._last_av_started_at == start_at
                                and self.current_meta == start_meta
                            ):
                                # FIX PRE-EMPTIVE AND FILTERS [RESUME/SEEK BEFORE START TIMER]
                                # trakt_scrobble_start(start_id, start_type, 0.0, ...)
                                duration = self.getTotalTime()
                                if duration > 0:
                                    paused = xbmc.getCondVisibility('Player.Paused')
                                    progress, _ = self._sample_progress(self.getTime(), duration, paused)
                                else:
                                    paused = xbmc.getCondVisibility('Player.Paused')
                                    progress = 0.0
                                action = 'pause' if paused else 'start'
                                self._queue_scrobble(action, start_id, start_type, progress, start_meta, scrobble_generation)
                        except Exception as ex:
                            log(f"TRAKT delayed_start error: {ex}", xbmc.LOGWARNING)
                    self.scrobble_start_timer = threading.Timer(2.0, delayed_start)
                    self.scrobble_start_timer.start()

            else:
                # A previously started Trakt stream must be closed even if the
                # user disabled scrobbling before the next item began.
                if self.scrobbling_in_progress and (
                    self.media_id or (previous_meta and previous_meta.get("tmdb_id"))
                ):
                    self._queue_scrobble("stop", self.media_id, self.media_type, previous_progress, previous_meta)
                self.scrobbling_in_progress = False

            # Local playback features have their own settings and also work
            # without a Trakt account or a catalog identifier.
            self._start_downgrade_check(expected_generation=start_generation)
            try:
                if self.orchestrator and self.play_key:
                    self.orchestrator.set_state(self.play_key, 'PLAYING')
            except Exception:
                pass
            with self.progress_lock:
                if self.progress_update_timer:
                    self.progress_update_timer.cancel()
                self._progress_recheck_on_resume = False
                self._schedule_progress_update_locked(0.5 if self._intro or self._smart_skip else 5, self._playback_item_generation)
        except Exception as e:
            log(f"TRAKT onAVStarted error: {e}", xbmc.LOGERROR)
            self.scrobbling_in_progress = False

    def onPlayBackPaused(self):
        if not self.owns_playback():
            return
        self._cancel_seek_scrobble()
        with self.progress_lock:
            if self.progress_update_timer:
                self.progress_update_timer.cancel()
                self.progress_update_timer = None
            self._progress_timer_revision += 1
        try:
            progress = self.last_known_progress
            if self.isPlaying():
                current_time = self.getTime()
                total_time = self.getTotalTime()
                if total_time > 0:
                    progress, _ = self._sample_progress(current_time, total_time, paused=True)
            if self.scrobbling_in_progress:
                self._queue_scrobble("pause", self.media_id, self.media_type, progress, self.current_meta)
        except Exception:
            pass

    def onPlayBackResumed(self):
        if not self.owns_playback():
            return
        self._resume_pending_seek()
        self._cancel_seek_scrobble()
        with self.progress_lock:
            if not self.progress_update_timer:
                intro = self._intro
                recheck = (self._progress_recheck_on_resume or (intro is not None and not intro.done)
                           or (self._smart_skip is not None and self._smart_decisions is None))
                delay = 0.25 if recheck else 15
                self._progress_recheck_on_resume = False
                self._schedule_progress_update_locked(delay, self._playback_item_generation)
        if not self.scrobbling_in_progress or self.addon.getSetting("enable_trakt_scrobbling") != "true":
            return
        try:
            progress = self.last_known_progress
            if self.isPlaying():
                current_time = self.getTime()
                total_time = self.getTotalTime()
                if total_time > 0:
                    progress, _ = self._sample_progress(current_time, total_time)
            self._queue_scrobble("start", self.media_id, self.media_type, progress, self.current_meta)
        except Exception:
            pass

    def onPlayBackStopped(self):
        with self._playback_action_lock:
            self._onPlayBackStopped_locked()

    def _onPlayBackStopped_locked(self):
        if not self.owns_playback():
            return
        win = xbmcgui.Window(10000)
        if win.getProperty("play_er.seamless_switching") == "true":
            return

        try:
            from resources.lib.utils_prediction_handoff import cancel_handoff
            cancel_handoff(self.current_meta or {})
        except Exception:
            pass

        mid = self.media_id
        mtype = self.media_type
        with self._progress_sample_lock:
            prog = self.last_known_progress
            progress_known = self._progress_known
        if prog == 0.0 and not progress_known:
            try:
                prog = (self.getTime() / self.getTotalTime() * 100)
            except Exception:
                prog = 0.0

        try:
            if prog >= 90.0 and self.mark_watched_func and self.current_meta:
                self.mark_watched_func(self.current_meta)
        except Exception:
            pass

        if self.scrobbling_in_progress and (mid or (self.current_meta and self.current_meta.get("tmdb_id"))):
            meta_copy = dict(self.current_meta) if self.current_meta else None
            self._queue_scrobble("stop", mid, mtype, prog, meta_copy)

        if win.getProperty("player.needs_refresh_on_stop") == "true":
            win.clearProperty("player.needs_refresh_on_stop")
            try:
                cache_manager.safe_refresh()
            except Exception:
                pass

        self._cleanup_monitor()

    def onPlayBackError(self):
        """Stop Trakt scrobbling when Kodi terminates playback with an error."""
        if not self.owns_playback():
            return

        # A stop callback during a quality switch is intentionally ignored. An
        # error means playback really ended, so clear that marker before using
        # the regular stop path to report the final progress and clean up.
        xbmcgui.Window(10000).clearProperty("play_er.seamless_switching")
        self.onPlayBackStopped()

    def onPlayBackEnded(self):
        with self._playback_action_lock:
            self._onPlayBackEnded_locked()

    def _onPlayBackEnded_locked(self):
        if not self.owns_playback():
            return
        ended_meta = dict(self.current_meta or {})
        mid = self.media_id
        mtype = self.media_type

        try:
            if self.mark_watched_func and self.current_meta:
                self.mark_watched_func(self.current_meta)
        except Exception:
            pass

        if self.scrobbling_in_progress and (mid or (self.current_meta and self.current_meta.get("tmdb_id"))):
            meta_copy = dict(self.current_meta) if self.current_meta else None
            self._queue_scrobble("stop", mid, mtype, 100.0, meta_copy)

        win = xbmcgui.Window(10000)
        if win.getProperty("player.needs_refresh_on_stop") == "true":
            win.clearProperty("player.needs_refresh_on_stop")
            try:
                cache_manager.safe_refresh()
            except Exception:
                pass

        self._cleanup_monitor()
        try:
            from resources.lib.utils_prediction_handoff import schedule_manual_selection
            schedule_manual_selection(ended_meta, self.addon, self.tmdb_client)
        except Exception:
            pass

    def _cleanup_monitor(self):
        with self._playback_action_lock:
            self._cleanup_monitor_locked()

    def _cleanup_monitor_locked(self):
        self._cancel_pending_scrobble_start()
        self._cancel_pending_subtitles()
        self._cancel_seek_scrobble()
        self._playback_item_generation += 1
        self._close_intro()
        with self.progress_lock:
            if self.progress_update_timer:
                self.progress_update_timer.cancel()
                self.progress_update_timer = None
            self._progress_timer_revision += 1
            self._progress_recheck_on_resume = False
            if self.downgrade_timer:
                self.downgrade_timer.cancel()
                self.downgrade_timer = None
            self._downgrade_generation += 1

        self.scrobbling_in_progress = False
        self.media_id = None
        self.media_type = None
        self._reset_progress()
        self.current_meta = None
        self._last_av_started_key = None
        self._last_av_started_at = 0.0
        self._last_prehraj_view = None
        self.pre_emptive_triggered = False
        self.skip_credits_triggered = False

        win = xbmcgui.Window(10000)
        win.clearProperty("play_er.switch_count")
        win.clearProperty("play_er.seamless_switching")
        win.clearProperty("play_er.playlist_quality_choice")
        win.clearProperty("play_er.queue_refill_requested")

        try:
            if self.play_key and self.orchestrator:
                self.orchestrator.clear_triggers(self.play_key)
        except Exception:
            pass
        self.play_key = None


def get_player_monitor(session=None, addon=None, tmdb_client=None, save_playback_history_func=None, remove_from_watch_later_func=None, mark_watched_func=None, track_prehraj_view_func=None, load_prehraj_subtitle_func=None):
    """
    SINGLETON :: KODI PLAYER MONITOR
    -- Jeden monitor v rámci invokeru; router musí udržovat smyčku Kodi callbacků.
    """
    global _GLOBAL_PLAYER_MONITOR
    if _GLOBAL_PLAYER_MONITOR is None:
        _GLOBAL_PLAYER_MONITOR = KodiPlayerMonitor(
            session=session,
            addon=addon,
            tmdb_client=tmdb_client,
            save_playback_history_func=save_playback_history_func,
            remove_from_watch_later_func=remove_from_watch_later_func,
            mark_watched_func=mark_watched_func,
            track_prehraj_view_func=track_prehraj_view_func,
            load_prehraj_subtitle_func=load_prehraj_subtitle_func
        )
    else:
        if session:
            _GLOBAL_PLAYER_MONITOR.session = session
        if addon:
            _GLOBAL_PLAYER_MONITOR.addon = addon
        if tmdb_client:
            _GLOBAL_PLAYER_MONITOR.tmdb_client = tmdb_client
        if save_playback_history_func:
            _GLOBAL_PLAYER_MONITOR.save_playback_history_func = save_playback_history_func
        if remove_from_watch_later_func:
            _GLOBAL_PLAYER_MONITOR.remove_from_watch_later_func = remove_from_watch_later_func
        if mark_watched_func:
            _GLOBAL_PLAYER_MONITOR.mark_watched_func = mark_watched_func
        if track_prehraj_view_func:
            _GLOBAL_PLAYER_MONITOR.track_prehraj_view_func = track_prehraj_view_func
        if load_prehraj_subtitle_func:
            _GLOBAL_PLAYER_MONITOR.load_prehraj_subtitle_func = load_prehraj_subtitle_func

    return _GLOBAL_PLAYER_MONITOR


def trakt_add_to_watchlist(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session)
    trakt_client_id = addon.getSetting("trakt_client_id").strip()
    access_token = addon.getSetting("trakt_access_token").strip()

    if not trakt_client_id or not access_token:
        notify_error("AUTH Je potřeba vyplnit Client ID a Client Secret v nastavení", category="TRAKT", sound=True)
        return

    media_type = params.get("media_type", "movie")
    media_id = params.get("media_id")
    if not media_id:
        return

    add_url = "https://api.trakt.tv/sync/watchlist"
    add_data = {f"{media_type}s": [{"ids": {"trakt": int(media_id)}}]}
    try:
        response = safe_post(_session, add_url, headers=trakt_get_headers(addon=addon, write=True), json=add_data, timeout=10)
        if response is not None and response.status_code == 401:
            if trakt_refresh_token(addon=addon, session=_session):
                response = safe_post(_session, add_url, headers=trakt_get_headers(addon=addon, write=True), json=add_data, timeout=10)
        if response is not None and response.status_code == 201:
            _invalidate_personal_list("TRAKT_WATCHLIST")
            notify_ok("ACTION Položka přidána do watchlistu", category="TRAKT", time=3000)
        else:
            notify_error("ERROR Chyba při přidávání", category="TRAKT")
    except Exception:
        notify_error("ERROR Chyba při přidávání do watchlistu", category="TRAKT")

    try:
        cache_manager.safe_refresh()
    except Exception:
        pass


def handle_watchlist_remove(params, session, addon):
    access_token = addon.getSetting("trakt_access_token").strip()
    if not access_token:
        return

    media_type_param = "movies" if params.get("category") == "movies" else "shows"
    if "category" not in params and "media_type" in params:
        media_type_param = "movies" if params["media_type"] == "movie" else "shows"

    trakt_id = params.get("remove") or params.get("media_id")
    if not trakt_id:
        return

    remove_url = "https://api.trakt.tv/sync/watchlist/remove"
    remove_data = {media_type_param: [{"ids": {"trakt": int(trakt_id)}}]}
    try:
        response = safe_post(session, remove_url, headers=trakt_get_headers(addon=addon, write=True), json=remove_data, timeout=10)
        if response is not None and response.status_code == 401:
            if trakt_refresh_token(addon=addon, session=session):
                response = safe_post(session, remove_url, headers=trakt_get_headers(addon=addon, write=True), json=remove_data, timeout=10)
        if response is not None and response.status_code == 200:
            _invalidate_personal_list("TRAKT_WATCHLIST")
            notify_ok("ACTION Položka odstraněna z watchlistu", category="TRAKT", time=3000)
            try:
                cache_manager.safe_refresh()
            except Exception:
                pass
    except Exception:
        pass


def trakt_remove_catalog_item(params, addon, session=None):
    section = params.get('section')
    ident = positive_id(params.get('media_id'))
    kind = params.get('media_type')
    list_id = str(params.get('list_id') or '')
    if not ident or not _widget_account(addon):
        return
    if section == 'history' and kind in ('movie', 'episode'):
        path, payload = 'sync/history/remove', {'ids': [int(ident)]}
    elif kind in ('movie', 'show') and section == 'favorites':
        path = 'sync/favorites/remove'
        payload = {kind + 's': [{'ids': {'trakt': int(ident)}}]}
    elif kind in ('movie', 'show') and section == 'list_items' and re.fullmatch(r'[A-Za-z0-9_-]+', list_id):
        path = f'users/me/lists/{list_id}/items/remove'
        payload = {kind + 's': [{'ids': {'trakt': int(ident)}}]}
    else:
        return
    _trakt_set_globals(addon=addon, session=session)
    url = 'https://api.trakt.tv/' + path
    try:
        response = safe_post(_session, url, headers=trakt_get_headers(addon=addon, write=True),
                             json=payload, timeout=10)
        if (response is not None and response.status_code == 401
                and trakt_refresh_token(addon=addon, session=_session)):
            response = safe_post(_session, url, headers=trakt_get_headers(addon=addon, write=True),
                                 json=payload, timeout=10)
        if response is None or response.status_code != 200:
            notify_error("Položku se nepodařilo odebrat", category="TRAKT")
            return
        if section == 'favorites':
            _invalidate_personal_list("TRAKT_FAVORITES")
        elif section == 'history':
            _invalidate_trakt_widgets(addon, kind, watched=True)
        else:
            _widget_cache(addon).invalidate(_widget_account(addon), 'catalog:list_items:')
        cache_manager.safe_refresh()
        notify_ok("Položka odebrána", category="TRAKT")
    except Exception as exc:
        log(f"TRAKT list removal failed: {exc}", xbmc.LOGWARNING)
        notify_error("Položku se nepodařilo odebrat", category="TRAKT")


def trakt_add_to_favorites(params, addon, handle, session=None):
    _trakt_set_globals(addon=addon, session=session)
    trakt_client_id = addon.getSetting("trakt_client_id").strip()
    access_token = addon.getSetting("trakt_access_token").strip()
    if not trakt_client_id or not access_token:
        return

    media_type = params.get("media_type", "movie")
    media_id = params.get("media_id")
    if not media_id:
        return

    url = "https://api.trakt.tv/sync/favorites"
    data = {f"{media_type}s": [{"ids": {"trakt": int(media_id)}}]}
    try:
        response = safe_post(_session, url, headers=trakt_get_headers(addon=addon, write=True), json=data, timeout=10)
        if response is not None and response.status_code == 401:
            if trakt_refresh_token(addon=addon, session=_session):
                response = safe_post(_session, url, headers=trakt_get_headers(addon=addon, write=True), json=data, timeout=10)
        if response is not None and response.status_code == 201:
            _invalidate_personal_list("TRAKT_FAVORITES")
            notify_ok("ACTION Přidáno do Oblíbených", category="TRAKT", time=3000)
    except Exception:
        pass


def play_trailer(params):
    tmdb_id = params.get('tmdb_id')
    media_type = params.get('media_type', 'movie')
    try:
        from resources.lib.utils import play_trailer_from_tmdb_id
        return play_trailer_from_tmdb_id(tmdb_id, media_type)
    except Exception:
        return None
