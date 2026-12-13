"""使用独立临时库验证队列替换、并发与隐私边界。"""

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from ha_smart.queue_store import QueueStore


SONGS = [{"title": "晴天", "artist": "周杰伦"}, {"title": "光年之外", "artist": "G.E.M."},
         {"title": "晴天", "artist": "另一歌手"}]


class QueueTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "music" / "queue.sqlite3"
        self.store = QueueStore(self.path)

    def test_roundtrip_deduplication_and_no_plaintext_identity(self):
        owner, binding = "private-user-4381", "private-speaker-7743"
        self.assertIsNone(self.store.read(owner))
        generation = self.store.replace(owner, binding, [
            SONGS[0], {"title": " 晴 天 ", "artist": "周杰伦"},
            SONGS[1], {"title": "光年之外", "artist": "ｇ.ｅ.ｍ."}, SONGS[2]])
        self.assertIsInstance(generation, str)
        row = self.store.read(owner, generation)
        self.assertEqual(row, dict(generation=generation, tracks=SONGS, index=-1, active=True))
        row["tracks"][0]["title"] = "外部修改"
        self.assertEqual(QueueStore(self.path).read(owner)["tracks"], SONGS)
        self.assertIsNone(self.store.read("other", generation))
        self.assertIsNone(self.store.read(owner, ""))
        raw = self.path.read_bytes()
        self.assertNotIn(owner.encode(), raw)
        self.assertNotIn(binding.encode(), raw)

    def test_generation_guards_forward_backward_and_end(self):
        old = self.store.replace("a", "speaker", SONGS)
        new = self.store.replace("a", "tv", SONGS)
        self.assertNotEqual(old, new)
        self.assertIsNone(self.store.read("a", old))
        self.assertFalse(self.store.advance("a", old, 0))
        self.assertFalse(self.store.end("a", old))
        for invalid in (False, None, "1", 1.0, -1, 3, 10**100):
            self.assertFalse(self.store.advance("a", new, invalid))
        self.assertTrue(self.store.advance("a", new, 0))
        self.assertTrue(self.store.advance("a", new, 2))
        self.assertTrue(self.store.advance("a", new, 1))
        self.assertFalse(self.store.advance("a", new, 1))
        self.assertTrue(self.store.end("a", new))
        self.assertFalse(self.store.end("a", new))
        self.assertFalse(self.store.advance("a", new, 2))
        self.assertEqual(self.store.read("a"), dict(generation=new, tracks=SONGS, index=1, active=False))

    def test_other_owner_takes_over_only_the_same_player(self):
        first = self.store.replace("a", "speaker", SONGS)
        other = self.store.replace("b", "tv", SONGS)
        current = self.store.replace("c", "speaker", [SONGS[1]])
        self.assertFalse(self.store.read("a")["active"])
        self.assertFalse(self.store.advance("a", first, 0))
        self.assertFalse(self.store.end("a", first))
        self.assertTrue(self.store.advance("b", other, 0))
        self.assertTrue(self.store.advance("c", current, 0))
        self.assertEqual(self.store.read("c")["tracks"], [SONGS[1]])

    def test_restart_explicitly_deactivates_without_forgetting_tracks(self):
        generations = [self.store.replace(owner, owner, SONGS) for owner in ("a", "b")]
        restarted = QueueStore(self.path)
        restarted.deactivate_all()
        restarted.deactivate_all()
        for owner, generation in zip(("a", "b"), generations):
            self.assertFalse(self.store.advance(owner, generation, 0))
            self.assertFalse(self.store.read(owner)["active"])
            self.assertEqual(self.store.read(owner)["tracks"], SONGS)

    def test_untrusted_input_cannot_replace_the_active_queue(self):
        old = self.store.replace("a", "speaker", SONGS)
        invalid = [None, [], "song", [{}], [dict(SONGS[0], url="hidden")],
                   [dict(SONGS[0], state="playing")], [{"title": "歌名"}],
                   [dict(SONGS[0], title="  ")], [dict(SONGS[0], artist=None)],
                   [dict(SONGS[0], title="名" * 121)]]
        for value in ("https://cdn.invalid/test", "ｈｔｔｐｓ：／／cdn.invalid/1", "www.test.invalid",
                      "cdn.test.invalid/play", "a@b.invalid", "data:audio/mpeg;base64,abc",
                      "Authorization: Bearer abcdef", "cookie=abcdef", "api_key:abc", "密码=abc",
                      "sk-" + "TEST" * 5, "eyJabcdefgh.abcdefg.abcdef", "123456789012345",
                      "一\x00二", "一\n二", "一\u202e二", "一\u200b二", "一\u2028二"):
            for field in ("title", "artist"):
                invalid.append([SONGS[0], dict(SONGS[1], **{field: value})])
        for tracks in invalid:
            with self.subTest(tracks=tracks), self.assertRaises(ValueError):
                self.store.replace("b", "speaker", tracks)
        for owner, binding in (("", "b"), ("a", "  "), (None, "b"), ("a", 0)):
            with self.assertRaises(ValueError):
                self.store.replace(owner, binding, SONGS)
        self.assertTrue(self.store.read("a", old)["active"])
        self.assertIsNone(self.store.read("b"))

    def test_thirty_song_limit_and_unknown_artist(self):
        tracks = [dict(title=f"歌曲 {i}", artist="") for i in range(31)]
        generation = self.store.replace("a", "speaker", tracks[:30])
        with self.assertRaises(ValueError):
            self.store.replace("a", "speaker", tracks)
        self.assertEqual(self.store.read("a", generation)["tracks"], tracks[:30])

    def test_refuses_to_share_the_ha_index(self):
        index = self.path.with_name("index.sqlite3")
        db = sqlite3.connect(index)
        try:
            db.execute("CREATE TABLE entities(id TEXT PRIMARY KEY)")
            with self.assertRaises(ValueError):
                QueueStore(index)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("entities",)])
        finally:
            db.close()

    def test_concurrent_replacements_and_duplicate_progress_have_one_winner(self):
        stores = [self.store, QueueStore(self.path)]
        barrier = threading.Barrier(6, timeout=10)

        def claim(i):
            barrier.wait()
            return stores[i % 2].replace(str(i), "speaker", SONGS)

        with ThreadPoolExecutor(max_workers=6) as pool:
            generations = list(pool.map(claim, range(6)))
            active = [i for i in range(6) if self.store.read(str(i))["active"]]
            self.assertEqual(len(active), 1)
            winner, = active

            def advance(i):
                barrier.wait()
                return stores[i % 2].advance(str(winner), generations[winner], 0)

            self.assertEqual(sum(pool.map(advance, range(6))), 1)
