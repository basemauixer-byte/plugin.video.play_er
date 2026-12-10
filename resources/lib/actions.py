# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: actions.py
# Author: Mau!X ER
# Created on: 20.11.2025
# Last edit on: 21.03.2026
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
#  ---------------------------------------------------------------------------
#  --- CENTRALIZED CONTEXT MENU   [ LINE  150 ] ------------------------------
#
##############################################################################

from resources.lib.sf_context_style import items as _sf_cm_items, labels as _sf_cm_labels, label as _sf_cm_label


import re
import json
import random
import traceback
import hashlib

import xbmc
import xbmcvfs


from resources.lib.utils_files import SafeVFSFile


import xbmcgui
import xbmcplugin


from typing import Dict, List, Optional, Any, Tuple


from concurrent.futures import (
    ThreadPoolExecutor,
    as_completed
)

from urllib.parse import (
    parse_qsl,
    urlencode,
    urlparse,
    quote
)


from resources.lib import trakt
from resources.lib import cache_manager
from resources.lib.list_context import watch_actions
from resources.lib.utils_logging import log
from resources.lib.stream_state import get_streams, attach_subtitles, publish_active_streams
from resources.lib.source_order import order_sources
from resources.lib.preemptive_scope import source_scope
from resources.lib.search_results import SearchResults
from resources.lib.ui_builder import set_view_mode
from resources.lib.utils_settings import get_setting_bool, get_setting_int_with_bounds


from resources.lib.utils_notification import (
    notify_error,
    notify_info,
    notify_ok
)

from resources.lib.utils_filter import (
    clean_title_for_tmdb,
    clean_display_title,
    encode,
    FilterUtils
)

from resources.lib.utils_theme import (
    Colors,
    Icons
)

from resources.lib.utils import (
    convert_size_to_bytes,
    get_meta_from_cache,
    store_meta_in_cache,
    get_threadpool,
    convert_size,
    safe_get,
    safe_post,
    get_url
)





def register_play_mail_account(plugin_instance):
    from resources.lib.play_mail import PlayMail

    email, password = PlayMail(plugin_instance.addon).register_account()
    if not email or not password:
        return False
    provider = plugin_instance.provider_manager.get_provider("prehraj.to")
    if not provider:
        notify_error("PREHRAJ.TO Provider není dostupný", category="ACCOUNT")
        return False
    provider.replace_account_credentials(email, password)
    return True


def find_similar(params, plugin_instance):
    from resources.lib.recommendations import catalog_type

    tmdb_id = params.get("tmdb_id")
    if not tmdb_id:
        notify_info("INFO Chybí TMDB ID titulu", category="TMDB")
        return
    url = get_url(action="show_similar_results", tmdb_id=tmdb_id,
                  media_type=catalog_type(params.get("media_type")), title=params.get("title", ""))
    xbmc.executebuiltin(f"Container.Update({url})")


def show_similar_results(params, plugin_instance):
    from resources.lib.recommendations import catalog_type, similar_items

    media_type = catalog_type(params.get("media_type"))
    tmdb_id = params.get("tmdb_id")
    items = similar_items(plugin_instance.tmdb_client, plugin_instance.addon, tmdb_id, media_type) if tmdb_id else []
    plugin_instance.tmdb_client.list_items(
        {"results": items, "total_pages": 1}, media_type, 1, "show_similar_results"
    )


def _get_community_share_context(addon_inst, title, tmdb_id, media_type, year, poster, plot, show_title=''):

    """
    HELPER :: SHARING
    -- Vytvoří kontextové menu pro sdílení přes komunitní server
    """

    if not addon_inst.getSettingBool('enable_community_sharing'):
        return None

    import base64
    from resources.lib.utils import get_url
    from resources.lib.utils_theme import Colors

    payload = {
        'title': title,
        'tv_show_title': show_title,
        'tmdb_id': tmdb_id,
        'media_type': media_type,
        'year': year,
        'poster': poster,
        'plot': plot
    }

    try:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        b64 = base64.urlsafe_b64encode(raw).decode('utf-8')

        url_share = get_url(action='share_menu', payload=b64)



        # --- FIX : ERROR NO URL
        #
        return (f"[COLOR {Colors.ORANGE}]► SDÍLET OSTATNÍM[/COLOR]", f"RunPlugin({url_share})")


        # --- ARCTIC FUSE 3
        #
        # return (f"[COLOR {Colors.ORANGE}]► SDÍLET OSTATNÍM[/COLOR]", f"RunPlugin({share_url})")


        # --- ESTUARY
        #
        # return (f"[COLOR {Colors.ORANGE}]► SDÍLET  OSTATNÍM ◄[/COLOR]", f"RunPlugin({url_share})")


    except Exception as e:
        log(f"SHARE CONTEXT - Chyba při generování: {e}", xbmc.LOGWARNING)
        notify_error("ERROR SHARE CONTEXT - CHYBA PŘI GENEROVÁNÍ", category="SHARING")
        return None





    # ================================================================================== #
    # ---------------------------------------------------------------------------------- #
    # ---                 CENTRÁLNÍ DEFINICE  ::  KONTEXTOVÝCH MENU                  --- #
    # ---------------------------------------------------------------------------------- #
    # ================================================================================== #



def _get_context_menu(menu_type, **kwargs):

    """
    CONTEXT :: CENTRALIZED MENU
    -- Snadno editovatelná sekce pro správu a řazení kontextového menu
    """

    ctx =[]
    props = kwargs.get('props', {})
    continue_meta = kwargs.get('continue_meta', props)
    title = kwargs.get('title') or props.get('title', '')
    tmdb_id = kwargs.get('tmdb_id') or props.get('tmdb_id') or ''
    media_type = kwargs.get('media_type') or props.get('media_type', 'movie')
    year = kwargs.get('year') or props.get('year', '')
    poster = kwargs.get('poster') or props.get('poster', '')
    plot = kwargs.get('plot') or props.get('plot', '')
    query = kwargs.get('query', '')
    context_type = kwargs.get('context_type', 'general')
    addon_inst = kwargs.get('addon')
    video_link = kwargs.get('video_link', '')
    season = kwargs.get('season', '')
    episode = kwargs.get('episode', '')
    show_title = kwargs.get('show_title', '')
    history_source = ({'history_source': '1', 'history_source_link': video_link,
                       'history_source_provider': kwargs.get('history_provider', '')}
                      if menu_type in ('playback_history_movie', 'playback_show_episodes') and not tmdb_id and video_link else {})



    # ================================================================================== #
    # ---  CENTRÁLNÍ SLOVNÍK VŠECH POLOŽEK   ( Pro snadnou úpravu názvů a akcí )     --- #
    # ================================================================================== #



# --- ARCTIC FUSE 3
#
#
#     ITEMS = {
#         'watch_later': (f"[COLOR {Colors.ORANGE}]► SLEDOVAT POZDĚJI ◄[/COLOR]", f"RunPlugin({get_url(action='add_to_watch_later', meta=json.dumps(props))})"),
#         'find_similar': (f"[COLOR {Colors.YELLOW}]► HLEDAT  PODOBNÉ ◄[/COLOR]", f"RunPlugin({get_url(action='find_similar', tmdb_id=tmdb_id, media_type=media_type, title=title)})"),
#         'ai_similar': (f"[COLOR {Colors.ORCHID}]► AI - PODOBNOST ◄[/COLOR]", f"Container.Update({get_url(action='ai_similar', title=title, year=year, media_type=media_type)})"),
#         'ai_trivia': (f"[COLOR {Colors.ORCHID}]► AI - ZAJÍMAVOST ◄[/COLOR]", f"RunPlugin({get_url(action='gemini_trivia', title=title, year=year, media_type=media_type)})"),
#         'play_trailer': (f"[COLOR {Colors.ORANGE}]► PŘEHRÁT TRAILERY ◄[/COLOR]", f"RunPlugin({get_url(action='play_trailer', tmdb_id=tmdb_id, media_type=media_type)})"),
#         'share': _get_community_share_context(addon_inst, title, tmdb_id, media_type, year, poster, plot) if addon_inst else None,
#         'library': (f"[COLOR {Colors.ORANGE}]► OSOBNÍ KNIHOVNA ◄[/COLOR]", f"RunPlugin({get_url(action='library', tmdb_id=tmdb_id, media_type=media_type, title=title, year=year)})"),
#
#         'player_menu': (f"[B][COLOR {Colors.LIMEGREEN}] [  ○  PLAY.ER  MENU  ○  ][/COLOR][/B]", f"RunPlugin({get_url(action='show_player_menu', tmdb_id=tmdb_id, media_type=media_type, title=title, props=json.dumps(props))})"),
#         'player_menu_provider': (f"[B][COLOR {Colors.LIMEGREEN}][  ○  PLAY.ER  MENU  ○  ] [/COLOR][/B]", f"RunPlugin({get_url(action='show_player_menu', title=title, provider=kwargs.get('provider'), link=video_link)})"),
#         'player_menu_playback': (f"[B][COLOR {Colors.LIMEGREEN}] [  ○  PLAY.ER  MENU  ○  ] [/COLOR][/B]", f"RunPlugin({get_url(action='show_player_menu', title=title, provider='playback_history', link='')})"),
#
#         'tmdb_watchlist': (f"[COLOR {Colors.ORANGE}]► PŘIDAT DO WATCHLISTU ◄[/COLOR]", f"RunPlugin({get_url(action='tmdb_add_watchlist', tmdb_id=tmdb_id, media_type=media_type)})"),
#         'tmdb_favorites': (f"[COLOR {Colors.ORANGE}]► PŘIDAT DO OBLÍBENÝCH ◄[/COLOR]", f"RunPlugin({get_url(action='tmdb_add_favorite', tmdb_id=tmdb_id, media_type=media_type)})"),
#         'tmdb_rating': (f"[COLOR {Colors.ORANGE}]► PŘIDAT SVÉ HODNOCENÍ ◄[/COLOR]", f"RunPlugin({get_url(action='tmdb_rate', tmdb_id=tmdb_id, media_type=media_type)})"),
#         'trakt_watchlist': (f"[COLOR {Colors.ORANGE}]► PŘIDAT DO TRAKTLIST ◄[/COLOR]", f"RunPlugin({get_url(action='trakt_add_to_watchlist_tmdb', media_type='show' if media_type == 'tv' else 'movie', tmdb_id=tmdb_id)})"),
#
#         'search_title': (f"[COLOR {Colors.ORANGE}]► VYHLEDAT TITUL ◄[/COLOR]", f"RunPlugin({get_url(action='search_title', name=title)})"),
#         'refresh_cache': (f"[COLOR {Colors.LIMEGREEN}][ RE-FRESH ][/COLOR]", f"RunPlugin({get_url(action='clear_csfd_cache')})"),
#         'refresh_cache_mw': (f"[COLOR {Colors.LIMEGREEN}][ RE-FRESH ][/COLOR]", f"RunPlugin({get_url(action='clear_most_watched_cache')})"),
#
#         'download_file': (f"[COLOR {Colors.ORANGE}]► STÁHNOUT SOUBOR ◄[/COLOR]", f"RunPlugin({get_url(action='download', url=video_link)})"),
#         'open_seasons': (f"[COLOR {Colors.ORANGE}]► OTEVŘÍT SEZÓNY ◄[/COLOR]", f"RunPlugin({get_url(action='search_tmdb_from_history', show_title=title, tmdb_id=tmdb_id)})"),
#         'next_episodes': (f"[COLOR {Colors.ORANGE}]► DALŠÍ EPIZODY ◄[/COLOR]", f"RunPlugin({get_url(action='continue_watching_main', meta=json.dumps(props))})"),
#
#         'remove_playback_item_show': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}] ◄[/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='show', show_title=title)})"),
#         'remove_playback_item_movie': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}] ◄[/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='movie', movie_title=title)})"),
#         'remove_playback_item_episode': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}] ◄[/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='episode', show_title=show_title, season=str(season), episode=str(episode))})"),
#         'remove_playback_item_share': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}] ◄[/COLOR]", f"RunPlugin({get_url(action='remove_community_share', title=title)})"),
#
#         'settings': (f"[B][COLOR {Colors.LIMEGREEN}][  ○  NASTAVENÍ  ○  ] [/COLOR][/B]", "Addon.OpenSettings(plugin.video.play_er)")
#     }
#
#     if context_type == 'watch_later': ITEMS['watch_later'] = (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT Z WATCH LATER[/COLOR][COLOR {Colors.ORANGE}] ◄[/COLOR]", f"RunPlugin({get_url(action='remove_from_watch_later', tmdb_id=tmdb_id, media_type=media_type)})")
#
#
#
# --- ARCTIC FUSE 3



    ITEMS = {
        'find_similar': (f"[COLOR {Colors.YELLOW}]► HLEDAT PODOBNÉ[/COLOR]", f"RunPlugin({get_url(action='find_similar', tmdb_id=tmdb_id, media_type=media_type, title=title)})"),
        'ai_similar': (f"[COLOR {Colors.ORCHID}]► AI - PODOBNOST[/COLOR]", f"Container.Update({get_url(action='ai_similar', title=title, year=year, media_type=media_type)})"),
        'ai_trivia': (f"[COLOR {Colors.ORCHID}]► AI - ZAJÍMAVOST[/COLOR]", f"RunPlugin({get_url(action='gemini_trivia', title=title, year=year, media_type=media_type)})"),
        'play_trailer': (f"[COLOR {Colors.ORANGE}]► PŘEHRÁT TRAILER[/COLOR]", f"RunPlugin({get_url(action='play_trailer', tmdb_id=tmdb_id, media_type=media_type)})"),
        'share': _get_community_share_context(addon_inst, title, tmdb_id, media_type, year, poster, plot, show_title=show_title or props.get('tv_show_title', '')) if addon_inst else None,
        'library': (f"[COLOR {Colors.ORANGE}]► OSOBNÍ KNIHOVNA[/COLOR]", f"RunPlugin({get_url(action='library', tmdb_id=tmdb_id, media_type=media_type, title=title, year=year)})"),

        'player_menu': (f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(action='show_player_menu', tmdb_id=tmdb_id, media_type=media_type, title=title, props=json.dumps(props))})"),
        'player_menu_provider': (f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(action='show_player_menu', title=title, provider=kwargs.get('provider'), link=video_link)})"),
        'player_menu_playback': (f"[COLOR {Colors.LIMEGREEN}]○  PLAY.ER  MENU  ○[/COLOR]", f"RunPlugin({get_url(action='show_player_menu', title=title, provider='playback_history', link='')})"),

        'tmdb_favorites': (f"[COLOR {Colors.ORANGE}]► PŘIDAT OBLÍBENÉ[/COLOR]", f"RunPlugin({get_url(action='tmdb_add_favorite', tmdb_id=tmdb_id, media_type=media_type)})"),
        'tmdb_rating': (f"[COLOR {Colors.ORANGE}]► PŘIDAT HODNOCENÍ[/COLOR]", f"RunPlugin({get_url(action='tmdb_rate', tmdb_id=tmdb_id, media_type=media_type)})"),

        'search_title': (f"[COLOR {Colors.ORANGE}]► VYHLEDAT TITUL[/COLOR]", f"RunPlugin({get_url(action='search_title', name=title)})"),
        'refresh_cache': (f"[COLOR {Colors.LIMEGREEN}][ RE-FRESH ADDON ][/COLOR]", f"RunPlugin({get_url(action='clear_csfd_cache')})"),
        'refresh_sharing': (f"[COLOR {Colors.LIMEGREEN}][ OBNOVIT SDÍLENÍ ][/COLOR]", 'Container.Refresh'),
        'refresh_cache_mw': (f"[COLOR {Colors.LIMEGREEN}][ RE-FRESH ADDON ][/COLOR]", f"RunPlugin({get_url(action='clear_most_watched_cache')})"),

        'download_file': (f"[COLOR {Colors.ORANGE}]► STÁHNOUT SOUBOR[/COLOR]", f"RunPlugin({get_url(action='download', url=video_link)})"),
        'open_seasons': (f"[COLOR {Colors.ORANGE}]► OTEVŘÍT SEZÓNY[/COLOR]", f"RunPlugin({get_url(action='search_tmdb_from_history', show_title=title, tmdb_id=tmdb_id)})"),
        'next_episodes': (f"[COLOR {Colors.ORANGE}]► DALŠÍ EPIZODY[/COLOR]", f"RunPlugin({get_url(action='continue_watching_main', meta=json.dumps(continue_meta))})"),

        'remove_playback_item_show': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}][/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='show', tmdb_id=tmdb_id, history_no_id='' if tmdb_id else '1', show_title=kwargs.get('history_title', title))})"),
        'remove_playback_item_movie': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}][/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='movie', tmdb_id=tmdb_id, history_no_id='' if tmdb_id else '1', movie_title=kwargs.get('history_title', title), **history_source)})"),
        'remove_playback_item_episode': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}][/COLOR]", f"RunPlugin({get_url(action='remove_playback_item', type='episode', tmdb_id=tmdb_id, history_no_id='' if tmdb_id else '1', show_title=show_title, season=str(season), episode=str(episode), **history_source)})"),
        'remove_playback_item_share': (f"[COLOR {Colors.ORANGE}]► [/COLOR][COLOR {Colors.RED}]ODEBRAT POLOŽKU[/COLOR][COLOR {Colors.ORANGE}][/COLOR]", f"RunPlugin({get_url(action='remove_community_share', share_key=kwargs.get('share_key', ''))})"),

        'settings': (f"[COLOR {Colors.LIMEGREEN}][ MENU NASTAVENÍ ][/COLOR]", "Addon.OpenSettings(plugin.video.play_er)")
    }





    # ================================================================================== #
    # ---  DEFINICE ROZLOŽENÍ  ( Podle seznamu přikázaného uživatelem )              --- #
    # ================================================================================== #



    ITEMS.update(watch_actions(dict(props, title=title, year=year), tmdb_id, media_type, context_type))

    LAYOUTS = {
        'search_results':['watch_later', 'trakt_watchlist', 'player_menu', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'share', 'library', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'search_title', 'refresh_cache', 'settings'],
        'stremio_items':['watch_later', 'trakt_watchlist', 'player_menu', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'library', 'share', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'search_title', 'refresh_cache', 'settings'],
        'most_watched':['watch_later', 'trakt_watchlist', 'tmdb_watchlist', 'search_title', 'refresh_cache_mw', 'download_file', 'player_menu_provider', 'settings'],
        'prehrajto_history':['watch_later', 'trakt_watchlist', 'tmdb_watchlist', 'search_title', 'refresh_cache_mw', 'download_file', 'player_menu_provider', 'settings'],
        'playback_history_show':['open_seasons', 'watch_later', 'trakt_watchlist', 'player_menu_playback', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'library', 'share', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'search_title', 'refresh_cache_mw', 'remove_playback_item_show', 'settings'],
        'playback_history_movie':['watch_later', 'trakt_watchlist', 'player_menu_playback', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'library', 'share', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'search_title', 'refresh_cache_mw', 'remove_playback_item_movie', 'settings'],
        'playback_show_episodes':['watch_later', 'next_episodes', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'library', 'share', 'player_menu_playback', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'trakt_watchlist', 'search_title', 'refresh_cache_mw', 'remove_playback_item_episode', 'settings'],
        'community_shares':['watch_later', 'trakt_watchlist', 'player_menu', 'find_similar', 'ai_similar', 'ai_trivia', 'play_trailer', 'library', 'share', 'tmdb_watchlist', 'tmdb_favorites', 'tmdb_rating', 'search_title', 'refresh_sharing', 'remove_playback_item_share', 'settings'],
    }



    LAYOUTS['source_results'] = [key if key != 'player_menu' else 'player_menu_provider'
                                 for key in LAYOUTS['search_results']]
    layout = LAYOUTS.get(menu_type,[])
    for key in layout:
        if key == 'search_title' and tmdb_id and menu_type in ('search_results', 'stremio_items'):
            continue  # Vyhledat titul se zobrazí jen tehdy, pokud je tmdb prázdné
        item = ITEMS.get(key)
        if item:
            ctx.append(item)

    return ctx



    # ================================================================================== #
    # ---------------------------------------------------------------------------------- #
    # ---                 CENTRÁLNÍ DEFINICE  ::  KONTEXTOVÝCH MENU                  --- #
    # ---------------------------------------------------------------------------------- #
    # ================================================================================== #




def _search_providers_parallel(query, providers, apply_filters=False, sort_priority="PREHRAJ.TO", unfiltered_results=None):

    """
    HELPER :: PARALLEL SEARCH
    -- Spustí vyhledávání u všech providerů paralelně.
    """

    results = SearchResults()
    if not providers: return results


    def _search_worker(provider):
        try:
            cookies = None
            if getattr(provider, 'search_handles_auth', False) is not True and hasattr(provider, 'get_premium_cookies'):
                cookies = provider.get_premium_cookies()

            # The source picker can offer locally hidden rows without repeating the provider query.

            capture_raw = unfiltered_results is not None
            res = provider.search_sources(query, cookies=cookies,
                                          apply_filters=False if capture_raw else apply_filters)
            complete = getattr(res, 'complete', True) is not False
            raw = [dict(r) for r in res] if capture_raw else []
            if capture_raw and apply_filters:
                res = provider.normalize_and_filter(res, apply_filters=True)
            p_name = provider.__class__.__name__.lower()
            provider_name = "webshare.cz" if "webshare" in p_name else "prehraj.to"
            for r in res:
                r["provider"] = provider_name
            for r in raw:
                r["provider"] = provider_name
            return res, raw, complete
        except Exception as e:
            log(f"SEARCH - Chyba providera {provider} : {e}", xbmc.LOGERROR)
            return [], [], False

    max_workers = get_threadpool(len(providers) + 1)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(_search_worker, p) for p in providers]
        for future in as_completed(futures):
            filtered, raw, complete = future.result()
            results.extend(filtered)
            results.complete = results.complete and complete
            if unfiltered_results is not None:
                unfiltered_results.extend(raw)


    try:
        results[:] = order_sources(results, sort_priority)
        if unfiltered_results is not None:
            unfiltered_results[:] = order_sources(unfiltered_results, sort_priority)
    except Exception: pass

    return results



