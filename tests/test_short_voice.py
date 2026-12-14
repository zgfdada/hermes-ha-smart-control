"""Exercise the gateway contract without a microphone, service account or audio uploads."""
import asyncio
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from ha_smart import short_voice
from ha_smart.config import ShortVoice

OK = {"success": True, "transcript": "家居，书房有哪些灯开着"}
LOST = {"success": False, "error": "Connection error: disconnected"}


class VoicePolicyTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        profile = patch.object(short_voice, "root", return_value=self.home)
        self.current = profile.start()
        self.addCleanup(profile.stop)
        self.config = {"provider": "openai", "openai": {"timeout": 60, "max_retries": 1,
                                                        "language": "zh"}}
        self.calls = []
        self.probes = []
        self.fallbacks = []
        self.results = [OK]

        def recognize(path, model, source):
            self.calls.append((path, dict(self.st._load_stt_config()["openai"])))
            return self.results.pop(0)

        def fallback(path):
            self.fallbacks.append(path)
            return {"success": True, "transcript": "local"}

        self.st = SimpleNamespace(_load_stt_config=lambda: self.config, transcribe_audio=recognize,
                                  transcribe_audio_local_fallback=fallback)
        self.inbound = SimpleNamespace(transcribe_one_clip=self.original)
        self.duration = "0:30"

    async def probe(self, path):
        self.probes.append(path)
        return self.duration

    async def original(self, path, transcribe_audio=None, transcribe_audio_local_fallback=None):
        fn = transcribe_audio or self.st.transcribe_audio
        local = transcribe_audio_local_fallback or self.st.transcribe_audio_local_fallback
        result = await asyncio.to_thread(fn, path, None, "gateway")
        if not result["success"]:
            result = await asyncio.to_thread(local, path)
        return result.get("transcript"), "note"

    def install(self, **kw):
        cfg = ShortVoice(**{"enabled": True, **kw})
        short_voice.attach(self.inbound, self.st, self.probe, cfg)
        return self.inbound.transcribe_one_clip

    async def test_dynamic_budget_includes_probe_and_retry(self):
        clip = self.install(dynamic=True)
        for duration, budget in [("00:35.30", 27.65), (180, 100), ("10:00", 310),
                                 (None, 25), (float("nan"), 25), (4, 12)]:
            with self.subTest(duration=duration):
                self.duration = duration
                self.results = [LOST, OK]
                clock = iter([0, 1, 1, 5, 5, 6])
                with patch.object(short_voice, "time", SimpleNamespace(monotonic=lambda: next(clock))):
                    self.assertEqual((await clip("voice"))[0], OK["transcript"])
                self.assertAlmostEqual(self.calls[-2][1]["timeout"], (budget - 1) * .62)
                self.assertAlmostEqual(self.calls[-1][1]["timeout"], (budget - 5) * .94)
                self.assertEqual(self.calls[-1][1]["max_retries"], 0)

    async def test_dynamic_slow_probe_uses_unknown_duration(self):
        clip = self.install(dynamic=True)
        within = short_voice._within

        async def slow_probe(coro, seconds):
            if seconds == 2:
                coro.close()
                raise TimeoutError
            self.assertTrue(23 < seconds <= 25)
            return await within(coro, seconds)

        with patch.object(short_voice, "_within", slow_probe):
            self.assertEqual((await clip("voice"))[0], OK["transcript"])
        self.assertEqual(len(self.calls), 1)

    async def test_boundary_and_explicit_callbacks(self):
        clip = self.install()
        self.results = [LOST, OK, OK]
        transcript, _ = await clip("small", self.st.transcribe_audio,
                                   self.st.transcribe_audio_local_fallback)
        self.assertEqual(transcript, OK["transcript"])
        self.assertEqual(len(self.calls), 2)
        for _, cfg in self.calls:
            self.assertEqual(cfg, {"timeout": 6, "max_retries": 0, "language": "zh"})
        self.duration = "00:00:31"
        await clip("long")
        self.assertEqual(self.calls[-1][1]["timeout"], 60)
        self.assertEqual(self.calls[-1][1]["max_retries"], 1)
        self.assertEqual(self.config["openai"]["timeout"], 60)
        self.assertFalse(self.fallbacks)

    async def test_retry_ceiling_and_no_local_audio(self):
        clip = self.install()
        for error, expected in (("Request timeout: slow", 2), ("Connection error", 2),
                                ("OpenAI STT error (HTTP 401): invalid", 1),
                                ("OpenAI STT error (HTTP 429): busy", 1),
                                ("Transcription failed: format", 1)):
            self.calls.clear()
            self.results = [{"success": False, "error": error}] * 3
            self.assertIsNone((await clip("voice"))[0])
            self.assertEqual(len(self.calls), expected)
        self.duration = "1:30"
        self.results = [LOST]
        self.assertIsNone((await clip("long"))[0])
        self.assertFalse(self.fallbacks)

    async def test_disabled_non_openai_and_other_profile_keep_original(self):
        self.assertEqual(self.install(enabled=False), self.original)
        clip = self.install()
        self.config["provider"] = "local"
        self.results = [LOST, LOST]
        self.assertEqual((await clip("native"))[0], "local")
        self.config["provider"] = "openai"
        self.current.return_value = self.home / "other"
        self.assertEqual((await clip("other"))[0], "local")
        self.assertFalse(self.probes)
        self.assertEqual(self.fallbacks, ["native", "other"])

    async def test_disabling_at_registration_removes_active_policy(self):
        path = self.home / "config.toml"
        with patch.dict(sys.modules, {"gateway.run_inbound_transcription": self.inbound}), \
                patch.object(short_voice, "_runtime", return_value=(self.inbound, self.st, self.probe)):
            for enabled in ("true", "false"):
                path.write_text('url="http://localhost:8123"\n[short_voice]\nenabled=' + enabled,
                                encoding="utf-8")
                short_voice.configure()
                self.results = [OK]
                await self.inbound.transcribe_one_clip("test")
        self.assertEqual([cfg["timeout"] for _, cfg in self.calls], [6, 60])

    async def test_repeated_registration_and_external_policy(self):
        clip = self.install()
        self.assertIs(clip, self.install())
        self.results = [LOST, LOST, OK]
        self.assertIsNone((await clip("voice"))[0])
        self.assertEqual(len(self.calls), 2)

    async def test_skip_external_policy_without_partial_changes(self):
        async def external(*args, **kwargs):
            return "external", "note"
        external._voice_short_policy = True
        self.inbound.transcribe_one_clip = external
        before = self.st._load_stt_config
        self.assertIs(self.install(), external)
        self.assertIs(self.st._load_stt_config, before)

    async def test_custom_values_and_remaining_budget(self):
        clip = self.install(total=2, attempt=5, min_remaining=2)
        self.results = [LOST, OK]
        self.assertIsNone((await clip("test"))[0])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(0 < self.calls[0][1]["timeout"] <= 2)
        self.assertIs(clip, self.install(attempt=2.5, retries=0))
        self.results = [LOST, OK]
        self.assertIsNone((await clip("test2"))[0])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[-1][1]["timeout"], 2.5)

    async def test_configured_pause_applies_only_to_an_actual_retry(self):
        clip = self.install(retry_delay=0.03)
        self.results = [LOST, OK]
        start = time.monotonic()
        self.assertEqual((await clip("pause"))[0], OK["transcript"])
        self.assertGreaterEqual(time.monotonic() - start, 0.029)

    async def test_no_retry_if_pause_would_consume_budget(self):
        self.results = [LOST, OK]
        clip = self.install(retry_delay=10, total=3)
        self.assertIsNone((await clip("budget"))[0])
        self.assertEqual(len(self.calls), 1)

    async def test_unknown_duration_small_ogg_only(self):
        clip = self.install()
        self.duration = None
        self.results = [OK, OK, OK]
        audio = self.home / "empty.ogg"
        audio.write_bytes(b"placeholder")
        await clip(str(audio))
        audio.write_bytes(b"x" * (192 * 1024 + 1))
        await clip(str(audio))
        await clip("unrecognized.wav")
        self.assertEqual([c["timeout"] for _, c in self.calls], [6, 60, 60])

    async def test_probe_counts_towards_deadline(self):
        async def slow(path):
            await asyncio.Event().wait()
        self.probe = slow
        clip = self.install(total=.03)
        result = await asyncio.wait_for(clip("voice"), 2)
        self.assertIsNone(result[0])
        self.assertFalse(self.calls)

    async def test_late_result_is_not_delivered_even_if_adapter_ignores_cancel(self):
        async def late(path, fn, fallback):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "late transcript", "note"
        self.inbound.transcribe_one_clip = late
        clip = self.install(total=.03)
        self.assertIsNone((await asyncio.wait_for(clip("voice"), 2))[0])

    async def test_cancellation_wins_even_with_a_coarse_clock(self):
        async def late(path, fn, fallback):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "late transcript", "note"

        self.inbound.transcribe_one_clip = late
        clip = self.install(total=.03)
        # The event loop may fire its timer before the policy's clock ticks.
        with patch.object(short_voice, "time", SimpleNamespace(monotonic=lambda: 7)):
            self.assertIsNone((await asyncio.wait_for(clip("voice"), 2))[0])

    async def test_expired_probe_cannot_start_a_long_transcription(self):
        async def late_probe(path):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "01:30"

        self.probe = late_probe
        clip = self.install(total=.03)
        self.assertIsNone((await asyncio.wait_for(clip("voice"), 2))[0])
        self.assertFalse(self.calls)

    async def test_numeric_probe_and_no_size_guess_for_custom_duration(self):
        clip = self.install(max_duration=2)
        self.duration = 1.5
        self.results = [OK, OK]
        await clip("voice")
        self.duration = None
        small = self.home / "note.ogg"
        small.write_bytes(b"placeholder")
        await clip(str(small))
        self.assertEqual([cfg["timeout"] for _, cfg in self.calls], [6, 60])

    async def test_cancellation_and_concurrent_long_clip(self):
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()
        seen = []

        def recognize(path, *args):
            seen.append(self.st._load_stt_config()["openai"]["timeout"])
            started.set()
            release.wait(5)
            finished.set()
            return LOST

        clip = self.install()
        pending = asyncio.create_task(clip("one", recognize))
        try:
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            self.duration = "1:00"
            await clip("two")
            self.assertEqual(self.calls[0][1]["timeout"], 60)
            self.assertEqual(self.st._load_stt_config()["openai"]["max_retries"], 1)
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
        finally:
            release.set()
            await asyncio.to_thread(finished.wait, 2)
        self.assertEqual(seen, [6])
        self.assertFalse(self.fallbacks)
