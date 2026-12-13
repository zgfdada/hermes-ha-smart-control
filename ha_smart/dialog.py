"""Short-lived lighting references. No raw messages or HA attributes are retained."""
import threading
import time
from dataclasses import dataclass

from .plan import PlanError, bind, inspect_lights

_READ_SECONDS = 2 * 60 * 60
_WRITE_SECONDS = 10 * 60
_LIMIT = 256
_STATUS = {"on": "开启", "off": "关闭", "unknown": "状态未知", "unavailable": "不可用"}
_ASK = "无法确定上次指的是哪些灯，请明确说出房间、灯具和操作。本次未执行。"


class Dialog:
    """The gateway serializes commands. Consume a reference until the turn is verified."""

    def __init__(self):
        self._recent = {}
        self._lock = threading.Lock()

    def take(self, key, revision):
        with self._lock:
            recent = self._recent.pop(key, None)
        if (recent and recent.revision == revision
                and 0 <= time.monotonic() - recent.created < _READ_SECONDS):
            return recent
        return None

    def put(self, key, recent):
        if not recent:
            return
        with self._lock:
            now = time.monotonic()
            for other, value in list(self._recent.items()):
                if now - value.created >= _READ_SECONDS:
                    del self._recent[other]
            if len(self._recent) >= _LIMIT:
                del self._recent[next(iter(self._recent))]
            self._recent[key] = recent


def _describe(step, states):
    names = {eid: step["targets"][eid]["name"] for eid in states}
    if len(set(names.values())) != len(names):
        names = {eid: step["targets"][eid]["area"] + name for eid, name in names.items()}
    return "，".join("、".join(names[eid] for eid, value in states.items() if value == code)
                    + label for code, label in _STATUS.items() if code in states.values())


@dataclass(frozen=True)
class Snapshot:
    revision: str
    created: float
    selectors: tuple
    observed: dict
    outcome: str

    @classmethod
    def capture(cls, revision, intent, plan, trace, outcome):
        # A partial plan, a climate step or a changed identity cannot be an anchor.
        if len(plan) != 1 or not trace or set(plan[0]["ids"]) != trace.keys():
            return None
        return cls(revision, time.monotonic(), tuple(intent["actions"][0]["ids"]),
                   dict(trace), outcome)

    def _selection(self, answer):
        op, ref = answer.get("op"), answer.get("ref")
        if op not in ("on", "off", "query") or ref not in ("one", "all", "failed"):
            raise PlanError(_ASK)
        ids = list(self.observed)
        if ref == "one" and len(ids) != 1:
            raise PlanError(_ASK)
        if ref == "failed":
            # A transport failure does not tell us which devices actually changed.
            ids = [eid for eid in ids if self.observed[eid] in ("unknown", "unavailable")]
            if not ids or self.outcome == "unconfirmed":
                raise PlanError(_ASK)
        number = answer.get("number")
        if number is not None and (type(number) is not int or number != len(ids)):
            raise PlanError("指定数量与上次的设备数量不一致。请明确目标，本次未执行。")
        return ids

    def _rebind(self, rows):
        plan = bind({"actions": [{"op": "query", "ids": list(self.selectors)}]}, rows)
        if set(plan[0]["ids"]) != self.observed.keys():
            raise PlanError(_ASK)
        return plan

    def control(self, answer, rows):
        self._selection(answer)
        if (not 0 <= time.monotonic() - self.created < _WRITE_SECONDS
                or answer["ref"] == "failed" or self.outcome in ("blocked", "unconfirmed")):
            raise PlanError(_ASK)
        # A group with the same size may have different members. Verify the IDs
        # now and retain its original selectors for the live execution checks.
        self._rebind(rows)
        return {"actions": [{"op": answer["op"], "ids": list(self.selectors),
                             "number": len(self.observed)}]}

    def report(self, answer, rows, home):
        reference = answer["mode"] == "context"
        ids = self._selection(answer) if reference else list(self.observed)
        plan = self._rebind(rows)
        current = inspect_lights(plan, home)
        live = "当前复查，" + _describe(plan[0], {eid: current[eid] for eid in ids}) + "。"
        if reference:
            # A subset cannot safely reuse group selectors for a later "all".
            return live, self if len(ids) == len(self.observed) else None
        intro = f"上次涉及 {len(ids)} 盏灯。"
        if self.outcome == "unconfirmed":
            intro += "操作已下发，结果未确认，没有重复执行。"
        else:
            if self.outcome == "blocked":
                intro += "上次操作未执行。"
            elif self.outcome == "preview":
                intro += "上次仅作预演。"
            intro += "当时查到" + _describe(plan[0], self.observed) + "。"
        if answer["mode"] == "explain" and (
                self.outcome in ("blocked", "unconfirmed")
                or any(state in ("unavailable", "unknown") for state in self.observed.values())):
            live += "仅凭这些状态无法判断断电、网络或设备故障。"
        return intro + live, self


def follow_up(previous, answer, rows, home):
    """Return a reply or intent plus the snapshot safe to retain after a read."""
    if (not isinstance(previous, Snapshot)
            or not 0 <= time.monotonic() - previous.created < _READ_SECONDS):
        raise PlanError(_ASK)
    if answer["mode"] == "context" and answer.get("op") != "query":
        return previous.control(answer, rows), None
    return previous.report(answer, rows, home)
