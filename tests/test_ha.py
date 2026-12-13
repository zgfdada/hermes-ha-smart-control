"""协议和目录同步使用内存夹具，无需 HA 实例、令牌或网络。"""

import io
import json
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ha_smart.ha import HomeAssistant, HomeAssistantError


def state(eid, value="off", **attributes):
    return {"entity_id": eid, "state": value, "attributes": attributes}


class FakeSocket:
    def __init__(self):
        self.sent = []
        self.closed = False
        self.protocol = SimpleNamespace(uri="wss://ha.example.org/proxy/api/websocket")
        self.timeouts = []
        self.batch_error = None
        self.responses = {
            "config/area_registry/list": [
                {"area_id": "west", "name": "西区"},
                {"area_id": "east", "name": "东区"},
            ],
            "config/device_registry/list": [
                {"id": "d", "area_id": "east", "name": "Lamp", "name_by_user": "阅读灯"},
                {"id": "ignored", "disabled_by": "user"},
            ],
            "config/entity_registry/list": [
                {"entity_id": "light.desk", "device_id": "d", "aliases": ["书桌", "书桌"]},
                {"entity_id": "light.pair", "device_id": "d", "area_id": "west"},
                {"entity_id": "light.night", "hidden_by": "user"},
                {"entity_id": "light.old", "disabled_by": "integration"},
                {"entity_id": "light.disabled", "device_id": "ignored"},
                {"entity_id": "sensor.outside"},
                {"entity_id": "climate.studio", "area_id": "east"},
            ],
            "config/entity_registry/get_entries": {},
            "get_states": [
                state("light.desk", "on", friendly_name="桌灯", brightness=113),
                state("light.pair", entity_id=["light.desk"]),
                state("light.night"), state("light.old"), state("light.disabled"),
                state("sensor.outside"), state("light.unregistered"),
                state("climate.studio", "heat", min_temp=7, max_temp=32, temperature=19),
            ],
        }

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def recv(self, timeout=None):
        self.timeouts.append(timeout)
        if not self.sent:
            return '{"type":"auth_required"}'
        request = self.sent[-1]
        if request["type"] == "auth":
            return '{"type":"auth_ok"}'
        if request["type"] == "config/entity_registry/get":
            return json.dumps({
                "type": "result", "id": request["id"], "success": True,
                "result": {"entity_id": request["entity_id"], "aliases": ["虚构别称"]},
            })
        if request["type"] == "config/entity_registry/get_entries":
            if self.batch_error:
                return json.dumps({
                    "type": "result", "id": request["id"], "success": False,
                    "error": {"code": self.batch_error, "message": "test-only"},
                })
            for eid in request["entity_ids"]:
                self.responses[request["type"]].setdefault(eid, {"entity_id": eid, "aliases": []})
        return json.dumps({
            "type": "result", "id": request["id"], "success": True,
            "result": self.responses[request["type"]],
        })

    def close(self):
        self.closed = True


