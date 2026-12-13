import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ha_smart import __main__ as cli
from ha_smart.config import load


class CLITest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "ha-smart-control"
        root = patch.object(cli, "root", return_value=self.directory)
        root.start()
        self.addCleanup(root.stop)

    def invoke(self, *args):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = cli.main(list(args))
        return code, buf.getvalue()

    def test_demo_never_touches_home(self):
        code, output = self.invoke("demo")
        self.assertEqual(code, 0)
        self.assertIn("模拟解析 0 次", output)
        self.assertFalse(self.directory.exists())

    def test_init_preserves_changes(self):
        self.assertEqual(self.invoke("init")[0], 0)
        self.assertTrue(load(self.directory).dry_run)
        cfg = self.directory / "config.toml"
        cfg.write_bytes(cfg.read_bytes() + b"\n# original")
        self.invoke("init")
        self.assertTrue(cfg.read_bytes().endswith(b"original"))
        if os.name == "posix":
            self.assertEqual(cfg.stat().st_mode & 0o077, 0)

    def test_preview_remains_read_only_even_when_enabled(self):
        from ha_smart.demo import FakeHome, EXAMPLES, interpret
        self.invoke("init")
        cfg = self.directory / "config.toml"
        cfg.write_text('url="http://localhost:8123"\nsenders=["telegram:7"]\n'
                       'dry_run=false\nareas=["书房","玄关"]\n', encoding="utf-8")
        home = FakeHome()
        with patch.object(cli, "services", return_value=(home, interpret)):
            code, out = self.invoke("preview", EXAMPLES[0])
            self.assertEqual(code, 0, out)
            self.assertFalse(home.writes)
            self.assertIn("模拟执行", out)
            self.assertIn('"phrases": 0', self.invoke("status")[1])

    def test_skill_install_never_overwrites_edited_copy(self):
        self.assertEqual(self.invoke("install-skill")[0], 0)
        path = (self.directory.parent / "skills" / "home-automation" /
                "hermes-ha-smart-control" / "SKILL.md")
        self.assertIn("name: hermes-ha-smart-control", path.read_text(encoding="utf-8"))
        path.write_text("custom", encoding="utf-8")
        self.assertEqual(self.invoke("install-skill")[0], 1)
        self.assertEqual(path.read_text(encoding="utf-8"), "custom")

    def test_local_checks_point_to_official_runtime_check(self):
        self.invoke("init")
        code, msg = self.invoke("doctor")
        self.assertIn("hermes plugins doctor .", msg)
        self.assertNotEqual(code, 0)

    def test_secret_values_never_in_output(self):
        self.invoke("init")
        with patch.dict(os.environ, {"HA_SMART_TOKEN": "fake-secret-for-test"}):
            code, msg = self.invoke("doctor")
        self.assertNotEqual(code, 0)
        self.assertNotIn("fake-secret-for-test", msg)
