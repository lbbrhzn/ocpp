"""Transaction and meter ownership while a boot trigger is pending."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from ocpp.messages import CallResult
import pytest
from websockets.protocol import State

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_delayed_register import _reading
from .test_v16_transaction_identity import _mk_cp, _settle


async def _station(hass, start=100000, connectors=2):
    cp = _mk_cp(hass, connectors=connectors)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", start).transaction_id

    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    if connectors == 2:
        peer = cp.on_start_transaction(2, "B", 200000).transaction_id
        cp.on_meter_values(2, [_reading(55, 201)], transaction_id=peer)
    return cp, tx


async def _trigger(hass, cp, report, reply="Rejected"):
    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        await report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()


@pytest.mark.parametrize("stop", [True, False])
async def test_successor_energy(hass, stop):
    """An old session's provisional mode cannot convert a delta into a total."""
    cp, tx = await _station(hass)
    energy = cp._metrics[(1, Session.session_energy)]

    async def report():
        mixed = _reading(3, 0.2, location="Outlet")
        mixed["sampled_value"] += _reading(3, 102, location="Inlet")["sampled_value"]
        cp.on_meter_values(1, [mixed], transaction_id=tx)
        if stop:
            cp.on_stop_transaction(101000, "2026-12-19T17:04:56Z", tx)
        nxt = cp.on_start_transaction(1, "C", 105000).transaction_id
        assert nxt != tx
        cp.on_meter_values(1, [_reading(57, 107)], transaction_id=nxt)
        assert energy.value == 2

    await _trigger(hass, cp, report)
    assert energy.value == 2
    cp.on_meter_values(1, [_reading(58, 108)], transaction_id=cp._active_tx[1])
    assert energy.value == 3


@pytest.mark.parametrize(
    "activity",
    ["current", "missing", "later_stop", "no_reconnect", "duplicate", "inlet_repeat"],
)
async def test_reconnect_after_unattributed_stop(hass, activity):
    """Resolve only a matching report following the most recent stop."""
    cp, tx = await _station(hass)
    if activity == "inlet_repeat":
        cp.on_meter_values(1, [_reading(57, 120, location="Inlet")], transaction_id=tx)
    cp.on_stop_transaction(101000, "2026-12-19T17:04:58Z", 777)

    async def report():
        if activity == "inlet_repeat":
            cp.on_meter_values(
                1, [_reading(57, 120, location="Inlet")], transaction_id=tx
            )
        elif activity == "duplicate":
            cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
        elif activity != "missing":
            cp.on_meter_values(1, [_reading(3, 100.2)], transaction_id=tx)
        if activity == "later_stop":
            cp.on_stop_transaction(102000, "2026-12-19T17:04:59Z", 778)
        if activity != "no_reconnect":

            async def no_ws(tasks):
                for task in tasks:
                    task.close()

            cp.run = no_ws
            await cp.reconnect(SimpleNamespace(state=State.CLOSED, close=AsyncMock()))

    await _trigger(hass, cp, report)
    assert (1 in cp._tx_indeterminate) == (
        activity in ("missing", "later_stop", "duplicate", "inlet_repeat")
    )
    assert 2 in cp._tx_indeterminate
    assert cp._active_tx[1] == tx
    if activity != "no_reconnect":
        assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("complete", [True, False])