class HomeAssistantTests(unittest.TestCase):
    def setUp(self):
        self.socket = FakeSocket()
        self.connect = Mock(return_value=self.socket)
        modules = {
            "websockets.sync.client": SimpleNamespace(connect=self.connect),
            "websockets.uri": SimpleNamespace(parse_uri=lambda uri: uri),
        }
        self.enterContext(patch.dict(sys.modules, modules))
        factory = self.enterContext(patch("urllib.request.build_opener"))
        self.request = factory.return_value.open
        self.ha = HomeAssistant("https://ha.example.org/proxy/", "test-only", timeout=4)

    def test_registry_join_preserves_only_metadata(self):
        rows = {r["entity_id"]: r for r in self.ha.catalog()}
        self.assertEqual(set(rows), {"light.desk", "light.pair", "climate.studio"})
        self.assertEqual(rows["light.desk"], {
            "entity_id": "light.desk", "name": "桌灯", "area": "东区",
            "device": "阅读灯", "aliases": ["书桌"], "members": [],
            "min_temp": None, "max_temp": None,
        })
        self.assertEqual(rows["light.pair"]["area"], "西区")
        self.assertEqual(rows["light.pair"]["members"], ["light.desk"])
        self.assertEqual(rows["climate.studio"]["min_temp"], 7)
        self.assertEqual(rows["climate.studio"]["max_temp"], 32)
        self.assertNotIn("temperature", rows["climate.studio"])
        self.assertTrue(self.socket.closed)
        self.assertEqual(self.connect.call_args.args[0], "wss://ha.example.org/proxy/api/websocket")
        options = self.connect.call_args.kwargs
        self.assertIsNone(options["proxy"])
        self.assertEqual(options["open_timeout"], 4)
        self.assertEqual(options["close_timeout"], 4)
        self.assertTrue(self.socket.timeouts)
        self.assertEqual(set(self.socket.timeouts), {4})
        self.assertEqual(self.socket.sent[0], {"type": "auth", "access_token": "test-only"})

    def test_registry_permission_or_protocol_failure_is_not_an_empty_success(self):
        for bad in [{"type": "auth_invalid"}, {"type": "result", "id": 100, "success": True},
                    {"type": "result", "id": 1, "success": False, "error": {"message": "test-only"}}]:
            with self.subTest(bad=bad):
                self.socket.closed = False
                self.socket.recv = Mock(side_effect=[
                    '{"type":"auth_required"}', '{"type":"auth_ok"}', json.dumps(bad)
                ])
                with self.assertRaises(HomeAssistantError) as err:
                    self.ha.catalog()
                self.assertNotIn("test-only", str(err.exception))
                self.assertTrue(self.socket.closed)

    def test_live_snapshot_filters_unrequested_entities_and_does_not_cache(self):
        self.request.side_effect = [
            io.BytesIO(json.dumps([state("light.desk", value), state("sensor.private")]).encode())
            for value in ("on", "off")
        ]
        for value in ("on", "off"):
            self.assertEqual(self.ha.states(["light.desk"]), {
                "light.desk": {"state": value, "attributes": {}}
            })
        self.assertEqual(self.request.call_count, 2)
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, "https://ha.example.org/proxy/api/states")
        self.assertEqual(req.get_method(), "GET")

    def test_missing_state_raises(self):
        self.request.return_value = io.BytesIO(b"[]")
        with self.assertRaises(HomeAssistantError):
            self.ha.states(["light.missing"])

    def test_batch_and_temperature(self):
        self.request.side_effect = [io.BytesIO(b"[]"), io.BytesIO(b"[]")]
        ids = ["light.desk", "light.hall"]
        self.ha.service("light", "turn_on", ids, {})
        req = self.request.call_args.args[0]
        self.assertEqual(req.full_url, "https://ha.example.org/proxy/api/services/light/turn_on")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(json.loads(req.data), {"entity_id": ids})
        self.assertEqual(req.get_header("Authorization"), "Bearer test-only")
        self.ha.service("climate", "set_temperature", ["climate.studio"], {"temperature": 22.5})
        self.assertEqual(json.loads(self.request.call_args.args[0].data), {
            "entity_id": ["climate.studio"], "temperature": 22.5,
        })

    def test_invalid_targets_and_extra_arguments_are_blocked(self):
        for args in [
            ("light", "turn_off", [], {}),
            ("light", "turn_on", ["all"], {}),
            ("light", "turn_on", ["light.desk,light.hall"], {}),
            ("light", "turn_on", ["light.desk"], {"area_id": "west"}),
            ("light", "turn_on", ["light.desk"], {"entity_id": "all"}),
            ("light", "turn_on", ["switch.desk"], {}),
            ("light", "toggle", ["light.desk"], {}),
            ("climate", "set_temperature", ["climate.studio"], {"temperature": True}),
            ("climate", "set_temperature", ["climate.studio"], {"temperature": float("nan")}),
            ("climate", "set_temperature", ["climate.studio"], {"temperature": 20, "hvac_mode": "heat"}),
        ]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.ha.service(*args)
        self.request.assert_not_called()

    def test_timeout_does_not_replay_or_disclose_credentials(self):
        self.request.side_effect = TimeoutError("test-only")
        with self.assertRaises(HomeAssistantError) as err:
            self.ha.service("light", "turn_off", ["light.desk"], {})
        self.request.assert_called_once()
        self.assertNotIn("test-only", str(err.exception))

    def test_reject_unsafe_connection_options(self):
        for url in ["file:///tmp", "https://user@ha.example.org", "https://ha.example.org/?q=a"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                HomeAssistant(url, "test-only")
        with self.assertRaises(ValueError):
            HomeAssistant("https://ha.example.org", "test-only\r\nX-Header: value")

    def test_partial_registry_requires_extended_lookup_for_aliases(self):
        del self.socket.responses["config/entity_registry/list"][0]["aliases"]
        self.socket.responses["config/entity_registry/get_entries"]["light.desk"] = {
            "entity_id": "light.desk", "aliases": [None, "台灯", "阅读", "台灯"],
        }
        rows = {r["entity_id"]: r for r in self.ha.catalog()}
        self.assertEqual(rows["light.desk"]["aliases"], ["台灯", "阅读"])
        extended = self.socket.sent[-1]
        self.assertEqual(extended["type"], "config/entity_registry/get_entries")
        self.assertEqual(set(extended["entity_ids"]), {"light.desk", "light.pair", "climate.studio"})

    def test_redirect_is_rejected_before_credentials(self):
        self.socket.protocol.uri = "wss://other.example.org/proxy/api/websocket"
        with self.assertRaises(HomeAssistantError):
            self.ha.catalog()
        self.assertEqual(self.socket.sent, [])
        self.assertTrue(self.socket.closed)

    def test_legacy_alias_lookup_uses_individual_requests(self):
        self.socket.batch_error = "unknown_command"
        rows = {r["entity_id"]: r for r in self.ha.catalog()}
        self.assertEqual(rows["light.pair"]["aliases"], ["虚构别称"])
        self.assertEqual(rows["light.desk"]["aliases"], ["书桌"])
        self.assertEqual(self.socket.sent[-1]["type"], "config/entity_registry/get")

    def test_alias_permission_failure_is_not_retried(self):
        self.socket.batch_error = "unauthorized"
        with self.assertRaises(HomeAssistantError):
            self.ha.catalog()
        self.assertEqual(self.socket.sent[-1]["type"], "config/entity_registry/get_entries")
        self.assertTrue(self.socket.closed)

    def test_socket_timeout_is_sanitized_and_closed(self):
        self.socket.recv = Mock(side_effect=['{"type":"auth_required"}', TimeoutError("test-only")])
        with self.assertRaises(HomeAssistantError) as err:
            self.ha.catalog()
        self.assertNotIn("test-only", str(err.exception))
        self.assertTrue(self.socket.closed)
