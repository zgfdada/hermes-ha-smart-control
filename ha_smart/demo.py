"""Deterministic offline example. No network, profile, credentials or connected devices."""
import tempfile
from dataclasses import replace
from pathlib import Path

from .config import Config
from .engine import run
from .history import History
from .store import Store

EXAMPLES = ("关掉书房的灯，再打开玄关灯", "书房熄灯，玄关点亮", "玄关灯开着吗")


class FakeHome:
    def __init__(self):
        self.devices = {
            eid: dict(entity_id=eid, area=area, name=name, device="", members=[], aliases=[],
                      min_temp=None, max_temp=None)
            for eid, area, name in (
                ("light.reading", "书房", "阅读灯"),
                ("light.desk", "书房", "桌灯"),
                ("light.hall", "玄关", "壁灯"),
            )
        }
        self.reset()

    def reset(self):
        self.values = {"light.reading": "on", "light.desk": "on", "light.hall": "off"}
        self.writes = []

    def catalog(self):
        return [dict(row, state="never-persist-this", brightness=42) for row in self.devices.values()]

    def states(self, ids):
        return {key: {"state": self.values[key],
                      "attributes": {"friendly_name": self.devices[key]["name"]}} for key in ids}

    def service(self, domain, op, ids, data):
        self.writes.append((op, ids))
        self.values.update(dict.fromkeys(ids, op.removeprefix("turn_")))


def interpret(text, rows):
    if text in EXAMPLES[:2]:
        return {"mode": "control", "remember": True, "actions": [
            {"op": "off", "ids": ["light.desk", "light.reading"]},
            {"op": "on", "ids": ["light.hall"]},
        ]}
    if text == EXAMPLES[2]:
        return {"mode": "query", "remember": True,
                "actions": [{"op": "query", "ids": ["light.hall"]}]}
    return {"mode": "clarify", "remember": False, "actions": []}


def demo():
    home = FakeHome()
    cfg = Config(url="http://localhost:8123", entities=tuple(home.devices), dry_run=False)
    with tempfile.TemporaryDirectory(prefix="ha-smart-demo-") as directory:
        db = Store(Path(directory) / "index.sqlite3")
        print("离线演示 · 虚拟家庭与模拟模型")
        for enabled in (True, False):
            print("context =", str(enabled).lower())
            history = History()
            for text in [EXAMPLES[0], EXAMPLES[0], EXAMPLES[1], EXAMPLES[2]]:
                if text == EXAMPLES[0]:
                    home.reset()
                calls = []

                def infer(sentence, rows, **data):
                    calls.append(len(data.get("history", [])))
                    result = interpret(sentence, rows)
                    if "history" in data:
                        result["reference_turn"] = 0
                    return result

                result = run(db, replace(cfg, context=enabled), home, infer, text, f"demo-{enabled}",
                             session_key="demo", history=history)
                print(f"{text} → {result.reply} 模拟解析 {len(calls)} 次，历史 {sum(calls)} 轮，"
                      f"学习 {result.learned}")
