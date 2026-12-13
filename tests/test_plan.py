"""只使用内存中的虚构设备。"""
from copy import deepcopy
from unittest import TestCase

from ha_smart.plan import PlanError, bind, execute, inspect_lights


A, B, C = "light.a", "light.b", "light.c"
PAIR, ALL, AC = "light.pair", "light.all", "climate.cooler"


def item(eid, label, *members):
    return dict(entity_id=eid, name=label, area="示例房间", device="", aliases=[],
                members=list(members), min_temp=16 if eid == AC else None,
                max_temp=30 if eid == AC else None)


SAMPLE = [
    item(A, "灯甲"), item(B, "灯乙"), item(C, "灯丙"),
    item(PAIR, "双灯", A, B), item(ALL, "灯组", PAIR, C), item(AC, "空调"),
]


def step(op, *ids, **params):
    return dict(op=op, ids=list(ids), **params)


class ExampleHA:
    def __init__(self):
        self.live = {}
        self.calls = []
        self.pending = None
        self.delay = 0
        for row in SAMPLE:
            eid = row["entity_id"]
            attrs = {"friendly_name": row["name"]}
            if row["members"]:
                attrs["entity_id"] = list(row["members"])
            if eid == AC:
                attrs.update(temperature=22, min_temp=16, max_temp=30,
                             supported_features=1, target_temp_step=0.5)
            self.live[eid] = dict(state="cool" if eid == AC else "off", attributes=attrs)

    def states(self, ids):
        if self.pending:
            if self.delay:
                self.delay -= 1
            else:
                service, chosen, data = self.pending
                for eid in chosen:
                    if service == "set_temperature":
                        self.live[eid]["attributes"]["temperature"] = data["temperature"]
                    else:
                        self.live[eid]["state"] = service.removeprefix("turn_")
                self.pending = None
        return {key: deepcopy(self.live[key]) for key in ids if key in self.live}

    def service(self, domain, service, ids, data):
        self.calls.append((domain, service, list(ids), data))
        self.pending = service, list(ids), data