async def test_boot_meter_location(hass, reply, reverse, complete):
    """Keep independent phase groups separate and prefer a complete outlet."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(
            1, [_reading(3, 100.2, location="Outlet")], transaction_id=tx
        )
        group = _reading(56, 0)
        if complete:
            samples = [
                _reading(56, value, phase=phase, location=location)["sampled_value"][0]
                for location, value in (("Outlet", 35), ("Inlet", 40))
                for phase in ("L1", "L2", "L3")
            ]
        else:
            samples = [
                _reading(56, 80, phase="L2", location="Inlet")["sampled_value"][0],
                _reading(56, 33, phase="L3", location="Outlet")["sampled_value"][0],
            ]
        group["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    if complete:
        assert register.value == 105
        assert register.extra_attr["L2"] == 35
    else:
        assert register.value == (101 if reply == "Accepted" else 100.2)
        assert "L2" not in register.extra_attr
        assert register.extra_attr["L3"] == 33


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_phase_context_order(hass, reply, reverse):
    """Publish the last detail for each phase, regardless of context."""
    cp, tx = await _station(hass)

    async def report():
        if reply:
            cp.on_meter_values(1, [_reading(56, 102)], transaction_id=tx)
        contexts = ["Sample.Clock", "Sample.Periodic"]
        if reverse:
            contexts.reverse()
        group = _reading(57, 0)
        group["sampled_value"] = [
            _reading(
                57,
                val,
                phase="L2",
                context=ctx,
                measurand="Energy.Active.Import.Register",
            )["sampled_value"][0]
            for val, ctx in zip((32, 36), contexts, strict=True)
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)

    if reply:
        await _trigger(hass, cp, report, reply)
    else:
        await report()
        await hass.async_block_till_done()
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.extra_attr["L2"] == 36
    assert register.value == (102 if reply else 101)


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("case", ["partial_outlet", "explicit_inlet", "later_detail"])
async def test_boot_group_precedence(hass, reply, reverse, case):
    """Choose one outlet total independently of phase detail order."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(3, 100.2)], transaction_id=tx)
        location = "Inlet" if case == "partial_outlet" else "Outlet"
        group = _reading(56, 0)
        samples = [
            _reading(56, 35, phase=p, location=location)["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ]
        if case == "partial_outlet":
            samples += _reading(56, 33, phase="L2")["sampled_value"]
        elif case == "explicit_inlet":
            samples += _reading(56, 120, location="Inlet")["sampled_value"]
        else:
            samples += _reading(56, 36, phase="L2", context="Sample.Clock")[
                "sampled_value"
            ]
        group["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    if case == "partial_outlet":
        assert register.value == (101 if reply == "Accepted" else 100.2)
        assert register.extra_attr["L2"] == 33
    else:
        assert register.value == 105
        assert register.extra_attr["L2"] == (
            36 if case == "later_detail" and not reverse else 35
        )


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
@pytest.mark.parametrize("first", [32, 102])
async def test_mixed_context_multiphase_evidence(hass, reply, first):
    """A valid L2 detail prevents later promotion of L1 on the same meter."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 101.5)], transaction_id=tx)
        mixed = _reading(57, first, phase="L1")
        mixed["sampled_value"] += _reading(57, 36, phase="L2", context="Sample.Clock")[
            "sampled_value"
        ]
        cp.on_meter_values(1, [mixed], transaction_id=tx)
        cp.on_meter_values(1, [_reading(58, 102, phase="L1")], transaction_id=tx)

    if reply:
        await _trigger(hass, cp, report, reply)
    else:
        await report()
        await hass.async_block_till_done()
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 101.5
    assert register.extra_attr["L2"] == 36


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("case", ["bound_clock", "empty", "inlet"])
async def test_boot_selected_meter(hass, reply, reverse, case):
    """Only valid totals may select or replace the meter."""
    if case == "inlet":
        cp = _mk_cp(hass, connectors=1)
        await _settle(hass, cp)
        cp.notify_ha = AsyncMock()
        cp.post_connect_success = True
        tx = cp.on_start_transaction(1, "A", 100000).transaction_id
        cp.on_meter_values(1, [_reading(55, 101, location="Inlet")], transaction_id=tx)
    else:
        cp, tx = await _station(hass)

    async def report():
        group = _reading(57, 0)
        if case == "inlet":
            cp.on_meter_values(
                1, [_reading(56, 102, location="Inlet")], transaction_id=tx
            )
            samples = [
                _reading(57, v, location=loc, phase="L2")["sampled_value"][0]
                for loc, v in (("Outlet", 33), ("Inlet", 40))
            ]
        elif case == "empty":
            samples = [
                _reading(57, 35, phase=p)["sampled_value"][0]
                for p in ("L1", "L2", "L3")
            ]
            samples += _reading(57, "")["sampled_value"]
        else:
            samples = [
                _reading(57, v, phase=p, location=loc, context="Sample.Clock")[
                    "sampled_value"
                ][0]
                for loc, v in (("Outlet", 35), ("Inlet", 40))
                for p in ("L1", "L2", "L3")
            ]
        group["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(
            1, [group], **({"transaction_id": tx} if case == "bound_clock" else {})
        )

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == (102 if case == "inlet" else 105)
    assert register.extra_attr["L2"] == (40 if case == "inlet" else 35)


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("bound", [True, False])
async def test_boot_isolated_outlet_leg(hass, reply, reverse, bound):
    """Discarding other legs must never make an isolated L1 authoritative."""
    cp, tx = await _station(hass)

    async def report():
        group = _reading(57, 0)
        if bound:
            samples = [
                _reading(
                    57,
                    35,
                    phase=p,
                    location="Outlet" if p == "L1" else "Inlet",
                    context="Sample.Clock",
                )["sampled_value"][0]
                for p in ("L1", "L2", "L3")
            ]
        else:
            samples = (
                _reading(57, 105, location="Inlet")["sampled_value"]
                + _reading(57, 35, phase="L1")["sampled_value"]
            )
        group["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(1, [group], **({"transaction_id": tx} if bound else {}))

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == (101 if bound else 105)
    assert cp._metrics[(1, Session.session_energy)].value == 1
    if not bound:
        assert "L1" not in register.extra_attr


async def test_reconnect_after_rejected_history_overflow(hass):
    """A discarded timestamp remains unusable after its history entry expires."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_reading(3, 103)], transaction_id=tx)
    reports = [
        {**_reading(i, 102), "timestamp": f"2026-12-19T17:05:{i:02d}Z"}
        for i in range(33)
    ]
    cp.on_meter_values(1, reports, transaction_id=tx)
    cp.on_stop_transaction(103000, "2026-12-19T17:05:35Z", 777)

    async def report():
        cp.on_meter_values(1, reports[:1], transaction_id=tx)

        async def no_ws(tasks):
            for task in tasks:
                task.close()

        cp.run = no_ws
        await cp.reconnect(SimpleNamespace(state=State.CLOSED, close=AsyncMock()))

    await _trigger(hass, cp, report)
    assert cp._tx_indeterminate == {1, 2}


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [True, False])
async def test_begin_cannot_select_live_meter(hass, reply, reverse):
    """A historical outlet baseline must not suppress a live inlet total."""
    cp, _ = await _station(hass)

    async def report():
        group = _reading(56, 100, context="Transaction.Begin")
        samples = (
            group["sampled_value"]
            + _reading(56, 120, location="Inlet")["sampled_value"]
            + _reading(56, 40, phase="L2", location="Inlet")["sampled_value"]
        )
        group["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 120
    assert register.extra_attr["L2"] == 40


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_begin_identifies_multiphase_meter_without_publishing_baseline(
    hass, reply
):
    """A later L1 sample is only a phase detail when L2 was seen at start."""
    cp, _ = await _station(hass)

    async def report():
        cp.on_meter_values(
            1, [_reading(56, 32, phase="L2", context="Transaction.Begin")]
        )
        cp.on_meter_values(1, [_reading(57, 35, phase="L1")])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 101
    assert "L2" not in register.extra_attr
    assert register.extra_attr["L1"] == 35


@pytest.mark.parametrize(
    ("independent", "expected"),
    [("before", 202), ("after", 202), ("higher", 202.5), (None, 202)],
)
async def test_peer_reclassified_after_provisional_source_stops(
    hass, independent, expected
):
    """Pending peer totals must use the surviving transaction's baseline."""
    cp, tx = await _station(hass)
    peer = cp._active_tx[2]
    energy = cp._metrics[(2, Session.session_energy)]

    async def report():
        cp.on_meter_values(1, [_reading(3, 0.2)], transaction_id=tx)
        if independent == "before":
            cp.on_meter_values(2, [_reading(3, 201.5)])
        cp.on_meter_values(2, [_reading(4, 202)], transaction_id=peer)
        if independent == "after":
            cp.on_meter_values(2, [_reading(5, 201.5)])
        if independent == "higher":
            cp.on_meter_values(2, [_reading(5, 202.5)])
        cp.on_stop_transaction(101000, "2026-12-19T17:04:56Z", tx)

    await _trigger(hass, cp, report)
    assert energy.value == 2
    # An untagged periodic reading can advance the total but cannot lower it.
    assert cp._metrics[(2, "Energy.Active.Import.Register")].value == expected
    cp.on_meter_values(2, [_reading(58, 203)], transaction_id=peer)
    assert energy.value == 3


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("complete", [True, False])
async def test_independent_meter_keeps_phase_updates(hass, reply, complete):
    """A subsequent phase report belongs to the newly selected inlet."""
    cp, _ = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        group = _reading(57, 41, location="Inlet", phase="L2")
        if complete:
            for phase in ("L1", "L3"):
                group["sampled_value"] += _reading(
                    57, 41, location="Inlet", phase=phase
                )["sampled_value"]
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == (123 if complete else 120)
    assert register.extra_attr["L2"] == 41


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("phase_first", [True, False])
async def test_inlet_phase_cannot_follow_outlet_total(hass, reply, phase_first):
    """The selected outlet must not inherit phase details from the inlet."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        phase = _reading(57, 41, location="Inlet", phase="L2")
        if phase_first:
            cp.on_meter_values(1, [phase])
        cp.on_meter_values(1, [_reading(58, 102)], transaction_id=tx)
        if not phase_first:
            cp.on_meter_values(1, [phase])

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 102
    assert "L2" not in register.extra_attr


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_outlet_retains_own_phase_after_independent_inlet(hass, reply):
    """Select the new location before publishing its phase attributes."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        outlet = _reading(57, 102)
        outlet["sampled_value"] += _reading(57, 34, phase="L2")["sampled_value"]
        cp.on_meter_values(1, [outlet], transaction_id=tx)

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 102
    assert register.extra_attr["L2"] == 34


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_bound_outlet_detail_cannot_displace_independent_inlet(hass, reply):
    """A phase detail alone cannot select another meter."""
    cp, tx = await _station(hass)

    async def report():
        inlet = _reading(56, 120, location="Inlet")
        inlet["sampled_value"] += _reading(56, 40, phase="L3", location="Inlet")[
            "sampled_value"
        ]
        cp.on_meter_values(1, [inlet])
        cp.on_meter_values(1, [_reading(57, 34, phase="L2")], transaction_id=tx)

    await _trigger(hass, cp, report, reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 120
    assert register.extra_attr["L3"] == 40
    assert "L2" not in register.extra_attr


async def test_replay_drops_live_only_outlet_phase(hass):
    """The discarded clock's phase cannot accompany a replayed total."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        cp.on_meter_values(1, [_reading(57, 34, phase="L2")], transaction_id=tx)
        cp.on_meter_values(1, [_reading(3, 100.5)], transaction_id=tx)

    await _trigger(hass, cp, report)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 100.5
    assert "L2" not in register.extra_attr


@pytest.mark.parametrize("implicit_outlet", [True, False])
@pytest.mark.parametrize("reply", ["Accepted", "Rejected", "second_boot"])
async def test_stopped_meter_keeps_pending_outlet_phase(hass, implicit_outlet, reply):
    """A pending lifetime write survives stop with its own phases."""
    cp, tx = await _station(hass)
    peer = cp._active_tx[2]

    async def report():
        cp.on_meter_values(2, [_reading(3, 0.2)], transaction_id=peer)
        inlet = _reading(56, 120, location="Inlet")
        inlet["sampled_value"] += _reading(56, 40, phase="L3", location="Inlet")[
            "sampled_value"
        ]
        cp.on_meter_values(1, [inlet])
        if implicit_outlet:
            implicit = _reading(56, 101.5)
            implicit["sampled_value"][0].pop("location", None)
            cp.on_meter_values(1, [implicit])
        outlet = _reading(57, 102)
        outlet["sampled_value"] += _reading(57, 34, phase="L2")["sampled_value"]
        cp.on_meter_values(1, [outlet], transaction_id=tx)
        cp.on_stop_transaction(102000, "2026-12-19T17:04:58Z", tx)

        if reply == "second_boot":
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")

    await _trigger(hass, cp, report, "Rejected" if reply == "second_boot" else reply)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 102
    assert register.extra_attr["L2"] == 34
    assert "L3" not in register.extra_attr


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_boot_starts_with_visible_inlet(hass, reply):
    """The first outlet total may carry phase details across the switch."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101, location="Inlet")], transaction_id=tx)

    async def report():
        outlet = _reading(56, 102)
        outlet["sampled_value"] += _reading(56, 34, phase="L2")["sampled_value"]
        cp.on_meter_values(1, [outlet], transaction_id=tx)

    await _trigger(hass, cp, report, reply)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 102
    assert metric.extra_attr["L2"] == 34


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
@pytest.mark.parametrize("periodic_last", [False, True])
@pytest.mark.parametrize("explicit", [True, False])
async def test_complete_clock_and_periodic_phase_order(
    hass, reply, periodic_last, explicit
):
    """A full clock group owns its sum but not a subsequent phase detail."""
    cp, tx = await _station(hass)
    name = "Energy.Active.Import.Register"

    async def report():
        cp.on_meter_values(1, [_reading(56, 102)], transaction_id=tx)
        bucket = _reading(57, 0)
        clock = [
            _reading(57, 35, phase=p, context="Sample.Clock", measurand=name)[
                "sampled_value"
            ][0]
            for p in ("L1", "L2", "L3")
        ]
        periodic = _reading(
            57, 36, phase="L2", context="Sample.Periodic", measurand=name
        )["sampled_value"]
        bucket["sampled_value"] = (
            clock + periodic if periodic_last else periodic + clock
        )
        if not explicit:
            for sample in bucket["sampled_value"]:
                del sample["measurand"]
        cp.on_meter_values(1, [bucket], transaction_id=tx)

    if reply:
        await _trigger(hass, cp, report, reply)
    else:
        await report()
        await hass.async_block_till_done()
    metric = cp._metrics[(1, name)]
    assert metric.extra_attr["L2"] == (36 if periodic_last else 35)
    assert metric.extra_attr["L1"] == 35
    assert metric.value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


@pytest.mark.parametrize(
    "bad",
    [{"location": "invalid"}, {"phase": "N"}, {"unit": "A"}, {"format": "SignedData"}],
)
async def test_invalid_independent_phase_cannot_replace_register(hass, bad):
    """Ignore invalid phases while a trigger is pending."""
    cp, _ = await _station(hass)

    async def report():
        group = _reading(56, 35, phase="L1")
        group["sampled_value"] += _reading(56, 35, phase="L2")["sampled_value"]
        group["sampled_value"] += _reading(56, 35, phase="L3")["sampled_value"]
        group["sampled_value"][-1].update(bad)
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 101
    assert "L3" not in metric.extra_attr


async def test_independent_explicit_total_precedes_phase_sum(hass):
    """Keep the supplied total when the same context also has all phases."""
    cp, _ = await _station(hass)

    async def report():
        group = _reading(56, 102)
        for phase in ("L1", "L2", "L3"):
            group["sampled_value"] += _reading(56, 35, phase=phase)["sampled_value"]
        cp.on_meter_values(1, [group])

    await _trigger(hass, cp, report)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 102
    assert metric.extra_attr["L3"] == 35


@pytest.mark.parametrize("later", [False, True])
async def test_mixed_outlet_details_survive_pending_inlet_switch(hass, later):
    """The deferred clock total owns its sample-ordered outlet details."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        group = _reading(57, 0)
        group["sampled_value"] = [
            _reading(57, 35, phase=p, context="Sample.Clock")["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ] + _reading(57, 36, phase="L2")["sampled_value"]
        cp.on_meter_values(1, [group], transaction_id=tx)
        pending = cp._metrics[(1, "Energy.Active.Import.Register")]
        assert pending.value == 120
        assert "L2" not in pending.extra_attr
        if later:
            next_group = _reading(58, 0)
            next_group["sampled_value"] = [
                _reading(58, 37, phase=p, context="Sample.Clock")["sampled_value"][0]
                for p in ("L1", "L2", "L3")
            ]
            cp.on_meter_values(1, [next_group], transaction_id=tx)
            assert pending.value == 111
            assert pending.extra_attr["L2"] == 37

    await _trigger(hass, cp, report, "Accepted")
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == (111 if later else 105)
    assert metric.extra_attr["location"] == "Outlet"
    assert metric.extra_attr["L2"] == (37 if later else 36)
    assert metric.extra_attr["L1"] == (37 if later else 35)


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
async def test_signed_clock_leg_cannot_establish_a_raw_total(hass, reply):
    """A signed sample is opaque even if its contents look numeric."""
    cp, tx = await _station(hass)

    async def report():
        if reply:
            cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        group = _reading(57, 0)
        group["sampled_value"] = [
            _reading(57, 35, phase=p, context="Sample.Clock")["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ] + _reading(57, 36, phase="L2")["sampled_value"]
        group["sampled_value"][2]["format"] = "SignedData"
        cp.on_meter_values(1, [group], transaction_id=tx)

    if reply:
        await _trigger(hass, cp, report, reply)
    else:
        await report()
        await hass.async_block_till_done()
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == (120 if reply else 101)
    assert "L3" not in metric.extra_attr


async def test_clock_outlet_cannot_inherit_periodic_inlet_phase(hass):
    """Keep distinct phase labels on their own meter during a clock switch."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101, location="Inlet")], transaction_id=tx)

    async def report():
        group = _reading(56, 40, phase="L2-N", location="Inlet")
        group["sampled_value"] += [
            _reading(56, 35, phase=p, context="Sample.Clock", location="Outlet")[
                "sampled_value"
            ][0]
            for p in ("L1", "L2", "L3")
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)

    await _trigger(hass, cp, report, "Accepted")
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 105
    assert metric.extra_attr["location"] == "Outlet"
    assert metric.extra_attr["L2"] == 35
    assert "L2-N" not in metric.extra_attr


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
async def test_same_time_leg_correction(hass, phase):
    """Correct an established L1 total without admitting older readings."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for second, value in [(10, 105), (10, 104), (9, 103)]:
        cp.on_meter_values(1, [_reading(second, value, phase=phase)], transaction_id=tx)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 104
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize(
    "start,inlet,expected", [(100000, 102, 3), (100200, 100.2, 2.8)]
)
async def test_mixed_boot_delta(hass, start, inlet, expected):
    """A low provisional Outlet cannot turn a later register into session energy."""
    cp, tx = await _station(hass, start)

    async def report():
        mixed = _reading(3, 0.2, location="Outlet")
        mixed["sampled_value"] += _reading(3, inlet, location="Inlet")["sampled_value"]
        cp.on_meter_values(1, [mixed, _reading(57, 103)], transaction_id=tx)

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, Session.session_energy)].value == expected
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


@pytest.mark.parametrize(
    "reply,stop,expected",
    [("Rejected", 0, 0.2), ("Accepted", 0, 0.2), ("Rejected", 104000, 4)],
)
async def test_boot_stop_fallback(hass, reply, stop, expected):
    """Use a provisional delta only when the stop cannot settle the session."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(3, 100.2)], transaction_id=tx)
        cp.on_stop_transaction(stop, "2026-12-19T17:04:58Z", tx)

    await _trigger(hass, cp, report, reply)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)


@pytest.mark.parametrize("second_boot", [False, True])
async def test_second_boot_activity(hass, second_boot):
    """Another boot retains activity without accepting the provisional clock."""
    cp, tx = await _station(hass)
    cp.on_stop_transaction(101000, "2026-12-19T17:04:58Z", 777)

    async def report():
        cp.on_meter_values(1, [_reading(3, 100.2)], transaction_id=tx)
        if second_boot:
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")

    await _trigger(hass, cp, report, "Rejected" if second_boot else "Accepted")
    assert 1 not in cp._tx_indeterminate
    assert 2 in cp._tx_indeterminate
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101


@pytest.mark.parametrize(
    "next_event",
    ["timeout", "closing", "successor", "power", "restored", "reconnect", "boot"],
)
async def test_stopped_fallback_ownership(hass, next_event):
    """A timeout settles the fallback unless a close or successor took over."""
    cp, tx = await _station(hass, connectors=1)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_reading(3, 100.2)], transaction_id=tx)
        cp.on_stop_transaction(0, "2026-12-19T17:04:58Z", tx)
        if next_event == "reconnect":
            cp._reset_protocol_generation_state()
        if next_event == "boot":
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if next_event == "power":
            cp.on_meter_values(
                1,
                [
                    _reading(
                        58,
                        0,
                        context="Transaction.End",
                        measurand="Power.Active.Import",
                        unit="W",
                    )
                ],
                transaction_id=tx,
            )
        if next_event == "restored":
            cp.on_meter_values(1, [_reading(59, 104)], transaction_id=tx + 20)
        if next_event == "closing":
            cp.on_meter_values(
                1, [_reading(58, 104, context="Transaction.End")], transaction_id=tx
            )
        if next_event == "successor":
            successor = cp.on_start_transaction(1, "C", 105000).transaction_id
            cp.on_meter_values(1, [_reading(59, 109)], transaction_id=successor)
        raise TimeoutError

    cp._connection.send = send
    with pytest.raises(TimeoutError):
        await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(
        0.2 if next_event in ("timeout", "power", "boot", "reconnect") else 4
    )


async def test_second_boot_preserves_stopped_total(hass):
    """A second boot must settle an independent meter's pending replacement."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 120, location="Inlet")])
        group = _reading(57, 36, phase="L2")
        group["sampled_value"] += [
            _reading(57, 35, phase=p, context="Sample.Clock")["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)
        cp.on_stop_transaction(105000, "2026-12-19T17:04:58Z", tx)
        assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 120
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 105


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
async def test_phase_cannot_correct_scalar_boundary(hass, phase):
    """The latest unphased total wins over its separately reported legs."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for sample in (
        _reading(9, 101, phase=phase),
        _reading(10, 105),
        _reading(10, 34, phase=phase),
        _reading(10, 35, phase="L2"),
    ):
        cp.on_meter_values(1, [sample], transaction_id=tx)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
