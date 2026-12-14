"""Songloft music requests for one bound speaker, using only fixed plugin routes."""
import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import unicodedata
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

from .plan import Accepted, PlanError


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
            and not re.search(r"[\x00-\x1f<>\\{}]|://|密码|验证码|密钥|\d{10,}|bearer\s+"
                              r"|(?:token|key|cookie|authorization|passwd)\s*[:=]", value, re.I))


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
        elif (field == "title" and value and not previous and intent["mode"] == "music_clarify"
              and intent["action"] == "play" and len(_key(value)) >= 4):
            # Ground a model correction in the spoken text before matching the catalog.
            raw, size = _key(text), len(_key(value))
            heard = {raw[i:i+size] for i in range(len(raw)-size+1)
                     if _close_title(raw[i:i+size], value)}
            if len(heard) != 1:
                raise PlanError(invalid)
            intent[field] = heard.pop()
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


def _starlight(api):
    return getattr(getattr(api, "settings", None), "speaker_plugin", "miot") == "starlight"


def _pages(api, key):
    """Only a complete catalog can establish that a song is missing."""
    _require(key in ("songs", "playlists"))
    rows, seen, total = [], set(), None
    while total is None or len(rows) < total:
        offset = len(rows)
        page = api(f"{key}?limit=1000&offset={offset}")
        batch, size = page[key], page["total"]
        _require(type(size) is int and size >= 0 and (total is None or size == total)
                 and type(page["offset"]) is int and page["offset"] == offset
                 and isinstance(batch, list) and (batch or size == 0)
                 and len(batch) <= 1000 and offset + len(batch) <= size)
        total = size
        for row in batch:
            ident = row["id"]
            _require(type(ident) is int and ident > 0 and ident not in seen)
            seen.add(ident)
            rows.append(row)
    return rows


def _catalog(api):
    if _starlight(api):
        # Zero is the standalone-player marker. Never submit it as a playlist ID.
        return 0, _pages(api, "songs")
    lists = [p for p in api("miot/playlists") if p.get("is_virtual") is True]
    _require(len(lists) == 1)
    pid = lists[0]["id"]
    _require(type(pid) is int and pid > 0)
    rows = api(f"miot/playlists/{pid}/songs")
    _require(isinstance(rows, list) and len(rows) == lists[0]["song_count"])
    return pid, rows


def _close_title(left, right):
    """Allow one same-initial Chinese substitution in a long local title."""
    from bisect import bisect_right
    a, b = _key(left), _key(right)
    if a == b:
        return bool(a)
    if len(a) < 4 or len(a) != len(b):
        return False
    diff = [(x, y) for x, y in zip(a, b) if x != y]
    if len(diff) != 1:
        return False
    # GB2312 first-level characters are grouped by pronunciation.
    starts = (-20319, -20284, -19776, -19219, -18711, -18527, -18240, -17923,
              -17418, -16475, -16213, -15641, -15166, -14923, -14915, -14631,
              -14150, -14091, -13319, -12839, -12557, -11848, -11056, -10247)
    def initial(ch):
        raw = ch.encode("gb2312", "ignore")
        if len(raw) != 2:
            return None
        index = bisect_right(starts, int.from_bytes(raw, "big") - 65536)
        return index if 0 < index < len(starts) else None
    x, y = map(initial, diff[0])
    return x is not None and x == y


def _library(api, title, artist, *, clarify=False):
    pid, rows = _catalog(api)
    pool = rows
    if clarify:
        pool = [s for s in rows if s.get("type") == "local" and _managed(s)
                and _plain(s.get("title")) and _close_title(s["title"], title)
                and _plain(s.get("artist") or "")
                and (not artist or _key(artist) == _key(s.get("artist") or ""))]
        if len(pool) != 1:
            return None, None
        title = pool[0]["title"]
    for kind in ("local", "remote") if title else ("local",):
        song = _pick((s for s in pool if s.get("type") == kind and _managed(s)), title, artist)
        if song:
            _require(sum(row.get("id") == song["id"] for row in rows) == 1)
            if pid == 0:
                return song, dict(song_id=song["id"], song=song)
            return song, dict(song_id=song["id"], playlist_id=pid,
                              start_index=rows.index(song), play_mode="singlePlay")
    return None, None


