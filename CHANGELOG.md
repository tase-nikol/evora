# Changelog

All notable changes to Evora will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Planned for v0.5.0
- Sync handlers (run in a worker thread) and a sync publish helper
- Configurable retry delay list and DLQ maximum length
- Lease-first idempotency mode (acquire before processing, release on failure)
- DLQ replay helper that resets the attempt counter
- OpenTelemetry tracing integration
- Prometheus metrics export
- Structured logging with correlation IDs

### Planned for later
- Outbox pattern for transactional publishing
- Kafka broker implementation
- Admin CLI tools
- Message replay utilities
- Performance benchmarking suite
- Enhanced monitoring dashboards

## [0.4.0] - 2026-12-11

### Added
- **Pluggable codec** (`evora.codec.Codec`, `App(codec=...)`): consume messages that are not Evora
  envelopes. With a custom codec the DLQ keeps the original bytes (error details in headers), so
  messages can be replayed through the same codec
- **RabbitMQ topology options**: `exchange_type`, `declare_exchange` and `bindings`, so Evora can
  consume from an existing (e.g. topic) exchange. In that mode retries and DLQ messages are
  dead-lettered straight to their queue and never touch the shared exchange
- Docs: `CODECS.md`, "Using an Existing Topic Exchange"

### Fixed
- `RabbitMQBroker` closes its connection if exchange setup fails

> Defaults are unchanged: the direct-exchange topology and Evora envelope format behave as in 0.3.x,
> so existing queues keep working.

## [0.3.0] - 2026-12-11

### Added
- **RabbitMQ Broker** (`evora.brokers.rabbitmq.RabbitMQBroker`, install with `pip install "evora[rabbitmq]"`)
  - Direct exchange with a durable per-channel queue and `<channel>.dlq`
  - Durable retry via per-attempt TTL queues with exponential backoff
  - Rejected messages are dead-lettered to the DLQ instead of dropped
- **Redis-free idempotency**: `InMemoryIdempotencyStore` and durable `SQLiteIdempotencyStore`
- Failure-injection tests for RabbitMQ (consumer crash mid-message, durable retry after consumer loss)
- RabbitMQ service container in CI
- Docs: RabbitMQ broker, idempotency stores, comparison with FastStream and Celery; README, QUICK_REFERENCE, POISON_MESSAGE_HANDLING, REDIS_STREAMS_API, TROUBLESHOOTING, CONTRIBUTING and examples README corrected against the code (DLQ fields, idempotency key prefix `evora:idem`, no background poison checker, removed unmeasured performance numbers)

### Changed
- README and docstrings no longer claim "exactly-once"; Evora provides at-least-once delivery
  with deduplication (effectively-once), with the caveats documented

### Fixed
- Type errors with newer `redis-py` typings (`mypy --strict` now passes on the latest release)
- Flaky Redis integration test that published before the consumer group existed

---

## [0.2.2] - 2026-03-05

### Changed
- Maintenance release: CI workflows (lint, type check, tests with Redis), ruff formatting and mypy fixes, docs updates

## [0.2.1] - 2026-03-03

### Changed
- Maintenance release: lint and type-check fixes, docs updates

## [0.2.0] - 2026-03-03

### Added
- **Schema Governance CLI**: Full schema extraction, compatibility checking, and breaking change detection
  - `evora schema check` command for comparing event schemas
  - `evora schema export` command for exporting normalized schemas
  - Automatic version bump enforcement
  - Event type consistency validation
- Comprehensive schema compatibility rules (field additions, removals, type changes)
- Schema diff reporting in text and JSON formats

### Changed
- Enhanced CLI with schema management subcommands
- Improved error messages for schema violations

### Fixed
- Schema compatibility edge cases with optional fields
- Type compatibility checking for union types

## [0.1.0] - 2026-03-02

### Added
- **Core Runtime**: Production-grade event processing framework
  - Strict mode enforcement for reliability patterns
  - Mandatory idempotency policies
  - Explicit event versioning
- **Error Classification**: RetryableError, FatalError, ContractError
- **Redis Streams Broker**: Full production implementation
  - Consumer groups with XREADGROUP
  - Automatic consumer registration
  - Configurable batch processing
- **Durable Retry System**: ZSET-based delay queue
  - Exponential backoff (500ms → 30s)
  - Crash-safe retry scheduling
  - Background retry scheduler
- **Poison Message Detection**: Automatic stuck message recovery
  - XPENDING scanning every 10s
  - XCLAIM for message reclaim
  - Delivery count enforcement
  - Automatic DLQ routing after max deliveries
- **Idempotency Store**: Redis-backed deduplication
  - Event ID-based tracking
  - TTL-based cleanup
  - Per-handler scoping
- **Structured DLQ**: Comprehensive failure metadata
  - Reason classification
  - Delivery count tracking
  - Timestamp and error details
  - Original message preservation
- **Telemetry Hooks**: Ready for OpenTelemetry integration
  - Event lifecycle hooks
  - Handler execution tracking
  - Error tracking hooks
- **Memory Broker**: In-memory implementation for testing
- **CloudEvents-style Envelopes**: Standard event format
- **Type-safe Event Contracts**: Pydantic-based validation

### Documentation
- Comprehensive README with quick start guide
- Architecture documentation
- Implementation status tracking
- Executive summary for stakeholders
- Poison message handling guide
- Redis Streams quickstart
- API reference documentation
- Visual architecture diagrams
- Quick reference guide
- Multiple working examples

### Examples
- Redis Streams with idempotency example
- Poison message detection demo
- Memory broker example

### Testing
- Integration tests for Redis broker
- Schema CLI tests
- Schema diff tests
- Telemetry tests

[Unreleased]: https://github.com/tase-nikol/evora/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/tase-nikol/evora/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/tase-nikol/evora/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/tase-nikol/evora/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/tase-nikol/evora/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/tase-nikol/evora/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/tase-nikol/evora/releases/tag/v0.1.0
