"""Topology options of the RabbitMQ broker: topic exchanges, bindings, passive exchange."""

import asyncio
import uuid

import pytest

pytest.importorskip("aio_pika")

import aio_pika  # noqa: E402

from evora.app import App, Context, subscribe  # noqa: E402
from evora.brokers.base import Message  # noqa: E402
from evora.brokers.rabbitmq import RabbitMQBroker  # noqa: E402
from evora.errors import FatalError, RetryableError  # noqa: E402
from evora.idempotency import IdempotencyPolicy  # noqa: E402
from evora.idempotency.memory_store import InMemoryIdempotencyStore  # noqa: E402

from .helpers_foreign import EmployeeConfirmed, ForeignCodec, foreign_body  # noqa: E402

# ---------------------------------------------------------------- unit tests (no broker)


def test_defaults_keep_legacy_topology():
    b = RabbitMQBroker(url="amqp://x")
    assert b.exchange_type == "direct"
    assert b.declare_exchange is True
    assert b.bindings is None
    assert b._dead_letter_direct is False
    assert b._binding_keys("c") == ["c"]
    # exact arguments of queues that already exist on deployed brokers
    assert b._main_queue_arguments("c") == {
        "x-dead-letter-exchange": "evora",
        "x-dead-letter-routing-key": "c.dlq",
    }
    assert b._retry_queue_arguments("c", 1000) == {
        "x-message-ttl": 1000,
        "x-dead-letter-exchange": "evora",
        "x-dead-letter-routing-key": "c",
    }


def test_topic_exchange_uses_direct_dead_lettering():
    b = RabbitMQBroker(
        url="amqp://x",
        exchange_name="app.commands",
        exchange_type="topic",
        bindings={"q": ["employee.*.confirmed", "employee.*.synced"]},
    )
    assert b._dead_letter_direct is True
    assert b._binding_keys("q") == ["employee.*.confirmed", "employee.*.synced"]
    assert b._binding_keys("other") == ["other"]
    assert b._main_queue_arguments("q") == {
        "x-dead-letter-exchange": "",
        "x-dead-letter-routing-key": "q.dlq",
    }
    assert b._retry_queue_arguments("q", 500)["x-dead-letter-exchange"] == ""
    assert b._retry_queue_arguments("q", 500)["x-dead-letter-routing-key"] == "q"


def test_bindings_alone_enable_direct_dead_lettering():
    b = RabbitMQBroker(url="amqp://x", bindings={"q": ["k"]})
    assert b._dead_letter_direct is True


def test_invalid_exchange_type_rejected():
    with pytest.raises(ValueError, match="exchange_type"):
        RabbitMQBroker(url="amqp://x", exchange_type="bogus")


# ------------------------------------------------------- integration tests (live RabbitMQ)


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


