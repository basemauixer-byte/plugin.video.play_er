"""Transactional provider snapshots in PLAY.ER's configured SQL database."""

from itertools import islice
from threading import Lock


PROVIDERS = ('introdb', 'skipdb')


class SnapshotStore:
    def __init__(self, connection):
        self.connection = connection
        self._initialized = False
        self._schema_lock = Lock()

    def _schema(self, db, cursor, mysql):
        with self._schema_lock:
            if self._initialized:
                return
            engine = ' ENGINE=InnoDB' if mysql else ''
            cursor.execute("""CREATE TABLE IF NOT EXISTS play_er_skip_snapshot (
                provider VARCHAR(8) PRIMARY KEY, revision VARCHAR(64) NOT NULL,
                etag VARCHAR(255) NOT NULL, checked BIGINT NOT NULL
            )""" + engine)
            cursor.execute("""CREATE TABLE IF NOT EXISTS play_er_skip_segment (
                imdb VARCHAR(16) NOT NULL, season INTEGER NOT NULL, episode INTEGER NOT NULL,
                provider VARCHAR(8) NOT NULL, kind VARCHAR(16) NOT NULL,
                start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, duration_ms INTEGER NOT NULL,
                confidence DOUBLE NOT NULL,
                PRIMARY KEY (imdb, season, episode, provider, kind, start_ms, end_ms, duration_ms)
            )""" + engine)
            db.commit()
            self._initialized = True

    def _run(self, operation, *, write=False):
        with self.connection() as (db, mysql):
            if db is None:
                raise RuntimeError('PLAY.ER database unavailable')
            cursor = db.cursor()
            try:
                self._schema(db, cursor, mysql)
                if write:
                    cursor.execute('START TRANSACTION' if mysql else 'BEGIN IMMEDIATE')

                def execute(sql, params=()):
                    cursor.execute(sql.replace('?', '%s') if mysql else sql, params)

                result = operation(cursor, execute, mysql)
                if write:
                    db.commit()
                elif mysql:
                    db.rollback()  # Release the read snapshot before returning a pooled connection.
                return result
            except Exception:
                db.rollback()
                raise
            finally:
                cursor.close()

    def sources(self):
        def read(cursor, execute, _):
            execute('SELECT provider,revision,etag,checked FROM play_er_skip_snapshot')
            return {row[0]: tuple(row[1:]) for row in cursor.fetchall()}
        return self._run(read)

    def revisions(self):
        sources = self.sources()
        return tuple(sources.get(provider, ('',))[0] for provider in PROVIDERS)

    def rows(self, imdb, season=None, episode=None):
        def read(cursor, execute, _):
            sql = ('SELECT provider,season,episode,kind,start_ms,end_ms,duration_ms,confidence '
                   'FROM play_er_skip_segment WHERE imdb=?')
            params = [imdb]
            if season is not None:
                sql += ' AND season=?'
                params.append(season)
            if episode is not None:
                sql += ' AND episode=?'
                params.append(episode)
            execute(sql + ' ORDER BY season,episode,provider,kind,start_ms,end_ms,duration_ms LIMIT 12000', params)
            return [tuple(row) for row in cursor.fetchall()]
        return self._run(read)

    def prune_cache(self, now):
        def prune(_, execute, mysql):
            execute("""DELETE FROM cache_store WHERE expires_at <= ?
                AND section IN ('SMART_SKIP_ONLINE','SMART_SKIP_STATS','SMART_SKIP_BACKOFF')""", (now,))
        self._run(prune, write=True)

    def replace(self, provider, revision, etag, rows, checked=0):
        """Replace one source atomically, retaining its last good data on failure."""
        if provider not in PROVIDERS or not revision:
            raise ValueError('Invalid source snapshot')
        return self._write_source(provider, revision, etag, checked, rows)

    def checked(self, provider, checked, etag=None):
        self._write_source(provider, '', etag, checked, None)

    def _write_source(self, provider, revision, etag, checked, rows):
        def write(cursor, execute, mysql):
            insert = 'INSERT IGNORE' if mysql else 'INSERT OR IGNORE'
            execute(f'{insert} INTO play_er_skip_snapshot VALUES (?,?,?,?)', (provider, '', '', 0))
            execute('SELECT revision,etag FROM play_er_skip_snapshot WHERE provider=?'
                    + (' FOR UPDATE' if mysql else ''), (provider,))
            previous, old_etag = tuple(cursor.fetchone())
            if rows is None or revision == previous:
                execute('UPDATE play_er_skip_snapshot SET checked=?,etag=? WHERE provider=?',
                        (checked, etag or old_etag, provider))
                return False
            if previous > revision:
                return False
            execute('DELETE FROM play_er_skip_segment WHERE provider=?', (provider,))
            query = ('INSERT INTO play_er_skip_segment '
                     '(provider,imdb,season,episode,kind,start_ms,end_ms,duration_ms,confidence) '
                     'VALUES (?,?,?,?,?,?,?,?,?)')
            if mysql:
                query = (query.replace('?', '%s') + ' ON DUPLICATE KEY UPDATE '
                         'confidence=GREATEST(confidence,VALUES(confidence))')
            else:
                query += ' ON CONFLICT DO UPDATE SET confidence=MAX(confidence,excluded.confidence)'
            source = iter(rows)
            count = 0
            while batch := list(islice(source, 2000)):
                cursor.executemany(query, [(provider, *row) for row in batch])
                count += len(batch)
            if not count:
                raise ValueError('Empty provider snapshot')
            execute('UPDATE play_er_skip_snapshot SET revision=?,etag=?,checked=? WHERE provider=?',
                    (revision, etag, checked, provider))
            return True

        return self._run(write, write=True)