@pytest.mark.parametrize("second,value", [(3, 106), (11, 105), (10, 34), (10, 106)])
async def test_single_phase_after_scalar(hass, phase, second, value):
    """The scalar owns the timestamp but does not erase meter topology."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    first = (
        _reading(10, 105, phase=phase) if value == 34 else _reading(9, 101, phase=phase)
    )
    cp.on_meter_values(1, [first, _reading(10, 105)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [_reading(second, value, phase=phase)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == (6 if second == 3 else 5)
    assert (1 in cp._tx_indeterminate) == (second == 10)


@pytest.mark.parametrize("previous", [False, True])
async def test_stop_overrides_tentative_mode(hass, previous):
    """A provisional low reading cannot overrule an authoritative stop."""
    cp, tx = await _station(hass)
    if not previous:
        cp.on_stop_transaction(101000, "2026-12-19T17:04:56Z", tx)
        tx = cp.on_start_transaction(1, "C", 100000).transaction_id

    async def report():
        cp.on_meter_values(1, [_reading(57, 0.5)], transaction_id=tx)
        cp.on_stop_transaction(104000, "2026-12-19T17:04:58Z", tx)

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("boot", [False, True])
async def test_mixed_location_then_cumulative_outlet(hass, boot):
    """Outlet preference alone does not establish a session-relative meter."""
    cp, tx = await _station(hass)

    async def report():
        mixed = _reading(3 if boot else 56, 0.2, location="Outlet")
        mixed["sampled_value"] += _reading(3 if boot else 56, 102, location="Inlet")[
            "sampled_value"
        ]
        cp.on_meter_values(1, [mixed], transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    cp.on_meter_values(1, [_reading(57, 103)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


@pytest.mark.parametrize("boot", [False, True])
@pytest.mark.parametrize("context", ["Sample.Periodic", "Sample.Clock"])
async def test_split_phases_before_first_total(hass, boot, context):
    """A separate L1 is not the whole meter after L2 has been observed."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.on_meter_values(1, [_reading(0, 100)])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.post_connect_success = True

    async def report():
        for sample in [
            _reading(1, 33, phase="L2"),
            _reading(2, 34, phase="L1", context=context),
        ]:
            cp.on_meter_values(1, [sample], transaction_id=tx)
            metric = cp._metrics[(1, "Energy.Active.Import.Register")]
            assert metric.value == 100
        assert cp._metrics[(1, Session.session_energy)].value in (0, None)
        assert metric.extra_attr["L1"] == 34
        assert metric.extra_attr["L2"] == 33

    if boot:
        await _trigger(hass, cp, report, "Accepted")
    else:
        await report()
    total = _reading(3, 35, phase="L1")
    for leg in ["L2", "L3"]:
        total["sampled_value"] += _reading(3, 35, phase=leg)["sampled_value"]
    cp.on_meter_values(1, [total], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    cp.on_meter_values(
        1, [_reading(4, 36, phase="L1", context="Sample.Clock")], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 5
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 105
    assert metric.extra_attr["L1"] == 36


async def test_same_time_decrease_keeps_cumulative_mode(hass):
    """Conflicting scalar reports at one instant cannot change meter mode."""
    cp, tx = await _station(hass)
    for reading in [_reading(56, 105), _reading(56, 99), _reading(57, 106)]:
        cp.on_meter_values(1, [reading], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 6


async def test_mixed_meter_batch_preserves_bucket_order(hass):
    """Classify each bucket before a later one changes the meter mode."""
    cp, tx = await _station(hass)
    mixed = _reading(56, 0.2, location="Outlet")
    mixed["sampled_value"] += _reading(56, 102, location="Inlet")["sampled_value"]
    cp.on_meter_values(
        1,
        [_reading(55, 101.5), mixed, _reading(57, 0.4), _reading(58, 103)],
        transaction_id=tx,
    )
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


async def test_historical_direct_reading_cannot_settle_stop(hass):
    """A discarded clock cannot turn a historical register into session energy."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_reading(56, 105)], transaction_id=tx)

    async def report():
        cp.on_meter_values(1, [_reading(3, 99)], transaction_id=tx)
        cp.on_stop_transaction(0, "2026-12-19T17:04:58Z", tx)

    await _trigger(hass, cp, report, "Accepted")
    assert cp._metrics[(1, Session.session_energy)].value == 5


async def test_empty_leg_before_first_total(hass):
    """An empty L1 cannot establish direct reporting on a multiphase meter."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for sample in [_reading(1, 33, phase="L2"), _reading(2, "", phase="L1")]:
        cp.on_meter_values(1, [sample], transaction_id=tx)
    cp.on_meter_values(1, [_reading(3, 105)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    assert "L1" not in cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr


def _mixed_reading(second):
    group = _reading(second, 0.2, location="Outlet")
    group["sampled_value"] += _reading(second, 102, location="Inlet")["sampled_value"]
    return group


@pytest.mark.parametrize("batched", [False, True])
async def test_clock_outlet_resolves_mixed_start(hass, batched):
    """The first cumulative Outlet may be a clock sample."""
    cp, tx = await _station(hass)
    groups = [_mixed_reading(56), _reading(57, 103, context="Sample.Clock")]
    for batch in [groups] if batched else [[group] for group in groups]:
        cp.on_meter_values(1, batch, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


async def test_replay_retires_live_mixed_start(hass):
    """The corrected clock already established direct mode before the mix."""
    cp, tx = await _station(hass, 1000)

    async def report():
        cp.on_meter_values(1, [_reading(1, 0.1), _mixed_reading(56)], transaction_id=tx)

    await _trigger(hass, cp, report)
    cp.on_meter_values(1, [_reading(57, 1.2)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1.2
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101


@pytest.mark.parametrize("delivery", ["separate", "batch", "replay"])
async def test_same_time_direct_correction(hass, delivery):
    """A direct session can cross meterStart in either direction."""
    cp, tx = await _station(hass, 1000)
    first, last = (1, 10) if delivery == "replay" else (56, 57)
    groups = [_reading(first, 0.1), _reading(last, 1.2), _reading(last, 0.9)]

    async def report():
        cp.on_meter_values(1, groups, transaction_id=tx)

    if delivery == "replay":
        await _trigger(hass, cp, report)
    elif delivery == "batch":
        await report()
    else:
        for group in groups:
            cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.9
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101


async def test_clock_cannot_outrank_periodic_outlet(hass):
    """Only the chosen reading can end the mixed reporting mode."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    group = _reading(57, 0.3)
    group["sampled_value"] += _reading(57, 103, context="Sample.Clock")["sampled_value"]
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.3
    cp.on_meter_values(
        1, [_reading(58, 104, context="Sample.Clock")], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_boot_preserves_existing_mixed_start(hass):
    """Another low reading after a clock change does not resolve a mixed start."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        cp.on_meter_values(1, [_reading(1, 0.3)], transaction_id=tx)

    await _trigger(hass, cp, report)
    cp.on_meter_values(1, [_reading(57, 103)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("boot", [False, True])
@pytest.mark.parametrize("context", ["Sample.Clock", "Trigger"])
async def test_inlet_clock_cannot_resolve_a_mixed_outlet(hass, boot, context):
    """The Outlet owns both the provisional session and its resolution."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        readings = [
            _reading(1 if boot else 57, 0.3),
            _reading(2 if boot else 58, 120, location="Inlet", context=context),
        ]
        cp.on_meter_values(1, readings, transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == 0.3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101
    cp.on_meter_values(1, [_reading(59, 103)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


async def test_trigger_sample_does_not_resolve_mixed_start(hass):
    """An on-demand reading does not choose the periodic reporting mode."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    cp.on_meter_values(1, [_reading(57, 0.4, context="Trigger")], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.4
    cp.on_meter_values(1, [_reading(58, 103)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("boot", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("inlet_context", ["Sample.Clock", "Sample.Periodic"])
async def test_mixed_start_ranks_only_outlet_clock_totals(
    hass, boot, reverse, inlet_context
):
    """The larger Inlet register must not hide a valid Outlet at the same time."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        second = 1 if boot else 57
        group = _reading(second, 103, context="Sample.Clock")
        group["sampled_value"] += _reading(
            second, 120, location="Inlet", context=inlet_context
        )["sampled_value"]
        if reverse:
            group["sampled_value"].reverse()
        cp.on_meter_values(1, [group], transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103


async def test_boot_trigger_does_not_confirm_cumulative_outlet(hass):
    """Only periodic or clock evidence can establish cumulative mode."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        cp.on_meter_values(1, [_reading(1, 103, context="Trigger")], transaction_id=tx)

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101
    cp.on_meter_values(1, [_reading(57, 104)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("phase", [None, "L1"])
async def test_boot_mixed_inlet_before_outlet_phase(hass, phase):
    """Inlet activity cannot initialize the Outlet register on a new timeline."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        inlet = _reading(1, 120, location="Inlet", phase=phase)
        cp.on_meter_values(1, [inlet], transaction_id=tx)
        cp.on_meter_values(1, [_reading(2, 103, phase="L1")], transaction_id=tx)

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("boot", [False, True])
async def test_mixed_periodic_outlet_phase(hass, reverse, boot):
    """A secondary periodic meter cannot suppress a rising single-phase Outlet."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    async def report():
        second = 1 if boot else 57
        group = _reading(second, 103, phase="L1")
        group["sampled_value"] += _reading(second, 120, location="Inlet")[
            "sampled_value"
        ]
        if reverse:
            group["sampled_value"].reverse()
        cp.on_meter_values(1, [group], transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == 3
    follow = _reading(2 if boot else 58, 104, phase="L1")
    follow["sampled_value"] += _reading(2 if boot else 58, 121, location="Inlet")[
        "sampled_value"
    ]
    cp.on_meter_values(1, [follow], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 104


@pytest.mark.parametrize(
    "second, value, expected", [(0, 0.2, 3), (1, 0.2, 3), (2, 34, 3), (2, 104, 4)]
)
@pytest.mark.parametrize("with_inlet", [False, True])
@pytest.mark.parametrize("boot", [False, True])
async def test_outlet_phase_after_clock_resolution(
    hass, second, value, expected, with_inlet, boot
):
    """The first periodic phase may arrive after a clock established the mode."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)

    offset = 0 if boot else 56

    async def report():
        group = _reading(offset + 1, 103, context="Sample.Clock")
        group["sampled_value"] += _reading(offset + 1, 120, location="Inlet")[
            "sampled_value"
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == 3
    second += offset
    phase = _reading(second, value, phase="L1")
    if with_inlet:
        phase["sampled_value"] += _reading(second, 121, location="Inlet")[
            "sampled_value"
        ]
    cp.on_meter_values(1, [phase], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == expected
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 100 + expected


async def test_mixed_invalid_outlet_clock(hass):
    """Do not publish an invalid clock value as zero alongside a valid Inlet."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    group = _reading(57, "invalid", context="Sample.Clock")
    group["sampled_value"] += _reading(57, 120, location="Inlet")["sampled_value"]
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.2


@pytest.mark.parametrize("phased", [False, True])
@pytest.mark.parametrize("rollback", [False, True])
async def test_mixed_clock_resolution_after_out_of_order_delta(hass, phased, rollback):
    """Clock totals resolve the meter mode even when activity is uncertain."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    if rollback:
        cp.on_meter_values(1, [_reading(54, 0.3)], transaction_id=tx)
        cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    aligned = _reading(57, 103, context="Sample.Clock")
    if phased:
        aligned["sampled_value"] = [
            {
                "value": str(value),
                "unit": "kWh",
                "context": "Sample.Clock",
                "phase": phase,
            }
            for phase, value in zip(("L1", "L2", "L3"), (34, 34, 35), strict=True)
        ]
    cp.on_meter_values(1, [aligned], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103
    if phased:
        assert cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr["L3"] == 35
    assert 1 not in cp._mixed_start
    if rollback:
        assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(58, 104)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("context", ["Sample.Periodic", "Sample.Clock"])
async def test_mixed_clock_keeps_rollback_guard(hass, context):
    """Only periodic catch-up can release the stop after a clock rollback."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56), _reading(54, 0.3)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    cp.on_meter_values(
        1, [_reading(57, 105, context="Sample.Clock")], transaction_id=tx
    )
    cp.on_meter_values(1, [_reading(58, 0.25, context=context)], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 5
    cp.on_meter_values(1, [_reading(59, 106)], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 6


@pytest.mark.parametrize("detail_last", [False, True])
async def test_mixed_clock_phase_order(hass, detail_last):
    """Preserve the latest detail without changing the complete clock total."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    group = _reading(57, 36, phase="L2")
    clock = [
        {"value": "35", "unit": "kWh", "context": "Sample.Clock", "phase": phase}
        for phase in ("L1", "L2", "L3")
    ]
    if detail_last:
        group["sampled_value"] = clock + group["sampled_value"]
    else:
        group["sampled_value"] += clock
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 105
    assert metric.extra_attr["L2"] == (36 if detail_last else 35)


@pytest.mark.parametrize("final_wh, expected", [(33000, 100.003), (33001, 0)])
@pytest.mark.parametrize("rollback", [True, False])
async def test_mixed_clock_exact_wh_boundary(hass, final_wh, expected, rollback):
    """A complete phase sum equal to meterStart is cumulative, even after rollback."""
    cp, tx = await _station(hass, start=100004)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    if rollback:
        cp.on_meter_values(1, [_reading(54, 0.3)], transaction_id=tx)
    group = _reading(58, 0)
    group["sampled_value"] = [
        {"phase": f"L{i}", "context": "Sample.Clock", "unit": "Wh", "value": str(value)}
        for i, value in enumerate((33000, 34003, final_wh), 1)
    ]
    cp.on_meter_values(1, [_reading(57, 32, phase="L2"), group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr["L2"] == 34.003


@pytest.mark.parametrize("catch_up", [False, True])
async def test_mixed_clock_exact_follow_up(hass, catch_up):
    """Retain the exact Wh sum when comparing later periodic readings."""
    cp, tx = await _station(hass, start=100004)
    cp.on_meter_values(1, [_mixed_reading(56)], transaction_id=tx)
    if catch_up:
        cp.on_meter_values(1, [_reading(54, 0.3)], transaction_id=tx)
        cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    group = _reading(57, 0)
    group["sampled_value"] = [
        {"phase": f"L{i}", "context": "Sample.Clock", "unit": "Wh", "value": str(value)}
        for i, value in enumerate((33000, 34003, 33005 if catch_up else 33001), 1)
    ]
    cp.on_meter_values(1, [group], transaction_id=tx)
    if catch_up:
        assert 1 in cp._tx_indeterminate
        follow = _reading(58, 100008, unit="Wh")
    else:
        follow = _reading(57, 250, unit="Wh")
    cp.on_meter_values(1, [follow], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(
        0.004 if catch_up else 0
    )


@pytest.mark.parametrize("layout", ["scalar", "precise", "phases"])
async def test_mixed_clock_advances_rollback_guard(hass, layout):
    """A later aligned total raises the catch-up threshold without proving activity."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56), _reading(54, 0.3)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    cp.on_meter_values(
        1, [_reading(57, 105, context="Sample.Clock")], transaction_id=tx
    )
    assert 1 in cp._tx_indeterminate
    group = _reading(
        58,
        "107.000000000000001" if layout == "precise" else 107,
        context="Sample.Clock",
    )
    if layout == "phases":
        group["sampled_value"] = [
            {
                "phase": f"L{i}",
                "context": "Sample.Clock",
                "unit": "kWh",
                "value": str(value),
            }
            for i, value in enumerate((35, 36, 36), 1)
        ]
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 7
    if layout == "phases":
        assert cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr["L3"] == 36
    cp.on_meter_values(
        1, [_reading(59, 107 if layout == "precise" else 106)], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 7
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(59, 108)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 8
    assert 1 not in cp._tx_indeterminate


async def test_mixed_clock_candidate_matches_publication(hass):
    """The register protecting an uncertain stop must match the published total."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56), _reading(54, 0.3)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    cp.on_meter_values(
        1, [_reading(57, 105, context="Sample.Clock")], transaction_id=tx
    )
    group = _reading(58, 106, context="Sample.Clock")
    group["sampled_value"] += _reading(58, 108, phase="L1", context="Sample.Clock")[
        "sampled_value"
    ]
    cp.on_meter_values(1, [group], transaction_id=tx)
    # The phase-aware parser prefers an explicit total to an isolated leg.
    assert cp._metrics[(1, Session.session_energy)].value == 6
    cp.on_meter_values(1, [_reading(59, 107)], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 7


@pytest.mark.parametrize("fractional_wh", [True, False])
async def test_mixed_clock_exact_periodic_match(hass, fractional_wh):
    """An identical periodic total can catch up despite conversion or L1 rounding."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56), _reading(54, 0.3)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    raw = "105000.07" if fractional_wh else "106000"
    group = _reading(57, raw, context="Sample.Clock", unit="Wh")
    if not fractional_wh:
        group["sampled_value"] += _reading(
            57, "106.000000000000001", phase="L1", context="Sample.Clock"
        )["sampled_value"]
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(58, raw, unit="Wh")], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("reverse", [True, False])
async def test_mixed_clock_tied_wh_candidates(hass, reverse):
    """Match the first total when conversion of raw Wh readings produces a tie."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_mixed_reading(56), _reading(54, 0.3)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:56Z", 4242)
    raw = "105000.00999999999"
    group = _reading(57, raw, context="Sample.Clock", unit="Wh")
    group["sampled_value"] += _reading(
        57, "105000.01", context="Sample.Clock", unit="Wh"
    )["sampled_value"]
    if reverse:
        group["sampled_value"].reverse()
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(58, raw, unit="Wh")], transaction_id=tx)
    assert (1 in cp._tx_indeterminate) is reverse
