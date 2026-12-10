"""Tests for the RabbitMQ broker (unit tests + integration tests against a live RabbitMQ)."""

import asyncio
import os
import uuid

import pytest

aio_pika = pytest.importorskip("aio_pika")

from evora.brokers.base import Message  # noqa: E402
from evora.brokers.rabbitmq import (  # noqa: E402
    RabbitMQBroker,
    _attempt_from_headers,
    _compute_delay_ms,
)

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")


@pytest.fixture
async def rabbit_url() -> str:
    """Skip the test unless RabbitMQ is reachable (set RABBITMQ_URL to override)."""
    try:
        conn = await aio_pika.connect(RABBITMQ_URL, timeout=2)
    except Exception as e:  # connection refused, auth failure, timeout...
        pytest.skip(f"RabbitMQ not usable at configured URL: {type(e).__name__}")
    await conn.close()
    return RABBITMQ_URL


# ---------------------------------------------------------------- unit tests


def test_compute_delay_exponential_and_capped():
    assert _compute_delay_ms(1) == 500
    assert _compute_delay_ms(2) == 1000
    assert _compute_delay_ms(3) == 2000
    assert _compute_delay_ms(10) == 30_000
    assert _compute_delay_ms(2, base=100, max_delay=150) == 150


@pytest.mark.parametrize(
    "headers,expected",
    [
        (None, 1),
        ({}, 1),
        ({"a": 3}, 3),
        ({"a": "4"}, 4),
        ({"a": "garbage"}, 1),
        ({"a": 0}, 1),
        ({"a": None}, 1),
        ({"other": 5}, 1),
    ],
)
def test_attempt_from_headers(headers, expected):
    assert _attempt_from_headers(headers) == expected


# ------------------------------------------------------- integration tests


def _name(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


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
async def test_publish_and_consume(rabbit_url):
    broker = RabbitMQBroker(url=rabbit_url, exchange_name=_name("ex"))
    ch = _name("ch")
    got: list[Message] = []

    async def handler(msg: Message) -> None:
        got.append(msg)

    try:
        await broker.publish(ch, value=b"hello", key="k1", headers={"x": "y"})
        await _run_until(broker, ch, handler, lambda: len(got) == 1)
    finally:
        await broker.close()

    assert got[0].value == b"hello"
    assert got[0].key == "k1"
    assert got[0].headers["x"] == "y"
    assert got[0].attempt == 1


@pytest.mark.asyncio
async def test_schedule_retry_redelivers_with_incremented_attempt(rabbit_url):
    broker = RabbitMQBroker(
        url=rabbit_url, exchange_name=_name("ex"), base_delay_ms=100, max_delay_ms=200
    )
    ch = _name("ch")
    got: list[Message] = []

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
        await broker.publish(ch, value=b"retry-me")
        await _run_until(broker, ch, handler, lambda: len(got) >= 2)
    finally:
        await broker.close()

    assert [m.attempt for m in got[:2]] == [1, 2]
    assert got[1].value == b"retry-me"
    assert got[0].message_id == got[1].message_id


@pytest.mark.asyncio
async def test_handler_exception_dead_letters_to_dlq(rabbit_url):
    broker = RabbitMQBroker(url=rabbit_url, exchange_name=_name("ex"))
    ch = _name("ch")
    dlq_got: list[Message] = []
    calls = 0

    async def failing(msg: Message) -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("unexpected")

    async def dlq_handler(msg: Message) -> None:
        dlq_got.append(msg)

    try:
        await broker.publish(ch, value=b"bad")
        await _run_until(broker, ch, failing, lambda: calls >= 1)
        await _run_until(broker, f"{ch}.dlq", dlq_handler, lambda: len(dlq_got) == 1)
    finally:
        await broker.close()

    assert calls == 1  # not requeued
    assert dlq_got[0].value == b"bad"


@pytest.mark.asyncio
async def test_consumer_crash_mid_message_redelivers(rabbit_url):
    """Failure injection: a consumer dies after receiving but before acking a message.

    RabbitMQ must return the unacked message to the queue so another consumer gets it.
    """
    ex = _name("ex")
    ch = _name("ch")
    started = asyncio.Event()

    async def hang_forever(msg: Message) -> None:
        started.set()
        await asyncio.Event().wait()  # never acks: simulates a crash mid-processing

    crashing = RabbitMQBroker(url=rabbit_url, exchange_name=ex)
    survivor = RabbitMQBroker(url=rabbit_url, exchange_name=ex)
    got: list[Message] = []

    async def ok(msg: Message) -> None:
        got.append(msg)

    try:
        await crashing.publish(ch, value=b"in-flight")
        task = asyncio.create_task(crashing.run_consumer([ch], hang_forever, consumer_name="c1"))
        async with asyncio.timeout(10):
            await started.wait()

        # "Kill" the consumer process: drop the connection without acking.
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await crashing.close()

        await _run_until(survivor, ch, ok, lambda: len(got) == 1)
    finally:
        await crashing.close()
        await survivor.close()

    assert got[0].value == b"in-flight"


@pytest.mark.asyncio
async def test_unacked_message_not_lost_when_connection_closes_before_retry(rabbit_url):
    """Failure injection: retry scheduling is durable, delayed copies survive consumer loss."""
    ex = _name("ex")
    ch = _name("ch")
    producer = RabbitMQBroker(url=rabbit_url, exchange_name=ex, base_delay_ms=300, max_delay_ms=300)
    got: list[Message] = []
    retried = asyncio.Event()

    async def fail_once(msg: Message) -> None:
        await producer.schedule_retry(
            msg=msg,
            raw_value=msg.value,
            headers=msg.headers,
            attempt=msg.attempt,
            error_type="RetryableError",
            error_message="boom",
        )
        retried.set()

    consumer = RabbitMQBroker(url=rabbit_url, exchange_name=ex)
    survivor = RabbitMQBroker(url=rabbit_url, exchange_name=ex)

    async def ok(msg: Message) -> None:
        got.append(msg)

    try:
        await producer.publish(ch, value=b"durable-retry")
        task = asyncio.create_task(consumer.run_consumer([ch], fail_once, consumer_name="c1"))
        async with asyncio.timeout(10):
            await retried.wait()
        # kill the first consumer right after it scheduled the retry
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await consumer.close()

        # a different consumer still receives the delayed retry, with attempt incremented
        await _run_until(survivor, ch, ok, lambda: len(got) == 1)
    finally:
        await producer.close()
        await consumer.close()
        await survivor.close()

    assert got[0].attempt == 2
    assert got[0].value == b"durable-retry"
