from __future__ import annotations

from typing import Protocol

from .brokers.base import Message
from .core import Envelope, Event, Registry


class Codec(Protocol):
    """
    Turns a raw broker message into an Evora ``(Envelope, Event)`` pair.

    The default :class:`EvoraCodec` reads Evora's own envelope. Provide a custom codec to
    consume messages that were not written by Evora (other services, older systems, other
    envelope formats) without changing their producers.

    Contract for custom codecs:
      - Return an envelope whose ``id`` is stable across redeliveries of the same logical
        message (e.g. a producer-supplied idempotency key). It is used for deduplication.
      - ``envelope.type`` must match a subscribed event class's ``event_type()``.
      - Raise any exception if the message is not valid; it is routed to the channel's DLQ
        with its original bytes.
      - Resolve event classes with ``registry.resolve(type)`` and validate with the event
        model, so versioned contracts still apply.

    Retries re-send the original raw bytes, and the DLQ keeps the original bytes (with error
    details in headers), so a custom codec is applied again on replay.
    """

    def decode(self, msg: Message, registry: Registry) -> tuple[Envelope, Event]: ...


class EvoraCodec:
    """Default codec: the message body is an Evora JSON envelope."""

    def decode(self, msg: Message, registry: Registry) -> tuple[Envelope, Event]:
        return registry.decode(msg.value)
