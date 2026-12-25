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


async def test_rounded_outlet_phases_select_the_outlet_once_above_start(hass):
    """An outlet sum just below the meter start is neither shown nor followed."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100.01, location="Inlet")])
    tx = cp.on_start_transaction(1, "A", 100017).transaction_id
    session = cp._metrics[(1, Session.session_energy)]
    for reading, shown, energy in ((33.33, 100.01, 0), (33.4, 100.2, 0.183)):
        _report(cp, _phases(reading, location="Outlet"), tx=tx)
        assert register.value == pytest.approx(shown)
        assert session.value == pytest.approx(energy)
    _report(cp, [_sample(125, location="Inlet")], tx=tx)
    _report(cp, _phases(33.33, location="Outlet"), tx=tx)
    assert register.value == pytest.approx(100.2)
    assert register.extra_attr["location"] == "Outlet"
    assert session.value == pytest.approx(0.183)
    await hass.async_block_till_done()


async def test_outlet_session_sum_above_half_of_the_start(hass):
    """The first outlet reading is session energy, so the next one is too."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(10, location="Inlet")])
    tx = cp.on_start_transaction(1, "A", 10000).transaction_id
    for reading in (2, 4):
        _report(cp, _phases(reading, location="Outlet"), tx=tx)
        assert register.value == 10
        assert cp._metrics[(1, Session.session_energy)].value == 3 * reading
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


@pytest.mark.parametrize("extra", [{}, {"unit": "W"}])
@pytest.mark.parametrize("reverse", [False, True])
async def test_inlet_does_not_disturb_a_session_at_the_outlet(hass, extra, reverse):
    """Low readings of another meter change neither total nor session mode."""
    cp, register = await _charger(hass, total=None)
    session = cp._metrics[(1, Session.session_energy)]
    _report(cp, [_sample(99, location="Outlet")])
    tx = cp.on_start_transaction(1, "A", 99000).transaction_id
    inlet = {**_sample(3, location="Inlet"), **extra}
    samples = [inlet, *_phases(34, location="Outlet")]
    _report(cp, samples[::-1] if reverse else samples, tx=tx)
    assert (register.value, register.unit, session.value) == (102, "kWh", 3)
    _report(cp, [inlet], tx=tx)
    _report(cp, [_sample(103, location="Outlet")], tx=tx)
    assert (register.value, session.value) == (103, 4)
    assert register.extra_attr["location"] == "Outlet"
    await hass.async_block_till_done()


async def test_unattributed_outlet_reading_does_not_fix_the_meter(hass):
    """Session energy of an older transaction says nothing about the total."""
    cp, register = await _charger(hass, total=None)
    old = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(1, "A", 103000)
    _report(cp, [_sample(3, location="Outlet")], tx=old)
    _report(cp, [_sample(104, location="Inlet")])
    assert register.value == 104
    await hass.async_block_till_done()


async def test_clock_aligned_outlet_total_during_a_session(hass):
    """A clock-aligned total needs no transaction id to select the outlet."""
    cp, register = await _charger(hass, total=None)
    cp.on_start_transaction(1, "A", 100000)
    values = []
    for location, total in [("Inlet", 120), ("Outlet", 105)] * 2:
        _report(cp, [_sample(total, location=location, context="Sample.Clock")])
        values.append(register.value)
    assert values == [120, 105, 105, 105]
    await hass.async_block_till_done()


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("repeats", [1, 2])
async def test_session_energy_after_a_stop_does_not_fix_the_meter(hass, known, repeats):
    """The inlet total recovers from late outlet readings of session energy."""
    cp, register = await _charger(hass, total=None)
    if known:
        _report(cp, [_sample(120, location="Inlet")])
    # Some chargers start every transaction at zero
    tx = cp.on_start_transaction(1, "A", 0 if known else 120000).transaction_id
    cp.on_stop_transaction(123000, "2026-12-19T18:00:00Z", tx)
    for _ in range(repeats):
        _report(cp, [_sample(3, location="Outlet")])
    _report(cp, [_sample(123, location="Inlet")])
    assert register.value == 123
    await hass.async_block_till_done()


@pytest.mark.parametrize("source", ["sensor", "session"])
async def test_total_from_before_a_restart_is_a_reference(hass, monkeypatch, source):
    """A late outlet reading is compared with what was known before a restart."""
    cp, register = await _charger(hass, total=None)
    if source == "sensor":
        monkeypatch.setattr(cp, "_restored_register_kwh", lambda _: 120.0)
        tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    else:
        tx = 7
        cp._active_tx[1] = tx
        cp._persisted_meter_start[1] = (tx, 120.0)
        cp._restore_meter_start(1, tx)
    cp.on_stop_transaction(123000, "2026-12-19T18:00:00Z", tx)
    _report(cp, [_sample(55, location="Outlet")])
    _report(cp, [_sample(123, location="Inlet")])
    assert register.value == 123
    await hass.async_block_till_done()


@pytest.mark.parametrize("first", [("Inlet", 3), ("Outlet", 0)])
async def test_first_reading_after_a_restart_keeps_the_reference(
    hass, monkeypatch, first
):
    """The state from before a restart counts after it has been overwritten."""
    cp, register = await _charger(hass, total=None)
    state = [120.0]
    monkeypatch.setattr(cp, "_restored_register_kwh", lambda _: state[0])
    for location, total in [first, ("Outlet", 3), ("Inlet", 123)]:
        _report(cp, [_sample(total, location=location)])
        assert register.value == total
        state[0] = register.value
    await hass.async_block_till_done()


@pytest.mark.parametrize(("outlet", "followed"), [(60, True), (59, False)])
async def test_half_of_the_highest_total_selects_the_outlet(hass, outlet, followed):
    """The limit is the highest total, not the latest one."""
    cp, register = await _charger(hass, total=None)
    for total, location in [(120, "Inlet"), (50, "Inlet"), (outlet, "Outlet")]:
        _report(cp, [_sample(total, location=location)])
    _report(cp, [_sample(121, location="Inlet")])
    assert register.value == (outlet if followed else 121)
    await hass.async_block_till_done()


@pytest.mark.parametrize("bad", [{"unit": "W"}, {"value": "1e306"}])
async def test_ignored_phase_does_not_let_a_bad_total_through(hass, bad):
    """A total beside phases is checked also when the phases are ignored."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, location="Outlet")])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    samples = [
        {**_sample(1, location="Outlet"), **bad},
        _sample(35, "L2", location="Inlet"),
    ]
    _report(cp, samples, tx=tx)
    assert (register.value, register.unit) == (100, "kWh")
    await hass.async_block_till_done()


async def test_ignored_phase_does_not_hold_back_the_outlet(hass):
    """Phases of the other meter say nothing about the outlet's phases."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(100, "L1", location="Outlet")])
    _report(
        cp,
        [_sample(101, "L1", location="Outlet"), _sample(35, "L2", location="Inlet")],
    )
    assert register.value == 101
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
