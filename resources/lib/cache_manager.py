# -*- coding: utf-8 -*-

##############################################################################
#
# Addon: plugin.video.play_er
# Module: cache_manager.py
# Author: Mau!X ER
# Created on: 20.11.2025
# Last edit on: 16.10.2026
# License: AGPL v.3 https://www.gnu.org/licenses/agpl-3.0.html
#
##############################################################################

import os
import sys
import json
import math
import time
import atexit
import copy
import sqlite3
import hashlib
import threading
import traceback
import uuid

import xbmc
import xbmcgui
import xbmcvfs
import xbmcaddon

from contextlib import contextmanager
from collections import OrderedDict


try:
    import mysql.connector
    from mysql.connector import pooling
    MYSQL_AVAILABLE = True
except ImportError:
    MYSQL_AVAILABLE = False


from resources.lib.data_paths import configured_cache_path, data_path
from resources.lib.utils_logging import log

from resources.lib.utils_notification import (
    notify_error,
    notify_ok
)

from resources.lib.utils_settings import (
    get_setting_int_with_bounds,
    get_setting_bool,
    get_setting_int,
    get_setting_str
)





CACHE_LOCK = threading.Lock()
DB_LOCK = threading.Lock()
# Serialize operations on the same key without holding a global lock over I/O.
_KEY_LOCKS = tuple(threading.RLock() for _ in range(256))
_ram_generation = 0





try:
    ADDON = xbmcaddon.Addon()
    ADDON_ID = ADDON.getAddonInfo("id")
except Exception:
    ADDON = None
    ADDON_ID = None

IN_MEMORY_CACHE_STATS = {
    "misses": 0,
    "hits": 0,
    "sets": 0,
}





DB_POOL = None
DB_TYPE = "SQLite"
CACHE_DB_PATH = ""
SQLITE_CONN = None
TTL_USER_DATA = 31536000
WINDOW = xbmcgui.Window(10000)

SQLITE_INITIALIZED = False
MYSQL_CHECKOUT_COUNT = 0





def _cache_set_globals(addon=None):
    global ADDON, ADDON_ID, TTL_WATCH, TTL_TRAKT, TTL_TMDB, TTL_CSFD, RAM_TTL, RAM_SIZE, CACHE_DB_PATH, DB_TYPE, TTL_USER_DATA

    with CACHE_LOCK:
        if addon is not None:
            ADDON = addon
            try:
                ADDON_ID = ADDON.getAddonInfo("id")
            except Exception:
                pass

        try:
            if ADDON:
                TTL_WATCH = get_setting_int_with_bounds(ADDON, "cache_ttl_watch", 1) * 3600
                TTL_TRAKT = get_setting_int_with_bounds(ADDON, "cache_ttl_trakt", 24) * 3600
                TTL_TMDB = get_setting_int_with_bounds(ADDON, "cache_ttl_tmdb", 24) * 3600
                TTL_CSFD = get_setting_int_with_bounds(ADDON, "cache_ttl_csfd", 24) * 3600
                RAM_TTL = get_setting_int_with_bounds(ADDON, "cache_ram_ttl", 1) * 3600
                TTL_USER_DATA = get_setting_int_with_bounds(ADDON, "cache_ttl_userdata", 365) * 86400

                raw_ram_size = ADDON.getSetting("cache_ram_size") or "2000"
                try:
                    RAM_SIZE = int(raw_ram_size) if raw_ram_size.isdigit() else 2000
                except (ValueError, TypeError, OverflowError):
                    RAM_SIZE = 2000

                DB_TYPE = ADDON.getSetting("db_type") or "SQLite"
                cache_ssd_setting = ADDON.getSetting("cache_data_path")
                CACHE_DB_PATH = (configured_cache_path(cache_ssd_setting) if cache_ssd_setting
                                 else data_path("XBMC--PLAY.ER--CACHE.DB"))
            else:
                raise Exception("No ADDON available")

        except Exception:
            TTL_USER_DATA = 31536000
            TTL_TRAKT = 86400
            TTL_TMDB = 86400
            TTL_CSFD = 86400
            TTL_WATCH = 3600
            RAM_TTL = 3600
            RAM_SIZE = 1000
            DB_TYPE = "SQLite"
            CACHE_DB_PATH = xbmcvfs.translatePath("special://userdata/DATA--PLAY/CACHE-DATA/XBMC--PLAY.ER--CACHE.DB")



CACHE_RAM = OrderedDict()
_cache_set_globals()



class CacheStorageError(RuntimeError):
    """Persistent data could not be read or committed to its configured backend."""


PERSISTENT_SECTIONS = frozenset(("USER_DATA", "SERIES_DB", "WATCHED_DB", "URL_CACHE"))
SHARED_LIST_KEYS = frozenset(("playback_history", "watch_later"))
NO_USER_DATA_CHANGE = object()
TRAKT_PERSONAL_SECTIONS = ("TRAKT_WATCHLIST", "TRAKT_FAVORITES")
TMDB_PERSONAL_SECTIONS = ("TMDB_ACCOUNT",)
PERSONAL_CACHE_SECTIONS = TRAKT_PERSONAL_SECTIONS + TMDB_PERSONAL_SECTIONS
_PERSONAL_PRUNE_INTERVAL = 3600
_last_personal_prune = None


class MySQLPoolTimeoutError(TimeoutError):
    """Raised when every configured MySQL connection stays checked out."""


class MySQLPoolClosedError(RuntimeError):
    """Raised when a caller tries to acquire from a shut down pool."""


