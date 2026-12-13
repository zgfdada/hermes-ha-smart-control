"""独立的智能队列库，只保留曲名、歌手和队列进度，不保存播放地址或设备状态。"""

import hashlib
import json
import re
import secrets
import sqlite3
import unicodedata
from contextlib import contextmanager
from pathlib import Path


_PRIVATE = re.compile(
    r"//|[:\\]/{1,2}|www\.|[\w-]+(?:\.[\w-]+)*\.[a-z]{2,63}(?:[/?#:]|$|\s)"
    r"|(?:data|file|mailto|magnet|javascript|https?|ftp):|(?:\d+\.){3}\d+|[@<>\\{}]"
    r"|密码|访问令牌|验证码|密钥|授权码|(?:token|secret|password|passwd|cookie|authorization|api[_ -]?key)\s*[:=]"
    r"|bearer\s+\S+|(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{10,}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\."
    r"|\d{10,}|[a-z0-9_-]{32,}",
    re.I,
)


def _identity(kind, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("队列归属或播放设备无效")
    return hashlib.sha256((kind + "\0" + value).encode()).digest()


def _field(value):
    if (type(value) is not str or len(value) > 120
            or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in value)):
        raise ValueError("请只提供曲名和歌手")
    normalized = unicodedata.normalize("NFKC", value)
    if _PRIVATE.search(normalized):
        raise ValueError("队列不能包含链接或敏感信息")
    return value.strip(), "".join(normalized.casefold().split())


def _tracks(tracks):
    if not isinstance(tracks, list) or not 1 <= len(tracks) <= 30:
        raise ValueError("队列需要 1 至 30 首歌曲")
    clean = {}
    for row in tracks:
        if type(row) is not dict or set(row) != {"title", "artist"}:
            raise ValueError("队列只接受曲名和歌手")
        title, name = _field(row["title"])
        artist, singer = _field(row["artist"])
        if not name:
            raise ValueError("曲名不能为空")
        # 保留第一次出现的写法，同名但不同歌手的曲目分别保留。
        clean.setdefault((name, singer), {"title": title, "artist": artist})
    return list(clean.values())


class QueueStore:
    """每个用户只留一份队列，每个物理设备同时只能有一份活动队列。"""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not self.path.exists():
            self.path.touch(mode=0o600, exist_ok=True)
        with self._open(write=True) as db:
            tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            if any(name != "music_queue" for name, in tables):
                raise ValueError("请为智能队列指定单独的 SQLite 数据库")
            db.execute("""
                CREATE TABLE IF NOT EXISTS music_queue (
                    owner_hash BLOB PRIMARY KEY NOT NULL, binding_hash BLOB NOT NULL,
                    generation TEXT NOT NULL, tracks TEXT NOT NULL,
                    total INTEGER NOT NULL CHECK(total BETWEEN 1 AND 30),
                    position INTEGER NOT NULL CHECK(position >= -1 AND position < total),
                    active INTEGER NOT NULL CHECK(active IN (0, 1))
                )
            """)
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS active_player "
                       "ON music_queue(binding_hash) WHERE active=1")

    @contextmanager
    def _open(self, write=False):
        # 线程之间不共享连接，事务和唯一索引也保护同库的其他进程。
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                yield db
        finally:
            db.close()

    def replace(self, owner, binding, tracks) -> str:
        """以新代替换当前队列，旧用户仍可查看自己的最近曲目。"""
        who, device = _identity("owner", owner), _identity("binding", binding)
        clean = _tracks(tracks)
        generation = secrets.token_hex(16)
        data = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
        with self._open(write=True) as db:
            db.execute("UPDATE music_queue SET active=0 WHERE binding_hash=? AND active=1", (device,))
            db.execute("DELETE FROM music_queue WHERE owner_hash=?", (who,))
            db.execute("INSERT INTO music_queue(owner_hash,binding_hash,generation,tracks,total,position,active) "
                       "VALUES(?,?,?,?,?,-1,1)", (who, device, generation, data, len(clean)))
        return generation

    def read(self, owner, generation=None) -> dict | None:
        with self._open() as db:
            row = db.execute("SELECT generation,tracks,position,active FROM music_queue WHERE owner_hash=?",
                             (_identity("owner", owner),)).fetchone()
        if not row or (generation is not None and row[0] != generation):
            return None
        return dict(generation=row[0], tracks=_tracks(json.loads(row[1])), index=row[2], active=bool(row[3]))

    def advance(self, owner, generation, index) -> bool:
        """仅允许当前活动代移动到有效的新位置，过期或重复的回调不生效。"""
        if type(index) is not int or not 0 <= index < 30 or not isinstance(generation, str):
            return False
        with self._open(write=True) as db:
            return bool(db.execute(
                "UPDATE music_queue SET position=? WHERE owner_hash=? AND generation=? AND active=1 "
                "AND position<>? AND total>?", (index, _identity("owner", owner), generation, index, index)
            ).rowcount)

    def end(self, owner, generation) -> bool:
        if not isinstance(generation, str):
            return False
        with self._open(write=True) as db:
            return bool(db.execute("UPDATE music_queue SET active=0 "
                                   "WHERE owner_hash=? AND generation=? AND active=1",
                                   (_identity("owner", owner), generation)).rowcount)

    def deactivate_all(self) -> None:
        """网关启动时显式调用，不恢复上次的自动播放。"""
        with self._open(write=True) as db:
            db.execute("UPDATE music_queue SET active=0 WHERE active=1")