def prehrajto_suggest(params, plugin_instance):

    """
    ACTION :: prehrajto_suggest
    - Jednoduchá akce dostupná přes plugin URL pro použití skinem.
    - Parametr `q` nebo `query` obsahuje frázi.
    """

    import os

    import xbmc
    import xbmcvfs
    import xbmcgui
    import xbmcplugin

    from resources.lib.utils_logging import log


    log(f"PREHRAJTO_SUGGEST - invoked with params: {params}", xbmc.LOGINFO)

    try:
        q = params.get('q') or params.get('query') or ''
        if not q:
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False)
            return

        providers = plugin_instance.provider_manager.get_providers_to_search()

        # --- Prefer prehrajto provider if available  ( support both keys )

        suggestions = []
        try:
            preh = plugin_instance.provider_manager.get_provider('prehraj.to') or plugin_instance.provider_manager.get_provider('prehrajto')
            if preh and hasattr(preh, 'suggest'):
                suggestions = preh.suggest(q)
            else:
                for p in providers:
                    try:
                        if hasattr(p, 'suggest'):
                            s = p.suggest(q)
                            if s:
                                suggestions.extend(s)
                    except Exception:
                        continue

            # --- Dedupe preserving order

            seen = set()
            out = []
            for s in suggestions:
                if s not in seen:
                    seen.add(s)
                    out.append(s)
            suggestions = out
        except Exception as e:
            log(f"PREHRAJTO_SUGGEST - Error collecting suggestions: {e}", xbmc.LOGWARNING)

        if not suggestions:
            log(f"PREHRAJTO_SUGGEST - no suggestions for query: {q}", xbmc.LOGINFO)
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False)
            return

        addon_dir = xbmcvfs.translatePath(plugin_instance.addon.getAddonInfo('path'))
        icons_dir = os.path.join(addon_dir, 'resources', 'icons')
        poster_img = os.path.join(icons_dir, 'POSTER--PLAYER--MAIN.webp')
        clearlogo_img = os.path.join(icons_dir, 'CLEAR--PLAYER--PLAYER.webp')
        fanart_img = os.path.join(icons_dir, 'FANART--DEVELOPMENT.webp')


        # for i, phrase in enumerate(suggestions):
        #     label = phrase
        #     li = xbmcgui.ListItem(label=label)


        for i, phrase in enumerate(suggestions):
            label = phrase.upper()
            li = xbmcgui.ListItem(label=label)

            li.setProperty('IsPlayable', 'false')
            li.setArt({
                'poster': poster_img,
                'icon': os.path.join(icons_dir, 'FUSE--PREHRAJTO.webp'),
                'thumb': os.path.join(icons_dir, 'WIDE--PREHRAJTO.webp'),
                'fanart': fanart_img,
                'clearlogo': clearlogo_img
            })

            # --- Selecting suggestion triggers tmdbh_bridge text_search

            url = get_url(action='tmdbh_bridge', mode='text_search', q=phrase)
            xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, True)

        xbmcplugin.setContent(plugin_instance.handle, 'movies')
        try:
            from resources.lib.ui_builder import set_view_mode
            set_view_mode(plugin_instance.handle, plugin_instance.addon, 'movies', 'search_results')
        except Exception:
            pass

        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True)

    except Exception as e:
        log(f"PREHRAJTO_SUGGEST - Unexpected error: {e}", xbmc.LOGERROR)
        try:
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False)
        except Exception:
            pass



# ==========================   STREAM SELECTOR :: QUALITY SWITCH   ========================== #
# ------------------------------------------------------------------------------------------- #



def change_stream_quality(params, plugin_instance):

    """
    SEAMLESS SWITCH :: QUALITY
    -- Změní kvalitu videa během přehrávání bez ztráty pozice.
    -- (Plynulé přepínání bez rozbití inputstreamu)
    """


    import json

    import xbmc
    import xbmcgui

    from urllib.parse import quote
    from resources.lib.utils_notification import notify_info, notify_error



    if not xbmc.Player().isPlayingVideo():
        notify_info("INFO Není přehráváno žádné video", category="STREAM")
        return

    win = xbmcgui.Window(10000)
    player = xbmc.Player()
    playing_item = player.getPlayingItem()
    playing_file = player.getPlayingFile()
    available_links = get_streams(playing_item)
    if not available_links:
        notify_error("ERROR Dostupné kvality streamu nejsou známy", category="STREAM")
        return

    if len(available_links) <= 1:
        notify_info("INFO K dispozici je pouze jeden stream", category="STREAM")
        return

    options = list(available_links.keys())
    urls = list(available_links.values())

    from resources.lib.utils import pop_dialog_select

    choice = pop_dialog_select(f"[COLOR {Colors.ORANGE}] ○  VÝBĚR KVALITY STREAMU  ○ [/COLOR]", options)

    if choice == -1:
        return

    try:
        if not player.isPlayingVideo() or player.getPlayingFile() != playing_file:
            return
    except RuntimeError:
        return

    selected_url = urls[choice]
    meta_json = win.getProperty("play_er.current_meta")

    player = xbmc.Player()
    current_time = player.getTime()

    # --- Rekonstrukce čisté URL s hlavičkami pro Kodi

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"
    referer = "https://prehraj.to/"
    accept = "video/mp4,video/*,*/*"
    clean_url = selected_url.split('|')[0]
    final_url = "{0}|User-Agent={1}&Referer={2}&Accept={3}".format(clean_url, quote(ua), quote(referer), quote(accept))

    li = xbmcgui.ListItem(path=final_url)
    li.setContentLookup(False)

    if meta_json:
        try:
            meta = json.loads(meta_json)
            plugin_instance.tmdb_client.fill_list_item(li, meta, meta.get('media_type', 'movie'))

            # --- Obnovíme uložené čisté titulky ze speciální složky

            attach_subtitles(li, playing_item)
        except: pass

    # --- Continuity logika - zastavíme video a nepozorovaně načteme to samé jinde

    for key in ('play_er.link', 'play_er.provider', 'play_er.view_video_id', 'play_er.view_binding',
                'play_er.meta_id', 'play_er.media_type', 'play_er.source_list', 'play_er.trakt_id'):
        li.setProperty(key, playing_item.getProperty(key))
    win.setProperty("play_er.seamless_switching", "true")
    player.stop()
    xbmc.sleep(500) # Ochrana proti zablokování threadů přehrávače

    player.play(final_url, listitem=li)

    # --- Počkáme na probuzení přehrávače a aplikujeme časový posun

    for _ in range(50):
        if player.isPlayingVideo():
            player.seekTime(current_time)
            break
        xbmc.sleep(100)



def _episode_source_identity(meta):
    if meta.get('media_type') != 'episode':
        return None
    from resources.lib.utils_tmdbhelper import normalise_episode_numbers, normalise_tmdb_id

    try:
        tmdb_id = normalise_tmdb_id(meta.get('tmdb_id'))
        season, episode = normalise_episode_numbers(meta.get('season'), meta.get('episode'))
        return tmdb_id, int(season), int(episode)
    except ValueError:
        return None


def _episode_playback_metadata(client, tmdb_id, season, episode, *, show_details=None, catalog_meta=None):
    if show_details is None:
        show_details = client.get_full_details('tv', tmdb_id)
    if not show_details:
        raise ValueError(f"Nelze načíst detaily seriálu: {tmdb_id}")
    episode_details = client._fetch(f"tv/{tmdb_id}/season/{season}/episode/{episode}",
                                    params={"append_to_response": "credits"})
    if (not episode_details or "status_code" in episode_details
            or episode_details.get("success") is False):
        raise ValueError(f"Nelze načíst detaily epizody: S{season:02d}E{episode:02d}")

    show = client._build_metadata_props(show_details, 'tv')
    props = client._build_metadata_props(episode_details, 'episode')
    for fallback in (catalog_meta or {}, show):
        for key, value in fallback.items():
            if not props.get(key) and value:
                props[key] = value

    props.update(media_type='episode', tmdb_id=tmdb_id, season=season, episode=episode,
                 title=episode_details.get('name') or props.get('title') or f"Epizoda {episode}",
                 tv_show_title=show.get('title') or props.get('tv_show_title') or 'Neznámý seriál')
    return props


def _episode_source_params(meta, source, addon, origin):
    from resources.lib.utils_auto_prediction import capture_reference, REFERENCE

    choice = {'tmdb_id': meta['tmdb_id'], 'media_type': 'episode'}
    capture_reference(choice, source, addon)
    params = {
        'episode_selection': origin,
        'source_title': (source.get('raw_title') or source.get('title') or '')[:512],
    }
    if REFERENCE in choice:
        params['prediction_ref'] = json.dumps(choice[REFERENCE], ensure_ascii=False)
    return params


def _start_selected_episode(meta, origin, source_title, addon):
    from resources.lib.utils_auto_prediction import REFERENCE

    selected = dict(meta)
    for key in (REFERENCE, '_play_er_prediction_session', '_play_er_tmdbh_source_search',
                '_play_er_queue_remaining'):
        selected.pop(key, None)
    selected['source_title'] = (source_title or '')[:512]
    enabled = xbmcgui.Window(10000).getProperty('player.series.autoplay.enabled')
    series_autoplay = enabled == 'true' if enabled else addon.getSettingBool('series_autoplay_default')
    if addon.getSetting('autolist_enable') == 'false':
        selected['_play_er_queue_remaining'] = 0
    elif origin == 'tmdbh' or series_autoplay:
        total = get_setting_int_with_bounds(addon, 'continue_episodes_count', 3, 1, 20)
        selected['_play_er_queue_remaining'] = total - 1
    return selected


def resolve_video(link, provider_name, meta_json, source_list=None, return_url_only=False,
                  plugin_instance=None, direct_play=False, prediction_ref=None,
                  return_view_identity=False, start_guard=None, *, episode_selection=None,
                  source_title="", playback_owner=None, report_resolved=False):

    """
    KODI 22 & YATSE CLEAN RESOLVER - FIX ERROR 22 & TRAKT SCROBBLING
    -- Verze s plnou podporou metadat skrze Properties namísto URL.
    """

    if isinstance(meta_json, dict):
        meta = meta_json
    else:
        meta = get_meta_from_cache(meta_json)

    tmdb_id = meta.get("tmdb_id")
    media_type = meta.get("media_type", "movie")
    selected_identity = (_episode_source_identity(meta)
                         if episode_selection in ('catalog', 'tmdbh') else None)
    legacy_queue = (not selected_identity and media_type == 'episode'
                    and meta.get('_play_er_tmdbh_source_search'))
    direct_play = bool(selected_identity or (direct_play and legacy_queue))

    # --- 1. ZÁCHRANA METADAT PRO YATSE A TRAKT ---
    #     Pokud nemáme herce nebo detaily, dotáhneme je hned, aby je dálkový ovladač viděl.

    if not selected_identity and plugin_instance and plugin_instance.tmdb_client and tmdb_id:
        if not meta.get("cast_full") or not meta.get("poster") or not meta.get("plot"):
            try:
                log(f"RESOLVE - YATSE META : Doplňuji metadata [ TMDB ID : {tmdb_id} ]", xbmc.LOGINFO)
                full_props = None
                if media_type == "movie":
                    full_props = plugin_instance.tmdb_client.get_movie_details_raw(tmdb_id)
                elif media_type == "episode":
                    s, e = meta.get("season"), meta.get("episode")
                    if s is not None and e is not None:
                        ep_data = plugin_instance.tmdb_client._fetch(f"tv/{tmdb_id}/season/{s}/episode/{e}", params={"append_to_response": "credits"})
                        if ep_data:
                            full_props = plugin_instance.tmdb_client._build_metadata_props(ep_data, "episode")
                            if not full_props.get("cast_full") or not full_props.get("poster"):
                                show_data = plugin_instance.tmdb_client.get_full_details("tv", tmdb_id)
                                if show_data:
                                    show_props = plugin_instance.tmdb_client._build_metadata_props(show_data, "tv")
                                    if not full_props.get("cast_full"): full_props["cast_full"] = show_props.get("cast_full", [])
                                    if not full_props.get("poster"): full_props["poster"] = show_props.get("poster")
                                    if not full_props.get("fanart"): full_props["fanart"] = show_props.get("fanart")
                if full_props:
                    for k, v in full_props.items():
                        if not meta.get(k) and v:
                            meta[k] = v
            except Exception as e:
                log(f"RESOLVE - Chyba doplnění metadat : {e}", xbmc.LOGWARNING)

    # --- 2. ZÍSKÁNÍ ODKAZU OD PROVIDERA

    selection_window = xbmcgui.Window(10000) if selected_identity else None
    selection_owner = playback_owner
    if selection_window and selection_owner is None:
        selection_owner = selection_window.getProperty("play_er.monitor_owner")

    def selection_is_current():
        return not selection_window or selection_window.getProperty("play_er.monitor_owner") == selection_owner

    if not selection_is_current():
        return None

    provider = plugin_instance.provider_manager.get_provider(provider_name)
    history_provider = provider_name if provider else None
    if not provider:
        provider = plugin_instance.provider_manager.get_active_provider()
    resolved_provider = history_provider or getattr(plugin_instance.provider_manager, '_active_provider_name', '')
    if not isinstance(resolved_provider, str):
        resolved_provider = ''

    try:
        file_url, subtitle_url = provider.get_video_link(link)
    except:
        file_url, subtitle_url = None, None

    if not file_url:
        if return_url_only: return (None, None) if return_view_identity else None
        notify_error("Nepodařilo se získat odkaz na video")
        if not direct_play and not report_resolved:
            xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
        return None

    # --- 3. KONSTRUKCE ČISTÉ URL (FIX ERROR 22) ---
    #     Posíláme User-Agent a Referer za pipe, aby Kodi neprovádělo Stat/Probe požadavky bez nich.

    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/124.0.0.0 Safari/537.36"
    referer = "https://prehraj.to/"
    accept = "video/mp4,video/*,*/*"
    clean_url = file_url.split('|')[0]
    final_url = "{0}|User-Agent={1}&Referer={2}&Accept={3}".format(clean_url, quote(ua), quote(referer), quote(accept))

    view_identity = None
    if resolved_provider.lower() == 'prehraj.to':
        try:
            identity = provider.view_tracking_identity(link, final_url)
            if isinstance(identity, tuple) and len(identity) == 2 and all(isinstance(v, str) and v for v in identity):
                view_identity = identity
        except Exception as exc:
            log(f'PREHRAJTO :: Nelze připravit záznam zhlédnutí: {type(exc).__name__}', xbmc.LOGDEBUG)

    if return_url_only: return (final_url, view_identity) if return_view_identity else final_url

    if not selection_is_current() or (start_guard is not None and not start_guard()):
        return None

    if selected_identity and episode_selection == 'catalog' and plugin_instance.tmdb_client:
        try:
            full_meta = _episode_playback_metadata(plugin_instance.tmdb_client, *selected_identity,
                                                   catalog_meta=meta)
            full_meta['tv_show_title'] = meta.get('tv_show_title') or full_meta['tv_show_title']
            meta = full_meta
        except Exception as exc:
            log(f"SOURCES - Metadata epizody nejsou dostupná: {type(exc).__name__}", xbmc.LOGWARNING)
        if not selection_is_current():
            return None

    publish_active_streams(str(link), provider=resolved_provider)

    # --- FIX PRE-EMPTIVE AND FILTERS [NEW SOURCE SELECTION STARTS A FINITE SESSION]
    #     Persist the budget BEFORE storing metadata for the active item/monitor.

    if selected_identity:
        meta = _start_selected_episode(meta, episode_selection, source_title, plugin_instance.addon)
    elif legacy_queue:
        configured_total = get_setting_int_with_bounds(
            plugin_instance.addon, 'continue_episodes_count', 3, 1, 20
        )
        meta['_play_er_queue_remaining'] = max(0, configured_total - 1)

    if (media_type == 'episode'
            and str(plugin_instance.addon.getSetting('auto_prediction_enable')).lower() == 'true'):
        from resources.lib.utils_auto_prediction import capture_reference, REFERENCE

        # --- Metadata is shared by all source rows; only the clicked row supplies this.

        if isinstance(prediction_ref, str) and len(prediction_ref) <= 1024:
            try:
                chosen = json.loads(prediction_ref)
                if (isinstance(chosen, dict) and chosen.get('show') == str(tmdb_id)
                        and isinstance(chosen.get('name'), str) and 0 < len(chosen['name']) <= 256):
                    meta = dict(meta)
                    meta[REFERENCE] = chosen
            except (ValueError, TypeError):
                pass
        capture_reference(meta, {'title': meta.get('source_title', '')}, plugin_instance.addon)
        if str(plugin_instance.addon.getSetting('auto_prediction_stop_on_no_match')).lower() == 'true':
            from resources.lib.utils_prediction_handoff import begin_session
            begin_session(meta, plugin_instance.addon, fresh=True)

    # --- 4. VYTVOŘENÍ LISTITEM A NASTAVENÍ KODI 22 PARAMETRŮ

    li = xbmcgui.ListItem(path=final_url)

    # --- Zakážeme ověřování souboru (HEAD request), které na podepsaných URL selhává (Error 22)

    li.setContentLookup(False)

    # --- Detekce dabingu z názvu souboru (pro automatické titulky)

    from resources.lib.utils_filter import clean_display_title

    source_title = meta.get("source_title", meta.get("title", ""))
    _, _, parsed_tags, _ = clean_display_title(source_title)
    has_dubbing = 'DAB' in parsed_tags or 'SK' in parsed_tags
    li.setProperty('play_er.has_dubbing', 'true' if has_dubbing else 'false')

    # --- Naplníme InfoTagy (Včetně herců pro Yatse)

    if plugin_instance and plugin_instance.tmdb_client:
        plugin_instance.tmdb_client.fill_list_item(li, meta, media_type)

    try:
        resolved_info_title = li.getVideoInfoTag().getTitle()
    except Exception:
        resolved_info_title = ""
    resolved_has_art = bool(
        li.getProperty("poster") or li.getProperty("thumb") or li.getProperty("fanart")
    )
    log(
        f"PRE-EMPTIVE AND FILTERS - RESOLVED ITEM METADATA : "
        f"type={media_type}, title={'yes' if resolved_info_title else 'no'}, "
        f"art={'yes' if resolved_has_art else 'no'}",
        xbmc.LOGWARNING
    )

    if tmdb_id:
        unique_ids = {'tmdb': str(tmdb_id)}
        if media_type == 'episode':

            # --- The resolver uses the parent show's TMDB ID for episode lookups.

            unique_ids['tvshow.tmdb'] = str(tmdb_id)
        li.getVideoInfoTag().setUniqueIDs(unique_ids)

    # --- 5. PŘÍPRAVA PRO TRAKT SCROBBLING ---
    #     Musíme zjistit Trakt ID a uložit ho do Property, aby ho monitor v trakt.py viděl.

    trakt_id = ""
    if plugin_instance.addon.getSettingBool("enable_trakt_scrobbling") and tmdb_id:
        try:
            from resources.lib import trakt as trakt_lib
            if media_type == "episode":
                trakt_id = trakt_lib.get_trakt_episode_id(tmdb_id, meta.get("season"), meta.get("episode"), plugin_instance.session, plugin_instance.addon)
            else:
                trakt_id = trakt_lib.get_trakt_id(tmdb_id, "movie", plugin_instance.session, plugin_instance.addon)
        except Exception as e:
            log(f"RESOLVE - Nepodařilo se získat Trakt ID: {e}", xbmc.LOGWARNING)


    # --- 6. UKLÁDÁNÍ DO PROPERTIES  ( Klíčové pro Monitor )

    if not selection_is_current():
        return None
    from resources.lib.utils import store_meta_in_cache
    if selected_identity:
        # Browsing the same episode must not replace the monitor's session data.
        meta_uuid = store_meta_in_cache(meta, cache_variant='selected_episode_playback')
    else:
        meta_uuid = store_meta_in_cache(meta)

    # --- Keep the monitor's fallback identity aligned with the resolved item.
    #     Kodi can omit the ListItem properties when reporting the active stream.

    from resources.lib.playback_identity import publish_fallback, set_view_identity
    publish_fallback(xbmcgui.Window(10000), final_url, meta, meta_uuid, media_type, trakt_id,
                     source_link=str(link), provider=resolved_provider, view_identity=view_identity)
    set_view_identity(li, view_identity)

    li.setProperty('play_er.link', str(link))
    li.setProperty('play_er.provider', resolved_provider)
    li.setProperty('play_er.meta_id', str(meta_uuid))
    li.setProperty('play_er.media_type', str(media_type))
    li.setProperty('play_er.source_list', str(source_list))
    li.setProperty('play_er.trakt_id', str(trakt_id)) # <--- DŮLEŽITÉ PRO TRAKT.PY

    if subtitle_url:
        if isinstance(subtitle_url, list) and len(subtitle_url) > 0:
            li.setSubtitles(subtitle_url)
        elif isinstance(subtitle_url, str):
            li.setSubtitles([subtitle_url])

    log(f"RESOLVE - PŘEHRÁVÁM : CLEAN URL & TRAKT ID : {trakt_id}", xbmc.LOGINFO)
    if direct_play:
        li.setLabel(meta.get("title") or source_title)

        # --- Keep the active item's identity on the stream, as CONTINUE does.
        #     Resolving a plugin item preserves its plugin path in Kodi; GetItem
        #     then replaces its episode tag with the files-only database record.

        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        playlist.clear()
        playlist.add(final_url, li)
        xbmc.Player().play(playlist)
    else:
        xbmcplugin.setResolvedUrl(plugin_instance.handle, True, li)

    seed_queue = legacy_queue or (selected_identity and meta.get('_play_er_queue_remaining', 0) > 0)
    if seed_queue and selection_is_current():
        try:
            from resources.lib.generator import queue_following_episodes_from_tmdbh
            queue_following_episodes_from_tmdbh(
                meta, plugin_instance.addon, plugin_instance, seed_only=True
            )
        except Exception as e:
            log(f"FIX PRE-EMPTIVE AND FILTERS - Nelze spustit TMDBH episode queue: {e}", xbmc.LOGWARNING)


    # ====================================================================== #
    # ===           TMDBH :: Zápis do historie při spuštění              === #
    # ====================================================================== #


    if meta.get("_play_er_skip_playback_history"):
        return None

    try:
        import time
        from resources.lib import cache_manager
        limit = get_setting_int_with_bounds(plugin_instance.addon, "playback_history_limit", 500, 1, 5000)
        entry = {"meta": meta, "link": str(link), "timestamp": int(time.time())}
        if not tmdb_id and history_provider:
            entry["provider"] = str(history_provider)

        def update_history(history):
            def is_same_item(item):
                imeta = item.get("meta", {})
                if imeta.get("media_type", "movie") != media_type:
                    return False
                if tmdb_id:
                    if str(imeta.get("tmdb_id")) != str(tmdb_id):
                        return False
                else:
                    if imeta.get("tmdb_id") or not history_provider or not link:
                        return False
                    if (_history_source(item) != (str(history_provider), str(link))
                            or imeta.get("title") != meta.get("title")):
                        return False
                if media_type == "episode":
                    return (str(imeta.get("season")) == str(meta.get("season"))
                            and str(imeta.get("episode")) == str(meta.get("episode"))
                            and (bool(tmdb_id) or imeta.get("tv_show_title") == meta.get("tv_show_title")))
                return True

            result = [item for item in (history or []) if not is_same_item(item)]
            result.insert(0, entry)
            return result[:limit]

        cache_manager.user_data_update("playback_history", update_history)
        log("RESOLVE - PLAYBACK HISTORIE PŘEHRÁVÁNÍ BYLA ULOŽENA / AKTUALIZOVÁNA", xbmc.LOGINFO)

    except Exception as e:
        log(f"RESOLVE - Chyba zápisu historie: {e}", xbmc.LOGWARNING)

    return True if direct_play or report_resolved else None



