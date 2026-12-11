# Evora Quick Reference

## 🚀 Quick Start

### Installation
```bash
pip install evora                  # core + Redis Streams broker
pip install "evora[rabbitmq]"      # + RabbitMQ broker (aio-pika)
pip install "evora[otel]"          # + OpenTelemetry
```

Requires Python 3.11+.

### Basic Usage
```python
import asyncio

import redis.asyncio as redis
from pydantic import BaseModel

from evora.app import App, subscribe
from evora.brokers.redis_streams import RedisStreamsBroker
from evora.core import Event
from evora.idempotency import IdempotencyPolicy
from evora.idempotency.redis_store import RedisIdempotencyStore


# Define event
class UserEvent(Event):
    __version__ = 1  # explicit integer version is required in strict mode

    class Data(BaseModel):
        user_id: int
        action: str

    data: Data

    @classmethod
    def event_type(cls) -> str:
        return "users.events"


# Define handler
@subscribe(
    UserEvent,
    max_attempts=5,
    dlq=True,
    idempotency=IdempotencyPolicy(mode="event_id", ttl_seconds=86400),
)
async def handle_user_event(event: UserEvent, ctx):
    print(f"Processing: {event.data.user_id} - {event.data.action}")


# Setup app
async def main():
    r = redis.Redis(host="localhost", port=6379, decode_responses=False)

    app = App(
        broker=RedisStreamsBroker(client=r, group_id="my-service"),
        source="my-service",
        idempotency_store=RedisIdempotencyStore(client=r),
        strict=True,
    )
    app.add_handler(handle_user_event)

    await app.run()  # consume until cancelled


asyncio.run(main())
```

### Choosing a broker and an idempotency store

```python
# Brokers
from evora.brokers.redis_streams import RedisStreamsBroker   # production
from evora.brokers.rabbitmq import RabbitMQBroker            # production (pip install "evora[rabbitmq]")
from evora.brokers.memory import MemoryBroker                # tests only: no retries

broker = RabbitMQBroker(url="amqp://user:password@localhost:5672/")

# Idempotency stores
from evora.idempotency.redis_store import RedisIdempotencyStore    # shared, durable
from evora.idempotency.sqlite_store import SQLiteIdempotencyStore  # durable, single host
from evora.idempotency.memory_store import InMemoryIdempotencyStore  # tests
```

Any broker works with any idempotency store. See [RABBITMQ_BROKER.md](RABBITMQ_BROKER.md) and
[IDEMPOTENCY_STORES.md](IDEMPOTENCY_STORES.md).

---

## 📨 Publishing Events

```python
# Simple publish
event = UserEvent(data=UserEvent.Data(user_id=1, action="login"))
await app.publish(event)

# With a key (stored with the message; Redis streams keep messages ordered by id)
await app.publish(event, key=f"user-{event.data.user_id}")

# Custom channel
await app.publish(event, channel="users.important")

# With tracing
await app.publish(event, traceparent="00-<trace-id>-<span-id>-01")
```

---

## ⚠️ Error Handling

```python
from evora.errors import RetryableError, FatalError, ContractError

@subscribe(MyEvent, idempotency=IdempotencyPolicy(...))
async def handle_event(event: MyEvent, ctx):
    try:
        await process(event)

    except TimeoutError as e:
        # Transient failure → retry with exponential backoff
        raise RetryableError(f"Timeout: {e}") from e

    except ValueError as e:
        # Bad data → DLQ immediately, no retry
        raise ContractError(f"Invalid data: {e}") from e

    except PermissionError as e:
        # Business rule violation → DLQ immediately, no retry
        raise FatalError(f"Access denied: {e}") from e
```

**Error routing:**
- `RetryableError` → retried up to `max_attempts`, then DLQ
- `FatalError` → DLQ immediately
- `ContractError` → DLQ immediately
- Any other exception → treated as retryable

`ctx` gives you `ctx.envelope` (id, type, source, `meta`), `ctx.message` (channel, headers,
`attempt`) and `ctx.handler_name`.

---

## 🔧 Configuration

### Redis Streams broker
```python
broker = RedisStreamsBroker(
    client=redis_client,
    group_id="my-service",

    block_ms=2000,                 # XREADGROUP block time
    batch_size=50,                 # messages per poll

    base_delay_ms=500,             # retry backoff base
    max_delay_ms=30_000,           # retry backoff cap

    poison_idle_ms=60_000,         # idle this long → reclaim
    poison_max_deliveries=10,      # this many deliveries → DLQ
)
```
(`poison_check_interval_s` still exists but is unused: reclaiming happens in the consumer loop.)