class LazyMySQLPool:
    def __init__(self, **dbconfig):
        self.pool_size = max(1, int(dbconfig.pop("pool_size", 10)))
        self.pool_name = dbconfig.pop("pool_name", "XBMC--PLAY.ER--POOL-LAZY")
        self.pool_timeout = max(
            0.01,
            float(dbconfig.pop("pool_timeout", dbconfig.get("connection_timeout", 10))),
        )
        self.dbconfig = dbconfig
        self._available = []
        self._in_use = set()
        self._connecting = 0
        self._closed = False
        self._condition = threading.Condition()

    def get_connection(self):
        deadline = time.monotonic() + self.pool_timeout
        while True:
            with self._condition:
                if self._closed:
                    raise MySQLPoolClosedError("MySQL pool is closed")
                if self._available:
                    conn = self._available.pop()
                    self._in_use.add(id(conn))
                    is_new = False
                elif len(self._in_use) + self._connecting < self.pool_size:
                    conn = None
                    self._connecting += 1
                    is_new = True
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise MySQLPoolTimeoutError(
                            f"Timed out waiting for a MySQL connection from {self.pool_name}"
                        )
                    self._condition.wait(remaining)
                    continue

            # Connector health checks perform network I/O. Reserve capacity
            # under the condition, then validate without blocking other workers.
            try:
                if conn is None:
                    conn = self._connect()
                else:
                    # Reconnect reapplies the configured autocommit value.
                    conn.ping(reconnect=True, attempts=1, delay=0)
            except Exception:
                with self._condition:
                    if conn is not None:
                        self._in_use.discard(id(conn))
                    # Only new connection attempts consume _connecting.
                    # Existing connections were already counted in _in_use.
                    if is_new:
                        self._connecting -= 1
                    self._condition.notify_all()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise

            with self._condition:
                if is_new:
                    self._connecting -= 1
                if self._closed:
                    should_close = True
                    self._in_use.discard(id(conn))
                else:
                    self._in_use.add(id(conn))
                    should_close = False
                self._condition.notify_all()
            if should_close:
                conn.close()
                raise MySQLPoolClosedError("MySQL pool was closed while opening a connection")
            return conn

    def _connect(self):
        return mysql.connector.connect(**self.dbconfig)

    def put_connection(self, conn):
        if conn is None:
            return
        with self._condition:
            # Duplicate or foreign returns must never make a connection
            # available to two workers at the same time.
            if id(conn) not in self._in_use:
                return
            self._in_use.remove(id(conn))
            if not self._closed:
                self._available.append(conn)
                should_close = False
            else:
                should_close = True
            self._condition.notify_all()
        if should_close:
            try:
                conn.close()
            except Exception:
                pass

    def discard_connection(self, conn):
        """Remove an unsafe checkout without returning it to the pool."""
        with self._condition:
            if id(conn) not in self._in_use:
                return
            self._in_use.remove(id(conn))
            self._condition.notify_all()
        try:
            conn.close()
        except Exception:
            pass

    def close_idle(self):
        with self._condition:
            available, self._available = self._available, []
        for conn in available:
            try:
                conn.close()
            except Exception:
                pass

    def close_all(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()
        self.close_idle()


def _ensure_mysql_database(host, port, user, password, db_name, timeout=10):
    if not MYSQL_AVAILABLE:
        return
    conn = None
    cursor = None
    try:
        conn = mysql.connector.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            autocommit=True,
            connection_timeout=timeout
        )
        cursor = conn.cursor()
        # Identifiers cannot be bound as SQL parameters; escape backticks.
        database_identifier = db_name.replace("`", "``")
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database_identifier}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;")
        try:
            cursor.execute("CREATE USER IF NOT EXISTS %s@%s IDENTIFIED BY %s", (user, "%", password))
        except Exception:
            pass
        try:
            cursor.execute(f"GRANT ALL PRIVILEGES ON `{database_identifier}`.* TO %s@%s", (user, "%"))
            cursor.execute("FLUSH PRIVILEGES;")
        except Exception:
            pass
        log(f"CACHE - MYSQL DATABASE ENSURED SUCCESFULLY [ {db_name} ]", xbmc.LOGINFO)
    except Exception as e:
        log(f"CACHE - PRE-INIT MYSQL DATABASE CHECK/CREATION FAILED: {e}", xbmc.LOGWARNING)
    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def _get_mysql_pool():
    global DB_POOL
    if DB_POOL:
        return DB_POOL
    if not MYSQL_AVAILABLE:
        return None
    with DB_LOCK:
        if DB_POOL:
            return DB_POOL
        try:
            cfg_pool_size = get_setting_int_with_bounds(ADDON, "db_pool_size", 10)
            db_host = ADDON.getSetting("db_host") if ADDON and ADDON.getSetting("db_host") else "127.0.0.1"
            db_port = get_setting_int_with_bounds(ADDON, "db_port", 3306) if ADDON else 3306
            db_user = ADDON.getSetting("db_user") if ADDON and ADDON.getSetting("db_user") else "root"
            db_pass = ADDON.getSetting("db_pass") if ADDON else "PLAYER123!"
            db_name = ADDON.getSetting("db_name") if ADDON and ADDON.getSetting("db_name") else "XBMC--PLAY.ER"
            db_timeout = get_setting_int_with_bounds(ADDON, "db_timeout", 10) if ADDON else 10

            dbconfig = {
                "host": db_host,
                "port": db_port,
                "user": db_user,
                "password": db_pass,
                "database": db_name,
                "autocommit": True,
                "connection_timeout": db_timeout,
                "pool_timeout": db_timeout,
                "pool_size": max(1, cfg_pool_size),
                "pool_name": "XBMC--PLAY.ER--POOL-CACHE",
            }
            pool = LazyMySQLPool(**dbconfig)
            conn = None
            initialized = False
            try:
                try:
                    conn = pool.get_connection()
                except Exception as exc:
                    if getattr(exc, "errno", None) != 1049:  # ER_BAD_DB_ERROR
                        raise
                    _ensure_mysql_database(db_host, db_port, db_user, db_pass, db_name, db_timeout)
                    conn = pool.get_connection()
                initialized = _init_db_tables(conn, is_mysql=True)
            except Exception as e:
                log(f"CACHE - MySQL Init Table Error : {e}", xbmc.LOGWARNING)
            finally:
                if not initialized:
                    pool.close_all()
                if conn is not None:
                    pool.put_connection(conn)
            if not initialized:
                return None
            # Publish only a completely initialized pool.
            DB_POOL = pool
            return DB_POOL
        except Exception as e:
            log(f"CACHE - MYSQL POOL CONNECTION FAILED : {e}", xbmc.LOGERROR)
            DB_POOL = None
            return None


