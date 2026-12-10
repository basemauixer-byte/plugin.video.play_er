"""Read-only IntroDB/SkipDB evidence, resolution and background refresh.

Contains data from IntroDB (introdb.app), available under the ODbL.
SkipDB data: https://skipdb.tv/license (ODbL 1.0 + Service Provider Reciprocity).
"""

from collections import defaultdict
import csv
from dataclasses import astuple, dataclass
import gzip
from hashlib import sha256
import json
from math import isfinite
import re
from statistics import median
from tempfile import TemporaryFile
from threading import Thread
import time
from urllib.parse import urlsplit

from resources.lib.smart_skip_store import SnapshotStore


INTRO_EXPORT = 'https://data.introdb.app/latest/'
SKIP_EXPORTS = (
    'https://skipdb.tv/api/dump',
    'https://api.skipdb.tv/api/dump',
    'https://github.com/SkipDB-TV/skipdb/releases/latest/download/skipdb-dump.json',
)
KINDS = {'intro', 'recap', 'outro', 'preview', 'post-credits'}
KINDS_TO_SKIP = ('intro', 'outro', 'recap')
DAY = 86400
_IMDB = re.compile(r'tt[0-9]{1,14}\Z')
_stores = {}


@dataclass(frozen=True)
class Segment:
    provider: str
    season: int
    episode: int
    kind: str
    start: int
    end: int
    duration: int
    confidence: float


@dataclass(frozen=True)
class Decision:
    kind: str
    start: int = 0
    end: int = 0
    confirm: bool = True
    samples: int = 0
    source: str = ''


def _integer(value):
    return int(value or 0)


def _canonical_imdb(value):
    if isinstance(value, str) and _IMDB.fullmatch(value):
        return f'tt{value[2:].zfill(7)}'
    return ''


def _normalize(imdb, row):
    imdb = _canonical_imdb(imdb)
    if not imdb or row.kind not in KINDS:
        raise ValueError('Unknown segment identity')
    values = (row.season, row.episode, row.start, row.end, row.duration)
    if (any(not isinstance(n, int) or not 0 <= n < 2**31 for n in values)
            or (row.start >= row.end and (row.start != 0 or row.end != 0))
            or not isfinite(row.confidence) or not 0 <= row.confidence <= 1):
        raise ValueError('Invalid segment data')
    return (imdb, *values[:2], row.kind, *values[2:], row.confidence)


def _introdb_row(row, absent=False):
    return _normalize(row['imdb_id'], Segment(
        'introdb', _integer(row['season']), _integer(row['episode']),
        row['segment'].replace('_', '-'), 0 if absent else _integer(row['start_ms']),
        0 if absent else _integer(row['end_ms']), 0,
        1 if absent else float(row.get('confidence') or .65)))


def _skipdb_row(row):
    # Votes are a bounded quality signal. Approval alone is not consensus.
    up, down = _integer(row.get('votes_up')), _integer(row.get('votes_down'))
    confidence = max(.25, min(.98, .78 + .04 * min(up, 5) - .08 * min(down, 5)))
    end = row.get('end_ms')
    if end is None:
        end = row.get('duration_ms')
    return _normalize(row['imdb_id'], Segment(
        'skipdb', _integer(row.get('season')), _integer(row.get('episode')),
        row['segment_type'], _integer(row['start_ms']), _integer(end),
        _integer(row.get('duration_ms')), confidence))


def _response_row(provider, season, episode, kind, item, duration=0):
    confidence = item.get('confidence')
    confidence = .65 if confidence is None else float(confidence)
    segment = Segment(provider, season, episode, kind, _integer(item['start_ms']),
                      _integer(item['end_ms']), duration, confidence)
    _normalize('tt0000000', segment)
    return segment


def introdb_response(data, season, episode):
    rows = []
    for kind in ('intro', 'recap', 'outro', 'post-credits'):
        key = kind.replace('-', '_')
        item = data.get(key)
        if item is not None:
            rows.append(_response_row('introdb', season, episode, kind, item))
        elif kind != 'post-credits' and data.get('no_' + key) is True:
            rows.append(Segment('introdb', season, episode, kind, 0, 0, 0, 1))
    return rows, 0


