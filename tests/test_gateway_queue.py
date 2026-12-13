import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from dataclasses import replace

from ha_smart import engine, media
from ha_smart.config import Config, Media, Songloft
from ha_smart.demo import FakeHome
from ha_smart.history import History
from ha_smart.queue_store import QueueStore
from ha_smart.smart_queue import SmartQueue
from ha_smart.store import Store
from test_smart_queue import Port


class Routing(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.q = SmartQueue(QueueStore(self.dir / "queue.sqlite3"), threading.Lock(), threaded=False)
        self.db = Store(self.dir / "index.sqlite3")
        self.home = FakeHome()
        self.cfg = Config(url="http://localhost:8123", entities=tuple(self.home.devices),
                          context=True, dry_run=False, songloft=Songloft(enabled=True),
                          media=Media(enabled=True))
        self.history = History()
        self.calls = []
        self.port = Port()
        self.enterContext(patch("ha_smart.engine.QueuePort", return_value=self.port))
        self.enterContext(patch("ha_smart.media.speaker_state", return_value={"state":"playing","attributes":{}}))
        self.native = self.enterContext(patch("ha_smart.media.control_speaker", return_value="已暂停"))

    def ask(self, text, answer=None):
        def infer(text, rows, **data):
            self.calls.append(text)
            return dict(answer or dict(mode="music_queue", action="artist", artist="歌手",
                                       title="", tracks=[]), actions=[], remember=False, reference_turn=0)
        return engine.run(self.db, self.cfg, self.home, infer, text, "user", history=self.history,
                          session_key="dm", smart=self.q).reply

    def test_one_call_and_no_playlist_fallback(self):
        self.assertIn("甲", self.ask("播放歌手的歌"))
        self.assertIn("乙", self.ask("下一首。"))
        self.assertIn("甲", self.ask("上一首歌"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.port.writes, ["甲", "乙", "甲"])
        self.assertFalse(self.native.called or self.home.writes)
        self.ask("暂停", dict(mode="music_control", action="pause", target="", value=None))
        self.assertTrue(self.q.current.cancel.is_set())
        self.ask("停止", dict(mode="music_control", action="stop", target="", value=None))
        self.assertIsNone(self.q.current)

    def test_dry_run_and_disabled_controls(self):
        self.cfg = replace(self.cfg, dry_run=True)
        self.assertIn("预演", self.ask("播放歌手的歌"))
        self.cfg = replace(self.cfg, dry_run=False, media=Media())
        self.assertIn("媒体控制", self.ask("播放歌手的歌"))
        self.assertEqual(self.port.writes, [])

    def test_between_tracks_stop_does_not_target_television(self):
        self.cfg = replace(self.cfg,media=Media(enabled=True,players={"media_player.tv":("电视",)}))
        self.ask("播放歌手的歌")
        with patch("ha_smart.media.speaker_state",return_value={"state":"idle","attributes":{}}), \
                patch.object(self.home,"player_state",create=True,return_value={"state":"playing","attributes":{}}), \
                patch("ha_smart.media.control_home",return_value="TV") as television:
            self.assertIn("乙",self.ask("下一首"))
            self.ask("停止",dict(mode="music_control",action="stop",target="",value=None))
        self.assertFalse(television.called)
        self.assertIsNone(self.q.current)

    def test_single_track_replaces_queue_but_search_does_not(self):
        self.ask("播放歌手的歌")
        def fake(cfg, plan, **kw):
            if plan["action"] == "play":
                kw["on_submit"]()
            return "OK"
        with patch("ha_smart.engine.run_song", side_effect=fake):
            self.ask("查一下甲", dict(mode="music", action="search", artist="", title="甲"))
            self.assertIsNotNone(self.q.current)
            self.ask("只播放甲", dict(mode="music", action="play", artist="", title="甲"))
            self.assertIsNone(self.q.current)
