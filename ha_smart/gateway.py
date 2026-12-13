"""Run after gateway admission, before the ordinary Hermes model turn."""
import asyncio
import logging
import threading
from contextlib import suppress

from .config import Config, load, root, secrets
from .engine import run
from .ha import HomeAssistant
from .model import Model
from .plan import PlanError
from .store import Store, digest

BUDGET = 20.0
_gate = threading.Lock()
log = logging.getLogger(__name__)


def services(directory, cfg: Config):
    token, key = secrets(directory)
    ha = HomeAssistant(cfg.url, token, timeout=5)

    def infer(text, rows):
        return Model(cfg.base_url, key, cfg.model)(text, rows)
    return ha, infer


def _handled(reply):
    return {"action": "handled", "reply": reply}


def _process(directory, cfg, text, owner, request_id, cancel):
    if not _gate.acquire(blocking=False):
        return _handled("正在处理其他家居请求，本次未执行。")
    try:
        try:
            def check_config():
                if load(directory) != cfg:
                    raise PlanError("配置发生变化，请重新确认。")

            ha, infer = services(directory, cfg)
            result = run(Store(directory / "index.sqlite3"), cfg, ha, infer, text, owner,
                         request_id=request_id, cancel=cancel, check_config=check_config)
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


async def consume(*, platform="", source=None, text="", message_id=None, **kwargs):
    if not isinstance(text, str) or not text.strip() or text.lstrip().startswith("/"):
        return None
    directory = root()
    try:
        cfg = load(directory)
    except FileNotFoundError:
        return None
    except Exception:
        return _handled("家居插件配置无效，请检查 config.toml。")
    query = text.strip()
    if cfg.prefix and not query.startswith(cfg.prefix):
        return None
    source = source if isinstance(source, dict) else {}
    sender = str(source.get("user_id") or "")
    chat = str(source.get("chat_id") or "")
    if (not sender or not chat or source.get("chat_type") != "dm"
            or f"{platform}:{sender}" not in cfg.senders):
        if cfg.prefix:
            return _handled("该家居入口仅供已授权用户私聊使用。")
        return None
    if cfg.prefix:
        query = query[len(cfg.prefix):].lstrip(" ，,：:")
    if not query:
        return _handled("请补充要查询或控制的设备。")
    owner = digest([platform, sender, chat, source.get("thread_id")])
    cancel = threading.Event()
    work = asyncio.create_task(asyncio.to_thread(
        _process, directory, cfg, query, owner, str(message_id or ""), cancel))
    try:
        return await asyncio.wait_for(asyncio.shield(work), BUDGET)
    except (TimeoutError, asyncio.CancelledError):
        # A timed-out hook normally falls through to the next model. Consume it instead.
        cancel.set()
        work.add_done_callback(_observe)
        return _handled("请求超时或被中断，请先核对设备状态，勿重复下发。")
