"""Persistent radio preferences. Only public track metadata is stored, never stream URLs."""
import json
import re
import sqlite3
import threading
from pathlib import Path


_PULT_NONCE_RETENTION_SECONDS = 24 * 60 * 60
_PULT_NONCE_LIMIT = 65_536


def track_key(info):
    return str(info.get('id') or info.get('webpage_url') or info.get('url') or info['title'])


def identity(info):
    title = info.get('track') or info.get('title', '')
    title = re.sub(r'\([^)]*\)|\[[^]]*\]', '', title.lower())
    title = re.sub(r'official|video|audio|lyrics|клип|текст песни', '', title)
    return re.sub(r'[^\w]+', '', title)


def public_track(info):
    key = track_key(info)
    url = info.get('webpage_url')
    if not url and info.get('id') and re.fullmatch(r'[A-Za-z0-9_-]{11}', key):
        url = 'https://www.youtube.com/watch?v=' + key
    if not url and info.get('_type') == 'url':
        url = info.get('url')
    return {'id': key, 'title': info.get('title', key), 'webpage_url': url,
            'artist': info.get('artist') or info.get('creator') or info.get('uploader') or '',
            'duration': info.get('duration'), 'identity': identity(info)}


class DJStore:
    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS tracks(guild INTEGER, key TEXT, data TEXT,
                PRIMARY KEY(guild,key));
            CREATE TABLE IF NOT EXISTS votes(guild INTEGER,key TEXT,mode TEXT,user INTEGER,
                play TEXT,value INTEGER, PRIMARY KEY(guild,key,mode,user,play));
            CREATE TABLE IF NOT EXISTS tags(guild INTEGER,key TEXT,mode TEXT,
                PRIMARY KEY(guild,key,mode));
            CREATE TABLE IF NOT EXISTS history(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                guild INTEGER,key TEXT,identity TEXT);
            CREATE TABLE IF NOT EXISTS requests(guild INTEGER,message INTEGER,user INTEGER,query TEXT,
                PRIMARY KEY(guild,message));
            CREATE TABLE IF NOT EXISTS panels(guild INTEGER PRIMARY KEY,channel INTEGER,message INTEGER);
        ''')
        self.db.commit()
        # Migrate older per-play votes: keep each person's latest choice only.
        with self.db:
            self.db.execute('DELETE FROM votes WHERE rowid NOT IN '
                            '(SELECT MAX(rowid) FROM votes GROUP BY guild,key,mode,user)')
            self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS one_person_vote ON votes(guild,key,mode,user)')

    def vote(self, guild, key, mode, user):
        with self.lock:
            row = self.db.execute('SELECT value FROM votes WHERE guild=? AND key=? AND mode=? AND user=?',
                                  (guild,key,mode,user)).fetchone()
            return row[0] if row else 0

    def remember(self, guild, info, played=False):
        data = public_track(info)
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO tracks VALUES(?,?,?)',
                            (guild, data['id'], json.dumps(data, ensure_ascii=False)))
            if played:
                self.db.execute('INSERT INTO history(guild,key,identity) VALUES(?,?,?)',
                                (guild, data['id'], data['identity']))
                self.db.execute('DELETE FROM history WHERE guild=? AND seq NOT IN '
                                '(SELECT seq FROM history WHERE guild=? ORDER BY seq DESC LIMIT 1000)',
                                (guild, guild))
        return data

    def rate(self, guild, info, mode, user, play, value):
        if value not in (-1, 0, 1):
            raise ValueError('Invalid rating')
        data = self.remember(guild, info)
        with self.lock, self.db:
            self.db.execute('INSERT OR REPLACE INTO votes VALUES(?,?,?,?,?,?)',
                            (guild, data['id'], mode, user, play, value))
            return self.score(guild, data['id'], mode)

    def score(self, guild, key, mode):
        with self.lock:
            return 5 + self.db.execute('SELECT COALESCE(SUM(value),0) FROM votes '
                                      'WHERE guild=? AND key=? AND mode=?', (guild, key, mode)).fetchone()[0]

    def recent(self, guild):
        with self.lock:
            return [(r['key'], r['identity']) for r in self.db.execute(
                'SELECT key,identity FROM history WHERE guild=? ORDER BY seq DESC LIMIT 25', (guild,))]

    def tag(self, guild, info, mode):
        data = self.remember(guild, info)
        with self.lock, self.db:
            inserted = self.db.execute('INSERT OR IGNORE INTO tags VALUES(?,?,?)', (guild, data['id'], mode))
            return inserted.rowcount == 1

    def seeds(self, guild, user, mode, include_tags=True):
        with self.lock:
            where_user = 'AND v.user=?' if user is not None else ''
            params = (guild,user,mode) if user is not None else (guild,mode)
            rows = self.db.execute('''SELECT t.data FROM tracks t JOIN votes v
                ON t.guild=v.guild AND t.key=v.key WHERE t.guild=? ''' + where_user + '''
                AND v.mode=? GROUP BY t.key HAVING SUM(v.value)>0 ORDER BY RANDOM() LIMIT 50''', params).fetchall()
            tagged = self.db.execute('SELECT t.data FROM tracks t JOIN tags x '
                'ON t.guild=x.guild AND t.key=x.key WHERE t.guild=? AND x.mode=? ORDER BY RANDOM() LIMIT 50',
                (guild, mode)).fetchall()
            return [json.loads(r[0]) for r in rows + (tagged if include_tags else [])]

    def consume_pult_nonce(self, guild, nonce, ts, now):
        """Claim a fresh relay nonce once, including across process restarts."""
        if not -3 <= now - ts <= 20:
            return False
        with self.lock, self.db:
            # Create lazily: ordinary music does not need the relay table.
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS pult_nonces('
                'guild INTEGER NOT NULL, nonce TEXT NOT NULL, expires REAL NOT NULL, '
                'PRIMARY KEY(guild, nonce))'
            )
            self.db.execute('CREATE INDEX IF NOT EXISTS pult_nonces_expiry ON pult_nonces(expires)')
            self.db.execute(
                'CREATE TABLE IF NOT EXISTS pult_nonce_usage('
                'singleton INTEGER PRIMARY KEY CHECK(singleton = 1), '
                'used INTEGER NOT NULL CHECK(used >= 0))'
            )
            # Count existing entries only on first initialization. Every change
            # to the ledger and its counter commits in the same transaction.
            self.db.execute(
                'INSERT INTO pult_nonce_usage SELECT 1, (SELECT COUNT(*) FROM pult_nonces) '
                'WHERE NOT EXISTS (SELECT 1 FROM pult_nonce_usage WHERE singleton = 1)'
            )
            expired = self.db.execute('DELETE FROM pult_nonces WHERE expires < ?', (now,)).rowcount
            used = self.db.execute('SELECT used FROM pult_nonce_usage WHERE singleton = 1').fetchone()[0]
            inserted = 0
            if used - expired < _PULT_NONCE_LIMIT:
                inserted = self.db.execute(
                    'INSERT OR IGNORE INTO pult_nonces(guild, nonce, expires) VALUES(?, ?, ?)',
                    (guild, nonce, ts + _PULT_NONCE_RETENTION_SECONDS),
                ).rowcount
            if expired or inserted:
                self.db.execute(
                    'UPDATE pult_nonce_usage SET used = used + ? WHERE singleton = 1',
                    (inserted - expired,),
                )
            return inserted == 1

    def request(self, guild, message, user, query):
        with self.lock, self.db:
            self.db.execute('INSERT OR IGNORE INTO requests VALUES(?,?,?,?)', (guild, message, user, query))
            self.db.execute('DELETE FROM requests WHERE guild=? AND message NOT IN '
                            '(SELECT message FROM requests WHERE guild=? ORDER BY message DESC LIMIT 1000)',
                            (guild, guild))

    def queries(self, guild, user=None):
        with self.lock:
            if user is None:
                rows = self.db.execute('SELECT query FROM requests WHERE guild=? ORDER BY message DESC LIMIT 100', (guild,))
            else:
                rows = self.db.execute('SELECT query FROM requests WHERE guild=? AND user=? ORDER BY message DESC LIMIT 50', (guild,user))
            return [r[0] for r in rows]

    def panel(self, guild, channel=None, message=None):
        with self.lock, self.db:
            if channel is not None:
                self.db.execute('INSERT OR REPLACE INTO panels VALUES(?,?,?)', (guild,channel,message))
            row = self.db.execute('SELECT channel,message FROM panels WHERE guild=?', (guild,)).fetchone()
            return tuple(row) if row else None

    def known(self, guild):
        with self.lock:
            rows = self.db.execute('SELECT t.data FROM tracks t JOIN history h '
                'ON t.guild=h.guild AND t.key=h.key WHERE t.guild=? '
                'GROUP BY t.key ORDER BY MAX(h.seq) DESC LIMIT 50', (guild,)).fetchall()
            return [json.loads(row[0]) for row in rows]

    def close(self):
        with self.lock:
            self.db.close()
