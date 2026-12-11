# Evora

**A reliability-first event processing runtime for Python microservices.**

[![PyPI](https://img.shields.io/pypi/v/evora.svg)](https://pypi.org/project/evora/)
[![CI](https://github.com/tase-nikol/evora/actions/workflows/ci.yml/badge.svg)](https://github.com/tase-nikol/evora/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Status: Alpha](https://img.shields.io/badge/Status-Alpha-orange.svg)](CHANGELOG.md)

**🌐 [Website](https://tase-nikol.github.io/evora/) | 📚 [Documentation](https://tase-nikol.github.io/evora/docs/) | [Examples](examples/) | [Changelog](CHANGELOG.md) | [Contributing](CONTRIBUTING.md)**

---

## 🎯 What is Evora?

Evora is a small runtime that sits between your message broker and your handlers and makes the
reliability patterns **mandatory** instead of optional: idempotency, explicit event versions,
classified errors, durable retries and a dead letter queue.

It is **not** a task queue or scheduler (see the [Celery comparison](docs/COMPARISON.md)) and not a broker. It
runs on top of Redis Streams or RabbitMQ. See [docs/COMPARISON.md](docs/COMPARISON.md) for how it
differs from FastStream and Celery.

> **Maturity:** Evora is **alpha** (see [Status](#-status)). The APIs can still change between
> minor versions. Pin a version range, for example `evora>=0.4,<0.5`.

### The problem

Most event-driven systems fail in production because:
- Developers forget to implement idempotency
- Retry logic is inconsistent across services
- Failed messages disappear without a trace
- Consumer crashes leave messages stuck
- Schema changes break consumers silently

### What Evora enforces

- **Strict mode by default:** a handler without an idempotency policy, or an event without an
  integer `__version__`, is rejected when it is registered
- **Explicit error classification:** `RetryableError`, `FatalError`, `ContractError`
- **Durable retries:** exponential backoff that survives restarts
- **Structured DLQ:** failed messages are kept with the error details
- **Schema governance:** a CLI that blocks breaking event changes in CI
- **Crash recovery:** unacknowledged messages are redelivered (Redis Streams also reclaims idle
  messages from crashed consumers)

---

## 🚀 Quick Start

### Installation

```bash
pip install evora                  # core + Redis Streams broker
pip install "evora[rabbitmq]"      # adds the RabbitMQ broker (aio-pika)
pip install "evora[otel]"          # adds OpenTelemetry support
```

Requires Python 3.11+.

### Your first event handler

```python
import asyncio

import redis.asyncio as redis
from pydantic import BaseModel

from evora.app import App, subscribe
from evora.brokers.redis_streams import RedisStreamsBroker
from evora.core import Event
from evora.idempotency import IdempotencyPolicy
from evora.idempotency.redis_store import RedisIdempotencyStore


# 1. Define your event
class UserRegisteredEvent(Event):
    __version__ = 1  # explicit version is required

    class Data(BaseModel):
        user_id: int
        email: str
        name: str

    data: Data

    @classmethod
    def event_type(cls) -> str:
        return "users.registered"


# 2. Define your handler
@subscribe(
    UserRegisteredEvent,
    max_attempts=5,
    dlq=True,
    idempotency=IdempotencyPolicy(mode="event_id", ttl_seconds=86400),
)
async def send_welcome_email(event: UserRegisteredEvent, ctx):
    # Deduplicated by event id, retried on RetryableError, sent to the DLQ when attempts run out
    await email_service.send(to=event.data.email, template="welcome")


# 3. Wire it up
async def main() -> None:
    r = redis.Redis(host="localhost", port=6379, decode_responses=False)

    app = App(
        broker=RedisStreamsBroker(client=r, group_id="email-service"),
        source="email-service",
        idempotency_store=RedisIdempotencyStore(client=r),
        strict=True,
    )
    app.add_handler(send_welcome_email)

    await app.run()  # consume until cancelled


asyncio.run(main())
```

### Publishing events

```python
event = UserRegisteredEvent(
    data=UserRegisteredEvent.Data(user_id=user.id, email=user.email, name=user.name)
)
await app.publish(event, key=f"user-{user.id}")
```

### Using RabbitMQ instead

Only the broker changes:

```python
from evora.brokers.rabbitmq import RabbitMQBroker

broker = RabbitMQBroker(url="amqp://user:password@localhost:5672/")
```

See [docs/RABBITMQ_BROKER.md](docs/RABBITMQ_BROKER.md).

---

## 💎 Core Concepts

### Strict mode

In strict mode (the default) `app.add_handler()` raises `ValueError` if a handler has no
`idempotency=IdempotencyPolicy(...)`, or if its event class has no integer `__version__`:

```python
@subscribe(MyEvent)                      # no idempotency policy
async def handler(event, ctx): ...

app.add_handler(handler)                 # ValueError
```

### Error classification

```python
from evora.errors import ContractError, FatalError, RetryableError

@subscribe(OrderEvent, idempotency=IdempotencyPolicy())
async def process_order(event: OrderEvent, ctx):
    try:
        await payment_service.charge(event.data.order_id)
    except PaymentTimeoutError:
        raise RetryableError("payment service timeout")   # retried with backoff
    except InvalidCardError:
        raise FatalError("invalid payment method")        # DLQ immediately
    except MalformedEventError:
        raise ContractError("invalid event structure")    # DLQ immediately
```

An unclassified exception is treated as retryable.

### Retries

A `RetryableError` (or unknown exception) is retried while attempts remain
(`max_attempts` on `@subscribe`, default 5). The retry is scheduled **in the broker**, so it
survives a restart. The delay is exponential and configured on the broker
(`base_delay_ms=500`, `max_delay_ms=30_000` by default):

| Broker | How a retry is stored |
|---|---|
| Redis Streams | ZSET delay queue; a background scheduler re-adds due messages to the stream |
| RabbitMQ | per-attempt queue `<channel>.retry.<n>` with a TTL, dead-lettered back to the main queue |

When attempts run out (or the error is fatal or a contract error) the message goes to the DLQ.

### Idempotency and delivery guarantees

Events are deduplicated by event id through an **idempotency store**:

| Store | Durable | Multi-process | Use for |
|---|:--:|:--:|---|
| `RedisIdempotencyStore` | yes | yes (and multi-host) | production |
| `SQLiteIdempotencyStore` | yes | same host | single-host services without Redis |
| `InMemoryIdempotencyStore` | no | no | tests |

You can also write your own (two async methods). See
[docs/IDEMPOTENCY_STORES.md](docs/IDEMPOTENCY_STORES.md).

> **Be precise about "exactly-once".** No broker gives true exactly-once delivery. Evora provides
> **at-least-once delivery plus deduplication** by event id. Two gaps remain, so design handlers
> accordingly:
> - The event is marked as seen **after** the handler succeeds. A crash between the side effect
>   and the mark makes the handler run again. Side effects such as payments should also be
>   idempotent downstream (for example, pass the event id as an idempotency key to the payment
>   provider).
> - Deduplication lasts for `ttl_seconds`. A duplicate arriving later is processed again.

### Dead letter queue

Failed messages are published to `<channel>.dlq`:

- **Redis Streams:** a stream. Handler failures publish the envelope with the error details in its
  `meta`. Entries the broker itself dead-letters are written with `v` (original bytes),
  `reason` (`poison_max_attempts_exceeded` or `broker_handler_exception`) and `attempt`.
- **RabbitMQ:** a durable queue. For Evora envelopes, the error details are in the envelope's `meta`;
  with a custom codec the original bytes are kept and details are in headers (`x-error-type`, ...).

Messages stay in the DLQ until you replay or purge them. Evora does not replay them automatically.

### Poison message detection (Redis Streams)

If a consumer crashes mid-message, the message stays pending. The Redis broker reclaims messages
idle for more than `poison_idle_ms` (default 60 s) and routes them to the DLQ after
`poison_max_deliveries` (default 10) failed deliveries, so a message that keeps crashing consumers
cannot block the stream. On RabbitMQ, unacknowledged messages are returned to the queue when the
consumer connection closes.

### Typed event contracts

```python
class UserEvent(Event):
    __version__ = 2                      # explicit version required

    class Data(BaseModel):               # the inner Data class defines the schema
        user_id: int
        email: str
        name: str | None = None          # made optional in v2

    data: Data
```

Messages that fail validation are contract failures and go to the DLQ without retries.

### Consuming messages Evora did not write (codecs)

A `Codec` lets an `App` read other message formats, so you can put Evora in front of an existing
system without changing its producers. Combined with the RabbitMQ topology options
(`exchange_type`, `bindings`) it can also consume from an existing topic exchange.
See [docs/CODECS.md](docs/CODECS.md).

### Schema governance CLI

```bash
# Export a baseline (commit it, or produce it in CI)
evora schema export myapp/events.py:UserCreated -o baselines/user_created.json

# Fail the build on breaking changes
evora schema check baselines/user_created.json myapp/events.py:UserCreated
```

- **Non-breaking:** optional fields added, fields made optional, enum values added
- **Breaking:** fields removed, fields made required, type changes, enum values removed
- Also enforces `__version__` bumps and a stable `event_type()`
- Text and JSON output (`--format json`) for CI

Events need the nested `Data` pattern shown above. See
[docs/SCHEMA_GOVERNANCE.md](docs/SCHEMA_GOVERNANCE.md) for the full reference.

---

## 🔌 Brokers

| | Redis Streams | RabbitMQ | Memory |
|---|---|---|---|
| Install | included | `evora[rabbitmq]` | included |
| Messages persisted | depends on Redis persistence (AOF/RDB) | durable queues + persistent messages | no |
| Durable retries | ZSET delay queue | TTL retry queues | not implemented |
| Crash recovery | pending list reclaim + poison detection | unacked messages return to the queue | n/a |
| Existing topic exchange | n/a | yes (`bindings`, `exchange_type`) | n/a |
| Use for | production | production | unit tests, demos |

- The **memory broker has no retry support**; a retryable error will not be retried. Use it for
  handler tests that do not exercise retries.
- Idempotency is stored separately (Redis, SQLite or memory), whichever broker you use.

---

## 📊 Reliability Guarantees

| Property | How | Notes |
|---|---|---|
| At-least-once delivery | acknowledge after the handler finishes | redelivery on crash |
| Effectively-once processing | idempotency store, keyed by event id | within the TTL, see caveats above |
| Durable retry | broker-side delay (ZSET / TTL queues) | survives restarts |
| Retry exhaustion → DLQ | `max_attempts` | |
| Crash recovery | pending-list reclaim (Redis) / redelivery (RabbitMQ) | |
| Ordering | ordered by id within a Redis stream | **not** preserved across retries or with several consumers |

---

## 🔧 Configuration Reference

### Redis Streams broker

```python
broker = RedisStreamsBroker(
    client=redis_client,
    group_id="my-service",              # consumer group name
    consumer_name=None,                 # auto-generated if None

    block_ms=2000,                      # XREADGROUP block time
    batch_size=50,                      # messages per poll
    mkstream=True,                      # create the stream if missing

    base_delay_ms=500,                  # retry backoff base
    max_delay_ms=30_000,                # retry backoff cap
    retry_zset_suffix=".retry.z",

    poison_idle_ms=60_000,              # idle this long => reclaim
    poison_max_deliveries=10,           # this many deliveries => DLQ

    dlq_suffix=".dlq",
)
```

### RabbitMQ broker

```python
broker = RabbitMQBroker(
    url="amqp://user:password@localhost:5672/",
    exchange_name="evora",
    prefetch=50,
    base_delay_ms=500,
    max_delay_ms=30_000,
    # to consume from an existing exchange:
    # exchange_type="topic", declare_exchange=False,
    # bindings={"my.queue": ["orders.*.created"]},
)
```

### App

```python
app = App(
    broker=broker,
    source="my-service",                # service name, stamped on published events
    idempotency_store=store,
    strict=True,                        # enforce best practices
    dlq_suffix=".dlq",                  # keep in sync with the broker
    telemetry=None,                     # custom Telemetry implementation
    codec=None,                         # custom Codec for non-Evora messages
)
```

### Handler

```python
@subscribe(
    MyEvent,
    channel=None,                       # defaults to MyEvent.event_type()
    max_attempts=5,                     # attempts before the DLQ
    dlq=True,
    idempotency=IdempotencyPolicy(mode="event_id", ttl_seconds=86400),
)
async def my_handler(event: MyEvent, ctx): ...
```

`ctx` exposes `ctx.envelope` (id, type, source, `meta`, ...), `ctx.message` (channel, headers,
`attempt`) and `ctx.handler_name`.

---

## 🔍 Observability

**Telemetry hooks** are called for consume, retry and publish. Built-in implementations:
`SimpleMetricsTelemetry` (in-process counters such as `consume.success` and `retry.scheduled`) and
OpenTelemetry (`pip install "evora[otel]"`) with spans per message and these metrics:

- `evora_consume_total` (with an `outcome` attribute)
- `evora_retry_total`
- `evora_publish_total`
- `evora_handler_duration_seconds`

**Queue depth and DLQ size are not exported by Evora.** Watch them on the broker:

```bash
# Redis Streams
redis-cli XLEN users.events.dlq
redis-cli XPENDING users.events my-service
redis-cli ZCARD users.events.retry.z

# RabbitMQ
rabbitmqctl list_queues name messages consumers
```

---

## 🧪 Testing

### Unit tests (no services)

```python
from evora.app import App
from evora.brokers.memory import MemoryBroker
from evora.idempotency.memory_store import InMemoryIdempotencyStore

app = App(
    broker=MemoryBroker(),
    source="test",
    idempotency_store=InMemoryIdempotencyStore(),
)
app.add_handler(my_handler)
```

Remember that the memory broker does not retry.

### Integration tests

The test suite includes integration tests for Redis Streams and RabbitMQ. They skip themselves
when the service is unreachable:

```bash
docker run -d -p 6379:6379 redis:7
docker run -d -p 5672:5672 rabbitmq:3
pip install -e ".[dev,otel]"
pytest
# custom RabbitMQ location:  RABBITMQ_URL=amqp://user:pass@host:5672/ pytest
```

The RabbitMQ tests include failure injection (a consumer killed mid-message, a retry scheduled
and the consumer lost).

---

## 📚 Examples and Documentation

**Examples:** [examples/](examples/): in-memory, Redis with idempotency, and a poison-message demo.

**Reference:**
- [docs/QUICK_REFERENCE.md](docs/QUICK_REFERENCE.md): API cheat sheet
- [docs/REDIS_STREAMS_API.md](docs/REDIS_STREAMS_API.md): Redis Streams broker
- [docs/RABBITMQ_BROKER.md](docs/RABBITMQ_BROKER.md): RabbitMQ broker, retries, topic exchanges
- [docs/CODECS.md](docs/CODECS.md): reading messages Evora did not write
- [docs/IDEMPOTENCY_STORES.md](docs/IDEMPOTENCY_STORES.md): Redis, SQLite, in-memory, custom
- [docs/SCHEMA_GOVERNANCE.md](docs/SCHEMA_GOVERNANCE.md): schema CLI and CI usage
- [docs/POISON_MESSAGE_HANDLING.md](docs/POISON_MESSAGE_HANDLING.md): poison detection internals
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md): common problems
- [docs/COMPARISON.md](docs/COMPARISON.md): Evora vs FastStream vs Celery

---

## ⚠️ Known Limitations

- Alpha software with limited production mileage.
- Python only. Other languages would have to produce Evora envelopes (or use a codec).
- Brokers: Redis Streams and RabbitMQ only (no Kafka, SQS or NATS yet).
- Handlers are async. Sync code (for example a blocking ORM) needs to be run in a thread by the
  handler.
- Publishing from synchronous code needs an event loop; there is no sync publish helper yet.
- No built-in DLQ replay tool and no built-in scheduler.
- Performance has not been benchmarked, so this README makes no throughput claims.

---

## 🔮 Roadmap

**Done**
- v0.1 to v0.2: strict mode, error classification, Redis Streams broker, durable retries,
  poison detection, idempotency, structured DLQ, schema governance CLI
- v0.3: RabbitMQ broker, in-memory and SQLite idempotency stores, failure-injection tests
- v0.4: pluggable codec, RabbitMQ topic exchange and bindings

**Planned (v0.5)**
- Sync handlers and a sync publish helper
- Configurable retry delays and DLQ length cap
- Lease-first idempotency mode
- DLQ replay helper
- OpenTelemetry tracing, Prometheus metrics, structured logging

**Later:** outbox pattern, Kafka broker, admin CLI, benchmarks. See [CHANGELOG.md](CHANGELOG.md).

---

## 🤝 Contributing

Contributions are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

```bash
git clone https://github.com/tase-nikol/evora.git
cd evora
python -m venv venv && source venv/bin/activate
pip install -e ".[dev,otel]"

ruff check .          # lint (CI)
mypy evora            # strict type check (CI)
pytest                # tests
```

---

## 📄 License

Evora is released under the [MIT License](LICENSE).

## 🙏 Acknowledgments

Inspired by AWS SQS (visibility timeout, DLQ patterns), Kafka (consumer groups), Celery (task
retries), Temporal (durable execution) and Redis Streams (pending list, consumer groups).

---

## 🎯 Status

**Version:** 0.4.0 (Alpha)
**Brokers:** Redis Streams, RabbitMQ (and an in-memory broker for tests)
**Next:** v0.5 (see the roadmap)
