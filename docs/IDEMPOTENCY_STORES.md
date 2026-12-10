# Idempotency Stores

Evora deduplicates events through a small interface, so Redis is **not required**:

```python
class IdempotencyStore(Protocol):
    async def seen(self, *, scope: str, event_id: str) -> bool: ...
    async def mark_seen(self, *, scope: str, event_id: str, ttl_seconds: int) -> None: ...
```

`scope` is the handler name, so the same event can be processed once per handler.

## Built-in stores

| Store | Import | Durable | Multi-process | Multi-host | Use for |
|-------|--------|:------:|:------:|:------:|---------|
| `InMemoryIdempotencyStore` | `evora.idempotency.memory_store` | No | No | No | Tests, demos, single-process services |
| `SQLiteIdempotencyStore` | `evora.idempotency.sqlite_store` | Yes | Same host | No | Single-host services without Redis |
| `RedisIdempotencyStore` | `evora.idempotency.redis_store` | Yes (Redis persistence) | Yes | Yes | Production, multiple consumers |

```python
from evora.idempotency.sqlite_store import SQLiteIdempotencyStore

store = SQLiteIdempotencyStore(path="idempotency.db")
app = App(broker=broker, source="svc", idempotency_store=store, strict=True)
```

## Semantics (all stores)

- `mark_seen` is a no-op if the entry exists (like `SET NX`), so the TTL is not extended.
- Entries expire after `ttl_seconds`. A duplicate arriving after that is processed again.
- An event is marked **after** the handler succeeds. A crash in between re-runs the handler, so
  make side effects idempotent downstream too.

## Writing your own store

Implement the two methods above (for example on PostgreSQL, DynamoDB, or any database with
a unique key) and pass the instance as `idempotency_store`. For multiple hosts, `mark_seen` should
be atomic (`INSERT ... ON CONFLICT DO NOTHING`).
