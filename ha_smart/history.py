"""Short, process-local context for an authenticated conversation."""
import re
import threading
import unicodedata
from collections import OrderedDict

from .store import learnable


_PRIVATE = re.compile(
    r"://|www\.|授权码|口令码|访问凭证|bearer\s+|(?:key|cookie|authorization|passwd)\s*[:=]"
    r"|(?:sk-|gh[pousr]_|github_pat_)[a-z0-9_-]{12,}|eyJ[a-z0-9_-]+\.[a-z0-9_-]+\.",
    re.I,
)


def _safe(text):
    if not isinstance(text, str) or not 1 <= len(text) <= 2000 or not text.strip():
        return False
    value = unicodedata.normalize("NFKC", text)
    # Apply the phrase privacy checks but permit multi-line replies.
    return learnable(" ".join(value.splitlines())) and not _PRIVATE.search(value)


class History:
    """Keep up to three complete exchanges per thread, without a time cutoff."""

    def __init__(self):
        self._threads = OrderedDict()
        self._lock = threading.Lock()

    def get(self, thread, auth):
        with self._lock:
            entry = self._threads.get(thread)
            if not entry:
                return []
            revision, pairs = entry
            if revision != auth:
                del self._threads[thread]
                return []
            self._threads.move_to_end(thread)
            return [dict(turn=i, user=user, assistant=assistant)
                    for i, (user, assistant, _) in enumerate(pairs, 1)]

    def anchor(self, thread, auth, turn):
        """Only the executor may use this reference. Never expose it to the model."""
        with self._lock:
            revision, pairs = self._threads.get(thread, (None, ()))
            if revision == auth and type(turn) is int and 1 <= turn <= len(pairs):
                return pairs[turn - 1][2]
        return None

    def put(self, thread, auth, user, assistant, *, anchor=None):
        # A skipped pair must not make an older command appear to be the last one.
        if not auth or not thread or not all(thread) or not _safe(user) or not _safe(assistant):
            self.clear(thread)
            return
        with self._lock:
            revision, pairs = self._threads.pop(thread, (None, ()))
            previous = pairs[:2] if revision == auth else ()
            self._threads[thread] = (auth, ((user, assistant, anchor), *previous))
            if len(self._threads) > 256:
                self._threads.popitem(last=False)

    def discard_anchors(self, thread, auth, kind):
        """Retire consumed requests without renumbering history or losing other references."""
        with self._lock:
            revision, pairs = self._threads.get(thread, (None, ()))
            if revision == auth and pairs:
                self._threads[thread] = (auth, tuple(
                    (user, reply, None if isinstance(anchor, kind) else anchor)
                    for user, reply, anchor in pairs))

    def clear(self, thread):
        with self._lock:
            self._threads.pop(thread, None)