def skipdb_response(data, season, episode, duration):
    rows = []
    for kind in ('intro', 'recap', 'outro', 'preview'):
        item = data['segments'].get(kind)
        if item is None:
            continue
        match = item.get('match')
        if match == 'out-of-range' and kind != 'preview':
            continue
        # Request adjust=none. Offset still encodes requested minus reference runtime.
        reference = duration - _integer(item.get('offset_ms')) if match in ('exact', 'shifted', 'out-of-range') else 0
        rows.append(_response_row('skipdb', season, episode, kind, item, reference))
    length = _integer(data.get('intro_length_estimate_ms'))
    return rows, length if 5000 <= length <= 300000 else 0


def _matched(row, duration):
    """Align credits by time left and intros only across near-identical cuts."""
    if row.confidence < .60 or not 0 <= row.start < row.end:
        return None
    if row.duration and abs(row.duration - duration) > (15000 if row.kind == 'outro' else 2000):
        return None
    shift = (duration - row.duration) if row.kind == 'outro' and row.duration else 0
    start, end = row.start + shift, row.end + shift
    if not 0 <= start < end <= duration or end - start > (900000 if row.kind == 'outro' else 300000):
        return None
    return start, end


def exact(rows, kind, duration, *, allow_intro_estimate=False):
    rows = list(rows)
    candidates = []
    for row in rows:
        if row.kind != kind:
            continue
        if timing := _matched(row, duration):
            score = row.confidence + (.30 if row.duration else 0) + (.24 if row.provider == 'skipdb' else 0)
            candidates.append((score, row, timing))
    absent = {row.provider for row in rows if row.kind == kind and row.start == row.end == 0
              and row.confidence >= .70}
    # A preview/post-credits signal prevents a jump to the next episode.
    if kind == 'outro' and any(r.kind in ('post-credits', 'preview') and r.end > r.start for r in rows):
        return Decision('protected')
    if 'skipdb' in absent or (absent and not any(row.provider == 'skipdb' for _, row, _ in candidates)):
        return Decision('absent')
    if not candidates:
        return None
    _, best, (start, end) = max(candidates, key=lambda item: (item[0], item[1].provider == 'skipdb'))
    other = [(a, b) for _, row, (a, b) in candidates if row.provider != best.provider]
    agree = any(abs(start - a) <= 3000 and abs(end - b) <= 3000 for a, b in other)
    conflict = bool(other) and not agree
    matching_runtime = best.duration or any(
        row.duration and row.provider != best.provider and abs(start - a) <= 3000 and abs(end - b) <= 3000
        for _, row, (a, b) in candidates
    )
    confirm = bool(absent) or conflict or not (matching_runtime and (best.confidence >= .74 or agree))
    if (allow_intro_estimate and kind == 'intro' and not matching_runtime
            and not absent and not conflict and (agree or best.confidence >= .85)
            and not any(row.kind == 'intro' and row.duration and row.confidence >= .70
                        and abs(row.duration - duration) > 2000 for row in rows)):
        # No verified runtime, but enough evidence to offer a conservative
        # estimate subject to the user's separate estimate timeout setting.
        return Decision('estimate', start, end, source=best.provider)
    if kind == 'outro':
        if any(duration - bounds[1] > 2500 for _, _, bounds in candidates):
            return Decision('protected')
        confirm |= not best.duration or abs(duration - best.duration) > 2000
    return Decision('exact', start, end, confirm, source=best.provider)


def _consensus(values, tolerance):
    center = median(values)
    inliers = [value for value in values if abs(value - center) <= tolerance]
    if len(inliers) * 5 < len(values) * 4 or median(abs(value - center) for value in inliers) > tolerance / 2:
        return None
    return round(median(inliers))


