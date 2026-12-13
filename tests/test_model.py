"""Only virtual fixtures and simulated HTTP responses."""

import io
import json
import math
import unittest
from unittest.mock import patch
from urllib.request import HTTPRedirectHandler

from ha_smart.model import Model, ModelError

ROOT = "https://provider.example/v1/"
CATALOG = [
    dict(entity_id="light.fixture_a", name="阅读灯", area="阅览区", aliases=["书灯"],
         device="一号台灯", members=[], state="secret-state", token="secret-token"),
    dict(entity_id="light.fixture_b", name="吊灯", area="休息区"),
    dict(entity_id="light.fixture_set", name="灯组", members=["light.fixture_a", "light.fixture_b"]),
    dict(entity_id="climate.fixture_c", name="空调", min_temp=16, max_temp=30),
]


def reply(text, **changes):
    envelope = {
        "status": "completed", "error": None,
        "output": [
            {"type": "reasoning", "summary": []},
            {"type": "message", "status": "completed", "role": "assistant", "content": [
                {"type": "output_text", "text": text}
            ]},
        ],
    }
    envelope.update(changes)
    return io.BytesIO(json.dumps(envelope).encode())


def answer(mode="control", actions=None, remember=True):
    return json.dumps({
        "mode": mode, "remember": remember,
        "actions": [{"op": "on", "ids": ["e1"]}] if actions is None else actions,
    })


