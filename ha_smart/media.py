"""Resolve one player from explicit permissions, conversation and live state."""
import re
import threading
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass

from .ha import HomeAssistantError
from .ha_media import HA_OPS, control_home
from .plan import Accepted, PlanError
from .songloft import control_speaker, speaker_state


SPEAKER = "@songloft"
_LIMITS = {"volume_set": (0, 100), "volume_up": (1, 100), "volume_down": (1, 100),
           "seek": (0, 14400), "forward": (1, 14400), "backward": (1, 14400)}
_STEPS = {"volume_up": 5, "volume_down": 5, "forward": 15, "backward": 15}
_ACTIONS = set(HA_OPS) | {"volume", "current", "status", "volume_missing"}
_ACTIVE = {"on", "idle", "playing", "paused", "buffering"}


class PlayerSessions:
    """Local queue hints only. Never persist URLs, credentials or observed player states."""
    def __init__(self):
        self._lock = threading.Lock()
        self._songs = OrderedDict()

    def save(self, thread, auth, payload):
        if not all(thread):
            return
        with self._lock:
            self._songs.pop(thread, None)
            if payload:
                hint = {key: payload.get(key) for key in ("song_id", "artist", "direct")}
                self._songs[thread] = (auth, hint)
                if len(self._songs) > 256:
                    self._songs.popitem(last=False)

    def get(self, thread, auth):
        with self._lock:
            revision, hint = self._songs.get(thread, (None, None))
            if revision != auth:
                self._songs.pop(thread, None)
                return None
            return dict(hint)


@dataclass(frozen=True)
class PlayerRef:
    key: str
    action: str
    value: int | None = None
    choices: tuple = ()


class PlayerChoice(PlayerRef):
    """A pending player choice, consumed at most once."""


def directory(cfg):
    if not cfg.media.enabled:
        return {}
    names = dict(cfg.media.players)
    if cfg.songloft.enabled:
        linked = names.pop(cfg.media.speaker_entity, ())
        names[SPEAKER] = tuple(dict.fromkeys((*cfg.media.speaker_names, *linked)))
    return names


def valid(request, names):
    if set(request) != {"mode", "action", "target", "value", "actions", "remember"}:
        return False
    action, value, target = request["action"], request["value"], request["target"]
    if (not names or request["mode"] != "music_control" or request["actions"] != []
            or request["remember"] is not False or not isinstance(action, str)
            or action not in _ACTIONS or not isinstance(target, str) or target and target not in names):
        return False
    if value is None:
        return action not in _LIMITS or action in _STEPS
    return (type(value) is int and action in _LIMITS
            and _LIMITS[action][0] <= value <= _LIMITS[action][1])


def _norm(s):
    return "".join(unicodedata.normalize("NFKC", s).casefold().split())


def _spoken_number(word):
    if word.isascii():
        return int(word)
    if word == "一百":
        return 100
    digits = "零一二三四五六七八九"
    word = word.replace("两", "二")
    if "十" in word:
        high, low = word.split("十", 1)
        if len(high) <= 1 and len(low) <= 1 and "十" not in low:
            return (digits.index(high) if high else 1) * 10 + (digits.index(low) if low else 0)
    if len(word) == 1 and word in digits:
        return digits.index(word)
    return -1


def _spoken_players(text, names):
    """Keep the longest matching name at each position, preserving shared aliases."""
    words = _norm(text)
    by_name = {}
    for key, group in names.items():
        for alias in group:
            by_name.setdefault(_norm(alias), set()).add(key)
    pattern = "|".join(re.escape(s) for s in sorted(by_name, key=len, reverse=True))
    return {key for m in re.finditer(pattern, words) for key in by_name[m.group()]}


_VERIFY = "语音识别到 50%，还没有调整。你要的是 5% 还是 50%？"


def _volume_request(text, action, value, prior, voice):
    # Keep corrections in the order actually spoken. A bare percentage needs a volume turn.
    words = _norm(text)
    if re.search(r"负|[-−](百分之)?\d|[0-9零一二三四五六七八九十][.点][0-9零一二三四五六七八九十]|还是|或者|不要", words):
        return "请说出一个明确的整数音量，未执行。"
    words = re.sub(r"一点[儿点]?|一些|一下", "", words)
    if action == "volume_set" and not re.search(r"音量|音箱|音响|声音|声量|响度|大声|小声|volume", words) and not (
            prior and prior.action.startswith("volume")):
        return "请说明要调整哪个设备的音量。"
    number = r"(?<!\d)[0-9]{1,4}(?!\d)|一百|[零一二两三四五六七八九十]+"
    parts = re.findall(number, words)
    if "不是" in words:
        before, after = words.rsplit("不是", 1)
        old, new = re.findall(number, before), re.findall(number, after)
        if len(new) == 1 and old:
            parts = [new[0], old[-1]]
        elif len(new) != 2:
            return "请再确认要调整的数值。"
    if action in ("volume_up", "volume_down"):
        if (parts and _spoken_number(parts[-1]) != value or not parts and value != _STEPS[action]):
            raise PlanError("没有核实音量变化幅度，请再说一次。")
        if voice and value == 50:
            return "识别到调整 50 个百分点，未执行。请直接说出目标音量。"
        return ""
    if not parts:
        return "请说出 0 到 100 之间的整数音量。"
    levels = [_spoken_number(s) for s in parts]
    if levels[-1] != value or ("不是" in words and len(levels) < 2):
        return "没有核实音量数值，请再说一次。"
    if "不是" in words and prior and prior.value is not None and prior.value != levels[-2]:
        return "原音量与上次指令不符，请重新说明。"
    if voice and value == 50 and not (
            prior and prior.action == "volume_verify" and "不是" not in words):
        return _VERIFY
    return ""


