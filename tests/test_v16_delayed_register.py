"""Transaction-bound registers delivered out of order (#2143)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from websockets.protocol import State

from custom_components.ocpp.enums import HAChargerSession as Session
from custom_components.ocpp.ocppv16 import ChargePoint

from .test_v16_transaction_identity import _mk_cp, _settle


def _reading(second, kwh, **fields):
    return {
        "timestamp": f"2026-12-19T17:04:{second:02d}Z",
        "sampled_value": [{"value": str(kwh), "unit": "kWh", **fields}],
    }


@pytest.mark.parametrize("restored", [False, True])
@pytest.mark.parametrize("batched", [False, True])
async def test_late_periodic_register(hass, monkeypatch, restored, batched):
    """A queued register below meterStart must not switch the meter mode."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    if restored:
        tx = 71
        saved = {Session.transaction_id: tx, Session.meter_start: 2437.54}
        monkeypatch.setattr(
            cp, "get_ha_metric", lambda metric, connector_id: saved.get(metric)
        )
    else:
        tx = cp.on_start_transaction(1, "tag", 2437540).transaction_id
    first = _reading(
        13,
        2437.55,
        context="Sample.Periodic",
        measurand="Energy.Active.Import.Register",
    )
    delayed = _reading(2, 2437.52)
    delayed["sampled_value"].append(
        {"measurand": "Voltage", "unit": "V", "value": "231"}
    )
    for batch in [[first, delayed]] if batched else [[first], [delayed]]:
        cp.on_meter_values(1, batch, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.01)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == pytest.approx(
        2437.55
    )
    assert cp._metrics[(1, "Voltage")].value == 231
    cp.on_meter_values(1, [_reading(20, 2437.56)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.02)


@pytest.mark.parametrize("start", [0, 2437540])
async def test_real_session_meter(hass, start):
    """Do not wait for multiple samples before detecting direct session energy."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", start).transaction_id
    cp.on_meter_values(1, [_reading(1, 0.5)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.5)


async def test_register_clock_and_session_scope(hass):
    """A backward clock, another connector and a new session can all advance."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    other = cp.on_start_transaction(2, "b", 50000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101000, unit="Wh")], transaction_id=tx)
    cp.on_meter_values(2, [_reading(1, 52)], transaction_id=other)
    assert cp._metrics[(2, Session.session_energy)].value == 2
    cp.on_meter_values(1, [_reading(3, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    cp.on_meter_values(1, [_reading(3, 102.5)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2.5
    cp.on_stop_transaction(102500, "2026-12-19T17:04:04Z", tx)
    new = cp.on_start_transaction(1, "c", 10000).transaction_id
    cp.on_meter_values(1, [_reading(1, 13)], transaction_id=new)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("stamp", [None, "bad", "2026-12-19T17:04:13"])
async def test_no_order_without_offset(hass, stamp):
    """Do not infer order from an invalid or timezone-naive timestamp."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    early = _reading(13, 105)
    early["timestamp"] = stamp
    cp.on_meter_values(1, [early, _reading(2, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_ignore_unrelated_timestamps(hass):
    """Neither a later voltage nor another transaction establishes order."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(30, 200)], transaction_id=tx + 1)
    voltage = _reading(29, 231, measurand="Voltage", unit="V")
    cp.on_meter_values(1, [voltage, _reading(20, 101)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1


@pytest.mark.parametrize("value", ["", "not-a-number", "-1", "nan", "inf"])
def test_invalid_register_cannot_establish_order(value):
    """Only numeric, finite registers can set the time of the last total."""

    assert ChargePoint._periodic_total({"value": value}) is None


async def test_defaults_offsets_and_final_reading(hass):
    """Compare instants across offsets, preserve explicit closing registers."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    first = _reading(13, 101000)
    first["sampled_value"][0].pop("unit")
    earlier = _reading(14, 99)
    earlier["timestamp"] = "2026-12-19T18:04:02+01:00"
    cp.on_meter_values(1, [first, earlier], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1
    end = _reading(2, 100.5, context="Transaction.End")
    cp.on_meter_values(1, [end], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.5


@pytest.mark.parametrize("extra", [{"phase": "L1"}, {"context": "Sample.Clock"}])
@pytest.mark.parametrize("layout", ["together", "split", "reversed"])
async def test_delayed_total_cannot_promote_another_register(hass, extra, layout):
    """Removing a stale total must not make a secondary reading the total."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    delayed = _reading(2, 99)
    secondary = _reading(2, 34, **extra)
    if layout == "together":
        delayed["sampled_value"].extend(secondary["sampled_value"])
        reports = [delayed]
    else:
        reports = [delayed, secondary] if layout == "split" else [secondary, delayed]
    cp.on_meter_values(
        1, [_reading(13, 101), *reports, _reading(15, 102)], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_equal_queued_value_does_not_move_time_back(hass):
    """An old duplicate must not open the window for a second queued value."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(
        1, [_reading(13, 101), _reading(2, 101), _reading(5, 99)], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 1
    cp.on_meter_values(1, [_reading(13, 100.5)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.5


@pytest.mark.parametrize(
    "fields", [{"phase": "L1"}, {"unit": "W"}, {"context": "Sample.Clock"}]
)
def test_non_periodic_totals_do_not_establish_order(fields):
    """Only periodic unphased import energy is comparable."""
    assert ChargePoint._periodic_total({"value": "500", **fields}) is None


@pytest.mark.parametrize("scenario", ["rollback", "units", "closing"])
async def test_order_survives_mixed_reports(hass, scenario):
    """Keep the original time boundary when the clock or unit changes."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101.0011)], transaction_id=tx)
    if scenario == "rollback":
        cp.on_meter_values(1, [_reading(3, 102)], transaction_id=tx)
    if scenario == "units":
        cp.on_meter_values(1, [_reading(3, 101001.1, unit="Wh")], transaction_id=tx)
    reports = [_reading(40, 99)]
    if scenario == "closing":
        reports.append(
            _reading(56, 230, measurand="Voltage", unit="V", context="Transaction.End")
        )
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(
        2 if scenario == "rollback" else 1.001
    )
    if scenario == "closing":
        assert cp._metrics[(1, "Voltage")].value == 230


@pytest.mark.parametrize("with_voltage", [False, True])
async def test_delayed_register_is_not_activity(hass, with_voltage):
    """A discarded report cannot resolve a connector with an uncertain stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp._metrics[(1, Session.session_time)].value = 7
    delayed = _reading(40, 99)
    if with_voltage:
        delayed["sampled_value"].append(
            {"measurand": "Voltage", "value": "231", "unit": "V"}
        )
    cp.on_meter_values(1, [delayed], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_time)].value == 7
    if with_voltage:
        assert cp._metrics[(1, "Voltage")].value == 231


async def test_older_group_with_a_higher_total(hass):
    """Use the highest periodic total even with other readings in the bucket."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    mixed = _reading(3, 99)
    mixed["sampled_value"].extend(_reading(3, 102)["sampled_value"])
    cp.on_meter_values(1, [_reading(55, 101), mixed], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_requested_boot_keeps_register_order(hass):
    """A requested boot report is not evidence that the charger's clock reset."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    voltage = _reading(1, 230, measurand="Voltage", unit="V")
    cp.on_meter_values(1, [voltage], transaction_id=tx)
    assert 1 not in cp._last_register
    cp.on_meter_values(1, [_reading(13, 101)], transaction_id=tx)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    assert await cp.trigger_boot_notification()
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    cp.on_meter_values(1, [_reading(2, 99), _reading(20, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2

    cp.notify_ha.assert_not_awaited()

    # A later spontaneous boot resets the register and the charger clock.
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    cp.on_meter_values(1, [_reading(2, 100.5)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.5
    cp.notify_ha.assert_awaited_once()


@pytest.mark.parametrize("layout", ["split", "together", "reversed"])
async def test_independent_meter_locations(hass, layout):
    """An inlet reading cannot hide a valid outlet total or change its clock."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(1, [_reading(13, 101, location="Outlet")], transaction_id=tx)
    inlet = _reading(55, 250, location="Inlet")
    inlet["sampled_value"].append({"measurand": "Voltage", "unit": "V", "value": "230"})
    if layout == "split":
        cp.on_meter_values(1, [inlet], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 1
        cp.on_meter_values(1, [_reading(20, 102)], transaction_id=tx)
    else:
        inlet["sampled_value"].extend(_reading(55, 102)["sampled_value"])
        if layout == "reversed":
            inlet["sampled_value"].reverse()
        cp.on_meter_values(1, [inlet], transaction_id=tx)
    cp.on_meter_values(1, [_reading(2, 99, location="Outlet")], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    assert cp._metrics[(1, "Voltage")].value == 230


async def test_inlet_only_register(hass):
    """An inlet-only charger still has a comparable periodic register."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    reports = [
        _reading(t, v, location="Inlet") for t, v in [(13, 101), (2, 99), (20, 102)]
    ]
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("inlet", [50, 250])
@pytest.mark.parametrize("batched", [True, False])
async def test_switch_from_inlet_to_default_outlet(hass, inlet, batched):
    """The first outlet total starts a new timeline even if the inlet was newer."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    first = _reading(55, inlet, location="Inlet")
    outlet = _reading(20, 102)
    for batch in [[first, outlet]] if batched else [[first], [outlet]]:
        cp.on_meter_values(1, batch, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    assert (
        cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr["location"]
        == "Outlet"
    )


@pytest.mark.parametrize("scenario", ["split", "invalid", "signed", "new_voltage"])
async def test_register_activity(hass, scenario):
    """Only live telemetry can confirm an indeterminate session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(13, 101)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    voltage = _reading(2, 231, measurand="Voltage", unit="V")
    reports = {
        "split": [_reading(2, 99), voltage],
        "invalid": [_reading(2, "not-a-number")],
        "signed": [_reading(2, "opaque", format="SignedData")],
        "new_voltage": [_reading(55, 250, location="Inlet")],
    }[scenario]
    if scenario == "new_voltage":
        reports[0]["sampled_value"].extend(voltage["sampled_value"])
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert (1 in cp._tx_indeterminate) == (scenario != "new_voltage")
    assert cp._metrics[(1, Session.session_energy)].value == 1
    if scenario in ("split", "new_voltage"):
        assert cp._metrics[(1, "Voltage")].value == 231


@pytest.mark.parametrize("stamp", [None, "bad", "2026-12-19T17:04:55"])
async def test_unordered_inlet(hass, stamp):
    """Missing clock data cannot change a register's location."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    other = _reading(55, 250, location="Inlet")
    other["timestamp"] = stamp
    cp.on_meter_values(1, [_reading(13, 101), other], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_submicrosecond_order(hass):
    """Retain the fractional seconds that Python datetime truncates."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    for digits, value in [("12345690", 101), ("1234561", 99), ("1234569", 100.5)]:
        report = _reading(13, value)
        report["timestamp"] = f"2026-12-19T17:04:13.{digits}Z"
        cp.on_meter_values(1, [report], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 0.5


async def test_location_survives_unknown_time(hass):
    """The outlet remains the preferred location even without a clock."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    first = _reading(1, 101)
    first.pop("timestamp")
    cp.on_meter_values(
        1, [first, _reading(55, 250, location="Inlet")], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 1
    cp.on_meter_values(
        1, [_reading(20, 102), first, _reading(2, 99)], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("kind", ["duplicate", "lowercase", "advance"])
async def test_register_activity_boundary(hass, kind):
    """Neither exact retries nor older timestamps prove new activity."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    first = _reading(13, 101)
    first["timestamp"] = "2026-12-19t17:04:13.1234569Z"
    cp.on_meter_values(1, [first], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    report = _reading(3, "101.0000000000005") if kind == "advance" else first.copy()
    if kind == "lowercase":
        report = _reading(13, 99)
        report["timestamp"] = "2026-12-19T17:04:13.1234561Z"
    cp.on_meter_values(1, [report], transaction_id=tx)
    assert (1 in cp._tx_indeterminate) == (kind != "advance")
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(1)


@pytest.mark.parametrize("clock", ["rollback", "missing"])
async def test_replay_at_previous_boundary(hass, clock):
    """A later advance must not make the previous boundary a new reading."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    original = _reading(55, 101)
    advance = _reading(3, 102)
    if clock == "missing":
        advance.pop("timestamp")
    cp.on_meter_values(1, [original, advance], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [original], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 2


def test_exact_wh_conversion():
    """Reject malformed separators and preserve significant decimal digits."""
    assert ChargePoint._periodic_total({"value": "1__01"}) is None
    kwh = ChargePoint._periodic_total(
        {"value": "101.00000000000000000000000001", "unit": "kWh"}
    )
    assert kwh > 101
    assert kwh == ChargePoint._periodic_total(
        {"value": "101000.00000000000000000000001"}
    )


@pytest.mark.parametrize("stamp", [None, "bad", "2026-12-19T17:04:58"])
async def test_untimed_advance_preserves_register_boundary(hass, stamp):
    """An older dated report must not undo an advance without a usable clock."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    advance = _reading(58, 103)
    if stamp is None:
        advance.pop("timestamp")
    else:
        advance["timestamp"] = stamp
    cp.on_meter_values(1, [_reading(55, 101), advance], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [_reading(40, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(41, 104)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("layout", ["together", "before", "after", "separate"])
async def test_duplicate_register_with_voltage(hass, layout):
    """Telemetry at the replay boundary cannot confirm a running session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    repeat = _reading(55, 101)
    voltage = _reading(55, 231, measurand="Voltage", unit="V")
    if layout == "together":
        repeat["sampled_value"].extend(voltage["sampled_value"])
        batches = [[repeat]]
    elif layout == "separate":
        batches = [[repeat], [voltage]]
    else:
        batches = [[voltage, repeat] if layout == "before" else [repeat, voltage]]
    for batch in batches:
        cp.on_meter_values(1, batch, transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert 1 in cp._tx_indeterminate
    voltage["timestamp"] = "2026-12-19T17:04:56Z"
    cp.on_meter_values(1, [voltage], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate


async def test_inlet_confirms_activity_without_replacing_outlet(hass):
    """Release the stop hold only on newer, valid Inlet evidence."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 100000)
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:55Z", 4242)
    for second, value in [(54, 209), (55, 209), (56, "bad")]:
        cp.on_meter_values(
            1, [_reading(second, value, location="Inlet")], transaction_id=tx
        )
        assert cp._stop_owner(tx, allow_legacy=False) is None
    inlet = _reading(57, 210, location="Inlet")
    cp.on_meter_values(1, [inlet], transaction_id=tx)
    assert cp._stop_owner(tx, allow_legacy=False) == 1
    assert cp._metrics[(1, Session.session_energy)].value == 1
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [inlet], transaction_id=tx)
    assert 1 in cp._tx_indeterminate


async def test_closing_energy_survives_other_location_change(hass):
    """Keep the original reporting mode for closing data after a stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    other = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 1)], transaction_id=tx)
    cp.on_stop_transaction(101000, "2026-12-19T17:04:02Z", tx)
    cp.on_meter_values(
        2, [_reading(3, 101, location="Inlet"), _reading(4, 102)], transaction_id=other
    )
    cp.on_meter_values(
        1, [_reading(5, 105, context="Transaction.End")], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 105
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value != 105
    cp.on_meter_values(2, [_reading(6, 103)], transaction_id=other)
    assert cp._metrics[(2, Session.session_energy)].value == 3


@pytest.mark.parametrize("reconnect", [True, False])
async def test_custom_boot_request_is_connection_scoped(hass, reconnect):
    """Forget a pending boot request on reconnect, but keep the meter boundary."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    assert await cp.trigger_custom_message("BootNotification")
    if reconnect:

        async def no_ws(tasks):
            for task in tasks:
                task.close()

        cp.run = no_ws
        await cp.reconnect(SimpleNamespace(state=State.CLOSED, close=AsyncMock()))
        assert 1 in cp._last_register
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    if reconnect:
        cp.on_meter_values(1, [_reading(3, 100.5)], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 0.5
    else:
        cp.on_meter_values(1, [_reading(2, 99), _reading(56, 102)], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_superseded_boot_reply(hass):
    """Ignore a delayed trigger reply from a different transport."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)

    async def replace_connection(request):
        cp._connection = SimpleNamespace(state=State.CLOSED)
        return SimpleNamespace(status="Accepted")

    cp.call = replace_connection
    assert not await cp.trigger_boot_notification()
    assert not cp.triggered_boot_notification


@pytest.mark.parametrize("stamp", [None, "2026-12-19T17:04:55", "2026-12-19T17:04:56Z"])
async def test_queued_decrease_after_clock_rollback(hass, stamp):
    """Reject lower totals after a clock rollback until the register catches up."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101), _reading(3, 103)], transaction_id=tx)
    queued = _reading(56, 102)
    queued["timestamp"] = stamp
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [queued], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 3
    cp.on_meter_values(1, [_reading(57, 104)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("phases", [["L1"], ["L1", "L2"]])
async def test_phase_attributes_preserve_total(hass, phases):
    """Keep same-time phase attributes without promoting them to a total."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    group = _reading(55, 34000, phase="L1", unit="Wh")
    if "L2" in phases:
        group["sampled_value"].extend(_reading(55, 35, phase="L2")["sampled_value"])
    cp.on_meter_values(1, [group], transaction_id=tx)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    for i, phase in enumerate(phases):
        assert metric.extra_attr[phase] == 34 + i
    assert metric.value == 101
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(56, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("first_inlet", [True, False])
@pytest.mark.parametrize("telemetry", ["none", "same", "separate"])
async def test_inlet_replay_cannot_release_stop(hass, first_inlet, telemetry):
    """Retain the Inlet time across a change of meter and grouped telemetry."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 100000)
    inlet = _reading(57, 210, location="Inlet")
    outlet = _reading(55, 101)
    voltage = _reading(57, 231, measurand="Voltage", unit="V")
    if telemetry == "same":
        inlet["sampled_value"].extend(voltage["sampled_value"])
    batch = [inlet, outlet] if first_inlet else [outlet, inlet]
    cp.on_meter_values(1, batch, transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:58Z", 4242)
    cp.on_meter_values(1, [inlet], transaction_id=tx)
    if telemetry == "separate":
        cp.on_meter_values(1, [voltage], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 1
    if telemetry != "none":
        assert cp._metrics[(1, "Voltage")].value == 231
    cp.on_meter_values(1, [_reading(59, 211, location="Inlet")], transaction_id=tx)
    assert cp._stop_owner(tx, allow_legacy=False) == 1


@pytest.mark.parametrize("phase_first", [True, False])
@pytest.mark.parametrize("batched", [True, False])
async def test_split_phase_and_total(hass, phase_first, batched):
    """Do not treat one phase of a known total as direct session energy."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 101)], transaction_id=tx)
    reports = [_reading(2, 34, phase="L1"), _reading(2, 102)]
    if not phase_first:
        reports.reverse()
    for batch in [reports] if batched else [[item] for item in reports]:
        cp.on_meter_values(1, batch, transaction_id=tx)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 102
    assert metric.extra_attr["L1"] == 34
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("layout", ["same", "before", "after"])
async def test_queued_voltage_after_clock_rollback(hass, layout):
    """Keep the hold when telemetry from a rejected group arrives separately."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 100000)
    cp.on_meter_values(1, [_reading(55, 101), _reading(3, 103)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:55Z", 4242)
    queued = _reading(56, 102)
    voltage = _reading(56, 231, measurand="Voltage", unit="V")
    if layout == "same":
        queued["sampled_value"].extend(voltage["sampled_value"])
        reports = [queued]
    else:
        reports = [voltage, queued] if layout == "before" else [queued, voltage]
    for report in reports:
        cp.on_meter_values(1, [report], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, "Voltage")].value == 231
    assert cp._metrics[(1, Session.session_energy)].value == 3
    cp.on_meter_values(1, [_reading(57, 104)], transaction_id=tx)
    assert cp._stop_owner(tx, allow_legacy=False) == 1


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
async def test_single_phase_register_after_unphased_total(hass, phase):
    """Allow an isolated single-phase lifetime register to advance (#2213)."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 15203).transaction_id
    cp.on_meter_values(1, [_reading(1, 15.300)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(
        1, [_reading(2, 15845, phase=phase, unit="Wh")], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.642)
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("second", [57, 58])
async def test_telemetry_after_clock_recovery(hass, second):
    """Do not let the rejected report at 58 suppress fresh telemetry at 57."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(
        1,
        [_reading(55, 101), _reading(3, 103), _reading(58, 102), _reading(56, 104)],
        transaction_id=tx,
    )
    cp._tx_indeterminate.add(1)
    voltage = _reading(second, 231, measurand="Voltage", unit="V")
    cp.on_meter_values(1, [voltage], transaction_id=tx)
    assert (1 in cp._tx_indeterminate) == (second == 58)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("batched", [True, False])
async def test_separate_multiphase_samples_cannot_replace_zero_total(hass, batched):
    """Keep separately reported phases as attributes on a multi-phase meter."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    initial = _reading(1, 0)
    initial["sampled_value"].extend(_reading(1, 0, phase="L2")["sampled_value"])
    cp.on_meter_values(1, [initial], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    reports = [_reading(2, 1, phase="L1"), _reading(2, 2, phase="L2")]
    for batch in [reports] if batched else [[item] for item in reports]:
        cp.on_meter_values(1, batch, transaction_id=tx)
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.extra_attr["L1"] == 1
    assert metric.extra_attr["L2"] == 2
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 0
    cp.on_meter_values(1, [_reading(2, 3)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("old_session", [False, True])
async def test_single_phase_outlet_ignores_other_phase_sources(hass, old_session):
    """Distinguish current Outlet phase evidence from Inlet and previous sessions."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    if old_session:
        previous = cp.on_start_transaction(1, "old", 100000).transaction_id
        total = _reading(1, 101)
        total["sampled_value"].extend(_reading(1, 34, phase="L2")["sampled_value"])
        cp.on_meter_values(1, [total], transaction_id=previous)
        cp.on_stop_transaction(101000, "2026-12-19T17:04:02Z", previous)
    tx = cp.on_start_transaction(1, "A", 15203).transaction_id
    cp.on_meter_values(1, [_reading(3, 15.300)], transaction_id=tx)
    reports = [_reading(5, 15.845, phase="L1")]
    if not old_session:
        reports.insert(0, _reading(4, 6, phase="L2", location="Inlet"))
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.642)


@pytest.mark.parametrize("count", [32, 33])
async def test_rejected_timestamp_bound(hass, count):
    """Do not let a replay confirm activity when the history reaches its bound."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    reports = [_reading(13, 101), _reading(3, 103)]
    reports.extend(_reading(i, 102) for i in range(15, 15 + count))
    reports.append(_reading(14, 104))
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert len(cp._last_register[1].rejected) <= 32
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(
        1, [_reading(15, 231, measurand="Voltage", unit="V")], transaction_id=tx
    )
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(
        1, [_reading(48, 231, measurand="Voltage", unit="V")], transaction_id=tx
    )
    assert 1 not in cp._tx_indeterminate


async def test_second_phase_before_first_total(hass):
    """Remember a separate L2 report even before we have a register total."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    cp.on_meter_values(1, [_reading(1, 0, phase="L2")], transaction_id=tx)
    cp.on_meter_values(1, [_reading(2, 0)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [_reading(3, 1, phase="L1")], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 0
    assert cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr["L1"] == 1


async def test_rejection_overflow_preserves_newer_inlet_boundary(hass):
    """Evicting a rejected time must never make an Inlet replay fresh."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    inlet = _reading(50, 210, location="Inlet")
    reports = [_reading(13, 101), _reading(3, 103)]
    reports.extend(_reading(i, 102) for i in range(15, 47))
    reports.extend([inlet, _reading(51, 102), _reading(14, 104)])
    cp.on_meter_values(1, reports, transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [inlet], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 4
    cp.on_meter_values(1, [_reading(52, 211, location="Inlet")], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate


async def test_newer_persisted_transaction_discards_old_phase_history(
    hass, monkeypatch
):
    """The restored HA transaction cannot classify the later stored meter."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    saved = {Session.transaction_id: 71, Session.meter_start: 100}
    monkeypatch.setattr(
        cp, "get_ha_metric", lambda metric, connector_id: saved.get(metric)
    )
    cp._persisted_tx[1] = (72, 1797699600.0)
    cp._persisted_meter_start[1] = (72, 15.203)
    cp.on_meter_values(
        1, [_reading(50, 101), _reading(51, 34, phase="L2")], transaction_id=71
    )
    cp.on_meter_values(1, [_reading(1, 15.300)], transaction_id=72)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.097)
    cp.on_meter_values(1, [_reading(2, 15.845, phase="L1")], transaction_id=72)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.642)
