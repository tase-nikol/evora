"""Shared test fixtures."""

import os

import pytest

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")


@pytest.fixture
async def rabbit_url() -> str:
    """Skip the test unless RabbitMQ is reachable (set RABBITMQ_URL to override)."""
    aio_pika = pytest.importorskip("aio_pika")
    try:
        conn = await aio_pika.connect(RABBITMQ_URL, timeout=2)
    except Exception as e:  # connection refused, auth failure, timeout...
        pytest.skip(f"RabbitMQ not usable at configured URL: {type(e).__name__}")
    await conn.close()
    return RABBITMQ_URL
