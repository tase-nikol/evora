# Codecs: Consuming Messages Evora Did Not Write

By default Evora expects every message body to be an Evora JSON envelope. A **codec** teaches an
`App` to read other formats, so you can adopt Evora in front of an existing system without changing
its producers.

```python
from evora.codec import Codec
from evora.core import Envelope, Event, Registry
from evora.brokers.base import Message

class LegacyCodec:                     # implements the Codec protocol
    def decode(self, msg: Message, registry: Registry) -> tuple[Envelope, Event]:
        body = json.loads(msg.value)               # {"action", "payload", "metadata": {...}}
        event_cls = registry.resolve(f"employee.{body['action']}")
        event = event_cls.model_validate({"data": body["payload"]})
        envelope = event.to_envelope(
            source="legacy-system",
            event_id=body["metadata"]["idempotency_key"],   # stable id => deduplication
            meta={"tenant": body["metadata"].get("tenant")},
        )
        return envelope, event

app = App(broker=broker, source="svc", idempotency_store=store, codec=LegacyCodec())
```

## Rules

- **Stable id.** `envelope.id` must be the same for every redelivery of the same logical message
  (use a producer-supplied key). It drives idempotency. An empty id is rejected as a contract
  failure.
- **Match a subscribed event.** `envelope.type` must equal the `event_type()` of a handler's event
  class. Use `registry.resolve(...)` and the event model so versioned contracts still apply.
- **Invalid messages** (the codec raises) go to `<channel>.dlq` with their original bytes and an
  `x-error: contract` header.
- **Extra context** (tenant, correlation id, ...) can travel in `envelope.meta`; handlers read it
  from `ctx.envelope.meta`.

## What changes with a custom codec

| | Default codec | Custom codec |
|---|---|---|
| Retry | original bytes are re-sent | same: original bytes are re-sent |
| Handler failure DLQ message | Evora envelope with error details in `meta` | **original bytes**, error details in headers (`x-error-type`, `x-error-message`, `x-failed-handler`, `x-original-channel`) |

Keeping the original bytes means a DLQ message can be replayed to the original queue and goes
through the same codec again. Reset the `a` (attempt) header when replaying if you want a fresh retry
budget.

`App.publish()` still writes Evora envelopes. A codec only affects **reading**.

See `tests/test_codec.py` and `tests/helpers_foreign.py` for a complete example, and
[RABBITMQ_BROKER.md](RABBITMQ_BROKER.md#using-an-existing-topic-exchange) for pairing it with an existing topic exchange.
