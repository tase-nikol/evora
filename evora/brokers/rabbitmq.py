from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Sequence

import aio_pika
import anyio
from aio_pika import ExchangeType
from aio_pika.abc import (
    AbstractChannel,
    AbstractExchange,
    AbstractIncomingMessage,
    AbstractQueue,
    AbstractRobustConnection,
)

from .base import Message


def _compute_delay_ms(attempt: int, base: int = 500, max_delay: int = 30_000) -> int:
    """
    Compute exponential backoff delay in milliseconds for a retry attempt.

    Args:
        attempt: The retry attempt number (1-based).
        base: Base delay in milliseconds. Defaults to 500ms.
        max_delay: Maximum delay cap in milliseconds. Defaults to 30,000ms (30 seconds).

    Returns:
        The delay in milliseconds, calculated as base * (2 ^ (attempt - 1)), capped at max_delay.

    Example:
        >>> _compute_delay_ms(1)  # First retry
        500
        >>> _compute_delay_ms(2)  # Second retry
        1000
        >>> _compute_delay_ms(10)  # Would be 256000, but capped
        30000
    """
    delay = base * (2 ** (attempt - 1))
    return int(min(delay, max_delay))


def _attempt_from_headers(headers: Mapping[str, Any] | None) -> int:
    """
    Extract the retry attempt number from message headers.

    Evora stamps every message with an ``a`` (attempt) header, and it is preserved
    across the retry-queue dead-letter hop, so no ``x-death`` inspection is needed.

    Returns:
        The attempt number (1-based); 1 if the header is missing or malformed.
    """
    if not headers:
        return 1
    a = headers.get("a")
    if isinstance(a, (int, str)):
        try:
            return max(1, int(a))
        except ValueError:
            return 1
    return 1


