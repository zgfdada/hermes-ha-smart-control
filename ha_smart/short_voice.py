"""Opt-in policy for Hermes 1.0.3 inbound OpenAI STT. No provider or credential changes."""
import asyncio
import inspect
import logging
import math
import sys
import threading
import time
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from .config import load, root

log = logging.getLogger(__name__)
_TIMEOUT = (None, "[Voice transcription timed out. Ask the user to repeat or type the message.]")
_install_lock = threading.Lock()


def _runtime():
    from gateway import run_inbound_transcription as inbound
    from gateway.run import _probe_audio_duration
    from speech.transcription import transcriber as st

    if not (inspect.iscoroutinefunction(inbound.transcribe_one_clip)
            and inspect.iscoroutinefunction(_probe_audio_duration)
            and callable(st.transcribe_audio) and callable(st.transcribe_audio_local_fallback)):
        raise TypeError("incompatible Hermes STT")
    inspect.signature(inbound.transcribe_one_clip).bind("clip", None, None)
    inspect.signature(_probe_audio_duration).bind("clip")
    inspect.signature(st._load_stt_config).bind()
    return inbound, st, _probe_audio_duration


def _external(inbound):
    clip = inbound.transcribe_one_clip
    return (not hasattr(clip, "_ha_smart_profiles")
            and (getattr(clip, "_voice_short_policy", False)
                 or getattr(inbound, "__name__", clip.__module__) != clip.__module__))


def diagnose():
    """Local check only. No audio, provider connection or authentication attempt."""
    try:
        inbound, st, _ = _runtime()
        if _external(inbound):
            return False, "已有其他语音策略，请勿叠加"
        cfg = st._load_stt_config()
        if cfg.get("provider") != "openai" or not st.is_stt_enabled(cfg):
            return False, "当前网关未明确启用 OpenAI 转写"
        return True, "OpenAI 配置和接口已识别，需另查网关加载日志"
    except Exception:
        return False, "请使用兼容的 Hermes 网关解释器并核对版本"


def configure():
    """Keep the text hooks usable even if an optional Hermes interface changes."""
    try:
        owner = root()
        inbound = sys.modules.get("gateway.run_inbound_transcription")
        existing = getattr(getattr(inbound, "transcribe_one_clip", None), "_ha_smart_profiles", {})
        existing.pop(owner, None)
        policy = load(owner).short_voice
        if not policy.enabled:
            return
        with _install_lock:
            if not attach(*_runtime(), policy):
                log.warning("HA Smart STT skipped: existing transcription policy")
    except FileNotFoundError:
        return
    except Exception as exc:
        log.warning("HA Smart STT not installed (%s)", type(exc).__name__)


async def _duration(path, probe):
    try:
        duration = await probe(path)
        if isinstance(duration, str):
            seconds = 0
            for part in duration.split(":"):
                seconds = 60 * seconds + float(part)
            duration = seconds
        if type(duration) in (int, float) and math.isfinite(duration) and duration >= 0:
            return duration
    except (ValueError, TypeError, AttributeError, OSError, OverflowError):
        pass
    return None


def _short(path, duration, maximum):
    if duration is not None:
        return duration <= maximum
    # Only use the small Telegram voice-note heuristic when length is unknown.
    try:
        audio = Path(path)
        return (maximum == 30 and audio.suffix.lower() in (".ogg", ".oga", ".opus")
                and audio.stat().st_size <= 192 * 1024)
    except (OSError, ValueError, TypeError):
        return False


async def _within(coro, seconds):
    """Keep the deadline separate from adapters that can swallow cancellation."""
    task = asyncio.create_task(coro)
    try:
        done, _ = await asyncio.wait({task}, timeout=seconds)
        if not done:
            raise TimeoutError
        return task.result()
    except (TimeoutError, asyncio.CancelledError):
        task.cancel()
        # A late exception is observed, but neither result nor error can reach the user.
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        raise


def _no_local(*args, **kwargs):
    return {"success": False, "error": "Cloud transcription unavailable"}


def _recognize(fn, policy, deadline, stopped, timeout, *args, **kwargs):
    """Runs inside Hermes' STT worker, never blocks the event loop."""
    for attempt in range(policy.retries + 1):
        left = deadline - time.monotonic()
        if stopped.is_set() or left <= 0 or (attempt and left <= policy.min_remaining):
            break
        if policy.dynamic:
            limit = left * (0.62 if attempt < policy.retries else 0.94)
        else:
            limit = min(policy.attempt, max(0.01, left - 0.15), left)
        token = timeout.set(limit)
        try:
            result = fn(*args, **kwargs)
        finally:
            timeout.reset(token)
        transient = str(result.get("error", "")).lower().startswith(
            ("connection error", "request timeout"))
        retry = (not result.get("success") and transient and attempt < policy.retries
                 and not stopped.is_set()
                 and deadline - time.monotonic() > policy.retry_delay + policy.min_remaining)
        log.info("HA Smart STT attempt=%d success=%s retry=%s",
                 attempt + 1, bool(result.get("success")), retry)
        if not retry:
            return result
        if policy.retry_delay and stopped.wait(policy.retry_delay):
            break
    return {"success": False, "error": "Short clip deadline"}


def attach(inbound, st, probe, policy):
    """Bind the policy to this profile. Re-registering never nests the wrappers."""
    original = inbound.transcribe_one_clip
    profiles = getattr(original, "_ha_smart_profiles", None)
    owner = root()
    if not policy.enabled:
        if profiles is not None:
            profiles.pop(owner, None)
        return False
    if _external(inbound):
        return False
    if profiles is not None:
        profiles[owner] = policy
        return True
    profiles = {owner: policy}
    current = ContextVar("ha_smart_stt_timeout", default=None)
    read = st._load_stt_config

    @wraps(read)
    def scoped_config():
        cfg = read()
        timeout = current.get()
        if timeout is None or cfg.get("provider") != "openai":
            return cfg
        # The SDK reads this in the worker. Never mutate the shared nested config.
        return dict(cfg, openai=dict(cfg.get("openai") or {}, timeout=timeout, max_retries=0))

    @wraps(original)
    async def clip(path, transcribe_audio=None, transcribe_audio_local_fallback=None):
        active = profiles.get(root())
        if active is None or read().get("provider") != "openai":
            return await original(path, transcribe_audio, transcribe_audio_local_fallback)
        fn = transcribe_audio or st.transcribe_audio
        started = time.monotonic()
        stopped = threading.Event()

        def recognize(*args, **kwargs):
            return _recognize(fn, active, deadline, stopped, current, *args, **kwargs)

        try:
            if active.dynamic:
                try:
                    duration = await _within(_duration(path, probe), 2)
                except TimeoutError:
                    duration = None
                budget = 10 + duration / 2 if duration else 25
            else:
                duration = await _within(_duration(path, probe), active.total)
                budget = active.total
            deadline = started + budget
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _TIMEOUT
            if active.dynamic or _short(path, duration, active.max_duration):
                result = await _within(original(path, recognize, _no_local), remaining)
                return result if time.monotonic() < deadline else _TIMEOUT
        except TimeoutError:
            log.warning("HA Smart STT deadline reached")
            return _TIMEOUT
        finally:
            stopped.set()
        return await original(path, fn, _no_local)

    clip._ha_smart_profiles = profiles
    clip._voice_short_policy = True
    st._load_stt_config = scoped_config
    inbound.transcribe_one_clip = clip
    log.info("HA Smart STT registered: OpenAI only, dynamic=%s retries=%d",
             policy.dynamic, policy.retries)
    return True