def estimate(rows, kind, season, duration, *, cross=False):
    protected = {(r.season, r.episode) for r in rows
                 if r.kind in ('post-credits', 'preview') and r.end > r.start}
    missing = {(r.season, r.episode) for r in rows if r.kind == kind and r.start == r.end == 0}
    runtimes = defaultdict(set)
    if kind == 'outro':
        for row in rows:
            if row.duration and row.confidence >= .70:
                runtimes[row.season, row.episode].add(row.duration)
    samples = {}
    for row in rows:
        key = row.season, row.episode
        if (row.season == 0 or (row.season == season) == cross or row.kind != kind
                or key in missing or row.confidence < .70 or not row.end > row.start):
            continue
        reference = row.duration
        if kind == 'outro' and not reference:
            version_lengths = runtimes.get(key)
            if version_lengths and max(version_lengths) - min(version_lengths) <= 2000:
                reference = round(median(version_lengths))
        if reference and abs(reference - duration) > max(90000, duration * .2):
            continue
        if kind == 'outro' and (key in protected or not reference or abs(reference - row.end) > 2000):
            continue
        score = row.confidence + (.10 if row.duration else 0) + (.04 if row.provider == 'skipdb' else 0)
        if key not in samples or samples[key][0] < score:
            samples[key] = (score, row, reference)
    n = len(samples)
    minimum = (8 if cross else 4) if kind == 'recap' else (6 if cross else 3)
    if n < minimum or (cross and len({key[0] for key in samples}) < 2):
        return None
    if kind == 'recap':
        absent = sum(s > 0 and ((s == season) != cross) for s, _ in missing)
        if n * 5 < (n + absent) * 4:
            return None
        if cross and sum(s == season for s, _ in missing) >= 2:
            return None
    if kind == 'outro':
        tail = _consensus([reference - row.start for _, row, reference in samples.values()], 5000)
        if tail is not None and 5000 <= tail <= min(180000, duration // 3):
            return Decision('estimate', duration - tail, duration, samples=n)
        return None
    data = [row for _, row, _ in samples.values()]
    lengths = [row.end - row.start for row in data]
    tolerance = 4000 if kind == 'recap' else 5000
    length = _consensus(lengths, tolerance)
    if length is None or not 5000 <= length <= 300000:
        return None
    start = _consensus([row.start for row in data], tolerance)
    end = _consensus([row.end for row in data], tolerance)
    if (start is not None and end is not None and 0 <= start < end < duration
            and abs(end - start - length) <= tolerance):
        if kind != 'recap' or (start <= 30000 and end <= 180000):
            return Decision('estimate', start, end, samples=n)
    return Decision('length', end=length, samples=n) if kind == 'intro' else None


def skipdb_rows(stream):
    """Stream rows of the SkipDB JSON export without allocating the whole dump."""
    decoder = json.JSONDecoder()
    buffer = ''
    limit = 1024 * 1024

    def fill():
        nonlocal buffer
        chunk = stream.read(65536)
        if not chunk:
            return False
        buffer += chunk
        if len(buffer) > limit:
            raise ValueError('Oversized SkipDB export entry')
        return True

    def peek():
        nonlocal buffer
        while not (buffer := buffer.lstrip()) and fill():
            pass
        return buffer[:1]

    def take(char):
        nonlocal buffer
        if peek() != char:
            raise ValueError('Malformed SkipDB export')
        buffer = buffer[1:]

    def value():
        nonlocal buffer
        peek()
        while True:
            try:
                result, end = decoder.raw_decode(buffer)
                # A number can end at the buffer edge without being complete.
                if end == len(buffer) and fill():
                    continue
                buffer = buffer[end:]
                return result
            except json.JSONDecodeError:
                if not fill():
                    raise ValueError('Truncated SkipDB export') from None

    header = {}
    take('{')
    while True:
        key = value()
        take(':')
        if key == 'segments':
            take('[')
            break
        header[key] = value()
        take(',')

    def iterate():
        count = 0
        while peek() != ']':
            row = value()
            if not isinstance(row, dict):
                raise ValueError('Invalid SkipDB row')
            count += 1
            if row.get('status', 'approved') == 'approved':
                yield row
            if peek() == ']':
                break
            take(',')
        take(']')
        while peek() == ',':
            take(',')
            key = value()
            take(':')
            header[key] = value()
        take('}')
        if peek() or count != header.get('count'):
            raise ValueError('Incomplete SkipDB export')
    return header, iterate()


def _download(http, url, target, *, limit, etag='', stop=None):
    headers = {'If-None-Match': etag} if etag else {}
    deadline = time.monotonic() + 180
    with http.get(url, headers=headers, stream=True, timeout=(5, 15)) as reply:
        if reply.status_code == 304:
            return None, etag
        reply.raise_for_status()
        digest = sha256()
        size = 0
        for data in reply.iter_content(128 * 1024):
            if (stop is not None and stop.is_set()) or time.monotonic() > deadline:
                raise RuntimeError('Snapshot download interrupted')
            size += len(data)
            if size > limit:
                raise ValueError('Provider export exceeds the import limit')
            digest.update(data)
            target.write(data)
        target.seek(0)
        return (size, digest.hexdigest()), reply.headers.get('ETag', '')[:255]


def _introdb_refresh(http, store, state, now, stop):
    from contextlib import ExitStack
    reply = http.get(INTRO_EXPORT + 'manifest.json', timeout=(4, 8),
                     headers={'If-None-Match': state[1]} if state[1] else {})
    if reply.status_code == 304:
        store.checked('introdb', now)
        return
    reply.raise_for_status()
    manifest = reply.json()
    revision = manifest['generated_at']
    etag = reply.headers.get('ETag', '')[:255]
    if revision <= state[0]:
        store.checked('introdb', now, etag)
        return
    specs = {file['name']: file for file in manifest['files']}
    with ExitStack() as stack:
        downloaded = []
        for name in ('segments.csv.gz', 'segmentless.csv.gz'):
            spec = specs[name]
            file = stack.enter_context(TemporaryFile())
            info, _ = _download(http, INTRO_EXPORT + name, file, limit=32 * 1024**2, stop=stop)
            if info != (spec['bytes'], spec['sha256']):
                raise ValueError('IntroDB snapshot checksum mismatch')
            downloaded.append((file, spec['rows']))

        def rows():
            for absent, (file, expected) in enumerate(downloaded):
                with gzip.open(file, 'rt', encoding='utf-8', newline='') as source:
                    count = 0
                    for row in csv.DictReader(source):
                        count += 1
                        if count % 2000 == 0 and stop.is_set():
                            raise RuntimeError('Snapshot import interrupted')
                        yield _introdb_row(row, bool(absent))
                    if count != expected:
                        raise ValueError('Incomplete IntroDB export')

        store.replace('introdb', revision, etag, rows(), now)


def _skipdb_refresh(http, store, state, now, stop):
    from io import TextIOWrapper
    failure = None
    for url in SKIP_EXPORTS:
        try:
            with TemporaryFile() as file:
                summary, etag = _download(http, url, file, limit=256 * 1024**2,
                                          etag=state[1], stop=stop)
                if summary is None:
                    store.checked('skipdb', now)
                    return
                with TextIOWrapper(file, encoding='utf-8') as text:
                    header, data = skipdb_rows(text)
                    revision = header.get('generated_at')
                    if not revision:
                        raise ValueError('SkipDB export has no generation timestamp')
                    if revision <= state[0]:
                        store.checked('skipdb', now, etag)
                        return

                    def rows():
                        for index, row in enumerate(data):
                            if index % 2000 == 0 and stop.is_set():
                                raise RuntimeError('Snapshot import interrupted')
                            yield _skipdb_row(row)

                    store.replace('skipdb', revision, etag, rows(), now)
                return
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            failure = exc
            if stop.is_set():
                break
    raise RuntimeError('SkipDB snapshot unavailable') from failure


def _store(cache):
    # Recreate the schema adapter if the configured SQL target changes.
    addon = cache.ADDON
    key = (cache.DB_TYPE, cache.CACHE_DB_PATH,
           tuple(addon.getSetting(name) for name in ('db_host', 'db_port', 'db_name')) if addon else ())
    if key not in _stores:
        _stores.clear()
        _stores[key] = SnapshotStore(cache.db_connection)
    return _stores.get(key) or SnapshotStore(cache.db_connection)


def refresh_loop(stop):
    """Run only in the Kodi service, separate from the playback worker."""
    import requests
    import xbmc
    import xbmcaddon
    from resources.lib import cache_manager
    from resources.lib.utils_logging import log

    last_prune = 0
    with requests.Session() as http:
        http.headers['User-Agent'] = 'PLAY.ER/SmartSkip'
        while not stop.is_set():
            try:
                addon = xbmcaddon.Addon('plugin.video.play_er')
                if addon.getSettingBool('enable_skip_recap') or any(
                        addon.getSettingBool('enable_skip_' + key)
                        and addon.getSetting('skip_' + key + '_mode') == 'AUTOMATIC'
                        for key in ('intro', 'credits')):
                    cache_manager._cache_set_globals(addon)
                    store = _store(cache_manager)
                    now = int(time.time())
                    if now - last_prune >= DAY:
                        store.prune_cache(now)
                        last_prune = now
                    states = store.sources()
                    for provider, refresh in (('introdb', _introdb_refresh), ('skipdb', _skipdb_refresh)):
                        state = states.get(provider, ('', '', 0))
                        if stop.is_set() or now - state[2] < DAY:
                            continue
                        try:
                            refresh(http, store, state, now, stop)
                        except Exception as exc:
                            if not stop.is_set():
                                log(f'SMART SKIP - {provider} snapshot failed: {type(exc).__name__}', xbmc.LOGWARNING)
                                store.checked(provider, now - DAY + 3600)
            except Exception as exc:
                log(f'SMART SKIP - refresh unavailable: {type(exc).__name__}', xbmc.LOGWARNING)
            stop.wait(60)


def _provider_config(addon, provider):
    default = {'introdb': 'https://api.introdb.app', 'skipdb': 'https://api.skipdb.tv'}[provider]
    endpoint = (addon.getSetting('smart_' + provider + '_api').strip() if addon else '') or default
    key = addon.getSetting('smart_' + provider + '_key').strip() if addon else ''
    url = urlsplit(endpoint)
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.query or url.fragment):
        raise ValueError('Provider API URL must be an HTTPS base URL')
    return endpoint.rstrip('/'), key


