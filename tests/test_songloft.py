"""Use only in-memory Songloft responses and a synthetic MP3 header."""
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ha_smart import songloft
from ha_smart.plan import PlanError


TRACK = dict(id=14, type="local", title="晚霞", artist="陈歌", format="flac")
REMOTE = dict(TRACK, type="remote", id=17, url="/api/v1/songs/17/play")
MUSIC = dict(mode="music", action="play", title="晚霞", artist="陈歌", actions=[], remember=False)
LINK = "https://music.example.org/stream?id=do-not-display"
SOURCE = dict(platform="kw", songInfo=dict(name="晚霞", singer="陈歌", duration=210))
PREFIX = "/api/v1/jsplugin/"
TARGET = dict(account_id="demo", device_id="speaker")


class Reply:
    def __init__(self, data, status=200, **headers):
        self.payload = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.status = status
        self.headers = headers

    def read(self, n):
        return self.payload[:n]

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)


class Songs(unittest.TestCase):
    def setUp(self):
        self.cfg = SimpleNamespace(enabled=True, url="http://library.invalid:58091", timeout=4,
                                   online=True, media_hosts=("music.example.org",), **TARGET)
        self.calls = []
        self.rows = [TRACK]
        self.device = dict(deviceID="speaker", managed=True, presence="online", hardware="L05B")
        self.groups = []
        self.matches = [dict(title="晚霞", artist="陈歌", duration=210, source_data=SOURCE)]
        self.link = LINK
        self.mp3 = Reply((b"\xff\xfb\x90\x00" + bytes(413)) * 8, 206, **{
            "content-range": "bytes 0-3335/3360000", "content-type": "audio/mpeg"})
        self.client = self.enterContext(patch("http.client.HTTPConnection", autospec=True)).return_value
        self.cdn = self.enterContext(patch("http.client.HTTPSConnection", autospec=True)).return_value
        self.client.request.side_effect = self.api
        self.enterContext(patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": "fixture"}))
        self.dns = self.enterContext(patch("socket.getaddrinfo", return_value=[
            (2, 1, 6, "", ("8.8.8.8", 443))]))

    def api(self, method, url, body=None, headers=None):
        self.assertTrue(url.startswith(PREFIX))
        self.assertEqual(headers["Authorization"], "Bearer fixture")
        path = url.removeprefix(PREFIX)
        self.calls.append((path, json.loads(body) if body else None))
        self.assertEqual(method, "POST" if body else "GET")
        data = {
            "miot/playlists": [dict(id=11, is_virtual=True, song_count=len(self.rows))],
            "miot/playlists/11/songs": self.rows,
            "miot/groups": self.groups,
            "miot/mina/devices": [dict(account_id="demo", devices=[self.device])],
            "miot/player/play": dict(current_song=TRACK),
            "miot/mina/play-url": dict(message="playing url"),
            "starlight/api/music/platforms": [dict(id="kw")],
            "starlight/api/music/sources": [dict(enabled=True, supportedPlatforms=[])],
            "starlight/api/music/search": dict(list=self.matches),
            "starlight/api/music/url": dict(url=self.link),
        }[path]
        self.client.getresponse.return_value = Reply(dict(success=True, data=data))
        self.cdn.getresponse.return_value = self.mp3

    def ask(self, *, dry_run=False, check=lambda: None, **fields):
        return songloft.run_song(self.cfg, dict(MUSIC, **fields), dry_run=dry_run, check=check)

    @property
    def writes(self):
        return [v for v in self.calls if v[0] in ("miot/player/play", "miot/mina/play-url")]

    def test_unique_local_correction(self):
        self.rows = [REMOTE, dict(TRACK, title="漠河舞厅")]
        reply = self.ask(mode="music_clarify", title="墨河舞厅", artist="")
        self.assertIn("本地《漠河舞厅》", reply)
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][1]["song_id"], TRACK["id"])
        self.assertFalse(any("starlight" in p for p, _ in self.calls))

    def test_clarify_does_not_guess_versions_or_go_online(self):
        self.rows = [TRACK, dict(TRACK, id=22), REMOTE]
        self.ask(mode="music_clarify")
        self.rows = [TRACK]
        self.ask(mode="music_clarify", artist="另一位")
        self.ask(mode="music_clarify", title="晚夏")
        self.ask(mode="music_clarify", action="search")
        self.ask(mode="music_clarify", dry_run=True)
        self.rows = [REMOTE]
        self.ask(mode="music_clarify")
        self.assertFalse(self.writes)
        self.assertFalse(any("starlight" in p for p, _ in self.calls))

    def test_local_before_remote_and_lossless_first(self):
        self.rows = [REMOTE, dict(TRACK, format="mp3", id=2), TRACK]
        self.assertIn("已提交", self.ask())
        self.assertEqual(self.writes, [("miot/player/play", dict(
            TARGET, song_id=14, playlist_id=11, start_index=2, play_mode="singlePlay"))])
        self.assertFalse(any("starlight" in p for p, _ in self.calls))

    def test_search_and_preview_are_read_only(self):
        self.rows = []
        self.assertIn("晚霞", self.ask(action="search"))
        self.assertIn("预演", self.ask(dry_run=True))
        self.assertFalse(any(p.endswith("/url") or "mina" in p for p, _ in self.calls))
        self.assertFalse(self.writes)

    def test_online_off_and_managed_library(self):
        self.cfg.online = False
        self.rows = [dict(REMOTE, url=LINK)]
        self.assertIn("未找到", self.ask())
        self.assertFalse(any(p.startswith("starlight") for p, _ in self.calls))
        self.rows = [REMOTE]
        self.ask()
        self.assertEqual(self.writes[0][1]["song_id"], 17)

    def test_no_substitute_or_ambiguous_song(self):
        self.rows = [dict(TRACK, artist="其他歌手"), dict(TRACK, title="晚霞 Live")]
        self.matches = []
        self.assertIn("未找到", self.ask())
        self.rows.append(TRACK)
        self.assertIn("歌手", self.ask(artist=""))
        self.assertFalse(self.writes)

    def test_single_bound_device_only(self):
        for change in [dict(hardware="other"), dict(managed=False), dict(presence="offline"),
                       dict(deviceID="other")]:
            with patch.dict(self.device, change):
                self.ask()
        self.groups = [dict(members=["speaker"])]
        self.ask()
        self.assertFalse(self.writes)

    def test_verified_online_only(self):
        self.rows = []
        reply = self.ask()
        self.assertIn("已提交", reply)
        self.assertNotIn("do-not-display", reply)
        self.assertEqual(self.writes, [("miot/mina/play-url", dict(TARGET, url=LINK))])
        self.assertNotIn("fixture", str(self.cdn.request.call_args))

    def cover(self, offset=262144, *, size=None):
        length = bytes(((offset - 10) >> shift) & 127 for shift in (21, 14, 7, 0))
        tag = b"ID3\x03\x00\x00" + length
        total = size or (3360000 + offset)
        first = Reply(tag.ljust(65536, b"\x00"), 206, **{
            "content-range": f"bytes 0-65535/{total}", "content-type": "audio/mpeg"})
        second = Reply(self.mp3.payload, 206, **{
            "content-range": f"bytes {offset}-{offset + len(self.mp3.payload) - 1}/{total}",
            "content-type": "audio/mpeg"})
        return first, second

    def test_large_id3_fetches_only_one_bounded_audio_range(self):
        self.rows = []
        self.cdn.getresponse.side_effect = self.cover()
        self.assertIn("已提交", self.ask())
        self.assertEqual(len(self.writes), 1)
        first, second = self.cdn.request.call_args_list
        self.assertEqual(first.args, second.args)
        self.assertEqual(second.kwargs["headers"]["Range"], "bytes=262144-270335")
        self.assertNotIn("Authorization", second.kwargs["headers"])
        self.dns.assert_called_once()

    def test_small_id3_with_footer_uses_first_sample_only(self):
        header = b"ID3\x04\x00\x10\x00\x00\x00\x20"
        tag = header + bytes(32) + b"3DI" + header[3:]
        sample = (tag + self.mp3.payload).ljust(65536, b"\x00")
        self.cdn.getresponse.return_value = Reply(sample, 200, **{
            "content-length": str(3360000 + len(tag)), "content-type": "audio/mpeg"})
        songloft._probe(LINK, 210, self.cfg, lambda: None)
        self.cdn.request.assert_called_once()

    def test_id3_rejects_mismatched_offset_size_status_and_body(self):
        first, valid = self.cover()
        for bad in ["bytes 262145-265480/3622144", "bytes 262144-265479/3622145",
                    "bytes 262144-265485/3622144", "bytes 262144-270336/3622144"]:
            with self.subTest(content_range=bad):
                second = Reply(valid.payload, 206, **{
                    "content-type": "audio/mpeg", "content-range": bad})
                self.cdn.getresponse.side_effect = first, second
                with self.assertRaises(songloft._Unavailable):
                    songloft._probe(LINK, 210, self.cfg, lambda: None)
        for status in (200, 302):
            valid.status = status
            self.cdn.getresponse.side_effect = first, valid
            with self.assertRaises(songloft._Unavailable):
                songloft._probe(LINK, 210, self.cfg, lambda: None)

    def test_id3_absurd_offset_or_no_room_for_audio_never_fetches_more(self):
        for first in (self.cover(16 * 1024 * 1024)[0], self.cover(size=262144)[0]):
            self.cdn.request.reset_mock()
            self.cdn.getresponse.side_effect = [first]
            with self.assertRaises(songloft._Unavailable):
                songloft._probe(LINK, 210, self.cfg, lambda: None)
            self.cdn.request.assert_called_once()

    def test_id3_cancellation_stops_before_audio_range(self):
        def cancel():
            if self.cdn.getresponse.called:
                raise PlanError("已取消")

        self.cdn.getresponse.side_effect = self.cover()
        with self.assertRaises(PlanError):
            songloft._probe(LINK, 210, self.cfg, cancel)
        self.cdn.request.assert_called_once()

    def test_id3_no_recursive_range_or_preview(self):
        first, second = self.cover()
        for payload in (first.payload[:3336], self.mp3.payload):
            second.payload = payload
            self.cdn.getresponse.side_effect = first, second
            with self.assertRaises(songloft._Unavailable):
                songloft._probe(LINK, 300, self.cfg, lambda: None)

    def test_untrusted_or_private_link_blocked_before_http(self):
        self.rows = []
        for url in ["https://user@music.example.org/a", "https://music.example.org:123/a",
                    "https://music.example.org.invalid/a", "http://music.example.org/a",
                    "https://127.0.0.1/a", "https://music.example.org/a#fragment"]:
            self.link = url
            self.ask()
        self.link = LINK
        self.dns.return_value = [(2, 1, 6, "", ("127.0.0.1", 443))]
        self.ask()
        self.assertFalse(self.writes)
        self.cdn.request.assert_not_called()

    def test_no_unverified_content(self):
        self.rows = []
        for fake in [Reply(b"abc", 302), Reply(b"error", 200), Reply(b"<html>" * 2000, 206),
                     Reply(self.mp3.payload, 206, **{"content-range": "bytes 0-3335/480000",
                                                     "content-type": "audio/mpeg"})]:
            self.mp3 = fake
            self.assertIn("未播放", self.ask())
        self.assertFalse(self.writes)

    def test_cancellation_prevents_dispatch(self):
        def cancel():
            if any(path == "miot/groups" for path, _ in self.calls):
                raise PlanError("已取消")

        with self.assertRaises(PlanError):
            self.ask(check=cancel)
        self.assertFalse(self.writes)

    def test_uncertain_device_write_is_not_replayed(self):
        def fail(method, url, body=None, headers=None):
            self.api(method, url, body, headers)
            if self.writes:
                raise TimeoutError("do-not-display")

        self.client.request.side_effect = fail
        text = self.ask()
        self.assertEqual(len(self.writes), 1)
        self.assertIn("未确认", text)
        self.assertNotIn("do-not-display", text)

    def test_no_implicit_authority(self):
        self.cfg.enabled = False
        self.ask()
        self.cfg.enabled = True
        self.ask(action="pause")
        self.ask(url=LINK)
        with patch.dict(os.environ, {"HA_SMART_SONGLOFT_TOKEN": ""}):
            self.ask()
        self.assertFalse(self.calls)

    def test_artist_only_stays_local(self):
        self.rows = [REMOTE]
        self.assertIn("提供歌名", self.ask(title=""))
        self.rows.append(TRACK)
        self.assertIn("已提交", self.ask(title=""))
        self.assertEqual(len(self.writes), 1)
        self.assertFalse(any(p.startswith("starlight/") for p, _ in self.calls))

    def test_fallback_only_for_same_artist_before_submission(self):
        self.rows = []

        def multiple(method, url, body=None, headers=None):
            self.api(method, url, body, headers)
            if url.endswith("/platforms"):
                data = [dict(id=code) for code in ("kw", "mg", "tx")]
            elif url.endswith("/search"):
                code = json.loads(body)["source_id"]
                singer = "不同歌手" if code == "mg" else "陈歌"
                data = dict(list=[dict(self.matches[0], artist=singer,
                                      source_data=dict(SOURCE, platform=code))])
            elif url.endswith("/url") and json.loads(body)["source_data"]["platform"] == "kw":
                data = dict(url="")
            else:
                return
            self.client.getresponse.return_value = Reply(dict(success=True, data=data))

        self.client.request.side_effect = multiple
        self.assertIn("已提交", self.ask(artist=""))
        self.assertEqual([body["source_data"]["platform"] for path, body in self.calls
                          if path.endswith("/url")], ["kw", "kw", "tx"])
        self.assertEqual(len(self.writes), 1)

    def test_missing_quality_falls_back_once(self):
        self.rows = []
        def resolve(method, url, body=None, headers=None):
            self.api(method, url, body, headers)
            if url.endswith("/url") and json.loads(body)["source_data"]["quality"] == "320k":
                self.client.getresponse.return_value = Reply({}, 404)

        self.client.request.side_effect = resolve
        self.assertIn("已提交", self.ask())
        self.assertEqual([body["source_data"]["quality"] for path, body in self.calls
                          if path.endswith("/url")], ["320k", "128k"])
        self.assertEqual(len(self.writes), 1)

    def test_disabled_source_and_empty_allowlist(self):
        self.rows = []
        def disabled(method, url, body=None, headers=None):
            self.api(method, url, body, headers)
            if url.endswith("/sources"):
                data = [dict(enabled=False, supportedPlatforms=["kw"])]
                self.client.getresponse.return_value = Reply(dict(success=True, data=data))

        self.client.request.side_effect = disabled
        self.assertIn("没有启用播放源", self.ask())
        self.client.request.side_effect = self.api
        self.cfg.media_hosts = ()
        self.assertIn("未播放", self.ask())
        self.assertFalse(any(path.endswith("/url") for path, _ in self.calls))
        self.assertFalse(self.writes)

    def test_partial_catalog_and_redirect_are_closed(self):
        for response in [Reply({}, 302), Reply(dict(success=True, data=[
                dict(id=11, is_virtual=True, song_count=10)]))]:
            self.client.request.side_effect = None
            self.client.getresponse.side_effect = [
                response, Reply(dict(success=True, data=self.rows))]
            self.assertIn("无法核实", self.ask())
        self.assertFalse(self.writes)

    def test_conflicting_track_info_is_not_sent(self):
        self.rows = []
        self.matches[0]["source_data"] = dict(SOURCE, songInfo={"name": "晚霞(伴奏)"})
        self.assertIn("未播放", self.ask())
        self.assertFalse(any(path.endswith("/url") for path, _ in self.calls))
        self.assertFalse(self.writes)

    def test_invalid_play_url_reply_is_unconfirmed(self):
        self.rows = []
        def malformed(method, url, body=None, headers=None):
            self.api(method, url, body, headers)
            if url.endswith("/play-url"):
                self.client.getresponse.return_value = Reply(dict(success=True, data=None))

        self.client.request.side_effect = malformed
        self.assertIn("未确认", self.ask())
        self.assertEqual(len(self.writes), 1)
