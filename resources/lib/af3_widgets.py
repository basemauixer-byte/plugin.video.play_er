"""Direct PLAY.ER catalogue routes and widget source menu for Arctic Fuse 3."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
from pathlib import Path

from resources.lib import af3_discover


_GROUPS = {'homewidgets': 33051, '1101widgets': 33052, '1102widgets': 33053,
           '1103widgets': 33104}
_WIDGET_PARAMS = ContextVar('af3_widget_params', default={})
_WIDGET_LIMIT = ContextVar('af3_widget_limit', default=None)
_LOCALIZED_LABEL_PREFIX = '$ADDON[plugin.video.play_er '

_PUBLIC_TMDB = {
    'af3_tmdb_search': ('search_raw', ('movie', 'tv')),
    'listing_trending': ('list_trending', ('movie', 'tv')),
    'listing_now_playing': ('list_now_playing', ('movie',)),
    'listing_upcoming': ('list_upcoming', ('movie',)),
    'listing_top_rated': ('list_top_rated', ('movie', 'tv')),
    'listing_airing_today': ('list_airing_today', ('tv',)),
    'listing_on_the_air': ('list_on_the_air', ('tv',)),
    'listing_discover': ('list_discover', ('movie', 'tv')),
    'listing_genre': ('list_by_genre', ('movie', 'tv')),
}


def _explicit_widget(params):
    return str(params.get('is_widget', '')).lower() == 'true'


@contextmanager
def widget_request(params):
    limit = None
    if _explicit_widget(params):
        value = str(params.get('widget_limit', ''))
        if value.isascii() and value.isdecimal() and len(value) <= 2 and 1 <= int(value) <= 40:
            limit = int(value)
    request = _WIDGET_PARAMS.set(params if _explicit_widget(params) else {})
    token = _WIDGET_LIMIT.set(limit)
    try:
        yield
    finally:
        _WIDGET_LIMIT.reset(token)
        _WIDGET_PARAMS.reset(request)


def widget_limit():
    return _WIDGET_LIMIT.get()


def is_public_widget(params):
    return (_explicit_widget(params)
            and params.get('full_list') != 'true'
            and params.get('type') in _PUBLIC_TMDB.get(params.get('action'), ('', ()))[1])


def is_readonly_trakt_widget(params):
    categories = {'trakt_in_progress': ('movies', 'episodes'), 'trakt_watchlist': ('movies', 'shows')}
    return (_explicit_widget(params)
            and params.get('category') in categories.get(params.get('action'), ())
            and not {'remove', 'reauth', 'show_id'}.intersection(params))


def run_tmdb_catalogue(client, params):
    action, kind = params['action'], params.get('type')
    page = params.get('page', '1')
    handler = getattr(client, _PUBLIC_TMDB[action][0])
    if action == 'af3_tmdb_search':
        query = params.get('q', '').strip()
        data = handler(query, media_type=kind) if query else {'results': []}
        if not isinstance(data, dict) or not isinstance(data.get('results'), list):
            import xbmcplugin

            return xbmcplugin.endOfDirectory(client._handle, succeeded=False, cacheToDisc=False)
        return client.list_items(data, kind, 1, action)
    if action == 'listing_discover':
        return handler(page, kind, params)
    if action == 'listing_genre':
        return handler(page, kind, params.get('id'))
    if action == 'listing_trending':
        return handler(int(page), kind, params.get('time_window', 'week'))
    return handler(page, kind)


def show_menu(addon, handle, group=None):
    import xbmcgui
    import xbmcplugin
    from resources.lib.utils import get_url
    from resources.lib.utils_theme import Colors, Icons

    if not group:
        entries = [(f'[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]{addon.getLocalizedString(label)}',
                    get_url(action='af3_widgets', group=key)) for key, label in _GROUPS.items()]
    elif group == 'discover':
        entries = [(f'[B][COLOR {Colors.ORANGE}]► [/COLOR][/B]{label}',
                    get_url(action='listing_discover', type=kind, preset=key, is_widget='true'))
                   for key, (label, kind, _) in af3_discover.profile_presets().items()]
    elif group in _GROUPS:
        folder = Path(addon.getAddonInfo('path')) / 'resources' / 'custom' / 'af3-play_er'
        with (folder / f'skinvariables-shortcut-{group}.json').open(encoding='utf-8') as file:
            entries = [(row['label'], row['path']) for row in json.load(file)]
    else:
        xbmcplugin.endOfDirectory(handle, succeeded=False, cacheToDisc=False)
        return

    for label, path in entries:
        if label.startswith(_LOCALIZED_LABEL_PREFIX):
            label = addon.getLocalizedString(int(label[len(_LOCALIZED_LABEL_PREFIX):-1]))
        card = xbmcgui.ListItem(label=label)
        card.setArt({'icon': Icons.FOLDER, 'fanart': addon.getAddonInfo('fanart')})
        xbmcplugin.addDirectoryItem(handle, path, card, isFolder=True)
    xbmcplugin.endOfDirectory(handle, cacheToDisc=False)


def add_more(handle, count):
    params = _WIDGET_PARAMS.get()
    if not count or params.get('widget_more') != 'true':
        return

    import xbmcaddon

    addon = xbmcaddon.Addon('plugin.video.play_er')
    if not addon.getSettingBool('af3_widget_more'):
        return

    from urllib.parse import urlencode
    import xbmcgui
    import xbmcplugin
    from resources.lib.utils_theme import Icons

    query = {key: value for key, value in params.items()
             if key not in ('widget_more', 'widget_limit', 'is_widget', 'widget', 'widget_id', 'reload')}
    query['full_list'] = 'true'
    card = xbmcgui.ListItem(label=addon.getLocalizedString(33082), offscreen=True)
    card.setProperty('specialsort', 'bottom')
    card.setArt({key: Icons.NEXT_PAGE for key in ('icon', 'poster', 'thumb', 'landscape')})
    xbmcplugin.addDirectoryItem(handle, 'plugin://plugin.video.play_er/?' + urlencode(query), card, True)
