"""合成进度和投放回执，不使用外部音源或音箱。"""
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from ha_smart.queue_store import QueueStore
from ha_smart.smart_queue import SmartQueue


class Port:
    def __init__(self):
        self.target = "demo"
        self.lookups = []
        self.writes = []
        self.bad = set()
        self.uncertain = False
        self.tracks = [dict(title=name, artist="歌手") for name in "甲乙丙丁"]
        self.reply = {}

    def binding(self):
        return self.target

    def catalog(self, plan):
        return self.tracks

    def prepare(self, track):
        self.lookups.append(track["title"])
        if track["title"] not in self.bad:
            return SimpleNamespace(duration=120, **track)

    def submit(self, prepared):
        self.writes.append(prepared.title)
        if self.uncertain:
            raise TimeoutError()
        return True

    def status(self):
        return self.reply


class QueueTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = QueueStore(Path(temp.name) / "queue.sqlite3")
        self.port = Port()
        self.time = 100
        self.q = SmartQueue(self.db, threading.Lock(), clock=lambda: self.time, threaded=False)

    def start(self):
        return self.q.start("user", {"action": "artist", "artist": "歌手"}, self.port, self.port)

    def sample(self, pos, state="playing", identity=""):
        self.time += 6
        self.port.reply = dict(state=state, position=pos, identity=identity)
        self.q.tick(self.q.current)

    def near_end(self):
        for pos in range(6, 116, 6):
            self.sample(pos)

    def test_prefetch_and_confirm_natural_end(self):
        self.assertIn("甲", self.start())
        self.near_end()
        self.assertEqual(self.port.lookups, ["甲", "乙"])
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲", "乙"])
        self.assertEqual(self.db.read("user")["index"], 1)
        self.assertEqual(self.port.lookups.count("乙"), 1)

    def test_no_blind_timer_or_early_stop(self):
        self.start()
        self.sample(6)
        self.sample(12)
        self.sample(0, "stopped")
        self.time += 120
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])
        self.assertFalse(self.q.owns("user"))

    def test_physical_pause_and_explicit_stop(self):
        self.start()
        self.near_end()
        self.sample(119, "paused")
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])
        self.start()
        self.near_end()
        self.q.interrupt("stop")
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲", "甲"])

    def test_invalid_skipped_manual_previous_and_scope(self):
        self.port.bad.add("乙")
        self.start()
        self.assertIn("当前会话没有", self.q.move("other", "next", self.port))
        self.assertIn("丙", self.q.move("user", "next", self.port))
        self.assertIn("甲", self.q.move("user", "previous", self.port))
        self.q.move("user", "previous", self.port)
        self.assertEqual(self.port.writes, ["甲", "丙", "甲"])

    def test_stale_worker_and_rebinding(self):
        self.start()
        old = self.q.current
        self.near_end()
        self.start()
        self.q.tick(old)
        self.near_end()
        self.port.target = "other"
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲", "甲"])

    def test_uncertain_never_retry_even_on_next_sample(self):
        self.start()
        self.near_end()
        self.port.uncertain = True
        for _ in range(4):
            self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲", "乙"])
        self.assertFalse(self.db.read("user")["active"])

    def test_end_does_not_wrap_or_replay(self):
        self.port.tracks = self.port.tracks[:1]
        self.start()
        self.near_end()
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertFalse(self.q.owns("user"))
        self.assertEqual(self.port.writes, ["甲"])

    def test_restart_disarms_old_queue(self):
        self.start()
        self.near_end()
        SmartQueue(self.db, threading.Lock(), threaded=False)
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])

    def test_stop_during_prefetch_and_manual_pause_resume(self):
        self.start()
        self.q.interrupt("pause")
        self.assertTrue(self.q.owns("user"))
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.q.resumed("user")
        self.near_end()
        self.q.interrupt("stop")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])

    def test_different_track_or_seek_never_chains(self):
        for pos, identity in [(0, "A"), (114, "B")]:
            self.start()
            for p in range(6, 109, 6):
                self.sample(p, identity="A")
            self.sample(pos, identity=identity)
            self.sample(0, "stopped")
            self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲", "甲"])

    def test_long_gap_cannot_rearm(self):
        self.start()
        self.near_end()
        self.time += 200
        self.sample(0, "stopped")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])

    def test_terminal_sample_is_sticky_while_busy(self):
        self.start()
        self.near_end()
        self.sample(0, "stopped")
        with self.q.gate:
            self.sample(0, "unknown")
        self.sample(0, "stopped")
        self.assertEqual(self.port.writes, ["甲"])

    def test_pause_expiry_and_changed_identity(self):
        self.start()
        self.sample(6, identity="A")
        self.q.interrupt("pause")
        self.q.resumed("user")
        self.sample(12, identity="B")
        self.assertFalse(self.q.owns("user"))
        self.start()
        self.q.interrupt("pause")
        self.time += 1801
        self.assertIsNone(self.q.move("user","next",self.port))

    def test_seed_advances_and_stays_private(self):
        self.start()
        self.assertEqual(self.q.seed("user")["title"], "甲")
        self.q.move("user", "next", self.port)
        self.assertEqual(self.q.seed("user")["title"], "乙")
        self.assertIsNone(self.q.seed("other"))

    def test_similar_seed_is_not_replayed(self):
        self.start()
        self.q.start("user", {"action":"similar","title":""},self.port,self.port)
        self.assertEqual(self.port.writes, ["甲", "乙"])
