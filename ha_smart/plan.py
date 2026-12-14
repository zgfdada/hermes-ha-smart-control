"""Bind a structured intent to permitted entities, then execute with live checks."""
import math
import re
import time
from copy import deepcopy


class Accepted(str):
    """The controller acknowledged a request. This does not prove audible playback."""


class PlanError(ValueError):
    """The instruction could not be verified or completed."""


_ID = re.compile(r"(light|climate)\.[a-z0-9_]+")
_ALLOWED = {"on": "light", "off": "light", "temperature": "climate", "query": None}
_SERVICE = {"on": "turn_on", "off": "turn_off", "temperature": "set_temperature"}
_INVALID = "无法核实操作或设备范围，请检查指令和设备目录。"
_STALE = "设备名称或分组已改变，请刷新目录后重新确认。"
_TEMP = "请检查设备支持的目标温度、范围和调节步长。"
_MISSING = {"unavailable": "不可用", "unknown": "状态未知"}
_LIGHTS = {"on": "已开", "off": "已关", **_MISSING}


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


def _expand(ids, index, domain):
    """Resolve a selector to distinct leaves without consulting current state."""
    targets, leaves, visiting = {}, [], set()

    def expand(eid, domain):
        _require(isinstance(eid, str) and _ID.fullmatch(eid) and eid in index)
        kind = eid.partition(".")[0]
        _require(domain in (None, kind) and eid not in visiting)
        if eid in targets:
            return
        row = index[eid]
        _require(row["entity_id"] == eid)
        members = row.get("members", [])
        _require(isinstance(members, list) and isinstance(row.get("name"), str) and row["name"])
        targets[eid] = deepcopy(row)
        if members:
            visiting.add(eid)
            for child in members:
                expand(child, kind)
            visiting.remove(eid)
        else:
            leaves.append(eid)

    for eid in ids:
        expand(eid, domain)
    return targets, leaves


def _bind_action(action, index):
    _require(isinstance(action, dict))
    op, ids = action.get("op"), action.get("ids")
    _require(isinstance(op, str) and op in _ALLOWED)
    keys = {"op", "ids", "value"} if op == "temperature" else {"op", "ids"}
    _require(set(action) - {"number", "background"} == keys and isinstance(ids, list) and ids)
    targets, leaves = _expand(ids, index, _ALLOWED[op])
    # Older saved intents have no count or background. Validate the full scope
    # before checking availability or skipping already satisfied targets.
    number = action.get("number")
    if number is not None:
        _require(type(number) is int and number > 0 and number == len(leaves),
                 "指定数量与匹配的设备数量不一致，请确认目标。本次未执行。")
    background = action.get("background", [])
    _require(isinstance(background, list))
    if background:
        _, excluded = _expand(background, index, None)
        _require(set(leaves).isdisjoint(excluded),
                 "要操作的范围包含仅作说明的设备，请确认目标。本次未执行。")
    result = {"op": op, "ids": leaves, "targets": targets}
    if op == "temperature":
        for eid in leaves:
            _check_temperature(action["value"], targets[eid])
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
        _require(isinstance(state, str) and state and isinstance(attrs, dict),
                 "有设备离线或状态未知。")
        _require((attrs.get("friendly_name") or eid) == row["name"], _STALE)
        # An empty live group cannot be treated as an ordinary leaf target.
        members = attrs.get("entity_id", [])
        _require("entity_id" not in attrs or members, _STALE)
        _require(isinstance(members, list) and all(isinstance(m, str) for m in members)
                 and set(members) == set(row.get("members", [])), _STALE)
        if not members and eid.startswith("light."):
            _require(state in _LIGHTS, "灯光状态无法确认。")
        if not members and step["op"] == "temperature" and state not in _MISSING:
            _check_temperature(step["value"], attrs)


def _validate(plan):
    _require(isinstance(plan, list) and plan)
    for step in plan:
        targets = step["targets"]
        intent = {k: v for k, v in step.items() if k != "targets"}
        intent["ids"] = list(targets)
        _require(step == _bind_action(intent, targets))


def _snapshot(plan, ha, *, read_only, trace):
    """Only expose verified leaves. A mixed plan still fails closed before any write."""
    ids = list(dict.fromkeys(eid for step in plan for eid in step["targets"]))
    states = ha.states(ids)
    for step in plan:
        _check_live(step, states)
    if trace is not None:
        trace.update({eid: states[eid]["state"] for step in plan for eid in step["ids"]
                      if eid.startswith("light.")})
    if not read_only:
        _require(all(states[eid]["state"] not in _MISSING for eid in ids),
                 "有设备离线或状态未知。")
    return states


def inspect_lights(plan: list[dict], ha) -> dict[str, str]:
    """Read the exact leaves of a bound lighting plan without replaying its actions."""
    try:
        _validate(plan)
        _require(all(eid.startswith("light.") for step in plan for eid in step["targets"]))
        trace = {}
        _snapshot(plan, ha, read_only=True, trace=trace)
        return trace
    except PlanError:
        raise
    except Exception:
        raise PlanError("未能核实灯光状态，请检查设备目录和连接。") from None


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
        counts = {key: 0 for key in _LIGHTS}
        for eid in lights:
            counts[states[eid]["state"]] += 1
        parts.append(f"{len(lights)} 盏灯中 {counts['on']} 盏开，{counts['off']} 盏关")
        parts.extend(f"{counts[key]} 盏{word}" for key, word in _MISSING.items() if counts[key])
    else:
        for eid in lights:
            parts.append(targets[eid]["name"] + _LIGHTS[states[eid]["state"]])
    modes = {"cool": "制冷", "heat": "制热", "auto": "自动", "fan_only": "送风",
             "off": "已关闭", "dry": "除湿", "heat_cool": "冷暖自动"}
    for eid in ids:
        if eid.startswith("climate."):
            if states[eid]["state"] in _MISSING:
                parts.append(targets[eid]["name"] + _MISSING[states[eid]["state"]])
                continue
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


def execute(plan: list[dict], ha, *, dry_run: bool, sleep=time.sleep, trace=None) -> str:
    """Execute a fresh bind() result. Retry reads only, never service calls."""
    issued = False
    try:
        _require(type(dry_run) is bool)
        _validate(plan)
        read_only = all(step["op"] == "query" for step in plan)
        states = _snapshot(plan, ha, read_only=read_only, trace=trace)

        replies = []
        for pos, step in enumerate(plan):
            # A previous action may have changed the state, even in the same room.
            if pos and not dry_run:
                states = _snapshot([step], ha, read_only=read_only, trace=trace)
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
                    states = _snapshot([step], ha, read_only=False, trace=trace)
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