### RabbitMQ broker
```python
broker = RabbitMQBroker(
    url="amqp://user:password@localhost:5672/",
    exchange_name="evora",
    prefetch=50,
    base_delay_ms=500,
    max_delay_ms=30_000,
    # existing topic exchange (see RABBITMQ_BROKER.md):
    # exchange_type="topic", declare_exchange=False,
    # bindings={"my.queue": ["orders.*.created"]},
)
```

### App
```python
app = App(
    broker=broker,
    source="my-service",         # service name stamped on published events
    idempotency_store=store,
    strict=True,                 # require idempotency policy + integer __version__
    dlq_suffix=".dlq",           # DLQ naming (keep in sync with the broker)
    telemetry=None,              # custom Telemetry
    codec=None,                  # custom Codec for non-Evora messages (see CODECS.md)
)
```

### Handler
```python
@subscribe(
    MyEvent,
    channel="custom.channel",    # default: MyEvent.event_type()
    max_attempts=5,              # attempts before the DLQ
    dlq=True,                    # route failures to <channel>.dlq
    idempotency=IdempotencyPolicy(mode="event_id", ttl_seconds=86400),
)
```
Retry delays are configured on the **broker** (`base_delay_ms`, `max_delay_ms`).

---

## 🔍 Monitoring

### Redis Streams
```bash
redis-cli XLEN users.events
redis-cli XINFO GROUPS users.events

# Pending entries (PEL)
redis-cli XPENDING users.events my-service
redis-cli XPENDING users.events my-service - + 100

# DLQ
redis-cli XLEN users.events.dlq
redis-cli XRANGE users.events.dlq - + COUNT 10

# Retry queue (ZSET)
redis-cli ZCARD users.events.retry.z
redis-cli ZRANGE users.events.retry.z 0 -1 WITHSCORES

# Idempotency keys (RedisIdempotencyStore, prefix "evora:idem")
redis-cli --scan --pattern "evora:idem:*" | head
redis-cli TTL "evora:idem:<handler>:<event_id>"
```

### RabbitMQ
```bash
rabbitmqctl list_queues name messages consumers
rabbitmqctl list_queues name messages | grep -E '\.dlq|\.retry\.'
```
The management UI shows the same, and lets you inspect messages (use "Reject requeue true" so
inspecting does not remove them).

### Telemetry hooks

Implement the `Telemetry` protocol (all arguments are keyword-only):

```python
class MyTelemetry:
    def on_consume_start(self, *, service, event_type, handler, event_id, attempt, attrs):
        return time.monotonic()                      # returned token is passed to on_consume_end

    def on_consume_end(self, token, *, outcome, error=None):
        # outcome: "success" | "retry" | "dlq" | "skip" | "error"
        metrics.histogram("handler_seconds").observe(time.monotonic() - token)
        metrics.counter(f"outcome_{outcome}").inc()

    def on_retry_scheduled(self, *, service, event_type, handler, event_id, attempt, next_attempt):
        ...

    def on_publish(self, *, service, event_type, channel):
        ...


app = App(..., telemetry=MyTelemetry())
```

Built in: `SimpleMetricsTelemetry` (in-process counters) and OpenTelemetry
(`evora_consume_total`, `evora_retry_total`, `evora_publish_total`,
`evora_handler_duration_seconds`; `pip install "evora[otel]"`).

---

## 🐛 Debugging

### Redis Streams
```bash
# Watch Redis commands
redis-cli MONITOR | grep -E "XADD|XREADGROUP|XACK|ZADD"

# View stream messages
redis-cli XRANGE users.events - + COUNT 10

# Find stuck messages (idle > 60 s)
redis-cli XPENDING users.events my-service - + 100

# Manual reclaim
redis-cli XCLAIM users.events my-service my-consumer 60000 <msg_id>

# Force ACK (dangerous!)
redis-cli XACK users.events my-service <msg_id>
```

### RabbitMQ
- Retries live in `<channel>.retry.<n>` queues and come back after their TTL.
- Failed messages are in `<channel>.dlq`. They stay there until you replay or purge them.
- A replayed message keeps its `a` (attempt) header. Reset it to `1` for a fresh retry budget.

---

## 🎯 Common Patterns

### Fan-out (multiple handlers)
```python
@subscribe(UserEvent, idempotency=IdempotencyPolicy(...))
async def send_email(event: UserEvent, ctx):
    await email_service.send(event.data.user_id)

@subscribe(UserEvent, idempotency=IdempotencyPolicy(...))
async def update_analytics(event: UserEvent, ctx):
    await analytics.track(event.data.user_id)

# Both handlers receive the same event and are deduplicated independently
# (idempotency is scoped per handler)
```