def _get_db_connection():
    global SQLITE_CONN, MYSQL_CHECKOUT_COUNT

    if DB_TYPE == "MySQL (MariaDB)":
        pool = _get_mysql_pool()
        if pool:
            try:
                for attempt in range(5):
                    conn = None
                    try:
                        conn = pool.get_connection()
                        with DB_LOCK:
                            MYSQL_CHECKOUT_COUNT += 1

                        class _WrappedConnection(object):
                            def __init__(self, real_conn, real_pool):
                                self._real = real_conn
                                self._pool = real_pool
                                self._closed = False

                            def close(self, discard=False):
                                global MYSQL_CHECKOUT_COUNT
                                if self._closed:
                                    return
                                self._closed = True
                                try:
                                    if discard:
                                        self._pool.discard_connection(self._real)
                                    else:
                                        self._pool.put_connection(self._real)
                                finally:
                                    try:
                                        with DB_LOCK:
                                            MYSQL_CHECKOUT_COUNT = max(0, MYSQL_CHECKOUT_COUNT - 1)
                                    except Exception:
                                        pass

                            def __getattr__(self, name):
                                return getattr(self._real, name)

                        return _WrappedConnection(conn, pool), True

                    except (MySQLPoolTimeoutError, MySQLPoolClosedError) as inner_e:
                        log(f"CACHE - MYSQL POOL UNAVAILABLE : {inner_e}", xbmc.LOGWARNING)
                        return None, True
                    except Exception as inner_e:
                        log(f"CACHE - MYSQL ATTEMPT {attempt + 1} FAILED : {inner_e}", xbmc.LOGWARNING)
                        try:
                            if conn:
                                pool.put_connection(conn)
                        except Exception:
                            pass
                        time.sleep(min(0.25 * (2 ** attempt), 1.0))
                        continue
                return None, True
            except Exception as e:
                log(f"CACHE - MYSQL CONNECTION ERROR : {e}", xbmc.LOGERROR)
                return None, True
        return None, True
    return _get_sqlite_connection(), False


@contextmanager
def db_connection():
    conn, is_mysql = _get_db_connection()
    discard = False
    try:
        yield conn, is_mysql
    except BaseException:
        discard = is_mysql
        raise
    finally:
        try:
            if conn:
                if discard:
                    conn.close(discard=True)
                else:
                    conn.close()
        except Exception:
            pass


def _get_sqlite_connection():
    try:
        db_dir = os.path.dirname(CACHE_DB_PATH)
        if not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        conn = sqlite3.connect(CACHE_DB_PATH, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row

        global SQLITE_INITIALIZED
        if not SQLITE_INITIALIZED:
            try:
                SQLITE_INITIALIZED = _init_db_tables(conn, is_mysql=False)
            except Exception as e:
                log(f"CACHE - SQLITE INIT FAILED DURING FIRST CONNECTION: {e}", xbmc.LOGERROR)

        return conn
    except Exception as e:
        log(f"CACHE - SQLITE INITIALIZATION FAILED : {e}", xbmc.LOGERROR)
        return None


def _ensure_mysql_index(cursor, index_name, column_name):
    try:
        cursor.execute(
            f"CREATE INDEX `{index_name}` ON `cache_store` (`{column_name}`)"
        )
    except Exception as e:
        # Another Kodi process may have created the index after our metadata
        # check. Ignore only that duplicate-name race; surface other SQL errors.
        if getattr(e, "errno", None) != 1061:
            raise


def _init_db_tables(conn, is_mysql=False):
    cursor = conn.cursor()
    try:
        if is_mysql:
            cursor.execute(
                "SELECT INDEX_NAME FROM information_schema.statistics "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
                ("cache_store",),
            )
            existing = {name for (name,) in cursor.fetchall()}
            if not existing:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS cache_store (
                        key_hash VARCHAR(64) PRIMARY KEY,
                        section VARCHAR(32),
                        data LONGTEXT,
                        created_at DOUBLE,
                        expires_at DOUBLE
                    ) ENGINE=InnoDB CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
                """)
            for name, column in (("idx_section", "section"), ("idx_expires", "expires_at")):
                if name not in existing:
                    _ensure_mysql_index(cursor, name, column)
        else:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            cursor.execute("PRAGMA cache_size=-10000;")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS cache_store (
                    key_hash TEXT PRIMARY KEY,
                    section TEXT,
                    data TEXT,
                    created_at REAL,
                    expires_at REAL
                )
            """)
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_section ON cache_store (section)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_expires ON cache_store (expires_at)")

        if not is_mysql:
            conn.commit()
        return True
    except Exception as e:
        log(f"CACHE - TABLE INITIALIZATION ERROR : {e}", xbmc.LOGERROR)
        return False
    finally:
        cursor.close()


