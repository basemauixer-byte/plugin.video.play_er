# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: tmdb_account.py
# Author: Mau!X ER
# Created on: 20.11.2025
# Last edit on: 21.03.2026
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
##############################################################################

import os
import json
import hashlib
import requests
import threading

import xbmc
import xbmcgui
import xbmcvfs

# --- AUTO-INJECTED KODI 22 VFS PATCH ---
class SafeVFSFile:
    def __init__(self, *args, **kwargs):
        import xbmcvfs
        self.file_obj = xbmcvfs.File(*args, **kwargs)
    def __enter__(self):
        return self.file_obj
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.file_obj.close()
        return False
# ---------------------------------------

import xbmcaddon


from resources.lib.data_paths import data_path
from resources.lib.utils_logging import log
from resources.lib import cache_manager
from .telegram import TelegramManager


from resources.lib.utils_notification import (
    notify_error,
    notify_info,
    notify_ok
)

from resources.lib.utils_settings import (
    get_setting_int_with_bounds,
    get_setting_bool,
    get_setting_int,
    get_setting_str,
    get_tmdb_language
)

from resources.lib.utils_theme import (
    Colors,
    Icons
)

from resources.lib.utils import (
    safe_post,
    safe_get
)






TMDB_LOCK = threading.Lock()
ADDON = xbmcaddon.Addon()
API_KEY = ADDON.getSetting("api_key")
LANGUAGE = get_tmdb_language(ADDON)
BASE_URL = "https://api.themoviedb.org/3"
SESSION = requests.Session()




def _tmdb_set_globals(addon=None, session=None):
    global ADDON, API_KEY, LANGUAGE, SESSION
    with TMDB_LOCK:
        if addon is not None:
            ADDON = addon
            try:
                API_KEY = ADDON.getSetting("api_key")
                LANGUAGE = get_tmdb_language(ADDON)
            except Exception:
                pass
        if session is not None:
            SESSION = session
        else:
            if SESSION is None:
                SESSION = requests.Session()




def save_account_data(data):
    path = data_path('TMDB_ACCOUNT.JSON')
    try:
        with SafeVFSFile(path, "w") as f:
            f.write(json.dumps(data, ensure_ascii=False, indent=2))
        log(f"TMDB - Data účtu uložena  :  [  {path}  ]", level=xbmc.LOGINFO)
    except Exception as e:
        log(f"TMDB - CHYBA při ukládání dat účtu : {e}", level=xbmc.LOGERROR)


def load_account_data():
    path = data_path('TMDB_ACCOUNT.JSON')
    if not xbmcvfs.exists(path):
        return {}
    try:
        with SafeVFSFile(path, "r") as f:
            content = f.read()
        return json.loads(content) if content else {}
    except Exception as e:
        log(f"TMDB - CHYBA při načítání dat (reset) : {e}", level=xbmc.LOGERROR)
        return {}


