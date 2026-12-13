import asyncio
import inspect
import importlib.util
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from ha_smart import gateway
from ha_smart.config import Config
from ha_smart.demo import FakeHome, EXAMPLES, interpret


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

    async def test_authorized_command_and_replay(self):
        first = await self.send()
        self.assertEqual(first["action"], "handled")
        self.assertEqual(len(self.home.writes), 2)
        self.assertIn("重复", (await self.send())["reply"])
        self.assertEqual(len(self.home.writes), 2)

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
        flag = threading.Event()
        done = threading.Event()

        def slow(text, catalog):
            flag.wait(2)
            done.set()
            return interpret(text, catalog)

        with patch.object(gateway, "services", return_value=(self.home, slow)), \
             patch.object(gateway, "BUDGET", 0.08):
            result = await self.send()
            flag.set()
            await asyncio.to_thread(done.wait, 2)
            self.assertEqual(result["action"], "handled")
            self.assertFalse(self.home.writes)

    def test_plugin_registers_only_after_authentication(self):
        entry = Path(__file__).resolve().parents[1] / "__init__.py"
        spec = importlib.util.spec_from_file_location("isolated_hermes_plugin", entry)
        mod = importlib.util.module_from_spec(spec)
        import sys
        with patch.dict(sys.modules, {spec.name: mod}):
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
            self.assertEqual(timeout, gateway.BUDGET)
            self.assertTrue(started.wait(5))
            return result(timeout=0)

        with patch.object(gateway, "load", return_value=replace(self.cfg, voice=True)), \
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
