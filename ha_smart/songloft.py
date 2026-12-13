"""Songloft music requests for one bound speaker, using only fixed plugin routes."""
import http.client
import ipaddress
import json
import os
import re
import socket
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlsplit

from .plan import PlanError


class _Unavailable(Exception):
    pass


class _Ambiguous(Exception):
    pass


def _require(ok):
    if not ok:
        raise _Unavailable()


def _key(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _plain(value):
    return (isinstance(value, str) and len(value) <= 120 and (not value or value.strip())
            and not re.search(r"[\x00-\x1f<>\\{}]|://|密码|验证码|密钥|\d{10,}", value))


@dataclass(frozen=True)
class SongHint:
    action: str
    title: str
    artist: str


def music_request(text, intent, previous):
    """Ground names in this request or the explicitly selected music turn."""
    invalid = "请说清要查找或播放的歌名和歌手，本次未播放。"
    if (set(intent) != {"mode", "action", "title", "artist", "actions", "remember"}
            or intent["action"] not in ("play", "search") or intent["actions"] != []
            or intent["remember"] is not False):
        raise PlanError(invalid)
    fresh = False
    for field in ("title", "artist"):
        value = intent[field]
        old = getattr(previous, field, "")
        if not _plain(value):
            raise PlanError(invalid)
        if value and _key(value) in _key(text):
            fresh = True
        elif value and _key(value) != _key(old):
            raise PlanError(invalid)
        elif not value:
            intent[field] = old
    if previous:
        if not fresh:
            raise PlanError(invalid)
        if previous.action == "search":
            intent["action"] = "search"
    return SongHint(intent["action"], intent["title"], intent["artist"])


def _pick(rows, title, artist):
    """Match the version as well as the name. Never substitute a similar title."""
    choices = []
    for row in rows:
        song, singer = row.get("title"), row.get("artist") or ""
        if not song or not _plain(song) or not _plain(singer):
            continue
        if title and _key(title) != _key(song):
            continue
        if artist and _key(artist) != _key(singer):
            continue
        if not title and choices and _key(song) != _key(choices[0]["title"]):
            continue
        choices.append(row)
    if not choices:
        return None
    if len({_key(s.get("artist") or "") for s in choices}) > 1:
        raise _Ambiguous()
    return max(choices, key=lambda row: str(row.get("format", "")).lower() == "flac")


def _managed(row):
    link = row.get("url") or ""
    return (type(row.get("id")) is int and row["id"] > 0
            and (not link or link.partition("?")[0] == f"/api/v1/songs/{row['id']}/play"))


def _library(api, title, artist):
    lists = [p for p in api("miot/playlists") if p.get("is_virtual") is True]
    _require(len(lists) == 1)
    pid = lists[0]["id"]
    _require(type(pid) is int and pid > 0)
    rows = api(f"miot/playlists/{pid}/songs")
    _require(isinstance(rows, list) and len(rows) == lists[0]["song_count"])
    for kind in ("local", "remote") if title else ("local",):
        song = _pick((s for s in rows if s.get("type") == kind and _managed(s)), title, artist)
        if song:
            return song, dict(song_id=song["id"], playlist_id=pid,
                              start_index=rows.index(song), play_mode="singlePlay")
    return None, None


def _target(api, settings):
    matches = [d for account in api("miot/mina/devices")
               if str(account["account_id"]) == settings.account_id
               for d in account["devices"]
               if d.get("deviceID", d.get("device_id")) == settings.device_id]
    _require(len(matches) == 1 and matches[0].get("managed") is True
             and matches[0].get("hardware") == "L05B" and matches[0].get("presence") == "online")
    groups = api("miot/groups")
    _require(isinstance(groups, list))
    for group in groups:
        members = group["members"]
        _require(isinstance(members, list) and all(isinstance(v, str) for v in members)
                 and settings.device_id not in members)
    return dict(account_id=settings.account_id, device_id=settings.device_id)


def _mp3(sample, size, duration, after_tag=None):
    """Recognize MPEG-1 Layer III frames and reject lengths suggesting a preview."""
    if sample.startswith(b"ID3"):
        _require(len(sample) >= 10 and sample[3] in (2, 3, 4))
        offset = 0
        for part in sample[6:10]:
            _require(part < 128)
            offset = offset * 128 + part
        offset += 10
        if sample[3] == 4 and sample[5] & 16:  # Optional ID3v2.4 footer.
            offset += 10
        _require(offset <= 8 * 1024 * 1024 and size - offset > 65535)
        # Two maximum-size frames plus the third header must fit in the sample.
        if offset + 2 * 1441 + 4 > len(sample):
            _require(after_tag is not None)
            sample = after_tag(offset)
        else:
            sample = sample[offset:]
        size -= offset
    rates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
    pos = 0
    for _ in range(3):
        frame = sample[pos:pos + 4]
        _require(len(frame) == 4 and frame[0] == 255 and frame[1] & 254 == 250)
        rate = rates[frame[2] >> 4] * 1000
        freq = (44100, 48000, 32000, 0)[(frame[2] >> 2) & 3]
        _require(rate and freq)
        if pos == 0:
            seconds = size * 8 / rate
            marker = 21 if frame[3] >> 6 == 3 else 36
            if sample[marker:marker + 4] in (b"Xing", b"Info"):
                _require(len(sample) >= marker + 12)
                if sample[marker + 7] & 1:
                    seconds = int.from_bytes(sample[marker + 8:marker + 12], "big") * 1152 / freq
        pos += 144 * rate // freq + ((frame[2] >> 1) & 1)
    _require(abs(seconds - duration) <= max(4, duration * .035))


def _probe(link, duration, cfg, check):
    _require(isinstance(link, str) and len(link) <= 8192 and not re.search(r"[\s\\\x00-\x1f]", link))
    parsed = urlsplit(link)
    host = parsed.hostname
    _require(parsed.scheme == "https" and host and host in cfg.media_hosts
             and parsed.netloc.lower() in (host, host + ":443") and not parsed.fragment
             and re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host))
    check()
    answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [ipaddress.ip_address(a[4][0]) for a in answers]
    _require(addresses and all(ip.is_global and not ip.is_multicast for ip in addresses))
    path = (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")

    def fetch(start, limit, total=None):
        # Both ranges use the same validated IP, TLS hostname and request target.
        check()
        conn = http.client.HTTPSConnection(host, timeout=cfg.timeout)
        conn._create_connection = lambda _, *a, **kw: socket.create_connection(
            (answers[0][4][0], 443), *a, **kw)
        try:
            conn.request("GET", path, headers={"Range": f"bytes={start}-{start + limit - 1}",
                                               "Accept-Encoding": "identity"})
            response = conn.getresponse()
            mime = response.getheader("content-type", "").partition(";")[0].lower()
            _require(mime in ("audio/mpeg", "audio/mp3", "application/octet-stream"))
            _require(response.getheader("content-encoding", "identity").lower() == "identity")
            length = response.getheader("content-length")
            if response.status == 206:
                match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.getheader("content-range", ""))
                _require(match)
                first, last, size = map(int, match.groups())
                _require(first == start and first <= last < min(size, start + limit))
                _require(total is None or total == size)
                expected = last - first + 1
                _require(length is None or int(length) == expected)
            else:
                _require(response.status == 200 and start == 0 and length is not None)
                size, expected = int(length), limit
            _require(size > 65535)
            sample = response.read(limit)
            _require(len(sample) == expected)
            return sample, size
        finally:
            conn.close()

    sample, size = fetch(0, 65536)
    _mp3(sample, size, duration, lambda offset: fetch(offset, 8192, size)[0])


