from contextlib import closing

import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from ha_smart import engine
from ha_smart.config import Config, load
from ha_smart.demo import FakeHome, EXAMPLES, interpret
from ha_smart.store import Store, phrase, learnable


class CoreTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = Config(url="http://localhost:8123", senders=("telegram:7",),
                          entities=tuple(FakeHome().devices), dry_run=False)
        self.home = FakeHome()
        self.db = Store(self.root / "index.sqlite3")
        self.inferences = 0

    def infer(self, q, rows):
        self.inferences += 1
        return interpret(q, rows)

    def run_text(self, text=EXAMPLES[0], owner="user1", **overrides):
        return engine.run(self.db, self.cfg, self.home, self.infer, text, owner, **overrides)

    def test_learn_after_confirmation_with_synonyms(self):
        result = self.run_text()
        self.assertTrue(result.learned)
        self.assertFalse(result.hit)
        self.home.reset()
        again = self.run_text(EXAMPLES[0]+"。")
        self.assertTrue(again.hit)
        self.assertEqual(self.inferences, 1)
        self.assertEqual(len(self.home.writes), 2)
        self.assertTrue(self.run_text(EXAMPLES[1]).learned)
        self.assertEqual(self.db.stats()["commands"], 1)
        self.assertEqual(self.db.stats()["phrases"], 2)
        self.assertFalse(self.run_text(owner="other").hit)

    def test_questions_never_replay_a_cached_action(self):
        self.run_text()
        revision = self.db.metadata()[1]
        for mark in ("?", "？"):
            self.assertIsNone(self.db.lookup("user1", EXAMPLES[0]+mark, revision))

    def test_cache_hit_reads_live_and_no_state_in_db(self):
        self.run_text(EXAMPLES[2])
        self.home.reset()
        first = self.run_text(EXAMPLES[2])
        self.home.values["light.hall"] = "on"
        second = self.run_text(EXAMPLES[2])
        self.assertTrue(first.hit and second.hit)
        self.assertNotEqual(first.reply, second.reply)
        with closing(sqlite3.connect(self.db.path)) as conn:
            exported = "\n".join(conn.iterdump())
        self.assertNotIn("never-persist-this", exported)
        self.assertNotIn('"state":', exported)
        self.assertNotIn('"brightness":', exported)

    def test_config_and_static_changes_invalidate(self):
        self.run_text()
        self.home.devices["light.hall"]["area"] = "西侧"
        engine.sync(self.db, self.cfg, self.home)
        self.assertFalse(self.run_text().hit)
        self.cfg.aliases["light.hall"] = ["通道"]
        self.assertFalse(self.run_text().hit)

    def test_preview_and_offline_never_learn(self):
        from dataclasses import replace
        self.cfg = replace(self.cfg, dry_run=True)
        self.assertFalse(self.run_text().learned)
        self.assertFalse(self.home.writes)
        self.cfg = replace(self.cfg, dry_run=False)
        self.home.values["light.hall"] = "unavailable"
        with self.assertRaises(engine.PlanError):
            self.run_text()
        self.assertEqual(self.db.stats()["phrases"], 0)
        self.assertFalse(self.home.writes)

    def test_config_validation(self):
        f = self.root / "config.toml"
        for content in ['dry_run="false"', 'dry_run=false', 'senders=["*"]',
                        'typo=true', 'entities=["switch.unknown"]', 'dry_run=1']:
            f.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError):
                load(self.root)

    def test_no_model_or_dispatch_on_duplicate(self):
        self.run_text(request_id="same")
        self.home.reset()
        result = self.run_text(request_id="same")
        self.assertFalse(self.home.writes)
        self.assertIn("重复", result.reply)
        self.assertEqual(self.inferences, 1)

    def test_disabled_learning_and_unsafe_utterances(self):
        self.assertFalse(learnable("密码 123456"))
        self.assertFalse(learnable("https://example.org"))
        self.assertNotEqual(phrase("关灯"), phrase("不要关灯"))
        self.assertNotEqual(phrase("调到23.5"), phrase("调到235"))
        with patch.object(engine, "learnable", return_value=False):
            self.assertFalse(self.run_text().learned)
        self.assertEqual(self.db.stats()["phrases"], 0)

    def test_cancellation_and_changed_scope(self):
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(Exception):
            self.run_text(cancel=cancel)
        self.assertFalse(self.home.writes)
        from dataclasses import replace
        self.cfg = replace(self.cfg, entities=("light.hall",))
        with self.assertRaises(engine.PlanError):
            self.run_text()
        self.assertFalse(self.home.writes)

    def test_failed_refresh_does_not_replace_data(self):
        self.run_text()
        before = self.db.stats()
        with patch.object(self.home, "catalog", return_value=[]):
            with self.assertRaises(ValueError):
                engine.sync(self.db, self.cfg, self.home)
        self.assertEqual(self.db.stats(), before)

    def test_forget_alias(self):
        self.run_text()
        self.assertEqual(self.db.forget(EXAMPLES[0]), 1)
        self.assertFalse(self.run_text().hit)
