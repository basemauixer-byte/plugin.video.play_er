"""Persistent series intro marks and their playback-time window."""

from contextlib import closing
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
import re
import sqlite3


@dataclass(frozen=True)
class IntroRange:
    start: float
    end: float

    def __post_init__(self):
        if not (isfinite(self.start) and isfinite(self.end) and 0 <= self.start < self.end):
            raise ValueError('Invalid intro range')


def prompt_bounds(start, end, before, after):
    """Opening and closing positions, measured on the playback clock."""
    return max(0, start - before), min(start + after, end)


SKIP_SEPARATOR = ' [COLOR orange][B]•[/B][/COLOR] '


def skip_episode_label(meta, text, *, series_fallback=''):
    """Use the same two-line caption for the current or upcoming episode."""
    series = str(meta.get('tv_show_title') or meta.get('showtitle') or series_fallback).strip()
    title = str(meta.get('title') or '').strip()
    coordinate = ''
    try:
        season, episode = int(meta['season']), int(meta['episode'])
        if season >= 0 and episode > 0:
            coordinate = f'[B][COLOR orange]{season}x{episode:02d}[/COLOR][/B]'
            title = title or f'{text(20359)} {episode}'
    except (KeyError, TypeError, ValueError):
        pass
    heading = ' · '.join(part for part in (coordinate, series.upper()) if part)
    return '\n'.join(part for part in (heading, title) if part)


def timing_verification(text, source, *, estimated=False, unverified=False, samples=0):
    """Return the verification and source rows for an Intro or Recap prompt."""
    provider = {'skipdb': 'SKIP-DB', 'introdb': 'INTRO-DB'}.get(source, '')
    if estimated:
        status, color = 33227, 'orange'
    elif unverified:
        status, color = 33215, 'orange'
    elif source == 'manual':
        status, color = 33214, 'limegreen'
    elif provider:
        status, color = 33226, 'limegreen'
    else:
        status, color = 33215, 'orange'

    origin = provider
    if not origin:
        origin = text(33229 if source == 'manual' else 33231 if samples else 33230)
    source_row = f'{text(33228)} : [B]{origin}[/B]'
    if samples:
        source_row += f' • {text(33216)} : {samples}'
    verification = f'{text(33225)} : [B][COLOR {color}]{text(status)}[/COLOR][/B]'
    return verification, f'[COLOR white]{source_row}[/COLOR]'


def episode_mark(meta):
    """Return a stable episode key and the label shown in the database manager."""
    series = str(meta.get('tmdb_id') or '')
    try:
        season, episode = int(meta['season']), int(meta['episode'])
    except (KeyError, TypeError, ValueError):
        return None
    if not series.isdecimal() or season < 0 or episode < 1:
        return None
    title = meta.get('tv_show_title') or meta.get('showtitle') or series
    return f'{series}:{season}:{episode}', f'{title} · S{season:02d}E{episode:02d}'


def intro_delay(intro, position, duration, *, before=5, after=5):
    """Report the next state and seconds until its next timeline boundary."""
    if intro.end >= duration or position >= intro.end:
        return 'done', 0
    opening, closing = prompt_bounds(intro.start, intro.end, before, after)
    if position < opening:
        return 'wait', opening - position
    if position < closing:
        return 'offer', closing - position
    return 'skip', 0


def seek_payload(position):
    whole, milliseconds = divmod(round(position * 1000), 1000)
    minutes, seconds = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    return {
        'playerid': 1,
        'value': {'time': dict(hours=hours, minutes=minutes, seconds=seconds, milliseconds=milliseconds)},
    }


def format_position(seconds):
    whole, milliseconds = divmod(round(seconds * 1000), 1000)
    minutes, seconds = divmod(whole, 60)
    formatted = f'{minutes:02d}:{seconds:02d}'
    return f'{formatted}.{milliseconds:03d}' if milliseconds else formatted


def parse_position(value):
    parts = value.strip().split(':')
    if not 1 <= len(parts) <= 3 or not re.fullmatch(r'[0-9]+(?:[.,][0-9]{1,3})?', parts[-1]):
        raise ValueError('Invalid playback position')
    seconds = float(parts[-1].replace(',', '.'))
    if not isfinite(seconds) or (len(parts) > 1 and seconds >= 60):
        raise ValueError('Invalid playback seconds')
    for index, part in enumerate(reversed(parts[:-1]), 1):
        if not re.fullmatch(r'[0-9]+', part) or (len(parts) == 3 and index == 1 and int(part) >= 60):
            raise ValueError('Invalid playback hours or minutes')
        seconds += int(part) * 60 ** index
    return seconds


class IntroStore:
    """One indexed lookup per episode; create storage only on a user choice."""

    def __init__(self, path, *, kind='intro'):
        self.path = Path(path)
        self.table = {'intro': 'series', 'recap': 'episode_recap', 'credits': 'episode_credits'}[kind]

    def _exists(self, db):
        return db.execute('SELECT 1 FROM sqlite_master WHERE type = ? AND name = ?',
                          ('table', self.table)).fetchone() is not None

    def _connect(self):
        return sqlite3.connect(self.path, timeout=0.15)

    def read(self, series_id):
        if not self.path.is_file():
            return None, True
        with closing(self._connect()) as db:
            if not self._exists(db):
                return None, True
            row = db.execute(
                f'SELECT intro_start, intro_end, enabled FROM {self.table} WHERE id = ?', (series_id,)
            ).fetchone()
        if row is None:
            return None, True
        start, end, enabled = row
        return (IntroRange(start, end) if start is not None else None), bool(enabled)

    def _write(self, sql, args):
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute(f"""
                CREATE TABLE IF NOT EXISTS {self.table} (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, enabled INTEGER NOT NULL,
                    intro_start REAL, intro_end REAL
                )
            """)
            db.execute(sql, args)

    def save(self, series_id, title, intro):
        self._write(f"""
            INSERT INTO {self.table} VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET title = excluded.title, enabled = 1,
                intro_start = excluded.intro_start, intro_end = excluded.intro_end
        """, (series_id, title, intro.start, intro.end))

    def disable(self, series_id, title):
        self._write(f"""
            INSERT INTO {self.table} VALUES (?, ?, 0, NULL, NULL)
            ON CONFLICT(id) DO UPDATE SET title = excluded.title, enabled = 0
        """, (series_id, title))

    def series(self):
        if not self.path.is_file():
            return []
        with closing(self._connect()) as db:
            if not self._exists(db):
                return []
            rows = db.execute(f"""
                SELECT id, title, intro_start, intro_end, enabled FROM {self.table}
                ORDER BY title COLLATE NOCASE, id
            """).fetchall()
        return [(ident, title, IntroRange(start, end) if start is not None else None, bool(enabled))
                for ident, title, start, end, enabled in rows]

    def edit(self, series_id, title, intro):
        self._write(f"""
            INSERT INTO {self.table} VALUES (?, ?, 1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET title = excluded.title,
                intro_start = excluded.intro_start, intro_end = excluded.intro_end
        """, (series_id, title, intro.start, intro.end))

    def enable(self, series_id):
        self._write(f'UPDATE {self.table} SET enabled = 1 WHERE id = ?', (series_id,))

    def delete(self, series_id):
        self._write(f'DELETE FROM {self.table} WHERE id = ?', (series_id,))
