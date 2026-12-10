"""Locations and lazy migration for PLAY.ER files owned by the Kodi profile."""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


_FILES = {
    'SKIP-INTRO.db': ('PLAYBACK', 'SKIP-INTRO.db'),
    'CATALOG-WIDGETS.db': ('AF3-SQLITE', 'catalog-widgets.db'),
    'TRAKT-WIDGETS.db': ('AF3-SQLITE', 'trakt-widgets.db'),
    'TMDB_ACCOUNT.JSON': ('ACCOUNTS', 'TMDB_ACCOUNT.JSON'),
    'PREHRAJTO_COOKIES.JSON': ('ACCOUNTS', 'PREHRAJTO_COOKIES.JSON'),
    'PREHRAJTO_TOKENS.JSON': ('ACCOUNTS', 'PREHRAJTO_TOKENS.JSON'),
    'PREHRAJTO_AUTH_BINDING.JSON': ('ACCOUNTS', 'PREHRAJTO_AUTH_BINDING.JSON'),
    'WEBSHARE_TOKEN_BINDING.JSON': ('ACCOUNTS', 'WEBSHARE_TOKEN_BINDING.JSON'),
    'PLAY.MAIL--REGISTRATIONS.CSV': ('PLAY-MAIL', 'PLAY.MAIL--REGISTRATIONS.csv'),
    'PLAY.MAIL--DEBUG.HTML': ('PLAY-MAIL', 'PLAY.MAIL--DEBUG.html'),
    'DEVICE.ID': ('DEVICE', 'DEVICE.ID'),
    'SETTINGS.BACKUP': ('BACKUPS', 'settings.backup'),
    'SETTINGS.LATEST': ('BACKUPS', 'settings.latest'),
    'SETTINGS.BAK': ('BACKUPS', 'settings.bak'),
    'XBMC--PLAY.ER--CACHE.DB': ('CACHE-DATA', 'XBMC--PLAY.ER--CACHE.DB'),
}
_GLOBAL_FILES = {'DEVICE.ID', 'XBMC--PLAY.ER--CACHE.DB'}


def _locations(name):
    import xbmcvfs

    section, old_name = _FILES[name]
    root = 'special://userdata' if name in _GLOBAL_FILES else 'special://profile'
    old = Path(xbmcvfs.translatePath(f'{root}/addon_data/plugin.video.play_er/{old_name}'))
    new = Path(xbmcvfs.translatePath(f'{root}/DATA--PLAY/{section}/{name}'))
    return old, new


def _quiesce_database(path):
    # Checkpoint WAL through SQLite, including committed pages in sidecars.
    # A busy database stays in place and is retried on the next access.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, timeout=0.15)) as db:
        if db.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
            raise sqlite3.OperationalError('database still using a sidecar')
        db.execute('BEGIN EXCLUSIVE')
        db.commit()
    if any(path.with_name(path.name + suffix).exists() for suffix in ('-journal', '-wal', '-shm')):
        raise sqlite3.OperationalError('database still using a sidecar')


def _move_once(source, target):
    # Publishing a hard link avoids replacing a destination created by another
    # Kodi interpreter. If interrupted, the next attempt unlinks the old name.
    os.link(source, target)
    source.unlink(missing_ok=True)


def _migrate(old, new):
    if old == new or not old.is_file():
        return
    if new.is_file() and old.samefile(new):
        old.unlink(missing_ok=True)
        return
    if new.suffix.lower() == '.db':
        _quiesce_database(old)
    if new.exists():
        archive = new.parents[1] / 'BACKUPS' / 'ADDON-DATA'
        archive.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = archive / f'{new.stem}--{uuid4().hex.upper()}{new.suffix}'
    else:
        target = new
    _move_once(old, target)


def _prepare(old, new):
    try:
        new.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _migrate(old, new)
    except (OSError, sqlite3.Error):
        if not new.exists() and old.is_file():
            return str(old)
    return str(new)


def _prepare_widget_path(old, new, create):
    previous = new.parent.with_name('WIDGETS') / new.name
    if previous.is_file():
        active = _prepare(previous, new)
        if active != str(new):
            return active
        try:
            previous.parent.rmdir()
        except OSError:
            pass
    return _prepare(old, new) if create or old.is_file() else str(new)


def data_path(name):
    """Return the current path or the existing legacy file for a failed move."""
    old, new = _locations(name)
    if new.parent.name == 'AF3-SQLITE':
        return _prepare_widget_path(old, new, create=True)
    return _prepare(old, new)


def migrate_addon_data():
    """Move known add-on files even when the feature that wrote them is disabled."""
    for name in _FILES:
        old, new = _locations(name)
        if new.parent.name == 'AF3-SQLITE':
            _prepare_widget_path(old, new, create=False)
        elif old.is_file():
            _prepare(old, new)


def configured_cache_path(base_path):
    """Redirect only cache paths explicitly pointing into PLAY.ER addon_data."""
    import xbmcvfs

    root = Path(xbmcvfs.translatePath(base_path))
    old, new = _locations('XBMC--PLAY.ER--CACHE.DB')
    profile = Path(xbmcvfs.translatePath('special://profile/addon_data/plugin.video.play_er'))
    if root.resolve() == old.parent.resolve():
        return _prepare(root / old.name, new)
    if root.resolve() == profile.resolve():
        profile_cache = Path(xbmcvfs.translatePath('special://profile/DATA--PLAY/CACHE-DATA'))
        return _prepare(root / old.name, profile_cache / old.name)
    root.mkdir(parents=True, exist_ok=True)
    return str(root / old.name)
