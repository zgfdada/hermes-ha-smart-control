"""Player controls using only fake HA state and in-memory REST responses."""

import io
import json
import unittest
from unittest.mock import Mock, patch

from ha_smart.ha import HomeAssistant, HomeAssistantError
from ha_smart.ha_media import control_home
from ha_smart.plan import PlanError


PLAYER = "media_player.study"
OTHER = "media_player.lounge"


def snapshot(**attributes):
    attrs = dict(supported_features=1 | 2 | 4 | 8 | 16 | 32 | 4096 | 16384 | 32768 | 262144,
                 media_title="清晨", media_artist="小林", group_members=[PLAYER],
                 volume_level=0.1, media_position=60, media_duration=180)
    attrs.update(attributes)
    return dict(entity_id=PLAYER, state="playing", attributes=attrs)


class PlayerTransportTests(unittest.TestCase):
    def setUp(self):
        factory = self.enterContext(patch("urllib.request.build_opener"))
        self.request = factory.return_value.open
        self.ha = HomeAssistant("https://ha.example.org/proxy", "fixture")

    def test_reads_only_requested_player_without_changing_catalog_api(self):
        row = snapshot()
        self.request.return_value = io.BytesIO(json.dumps(row).encode())
        self.assertEqual(self.ha.player_state(PLAYER), row)
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, "https://ha.example.org/proxy/api/states/" + PLAYER)
        self.assertEqual(req.get_method(), "GET")
        with self.assertRaises(ValueError):
            self.ha.states([PLAYER])
        with self.assertRaises(ValueError):
            self.ha.service("media_player", "media_pause", [PLAYER], {})
        self.request.assert_called_once()

    def test_wrong_or_incomplete_state_rejected(self):
        for row in (None, {}, dict(snapshot(), entity_id=OTHER), dict(snapshot(), state=None),
                    dict(snapshot(), attributes=[])):
            self.request.return_value = io.BytesIO(json.dumps(row).encode())
            with self.assertRaises(HomeAssistantError):
                self.ha.player_state(PLAYER)

    def test_exact_service_and_single_target(self):
        self.request.return_value = io.BytesIO(b"[]")
        self.ha.player_service(PLAYER, "volume_set", {"volume_level": .05})
        self.request.assert_called_once()
        req = self.request.call_args.args[0]
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.full_url, "https://ha.example.org/proxy/api/services/media_player/volume_set")
        self.assertEqual(json.loads(req.data), {"entity_id": PLAYER, "volume_level": .05})

    def test_invalid_targets_services_and_fields_never_reach_ha(self):
        for target in ("all", "light.lamp", PLAYER + "," + OTHER, PLAYER + "?x", [PLAYER]):
            with self.assertRaises(ValueError):
                self.ha.player_state(target)
            with self.assertRaises(ValueError):
                self.ha.player_service(target, "media_pause", {})
        for service, data in [
                ("play_media", {}), ("media_pause", {"entity_id": OTHER}), ("media_stop", None),
                ("volume_set", {"volume_level": .25, "area_id": "everywhere"}),
                ("volume_set", {"volume_level": -1}), ("volume_set", {"volume_level": True}),
                ("volume_set", {"volume_level": 5}), ("volume_set", {"volume_level": float("nan")}),
                ("repeat_set", {"repeat": "random"}), ("shuffle_set", {"shuffle": 1}),
                ("volume_mute", {"is_volume_muted": "true"}), ("media_seek", {"seek_position": -1}),
                ("media_seek", {"seek_position": 86401}),
                ("media_seek", {"seek_position": float("inf")}), ("media_play", {"device_id": "any"})]:
            with self.subTest(service=service, data=data), self.assertRaises(ValueError):
                self.ha.player_service(PLAYER, service, data)
        self.request.assert_not_called()

    def test_uncertain_write_not_replayed(self):
        self.request.side_effect = [TimeoutError("fixture"), io.BytesIO(b"{}")]
        for count in (1, 2):
            with self.assertRaises(HomeAssistantError) as error:
                self.ha.player_service(PLAYER, "media_next_track", {})
            self.assertNotIn("fixture", str(error.exception))
            self.assertEqual(self.request.call_count, count)


