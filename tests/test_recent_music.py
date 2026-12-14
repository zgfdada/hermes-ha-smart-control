"""Use only synthetic rooms, model output and music endpoints."""
import io
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ha_smart import engine, gateway
from ha_smart.__main__ import doctor, main
from ha_smart.config import Config, Songloft, load
from ha_smart.demo import FakeHome
from ha_smart.dialog import Dialog
from ha_smart.history import History
from ha_smart.model import Model, ModelError
from ha_smart.plan import PlanError
from ha_smart.store import Store


SONG = Songloft(enabled=True, url="https://library.example.org", account_id="demo",
                device_id="demo-speaker")
LAMP = "light.reading"
QUERY = dict(mode="query", actions=[dict(op="query", ids=[LAMP])], remember=True)
THANKS = dict(mode="ack", kind="thanks", actions=[], remember=False)
FOLLOW = dict(mode="context", op="off", ref="one", number=1, actions=[], remember=False)
PLAY = dict(mode="music", action="play", title="清晨", artist="", actions=[], remember=False)


class RecentTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Store(self.folder / "db.sqlite3")
        self.home = FakeHome()
        self.cfg = Config(url="http://localhost:8123", entities=tuple(self.home.devices),
                          senders=("demo:user",), dry_run=False, context=True, songloft=SONG)
        self.history = History()
        self.dialog = Dialog()
        self.sent = []
        self.music = self.enterContext(patch("ha_smart.engine.run_song", return_value="匹配到清晨"))

    def test_unique_local_in_compound_and_single(self):
        song = dict(PLAY, mode="music_clarify", title="漠河舞厅")
        self.ask("播放墨河舞厅", dict(song))
        self.assertEqual(self.music.call_args.args[1]["title"], "墨河舞厅")
        lamp = dict(mode="control", actions=[dict(op="off", ids=["light.reading"])], remember=False)
        self.ask("关闭阅读灯然后播放墨河舞厅", dict(mode="combined", steps=[lamp, song],
                 actions=[], remember=False, dependencies=[[1, 2, "after"]]))
        self.assertEqual(self.music.call_count, 2)
        self.assertEqual(self.music.call_args.args[1]["title"], "墨河舞厅")

    def ask(self, text, answer, turn=0, owner="user", session="dm", **options):
        def infer(text, rows, **data):
            self.sent.append(data)
            return dict(answer, reference_turn=turn) if "history" in data else answer
        return engine.run(self.db, self.cfg, self.home, infer, text, owner, dialog=self.dialog,
                          history=self.history, session_key=session, **options)

    def test_two_intervening_turns_and_correct_reference(self):
        self.home.values[LAMP] = "on"
        self.ask("阅读灯开着吗", QUERY)
        self.ask("谢谢", THANKS)
        self.ask("多谢", THANKS)
        self.ask("关掉刚才那盏", FOLLOW, 3)
        pairs = self.sent[-1]["history"]
        self.assertEqual([(t["turn"], t["user"]) for t in pairs],
                         [(1, "多谢"), (2, "谢谢"), (3, "阅读灯开着吗")])
        self.assertIn("阅读灯", pairs[2]["assistant"])
        self.assertEqual(self.home.values[LAMP], "off")
        self.assertEqual(len(self.home.writes), 1)

    def test_history_does_not_extend_control_or_report_expiry(self):
        with patch("ha_smart.dialog.time.monotonic", return_value=0):
            self.ask("阅读灯状态", QUERY)
        with patch("ha_smart.dialog.time.monotonic", return_value=601), self.assertRaises(PlanError):
            self.ask("关了它", FOLLOW, 1)
        with patch("ha_smart.dialog.time.monotonic", return_value=7201), self.assertRaises(PlanError):
            self.ask("看看它", dict(FOLLOW, op="query"), 1)
        self.assertEqual(self.sent[-1]["history"][0]["user"], "阅读灯状态")
        self.assertFalse(self.home.writes)

    def test_learned_command_is_only_a_hint(self):
        self.assertTrue(self.ask("阅读灯状态", QUERY).learned)
        result = self.ask("阅读灯状态", dict(mode="clarify", actions=[], remember=False))
        self.assertFalse(result.hit)
        self.assertEqual(self.sent[-1]["learned"]["actions"], QUERY["actions"])
        self.assertIn("请说明", result.reply)
        self.assertFalse(self.ask("它呢", QUERY).learned)
        self.assertEqual(self.db.stats()["phrases"], 1)

    def test_no_session_or_other_owner_and_config_changes(self):
        self.ask("你好", THANKS)
        self.ask("谢谢", THANKS, session="other")
        self.assertEqual(self.sent[-1]["history"], [])
        self.ask("谢谢", THANKS, owner="other")
        self.assertEqual(self.sent[-1]["history"], [])
        self.cfg = replace(self.cfg, songloft=replace(SONG, device_id="new-device"))
        self.ask("谢谢", THANKS)
        self.assertEqual(self.sent[-1]["history"], [])
        self.ask("谢谢", THANKS, session="")
        self.assertNotIn("history", self.sent[-1])

    def test_music_clarification_keeps_artist_without_learning(self):
        prompt = self.ask("播放小林的那首", dict(PLAY, mode="music_clarify", title="", artist="小林"))
        self.assertIn("请补充", prompt.reply)
        self.music.assert_not_called()
        self.ask("清晨", PLAY, 1, request_id="sample")
        self.ask("清晨", PLAY, 1, request_id="sample")
        self.music.assert_called_once()
        self.assertEqual(self.music.call_args.args, (SONG, dict(PLAY, artist="小林")))
        self.assertEqual(self.db.stats()["phrases"], 0)
        self.assertFalse(self.home.writes)

    def test_correction_of_search_stays_read_only(self):
        self.ask("查一下清晨", dict(PLAY, action="search"))
        self.ask("小林的", dict(PLAY, title="", artist="小林"), 1)
        self.assertEqual(self.music.call_args.args[1], dict(PLAY, action="search", artist="小林"))

    def test_submitted_song_cannot_be_replayed_by_reference(self):
        def submit(*args, **kwargs):
            kwargs["on_submit"]()
            return "投放结果未确认"
        self.music.side_effect = submit
        self.ask("播放清晨", PLAY)
        with self.assertRaises(PlanError):
            self.ask("小林的", dict(PLAY, artist="小林"), 1)
        self.music.assert_called_once()

    def test_consumed_clarification_is_retired_but_other_turns_survive(self):
        def submit(*args, **kwargs):
            kwargs["on_submit"]()
            return "投放结果未确认"

        self.music.side_effect = submit
        self.ask("阅读灯开着吗", QUERY)
        self.ask("播放小林的那首", dict(PLAY, mode="music_clarify", title="", artist="小林"))
        self.ask("清晨", PLAY, 1)
        with self.assertRaises(PlanError):
            self.ask("清晨", PLAY, 2)
        self.music.assert_called_once()
        self.assertIn("阅读灯", self.ask("那盏灯呢", dict(FOLLOW, op="query"), 3).reply)
        self.assertEqual(self.sent[-1]["history"][1]["user"], "播放小林的那首")

    def test_wrong_kind_bad_reference_or_unspoken_song_rejected(self):
        self.ask("谢谢", THANKS)
        for answer, ref in [(PLAY, 1), (FOLLOW, 1), (PLAY, 3), (PLAY, True), (PLAY, 0),
                            (dict(PLAY, title="海边", url="untrusted"), 0), (QUERY, 1)]:
            with self.subTest(answer=answer, ref=ref), self.assertRaises(PlanError):
                self.ask("播放海边", answer, ref)
        self.cfg = replace(self.cfg, songloft=Songloft())
        with self.assertRaises(PlanError):
            self.ask("播放清晨", PLAY)
        self.music.assert_not_called()
        self.assertFalse(self.home.writes)

    def test_cancel_or_changed_config_blocks_music(self):
        event = threading.Event()
        event.set()
        with self.assertRaises(PlanError):
            self.ask("播放清晨", PLAY, cancel=event)
        def changed():
            raise PlanError("更新")
        with self.assertRaises(PlanError):
            self.ask("播放清晨", PLAY, check_config=changed)
        self.music.assert_not_called()

    def test_voice_preset_and_config_checks(self):
        with patch("ha_smart.__main__.root", return_value=self.folder), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["init", "--openai-voice"]), 0)
        cfg = load(self.folder)
        self.assertTrue(cfg.voice and cfg.short_voice.enabled)
        self.assertTrue(cfg.context)
        self.assertFalse(cfg.media.enabled or cfg.songloft.enabled)
        path = self.folder / "config.toml"
        for extra in ['context = "true"', "[songloft]\nenabled=true",
                      '[songloft]\nurl="https://u@library.example.org"',
                      '[songloft]\nmedia_hosts=["*.example.org"]', '[songloft]\ntoken="bad"',
                      '[songloft]\ntimeout=nan']:
            path.write_text('url="http://localhost"\n' + extra, encoding="utf-8")
            with self.assertRaises(ValueError):
                load(self.folder)

    def test_independent_explicit_commands_still_learn_in_context(self):
        self.ask("谢谢", THANKS)
        self.assertTrue(self.ask("阅读灯开着吗", QUERY).learned)
        self.assertFalse(self.ask("阅读灯开着吗", QUERY).hit)
        self.assertEqual(self.sent[-1]["learned"], dict(actions=QUERY["actions"]))
        self.assertEqual(len(self.sent), 3)

    def test_doctor_checks_separate_token_and_allowed_hosts(self):
        with patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": ""}), redirect_stdout(io.StringIO()) as out:
            self.assertEqual(doctor(self.folder, replace(self.cfg, songloft=replace(SONG, online=True))), 1)
        self.assertIn("Songloft 令牌 待配置", out.getvalue())
        self.assertIn("在线音频域名 待配置", out.getvalue())


