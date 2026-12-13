"""SQLite stores a metadata projection and verified command templates, never HA states."""
import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    id INTEGER PRIMARY KEY CHECK(id=1), scope TEXT NOT NULL, revision TEXT NOT NULL, synced INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY, area TEXT NOT NULL, name TEXT NOT NULL, descriptor TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_area ON entities(area,name);
CREATE TABLE IF NOT EXISTS commands (
    command_id TEXT PRIMARY KEY, intent TEXT NOT NULL, revision TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS phrases (
    owner TEXT NOT NULL, phrase TEXT NOT NULL, command_id TEXT NOT NULL REFERENCES commands(command_id),
    PRIMARY KEY(owner,phrase)
);
CREATE TABLE IF NOT EXISTS receipts (
    digest TEXT PRIMARY KEY, created INTEGER NOT NULL
);
"""
FIELDS = ("entity_id", "name", "area", "device", "aliases", "members", "min_temp", "max_temp")


def pack(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(pack(value).encode()).hexdigest()


def phrase(text):
    # A question must not silently replay a previously learned imperative.
    return unicodedata.normalize("NFC", text.strip()).rstrip("。！!").strip()


def learnable(text):
    return not re.search(
        r"[\r\n@{}<>]|https?://|\d{7}|密码|验证码|密钥|令牌|token|password|api[_ -]?key|secret",
        text, re.I,
    )


class Store:
    def __init__(self, path):
        self.path = path
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=True)
        with self.open() as db:
            db.executescript(SCHEMA)

    @contextmanager
    def open(self, write=False):
        db = sqlite3.connect(self.path, timeout=3)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def replace(self, rows, scope):
        clean = [{k: row[k] for k in FIELDS} for row in rows]
        if not clean:
            raise ValueError("未找到范围内的实体，保留原目录")
        clean.sort(key=lambda r: r["entity_id"])
        revision = digest([scope, clean])
        with self.open(True) as db:
            db.execute("DELETE FROM entities")
            db.executemany("INSERT INTO entities VALUES(?,?,?,?)", [
                (r["entity_id"], r["area"], r["name"], pack(r)) for r in clean
            ])
            db.execute("INSERT OR REPLACE INTO meta VALUES (1,?,?,?)",
                       (scope, revision, int(time.time())))
        return len(clean)

    def metadata(self):
        with self.open() as db:
            return db.execute("SELECT scope,revision,synced FROM meta").fetchone()

    def catalog(self, scope):
        with self.open() as db:
            row = db.execute("SELECT revision FROM meta WHERE scope=?", (scope,)).fetchone()
            if not row:
                raise ValueError("请重新同步")
            return row[0], [json.loads(v) for v, in db.execute(
                "SELECT descriptor FROM entities ORDER BY entity_id")]

    def lookup(self, owner, text, revision):
        with self.open() as db:
            row = db.execute(
                "SELECT intent FROM phrases JOIN commands USING(command_id) "
                "WHERE owner=? AND phrase=? AND revision=?", (owner, phrase(text), revision)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def remember(self, owner, text, revision, intent):
        key = digest([revision, intent])
        with self.open(True) as db:
            if not db.execute("SELECT 1 FROM meta WHERE revision=?", (revision,)).fetchone():
                return False
            db.execute("INSERT OR IGNORE INTO commands VALUES (?,?,?)", (key, pack(intent), revision))
            db.execute("INSERT OR REPLACE INTO phrases VALUES (?,?,?)", (owner, phrase(text), key))
            self._prune(db)
        return True

    @staticmethod
    def _prune(db):
        db.execute("DELETE FROM commands WHERE command_id NOT IN (SELECT command_id FROM phrases)")

    def forget(self, text):
        with self.open(True) as db:
            count = db.execute("DELETE FROM phrases WHERE phrase=?", (phrase(text),)).rowcount
            self._prune(db)
            return count

    def claim(self, owner, message_id):
        now = int(time.time())
        with self.open(True) as db:
            db.execute("DELETE FROM receipts WHERE created < ?", (now - 86400,))
            return bool(db.execute("INSERT OR IGNORE INTO receipts VALUES (?,?)",
                                   (digest([owner, message_id]), now)).rowcount)

    def stats(self):
        with self.open() as db:
            return {k: db.execute("SELECT count(*) FROM " + k).fetchone()[0]
                    for k in ("entities", "commands", "phrases")}
