"""Lifecycle of the simulated OCPP client."""

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from . import charge_point_test as runner


@pytest.mark.parametrize("failure", [None, "receiver", "scenario"])
async def test_runner_joins_tasks(monkeypatch, failure):
    """Stop promptly and join the receiver and sibling on success or error."""
    started = asyncio.Event()
    ready = asyncio.Event()
    first_done = asyncio.Event()
    reply = asyncio.Event()
    stopped = set()

    async def receive():
        try:
            started.set()
            await ready.wait()
            if failure == "receiver":
                raise ValueError("receiver")
            await first_done.wait()
            # Give the runner a chance to resume after the first scenario.
            await asyncio.sleep(0)
            reply.set()
            await asyncio.Event().wait()
        finally:
            stopped.add("receiver")

    async def first(client):
        await started.wait()
        await ready.wait()
        if failure == "scenario":
            raise ValueError("scenario")
        first_done.set()

    async def second(client):
        try:
            ready.set()
            if failure:
                await asyncio.Event().wait()
            await reply.wait()
            assert "receiver" not in stopped
        finally:
            stopped.add("second")

    completed = asyncio.get_running_loop().create_future()
    completed.set_result(None)
    socket = MagicMock()
    monkeypatch.setattr(runner, "connect", lambda *args, **kwargs: socket)
    entry = SimpleNamespace(data={runner.CONF_PORT: 0})
    run = runner.run_charge_point_test(
        entry,
        "CP",
        None,
        lambda ws: SimpleNamespace(start=receive),
        [first, second, lambda client: completed],
    )
    async with asyncio.timeout(2):
        if failure:
            with pytest.raises(ExceptionGroup) as exc:
                await run
            assert exc.value.subgroup(ValueError) is not None
            assert str(exc.value.exceptions[0]) == failure
        else:
            await run
    assert stopped == {"receiver", "second"}
    socket.__aexit__.assert_awaited_once()
