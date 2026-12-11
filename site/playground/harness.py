"""Playground harness: runs user code against the real Evora App on an in-memory broker.

Everything here is playground-only glue. Evora itself is unmodified:
  * PlayBroker adds ``schedule_retry`` to MemoryBroker (backoff, in-process).
  * PlayTelemetry turns Evora's Telemetry hooks into timeline events.
"""

from __future__ import annotations

import json
import time
import traceback
import warnings

warnings.filterwarnings("ignore", category=SyntaxWarning)

import anyio  # noqa: E402

from evora import App  # noqa: E402
from evora.brokers.base import Message  # noqa: E402
from evora.brokers.memory import MemoryBroker  # noqa: E402
from evora.idempotency.memory_store import InMemoryIdempotencyStore  # noqa: E402

EMIT = None  # set from JS: a function taking one JSON string
RETRY_BASE_S = 0.3
MAX_RUN_S = 30


class Run:
    def __init__(self) -> None:
        self.t0 = time.monotonic()
        self.last = time.monotonic()
        self.inflight = 0
        self.delivery: dict[str, int] = {}  # event id -> delivery attempt (bumped only by retries)

    def touch(self) -> None:
        self.last = time.monotonic()

    def emit(self, kind: str, **kw) -> None:
        ms = int((time.monotonic() - self.t0) * 1000)
        EMIT(json.dumps({"t": kind, "ms": ms, **kw}, default=str))


def _peek(raw: bytes) -> dict:
    try:
        d = json.loads(raw)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


class PlayBroker(MemoryBroker):
    def __init__(self, run: Run) -> None:
        super().__init__()
        self.run = run
        self.originals: list[tuple[str, bytes, str | None, dict]] = []
        self.pending_retries = 0
        self.ready = anyio.Event()
        self._tg = None

    async def publish(self, channel, *, value, key=None, headers=None):
        self.run.touch()
        env = _peek(value)
        if channel.endswith(".dlq"):
            meta = env.get("meta") or {}
            self.run.emit(
                "dlq",
                channel=channel,
                event=env.get("type"),
                id=env.get("id"),
                error_type=meta.get("error_type") or (headers or {}).get("x-error-type"),
                error_message=meta.get("error_message") or (headers or {}).get("x-error-message"),
                handler=meta.get("failed_handler") or (headers or {}).get("x-failed-handler"),
                data=env.get("data"),
                raw=None if env else value.decode("utf-8", "replace"),
            )
        else:
            self.originals.append((channel, value, key, dict(headers or {})))
            self.run.emit(
                "publish", channel=channel, event=env.get("type"), id=env.get("id"),
                data=env.get("data"),
            )
        await super().publish(channel, value=value, key=key, headers=headers)

    async def schedule_retry(self, *, msg, raw_value, headers, attempt, error_type, error_message):
        delay = RETRY_BASE_S * 2 ** (attempt - 1)
        env = _peek(raw_value)
        self.pending_retries += 1
        self.run.delivery[env.get("id")] = attempt + 1
        self.run.touch()
        self.run.emit(
            "retry", event=env.get("type"), id=env.get("id"), attempt=attempt,
            next_attempt=attempt + 1, delay_ms=int(delay * 1000),
            error=f"{error_type}: {error_message}",
        )

        async def later() -> None:
            try:
                await anyio.sleep(delay)
                await self._queues[msg.channel].send(
                    Message(
                        channel=msg.channel, value=raw_value, headers=headers,
                        key=msg.key, attempt=attempt + 1,
                    )
                )
            finally:
                self.pending_retries -= 1
                self.run.touch()

        self._tg.start_soon(later)

    async def run_consumer(self, channels, handler, *, consumer_name):
        async with anyio.create_task_group() as tg:
            self._tg = tg
            self.ready.set()
            tg.start_soon(
                lambda: MemoryBroker.run_consumer(
                    self, channels, handler, consumer_name=consumer_name
                )
            )


