"""A realistic 'foreign' message format used to test custom codecs and topic topologies.

Mimics a legacy system whose messages are ``{action, payload, metadata}`` documents rather than
Evora envelopes.
"""

import json
from typing import Any

from pydantic import BaseModel

from evora.brokers.base import Message
from evora.core import Envelope, Event, Registry


class EmployeeConfirmed(Event):
    __version__ = 1

    class Data(BaseModel):
        employee_id: str

    data: Data

    @classmethod
    def event_type(cls) -> str:
        return "employee.create.confirmed"


class ForeignCodec:
    """Maps ``{"action": "create.confirmed", "payload": {...}, "metadata": {...}}``."""

    def decode(self, msg: Message, registry: Registry) -> tuple[Envelope, Event]:
        body = json.loads(msg.value)
        metadata = body["metadata"]
        event = registry.resolve(f"employee.{body['action']}").model_validate(
            {"data": body["payload"]}
        )
        envelope = event.to_envelope(
            source="foreign-system",
            event_id=metadata["idempotency_key"],
            meta={"tenant": metadata.get("tenant")},
        )
        return envelope, event


def foreign_body(employee_id: str, key: str, action: str = "create.confirmed") -> bytes:
    doc: dict[str, Any] = {
        "action": action,
        "payload": {"employee_id": employee_id},
        "metadata": {"tenant": "gr", "idempotency_key": key},
    }
    return json.dumps(doc).encode()
