"""Local snapshots for AF3 directory views of PLAY.ER catalogues."""

import hashlib
import json

import xbmc

from resources.lib import af3_widgets, cache_manager
from resources.lib.data_paths import data_path
from resources.lib.trakt_widget_cache import WidgetCache
from resources.lib.utils_settings import get_setting_int_with_bounds


_MEDIA_KEYS = ('tmdb_id', 'media_type', 'title', 'original_title', 'tv_show_title',
               'season', 'episode', 'year', 'premiered', 'genre', 'studio', 'duration',
               'poster', 'fanart', 'thumb', 'clearlogo', 'landscape', 'banner', 'clearart',
               'keyart', 'discart', 'tvshow.poster', 'tvshow.fanart', 'tvshow.clearlogo',
               'rating', 'votes', 'plot', 'source_title',
               'imdb_id', 'tvdb_id', 'cast_full', 'mpaa',
               '_play_er_auto_prediction')


def select_metadata(meta):
    return {key: meta[key] for key in _MEDIA_KEYS if key in meta}


def is_widget(params):
    if params.get('full_list') == 'true':
        return False
    flags = ('is_widget', 'widget', 'widget_id')
    return (any(str(params.get(flag, '')).lower() not in ('', '0', 'false', 'no') for flag in flags)
            or xbmc.getCondVisibility('Window.IsVisible(home)'))


def limit(addon):
    return af3_widgets.widget_limit() or get_setting_int_with_bounds(addon, 'af3_widget_items', 20, 6, 40)


def recommendation_ttl(addon):
    return 3600 * get_setting_int_with_bounds(addon, 'af3_trakt_recommendation_hours', 6, 1, 24)


def _identity(*parts):
    return hashlib.sha256(json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def snapshot(addon, key, ttl, loader, stale_for=86400):
    settings = ('db_type', 'db_host', 'db_port', 'db_name', 'db_user', 'cache_data_path')
    account = _identity(*(addon.getSetting(name) for name in settings))
    return WidgetCache(data_path('CATALOG-WIDGETS.db')).get(
        account, _identity(key), loader, ttl, stale_for=stale_for)


def user_rows(addon, source):
    revision = cache_manager.recommendation_widget_epoch(source)

    def load():
        try:
            rows = cache_manager.user_data_get(source) or []
            clean = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if source == 'new_episodes':
                    fields = ('tmdb_id', 'season', 'episode', 'show_name', 'episode_title',
                              'air_date', 'plot', 'poster', 'fanart', 'thumb', 'genre', 'studio')
                    clean.append({key: row[key] for key in fields if key in row})
                else:
                    meta = row.get('meta', row)
                    if isinstance(meta, dict):
                        clean.append(select_metadata(meta))
            return clean if revision == cache_manager.recommendation_widget_epoch(source) else None
        except cache_manager.CacheStorageError:
            return None

    return snapshot(addon, ('user', source, revision), 45, load, stale_for=900)