class ModelTests(unittest.TestCase):
    def setUp(self):
        mocked = patch("ha_smart.model.build_opener")
        self.builder = mocked.start()
        self.addCleanup(mocked.stop)
        self.open = self.builder.return_value.open
        self.model = Model(ROOT, "fixture-secret", "example-model")

    def test_one_request_for_all_actions_and_no_dynamic_data(self):
        self.open.return_value = reply(answer(actions=[
            {"op": "off", "ids": ["e2", "e1"]},
            {"op": "temperature", "ids": ["e4"], "value": 20.5},
            {"op": "query", "ids": ["e3"]},
        ]))
        result = self.model("把灯关了，空调调至二十度半，再看看灯组", CATALOG)
        self.assertEqual(result["actions"], [
            {"op": "off", "ids": ["light.fixture_b", "light.fixture_a"]},
            {"op": "temperature", "ids": ["climate.fixture_c"], "value": 20.5},
            {"op": "query", "ids": ["light.fixture_set"]},
        ])
        self.open.assert_called_once()
        req = self.open.call_args.args[0]
        self.assertEqual(req.full_url, ROOT + "responses")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(self.open.call_args.kwargs["timeout"], 9)
        self.assertEqual(req.get_header("Authorization"), "Bearer fixture-secret")
        obj = json.loads(req.data)
        self.assertEqual(obj["model"], "example-model")
        self.assertIs(obj["store"], False)
        self.assertFalse(obj.get("tools"))
        self.assertFalse(obj.get("stream"))
        self.assertIn("书灯", obj["input"])
        group = json.loads(obj["input"])["catalog"]["e3"]
        self.assertEqual(group["members"], ["e1", "e2"])
        for secret in ("secret-state", "secret-token", "fixture-secret", "fixture_a"):
            self.assertNotIn(secret, req.data.decode())

    def test_normal_modes(self):
        for mode in ("native", "clarify"):
            self.open.return_value = reply(answer(mode, [], remember=False))
            self.assertEqual(self.model("有意思", CATALOG),
                             {"mode": mode, "actions": [], "remember": False})
        self.open.return_value = reply(answer("query", [{"op": "query", "ids": ["e4"]}], False))
        result = self.model("空调状态怎样，别记住", CATALOG)
        self.assertFalse(result["remember"])
        self.assertEqual(result["actions"][0]["ids"], ["climate.fixture_c"])

    def test_rejects_bad_actions_and_invalid_json(self):
        on = {"op": "on", "ids": ["e1"]}
        for text in (
            answer("query", [on]), answer("native", [on]), answer("clarify", [on]),
            answer("other", [on]), answer("control", []), answer("control", [on], "true"),
            answer(actions=[dict(on, op="toggle")]), answer(actions=[dict(on, ids=[])]),
            answer(actions=[dict(on, ids=["e1", "e1"])]),
            answer(actions=[dict(on, ids=["e9"])]), answer(actions=[dict(on, ids=["light.fixture_b"])]),
            answer(actions=[dict(on, service="script.turn_on")]), answer(actions=[dict(on, ids=["e4"])]),
            answer(actions=[dict(on, op="query")]), answer(actions=[dict(on, value=1)]),
            answer(actions=[{"op":"temperature", "ids":["e4"], "value": True}]),
            answer(actions=[{"op":"temperature", "ids":["e4"], "value": math.inf}]),
            answer(actions=[{"op":"temperature", "ids":["e4"], "value": math.nan}]),
            answer().replace('"mode":', '"mode":"query","mode":'), "bad output", "[]",
        ):
            with self.subTest(text=text):
                self.open.return_value = reply(text)
                with self.assertRaises(ModelError):
                    self.model("测试", CATALOG)

    def test_rejects_incomplete_refusal_and_tool_calls(self):
        for metadata in [
            {"status": "incomplete"}, {"error": {"message": "fake-secret"}},
            {"output": [{"type": "function_call"}]},
            {"output": [{"type": "message", "content": [{"type": "refusal"}]}]},
            {"output": []},
        ]:
            self.open.return_value = reply(answer(), **metadata)
            with self.assertRaises(ModelError):
                self.model("测试", CATALOG)

    def test_no_retry_or_error_detail(self):
        self.open.side_effect = TimeoutError("fixture-secret test-utterance")
        with self.assertRaises(ModelError) as caught:
            self.model("test-utterance", CATALOG)
        self.assertNotIn("fixture-secret", str(caught.exception))
        self.assertNotIn("test-utterance", str(caught.exception))
        self.open.assert_called_once()

    def test_redirect_handler_refuses(self):
        self.open.return_value = reply(answer())
        self.model("测试", CATALOG)
        redirect = next(arg for arg in self.builder.call_args.args if isinstance(arg, HTTPRedirectHandler))
        self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, "https://elsewhere.example"))

    def test_invalid_settings_or_catalog_do_not_send(self):
        for url in ("http://remote.example/v1", "https://user@provider.example",
                    "https://provider.example?secret", "file:///test", "https://bad\nhost/"):
            with self.assertRaises(ModelError):
                Model(url, "example", "example")
        for timeout in (0, math.nan, math.inf, -1):
            with self.assertRaises(ModelError):
                Model(ROOT, "example", "example", timeout)
        for catalog in (CATALOG[:1]*2, [dict(CATALOG[0],name={"secret":"data"})]):
            with self.assertRaises(ModelError):
                self.model("测试", catalog)
        self.open.assert_not_called()
        Model("http://localhost:9000/v1", "example", "example")

    def test_partial_and_nested_groups_are_not_offered(self):
        rows = [CATALOG[0], CATALOG[2], dict(entity_id="light.parent", name="父组",
                                             members=["light.fixture_set"])]
        self.open.return_value = reply(answer())
        self.model("试灯", rows)
        sent = json.loads(json.loads(self.open.call_args.args[0].data)["input"])
        self.assertEqual(list(sent["catalog"]), ["e1"])
        for code in ("e2", "e3"):
            self.open.return_value = reply(answer(actions=[{"op":"on", "ids":[code]}]))
            with self.assertRaises(ModelError):
                self.model("试灯", rows)

    def test_tool_call_and_text_cannot_be_combined(self):
        message = json.loads(reply(answer()).getvalue())["output"][1]
        for extra in (message, {"type": "function_call"}):
            self.open.return_value = reply("", output=[message, extra])
            with self.assertRaises(ModelError):
                self.model("试灯", CATALOG)

    def test_model_boundaries_reset_for_each_turn(self):
        for row in CATALOG[:2]:
            self.open.return_value = reply(answer())
            selected = self.model("试灯", [row])
            self.assertEqual(selected["actions"][0]["ids"], [row["entity_id"]])
