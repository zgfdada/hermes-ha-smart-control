"""Exercise Starlight-only Songloft installations using offline HTTP fixtures."""
import json
import os
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

from ha_smart import config, songloft
from ha_smart.plan import PlanError
from ha_smart.songloft_queue import QueuePort


TARGET = dict(account_id="demo", device_id="speaker+1")
TRACK = dict(id=14, type="local", title="晚霞", artist="小林", duration=210, format="flac",
             url="/api/v1/songs/14/play", album="山河")
INTENT = dict(mode="music", action="play", title="晚霞", artist="小林", actions=[], remember=False)
PREFIX = "/api/v1/jsplugin/starlight/api/"
SINGLE = "songloft/player/song"


class Starlight(unittest.TestCase):
    def setUp(self):
        self.settings = config._songloft(dict(
            enabled=True, url="https://library.invalid", speaker_plugin="starlight",
            online=True, media_hosts=["music.example.org"], **TARGET))
        self.rows = [dict(TRACK, id=12, title="清晨", url=""), TRACK,
                     dict(TRACK, id=16, title="星空", artist="小陈", url=""),
                     dict(TRACK, id=17, title="雨后", url="")]
        self.device = dict(deviceID=TARGET["device_id"], managed=True, presence="online", hardware="L05B")
        self.live = dict(state="playing", volume=25, position=49)
        self.player = dict(current_song=TRACK, state="playing", position=49, duration=210,
                           playlist_id=0, play_mode="once", current_index=0)
        self.online = dict(title="月光", artist="小林", duration=180, source_data=dict(
            platform="kw", songInfo=dict(name="月光", singer="小林", duration=180)))
        self.link = "https://music.example.org/fixture.mp3"
        self.calls, self.writes, self.played = [], [], []
        self.skip_reply = dict(state="playing", current_song=self.rows[0])
        self.failure = None
        self.enterContext(patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": "fixture"}))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("unexpected network")))
        self.client = self.enterContext(patch("http.client.HTTPSConnection", autospec=True)).return_value
        self.client.request.side_effect = self.api

    def api(self, method, url, body=None, headers=None):
        self.assertEqual(headers["Authorization"], "Bearer fixture")
        path, _, query = url.partition("?")
        self.calls.append((method, url))
        response = self.client.getresponse.return_value
        response.status = 200
        if path == "/api/v1/playlists":
            self.assertEqual((method, query), ("GET", "limit=1000&offset=0"))
            page = dict(playlists=[dict(id=20, song_count=3)], offset=0, total=1)
            response.read.return_value = json.dumps(page).encode()
            return
        if path == "/api/v1/songs":
            self.assertEqual(method, "GET")
            offset = int(parse_qs(query)["offset"][0])
            self.assertEqual(query, f"limit=1000&offset={offset}")
            # The server may cap the page size independently of the requested limit.
            page = dict(songs=self.rows[offset:offset+2], offset=offset, total=len(self.rows))
            response.read.return_value = json.dumps(page).encode()
            return
        self.assertTrue(path.startswith(PREFIX), f"unexpected legacy route {path}")
        route = path.removeprefix(PREFIX)
        if route.endswith("/status"):
            self.assertEqual(parse_qs(query), {k: [v] for k, v in TARGET.items()})
        if method == "GET":
            data = {
                "miot/mina/devices": [dict(account_id=TARGET["account_id"], devices=[self.device])],
                "miot/mina/status": self.live,
                "miot/player/status": self.player,
                "music/platforms": [dict(id="kw")],
                "music/sources": [dict(enabled=True, supportedPlatforms=["kw"])],
            }.get(route)
            self.assertIsNotNone(data, route)
        else:
            self.assertEqual(method, "POST")
            params = json.loads(body)
            if route == "music/search":
                data = dict(list=[self.online])
            elif route == "music/url":
                data = dict(url=self.link)
            else:
                for key, value in TARGET.items():
                    self.assertEqual(params.pop(key), value)
                self.writes.append((route, params))
                if self.failure:
                    raise self.failure
                if route == SINGLE:
                    data = dict(current_song=dict(id=params["song"]["id"]))
                elif route in ("miot/player/next", "miot/player/previous"):
                    data = self.skip_reply
                elif route == "miot/player/mode":
                    data = params
                else:
                    messages = {"miot/mina/play-url": "playing url", "miot/mina/pause": "paused",
                                "miot/mina/resume": "resumed", "miot/mina/stop": "stopped",
                                "miot/mina/volume": "success"}
                    self.assertIn(route, messages)
                    data = dict(message=messages[route])
        response.read.return_value = json.dumps(dict(success=True, data=data)).encode()

    def request_song(self, dry_run=False, **fields):
        return songloft.run_song(self.settings, dict(INTENT, **fields), dry_run=dry_run,
                                 check=lambda: None, on_play=self.played.append)

    def control(self, action, value=None, **playback):
        return songloft.control_speaker(self.settings, action, value, dry_run=False,
                                        check=lambda: None, playback=playback, on_play=self.played.append)

    def test_explicit_provider_preserves_legacy_default(self):
        self.assertEqual(config._songloft({}).speaker_plugin, "miot")
        with self.assertRaises(ValueError):
            config._songloft(dict(speaker_plugin="unexpected"))

    def test_complete_catalog_before_standalone_play(self):
        self.assertIn("已提交", self.request_song())
        self.assertIn(("GET", "/api/v1/songs?limit=1000&offset=2"), self.calls)
        self.assertEqual(self.writes, [(SINGLE, dict(song=TRACK, play_mode="once"))])
        self.assertEqual(self.played[0]["song_id"], TRACK["id"])
        self.assertFalse(any("/music/" in url for _, url in self.calls))

    def test_search_and_preview_do_not_play(self):
        self.assertIn("晚霞", self.request_song(action="search"))
        self.assertIn("晚霞", self.request_song(dry_run=True))
        self.assertIn("月光", self.request_song(action="search", title="月光"))
        self.assertNotIn(("POST", PREFIX + "music/url"), self.calls)
        self.assertFalse(self.writes)
        self.assertFalse(self.played)

    def test_broken_second_page_cannot_fall_back_to_online(self):
        self.rows[2] = dict(self.rows[2], id=TRACK["id"])
        self.request_song(title="月光")
        self.assertFalse(any("/music/" in url for _, url in self.calls))
        self.assertFalse(self.writes)

    def test_grouped_or_offline_speaker_is_not_targeted(self):
        for changed in (dict(group_id="group"), dict(members=["peer"]), dict(presence="offline"),
                        dict(deviceID="other"), dict(managed=False)):
            with self.subTest(changed=changed), patch.dict(self.device, changed):
                self.request_song()
                self.assertFalse(self.writes)

    def test_uncertain_write_is_never_retried_or_replayed_via_legacy(self):
        self.failure = TimeoutError("fixture")
        self.assertIn("未确认", self.request_song())
        self.assertEqual(len(self.writes), 1)
        self.assertFalse(self.played)

    def test_online_only_after_library_miss(self):
        with patch.object(songloft, "_probe") as probe:
            self.request_song(title="月光")
        probe.assert_called_once()
        self.assertEqual(self.writes, [("miot/mina/play-url", dict(url=self.link))])
        self.assertTrue(self.played[0]["direct"])

    def test_directional_operations_and_volume(self):
        for action, state in (("pause", "playing"), ("resume", "paused"), ("stop", "playing")):
            self.live["state"] = state
            self.control(action)
        self.control("volume_set", 5)
        self.assertEqual(self.writes, [
            ("miot/mina/pause", {}), ("miot/mina/resume", {}),
            ("miot/mina/stop", {}), ("miot/mina/volume", dict(volume=5))])

    def test_real_playlist_uses_player_controls(self):
        self.player.update(playlist_id=20, play_mode="loop", current_index=1)
        self.control("previous")
        self.control("single")
        self.assertEqual(self.writes, [("miot/player/previous", {}),
                                       ("miot/player/mode", dict(play_mode="once"))])

    def test_explicit_skip_uses_catalog_or_artist_subset(self):
        self.control("next")
        self.control("next", artist=TRACK["artist"], song_id=TRACK["id"], direct=False)
        self.assertEqual(self.writes, [(SINGLE, dict(song=row, play_mode="once"))
                                       for row in self.rows[2:]])

    def test_playlist_boundary_and_optional_response_state(self):
        self.player.update(playlist_id=20, play_mode="order", current_index=2)
        self.assertIn("最后一首", self.control("next"))
        self.assertFalse(self.writes)
        self.player["current_index"] = 1
        del self.skip_reply["state"]
        self.assertIn("已提交", self.control("next"))
        self.skip_reply["state"] = "stopped"
        self.assertIn("未确认", self.control("next"))
        self.assertEqual(len(self.played), 1)
        self.assertEqual(self.writes, [("miot/player/next", {})] * 2)

    def test_direct_controls_do_not_depend_on_playlist_status(self):
        self.control("pause")
        self.assertFalse(any("player/status" in path for _, path in self.calls))
        self.assertEqual(self.writes, [("miot/mina/pause", {})])

    def test_seek_respects_capability_and_does_not_write(self):
        self.player["can_seek"] = False
        self.assertIn("不能调整", self.control("seek", 5))
        self.assertFalse(self.writes)

    def test_prepared_song_cannot_cross_plugin_change(self):
        from dataclasses import replace

        port = QueuePort(self.settings, lambda: None)
        item = port.prepare(dict(title="晚霞", artist="小林"))
        port.settings = replace(self.settings, speaker_plugin="miot")
        with self.assertRaises(PlanError):
            port.submit(item)
        self.assertFalse(self.writes)

    def test_changed_standalone_track_does_not_skip(self):
        self.player["current_song"] = dict(TRACK, title="另一首")
        self.control("next")
        self.assertFalse(self.writes)

    def test_queue_revalidates_and_submits_once(self):
        port = QueuePort(self.settings, lambda: None, on_play=self.played.append)
        self.assertEqual(port.status()["position"], 49)
        item = port.prepare(dict(title="晚霞", artist="小林"))
        self.assertEqual(item.song_id, TRACK["id"])
        self.assertFalse(self.writes)
        self.assertTrue(port.submit(item))
        with self.assertRaises(PlanError):
            port.submit(item)
        self.assertEqual(self.writes, [(SINGLE, dict(song=TRACK, play_mode="once"))])
        self.assertEqual(self.played[0]["song_id"], TRACK["id"])

    def test_queue_rejects_replaced_record(self):
        port = QueuePort(self.settings, lambda: None)
        item = port.prepare(dict(title="晚霞", artist="小林"))
        self.rows[1] = dict(TRACK, id=21, url="")
        with self.assertRaises(PlanError):
            port.submit(item)
        self.assertFalse(self.writes)
