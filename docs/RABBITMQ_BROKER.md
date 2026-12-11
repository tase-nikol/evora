# RabbitMQ Broker - API Reference

## Table of Contents
- [Installation](#installation)
- [RabbitMQBroker Class](#rabbitmqbroker-class)
- [Topology](#topology)
- [Retry Flow](#retry-flow)
- [Failure Handling and DLQ](#failure-handling-and-dlq)
- [Using an Existing Topic Exchange](#using-an-existing-topic-exchange)
- [Message Format](#message-format)
- [Usage Example](#usage-example)
- [Operational Notes](#operational-notes)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)

---

## Installation

The broker uses [aio-pika](https://aio-pika.readthedocs.io/) (>= 9.0), which is an optional dependency:

```bash
pip install "evora[rabbitmq]"
```

`evora.brokers.rabbitmq` imports `aio_pika` at module level, so import it only when you use RabbitMQ.

> Idempotency is independent of the broker. `RedisIdempotencyStore` still needs Redis, even when
> messages travel through RabbitMQ.

---

## RabbitMQBroker Class

```python
from evora.brokers.rabbitmq import RabbitMQBroker

broker = RabbitMQBroker(url="amqp://user:password@localhost:5672/")
```

### Constructor Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `url` | `str` | Required | AMQP connection URL |
| `exchange_name` | `str` | `"evora"` | Name of the durable direct exchange |
| `prefetch` | `int` | `50` | Channel QoS prefetch count (unacked messages in flight) |
| `exchange_type` | `str` | `"direct"` | Exchange type: `direct`, `topic`, `fanout` or `headers` |
| `declare_exchange` | `bool` | `True` | `False` = the exchange must already exist (passive check, never created or changed) |
| `bindings` | `Mapping[str, Sequence[str]] \| None` | `None` | Channel (queue name) → routing-key patterns to bind. Default: the channel name itself |
| `base_delay_ms` | `int` | `500` | Base retry delay (exponential backoff) |
| `max_delay_ms` | `int` | `30000` | Maximum retry delay cap (30 seconds) |

### Public Methods

| Method | Description |
|--------|-------------|
| `publish(channel, *, value, key=None, headers=None)` | Publish a persistent message to `channel` |
| `run_consumer(channels, handler, *, consumer_name)` | Consume `channels` concurrently until cancelled. `consumer_name` is currently unused |
| `schedule_retry(*, msg, raw_value, headers, attempt, error_type, error_message)` | Durable delayed retry (see [Retry Flow](#retry-flow)) |
| `close()` | Close the connection. Safe to call more than once |

The connection is opened lazily on first use, using `aio_pika.connect_robust`, so it reconnects
automatically after network failures. Connection setup is guarded by a lock.

---

## Topology

For each channel `<channel>` the broker declares, lazily and idempotently:

| Entity | Name | Notes |
|--------|------|-------|
| Exchange | `<exchange_name>` | Durable, `direct` |
| Main queue | `<channel>` | Durable, bound with routing key `<channel>`. Rejected messages are dead-lettered to `<channel>.dlq` |
| DLQ | `<channel>.dlq` | Durable, bound with routing key `<channel>.dlq` |
| Retry queue | `<channel>.retry.<attempt>` | Durable, created on demand. `x-message-ttl` = backoff delay, dead-letters back to `<channel>` |

Declarations are cached per channel, so `publish()` does not re-declare queues on every call.

Consuming a `*.dlq` channel is supported. It is declared as a plain durable queue.

> **Changing arguments on existing queues:** RabbitMQ refuses to redeclare a queue with different
> arguments (`PRECONDITION_FAILED`). If you already have a queue named `<channel>` created without the
> dead-letter arguments, delete it (or use a new `exchange_name` and queue names) before starting.

---

## Retry Flow

When a handler fails with a retryable error and attempts remain, the runtime calls
`schedule_retry()`:

1. The delay is computed as `base_delay_ms * 2^(next_attempt - 1)`, capped at `max_delay_ms`.
2. The message is published (persistent) to `<channel>.retry.<next_attempt>`, with headers
   `a = next_attempt` and `err = {type, message}`.
3. The original delivery is acked, so it is not redelivered.
4. When the TTL expires, RabbitMQ dead-letters the message through the exchange back to
   `<channel>`, where it is consumed again with the incremented attempt number.

With the defaults, delays are 1 s, 2 s, 4 s, ... up to 30 s. The Redis Streams broker starts one step earlier (500 ms, 1 s, 2 s, ...) because it computes the delay from the attempt that just failed, while RabbitMQ uses the next attempt number.

The retry is durable: scheduled retries live in RabbitMQ, not in process memory, so they survive
consumer restarts. The `message_id` is preserved across retries, which keeps idempotency checks
consistent.

If the ack of the original fails after the retry was published, the message may be delivered twice.
Idempotency protection (`event_id`) prevents duplicate processing.

---

## Failure Handling and DLQ

| Situation | Outcome |
|-----------|---------|
| Handler returns normally | Message acked |
| Handler calls `schedule_retry()` and returns | Original acked once by `schedule_retry()`, delayed copy queued |
| Evora decides to send to DLQ (fatal / contract error / retries exhausted) | `App` publishes an envelope to `<channel>.dlq` |
| Handler raises unexpectedly | Message is nacked without requeue and dead-lettered by RabbitMQ to `<channel>.dlq` |

Rejected messages are never requeued, which avoids hot loops on poison messages.

The DLQ name is always `<channel>.dlq`. Keep the `App` `dlq_suffix` at its default `".dlq"` when
using this broker.

---

## Using an Existing Topic Exchange

By default Evora owns a direct exchange and the channel name is both the queue name and the routing
key. To consume from an exchange that other systems already publish to, configure the topology:

```python
broker = RabbitMQBroker(
    url="amqp://user:password@localhost:5672/",
    exchange_name="app.commands",       # existing topic exchange
    exchange_type="topic",
    declare_exchange=False,              # fail if it does not exist; never alter it
    bindings={"employee.confirmed": ["employee.*.confirmed"]},   # queue -> patterns
)
```

In this mode:

- Each channel is a **queue name**; `bindings` decides which routing keys reach it. A channel
  without an entry is bound with its own name.
- **Retries and DLQ messages are routed straight to their queue** (through the default exchange),
  so they never depend on the exchange type or on routing keys. Nothing is published to the
  shared exchange for them, so other bindings on it (even `#`) never see retry or DLQ traffic.
- `publish(channel, ...)` sends to the exchange with `channel` as the routing key. It does not create a
  queue for channels that are not in `bindings`.
- Use **new queue names**. RabbitMQ rejects redeclaring an existing queue with different
  arguments, so do not point Evora at queues created by another system.
- Messages that are not Evora envelopes need a [codec](CODECS.md).

With the defaults (direct exchange, no `bindings`) the topology is exactly as before, so queues
created by earlier versions keep working.

---

## Message Format

Evora metadata travels in AMQP headers:

| Header | Meaning |
|--------|---------|
| `k` | Message key (from `key=` on publish) |
| `a` | Attempt number, 1-based. Stamped as `1` on publish if absent |
| `err` | Last error (`type`, `message`), set by `schedule_retry()` |

- Messages are published as `PERSISTENT` with `content_type="application/json"` and a generated
  UUID `message_id` (preserved on retries).
- On consume, header values are converted to strings for `Message.headers`. Structured values are
  JSON-encoded.
- `Message.attempt` comes from the `a` header, or `1` if it is missing or malformed.

---

## Usage Example

```python
import anyio
import redis.asyncio as redis
from pydantic import BaseModel

from evora.app import App, subscribe
from evora.brokers.rabbitmq import RabbitMQBroker
from evora.core import Event
from evora.errors import RetryableError
from evora.idempotency import IdempotencyPolicy
from evora.idempotency.redis_store import RedisIdempotencyStore


class UserCreated(Event):
    __version__ = 1

    class Data(BaseModel):
        user_id: int
        email: str

    data: Data

    @classmethod
    def event_type(cls):
        return "users.created"


@subscribe(
    UserCreated,
    channel="users.events",
    idempotency=IdempotencyPolicy(ttl_seconds=3600),
    retry="exponential",
    max_attempts=5,
    dlq=True,
)
async def handle_user_created(event: UserCreated, ctx):
    if event.data.user_id == 1:
        raise RetryableError("temporary failure")  # retried via the retry queues


async def main():
    broker = RabbitMQBroker(url="amqp://guest:guest@localhost:5672/", base_delay_ms=1000)
    idem = RedisIdempotencyStore(client=redis.Redis(host="localhost", port=6379))

    app = App(broker=broker, source="users-svc", idempotency_store=idem, strict=True)
    app.add_handler(handle_user_created)

    try:
        await app.run()
    finally:
        await broker.close()


anyio.run(main)
```

---

## Operational Notes

- **Scaling:** run several consumers on the same queue. RabbitMQ distributes messages round-robin, limited by `prefetch`.
- **Ordering:** not guaranteed with multiple consumers, and retried messages are redelivered after their delay.
- **Retry queues:** one queue per channel and attempt number. Their count is bounded by the handler's `max_attempts`.
- **Inspecting queues:**
  ```bash
  rabbitmqctl list_queues name messages consumers
  rabbitmqctl list_queues name messages | grep '\.dlq'
  ```
- **Replaying the DLQ:** consume `<channel>.dlq` (or use the management UI's shovel/move) and republish to `<channel>`.

---

## Testing

Unit tests run anywhere. Integration tests skip automatically when RabbitMQ is not reachable.

```bash
docker run -d --name evora-rmq -p 5672:5672 -p 15672:15672 rabbitmq:3-management

# default URL is amqp://guest:guest@localhost:5672/
RABBITMQ_URL="amqp://guest:guest@localhost:5672/" pytest tests/test_rabbitmq_broker.py -v
```

CI runs a `rabbitmq:3` service container.

---

## Troubleshooting

| Symptom | Likely cause |
|---------|--------------|
| `ProbableAuthenticationError: ACCESS_REFUSED` | Wrong credentials in `url`. The default `guest` user only works from localhost |
| `PRECONDITION_FAILED - inequivalent arg ...` | A queue with that name already exists with different arguments. See [Topology](#topology) |
| Messages vanish after handler errors | Make sure you are on a version where the main queue has the DLQ arguments, and check `<channel>.dlq` |
| Retries never come back | Check `<channel>.retry.<n>` queues exist and that the exchange name matches |
| Integration tests skipped | RabbitMQ is not reachable, or rejected the credentials in `RABBITMQ_URL` |
