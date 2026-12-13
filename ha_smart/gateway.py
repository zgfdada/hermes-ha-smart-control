"""Run after gateway admission, before the ordinary Hermes model turn."""
import asyncio
import logging
import re
import sys
import threading
import time
from concurrent.futures import Future
from contextlib import suppress
from contextvars import copy_context

from .config import Config, load, root, secrets
from .dialog import Dialog
from .engine import run
from .ha import HomeAssistant
from .history import History
from .media import PlayerSessions, directory as player_directory
from .model import Model
from .plan import PlanError
from .store import Store, digest
from .queue_store import QueueStore
from .smart_queue import SmartQueue

_gate = threading.Lock()
_dialog = Dialog()
_history = History()
_players = PlayerSessions()
_queues = {}
_pending = {}
_pending_lock = threading.Lock()
_audio = re.compile(r'"([^"\r\n]+)"\r?\n\[User sent audio: [^\]\r\n]+\]')
log = logging.getLogger(__name__)


def hook_budget(requested):
    """Reserve time to return a handled answer before Hermes abandons the callback."""
    manager = sys.modules.get("hermes_cli.plugins")
    resolve = getattr(manager, "_resolve_hook_callback_timeout", None)
    if callable(resolve):
        outer = resolve()
        if outer > 0:
            return min(requested, max(0, outer - 1))
    return requested


def services(directory, cfg: Config):
    token, key = secrets(directory)
    ha = HomeAssistant(cfg.url, token, timeout=cfg.timeouts.ha)

    def infer(text, rows, **kwargs):
        if cfg.media.enabled:
            kwargs["players"] = sorted({n for group in player_directory(cfg).values() for n in group})
        return Model(cfg.base_url, key, cfg.model, timeout=cfg.timeouts.model,
                     connect_timeout=cfg.timeouts.connect)(text, rows, music=cfg.songloft.enabled, **kwargs)
    return ha, infer


def _handled(reply):
    return {"action": "handled", "reply": reply}


def _process(directory, cfg, text, owner, request_id, cancel, session_key, voice=False):
    if not _gate.acquire(blocking=False):
        return _handled("正在处理其他家居请求，本次未执行。")
    try:
        try:
            def check_config():
                if load(directory) != cfg:
                    raise PlanError("配置发生变化，请重新确认。")

            ha, infer = services(directory, cfg)
            # One slot per conversation. Authorization changes invalidate that slot in run().
            session = digest([str(directory), session_key]) if session_key else ""
            if cfg.songloft.enabled and cfg.media.enabled and not cfg.dry_run and directory not in _queues:
                _queues[directory] = SmartQueue(QueueStore(directory / "music-queue.sqlite3"), _gate)
            result = run(Store(directory / "index.sqlite3"), cfg, ha, infer, text, owner,
                         request_id=request_id, cancel=cancel, check_config=check_config,
                         dialog=_dialog, session_key=session, history=_history, players=_players,
                         voice=voice, smart=_queues.get(directory))
            if result.native and not cfg.prefix:
                return None
            log.info("HA Smart Control hit=%s learned=%s preview=%s",
                     result.hit, result.learned, cfg.dry_run)
            return _handled(result.reply)
        except PlanError as exc:
            return _handled(str(exc))
        except Exception as exc:
            log.warning("HA Smart Control failed (%s)", type(exc).__name__)
            return _handled("未能核实结果，请检查插件配置、连接和设备状态。")
    finally:
        _gate.release()


def _observe(task):
    # A transport call already sent at the deadline cannot be recalled.
    with suppress(asyncio.CancelledError, Exception):
        task.result()


def _ticket(directory, session_key, platform, sender, chat, thread, message_id):
    return digest([str(directory), session_key, platform, sender, chat, str(thread or ""),
                   str(message_id)])


def _field(key):
    # Bound to this turn only. Never fall back to process-wide environment values.
    from gateway.session_context import bound_session_env
    return bound_session_env("HERMES_SESSION_" + key)


