"""Translate an authorized, single-player request to one HA service call."""

import math
from datetime import datetime, timezone

from .ha import HomeAssistantError, _player_id
from .plan import PlanError


# Capability, fixed service, and user-facing operation. No toggle or group services.
HA_OPS = {
    "pause": (1, "media_pause", "暂停播放"),
    "resume": (16384, "media_play", "继续播放"),
    "stop": (4096, "media_stop", "停止播放"),
    "previous": (16, "media_previous_track", "切换到上一首"),
    "next": (32, "media_next_track", "切换到下一首"),
    "volume_set": (4, "volume_set", "设置音量"),
    "volume_up": (4, "volume_set", "调高音量"),
    "volume_down": (4, "volume_set", "调低音量"),
    "mute": (8, "volume_mute", "静音"),
    "unmute": (8, "volume_mute", "取消静音"),
    "forward": (2, "media_seek", "快进"),
    "backward": (2, "media_seek", "快退"),
    "restart": (2, "media_seek", "从头播放"),
    "seek": (2, "media_seek", "跳转进度"),
    "repeat_one": (262144, "repeat_set", "单曲循环"),
    "repeat_all": (262144, "repeat_set", "列表循环"),
    "single": (262144, "repeat_set", "关闭循环"),
    "shuffle": (32768, "shuffle_set", "随机播放"),
    "sequence": (32768, "shuffle_set", "关闭随机播放"),
}
_STATE = {"on": "已开机", "idle": "空闲", "playing": "正在播放", "paused": "已暂停",
          "buffering": "正在缓冲", "standby": "待机", "off": "已关机",
          "unknown": "状态未知", "unavailable": "不可用"}


def _require(ok, reason="无法核实播放器或操作参数，本次未执行。"):
    if not ok:
        raise PlanError(reason)


def _level(attrs):
    level = attrs.get("volume_level")
    _require(type(level) in (float, int) and 0 <= level <= 1, "播放器没有报告有效音量。")
    return round(level * 100)


def _position(attrs, playing, action, value):
    if action == "restart":
        _require(value is None)
        return 0
    duration = attrs.get("media_duration")
    if duration is not None:
        _require(type(duration) in (float, int) and 0 < duration < math.inf)
    if action == "seek":
        _require(type(value) is int and 0 <= value <= 86400)
        _require(duration is None or value < duration, "目标进度超出了节目时长，本次未执行。")
        return value

    step = 15 if value is None else value
    _require(type(step) is int and 0 < step <= 86400)
    position = attrs.get("media_position")
    _require(type(position) in (float, int) and 0 <= position < math.inf, "播放器未报告当前进度。")
    # HA reports the position at the last update, not necessarily at request time.
    updated = attrs.get("media_position_updated_at")
    if playing and updated is not None:
        try:
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(updated)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            raise PlanError("无法核实当前播放进度，本次未执行。") from None
        position += max(0, elapsed)
    _require(duration is None or position < duration, "播放进度已过期，请重新查询。")
    target = max(0, int(position) + (step if action == "forward" else -step))
    _require(target <= 86400 and (duration is None or target < duration),
             "目标进度超出了可跳转范围，本次未执行。")
    return target


def _command(action, value, attrs, playing):
    feature, service, summary = HA_OPS[action]
    bits = attrs.get("supported_features")
    _require(type(bits) is int and bits >= 0 and bits & feature,
             f"播放器未声明支持{summary}，本次未执行。")
    data = {}
    if service == "volume_set":
        if action == "volume_set":
            _require(type(value) is int and 0 <= value <= 100)
            level = value
        else:
            step = 5 if value is None else value
            _require(type(step) is int and 0 < step <= 100)
            level = min(100, max(0, _level(attrs) + (step if action == "volume_up" else -step)))
        data["volume_level"] = level / 100
        summary = f"音量设为 {level}%"
    elif service == "media_seek":
        target = _position(attrs, playing, action, value)
        data["seek_position"] = target
        summary = f"播放进度调整至 {target} 秒"
    else:
        _require(value is None)
        if service == "volume_mute":
            data["is_volume_muted"] = action == "mute"
        elif service == "shuffle_set":
            data["shuffle"] = action == "shuffle"
        elif service == "repeat_set":
            data["repeat"] = {"repeat_one": "one", "repeat_all": "all", "single": "off"}[action]
    return service, data, summary


def control_home(home, entity_id, label, state, action, value, *, dry_run, check) -> str:
    """Use the exact live snapshot selected by the caller, without any cached target."""
    try:
        _player_id(entity_id)
    except ValueError as exc:
        raise PlanError(str(exc)) from None
    _require(isinstance(state, dict) and state.get("entity_id") == entity_id
             and isinstance(state.get("attributes"), dict) and isinstance(state.get("state"), str))
    attrs, status = state["attributes"], state["state"]
    _require(isinstance(action, str) and type(dry_run) is bool)
    if action in ("status", "current", "volume"):
        _require(value is None)
        if action == "status" or status not in ("playing", "paused", "buffering", "on", "idle"):
            return f"{label}{_STATE.get(status, '状态未知')}。"
        if action == "volume":
            muted = "，已静音" if attrs.get("is_volume_muted") is True else ""
            return f"{label}音量 {_level(attrs)}%{muted}。"
        if status in ("on", "idle"):
            return f"{label}当前没有播放。"
        details = [s for s in (attrs.get("media_title"), attrs.get("media_artist"))
                   if isinstance(s, str) and s.strip() and s.isprintable() and "://" not in s]
        return f"{label}{_STATE[status]}，{'，'.join(details) or '未报告曲目信息'}。"

    _require(action in HA_OPS)
    _require(status in ("playing", "paused", "buffering", "on", "idle"),
             f"{label}{_STATE.get(status, '状态未知')}，本次未执行。")
    _require(attrs.get("group_members", []) in ([], [entity_id]) and "entity_id" not in attrs,
             "无法确认是独立播放器，本次未执行。")
    service, data, summary = _command(action, value, attrs, status == "playing")
    if dry_run:
        return f"预演，{label}将执行{summary}，未操作设备。"
    check()
    try:
        home.player_service(entity_id, service, data)
    except HomeAssistantError:
        raise PlanError(f"{label}操作结果未确认，请先核对状态。") from None
    return f"已提交{label}{summary}。"