class PlayTelemetry:
    """Evora Telemetry implementation that feeds the timeline."""

    def __init__(self, run: Run) -> None:
        self.run = run

    def on_publish(self, **kw):
        pass

    def on_retry_scheduled(self, **kw):
        pass  # reported by PlayBroker.schedule_retry, which knows the delay

    def on_consume_start(self, *, service, event_type, handler, event_id, attempt, attrs):
        r = self.run
        attempt = r.delivery.get(event_id, 1)
        r.inflight += 1
        r.touch()
        r.emit(
            "start", event=event_type, id=event_id,
            handler=handler.rsplit(".", 1)[-1], attempt=attempt,
        )
        return (event_id, handler, event_type, time.monotonic(), attempt)

    def on_consume_end(self, token, *, outcome, error=None):
        r = self.run
        event_id, handler, event_type, t, attempt = token
        r.inflight -= 1
        r.touch()
        r.emit(
            "end", outcome=outcome, event=event_type, id=event_id,
            handler=handler.rsplit(".", 1)[-1],
            attempt=attempt,
            took_ms=int((time.monotonic() - t) * 1000),
            error=None if error is None else f"{type(error).__name__}: {error}",
        )


class Play:
    """Helper handed to ``scenario(app, play)``."""

    def __init__(self, broker: PlayBroker, run: Run) -> None:
        self._b = broker
        self._run = run

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)

    async def redeliver(self, index: int = -1) -> None:
        """Deliver the same bytes again, like a broker re-delivering after a lost ack."""
        channel, value, key, headers = self._b.originals[index]
        env = _peek(value)
        self._run.touch()
        self._run.emit("publish", channel=channel, event=env.get("type"), id=env.get("id"),
                       data=env.get("data"), redelivery=True)
        await MemoryBroker.publish(self._b, channel, value=value, key=key, headers=headers)


def _clean_tb() -> str:
    lines = traceback.format_exc().splitlines()
    keep = [i for i, line in enumerate(lines) if 'File "playground.py"' in line]
    if not keep:
        return "\n".join(lines[-3:])
    return "\n".join([lines[0]] + lines[keep[0]:])


async def run(code: str) -> None:
    r = Run()
    try:
        await _run(code, r)
    finally:
        r.emit("done")


async def _run(code: str, r: Run) -> None:
    ns: dict = {"__name__": "playground"}
    try:
        exec(compile(code, "playground.py", "exec"), ns)
    except BaseException:
        r.emit("error", where="code", text=_clean_tb())
        return
    scenario = ns.get("scenario")
    if not callable(scenario):
        r.emit(
            "error", where="code",
            text="Define `async def scenario(app, play):` that publishes your events.",
        )
        return

    seen, handlers = set(), []
    for v in ns.values():
        if callable(v) and hasattr(v, "__evora_spec__") and id(v) not in seen:
            seen.add(id(v))
            handlers.append(v)

    broker = PlayBroker(r)
    app = App(broker=broker, source="playground", idempotency_store=InMemoryIdempotencyStore(),
              telemetry=PlayTelemetry(r))
    try:
        for h in handlers:
            app.add_handler(h)
    except Exception as e:  # strict-mode violations are raised here
        r.emit("error", where="startup", text=f"{type(e).__name__}: {e}")
        return

    r.emit("started", handlers=[h.__name__ for h in handlers])
    async with anyio.create_task_group() as tg:
        tg.start_soon(app.run)
        await broker.ready.wait()
        try:
            with anyio.fail_after(MAX_RUN_S):
                await scenario(app, Play(broker, r))
        except TimeoutError:
            r.emit("error", where="scenario", text=f"scenario() ran longer than {MAX_RUN_S}s")
        except BaseException:
            r.emit("error", where="scenario", text=_clean_tb())
        # let in-flight work and scheduled retries settle
        while time.monotonic() - r.t0 < MAX_RUN_S:
            await anyio.sleep(0.1)
            if broker.pending_retries == 0 and r.inflight == 0 and time.monotonic() - r.last > 0.4:
                break
        tg.cancel_scope.cancel()
