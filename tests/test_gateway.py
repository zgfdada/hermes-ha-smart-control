import asyncio
import inspect
import importlib.util
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ha_smart import gateway
from ha_smart.config import Config, Timeouts, load
from ha_smart.demo import FakeHome, EXAMPLES, interpret
from ha_smart.ha import HomeAssistantError
from ha_smart.model import ModelError


class ServiceTests(unittest.TestCase):
    def test_profile_timeouts_reach_ha_and_model_transports(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "config.toml").write_text(
                'url="http://localhost:8123"\nmodel="example"\n'
                '[timeouts]\nha=2.25\nmodel=7.5\nconnect=1.25\n', encoding="utf-8")
            with patch.object(gateway, "secrets", return_value=("ha-example", "model-example")):
                ha, infer = gateway.services(directory, load(directory))
            with patch.object(ha._http, "open", side_effect=TimeoutError()) as send:
                with self.assertRaises(HomeAssistantError):
                    ha.service("light", "turn_on", ["light.test"], {})
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["timeout"], 2.25)
            with patch("ha_smart.model.build_opener") as build:
                send = build.return_value.open
                send.side_effect = TimeoutError()
                with self.assertRaises(ModelError):
                    infer("试灯", [{"entity_id": "light.test"}])
                send.assert_called_once()
                self.assertEqual(send.call_args.kwargs["timeout"], 7.5)
                self.assertEqual(send.call_args.args[0].connect_timeout, 1.25)


class GatewayTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.home = FakeHome()
        self.source = {"chat_id": "9", "user_id": "9", "chat_type": "dm"}
        self.cfg = Config(url="http://localhost:8123", senders=("telegram:9",),
                          entities=tuple(self.home.devices), dry_run=False)
        for key, value in (("root", self.directory), ("load", self.cfg),
                           ("services", (self.home, interpret))):
            patcher = patch.object(gateway, key, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def send(self, **kw):
        return gateway.consume(**dict({"platform": "telegram", "source": self.source,
                               "text": "家居，" + EXAMPLES[0], "message_id": "1"}, **kw))

    async def test_diagnosis_handoff_respects_prefix_and_never_switches_lights(self):
        def diagnose(text, rows, **kw):
            result = dict(mode="native", actions=[], remember=False)
            if kw.get("history") is not None:
                result["reference_turn"] = 0
            return result

        question = "有人但灯没亮，请查触发记录"
        with patch.object(gateway, "services", return_value=(self.home, diagnose)):
            response = await self.send(text="家居，" + question)
            self.assertIn("前缀", response["reply"])
            with patch.object(gateway, "load", return_value=replace(self.cfg, prefix="")):
                self.assertIsNone(await self.send(text=question, message_id="2"))
        self.assertFalse(self.home.writes)

    async def test_authorized_command_and_replay(self):
        first = await self.send()
        self.assertEqual(first["action"], "handled")
        self.assertEqual(len(self.home.writes), 2)
        self.assertIn("重复", (await self.send())["reply"])
        self.assertEqual(len(self.home.writes), 2)

    async def test_shorter_hermes_hook_never_leaves_a_late_write(self):
        manager = SimpleNamespace(_resolve_hook_callback_timeout=lambda: 0.5)
        with patch.dict(sys.modules, {"hermes_cli.plugins": manager}), \
                patch.object(gateway, "load", return_value=replace(self.cfg, voice=True)):
            self.assertIn("超时", (await self.send())["reply"])
            await self.send(text="", session_key="test", message_id="20")
            self.assertIn("超时", self.voice()["message"])
            self.assertFalse(self.home.writes)

    def test_limit_within_hermes_callback_and_allow_unbounded_host(self):
        for outer, expected in ((30, 20), (10, 9), (0, 20)):
            manager = SimpleNamespace(_resolve_hook_callback_timeout=lambda: outer)
            with patch.dict(sys.modules, {"hermes_cli.plugins": manager}):
                self.assertEqual(gateway.hook_budget(20), expected)

    async def test_other_chats_and_ordinary_messages(self):
        self.assertIsNone(await self.send(text="早上好"))
        self.assertIsNone(await self.send(text="/help"))
        for changes in ({"user_id": "11"}, {"chat_type": "group"}, {"user_id": ""}):
            await self.send(source={**self.source, **changes})
        self.assertFalse(self.home.writes)
        self.assertEqual(list(self.directory.iterdir()), [])

    async def test_claimed_exception_is_handled_and_sanitized(self):
        with patch.object(gateway, "services", side_effect=ValueError("private")):
            result = await self.send()
        self.assertEqual(result["action"], "handled")
        self.assertNotIn("private", result["reply"])
        self.assertFalse(self.home.writes)

    async def test_deadline_prevents_late_write(self):
        cfg = replace(self.cfg, timeouts=Timeouts(gateway=13))
        started = threading.Event()
        release = threading.Event()
        completed = asyncio.get_running_loop().create_future()
        wait_for = asyncio.wait_for

        def slow(text, catalog):
            started.set()
            if not release.wait(10):
                raise RuntimeError("test did not release inference")
            return interpret(text, catalog)

        async def expire_during_inference(work, timeout):
            self.assertTrue(await asyncio.to_thread(started.wait, 5))
            self.assertTrue(0 < timeout <= cfg.timeouts.gateway)
            return await wait_for(work, timeout=0)

        with patch.object(gateway, "load", return_value=cfg), \
                patch.object(gateway, "services", return_value=(self.home, slow)), \
                patch.object(gateway, "_observe", lambda task: completed.set_result(task.result())), \
                patch.object(asyncio, "wait_for", expire_during_inference):
            try:
                result = await self.send()
            finally:
                release.set()
            worker = await wait_for(completed, timeout=5)
            self.assertIn("超时", result["reply"])
            self.assertIn("中止", worker["reply"])
            self.assertFalse(self.home.writes)

    def test_plugin_registers_only_after_authentication(self):
        entry = Path(__file__).resolve().parents[1] / "__init__.py"
        spec = importlib.util.spec_from_file_location("isolated_hermes_plugin", entry)
        mod = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {spec.name: mod}), \
                patch.dict("os.environ", {"HERMES_HOME": str(self.directory)}):
            spec.loader.exec_module(mod)
            hooks = {}
            mod.register(type("Context", (), {"register_hook": hooks.__setitem__})())
            self.assertEqual(list(hooks), ["post_gateway_admission", "pre_llm_call"])
            self.assertTrue(inspect.iscoroutinefunction(hooks["post_gateway_admission"]))

    async def test_dialog_is_scoped_to_session(self):
        question = {"mode": "members", "actions": [], "remember": False}
        with patch.object(gateway, "services", return_value=(self.home, lambda *_: question)):
            result = await self.send(session_key="second", text="家居，哪盏？")
            self.assertIn("无法确定", result["reply"])
        await self.send(session_key="first", message_id="2", text="家居，" + EXAMPLES[2])
        with patch.object(gateway, "services", return_value=(self.home, lambda *_: question)):
            result = await self.send(session_key="first", message_id="3", text="家居，哪盏？")
            self.assertIn("壁灯", result["reply"])
            result = await self.send(session_key="second", message_id="4", text="家居，哪盏？")
            self.assertIn("无法确定", result["reply"])

    def voice(self, **kw):
        fields = dict(PLATFORM="telegram", ACTOR_ID="9", USER_ID="9", CHAT_ID="9",
                      CHAT_TYPE="dm", MESSAGE_ID="20", KEY="test")
        fields.update(kw)
        with patch.object(gateway, "_field", side_effect=lambda key: fields.get(key, "")):
            return gateway.transcript(platform="telegram",
                user_message=f'"家居，{EXAMPLES[0]}。"\n[User sent audio: /fake/voice.ogg]')

    async def test_voice_requires_matching_admission_and_one_shot(self):
        self.cfg = replace(self.cfg, voice=True)
        with patch.object(gateway, "load", return_value=self.cfg):
            self.assertIsNone(self.voice())
            self.assertIsNone(await self.send(text="", session_key="test", message_id="20"))
            for other in ({"ACTOR_ID": "8"}, {"CHAT_TYPE": "group"}, {"KEY": "other"},
                          {"CHAT_ID": "8"}, {"MESSAGE_ID": "22"}):
                self.assertIsNone(self.voice(**other))
            self.assertFalse(self.home.writes)
            self.assertEqual(self.voice()["action"], "block")
            self.assertEqual(len(self.home.writes), 2)
            again = self.voice()
            self.assertTrue(again is None or again["action"] == "block")
            self.assertEqual(len(self.home.writes), 2)
            self.assertNotIn("voice.ogg", (self.directory / "index.sqlite3").read_bytes().decode(
                "utf-8", "ignore"))

    async def test_voice_disabled_or_captioned_is_not_a_command(self):
        await self.send(text="", session_key="test", message_id="20")
        self.assertIsNone(self.voice())
        with patch.object(gateway, "load", return_value=replace(self.cfg, voice=True)):
            await self.send(text="一条说明", session_key="test", message_id="20")
            self.assertIsNone(self.voice())
        self.assertFalse(self.home.writes)

    async def test_voice_expiry_and_config_changes(self):
        cfg = replace(self.cfg, voice=True)
        with patch.object(gateway, "load", return_value=cfg):
            await self.send(text="", session_key="test", message_id="20")
            with patch.object(gateway.time, "monotonic", return_value=10**14):
                self.assertIsNone(self.voice())
            await self.send(text="", session_key="test", message_id="20")
        self.assertEqual(self.voice()["action"], "block")
        self.assertFalse(self.home.writes)

    async def test_preview_cannot_revive_old_reference(self):
        await self.send(session_key="test", text="家居，" + EXAMPLES[2])
        with patch.object(gateway, "load", return_value=replace(self.cfg, dry_run=True)):
            await self.send(session_key="test", text="家居，" + EXAMPLES[2], message_id="2")
        follow = {"mode": "context", "op": "on", "ref": "one", "number": None,
                  "actions": [], "remember": False}
        with patch.object(gateway, "services", return_value=(self.home, lambda *_: follow)):
            out = await self.send(session_key="test", message_id="3", text="家居，把它打开")
            self.assertIn("无法确定", out["reply"])
            self.assertFalse(self.home.writes)

    async def test_voice_deadline_cancels_worker(self):
        cfg = replace(self.cfg, voice=True, timeouts=Timeouts(gateway=14))
        started = threading.Event()
        release = threading.Event()
        completed = gateway.Future()
        result = completed.result

        def delayed(text, rows):
            started.set()
            if not release.wait(10):
                raise RuntimeError("test did not release inference")
            return interpret(text, rows)

        def expire_during_inference(timeout):
            # Windows runners may spend the entire short test budget opening SQLite.
            self.assertTrue(0 < timeout <= cfg.timeouts.gateway)
            self.assertTrue(started.wait(5))
            return result(timeout=0)

        with patch.object(gateway, "load", return_value=cfg), \
                patch.object(gateway, "services", return_value=(self.home, delayed)), \
                patch.object(gateway, "Future", return_value=completed), \
                patch.object(completed, "result", side_effect=expire_during_inference):
            await self.send(text="", session_key="test", message_id="20")
            try:
                reply = await asyncio.to_thread(self.voice)
            finally:
                release.set()
                worker = await asyncio.to_thread(result, timeout=5)
            self.assertIn("超时", reply["message"])
            self.assertIn("中止", worker["reply"])
            self.assertFalse(self.home.writes)

    async def test_transcript_rejects_mixed_input_and_child_tasks(self):
        with patch.object(gateway, "load", return_value=replace(self.cfg, voice=True)):
            await self.send(text="", session_key="test", message_id="20")
            note = f'"家居，{EXAMPLES[0]}"\n[User sent audio: /sample.ogg]'
            for text in (note + "\n\n附带说明", note + "\n\n" + note):
                self.assertIsNone(gateway.transcript(user_message=text, platform="telegram"))
            self.assertIsNone(gateway.transcript(user_message=note, platform="telegram",
                                                 parent_session_id="child"))
            self.assertFalse(self.home.writes)
            self.assertEqual(self.voice()["action"], "block")
