"""Tests for the pluggable codec (custom message formats)."""

import asyncio

import pytest

from evora.app import App, Context, subscribe
from evora.brokers.base import Message
from evora.brokers.memory import MemoryBroker
from evora.codec import EvoraCodec
from evora.core import Envelope, Event
from evora.errors import FatalError
from evora.idempotency import IdempotencyPolicy
from evora.idempotency.memory_store import InMemoryIdempotencyStore

from .helpers_foreign import EmployeeConfirmed, ForeignCodec, foreign_body

CHANNEL = "employee.confirmed"


def _make_app(handler, codec=None):
    broker = MemoryBroker()
    app = App(
        broker=broker,
        source="test",
        idempotency_store=InMemoryIdempotencyStore(),
        strict=True,
        codec=codec,
    )
    app.add_handler(handler)
    return app, broker


async def _run(app, broker, publish):
    task = asyncio.create_task(app.run())
    try:
        await asyncio.sleep(0.1)
        await publish(broker)
        await asyncio.sleep(0.3)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _collect_dlq(broker: MemoryBroker, channel: str, sink: list[Message]):
    async def collect(msg: Message) -> None:
        sink.append(msg)

    return asyncio.create_task(broker.run_consumer([channel], collect, consumer_name="dlq"))


def test_default_codec_is_evora_codec():
    app, _ = _make_app(_noop_handler)
    assert isinstance(app.codec, EvoraCodec)


@subscribe(
    EmployeeConfirmed, channel=CHANNEL, idempotency=IdempotencyPolicy(ttl_seconds=60), dlq=True
)
async def _noop_handler(event: EmployeeConfirmed, ctx: Context) -> None:
    return None


@pytest.mark.asyncio
async def test_custom_codec_decodes_foreign_message():
    seen: list[tuple[str, str, object]] = []

    @subscribe(
        EmployeeConfirmed,
        channel=CHANNEL,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        seen.append((event.data.employee_id, ctx.envelope.id, ctx.envelope.meta.get("tenant")))

    app, broker = _make_app(handler, ForeignCodec())

    async def publish(b: MemoryBroker) -> None:
        await b.publish(CHANNEL, value=foreign_body("e-1", "key-1"))

    await _run(app, broker, publish)
    assert seen == [("e-1", "key-1", "gr")]


@pytest.mark.asyncio
async def test_duplicate_foreign_message_is_processed_once():
    calls: list[str] = []

    @subscribe(
        EmployeeConfirmed,
        channel=CHANNEL,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        calls.append(event.data.employee_id)

    app, broker = _make_app(handler, ForeignCodec())

    async def publish(b: MemoryBroker) -> None:
        body = foreign_body("e-1", "same-key")
        await b.publish(CHANNEL, value=body)
        await b.publish(CHANNEL, value=body)  # redelivery: same idempotency key

    await _run(app, broker, publish)
    assert calls == ["e-1"]


@pytest.mark.asyncio
async def test_handler_failure_keeps_original_bytes_in_dlq():
    @subscribe(
        EmployeeConfirmed,
        channel=CHANNEL,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        raise FatalError("cannot process")

    app, broker = _make_app(handler, ForeignCodec())
    dlq: list[Message] = []
    original = foreign_body("e-9", "key-9")

    async def publish(b: MemoryBroker) -> None:
        await b.publish(CHANNEL, value=original)

    consumer = await _collect_dlq(broker, CHANNEL + ".dlq", dlq)
    try:
        await _run(app, broker, publish)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    assert len(dlq) == 1
    assert dlq[0].value == original  # replayable through the same codec
    assert dlq[0].headers["x-error-type"] == "FatalError"
    assert dlq[0].headers["x-error-message"] == "cannot process"
    assert dlq[0].headers["x-original-channel"] == CHANNEL


@pytest.mark.asyncio
async def test_undecodable_message_goes_to_dlq():
    calls: list[str] = []

    @subscribe(
        EmployeeConfirmed,
        channel=CHANNEL,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        calls.append("called")

    app, broker = _make_app(handler, ForeignCodec())
    dlq: list[Message] = []

    async def publish(b: MemoryBroker) -> None:
        await b.publish(CHANNEL, value=b"not json at all")

    consumer = await _collect_dlq(broker, CHANNEL + ".dlq", dlq)
    try:
        await _run(app, broker, publish)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    assert calls == []
    assert [m.value for m in dlq] == [b"not json at all"]
    assert dlq[0].headers["x-error"] == "contract"


@pytest.mark.asyncio
async def test_codec_returning_envelope_without_id_is_rejected():
    calls: list[str] = []

    class NoIdCodec(ForeignCodec):
        def decode(self, msg: Message, registry) -> tuple[Envelope, Event]:
            envelope, event = super().decode(msg, registry)
            envelope.id = ""
            return envelope, event

    @subscribe(
        EmployeeConfirmed,
        channel=CHANNEL,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        calls.append("called")

    app, broker = _make_app(handler, NoIdCodec())
    dlq: list[Message] = []

    async def publish(b: MemoryBroker) -> None:
        await b.publish(CHANNEL, value=foreign_body("e-1", "k"))

    consumer = await _collect_dlq(broker, CHANNEL + ".dlq", dlq)
    try:
        await _run(app, broker, publish)
    finally:
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)

    assert calls == []
    assert len(dlq) == 1