def _hash_key(key):
    try:
        if isinstance(key, (dict, list, tuple)):
            key = json.dumps(key, sort_keys=True)
        return hashlib.md5(str(key).encode("utf-8")).hexdigest()
    except Exception:
        return hashlib.md5(repr(key).encode("utf-8")).hexdigest()


def _folder_ttl(folder):
    if folder in ["USER_DATA", "SERIES_DB", "WATCHED_DB", "URL_CACHE"]:
        return TTL_USER_DATA
    if folder == "WATCH":
        return TTL_WATCH
    if folder == "TRAKT" or folder in TRAKT_PERSONAL_SECTIONS:
        return TTL_TRAKT
    if folder == "CSFD":
        return TTL_CSFD
    if folder == "TMDB" or folder in TMDB_PERSONAL_SECTIONS:
        return TTL_TMDB
    return 86400


# =========================================================================
#  WINDOW PROPERTY CACHE (PRO BLESKOVÝ ARCTIC FUSE 3 WIDGET START)
# =========================================================================


def window_cache_get(key):

    """
    MEMORY CACHE :: AF3 WIDGETS
    -- Rychlá paměťová cache v Kodi Window (10000) pro bleskové načítání AF3 widgetů.
    """

    try:
        prop = WINDOW.getProperty(f"play_er.wcache.{key}")
        if prop:
            item = json.loads(prop)
            if (item.get("generation", "") == WINDOW.getProperty("play_er.cache_generation")
                    and time.time() < item.get("exp", 0)):
                return item.get("data")
            WINDOW.clearProperty(f"play_er.wcache.{key}")
    except Exception:
        pass
    return None


def window_cache_set(key, data, ttl=300):
    try:
        payload = json.dumps({"exp": time.time() + ttl, "data": data,
                              "generation": WINDOW.getProperty("play_er.cache_generation")},
                             ensure_ascii=False)
        WINDOW.setProperty(f"play_er.wcache.{key}", payload)
    except Exception:
        pass


def _invalidate_window_cache():
    """Invalidate short-lived widget entries in every Kodi plugin interpreter."""
    try:
        WINDOW.setProperty("play_er.cache_generation", uuid.uuid4().hex)
    except Exception as exc:
        log(f"CACHE - Window cache invalidation failed: {exc}", xbmc.LOGWARNING)


def personal_cache_epoch(section):
    """Use a Kodi-session epoch so stale personal lists cannot return after restart."""
    if section not in PERSONAL_CACHE_SECTIONS:
        raise ValueError("Unknown personal cache section")
    try:
        key = f"play_er.personal_cache_epoch.{section}"
        epoch = WINDOW.getProperty(key)
        if not epoch:
            epoch = uuid.uuid4().hex
            WINDOW.setProperty(key, epoch)
        return epoch
    except Exception:
        # A missing Window must never make old database rows look current.
        return uuid.uuid4().hex


def _invalidate_personal_epochs(sections):
    for section in sections:
        try:
            WINDOW.setProperty(f"play_er.personal_cache_epoch.{section}", uuid.uuid4().hex)
        except Exception as exc:
            log(f"CACHE - Personal cache invalidation failed: {exc}", xbmc.LOGWARNING)


def user_data_get(key):
    return cache_get("USER_DATA", key, max_age=TTL_USER_DATA)


def recommendation_widget_epoch(key):
    try:
        return (WINDOW.getProperty("play_er.cache_generation"),
                WINDOW.getProperty(f"play_er.recommendation_widget_revision.{key}"))
    except Exception:
        return "", ""


def _invalidate_recommendation_widget(key):
    if key in ('playback_history', 'watch_later', 'new_episodes'):
        try:
            WINDOW.setProperty(f"play_er.recommendation_widget_revision.{key}", uuid.uuid4().hex)
        except Exception:
            pass


def user_data_set(key, data):
    saved = cache_set("USER_DATA", key, data)
    if saved:
        _invalidate_recommendation_widget(key)
    return saved