def _online(http, cache, provider, imdb, season, episode, duration):
    runtime = round(duration / 1000)
    endpoint, api_key = _provider_config(cache.ADDON, provider)
    api_scope = sha256(endpoint.encode()).hexdigest()
    key = (2, api_scope, provider, imdb, season, episode, runtime if provider == 'skipdb' else 0)
    entry = cache.cache_get('SMART_SKIP_ONLINE', key)
    if entry is not None and entry['expires'] > time.time():
        return [Segment(*values) for values in entry['rows']], entry['length']
    if cache.cache_get('SMART_SKIP_BACKOFF', api_scope, max_age=300):
        return [], 0
    params = dict(imdb_id=imdb, season=season, episode=episode)
    url = endpoint + '/segments'
    parser = introdb_response
    args = season, episode
    if provider == 'skipdb':
        url = endpoint + '/api/segments'
        params.update(duration=runtime, adjust='none')
        parser = skipdb_response
        args += (1000 * runtime,)
    headers = {'User-Agent': 'PLAY.ER/SmartSkip'}
    if api_key:
        headers['X-API-Key'] = api_key
    try:
        reply = http.get(url, params=params, timeout=(2, 2.5), headers=headers,
                         allow_redirects=not api_key)
        if reply.status_code == 429 or reply.status_code >= 500:
            cache.cache_set('SMART_SKIP_BACKOFF', api_scope, True)
            return [], 0
        if not 200 <= reply.status_code < 300 and reply.status_code != 404:
            return [], 0
    except OSError:
        cache.cache_set('SMART_SKIP_BACKOFF', api_scope, True)
        return [], 0
    if reply.status_code == 404:
        rows, length = [], 0
    else:
        reply.raise_for_status()
        rows, length = parser(reply.json(), *args)
    cache.cache_set('SMART_SKIP_ONLINE', key, {
        'rows': [astuple(row) for row in rows], 'length': length,
        'expires': time.time() + (12 * 3600 if rows or length else 1800),
    })
    return rows, length


