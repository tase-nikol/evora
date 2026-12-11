from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import anyio

from .base import IdempotencyStore


@dataclass
class SQLiteIdempotencyStore(IdempotencyStore):
    """
    Durable idempotency store backed by SQLite (standard library only, no extra services).

    Survives restarts and is shared by processes on the same host using the same database
    file. It is NOT suitable for multiple hosts; use Redis (or a networked database store)
    for that. Blocking SQLite calls run in a worker thread so the event loop is not blocked.

    Args:
        path: Database file path, or ``":memory:"`` (single-process, non-durable).
        clock: Wall-clock source returning epoch seconds (injectable for tests).
    """

    path: str = "evora_idempotency.db"
    clock: Callable[[], float] = time.time
    _conn: sqlite3.Connection | None = field(default=None, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
            conn.execute(
                "CREATE TABLE IF NOT EXISTS evora_idempotency ("
                " scope TEXT NOT NULL, event_id TEXT NOT NULL, expires_at REAL NOT NULL,"
                " PRIMARY KEY (scope, event_id))"
            )
            conn.commit()
            self._conn = conn
        return self._conn

    def _seen(self, scope: str, event_id: str) -> bool:
        with self._lock:
            row = (
                self._connection()
                .execute(
                    "SELECT expires_at FROM evora_idempotency WHERE scope=? AND event_id=?",
                    (scope, event_id),
                )
                .fetchone()
            )
            return row is not None and float(row[0]) > self.clock()

    def _mark(self, scope: str, event_id: str, ttl_seconds: int) -> None:
        now = self.clock()
        with self._lock:
            conn = self._connection()
            conn.execute("DELETE FROM evora_idempotency WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT OR IGNORE INTO evora_idempotency (scope, event_id, expires_at)"
                " VALUES (?, ?, ?)",
                (scope, event_id, now + ttl_seconds),
            )
            conn.commit()

    async def seen(self, *, scope: str, event_id: str) -> bool:
        return await anyio.to_thread.run_sync(self._seen, scope, event_id)

    async def mark_seen(self, *, scope: str, event_id: str, ttl_seconds: int) -> None:
        await anyio.to_thread.run_sync(self._mark, scope, event_id, ttl_seconds)

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None
