# Evora vs FastStream vs Celery

A short, honest guide to when to pick which tool.

> **Note:** the descriptions of FastStream and Celery below are a summary of their general design,
> written without re-checking their latest releases. Both projects evolve quickly. Verify
> details against their official documentation before making a decision.

## In one sentence

| Tool | What it is |
|------|------------|
| **Evora** | An opinionated event-processing runtime that *enforces* reliability rules (mandatory idempotency, explicit event versions, error classification, schema governance in CI). |
| **FastStream** | A flexible, broker-agnostic framework for writing message consumers and producers with a FastAPI-like developer experience. Reliability patterns are mostly up to you. |
| **Celery** | A distributed **task queue** for running background jobs (call a function later, on a worker). Not an event-contract framework. |

## Comparison

| | Evora | FastStream | Celery |
|---|---|---|---|
| Primary model | Domain events with versioned contracts | Messages and consumers | Tasks (function calls) |
| Typical question it answers | "How do I make event handling safe and consistent across services?" | "How do I consume and produce messages quickly with typed handlers?" | "How do I run this job in the background?" |
| Brokers | Redis Streams, RabbitMQ, in-memory | Several (Kafka, RabbitMQ, NATS, Redis, and others) | Several (RabbitMQ, Redis, SQS, and others) |
| Async-native | Yes (asyncio / anyio) | Yes | Primarily sync workers, with async support that varies |
| Idempotency | **Required** in strict mode, pluggable stores (Redis, SQLite, in-memory) | Implement yourself | Implement yourself (task design) |
| Retry and DLQ | Built in, durable backoff, structured DLQ | Available through middleware or broker features, varies by broker | Built-in task retries. Dead-letter handling depends on broker setup |
| Schema evolution checks | Built-in CLI (`evora schema check`) for CI | Not a core feature | Not applicable |
| Error classification | Retryable / Fatal / Contract | Your own code | Your own code |
| Maturity | Alpha, small | Established, active community | Very mature, huge ecosystem |
| Scheduling (cron) | No | Limited | Yes (Celery beat) |

## Choose Evora when

- You run several Python microservices exchanging events and want **one enforced policy** for
  idempotency, retries, DLQ and schema compatibility.
- You want breaking event changes caught in **CI**, not in production.
- You are happy with Redis Streams or RabbitMQ and an alpha-stage project.

## Choose FastStream when

- You need **more brokers** (Kafka, NATS, and so on) or a bigger community and ecosystem today.
- You prefer flexibility over enforced rules, or you already use FastAPI and want a similar style.

## Choose Celery when

- You need **background jobs**, scheduled tasks or a long-running worker fleet, not event contracts.
- You need a mature, battle-tested system with a large ecosystem of tooling.

## They can coexist

These tools solve different problems. A service can run Celery for scheduled jobs and use Evora for
cross-service domain events.

## Honest limitations of Evora today

- Alpha: APIs may change, and the failure-recovery paths have less production mileage than the alternatives.
- Fewer brokers (no Kafka, SQS or NATS).
- Delivery is **at-least-once with deduplication**, not true exactly-once (see the README).
- Python only. Other languages would have to follow the envelope format by hand.