def _resolve(live, action, recent):
    active = [k for k, s in live.items() if s["state"] in _ACTIVE]
    playing = [k for k in active if live[k]["state"] in ("playing", "buffering")]
    paused = [k for k in active if live[k]["state"] == "paused"]
    if action == "resume":
        pool = paused
    elif action == "pause":
        pool = playing or paused
    elif action == "unmute":
        pool = [k for k in active if live[k]["attributes"].get("is_volume_muted") is True]
    else:
        pool = playing or paused
    if not pool and (action.startswith("volume") or action in ("mute", "unmute", "status", "current")):
        pool = active
    if recent in pool:
        return [recent]
    return pool


def control(cfg, home, text, request, *, prior, recent, voice, check, playback, save,
            smart=None, queue_owner="", port_factory=None):
    names = directory(cfg)
    if not valid(request, [n for group in names.values() for n in group]):
        raise PlanError("无法核实播放器或操作，本次未执行。")
    action, target = request["action"], request["target"]
    value = request["value"] if request["value"] is not None else _STEPS.get(action)
    choices = list(names)
    mentioned = _spoken_players(text, names)
    if len(mentioned) > 1:
        raise PlanError("请用唯一名称指定一台播放器，本次未执行。")
    if target:
        if _norm(target) not in _norm(text):
            raise PlanError("请明确指定播放器。")
        choices = [k for k in choices if target in names[k] and k in mentioned]
    elif mentioned:
        choices = list(mentioned)
    queued = (smart and smart.owns(queue_owner) and not (prior or mentioned or target)
              and action in ("next", "previous", "pause", "stop")
              and SPEAKER in choices and (recent in (None, SPEAKER) or action in ("next", "previous")))
    if queued:
        choices = [SPEAKER]
        if not cfg.dry_run and action in ("pause", "stop"):
            check()
            smart.interrupt(action)
    choosing = bool(prior and prior.choices)
    name_only = False
    if choosing:
        name_only = any(_norm(text).strip("，。！,.!") == _norm(name)
                        for k in mentioned for name in names[k])
        if (not mentioned or action != prior.action or
                value != prior.value and (name_only or action != "volume_set")):
            raise PlanError("请重新说明播放器及操作。")
        choices = [k for k in choices if k in prior.choices]
    elif prior:
        choices = [k for k in choices if k == prior.key]
    if not choices:
        raise PlanError("播放器和引用的设备不一致，未操作其他设备。")
    live = {}
    linked = cfg.media.speaker_entity
    for key in choices:
        check()
        try:
            if key == SPEAKER:
                state = speaker_state(cfg.songloft, check=check)
                if linked:
                    check()
                    physical = home.player_state(linked)
                    attrs = physical["attributes"]
                    if attrs.get("group_members", []) not in ([], [linked]) or "entity_id" in attrs:
                        raise PlanError("关联音箱属于组合播放，本次未执行。")
                    state["attributes"]["is_volume_muted"] = attrs.get("is_volume_muted")
            else:
                state = home.player_state(key)
        except HomeAssistantError:
            raise PlanError("无法核实播放器状态，请明确设备后重试。") from None
        live[key] = state
    if not (prior or mentioned or queued):
        choices = _resolve(live, action, recent)
    if not choices:
        return "没有找到符合当前播放状态的设备，请说明要控制哪一台。", None
    if action in ("volume_set", "volume_up", "volume_down") and not name_only:
        issue = _volume_request(text, action, value, prior, voice)
        if issue:
            if len(choices) != 1:
                return "请同时说明播放器名称和目标音量，本次未执行。", None
            verify = issue == _VERIFY
            return issue, PlayerRef(choices[0], "volume_verify" if verify else "volume_missing",
                                    50 if verify else None)
    if len(choices) > 1:
        labels = "、".join(names[k][0] for k in choices)
        return f"请说明要控制哪一台，{labels}？", PlayerChoice("", action, value, tuple(choices))
    key, = choices
    label = names[key][0]
    if live[key]["state"] not in _ACTIVE:
        return f"{label}当前不可用，未操作其他设备。", None
    anchor = PlayerRef(key, action, value)
    if action == "volume_missing":
        return f"{label}音量要调到百分之几？", anchor
    if key != SPEAKER and action == "resume" and live[key]["state"] != "paused":
        return f"{label}没有可继续的暂停内容。", None
    if key != SPEAKER and action == "pause" and live[key]["state"] == "paused":
        return f"{label}已暂停。", anchor
    if key == SPEAKER and action not in ("mute", "unmute"):
        if smart and not cfg.dry_run:
            check()
            if action in ("next", "previous") and smart.current:
                result = smart.move(queue_owner, action, port_factory(cfg.songloft, check, on_play=save))
                if result is not None:
                    return result, anchor
            smart.interrupt(action)
        callbacks = {"on_resume": lambda: smart.resumed(queue_owner)} if smart and action == "resume" else {}
        result = control_speaker(cfg.songloft, action, value, dry_run=cfg.dry_run, check=check,
                                 playback=playback, on_play=save, **callbacks)
    else:
        if key == SPEAKER and not linked:
            return "静音需要先关联同一台音箱的 HA 实体。", None
        result = control_home(home, linked if key == SPEAKER else key, label,
                              physical if key == SPEAKER else live[key], action, value,
                              dry_run=cfg.dry_run, check=check)
        if not cfg.dry_run:
            result = Accepted(result)
    return result, anchor