def tmdb_start_auth_flow(addon, handle=None):
    try:
        res = safe_get(f"{BASE_URL}/authentication/token/new", params={"api_key": API_KEY}, timeout=10)
        if res is None:
            raise Exception("Network error")
        res.raise_for_status()
        token = res.json().get("request_token")

        auth_url = f"https://www.themoviedb.org/authenticate/{token}"
        telegram_sent = False
        if addon.getSettingBool("enable_telegram_notifications"):
            photo_path = os.path.join(addon.getAddonInfo('path'), 'resources', 'icons', 'TELE-ACC.webp')
            telegram = TelegramManager(addon, log)
            telegram.send_tmdb_auth_url(auth_url, photo_path)
            telegram_sent = True
        else:
            xbmc.log(f"TMDB AUTH-URL  :  [  {auth_url}  ]", xbmc.LOGINFO)
        
        telegram_info = "\n[COLOR orange][   ►  AUTH-URL BYLA ODESLÁNA NA TVŮJ TELEGRAM ! [/COLOR]" if telegram_sent else ""
        
        xbmcgui.Dialog().ok(
            f"[COLOR {Colors.ORANGE}]○  LOGIN  [ FUCKING ]  ACCOUNT  ○[/COLOR]",
            f"[COLOR orange][   ►  OTEVŘI ODKAZ V PROHLÍŽEČI A POTVRĎ PŘÍSTUP ! [/COLOR]\n{auth_url}{telegram_info}",
        )
        if not xbmcgui.Dialog().yesno("TMDB PŘIHLAŠOVÁNÍ", "POTVRDIL JSI PŘÍSTUP NA WEBU?"):
            return

        session_res = safe_post(f"{BASE_URL}/authentication/session/new", params={"api_key": API_KEY}, json={"request_token": token}, timeout=10)
        session_res.raise_for_status()
        session_id = session_res.json().get("session_id")

        acc_res = safe_get(f"{BASE_URL}/account", params={"api_key": API_KEY, "session_id": session_id}, timeout=10)
        acc_res.raise_for_status()

        account_data = acc_res.json()
        account_data["session_id"] = session_id
        save_account_data(account_data)

        notify_ok(f"AUTH Přihlášen jako {account_data.get('username')}", category="TMDB", time=5000)
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass
    except Exception as e:

        notify_error(f"AUTH ERROR {e}", category="TMDB")


def _account_cache_key(account, key):
    """Do not share private responses between sessions or Kodi runs."""
    session_id = account.get("session_id")
    if not session_id:
        return None
    session_hash = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()
    epoch = cache_manager.personal_cache_epoch("TMDB_ACCOUNT")
    return f"{key}_{account.get('id')}_{session_hash}_{epoch}"


def _refresh_account_cache():
    cache_manager._invalidate_personal_epochs(("TMDB_ACCOUNT",))
    try:
        cache_manager.cache_clear("TMDB_ACCOUNT", notify_success=False)
    except Exception as exc:
        log(f"TMDB - Account cache cleanup failed: {exc}", xbmc.LOGWARNING)
    try:
        cache_manager.safe_refresh()
    except Exception as exc:
        log(f"TMDB - Account refresh failed: {exc}", xbmc.LOGWARNING)


def _make_tmdb_request(endpoint_template, media_type=None, page=1, method="GET", payload=None, *, widget=False):
    data = load_account_data()
    session_id = data.get("session_id")
    if not session_id:
        if not widget:
            notify_error("AUTH Nejsi přihlášen", category="TMDB")
        return None
    account_id = data.get("id")

    endpoint_part = endpoint_template.format(media_endpoint=media_type or "na")
    language = get_tmdb_language(ADDON)
    key = f"tmdb_account_{language}_{endpoint_part}_page_{page}"
    cache_key = _account_cache_key(data, key)

    if method == "GET" and not widget:
        w_data = cache_manager.window_cache_get(cache_key)
        if w_data:
            return w_data

    if method == "GET" and not widget:
        cached_data = cache_manager.cache_get("TMDB_ACCOUNT", cache_key)
        if cached_data is not None:
            cache_manager.window_cache_set(cache_key, cached_data)
            return cached_data

    if media_type:
        media_endpoint = "movies" if media_type == "movie" else "tv"
        url = f"{BASE_URL}/account/{account_id}/{endpoint_template.format(media_endpoint=media_endpoint)}"
    else:
        url = f"{BASE_URL}/account/{account_id}/{endpoint_template}"

    params = {
        "api_key": API_KEY,
        "session_id": session_id,
        "language": language,
    }
    if method == "GET":
        params["page"] = page
        params["sort_by"] = "created_at.desc"

    def request():
        try:
            if method == "GET":
                res = safe_get(SESSION, url, params=params, timeout=6 if widget else 15,
                               **({'retry': 0} if widget else {}))
            elif method == "POST":
                res = safe_post(SESSION, url, params=params, json=payload, timeout=15)
            else:
                return None
            if res is None:
                return None
            res.raise_for_status()
            response_data = res.json()
            if not isinstance(response_data, dict) or response_data.get('success') is False:
                return None
            if method == "GET" and not widget:
                cache_manager.cache_set("TMDB_ACCOUNT", cache_key, response_data)
                cache_manager.window_cache_set(cache_key, response_data)
            return response_data
        except Exception:
            log(f"TMDB ACCOUNT - API ERROR {url}", level=xbmc.LOGERROR)
            return None

    if widget and method == "GET":
        from resources.lib.catalog_widgets import snapshot
        result = snapshot(ADDON, ('tmdb-account', cache_key), 90, request, stale_for=900)
        return result if cache_key == _account_cache_key(load_account_data(), key) else None
    return request()