_FAILURES = (_Unavailable, OSError, http.client.HTTPException, ValueError, TypeError,
             KeyError, AttributeError, IndexError, OverflowError)


def _online(api, title, artist, settings, check, resolve):
    platforms = {p["id"] for p in api("starlight/api/music/platforms")}
    sources = [s for s in api("starlight/api/music/sources") if s.get("enabled") is True]
    if not sources:
        return None, None, "Starlight 没有启用播放源，本次未播放。"
    failed = False
    found = False
    for code in ("kw", "mg", "tx", "kg", "wy"):
        if code not in platforms or not any(not s.get("supportedPlatforms") or
                                            code in s["supportedPlatforms"] for s in sources):
            continue
        try:
            rows = api("starlight/api/music/search",
                       dict(keyword=title, source_id=code, page=1, page_size=10, quality="flac"))["list"]
            match = _pick(rows, title, artist)
            if match:
                _require(match["source_data"]["platform"] == code)
                if not resolve:
                    return match, None, ""
                # Fallback is only for the same recording identity and only before dispatch.
                if found and _key(match.get("artist") or "") != _key(artist):
                    continue
                artist = match.get("artist") or ""
                found = True
                return match, _stream(api, match, settings, check), ""
        except PlanError:
            raise
        except _FAILURES:
            failed = True
    if found:
        return None, None, "已找到歌曲，但没有通过验证的播放地址，本次未播放。"
    if failed:
        return None, None, "部分在线搜索未完成，本次未播放。"
    return None, None, "本地和在线均未找到匹配歌曲，请核对歌名和歌手。"