def transcript(*, user_message="", platform="", parent_session_id="", **kwargs):
    """Only accept a single transcript from the previously admitted, text-free DM."""
    started = time.monotonic()
    if parent_session_id or not isinstance(user_message, str):
        return None
    match = _audio.fullmatch(user_message.strip())
    if not match:
        return None
    directory = root()
    session_key, mid = _field("KEY"), _field("MESSAGE_ID")
    sender, chat = _field("ACTOR_ID"), _field("CHAT_ID")
    if (not all((session_key, mid, sender, chat)) or _field("PLATFORM") != platform
            or _field("CHAT_TYPE") != "dm" or _field("USER_ID") != sender):
        return None
    ticket = _ticket(directory, session_key, platform, sender, chat, _field("THREAD_ID"), mid)
    with _pending_lock:
        pending = _pending.pop(ticket, None)
    if not pending or time.monotonic() >= pending[0]:
        return None
    _, owner, admitted = pending
    query = match[1].strip()
    if query.startswith("/") or not query.startswith(admitted.prefix):
        return None
    query = query[len(admitted.prefix):].lstrip(" ，,：:").rstrip("。！! ")
    if not query:
        return {"action": "block", "message": "请补充要查询或控制的设备。"}
    try:
        cfg = load(directory)
    except Exception:
        cfg = None
    if cfg != admitted or not cfg.voice or f"{platform}:{sender}" not in cfg.senders:
        return {"action": "block", "message": "配置已变化，请重新确认。"}
    budget = hook_budget(cfg.timeouts.gateway)
    if budget <= time.monotonic() - started:
        return {"action": "block", "message": "网关超时设置过短，本次未执行。"}
    cancel = threading.Event()
    # A slow synchronous adapter may finish after the hook. Its answer cannot be
    # delivered twice and the cancellation check still guards subsequent writes.
    completed = Future()

    def worker():
        try:
            completed.set_result(_process(directory, cfg, query, owner, mid, cancel, session_key, voice=True))
        except Exception:
            completed.set_result(_handled("未能核实结果，请先检查设备状态。"))

    threading.Thread(target=copy_context().run, args=(worker,), daemon=True).start()
    try:
        result = completed.result(timeout=max(0, budget - (time.monotonic() - started)))
    except TimeoutError:
        cancel.set()
        return {"action": "block", "message": "请求超时，请先核对设备状态，勿重复下发。"}
    if result:
        return {"action": "block", "message": result["reply"]}
    return None


async def consume(*, platform="", source=None, text="", message_id=None, session_key="", **kwargs):
    started = time.monotonic()
    if not isinstance(text, str) or text.lstrip().startswith("/"):
        return None
    directory = root()
    try:
        cfg = load(directory)
    except FileNotFoundError:
        return None
    except Exception:
        return _handled("家居插件配置无效，请检查 config.toml。")
    query = text.strip()
    if query and cfg.prefix and not query.startswith(cfg.prefix):
        return None
    source = source if isinstance(source, dict) else {}
    sender = str(source.get("user_id") or "")
    chat = str(source.get("chat_id") or "")
    if (not sender or not chat or source.get("chat_type") != "dm"
            or f"{platform}:{sender}" not in cfg.senders):
        if query and cfg.prefix:
            return _handled("该家居入口仅供已授权用户私聊使用。")
        return None
    owner = digest([platform, sender, chat, source.get("thread_id")])
    if not query:
        if cfg.voice and session_key and message_id:
            ticket = _ticket(directory, session_key, platform, sender, chat,
                             source.get("thread_id"), message_id)
            now = time.monotonic()
            with _pending_lock:
                for key in list(_pending):
                    if _pending[key][0] <= now:
                        del _pending[key]
                if len(_pending) >= 256:
                    del _pending[next(iter(_pending))]
                _pending[ticket] = (now + 120, owner, cfg)
        return None
    if cfg.prefix:
        query = query[len(cfg.prefix):].lstrip(" ，,：:")
    if not query:
        return _handled("请补充要查询或控制的设备。")
    budget = hook_budget(cfg.timeouts.gateway) - (time.monotonic() - started)
    if budget <= 0:
        return _handled("网关超时设置过短，本次未执行。")
    cancel = threading.Event()
    work = asyncio.create_task(asyncio.to_thread(
        _process, directory, cfg, query, owner, str(message_id or ""), cancel, session_key))
    try:
        return await asyncio.wait_for(asyncio.shield(work), budget)
    except (TimeoutError, asyncio.CancelledError):
        # A timed-out hook normally falls through to the next model. Consume it instead.
        cancel.set()
        work.add_done_callback(_observe)
        return _handled("请求超时或被中断，请先核对设备状态，勿重复下发。")
