"""Watch-list commands shared by catalogue, episode and widget cards."""

import json
import re

from resources.lib.utils_theme import Colors
from resources.lib.utils import get_url


def positive_id(value):
    value = str(value or '')
    return value if re.fullmatch(r'[1-9][0-9]*', value) else ''


def watch_actions(props, tmdb_id, media_type, context_type='general', *, trakt_id=None):
    kind = {'tvshow': 'tv', 'show': 'tv', 'series': 'tv'}.get(media_type, media_type)
    if kind not in ('movie', 'tv', 'episode', 'season') or not props.get('title'):
        return {}
    ident = positive_id(tmdb_id)
    account_kind = 'movie' if kind == 'movie' else 'tv'
    trakt_kind = 'movie' if kind == 'movie' else 'show'
    local_kind = 'tv' if kind == 'season' else kind
    meta = dict(props, tmdb_id=ident, media_type=local_kind)
    if kind in ('episode', 'season'):
        meta['list_lookup_title'] = props.get('tv_show_title')
        meta['list_lookup_imdb_id'] = props.get('show_imdb_id')
    if kind == 'season':
        meta['title'] = props.get('tv_show_title') or props['title']
        meta.pop('season', None)
    payload = json.dumps(meta, ensure_ascii=False, separators=(',', ':'))

    def command(label, action, color=Colors.ORANGE, **params):
        return f'[COLOR {color}]► {label}[/COLOR]', f'RunPlugin({get_url(action=action, **params)})'

    def resolve(label, destination):
        return command(label, 'resolve_list_action', destination=destination, meta=payload)

    tmdb_label = 'PŘIDAT WATCHLIST'
    if context_type == 'watchlist' and kind in ('movie', 'tv') and ident:
        tmdb_item = command('ODEBRAT Z WATCHLISTU', 'tmdb_remove_watchlist', Colors.RED,
                            tmdb_id=ident, media_type=account_kind)
    else:
        tmdb_item = (command(tmdb_label, 'tmdb_add_watchlist', tmdb_id=ident, media_type=account_kind)
                     if ident else resolve(tmdb_label, 'tmdb'))

    trakt_label = 'PŘIDAT TRAKTLIST'
    native_id = positive_id(trakt_id)
    if native_id:
        trakt_item = command(trakt_label, 'trakt_add_to_watchlist', media_id=native_id, media_type=trakt_kind)
    elif ident:
        trakt_item = command(trakt_label, 'trakt_add_to_watchlist_tmdb', tmdb_id=ident, media_type=trakt_kind)
    else:
        trakt_item = resolve(trakt_label, 'trakt')

    local_label = 'SLEDOVAT POZDĚJI'
    if context_type == 'watch_later' and ident:
        coordinates = {key: meta.get(key) for key in ('season', 'episode')} if kind == 'episode' else {}
        local_item = command('ODEBRAT Z WATCHLATER', 'remove_from_watch_later', Colors.RED,
                             tmdb_id=ident, media_type=local_kind, **coordinates)
    else:
        local_item = (command(local_label, 'add_to_watch_later', meta=payload)
                      if ident else resolve(local_label, 'local'))
    return {'watch_later': local_item, 'trakt_watchlist': trakt_item, 'tmdb_watchlist': tmdb_item}


def resolve_tmdb_id(client, meta, media_type):
    """Resolve external IDs first and require a unique exact title/year fallback."""
    imdb_id = meta.get('list_lookup_imdb_id') if 'list_lookup_imdb_id' in meta else meta.get('imdb_id')
    if re.fullmatch(r'tt[0-9]+', str(imdb_id or '')):
        data = client._fetch(f'find/{imdb_id}', {'external_source': 'imdb_id'},
                             cache_key=f'stremio_find_{imdb_id}', skip_filter=True) or {}
        ids = {positive_id(row.get('id')) for row in data.get(f'{media_type}_results', [])}
        if len(ids) == 1 and '' not in ids:
            return ids.pop()

    is_part = 'list_lookup_title' in meta
    title = meta.get('list_lookup_title') if is_part else meta.get('title')
    titles = (title,) if is_part else (title, meta.get('original_title'))
    names = {str(name).casefold().strip() for name in titles if name}
    if not title:
        return ''
    year = str(meta.get('show_year' if is_part else 'year') or '')
    year = year if re.fullmatch(r'[0-9]{4}', year) else ''
    data = client.search_raw(title, media_type=media_type) or {}
    ids = set()
    for row in data.get('results', []):
        date = row.get('release_date') or row.get('first_air_date') or ''
        names_found = {str(row.get(key) or '').casefold().strip()
                       for key in ('title', 'name', 'original_title', 'original_name')}
        ident = positive_id(row.get('id'))
        if ident and names.intersection(names_found) and (not year or date[:4] == year):
            ids.add(ident)
    return ids.pop() if len(ids) == 1 else ''
