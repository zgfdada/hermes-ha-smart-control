"""Per-profile configuration. Keep secrets outside the plugin and its database."""
import math
import os
import re
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


def profile():
    try:
        from hermes_constants import get_hermes_home
    except ImportError:
        return Path(os.getenv("HERMES_HOME") or Path.home() / ".hermes").expanduser()
    return Path(get_hermes_home())


def root():
    return profile() / "ha-smart-control"


@dataclass(frozen=True)
class Timeouts:
    gateway: float = 20
    ha: float = 5
    model: float = 9
    connect: float = 3.5


@dataclass(frozen=True)
class ShortVoice:
    enabled: bool = False
    max_duration: float = 30
    total: float = 12
    attempt: float = 6
    retries: int = 1
    retry_delay: float = 0
    min_remaining: float = 1.5


def _settings(cls, values):
    if not isinstance(values, dict) or set(values) - cls.__dataclass_fields__.keys():
        raise ValueError("请核对超时和短语音配置项")
    for key, value in values.items():
        if key == "enabled":
            valid = type(value) is bool
        elif key == "retries":
            valid = type(value) is int and value in (0, 1)
        else:
            valid = (type(value) in (float, int) and value <= threading.TIMEOUT_MAX and math.isfinite(value)
                     and (value >= 0 if key in ("retry_delay", "min_remaining") else value > 0))
        if not valid:
            raise ValueError(f"配置值无效 {key}")
    return cls(**values)


@dataclass(frozen=True)
class Songloft:
    enabled: bool = False
    url: str = ""
    account_id: str = ""
    device_id: str = ""
    online: bool = False
    media_hosts: tuple[str, ...] = ()
    timeout: float = 8


def _songloft(values):
    if not isinstance(values, dict) or set(values) - Songloft.__dataclass_fields__.keys():
        raise ValueError("请核对 Songloft 配置项")
    hosts = values.get("media_hosts", [])
    if not isinstance(hosts, list) or not all(
        isinstance(v, str) and len(v) <= 253 and re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", v)
        for v in hosts
    ):
        raise ValueError("请使用完整的小写音频域名，不能使用通配符")
    settings = Songloft(**{**values, "media_hosts": tuple(hosts)})
    if type(settings.enabled) is not bool or type(settings.online) is not bool:
        raise ValueError("Songloft 开关必须使用布尔值")
    if type(settings.timeout) not in (int, float) or not 0 < settings.timeout <= 60:
        raise ValueError("请核对 Songloft 单次请求超时")
    if not all(isinstance(v, str) and not re.search(r"[\s\\\x00-\x1f\x7f]", v)
               for v in (settings.url, settings.account_id, settings.device_id)):
        raise ValueError("请核对 Songloft 地址、账号和设备标识")
    if settings.enabled and not (settings.url and settings.account_id and settings.device_id):
        raise ValueError("启用点歌前请指定 Songloft 地址、账号和设备")
    if settings.url:
        url = urlsplit(settings.url)
        if (url.scheme not in ("http", "https") or not url.hostname or url.username is not None
                or url.port == 0 or url.path not in ("", "/") or "?" in settings.url or "#" in settings.url):
            raise ValueError("请使用不含凭据和路径的 Songloft 根地址")
    return settings


@dataclass(frozen=True)
class Config:
    url: str
    senders: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    areas: tuple[str, ...] = ()
    aliases: dict = field(default_factory=dict)
    dry_run: bool = True
    prefix: str = "家居"
    learn: bool = True
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    refresh_hours: int = 24
    voice: bool = False
    timeouts: Timeouts = field(default_factory=Timeouts)
    short_voice: ShortVoice = field(default_factory=ShortVoice)
    context: bool = False
    songloft: Songloft = field(default_factory=Songloft)


def load(directory):
    data = tomllib.loads((directory / "config.toml").read_text(encoding="utf-8-sig"))
    if set(data) - Config.__dataclass_fields__.keys() or not data.get("url"):
        raise ValueError("配置项错误或缺少 HA 地址")
    for key in ("entities", "areas", "senders"):
        values = data.get(key, [])
        if not isinstance(values, list) or not all(
                isinstance(s, str) and s.strip() == s and s and "*" not in s for s in values):
            raise ValueError("请使用明确的列表")
        data[key] = tuple(values)
    data["timeouts"] = _settings(Timeouts, data.get("timeouts", {}))
    data["short_voice"] = _settings(ShortVoice, data.get("short_voice", {}))
    data["songloft"] = _songloft(data.get("songloft", {}))
    cfg = Config(**data)
    if any(type(s) is not bool for s in (cfg.dry_run, cfg.learn, cfg.voice, cfg.context)):
        raise ValueError("开关必须使用布尔值")
    if type(cfg.refresh_hours) is not int or cfg.refresh_hours < 1:
        raise ValueError("目录刷新间隔须为正整数")
    for val in (cfg.url, cfg.prefix, cfg.base_url, cfg.model):
        if not isinstance(val, str) or "\n" in val or "\r" in val:
            raise ValueError("地址、前缀或模型配置不正确")
    for url in (cfg.url, cfg.base_url):
        parsed = urlsplit(url)
        if (parsed.scheme not in {"https", "http"} or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError("使用不含凭据的 HTTP(S) 服务地址")
    if not all(re.fullmatch(r"[a-z0-9_-]+:[^\s:]+", s) for s in cfg.senders):
        raise ValueError("发送者应为 平台:用户ID")
    if not cfg.dry_run and not (cfg.senders and (cfg.areas or cfg.entities)):
        raise ValueError("实控需要明确的允许用户和设备或房间")
    if not isinstance(cfg.aliases, dict):
        raise ValueError("别名应为表")
    for eid in (*cfg.entities, *cfg.aliases):
        if not re.fullmatch(r"(light|climate)\.[a-z0-9_]+", eid):
            raise ValueError("请核对实体 ID")
    for names in cfg.aliases.values():
        if not isinstance(names, list) or not all(isinstance(s, str) and s.strip() for s in names):
            raise ValueError("别名应为非空字符串列表")
    return cfg


def secrets(directory):
    path = directory / "secrets.toml"
    local = {}
    if path.exists():
        if os.name == "posix" and path.stat().st_mode & 0o077:
            raise PermissionError("请设置 secrets.toml 权限为 0600")
        local = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    # Dedicated keys avoid sending a profile's unrelated upstream key to a custom endpoint.
    return tuple(os.environ.get(k) or local.get(k, "") for k in ("HA_SMART_TOKEN", "HA_SMART_API_KEY"))