### Enrichment
```python
@subscribe(UserEvent, idempotency=IdempotencyPolicy(...))
async def enrich_and_forward(event: UserEvent, ctx):
    user = await db.get_user(event.data.user_id)
    enriched = UserEnrichedEvent(
        data=UserEnrichedEvent.Data(
            user_id=event.data.user_id, name=user.name, email=user.email
        )
    )
    await app.publish(enriched)
```

### Saga steps
```python
@subscribe(OrderPlacedEvent, idempotency=IdempotencyPolicy(...))
async def start_order_saga(event: OrderPlacedEvent, ctx):
    await inventory_service.reserve(event.data.order_id)
    await app.publish(InventoryReservedEvent(...))

@subscribe(InventoryReservedEvent, idempotency=IdempotencyPolicy(...))
async def charge_payment(event: InventoryReservedEvent, ctx):
    await payment_service.charge(event.data.order_id)
    await app.publish(PaymentChargedEvent(...))

# Idempotency skips duplicate deliveries of the same event. Keep side effects
# idempotent downstream too: the "seen" mark is written after the handler succeeds.
```

### Reading messages Evora did not write
Pass a `codec` to `App`. See [CODECS.md](CODECS.md).

---

## 🚨 Troubleshooting (short)

### Messages not processing
1. Is the consumer running and connected to the same broker, group and channel?
2. Redis: `redis-cli XINFO GROUPS <stream>` and `XPENDING <stream> <group>`.
   RabbitMQ: `rabbitmqctl list_queues name messages consumers`.
3. Check handler errors in the logs.

### High DLQ rate
1. Inspect DLQ messages (`XRANGE <stream>.dlq - + COUNT 10`, or the RabbitMQ UI).
2. Redis poison messages carry a `reason` field. Handler failures carry error details in the
   envelope's `meta`.
3. Common causes: invalid payloads (`ContractError`), business errors (`FatalError`), retries
   exhausted, crashed or hung consumers.

### Idempotency not working
1. Verify the handler has an `IdempotencyPolicy` and the app uses `strict=True`.
2. Redis store: `redis-cli TTL "evora:idem:<handler>:<event_id>"`.
3. Remember the event is marked after the handler succeeds, and dedup lasts for `ttl_seconds`.

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for more.

---

## 📚 Examples

- `examples/memory_ex.py`: in-memory broker
- `examples/redis_streams_idemp.py`: Redis with idempotency
- `examples/redis_poison_demo.py`: poison detection scenarios

```bash
docker run -d -p 6379:6379 redis:7-alpine
python examples/redis_poison_demo.py --consumer
```

---

## 📖 Documentation

- [README](../README.md): overview
- [REDIS_STREAMS_API.md](REDIS_STREAMS_API.md) · [RABBITMQ_BROKER.md](RABBITMQ_BROKER.md)
- [CODECS.md](CODECS.md) · [IDEMPOTENCY_STORES.md](IDEMPOTENCY_STORES.md)
- [SCHEMA_GOVERNANCE.md](SCHEMA_GOVERNANCE.md) · [POISON_MESSAGE_HANDLING.md](POISON_MESSAGE_HANDLING.md)
- [TROUBLESHOOTING.md](TROUBLESHOOTING.md) · [COMPARISON.md](COMPARISON.md)
- [examples/README.md](../examples/README.md)

---

## 🎓 Best Practices

1. Keep **strict mode** on.
2. Set an idempotency policy on every handler, and keep side effects idempotent downstream.
3. Classify errors correctly (retryable vs fatal vs contract).
4. Alert on **DLQ depth** and on queue/pending-list depth (Evora does not export these).
5. Version events explicitly, and run `evora schema check` in CI.
6. Don't rely on ordering with several consumers or across retries.
7. Test crash scenarios before production (kill a consumer mid-message).
8. Tune `poison_idle_ms` to be longer than your slowest handler (Redis).
9. Log structured data, including the event id and attempt.

---

## ⚡️ Tuning

1. Increase `batch_size` (Redis) or `prefetch` (RabbitMQ) for throughput, within what your handlers can hold.
2. Run several consumers for parallelism.
3. Use shorter idempotency TTLs if memory matters, but longer than your redelivery window.
4. Keep `poison_idle_ms` above your slowest handler to avoid false reclaims.
5. Measure on your own workload: Evora has not been benchmarked.

---

**Version:** 0.4.0 (Alpha)
**Last updated:** see [CHANGELOG.md](../CHANGELOG.md)