def tmdb_get_watchlist(media_type="movie", page=1, *, widget=False):
    return _make_tmdb_request("watchlist/{media_endpoint}", media_type, page, widget=widget)

def tmdb_get_rated(media_type="movie", page=1, *, widget=False):
    return _make_tmdb_request("rated/{media_endpoint}", media_type, page, widget=widget)

def tmdb_get_favorites(media_type="movie", page=1, *, widget=False):
    return _make_tmdb_request("favorite/{media_endpoint}", media_type, page, widget=widget)


def tmdb_get_recommendations(media_type="movie", page=1):
    data = load_account_data()
    session_id = data.get("session_id")
    if not session_id:
        return None

    rated_endpoint = "rated/{media_endpoint}".format(media_endpoint="movies" if media_type == "movie" else "tv")
    rated_items_data = _make_tmdb_request(rated_endpoint, media_type, 1)

    if not rated_items_data or not rated_items_data.get("results"):
        return None

    top_rated_item = rated_items_data["results"][0]
    item_id = top_rated_item.get("id")
    if not item_id:
        return None

    language = get_tmdb_language(ADDON)
    cache_key = f"tmdb_recs_for_{language}_{media_type}_{item_id}_page_{page}"

    w_data = cache_manager.window_cache_get(cache_key)
    if w_data:
        return w_data

    cached_data = cache_manager.cache_get("TMDB", cache_key)
    if cached_data is not None:
        cache_manager.window_cache_set(cache_key, cached_data)
        return cached_data

    url = f"{BASE_URL}/{media_type}/{item_id}/recommendations"
    params = {
        "api_key": API_KEY,
        "language": language,
        "page": page,
    }
    try:
        res = safe_get(SESSION, url, params=params, timeout=10)
        if res:
            recs_data = res.json()
            cache_manager.cache_set("TMDB", cache_key, recs_data)
            cache_manager.window_cache_set(cache_key, recs_data)
            return recs_data
        return None
    except Exception:
        return None


def tmdb_get_user_lists(page=1):
    return _make_tmdb_request("lists", media_type=None, page=page)


def tmdb_get_user_list_items(list_id, page=1):
    account = load_account_data()
    if not account.get("session_id"):
        return None
    language = get_tmdb_language(ADDON)
    cache_key = _account_cache_key(account, f"tmdb_list_{language}_{list_id}_page_{page}")

    w_data = cache_manager.window_cache_get(cache_key)
    if w_data:
        return w_data

    cached = cache_manager.cache_get("TMDB_ACCOUNT", cache_key)
    if cached:
        cache_manager.window_cache_set(cache_key, cached)
        return cached

    url = f"{BASE_URL}/list/{list_id}"
    params = {"api_key": API_KEY, "language": language, "page": page}
    res = safe_get(SESSION, url, params=params, timeout=15)
    if res:
        data = res.json()
        cache_manager.cache_set("TMDB_ACCOUNT", cache_key, data)
        cache_manager.window_cache_set(cache_key, data)
        return data
    return None


