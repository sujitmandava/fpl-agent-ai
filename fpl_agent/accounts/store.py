"""Where accounts live: a small storage interface and its SQLite implementation.

Three kinds of record, all keyed so one account can never touch another's:

* user: random id, normalised email (unique), argon2id password hash.
* session: SHA-256 of the session token → user id and expiry. The raw token
  only ever exists in the user's cookie.
* team settings: (user id, FPL team id) → the settings JSON. Two accounts can
  both plan the same FPL team; each keeps its own copy, so linking a team id
  can't overwrite anyone else's settings.

``SQLiteAccountStore`` is for development and tests (one file, or ``:memory:``).
Production uses ``FirestoreAccountStore`` (``firestore_store.py``), because
Cloud Run's disk is wiped on every restart.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Protocol

from fpl_agent.accounts.config import AccountsConfig


@dataclass(frozen=True)
class User:
    id: str
    email: str
    password_hash: str
    created_at: float


@dataclass(frozen=True)
class Session:
    token_hash: str
    user_id: str
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class TeamLink:
    team_id: int
    settings: dict
    updated_at: float


class AccountStore(Protocol):
    def create_user(self, email: str, password_hash: str) -> User | None:
        """New user, or None if the email is taken."""
    def get_user(self, user_id: str) -> User | None: ...
    def get_user_by_email(self, email: str) -> User | None: ...
    def set_password_hash(self, user_id: str, password_hash: str) -> None: ...
    def delete_user(self, user_id: str) -> None:
        """The user, their sessions and their team settings."""

    def create_session(self, token_hash: str, user_id: str, expires_at: float) -> None: ...
    def get_session(self, token_hash: str) -> Session | None: ...
    def delete_session(self, token_hash: str) -> None: ...
    def delete_user_sessions(self, user_id: str, keep: str | None = None) -> None:
        """Revoke every session of *user_id* except the one hashed *keep*."""

    def list_teams(self, user_id: str) -> list[TeamLink]: ...
    def get_team(self, user_id: str, team_id: int) -> TeamLink | None: ...
    def put_team(self, user_id: str, team_id: int, settings: dict, max_teams: int) -> bool:
        """Save settings, linking the team if new. False if that would exceed *max_teams*."""
    def delete_team(self, user_id: str, team_id: int) -> bool: ...


def new_user_id() -> str:
    return secrets.token_hex(16)


class SQLiteAccountStore:
    """Accounts in one SQLite file. Thread-safe (one connection, one lock)."""

    def __init__(self, path: str = "accounts.db"):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            if path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_user ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS team_settings (
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    team_id INTEGER NOT NULL,
                    settings TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (user_id, team_id)
                );
            """)

    def _one(self, sql: str, args: tuple) -> tuple | None:
        with self._lock:
            return self._conn.execute(sql, args).fetchone()

    def _run(self, sql: str, args: tuple) -> int:
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    # -- users
    def create_user(self, email: str, password_hash: str) -> User | None:
        user = User(new_user_id(), email, password_hash, time.time())
        try:
            self._run("INSERT INTO users (id, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
                      (user.id, user.email, user.password_hash, user.created_at))
        except sqlite3.IntegrityError:
            return None
        return user

    def get_user(self, user_id: str) -> User | None:
        row = self._one("SELECT id, email, password_hash, created_at FROM users WHERE id = ?", (user_id,))
        return User(*row) if row else None

    def get_user_by_email(self, email: str) -> User | None:
        row = self._one("SELECT id, email, password_hash, created_at FROM users WHERE email = ?", (email,))
        return User(*row) if row else None

    def set_password_hash(self, user_id: str, password_hash: str) -> None:
        self._run("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def delete_user(self, user_id: str) -> None:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for table in ("sessions", "team_settings"):
                    self._conn.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))
                self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    # -- sessions
    def create_session(self, token_hash: str, user_id: str, expires_at: float) -> None:
        self._run("INSERT INTO sessions (token_hash, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                  (token_hash, user_id, time.time(), expires_at))

    def get_session(self, token_hash: str) -> Session | None:
        row = self._one("SELECT token_hash, user_id, created_at, expires_at FROM sessions "
                        "WHERE token_hash = ?", (token_hash,))
        return Session(*row) if row else None

    def delete_session(self, token_hash: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))

    def delete_user_sessions(self, user_id: str, keep: str | None = None) -> None:
        self._run("DELETE FROM sessions WHERE user_id = ? AND token_hash != ?", (user_id, keep or ""))

    def purge_expired(self, now: float | None = None) -> int:
        return self._run("DELETE FROM sessions WHERE expires_at <= ?", (now or time.time(),))

    # -- team settings
    def list_teams(self, user_id: str) -> list[TeamLink]:
        with self._lock:
            rows = self._conn.execute("SELECT team_id, settings, updated_at FROM team_settings "
                                      "WHERE user_id = ? ORDER BY updated_at DESC", (user_id,)).fetchall()
        return [TeamLink(int(t), json.loads(s), u) for t, s, u in rows]

    def get_team(self, user_id: str, team_id: int) -> TeamLink | None:
        row = self._one("SELECT team_id, settings, updated_at FROM team_settings "
                        "WHERE user_id = ? AND team_id = ?", (user_id, team_id))
        return TeamLink(int(row[0]), json.loads(row[1]), row[2]) if row else None

    def put_team(self, user_id: str, team_id: int, settings: dict, max_teams: int) -> bool:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                exists = self._conn.execute("SELECT 1 FROM team_settings WHERE user_id = ? AND team_id = ?",
                                            (user_id, team_id)).fetchone()
                if not exists:
                    (n,) = self._conn.execute("SELECT COUNT(*) FROM team_settings WHERE user_id = ?",
                                              (user_id,)).fetchone()
                    if n >= max_teams:
                        self._conn.execute("ROLLBACK")
                        return False
                self._conn.execute(
                    "INSERT INTO team_settings (user_id, team_id, settings, updated_at) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (user_id, team_id) DO UPDATE SET settings = excluded.settings, "
                    "updated_at = excluded.updated_at",
                    (user_id, team_id, json.dumps(settings, separators=(",", ":")), time.time()))
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def delete_team(self, user_id: str, team_id: int) -> bool:
        return self._run("DELETE FROM team_settings WHERE user_id = ? AND team_id = ?",
                         (user_id, team_id)) > 0


def make_store(config: AccountsConfig) -> AccountStore:
    if config.store == "firestore":
        from fpl_agent.accounts.firestore_store import FirestoreAccountStore
        return FirestoreAccountStore.from_config(config)
    return SQLiteAccountStore(config.sqlite_path)