def _stream(api, song, cfg, check):
    src = song["source_data"]
    info = src["songInfo"]
    _require(_key(info["name"]) == _key(song["title"]))
    if info.get("singer"):
        _require(_key(info["singer"]) == _key(song["artist"]))
    seconds = song.get("duration") or info.get("duration")
    _require(type(seconds) in (float, int) and 0 < seconds <= 14400)
    for quality in ("320k", "128k"):
        try:
            data = api("starlight/api/music/url", dict(source_data=dict(src, quality=quality)))
            _probe(data["url"], seconds, cfg, check)
            return data["url"]
        except PlanError:
            raise
        except _FAILURES:
            if quality == "128k":
                raise


def run_song(settings, intent, *, dry_run, check, on_submit=None):
    """Handle a validated music intent. No HA or model credentials are used here."""
    if not settings.enabled:
        return "未启用 Songloft 点歌。"
    if (set(intent) != {"mode", "action", "title", "artist", "actions", "remember"}
            or intent["mode"] != "music" or intent["action"] not in ("search", "play")
            or intent["actions"] != [] or intent["remember"] is not False
            or not all(_plain(intent[k]) for k in ("title", "artist"))
            or not (intent["title"] or intent["artist"])):
        return "请明确要查找或播放的歌名或歌手。"
    token = os.environ.get("HA_SMART_SONGLOFT_TOKEN", "").strip()
    if not token:
        return "请先配置 Songloft 专用令牌。"
    base = urlsplit(settings.url)
    submitted = False

    def api(path, body=None, *, write=False):
        nonlocal submitted
        cls = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
        conn = cls(base.hostname, base.port, timeout=settings.timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            endpoint = base.path.rstrip("/") + "/api/v1/jsplugin/" + path
            check()
            if write:
                _require(dry_run is False and intent["action"] == "play" and not submitted)
                submitted = True
                if on_submit:
                    on_submit()
            conn.request("GET" if data is None else "POST", endpoint, body=data, headers={
                "Authorization": "Bearer " + token, "Content-Type": "application/json"})
            res = conn.getresponse()
            _require(res.status == 200)
            raw = res.read(16 * 1024 * 1024 + 1)
            _require(len(raw) <= 16 * 1024 * 1024)
            reply = json.loads(raw)
            if path == "starlight/api/music/url" and reply.get("url"):
                return reply
            _require(reply.get("success") is True)
            return reply["data"]
        finally:
            conn.close()

    failure = "Songloft 曲库暂时无法核实，本次未播放。"
    try:
        title, artist = intent["title"], intent["artist"]
        song, payload = _library(api, title, artist)
        if not song:
            if not title:
                return "本地未找到这位歌手的歌曲，在线查找请提供歌名。"
            if not settings.online:
                return "曲库未找到匹配歌曲，在线查找未启用。"
            failure = "Starlight 在线搜索未完成，本次未播放。"
            resolve = bool(intent["action"] == "play" and not dry_run and settings.media_hosts)
            song, link, reason = _online(api, title, artist, settings, check, resolve)
            if not song:
                return reason
        origin = "在线" if payload is None else ("本地" if song["type"] == "local" else "库内远程")
        label = f"{origin}《{song['title']}》" + ("，" + song["artist"] if song.get("artist") else "")
        if intent["action"] == "search":
            return f"查到{label}。"
        if dry_run:
            return f"预演匹配到{label}，未投放。"
        if payload is None:
            if not settings.media_hosts:
                return f"找到{label}，请先配置可信音频域名，本次未播放。"
            payload = dict(url=link)
            endpoint = "miot/mina/play-url"
        else:
            endpoint = "miot/player/play"
        failure = "无法确认指定音箱在线、受管且未编组，本次未播放。"
        target = _target(api, settings)
        result = api(endpoint, dict(target, **payload), write=True)
        if endpoint == "miot/player/play":
            _require(result["current_song"]["id"] == payload["song_id"])
        else:
            _require(isinstance(result, dict) and result.get("message") == "playing url")
        return f"已提交播放{label}。"
    except PlanError:
        raise
    except _Ambiguous:
        return "有多个同名版本，请补充歌手。"
    except _FAILURES:
        return "音箱投放结果未确认，请核对后再操作。" if submitted else failure
