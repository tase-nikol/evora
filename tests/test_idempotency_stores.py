"""Tests for the Redis-free idempotency stores and duplicate-delivery behaviour."""

import asyncio

import pytest
from pydantic import BaseModel

from evora.app import App, subscribe
from evora.brokers.memory import MemoryBroker
from evora.core import Event
from evora.idempotency import IdempotencyPolicy
from evora.idempotency.memory_store import InMemoryIdempotencyStore
from evora.idempotency.sqlite_store import SQLiteIdempotencyStore


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(params=["memory", "sqlite"])
def store_and_clock(request, tmp_path):
    clock = Clock()
    if request.param == "memory":
        yield InMemoryIdempotencyStore(clock=clock), clock
    else:
        store = SQLiteIdempotencyStore(path=str(tmp_path / "idem.db"), clock=clock)
        yield store, clock
        store.close()


@pytest.mark.asyncio
async def test_seen_after_mark(store_and_clock):
    store, _ = store_and_clock
    assert not await store.seen(scope="h", event_id="e1")
    await store.mark_seen(scope="h", event_id="e1", ttl_seconds=60)
    assert await store.seen(scope="h", event_id="e1")


@pytest.mark.asyncio
async def test_scopes_are_independent(store_and_clock):
    store, _ = store_and_clock
    await store.mark_seen(scope="h1", event_id="e1", ttl_seconds=60)
    assert not await store.seen(scope="h2", event_id="e1")
    assert not await store.seen(scope="h1", event_id="e2")


@pytest.mark.asyncio
async def test_entries_expire(store_and_clock):
    store, clock = store_and_clock
    await store.mark_seen(scope="h", event_id="e1", ttl_seconds=10)
    clock.now += 9
    assert await store.seen(scope="h", event_id="e1")
    clock.now += 2
    assert not await store.seen(scope="h", event_id="e1")


@pytest.mark.asyncio
async def test_mark_is_idempotent_and_does_not_extend_ttl(store_and_clock):
    store, clock = store_and_clock
    await store.mark_seen(scope="h", event_id="e1", ttl_seconds=10)
    clock.now += 8
    await store.mark_seen(scope="h", event_id="e1", ttl_seconds=10)  # no-op (like SET NX)
    clock.now += 3
    assert not await store.seen(scope="h", event_id="e1")


@pytest.mark.asyncio
async def test_sqlite_store_survives_reopen(tmp_path):
    path = str(tmp_path / "idem.db")
    first = SQLiteIdempotencyStore(path=path)
    await first.mark_seen(scope="h", event_id="e1", ttl_seconds=3600)
    first.close()

    second = SQLiteIdempotencyStore(path=path)
    assert await second.seen(scope="h", event_id="e1")
    second.close()


class SampleEvent(Event):
    __version__ = 1

    class Data(BaseModel):
        n: int

    data: Data


@pytest.mark.asyncio
async def test_duplicate_delivery_is_processed_once(store_and_clock):
    """At-least-once delivery + idempotency store => handler side effect happens once."""
    store, _ = store_and_clock
    calls: list[int] = []

    @subscribe(
        SampleEvent,
        channel="dup.events",
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=False,
    )
    async def handler(event, ctx):
        calls.append(event.data.n)

    broker = MemoryBroker()
    app = App(broker=broker, source="t", idempotency_store=store, strict=True)
    app.add_handler(handler)

    # One envelope, delivered twice: simulates broker redelivery (same event id).
    raw = SampleEvent(data=SampleEvent.Data(n=1)).to_envelope(source="t").model_dump_json().encode()
    task = asyncio.create_task(app.run())
    try:
        await asyncio.sleep(0.1)
        await broker.publish("dup.events", value=raw)
        await broker.publish("dup.events", value=raw)
        await asyncio.sleep(0.3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert calls == [1]