@dataclass
class RabbitMQBroker:
    """
    RabbitMQ broker for Evora.

    Topology:
      - main exchange: <exchange_name> (direct)
      - per-channel queue: <channel> bound with routing_key=<channel>; rejected
        (nack, no requeue) messages are dead-lettered to <channel>.dlq
      - per-channel DLQ queue: <channel>.dlq bound with routing_key=<channel>.dlq
      - per-channel retry queues (created lazily per attempt):
            <channel>.retry.<attempt>
        with:
            x-message-ttl = delay_ms
            x-dead-letter-exchange = <exchange_name>
            x-dead-letter-routing-key = <channel>

    Retry:
      schedule_retry() publishes to the retry queue and ACKs the original message.

    Using an existing (e.g. topic) exchange:
      Set ``exchange_type="topic"`` (and ``declare_exchange=False`` to require that the exchange
      already exists instead of declaring it), and map each channel (= queue name) to the routing
      key patterns it should receive with ``bindings``::

          RabbitMQBroker(
              url=...,
              exchange_name="app.commands",
              exchange_type="topic",
              declare_exchange=False,
              bindings={"employee.confirmed": ["employee.*.confirmed"]},
          )

      In this mode retries and DLQ messages are dead-lettered straight to their queue through
      the default exchange, so they do not depend on the exchange type or on routing keys.
      Always use NEW queue names: RabbitMQ rejects redeclaring a queue with different arguments.
      With the defaults (direct exchange, no bindings) behaviour is unchanged.
    """

    url: str
    exchange_name: str = "evora"
    prefetch: int = 50

    # topology (defaults keep the original direct-exchange behaviour)
    exchange_type: str = "direct"
    declare_exchange: bool = True
    bindings: Mapping[str, Sequence[str]] | None = None

    # retry tuning
    base_delay_ms: int = 500
    max_delay_ms: int = 30_000

    # internal
    _connection: AbstractRobustConnection | None = field(default=None, init=False)
    _channel: AbstractChannel | None = field(default=None, init=False)
    _exchange: AbstractExchange | None = field(default=None, init=False)
    _lock: anyio.Lock = field(default_factory=anyio.Lock, init=False)
    _topology_ready: set[str] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        valid = {t.value for t in ExchangeType}
        if self.exchange_type not in valid:
            raise ValueError(
                f"exchange_type must be one of {sorted(valid)}, got {self.exchange_type!r}"
            )

    @property
    def _dead_letter_direct(self) -> bool:
        """True when retries/DLQ must bypass the exchange (non-default topology)."""
        return self.exchange_type != "direct" or bool(self.bindings)

    def _binding_keys(self, channel: str) -> list[str]:
        """Routing keys the queue for ``channel`` is bound with."""
        if self.bindings and channel in self.bindings:
            return list(self.bindings[channel])
        return [channel]

    def _main_queue_arguments(self, channel: str) -> dict[str, Any]:
        dlq_name = f"{channel}.dlq"
        return {
            "x-dead-letter-exchange": "" if self._dead_letter_direct else self.exchange_name,
            "x-dead-letter-routing-key": dlq_name,
        }

    def _retry_queue_arguments(self, channel: str, delay_ms: int) -> dict[str, Any]:
        return {
            "x-message-ttl": delay_ms,
            "x-dead-letter-exchange": "" if self._dead_letter_direct else self.exchange_name,
            "x-dead-letter-routing-key": channel,
        }

    async def _ensure_connected(self) -> None:
        """
        Ensure a connection and channel to RabbitMQ are established.

        This method checks if a connection already exists and is open. If not, it:
        - Establishes a robust connection to RabbitMQ
        - Creates a channel with QoS prefetch settings
        - Declares the main exchange for message routing

        The connection is reused across multiple calls if already established.
        """
        async with self._lock:
            if self._connection and not self._connection.is_closed:
                return
            self._topology_ready.clear()
            connection = await aio_pika.connect_robust(self.url)
            try:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=self.prefetch)
                exchange: AbstractExchange
                if self.declare_exchange:
                    exchange = await channel.declare_exchange(
                        self.exchange_name,
                        ExchangeType(self.exchange_type),
                        durable=True,
                    )
                else:
                    # Passive: fail loudly if the exchange does not already exist.
                    exchange = await channel.get_exchange(self.exchange_name, ensure=True)
            except BaseException:
                await connection.close()
                raise
            self._exchange = exchange
            self._connection = connection
            self._channel = channel

    async def close(self) -> None:
        """Close the RabbitMQ connection (safe to call multiple times)."""
        async with self._lock:
            conn, self._connection = self._connection, None
            self._channel = None
            self._exchange = None
            self._topology_ready.clear()
            if conn is not None and not conn.is_closed:
                await conn.close()

    async def _ensure_channel_topology(self, channel: str) -> AbstractQueue:
        """
        Ensure the main queue and DLQ exist and are bound to the exchange.

        The main queue dead-letters rejected messages to ``<channel>.dlq``. Declarations
        are idempotent and cached per channel, so repeated calls are cheap.

        Returns:
            The main queue for ``channel``.
        """
        await self._ensure_connected()
        assert self._channel is not None
        assert self._exchange is not None

        if channel.endswith(".dlq"):
            # A DLQ itself: plain durable queue (must match how the parent declares it).
            dlq_q = await self._channel.declare_queue(channel, durable=True)
            if channel not in self._topology_ready:
                if not self._dead_letter_direct:
                    await dlq_q.bind(self._exchange, routing_key=channel)
                self._topology_ready.add(channel)
            return dlq_q

        dlq_name = f"{channel}.dlq"
        q = await self._channel.declare_queue(
            channel,
            durable=True,
            arguments=self._main_queue_arguments(channel),
        )
        if channel not in self._topology_ready:
            for routing_key in self._binding_keys(channel):
                await q.bind(self._exchange, routing_key=routing_key)
            dlq = await self._channel.declare_queue(dlq_name, durable=True)
            if not self._dead_letter_direct:
                await dlq.bind(self._exchange, routing_key=dlq_name)
            self._topology_ready.add(channel)
        return q

    async def _ensure_retry_queue(self, channel: str, attempt: int, delay_ms: int) -> str:
        """
        Create or ensure a per-attempt retry queue with TTL and dead-letter routing.

        This method creates a temporary retry queue that holds messages for a specific
        delay period before routing them back to the main channel queue. The queue is
        configured with:
        - x-message-ttl: Time-to-live in milliseconds before message expires
        - x-dead-letter-exchange: Routes expired messages back to main exchange
        - x-dead-letter-routing-key: Routes back to the original channel

        Args:
            channel: The channel name this retry queue is for.
            attempt: The retry attempt number (used in queue naming).
            delay_ms: The TTL delay in milliseconds.

        Returns:
            The name of the retry queue created/ensured (format: "<channel>.retry.<attempt>").
        """
        await self._ensure_connected()
        assert self._channel is not None
        assert self._exchange is not None

        retry_queue = f"{channel}.retry.{attempt}"
        args = self._retry_queue_arguments(channel, delay_ms)
        # Queue name is the "address"; we publish to default
        # exchange "" with routing_key=<queue_name>
        await self._channel.declare_queue(retry_queue, durable=True, arguments=args)
        return retry_queue

    async def publish(
        self,
        channel: str,
        *,
        value: bytes,
        key: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        """
        Publish a message to a RabbitMQ channel.

        This method publishes a message to the specified channel through the main exchange.
        The message is created with persistent delivery mode and includes automatic
        message ID generation.

        Args:
            channel: The target channel (queue) name to publish to.
            value: The message body as bytes.
            key: Optional message key for partitioning/routing. Stored in "k" header.
            headers: Optional dictionary of custom headers to attach to the message.

        Note:
            - The attempt number defaults to 1 for new messages if not specified in headers
            - Messages are published with PERSISTENT delivery mode for durability
            - A unique message_id (UUID) is automatically generated
            - The channel topology (queues and bindings) is ensured before publishing
              (with ``bindings``/non-direct exchanges, only for configured channels and DLQs;
              other channels are plain routing keys on the exchange)
        """
        if self._dead_letter_direct and not (
            channel.endswith(".dlq") or (self.bindings and channel in self.bindings)
        ):
            # Shared/topic exchange: ``channel`` is just a routing key here. Do not create a
            # queue named after it (nothing would consume it and messages would pile up).
            await self._ensure_connected()
        else:
            await self._ensure_channel_topology(channel)
        assert self._exchange is not None

        hdrs: dict[str, Any] = dict(headers or {})
        if key is not None:
            hdrs["k"] = key
        # attempt defaults to 1 for new publishes if not provided
        hdrs.setdefault("a", 1)

        msg = aio_pika.Message(
            body=value,
            headers=hdrs,
            message_id=str(uuid.uuid4()),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
        )
        if self._dead_letter_direct and channel.endswith(".dlq"):
            # DLQ queues are not bound to the (possibly shared) exchange in this mode:
            # deliver straight to the queue so no other binding on the exchange sees it.
            assert self._channel is not None
            await self._channel.default_exchange.publish(msg, routing_key=channel)
            return
        await self._exchange.publish(msg, routing_key=channel)

    async def schedule_retry(
        self,
        *,
        msg: Message,
        raw_value: bytes,
        headers: dict[str, str],
        attempt: int,
        error_type: str,
        error_message: str,
    ) -> None:
        """
        Schedule a message for retry with exponential backoff delay.

        This method implements durable retry logic by:
        1. Publishing the message to a retry queue with a TTL (time-to-live)
        2. After TTL expires, the message is automatically routed back to the main channel
        3. Acknowledging the original message to prevent immediate redelivery

        The retry queue uses RabbitMQ's dead-letter exchange feature to automatically
        redeliver the message after the delay period.

        Args:
            msg: The original Evora Message that failed processing.
            raw_value: The raw message body bytes to retry.
            headers: The message headers to preserve.
            attempt: The current attempt number (next attempt will be attempt + 1).
            error_type: The type/class name of the error that caused the retry.
            error_message: The error message description.

        Note:
            - The delay is calculated using exponential backoff via _compute_delay_ms()
            - Error information is stored in the "err" header for debugging
            - The attempt counter is incremented and stored in the "a" header
            - Original message is ACKed on best-effort basis (failures are tolerated)
            - If ACK fails, idempotency protection prevents duplicate processing
        """
        await self._ensure_connected()
        assert self._channel is not None

        next_attempt = attempt + 1
        delay_ms = _compute_delay_ms(
            next_attempt, base=self.base_delay_ms, max_delay=self.max_delay_ms
        )
        retry_queue = await self._ensure_retry_queue(msg.channel, next_attempt, delay_ms)

        hdrs: dict[str, Any] = dict(headers or {})
        hdrs["a"] = next_attempt
        hdrs["err"] = {"type": error_type, "message": error_message}
        if msg.key is not None:
            hdrs["k"] = msg.key

        retry_message = aio_pika.Message(
            body=raw_value,
            headers=hdrs,
            message_id=msg.message_id or str(uuid.uuid4()),
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            content_type="application/json",
        )

        # publish directly to the retry queue via default exchange
        await self._channel.default_exchange.publish(retry_message, routing_key=retry_queue)

        # ACK original so it doesn't redeliver immediately
        incoming: AbstractIncomingMessage | None = getattr(msg, "_incoming", None)
        if incoming is not None and not incoming.processed:
            try:
                await incoming.ack()
            except Exception:
                pass

    async def run_consumer(
        self,
        channels: list[str],
        handler: Callable[[Message], Awaitable[None]],
        *,
        consumer_name: str,
    ) -> None:
        """
        Run a consumer that processes messages from multiple RabbitMQ channels.

        This method starts concurrent consumers for all specified channels, each running
        in its own task. Messages are received, converted to Evora Message format, and
        passed to the handler function. The consumer handles message acknowledgment
        based on handler success or failure.

        Args:
            channels: List of channel (queue) names to consume from.
            handler: Async function that processes each message. Should raise an exception
                    if processing fails (which will NACK the message).
            consumer_name: Name identifier for this consumer (currently unused but available
                          for future logging/metrics).

        Message Processing Flow:
            1. Message is received from RabbitMQ queue
            2. Headers are converted to string format (with JSON encoding for complex types)
            3. Attempt number is extracted from headers or x-death metadata
            4. Message is wrapped in Evora Message format
            5. Handler is called with the message
            6. On success: Message is ACKed
            7. On failure: Message is NACKed without requeue and dead-lettered to <channel>.dlq

        Note:
            - The consumer runs indefinitely until cancelled
            - Each channel is consumed in a separate concurrent task
            - Messages are prefetched according to the broker's prefetch setting
            - The original RabbitMQ delivery is attached to the message as "_incoming"
              attribute for use by schedule_retry()
            - Handler exceptions trigger NACK without requeue, routing the message to the DLQ;
              the handler may call schedule_retry() first for durable retry
        """
        await self._ensure_connected()

        async def consume_channel(ch: str) -> None:
            q = await self._ensure_channel_topology(ch)

            async with q.iterator() as it:
                async for incoming in it:
                    # Build Evora Message
                    hdrs_raw = dict(incoming.headers or {})
                    # Convert header values to str where possible (Evora expects Dict[str, str])
                    # Keep it conservative.
                    headers: dict[str, str] = {}
                    for k, v in hdrs_raw.items():
                        if isinstance(v, (str, int, float, bool)):
                            headers[str(k)] = str(v)
                        else:
                            # for structured headers (e.g. x-death), store JSON string
                            try:
                                headers[str(k)] = json.dumps(v)
                            except Exception:
                                headers[str(k)] = str(v)

                    key = None
                    if "k" in hdrs_raw:
                        try:
                            key = str(hdrs_raw["k"])
                        except Exception:
                            key = None

                    attempt = _attempt_from_headers(hdrs_raw)

                    ev_msg = Message(
                        channel=ch,
                        value=incoming.body,
                        headers=headers,
                        key=key,
                        message_id=incoming.message_id or str(incoming.delivery_tag),
                        attempt=attempt,
                    )
                    # attach original delivery so schedule_retry() can ACK it
                    setattr(ev_msg, "_incoming", incoming)

                    try:
                        await handler(ev_msg)
                        # handler success path: ACK (schedule_retry may have acked already)
                        if not incoming.processed:
                            await incoming.ack()
                    except Exception:
                        # Unexpected handler failure: reject without requeue (no hot-loop);
                        # the main queue's DLX moves the message to <channel>.dlq.
                        if not incoming.processed:
                            try:
                                await incoming.nack(requeue=False)
                            except Exception:
                                pass

        async with anyio.create_task_group() as tg:
            for ch in channels:
                tg.start_soon(consume_channel, ch)
