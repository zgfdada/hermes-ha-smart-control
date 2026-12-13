"""Exercise the Responses protocol offline, without a music provider or real devices."""
import io
import json
import unittest
from unittest.mock import patch

from ha_smart.model import Model, ModelError


TRACKS = [dict(title=f"曲目{i}", artist=f"歌手{i}") for i in range(1, 14)]
ARTIST = dict(mode="music_queue", action="artist", artist="小林", title="", tracks=[],
              actions=[], remember=False)
MIX = dict(ARTIST, action="mix", artist="", tracks=TRACKS[:6])


class QueueIntentTests(unittest.TestCase):
    def setUp(self):
        self.send = self.enterContext(patch("ha_smart.model.build_opener")).return_value.open
        self.model = Model("https://model.example.org/v1", "fixture", "fixture")

    def request(self, text, fields, *, music=True, **options):
        message = dict(type="message", role="assistant", content=[
            dict(type="output_text", text=json.dumps(fields))])
        self.send.return_value = io.BytesIO(json.dumps(dict(status="completed", output=[message])).encode())
        return self.model(text, [dict(entity_id="light.fixture", name="阅读灯")], music=music, **options)

    def test_artist_queue_uses_no_generated_tracks(self):
        self.assertEqual(self.request("小林的歌", ARTIST), ARTIST)
        extra = [dict(t,artist="小林") for t in TRACKS[:6]]
        self.assertEqual(self.request("播放小林的歌", dict(ARTIST, tracks=extra)), ARTIST)
        instructions = json.loads(self.send.call_args.args[0].data)["instructions"]
        self.assertIn("music_queue", instructions)

    def test_explicit_one_song_by_artist_uses_original_music_action(self):
        song = dict(mode="music", action="play", title="", artist="小林", actions=[], remember=False)
        self.assertEqual(self.request("随便放一首小林的歌", song), song)
        self.assertIn("一首", json.loads(self.send.call_args.args[0].data)["instructions"])

    def test_mix_keeps_candidate_order(self):
        for size in (6, 12):
            with self.subTest(size=size):
                result = dict(MIX, tracks=TRACKS[:size])
                self.assertEqual(self.request("放点轻音乐", result), result)

    def test_similar_uses_one_request_and_existing_history(self):
        history = [dict(turn=1, user="谢谢", assistant="不客气。"),
                   dict(turn=2, user="好的", assistant="明白了。"),
                   dict(turn=3, user="播放清晨", assistant="已提交播放清晨。")]
        fields = dict(MIX, action="similar", reference_turn=3)
        self.assertEqual(self.request("继续放类似的歌", fields, history=history,
                                      players=["书房音箱"]), fields)
        self.send.assert_called_once()
        payload = json.loads(self.send.call_args.args[0].data)
        data = json.loads(payload["input"])
        self.assertEqual(data, dict(text="继续放类似的歌", history=history, players=["书房音箱"],
                                    catalog={"e1": dict(type="light", name="阅读灯")}))
        self.assertIn("music_control", payload["instructions"])
        self.assertIn("similar", payload["instructions"])
        self.assertFalse(payload["store"])

    def test_no_queue_when_music_disabled(self):
        with self.assertRaises(ModelError):
            self.request("随便放首歌", MIX, music=False, players=["音箱"])
        self.assertNotIn("music_queue", json.loads(self.send.call_args.args[0].data)["instructions"])

    def test_single_track_and_search_protocol_do_not_change(self):
        for action in ("play", "search"):
            result = dict(mode="music", action=action, title="清晨", artist="", actions=[], remember=False)
            self.assertEqual(self.request("播放清晨" if action == "play" else "查找清晨", result), result)

    def test_explicit_similar_seed_and_empty_history(self):
        fields = dict(MIX, action="similar", artist="小林", title="清晨", reference_turn=0)
        self.assertEqual(self.request("放几首和小林的清晨类似的歌", fields, history=[]), fields)

    def test_queue_rejects_mixed_actions_and_bad_references(self):
        for changes in (dict(actions=[{"op": "on", "ids": ["e1"]}]), dict(remember=True),
                        dict(action="play"), dict(target="音箱"), dict(device_id="fake"),
                        dict(service="light.turn_on"), dict(url="https://library.example.org"),
                        dict(reference_turn=True), dict(reference_turn=1)):
            with self.subTest(changes=changes), self.assertRaises(ModelError):
                self.request("放点轻音乐", dict(MIX, reference_turn=0) | changes, history=[])

    def test_invalid_queue_shapes_and_counts(self):
        for fields in (dict(ARTIST, artist=""), dict(ARTIST, artist=True),
                       dict(ARTIST, title="清晨"), dict(ARTIST, tracks=TRACKS[:6]),
                       dict(MIX, artist="小林"), dict(MIX, title="清晨"),
                       dict(MIX, tracks=TRACKS[:5]), dict(MIX, tracks=TRACKS),
                       dict(MIX, tracks="abcdef"), dict(MIX, tracks=None),
                       dict(MIX, action="similar", title=None)):
            with self.subTest(action=fields["action"]), self.assertRaises(ModelError):
                self.request("播放音乐", fields)

    def test_invalid_tracks_reject_whole_queue(self):
        first = TRACKS[0]
        for track in (None, {}, "歌曲", dict(title="清晨"), dict(artist="小林"),
                      dict(first, title=""), dict(first, artist=" "), dict(first, title=True),
                      dict(first, artist="歌" * 121), dict(first, artist="歌\n手"),
                      dict(first, url="https://library.example.org"),
                      dict(first, actions=[]), dict(first, device_id="fake"), first,
                      dict(title="曲目１", artist="歌手 1")):
            with self.subTest(track=track), self.assertRaises(ModelError):
                self.request("放点歌", dict(MIX, tracks=TRACKS[:5] + [track]))

    def test_queue_rejects_bare_links_and_private_data(self):
        for value in ("library.example.org/test", "magnet:?xt=test", "secret=example",
                      "artist@example.org", "授权码示例"):
            for fields in (dict(ARTIST, artist=value),
                           dict(MIX, action="similar", title=value),
                           dict(MIX, tracks=TRACKS[:5] + [dict(title="清晨", artist=value)])):
                with self.subTest(value=value), self.assertRaises(ModelError):
                    self.request("播放音乐", fields)

    def test_links_rejected_in_queue_fields_and_single_track(self):
        for value in ("https://library.example.org", "www.example.org/x", "//example.org/x",
                      "data:audio/mp3;base64,abc", "ｈｔｔｐｓ：／／example.org", "歌\u200b手"):
            for fields in (dict(ARTIST, artist=value),
                           dict(MIX, action="similar", title=value),
                           dict(MIX, tracks=TRACKS[:5] + [dict(title=value, artist="小林")]),
                           dict(mode="music", action="play", title=value, artist="",
                                actions=[], remember=False)):
                with self.subTest(value=value, action=fields["action"]), self.assertRaises(ModelError):
                    self.request("播放音乐", fields)
