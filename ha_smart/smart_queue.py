"""一个受管音箱的有限播放队列。调用方和后台投放共用同一把设备操作锁。"""
import logging
import re
import threading
import time
from concurrent.futures import Future
from types import SimpleNamespace

log = logging.getLogger("music.queue")


def direction(text):
    match = re.fullmatch(r"\s*(上|下)一首[歌曲]?[。！!，,\s]*", text)
    if match:
        return "next" if match[1] == "下" else "previous"


def _number(value):
    return type(value) in (float, int) and 0 <= value <= 86400


class SmartQueue:
    """只有新点歌能启动队列。重启、过期和状态不明均不会触发投放。"""

    def __init__(self, store, gate, *, clock=time.monotonic, threaded=True):
        self.store, self.gate = store, gate
        self.clock, self.threaded = clock, threaded
        self.current = None
        self.store.deactivate_all()

    def owns(self, owner):
        run = self.current
        return bool(run and run.owner == owner and self.clock() < run.expires)

    def seed(self, owner):
        run = self.current
        if self.owns(owner) and run.index >= 0:
            return dict(run.tracks[run.index])

    def _active(self, run):
        if self.current is not run or self.clock() >= run.expires:
            return False
        row = self.store.read(run.owner, run.generation)
        return bool(row and row["active"] and row["index"] == run.index)

    def _end(self, run):
        if not run or self.current is not run:
            return
        self.current = None
        run.cancel.set()
        self.store.end(run.owner, run.generation)

    def interrupt(self, action):
        """只在已确定目标是绑定音箱后调用。暂停保留手动切歌位置。"""
        run = self.current
        if not run:
            return
        if action == "pause":
            run.cancel.set()
            run.prefetch = None
            run.expires = self.clock() + 1800
        elif action in ("stop", "play", "repeat_one", "repeat_all", "sequence",
                        "shuffle", "single", "restart", "seek", "forward", "backward"):
            self._end(run)

    def resumed(self, owner):
        run = self.current
        if self.owns(owner) and run.cancel.is_set() and self._active(run):
            self._arm(run, run.duration, resume=True)

    def start(self, owner, plan, port, background):
        tracks = port.catalog(plan)
        if plan["action"] == "similar":
            title = plan.get("title") or (self.seed(owner) or {}).get("title", "")
            tracks = [r for r in tracks if r["title"].strip().casefold() != title.strip().casefold()]
        if not tracks:
            return "没有找到匹配的队列曲目，本次未播放。"
        binding = port.binding()
        generation = self.store.replace(owner, binding, tracks[:30])
        self._end(self.current)
        rows = self.store.read(owner, generation)["tracks"]
        run = SimpleNamespace(owner=owner, binding=binding, generation=generation,
                              tracks=rows, index=-1, port=background, cancel=threading.Event(),
                              expires=self.clock() + 120, prefetch=None)
        self.current = run
        try:
            item = self._find(run, 1, port)
            if item:
                return self._send(run, port, item)
            self._end(run)
            return "候选曲目暂时无法播放，本次未投放。"
        except Exception:
            self._end(run)
            raise

    def _find(self, run, step, port, cancel=None):
        for i in range(run.index + step, len(run.tracks) if step > 0 else -1, step):
            if (cancel and cancel.is_set()) or not self._active(run):
                return
            prepared = port.prepare(run.tracks[i])
            if prepared is not None:
                return i, prepared, self.clock()

    def move(self, owner, action, port):
        if action not in ("next", "previous") or not self.current:
            return None
        run = self.current
        if not self._active(run):
            self._end(run)
            return None
        if not self.owns(owner):
            return "当前会话没有可切换的智能队列，请重新点歌。"
        step = 1 if action == "next" else -1
        item = None
        if step == 1 and run.prefetch and run.prefetch.done():
            item = run.prefetch.result()
            if item and self.clock() - item[2] > 60:
                item = None
        if not item:
            item = self._find(run, step, port)
        if not item:
            return "队列没有可播放的下一首。" if step > 0 else "队列没有可播放的上一首。"
        return self._send(run, port, item)

    def _send(self, run, port, item):
        i, prepared, _ = item
        try:
            if port.binding() != run.binding or not self._active(run):
                self._end(run)
                return "音箱或队列已经变化，请重新点歌。"
            # 先原子占用位置。任何写入结果不明都不重投，也不试下一首。
            if not self.store.advance(run.owner, run.generation, i):
                self._end(run)
                return "队列已变化，本次没有投放。"
            run.cancel.set()
            run.index = i
            if port.submit(prepared) is not True:
                self._end(run)
                return "未能确认播放结果，没有重复发送。"
            self._arm(run, prepared.duration, identity=getattr(prepared, "identity", ""))
            by = "，" + prepared.artist if prepared.artist else ""
            return f"已提交播放《{prepared.title}》{by}（智能队列 {i+1}/{len(run.tracks)}）。"
        except Exception:
            self._end(run)
            raise

    def _arm(self, old, duration, resume=False, identity=""):
        old.cancel.set()
        if not _number(duration):
            duration = 0
        now = self.clock()
        run = SimpleNamespace(**vars(old))
        run.cancel = threading.Event()
        run.start = run.sampled = now
        run.expires = now + (duration + 60 if duration else 1800)
        run.duration, run.resume = duration, resume
        run.position, run.identity, run.moving = None, old.identity if resume else identity, False
        run.stopped = run.prefetch = run.terminal = None
        self.current = run
        if self.threaded:
            threading.Thread(target=self._watch, args=(run,), name="music-end", daemon=True).start()

    def _watch(self, run):
        # MIoT 可能缓存并外推 5 秒。相邻采样应跨过缓存有效期。
        while not run.cancel.wait(6):
            self.tick(run)

    def _prefetch(self, run):
        result = run.prefetch = Future()

        def fetch():
            try:
                result.set_result(self._find(run, 1, run.port, run.cancel))
            except Exception:
                result.set_result(None)

        if self.threaded:
            threading.Thread(target=fetch, name="music-prefetch", daemon=True).start()
        else:
            fetch()

    def _sample(self, run, data):
        now = self.clock()
        gap = now - run.sampled
        state, pos, ident = data.get("state"), data.get("position"), data.get("identity")
        if gap > 18 or (ident and run.identity and ident != run.identity):
            return "end"
        if state == "paused":
            return "pause"
        if state == "playing":
            if run.stopped or not _number(pos):
                return "end"
            if run.position is None:
                if not run.resume and pos > now - run.start + 4:
                    return "end"
            else:
                delta = pos - run.position
                if delta < -1 or delta > gap + 5:
                    return "end"
                if delta >= 2:
                    run.moving = True
            run.identity = ident or run.identity
            run.position, run.sampled = pos, now
            if not run.duration and _number(data.get("duration")):
                run.duration = data["duration"]
            if run.duration and pos > run.duration + 4:
                return "end"
            if run.moving and run.duration and run.duration - pos <= 35 and not run.prefetch:
                self._prefetch(run)
            return
        if state != "stopped" or not run.moving or not run.duration:
            return "end"
        # 只接受有实际进度、接近尾声且符合时长的两次停止回报。
        left = run.duration - run.position
        if left > 12 or (run.stopped is None and gap + 1 < left):
            return "end"
        if run.stopped is None:
            run.stopped = now
        run.sampled = now
        if now - run.stopped > 24 or not run.prefetch:
            return "end"
        if now - run.stopped >= 5 and run.prefetch.done():
            return "advance"

    def tick(self, run):
        if not run or run.cancel.is_set() or self.current is not run:
            return
        try:
            decision = run.terminal or (self._sample(run, run.port.status()) if self._active(run) else "end")
        except Exception:
            decision = "end"
        if not decision:
            return
        if decision in ("pause", "end"):
            run.terminal = decision
        # 不在设备锁内等网络预取。若前台正操作，下一次先重新采样。
        if not self.gate.acquire(blocking=False):
            return
        try:
            if self.current is not run or run.cancel.is_set():
                return
            if decision == "pause":
                self.interrupt("pause")
                return
            if decision == "advance":
                item = run.prefetch.result()
                if item and self.clock() - item[2] <= 60:
                    # 即使地址核验很快，最终交接也不能在长时间网络阻塞后补发。
                    run.port.deadline = time.monotonic() + 10
                    try:
                        self._send(run, run.port, item)
                    finally:
                        run.port.deadline = None
                    return
            self._end(run)
        except Exception as exc:
            log.warning("Music queue stopped (%s)", type(exc).__name__)
            self._end(run)
        finally:
            self.gate.release()