def _target(api, settings):
    accounts = [account for account in api("miot/mina/devices")
                if str(account["account_id"]) == settings.account_id]
    matches = [d for account in accounts for d in account["devices"]
               if d.get("deviceID", d.get("device_id")) == settings.device_id]
    _require(len(matches) == 1 and matches[0].get("managed") is True
             and matches[0].get("hardware") == "L05B" and matches[0].get("presence") == "online")
    target = dict(account_id=settings.account_id, device_id=settings.device_id)
    if _starlight(api):
        # Starlight exposes individual devices, without the separate MIoT groups API.
        group_keys = ("group_id", "groupId", "is_group", "isGroup", "members", "group_members")
        _require(len(accounts) == 1 and not any(record.get(key) for record in
                 (accounts[0], matches[0]) for key in group_keys))
        return target
    groups = api("miot/groups")
    _require(isinstance(groups, list))
    for group in groups:
        members = group["members"]
        _require(isinstance(members, list) and all(isinstance(v, str) for v in members)
                 and settings.device_id not in members)
    return target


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


def _platforms(api):
    platforms = {p["id"] for p in api("starlight/api/music/platforms")}
    sources = [s for s in api("starlight/api/music/sources") if s.get("enabled") is True]
    return [code for code in ("kw", "mg", "tx", "kg", "wy")
            if code in platforms and any(not s.get("supportedPlatforms") or
                                         code in s["supportedPlatforms"] for s in sources)]


def _search(api, keyword, code):
    return api("starlight/api/music/search",
               dict(keyword=keyword, source_id=code, page=1, page_size=10, quality="flac"))["list"]


def _online(api, title, artist, settings, check, resolve):
    platforms = _platforms(api)
    if not platforms:
        return None, None, "Starlight 没有启用播放源，本次未播放。"
    failed = False
    found = False
    for code in platforms:
        try:
            match = _pick(_search(api, title, code), title, artist)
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


