# Poison Message Handling

A *poison message* is one that can never be processed successfully, or that keeps killing the consumer that picks it up. This page describes what Evora does about them on each broker, and where the current limits are.

> Status: Evora is alpha (0.4.x). This page describes what the code does today, including the gaps.

## Two different failure modes

| Failure | Example | Handled by |
|---|---|---|
| Handler **raises** | Bad data, downstream outage | `App` (retry, DLQ) |
| Consumer **dies** while holding the message | `kill -9`, OOM, deploy mid-flight | Broker (redelivery) |

Do not confuse them. Most "poison" messages are the first kind and never need the broker-level machinery described below.

## 1. Handler raises: App-level semantics

`App` classifies the exception:

| Exception | Behaviour |
|---|---|
| `RetryableError` | Schedule a retry (broker-specific delay) until the handler's `max_attempts` is reached, then DLQ |
| `FatalError` | DLQ immediately |
| `ContractError` (bad envelope, unknown type, bad payload) | DLQ immediately |
| Any other exception | Treated as retryable |

The DLQ entry is written by `App` and contains the original envelope plus error details (with a custom [codec](CODECS.md), the original bytes are kept and error details go into headers).

The number of attempts here is governed by the handler's `RetryPolicy.max_attempts`. It is **not** governed by `poison_max_deliveries`.

## 2. Consumer dies: broker-level recovery

### Redis Streams

A message read through a consumer group stays in the group's Pending Entries List (PEL) until it is acknowledged. If the consumer dies, the entry stays pending.

Recovery is **on demand inside the consumer loop**. There is no separate background poison checker. On each loop iteration, `_reclaim_stuck` runs for every subscribed channel:

1. `XAUTOCLAIM` entries idle for at least `poison_idle_ms` (default 60 000 ms), up to 25 at a time. If the server does not support it, the code falls back to `XPENDING` + `XCLAIM`.
2. Reclaimed entries are decoded and processed like new ones.
3. Only when no reclaimed work is found does the loop read new messages with `XREADGROUP`.

Any consumer in the group can reclaim, so a surviving instance picks up the work of a crashed one after `poison_idle_ms`.

Relevant `RedisStreamsBroker` settings:

| Setting | Default | Meaning |
|---|---|---|
| `poison_idle_ms` | `60000` | A pending entry must be idle this long before it is reclaimed. Must be longer than your slowest handler, or you will get duplicate processing |
| `poison_max_deliveries` | `10` | If the message's attempt counter is above this when processed, it goes to the DLQ |
| `poison_check_interval_s` | `10.0` | **Unused.** Kept for backwards compatibility; reclaim is not interval-driven |
| `dlq_suffix` | `".dlq"` | DLQ stream name is `<channel><dlq_suffix>` |

#### What goes into the Redis DLQ from the broker

Two broker-level reasons exist. Both are written as stream entries on `<channel>.dlq`:

| `reason` | Other fields | When |
|---|---|---|
| `poison_max_attempts_exceeded` | `v` (original bytes), `attempt` | `attempt > poison_max_deliveries` when the message is processed |
| `broker_handler_exception` | `v`, `error` (class name), `message` | The handler passed to the broker raised. Safety net: `App` normally catches everything itself, so this means the `App` layer itself failed |

Inspect with:

```bash
redis-cli XRANGE "orders.created.dlq" - + COUNT 10
redis-cli XLEN   "orders.created.dlq"
```

#### Known limitation: crash loops are not counted

The attempt counter that `poison_max_deliveries` checks is the `a` field stored **in the message**. Evora increments it when it schedules a retry. Reclaiming an entry after a consumer crash does **not** increment it.

Consequence: a message that crashes the process every time (for example by exhausting memory) is reclaimed again and again with the same attempt number, and `poison_max_deliveries` never trips for it. Redis does track a per-entry delivery count (`XPENDING` shows it), but Evora does not use it yet.

Mitigations today:

- Watch for growth of the pending list: `redis-cli XPENDING <stream> <group>`.
- Alert on entries with a high delivery count: `redis-cli XPENDING <stream> <group> - + 10`.
- Move a stuck entry by hand with `XACK` after copying it to the DLQ.

Using the Redis delivery count is on the roadmap (see the [CHANGELOG](../CHANGELOG.md)).

### RabbitMQ

RabbitMQ handles consumer death itself: unacknowledged messages are requeued and redelivered when the channel or connection closes. Evora acks only after the handler finishes (and, for retries, after the retry has been published), so a crash leads to redelivery, not loss.

There is no `poison_*` tuning on this broker, and the same caveat applies: a message that kills the consumer every time will be redelivered indefinitely. A quorum queue with a `delivery-limit` argument is the usual broker-side answer; Evora does not configure it for you.

### Memory broker

No persistence and no redelivery. Intended for tests only.

## What to monitor

Evora does not export poison-specific metrics. Use what the broker gives you, plus the general telemetry described in the [README](../README.md):

- DLQ depth (`XLEN <channel>.dlq`, or the `.dlq` queue length in RabbitMQ).
- Redis pending entries and their idle time (`XPENDING`).
- `evora_consume_total` by `outcome`, and `evora_retry_total`, if you use `OTelTelemetry`.

## Testing the behaviour

- **Handler failure**: raise `RetryableError` in a handler with `max_attempts=3`; the message should land in the DLQ after the third attempt. `tests/test_integration_redis.py` and `tests/test_rabbitmq_broker.py` cover this.
- **Consumer crash (Redis)**: start a consumer whose handler never returns, cancel it, set a small `poison_idle_ms` on a second consumer, and watch the second one process the message.
- **Over-limit attempt (Redis)**: publish an entry whose `a` field is above `poison_max_deliveries`; it goes straight to the DLQ with reason `poison_max_attempts_exceeded`.

## Replaying from the DLQ

There is no replay helper yet (planned). To replay by hand, read the DLQ entry, take the `v` field (Redis) or the message body (RabbitMQ), fix the cause, and publish it again to the original channel. Because idempotency marks an event as seen only after a handler **succeeds**, a message that only ever failed can be replayed safely.

## Related

- [Redis Streams API](REDIS_STREAMS_API.md)
- [RabbitMQ broker](RABBITMQ_BROKER.md)
- [Troubleshooting](TROUBLESHOOTING.md)
- [Idempotency stores](IDEMPOTENCY_STORES.md)
