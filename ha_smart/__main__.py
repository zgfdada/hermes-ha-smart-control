"""CLI for installation, read-only diagnosis, catalog maintenance and offline demo."""
import argparse
import getpass
import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

from .config import load, root, secrets
from .engine import run, sync
from .gateway import services
from .store import Store

BASE = Path(__file__).resolve().parents[1]
NAME = "hermes-ha-smart-control"


def _create(path, data):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(data)
    print(f"已创建 {path}")


def doctor(directory, cfg):
    try:
        from websockets.sync.client import connect
        from importlib.metadata import version
        websocket_ok = bool(connect) and 15 <= int(version("websockets").split(".")[0]) < 17
    except ImportError:
        websocket_ok = False
    token, key = secrets(directory)
    checks = {
        "WebSocket 客户端": websocket_ok,
        "HA 令牌": bool(token), "模型密钥和名称": bool(key and cfg.model),
        "授权用户": bool(cfg.senders), "实控范围": bool(cfg.areas or cfg.entities),
    }
    t = cfg.timeouts
    print("最近三轮上下文", "开启" if cfg.context else "关闭")
    if cfg.media.enabled:
        print("播放控制 开启，HA 播放器", len(cfg.media.players),
              "Songloft 音箱", "已纳入" if cfg.songloft.enabled else "未纳入")
        if cfg.songloft.enabled and not cfg.media.speaker_entity:
            print("没有关联音箱的 HA 实体，不能通过 HA 对该音箱静音。")
    else:
        print("播放控制 关闭")
    print("Songloft 点歌", "关闭" if not cfg.songloft.enabled else
          "本地优先，允许在线搜索" if cfg.songloft.online else "仅使用库内歌曲（含已入库远程歌曲）")
    if cfg.songloft.enabled:
        checks["Songloft 令牌"] = bool(os.getenv("HA_SMART_SONGLOFT_TOKEN", "").strip())
        if cfg.songloft.online and not cfg.dry_run:
            checks["在线音频域名"] = bool(cfg.songloft.media_hosts)
    print("家居语音入口", "开启" if cfg.voice else "关闭")
    print(f"超时设置 家居 {t.gateway:g}s，HA {t.ha:g}s，语义模型 {t.model:g}s，建连 {t.connect:g}s")
    p = cfg.short_voice
    if p.enabled:
        from .short_voice import diagnose
        mode = ("动态转写 10s 加录音时长的一半，未知时长 25s" if p.dynamic else
                f"短语音 {p.max_duration:g}s 以内，总等待 {p.total:g}s，单次 {p.attempt:g}s")
        print(f"{mode}，"
              f"重试 {p.retries} 次，间隔 {p.retry_delay:g}s，剩余须超过 {p.min_remaining:g}s")
        ok, reason = diagnose()
        checks["短语音策略"] = ok
        print(reason)
    else:
        print("短语音策略 关闭")
    for label, ok in checks.items():
        print(label, "就绪" if ok else "待配置或检查")
    print("运行方式", "只读预演" if cfg.dry_run else "允许实控")
    print("以上仅检查本地配置和依赖。请在插件根目录用 hermes plugins doctor . 验证网关兼容性。")
    return 0 if all(checks.values()) else 1


def main(args=None):
    parser = argparse.ArgumentParser(description="Hermes HA Smart Control")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init").add_argument(
        "--openai-voice", action="store_true",
        help="预设家居语音入口和当前网关的 OpenAI 短语音策略，保留预演，不修改 Hermes 服务商")
    for name in ("credentials", "doctor", "sync", "status", "demo", "install-skill", "watch"):
        commands.add_parser(name)
    for name in ("preview", "forget"):
        commands.add_parser(name).add_argument("text")
    opts = parser.parse_args(args)
    cmd = opts.command
    if cmd == "demo":
        from .demo import demo
        demo()
        return 0
    directory = root()
    try:
        if cmd == "init":
            sample = (BASE / "config.example.toml").read_text(encoding="utf-8")
            if opts.openai_voice:
                # Edit only the packaged template and keep its inline setup instructions.
                for switch in ("\nvoice = false", "\n[short_voice]\nenabled = false"):
                    if sample.count(switch) != 1:
                        raise ValueError("语音预设模板不匹配")
                    sample = sample.replace(switch, switch.removesuffix("false") + "true")
            _create(directory / "config.toml", sample.encode("utf-8"))
            print("已预设三轮上下文。启用插件后最近问答会传给解析模型，可在配置中设 context = false 关闭。")
            if opts.openai_voice:
                print("已预设家居语音与当前网关的短语音策略，保留预演。请核对现有 OpenAI 转写配置并运行 doctor。")
            return 0
        if cmd == "install-skill":
            _create(directory.parent / "skills" / "home-automation" / NAME / "SKILL.md",
                    (BASE / "skills" / NAME / "SKILL.md").read_bytes())
            return 0
        if cmd == "credentials":
            if not sys.stdin.isatty():
                print("请在本机交互终端运行，或使用环境变量。")
                return 1
            token = getpass.getpass("HA 长期访问令牌（隐藏输入） ").strip()
            key = getpass.getpass("模型 API Key（隐藏输入） ").strip()
            if not (token and key):
                raise ValueError
            values = f"HA_SMART_TOKEN = {json.dumps(token)}\nHA_SMART_API_KEY = {json.dumps(key)}\n"
            _create(directory / "secrets.toml", values.encode())
            return 0
        cfg = load(directory)
        if cmd == "doctor":
            return doctor(directory, cfg)
        db = Store(directory / "index.sqlite3")
        if cmd == "status":
            meta = db.metadata()
            print(json.dumps({**db.stats(), "synced": meta[2] if meta else None,
                              "dry_run": cfg.dry_run}))
        elif cmd == "forget":
            print("本配置下已删除的同名说法数", db.forget(opts.text))
        elif cmd == "watch":
            while True:
                try:
                    cfg = load(directory)
                    count = sync(db, cfg, services(directory, cfg)[0])
                    print("已同步实体", count, flush=True)
                except Exception as exc:
                    print("同步失败，保留原目录", type(exc).__name__, flush=True)
                time.sleep(cfg.refresh_hours * 3600)
        else:
            ha, infer = services(directory, cfg)
            if cmd == "sync":
                print("已同步实体", sync(db, cfg, ha))
            elif cmd == "preview":
                print(run(db, replace(cfg, dry_run=True, learn=False),
                          ha, infer, opts.text, "preview").reply)
        return 0
    except FileExistsError:
        print("文件已存在，未覆盖。")
        return 1
    except Exception as exc:
        # Never echo third-party bodies, typed secrets, user text, or config lines.
        print("操作未完成，请核对配置、依赖和连接。", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