def _imdb_id(meta, tmdb_client):
    if imdb := _canonical_imdb(meta.get('show_imdb_id')):
        return imdb
    # Episode imdb_id may name an episode. Only use the show's external IDs.
    show = meta.get('show_external_ids')
    if isinstance(show, dict) and (imdb := _canonical_imdb(show.get('imdb_id'))):
        return imdb
    if tmdb_client and meta.get('tmdb_id'):
        details = tmdb_client._fetch(f"tv/{int(meta['tmdb_id'])}/external_ids") or {}
        return _canonical_imdb(details.get('imdb_id'))
    return ''


def resolve(meta, tmdb_client, duration, kinds):
    import requests
    from resources.lib import cache_manager as cache

    imdb = _imdb_id(meta, tmdb_client)
    if not imdb:
        return {}
    season, episode = int(meta['season']), int(meta['episode'])
    if season < 0 or episode < 1 or duration < 5000:
        return {}
    store = _store(cache)
    try:
        local = [Segment(*row) for row in store.rows(imdb, season, episode)]
    except Exception:
        local = []
    kinds = tuple(kinds)
    result = {kind: exact(local, kind, duration) for kind in kinds}
    missing = {kind for kind in kinds if result[kind] is None or
               (result[kind].kind == 'exact' and result[kind].confirm)}
    estimated_length = 0
    if missing:
        online = []
        # SkipDB is the first online request. IntroDB fills gaps or verifies
        # uncertain matches instead of issuing two calls unconditionally.
        with requests.Session() as http:
            for provider in ('skipdb', 'introdb'):
                if provider == 'introdb' and all(
                    (decision := exact([*local, *online], kind, duration))
                    and (decision.kind != 'exact' or not decision.confirm)
                    for kind in missing
                ):
                    break
                try:
                    rows, length = _online(http, cache, provider, imdb, season, episode, duration)
                except (requests.RequestException, KeyError, TypeError, ValueError):
                    continue
                online.extend(rows)
                estimated_length = max(estimated_length, length)
        for kind in kinds:
            result[kind] = exact([*local, *online], kind, duration,
                                 allow_intro_estimate=True) or result[kind]

    unresolved = [kind for kind, decision in result.items() if kind in KINDS_TO_SKIP and decision is None]
    if not unresolved:
        return result
    try:
        revisions = store.revisions()
        # Run estimates against exact current duration; reuse safe offline samples
        # and invalidate when either imported snapshot changes.
        key = (4, imdb, season, round(duration / 1000))
        entry = cache.cache_get('SMART_SKIP_STATS', key)
        if entry is None or tuple(entry['revisions']) != revisions:
            refs = [Segment(*row) for row in store.rows(imdb)]
            computed = {}
            for kind in KINDS_TO_SKIP:
                guess = estimate(refs, kind, season, duration)
                if not guess or guess.kind == 'length':
                    fallback = estimate(refs, kind, season, duration, cross=True)
                    if fallback and (not guess or fallback.kind != 'length'):
                        guess = fallback
                if guess:
                    computed[kind] = vars(guess)
            entry = {'revisions': revisions, 'decisions': computed}
            cache.cache_set('SMART_SKIP_STATS', key, entry)
        cached = entry['decisions']
        for kind in unresolved:
            if kind in cached:
                result[kind] = Decision(**cached[kind])
    except Exception:
        pass
    if 'intro' in unresolved and estimated_length and (
            result['intro'] is None or result['intro'].kind == 'length'):
        result['intro'] = Decision('length', end=estimated_length, source='skipdb')
    return result


class PlaybackLookup:
    """One bounded lookup per episode. The playback thread only polls state."""

    def __init__(self, meta, tmdb_client, kinds):
        self.meta = dict(meta)
        self.tmdb_client = tmdb_client
        self.kinds = kinds
        self.duration = 0
        self.initial_position = 0
        self.result = None
        self.deadline = 0

    def poll(self, seconds, position):
        if self.result is not None:
            return self.result
        if not self.deadline:
            self.deadline = time.monotonic() + 7
            self.initial_position = position
            self.duration = round(seconds * 1000)
            Thread(target=self._load, name='play-er-smart-skip', daemon=True).start()
        if time.monotonic() >= self.deadline:
            return {}
        return None

    def _load(self):
        try:
            result = resolve(self.meta, self.tmdb_client, self.duration, self.kinds)
        except Exception:
            result = {}
        # A late response can populate the cache but cannot replace manual mode.
        if time.monotonic() < self.deadline:
            self.result = result
