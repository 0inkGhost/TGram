from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from threading import Lock
from time import monotonic

COOKIE = "tgmcp_owner"
SESSION_SECONDS = 8 * 60 * 60
UNLOCK_SECONDS = 10 * 60


@dataclass(frozen=True)
class OwnerSession:
    csrf: str
    deadline: float


def _digest(token):
    if isinstance(token, str) and len(token) == 43 and token.isascii():
        return sha256(token.encode("ascii")).digest()
    return None


class DashboardAuth:
    def __init__(self):
        self._lock = Lock()
        self._grant = None
        self._grant_deadline = 0.0
        self._sessions = {}

    def issue_grant(self):
        token = token_urlsafe(32)
        with self._lock:
            self._grant = _digest(token)
            self._grant_deadline = monotonic() + UNLOCK_SECONDS
        return token

    def unlock(self, token):
        digest = _digest(token)
        if digest is None:
            return None
        with self._lock:
            now = monotonic()
            if self._grant is None or now >= self._grant_deadline or not compare_digest(digest, self._grant):
                return None
            self._grant = None
            self._sessions = {key: val for key, val in self._sessions.items() if now < val.deadline}
            cookie = token_urlsafe(32)
            self._sessions[_digest(cookie)] = OwnerSession(token_urlsafe(32), now + SESSION_SECONDS)
            return cookie

    def session(self, cookie):
        digest = _digest(cookie)
        if digest is None:
            return None
        with self._lock:
            session = self._sessions.get(digest)
            if session is not None and monotonic() < session.deadline:
                return session
            self._sessions.pop(digest, None)
            return None

    @staticmethod
    def check_csrf(session, values):
        return len(values) == 1 and values[0].isascii() and compare_digest(session.csrf, values[0])
