"""Meter evidence across transaction boundaries."""

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session
from custom_components.ocpp.ocppv16 import ChargePoint
from .test_v16_boot_recovery import _station, _trigger
from .test_v16_delayed_register import _reading
from .test_v16_transaction_identity import _mk_cp, _settle


REGISTER = "Energy.Active.Import.Register"


@pytest.mark.parametrize("timeout", [False, True])
@pytest.mark.parametrize("successor", [False, True])
async def test_closed_meter(hass, timeout, successor):
    """A later stop must not discard a complete mixed clock reading."""
    cp, tx = await _station(hass)

    async def report():
        cp.on_meter_values(1, [_reading(56, 102)])
        bucket = _reading(57, 0)
        bucket["sampled_value"] = [
            {"phase": p, "unit": "kWh", "value": "35", "context": "Sample.Clock"}
            for p in ("L1", "L2", "L3")
        ] + _reading(57, 36, phase="L2")["sampled_value"]
        cp.on_meter_values(1, [bucket], transaction_id=tx)
        cp.on_stop_transaction(105000, "2026-12-19T17:04:58Z", tx)
        if successor:
            nxt = cp.on_start_transaction(1, "C", 105000).transaction_id
            cp.on_meter_values(
                1,
                [_reading(59, 230, measurand="Voltage", unit="V")],
                transaction_id=nxt,
            )

    if timeout:

        async def send(message):
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
            await report()
            raise TimeoutError

        cp._connection.send = send
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
        await hass.async_block_till_done()
    else:
        await _trigger(hass, cp, report)
    assert cp._metrics[(1, REGISTER)].value == 105


async def test_periodic_sum(hass):
    """A complete periodic group advances the ordered register."""
    cp, tx = await _station(hass)
    bucket = _reading(56, 0)
    bucket["sampled_value"] = [
        {"phase": p, "unit": "kWh", "value": "35"} for p in ("L1", "L2", "L3")
    ]
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


async def test_signed_phase(hass):
    """A numeric signed leg cannot establish an initial clock total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.on_meter_values(1, [_reading(54, 101)])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    bucket = _reading(56, 0)
    bucket["sampled_value"] = [
        {
            "phase": p,
            "measurand": REGISTER,
            "unit": "kWh",
            "value": "35",
            "context": "Sample.Clock",
        }
        for p in ("L1", "L2", "L3")
    ]
    bucket["sampled_value"][1]["format"] = "SignedData"
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 101


async def test_phase_only_ordering(hass):
    """The first phase sum establishes the same watermark as a scalar."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for second, value in [(56, 35), (55, 34)]:
        bucket = _reading(second, 0)
        bucket["sampled_value"] = [
            {"phase": "L1", "unit": "Wh", "value": str(value * 1000)},
            *[{"phase": p, "unit": "kWh", "value": str(value)} for p in ("L2", "L3")],
        ]
        cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_periodic_over_clock(hass, reply, reverse):
    """The periodic total owns both sensors regardless of clock phase order."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id

    async def report():
        bucket = _reading(56, 0)
        samples = [
            {
                "measurand": REGISTER,
                "unit": "kWh",
                "value": value,
                "context": context,
                "phase": phase,
            }
            for context, value in [("Sample.Clock", "34"), ("Sample.Periodic", "35")]
            for phase in ("L1", "L2", "L3")
        ]
        bucket["sampled_value"] = samples[::-1] if reverse else samples
        cp.on_meter_values(1, [bucket], transaction_id=tx)

    if reply:
        await _trigger(hass, cp, report, reply)
    else:
        await report()
        await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


def test_phase_sum_precision():
    """Preserve small increments when ordering mixed-unit phases."""

    samples = [
        {"phase": "L1", "unit": "Wh", "value": "35000"},
        {"phase": "L2", "unit": "Wh", "value": "35000"},
        {"phase": "L3", "unit": "kWh", "value": "35.00000000000000000000000001"},
    ]
    ChargePoint._periodic_phase_totals(samples)
    assert ChargePoint._periodic_total(samples[-1]) > 105


@pytest.mark.parametrize("complete", [False, True])
async def test_signed_clock_and_raw_periodic(hass, complete):
    """Removing signed clock legs cannot promote a partial periodic group."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.on_meter_values(1, [_reading(54, 101)])
    bucket = _reading(56, 0)
    bucket["sampled_value"] = [
        {"phase": p, "value": "35", "unit": "kWh", "measurand": REGISTER}
        for p in (("L1", "L2", "L3") if complete else ("L1",))
    ] + [
        {
            "phase": p,
            "value": "35",
            "unit": "kWh",
            "measurand": REGISTER,
            "context": "Sample.Clock",
            "format": fmt,
        }
        for p, fmt in [("L2", "SignedData"), ("L3", "Raw")]
    ]
    cp.on_meter_values(1, [bucket])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == (105 if complete else 101)