def _get_tmdb_metadata_for_search(query, tmdb_client, interactive=True):

    """
    PLUGIN :: TMDB METADATA
    -- Získává metadata pro vyhledávací funkce obsahu.
    """

    if not tmdb_client: return None

    clean, year, season, episode, _ = clean_title_for_tmdb(query)
    if not clean: return None

    media_type = "tv" if season is not None else "movie"

    try:
        search_res = tmdb_client.search_raw(clean, year=year, media_type=media_type)
        if not search_res or not search_res.get("results"):
            return None

        results = search_res["results"]
        selected = None

        if len(results) == 1:
            selected = results[0]
        elif len(results) > 1:
            opts =[]
            for r in results:
                typ = r.get('media_type', media_type).upper()
                tit = r.get('title') or r.get('name')
                dat = r.get('release_date') or r.get('first_air_date')
                y = dat[:4] if dat else "????"
                opts.append(f"[{typ}] {tit} ({y})")

            opts.append(f"[B][COLOR {Colors.ORANGE}][ ► [/COLOR][COLOR {Colors.RED}] NEPOUŽÍVAT METADATA [/COLOR][COLOR {Colors.ORANGE}] ◄ ][/COLOR][/B]")

            if interactive:
                sel = xbmcgui.Dialog().select(f"[UPPERCASE][B][COLOR orange]○  UPŘESNIT NÁZEV  |[/COLOR]|[/B] {clean}[/UPPERCASE]", opts)
            else:
                sel = 0

            if sel != -1 and sel < len(results):
                selected = results[sel]
            else:
                return None

        if selected:
            mid = selected.get("id")
            mtype = selected.get("media_type", media_type)
            full = tmdb_client.get_details_raw(mid, mtype)

            if full:
                props = tmdb_client._build_metadata_props(full, mtype)
                if season is not None:
                    props.update(season=season, episode=episode, media_type='episode',
                                 tv_show_title=props.get('title'))
                    ep = tmdb_client._fetch(f"tv/{mid}/season/{season}/episode/{episode}")
                    if ep and ep.get("name"): props["title"] = ep["name"]

                notify_info(f"TMDB: {props.get('title')}", category="METADATA", time=1000)
                return props

    except Exception as e:
        log(f"SEARCH META ERROR : {e}", xbmc.LOGERROR)

    return None


def find_meta_and_resolve(params, plugin_instance):

    """
    ROUTER :: METADATA RESOLVE
    -- Find Meta And Resolve
    """

    title = params.get('title')
    link = params.get('link')
    provider = params.get('provider')
    meta_raw = params.get('meta')

    meta = get_meta_from_cache(meta_raw)

    from_history = meta.pop("from_prehrajto_history", False) is True
    from_most_watched = meta.pop("from_most_watched", False) is True
    skip_playback_history = provider == "prehraj.to" and (
        (from_history and not get_setting_bool(plugin_instance.addon, "playback_save_prehrajto_history"))
        or (from_most_watched and not get_setting_bool(plugin_instance.addon, "playback_save_most_watched"))
    )
    if skip_playback_history:
        meta["_play_er_skip_playback_history"] = True

    if meta:
        try:
            if not meta.get('media_type'):
                clean_title, year, season, episode, _ = clean_title_for_tmdb(meta.get('title') or title or '')
                if season is not None:
                    meta['media_type'] = 'episode'
                    meta['season'] = season
                    meta['episode'] = episode
                    meta.setdefault('tv_show_title', clean_title)
                else:
                    meta.setdefault('media_type', 'movie')
        except Exception:
            pass

        if link and provider:
            try:

                resolve_video(link, provider, json.dumps(meta), plugin_instance=plugin_instance)
                return
            except Exception:
                pass

    return search(title, plugin_instance, resolve_first=True,
                  skip_playback_history=skip_playback_history)



def search(name, plugin_instance, return_results=False, resolve_first=False, *,
           apply_filters=False, skip_playback_history=False, source_provider=None,
           episode_meta=None, episode_match=None):

    log(f"SEARCH - START : Spouštění funkce search() pro '{name}'", xbmc.LOGDEBUG)
    log(f"SEARCH - PARAMETRY : return_results={return_results}, resolve_first={resolve_first}", xbmc.LOGDEBUG)

    q = ""
    if not name or name == "None":
        kb = xbmc.Keyboard("", f"[B][COLOR {Colors.ORANGE}]○ HLEDAT [ FUCKING ] VÝRAZ ○[/COLOR][/B]")
        kb.doModal()
        if not kb.isConfirmed() or not kb.getText().strip():
            log("SEARCH - Uživatel zrušil zadávání dotazu nebo zadal prázdný dotaz.", xbmc.LOGDEBUG)
            if not return_results: xbmcplugin.endOfDirectory(plugin_instance.handle, False)
            return None
        q = kb.getText().strip()
    else:
        q = encode(name)
    log(f"SEARCH - Skutečný hledaný dotaz (q): '{q}'", xbmc.LOGDEBUG)

    meta_for_playback = episode_meta or _get_tmdb_metadata_for_search(q, plugin_instance.tmdb_client)
    if meta_for_playback:
        log(f"SEARCH - Získaná metadata pro přehrávání: {json.dumps(meta_for_playback)}", xbmc.LOGDEBUG)
    else:
        log("SEARCH - Nelze získat metadata pro přehrávání.", xbmc.LOGDEBUG)

    search_query = re.sub(r"S(\d+)E(\d+)", lambda m: f"S{int(m.group(1)):02d}E{int(m.group(2)):02d}", q, flags=re.IGNORECASE)
    log(f"SEARCH - Upravený search_query pro providery: '{search_query}'", xbmc.LOGDEBUG)

    if not return_results:
        try:
            history_path = plugin_instance.history_path
            if xbmcvfs.exists(history_path):
                with SafeVFSFile(history_path, "r") as f:
                    lh = f.read().splitlines()
                if search_query not in lh:
                    if len(lh) >= 10:
                        del lh[-1]
                    lh.insert(0, search_query)
                    with SafeVFSFile(history_path, "w") as f:
                        f.write("\n".join(lh))
            else:
                with SafeVFSFile(history_path, "w") as f:
                    f.write(search_query)
        except Exception as e:
            log(f"ACTIONS SEARCH - Chyba při ukládání do historie hledání : {e}", xbmc.LOGERROR)

    if source_provider:
        provider = plugin_instance.provider_manager.get_provider(source_provider)
        providers = [provider] if provider else []
    else:
        providers = plugin_instance.provider_manager.get_providers_to_search()
    log(f"SEARCH - Nalezeno {len(providers)} providerů k prohledání.", xbmc.LOGDEBUG)
    sort_priority = plugin_instance.addon.getSetting("multi_provider_sort")
    log(f"SEARCH - Volám _search_providers_parallel s dotazem '{search_query}'", xbmc.LOGDEBUG)
    all_videos = _search_providers_parallel(
        search_query, providers, apply_filters=apply_filters, sort_priority=sort_priority
    )
    log(f"SEARCH - _search_providers_parallel vrátil {len(all_videos)} výsledků.", xbmc.LOGDEBUG)

    if episode_match is not None:
        from episode_availability import matches
        all_videos = [video for video in all_videos
                      if matches(episode_match, video.get('raw_title') or video['title'])]

    if return_results:
        log(f"SEARCH - return_results je True, vracím výsledky.", xbmc.LOGDEBUG)
        return all_videos

    if resolve_first and all_videos:
        log(f"SEARCH - resolve_first je True a nalezeny výsledky.", xbmc.LOGDEBUG)
        first = all_videos[0]
        log(f"SEARCH - První výsledek: {json.dumps(first)}", xbmc.LOGDEBUG)

        if not meta_for_playback:
            log("SEARCH - Chybí metadata pro přehrávání, zkouším dohledat interaktivně.", xbmc.LOGDEBUG)
            dialog_title = f"[B][COLOR {Colors.ORANGE}]○ TMDB METADATA ○[/COLOR][/B]"
            dialog_message = f"Pro '{name}' se nenašly informace.\nChcete zadat název ručně ?"
            if xbmcgui.Dialog().yesno(dialog_title, dialog_message):
                kb_title = f"[B][COLOR {Colors.ORANGE}]○ UPŘESNIT[ FUCKING ] NÁZEV ○[/COLOR][/B]"
                kb = xbmc.Keyboard(name, kb_title)
                kb.doModal()
                if kb.isConfirmed() and kb.getText():
                    meta_for_playback = _get_tmdb_metadata_for_search(kb.getText(), plugin_instance.tmdb_client)
                log(f"SEARCH - Interaktivně získaná metadata: {json.dumps(meta_for_playback)}", xbmc.LOGDEBUG)
            else:
                log("SEARCH - Uživatel odmítl zadat název ručně, pokračuji bez metadat.", xbmc.LOGDEBUG)


        final_meta = meta_for_playback if meta_for_playback else {"title": first["title"], "media_type": "movie"}
        final_meta["source_title"] = first["title"]
        if skip_playback_history:
            final_meta["_play_er_skip_playback_history"] = True
        log(f"SEARCH - Volám resolve_video s metadaty: {json.dumps(final_meta)}", xbmc.LOGDEBUG)
        resolve_video(first["link"], first.get("provider"), json.dumps(final_meta), plugin_instance=plugin_instance)
        log("SEARCH - Volání resolve_video dokončeno (resolve_first branch).", xbmc.LOGDEBUG)
        return

    if not all_videos:
        log("SEARCH - Žádné výsledky od providerů, končím.", xbmc.LOGDEBUG)
        notify_info("INFO Nic nenalezeno", category="SEARCH")
        xbmcplugin.endOfDirectory(plugin_instance.handle, False)
        return

    # FIX : Plně implementováno nastavení zobrazení velikosti a délky

    show_size = plugin_instance.addon.getSettingBool("show_size")
    show_duration = plugin_instance.addon.getSettingBool("show_duration_time")
    filter_enabled = plugin_instance.addon.getSettingBool("filter_display_title_search")

    source_meta_key = None
    identity = _episode_source_identity(meta_for_playback or {})
    if identity:
        from episode_availability import matches
        episode_identity = episode_match or {
            'name': meta_for_playback.get('tv_show_title'),
            'original_name': meta_for_playback.get('original_title'),
            'season': identity[1], 'episode': identity[2],
        }

    # Použijeme enumerate pro získání unikátního indexu 'i'

    for i, video in enumerate(all_videos):
        prov = video.get("provider", "")
        color = Colors.LIMEGREEN if "webshare" in prov else Colors.ORANGE

        size_tag = ""
        duration_tag = ""
        likes_tag = ""

        if show_size and video.get("size_str"):
            raw_size = video.get("size_str")
            try:
                size_bytes = convert_size_to_bytes(raw_size)
                normalized = convert_size(size_bytes) if size_bytes else raw_size
            except Exception:
                normalized = raw_size
            size_tag = f'[LIGHT][COLOR {color}][{normalized}][/LIGHT][/COLOR] '

        if show_duration and video.get("duration_str") and video["duration_str"] != "0":
            duration_tag = f'[LIGHT][COLOR gray][{video["duration_str"]}][/COLOR][/LIGHT] '


        if filter_enabled:
            try:
                cleaned_title, _, _, _ = clean_display_title(
                    video["title"],
                    explicit_tags=video.get("tags", []),
                    extension=video.get("extension"),
                    likes=video.get("likes", 0)
                )
                label = f'{size_tag}{duration_tag}{cleaned_title}'.strip()
            except Exception:
                label = f'{size_tag}{duration_tag}{video["title"]}'.strip()
        else:
            label = f'{size_tag}{duration_tag}{video["title"]}'.strip()


        li = xbmcgui.ListItem(label=label)
        li.setProperty("IsPlayable", "true")

        if meta_for_playback and plugin_instance.tmdb_client:
            m_type = meta_for_playback.get('media_type', 'movie')
            plugin_instance.tmdb_client.fill_list_item(li, meta_for_playback, m_type)
        else:
            if meta_for_playback:
                li.setArt({"poster": meta_for_playback.get("poster"), "fanart": meta_for_playback.get("fanart")})

        final_meta = dict(meta_for_playback or {"title": video["title"], "media_type": "movie"})
        final_meta['source_title'] = video.get('raw_title') or video["title"]


        # =========================================================================
        # --- CRUCIAL FIX : ZABRÁNĚNÍ SLUČOVÁNÍ V REŽIMU "MOVIES"
        # =========================================================================


        info_tag = li.getVideoInfoTag()
        info_tag.setTitle(label)
        info_tag.setUniqueIDs({'tmdb': f"stream_{i}"})

        # --- CONTEXT MENU Z CENTRALIZACE

        context_menu = _get_context_menu(
            'search_results',
            addon=plugin_instance.addon,
            title=final_meta.get("title", video["title"]),
            tmdb_id=final_meta.get("tmdb_id", ""),
            media_type=final_meta.get("media_type", "movie"),
            year=final_meta.get("year", ""),
            poster=final_meta.get("poster", ""),
            plot=final_meta.get("plot", ""),
            props=final_meta,
            provider=video.get("provider"),
            video_link=video.get("link"),
        )
        li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

        play_params = {'action': 'play', 'link': video['link'], 'provider': video.get('provider')}
        if identity and matches(episode_identity, final_meta['source_title']):
            if source_meta_key is None:
                source_meta_key = store_meta_in_cache(meta_for_playback, cache_variant='catalog_sources')
            play_params['meta'] = source_meta_key
            play_params.update(_episode_source_params(meta_for_playback, video, plugin_instance.addon, 'catalog'))
            li.setProperty('IsPlayable', 'false')
        else:
            play_params['meta'] = json.dumps(final_meta)
        xbmcplugin.addDirectoryItem(plugin_instance.handle, get_url(**play_params), li, False)


    # ===  ZÁVĚR FUNKCE S TVRDÝM FALLBACKEM NA 507  ===
    #
    # Nastavíme natvrdo na movies, abychom oklamali skin

    xbmcplugin.setContent(plugin_instance.handle, "movies")

    # --- UI Builder

    try:
        from resources.lib.ui_builder import set_view_mode
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "search_results")
    except Exception:
        pass


    log("SEARCH - KONČÍM  ( listing VÝSLEDKŮ )", xbmc.LOGDEBUG)
    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True)



def _tmdbh_empty_search_fallback(query, meta, providers, sort_priority, raw_results, plugin_instance, apply_continue_filters=False):

    """
    TMDBH :: EMPTY EN FALLBACK
    -- Try an EN title lazily, then offer known locally hidden rows for this call.
    """

    client = plugin_instance.tmdb_client
    media_type = meta.get("media_type")
    tmdb_id = meta.get("tmdb_id")
    if providers and client and tmdb_id:
        try:
            lookup_type = "tv" if media_type in ("episode", "show") else media_type
            details = client.get_full_details(lookup_type, tmdb_id, lang="en-US")
            english_title = (details.get("title") or details.get("name") or "").strip() if details else ""
            if english_title:
                if media_type == "episode":
                    season, episode = int(meta.get("season")), int(meta.get("episode"))
                    english_query = f"{english_title} S{season:02d}E{episode:02d}"
                else:
                    english_query = f"{english_title} {meta.get('year', '')}".strip()
                normalize = lambda value: " ".join(encode(value).casefold().split())
                if normalize(english_query) != normalize(query):
                    log(f"TMDBH SEARCH - BEZ VÝSLEDKŮ PRO '{query}', ZKOUŠÍM EN : '{english_query}'", xbmc.LOGINFO)
                    results = _search_providers_parallel(
                        english_query, providers, apply_filters=True,
                        sort_priority=sort_priority, unfiltered_results=raw_results)
                    if apply_continue_filters:

                        # --- A pre-emptive cache selection also carries Continue filters.

                        from resources.lib.generator import _apply_continue_filters
                        results = _apply_continue_filters(results, plugin_instance.addon)
                    if results:
                        return results
        except Exception as exc:
            log(f"TMDBH SEARCH - EN FALLBACK NENÍ DOSTUPNÝ : {exc}", xbmc.LOGWARNING)

    # --- No server rows means there is no evidence that local filters hid content.
    #     Never modify persistent settings or bypass server/category/quality limits.

    hidden, seen = [], set()
    for video in raw_results:
        key = (video.get("provider"), video.get("link"))
        if key not in seen:
            seen.add(key)
            hidden.append(video)
    if hidden and xbmcgui.Dialog().yesno(
            "[ PLAY.ER ] :: FILTRY SKRYLY VÝSLEDKY",
            f"NALEZENO  [ {len(hidden)} ]  ZDROJŮ, ALE ŽÁDNÝ NEVYHOVUJE NASTAVENÝM FILTRŮM ! "
            "ZOBRAZIT SKRYTÉ VÝSLEDKY? Nastavení filtrů se nezmění ...",
            nolabel="PONECHAT", yeslabel="ZOBRAZIT"):
        return hidden
    return []



def find_and_list_sources_multi(params, plugin_instance, tmdbh_search=False, _localized_title=None):

    """
    PLUGIN :: MULTI-PROVIDER SOURCES
    -- Hledání zdrojů  ( MULTI-PROVIDER ).
    """

    meta_raw = params.get("meta")
    if not meta_raw: return

    meta = dict(meta_raw) if isinstance(meta_raw, dict) else get_meta_from_cache(meta_raw)
    media_type = meta.get("media_type")
    identity = _episode_source_identity(meta)
    if identity:
        meta = dict(meta, tmdb_id=identity[0], season=identity[1], episode=identity[2])
        meta.pop('_play_er_tmdbh_source_search', None)
    tmdb_id = meta.get("tmdb_id")

    search_title = meta.get("title", "")
    tv_show_title = meta.get("tv_show_title", "")

    if plugin_instance.addon.getSettingBool('trakt_prefer_czech_search') and tmdb_id:
        lookup_type = 'tv' if media_type == 'episode' else media_type
        if plugin_instance.tmdb_client:
            try:
                # --- A successful lookup from this bridge call can be reused without
                #     trusting a title supplied in the external plugin parameters.
                loc_title = (_localized_title if tmdbh_search else
                             plugin_instance.tmdb_client.get_localized_title(lookup_type, tmdb_id, 'cs'))
                if loc_title:
                    log(f"SEARCH - LOKALIZOVANÝ NÁZEV : {loc_title}", xbmc.LOGINFO)
                    if media_type == 'episode':
                        tv_show_title = loc_title
                        if identity:
                            meta['tv_show_title'] = loc_title
                    else:
                        search_title = loc_title
            except Exception as e:
                log(f"SEARCH - CHYBA LOKALIZACE NÁZVU : {e}", xbmc.LOGWARNING)

    query = f"{search_title} {meta.get('year', '')}".strip()
    if media_type == "episode":
        try:
            s, e = int(meta.get("season")), int(meta.get("episode"))
            query = f"{tv_show_title} S{s:02d}E{e:02d}"
        except: pass

    providers = plugin_instance.provider_manager.get_providers_to_search()
    sort_priority = plugin_instance.addon.getSetting("multi_provider_sort")

    cached_results = None
    if media_type == "episode" and tmdb_id:
        try:
            season = int(meta.get("season", 0))
            episode = int(meta.get("episode", 0))
            cache_key = f"preemptive_{tmdb_id}_S{season:02d}E{episode:02d}"
            cached_data = cache_manager.cache_get("PREEMPTIVE_SOURCES", cache_key)

            if cached_data and isinstance(cached_data, dict):
                import time
                cache_age = time.time() - cached_data.get("timestamp", 0)
                if (0 <= cache_age < 1800 and isinstance(cached_data.get("results"), list)
                        and cached_data.get("query") == query
                        and cached_data.get("source_scope") == source_scope(plugin_instance.addon, plugin_instance.provider_manager)):
                    cached_results = order_sources(cached_data.get("results", []), sort_priority)
                    log(f"SOURCES - NAČTENO [{len(cached_results)}] ZDROJŮ PRE-EMPTIVE CACHE", xbmc.LOGINFO)
        except Exception as e:
            log(f"SOURCES - CHYBA PŘI ČTENÍ PRE-EMPTIVE CACHE : {e}", xbmc.LOGWARNING)


    # --- FIX PRE-EMPTIVE AND FILTERS [PRE-EMPTIVE CACHE FILTERS]
    #
    # Původní zkratka vracela cache bez globálních ani Continue filtrů:
    # results = cached_results if cached_results else _search_providers_parallel(query, providers, apply_filters=True, sort_priority=sort_priority)


    unfiltered_results = []
    if cached_results:
        unfiltered_results.extend(dict(video) for video in cached_results)
        results = FilterUtils(plugin_instance.addon).apply_filters(
            cached_results,
            enable_setting_id="enable_filtering",
            invert_enable_logic=False,
            include_setting_ids=["filter_global"],
            exclude_setting_ids=["exclude_global"]
        )
        from resources.lib.generator import _apply_continue_filters
        results = _apply_continue_filters(results, plugin_instance.addon)
    else:
        results = _search_providers_parallel(query, providers, apply_filters=True,
                                            sort_priority=sort_priority, unfiltered_results=unfiltered_results)

    if not results:
        results = _tmdbh_empty_search_fallback(
            query, meta, providers, sort_priority, unfiltered_results, plugin_instance,
            apply_continue_filters=bool(cached_results))

    if not results:
        notify_info("INFO Žádné zdroje nenalezeny", category="SOURCES")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
        return

    from resources.lib.source_labels import source_list_labels
    origin = 'tmdbh' if tmdbh_search else 'catalog'
    cache_variant = f'{origin}_sources' if identity else None
    meta_key = store_meta_in_cache(meta, cache_variant=cache_variant)

    for i, vid in enumerate(results):
        label, title, details = source_list_labels(plugin_instance.addon, vid)
        li = xbmcgui.ListItem(label=label)
        li.setProperty('play_er.source_title', title)
        li.setProperty('play_er.source_details', details)
        li.setProperty("IsPlayable", "true")

        if plugin_instance.tmdb_client:
            plugin_instance.tmdb_client.fill_list_item(li, meta, media_type)
        else:
            li.setArt({"poster": meta.get("poster"), "fanart": meta.get("fanart")})


        # --- FIX PRE-EMPTIVE AND FILTERS [SOURCE LABEL IS NOT EPISODE METADATA]
        #
        # Keep the release filename in the directory label, not in the video tag.
        #
        #     info_tag = li.getVideoInfoTag()
        #     info_tag.setTitle(label)
        #     info_tag.setUniqueIDs({'tmdb': f"stream_{i}"})
        #
        # Kodi checks OverrideInfotag on THIS item before merging the resolver
        #
        #     result. Setting it only on setResolvedUrl's item would be too late.


        context_menu = _get_context_menu(
            'source_results', addon=plugin_instance.addon, props=meta,
            provider=vid.get('provider'), video_link=vid['link'],
        )
        li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

        li.setProperty('OverrideInfotag', 'true')
        li.setProperty('play_er.source_index', str(i))

        url_params = {'action': 'play', 'link': vid["link"], 'provider': vid.get("provider"), 'meta': meta_key}

        if params.get('source_list'):
            url_params['source_list'] = params['source_list']
        if identity:
            url_params.update(_episode_source_params(meta, vid, plugin_instance.addon, origin))
            li.setProperty('IsPlayable', 'false')
        xbmcplugin.addDirectoryItem(plugin_instance.handle, get_url(**url_params), li, False)

    #  1. Vyčištění zablokovaného stavu okna z TMDBHelperu

    videos_window = xbmcgui.Window(10025)
    videos_window.clearProperty('tmdbhelper.windowmanager')
    videos_window.clearProperty('tmdbhelper.isupdating')
    videos_window.setProperty('is_source_select', 'true')

    #  2. Nastavení obsahu na "movies" namísto "files"

    xbmcplugin.setContent(plugin_instance.handle, "movies")

    #  3. Pokus o nastavení přes UI Builder, pokud je zapnutý

    try:
        from resources.lib.ui_builder import set_view_mode
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "search_results")
    except Exception:
        pass


    #  5. Závěr sestavení adresáře  ( TADY JE OPRAVA PRO AF3 )

    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)



