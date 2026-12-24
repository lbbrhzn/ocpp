"""One lifetime energy sensor must not alternate between physical meters."""

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_import_register_phases import PHASES, REGISTER, _charger, _report, _sample
from .test_v201_connector_charge_state import _mk_cp as _mk_cp201


def _phases(value, **extra):
    return [_sample(value, phase, **extra) for phase in PHASES]


@pytest.mark.parametrize("phased", [False, True])
@pytest.mark.parametrize("context", ["Sample.Periodic", "Sample.Clock"])
async def test_outlet_is_kept_once_reported(hass, phased, context):
    """Changing back and forth would look like several meter resets."""
    cp, register = await _charger(hass, total=None)
    values = []
    for location, total in [
        ("Inlet", 120),
        ("Outlet", 105),
        ("Inlet", 121),
        ("Outlet", 106),
        ("Inlet", 122),
    ]:
        extra = {"location": location, "context": context}
        _report(
            cp, _phases(total / 3, **extra) if phased else [_sample(total, **extra)]
        )
        values.append(register.value)
        assert register.extra_attr["location"] == (
            "Outlet" if len(values) > 1 else "Inlet"
        )
    assert values == pytest.approx([120, 105, 105, 106, 106])
    await hass.async_block_till_done()


async def test_inlet_does_not_change_session_energy(hass):
    """Session energy is measured on the meter that the sensor follows."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, location="Outlet")])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [_sample(101, location="Outlet")], tx=tx)
    _report(cp, [_sample(125, location="Inlet")], tx=tx)
    assert register.value == 101
    assert cp._metrics[(1, Session.session_energy)].value == 1
    await hass.async_block_till_done()


async def test_inlet_only_meter_keeps_updating(hass):
    """A charger without an outlet reading still has a total."""
    cp, register = await _charger(hass, total=None)
    for total in (120, 121):
        _report(cp, [_sample(total, location="Inlet")])
        assert register.value == total
    await hass.async_block_till_done()


async def test_outlet_session_energy_does_not_replace_inlet(hass):
    """An outlet that only reports session energy has no lifetime total."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(120, location="Inlet")])
    tx = cp.on_start_transaction(1, "A", 120000).transaction_id
    _report(cp, [_sample(3, location="Outlet")], tx=tx)
    _report(cp, [_sample(3, location="Outlet")])
    assert register.value == 120
    cp.on_stop_transaction(123000, "2026-12-19T18:00:00Z", tx)
    _report(cp, [_sample(123, location="Inlet")])
    assert register.value == 123
    await hass.async_block_till_done()


async def test_unnamed_location_does_not_fix_the_meter(hass):
    """A charger that names the location only sometimes keeps updating."""
    cp, register = await _charger(hass)
    for total in (102, 103):
        _report(cp, [_sample(total, location="Inlet")])
        assert register.value == total
        _report(cp, [_sample(total + 0.5)])
        assert register.value == total + 0.5
    await hass.async_block_till_done()


async def test_connectors_follow_their_own_meter(hass):
    """An outlet total on one connector does not affect another."""
    cp, _ = await _charger(hass, total=None)
    cp.num_connectors = 2
    _report(cp, [_sample(105, location="Outlet")], port=1)
    _report(cp, [_sample(50, location="Inlet")], port=2)
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(2, REGISTER)].value == 50
    await hass.async_block_till_done()


@pytest.mark.parametrize("value", ["", "garbage", "0"])
async def test_empty_outlet_does_not_fix_the_meter(hass, value):
    """An outlet without energy cannot displace a working inlet meter."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(120, location="Inlet")])
    _report(cp, [_sample(value, location="Outlet")])
    _report(cp, [_sample(121, location="Inlet")])
    assert register.value == 121
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
async def test_two_totals_in_one_sample_keep_the_higher(hass, reverse):
    """Within one sample the existing choice between totals still applies."""
    cp, register = await _charger(hass, total=None)
    for step in (0, 1):
        samples = [
            _sample(120 + step, location="Inlet"),
            _sample(105 + step, location="Outlet"),
        ]
        _report(cp, samples[::-1] if reverse else samples)
        assert register.value == 120 + step
    await hass.async_block_till_done()


@pytest.mark.parametrize("bad", [{"value": "1", "unit": "W"}, {"value": "1e999"}])
async def test_unusable_outlet_does_not_fix_the_meter(hass, bad):
    """A value that is not energy cannot displace a working inlet meter."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(120, location="Inlet")])
    _report(cp, [{**_sample(0, location="Outlet"), **bad}])
    _report(cp, [_sample(121, location="Inlet")])
    assert (register.value, register.unit) == (121, "kWh")
    await hass.async_block_till_done()


@pytest.mark.parametrize("start", [0, 100000])
async def test_session_energy_at_inlet_is_still_used(hass, start):
    """Only lifetime totals of the other meter are ignored."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, location="Outlet")])
    tx = cp.on_start_transaction(1, "A", start).transaction_id
    for energy in (3, 4):
        _report(cp, [_sample(energy, location="Inlet")], tx=tx)
        assert cp._metrics[(1, Session.session_energy)].value == energy
        assert register.value == 100
    await hass.async_block_till_done()


async def test_lower_total_at_inlet_is_not_session_energy(hass):
    """An inlet total below the start of the session is still a total."""
    cp, register = await _charger(hass, total=None)
    session = cp._metrics[(1, Session.session_energy)]
    _report(cp, [_sample(100, location="Outlet")])
    for start, inlet in ((100, 99), (102, 101)):
        tx = cp.on_start_transaction(1, "A", start * 1000).transaction_id
        for energy in (1, 2):
            _report(cp, [_sample(start + energy, location="Outlet")], tx=tx)
            _report(cp, [_sample(inlet + energy - 1, location="Inlet")], tx=tx)
            assert (register.value, session.value) == (start + energy, energy)
        cp.on_stop_transaction((start + 2) * 1000, "2026-12-19T18:00:00Z", tx)
    await hass.async_block_till_done()


@pytest.mark.parametrize("idle", [3, 8])
@pytest.mark.parametrize("in_session", [False, True])
async def test_session_energy_after_an_unattributed_report(hass, idle, in_session):
    """Session energy without a transaction id does not hide the next readings."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, location="Outlet")])
    if not in_session:
        _report(cp, [_sample(idle, location="Inlet")])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    if in_session:
        _report(cp, [_sample(idle, location="Inlet")])
    for energy in (3, 4, 60):
        _report(cp, [_sample(energy, location="Inlet")], tx=tx)
        assert cp._metrics[(1, Session.session_energy)].value == energy
        assert register.value == 100
    await hass.async_block_till_done()


async def test_wrong_unit_at_inlet_does_not_replace_the_total(hass):
    """A value that is not energy cannot pass as session energy."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, location="Outlet")])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [{**_sample(1, location="Inlet"), "unit": "W"}], tx=tx)
    assert (register.value, register.unit) == (100, "kWh")
    assert register.extra_attr["location"] == "Outlet"
    await hass.async_block_till_done()


async def test_v201_is_unchanged(hass):
    """OCPP 2.0.1 has its own session baseline and shows the last total."""
    cp = _mk_cp201(hass)
    for location, total in [("Outlet", 100), ("Inlet", 120), ("Outlet", 121)]:
        sample = {
            "value": total,
            "location": location,
            "unit_of_measure": {"unit": "kWh"},
        }
        cp._set_meter_values("Updated", [{"sampled_value": [sample]}], 1, 1)
        assert cp._metrics[(1, REGISTER)].value == total
    await hass.async_block_till_done()
