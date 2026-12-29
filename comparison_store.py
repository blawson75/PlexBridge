"""Local, account-scoped comparison snapshots and short-lived metadata cache."""
import hashlib
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from xml.etree import ElementTree as ET

CACHE_TTL = 900
SNAPSHOT_TTL = 30 * 86400

def fingerprint(item):
    raw = getattr(item, '_data', None)
    # Without change markers we cannot safely skip the detail request.
    if raw is None or not raw.get('updatedAt') or not raw.get('ratingKey'):
        return None
    return hashlib.sha256(ET.tostring(raw, encoding='utf-8')).hexdigest()

@contextmanager
def database():
    root = Path(os.environ.get('PLEXBRIDGE_STATE_DIR') or Path.home()/'.local/state/plexbridge')
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    path = root/'comparisons.sqlite3'
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)
    path.chmod(0o600)
    db = sqlite3.connect(path, timeout=15)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS movie_cache (account TEXT, scope TEXT, key TEXT, fingerprint TEXT, updated REAL, payload TEXT, PRIMARY KEY(account,scope,key))')
        db.execute('CREATE TABLE IF NOT EXISTS snapshot (account TEXT PRIMARY KEY, updated REAL, payload TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS match_decision (account TEXT, scope TEXT, pair TEXT, decision TEXT, PRIMARY KEY(account,scope,pair))')
        with db:
            yield db
    finally:
        db.close()

def load_cache(account, scope):
    with database() as db:
        return {k: (f,updated,json.loads(p)) for k,f,updated,p in db.execute('SELECT key,fingerprint,updated,payload FROM movie_cache WHERE account=? AND scope=? AND updated>=?', (account,scope,time.time()-CACHE_TTL))}

def save_cache(account, scope, records):
    now=time.time()
    with database() as db:
        db.execute('DELETE FROM movie_cache WHERE updated<?', (now-CACHE_TTL,))
        db.execute('DELETE FROM movie_cache WHERE account=? AND scope=?', (account,scope))
        db.executemany('INSERT INTO movie_cache VALUES (?,?,?,?,?,?)', [(account,scope,k,f,updated,json.dumps(row)) for k,f,updated,row in records])

def invalidate_cache(account,keys=None):
    with database() as db:
        if keys is None: db.execute('DELETE FROM movie_cache WHERE account=?',(account,))
        else: db.executemany('DELETE FROM movie_cache WHERE account=? AND key=?',[(account,str(key)) for key in set(keys)])

def save_snapshot(account, payload):
    with database() as db:
        now=time.time()
        db.execute('DELETE FROM snapshot WHERE updated<?',(now-SNAPSHOT_TTL,))
        db.execute('INSERT OR REPLACE INTO snapshot VALUES (?,?,?)',(account,now,json.dumps(payload)))

def load_snapshot(account):
    with database() as db:
        row=db.execute('SELECT updated,payload FROM snapshot WHERE account=? AND updated>=?',(account,time.time()-SNAPSHOT_TTL)).fetchone()
        return dict(json.loads(row[1]), saved_at=row[0]) if row else None


def load_match_decisions(account, scope):
    with database() as db:
        return dict(db.execute('SELECT pair,decision FROM match_decision WHERE account=? AND scope=?',(account,scope)))

def save_match_decision(account, scope, pair, decision):
    if decision not in ('separate','confirm'): raise ValueError('Invalid match decision')
    with database() as db:
        db.execute('INSERT OR REPLACE INTO match_decision VALUES (?,?,?,?)',(account,scope,pair,decision))