def most_watched(plugin_instance, is_widget=False):

    """
    PLUGIN :: MOST WATCHED
    -- Zobrazí nejsledovanější  ( pouze pro PREHRAJ.TO ).
    """

    prov = plugin_instance.provider_manager._get_provider_instance("prehraj.to")

    if not prov:
        if not is_widget:
            notify_error("ERROR PREHRAJ.TO NENÍ K DISPOZICI", category="PROVIDER")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
        return

    try:
        videos = prov.get_most_watched()
    except Exception:
        videos = []

    if videos:
        show_size = plugin_instance.addon.getSettingBool("show_size")
        show_duration = plugin_instance.addon.getSettingBool("show_duration_time")
        filter_enabled = plugin_instance.addon.getSettingBool("filter_display_title_watch")

        for vid in videos:
            prov = vid.get('provider', '')
            color = Colors.LIMEGREEN if vid.get('is_series') else Colors.ORANGE

            size_tag = ""
            duration_tag = ""
            likes_tag = ""

            if show_size and vid.get('size_str'):
                raw = vid.get('size_str')
                try:
                    b = convert_size_to_bytes(raw)
                except Exception:
                    b = None
                normalized = convert_size(b) if b else raw
                size_tag = f'[LIGHT][COLOR {color}][{normalized}][/LIGHT][/COLOR] '

            if show_duration and vid.get("duration_str") and vid["duration_str"] != "0":
                duration_tag = f'[LIGHT][COLOR gray][{vid["duration_str"]}][/COLOR][/LIGHT] '


            if filter_enabled:
                try:
                    cleaned, is_series, suffix_parts, year = clean_display_title(
                        vid.get('title', ''),
                        likes=vid.get("likes", 0)
                    )
                    label = f"{size_tag}{duration_tag}{cleaned}".strip()
                except Exception:
                    label = f'{size_tag}{duration_tag}{vid["title"]}'.strip()
            else:
                label = f'{size_tag}{duration_tag}{vid["title"]}'.strip()


            meta_title = vid.get('title')

            li = xbmcgui.ListItem(label=label)
            li.setProperty("IsPlayable", "true")

            m_type = 'episode' if vid.get('is_series') else 'movie'
            props = {}

            if plugin_instance.tmdb_client:
                props = {
                    "title": meta_title,
                    "plot": "[COLOR orange]Nejsledovanější na serveru[/COLOR]"
                }

                plugin_instance.tmdb_client.fill_list_item(li, props, m_type)
            else:
                li.setArt({"icon": Icons.PLAYER})

            video_link = vid["link"]

            clean_title, release_year, season, episode, _ = clean_title_for_tmdb(meta_title or '')
            list_type = 'episode' if season is not None and episode is not None else 'movie'
            watch_props = dict(props, title=clean_title or meta_title, year=release_year)
            if list_type == 'episode':
                watch_props.update(tv_show_title=clean_title, season=season, episode=episode)

            context_menu = _get_context_menu(
                'most_watched',
                addon=plugin_instance.addon,
                title=watch_props["title"],
                tmdb_id=props.get("tmdb_id", "") if plugin_instance.tmdb_client else "",
                media_type=list_type,
                year=release_year,
                poster=props.get("poster", "") if plugin_instance.tmdb_client else "",
                plot=props.get("plot", "") if plugin_instance.tmdb_client else "",
                props=watch_props,
                provider=vid.get('provider'),
                video_link=video_link,
            )
            li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

            meta = {"title": meta_title, "from_most_watched": True}

            url = get_url(action="find_meta_and_resolve", title=vid["title"], link=vid["link"], provider="prehraj.to", meta=json.dumps(meta))
            xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, False)

    xbmcplugin.setContent(plugin_instance.handle, "videos")
    if not is_widget:
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "videos", "most_watched")

    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)



def prehrajto_history(plugin_instance, is_widget=False):

    """
    PLUGIN :: PREHRAJ.TO HISTORY
    -- Zobrazí historii sledování z webu Prehraj.to.
    """

    prov = plugin_instance.provider_manager._get_provider_instance("prehraj.to")

    if not prov:
        if not is_widget:
            notify_error("ERROR PREHRAJ.TO NENÍ K DISPOZICI", category="PROVIDER")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
        return

    try:
        videos = prov.get_user_history()
    except Exception:
        videos = []

    if videos:
        show_size = plugin_instance.addon.getSettingBool("show_size")
        show_duration = plugin_instance.addon.getSettingBool("show_duration_time")
        filter_enabled = plugin_instance.addon.getSettingBool("filter_display_title_history")

        for vid in videos:
            color = Colors.ORANGE

            size_tag = ""
            duration_tag = ""
            display_title = vid["title"]

            if show_size and vid.get('size_str'):
                size_tag = f'[LIGHT][COLOR {color}][{vid.get("size_str")}][/LIGHT][/COLOR] '

            if show_duration and vid.get("duration_str") and vid["duration_str"] != "0":
                duration_tag = f'[LIGHT][COLOR gray][{vid["duration_str"]}][/COLOR][/LIGHT] '


            if filter_enabled:
                try:
                    display_title, _, _, _ = clean_display_title(
                        vid["title"],
                        likes=vid.get("likes", 0)
                    )
                except Exception:
                    pass

            label = f'{size_tag}{duration_tag}{display_title}'.strip()


            meta_title = vid.get('title')

            li = xbmcgui.ListItem(label=label)
            li.setProperty("IsPlayable", "true")

            props = {}
            if plugin_instance.tmdb_client:
                props = {
                    "title": meta_title,
                    "plot": "[COLOR orange]Historie prehrávání na serveru[/COLOR]"
                }

                plugin_instance.tmdb_client.fill_list_item(li, props, 'movie')
            else:
                li.setArt({"icon": Icons.HISTORY})

            video_link = vid["link"]

            clean_title, release_year, season, episode, _ = clean_title_for_tmdb(meta_title or '')
            list_type = 'episode' if season is not None and episode is not None else 'movie'
            watch_props = dict(props, title=clean_title or meta_title, year=release_year)
            if list_type == 'episode':
                watch_props.update(tv_show_title=clean_title, season=season, episode=episode)

            context_menu = _get_context_menu(
                'prehrajto_history',
                addon=plugin_instance.addon,
                title=watch_props["title"],
                tmdb_id=props.get("tmdb_id", "") if plugin_instance.tmdb_client else "",
                media_type=list_type,
                year=release_year,
                poster=props.get("poster", "") if plugin_instance.tmdb_client else "",
                plot=props.get("plot", "") if plugin_instance.tmdb_client else "",
                props=watch_props,
                provider=vid.get('provider'),
                video_link=video_link,
            )
            li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)
            meta = {"title": meta_title, "from_prehrajto_history": True}
            url = get_url(action="find_meta_and_resolve", title=vid["title"], link=vid["link"], provider="prehraj.to", meta=json.dumps(meta))
            xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, False)

    xbmcplugin.setContent(plugin_instance.handle, "videos")
    if not is_widget:
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "videos", "most_watched")

    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)



def _history_tmdb_id(meta):
    value = meta.get("tmdb_id")
    return str(value) if value else ""


def _history_source(item):
    meta = item.get("meta", {})
    return (str(item.get("provider") or meta.get("provider") or ""),
            str(item.get("link") or ""))


def _history_legacy_identity(item, item_type):
    tmdb_id = _history_tmdb_id(item.get("meta", {}))
    if tmdb_id:
        return "id", tmdb_id
    if item_type in ("movie", "episode"):
        return ("source",) + _history_source(item)
    return ("no_id",)


def _history_show_key(meta):
    tmdb_id = _history_tmdb_id(meta)
    return ("id", tmdb_id) if tmdb_id else ("title", meta.get("tv_show_title", "Neznámý seriál"))


