"""End-to-end routing with isolated storage, simulated model and players."""
import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ha_smart import engine, gateway
from ha_smart.config import Config, Media, Songloft, load
from ha_smart.demo import FakeHome
from ha_smart.history import History
from ha_smart.media import PlayerSessions
from ha_smart.model import Model, ModelError
from ha_smart.plan import PlanError
from ha_smart.store import Store


TV = "media_player.demo_screen"
BOX = "media_player.demo_box"
NAMES = {TV: ("书房电视", "电视"), BOX: ("书房音箱", "音箱")}


def command(action, value=None, target="", ref=0):
    return dict(mode="music_control", action=action, value=value, target=target,
                actions=[], remember=False, reference_turn=ref)


class Players(FakeHome):
    def __init__(self):
        super().__init__()
        self.active = {TV: "paused", BOX: "playing"}
        self.groups = {}
        self.reads = []

    def player_state(self, eid):
        self.reads.append(eid)
        return dict(entity_id=eid, state=self.active[eid], attributes=dict(
            supported_features=0xfffff, volume_level=.15, is_volume_muted=False,
            group_members=self.groups.get(eid, []), media_title="清晨"))

    def player_service(self, eid, service, data):
        self.writes.append((eid, service, data))


class TestPlayers(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = Store(self.root / "isolated.db")
        self.home = Players()
        self.cfg = Config(url="http://localhost", senders=("demo:test",), areas=("书房",),
                          context=True, media=Media(enabled=True, players=NAMES), dry_run=False)
        self.book = PlayerSessions()
        self.history = History()
        self.inputs = []

    def ask(self, text, answer, owner="u", session="one", **kw):
        def infer(text, rows, **data):
            self.inputs.append(data)
            return answer
        return engine.run(self.db, self.cfg, self.home, infer, text, owner, session_key=session,
                          history=self.history, players=self.book, **kw)

    def mixed(self, links, op="stop"):
        from ha_smart.model import _validate_result
        audio = command(op)
        del audio["reference_turn"]
        action = dict(op="off", ids=["e1"], number=None, background=[])
        steps = [dict(mode="control", actions=[action], remember=False), audio]
        obj = dict(mode="combined", actions=[], remember=False, reference_turn=0,
                   steps=steps, dependencies=links)
        return _validate_result(obj, {"e1": "light.reading"}, 0, False, ["电视", "音箱"])

    def test_combined_parallel(self):
        from threading import Barrier
        barrier = Barrier(2)
        def together(method):
            def call(*args):
                barrier.wait(timeout=3)
                method(*args)
            return call
        self.home.service = together(self.home.service)
        self.home.player_service = together(self.home.player_service)
        self.ask("关闭阅读灯和音乐", self.mixed([]))
        self.assertEqual(len(self.home.writes), 2)
        self.assertEqual(len(self.inputs), 1)
        self.assertEqual(self.db.stats()["phrases"], 0)

    def test_combined_offline(self):
        self.home.values["light.reading"] = "unavailable"
        self.ask("关闭阅读灯和音乐", self.mixed([]))
        self.assertEqual(self.home.writes, [(BOX, "media_stop", {})])
        self.home.writes.clear()
        result = self.ask("阅读灯关好才停音乐", self.mixed([[1, 2, "success"]]))
        self.assertIn("已中断", result.reply)
        self.assertFalse(self.home.writes)

    def test_compound_validation(self):
        with self.assertRaises(ValueError):
            self.mixed([[2, 1, "after"]])
        with self.assertRaises(ValueError):
            self.mixed([], "invalid")
        self.cfg = replace(self.cfg, dry_run=True)
        self.ask("关闭阅读灯和音乐", self.mixed([]))
        self.assertFalse(self.home.writes)

    def test_select_live_and_explicit_targets_and_no_learning(self):
        self.ask("暂停", command("pause"))
        self.ask("继续播放书房电视", command("resume", target="电视"))
        self.assertEqual(self.home.writes, [(BOX, "media_pause", {}), (TV, "media_play", {})])
        self.assertEqual(len(self.inputs), 2)
        self.assertEqual(self.db.stats()["phrases"], 0)

    def test_explicit_alias_cannot_be_ignored_or_swapped(self):
        self.ask("继续播放电视", command("resume"))
        self.assertEqual(self.home.writes, [(TV, "media_play", {})])
        self.assertEqual(self.home.reads, [TV])
        with self.assertRaises(PlanError):
            self.ask("暂停音箱", command("pause", target="电视", ref=1))
        self.assertEqual(len(self.home.writes), 1)

    def test_dont_choose_an_unrelated_device_when_two_names_mentioned(self):
        with self.assertRaises(PlanError):
            self.ask("先暂停音箱再暂停电视", command("pause", target="音箱"))
        self.assertFalse(self.home.writes)

    def test_no_large_volume_step_without_explicit_amount(self):
        for text, value in [("音箱大声一点", 80), ("音箱调高百分之五", 50)]:
            with self.assertRaises(PlanError):
                self.ask(text, command("volume_up", value, "音箱"))
        self.assertFalse(self.home.writes)

    def test_select_player_after_missing_name_for_volume(self):
        self.home.active[TV] = "playing"
        result = self.ask("音量调到百分之五", command("volume_set", 5))
        self.assertIn("哪", result.reply)
        self.ask("电视", command("volume_set", 5, "电视", 1))
        self.assertEqual(self.home.writes, [(TV, "volume_set", {"volume_level": .05})])

    def test_volume_does_not_confuse_context_of_another_topic(self):
        self.ask("电视在放什么", command("current", target="电视"))
        self.ask("百分之五", command("volume_set", 5, ref=1))
        self.assertFalse(self.home.writes)

    def test_device_choice_cannot_replay_a_superseded_volume(self):
        self.home.active[TV] = "playing"
        self.ask("把音量调到50%", command("volume_set", 50))
        self.ask("电视，改成百分之五", command("volume_set", 50, "电视", 1))
        self.assertFalse(self.home.writes)

    def test_device_choice_can_include_a_corrected_volume(self):
        self.home.active[TV] = "playing"
        self.ask("把音量调到50%", command("volume_set", 50))
        self.ask("电视，改成百分之五", command("volume_set", 5, "电视", 1))
        self.assertEqual(self.home.writes, [(TV, "volume_set", {"volume_level": .05})])

    def test_missing_volume_never_means_zero(self):
        self.ask("把音量调到", command("volume_set", 0))
        self.assertFalse(self.home.writes)

    def test_denial_after_level_is_not_a_request_for_that_level(self):
        phrase = "电视音量调到百分之五，不是百分之九十"
        self.ask(phrase, command("volume_set", 90, "电视"))
        self.assertFalse(self.home.writes)
        self.ask(phrase, command("volume_set", 5, "电视"))
        self.assertEqual(self.home.writes, [(TV, "volume_set", {"volume_level": .05})])

    def test_invalid_or_questioned_volume_is_never_executed(self):
        for phrase in ("负百分之九十", "百分之一点九十", "百分之五还是百分之九十"):
            self.ask("把音量调到" + phrase, command("volume_set", 90))
        self.assertFalse(self.home.writes)

    def test_never_resume_idle_ha_player(self):
        self.home.active[TV] = "idle"
        self.ask("继续播放电视", command("resume", target="电视"))
        self.assertFalse(self.home.writes)

    def test_live_linked_speaker_group_is_blocked(self):
        self.cfg = replace(self.cfg, songloft=Songloft(enabled=True),
                           media=replace(self.cfg.media, speaker_entity=BOX))
        self.home.groups[BOX] = [BOX, TV]
        with patch("ha_smart.media.speaker_state", return_value={"state":"playing","attributes":{}}), \
                patch("ha_smart.media.control_speaker") as write, self.assertRaises(PlanError):
            self.ask("暂停音箱", command("pause", target="音箱"))
        write.assert_not_called()
        self.assertFalse(self.home.writes)

    def test_voice_gateway_and_text_correction_share_one_classifier_each(self):
        cfg = replace(self.cfg, voice=True, model="test")
        for field, value in (("root", self.root), ("load", cfg), ("secrets", ("fixture", "key")),
                             ("HomeAssistant", self.home)):
            self.enterContext(patch.object(gateway, field, return_value=value))
        sender = self.enterContext(patch("ha_smart.model.build_opener")).return_value.open
        def simulated(response):
            msg = dict(type="message", role="assistant", content=[
                dict(type="output_text", text=json.dumps(response))])
            return io.BytesIO(json.dumps(dict(status="completed", output=[msg])).encode())
        sender.side_effect = [simulated(command("volume_set", 50, "电视")),
                              simulated(command("volume_set", 5, ref=1))]
        fields = dict(PLATFORM="demo", ACTOR_ID="test", USER_ID="test", CHAT_ID="test",
                      CHAT_TYPE="dm", MESSAGE_ID="20", KEY="dm")
        self.enterContext(patch.object(gateway, "_field", side_effect=lambda key: fields.get(key, "")))
        import asyncio
        def direct(mid, text):
            return asyncio.run(gateway.consume(platform="demo", session_key="dm", message_id=mid,
                source=dict(user_id="test", chat_id="test", chat_type="dm"), text=text))
        self.assertIsNone(direct("20", ""))
        result = gateway.transcript(platform="demo",
                    user_message='"家居，把电视音量调到50%。"\n[User sent audio: /example/demo.ogg]')
        self.assertIn("5% 还是 50%", result["message"])
        self.assertFalse(self.home.writes)
        direct("21", "家居，不是50%，是百分之五")
        self.assertEqual(self.home.writes, [(TV, "volume_set", {"volume_level": .05})])
        self.assertEqual(sender.call_count, 2)
        request = json.loads(sender.call_args.args[0].data)
        payload = json.loads(request["input"])
        self.assertIn("电视", payload["players"])
        self.assertNotIn(TV, request["input"])
        self.assertNotIn("demo.ogg", request["input"])
        self.assertEqual(len(payload["history"]), 1)

    def test_ask_for_device_even_if_model_guesses_on_choice(self):
        self.home.active[TV] = "playing"
        self.ask("下一首", command("next"))
        with self.assertRaises(PlanError):
            self.ask("好的", command("next", target="电视", ref=1))
        self.assertFalse(self.home.writes)

    def test_ambiguity_and_target_followup(self):
        self.home.active[TV] = "playing"
        result = self.ask("下一首", command("next"))
        self.assertIn("哪", result.reply)
        self.assertFalse(self.home.writes)
        self.ask("电视", command("next", target="电视", ref=1))
        self.assertEqual(self.home.writes, [(TV, "media_next_track", {})])
        with self.assertRaises(PlanError):
            self.ask("电视", command("next", target="电视", ref=2))
        self.assertEqual(len(self.home.writes), 1)

    def test_deciding_after_a_pause_in_conversation_preserves_target_choice(self):
        self.home.active[TV] = "playing"
        self.ask("下一首", command("next"))
        self.ask("谢谢", dict(mode="ack", kind="thanks", reference_turn=0, remember=False, actions=[]))
        self.ask("电视", command("next", target="电视", ref=2))
        self.assertEqual(self.home.writes, [(TV, "media_next_track", {})])

    def test_percent_for_named_speaker(self):
        self.ask("把音箱调到5%", command("volume_set", 5, "音箱"))
        self.assertEqual(self.home.writes, [(BOX, "volume_set", {"volume_level": .05})])

    def test_isolate_owner_and_topic(self):
        self.home.active[TV] = "playing"
        self.ask("书房电视正在播放什么", command("current", target="书房电视"))
        self.ask("下一首", command("next"), session="two")
        self.ask("下一首", command("next"), owner="other")
        self.assertFalse(self.home.writes)
        self.ask("下一首", command("next", ref=1))
        self.assertEqual(self.home.writes, [(TV, "media_next_track", {})])

    def test_recent_target_does_not_override_an_explicit_offline_device(self):
        self.ask("音箱状态", command("status", target="音箱"))
        self.home.active[TV] = "unavailable"
        self.assertIn("不可用", self.ask("暂停电视", command("pause", target="电视")).reply)
        self.assertFalse(self.home.writes)

    def test_volume_missing_then_correction_across_three_turns(self):
        reply = self.ask("把电视音量调到", command("volume_missing", target="电视"))
        self.assertIn("百分", reply.reply)
        self.ask("百分之五十", command("volume_set", 50, ref=1))
        for text in ("谢谢", "好的"):
            self.ask(text, dict(mode="ack", kind="thanks", reference_turn=0, remember=False, actions=[]))
        self.ask("不是50%，是百分之五", command("volume_set", 5, ref=3))
        self.assertEqual(self.home.writes, [(TV, "volume_set", {"volume_level": .5}),
                                            (TV, "volume_set", {"volume_level": .05})])

    def test_mistaken_fifty_and_voice_confirmation(self):
        self.ask("音箱音量百分之五", command("volume_set", 50, "音箱"), voice=True)
        out = self.ask("音箱音量50%", command("volume_set", 50, "音箱"), voice=True)
        self.assertIn("5%", out.reply)
        self.assertFalse(self.home.writes)
        self.ask("确认百分之五十", command("volume_set", 50, ref=1), voice=True)
        self.assertEqual(self.home.writes, [(BOX, "volume_set", {"volume_level": .5})])

    def test_unknown_wrong_or_imagined_target_and_values(self):
        for item in (command("volume_set", True), command("volume_set", 101),
                     command("pause", target="厨房"), command("pause", target="电视"),
                     command("pause", target=TV), command("off"), command("pause", ref=1),
                     dict(command("next"), service="custom")):
            with self.subTest(item=item), self.assertRaises(PlanError):
                self.ask("暂停", item)
        self.assertFalse(self.home.writes)

    def test_preview_cancel_and_dedup(self):
        self.cfg = replace(self.cfg, dry_run=True)
        self.assertIn("预演", self.ask("暂停", command("pause")).reply)
        self.cfg = replace(self.cfg, dry_run=False)
        def reject():
            raise PlanError("已撤销")
        with self.assertRaises(PlanError):
            self.ask("暂停", command("pause"), check_config=reject)
        self.assertFalse(self.home.writes)
        for _ in range(2):
            self.ask("暂停", command("pause"), request_id="m1")
        self.assertEqual(len(self.home.writes), 1)

    def test_linked_speaker_is_not_counted_twice_and_mute_uses_ha(self):
        self.cfg = replace(self.cfg, songloft=Songloft(enabled=True),
                           media=replace(self.cfg.media, speaker_entity=BOX))
        with patch("ha_smart.media.speaker_state", return_value={"state":"playing","attributes":{}}), \
                patch("ha_smart.media.control_speaker", return_value="已提交") as write:
            self.ask("暂停", command("pause"))
            self.ask("音箱静音", command("mute", target="音箱"))
        write.assert_called_once()
        self.assertEqual(self.home.writes, [(BOX, "volume_mute", {"is_volume_muted":True})])

    def test_song_selection_marks_the_correct_speaker(self):
        self.cfg = replace(self.cfg, songloft=Songloft(enabled=True),
                           media=replace(self.cfg.media, speaker_entity=BOX))
        self.home.active[TV] = "playing"
        payload = dict(direct=False, artist="小林", song_id=12)
        def submit(*a, **kw):
            kw["on_submit"]()
            kw["on_play"](payload)
            return "已提交播放"
        with patch("ha_smart.engine.run_song", side_effect=submit), \
                patch("ha_smart.media.speaker_state", return_value={"state":"playing","attributes":{}}), \
                patch("ha_smart.media.control_speaker", return_value="下一首") as write:
            self.ask("播放小林的歌", dict(mode="music", action="play", title="", artist="小林",
                                        actions=[], remember=False, reference_turn=0))
            self.ask("下一首", command("next", ref=1))
        self.assertEqual(write.call_args.kwargs["playback"], payload)
        self.assertFalse(self.home.writes)

    def test_existing_config_and_strict_player_scope(self):
        cfg = self.root / "config.toml"
        base = 'url="http://localhost"\n'
        cfg.write_text(base, encoding="utf-8")
        self.assertFalse(load(self.root).context)
        cfg.write_text(base + '[media]\nenabled=true\n[media.players]\n"media_player.demo"=["电视"]',
                       encoding="utf-8")
        self.assertTrue(load(self.root).media.enabled)
        for bad in ['"media_player.*"=["电视"]', '"switch.demo"=["电视"]', '"media_player.a"=[]',
                    '"media_player.a"=["https://bad.example"]']:
            cfg.write_text(base + '[media]\nenabled=true\n[media.players]\n'+bad, encoding="utf-8")
            with self.assertRaises(ValueError):
                load(self.root)

    def test_protocol_keeps_ids_out_and_rejects_unknown_fields(self):
        model = Model("https://provider.example", "fixture", "model")
        with patch("ha_smart.model.build_opener") as build:
            send = build.return_value.open
            def invoke(fields, names):
                msg = dict(type="message", role="assistant", content=[
                    dict(type="output_text", text=json.dumps(fields))])
                send.return_value = io.BytesIO(json.dumps(dict(status="completed", output=[msg])).encode())
                return model("暂停", [], history=[], players=names)
            self.assertEqual(invoke(command("pause"), ["电视"]), command("pause"))
            self.assertNotIn(TV, send.call_args.args[0].data.decode())
            for fields, names in [(command("pause"), []), (command("pause", target=TV), ["电视"]),
                                  (command("volume_set", -1), ["电视"]),
                                  (dict(command("pause"), url="https://bad.example"), ["电视"])]:
                with self.assertRaises(ModelError):
                    invoke(fields, names)