def user_data_update(key, updater):
    """Atomically update one shared list; the callback must only transform data.

    Return False when the callback returns NO_USER_DATA_CHANGE, True after a
    committed update. Database/decoding/callback failures raise CacheStorageError.
    """
    if not isinstance(key, str) or key not in SHARED_LIST_KEYS:
        raise ValueError("Unsupported shared list")
    key_hash = _hash_key(("USER_DATA", key))
    legacy_hash = _hash_key(key)
    with _KEY_LOCKS[int(key_hash[:8], 16) % len(_KEY_LOCKS)]:
        conn, is_mysql = _get_db_connection()
        if not conn:
            raise CacheStorageError("Cannot update USER_DATA: configured database unavailable")
        lock_context = threading.RLock() if is_mysql else DB_LOCK
        cursor = None
        transaction_started = False
        discard_connection = False
        try:
            with lock_context:
                cursor = conn.cursor()
                if is_mysql:
                    cursor.execute("SELECT ENGINE FROM information_schema.TABLES "
                                   "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='cache_store'")
                    engine = cursor.fetchone()
                    if not engine or str(engine[0]).lower() != "innodb":
                        raise CacheStorageError("Atomic USER_DATA updates require InnoDB")
                    conn.start_transaction(isolation_level="READ COMMITTED")
                else:
                    conn.execute("BEGIN IMMEDIATE")
                transaction_started = True
                placeholder = "%s" if is_mysql else "?"
                marker = "__play_er_pending_" + uuid.uuid4().hex
                now = time.time()
                values = (key_hash, "USER_DATA", marker, now, now + TTL_USER_DATA)
                if is_mysql:
                    cursor.execute("INSERT INTO cache_store (key_hash, section, data, created_at, expires_at) "
                                   "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE key_hash=key_hash", values)
                else:
                    cursor.execute("INSERT OR IGNORE INTO cache_store (key_hash, section, data, created_at, expires_at) "
                                   "VALUES (?, ?, ?, ?, ?)", values)
                suffix = " FOR UPDATE" if is_mysql else ""
                cursor.execute(f"SELECT data, created_at FROM cache_store WHERE key_hash = {placeholder} "
                               f"AND section = {placeholder}{suffix}", (key_hash, "USER_DATA"))
                row = cursor.fetchone()
                if row is None:
                    raise CacheStorageError("Conflicting cache key in another section")
                raw, created = (row[0], row[1])
                if raw == marker:
                    cursor.execute(f"SELECT data, created_at FROM cache_store WHERE key_hash = {placeholder} "
                                   f"AND section = {placeholder}{suffix}", (legacy_hash, "USER_DATA"))
                    row = cursor.fetchone()
                    raw, created = (row[0], row[1]) if row else (None, None)
                if raw is None or now - created >= TTL_USER_DATA:
                    current = None
                else:
                    current = json.loads(raw)
                updated = updater(current)
                if updated is NO_USER_DATA_CHANGE:
                    conn.rollback()
                    transaction_started = False
                    return False
                data_json = json.dumps(updated, ensure_ascii=False)
                write_time = time.time()
                cursor.execute(f"UPDATE cache_store SET data={placeholder}, created_at={placeholder}, "
                               f"expires_at={placeholder} WHERE key_hash={placeholder} AND section={placeholder}",
                               (data_json, write_time, write_time + TTL_USER_DATA, key_hash, "USER_DATA"))
                cursor.execute(f"DELETE FROM cache_store WHERE key_hash={placeholder} AND section={placeholder}",
                               (legacy_hash, "USER_DATA"))
                conn.commit()
                transaction_started = False
                with CACHE_LOCK:
                    CACHE_RAM.pop(f"USER_DATA:{key_hash}", None)
                    IN_MEMORY_CACHE_STATS["sets"] += 1
                _invalidate_recommendation_widget(key)
                return True
        except Exception as exc:
            # START TRANSACTION may fail after reaching the server. Never put a
            # connection with an uncertain transaction back into the pool.
            if transaction_started or is_mysql:
                try:
                    conn.rollback()
                except Exception:
                    discard_connection = is_mysql
            if isinstance(exc, CacheStorageError):
                log(f"CACHE - Atomic user data update failed: {exc}", xbmc.LOGERROR)
                raise
            log(f"CACHE - Atomic user data update failed: {type(exc).__name__}", xbmc.LOGERROR)
            raise CacheStorageError("Cannot update USER_DATA") from exc
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            try:
                if discard_connection:
                    conn.close(discard=True)
                else:
                    conn.close()
            except Exception:
                pass


def get_all_from_section(section):
    items = []
    conn, is_mysql = _get_db_connection()
    if not conn:
        return items
    lock_context = DB_LOCK if not is_mysql else threading.RLock()
    try:
        with lock_context:
            cursor = conn.cursor()
            sql = "SELECT data FROM cache_store WHERE section = %s" if is_mysql else "SELECT data FROM cache_store WHERE section = ?"
            cursor.execute(sql, (section,))
            rows = cursor.fetchall()
            for row in rows:
                try:
                    val = row[0] if is_mysql else row['data']
                    items.append(json.loads(val))
                except Exception:
                    pass
    except Exception as e:
        log(f"CACHE - GET SECTION ERROR: {e}", xbmc.LOGERROR)
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass
    return items


def cache_get(folder, key, max_age=None):
    key_hash = _hash_key((folder, key))
    with _KEY_LOCKS[int(key_hash[:8], 16) % len(_KEY_LOCKS)]:
        return _cache_get_locked(folder, key, key_hash, max_age)