@pytest.mark.parametrize("location", [[], "invalid"])
def test_invalid_phase_location(location):
    """Malformed locations cannot form a group with validation disabled."""
    samples = [
        {"location": location, "phase": p, "value": "35000"} for p in ("L1", "L2", "L3")
    ]
    ChargePoint._periodic_phase_totals(samples)
    assert len(samples) == 3


@pytest.mark.parametrize("untimed", [False, True])
async def test_rollback_phase_details(hass, untimed):
    """Accepted energy advances update the corresponding phase attributes."""
    cp, tx = await _station(hass)
    for second, value in [(56, 35), (3, 36)]:
        bucket = _reading(second, 0)
        if untimed:
            bucket["timestamp"] = bucket["timestamp"][:-1]
        bucket["sampled_value"] = [
            {"phase": p, "unit": "kWh", "value": str(value)} for p in ("L1", "L2", "L3")
        ]
        cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    register = cp._metrics[(1, REGISTER)]
    assert register.value == 108
    assert [register.extra_attr[p] for p in ("L1", "L2", "L3")] == [36, 36, 36]


async def test_first_mixed_clock(hass):
    """A later periodic leg is a detail, not part of the clock sum."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    bucket = _reading(57, 0)
    bucket["sampled_value"] = [
        {
            "phase": p,
            "unit": "kWh",
            "value": "35",
            "context": "Sample.Clock",
            "measurand": REGISTER,
        }
        for p in ("L1", "L2", "L3")
    ] + _reading(57, 36, phase="L1", measurand=REGISTER)["sampled_value"]
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, REGISTER)].extra_attr["L1"] == 36


async def test_single_phase_with_signed_clock(hass):
    """An opaque aligned reading does not hide a raw periodic update."""
    cp, tx = await _station(hass)
    cp.on_meter_values(1, [_reading(56, 102, phase="L1")], transaction_id=tx)
    bucket = _reading(57, 103, phase="L1")
    bucket["sampled_value"] += _reading(
        57, 700, phase="L1", context="Sample.Clock", format="SignedData"
    )["sampled_value"]
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 103
    assert cp._metrics[(1, Session.session_energy)].value == 3


async def test_unknown_location_cannot_advance_meter(hass):
    """A malformed location cannot establish an energy total."""
    cp, tx = await _station(hass)
    bucket = _reading(56, 0)
    bucket["sampled_value"] = [
        {"phase": p, "unit": "kWh", "value": "35", "location": "invalid"}
        for p in ("L1", "L2", "L3")
    ]
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 101
    assert cp._metrics[(1, Session.session_energy)].value == 1


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("extra", ["none", "clock", "explicit"])
@pytest.mark.parametrize("location", ["Inlet", "EV", "Body", "Cable"])
@pytest.mark.parametrize("first", [True, False])
async def test_clock_outlet_over_secondary_meter(hass, reverse, extra, location, first):
    """A secondary periodic group cannot displace an aligned outlet sum."""
    if first:
        cp = _mk_cp(hass, connectors=2)
        await _settle(hass, cp)
        tx = cp.on_start_transaction(1, "A", 100000).transaction_id
        cp.on_start_transaction(2, "B", 200000)
    else:
        cp, tx = await _station(hass)
    bucket = _reading(56, 0)
    samples = [
        {
            "phase": p,
            "unit": "kWh",
            "measurand": REGISTER,
            "value": value,
            "context": ctx,
            "location": loc,
        }
        for ctx, loc, value in [
            ("Sample.Clock", "Outlet", "35"),
            ("Sample.Periodic", location, "36"),
        ]
        for p in ("L1", "L2", "L3")
    ]
    if extra == "clock":
        samples.extend(
            [{**s, "location": location, "value": "37"} for s in samples[:3]]
        )
    if extra == "explicit":
        samples = samples[:3] + _reading(56, 108, location=location)["sampled_value"]
    bucket["sampled_value"] = samples[::-1] if reverse else samples
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, REGISTER)].extra_attr["L2"] == 35
    cp.on_stop_transaction(150000, "2026-12-19T17:04:58Z", 4242)
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(57, 110, location="Inlet")], transaction_id=tx)
    assert cp._metrics[(1, REGISTER)].value == 105
    cp.on_meter_values(1, [_reading(58, 106)], transaction_id=tx)
    assert cp._metrics[(1, REGISTER)].value == 106
    assert cp._metrics[(1, Session.session_energy)].value == 6


@pytest.mark.parametrize("location", ["EV", "Inlet", "Body", "Cable"])
@pytest.mark.parametrize("delayed", [False, True])
@pytest.mark.parametrize("voltage", [False, True])
async def test_replay_after_clock_outlet_takeover(hass, location, delayed, voltage):
    """A secondary register replay cannot reclaim the outlet after a stop."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 200000)
    cp.on_meter_values(1, [_reading(55, 101, location=location)], transaction_id=tx)
    second = 54 if delayed else 56
    secondary = _reading(second, 108, location=location)
    bucket = _reading(second, 0)
    bucket["sampled_value"] = [
        {
            "phase": p,
            "unit": "kWh",
            "measurand": REGISTER,
            "value": "35",
            "context": "Sample.Clock",
            "location": "Outlet",
        }
        for p in ("L1", "L2", "L3")
    ] + secondary["sampled_value"]
    if voltage:
        bucket["sampled_value"] += _reading(second, 230, measurand="Voltage", unit="V")[
            "sampled_value"
        ]
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    if delayed:
        assert cp._metrics[(1, REGISTER)].value == 101
        cp.on_meter_values(1, [_reading(57, 109, location=location)], transaction_id=tx)
        await hass.async_block_till_done()
        assert cp._metrics[(1, REGISTER)].value == 109
        return
    assert cp._metrics[(1, REGISTER)].value == 105
    cp.on_stop_transaction(150000, "2026-12-19T17:04:58Z", 4242)
    cp.on_meter_values(1, [secondary], transaction_id=tx)
    await hass.async_block_till_done()
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, REGISTER)].value == 105


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
@pytest.mark.parametrize("restored", [False, True])
async def test_first_single_phase_orders_following_totals(
    hass, phase, restored, monkeypatch
):
    """Delayed phase and scalar totals cannot undo the first periodic reading."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = 71 if restored else cp.on_start_transaction(1, "A", 100000).transaction_id
    if restored:
        saved = {Session.transaction_id: tx, Session.meter_start: 100}
        monkeypatch.setattr(
            cp, "get_ha_metric", lambda metric, connector_id: saved.get(metric)
        )
    for second, value, fields in [
        (10, 105, {"phase": phase}),
        (5, 102, {"phase": phase}),
        (6, 103, {}),
    ]:
        cp.on_meter_values(1, [_reading(second, value, **fields)], transaction_id=tx)
        assert cp._metrics[(1, REGISTER)].value == 105
        assert cp._metrics[(1, Session.session_energy)].value == 5
    cp.on_meter_values(1, [_reading(11, 106, phase=phase)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 6


@pytest.mark.parametrize("inlet", [True, False])
@pytest.mark.parametrize("boot", [False, True])
async def test_initial_l1_uses_own_meter_and_context(hass, inlet, boot):
    """Neither an inlet watermark nor a historical baseline owns the outlet."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id

    async def report():
        first = _reading(10, 106, phase="L1")
        if inlet:
            cp.on_meter_values(
                1, [_reading(11, 105, phase="L1", location="Inlet")], transaction_id=tx
            )
        else:
            first["sampled_value"] += _reading(10, 100, context="Transaction.Begin")[
                "sampled_value"
            ]
        cp.on_meter_values(1, [first, _reading(5, 102)], transaction_id=tx)

    if boot:
        cp.post_connect_success = True
        cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
        await _trigger(hass, cp, report)
    else:
        await report()
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 106
    assert cp._metrics[(1, Session.session_energy)].value == 6