class PlanTests(TestCase):
    def setUp(self):
        self.ha = ExampleHA()

    def run_steps(self, *steps, dry_run=False):
        result = bind({"actions": list(steps)}, SAMPLE)
        return execute(result, self.ha, dry_run=dry_run, sleep=lambda _: None)

    def test_nested_group_expands_once_and_steps_keep_order(self):
        self.ha.live[B]["state"] = "on"
        self.run_steps(step("on", ALL, A), step("off", PAIR), step("on", B))
        self.assertEqual(self.ha.calls, [
            ("light", "turn_on", [A, C], {}),
            ("light", "turn_off", [A, B], {}),
            ("light", "turn_on", [B], {}),
        ])

    def test_explicit_count_uses_distinct_leaves_before_filtering(self):
        for state in ("off", "on", "unavailable"):
            self.ha.live[C]["state"] = state
            with self.subTest(state=state), self.assertRaisesRegex(PlanError, "数量"):
                self.run_steps(step("on", A), step("off", ALL, number=2))
        self.assertEqual(self.ha.calls, [])
        self.ha.live[C]["state"] = "on"
        self.ha.live[B]["state"] = "on"
        self.run_steps(step("off", PAIR, A, number=2, background=[C]))
        self.assertEqual(self.ha.calls, [("light", "turn_off", [B], {})])
        self.assertEqual(self.ha.live[C]["state"], "on")

    def test_count_and_background_fields_are_closed(self):
        for number in (True, False, 0, -1, 1.0, "1"):
            with self.subTest(number=number), self.assertRaises(PlanError):
                self.run_steps(step("on", A, number=number))
        for background in (None, C, [None], ["light.missing"], [A], [PAIR], [ALL]):
            with self.subTest(background=background), self.assertRaises(PlanError):
                self.run_steps(step("on", A, C, number=2, background=background))
        with self.assertRaises(PlanError):
            self.run_steps(step("on", ALL, number=3, background=[A]))
        self.assertFalse(self.ha.calls)
        self.run_steps(step("on", C, number=None, background=[PAIR]))
        self.assertEqual(self.ha.calls[0][2], [C])

    def test_snapshot_for_rejected_write_and_read_only_follow_up(self):
        self.ha.live[A]["state"] = "unavailable"
        self.ha.live[B]["state"] = "unknown"
        plan = bind({"actions": [step("on", ALL)]}, SAMPLE)
        trace = {}
        with self.assertRaises(PlanError):
            execute(plan, self.ha, dry_run=False, trace=trace)
        self.assertEqual(trace, {A: "unavailable", B: "unknown", C: "off"})
        reply = self.run_steps(step("query", ALL))
        self.assertIn("灯甲不可用", reply)
        self.assertIn("灯乙状态未知", reply)
        self.assertIn("灯丙已关", reply)
        self.ha.live[A]["state"] = "on"
        self.assertEqual(inspect_lights(plan, self.ha), {A: "on", B: "unknown", C: "off"})
        self.assertEqual(trace[A], "unavailable")
        self.assertEqual(self.ha.calls, [])

    def test_trace_records_final_states_and_omits_group_ids(self):
        plan = bind({"actions": [step("on", ALL), step("off", B)]}, SAMPLE)
        trace = {}
        execute(plan, self.ha, dry_run=False, trace=trace)
        self.assertEqual(trace, {A: "on", B: "off", C: "on"})

    def test_inspection_rejects_mixed_domain_stale_and_forged_targets(self):
        mixed = bind({"actions": [step("query", A, AC)]}, SAMPLE)
        with self.assertRaises(PlanError):
            inspect_lights(mixed, self.ha)
        for issue in ("renamed", "changed", "forged", "missing"):
            self.ha = ExampleHA()
            plan = bind({"actions": [step("on", PAIR)]}, SAMPLE)
            self.ha.live[B]["state"] = "unavailable"
            if issue == "renamed":
                self.ha.live[B]["attributes"]["friendly_name"] = "已改名"
            elif issue == "changed":
                self.ha.live[PAIR]["attributes"]["entity_id"].append(C)
            elif issue == "forged":
                plan[0]["ids"] = [C]
            else:
                del self.ha.live[A]
            with self.subTest(issue=issue), self.assertRaises(PlanError):
                inspect_lights(plan, self.ha)
            trace = {}
            with self.assertRaises(PlanError):
                execute(plan, self.ha, dry_run=False, trace=trace)
            self.assertFalse(trace)
            self.assertFalse(self.ha.calls)

    def test_offline_query_in_a_mixed_plan_still_blocks_all_writes(self):
        self.ha.live[A]["state"] = "unavailable"
        with self.assertRaises(PlanError):
            self.run_steps(step("on", B), step("query", A))
        self.assertFalse(self.ha.calls)

    def test_large_read_only_counts_do_not_treat_missing_state_as_off(self):
        d, e = "light.d", "light.e"
        rows = SAMPLE + [item(d, "灯丁"), item(e, "灯戊")]
        self.ha.live[d] = dict(state="unknown", attributes={"friendly_name": "灯丁"})
        self.ha.live[e] = dict(state="unavailable", attributes={"friendly_name": "灯戊"})
        self.ha.live[A]["state"] = "on"
        plan = bind({"actions": [step("query", ALL, d, e)]}, rows)
        reply = execute(plan, self.ha, dry_run=False)
        for part in ("5 盏灯", "1 盏开", "2 盏关", "1 盏不可用", "1 盏状态未知"):
            self.assertIn(part, reply)
        self.assertFalse(self.ha.calls)

    def test_read_only_and_simulation(self):
        reply = self.run_steps(step("query", A, AC))
        for word in ("灯甲", "关", "空调", "22"):
            self.assertIn(word, reply)
        reply = self.run_steps(step("on", ALL), step("temperature", AC, value=20), dry_run=True)
        self.assertIn("模拟", reply)
        self.assertIn("20", reply)
        self.assertEqual(self.ha.calls, [])

    def test_already_in_target_state(self):
        self.run_steps(step("off", ALL), step("temperature", AC, value=22))
        self.assertEqual(self.ha.calls, [])

    def test_set_temperature_and_verify_with_delayed_update(self):
        self.ha.delay = 1
        self.run_steps(step("temperature", AC, value=23.5))
        self.assertEqual(self.ha.calls, [("climate", "set_temperature", [AC], {"temperature": 23.5})])
        self.assertEqual(self.ha.live[AC]["attributes"]["temperature"], 23.5)

    def test_intent_is_closed_and_numeric(self):
        for action in (None, {}, step("off"), step("on", "light.outside"),
                       step("toggle", A), step("off", AC), step("temperature", A, value=21),
                       step("on", A, value=True), step("off", A, service="toggle"),
                       step("temperature", AC), {"op": "query", "ids": A},
                       *[step("temperature", AC, value=x) for x in
                         (15, 31, 10**400, True, None, "22", float("nan"), float("inf"))]):
            with self.subTest(action=action), self.assertRaises(PlanError):
                self.run_steps(action)
        self.assertEqual(self.ha.calls, [])

    def test_invalid_catalog_group(self):
        for members in ((ALL,), ("light.unknown",), (AC,), (PAIR,), ("switch.plug",)):
            with self.subTest(members=members), self.assertRaises(PlanError):
                rows = [r for r in SAMPLE if r["entity_id"] != PAIR] + [item(PAIR, "双灯", *members)]
                bind({"actions": [step("on", ALL)]}, rows)

    def test_preflight_validates_every_step_before_writing(self):
        for issue in ("name", "extra", "removed", "new_group", "offline", "missing", "unknown"):
            self.ha = ExampleHA()
            if issue == "name":
                self.ha.live[A]["attributes"]["friendly_name"] = "不同设备"
            elif issue == "extra":
                self.ha.live[PAIR]["attributes"]["entity_id"].append(C)
            elif issue == "removed":
                self.ha.live[PAIR]["attributes"]["entity_id"].pop()
            elif issue == "new_group":
                self.ha.live[B]["attributes"]["entity_id"] = [C]
            elif issue == "missing":
                del self.ha.live[B]
            else:
                self.ha.live[B]["state"] = "unavailable" if issue == "offline" else "unknown"
            with self.subTest(issue=issue), self.assertRaises(PlanError):
                self.run_steps(step("on", C), step("on", PAIR))
            self.assertEqual(self.ha.calls, [])

    def test_runtime_temperature_limits(self):
        for key, value in (("min_temp", 24), ("max_temp", 19), ("target_temp_step", 1),
                           ("supported_features", 0), ("min_temp", None)):
            self.ha = ExampleHA()
            self.ha.live[AC]["attributes"][key] = value
            with self.subTest(key=key), self.assertRaises(PlanError):
                self.run_steps(step("on", C), step("temperature", AC, value=21.5))
            self.assertEqual(self.ha.calls, [])

    def test_write_failure_or_unconfirmed_never_reissues(self):
        for fault in ("timeout", "unchanged", "changed"):
            self.ha = ExampleHA()
            send = self.ha.service

            def unreliable(*args):
                send(*args)
                if fault == "timeout":
                    raise RuntimeError("sensitive exception")
                if fault == "unchanged":
                    self.ha.pending = None
                if fault == "changed":
                    self.ha.live[PAIR]["attributes"]["entity_id"].append(C)

            self.ha.service = unreliable
            with self.subTest(fault=fault), self.assertRaises(PlanError) as error:
                self.run_steps(step("on", PAIR), step("on", C))
            self.assertNotIn("sensitive exception", str(error.exception))
            self.assertEqual(len(self.ha.calls), 1)

    def test_each_step_rechecks_its_own_scope(self):
        send = self.ha.service

        def change_second_target(*args):
            send(*args)
            self.ha.live[C]["attributes"]["friendly_name"] = "灯丁"

        self.ha.service = change_second_target
        with self.assertRaises(PlanError):
            self.run_steps(step("on", PAIR), step("on", C))
        self.assertEqual(len(self.ha.calls), 1)


    def test_empty_group_or_forged_target_cannot_be_controlled_as_a_leaf(self):
        plan = bind({"actions": [step("on", A)]}, SAMPLE)
        self.ha.live[A]["attributes"]["entity_id"] = []
        with self.assertRaises(PlanError):
            execute(plan, self.ha, dry_run=False)
        del self.ha.live[A]["attributes"]["entity_id"]
        plan[0]["ids"] = [B]
        with self.assertRaises(PlanError):
            execute(plan, self.ha, dry_run=False)
        self.assertEqual(self.ha.calls, [])

    def test_failed_reader_does_not_expose_transport_errors(self):
        def broken(_ids):
            raise ConnectionError("details only for local transport")

        self.ha.states = broken
        with self.assertRaises(PlanError) as error:
            self.run_steps(step("on", PAIR))
        self.assertNotIn("details only", str(error.exception))
        with self.assertRaises(PlanError) as error:
            inspect_lights(bind({"actions": [step("query", PAIR)]}, SAMPLE), self.ha)
        self.assertNotIn("details only", str(error.exception))
        self.assertEqual(self.ha.calls, [])

    def test_invalid_flags_and_unexpected_keys_are_rejected(self):
        for intent in (None, {}, {"actions": []}, {"actions": [step("on", A)], "unsafe": True}):
            with self.subTest(intent=intent), self.assertRaises(PlanError):
                bind(intent, SAMPLE)
        plan = bind({"actions": [step("on", A)]}, SAMPLE)
        with self.assertRaises(PlanError):
            execute(plan, self.ha, dry_run=None)
        self.assertEqual(self.ha.calls, [])
