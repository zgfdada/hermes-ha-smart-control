"""One classification on cache miss, deterministic execution, verified learning."""
import logging
import time
from dataclasses import dataclass

from .plan import PlanError, bind, execute
from .store import digest, learnable

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Result:
    reply: str
    hit: bool = False
    learned: bool = False
    native: bool = False


def scope(cfg):
    return digest([1, cfg.url, cfg.areas, cfg.entities, cfg.aliases])


def sync(db, cfg, home):
    rows = {}
    for row in home.catalog():
        eid = row["entity_id"]
        if cfg.areas and row["area"] not in cfg.areas:
            continue
        if cfg.entities and eid not in cfg.entities:
            continue
        if eid in rows:
            raise ValueError("设备 ID 重复")
        aliases = sorted(set(row["aliases"]) | set(cfg.aliases.get(eid, [])))
        rows[eid] = dict(row, aliases=aliases, members=sorted(row["members"]))
    # Reject the entire group instead of silently turning an excluded set into a partial one.
    while True:
        incomplete = [key for key, r in rows.items() if not set(r["members"]) <= rows.keys()]
        if not incomplete:
            break
        for key in incomplete:
            del rows[key]
    return db.replace(rows.values(), scope(cfg))


def ready(db, cfg, home):
    meta = db.metadata()
    if not meta or meta[0] != scope(cfg) or not 0 <= time.time()-meta[2] < cfg.refresh_hours*3600:
        sync(db, cfg, home)
    return db.catalog(scope(cfg))


def run(db, cfg, home, infer, text, owner, *, request_id="", cancel=None, check_config=None):
    """Call only for an authorized principal. The CLI forces preview for every invocation."""
    def check():
        if cancel is not None and cancel.is_set():
            raise PlanError("本次请求已中止，请检查设备状态。")

    check()
    if not owner or not text.strip():
        raise PlanError("缺少可信身份或指令。")
    if request_id and not db.claim(owner, request_id):
        return Result("重复消息已忽略，请核对上次结果。")
    revision, rows = ready(db, cfg, home)
    check()
    cached = db.lookup(owner, text, revision) if cfg.learn else None
    hit = cached is not None
    if not hit:
        answer = infer(text, rows)
        check()
        mode = answer["mode"]
        if mode == "native" and not answer.get("actions"):
            return Result("请描述要查询或控制的家居设备。", native=True)
        if mode == "clarify":
            return Result("请说明具体房间、设备和操作，本次未执行。")
        if mode not in ("control", "query"):
            raise PlanError("无法核实操作。")
        intent = {"actions": answer["actions"]}
        if mode == "query" and any(step.get("op") != "query" for step in intent["actions"]):
            raise PlanError("查询不能控制设备。")
        remember = answer.get("remember") is True
    else:
        intent = cached
        remember = False
    plan = bind(intent, rows)

    class CheckedHome:
        def states(self, ids):
            check()
            return home.states(ids)

        def service(self, domain, service, ids, data):
            check()
            if cfg.dry_run or db.metadata()[1] != revision:
                raise PlanError("配置发生变化，请重新确认。")
            if check_config is not None:
                check_config()
            check()
            home.service(domain, service, ids, data)

    reply = execute(plan, CheckedHome(), dry_run=cfg.dry_run)
    stored = False
    if (cfg.learn and not cfg.dry_run and remember and learnable(text)
            and not (cancel and cancel.is_set())):
        try:
            stored = db.remember(owner, text, revision, intent)
        except Exception:
            # A cache write failure is never a reason to run the operation again.
            log.warning("Command verified but learning failed")
    return Result(reply, hit, stored)
