"""Bind a structured intent to permitted entities, then execute with live checks."""
import math
import re
import time
from copy import deepcopy


class PlanError(ValueError):
    """The instruction could not be verified or completed."""


_ID = re.compile(r"(light|climate)\.[a-z0-9_]+")
_ALLOWED = {"on": "light", "off": "light", "temperature": "climate", "query": None}
_SERVICE = {"on": "turn_on", "off": "turn_off", "temperature": "set_temperature"}
_INVALID = "无法核实操作或设备范围，请检查指令和设备目录。"
_STALE = "设备名称或分组已改变，请刷新目录后重新确认。"
_TEMP = "请检查设备支持的目标温度、范围和调节步长。"


def _require(ok, message=_INVALID):
    if not ok:
        raise PlanError(message)


def _number(value):
    return type(value) in (float, int) and -1e308 < value < 1e308


def _check_temperature(value, attrs):
    low, high = attrs.get("min_temp"), attrs.get("max_temp")
    _require(_number(low) and _number(high) and _number(value) and low <= value <= high, _TEMP)
    # HA's TARGET_TEMPERATURE bit distinguishes a single set point from a range.
    features = attrs.get("supported_features")
    if features is not None:
        _require(type(features) is int and features >= 0 and features & 1, _TEMP)
    step = attrs.get("target_temp_step")
    if step is not None:
        _require(_number(step) and step > 0, _TEMP)
        units = (value - low) / step
        _require(math.isfinite(units) and abs(units - round(units)) < 1e-7, _TEMP)


def _bind_action(action, index):
    _require(isinstance(action, dict))
    op, ids = action.get("op"), action.get("ids")
    _require(isinstance(op, str) and op in _ALLOWED)
    keys = {"op", "ids", "value"} if op == "temperature" else {"op", "ids"}
    _require(set(action) == keys and isinstance(ids, list) and ids)
    targets, leaves, visiting = {}, [], set()

    def expand(eid, domain):
        _require(isinstance(eid, str) and _ID.fullmatch(eid) and eid in index)
        kind = eid.partition(".")[0]
        _require(domain in (None, kind) and eid not in visiting)
        if eid in targets:
            return
        row = index[eid]
        members = row.get("members", [])
        _require(isinstance(members, list) and isinstance(row.get("name"), str) and row["name"])
        targets[eid] = deepcopy(row)
        if members:
            visiting.add(eid)
            for child in members:
                expand(child, kind)
            visiting.remove(eid)
        else:
            if op == "temperature":
                _check_temperature(action["value"], row)
            leaves.append(eid)

    for eid in ids:
        expand(eid, _ALLOWED[op])
    result = {"op": op, "ids": leaves, "targets": targets}
    if op == "temperature":
        result["value"] = action["value"]
    return result


def bind(intent: dict, catalog: list[dict]) -> list[dict]:
    """The caller supplies only the static catalog authorized for this actor."""
    _require(isinstance(intent, dict) and set(intent) == {"actions"})
    actions = intent["actions"]
    _require(isinstance(actions, list) and actions and isinstance(catalog, list))
    index = {}
    for row in catalog:
        _require(isinstance(row, dict) and isinstance(row.get("entity_id"), str))
        _require(row["entity_id"] not in index)
        index[row["entity_id"]] = row
    try:
        return [_bind_action(action, index) for action in actions]
    except RecursionError:
        raise PlanError(_INVALID) from None


def _check_live(step, states):
    for eid, row in step["targets"].items():
        item = states.get(eid)
        _require(isinstance(item, dict), "有设备未找到，请检查设备目录。")
        state, attrs = item.get("state"), item.get("attributes")
        _require(isinstance(state, str) and state not in ("", "unknown", "unavailable")
                 and isinstance(attrs, dict), "有设备离线或状态未知。")
        _require((attrs.get("friendly_name") or eid) == row["name"], _STALE)
        # An empty live group cannot be treated as an ordinary leaf target.
        members = attrs.get("entity_id", [])
        _require("entity_id" not in attrs or members, _STALE)
        _require(isinstance(members, list) and all(isinstance(m, str) for m in members)
                 and set(members) == set(row.get("members", [])), _STALE)
        if not members and eid.startswith("light."):
            _require(state in ("on", "off"), "灯光状态无法确认。")
        if not members and step["op"] == "temperature":
            _check_temperature(step["value"], attrs)