def _cache_get_locked(folder, key, key_hash, max_age):
    global IN_MEMORY_CACHE_STATS
    ram_key = f"{folder}:{key_hash}"
    use_ram = (folder != "PREEMPTIVE_SOURCES" and
               not (folder == "USER_DATA" and isinstance(key, str) and key in SHARED_LIST_KEYS))
    with CACHE_LOCK:
        generation = _ram_generation
        if use_ram and ram_key in CACHE_RAM:
            value, cached_at, created_at, expires_at = CACHE_RAM[ram_key]
            now = time.time()
            if (now - cached_at) < RAM_TTL and not _cache_expired(now, created_at, expires_at, max_age):
                IN_MEMORY_CACHE_STATS["hits"] += 1
                CACHE_RAM.move_to_end(ram_key)
                return copy.deepcopy(value) if isinstance(value, (dict, list)) else value
            else:
                del CACHE_RAM[ram_key]
        IN_MEMORY_CACHE_STATS["misses"] += 1

    conn, is_mysql = _get_db_connection()
    if not conn:
        if folder in PERSISTENT_SECTIONS:
            raise CacheStorageError(f"Cannot read {folder}: configured database unavailable")
        return None
    lock_context = DB_LOCK if not is_mysql else threading.RLock()
    try:
        with lock_context:
            cursor = conn.cursor()
            now = time.time()
            placeholder = "%s" if is_mysql else "?"
            # Read legacy keys only from their original section. New writes use
            # a section-qualified key, without a destructive database migration.
            sql = (
                "SELECT data, created_at, expires_at FROM cache_store "
                f"WHERE section = {placeholder} AND key_hash IN ({placeholder}, {placeholder}) "
                f"ORDER BY CASE WHEN key_hash = {placeholder} THEN 0 ELSE 1 END LIMIT 1"
            )
            cursor.execute(sql, (folder, key_hash, _hash_key(key), key_hash))
            row = cursor.fetchone()
            if row:
                if is_mysql:
                    data_json, created_at, expires_at = row
                else:
                    data_json, created_at, expires_at = row['data'], row['created_at'], row['expires_at']

                if _cache_expired(now, created_at, expires_at, max_age):
                    # A caller's shorter max_age must not delete data still
                    # usable by another caller (or race with a fresh write).
                    return None

                try:
                    data = json.loads(data_json)
                    with CACHE_LOCK:
                        if use_ram and generation == _ram_generation:
                            _store_in_ram(ram_key, data, created_at, expires_at)
                    # _store_in_ram keeps its own copy, so this freshly decoded
                    # value can be returned without a second deep copy.
                    return data
                except Exception as e:
                    if folder in PERSISTENT_SECTIONS:
                        raise CacheStorageError(f"Invalid stored data in {folder}") from e
                    return None
            return None
    except Exception as e:
        log(f"CACHE - READ ERROR: {e}", xbmc.LOGERROR)
        if folder in PERSISTENT_SECTIONS:
            raise CacheStorageError(f"Cannot read {folder}") from e
        return None
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def _cache_expired(now, created_at, expires_at, max_age):
    """Keep the explicit max_age override consistent between RAM and SQL."""
    return now - created_at >= max_age if max_age is not None else now >= expires_at


def _store_in_ram(ram_key, data, created_at, expires_at):
    """Caller holds CACHE_LOCK; retain source age separately from RAM residency."""
    if RAM_SIZE <= 0:
        return
    CACHE_RAM[ram_key] = (copy.deepcopy(data), time.time(), created_at, expires_at)
    CACHE_RAM.move_to_end(ram_key)
    while len(CACHE_RAM) > RAM_SIZE:
        CACHE_RAM.popitem(last=False)


def _prune_expired_personal_cache(cursor, conn, is_mysql):
    """Bound old session namespaces without touching persistent user data."""
    global _last_personal_prune
    now = time.monotonic()
    with CACHE_LOCK:
        if _last_personal_prune is not None and now - _last_personal_prune < _PERSONAL_PRUNE_INTERVAL:
            return
        _last_personal_prune = now
    placeholder = "%s" if is_mysql else "?"
    sections = ", ".join([placeholder] * len(PERSONAL_CACHE_SECTIONS))
    try:
        cursor.execute(f"DELETE FROM cache_store WHERE expires_at <= {placeholder} AND section IN ({sections})",
                       (time.time(), *PERSONAL_CACHE_SECTIONS))
        if not is_mysql:
            conn.commit()
    except Exception as exc:
        if not is_mysql:
            try:
                conn.rollback()
            except Exception:
                pass
        with CACHE_LOCK:
            if _last_personal_prune == now:
                _last_personal_prune = None
        log(f"CACHE - Expired personal cache cleanup failed: {exc}", xbmc.LOGWARNING)


def cache_set(folder, key, data):
    key_hash = _hash_key((folder, key))
    with _KEY_LOCKS[int(key_hash[:8], 16) % len(_KEY_LOCKS)]:
        return _cache_set_locked(folder, key, key_hash, data)


