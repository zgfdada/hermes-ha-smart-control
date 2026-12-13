import asyncio
import inspect
import importlib.util
import tempfile
import threading
import unittest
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
            self.assertEqual(list(hooks), ["post_gateway_admission"])
            self.assertTrue(inspect.iscoroutinefunction(hooks["post_gateway_admission"]))