class _API:
    """One operation, at most one mutating request, including uncertain submissions."""
    def __init__(self, settings, check, *, writable=False, on_submit=None):
        self.settings = settings
        self.check = check
        self.writable = writable
        self.on_submit = on_submit
        self.submitted = False
        self.token = os.environ.get("HA_SMART_SONGLOFT_TOKEN", "").strip()

    def __call__(self, path, body=None, *, write=False):
        _require(self.settings.enabled and self.token)
        base = urlsplit(self.settings.url)
        cls = http.client.HTTPSConnection if base.scheme == "https" else http.client.HTTPConnection
        conn = cls(base.hostname, base.port, timeout=self.settings.timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            media = path.startswith("media-players")
            catalog = path.startswith(("songs?", "playlists?"))
            if catalog:
                _require(_starlight(self) and body is None and not write)
            if _starlight(self) and path.startswith(("miot/mina/", "miot/player/")):
                path = "starlight/api/" + path
            endpoint = ("/api/v1/" if media or catalog else "/api/v1/jsplugin/") + path
            self.check()
            if write:
                _require(self.writable and body is not None and not self.submitted)
                self.submitted = True
                if self.on_submit:
                    self.on_submit()
            conn.request("GET" if data is None else "POST", endpoint, body=data, headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            res = conn.getresponse()
            if media and write:
                _require(res.status == 204)
                return None
            _require(res.status == 200)
            raw = res.read(16 * 1024 * 1024 + 1)
            _require(len(raw) <= 16 * 1024 * 1024)
            reply = json.loads(raw)
            if media or catalog:
                return reply
            if path == "starlight/api/music/url" and reply.get("url"):
                return reply
            _require(reply.get("success") is True)
            return reply["data"]
        finally:
            conn.close()


def _standalone(api, target, song, expected_id):
    _require(_starlight(api) and _managed(song) and song["id"] == expected_id
             and song.get("type") in ("local", "remote"))
    result = api("starlight/api/songloft/player/song",
                 dict(target, song=song, play_mode="once"), write=True)
    actual = result["current_song"]["id"]
    _require(type(actual) is int and actual == expected_id)


def _dispatch(api, settings, payload):
    target = _target(api, settings)
    direct = "url" in payload
    if _starlight(api) and not direct:
        _standalone(api, target, payload["song"], payload["song_id"])
        return False
    endpoint = "miot/mina/play-url" if direct else "miot/player/play"
    result = api(endpoint, dict(target, **payload), write=True)
    if direct:
        _require(isinstance(result, dict) and result.get("message") == "playing url")
    else:
        song_id = result["current_song"]["id"]
        _require(type(song_id) is int and song_id == payload["song_id"])
    return direct


def run_song(settings, intent, *, dry_run, check, on_submit=None, on_play=None):
    """Handle a validated music intent. No HA or model credentials are used here."""
    if not settings.enabled:
        return "未启用 Songloft 点歌。"
    if (set(intent) != {"mode", "action", "title", "artist", "actions", "remember"}
            or intent["mode"] not in ("music", "music_clarify") or intent["action"] not in ("search", "play")
            or (intent["mode"] == "music_clarify" and (intent["action"] != "play" or not intent["title"]))
            or intent["actions"] != [] or intent["remember"] is not False
            or not all(_plain(intent[k]) for k in ("title", "artist"))
            or not (intent["title"] or intent["artist"])):
        return "请明确要查找或播放的歌名或歌手。"
    api = _API(settings, check, writable=dry_run is False and intent["action"] == "play",
               on_submit=on_submit)
    if not api.token:
        return "请先配置 Songloft 专用令牌。"
    failure = "Songloft 曲库暂时无法核实，本次未播放。"
    try:
        title, artist = intent["title"], intent["artist"]
        clarify = intent["mode"] == "music_clarify"
        song, payload = _library(api, title, artist, clarify=clarify)
        if clarify and not song:
            return "未找到唯一匹配的本地歌曲，请补充歌名或歌手。"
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
        failure = "无法确认指定音箱在线、受管且未编组，本次未播放。"
        direct = _dispatch(api, settings, payload)
        if on_play:
            on_play(dict(direct=direct, song_id=payload.get("song_id"), artist=artist if not title else ""))
        return Accepted(f"已提交播放{label}。")
    except PlanError:
        raise
    except _Ambiguous:
        return "有多个同名版本，请补充歌手。"
    except _FAILURES:
        return "音箱投放结果未确认，请核对后再操作。" if api.submitted else failure


_STATES = {"playing": "播放中", "paused": "已暂停", "stopped": "已停止"}
_TRANSPORT = {"pause": "暂停", "resume": "继续播放", "stop": "停止播放",
              "previous": "上一首", "next": "下一首"}
_MODES = {"repeat_one": ("single", "单曲循环"), "repeat_all": ("loop", "列表循环"),
          "single": ("singlePlay", "单曲播放"), "sequence": ("order", "顺序播放"),
          "shuffle": ("random", "随机播放")}
_STEPS = {"volume_up": 5, "volume_down": 5, "forward": 15, "backward": 15}
_READ = {"status", "current", "volume"}
_ACTIONS = _READ.union(_MODES, _TRANSPORT, _STEPS, {"volume_set", "restart", "seek"})


def _mina(api, target):
    status = api("miot/mina/status?" + urlencode(target))
    _require(status["state"] in _STATES)
    return status


def _volume(status):
    value = status["volume"]
    _require(type(value) is int and 0 <= value <= 100)
    return value


def speaker_state(settings, *, check):
    """Return only the player's current state and validated HA-style attributes."""
    try:
        api = _API(settings, check)
        status = _mina(api, _target(api, settings))
        attrs = {}
        if status.get("volume") is not None:
            attrs["volume_level"] = _volume(status) / 100
        if type(status.get("position")) in (float, int) and 0 <= status["position"] <= 86400:
            attrs["media_position"] = status["position"]
        return dict(state="idle" if status["state"] == "stopped" else status["state"],
                    attributes=attrs)
    except PlanError:
        raise
    except _FAILURES:
        raise PlanError("无法核实绑定音箱的实时状态。") from None


def _media_action(api, target, action):
    """Resolve queue capabilities *before* dispatch. Never try a second write path."""
    pair = json.dumps([target["account_id"], target["device_id"]], ensure_ascii=False,
                      separators=(",", ":"))
    key = hashlib.sha256(("plugin:miot\0speaker:" + pair).encode()).digest()
    player_id = base64.urlsafe_b64encode(key).decode().rstrip("=")
    command = "play" if action == "resume" else action
    try:
        players = [p for p in api("media-players")["devices"] if p["id"] == player_id]
        _require(len(players) == 1)
        player = players[0]
        _require(player["type"] == "speaker" and player["available"] is True)
        _require(isinstance(player["capabilities"], list) and command in player["capabilities"])
    except PlanError:
        raise
    except _FAILURES:
        return False
    api(f"media-players/{player_id}/actions", dict(action=command), write=True)
    return True


def _artist_track(api, target, queue, playback, direction):
    artist = playback["artist"]
    current = queue["current_song"]["id"]
    _require(_plain(artist) and type(current) is int and current == playback["song_id"])
    pid, rows = _catalog(api)
    _require(queue["playlist_id"] == pid)
    choices, ids = {}, {}
    for i, song in enumerate(rows):
        if (song.get("type") != "local" or not _managed(song)
                or _key(song.get("artist") or "") != _key(artist)):
            continue
        _require(song["id"] not in ids and song.get("title") and _plain(song["title"]))
        title = _key(song["title"])
        ids[song["id"]] = title
        if title not in choices or str(song.get("format", "")).lower() == "flac":
            choices[title] = (i, song["id"])
    _require(current in ids and _key(queue["current_song"]["title"]) == ids[current])
    if len(choices) < 2:
        return None
    offset = 1 if direction == "next" else -1
    titles = list(choices)
    index, song_id = choices[titles[(titles.index(ids[current]) + offset) % len(titles)]]
    if pid == 0:
        _standalone(api, target, rows[index], song_id)
        return dict(direct=False, song_id=song_id, artist=artist)
    result = api("miot/player/play", dict(target, playlist_id=pid, song_id=song_id,
                                         start_index=index, play_mode="singlePlay"), write=True)
    actual = result["current_song"]["id"]
    _require(type(actual) is int and actual == song_id)
    return dict(direct=False, song_id=song_id, artist=artist)


def _catalog_skip(api, target, current, action, on_play):
    songs = [s for s in _pages(api, "songs")
             if s.get("type") in ("local", "remote") and _managed(s)]
    _require(type(current["id"]) is int and current.get("title"))
    index, = [i for i, row in enumerate(songs) if row["id"] == current["id"]
              and _key(row["title"]) == _key(current["title"])
              and (not current.get("artist") or _key(row["artist"]) == _key(current["artist"]))]
    index += 1 if action == "next" else -1
    if index < 0:
        return "已经是曲库第一首。"
    if index >= len(songs):
        return "已经是曲库最后一首。"
    song = songs[index]
    _standalone(api, target, song, song["id"])
    if on_play:
        on_play(dict(direct=False, song_id=song["id"], artist=""))
    return Accepted(f"已提交音箱{_TRANSPORT[action]}请求。")


def _transport(api, target, queue, action, playback, on_play):
    accepted = Accepted(f"已提交音箱{_TRANSPORT[action]}请求。")
    if _starlight(api) and action in ("next", "previous"):
        pid = queue["playlist_id"]
        _require(type(pid) is int and pid >= 0)
        if pid == 0 and not playback.get("artist"):
            return _catalog_skip(api, target, queue["current_song"], action, on_play)
    if (action in ("next", "previous") and not playback.get("artist")
            and queue.get("play_mode") in ("order", "singlePlay", "once")):
        idx = queue.get("current_index")
        if type(idx) is int:
            if idx == 0 and action == "previous":
                return "已经是歌单第一首。"
            if action == "next":
                playlists = _pages(api, "playlists") if _starlight(api) else api("miot/playlists")
                count, = [p["song_count"] for p in playlists
                          if p["id"] == queue["playlist_id"]]
                _require(type(count) is int and 0 <= idx < count)
                if idx == count - 1:
                    return "已经是歌单最后一首。"
    if action in ("next", "previous") and playback.get("artist"):
        changed = _artist_track(api, target, queue, playback, action)
        if not changed:
            return "本地曲库中没有这位歌手的其他歌曲。"
        if on_play:
            on_play(changed)
    elif queue and not _starlight(api) and _media_action(api, target, action):
        return accepted
    elif action in ("next", "previous"):
        result = api("miot/player/" + action, target, write=True)
        song_id = result["current_song"]["id"]
        _require(type(song_id) is int and song_id > 0)
        if not _starlight(api) or "state" in result:
            _require(result["state"] in ("paused", "playing"))
        if on_play:
            on_play(dict(direct=False, song_id=song_id, artist=""))
    elif action == "stop" and queue:
        _require(api("miot/player/stop", target, write=True)["message"] == "playlist stopped")
    else:
        expected = {"pause": "paused", "resume": "resumed", "stop": "stopped"}[action]
        _require(api("miot/mina/" + action, target, write=True)["message"] == expected)
    return accepted


def _seek(api, target, queue, action, value):
    if queue.get("can_seek") is False:
        return "这首歌暂时不能调整进度。"
    duration = queue.get("duration") or queue["current_song"]["duration"]
    _require(type(duration) in (float, int) and 3 <= duration <= 86400)
    if action in ("forward", "backward"):
        pos = queue["position"]
        _require(type(pos) in (float, int) and 0 <= pos <= duration)
        value = int(pos) + (value if action == "forward" else -value)
        value = max(0, min(int(duration) - 3, value))
    elif action == "restart":
        value = 0
    if not 0 <= value <= duration - 3:
        return "指定进度超出歌曲可跳转范围，本次未操作。"
    result = api("miot/player/seek", dict(target, position=value), write=True)
    _require(type(result["position"]) in (int, float) and result["position"] == value)
    return Accepted(f"已提交跳转到第 {value} 秒的请求。")


def control_speaker(settings, action, value, *, dry_run, check, playback=None, on_play=None,
                    on_submit=None, on_resume=None):
    """Control only the configured speaker. An uncertain submission is never replayed."""
    if not settings.enabled:
        return "未启用 Songloft 点歌。"
    if not isinstance(action, str) or action not in _ACTIONS:
        return "不支持这项音箱操作。"
    if action in _STEPS and value is None:
        value = _STEPS[action]
    if action in _STEPS or action in ("volume_set", "seek"):
        low = 1 if action in _STEPS else 0
        high = 100 if action.startswith("volume") else 86400
        if type(value) is not int or not low <= value <= high:
            return "请核对音量百分比或播放秒数，本次未操作。"
    elif value is not None:
        return "请核对音箱操作参数，本次未操作。"
    api = _API(settings, check, writable=dry_run is False and action not in _READ,
               on_submit=on_submit)
    if not api.token:
        return "请先配置 Songloft 专用令牌。"
    if dry_run and action not in _READ:
        return "预演匹配到音箱操作，未下发。"
    try:
        target = _target(api, settings)
        status = _mina(api, target)
        if action == "status":
            return f"音箱{_STATES[status['state']]}。"
        if action == "volume":
            return f"音箱音量为 {_volume(status)}%。"
        if action == "resume" and status["state"] != "paused":
            return "小爱音箱没有可继续的暂停曲目。"
        if action == "pause" and status["state"] != "playing":
            return "小爱音箱当前没有正在播放的曲目。"
        if action.startswith("volume_"):
            if action != "volume_set":
                value = max(0, min(100, _volume(status) + (value if action == "volume_up" else -value)))
            result = api("miot/mina/volume", dict(target, volume=value), write=True)
            _require(result["message"] == "success")
            return Accepted(f"已提交音箱音量设置，目标 {value}%。")

        playback = playback or {}
        queue = None
        directional = _starlight(api) and action in ("pause", "resume", "stop")
        if not playback.get("direct") and not directional:
            info = api("miot/player/status?" + urlencode(target))
            if info.get("current_song") and info.get("state") in ("playing", "paused"):
                queue = info
        if action == "current":
            title = queue["current_song"].get("title") if queue else None
            return f"音箱当前曲目《{title}》。" if title and _plain(title) else "无法确认当前曲名。"
        if not queue and action not in ("pause", "resume", "stop"):
            return "没有可核实的播放队列，直链歌曲不支持这项操作。"
        if action in _TRANSPORT:
            accepted = _transport(api, target, queue, action, playback, on_play)
            if action == "resume" and on_resume:
                on_resume()
            return accepted
        if action in _MODES:
            if playback.get("artist") and action not in ("repeat_one", "single"):
                return "按歌手点歌时不切换到全库播放模式。"
            mode, label = _MODES[action]
            if _starlight(api) and mode == "singlePlay":
                mode = "once"
            result = api("miot/player/mode", dict(target, play_mode=mode), write=True)
            _require(result["play_mode"] == mode)
            return Accepted(f"已提交音箱{label}请求。")
        return _seek(api, target, queue, action, value)
    except PlanError:
        raise
    except _FAILURES:
        return ("音箱操作结果未确认，请核对后再操作。" if api.submitted else
                "无法核实绑定音箱或当前播放状态，本次未操作。")