def _pending(step, states):
    if step["op"] == "temperature":
        def done(eid):
            value = states[eid]["attributes"].get("temperature")
            return _number(value) and math.isclose(value, step["value"], rel_tol=0, abs_tol=1e-6)
    else:
        def done(eid):
            return states[eid]["state"] == step["op"]
    return [eid for eid in step["ids"] if not done(eid)]


def _describe(step, states):
    ids, targets = step["ids"], step["targets"]
    lights = [eid for eid in ids if eid.startswith("light.")]
    parts = []
    if len(lights) > 4:
        count = sum(states[eid]["state"] == "on" for eid in lights)
        parts.append(f"{len(lights)} 盏灯中 {count} 盏开，{len(lights) - count} 盏关")
    else:
        for eid in lights:
            status = "开" if states[eid]["state"] == "on" else "关"
            parts.append(f"{targets[eid]['name']}已{status}")
    modes = {"cool": "制冷", "heat": "制热", "auto": "自动", "fan_only": "送风",
             "off": "已关闭", "dry": "除湿", "heat_cool": "冷暖自动"}
    for eid in ids:
        if eid.startswith("climate."):
            attrs = states[eid]["attributes"]
            text = targets[eid]["name"] + modes.get(states[eid]["state"], "模式未知")
            for key, label in (("current_temperature", "当前"), ("temperature", "设定")):
                if _number(attrs.get(key)):
                    text += f"，{label}{attrs[key]:g} 度"
            parts.append(text)
    return "，".join(parts)


def _summary(step, dry_run):
    names = [step["targets"][eid]["name"] for eid in step["ids"]]
    if len(names) <= 4 or dry_run:
        target = "、".join(names)
    else:
        target = f"{len(names)} 台温控设备" if step["op"] == "temperature" else f"{len(names)} 盏灯"
    if step["op"] == "temperature":
        action = f"设为 {step['value']:g} 度"
    else:
        action = "开启" if step["op"] == "on" else "关闭"
    return target + ("将" if dry_run else "已") + action


def execute(plan: list[dict], ha, *, dry_run: bool, sleep=time.sleep) -> str:
    """Execute a fresh bind() result. Retry reads only, never service calls."""
    issued = False
    try:
        _require(type(dry_run) is bool and isinstance(plan, list) and plan)
        # Revalidate the operation and leaves before issuing any HA call.
        for step in plan:
            targets = step["targets"]
            intent = {k: v for k, v in step.items() if k != "targets"}
            intent["ids"] = list(targets)
            _require(step == _bind_action(intent, targets))
        all_ids = list(dict.fromkeys(eid for step in plan for eid in step["targets"]))
        states = ha.states(all_ids)
        for step in plan:
            _check_live(step, states)

        replies = []
        for pos, step in enumerate(plan):
            # A previous action may have changed the state, even in the same room.
            ids = list(step["targets"])
            if pos and not dry_run:
                states = ha.states(ids)
                _check_live(step, states)
            op = step["op"]
            if op == "query":
                replies.append(_describe(step, states))
                continue

            pending = _pending(step, states)
            if pending and not dry_run:
                data = {"temperature": step["value"]} if op == "temperature" else {}
                issued = True
                ha.service(_ALLOWED[op], _SERVICE[op], pending, data)
                for wait in (0, 0.2, 0.5, 1.0):
                    if wait:
                        sleep(wait)
                    states = ha.states(ids)
                    _check_live(step, states)
                    if not _pending(step, states):
                        break
                else:
                    raise PlanError("读回的状态没有达到目标。")
            replies.append(_summary(step, dry_run))
        return ("模拟执行，未控制设备。" if dry_run else "") + "。".join(replies) + "。"
    except Exception as exc:
        # Transport errors can contain credentials. Do not echo them to users.
        if issued:
            raise PlanError("已下发操作，未能确认全部结果。请先核对设备状态，避免重复执行。") from None
        if isinstance(exc, PlanError):
            raise
        raise PlanError("未能核实设备状态，本次没有执行操作。") from None