def _cache_set_locked(folder, key, key_hash, data):
    global IN_MEMORY_CACHE_STATS
    ram_key = f"{folder}:{key_hash}"
    use_ram = (folder != "PREEMPTIVE_SOURCES" and
               not (folder == "USER_DATA" and isinstance(key, str) and key in SHARED_LIST_KEYS))
    with CACHE_LOCK:
        generation = _ram_generation
        if not use_ram:
            CACHE_RAM.pop(ram_key, None)
    now = time.time()
    ttl = _folder_ttl(folder)
    expires_at = now + ttl
    data = copy.deepcopy(data)
    conn, is_mysql = _get_db_connection()
    if not conn:
        if folder in PERSISTENT_SECTIONS:
            raise CacheStorageError(f"Cannot write {folder}: configured database unavailable")
        return False
    lock_context = DB_LOCK if not is_mysql else threading.RLock()
    try:
        with lock_context:
            data_json = json.dumps(data, ensure_ascii=False)
            cursor = conn.cursor()
            if is_mysql:
                cursor.execute("""
                    INSERT INTO cache_store (key_hash, section, data, created_at, expires_at)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        data = VALUES(data),
                        created_at = VALUES(created_at),
                        expires_at = VALUES(expires_at)
                """, (key_hash, folder, data_json, now, expires_at))
            else:
                cursor.execute("""
                    INSERT OR REPLACE INTO cache_store (key_hash, section, data, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?)
                """, (key_hash, folder, data_json, now, expires_at))
            # Only retire this section's legacy row after its replacement is
            # written; unrelated sections and unread legacy data remain intact.
            placeholder = "%s" if is_mysql else "?"
            cursor.execute(
                f"DELETE FROM cache_store WHERE key_hash = {placeholder} AND section = {placeholder}",
                (_hash_key(key), folder),
            )
            if not is_mysql:
                conn.commit()
            if folder in PERSONAL_CACHE_SECTIONS:
                _prune_expired_personal_cache(cursor, conn, is_mysql)
            with CACHE_LOCK:
                if use_ram and generation == _ram_generation:
                    _store_in_ram(ram_key, data, now, expires_at)
                IN_MEMORY_CACHE_STATS["sets"] += 1
            return True
    except Exception as e:
        log(f"CACHE - WRITE ERROR : {e}", xbmc.LOGERROR)
        if folder in PERSISTENT_SECTIONS:
            raise CacheStorageError(f"Cannot write {folder}") from e
        return False
    finally:
        try:
            cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def cache_set_preemptive_if_newer(key, data, started_at):
    """Store a completed search only if it started after the stored search.

    Conditional SQL updates coordinate independent Kodi interpreters and MySQL
    clients. Future timestamps are stale after a local wall-clock rollback.
    """
    try:
        started_at = float(started_at)
        if not math.isfinite(started_at):
            return False
        data_json = json.dumps(data, ensure_ascii=False)
    except (TypeError, ValueError, OverflowError):
        return False

    folder = 'PREEMPTIVE_SOURCES'
    key_hash = _hash_key((folder, key))
    with _KEY_LOCKS[int(key_hash[:8], 16) % len(_KEY_LOCKS)]:
        conn, is_mysql = _get_db_connection()
        if not conn:
            return False
        cursor = None
        transaction_started = False
        discard_connection = False
        try:
            with (threading.RLock() if is_mysql else DB_LOCK):
                cursor = conn.cursor()
                if is_mysql:
                    cursor.execute("SELECT ENGINE FROM information_schema.TABLES "
                                   "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='cache_store'")
                    engine = cursor.fetchone()
                    if not engine or str(engine[0]).lower() != 'innodb':
                        raise CacheStorageError('Preemptive cache ordering requires InnoDB')
                    conn.start_transaction(isolation_level='READ COMMITTED')
                else:
                    conn.execute('BEGIN IMMEDIATE')
                transaction_started = True
                placeholder = '%s' if is_mysql else '?'
                insert = 'INSERT IGNORE' if is_mysql else 'INSERT OR IGNORE'
                values = (key_hash, folder, data_json, started_at, started_at + _folder_ttl(folder))
                cursor.execute(f'{insert} INTO cache_store (key_hash, section, data, created_at, expires_at) '
                               f'VALUES ({", ".join([placeholder] * 5)})', values)
                inserted = cursor.rowcount > 0
                suffix = ' FOR UPDATE' if is_mysql else ''
                cursor.execute(f'SELECT created_at FROM cache_store WHERE key_hash={placeholder} '
                               f'AND section={placeholder}{suffix}', (key_hash, folder))
                row = cursor.fetchone()
                now = time.time()
                if not row or started_at > now:
                    conn.rollback()
                    transaction_started = False
                    return False
                stored_at = row[0]
                updated = not inserted and (stored_at < started_at or stored_at > now)
                if updated:
                    cursor.execute(f'UPDATE cache_store SET data={placeholder}, created_at={placeholder}, '
                                   f'expires_at={placeholder} WHERE key_hash={placeholder} AND section={placeholder}',
                                   (data_json, started_at, started_at + _folder_ttl(folder), key_hash, folder))
                conn.commit()
                transaction_started = False
                if inserted or updated:
                    with CACHE_LOCK:
                        IN_MEMORY_CACHE_STATS['sets'] += 1
                return inserted or updated
        except Exception as exc:
            if transaction_started or is_mysql:
                try:
                    conn.rollback()
                except Exception:
                    discard_connection = is_mysql
            log(f'CACHE - PREEMPTIVE WRITE ERROR: {type(exc).__name__}', xbmc.LOGWARNING)
            return False
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass
            try:
                if discard_connection:
                    conn.close(discard=True)
                else:
                    conn.close()
            except Exception:
                pass


def _invalidate_ram(folders=()):
    """Drop selected RAM rows and invalidate in-flight SQL snapshots."""
    global IN_MEMORY_CACHE_STATS, _ram_generation
    with CACHE_LOCK:
        _ram_generation += 1
        if folders:
            prefixes = tuple(f"{section}:" for section in folders)
            for key in [key for key in CACHE_RAM if key.startswith(prefixes)]:
                del CACHE_RAM[key]
        else:
            CACHE_RAM.clear()
            IN_MEMORY_CACHE_STATS = {"hits": 0, "misses": 0, "sets": 0}


def clear_ram_cache():
    _invalidate_ram()
    _invalidate_window_cache()


