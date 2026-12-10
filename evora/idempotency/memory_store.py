from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from .base import IdempotencyStore


@dataclass
class InMemoryIdempotencyStore(IdempotencyStore):
    """
    Process-local idempotency store with TTL expiry.

    Intended for tests, demos and single-process services. State is lost on restart and is
    not shared between processes, so it does NOT protect against duplicates across restarts
    or multiple consumers. Use ``RedisIdempotencyStore`` or ``SQLiteIdempotencyStore``
    when that matters.
    """

    clock: Callable[[], float] = time.monotonic
    _expires: dict[tuple[str, str], float] = field(default_factory=dict, init=False)

    async def seen(self, *, scope: str, event_id: str) -> bool:
        key = (scope, event_id)
        expires_at = self._expires.get(key)
        if expires_at is None:
            return False
        if expires_at <= self.clock():
            del self._expires[key]
            return False
        return True

    async def mark_seen(self, *, scope: str, event_id: str, ttl_seconds: int) -> None:
        now = self.clock()
        self._expires.setdefault((scope, event_id), now + ttl_seconds)
        # opportunistic cleanup so the dict does not grow without bound
        if len(self._expires) % 1024 == 0:
            for k in [k for k, exp in self._expires.items() if exp <= now]:
                del self._expires[k]
