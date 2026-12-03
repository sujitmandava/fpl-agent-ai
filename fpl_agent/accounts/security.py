"""Passwords, session tokens and rate limits. No home-made crypto.

* Passwords: argon2id via argon2-cffi with its RFC 9106 low-memory defaults
  (t=3, m=64 MiB, p=4). Hashes are upgraded on sign-in if the parameters change.
* Session and CSRF tokens: ``secrets.token_urlsafe(32)`` (256 bits). Only the
  SHA-256 of a session token is stored, so a leaked store can't be replayed.
* Comparisons of secrets use ``hmac.compare_digest``.
* Rate limits: a fixed-window counter per key, in memory. The API runs as one
  Cloud Run instance, so one process sees every request; a restart resets
  the counters (see the README's remaining risks).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()   # argon2id, RFC 9106 low-memory profile
_dummy_hash: str | None = None
_dummy_lock = threading.Lock()
# Each hash takes 64 MiB. The API has 512 MiB and serves up to 20 requests at
# once, so cap concurrent hashing; a burst of sign-ins queues instead of OOMing.
_hash_slots = threading.BoundedSemaphore(2)


def hash_password(password: str) -> str:
    with _hash_slots:
        return _hasher.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """True when *password* matches. With no stored hash (unknown account) it
    still runs one argon2 verify, so both cases take the same time."""
    global _dummy_hash
    if stored_hash is None:
        with _dummy_lock:
            if _dummy_hash is None:
                _dummy_hash = hash_password(secrets.token_urlsafe(16))
        with _hash_slots:
            try:
                _hasher.verify(_dummy_hash, password)
            except (VerificationError, InvalidHashError):
                pass
        return False
    with _hash_slots:
        try:
            return _hasher.verify(stored_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except InvalidHashError:
        return True


def new_token() -> str:
    return secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def same(a: str | None, b: str | None) -> bool:
    """Constant-time string equality; False if either is missing."""
    if not a or not b:
        return False
    return hmac.compare_digest(a.encode(), b.encode())


def email_key(email: str) -> str:
    """A stable, non-reversible key for an email (rate-limit buckets, lookups)."""
    return hashlib.sha256(email.encode()).hexdigest()


class RateLimiter:
    """Fixed-window counters: at most *limit* hits per *window* seconds per key.

    Bounded in memory: the oldest keys are dropped past *max_keys*.
    """

    def __init__(self, limit: int, window: float, max_keys: int = 20_000,
                 clock: Callable[[], float] = time.monotonic):
        self.limit, self.window, self.max_keys, self.clock = limit, window, max_keys, clock
        self._hits: OrderedDict[str, tuple[float, int]] = OrderedDict()
        self._lock = threading.Lock()

    def _current(self, key: str, now: float) -> tuple[float, int]:
        start, n = self._hits.get(key, (now, 0))
        if now - start >= self.window:
            start, n = now, 0
        return start, n

    def retry_after(self, key: str) -> int:
        """Seconds until *key* may try again; 0 if it may now."""
        with self._lock:
            now = self.clock()
            start, n = self._current(key, now)
            return max(1, int(start + self.window - now + 0.999)) if n >= self.limit else 0

    def hit(self, key: str) -> int:
        """Count one attempt. Returns retry_after (0 = allowed)."""
        with self._lock:
            now = self.clock()
            start, n = self._current(key, now)
            if n >= self.limit:
                return max(1, int(start + self.window - now + 0.999))
            self._hits[key] = (start, n + 1)
            self._hits.move_to_end(key)
            while len(self._hits) > self.max_keys:
                self._hits.popitem(last=False)
            return 0

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()
