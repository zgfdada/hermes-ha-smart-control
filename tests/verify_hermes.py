"""Run with the target Hermes interpreter. No active profile, credentials, or live appliances."""
import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch


def smoke():
    repo = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="ha-smart-hermes-") as tmp:
        home = Path(tmp).resolve()
        os.environ["HERMES_HOME"] = str(home)
        os.environ.pop("HA_SMART_TOKEN", None)
        os.environ.pop("HA_SMART_API_KEY", None)
        plugin = home / "plugins" / "hermes-ha-smart-control"
        plugin.mkdir(parents=True)
        for file in ("__init__.py", "plugin.yaml"):
            shutil.copyfile(repo / file, plugin / file)
        shutil.copytree(repo / "ha_smart", plugin / "ha_smart", ignore=shutil.ignore_patterns("__pycache__"))
        from hermes_cli.plugins import PluginManager, VALID_HOOKS
        from hermes_cli.plugins_manifest import parse_manifest_file
        from gateway.run_inbound_consumer import POST_ADMISSION_HOOK
        from gateway.session_context import set_session_vars, clear_session_vars
        from gateway.run_inbound_transcription import transcript_note
        assert POST_ADMISSION_HOOK in VALID_HOOKS
        manifest = parse_manifest_file(plugin / "plugin.yaml", plugin, "user", "")
        manager = PluginManager(owner_home=home)
        manager._load_plugin(manifest)
        callback, = manager._hooks[POST_ADMISSION_HOOK]
        assert len(manager._hooks["pre_llm_call"]) == 1
        module = sys.modules[callback.__module__]
        assert module.root() == home / "ha-smart-control"
        sys.path.insert(0, str(repo))
        from ha_smart.demo import FakeHome, EXAMPLES, interpret
        cfg = module.root()
        cfg.mkdir(exist_ok=True)
        (cfg / "config.toml").write_text(
            'url="http://localhost:8123"\nsenders=["telegram:7"]\n'
            'dry_run=false\nvoice=true\nareas=["书房","玄关"]\n', encoding="utf-8")
        fake = FakeHome()
        calls = []

        def infer(text, rows):
            calls.append(1)
            return interpret(text, rows)

        async def message(mid, text="家居，" + EXAMPLES[0]):
            return await manager.ainvoke_hook(
                POST_ADMISSION_HOOK, session_key="test", platform="telegram",
                source={"chat_type": "dm", "chat_id": "7", "user_id": "7"},
                message_id=str(mid), text=text)

        with patch.object(module, "services", return_value=(fake, infer)):
            for mid in (1, 2):
                fake.reset()
                result, = asyncio.run(message(mid))
                assert result["action"] == "handled" and len(fake.writes) == 2, result
                print(mid, result["reply"])
            fake.reset()
            asyncio.run(message(3, text=""))
            tokens = set_session_vars(platform="telegram", chat_id="7", chat_type="dm",
                                      user_id="7", actor_id="7", message_id="3", session_key="test")
            try:
                note = transcript_note("家居，" + EXAMPLES[0] + "。", str(home / "mock.ogg"))
                answer, = manager.invoke_hook("pre_llm_call", user_message=note, platform="telegram",
                                              parent_session_id="", session_id="test", turn_id="test")
                assert answer["action"] == "block" and len(fake.writes) == 2, answer
            finally:
                clear_session_vars(tokens)
        assert len(calls) == 1
        print("Hermes hooks OK, text and transcript, 1 mock inference, 6 simulated writes")


if __name__ == "__main__":
    smoke()
