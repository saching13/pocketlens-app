"""Sign-in state in a small SQLite file: clients, pending sign-ins, codes and tokens.

Codes and tokens are stored only as SHA-256 hashes, so the file cannot be used to sign in.
A "grant" is one completed sign-in. Every token belongs to a grant, so one device can be
disconnected without affecting the others.
"""

import hashlib
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path

MAX_CLIENTS = 100
MAX_PENDING = 500
UNUSED_CLIENT_TTL = 86400

_SCHEMA = """
create table if not exists clients (
  id text primary key, info text not null, created real not null, used integer not null default 0);
create table if not exists pending (
  id text primary key, client_id text not null, params text not null, expires real not null);
create table if not exists codes (
  hash text primary key, client_id text not null, user_id text not null, params text not null,
  expires real not null);
create table if not exists grants (
  id integer primary key autoincrement, client_id text not null, user_id text not null);
create table if not exists tokens (
  hash text primary key, kind text not null, grant_id integer not null, expires real not null,
  used_at real);
create index if not exists tokens_grant on tokens (grant_id);
"""


def digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class AuthStore:
    def __init__(self, path: str | Path, now: Callable[[], float] = time.time):
        self.now = now
        # Create the file private to this user before SQLite writes to it.
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)

    def _one(self, sql: str, *params) -> sqlite3.Row | None:
        """Run one statement in its own transaction and return its first row."""
        with self._lock, self._db:
            return self._db.execute(sql, params).fetchone()

    def _purge(self) -> None:
        now = self.now()
        self._db.execute("delete from pending where expires <= ?", (now,))
        self._db.execute("delete from codes where expires <= ?", (now,))
        self._db.execute("delete from tokens where expires <= ?", (now,))
        self._db.execute("delete from grants where id not in (select grant_id from tokens)")

    # --- clients -----------------------------------------------------------------------

    def add_client(self, client_id: str, info: str) -> None:
        """Save a client. Ones that have never been signed in with are cleared to make room."""
        with self._lock, self._db:
            self._purge()
            self._db.execute(
                "delete from clients where used = 0 and created < ?",
                (self.now() - UNUSED_CLIENT_TTL,),
            )
            self._db.execute(
                """delete from clients where used = 0 and rowid in (
                     select rowid from clients where used = 0 order by created desc, rowid desc
                     limit -1 offset max(0, ? - (select count(*) from clients where used = 1)))""",
                (MAX_CLIENTS - 1,),
            )
            self._db.execute(
                "insert into clients (id, info, created) values (?, ?, ?)",
                (client_id, info, self.now()),
            )

    def client(self, client_id: str) -> str | None:
        row = self._one("select info from clients where id = ?", client_id)
        return row["info"] if row else None

    def client_count(self) -> int:
        return self._one("select count(*) as n from clients")["n"]

    # --- pending sign-ins and codes ----------------------------------------------------

    def add_pending(self, pending_id: str, client_id: str, params: str, ttl: float) -> None:
        with self._lock, self._db:
            self._purge()
            self._db.execute(
                "delete from pending where rowid in "
                "(select rowid from pending order by expires desc limit -1 offset ?)",
                (MAX_PENDING - 1,),
            )
            self._db.execute(
                "insert into pending values (?, ?, ?, ?)",
                (pending_id, client_id, params, self.now() + ttl),
            )

    def pending(self, pending_id: str) -> sqlite3.Row | None:
        return self._one(
            "select * from pending where id = ? and expires > ?", pending_id, self.now()
        )

    def take_pending(self, pending_id: str) -> sqlite3.Row | None:
        return self._one(
            "delete from pending where id = ? and expires > ? returning *", pending_id, self.now()
        )

    def add_code(self, code: str, client_id: str, user_id: str, params: str, ttl: float) -> None:
        self._one(
            "insert into codes values (?, ?, ?, ?, ?)",
            digest(code),
            client_id,
            user_id,
            params,
            self.now() + ttl,
        )

    def code(self, code: str) -> sqlite3.Row | None:
        return self._one(
            "select * from codes where hash = ? and expires > ?", digest(code), self.now()
        )

    def take_code(self, code: str) -> sqlite3.Row | None:
        return self._one(
            "delete from codes where hash = ? and expires > ? returning *", digest(code), self.now()
        )

    # --- grants and tokens -------------------------------------------------------------

    def add_grant(self, client_id: str, user_id: str) -> int:
        with self._lock, self._db:
            self._db.execute("update clients set used = 1 where id = ?", (client_id,))
            return self._db.execute(
                "insert into grants (client_id, user_id) values (?, ?)", (client_id, user_id)
            ).lastrowid

    def add_token(self, token: str, kind: str, grant_id: int, ttl: float) -> None:
        self._one(
            "insert into tokens (hash, kind, grant_id, expires) values (?, ?, ?, ?)",
            digest(token),
            kind,
            grant_id,
            self.now() + ttl,
        )

    def token(self, token: str, kind: str) -> sqlite3.Row | None:
        return self._one(
            """select t.*, g.client_id, g.user_id from tokens t join grants g on g.id = t.grant_id
               where t.hash = ? and t.kind = ? and t.expires > ?""",
            digest(token),
            kind,
            self.now(),
        )

    def use_refresh(self, token: str, grace: float) -> sqlite3.Row | None:
        """Mark a refresh token used, keeping the time of its first use.

        Returns None if it is gone, or was first used longer than the grace period ago.
        """
        now = self.now()
        return self._one(
            """update tokens set used_at = coalesce(used_at, ?) where hash = ? and kind = 'refresh'
               and coalesce(used_at, ?) >= ? and expires > ? returning *""",
            now,
            digest(token),
            now,
            now - grace,
            now,
        )

    def revoke_grant(self, grant_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("delete from tokens where grant_id = ?", (grant_id,))
            self._db.execute("delete from grants where id = ?", (grant_id,))

    def revoke_all(self) -> int:
        with self._lock, self._db:
            count = self._db.execute("select count(*) from grants").fetchone()[0]
            for table in ("tokens", "grants", "codes", "pending"):
                self._db.execute(f"delete from {table}")
            return count
