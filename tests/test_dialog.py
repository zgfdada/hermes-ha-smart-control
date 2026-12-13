"""Isolated follow-up scenarios. No external HA, model or Hermes profile."""
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ha_smart import engine
from ha_smart.config import Config
from ha_smart.demo import FakeHome
from ha_smart.dialog import Dialog
from ha_smart.plan import PlanError
from ha_smart.store import Store


A, B, C, GROUP = "light.reading", "light.desk", "light.hall", "light.study"


def action(*ids, op="query", **kw):
    return dict(mode="query" if op == "query" else "control", remember=True,
                actions=[dict(op=op, ids=list(ids), **kw)])


def follow(mode, **kw):
    return dict(mode=mode, actions=[], remember=False, **kw)


def reference(ref, op="off", number=None):
    return follow("context", ref=ref, op=op, number=number)


class Fixture(FakeHome):
    def __init__(self):
        super().__init__()
        self.devices[GROUP] = dict(self.devices[A], entity_id=GROUP, members=[A, B], name="书房双灯")
        self.values[GROUP] = "on"
        self.members = [A, B]
        self.reads = 0

    def states(self, ids):
        self.reads += 1
        states = super().states(ids)
        if GROUP in ids:
            states[GROUP]["attributes"]["entity_id"] = list(self.members)
        return states


class DialogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Fixture()
        self.cfg = Config(url="http://localhost:8123", entities=tuple(self.home.devices),
                          senders=("test:demo",), dry_run=False)
        self.db = Store(Path(tmp.name) / "index.sqlite3")
        self.dialog = Dialog()
        self.calls = []

    def ask(self, sentence, answer, owner="demo", session="one", **kwargs):
        def infer(text, rows):
            self.calls.append(text)
            self.assertEqual(text, sentence)
            self.assertFalse(any("state" in row for row in rows))
            return deepcopy(answer)

        return engine.run(self.db, self.cfg, self.home, infer, sentence, owner,
                          dialog=self.dialog, session_key=session, **kwargs)

    def test_ephemeral_facts_and_acknowledgment(self):
        self.home.values[A] = "unavailable"
        self.assertFalse(self.ask("书房有几盏灯亮着", action(GROUP)).learned)
        self.home.values[A] = "off"
        report = self.ask("刚才哪一盏不可用", follow("members")).reply
        for word in ("2 盏", "阅读灯", "桌灯", "不可用", "当前", "关闭"):
            self.assertIn(word, report)
        self.assertEqual(self.ask("哦，想起来了", follow("ack", kind="noted")).reply, "明白了。")
        why = self.ask("什么原因", follow("explain")).reply
        self.assertIn("不可用", why)
        self.assertIn("无法判断", why)
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.home.reads, 3)
        self.assertFalse(self.home.writes)
        with self.db.open() as db:
            dump = "\n".join(db.iterdump())
            self.assertNotIn("unavailable", dump)
            self.assertNotIn("刚才哪一盏", dump)

    def test_owner_session_missing_and_revision_boundaries(self):
        self.ask("查阅读灯", action(A))
        for owner, session in (("else", "one"), ("demo", "two"), ("demo", "")):
            with self.assertRaises(PlanError):
                self.ask("把它关掉", reference("one"), owner, session)
        self.assertEqual(self.home.reads, 1)
        self.home.devices[A]["name"] = "新灯"
        engine.sync(self.db, self.cfg, self.home)
        with self.assertRaises(PlanError):
            self.ask("把它关掉", reference("one"))
        self.assertFalse(self.home.writes)

    def test_scoped_reports_and_changed_permissions(self):
        self.ask("查询桌灯", action(B))
        for owner, session in (("else", "one"), ("demo", "other")):
            with self.assertRaises(PlanError) as error:
                self.ask("刚才的是哪盏", follow("members"), owner, session)
            self.assertNotIn("桌灯", str(error.exception))
        self.assertIn("桌灯", self.ask("刚才的是哪盏", follow("members")).reply)
        self.cfg = replace(self.cfg, senders=("test:demo", "test:another"))
        with self.assertRaises(PlanError):
            self.ask("把它关了", reference("one"))
        self.assertFalse(self.home.writes)

    def test_same_size_group_substitution_cannot_rebind_previous_scope(self):
        self.ask("查书房双灯", action(GROUP))
        original = self.db.catalog

        def altered(scope):
            revision, rows = original(scope)
            next(r for r in rows if r["entity_id"] == GROUP)["members"] = [B, C]
            return revision, rows

        self.home.members = [B, C]
        with patch.object(self.db, "catalog", altered), self.assertRaises(PlanError):
            self.ask("把那两盏都打开", reference("all", "on", 2))
        self.assertFalse(self.home.writes)

    def test_multi_action_plan_never_anchors_a_reference(self):
        batch = action(A)
        batch["actions"].extend(action(C)["actions"])
        self.ask("查阅读灯再查壁灯", batch)
        with self.assertRaises(PlanError):
            self.ask("关掉刚才的灯", reference("all"))
        self.assertFalse(self.home.writes)

    def test_control_single_target_without_persisting_the_reference(self):
        self.ask("查询壁灯", action(C))
        self.assertTrue(self.ask("打开它", reference("one", "on", 1)).reply)
        self.assertEqual(self.home.writes, [("turn_on", [C])])
        self.assertEqual(self.db.stats()["phrases"], 1)

    def test_cached_anchor_context_is_never_learned(self):
        self.ask("查双灯", action(GROUP, number=2, background=[]))
        self.assertTrue(self.ask("查双灯", None).hit)
        result = self.ask("关掉刚才的两盏", reference("all", number=2))
        self.assertFalse(result.learned)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.home.writes), 1)
        self.assertEqual(set(self.home.writes[0][1]), {A, B})
        self.assertEqual(self.db.stats()["phrases"], 1)
        self.assertFalse(self.ask("另一个房间有壁灯，开书房双灯",
                                  action(GROUP, op="on", number=2, background=[C])).learned)
        self.assertEqual(self.db.stats()["phrases"], 1)

    def test_expiry_is_not_extended_by_ack_or_explanation(self):
        with patch("ha_smart.dialog.time.monotonic", return_value=100):
            self.ask("查询壁灯", action(C))
        with patch("ha_smart.dialog.time.monotonic", return_value=500):
            self.ask("谢谢", follow("ack", kind="thanks"))
        with patch("ha_smart.dialog.time.monotonic", return_value=701):
            self.assertIn("壁灯", self.ask("上次那盏灯", follow("members")).reply)
            with self.assertRaises(PlanError):
                self.ask("把它打开", reference("one", "on"))
            self.ask("查询壁灯", action(C))
        with patch("ha_smart.dialog.time.monotonic", return_value=7902):
            with self.assertRaises(PlanError):
                self.ask("上次那盏灯", follow("members"))
        self.assertFalse(self.home.writes)

    def test_failure_is_not_replayed(self):
        send = self.home.service

        def timed_out(*args):
            send(*args)
            raise TimeoutError()

        self.home.service = timed_out
        with self.assertRaises(PlanError):
            self.ask("关闭双灯", action(GROUP, op="off"))
        self.assertIn("未确认", self.ask("刚才成功了吗", follow("explain")).reply)
        with self.assertRaises(PlanError):
            self.ask("再关一次", reference("all"))
        self.assertEqual(len(self.home.writes), 1)
        self.assertEqual(self.db.stats()["phrases"], 0)

    def test_ambiguity_and_membership_changes(self):
        for answer in (reference("one"), reference("all", number=3), reference("failed")):
            self.ask("查询书房双灯", action(GROUP))
            with self.assertRaises(PlanError):
                self.ask("关掉它", answer)
        self.ask("查询书房双灯", action(GROUP))
        self.home.members.append(C)
        with self.assertRaises(PlanError):
            self.ask("关掉刚才的双灯", reference("all", number=2))
        self.assertFalse(self.home.writes)

    def test_rejected_offline_write_can_be_investigated(self):
        self.home.values[A] = "unknown"
        with self.assertRaises(PlanError):
            self.ask("关闭书房双灯", action(GROUP, op="off"))
        self.home.values[A] = "off"
        reply = self.ask("刚才有问题的是哪盏", follow("explain")).reply
        self.assertIn("未执行", reply)
        self.assertIn("状态未知", reply)
        current = self.ask("那盏恢复了吗", reference("failed", "query")).reply
        self.assertIn("阅读灯", current)
        self.assertNotIn("桌灯", current)
        self.assertFalse(self.home.writes)
        self.assertEqual(self.db.stats()["phrases"], 0)

    def test_follow_up_must_not_expand_a_narrowed_read_to_the_original_batch(self):
        self.home.values[A] = "unknown"
        self.home.values[B] = "unavailable"
        self.ask("查询书房双灯和玄关壁灯", action(GROUP, C))
        self.home.values.update({A: "off", B: "off"})
        reply = self.ask("只看刚才异常的两盏", reference("failed", "query", 2)).reply
        self.assertIn("阅读灯", reply)
        self.assertIn("桌灯", reply)
        self.assertNotIn("壁灯", reply)
        self.ask("知道了", follow("ack", kind="noted"))
        with self.assertRaises(PlanError):
            self.ask("把刚才查的都打开", reference("all", "on"))
        self.assertFalse(self.home.writes)

    def test_ambiguous_interruption_clears_previous_target(self):
        for response in (follow("native"), follow("clarify")):
            self.ask("查阅读灯", action(A))
            self.ask("另外那个呢", response)
            with self.assertRaises(PlanError):
                self.ask("把它关掉", reference("one"))
        self.assertFalse(self.home.writes)