class PlayerControlTests(unittest.TestCase):
    def setUp(self):
        self.home = Mock(spec=HomeAssistant)
        self.checked = Mock()

    def control(self, action, value=None, *, state=None, dry_run=False):
        return control_home(self.home, PLAYER, "书房音箱", state or snapshot(), action, value,
                            dry_run=dry_run, check=self.checked)

    def test_each_control_authorizes_once_and_writes_only_the_exact_parameter(self):
        for action, value, service, data in [
                ("pause", None, "media_pause", {}), ("resume", None, "media_play", {}),
                ("stop", None, "media_stop", {}), ("next", None, "media_next_track", {}),
                ("previous", None, "media_previous_track", {}),
                ("volume_set", 5, "volume_set", {"volume_level": 0.05}),
                ("volume_up", None, "volume_set", {"volume_level": 0.15}),
                ("volume_down", 6, "volume_set", {"volume_level": 0.04}),
                ("mute", None, "volume_mute", {"is_volume_muted": True}),
                ("unmute", None, "volume_mute", {"is_volume_muted": False}),
                ("forward", None, "media_seek", {"seek_position": 75}),
                ("backward", 10, "media_seek", {"seek_position": 50}),
                ("restart", None, "media_seek", {"seek_position": 0}),
                ("seek", 5, "media_seek", {"seek_position": 5}),
                ("repeat_one", None, "repeat_set", {"repeat": "one"}),
                ("repeat_all", None, "repeat_set", {"repeat": "all"}),
                ("shuffle", None, "shuffle_set", {"shuffle": True}),
                ("sequence", None, "shuffle_set", {"shuffle": False}),
                ("single", None, "repeat_set", {"repeat": "off"})]:
            with self.subTest(action=action):
                self.home.reset_mock()
                self.checked.reset_mock()
                state = snapshot()
                if action == "resume":
                    state["state"] = "paused"
                text = self.control(action, value, state=state)
                self.checked.assert_called_once_with()
                self.home.player_service.assert_called_once_with(PLAYER, service, data)
                self.assertIn("已提交", text)
                self.assertIn("书房音箱", text)
                if action == "single":
                    self.assertIn("关闭循环", text)
                if action == "sequence":
                    self.assertIn("关闭随机播放", text)

    def test_reads_and_preview_do_not_send(self):
        self.assertIn("播放", self.control("status"))
        self.assertIn("清晨", self.control("current"))
        self.assertIn("小林", self.control("current"))
        self.assertIn("10%", self.control("volume"))
        self.assertIn("预演", self.control("next", dry_run=True))
        self.assertIn("5%", self.control("volume_set", 5, dry_run=True))
        self.home.player_service.assert_not_called()

    def test_seek_adjusts_for_elapsed_time_only_during_playback(self):
        from datetime import datetime, timezone
        state = snapshot(media_position_updated_at="2026-01-01T10:00:00+08:00")
        with patch("ha_smart.ha_media.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 1, 1, 2, 0, 10, tzinfo=timezone.utc)
            self.control("backward", state=state)
            self.home.player_service.assert_called_once_with(PLAYER, "media_seek", {"seek_position": 55})
            state["state"] = "paused"
            self.control("backward", state=state)
            self.home.player_service.assert_called_with(PLAYER, "media_seek", {"seek_position": 45})

    def test_clamped_percentages_and_zero_volume(self):
        for action, current, expected in (("volume_up", .99, 1), ("volume_down", .03, 0)):
            self.control(action, state=snapshot(volume_level=current))
            self.home.player_service.assert_called_with(PLAYER, "volume_set", {"volume_level": expected})
        self.control("volume_set", 0)
        self.home.player_service.assert_called_with(PLAYER, "volume_set", {"volume_level": 0})

    def test_write_error_is_not_replayed_or_recorded_as_success(self):
        self.home.player_service.side_effect = HomeAssistantError("fixture")
        with self.assertRaisesRegex(PlanError, "未确认") as err:
            self.control("single")
        self.assertNotIn("fixture", str(err.exception))
        self.home.player_service.assert_called_once_with(PLAYER, "repeat_set", {"repeat": "off"})

    def test_bad_or_ambiguous_snapshot_never_writes(self):
        for row in [dict(snapshot(), entity_id=OTHER), dict(snapshot(), state="unknown"),
                    dict(snapshot(), state="unavailable"), dict(snapshot(), state="other"),
                    snapshot(group_members=[PLAYER, OTHER]), snapshot(group_members=[OTHER]),
                    snapshot(group_members="bad"), snapshot(entity_id=[OTHER]),
                    snapshot(supported_features=32), snapshot(supported_features=True),
                    snapshot(supported_features=-1)]:
            with self.subTest(row=row), self.assertRaises(PlanError):
                self.control("pause", state=row)
        self.home.player_service.assert_not_called()

    def test_no_guessing_capabilities_positions_or_values(self):
        for action, value, state in [
                ("restart", None, snapshot(supported_features=1)), ("volume_set", True, snapshot()),
                ("volume_set", -1, snapshot()), ("volume_set", 101, snapshot()), ("stop", 0, snapshot()),
                ("volume_down", None, snapshot(volume_level=None)), ("seek", 181, snapshot()),
                ("volume_up", -1, snapshot()), ("seek", -1, snapshot()), ("forward", 0, snapshot()),
                ("forward", 12, snapshot(media_position_updated_at="not-a-time")),
                ("seek", 86401, snapshot(media_duration=None)), ("backward", 86401, snapshot()),
                ("backward", None, snapshot(media_position=None)), ("toggle", None, snapshot())]:
            with self.subTest(action=action, value=value), self.assertRaises(PlanError):
                self.control(action, value, state=state)
        self.home.player_service.assert_not_called()

    def test_cancel_before_write(self):
        self.checked.side_effect = PlanError("已取消")
        with self.assertRaisesRegex(PlanError, "已取消"):
            self.control("next")
        self.home.player_service.assert_not_called()
