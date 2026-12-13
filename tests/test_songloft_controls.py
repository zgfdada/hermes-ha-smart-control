"""One bound Songloft player. All responses and credentials are fixtures."""
import base64
import hashlib
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

from ha_smart import songloft
from ha_smart.plan import PlanError

TARGET = dict(account_id="mock", device_id="speaker+1")
TRACK = dict(id=14, type="local", title="晚霞", artist="陈歌", duration=210)
INTENT = dict(mode="music", action="play", title="晚霞", artist="陈歌", actions=[], remember=False)
LOCAL = dict(direct=False, song_id=14, artist="")
DIRECT = dict(direct=True, song_id=None, artist="")
PLAYER_ID = base64.urlsafe_b64encode(hashlib.sha256(
    b'plugin:miot\0speaker:["mock","speaker+1"]').digest()).decode().rstrip("=")


class Controls(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(enabled=True, url="https://library.invalid", timeout=4,
                                   online=True, media_hosts=("music.example.org",), **TARGET)
        self.calls, self.writes, self.played = [], [], []
        self.rows = [TRACK, dict(TRACK, id=15, artist="歌手乙"), dict(TRACK, id=16, title="清晨")]
        self.device = dict(deviceID="speaker+1", managed=True, presence="online", hardware="L05B")
        self.mina = dict(state="playing", volume=10, position=30)
        self.queue = dict(current_song=TRACK, state="playing", duration=210, position=30, playlist_id=7)
        self.groups = []
        self.players = []
        self.dispatch_status = 204
        self.client = self.enterContext(patch("http.client.HTTPSConnection", autospec=True)).return_value
        self.client.request.side_effect = self.api
        self.enterContext(patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": "fixture"}))
        self.reply = None

    def api(self, method, url, body=None, headers=None):
        self.assertEqual(headers["Authorization"], "Bearer fixture")
        path, _, args = url.removeprefix("/api/v1/jsplugin/miot/").partition("?")
        self.calls.append(path)
        if path.startswith("/api/v1/media-players"):
            response = self.client.getresponse.return_value
            if method == "GET":
                self.assertEqual(path, "/api/v1/media-players")
                response.status = 200
                response.read.return_value = json.dumps(dict(devices=self.players)).encode()
            else:
                self.assertEqual(path, f"/api/v1/media-players/{PLAYER_ID}/actions")
                self.writes.append((path, json.loads(body)))
                response.status = self.dispatch_status
            return
        if args:
            self.assertEqual(parse_qs(args), {k: [v] for k, v in TARGET.items()})
        if method == "GET":
            data = {
                "playlists": [dict(id=7, is_virtual=True, song_count=len(self.rows))],
                "playlists/7/songs": self.rows,
                "groups": self.groups,
                "mina/devices": [dict(account_id="mock", devices=[self.device])],
                "mina/status": self.mina, "player/status": self.queue,
            }[path]
        else:
            self.assertEqual(method, "POST")
            params = json.loads(body)
            for k, v in TARGET.items():
                self.assertEqual(params.pop(k), v)
            self.writes.append((path, params))
            if isinstance(self.reply, Exception):
                raise self.reply
            if self.reply is not None:
                data = self.reply
            else:
                data = {
                    "player/play": dict(current_song=dict(id=params.get("song_id"))),
                    "mina/play-url": dict(message="playing url"),
                    "mina/pause": dict(message="paused"), "mina/resume": dict(message="resumed"),
                    "mina/volume": dict(message="success"), "mina/stop": dict(message="stopped"),
                    "player/stop": dict(message="playlist stopped"),
                    "player/next": dict(current_song=dict(id=15), state="playing"),
                    "player/previous": dict(current_song=dict(id=16), state="playing"),
                    "player/mode": params, "player/seek": params,
                }[path]
        response = self.client.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(dict(success=True, data=data)).encode()

    def control(self, action, value=None, *, dry_run=False, check=lambda: None, playback=None):
        return songloft.control_speaker(self.cfg, action, value, dry_run=dry_run, check=check,
                                        playback=playback, on_play=self.played.append)

    def song(self, *, dry_run=False, **fields):
        return songloft.run_song(self.cfg, dict(INTENT, **fields), dry_run=dry_run,
                                 check=lambda: None, on_play=self.played.append)

    def test_only_confirmed_play_records_a_minimal_context(self):
        self.song(action="search")
        self.song(dry_run=True)
        self.reply = dict(current_song=dict(id=1))
        self.song()
        self.assertFalse(self.played)
        self.reply = None
        self.song()
        self.song(title="")
        self.rows = []
        with patch.object(songloft, "_online", return_value=(TRACK, "signed-link", "")):
            self.song()
        self.assertEqual(self.played, [LOCAL, dict(LOCAL, artist="陈歌"), DIRECT])

    def test_speaker_state_is_normalized_and_whitelisted(self):
        self.mina["url"] = "sensitive"
        for raw, state in [("playing", "playing"), ("paused", "paused"), ("stopped", "idle")]:
            self.mina["state"] = raw
            result = songloft.speaker_state(self.cfg, check=lambda: None)
            self.assertEqual(result["state"], state)
            self.assertEqual(result["attributes"]["volume_level"], 0.1)
            self.assertNotIn("sensitive", str(result))
        self.assertFalse(self.writes)

    def test_status_volume_and_current_never_write(self):
        self.assertIn("10%", self.control("volume"))
        self.assertIn("播放", self.control("status"))
        self.assertIn("晚霞", self.control("current"))
        self.assertNotIn("晚霞", self.control("current", playback=DIRECT))
        self.assertFalse(self.writes)

    def test_internal_names_and_errors_do_not_surface(self):
        for title in ("Bearer fixture", "token=fixture", "https://example.org/fixture"):
            self.queue["current_song"] = dict(TRACK, title=title)
            self.assertNotIn("fixture", self.control("current"))
        self.client.request.side_effect = TimeoutError("fixture")
        with self.assertRaises(PlanError) as error:
            songloft.speaker_state(self.cfg, check=lambda: None)
        self.assertNotIn("fixture", str(error.exception))
        self.assertFalse(self.writes)

    def test_malformed_state_cannot_increase_volume(self):
        for volume in (True, -1, 101, "10", None):
            self.mina["volume"] = volume
            self.control("volume_up")
        self.assertFalse(self.writes)

    def test_no_access_without_binding_or_token(self):
        self.groups = [dict(members=["speaker+1"])]
        with self.assertRaises(PlanError):
            songloft.speaker_state(self.cfg, check=lambda: None)
        self.control("pause")
        self.groups = []
        self.device["managed"] = False
        self.control("volume_set", 5)
        self.assertFalse(self.writes)
        self.calls.clear()
        with patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": ""}):
            self.control("stop")
        self.cfg.enabled = False
        self.control("stop")
        self.assertFalse(self.calls)

    def test_single_writes_for_transport(self):
        for action, path, playback in [("pause", "mina/pause", LOCAL),
                                       ("resume", "mina/resume", DIRECT),
                                       ("stop", "mina/stop", DIRECT),
                                       ("stop", "player/stop", LOCAL),
                                       ("next", "player/next", LOCAL),
                                       ("previous", "player/previous", LOCAL)]:
            with self.subTest(action=action, path=path):
                self.mina["state"] = "paused" if action == "resume" else "playing"
                self.writes.clear()
                self.control(action, playback=playback)
                self.assertEqual(self.writes, [(path, {})])

    def test_direct_or_no_queue_does_not_control_a_stale_playlist(self):
        for ctx in (DIRECT, None):
            if not ctx:
                self.queue["state"] = "stopped"
            for action in ("next", "previous", "restart", "repeat_one", "shuffle"):
                self.control(action, playback=ctx)
        self.assertFalse(self.writes)

    def test_queue_media_actions_take_priority_without_replay(self):
        self.players = [dict(id=PLAYER_ID, type="speaker", capabilities=["pause", "play"],
                             available=True)]
        for action, command in [("pause", "pause"), ("resume", "play")]:
            self.writes.clear()
            self.mina["state"] = "paused" if action == "resume" else "playing"
            self.control(action, playback=LOCAL)
            self.assertEqual(self.writes, [(f"/api/v1/media-players/{PLAYER_ID}/actions",
                                            dict(action=command))])
        self.writes.clear()
        self.dispatch_status = 503
        self.mina["state"] = "playing"
        self.assertIn("未确认", self.control("pause", playback=LOCAL))
        self.assertEqual(len(self.writes), 1)

    def test_incomplete_or_unbound_players_are_not_dispatched(self):
        valid = dict(id=PLAYER_ID, type="speaker", capabilities=["pause"], available=True)
        for change in (dict(id="other"), dict(type="other"), dict(available=False),
                       dict(capabilities=["stop"])):
            self.players = [dict(valid, **change)]
            self.writes.clear()
            self.control("pause", playback=LOCAL)
            self.assertEqual(self.writes, [("mina/pause", {})])

    def test_artist_only_skip_respects_singer_and_library(self):
        artist = dict(LOCAL, artist="陈歌")
        self.rows.insert(1, dict(TRACK, type="remote", id=42))
        for action in ("next", "previous"):
            self.writes.clear()
            self.control(action, playback=artist)
            self.assertEqual(self.writes, [("player/play", dict(
                song_id=16, playlist_id=7, start_index=3, play_mode="singlePlay"))])
            self.assertEqual(self.played[-1], dict(artist, song_id=16))
        self.writes.clear()
        self.rows.pop()
        self.control("next", playback=artist)
        self.control("repeat_all", playback=artist)
        self.control("shuffle", playback=artist)
        self.assertFalse(self.writes)

    def test_artist_skip_deduplicates_formats_and_prefers_flac(self):
        self.rows.insert(1, dict(TRACK, id=60, format="mp3"))
        self.rows.append(dict(TRACK, id=61, title="清晨", format="flac"))
        self.control("next", playback=dict(LOCAL, artist="陈歌"))
        self.assertEqual(self.writes[0][1]["song_id"], 61)

    def test_no_next_past_end_or_previous_before_first(self):
        self.queue.update(play_mode="order", current_index=0)
        self.control("previous", playback=LOCAL)
        self.queue.update(play_mode="singlePlay", current_index=len(self.rows)-1)
        self.control("next", playback=LOCAL)
        self.assertFalse(self.writes)

    def test_stopped_output_never_resumes_a_stale_queue(self):
        self.mina["state"] = "stopped"
        self.control("resume", playback=LOCAL)
        self.control("pause", playback=DIRECT)
        self.assertFalse(self.writes)

    def test_artist_context_must_match_current_track(self):
        self.queue["current_song"] = self.rows[1]
        self.control("next", playback=dict(LOCAL, artist="陈歌"))
        self.assertFalse(self.writes)

    def test_volume_is_a_percentage(self):
        for action, value, result in [("volume_set", 5, 5), ("volume_up", 12, 22),
                                      ("volume_down", 5, 5), ("volume_set", 0, 0)]:
            self.writes.clear()
            self.assertIn(f"{result}%", self.control(action, value))
            self.assertEqual(self.writes, [("mina/volume", dict(volume=result))])

    def test_mode_and_seek_use_the_queue(self):
        for action, mode in [("repeat_one", "single"), ("repeat_all", "loop"),
                             ("shuffle", "random"), ("sequence", "order"), ("single", "singlePlay")]:
            self.writes.clear()
            self.control(action)
            self.assertEqual(self.writes, [("player/mode", dict(play_mode=mode))])
        for action, value, goal in [("seek", 50, 50), ("restart", None, 0),
                                     ("forward", 8, 38), ("backward", 10, 20)]:
            self.writes.clear()
            self.control(action, value)
            self.assertEqual(self.writes, [("player/seek", dict(position=goal))])

    def test_preview_and_invalid_input_cannot_write(self):
        for action, value in [("pause", None), ("seek", 15), ("next", None), ("volume_set", 5)]:
            self.assertIn("预演", self.control(action, value, dry_run=True))
        for action, value in [("unknown", None), ("volume_set", -1), ("volume_set", 101),
                              ("volume_set", True), ("volume_set", None), ("volume_up", -10),
                              ("pause", 1), ("seek", -1), ("seek", 210), ("seek", 2.5)]:
            self.control(action, value)
        self.assertFalse(self.writes)
        self.assertFalse(self.played)

    def test_cancel_before_dispatch(self):
        def cancel():
            if "groups" in self.calls:
                raise PlanError("已取消")

        with self.assertRaises(PlanError):
            self.control("pause", check=cancel)
        self.assertFalse(self.writes)

    def test_cancel_after_media_lookup_never_falls_back_to_mina(self):
        self.players = [dict(id=PLAYER_ID, type="speaker", capabilities=["pause"], available=True)]

        def cancel():
            if "/api/v1/media-players" in self.calls:
                raise PlanError("已取消")

        with self.assertRaises(PlanError):
            self.control("pause", check=cancel)
        self.assertFalse(self.writes)

    def test_seek_must_acknowledge_the_exact_number_of_seconds(self):
        self.reply = dict(position=False)
        self.assertIn("未确认", self.control("restart"))
        self.assertEqual(self.writes, [("player/seek", dict(position=0))])

    def test_unconfirmed_dispatch_not_retried_or_recorded(self):
        for reply in [TimeoutError("fixture"), dict(message="fixture")]:
            self.writes.clear()
            self.reply = reply
            message = self.control("next")
            self.assertNotIn("fixture", message)
            self.assertIn("未确认", message)
            self.assertEqual(len(self.writes), 1)
            self.assertFalse(self.played)
