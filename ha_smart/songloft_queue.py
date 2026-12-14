"""One-shot Songloft queue candidates. No polling, persistence or model access here."""
import hashlib
import json
import threading
import time
from dataclasses import dataclass, field

from . import songloft as sl
from .plan import PlanError
from .queue_store import _field


def _digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _device(settings):
    parts = (settings.url.rstrip("/"), settings.account_id, settings.device_id)
    # Preserve pre-upgrade MIoT queues. A provider change invalidates prepared songs.
    plugin = getattr(settings, "speaker_plugin", "miot")
    return _digest(*parts) if plugin == "miot" else _digest(*parts, plugin)


def _identity(data):
    # Never infer the active track from a past dispatch or the playlist cache.
    for key in ("song_id", "audio_id"):
        value = data.get(key)
        if (type(value) is int and value > 0) or (isinstance(value, str) and value.strip() not in ("", "0")):
            return _digest(key, str(value))
    return ""


def _seconds(value, default=0):
    return value if type(value) in (float, int) and 0 <= value <= 86400 else default


def _duration(song):
    source_data = song.get("source_data")
    info = source_data.get("songInfo") if isinstance(source_data, dict) else None
    for source in (song, info):
        if not isinstance(source, dict):
            continue
        seconds = _seconds(source.get("duration"))
        if seconds:
            return seconds
        ms = source.get("duration_ms")
        if type(ms) in (int, float) and _seconds(ms / 1000):
            return ms / 1000
    return 0


def _track(row):
    if not isinstance(row, dict):
        return None
    try:
        title, _ = _field(row.get("title"))
        artist, _ = _field(row.get("artist") or "")
    except ValueError:
        return None
    if title and sl._plain(title) and sl._plain(artist):
        return dict(title=title, artist=artist)
    return None


@dataclass(frozen=True, repr=False)
class _Prepared:
    title: str
    artist: str
    duration: float
    identity: str
    song_id: int | None
    _link: str
    _proof: str
    _once: object = field(default_factory=threading.Lock)


class QueuePort:
    """Bind the controller to one Songloft server, account and speaker."""
    def __init__(self, settings, check, on_submit=None, on_play=None):
        self.settings = settings
        self.check = check
        self.on_submit = on_submit
        self.on_play = on_play
        self._binding = _device(settings)
        self.deadline = None

    def _guard(self):
        self.check()
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise PlanError("音箱交接超时，请重新点歌。")
        if not self.settings.enabled or self._binding != _device(self.settings):
            raise PlanError("音箱绑定已变化，请重新点歌。")

    def binding(self):
        try:
            sl._target(sl._API(self.settings, self._guard), self.settings)
            return self._binding
        except PlanError:
            raise
        except sl._FAILURES:
            raise PlanError("无法核实唯一受管、在线且未编组的音箱。") from None

    def status(self):
        try:
            api = sl._API(self.settings, self._guard)
            live = sl._mina(api, sl._target(api, self.settings))
            position = _seconds(live.get("position"), None)
            sl._require(live["state"] != "playing" or position is not None)
            return dict(state=live["state"], position=position or 0,
                        duration=_seconds(live.get("duration")), identity=_identity(live))
        except PlanError:
            raise
        except sl._FAILURES:
            return dict(state="unknown", position=0, duration=0, identity="")

    def catalog(self, plan):
        """Return descriptions only. Online candidates are never resolved here."""
        self._guard()
        action, artist = plan["action"], plan["artist"]
        if action not in ("artist", "similar", "mix") or not sl._plain(artist):
            return []
        by_artist = action == "artist"
        if by_artist and not artist:
            return []
        choices = {}

        def add(row):
            if len(choices) >= 30:
                return
            track = _track(row)
            if track and (not by_artist or sl._key(track["artist"]) == sl._key(artist)):
                key = sl._key(track["title"]), sl._key(track["artist"])
                choices.setdefault(key, track)

        if not by_artist and (plan["tracks"] or action == "similar" or artist or plan["title"]):
            for row in plan["tracks"]:
                add(row)
            return list(choices.values())

        api = sl._API(self.settings, self._guard)
        try:
            _, rows = sl._catalog(api)
            for kind in ("local", "remote") if by_artist else ("local",):
                for row in rows:
                    if row.get("type") == kind and sl._managed(row):
                        add(row)
        except PlanError:
            raise
        except sl._FAILURES:
            raise PlanError("无法核实 Songloft 全曲库，本次未生成队列。") from None
        if by_artist and len(choices) < 30 and self.settings.online and self.settings.media_hosts:
            try:
                for code in sl._platforms(api):
                    before = len(choices)
                    try:
                        for row in sl._search(api, artist, code):
                            source = row.get("source_data") if isinstance(row, dict) else None
                            if isinstance(source, dict) and source.get("platform") == code:
                                add(row)
                    except PlanError:
                        raise
                    except sl._FAILURES:
                        continue
                    if len(choices) > before:
                        break
            except PlanError:
                raise
            except sl._FAILURES:
                pass  # An optional online lookup must not discard local matches.
        return list(choices.values())

    def _proof(self, title, artist, song_id, link):
        return _digest(self._binding, self.settings.online, self.settings.media_hosts,
                       title, artist, song_id, link)

    def prepare(self, track):
        """Resolve the exact recording and validate online audio without casting."""
        candidate = _track(track)
        if not candidate:
            return None
        api = sl._API(self.settings, self._guard)
        title, artist = candidate["title"], candidate["artist"]
        try:
            song, payload = sl._library(api, title, artist)
            link, song_id = "", None
            if payload:
                song_id = payload["song_id"]
            elif self.settings.online and self.settings.media_hosts:
                song, link, _ = sl._online(api, title, artist, self.settings, self._guard, True)
                if not song or not link:
                    return None
            else:
                return None
            matched = _track(song)
            if not matched or sl._key(matched["title"]) != sl._key(title):
                return None
            if artist and sl._key(matched["artist"]) != sl._key(artist):
                return None
            title, artist = matched["title"], matched["artist"]
            return _Prepared(title, artist, _duration(song), _identity(dict(song_id=song_id)),
                             song_id, link, self._proof(title, artist, song_id, link))
        except PlanError:
            raise
        except (sl._Ambiguous, *sl._FAILURES):
            return None

    def submit(self, prepared):
        """Revalidate the selected recording and binding; never retry a dispatch."""
        item = prepared
        self._guard()
        if (not isinstance(item, _Prepared)
                or item._proof != self._proof(item.title, item.artist, item.song_id, item._link)
                or not item._once.acquire(blocking=False)):
            raise PlanError("曲目、音箱绑定已变化或播放请求已使用，请重新点歌。")
        api = sl._API(self.settings, self._guard, writable=True, on_submit=self.on_submit)
        try:
            if item._link:
                payload = dict(url=item._link)
            else:
                song, payload = sl._library(api, item.title, item.artist)
                sl._require(song and payload["song_id"] == item.song_id
                            and sl._key(song.get("artist") or "") == sl._key(item.artist))
            direct = sl._dispatch(api, self.settings, payload)
            if self.on_play:
                self.on_play(dict(direct=direct, song_id=item.song_id, artist="",
                                  title=item.title, track_artist=item.artist))
            return True
        except PlanError:
            raise
        except (sl._Ambiguous, *sl._FAILURES):
            reason = ("音箱投放结果未确认，请核对后再操作。" if api.submitted else
                      "曲目或绑定音箱无法核实，本次未播放。")
            raise PlanError(reason) from None