def _history_entries(value):
    """Ignore malformed rows for display without changing stored history."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict) and isinstance(item.get('meta'), dict)]


def _history_tmdb_details(value):
    return isinstance(value, dict) and bool(value) and 'status_code' not in value and value.get('success') is not False


def _fill_history_item(list_item, props, media_type, client):
    """Use the TMDB renderer when available, otherwise retain basic Kodi metadata."""
    if client:
        try:
            client.fill_list_item(list_item, props, media_type)
            return
        except Exception as exc:
            log(f'PLAYBACK HISTORY - Nelze doplnit metadata: {type(exc).__name__}', xbmc.LOGWARNING)
    try:
        info = list_item.getVideoInfoTag()
        info.setMediaType('tvshow' if media_type in ('tv', 'show', 'tvshow') else media_type)
        if props.get('tmdb_id'):
            info.setUniqueIDs({'tmdb': str(props['tmdb_id'])})
        for key, setter in (('title', 'setTitle'), ('plot', 'setPlot'),
                            ('tv_show_title', 'setTvShowTitle'), ('premiered', 'setPremiered')):
            if isinstance(props.get(key), str) and props[key]:
                getattr(info, setter)(props[key])
        for key, setter in (('season', 'setSeason'), ('episode', 'setEpisode'), ('year', 'setYear')):
            if props.get(key) is not None and str(props[key]).isdigit():
                getattr(info, setter)(int(props[key]))
        art = {key: props[key] for key in ('poster', 'fanart', 'thumb', 'clearlogo')
               if isinstance(props.get(key), str) and props[key]}
        if art:
            list_item.setArt(art)
    except Exception as exc:
        log(f'PLAYBACK HISTORY - Základní metadata nejsou dostupná: {type(exc).__name__}', xbmc.LOGWARNING)


def playback_history(plugin_instance, is_widget=False):

    """
    PLUGIN :: PLAYBACK HISTORY
    -- Zobrazí historii funkce PLAYBACK  ( Nyní z SQL cache ).
    """

    try:
        if is_widget:
            from resources.lib import catalog_widgets
            history = [{'meta': row} for row in catalog_widgets.user_rows(plugin_instance.addon, 'playback_history') or []]
        else:
            history = _history_entries(cache_manager.user_data_get("playback_history"))
    except Exception:
        history = []

    if not history:
        if not is_widget:
            notify_info("INFO ŽÁDNÁ HISTORIE PŘEHRÁVÁNÍ", category="PLAYBACK")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
        return

    from collections import defaultdict
    shows_dict = defaultdict(list)
    movies = []

    for item in history:
        meta = item.get("meta", {})
        media_type = meta.get("media_type", "movie")
        if media_type == "episode":
            key = _history_show_key(meta)
            try:
                hash(key)
            except TypeError:
                continue
            shows_dict[key].append(item)
        else:
            movies.append(item)

    if is_widget:
        card_limit = catalog_widgets.limit(plugin_instance.addon)
        shows_dict = dict(list(shows_dict.items())[:card_limit])
        movies = movies[:max(0, card_limit - len(shows_dict))]

    items_to_fetch = []

    for entries in shows_dict.values():
        tmdb_id = entries[0].get("meta", {}).get("tmdb_id")
        if tmdb_id: items_to_fetch.append(('tv', tmdb_id))

    for item in movies:
        meta = item.get("meta", {})
        tmdb_id = meta.get("tmdb_id")
        if tmdb_id: items_to_fetch.append(('movie', tmdb_id))

    def _fetch_meta_worker(item):
        m_type, m_id = item
        client = plugin_instance.tmdb_client
        if not client: return
        try:
            return client._fetch(f"{m_type}/{m_id}", params={'append_to_response': 'credits'},
                                 cache_key=f"{m_type}_{m_id}", _cache_validator=_history_tmdb_details)
        except Exception:
            return None

    fetched = {}
    if is_widget and plugin_instance.tmdb_client:
        widget_art = {
            (kind, str(ident)): {'media_type': kind, 'tmdb_id': ident}
            for kind, ident in items_to_fetch
        }
        plugin_instance.tmdb_client.preload_artwork(widget_art.values())
    else:
        widget_art = {}
    if not is_widget and items_to_fetch and plugin_instance.tmdb_client:
        unique = {(kind, str(ident)): (kind, ident) for kind, ident in items_to_fetch}
        max_workers = get_threadpool(10)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            fetched = dict(zip(unique, executor.map(_fetch_meta_worker, unique.values())))

    for entries in shows_dict.values():
        first_meta = entries[0].get("meta", {})
        show_title = first_meta.get("tv_show_title", "Neznámý seriál")
        tmdb_id = first_meta.get("tmdb_id")

        show_data_raw = fetched.get(('tv', str(tmdb_id)))

        props = None
        if _history_tmdb_details(show_data_raw):
            try:
                props = plugin_instance.tmdb_client._build_metadata_props(show_data_raw, 'tv')
            except Exception:
                pass
        if not isinstance(props, dict) or not props:
            props = {
                'title': show_title,
                'tmdb_id': tmdb_id,
                'poster': first_meta.get("poster"),
                'fanart': first_meta.get("fanart"),
                'clearlogo': first_meta.get('clearlogo') or widget_art.get(('tv', str(tmdb_id)), {}).get('clearlogo'),
                'genre': first_meta.get('genre'),
                'studio': first_meta.get('studio'),
                'media_type': 'tv'
            }

        list_item = xbmcgui.ListItem(label=props.get('title', show_title))
        list_item.setProperty("IsPlayable", "false")
        _fill_history_item(list_item, props, 'tvshow', plugin_instance.tmdb_client)

        status = show_data_raw.get("status") if _history_tmdb_details(show_data_raw) else None
        if status:
            list_item.setProperty("status", status)
            list_item.getVideoInfoTag().setTvShowStatus(status)

        context_menu = _get_context_menu(
            'playback_history_show',
            history_title=show_title,
            addon=plugin_instance.addon,
            title=props.get('title', show_title),
            tmdb_id=tmdb_id,
            media_type='tv',
            year=props.get("year", ""),
            poster=props.get("poster", ""),
            plot=props.get("plot", ""),
            props=props
        )
        list_item.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

        url = get_url(action="playback_show_history", show_title=show_title,
                      tmdb_id=tmdb_id or '', history_no_id='' if tmdb_id else '1')
        xbmcplugin.addDirectoryItem(plugin_instance.handle, url, list_item, isFolder=True)

    for item in movies:
        meta = item.get("meta", {})
        link = item.get("link") or ""
        tmdb_id = meta.get("tmdb_id")

        movie_data_raw = fetched.get(('movie', str(tmdb_id)))

        props = None
        if _history_tmdb_details(movie_data_raw):
            try:
                props = plugin_instance.tmdb_client._build_metadata_props(movie_data_raw, 'movie')
            except Exception:
                pass
        if not isinstance(props, dict) or not props:
            props = meta.copy()
            props['media_type'] = 'movie'
            if not props.get('clearlogo'):
                props['clearlogo'] = widget_art.get(('movie', str(tmdb_id)), {}).get('clearlogo')

        label = props.get("title", "Neznámý titul")
        list_item = xbmcgui.ListItem(label=label)
        list_item.setProperty("IsPlayable", "true")
        _fill_history_item(list_item, props, 'movie', plugin_instance.tmdb_client)

        context_menu = _get_context_menu(
            'playback_history_movie',
            history_title=meta.get('title', label),
            addon=plugin_instance.addon,
            title=props.get('title', label),
            tmdb_id=tmdb_id,
            media_type='movie',
            year=props.get("year", ""),
            poster=props.get("poster", ""),
            plot=props.get("plot", ""),
            props=props,
            provider=meta.get('provider', ''),
            history_provider=item.get('provider') or meta.get('provider') or '',
            video_link=link,
            source_title=meta.get("source_title") or meta.get("title"),
        )
        list_item.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

        url = get_url(action="find_sources", meta=json.dumps(meta))
        xbmcplugin.addDirectoryItem(plugin_instance.handle, url, list_item, isFolder=True)

    xbmcplugin.setContent(plugin_instance.handle, "movies")
    if is_widget:
        from resources.lib.af3_widgets import add_more

        add_more(plugin_instance.handle, len(shows_dict) + len(movies))
    else:
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "playback_history")

    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)



def playback_show_history(params, plugin_instance):

    """
    PLUGIN :: PLAYBACK SHOW HISTORY
    -- Zobrazí historii funkce PLAYBACK  ( epizody seriálu ).
    """

    show_title = params["show_title"]

    try:
        history = _history_entries(cache_manager.user_data_get("playback_history"))
    except Exception:
        history = []

    tmdb_id = params.get("tmdb_id") or ""
    no_id_only = params.get("history_no_id") == "1"
    episodes = [
        item
        for item in history
        if item["meta"].get("media_type") == "episode"
        and (_history_tmdb_id(item["meta"]) == str(tmdb_id) if tmdb_id else
             item["meta"].get("tv_show_title", "Neznámý seriál") == show_title
             and (not no_id_only or not _history_tmdb_id(item["meta"])))
    ]
    valid_episodes = []
    for item in episodes:
        meta = item['meta']
        try:
            int(meta.get('season') or 0)
            int(meta.get('episode') or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        valid_episodes.append(item)
    episodes = valid_episodes

    def _fetch_ep_worker(item):
        meta = item.get("meta", {})
        tmdb_id = meta.get("tmdb_id")
        s = meta.get("season")
        e = meta.get("episode")
        if tmdb_id and s is not None and e is not None and str(s) and str(e):
            try:
                # Use the same parameter-sensitive cache as TMDBHelper and playlists.
                return plugin_instance.tmdb_client._fetch(
                    f"tv/{tmdb_id}/season/{s}/episode/{e}", params={'append_to_response': 'credits'},
                    _cache_validator=_history_tmdb_details)
            except Exception:
                return None

    fetched = {}
    if episodes and plugin_instance.tmdb_client:
        unique = {}
        for item in episodes:
            meta = item['meta']
            key = tuple(str(meta.get(name)) for name in ('tmdb_id', 'season', 'episode'))
            unique.setdefault(key, item)
        max_workers = get_threadpool(10)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            fetched = dict(zip(unique, executor.map(_fetch_ep_worker, unique.values())))

    for item in episodes:
        meta = item.get("meta", {})
        link = item.get("link") or ""
        media_type = meta.get("media_type", "episode")

        tmdb_id = meta.get("tmdb_id")
        season = meta.get("season")
        episode = meta.get("episode")

        episode_data_raw = fetched.get(tuple(str(meta.get(name)) for name in ('tmdb_id', 'season', 'episode')))

        props = None
        if _history_tmdb_details(episode_data_raw):
            try:
                props = plugin_instance.tmdb_client._build_metadata_props(episode_data_raw, 'episode')
                if isinstance(props, dict) and props:
                    props['tv_show_title'] = meta.get("tv_show_title")
                    props['tmdb_id'] = tmdb_id
                    props['season'] = season
                    props['episode'] = episode
            except Exception:
                pass
        if not isinstance(props, dict) or not props:
            props = meta.copy()
            props['media_type'] = 'episode'

        ep_name = props.get("title", meta.get("title", "Neznámý titul"))
        label = f"S{int(season or 0):02d}E{int(episode or 0):02d} - {ep_name}"

        list_item = xbmcgui.ListItem(label=label)
        list_item.setProperty("IsPlayable", "true")

        _fill_history_item(list_item, props, 'episode', plugin_instance.tmdb_client)

        # --- CONTEXT MENU Z CENTRALIZACE

        context_menu = _get_context_menu(
            'playback_show_episodes',
            addon=plugin_instance.addon,
            title=ep_name,
            tmdb_id=tmdb_id,
            media_type='episode',
            year=props.get("year", ""),
            poster=props.get("poster", ""),
            plot=props.get("plot", ""),
            props=props,
            continue_meta=meta,
            show_title=show_title,
            season=str(season),
            episode=str(episode),
            provider=meta.get('provider', ''),
            history_provider=item.get('provider') or meta.get('provider') or '',
            video_link=link,
            source_title=meta.get("source_title") or meta.get("title"),
        )
        list_item.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

        url = get_url(action="find_sources", meta=json.dumps(meta))
        xbmcplugin.addDirectoryItem(plugin_instance.handle, url, list_item, isFolder=True)

    xbmcplugin.setContent(plugin_instance.handle, "episodes")
    set_view_mode(plugin_instance.handle, plugin_instance.addon, "episodes", "episodes")
    xbmcplugin.endOfDirectory(plugin_instance.handle)


def search_tmdb_from_history(params, plugin_instance):

    """
    PLUGIN :: SEARCH TMDB FROM PLAYBACK HISTORY
    -- Hledá v historii TMDB.
    """

    show_title = params.get('show_title')
    tmdb_id = params.get('tmdb_id')

    if not show_title and not tmdb_id:
        notify_info("Chybný parametr: show_title nebo tmdb_id chybí")
        return

    tmdb_client = plugin_instance.tmdb_client
    if not tmdb_client:
        notify_info("TMDB klient není dostupný")
        return

    try:
        if tmdb_id:
            props = None
            try:
                details = tmdb_client.get_full_details('tv', tmdb_id)
                if details:
                    props = tmdb_client._build_metadata_props(details, 'tv')
            except Exception: pass

            if not props:
                props = {'tmdb_id': tmdb_id, 'media_type': 'tv', 'title': show_title or ''}

            meta_json = json.dumps(props, ensure_ascii=False)
            try:
                url = get_url(action='listing_tmdb_tv', tmdb_id=str(tmdb_id), meta=meta_json)
                xbmc.executebuiltin(f"Container.Update({url})")
                return
            except Exception:
                tmdb_client.show_tv_detail(tmdb_id, meta_json, None)
                return

        if show_title:
            url = get_url(action='search_tmdb', name=show_title, type='tv')
            xbmc.executebuiltin(f"RunPlugin({url})")
            return

    except Exception:
        notify_error('Chyba při dotazu TMDB')
    return


def remove_playback_item(params, plugin_instance):

    """
    PLUGIN :: PLAYBACK REMOVE ITEM
    -- Odstraní položku z historie  ( SQL cache ).
    """

    item_type = params.get("type")
    show_title_param = params.get("show_title")
    episode_season = params.get("season")
    episode_episode = params.get("episode")
    movie_title = params.get("movie_title")
    tmdb_id = str(params.get("tmdb_id") or "")
    no_id_only = params.get("history_no_id") == "1"
    source_match = item_type in ("movie", "episode") and no_id_only and params.get("history_source") == "1"
    source = (str(params.get("history_source_provider") or ""), str(params.get("history_source_link") or ""))
    title = movie_title if item_type == "movie" else show_title_param
    if item_type not in ("movie", "show", "episode") or (not tmdb_id and not title):
        return
    if source_match and not source[1]:
        return
    if item_type == "episode" and (episode_season in (None, "") or episode_episode in (None, "")):
        return

    ambiguous = [False]

    def update(history):
        matches = []
        for item in history or []:
            meta = item.get("meta", {})
            media_type = meta.get("media_type", "movie")
            if media_type != ("movie" if item_type == "movie" else "episode"):
                continue
            item_id = _history_tmdb_id(meta)
            item_title = meta.get("title") if item_type == "movie" else meta.get("tv_show_title", "Neznámý seriál")
            if tmdb_id:
                if item_id != tmdb_id:
                    continue
            elif item_title != title or (no_id_only and item_id):
                continue
            if source_match and _history_source(item) != source:
                continue
            if item_type == "episode" and (str(meta.get("season")) != str(episode_season) or
                                            str(meta.get("episode")) != str(episode_episode)):
                continue
            matches.append(item)
        if not matches:
            return cache_manager.NO_USER_DATA_CHANGE
        if not tmdb_id and (not no_id_only or item_type in ("movie", "episode")):
            identities = {_history_legacy_identity(item, item_type) for item in matches}
            if len(identities) > 1:
                ambiguous[0] = True
                return cache_manager.NO_USER_DATA_CHANGE
        matched_ids = {id(item) for item in matches}
        return [item for item in history if id(item) not in matched_ids]

    try:
        changed = cache_manager.user_data_update("playback_history", update)
    except cache_manager.CacheStorageError:
        return
    if ambiguous[0]:
        notify_error("Nelze jednoznačně určit položku k odebrání", category="PLAYBACK")
    if changed:
        cache_manager.safe_refresh()


def select_episode_stream(params, plugin_instance):
    series_name = params.get("series_name")
    season = params.get("season")
    episode = params.get("episode")

    if not all([series_name, season, episode]): return

    series_data = plugin_instance.series_manager.load_series_data(series_name)
    if not series_data: return

    try:
        ep_data = series_data["seasons"][str(season)][str(episode)]
        streams = ep_data.get("streams",[])
    except KeyError: return

    if not streams:
        notify_info("ŽÁDNÉ DALŠÍ STREAMY K DISPOZICI")
        return

    filter_enabled = plugin_instance.addon.getSettingBool("filter_display_title_manager")

    labels =[]
    for s in streams:
        color = Colors.LIMEGREEN if s.get("provider", "").lower().startswith("web") else Colors.ORANGE

        display_name = s['name']
        if filter_enabled:
            try:
                cleaned_title, _, _, _ = clean_display_title(s['name'])
                display_name = cleaned_title
            except Exception: pass

        label = f"[COLOR {color}][ {s.get('size','?')} ][/COLOR] {display_name}"
        labels.append(label)

    choice = xbmcgui.Dialog().select(f"○  ZVOLIT ZDROJ  ○[  S{season}E{episode}  ]", labels)
    if choice >= 0:
        plugin_instance.series_manager.update_active_stream(series_name, season, episode, choice)
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def search_series(params, plugin_instance):
    series_name = params.get("series_name")
    if not series_name:
        kb = xbmc.Keyboard("", f"[COLOR {Colors.ORANGE}]○  ZADEJTE NÁZEV SERIÁLU  ○[/COLOR]")
        kb.doModal()
        if not kb.isConfirmed() or not kb.getText().strip(): return
        series_name = kb.getText().strip()

    providers = plugin_instance.provider_manager.get_providers_to_search()
    plugin_instance.series_manager.search_series(series_name, providers)
    try:
        cache_manager.safe_refresh()
    except Exception:
        pass


def delete_episode(params, plugin_instance):
    if plugin_instance.series_manager.delete_episode(params.get("series_name"), params.get("season"), params.get("episode")):
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def delete_season(params, plugin_instance):
    if plugin_instance.series_manager.delete_season(params.get("series_name"), params.get("season")):
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def delete_series(params, plugin_instance):
    if plugin_instance.series_manager.delete_series(params.get("series_name")):
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def mark_episode_watched(params, plugin_instance):
    if plugin_instance.series_manager.mark_episode_watched(params.get("series_name"), params.get("season"), params.get("episode")):
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def mark_episode_unwatched(params, plugin_instance):
    if plugin_instance.series_manager.mark_episode_unwatched(params.get("series_name"), params.get("season"), params.get("episode")):
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass


def _watch_later_episode_coordinates(meta):
    """Use show ID plus season and episode, including season zero."""
    try:
        values = [str(meta.get(key, '')).strip() for key in ('season', 'episode')]
        if not all(value.isascii() and value.isdecimal() for value in values):
            return None
        season, episode = map(int, values)
        return (season, episode) if episode >= 1 else None
    except (TypeError, ValueError):
        return None


def add_to_watch_later(params, plugin_instance):

    """
    WATCH LATER :: ADD ITEM
    -- Přidá položku ze seznamu "CHCI VIDĚT".
    """

    meta_json = params.get('meta')
    if not meta_json:
        notify_error("Chybí metadata pro přidání", category="WATCH LATER")
        return

    try:
        meta = json.loads(meta_json)
        tmdb_id = meta.get('tmdb_id')
        media_type = meta.get('media_type')

        episode_coordinates = _watch_later_episode_coordinates(meta) if media_type == 'episode' else None

        def update(items):
            items = items or []
            if any(
                str(item.get('tmdb_id')) == str(tmdb_id)
                and item.get('media_type') == media_type
                and (media_type != 'episode' or _watch_later_episode_coordinates(item) == episode_coordinates)
                for item in items
            ):
                return cache_manager.NO_USER_DATA_CHANGE
            return [meta] + items

        if not cache_manager.user_data_update("watch_later", update):
            notify_info("INFO Položka již existuje", category="WATCH LATER")
            return

        notify_ok("Položka byla přidána", category="WATCH LATER")
        try:
            cache_manager.safe_refresh()
        except Exception:
            pass

    except Exception as e:
        log(f"WATCH LATER - Chyba při přidávání položky : {e}", xbmc.LOGERROR)
        notify_error("Chyba při přidávání položky", category="WATCH LATER")


def remove_from_watch_later(params, plugin_instance=None):

    """
    WATCH LATER :: REMOVE ITEM
    -- Odebere položku ze seznamu "CHCI VIDĚT".
    """

    tmdb_id = params.get('tmdb_id')
    media_type = params.get('media_type')

    if not tmdb_id:
        return

    ambiguous = [False]

    def update(items):
        items = items or []
        matches = [item for item in items
                   if str(item.get('tmdb_id')) == str(tmdb_id)
                   and item.get('media_type') == media_type]
        if media_type == 'episode':
            coordinates = _watch_later_episode_coordinates(params)
            if coordinates is None:
                # Older callers may supply only an ID. Do not guess among episodes.
                if len(matches) > 1 or any(params.get(key) not in (None, '') for key in ('season', 'episode')):
                    ambiguous[0] = True
                    return cache_manager.NO_USER_DATA_CHANGE
            else:
                matches = [item for item in matches if _watch_later_episode_coordinates(item) == coordinates]
        if not matches:
            return cache_manager.NO_USER_DATA_CHANGE
        return [item for item in items if item not in matches]

    if not cache_manager.user_data_update("watch_later", update):
        if ambiguous[0]:
            notify_error("Nelze určit epizodu k odebrání", category="WATCH LATER")
        return

    try:
        cache_manager.safe_refresh()
    except Exception:
        pass


def toggle_subscription(params, plugin_instance):

    """
    SUBSCRIPTION :: TOGGLE
    -- Přidá nebo odebere seriál ze seznamu odebíraných ( pro auto-download ).
    """

    tmdb_id = params.get("tmdb_id")
    title = params.get("title")

    if not tmdb_id: return

    subs = cache_manager.user_data_get("subscriptions") or[]

    exists = False
    for s in subs:
        if str(s.get("tmdb_id")) == str(tmdb_id):
            exists = True
            break

    if exists:
        subs =[s for s in subs if str(s.get("tmdb_id")) != str(tmdb_id)]
        notify_info(f"Odběr zrušen: {title}", category="SUBSCRIPTION")
    else:
        subs.append({"tmdb_id": tmdb_id, "title": title})
        notify_ok(f"Odběr aktivní: {title}", category="SUBSCRIPTION")

    cache_manager.user_data_set("subscriptions", subs)
    try:
        cache_manager.safe_refresh()
    except Exception:
        pass


def play_context_item(params, plugin_instance):

    """
    CONTEXT MENU :: PLAY
    -- Spustí přehrávání položky z kontextového menu Kodi knihovny.
    """

    tmdb_id = xbmc.getInfoLabel("ListItem.Property(tmdb_id)")
    db_type = xbmc.getInfoLabel("ListItem.DBType")
    title = xbmc.getInfoLabel("ListItem.Title")
    year = xbmc.getInfoLabel("ListItem.Year")
    season = xbmc.getInfoLabel("ListItem.Season")
    episode = xbmc.getInfoLabel("ListItem.Episode")
    tv_show_title = xbmc.getInfoLabel("ListItem.TVShowTitle")

    meta = {
        "tmdb_id": tmdb_id,
        "title": title,
        "year": year,
        "media_type": "episode" if db_type == "episode" else "movie"
    }

    if db_type == "episode":
        meta["season"] = season
        meta["episode"] = episode
        meta["tv_show_title"] = tv_show_title

    if tmdb_id:
        find_meta_and_resolve({"meta": json.dumps(meta)}, plugin_instance)
    else:
        search(title, plugin_instance, resolve_first=True)



# ===========================  PRE-EMPTIVE  ============================ #
# ---------------------------------------------------------------------- #



def pre_emptive_search(params, plugin_instance):

    """
    PRE-EMPTIVE :: SEARCH
    -- Vyhledá zdroje na pozadí a uloží je do cache pro okamžité použití.
    """

    import xbmc
    import xbmcgui

    from resources.lib.utils_notification import notify_ok, notify_info, notify_error
    from resources.lib.utils_logging import log
    from resources.lib.utils_theme import Colors


    meta_json = params.get("meta")
    if not meta_json: return

    try:
        meta = json.loads(meta_json)
        if meta.get("media_type") != "episode":
            log("PRE-EMPTIVE SEARCH - Pouze pro epizody", xbmc.LOGINFO)
            notify_info(f"ACTION ONLY FOR EPISODES", category="EMPTIVE", time=5000)
            return

        import threading
        import time
        thread = threading.Thread(target=_perform_pre_emptive_search, args=(meta, plugin_instance, time.time()))
        thread.start()

        log("PRE-EMPTIVE SEARCH - VLÁKNO SPUŠTĚNO", xbmc.LOGINFO)
        notify_info(f"ACTION FIBER STARTED", category="EMPTIVE", time=5000)

    except Exception as e:
        log(f"PRE-EMPTIVE SEARCH - Chyba inicializace : {e}", xbmc.LOGERROR)
        notify_error(f"ACTION INITIALIZATION ERROR - {e}", category="EMPTIVE", time=5000)



def _perform_pre_emptive_search(meta, plugin_instance, started_at=None):

    """
    PRE-EMPTIVE :: PERFORM SEARCH
    -- Provede skutečné vyhledávání zdrojů pro další epizodu na pozadí.
    """

    import xbmc
    import time
    from resources.lib.utils_logging import log
    from resources.lib import cache_manager

    try:
        if started_at is None:
            started_at = time.time()
        next_ep_meta = meta

        tv_show_title = next_ep_meta.get("tv_show_title", "")
        season = int(next_ep_meta.get("season", 0))
        episode = int(next_ep_meta["episode"])

        query = f"{tv_show_title} S{season:02d}E{episode:02d}"

        log(f"PRE-EMPTIVE SEARCH - HLEDÁM : {query}", xbmc.LOGINFO)
        notify_info(f"ACTION SEARCHING : {query}", category="EMPTIVE", time=5000)

        scope = source_scope(plugin_instance.addon, plugin_instance.provider_manager)
        providers = plugin_instance.provider_manager.get_providers_to_search()

        if not providers:
            log("PRE-EMPTIVE SEARCH - Žádní providers k dispozici", xbmc.LOGWARNING)
            notify_info(f"ACTION NO PROVIDERS", category="EMPTIVE", time=5000)
            return

        results = _search_providers_parallel(query, providers, apply_filters=False,
                                             sort_priority=plugin_instance.addon.getSetting("multi_provider_sort"))

        if getattr(results, 'complete', True) is False:
            log("PRE-EMPTIVE SEARCH - Neúplné výsledky; cache nebyla uložena", xbmc.LOGWARNING)
            return

        if not results:
            log(f"PRE-EMPTIVE SEARCH - Žádné výsledky pro: {query}", xbmc.LOGWARNING)
            notify_info(f"ACTION MISSING : {query}", category="EMPTIVE", time=5000)
            return

        if scope != source_scope(plugin_instance.addon, plugin_instance.provider_manager):
            log("PRE-EMPTIVE SEARCH - Nastavení poskytovatele se během hledání změnilo; cache nebyla uložena", xbmc.LOGINFO)
            return

        cache_key = f"preemptive_{meta['tmdb_id']}_S{season:02d}E{episode:02d}"

        age = time.time() - started_at
        if not 0 <= age < 1800:
            log("PRE-EMPTIVE SEARCH - Výsledek je zastaralý; cache nebyla uložena", xbmc.LOGINFO)
            return
        saved = cache_manager.cache_set_preemptive_if_newer(cache_key, {
            "query": query,
            "results": results,
            "timestamp": started_at,
            "meta": next_ep_meta,
            "source_scope": scope
        }, started_at)
        if not saved:
            log("PRE-EMPTIVE SEARCH - Novější cache nebo chyba zápisu; výsledek nebyl uložen", xbmc.LOGINFO)
            return

        log(f"PRE-EMPTIVE SEARCH - DOKONČENO : {len(results)} zdrojů uloženo do cache klíče: {cache_key}", xbmc.LOGINFO)
        notify_info(f"ACTION COMPLETED - {len(results)}", category="EMPTIVE", time=5000)


    except Exception as e:
        log(f"PRE-EMPTIVE SEARCH - Chyba při vyhledávání: {e}", xbmc.LOGERROR)
        notify_error(f"ACTION ERROR - {e}", category="EMPTIVE", time=5000)



# ==============================  STREMIO  ============================= #
# ---------------------------------------------------------------------- #



def stremio_submenu(params, plugin_instance):

    """
    STREMIO BRIDGE :: SUBMENU
    -- Vytvoří standardní Kodi složku pro výběr.
    """

    menu_type = params.get("menu_type")
    items = []

    if menu_type == "dabing":
        items = [
            ("FILMY S DABINGEM (VŠECHNY)", get_url(action="stremio_items", cat_id="czdabing_movies", cat_type="movie", skip=0), Icons.MOVIE, "[COLOR orange]Všechny filmy s potvrzeným českým dabingem[/COLOR]"),
            ("FILMY S DABINGEM (ŽÁNRY)", get_url(action="stremio_genres_menu", cat_id="czdabing_movies", cat_type="movie"), Icons.GENTRE, "[COLOR orange]Filmy s dabingem rozdělené podle žánru[/COLOR]"),
            ("SERIÁLY S DABINGEM (VŠECHNY)", get_url(action="stremio_items", cat_id="czdabing_series", cat_type="series", skip=0), Icons.TVSHOW, "[COLOR orange]Všechny seriály s potvrzeným českým dabingem[/COLOR]"),
            ("SERIÁLY S DABINGEM (ŽÁNRY)", get_url(action="stremio_genres_menu", cat_id="czdabing_series", cat_type="series"), Icons.GENTRE, "[COLOR orange]Seriály s dabingem rozdělené podle žánru[/COLOR]")
        ]
    elif menu_type == "charts":
        items = [
            ("FILMOVÉ ŽEBŘÍČKY", get_url(action="list_stremio_catalogs", cat_type="movie", cat_group="charts"), Icons.MOVIE, "[COLOR orange]PROCHÁZET NEJNAVŠTĚVOVANĚJŠÍ A TRENDY FILMY[/COLOR]"),
            ("SERIÁLOVÉ ŽEBŘÍČKY", get_url(action="list_stremio_catalogs", cat_type="series", cat_group="charts"), Icons.TVSHOW, "[COLOR orange]PROCHÁZET NEJNAVŠTĚVOVANĚJŠÍ A TRENDY SERIÁLY[/COLOR]")
        ]
    elif menu_type == "csfd_vod":
        items = [
            ("ČSFD : FILMY STARTUJÍ NA VOD", get_url(action="stremio_items", cat_id="vod_starting_movies", cat_type="movie", skip=0), Icons.MOVIE, "[COLOR orange]Nové filmy startující na VOD službách dle ČSFD[/COLOR]"),
            ("ČSFD : SERIÁLY STARTUJÍ NA VOD", get_url(action="stremio_items", cat_id="vod_starting_series", cat_type="series", skip=0), Icons.TVSHOW, "[COLOR orange]Nové seriály startující na VOD službách dle ČSFD[/COLOR]"),
            ("ČSFD : NEJNAVŠTĚVOVANĚJŠÍ FILMY", get_url(action="stremio_items", cat_id="most_visited_movies", cat_type="movie", skip=0), Icons.MOVIE, "[COLOR orange]Aktuálně nejnavštěvovanější filmy na ČSFD[/COLOR]"),
            ("ČSFD : NEJNAVŠTĚVOVANĚJŠÍ SERIÁLY", get_url(action="stremio_items", cat_id="most_visited_series", cat_type="series", skip=0), Icons.TVSHOW, "[COLOR orange]Aktuálně nejnavštěvovanější seriály na ČSFD[/COLOR]")
        ]
    elif menu_type == "imdb":
        items = [
            ("IMDB : NEJPOPULÁRNĚJŠÍ FILMY", get_url(action="stremio_items", cat_id="imdb_popular_movies", cat_type="movie", skip=0), Icons.MOVIE, "[COLOR orange]Populární filmy podle IMDB[/COLOR]"),
            ("IMDB : FILMY PODLE ŽÁNRU", get_url(action="stremio_genres_menu", cat_id="imdb_popular_movies", cat_type="movie"), Icons.GENTRE, "[COLOR orange]Filtrovat IMDB filmy podle žánru[/COLOR]"),
            ("IMDB : NEJPOPULÁRNĚJŠÍ SERIÁLY", get_url(action="stremio_items", cat_id="imdb_popular_series", cat_type="series", skip=0), Icons.TVSHOW, "[COLOR orange]Populární seriály podle IMDB[/COLOR]"),
            ("IMDB : SERIÁLY PODLE ŽÁNRU", get_url(action="stremio_genres_menu", cat_id="imdb_popular_series", cat_type="series"), Icons.GENTRE, "[COLOR orange]Filtrovat IMDB seriály podle žánru[/COLOR]")
        ]
    elif menu_type == "studios":
        items = [
            ("FILMOVÁ STUDIA", get_url(action="list_stremio_catalogs", cat_type="movie", cat_group="studios"), Icons.MOVIE, "[COLOR orange]KOLEKCE: DISNEY, MARVEL, PIXAR, DC, LUCASFILM A DALŠÍ[/COLOR]"),
            ("SERIÁLOVÁ STUDIA", get_url(action="list_stremio_catalogs", cat_type="series", cat_group="studios"), Icons.TVSHOW, "[COLOR orange]KOLEKCE: DISNEY, MARVEL, PIXAR, DC, LUCASFILM A DALŠÍ[/COLOR]")
        ]
    elif menu_type == "vod":
        items = [
            ("FILMY Z VOD", get_url(action="list_stremio_catalogs", cat_type="movie", cat_group="vod"), Icons.MOVIE, "[COLOR orange]OBSAH Z NETFLIX, HBO MAX, APPLE TV+, AMAZON...[/COLOR]"),
            ("SERIÁLY Z VOD", get_url(action="list_stremio_catalogs", cat_type="series", cat_group="vod"), Icons.TVSHOW, "[COLOR orange]OBSAH Z NETFLIX, HBO MAX, APPLE TV+, AMAZON...[/COLOR]")
        ]
    elif menu_type == "search":
        items = [
            ("HLEDAT FILM", get_url(action="stremio_search_action", cat_type="movie"), Icons.SEARCH_MOVIE, "[COLOR orange]NATIVNÍ VYHLEDÁVÁNÍ FILMŮ V KATALOGU STREMIO[/COLOR]"),
            ("HLEDAT SERIÁL", get_url(action="stremio_search_action", cat_type="series"), Icons.SEARCH_TVSHOW, "[COLOR orange]NATIVNÍ VYHLEDÁVÁNÍ SERIÁLŮ V KATALOGU STREMIO[/COLOR]")
        ]

    for label, url, icon, plot in items:
        li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]{label}")
        li.setArt({"icon": icon})
        li.getVideoInfoTag().setPlot(plot)

        # TOTO JE KLÍČ PROTI ZACYKLENÍ: Hledání musí běžet jako skript (isFolder=False)

        is_folder = False if menu_type == "search" else True
        if not is_folder:
            li.setProperty("IsPlayable", "false")

        xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, isFolder=is_folder)

    xbmcplugin.setContent(plugin_instance.handle, "files")
    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)


def stremio_search_action(params, plugin_instance):

    """
    STREMIO BRIDGE :: SEARCH ACTION
    -- Skript, který vyvolá klávesnici a teprve po potvrzení otevře složku s výsledky.
    """

    cat_type = params.get("cat_type", "movie")
    cat_id = "search_movies" if cat_type == "movie" else "search_series"

    kb = xbmc.Keyboard("", f"[COLOR {Colors.ORANGE}]○  ZADEJTE HLEDANÝ NÁZEV  ○[/COLOR]")
    kb.doModal()

    # Pokud uživatel text potvrdí, přesměrujeme ho do složky s výsledky

    if kb.isConfirmed() and kb.getText().strip():
        query = kb.getText().strip()
        url = get_url(action="stremio_items", cat_id=cat_id, cat_type=cat_type, skip=0, query=query)
        xbmc.executebuiltin(f"Container.Update({url})")

    # Pokud uživatel zmáčkne ESC (Zrušit), skript prostě skončí (Kodi neudělá nic, klávesnice zmizí).

    return


def _get_stremio_manifest(plugin_instance, addon_url=None):
    addon_url = addon_url or plugin_instance.addon.getSettingString("stremio_manifest_url").strip()
    if not addon_url or "manifest.json" not in addon_url:
        log("STREMIO MANIFEST - Neplatná URL manifestu", xbmc.LOGWARNING)
        return None, addon_url

    cache_key = "stremio_manifest_" + hashlib.sha256(addon_url.encode("utf-8")).hexdigest()
    manifest = cache_manager.cache_get("STREMIO", cache_key)
    if not manifest:
        response = safe_get(plugin_instance.session, addon_url, timeout=12)
        if not response or response.status_code != 200:
            return None, addon_url
        try:
            manifest = response.json()
            cache_manager.cache_set("STREMIO", cache_key, manifest)
        except Exception as e:
            log(f"STREMIO MANIFEST - CHYBA JSON: {e}", xbmc.LOGERROR)
            return None, addon_url
    return manifest, addon_url


def list_stremio_genres(params, plugin_instance):
    cat_id = params.get("cat_id")
    cat_type = params.get("cat_type", "movie")
    manifest, addon_url = _get_stremio_manifest(plugin_instance)
    if not manifest:
        notify_error("ERROR Nelze načíst Stremio manifest", category="STREMIO")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
        return

    genres = []
    catalog_name = "Katalog"
    for catalog in manifest.get("catalogs", []):
        if catalog.get("id") == cat_id:
            catalog_name = catalog.get("name", catalog_name)
            genre_extra = next((extra for extra in (catalog.get("extra") or []) if extra.get("name") == "genre"), {})
            genres = genre_extra.get("options", []) or []
            break

    if not genres:
        notify_info("Tento katalog nemá dostupné žánry", category="STREMIO")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
        return

    for genre in genres:
        genre = str(genre)
        li = xbmcgui.ListItem(label=f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]{genre.upper()}")
        li.setArt({"icon": Icons.MOVIE if cat_type == "movie" else Icons.TVSHOW})
        li.getVideoInfoTag().setPlot(f"[COLOR orange]{catalog_name} : {genre}[/COLOR]")
        url = get_url(action="stremio_items", cat_id=cat_id, cat_type=cat_type, genre=genre, skip=0, addon_url=addon_url)
        xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, isFolder=True)

    set_view_mode(plugin_instance.handle, plugin_instance.addon, "files", "movies_submenu")
    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)


def list_stremio_catalogs(params, plugin_instance):

    """
    STREMIO BRIDGE :: VOD MANIFEST
    -- Načte služby, studia a žebříčky z manifestu Stremio addonu.
    -- Manifest je nyní bezpečně cachován přes cache_manager!
    """

    cat_type_filter = params.get("cat_type", "movie")
    cat_group = params.get("cat_group", "vod")

    addon_url = plugin_instance.addon.getSettingString("stremio_manifest_url").strip()
    if not addon_url:
        addon_url = "https://katalog.streamstr.stream/eyJtb3ZpZXNfbmFtZSI6IsSMRVNLw50gREFCSU5HICA6OiAgRklMTVkiLCJzZXJpZXNfbmFtZSI6IsSMRVNLw50gREFCSU5HICA6OiAgU0VSScOBTFkiLCJzb3J0X2J5X3llYXIiOiJ0cnVlIiwic29ydF9vcmRlciI6Im1vdmllc19maXJzdCIsInByb3ZpZGVyX2RhdGEiOlsxLDIsNCw4LDExLDEzLDE4LDE5LDIxLDI0XSwiY3pkYWJpbmdfbW92aWVzX2VuYWJsZWQiOnRydWUsImN6ZGFiaW5nX3Nlcmllc19lbmFibGVkIjp0cnVlLCJhb21kYl9wb3N0ZXJzX2VuYWJsZWQiOmZhbHNlLCJtb3N0X3Zpc2l0ZWRfbW92aWVzX2VuYWJsZWQiOnRydWUsIm1vc3RfdmlzaXRlZF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwibW9zdF92aXNpdGVkX21vdmllc19uYW1lIjoixIxTRkQ6IE5lam5hdsWhdMSbdm92YW7Em2rFocOtIiwibW9zdF92aXNpdGVkX3Nlcmllc19uYW1lIjoixIxTRkQ6IE5lam5hdsWhdMSbdm92YW7Em2rFocOtIiwicG9wdWxhcl9tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwicG9wdWxhcl9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwidHJlbmRpbmdfbW92aWVzX2VuYWJsZWQiOnRydWUsInRyZW5kaW5nX3Nlcmllc19lbmFibGVkIjp0cnVlLCJzdHVkaW9fY29sbGVjdGlvbl9lbmFibGVkIjpmYWxzZSwibHVjYXNmaWxtX21vdmllc19lbmFibGVkIjp0cnVlLCJsdWNhc2ZpbG1fc2VyaWVzX2VuYWJsZWQiOnRydWUsIndhbHRfZGlzbmV5X21vdmllc19lbmFibGVkIjp0cnVlLCJ3YWx0X2Rpc25leV9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwicGl4YXJfbW92aWVzX2VuYWJsZWQiOnRydWUsInBpeGFyX3Nlcmllc19lbmFibGVkIjp0cnVlLCJwYXJhbW91bnRfbW92aWVzX2VuYWJsZWQiOnRydWUsInBhcmFtb3VudF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwiY29sdW1iaWFfbW92aWVzX2VuYWJsZWQiOnRydWUsImNvbHVtYmlhX3Nlcmllc19lbmFibGVkIjp0cnVlLCJ1bml2ZXJzYWxfbW92aWVzX2VuYWJsZWQiOnRydWUsInVuaXZlcnNhbF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwid2FybmVyX2Jyb3NfbW92aWVzX2VuYWJsZWQiOnRydWUsIndhcm5lcl9icm9zX3Nlcmllc19lbmFibGVkIjp0cnVlLCJtYXJ2ZWxfc3R1ZGlvc19tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwibWFydmVsX3N0dWRpb3Nfc2VyaWVzX2VuYWJsZWQiOnRydWUsImRyZWFtd29ya3NfbW92aWVzX2VuYWJsZWQiOnRydWUsImRyZWFtd29ya3Nfc2VyaWVzX2VuYWJsZWQiOnRydWUsImxlZ2VuZGFyeV9tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwibGVnZW5kYXJ5X3Nlcmllc19lbmFibGVkIjp0cnVlLCJkY19lbnRlcnRhaW5tZW50X21vdmllc19lbmFibGVkIjp0cnVlLCJkY19lbnRlcnRhaW5tZW50X3Nlcmllc19lbmFibGVkIjp0cnVlLCJzZWFyY2hfY2F0YWxvZ19lbmFibGVkIjp0cnVlLCJwb3B1bGFyX21vdmllc19uYW1lIjoiUE9QVUzDgVJOw40iLCJwb3B1bGFyX3Nlcmllc19uYW1lIjoiUE9QVUzDgVJOw40iLCJ0cmVuZGluZ19tb3ZpZXNfbmFtZSI6IlRSRU5EWSIsInRyZW5kaW5nX3Nlcmllc19uYW1lIjoiVFJFTkRZIiwic3R1ZGlvX2NvbGxlY3Rpb25fbmFtZSI6IlNUVURJQSIsImx1Y2FzZmlsbV9tb3ZpZXNfbmFtZSI6IkxVQ0FTRklMTSIsImx1Y2FzZmlsbV9zZXJpZXNfbmFtZSI6IkxVQ0FTRklMTSIsIndhbHRfZGlzbmV5X21vdmllc19uYW1lIjoiV0FMVCBESVNORVkgUElDVFVSRVMiLCJ3YWx0X2Rpc25leV9zZXJpZXNfbmFtZSI6IldBTFQgRElTTkVZIFBJQ1RVUkVTIiwicGl4YXJfbW92aWVzX25hbWUiOiJQSVhBUiIsInBpeGFyX3Nlcmllc19uYW1lIjoiUElYQVIiLCJwYXJhbW91bnRfbW92aWVzX25hbWUiOiJQQVJBTU9VTlQgUElDVFVSRVMiLCJwYXJhbW91bnRfc2VyaWVzX25hbWUiOiJQQVJBTU9VTlQgUElDVFVSRVMiLCJjb2x1bWJpYV9tb3ZpZXNfbmFtZSI6IkNPTFVNQklBIFBJQ1RVUkVTIiwiY29sdW1iaWFfc2VyaWVzX25hbWUiOiJDT0xVTUJJQSBQSUNUVVJFUyIsInVuaXZlcnNhbF9tb3ZpZXNfbmFtZSI6IlVOSVZFUlNBTCBQSUNUVVJFUyIsInVuaXZlcnNhbF9zZXJpZXNfbmFtZSI6IlVOSVZFUlNBTCBQSUNUVVJFUyIsIndhcm5lcl9icm9zX21vdmllc19uYW1lIjoiV0FSTkVSIEJST1MuIiwid2FybmVyX2Jyb3Nfc2VyaWVzX25hbWUiOiJXQVJORVIgQlJPUy4iLCJtYXJ2ZWxfc3R1ZGlvc19tb3ZpZXNfbmFtZSI6Ik1BUlZFTCBTVFVESU9TIiwibWFydmVsX3N0dWRpb3Nfc2VyaWVzX25hbWUiOiJNQVJWRUwgU1RVRElPUyIsImRyZWFtd29ya3NfbW92aWVzX25hbWUiOiJEUkVBTVdPUktTIEFOSU1BVElPTiIsImRyZWFtd29ya3Nfc2VyaWVzX25hbWUiOiJEUkVBTVdPUktTIEFOSU1BVElPTiIsImxlZ2VuZGFyeV9tb3ZpZXNfbmFtZSI6IkxFR0VOREFSWSBQSUNUVVJFUyIsImxlZ2VuZGFyeV9zZXJpZXNfbmFtZSI6IkxFR0VOREFSWSBQSUNUVVJFUyIsImRjX2VudGVydGFpbm1lbnRfbW92aWVzX25hbWUiOiJEQyBFTlRFUlRBSU5NRU5UIiwiZGNfZW50ZXJ0YWlubWVudF9zZXJpZXNfbmFtZSI6IkRDIEVOVEVSVEFJTk1FTlQiLCJzZWFyY2hfY2F0YWxvZ19uYW1lIjoiU0VBUkNIIE1BTklGRVNUIiwiY2F0YWxvZ19vcmRlciI6WyJtb3ZpZTpjemRhYmluZ19tb3ZpZXMiLCJzZXJpZXM6Y3pkYWJpbmdfc2VyaWVzIiwibW92aWU6cG9wdWxhcl9tb3ZpZXMiLCJtb3ZpZTp0cmVuZGluZ19tb3ZpZXMiLCJzZXJpZXM6cG9wdWxhcl9zZXJpZXMiLCJzZXJpZXM6dHJlbmRpbmdfc2VyaWVzIiwibW92aWU6bW9zdF92aXNpdGVkX21vdmllcyIsInNlcmllczptb3N0X3Zpc2l0ZWRfc2VyaWVzIiwibW92aWU6bHVjYXNmaWxtX21vdmllcyIsIm1vdmllOndhbHRfZGlzbmV5X21vdmllcyIsIm1vdmllOnBpeGFyX21vdmllcyIsIm1vdmllOnBhcmFtb3VudF9tb3ZpZXMiLCJtb3ZpZTpjb2x1bWJpYV9tb3ZpZXMiLCJtb3ZpZTp1bml2ZXJzYWxfbW92aWVzIiwibW92aWU6d2FybmVyX2Jyb3NfbW92aWVzIiwibW92aWU6bWFydmVsX3N0dWRpb3NfbW92aWVzIiwibW92aWU6ZHJlYW13b3Jrc19tb3ZpZXMiLCJtb3ZpZTpsZWdlbmRhcnlfbW92aWVzIiwibW92aWU6ZGNfZW50ZXJ0YWlubWVudF9tb3ZpZXMiLCJzZXJpZXM6bHVjYXNmaWxtX3NlcmllcyIsInNlcmllczp3YWx0X2Rpc25leV9zZXJpZXMiLCJzZXJpZXM6cGl4YXJfc2VyaWVzIiwic2VyaWVzOnBhcmFtb3VudF9zZXJpZXMiLCJzZXJpZXM6Y29sdW1iaWFfc2VyaWVzIiwic2VyaWVzOnVuaXZlcnNhbF9zZXJpZXMiLCJzZXJpZXM6d2FybmVyX2Jyb3Nfc2VyaWVzIiwic2VyaWVzOm1hcnZlbF9zdHVkaW9zX3NlcmllcyIsInNlcmllczpkcmVhbXdvcmtzX3NlcmllcyIsInNlcmllczpsZWdlbmRhcnlfc2VyaWVzIiwic2VyaWVzOmRjX2VudGVydGFpbm1lbnRfc2VyaWVzIiwibW92aWU6cHJvdmlkZXJfMV9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzJfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl80X21vdmllIiwibW92aWU6cHJvdmlkZXJfOF9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzExX21vdmllIiwibW92aWU6cHJvdmlkZXJfMTNfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl8xOF9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzE5X21vdmllIiwibW92aWU6cHJvdmlkZXJfMjFfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl8yNF9tb3ZpZSIsInNlcmllczpwcm92aWRlcl8xX3NlcmllcyIsInNlcmllczpwcm92aWRlcl8yX3NlcmllcyIsInNlcmllczpwcm92aWRlcl80X3NlcmllcyIsInNlcmllczpwcm92aWRlcl84X3NlcmllcyIsInNlcmllczpwcm92aWRlcl8xMV9zZXJpZXMiLCJzZXJpZXM6cHJvdmlkZXJfMTNfc2VyaWVzIiwic2VyaWVzOnByb3ZpZGVyXzE4X3NlcmllcyIsInNlcmllczpwcm92aWRlcl8xOV9zZXJpZXMiLCJzZXJpZXM6cHJvdmlkZXJfMjFfc2VyaWVzIiwic2VyaWVzOnByb3ZpZGVyXzI0X3NlcmllcyIsIm1vdmllOnNlYXJjaF9tb3ZpZXMiLCJzZXJpZXM6c2VhcmNoX3NlcmllcyJdfQ==/manifest.json"

    progress = xbmcgui.DialogProgress()
    progress.create(f"[B][COLOR {Colors.ORANGE}] ○  PLAY.ER  ::  STREMIO CATALOG  ○ [/COLOR][/B]", f"[B][COLOR {Colors.ORANGE}]► [/COLOR] NAČÍTÁM  [ FUCKING ]  STREMIO KATALOGY ...[/B]")

    try:
        manifest, addon_url = _get_stremio_manifest(plugin_instance, addon_url)
        if not manifest:
            notify_error("ERROR Nelze načíst Stremio manifest", category="STREMIO")
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
            return

        catalogs = manifest.get("catalogs", [])

        for cat in catalogs:
            c_id = str(cat.get("id", ""))
            c_type = cat.get("type", "movie")
            if c_type in ("series", "tv", "tvshows"):
                c_type = "tv"

            expected_type = "tv" if cat_type_filter in ("series", "tv", "tvshows") else "movie"
            if c_type != expected_type:
                continue

            is_dabing = c_id.startswith("czdabing")
            is_search = c_id.startswith("search")
            is_vod = c_id.startswith("provider_")
            is_csfd = c_id.startswith(("most_visited", "vod_starting"))
            is_imdb = c_id.startswith("imdb_popular")
            is_charts = c_id.startswith(("popular", "trending"))
            is_studio = c_id.startswith(("lucasfilm", "walt_disney", "pixar", "paramount", "columbia", "universal", "warner_bros", "marvel_studios", "dreamworks", "legendary", "dc_entertainment"))

            if cat_group == "vod" and not is_vod: continue
            if cat_group == "charts" and not is_charts: continue
            if cat_group == "csfd" and not is_csfd: continue
            if cat_group == "imdb" and not is_imdb: continue
            if cat_group == "studios" and not is_studio: continue
            if cat_group == "dabing" and not is_dabing: continue

            if is_dabing or is_search: continue

            c_name = cat.get("name", "NEZNÁMÝ KATALOG")
            icon = Icons.MOVIE if c_type == "movie" else Icons.TVSHOW

            label = f"[B][COLOR {Colors.ORANGE}]► [/COLOR][/B] {c_name.upper()}"

            li = xbmcgui.ListItem(label=label)
            li.setArt({"icon": icon})

            stremio_api_type = "series" if c_type == "tv" else "movie"

            if any(ex.get("name") == "genre" for ex in (cat.get("extra") or [])):
                genre_url = get_url(action="stremio_genres_menu", cat_id=c_id, cat_type=stremio_api_type)
                li.addContextMenuItems(_sf_cm_items([(f"[COLOR {Colors.ORANGE}]► FILTROVAT PODLE ŽÁNRU[/COLOR]", f"Container.Update({genre_url})")]))

            u = get_url(action="stremio_items", cat_id=c_id, cat_type=stremio_api_type, skip=0, addon_url=addon_url)
            xbmcplugin.addDirectoryItem(plugin_instance.handle, u, li, isFolder=True)

        set_view_mode(plugin_instance.handle, plugin_instance.addon, "files", "movies_submenu")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)

    except Exception as e:
        log(f"STREMIO - CHYBA NAČTENÍ KATALOGŮ : {e}", xbmc.LOGERROR)
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
    finally:
        progress.close()


def _stremio_widget_metadata(row, cat_type):
    if not isinstance(row, dict) or not row.get('name'):
        return None
    identity = str(row.get('id') or '')
    tmdb_id = re.fullmatch(r'tmdb:([1-9][0-9]*)', identity)
    imdb_id = re.fullmatch(r'tt[0-9]+', identity)
    if tmdb_id is None and imdb_id is None:
        return None

    def image(*keys):
        return next((row[key] for key in keys if isinstance(row.get(key), str)
                     and row[key].startswith(('https://', 'http://'))), '')

    poster = image('poster')
    fanart = image('background', 'fanart', 'landscape')
    year = re.search(r'\b[0-9]{4}\b', str(row.get('releaseInfo') or row.get('year') or ''))
    runtime = re.fullmatch(r'([0-9]+)(?:\s*min)?', str(row.get('runtime') or ''), re.I)
    return {
        'tmdb_id': tmdb_id[1] if tmdb_id else '', 'imdb_id': imdb_id[0] if imdb_id else '',
        'media_type': 'movie' if cat_type == 'movie' else 'tv', 'title': str(row['name']),
        'year': year[0] if year else '', 'plot': row.get('description') or '',
        'poster': poster, 'fanart': fanart, 'thumb': image('thumbnail', 'thumb') or poster,
        'clearlogo': image('logo', 'clearlogo'), 'landscape': image('landscape') or fanart,
        'banner': image('banner'), 'clearart': image('clearart'), 'genre': row.get('genres') or [],
        'studio': row.get('studio') or '', 'rating': row.get('imdbRating') or '',
        'duration': int(runtime[1]) * 60 if runtime else 0,
    }


def _stremio_tmdb_identity(client, props):
    tmdb_id = str(props.get('tmdb_id') or '')
    if re.fullmatch(r'[1-9][0-9]*', tmdb_id):
        return tmdb_id
    imdb_id = str(props.get('imdb_id') or '')
    if not re.fullmatch(r'tt[0-9]+', imdb_id):
        return ''
    result = client._fetch(f'find/{imdb_id}', params={'external_source': 'imdb_id'},
                           cache_key=f'stremio_find_{imdb_id}', skip_filter=True,
                           _timeout=4, _retry=0)
    if not isinstance(result, dict):
        return ''
    matches = result.get(f"{props['media_type']}_results") or []
    for row in matches:
        if isinstance(row, dict) and re.fullmatch(r'[1-9][0-9]*', str(row.get('id') or '')):
            return str(row['id'])
    return ''


def _prepare_stremio_widget_art(client, props):
    props = dict(props)
    if not all(props.get(key) for key in ('clearlogo', 'poster', 'fanart')):
        props['tmdb_id'] = _stremio_tmdb_identity(client, props)
    if props.get('tmdb_id') and not (props.get('poster') and props.get('fanart')):
        kind = props['media_type']
        data = client._fetch(f"{kind}/{props['tmdb_id']}", cache_key=f"stremio_art_{kind}_{props['tmdb_id']}",
                             _cache_validator=client._usable_details, _timeout=4, _retry=0)
        if client._usable_details(data):
            fallback = client._build_metadata_props(data, kind, genre_names={})
            for key in ('poster', 'fanart', 'thumb'):
                if not props.get(key) and fallback.get(key):
                    props[key] = fallback[key]
    return props


def _list_stremio_widget(url, cat_type, plugin):
    from resources.lib import catalog_widgets

    limit = catalog_widgets.limit(plugin.addon)

    def build():
        try:
            response = safe_get(plugin.session, url, timeout=6, retry=0)
            if response is None or response.status_code != 200:
                return None
            rows = response.json().get('metas', [])
            if not isinstance(rows, list):
                return None
        except (ValueError, AttributeError):
            return None
        items, seen = [], set()
        for row in rows:
            props = _stremio_widget_metadata(row, cat_type)
            if not props:
                continue
            identity = props['tmdb_id'] or props['imdb_id']
            if identity not in seen:
                seen.add(identity)
                items.append(props)
            if len(items) == limit:
                break
        return items

    items = catalog_widgets.snapshot(plugin.addon, ('stremio', url, cat_type, limit),
                                     900, build, stale_for=86400)
    rows = []
    if items:
        with ThreadPoolExecutor(max_workers=min(5, len(items))) as pool:
            rows = list(pool.map(lambda row: _prepare_stremio_widget_art(plugin.tmdb_client, row), items))
        plugin.tmdb_client.preload_artwork(rows)
    for props in rows:
        li = xbmcgui.ListItem(label=props['title'])
        li.setProperty('IsPlayable', 'false')
        plugin.tmdb_client.fill_list_item(li, props, props['media_type'])
        payload = {key: value for key, value in props.items() if key != 'plot'}
        link = get_url(action='stremio_widget_open', meta=json.dumps(payload, ensure_ascii=False,
                                                                    separators=(',', ':')))
        menu = _get_context_menu('stremio_items', addon=plugin.addon, props=props, title=props['title'],
                                 tmdb_id=props['tmdb_id'], media_type=props['media_type'],
                                 poster=props['poster'], year=props['year'], plot=props['plot'])
        li.addContextMenuItems(_sf_cm_items(menu))
        xbmcplugin.addDirectoryItem(plugin.handle, link, li, True)
    xbmcplugin.setContent(plugin.handle, 'movies' if cat_type == 'movie' else 'tvshows')
    from resources.lib.af3_widgets import add_more

    add_more(plugin.handle, len(items or []))
    xbmcplugin.endOfDirectory(plugin.handle, succeeded=items is not None, cacheToDisc=False)


def open_stremio_widget(params, plugin):
    meta = get_meta_from_cache(params.get('meta', ''))
    media_type = meta.get('media_type')
    if media_type not in ('movie', 'tv') or not meta.get('title'):
        xbmcplugin.endOfDirectory(plugin.handle, succeeded=False, cacheToDisc=False)
        return
    tmdb_id = _stremio_tmdb_identity(plugin.tmdb_client, meta)
    if re.fullmatch(r'[1-9][0-9]*', tmdb_id):
        meta['tmdb_id'] = tmdb_id
        if media_type == 'movie':
            find_and_list_sources_multi({'meta': meta}, plugin)
        else:
            plugin.tmdb_client.show_tv_detail(tmdb_id, json.dumps(meta, ensure_ascii=False))
    else:
        plugin.tmdb_client.search(meta['title'], media_type=media_type)


def list_stremio_items(params, plugin_instance):

    """
    STREMIO BRIDGE :: ITEMS
    -- Otevírá konkrétní seznam filmů/seriálů a překládá je do TMDB.
    """

    cat_id = params.get("cat_id")
    cat_type = params.get("cat_type")
    skip = int(params.get("skip", 0))
    query = params.get("query", "")
    genre = params.get("genre", "")

    addon_url = params.get("addon_url")
    if not addon_url:
        addon_url = plugin_instance.addon.getSettingString("stremio_manifest_url").strip()
        if not addon_url:
            addon_url = "https://katalog.streamstr.stream/eyJtb3ZpZXNfbmFtZSI6IsSMRVNLw50gREFCSU5HICA6OiAgRklMTVkiLCJzZXJpZXNfbmFtZSI6IsSMRVNLw50gREFCSU5HICA6OiAgU0VSScOBTFkiLCJzb3J0X2J5X3llYXIiOiJ0cnVlIiwic29ydF9vcmRlciI6Im1vdmllc19maXJzdCIsInByb3ZpZGVyX2RhdGEiOlsxLDIsNCw4LDExLDEzLDE4LDE5LDIxLDI0XSwiY3pkYWJpbmdfbW92aWVzX2VuYWJsZWQiOnRydWUsImN6ZGFiaW5nX3Nlcmllc19lbmFibGVkIjp0cnVlLCJhb21kYl9wb3N0ZXJzX2VuYWJsZWQiOmZhbHNlLCJtb3N0X3Zpc2l0ZWRfbW92aWVzX2VuYWJsZWQiOnRydWUsIm1vc3RfdmlzaXRlZF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwibW9zdF92aXNpdGVkX21vdmllc19uYW1lIjoixIxTRkQ6IE5lam5hdsWhdMSbdm92YW7Em2rFocOtIiwibW9zdF92aXNpdGVkX3Nlcmllc19uYW1lIjoixIxTRkQ6IE5lam5hdsWhdMSbdm92YW7Em2rFocOtIiwicG9wdWxhcl9tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwicG9wdWxhcl9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwidHJlbmRpbmdfbW92aWVzX2VuYWJsZWQiOnRydWUsInRyZW5kaW5nX3Nlcmllc19lbmFibGVkIjp0cnVlLCJzdHVkaW9fY29sbGVjdGlvbl9lbmFibGVkIjpmYWxzZSwibHVjYXNmaWxtX21vdmllc19lbmFibGVkIjp0cnVlLCJsdWNhc2ZpbG1fc2VyaWVzX2VuYWJsZWQiOnRydWUsIndhbHRfZGlzbmV5X21vdmllc19lbmFibGVkIjp0cnVlLCJ3YWx0X2Rpc25leV9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwicGl4YXJfbW92aWVzX2VuYWJsZWQiOnRydWUsInBpeGFyX3Nlcmllc19lbmFibGVkIjp0cnVlLCJwYXJhbW91bnRfbW92aWVzX2VuYWJsZWQiOnRydWUsInBhcmFtb3VudF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwiY29sdW1iaWFfbW92aWVzX2VuYWJsZWQiOnRydWUsImNvbHVtYmlhX3Nlcmllc19lbmFibGVkIjp0cnVlLCJ1bml2ZXJzYWxfbW92aWVzX2VuYWJsZWQiOnRydWUsInVuaXZlcnNhbF9zZXJpZXNfZW5hYmxlZCI6dHJ1ZSwid2FybmVyX2Jyb3NfbW92aWVzX2VuYWJsZWQiOnRydWUsIndhcm5lcl9icm9zX3Nlcmllc19lbmFibGVkIjp0cnVlLCJtYXJ2ZWxfc3R1ZGlvc19tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwibWFydmVsX3N0dWRpb3Nfc2VyaWVzX2VuYWJsZWQiOnRydWUsImRyZWFtd29ya3NfbW92aWVzX2VuYWJsZWQiOnRydWUsImRyZWFtd29ya3Nfc2VyaWVzX2VuYWJsZWQiOnRydWUsImxlZ2VuZGFyeV9tb3ZpZXNfZW5hYmxlZCI6dHJ1ZSwibGVnZW5kYXJ5X3Nlcmllc19lbmFibGVkIjp0cnVlLCJkY19lbnRlcnRhaW5tZW50X21vdmllc19lbmFibGVkIjp0cnVlLCJkY19lbnRlcnRhaW5tZW50X3Nlcmllc19lbmFibGVkIjp0cnVlLCJzZWFyY2hfY2F0YWxvZ19lbmFibGVkIjp0cnVlLCJwb3B1bGFyX21vdmllc19uYW1lIjoiUE9QVUzDgVJOw40iLCJwb3B1bGFyX3Nlcmllc19uYW1lIjoiUE9QVUzDgVJOw40iLCJ0cmVuZGluZ19tb3ZpZXNfbmFtZSI6IlRSRU5EWSIsInRyZW5kaW5nX3Nlcmllc19uYW1lIjoiVFJFTkRZIiwic3R1ZGlvX2NvbGxlY3Rpb25fbmFtZSI6IlNUVURJQSIsImx1Y2FzZmlsbV9tb3ZpZXNfbmFtZSI6IkxVQ0FTRklMTSIsImx1Y2FzZmlsbV9zZXJpZXNfbmFtZSI6IkxVQ0FTRklMTSIsIndhbHRfZGlzbmV5X21vdmllc19uYW1lIjoiV0FMVCBESVNORVkgUElDVFVSRVMiLCJ3YWx0X2Rpc25leV9zZXJpZXNfbmFtZSI6IldBTFQgRElTTkVZIFBJQ1RVUkVTIiwicGl4YXJfbW92aWVzX25hbWUiOiJQSVhBUiIsInBpeGFyX3Nlcmllc19uYW1lIjoiUElYQVIiLCJwYXJhbW91bnRfbW92aWVzX25hbWUiOiJQQVJBTU9VTlQgUElDVFVSRVMiLCJwYXJhbW91bnRfc2VyaWVzX25hbWUiOiJQQVJBTU9VTlQgUElDVFVSRVMiLCJjb2x1bWJpYV9tb3ZpZXNfbmFtZSI6IkNPTFVNQklBIFBJQ1RVUkVTIiwiY29sdW1iaWFfc2VyaWVzX25hbWUiOiJDT0xVTUJJQSBQSUNUVVJFUyIsInVuaXZlcnNhbF9tb3ZpZXNfbmFtZSI6IlVOSVZFUlNBTCBQSUNUVVJFUyIsInVuaXZlcnNhbF9zZXJpZXNfbmFtZSI6IlVOSVZFUlNBTCBQSUNUVVJFUyIsIndhcm5lcl9icm9zX21vdmllc19uYW1lIjoiV0FSTkVSIEJST1MuIiwid2FybmVyX2Jyb3Nfc2VyaWVzX25hbWUiOiJXQVJORVIgQlJPUy4iLCJtYXJ2ZWxfc3R1ZGlvc19tb3ZpZXNfbmFtZSI6Ik1BUlZFTCBTVFVESU9TIiwibWFydmVsX3N0dWRpb3Nfc2VyaWVzX25hbWUiOiJNQVJWRUwgU1RVRElPUyIsImRyZWFtd29ya3NfbW92aWVzX25hbWUiOiJEUkVBTVdPUktTIEFOSU1BVElPTiIsImRyZWFtd29ya3Nfc2VyaWVzX25hbWUiOiJEUkVBTVdPUktTIEFOSU1BVElPTiIsImxlZ2VuZGFyeV9tb3ZpZXNfbmFtZSI6IkxFR0VOREFSWSBQSUNUVVJFUyIsImxlZ2VuZGFyeV9zZXJpZXNfbmFtZSI6IkxFR0VOREFSWSBQSUNUVVJFUyIsImRjX2VudGVydGFpbm1lbnRfbW92aWVzX25hbWUiOiJEQyBFTlRFUlRBSU5NRU5UIiwiZGNfZW50ZXJ0YWlubWVudF9zZXJpZXNfbmFtZSI6IkRDIEVOVEVSVEFJTk1FTlQiLCJzZWFyY2hfY2F0YWxvZ19uYW1lIjoiU0VBUkNIIE1BTklGRVNUIiwiY2F0YWxvZ19vcmRlciI6WyJtb3ZpZTpjemRhYmluZ19tb3ZpZXMiLCJzZXJpZXM6Y3pkYWJpbmdfc2VyaWVzIiwibW92aWU6cG9wdWxhcl9tb3ZpZXMiLCJtb3ZpZTp0cmVuZGluZ19tb3ZpZXMiLCJzZXJpZXM6cG9wdWxhcl9zZXJpZXMiLCJzZXJpZXM6dHJlbmRpbmdfc2VyaWVzIiwibW92aWU6bW9zdF92aXNpdGVkX21vdmllcyIsInNlcmllczptb3N0X3Zpc2l0ZWRfc2VyaWVzIiwibW92aWU6bHVjYXNmaWxtX21vdmllcyIsIm1vdmllOndhbHRfZGlzbmV5X21vdmllcyIsIm1vdmllOnBpeGFyX21vdmllcyIsIm1vdmllOnBhcmFtb3VudF9tb3ZpZXMiLCJtb3ZpZTpjb2x1bWJpYV9tb3ZpZXMiLCJtb3ZpZTp1bml2ZXJzYWxfbW92aWVzIiwibW92aWU6d2FybmVyX2Jyb3NfbW92aWVzIiwibW92aWU6bWFydmVsX3N0dWRpb3NfbW92aWVzIiwibW92aWU6ZHJlYW13b3Jrc19tb3ZpZXMiLCJtb3ZpZTpsZWdlbmRhcnlfbW92aWVzIiwibW92aWU6ZGNfZW50ZXJ0YWlubWVudF9tb3ZpZXMiLCJzZXJpZXM6bHVjYXNmaWxtX3NlcmllcyIsInNlcmllczp3YWx0X2Rpc25leV9zZXJpZXMiLCJzZXJpZXM6cGl4YXJfc2VyaWVzIiwic2VyaWVzOnBhcmFtb3VudF9zZXJpZXMiLCJzZXJpZXM6Y29sdW1iaWFfc2VyaWVzIiwic2VyaWVzOnVuaXZlcnNhbF9zZXJpZXMiLCJzZXJpZXM6d2FybmVyX2Jyb3Nfc2VyaWVzIiwic2VyaWVzOm1hcnZlbF9zdHVkaW9zX3NlcmllcyIsInNlcmllczpkcmVhbXdvcmtzX3NlcmllcyIsInNlcmllczpsZWdlbmRhcnlfc2VyaWVzIiwic2VyaWVzOmRjX2VudGVydGFpbm1lbnRfc2VyaWVzIiwibW92aWU6cHJvdmlkZXJfMV9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzJfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl80X21vdmllIiwibW92aWU6cHJvdmlkZXJfOF9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzExX21vdmllIiwibW92aWU6cHJvdmlkZXJfMTNfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl8xOF9tb3ZpZSIsIm1vdmllOnByb3ZpZGVyXzE5X21vdmllIiwibW92aWU6cHJvdmlkZXJfMjFfbW92aWUiLCJtb3ZpZTpwcm92aWRlcl8yNF9tb3ZpZSIsInNlcmllczpwcm92aWRlcl8xX3NlcmllcyIsInNlcmllczpwcm92aWRlcl8yX3NlcmllcyIsInNlcmllczpwcm92aWRlcl80X3NlcmllcyIsInNlcmllczpwcm92aWRlcl84X3NlcmllcyIsInNlcmllczpwcm92aWRlcl8xMV9zZXJpZXMiLCJzZXJpZXM6cHJvdmlkZXJfMTNfc2VyaWVzIiwic2VyaWVzOnByb3ZpZGVyXzE4X3NlcmllcyIsInNlcmllczpwcm92aWRlcl8xOV9zZXJpZXMiLCJzZXJpZXM6cHJvdmlkZXJfMjFfc2VyaWVzIiwic2VyaWVzOnByb3ZpZGVyXzI0X3NlcmllcyIsIm1vdmllOnNlYXJjaF9tb3ZpZXMiLCJzZXJpZXM6c2VhcmNoX3NlcmllcyJdfQ==/manifest.json"

    base_url = addon_url.replace("/manifest.json", "")

    extra_parts = []
    if query:
        extra_parts.append(f"search={quote(query, safe='')}")
    if genre:
        extra_parts.append(f"genre={quote(genre, safe='')}")
    if skip > 0:
        extra_parts.append(f"skip={skip}")

    if extra_parts:
        extra_string = "&".join(extra_parts)
        url = f"{base_url}/catalog/{cat_type}/{cat_id}/{extra_string}.json"
        cache_key = f"stremio_{cat_type}_{cat_id}_{extra_string}"
    else:
        url = f"{base_url}/catalog/{cat_type}/{cat_id}.json"
        cache_key = f"stremio_{cat_type}_{cat_id}_0"

    cache_scope = hashlib.sha256(addon_url.encode("utf-8")).hexdigest()
    cache_key = f"{cache_scope}:art2:{cache_key}"

    from resources.lib.catalog_widgets import is_widget
    if is_widget(params):
        _list_stremio_widget(url, cat_type, plugin_instance)
        return

    cached_data = cache_manager.cache_get("STREMIO", cache_key)

    if cached_data:
        log(f"STREMIO ITEMS - NAČÍTÁM Z CACHE [ QUICK START ] : {cache_key}", xbmc.LOGINFO)
        resolved_items = cached_data.get("items", [])
        has_next = cached_data.get("has_next", False)
        next_skip = cached_data.get("next_skip", 0)
    else:
        log(f"STREMIO ITEMS - NAČÍTÁM Z WEB URL : {url}", xbmc.LOGINFO)

        progress = xbmcgui.DialogProgress()
        progress.create(f"[B][COLOR {Colors.ORANGE}] ○  PLAY.ER  ::  STREMIO CATALOG  ○ [/COLOR][/B]", f"[B][COLOR {Colors.ORANGE}]► [/COLOR] NAČÍTÁM  [ FUCKING ]  STREMIO POLOŽKY ...[/B]")

        try:
            resp = safe_get(plugin_instance.session, url, timeout=10)
            if not resp or resp.status_code != 200:
                notify_error("ERROR NELZE NAČÍST POLOŽKY", category="STREMIO")
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
                return

            data = resp.json()
            metas = data.get("metas", [])

            has_next = len(metas) > 0 and data.get("hasMore", len(metas) >= 50)
            next_skip = skip + len(metas)

            if not metas:
                notify_info("INFO ŽÁDNÉ DALŠÍ POLOŽKY NENALEZENY", category="STREMIO")
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
                return

            def _resolve_meta(meta):
                source = _stremio_widget_metadata(meta, cat_type)
                if not source:
                    return None
                client = plugin_instance.tmdb_client
                tmdb_id = _stremio_tmdb_identity(client, source)
                if not tmdb_id:
                    return None
                kind = source['media_type']
                source['tmdb_id'] = tmdb_id
                props = dict(source)
                try:
                    details = client.get_full_details(kind, tmdb_id)
                    if client._usable_details(details):
                        props.update({key: value for key, value in client._build_metadata_props(details, kind).items()
                                      if value})
                except (AttributeError, TypeError, ValueError):
                    pass
                # Prefer catalog artwork and keep metadata from TMDb for playback.
                for key in ('poster', 'fanart', 'thumb', 'clearlogo', 'landscape', 'banner', 'clearart'):
                    if source.get(key):
                        props[key] = source[key]
                return props

            resolved_items = []

            max_workers = get_threadpool(20)
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                for result in executor.map(_resolve_meta, metas):
                    if result: resolved_items.append(result)

            if resolved_items:
                cache_manager.cache_set("STREMIO", cache_key, {
                    "items": resolved_items,
                    "has_next": has_next,
                    "next_skip": next_skip
                })

        except Exception as e:
            log(f"STREMIO ITEMS - CHYBA NAČTENÍ POLOŽEK: {e}", xbmc.LOGERROR)
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
            return
        finally:
            progress.close()

    try:
        if not resolved_items:
            notify_info("INFO ŽÁDNÉ PLATNÉ POLOŽKY K ZOBRAZENÍ", category="STREMIO")
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
            return

        resolved_items = [dict(props) for props in resolved_items]
        plugin_instance.tmdb_client.preload_artwork(resolved_items)
        for props in resolved_items:
            m_type = props["media_type"]
            t_id = props["tmdb_id"]

            label = f"{props.get('title')} ({props.get('year')})" if props.get('year') else props.get('title')
            li = xbmcgui.ListItem(label=label.upper())
            plugin_instance.tmdb_client.fill_list_item(li, props, "movie" if m_type == "movie" else "tvshow")

            if m_type == "movie":
                u = get_url(action="find_sources", meta=json.dumps(props))
                is_folder = True
                li.setProperty("IsPlayable", "false")
            else:
                u = get_url(action="listing_tmdb_tv", tmdb_id=t_id, meta=json.dumps(props))
                is_folder = True

            ctx = _get_context_menu(
                'stremio_items',
                addon=plugin_instance.addon,
                title=props.get('title'),
                tmdb_id=t_id,
                media_type=m_type,
                year=props.get('year', ''),
                poster=props.get('poster', ''),
                plot=props.get('plot', ''),
                props=props
            )
            li.addContextMenuItems(_sf_cm_items(ctx))
            xbmcplugin.addDirectoryItem(plugin_instance.handle, u, li, is_folder)

        if has_next and not query:
            next_label = f"[B][COLOR {Colors.ORANGE}]| STRANA[/B] [ DALŠÍ ][B]►[/COLOR][/B]"
            li_next = xbmcgui.ListItem(label=next_label)
            li_next.setArt({"icon": Icons.NEXT_PAGE})
            u_next = get_url(action="stremio_items", cat_id=cat_id, cat_type=cat_type, skip=next_skip, query=query, genre=genre, addon_url=addon_url)
            xbmcplugin.addDirectoryItem(plugin_instance.handle, u_next, li_next, True)

        xbmcplugin.setContent(plugin_instance.handle, "movies" if cat_type == "movie" else "tvshows")
        set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies" if cat_type == "movie" else "tvshows", "movies")
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)

    except Exception as e:
        log(f"STREMIO ITEMS :: CHYBA VYKRESLOVÁNÍ : {e}", xbmc.LOGERROR)
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)



# =========================  SERVER SHARE  ============================= #
# ---------------------------------------------------------------------- #



def validate_share_payload(payload):
    try:
        if not isinstance(payload, dict):
            return None
        title = payload.get('title')
        if not title or not isinstance(title, str):
            return None
        tmdb_id = payload.get('tmdb_id')
        if tmdb_id is not None:
            try:
                tmdb_id = str(int(tmdb_id)) if isinstance(tmdb_id, (int, float)) or str(payload.get('tmdb_id')).isdigit() else str(payload.get('tmdb_id'))
            except Exception:
                tmdb_id = str(payload.get('tmdb_id'))
        media_type = (payload.get('media_type') or 'movie')
        # FIX PRE-EMPTIVE AND FILTERS [SHARED EPISODES REFER TO THE SHOW]
        if media_type in ('episode', 'show'):
            media_type = 'tv'
            title = payload.get('tv_show_title') or title
        if media_type not in ('movie', 'tv'):
            return None
        poster = payload.get('poster') or ''
        plot = payload.get('plot') or ''
        year = payload.get('year') or ''
        return {
            'title': title.strip(),
            'tmdb_id': tmdb_id,
            'media_type': media_type,
            'poster': poster,
            'plot': plot,
            'year': year
        }
    except Exception as e:
        log(f"SHARE PAYLOAD VALIDATION - Error: {e}", xbmc.LOGERROR)
        return None


def handle_share_menu(params, plugin_instance):
    import requests, base64, json
    from resources.lib.telegram import get_device_id

    try:
        payload_b64 = params.get('payload')
        if not payload_b64:
            notify_error("ERROR Chybí payload pro sdílení", category="SHARING")
            return

        try:
            raw = base64.urlsafe_b64decode(payload_b64.encode('utf-8'))
            payload = json.loads(raw.decode('utf-8'))
        except Exception:
            notify_error("ERROR Neplatný payload sdílení", category="SHARING")
            return

        if not isinstance(payload, dict):
            notify_error('Neplatný payload sdílení.', category='SHARING')
            return

        # FIX PRE-EMPTIVE AND FILTERS [CORRECT SERIES TITLE FOR EPISODE SHARING]
        if payload.get('media_type') == 'episode' and not payload.get('tv_show_title'):
            if payload.get('tmdb_id') and plugin_instance.tmdb_client:
                details = plugin_instance.tmdb_client.get_full_details('tv', payload['tmdb_id']) or {}
                payload['tv_show_title'] = details.get('name', '')
            if not payload.get('tv_show_title'):
                notify_error('Nelze určit seriál pro sdílení této epizody.', category='SHARING')
                return

        validated = validate_share_payload(payload)
        if not validated:
            notify_error("ERROR Neplatný nebo neúplný payload", category="SHARING")
            return

        if not plugin_instance.addon.getSettingBool('enable_community_sharing'):
            notify_info("INFO Sdílení není povoleno v nastavení", category="SHARING")
            return

        validated['sender_id'] = get_device_id()
        validated['api_key'] = plugin_instance.addon.getSettingString("community_api_key").strip() or "plugin.video.player"

        API_URL = plugin_instance.addon.getSettingString("community_api_url").strip() or "https://xbmc.south-fork.uk/SERVER/addon-sharing.php"

        response = safe_post(API_URL, json=validated, timeout=10)

        if response is not None and response.status_code == 200 and response.json().get('status') == 'success':
            notify_ok("OK TITUL BYL NASDÍLEN PŘEZ SERVER", category="SHARING")
        else:
            notify_error("ERROR Chyba při odeslání na server", category="SHARING")

    except Exception as e:
        log(f"SHARE MENU - Chyba při sdílení: {e}", xbmc.LOGERROR)
        notify_error('ERROR CHYBA SERVERU PŘI SDÍLENÍ', category='SHARING')


def display_community_shares(params, plugin_instance, is_widget=False):

    import json, datetime

    # FIX PRE-EMPTIVE AND FILTERS [BROADCAST MANUAL FETCH AND ATOMIC HISTORY]
    from resources.lib import sharing_service
    from resources.lib.sharing_store import record_key

    if not is_widget and plugin_instance.addon.getSettingBool('enable_community_sharing'):
        if not sharing_service.force_check():
            notify_error('Server sdílení není dostupný. Zobrazuji uloženou historii.', category='SHARING')

    try:
        items = sharing_service.get_store().load_history()

        xbmcplugin.setContent(plugin_instance.handle, 'movies')

        from resources.lib.telegram import get_device_id

        my_device_id = get_device_id()

        filtered_items = [rec for rec in items if str(rec.get('sender_id')) != str(my_device_id)]

        if not filtered_items:
            if not is_widget:
                notify_info('INFO Historie sdílení je prázdná', category='SHARING')
                li = xbmcgui.ListItem("[I][COLOR gray]Zatím zde nejsou žádná sdílení serveru ...[/COLOR][/I]")
                li.setProperty("IsPlayable", "false")
                li.setArt({'icon': Icons.BROADCAST, 'fanart': plugin_instance.addon.getAddonInfo('fanart')})
                li.addContextMenuItems(_sf_cm_items([('[COLOR limegreen][ OBNOVIT SDÍLENÍ ][/COLOR]', 'Container.Refresh')]))
                xbmcplugin.addDirectoryItem(plugin_instance.handle, "", li, isFolder=False)
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
            return

        if is_widget:
            from resources.lib.catalog_widgets import limit
            filtered_items = filtered_items[:limit(plugin_instance.addon)]
        addon_fanart = plugin_instance.addon.getAddonInfo('fanart')
        for rec in filtered_items:
            title = rec.get('title') or 'NEZNÁMÝ'
            year = rec.get('year') or ''
            media_type = rec.get('media_type', 'movie')
            tmdb_id = rec.get('tmdb_id')

            share_time = "NEDÁVNO"
            if rec.get('ts'):
                share_time = datetime.datetime.fromtimestamp(int(rec['ts'])).strftime('%d.%m - %H:%M')

            label = f"[COLOR {Colors.LIMEGREEN}][ {share_time} ][/COLOR]  {title}  ({year})"
            li = xbmcgui.ListItem(label=label)

            poster = rec.get('poster') or ''
            if poster:
                li.setArt({'thumb': poster, 'poster': poster, 'icon': poster})
            li.setArt({'fanart': (rec.get('fanart') or addon_fanart) if is_widget else addon_fanart})
            if is_widget:
                li.setProperty('IsPlayable', 'false')
                kind = 'tv' if media_type in ('tv', 'show', 'tvshow') else 'movie'
                props = {'tmdb_id': tmdb_id, 'title': title, 'year': year,
                         'media_type': kind, 'poster': poster, 'thumb': poster,
                         'fanart': rec.get('fanart') or addon_fanart,
                         'genre': rec.get('genre'), 'studio': rec.get('studio')}
                if plugin_instance.tmdb_client:
                    plugin_instance.tmdb_client.fill_list_item(li, props, kind)

            info = li.getVideoInfoTag()
            info.setTitle(title)
            info.setPlot(f"[B][COLOR {Colors.ORANGE}]SDÍLEL UŽIVATEL ID [/COLOR][ {rec.get('sender_id', 'NEZNÁMÝ UŽIVATEL')} ][/B]\n\n" + rec.get('plot', ''))

            context_menu = _get_context_menu(
                'community_shares',
                addon=plugin_instance.addon,
                share_key=record_key(rec),
                title=title,
                tmdb_id=tmdb_id,
                media_type=media_type,
                year=year,
                poster=poster,
                plot=rec.get('plot', ''),
                props={'title': title, 'tmdb_id': tmdb_id, 'media_type': media_type, 'year': year, 'poster': poster, 'plot': rec.get('plot', '')}
            )
            li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

            if tmdb_id and media_type == 'tv':
                url = get_url(action='listing_tmdb_tv', tmdb_id=tmdb_id, meta=json.dumps({'title': title}))
            else:
                url = get_url(action='search_tmdb', name=title, type=media_type)

            xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, isFolder=True)

        if not is_widget:
            set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "playback_history")

        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)

    except Exception as e:
        log(f"COMMUNITY SHARES - Error: {e}", xbmc.LOGERROR)
        notify_error('Nelze načíst historii sdílení.', category='SHARING')
        xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)



# FIX PRE-EMPTIVE AND FILTERS [REMOVE ONE LOCAL BROADCAST RECORD]
def remove_community_share(params, plugin_instance):
    from resources.lib.sharing_service import get_store
    try:
        if get_store().remove(params.get('share_key', '')):
            notify_ok('Položka odebrána z místní historie.', category='SHARING')
            xbmc.executebuiltin('Container.Refresh')
        else:
            notify_info('Položka již není v historii. Obnovte seznam.', category='SHARING')
    except Exception as exc:
        log(f'SHARING - Odebrání selhalo: {exc}', xbmc.LOGWARNING)
        notify_error('Položku nelze odebrat z historie.', category='SHARING')


# ===========================  TMDBHELPER BRIDGE  ============================ #
# ---------------------------------------------------------------------------- #



def _tmdbh_next_episode(show_details, history, tmdb_id):
    """Continue the most recent valid episode through the known season list."""
    from resources.lib.utils_tmdbhelper import normalise_episode_numbers
    seasons = {}
    for row in show_details.get("seasons", []) or []:
        try:
            season, count = normalise_episode_numbers(
                row.get("season_number"), row.get("episode_count"))
            if int(season) > 0:
                seasons[int(season)] = int(count)
        except (AttributeError, ValueError):
            continue
    for item in history:
        meta = item.get("meta", {}) if isinstance(item, dict) else {}
        if not isinstance(meta, dict):
            continue
        if str(meta.get("tmdb_id")) != tmdb_id or meta.get("media_type") != "episode":
            continue
        try:
            season, episode = map(int, normalise_episode_numbers(
                meta.get("season"), meta.get("episode")))
        except ValueError:
            continue
        if season not in seasons:
            continue
        if episode < seasons[season]:
            return season, episode + 1
        following = [number for number in seasons if number > season]
        return (min(following), 1) if following else None
    regular = [number for number in seasons if number > 0]
    return (min(regular), 1) if regular else None


def _select_library_source(sources, addon):
    """Respect library filters and keep STRM selection inside its resolver call."""
    from resources.lib.utils_settings import get_setting_bool, get_setting_str
    from resources.lib.utils_filter import clean_display_title

    autoplay = get_setting_bool(addon, 'library_autoplay_enable', True)
    method = get_setting_str(addon, 'library_source_method', 'INTELIGENTNÍ')
    intelligent = not autoplay or method != 'PRVNÍ DOSTUPNÝ'
    if get_setting_bool(addon, 'library_filters_header', True):
        ranked = FilterUtils(addon).apply_filters(
            sources, enable_setting_id='library_filters_header',
            include_setting_ids=['include_library'], exclude_setting_ids=['exclude_library'])
        # First available preserves provider/global ordering after exclusions.
        allowed = {id(source) for source in ranked}
        sources = ranked if intelligent else [source for source in sources if id(source) in allowed]
    if not sources:
        return None
    if autoplay:
        return sources[0]

    clean_titles = get_setting_bool(addon, 'filter_display_title_library', True)
    labels = []
    for source in sources:
        title = source.get('title', '')
        if clean_titles:
            title, _, _, _ = clean_display_title(
                title, explicit_tags=source.get('tags', []),
                extension=source.get('extension'), likes=source.get('likes', 0))
        details = ' | '.join(str(source[key]) for key in ('provider', 'size_str') if source.get(key))
        labels.append(f'{title}  [ {details} ]' if details else title)
    selected = xbmcgui.Dialog().select(addon.getLocalizedString(32810), labels)
    return sources[selected] if 0 <= selected < len(sources) else None


def tmdbh_bridge(params, plugin_instance):

    """
    TMDBHELPER :: SILENT SMART BRIDGE
    -- Dokonalé propojení TMDbH a play_er
    """


    import os
    import json
    import traceback

    import xbmc
    import xbmcvfs
    import xbmcgui
    import xbmcplugin

    from resources.lib.utils_logging import log
    from resources.lib.utils_notification import notify_error, notify_info, notify_ok
    from resources.lib.utils import store_meta_in_cache



    params = dict(params)
    tmdb_id = params.get('tmdb_id')
    media_type = params.get('media_type', 'movie')
    mode = params.get('mode', 'play')

    is_playback_request = mode in ('play', 'smart_play')
    library_request = str(params.get('library', '')).lower() == 'true'
    force_lang = str(params.get('lang') or '').lower()
    force_quality = str(params.get('quality') or '').lower()

    query = str(params.get('q') or params.get('query') or '').strip()

    try:
        if mode not in ('play', 'smart_play', 'search', 'suggest', 'text_search'):
            raise ValueError('Nepodporovaný režim TMDBHelper')
        if media_type not in ('movie', 'episode', 'tv', 'show'):
            raise ValueError('Nepodporovaný typ média TMDBHelper')
        if mode in ('suggest', 'text_search') and tmdb_id:
            raise ValueError('Textové vyhledávání nepřijímá TMDB ID')

        # ======================================================================
        # --- MODE SUGGEST :: RETURN QUICK SUGGESTIONS FOR SKIN INTEGRATION
        # ======================================================================

        if mode == 'suggest' and not tmdb_id:
            if not query:
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
                return

            providers = plugin_instance.provider_manager.get_providers_to_search()
            suggestions = []
            try:
                for p in providers:
                    try:
                        if hasattr(p, 'suggest'):
                            s = p.suggest(query)
                            if s:
                                suggestions.extend(s)
                    except Exception:
                        continue
                seen = set()
                out = []
                for s in suggestions:
                    if s not in seen:
                        seen.add(s)
                        out.append(s)
                suggestions = out
            except Exception as e:
                log(f"TMDBH BRIDGE - Suggest aggregate error: {e}", xbmc.LOGWARNING)

            if not suggestions:
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
                return

            addon_dir = xbmcvfs.translatePath(plugin_instance.addon.getAddonInfo('path'))
            icons_dir = os.path.join(addon_dir, "resources", "icons")
            poster_img = os.path.join(icons_dir, "POSTER--PLAYER--MAIN.webp")
            clearlogo_img = os.path.join(icons_dir, "CLEAR--PLAYER--PLAYER.webp")
            fanart_img = os.path.join(icons_dir, "FANART--DEVELOPMENT.webp")

            for i, phrase in enumerate(suggestions):
                label = phrase
                li = xbmcgui.ListItem(label=label)
                li.setProperty("IsPlayable", "false")
                li.setArt({
                    "poster": poster_img,
                    "icon": os.path.join(icons_dir, "FUSE--PREHRAJTO.webp"),
                    "thumb": os.path.join(icons_dir, "WIDE--PREHRAJTO.webp"),
                    "fanart": fanart_img,
                    "clearlogo": clearlogo_img
                })

                url = get_url(action="tmdbh_bridge", mode="text_search", q=phrase)
                xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, True)

            xbmcplugin.setContent(plugin_instance.handle, "movies")
            try:
                from resources.lib.ui_builder import set_view_mode
                set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "search_results")
            except Exception:
                pass

            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
            return

        # ======================================================================
        # --- MODE DIRECT :: TEXT SEARCH ( ARCTIC FUSE 3 INTEGRATION )
        # ======================================================================

        if (mode == 'text_search' or query) and not tmdb_id:
            log(f"TMDBH BRIDGE - DIRECT TEXT SEARCH | Dotaz : '{query}'", xbmc.LOGINFO)

            if not query:
                notify_info("INFO Prázdný vyhledávací dotaz.", category="SEARCH")
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
                return

            providers = plugin_instance.provider_manager.get_providers_to_search()
            sort_priority = str(plugin_instance.addon.getSetting("multi_provider_sort"))

            # ČISTÉ VOLÁNÍ: Žádný busydialog, žádný delay. Skin AF3 si počká sám.

            all_videos = _search_providers_parallel(query, providers, apply_filters=False, sort_priority=sort_priority)

            if not all_videos:
                notify_info("INFO Nic nenalezeno", category="SEARCH")
                xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
                return

            show_size = plugin_instance.addon.getSettingBool("show_size")
            show_duration = plugin_instance.addon.getSettingBool("show_duration_time")
            filter_enabled = plugin_instance.addon.getSettingBool("filter_display_title_search")

            addon_dir = xbmcvfs.translatePath(plugin_instance.addon.getAddonInfo('path'))
            icons_dir = os.path.join(addon_dir, "resources", "icons")

            poster_img = os.path.join(icons_dir, "POSTER--PLAYER--MAIN.webp")
            clearlogo_img = os.path.join(icons_dir, "CLEAR--PLAYER--PLAYER.webp")
            fanart_img = os.path.join(icons_dir, "FANART--DEVELOPMENT.webp")

            for i, video in enumerate(all_videos):
                prov = video.get("provider", "")
                is_ws = "webshare" in prov
                color = Colors.LIMEGREEN if is_ws else Colors.ORANGE

                size_tag = ""
                duration_tag = ""

                if show_size and video.get("size_str"):
                    raw_size = video.get("size_str")
                    try:
                        from resources.lib.utils import convert_size_to_bytes, convert_size
                        size_bytes = convert_size_to_bytes(raw_size)
                        normalized = convert_size(size_bytes) if size_bytes else raw_size
                    except Exception:
                        normalized = raw_size
                    size_tag = f'[LIGHT][COLOR {color}][{normalized}][/LIGHT][/COLOR] '

                if show_duration and video.get("duration_str") and video["duration_str"] != "0":
                    duration_tag = f'[LIGHT][COLOR gray][{video["duration_str"]}][/COLOR][/LIGHT] '

                if filter_enabled:
                    try:
                        from resources.lib.utils_filter import clean_display_title
                        cleaned_title, _, _, _ = clean_display_title(
                            video["title"],
                            explicit_tags=video.get("tags", []),
                            extension=video.get("extension"),
                            likes=video.get("likes", 0)
                        )
                        label = f'{size_tag}{duration_tag}{cleaned_title}'.strip()
                    except Exception:
                        label = f'{size_tag}{duration_tag}{video["title"]}'.strip()
                else:
                    label = f'{size_tag}{duration_tag}{video["title"]}'.strip()

                li = xbmcgui.ListItem(label=label)
                li.setProperty("IsPlayable", "true")

                wide_img = os.path.join(icons_dir, "WIDE--WEBSHARE.webp") if is_ws else os.path.join(icons_dir, "WIDE--PREHRAJTO.webp")
                icon_img = os.path.join(icons_dir, "FUSE--WEBSHARE.webp") if is_ws else os.path.join(icons_dir, "FUSE--PREHRAJTO.webp")

                li.setArt({
                    "poster": poster_img,
                    "icon": icon_img,
                    "thumb": wide_img,
                    "landscape": wide_img,
                    "fanart": fanart_img,
                    "clearlogo": clearlogo_img
                })

                final_meta = {"title": video["title"], "media_type": "movie"}
                final_meta['source_title'] = f"{prov.upper()} - {video['title']}"

                info_tag = li.getVideoInfoTag()
                info_tag.setTitle(label)
                info_tag.setUniqueIDs({'tmdb': f"stream_{i}"})

                context_menu = _get_context_menu(
                    'search_results',
                    addon=plugin_instance.addon,
                    title=final_meta.get("title", video["title"]),
                    tmdb_id="",
                    media_type="movie",
                    year="",
                    poster="",
                    plot="",
                    props=final_meta,
                    provider=video.get("provider"),
                    video_link=video.get("link"),
                )
                li.addContextMenuItems(_sf_cm_items(context_menu), replaceItems=False)

                meta_key = store_meta_in_cache(final_meta)
                url = get_url(action="play", link=video["link"], provider=video.get("provider"), meta=meta_key)
                xbmcplugin.addDirectoryItem(plugin_instance.handle, url, li, False)

            xbmcplugin.setContent(plugin_instance.handle, "movies")

            try:
                from resources.lib.ui_builder import set_view_mode
                set_view_mode(plugin_instance.handle, plugin_instance.addon, "movies", "search_results")
            except Exception:
                pass


            log("TMDBH BRIDGE - DIRECT TEXT SEARCH | Dokončeno zobrazení výsledků.", xbmc.LOGINFO)
            xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=True, cacheToDisc=False)
            return

        # ======================================================================
        # --- PŮVODNÍ KONTROLA TMDB ID PRO BĚŽNÉ MÓDY
        # ======================================================================

        from resources.lib.utils_tmdbhelper import normalise_tmdb_id
        tmdb_id = normalise_tmdb_id(tmdb_id)

        if media_type == 'episode':
            from resources.lib.utils_tmdbhelper import normalise_episode_numbers
            try:
                params['season'], params['episode'] = normalise_episode_numbers(
                    params.get('season'), params.get('episode'))
            except ValueError as exc:
                notify_error(f"ERROR {exc}", category="TMDB-HELP")
                if is_playback_request:
                    xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
                else:
                    xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
                return

        client = plugin_instance.tmdb_client
        props = {}
        search_title = ""
        search_query = ""
        show_details = None

        if mode == 'smart_play' and media_type in ['tv', 'show']:
            from resources.lib import cache_manager
            history = cache_manager.user_data_get("playback_history") or []
            show_details = client.get_full_details("tv", tmdb_id)
            if not show_details:
                raise ValueError(f"Nelze načíst detaily seriálu: {tmdb_id}")
            coordinates = _tmdbh_next_episode(show_details, history, tmdb_id)
            if coordinates is None:
                notify_info("INFO Není dostupná následující epizoda.", category="TMDB-HELP")
                xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
                return
            next_season, next_episode = coordinates

            media_type = 'episode'
            params['season'] = str(next_season)
            params['episode'] = str(next_episode)
            mode = 'play'

        if media_type == 'movie':
            details = client.get_full_details("movie", tmdb_id)
            if not details: raise ValueError(f"Nelze načíst detaily filmu: {tmdb_id}")
            props = client._build_metadata_props(details, "movie")
            props['media_type'] = 'movie'
            props['tmdb_id'] = tmdb_id
            search_title = props.get('title', '')
            search_query = f"{search_title} {props.get('year', '')}".strip()

        elif media_type == 'episode':
            season, episode = int(params['season']), int(params['episode'])
            props = _episode_playback_metadata(client, tmdb_id, season, episode, show_details=show_details)
            search_title = props['tv_show_title']
            search_query = f"{search_title} S{season:02d}E{episode:02d}"

        elif media_type in ['tv', 'show']:
            details = client.get_full_details("tv", tmdb_id)
            if not details: raise ValueError(f"Nelze načíst detaily seriálu: {tmdb_id}")
            props = client._build_metadata_props(details, "tv")
            props['media_type'] = 'tv'
            props['tmdb_id'] = tmdb_id
            search_title = props.get('title', '')
            search_query = search_title.strip()

        localized_title = None
        if plugin_instance.addon.getSettingBool('trakt_prefer_czech_search'):
            lookup_type = 'tv' if media_type in ['episode', 'show'] else media_type
            loc_title = client.get_localized_title(lookup_type, tmdb_id, 'cs')
            if loc_title:
                localized_title = loc_title
                search_title = loc_title
                if media_type == 'episode':
                    props['tv_show_title'] = loc_title
                    search_query = f"{loc_title} S{int(params.get('season')):02d}E{int(params.get('episode')):02d}"
                else:
                    props['title'] = loc_title
                    search_query = f"{loc_title} {props.get('year', '')}".strip()

        if mode == 'search':
            find_and_list_sources_multi({'meta': props}, plugin_instance, tmdbh_search=True,
                                        _localized_title=localized_title)
            return

        providers = plugin_instance.provider_manager.get_providers_to_search()
        sort_priority = str(plugin_instance.addon.getSetting("multi_provider_sort"))
        sources = _search_providers_parallel(search_query, providers, apply_filters=True, sort_priority=sort_priority)

        if not sources:
            notify_info(f"AUTO-PLAY Nenalezen žádný stream odpovídající filtrům.", category="TMDB-HELP")
            xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
            return

        selected_source = (_select_library_source(sources, plugin_instance.addon)
                           if library_request else sources[0])
        if selected_source is None:
            xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
            return

        if not library_request and (force_lang or force_quality):
            for s in sources:
                tags = s.get('tags', [])
                title_up = s.get('title', '').upper()

                has_lang = True
                if force_lang == 'cz':
                    has_lang = ('DAB' in tags or 'SK' in tags or 'DAB' in title_up or 'CZ ' in title_up)

                has_qual = True
                if force_quality == '1080p':
                    has_qual = ('1080P' in tags or '1080' in title_up)
                elif force_quality == '4k':
                    has_qual = ('4K' in tags or '2160' in title_up or 'UHD' in title_up)
                elif force_quality == '720p':
                    has_qual = ('720P' in tags or '720' in title_up)

                if has_lang and has_qual:
                    selected_source = s
                    break

        if not library_request or plugin_instance.addon.getSettingBool('library_autoplay_enable'):
            notify_ok(f"AUTO-PLAY {props.get('title')}", category="LIBRARY" if library_request else "TMDB-HELP", time=3000)

        win = xbmcgui.Window(10000)
        win.setProperty("play_er.tmdbh_autoplay", "true")

        try:
            resolve_video(
                selected_source["link"],
                selected_source.get("provider"),
                json.dumps(props),
                return_url_only=False,
                plugin_instance=plugin_instance
            )
        finally:
            win.clearProperty("play_er.tmdbh_autoplay")

    except Exception as e:
        log(f"TMDBH BRIDGE - Kritická chyba : {e}\n{traceback.format_exc()}", xbmc.LOGERROR)
        message = f"ERROR {e}" if isinstance(e, ValueError) else "ERROR Selhalo přemostění z TMDB-HELPER."
        notify_error(message, category="TMDB-HELP")
        if is_playback_request: xbmcplugin.setResolvedUrl(plugin_instance.handle, False, xbmcgui.ListItem())
        else: xbmcplugin.endOfDirectory(plugin_instance.handle, succeeded=False, cacheToDisc=False)