def tmdb_remove_user_list_movie(list_id, tmdb_id):
    from resources.lib.list_context import positive_id

    list_id, tmdb_id = positive_id(list_id), positive_id(tmdb_id)
    session_id = load_account_data().get('session_id')
    if not list_id or not tmdb_id or not session_id:
        return
    try:
        response = safe_post(SESSION, f'{BASE_URL}/list/{list_id}/remove_item',
                             params={'api_key': API_KEY, 'session_id': session_id},
                             json={'media_id': int(tmdb_id)}, timeout=10)
        if response is not None and response.status_code == 200:
            result = response.json()
            if result.get('success') or result.get('status_code') in (1, 13):
                _refresh_account_cache()
                notify_ok("Položka odebrána", category="TMDB")
                return
    except (TypeError, ValueError, AttributeError):
        pass
    notify_error("Položku se nepodařilo odebrat", category="TMDB")


def _toggle_tmdb_list(list_name, tmdb_id, media_type, add=True):
    data = load_account_data()
    session_id = data.get("session_id")
    if not session_id:

        notify_error(f"AUTH Nejsi přihlášen", category="TMDB")
        return
    account_id = data.get("id")
    payload = {"media_type": media_type, "media_id": int(tmdb_id), list_name: add}
    url = f"{BASE_URL}/account/{account_id}/{list_name}"
    params = {"api_key": API_KEY, "session_id": session_id}
    try:
        res = safe_post(SESSION, url, params=params, json=payload, timeout=15)
        res.raise_for_status()
        resp_data = res.json()
        if resp_data.get("success") or resp_data.get("status_code") in [1, 12, 13]:
            _refresh_account_cache()
            list_cz = "WATCHLISTU" if list_name == "watchlist" else "OBLÍBENÝCH"
            action_cz = "PŘIDÁNO DO" if add else "ODEBRÁNO Z"

            notify_ok(f"ACTION {action_cz} {list_cz}", category="TMDB", time=3000)
        else:
            raise ValueError("API Fail")
    except Exception as e:
        log(f"TMDB TOGGLE ERROR: {e}", xbmc.LOGERROR)

        notify_error(f"ERROR Chyba při změně seznamu", category="TMDB")


def tmdb_toggle_watchlist(tmdb_id, media_type="movie", add=True):
    _toggle_tmdb_list("watchlist", tmdb_id, media_type, add)

def tmdb_toggle_favorite(tmdb_id, media_type="movie", add=True):
    _toggle_tmdb_list("favorite", tmdb_id, media_type, add)


def tmdb_remove_rating(tmdb_id, media_type="movie"):
    data = load_account_data()
    session_id = data.get("session_id")
    if not session_id:
        return
    url = f"{BASE_URL}/{media_type}/{tmdb_id}/rating"
    params = {"api_key": API_KEY, "session_id": session_id}
    try:
        res = SESSION.delete(url, params=params, timeout=15)
        if res.status_code in [200, 13]:
            _refresh_account_cache()
            notify_ok(f"RATE HODNOCENÍ ODSTRANĚNO", category="TMDB", time=3000)
    except Exception:
        pass


def tmdb_rate_prompt_and_send(tmdb_id, media_type="movie", handle=None):
    kb = xbmc.Keyboard("", "ZADEJ HODNOCENÍ (0.5 - 10)")
    kb.doModal()
    if not kb.isConfirmed():
        return
    try:
        val = float(kb.getText().strip())
        if not (0.5 <= val <= 10):
            raise ValueError

        data = load_account_data()
        sid = data.get("session_id")
        if not sid:

            notify_error(f"AUTH Nejsi přihlášen", category="ACCOUNT")
            return

        url = f"{BASE_URL}/{media_type}/{tmdb_id}/rating"
        params = {"api_key": API_KEY, "session_id": sid}
        res = safe_post(SESSION, url, params=params, json={"value": val}, timeout=15)

        if res.status_code in [200, 201]:
            _refresh_account_cache()
            notify_ok(f"RATE HODNOCENO {val}", category="TMDB", time=3000)
        else:

            notify_error(f"RATE ERROR Chyba hodnocení", category="TMDB")
    except Exception:

        notify_error(f"INPUT Neplatná hodnota (0.5 - 10)", category="SYSTEM")