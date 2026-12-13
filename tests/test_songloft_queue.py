"""Queue adapter contract, using a synthetic in-memory Songloft server."""
import json
import os
import unittest
from dataclasses import replace
from unittest.mock import patch

from ha_smart import songloft
from ha_smart.config import Songloft
from ha_smart.plan import PlanError
from ha_smart.songloft_queue import QueuePort


A = dict(title="清晨", artist="小林")
B = dict(title="晚霞", artist="小林")
LOCAL = dict(A, type="local", id=11, duration=125, format="mp3")
REMOTE = dict(B, type="remote", id=12, duration=150, url="/api/v1/songs/12/play")
ARTIST = dict(action="artist", artist="小林", title="", tracks=[])
LINK = "https://music.example.org/stream?id=sensitive"
SRC = dict(platform="kw", songInfo=dict(name=B["title"], singer=B["artist"], duration=150))


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.cfg = Songloft(enabled=True, url="https://library.invalid", account_id="demo",
                            device_id="speaker", media_hosts=("music.example.org",), online=True)
        self.calls, self.writes, self.events = [], [], []
        self.rows = [LOCAL]
        self.device = dict(deviceID="speaker", hardware="L05B", managed=True, presence="online")
        self.groups = []
        self.info = dict(state="playing", position=8, duration=125, song_id=11, url=LINK)
        self.matches = [dict(B, source_data=SRC, duration=150)]
        self.link = LINK
        self.fail_write = False
        self.checks = 0
        self.client = self.enterContext(patch("http.client.HTTPSConnection", autospec=True)).return_value
        self.client.request.side_effect = self.api
        self.enterContext(patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": "fixture"}))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("network")))
        self.port = QueuePort(self.cfg, self.check, lambda: self.events.append("submit"), self.events.append)

    def check(self):
        self.checks += 1

    def api(self, method, url, body=None, headers=None):
        self.assertEqual(headers["Authorization"], "Bearer fixture")
        path = url.removeprefix("/api/v1/jsplugin/")
        params = json.loads(body) if body else {}
        self.calls.append(path)
        if path in ("miot/player/play", "miot/mina/play-url"):
            self.assertEqual((params["device_id"], params["account_id"]), ("speaker", "demo"))
            self.writes.append(params)
            if self.fail_write:
                raise TimeoutError(LINK)
        data = {
            "miot/playlists": [dict(id=4, is_virtual=True, song_count=len(self.rows))],
            "miot/playlists/4/songs": self.rows,
            "miot/groups": self.groups,
            "miot/mina/devices": [dict(account_id="demo", devices=[self.device])],
            "miot/mina/status?account_id=demo&device_id=speaker": self.info,
            "miot/player/play": dict(current_song=dict(id=params.get("song_id"))),
            "miot/mina/play-url": dict(message="playing url"),
            "starlight/api/music/platforms": [dict(id="kw")],
            "starlight/api/music/sources": [dict(enabled=True, supportedPlatforms=["kw"])],
            "starlight/api/music/search": dict(list=self.matches),
            "starlight/api/music/url": dict(url=self.link),
        }[path]
        self.client.getresponse.return_value.status = 200
        self.client.getresponse.return_value.read.return_value = json.dumps(dict(success=True, data=data)).encode()

    def test_device_digest_status_and_identity_are_minimal(self):
        key = self.port.binding()
        self.assertEqual(len(key), 64)
        self.assertEqual(self.port.binding(), key)
        self.assertNotIn("speaker", key)
        status = self.port.status()
        self.assertEqual(status["state"], "playing")
        self.assertEqual(status["position"], 8)
        self.assertEqual(status["duration"], 125)
        self.assertTrue(status["identity"])
        self.assertNotIn("sensitive", str(status))
        self.info = dict(state="paused", position=0)
        self.assertEqual(self.port.status(), dict(state="paused", position=0, duration=0, identity=""))
        self.info = dict(state="other", position=10)
        self.assertEqual(self.port.status()["state"], "unknown")
        for value in (None, False, "00:00", -1):
            self.info = dict(state="playing", position=value)
            self.assertEqual(self.port.status()["state"], "unknown")
        self.assertFalse(self.writes)

    def test_binding_fails_closed_for_groups_and_missing_credentials(self):
        self.groups = [dict(members=["speaker"])]
        with self.assertRaises(PlanError):
            self.port.binding()
        self.assertEqual(self.port.status()["state"], "unknown")
        self.calls.clear()
        with patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": ""}):
            with self.assertRaises(PlanError):
                self.port.binding()
        self.assertFalse(self.calls)

    def test_artist_local_first_exact_and_deduplicated(self):
        self.rows += [dict(LOCAL, id=31, format="flac"), dict(LOCAL, id=21, artist="小林乐队")]
        self.matches += [dict(A, source_data=SRC), dict(B, title="无关", artist="小林乐队")]
        self.assertEqual(self.port.catalog(ARTIST), [A, B])
        self.assertNotIn("starlight/api/music/url", self.calls)
        self.assertFalse(self.writes)

    def test_bad_first_result_does_not_hide_later_matches(self):
        self.matches.insert(0, dict(B, source_data=None))
        self.assertEqual(self.port.catalog(ARTIST), [A, B])
        self.assertFalse(self.writes)

    def test_resolved_singer_cannot_inject_private_data_into_a_callback(self):
        self.rows = [dict(LOCAL, artist="www.example.org/?id=sensitive")]
        self.assertIsNone(self.port.prepare(dict(A, artist="")))
        self.assertFalse(self.events)

    def test_bad_metadata_does_not_spoil_the_whole_local_queue_or_trigger_online_search(self):
        self.rows = [dict(LOCAL, title="www.example.org/?id=sensitive")]
        self.rows += [dict(LOCAL, id=100 + i, title=f"曲目{i}") for i in range(35)]
        results = self.port.catalog(ARTIST)
        self.assertEqual(len(results), 30)
        self.assertEqual(results[0]["title"], "曲目0")
        self.assertFalse(any("starlight" in p for p in self.calls))
        self.assertFalse(self.writes)

    def test_duration_from_local_song_is_independent_of_source_data_shape(self):
        self.rows = [dict(LOCAL, source_data="internal")]
        self.assertEqual(self.port.prepare(A).duration, 125)
        self.rows = [dict(LOCAL, duration=None, duration_ms=123500)]
        self.assertEqual(self.port.prepare(A).duration, 123.5)

    def test_ambiguous_song_id_in_new_library_snapshot_is_not_dispatched(self):
        track = self.port.prepare(A)
        self.rows.append(dict(LOCAL, title="另一首"))
        with self.assertRaises(PlanError):
            self.port.submit(track)
        self.assertFalse(self.writes)

    def test_mix_and_similar_do_not_substitute_unrelated_songs(self):
        for action in ("mix", "similar"):
            spec = dict(action=action, title="晚霞", artist="", tracks=[B, A, B])
            self.assertEqual(self.port.catalog(spec), [B, A])
            self.assertEqual(self.port.catalog(dict(spec, tracks=[])), [])
        self.assertEqual(self.port.catalog(dict(action="mix", title="", artist="", tracks=[])), [A])
        self.assertFalse(self.writes)

    def test_managed_remote_and_local_flac_priority(self):
        self.rows = [REMOTE, LOCAL, dict(LOCAL, id=31, format="flac")]
        track = self.port.prepare(A)
        self.assertEqual(track.duration, 125)
        self.assertFalse(self.writes)
        self.assertTrue(self.port.submit(track))
        self.assertTrue(self.port.submit(self.port.prepare(B)))
        self.assertEqual([w["song_id"] for w in self.writes], [31, 12])
        self.assertTrue(all(w["play_mode"] == "singlePlay" for w in self.writes))
        self.assertEqual(self.events[:2], ["submit", dict(direct=False, song_id=31, artist="",
                                                         title="清晨", track_artist="小林")])
        self.assertFalse(any("starlight" in p for p in self.calls))
        self.assertGreaterEqual(self.checks, len(self.calls))

    def test_stale_catalog_or_binding_stops_before_dispatch(self):
        prepared = self.port.prepare(A)
        self.rows[0] = dict(LOCAL, title="其他")
        with self.assertRaises(PlanError):
            self.port.submit(prepared)
        self.rows[0] = LOCAL
        prepared = self.port.prepare(A)
        with self.assertRaises(PlanError):
            QueuePort(replace(self.cfg, url="https://other.invalid"), self.check).submit(prepared)
        prepared = self.port.prepare(A)
        self.device["presence"] = "offline"
        with self.assertRaises(PlanError):
            self.port.submit(prepared)
        self.assertFalse(self.writes)
        self.assertFalse(self.events)

    def test_missing_ambiguous_artist_and_unmanaged_routes_do_not_play(self):
        offline = QueuePort(replace(self.cfg, online=False), self.check)
        self.rows.extend([dict(LOCAL, id=33, artist="其他"), dict(REMOTE, url=LINK)])
        for candidate in [dict(A, artist=""), B, dict(A, title="清晨 Live"), dict(A, title=LINK)]:
            self.assertIsNone(offline.prepare(candidate))
        self.assertFalse(any("starlight" in p for p in self.calls))
        self.assertFalse(self.writes)

    def test_online_verified_but_no_write_until_submit(self):
        with patch.object(songloft, "_probe") as probe:
            item = self.port.prepare(B)
            self.assertEqual(item.duration, 150)
            self.assertNotIn("sensitive", repr(item))
            self.assertFalse(self.writes)
            probe.assert_called_once()
            self.assertTrue(self.port.submit(item))
        self.assertEqual(self.writes[0]["url"], LINK)
        self.assertNotIn("sensitive", str(self.events))
        self.assertTrue(self.events[1]["direct"])

    def test_untrusted_or_changed_online_track_rejected(self):
        self.link = "https://untrusted.invalid/stream"
        self.assertIsNone(self.port.prepare(B))
        self.matches[0]["source_data"] = dict(SRC, songInfo=dict(name="其他", duration=150))
        self.assertIsNone(self.port.prepare(B))
        self.assertFalse(self.writes)

    def test_changed_media_permissions_and_tampered_title_are_rejected(self):
        with patch.object(songloft, "_probe"):
            item = self.port.prepare(B)
        with self.assertRaises(PlanError):
            QueuePort(replace(self.cfg, online=False), self.check).submit(item)
        with self.assertRaises(PlanError):
            self.port.submit(replace(item, title="其他"))
        self.assertFalse(self.writes)

    def test_duplicate_attempt_after_timeout_or_success_is_blocked(self):
        for fail in (True, False):
            self.writes.clear()
            self.events.clear()
            self.fail_write = fail
            prepared = self.port.prepare(A)
            if fail:
                with self.assertRaises(PlanError) as err:
                    self.port.submit(prepared)
                self.assertNotIn("sensitive", str(err.exception))
                self.assertEqual(self.events, ["submit"])
            else:
                self.assertTrue(self.port.submit(prepared))
            with self.assertRaises(PlanError):
                QueuePort(self.cfg, self.check).submit(prepared)
            self.assertEqual(len(self.writes), 1)

    def test_cancellation_after_target_check_stops_write(self):
        def cancel():
            if "miot/groups" in self.calls:
                raise PlanError("已撤销")

        with self.assertRaisesRegex(PlanError, "已撤销"):
            QueuePort(self.cfg, cancel).submit(self.port.prepare(A))
        self.assertFalse(self.writes)
