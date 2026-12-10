"""Server-side query preferences shared by Kodi and episode monitoring."""
import math
import unicodedata


def prehraj_preferences(addon, filtering):
    def index(name, maximum):
        try:
            value = float(addon.getSetting(name))
            return int(max(0, min(maximum, value))) if math.isfinite(value) else 0
        except (TypeError, ValueError, OverflowError):
            return 0

    sort = index('prehrajto_api_sort', 2)
    quality = index('prehrajto_api_quality', 9)
    params = {}
    if filtering or sort:
        params['sort'] = 'popularity' if sort == 1 else 'relevance'
    if quality:
        params['quality'] = ('', '4k', '1080p', '720p', '1440p', '480p', '360p', '240p', '8k', '8k_more')[quality]
    return params


def webshare_preferences(addon):
    def normalize(value):
        return ''.join(c for c in unicodedata.normalize('NFKD', value.strip("'"))
                       if not unicodedata.combining(c)).upper()

    CATEGORIES = ['', 'video', 'images', 'audio', 'archives', 'docs', 'adult']
    SORTS = ['', 'recent', 'rating', 'largest', 'smallest']


    cat_map = {
        "": "",
        "VIDEO": "video",
        "OBRAZKY": "images",
        "AUDIO": "audio",
        "ARCHIVY": "archives",
        "DOKUMENTY": "docs",
        "PRO DOSPELE": "adult",
        "PRODOSPELE": "adult",
    }


    sort_map = {
        "": "",
        "RELEVANCE": "",
        "RECENT": "recent",
        "HODNOCENI": "rating",
        "NEJVETSI": "largest",
        "NEJMENSI": "smallest",
    }


    raw_cat = addon.getSetting("webshare_category") or "VIDEO"
    raw_sort = addon.getSetting("webshare_sort") or "RELEVANCE"

    raw_cat_norm = normalize(raw_cat)
    raw_sort_norm = normalize(raw_sort)

    if raw_cat.isdigit():
        idx = int(raw_cat)
        category = CATEGORIES[idx] if 0 <= idx < len(CATEGORIES) else ''
    else:
        category = cat_map.get(raw_cat_norm, '')

    if raw_sort.isdigit():
        idx = int(raw_sort)
        sort = SORTS[idx] if 0 <= idx < len(SORTS) else ''
    else:
        sort = sort_map.get(raw_sort_norm, '')

    return {"category": category, "sort": sort}
