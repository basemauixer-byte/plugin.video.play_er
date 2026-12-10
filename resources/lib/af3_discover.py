"""Validate saved AF3 Discover widget options and translate them to TMDb."""
from datetime import date, timedelta
import math
import re


def _integer(value, minimum, maximum):
    if not re.fullmatch(r'[0-9]{1,9}', str(value)):
        raise ValueError('expected an integer')
    number = int(value)
    if not minimum <= number <= maximum:
        raise ValueError('number out of range')
    return number


def _ids(value):
    values = str(value).split(',')
    if len(values) > 20:
        raise ValueError('too many IDs')
    return sorted({_integer(item.strip(), 1, 999999999) for item in values})


def discover_query(media_type, values, *, today=None):
    """Return normalized URL options and their API parameters, or raise ValueError."""
    date_key = {'movie': 'primary_release_date', 'tv': 'first_air_date'}.get(media_type)
    if date_key is None:
        raise ValueError('unsupported media type')

    options = {}
    sort = values.get('sort') or 'popularity.desc'
    if sort not in ('popularity.desc', 'vote_average.desc', 'vote_count.desc', 'newest'):
        raise ValueError('unsupported sort')
    if values.get('sort'):
        options['sort'] = sort
    query = {'sort_by': f'{date_key}.desc' if sort == 'newest' else sort}

    for option, field, joiner in (
        ('genres', 'with_genres', ','), ('providers', 'with_watch_providers', '|'),
    ):
        if values.get(option):
            ids = list(map(str, _ids(values[option])))
            options[option] = ','.join(ids)
            query[field] = joiner.join(ids)

    if values.get('region'):
        region = str(values['region']).upper()
        if not re.fullmatch(r'[A-Z]{2}', region):
            raise ValueError('invalid region')
        options['region'] = region
        if media_type == 'movie':
            query['region'] = region
    if 'providers' in options:
        if 'region' not in options:
            raise ValueError('providers need a region')
        query['watch_region'] = options['region']

    if values.get('min_votes'):
        count = _integer(values['min_votes'], 0, 999999)
        query['vote_count.gte'] = count
        options['min_votes'] = str(count)
    if values.get('min_rating'):
        rating = float(values['min_rating'])
        if not math.isfinite(rating) or not 0 <= rating <= 10:
            raise ValueError('invalid rating')
        query['vote_average.gte'] = rating
        options['min_rating'] = f'{rating:g}'

    if values.get('days'):
        if values.get('year_from') or values.get('year_to'):
            raise ValueError('choose a relative or a calendar date range')
        current = today or date.today()
        days = _integer(values['days'], 1, 3650)
        options['days'] = str(days)
        query[f'{date_key}.gte'] = (current - timedelta(days=days)).isoformat()
        query[f'{date_key}.lte'] = current.isoformat()
    else:
        for option, suffix, date_suffix in (
            ('year_from', 'gte', '01-01'), ('year_to', 'lte', '12-31'),
        ):
            if values.get(option):
                year = _integer(values[option], 1870, 2100)
                options[option] = str(year)
                query[f'{date_key}.{suffix}'] = f'{year}-{date_suffix}'
        if options.get('year_from', '1870') > options.get('year_to', '2100'):
            raise ValueError('date range reversed')

    if values.get('widget_limit'):
        options['widget_limit'] = str(_integer(values['widget_limit'], 1, 40))
    return options, query


def load_presets(path):
    """Read named Discover filters from the active Kodi profile."""
    import json
    from pathlib import Path

    try:
        with Path(path).open(encoding='utf-8') as file:
            data = json.load(file)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}

    presets = {}
    for key, row in data.items():
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,49}', key) or not isinstance(row, dict):
            continue
        label, kind = row.get('label'), row.get('type')
        if not isinstance(label, str) or not label.strip() or kind not in ('movie', 'tv'):
            continue
        try:
            options, _ = discover_query(kind, row)
        except (TypeError, ValueError):
            continue
        presets[key] = (label.strip(), kind, options)
    return presets


def profile_presets():
    import xbmcvfs

    return load_presets(xbmcvfs.translatePath(
        'special://profile/DATA--PLAY/AF3-WIDGETS/DISCOVER-PRESETS.JSON'))