def cache_clear(folder=None, notify_success=True):
    groups = {"TRAKT": ("TRAKT",) + TRAKT_PERSONAL_SECTIONS,
              "TMDB": ("TMDB",) + TMDB_PERSONAL_SECTIONS}
    folders = groups.get(folder, (folder,)) if folder else ()
    _invalidate_ram(folders)

    conn, is_mysql = _get_db_connection()
    if not conn:
        _invalidate_ram(folders)
        notify_error("Nelze se připojit k nastavené databázi", "CACHE")
        return False
    lock_context = DB_LOCK if not is_mysql else threading.RLock()
    try:
        with lock_context:
            cursor = conn.cursor()
            if folder:
                placeholder = "%s" if is_mysql else "?"
                sql = f"DELETE FROM cache_store WHERE section IN ({', '.join([placeholder] * len(folders))})"
                cursor.execute(sql, folders)
                if not is_mysql:
                    conn.commit()
            else:
                sql = "DELETE FROM cache_store WHERE section NOT IN ('USER_DATA', 'SERIES_DB', 'WATCHED_DB', 'URL_CACHE')"
                cursor.execute(sql)
                if not is_mysql:
                    conn.commit()
                    cursor.execute("VACUUM")

        _invalidate_ram(folders)
        _invalidate_personal_epochs(PERSONAL_CACHE_SECTIONS if not folder else
                                    tuple(section for section in folders if section in PERSONAL_CACHE_SECTIONS))
        _invalidate_window_cache()
        if notify_success:
            notify_ok(f"CACHE CLEAR ({folder or 'ALL'}) - HOTOVO", "CACHE")
    except Exception as e:
        log(f"CACHE - CLEAR ERROR: {e}", xbmc.LOGERROR)
        notify_error("Chyba při mazání cache", "CACHE")
    finally:
        _invalidate_ram(folders)
        try:
            cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def reset_database():
    if not xbmcgui.Dialog().yesno(
        f"[B][COLOR orange]○○○ DELETE DATABASE ○○○[/COLOR][/B]",
        f"[B][COLOR orange]Opravdu chcete smazat SQLite/MySQL/RAM databáze ?[/COLOR][/B]\n\n"
        "[B]NÁSLEDUJÍCÍ DATA BUDOU NAVŽDY ZTRACENA :[/B]\n\n"
        " - Historie přehrávání (PLAYBACK)\n"
        " - Položky CHCI VIDĚT (WATCH LATER)\n"
        " - Cache metadat (TMDB, ČSFD, TRAKT)\n"
        " - Cache funkce SLEDOVANÉ (MOST WATCHED)\n"
        " - Obsah paměťové cache RAM\n"
    ):
        return

    _invalidate_ram()

    conn, is_mysql = _get_db_connection()
    if not conn:
        _invalidate_ram()
        notify_error("ERROR : NELZE SE PŘIPOJIT K DATABÁZI", "RESET-DB")
        return

    lock_context = DB_LOCK if not is_mysql else threading.RLock()
    try:
        with lock_context:
            cursor = conn.cursor()
            cursor.execute("DROP TABLE IF EXISTS cache_store")
            if not _init_db_tables(conn, is_mysql):
                raise RuntimeError("cache_store could not be recreated")
            if not is_mysql:
                conn.commit()
                cursor.execute("VACUUM")
        _invalidate_ram()
        _invalidate_personal_epochs(PERSONAL_CACHE_SECTIONS)
        _invalidate_window_cache()
        log(f"CACHE - RESET DATABASE COMPLETE ({DB_TYPE})", xbmc.LOGINFO)
        notify_ok("COMPLETE Databáze byla úspěšně resetována", category="SYSTEM", time=5000)
        safe_refresh()
    except Exception as e:
        log(f"CACHE - RESET FAILED : {e}", xbmc.LOGERROR)
        notify_error(f"ERROR Chyba resetování databáze: {e}", category="SYSTEM")
    finally:
        _invalidate_ram()
        try:
            cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass


def get_db_stats():
    count = 0
    size_mb = 0.0
    conn_status = "DISCONNECTED"
    conn = None
    cursor = None
    try:
        conn, is_mysql = _get_db_connection()
        if conn:
            conn_status = "CONNECTED"
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM cache_store")
            row = cursor.fetchone()
            if row:
                count = row[0]
            if not is_mysql and xbmcvfs.exists(CACHE_DB_PATH):
                size_mb = xbmcvfs.Stat(CACHE_DB_PATH).st_size() / (1024 * 1024)
            elif is_mysql:
                try:
                    db_name = ADDON.getSetting("db_name")
                    cursor.execute("SELECT SUM(data_length + index_length) / 1024 / 1024 FROM information_schema.tables WHERE table_schema = %s AND table_name = 'cache_store'", (db_name,))
                    row_size = cursor.fetchone()
                    if row_size and row_size[0]:
                        size_mb = float(row_size[0])
                except Exception:
                    pass
        else:
            conn_status = "ERROR"
    except Exception:
        conn_status = "EXCEPTION"
    finally:
        try:
            if cursor:
                cursor.close()
        except Exception:
            pass
        try:
            if conn:
                conn.close()
        except Exception:
            pass
    return count, size_mb, conn_status


def close_mysql_idle_connections():
    pool = DB_POOL
    if pool is not None:
        pool.close_idle()


def close_mysql_pool():
    global DB_POOL
    if not MYSQL_AVAILABLE:
        return
    with DB_LOCK:
        try:
            if DB_POOL:
                try:
                    DB_POOL.close_all()
                except Exception as e:
                    log(f"CACHE - Error closing MySQL pool : {e}", xbmc.LOGWARNING)
                DB_POOL = None
                log("CACHE - MYSQL POOL CLOSED", xbmc.LOGINFO)
        except Exception as e:
            log(f"CACHE - close_mysql_pool error : {e}", xbmc.LOGERROR)


atexit.register(close_mysql_pool)


def safe_refresh():
    """Refresh the current container without discarding reusable connections."""
    try:
        xbmc.executebuiltin("Container.Refresh()")
    except Exception:
        pass
