"""Disposable per-profile cache shared by Kodi plugin invocations."""

from contextlib import closing
import json
import sqlite3
import time
import uuid


class WidgetCache:
    def __init__(self, filename, clock=time.time):
        self.filename = str(filename)
        self.clock = clock

    def _connect(self):
        conn = sqlite3.connect(self.filename, timeout=0.4)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("""
                CREATE TABLE IF NOT EXISTS feeds (
                    account TEXT NOT NULL, feed TEXT NOT NULL,
                    data TEXT, fetched REAL NOT NULL DEFAULT 0,
                    expires REAL NOT NULL DEFAULT 0, retry REAL NOT NULL DEFAULT 0,
                    lease TEXT, lease_expires REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (account, feed)
                )
            """)
        except sqlite3.Error:
            conn.close()
            raise
        return conn

    def _read(self, account, feed):
        with closing(self._connect()) as conn:
            return conn.execute(
                'SELECT * FROM feeds WHERE account=? AND feed=?', (account, feed)
            ).fetchone()

    def _claim(self, account, feed, lease):
        now = self.clock()
        with closing(self._connect()) as conn, conn:
            return conn.execute("""
                INSERT INTO feeds (account, feed, lease, lease_expires) VALUES (?, ?, ?, ?)
                ON CONFLICT (account, feed) DO UPDATE SET
                    lease=excluded.lease, lease_expires=excluded.lease_expires
                WHERE feeds.expires<=? AND feeds.retry<=? AND feeds.lease_expires<=?
            """, (account, feed, lease, now + 120, now, now, now)).rowcount > 0

    def _finish(self, account, feed, lease, result, ttl):
        now = self.clock()
        with closing(self._connect()) as conn, conn:
            if result is None:
                updated = conn.execute("""
                    UPDATE feeds SET retry=?, lease=NULL, lease_expires=0
                    WHERE account=? AND feed=? AND lease=?
                """, (now + 30, account, feed, lease))
            else:
                updated = conn.execute("""
                    UPDATE feeds SET data=?, fetched=?, expires=?, retry=0, lease=NULL, lease_expires=0
                    WHERE account=? AND feed=? AND lease=?
                """, (json.dumps(result, ensure_ascii=False, separators=(',', ':')),
                      now, now + ttl, account, feed, lease))
            if updated.rowcount:
                conn.execute('DELETE FROM feeds WHERE max(fetched, expires, retry, lease_expires) < ?', (now - 172800,))
                return True
            return False

    def get(self, account, feed, loader, ttl, stale_for=86400):
        stale = None
        try:
            row = self._read(account, feed)
            now = self.clock()
            if row and row['data'] is not None and row['fetched'] + stale_for > now:
                stale = json.loads(row['data'])
            if row and row['expires'] > now:
                return stale
            if row and row['retry'] > now:
                return stale

            lease = uuid.uuid4().hex
            if not self._claim(account, feed, lease):
                if stale is not None:
                    return stale
                # A cold duplicate waits briefly for the single refresh.
                for _ in range(8):
                    time.sleep(0.1)
                    row = self._read(account, feed)
                    if not row or not row['lease']:
                        return json.loads(row['data']) if row and row['data'] is not None else None
                return None
        except (sqlite3.Error, ValueError):
            return loader()

        result = None
        try:
            result = loader()
        finally:
            try:
                published = self._finish(account, feed, lease, result, ttl)
            except sqlite3.Error:
                published = True
        if not published:
            return None  # invalidated while the HTTP request was in flight
        return stale if result is None else result

    def peek(self, account, keys):
        if not keys:
            return {}
        placeholders = ','.join('?' for _ in keys)
        try:
            with closing(self._connect()) as conn:
                rows = conn.execute(
                    f'SELECT feed, data FROM feeds WHERE account=? AND expires>? AND feed IN ({placeholders})',
                    (account, self.clock(), *keys),
                )
                return {row['feed']: json.loads(row['data']) for row in rows if row['data'] is not None}
        except (sqlite3.Error, ValueError):
            return {}

    def rate_limited(self, account):
        try:
            row = self._read(account, '@rate')
            return bool(row and row['retry'] > self.clock())
        except sqlite3.Error:
            return False

    def defer_requests(self, account, seconds):
        now = self.clock()
        with closing(self._connect()) as conn, conn:
            conn.execute("""
                INSERT INTO feeds (account, feed, retry) VALUES (?, '@rate', ?)
                ON CONFLICT (account, feed) DO UPDATE SET retry=max(feeds.retry, excluded.retry)
            """, (account, now + seconds))

    def invalidate(self, account, prefix):
        with closing(self._connect()) as conn, conn:
            conn.execute('DELETE FROM feeds WHERE account=? AND substr(feed, 1, ?)=?',
                         (account, len(prefix), prefix))
