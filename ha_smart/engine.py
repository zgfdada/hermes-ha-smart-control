"""One classification per miss or contextual request, then checked execution."""
import logging
import time
from dataclasses import asdict, dataclass

from .dialog import Snapshot, follow_up
from . import media
from .plan import Accepted, PlanError, bind, execute
from .songloft import SongHint, music_request, run_song
from .songloft_queue import QueuePort
from .smart_queue import direction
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


def run(db, cfg, home, infer, text, owner, *, request_id="", cancel=None, check_config=None,
        dialog=None, session_key="", history=None, players=None, voice=False, smart=None):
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
    thread = (owner, session_key)
    auth = digest([revision, asdict(cfg)])
    queue_owner = digest([thread, auth])
    if not session_key:
        dialog = None
        history = None
    if history is not None and not cfg.context:
        history.clear(thread)
        history = None
    previous = dialog.take(thread, auth) if dialog is not None else None
    turns = history.get(thread, auth) if history is not None else None
    playback = players.get(thread, auth) if players is not None else None

    def save_song(payload):
        if players is not None:
            players.save(thread, auth, payload)

    if turns is not None:
        previous = dialog = None
    issued = False
    verified = True

    def unchanged():
        check()
        if db.metadata()[1] != revision:
            raise PlanError("配置发生变化，请重新确认。")
        if check_config is not None:
            check_config()
        check()

    def finish(result, anchor=None):
        if history is not None and not (cancel and cancel.is_set()):
            history.put(thread, auth, text, result.reply, anchor=anchor)
        return result

    class CheckedHome:
        def states(self, ids):
            nonlocal verified
            check()
            states = home.states(ids)
            if any(row.get("state") in ("unknown", "unavailable") for row in states.values()):
                verified = False
            check()
            return states

        def service(self, domain, service, ids, data):
            nonlocal issued
            if cfg.dry_run:
                raise PlanError("当前为预演模式。")
            unchanged()
            issued = True
            home.service(domain, service, ids, data)

    checked = CheckedHome()
    cached = db.lookup(owner, text, revision) if cfg.learn else None
    hit = cached is not None and not cfg.context
    remember = False
    if not hit:
        move = direction(text) if smart and smart.owns(queue_owner) else None
        if move:
            answer = dict(mode="music_control", action=move, value=None, target="", actions=[], remember=False)
            if turns is not None:
                answer["reference_turn"] = 0
        else:
            seed = smart.seed(queue_owner) if smart and turns is not None else None
            answer = dict(infer(text, rows, history=turns, learned=cached, **({"now_playing": seed} if seed else {}))
                          if turns is not None else infer(text, rows))
        check()
        mode = answer["mode"]
        ref = answer.pop("reference_turn", None)
        if turns is not None:
            if (type(ref) is not int or not 0 <= ref <= len(turns)
                    or (ref and mode not in ("context", "members", "explain", "music", "music_clarify",
                                             "music_control", "music_queue"))
                    or (not ref and mode in ("context", "members", "explain"))):
                raise PlanError("无法核实引用的对话，请重新说明。")
            if ref:
                previous = history.anchor(thread, auth, ref)
        elif ref is not None:
            raise PlanError("本次没有可引用的问答。")
        if mode not in ("control", "query") and answer.get("actions"):
            raise PlanError("无法核实操作。")
        if mode == "native":
            return Result("此请求需要 Hermes 处理。请去掉家居指令前缀后再提问。", native=True)
        if mode == "combined":
            from concurrent.futures import ThreadPoolExecutor
            from contextvars import copy_context

            if cached or ref:
                raise PlanError("请重新说明具体设备和动作。")
            steps = answer["steps"]
            wait_for = [set() for _ in steps]
            for a, b, rule in answer["dependencies"]:
                if not (type(a) is int and type(b) is int and 1 <= a < b <= len(steps)
                        and rule in ("after", "success")):
                    raise PlanError("无法核实操作顺序。")
                wait_for[b-1].add(a-1)
            plans = {}
            names = [name for group in media.directory(cfg).values() for name in group]
            for i, step in enumerate(steps):
                kind = step["mode"]
                if kind in ("query", "control"):
                    plans[i] = bind({"actions": step["actions"]}, rows)
                    if kind == "query" and any(s["op"] != "query" for s in plans[i]):
                        raise PlanError("查询不能控制设备。")
                elif kind in ("music", "music_clarify") and cfg.songloft.enabled and step["action"] == "play":
                    music_request(text, step, None)
                elif kind == "music_control" and cfg.media.enabled and media.valid(step, names):
                    if step["target"] and media._norm(step["target"]) not in media._norm(text):
                        raise PlanError("请明确指定播放器。")
                else:
                    raise PlanError("请核对音乐权限和操作。")

            def perform(i):
                step = steps[i]
                try:
                    unchanged()
                    if i in plans:
                        reply = execute(plans[i], checked, dry_run=cfg.dry_run)
                        return reply, verified, None
                    if step["mode"] in ("music", "music_clarify"):
                        played = []
                        def submit():
                            if smart:
                                smart.interrupt("play")
                            save_song(None)
                        def remember_song(song):
                            save_song(song)
                            played.append(song)
                        reply = run_song(cfg.songloft, step, dry_run=cfg.dry_run, check=unchanged,
                                         on_submit=submit, on_play=remember_song)
                        anchor = media.PlayerRef(media.SPEAKER, "play") if played else None
                        return reply, bool(played), anchor
                    reply, anchor = media.control(
                        cfg, home, text, step, prior=None, recent=recent, voice=voice, check=unchanged,
                        playback=players.get(thread, auth) if players else playback, save=save_song,
                        smart=smart, queue_owner=queue_owner, port_factory=QueuePort)
                    return reply, isinstance(reply, Accepted), anchor
                except Exception:
                    label = "家居" if i in plans else "音乐"
                    return label + "操作未确认，请核对状态。", False, None

            recent = None
            for pair in turns or ():
                prior = history.anchor(thread, auth, pair["turn"])
                if isinstance(prior, media.PlayerRef) and prior.key:
                    recent = prior.key
                    break
            if history is not None:
                history.discard_anchors(thread, auth, media.PlayerChoice)
                history.discard_anchors(thread, auth, SongHint)
            done = {}
            pending = set(range(len(steps)))
            last = None
            with ThreadPoolExecutor(max_workers=1) as ha:
                while pending:
                    check()
                    ready_steps = [i for i in sorted(pending) if wait_for[i] <= done.keys()]
                    if not ready_steps:
                        raise PlanError("无法核实操作顺序。")
                    # This hook cannot open an interactive dialog. Never assume consent.
                    if any(not done[j][1] for i in ready_steps for j in wait_for[i]):
                        break
                    jobs = {i: ha.submit(copy_context().run, perform, i) for i in ready_steps if i in plans}
                    for i in ready_steps:
                        if i not in plans:
                            done[i] = perform(i)
                            last = done[i][2]
                            if isinstance(last, media.PlayerRef) and last.key:
                                recent = last.key
                    for i, job in jobs.items():
                        done[i] = job.result()
                    pending.difference_update(ready_steps)
            reply = " ".join(done[i][0] for i in sorted(done))
            if pending:
                reply += " 前置操作未确认，剩余操作已中断。需要继续请单独发送剩余指令。"
            return finish(Result(reply), last)
        if mode == "music_queue":
            if not cfg.songloft.enabled or not cfg.media.enabled:
                return finish(Result("智能队列需要同时启用 Songloft 和媒体控制。"))
            if cfg.dry_run:
                return finish(Result("预演匹配到智能队列，未创建队列或投放。"))
            if not smart or not session_key:
                return finish(Result("当前入口没有可验证的队列会话。"))
            if ref and not isinstance(previous, (media.PlayerRef, SongHint)) and not smart.owns(queue_owner):
                return finish(Result("请说明想听的歌曲或歌手。"))
            unchanged()
            port = QueuePort(cfg.songloft, unchanged, on_play=save_song)
            reply = smart.start(queue_owner, answer, port, QueuePort(cfg.songloft, unchanged, on_play=save_song))
            anchor = media.PlayerRef(media.SPEAKER, "play") if smart.owns(queue_owner) else None
            return finish(Result(reply), anchor)
        if mode == "music_control":
            if ref and not isinstance(previous, media.PlayerRef):
                raise PlanError("请明确要控制的播放器，本次未执行。")
            recent = None
            for pair in turns or ():
                anchor = history.anchor(thread, auth, pair["turn"])
                if isinstance(anchor, media.PlayerRef):
                    recent = anchor.key
                    break
            if history is not None:
                # Retire pending choices before any write, even if its acknowledgement is lost.
                history.discard_anchors(thread, auth, media.PlayerChoice)
            reply, anchor = media.control(cfg, home, text, answer, prior=previous if ref else None,
                                          recent=recent, voice=voice, check=unchanged,
                                          playback=playback, save=save_song, smart=smart,
                                          queue_owner=queue_owner, port_factory=QueuePort)
            return finish(Result(reply), anchor)
        if mode in ("music", "music_clarify"):
            if not cfg.songloft.enabled or (ref and not isinstance(previous, SongHint)):
                raise PlanError("请核对点歌配置并重新说明歌名。")
            hint = music_request(text, answer, previous if ref else None)
            if (mode == "music_clarify" and (not hint.title or hint.action != "play" or ref)) or not (hint.title or hint.artist):
                return finish(Result("请补充要查找或播放的歌名或歌手。"), hint)
            unchanged()

            def submitted():
                # A completed or uncertain write must not become a pending song request.
                nonlocal hint
                if smart:
                    smart.interrupt("play")
                hint = None
                save_song(None)
                if history is not None:
                    history.discard_anchors(thread, auth, SongHint)
                    history.discard_anchors(thread, auth, media.PlayerChoice)

            def played(payload):
                nonlocal hint
                save_song(payload)
                hint = media.PlayerRef(media.SPEAKER, "play")

            reply = run_song(cfg.songloft, answer, dry_run=cfg.dry_run, check=unchanged,
                             on_submit=submitted, on_play=played)
            return finish(Result(reply), hint)
        if mode == "clarify":
            return finish(Result("请说明具体房间、设备和操作，本次未执行。"))
        if mode == "ack":
            replies = {"hello": "你好！", "thanks": "不客气。", "noted": "明白了。"}
            if answer.get("kind") not in replies:
                raise PlanError("无法核实回复类型。")
            if dialog is not None:
                dialog.put(thread, previous)
            return finish(Result(replies[answer["kind"]]))
        if mode in ("members", "explain", "context"):
            unchanged()
            intent, retained = follow_up(previous, answer, rows, checked)
            if isinstance(intent, str):
                unchanged()
                if dialog is not None:
                    dialog.put(thread, retained)
                return finish(Result(intent), retained)
        elif mode in ("control", "query"):
            intent = {"actions": answer["actions"]}
            if mode == "query" and any(step.get("op") != "query" for step in intent["actions"]):
                raise PlanError("查询不能控制设备。")
            remember = answer.get("remember") is True and not ref
        else:
            raise PlanError("无法核实操作。")
    else:
        intent = cached
    plan = bind(intent, rows)
    if turns and remember:
        # A standalone phrase can be reused only when it names each target or its area.
        index = {row["entity_id"]: row for row in rows}
        def mentioned(eid):
            row = index[eid]
            return any(term and term in text for term in
                       [row.get("name"), row.get("area"), row.get("device"), *row.get("aliases", [])])
        remember = all(mentioned(eid) for step in intent["actions"] for eid in step["ids"])
    if cached and turns is not None and not ref:
        if bind(cached, rows) != plan:
            raise PlanError("指令与已学设备或动作不一致，请明确范围后重试。")
        remember = False
    trace = {}

    def capture(outcome):
        snapshot = Snapshot.capture(auth, intent, plan, trace, outcome)
        if dialog is not None and not (cancel and cancel.is_set()):
            dialog.put(thread, snapshot)
        return snapshot

    try:
        reply = execute(plan, checked, dry_run=cfg.dry_run, trace=trace)
    except PlanError as exc:
        finish(Result(str(exc)), capture("unconfirmed" if issued else "blocked"))
        raise
    anchor = capture("preview" if cfg.dry_run else "confirmed")
    stored = False
    if (cfg.learn and not cfg.dry_run and remember and verified and learnable(text)
            and not any(step.get("background") for step in intent["actions"])
            and not (cancel and cancel.is_set())):
        try:
            # Keep the canonical v0.1 shape. Scope annotations are per-utterance only.
            canonical = {"actions": [{k: v for k, v in step.items() if k in ("op", "ids", "value")}
                                      for step in intent["actions"]]}
            stored = db.remember(owner, text, revision, canonical)
        except Exception:
            # A cache write failure is never a reason to run the operation again.
            log.warning("Command verified but learning failed")
    return finish(Result(reply, hit, stored), anchor)