async def test_partial_clock_group_keeps_complete_register(hass):
    """Two legs of a known three-phase meter cannot replace the total."""
    cp, tx = await _station(hass)
    for second, phases in [(56, ("L1", "L2", "L3")), (57, ("L1", "L2")), (58, ("L1",))]:
        bucket = _reading(second, 0)
        bucket["sampled_value"] = [
            {
                "phase": p,
                "unit": "kWh",
                "value": "35",
                "context": "Sample.Clock",
                "measurand": REGISTER,
            }
            for p in phases
        ]
        cp.on_meter_values(1, [bucket], transaction_id=tx)
        assert cp._metrics[(1, REGISTER)].value == 105
    await hass.async_block_till_done()


async def test_default_clock_group_beats_inlet(hass):
    """Omitted measurands denote import energy on each leg."""
    cp, tx = await _station(hass)
    bucket = _reading(56, 108, location="Inlet")
    bucket["sampled_value"].extend(
        {"phase": p, "unit": "kWh", "value": "35", "context": "Sample.Clock"}
        for p in ("L1", "L2", "L3")
    )
    cp.on_meter_values(1, [bucket], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105


async def test_invalid_scalar_cannot_select_location(hass):
    """An invalid first location cannot lock out the first valid meter."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(56, 123, location="invalid")], transaction_id=tx)
    cp.on_meter_values(1, [_reading(57, 102, location="Inlet")], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 102


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("last", [None, "bad"])
async def test_default_clock_group_requires_valid_legs(hass, bound, last):
    """A missing or invalid leg cannot lower the total, even outside a session."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    kwargs = {}
    if bound:
        kwargs["transaction_id"] = cp.on_start_transaction(
            1, "A", 100000
        ).transaction_id
    for second, value in [(55, "35"), (56, last), (57, "38")]:
        bucket = _reading(second, 0)
        bucket["sampled_value"] = [
            {"phase": phase, "value": leg, "context": "Sample.Clock", "unit": "kWh"}
            for phase, leg in (("L1", "35"), ("L2", "35"), ("L3", value))
            if leg is not None
        ]
        cp.on_meter_values(1, [bucket], **kwargs)
        assert cp._metrics[(1, REGISTER)].value == (108 if second == 57 else 105)
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
async def test_independent_clock_group_uses_complete_outlet(hass, reverse):
    """An extra Inlet leg must not disqualify an untagged Outlet total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    bucket = _reading(55, 0)
    samples = [
        {"phase": p, "unit": "kWh", "value": "35", "context": "Sample.Clock"}
        for p in ("L1", "L2", "L3")
    ]
    samples.append({**samples[1], "location": "Inlet", "value": "150"})
    bucket["sampled_value"] = samples[::-1] if reverse else samples
    cp.on_meter_values(1, [bucket])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    followup = _reading(56, 36, phase="L1", context="Sample.Clock", location="Inlet")
    cp.on_meter_values(1, [followup])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105


@pytest.mark.parametrize("phase", ["L1", "L2", "L3", "L2-N", "L3-N"])
async def test_foreign_clock_phase_cannot_replace_register(hass, phase):
    """Late phase data cannot classify a new transaction's meter."""
    cp, tx = await _station(hass, connectors=1)
    cp.on_meter_values(
        1,
        [_reading(56, 35, phase=phase, context="Sample.Clock")],
        transaction_id=tx + 1,
    )
    assert cp._metrics[(1, REGISTER)].value == 101
    cp.on_meter_values(
        1, [_reading(57, 102, phase="L1", context="Sample.Clock")], transaction_id=tx
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 102


async def test_independent_inlet_phase_survives_rejected_boot(hass):
    """Keep Inlet topology when a boot trigger is rejected."""
    cp, _ = await _station(hass, connectors=1)

    async def report():
        bucket = _reading(56, 35, phase="L2", context="Sample.Clock", location="Inlet")
        bucket["sampled_value"].extend(
            {"phase": p, "unit": "kWh", "value": "35", "context": "Sample.Clock"}
            for p in ("L1", "L2", "L3")
        )
        cp.on_meter_values(1, [bucket])

    await _trigger(hass, cp, report)
    assert cp._metrics[(1, REGISTER)].value == 105
    cp.on_meter_values(
        1, [_reading(57, 36, phase="L1", context="Sample.Clock", location="Inlet")]
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