class Foreign:
    """Stands in for a legacy system: owns a topic exchange and publishes raw messages."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.exchange_name = _name("foreign-topic")
        self.queues: list[str] = []
        self._conn: aio_pika.abc.AbstractConnection | None = None
        self._ch: aio_pika.abc.AbstractChannel | None = None
        self._exchange: aio_pika.abc.AbstractExchange | None = None

    async def __aenter__(self) -> "Foreign":
        self._conn = await aio_pika.connect(self.url)
        self._ch = await self._conn.channel()
        self._exchange = await self._ch.declare_exchange(
            self.exchange_name, aio_pika.ExchangeType.TOPIC, durable=True
        )
        return self

    async def publish(self, routing_key: str, body: bytes) -> None:
        assert self._exchange is not None
        await self._exchange.publish(
            aio_pika.Message(body=body, delivery_mode=aio_pika.DeliveryMode.PERSISTENT),
            routing_key=routing_key,
        )

    async def catch_all_queue(self) -> aio_pika.abc.AbstractQueue:
        assert self._ch is not None and self._exchange is not None
        q = await self._ch.declare_queue(_name("catch-all"), durable=False, auto_delete=True)
        await q.bind(self._exchange, routing_key="#")
        return q

    async def __aexit__(self, *exc: object) -> None:
        assert self._ch is not None and self._conn is not None
        for name in self.queues:
            await self._ch.queue_delete(name)
        await self._ch.exchange_delete(self.exchange_name)
        await self._conn.close()


def _broker(foreign: Foreign, queue: str, **kwargs) -> RabbitMQBroker:
    return RabbitMQBroker(
        url=foreign.url,
        exchange_name=foreign.exchange_name,
        exchange_type="topic",
        declare_exchange=False,
        bindings={queue: ["employee.*.confirmed"]},
        **kwargs,
    )


async def _run_until(broker, channel, handler, predicate, timeout=10.0):
    task = asyncio.create_task(broker.run_consumer([channel], handler, consumer_name="t"))
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.05)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_topic_binding_delivers_matching_keys_only(rabbit_url):
    q = _name("q")
    got: list[Message] = []

    async def handler(msg: Message) -> None:
        got.append(msg)

    async with Foreign(rabbit_url) as foreign:
        foreign.queues += [q, q + ".dlq"]
        broker = _broker(foreign, q)
        try:
            task = asyncio.create_task(broker.run_consumer([q], handler, consumer_name="t"))
            await asyncio.sleep(0.5)
            await foreign.publish("employee.create.confirmed", b"match")
            await foreign.publish("employee.create.failed", b"other")
            await foreign.publish("card.create.confirmed", b"other2")
            async with asyncio.timeout(10):
                while not got:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)  # give wrong deliveries time to (not) arrive
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            await broker.close()

    assert [m.value for m in got] == [b"match"]


@pytest.mark.asyncio
async def test_retry_returns_to_queue_on_topic_exchange(rabbit_url):
    q = _name("q")
    got: list[Message] = []

    async with Foreign(rabbit_url) as foreign:
        foreign.queues += [q, q + ".dlq", q + ".retry.2"]
        broker = _broker(foreign, q, base_delay_ms=100, max_delay_ms=200)

        async def handler(msg: Message) -> None:
            got.append(msg)
            if msg.attempt == 1:
                await broker.schedule_retry(
                    msg=msg,
                    raw_value=msg.value,
                    headers=msg.headers,
                    attempt=msg.attempt,
                    error_type="RetryableError",
                    error_message="boom",
                )

        try:
            task = asyncio.create_task(broker.run_consumer([q], handler, consumer_name="t"))
            await asyncio.sleep(0.5)
            await foreign.publish("employee.create.confirmed", b"retry-me")
            async with asyncio.timeout(10):
                while len(got) < 2:
                    await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        finally:
            await broker.close()

    assert [m.attempt for m in got[:2]] == [1, 2]
    assert got[1].value == b"retry-me"  # original bytes preserved


@pytest.mark.asyncio
async def test_rejected_message_dead_letters_without_touching_exchange(rabbit_url):
    q = _name("q")
    dlq_got: list[Message] = []
    calls = 0

    async def failing(msg: Message) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("unexpected")

    async def dlq_handler(msg: Message) -> None:
        dlq_got.append(msg)

    async with Foreign(rabbit_url) as foreign:
        foreign.queues += [q, q + ".dlq"]
        catch_all = await foreign.catch_all_queue()
        broker = _broker(foreign, q)
        try:
            task = asyncio.create_task(broker.run_consumer([q], failing, consumer_name="t"))
            await asyncio.sleep(0.5)
            await foreign.publish("employee.create.confirmed", b"bad")
            async with asyncio.timeout(10):
                while calls < 1:
                    await asyncio.sleep(0.05)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

            # also publish a DLQ message the way App does
            await broker.publish(q + ".dlq", value=b"from-app")
            await _run_until(broker, q + ".dlq", dlq_handler, lambda: len(dlq_got) == 2)

            # the catch-all ("#") binding saw the foreign publish but NOT the DLQ traffic
            seen = []
            while (m := await catch_all.get(fail=False)) is not None:
                seen.append(m.body)
        finally:
            await broker.close()

    assert calls == 1
    assert sorted(m.value for m in dlq_got) == [b"bad", b"from-app"]
    assert seen == [b"bad"]


@pytest.mark.asyncio
async def test_publish_to_unconfigured_channel_creates_no_queue(rabbit_url):
    q = _name("q")
    other = _name("some.routing.key")
    async with Foreign(rabbit_url) as foreign:
        foreign.queues += [q, q + ".dlq"]
        broker = _broker(foreign, q)
        try:
            await broker.publish(other, value=b"x")  # just a routing key on the exchange
        finally:
            await broker.close()
        conn = await aio_pika.connect(rabbit_url)
        ch = await conn.channel()
        try:
            with pytest.raises(aio_pika.exceptions.ChannelNotFoundEntity):
                await ch.get_queue(other, ensure=True)
        finally:
            await conn.close()


@pytest.mark.asyncio
async def test_declare_exchange_false_requires_existing_exchange(rabbit_url):
    broker = RabbitMQBroker(
        url=rabbit_url,
        exchange_name=_name("does-not-exist"),
        exchange_type="topic",
        declare_exchange=False,
        bindings={"q": ["k"]},
    )
    with pytest.raises(Exception):  # noqa: B017 - passive declare of a missing exchange
        await broker.publish("q", value=b"x")
    await broker.close()


# ------------------------------------------- end to end: foreign messages through App + codec


@pytest.mark.asyncio
async def test_end_to_end_foreign_messages_with_retry_dedup_and_dlq(rabbit_url):
    q = _name("emp")
    processed: list[tuple[str, int]] = []
    failing_once = {"done": False}

    @subscribe(
        EmployeeConfirmed,
        channel=q,
        max_attempts=3,
        idempotency=IdempotencyPolicy(ttl_seconds=60),
        dlq=True,
    )
    async def handler(event: EmployeeConfirmed, ctx: Context) -> None:
        if event.data.employee_id == "flaky" and not failing_once["done"]:
            failing_once["done"] = True
            raise RetryableError("temporary")
        if event.data.employee_id == "broken":
            raise FatalError("cannot process")
        processed.append((event.data.employee_id, ctx.message.attempt))

    dlq_got: list[Message] = []

    async def dlq_handler(msg: Message) -> None:
        dlq_got.append(msg)

    async with Foreign(rabbit_url) as foreign:
        foreign.queues += [q, q + ".dlq", q + ".retry.2"]
        broker = _broker(foreign, q, base_delay_ms=100, max_delay_ms=200)
        app = App(
            broker=broker,
            source="test",
            idempotency_store=InMemoryIdempotencyStore(),
            strict=True,
            codec=ForeignCodec(),
        )
        app.add_handler(handler)
        original_broken = foreign_body("broken", "k-broken")
        try:
            task = asyncio.create_task(app.run())
            await asyncio.sleep(0.7)
            await foreign.publish("employee.create.confirmed", foreign_body("ok", "k-ok"))
            dup = foreign_body("dup", "k-dup")
            await foreign.publish("employee.create.confirmed", dup)
            await foreign.publish("employee.create.confirmed", dup)  # redelivery, same key
            await foreign.publish("employee.create.confirmed", foreign_body("flaky", "k-flaky"))
            await foreign.publish("employee.create.confirmed", original_broken)
            async with asyncio.timeout(15):
                while len(processed) < 3:
                    await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await _run_until(broker, q + ".dlq", dlq_handler, lambda: len(dlq_got) == 1)
        finally:
            await broker.close()

    by_id = dict(processed)
    assert sorted(by_id) == ["dup", "flaky", "ok"]
    assert len(processed) == 3  # "dup" delivered twice, processed once
    assert by_id["ok"] == 1
    assert by_id["flaky"] == 2  # failed once, succeeded on the retry
    assert dlq_got[0].value == original_broken  # original foreign bytes, replayable
    assert dlq_got[0].headers["x-error-type"] == "FatalError"