class GatewayRoundTrip(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_private_search_then_artist_in_preview(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = Config(url="http://localhost", model="fixture", senders=("demo:user",),
                     context=True, songloft=SONG)
        for field, value in (("root", directory), ("load", cfg), ("secrets", ("fixture", "key")),
                             ("HomeAssistant", FakeHome())):
            self.enterContext(patch.object(gateway, field, return_value=value))
        self.enterContext(patch.object(gateway, "_history", History()))
        opener = self.enterContext(patch("ha_smart.model.build_opener"))
        player = self.enterContext(patch("ha_smart.engine.run_song", return_value="匹配到清晨"))
        for mid, text, fields in [
                ("a", "查找清晨", dict(PLAY, action="search", reference_turn=0)),
                ("b", "小林唱的", dict(PLAY, title="", artist="小林", reference_turn=1))]:
            message = dict(type="message", role="assistant", content=[
                dict(type="output_text", text=json.dumps(fields))])
            opener.return_value.open.return_value = io.BytesIO(
                json.dumps(dict(status="completed", output=[message])).encode())
            reply = await gateway.consume(platform="demo", session_key="test-thread", message_id=mid,
                                          source=dict(user_id="user", chat_id="user", chat_type="dm"),
                                          text="家居，" + text)
            self.assertEqual(reply["reply"], "匹配到清晨")
        payload = json.loads(opener.return_value.open.call_args.args[0].data)
        self.assertEqual(json.loads(payload["input"])["history"],
                         [dict(turn=1, user="查找清晨", assistant="匹配到清晨")])
        self.assertEqual(player.call_args.args[1], dict(PLAY, action="search", artist="小林"))
        self.assertTrue(player.call_args.kwargs["dry_run"])


class ProtocolTests(unittest.TestCase):
    @patch("ha_smart.model.build_opener")
    def test_anonymous_codes_and_strict_references(self, opener):
        model = Model("https://model.example.org/v1", "fixture", "fixture")
        rows = [dict(entity_id=LAMP, name="阅读灯")]
        history = [dict(turn=1, user="阅读灯状态", assistant="灯亮着")]
        send = opener.return_value.open
        def respond(fields, **options):
            message = dict(type="message", role="assistant", content=[
                dict(type="output_text", text=json.dumps(fields))])
            send.return_value = io.BytesIO(json.dumps(dict(status="completed", output=[message])).encode())
            return model("播放清晨", rows, **options)
        good = dict(PLAY, reference_turn=0)
        self.assertEqual(respond(good, history=history, learned=QUERY, music=True), good)
        request = json.loads(send.call_args.args[0].data)
        data = json.loads(request["input"])
        self.assertEqual(data["history"], history)
        self.assertEqual(data["learned"], [{"op": "query", "ids": ["e1"]}])
        self.assertNotIn(LAMP, request["input"])
        self.assertFalse(request["store"])
        for fields in (PLAY, dict(good, reference_turn=True), dict(good, reference_turn=2),
                       dict(good, device_id="untrusted"), dict(good, remember=True),
                       dict(FOLLOW, reference_turn=0)):
            with self.assertRaises(ModelError):
                respond(fields, music=True, history=history)
        with self.assertRaises(ModelError):
            respond(PLAY)
