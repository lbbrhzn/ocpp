"""Tests for the simulated charge point runner."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from . import charge_point_test
from .const import CONF_PORT


@pytest.mark.asyncio
async def test_runner_finishes_and_cancels_listener(monkeypatch):
    """Completed scenarios must not wait for the long-running listener."""
    listener_stopped = asyncio.Event()

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield object()

    class ChargePoint:
        async def start(self):
            try:
                await asyncio.Event().wait()
            finally:
                listener_stopped.set()

    async def scenario(cp):
        await asyncio.sleep(0)

    monkeypatch.setattr(charge_point_test, "connect", connect)
    config = SimpleNamespace(data={CONF_PORT: 9000})
    await asyncio.wait_for(
        charge_point_test.run_charge_point_test(
            config, "test", ["ocpp2.0.1"], lambda ws: ChargePoint(), [scenario]
        ),
        timeout=1,
    )
    assert listener_stopped.is_set()


@pytest.mark.asyncio
async def test_runner_propagates_listener_failure(monkeypatch):
    """A broken listener should fail promptly rather than hide the error."""

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield object()

    class ChargePoint:
        async def start(self):
            raise RuntimeError("listener failed")

    async def scenario(cp):
        await asyncio.Event().wait()

    monkeypatch.setattr(charge_point_test, "connect", connect)
    config = SimpleNamespace(data={CONF_PORT: 9000})
    with pytest.raises(RuntimeError, match="listener failed"):
        await asyncio.wait_for(
            charge_point_test.run_charge_point_test(
                config, "test", ["ocpp2.0.1"], lambda ws: ChargePoint(), [scenario]
            ),
            timeout=1,
        )
