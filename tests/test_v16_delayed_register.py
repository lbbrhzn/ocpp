"""Transaction-bound registers delivered out of order (#2143)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError
from ocpp.messages import CallResult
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
@pytest.mark.parametrize("mixed", [False, True])
async def test_inlet_replay_cannot_release_stop(hass, first_inlet, telemetry, mixed):
    """Retain the Inlet time across a change of meter and grouped telemetry."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 100000)
    inlet = _reading(57, 210, location="Inlet")
    outlet = _reading(55, 0.2 if mixed else 101)
    if mixed:
        outlet["sampled_value"].extend(
            _reading(55, 102, location="Inlet")["sampled_value"]
        )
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
    assert cp._metrics[(1, Session.session_energy)].value == (0.2 if mixed else 1)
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


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
@pytest.mark.parametrize("second,total", [(3, 16), (57, 15.845)])
async def test_established_single_phase_activity(hass, phase, second, total):
    """Use total semantics after identifying a single-phase lifetime register."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 15203).transaction_id
    cp.on_meter_values(
        1, [_reading(55, 15.3), _reading(56, 15.845, phase=phase)], transaction_id=tx
    )
    cp._tx_indeterminate.add(1)
    report = _reading(second, total, phase=phase)
    cp.on_meter_values(1, [report], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(
        total - 15.203
    )
    assert cp._metrics[(1, "Energy.Active.Import.Register")].extra_attr[phase] == total
    assert 1 not in cp._tx_indeterminate
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [report], transaction_id=tx)
    assert 1 in cp._tx_indeterminate


@pytest.mark.parametrize("value", [113, 115, 116])
async def test_rejected_total_after_recovery(hass, value):
    """Only a genuine increase may reuse a rejected timestamp."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(
        1,
        [_reading(10, 112), _reading(3, 114), _reading(20, 113), _reading(15, 115)],
        transaction_id=tx,
    )
    cp._tx_indeterminate.add(1)
    replay = _reading(20, value)
    replay["sampled_value"].append(
        {"value": "234", "unit": "V", "measurand": "Voltage"}
    )
    cp.on_meter_values(1, [replay], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == max(115, value) - 100
    assert (1 in cp._tx_indeterminate) == (value <= 115)
    assert cp._metrics[(1, "Voltage")].value == 234
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [_reading(20, 113)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == max(115, value) - 100
    assert 1 in cp._tx_indeterminate


async def test_closing_reports_learn_mode_after_stop(hass):
    """Detect session reporting on the first closing sample and reuse it."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    other = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_stop_transaction(1000, "2026-12-19T17:04:02Z", tx)
    for second, value in [(3, 0.5), (4, 1.2)]:
        cp.on_meter_values(
            1, [_reading(second, value, context="Transaction.End")], transaction_id=tx
        )
        assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(value)
        cp.on_meter_values(2, [_reading(second, 100 + second)], transaction_id=other)
        assert cp._metrics[(2, Session.session_energy)].value == second


@pytest.mark.parametrize("reply", ["Accepted", "Rejected", "timeout", "second_boot"])
async def test_boot_before_trigger_reply(hass, reply):
    """Model the receive loop delivering a boot before the caller resumes."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    def boot():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")

    async def deliver(message):
        _, key, action, payload = json.loads(message)
        assert (
            action == "TriggerMessage"
            and payload["requestedMessage"] == "BootNotification"
        )
        if reply != "timeout":
            status = "Accepted" if reply == "second_boot" else reply
            cp._response_queue.put_nowait(CallResult(key, {"status": status}))
        boot()
        if reply == "timeout":
            raise TimeoutError
        if reply == "second_boot":
            boot()

    cp._connection.send = deliver
    if reply == "timeout":
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    assert not cp.triggered_boot_notification
    assert (1 in cp._last_register) == (reply == "Accepted")
    assert cp.notify_ha.await_count == int(reply != "Accepted")
    if reply == "Accepted":
        cp.on_meter_values(1, [_reading(2, 99)], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 1
        boot()
        assert 1 not in cp._last_register


async def test_boot_trigger_only_covers_one_report(hass):
    """Do not issue overlapping requests for indistinguishable boot reports."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    assert await cp.trigger_boot_notification()
    assert await cp.trigger_custom_message("BootNotification")
    cp.call.assert_awaited_once()
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    cp.notify_ha.assert_awaited_once()
    assert await cp.trigger_boot_notification()
    assert cp.call.await_count == 2


@pytest.mark.parametrize("reconnect", [False, True])
async def test_boot_while_waiting_for_call_lock(hass, reconnect):
    """A boot while the request is still queued is spontaneous."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    waiting = asyncio.Event()

    class Queue(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    async def send(message):
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Accepted"})
        )

    cp._connection.send = AsyncMock(side_effect=send)
    cp._call_lock = Queue()
    async with asyncio.timeout(4):
        async with cp._call_lock:
            task = asyncio.create_task(cp.trigger_boot_notification())
            await waiting.wait()
            if reconnect:
                cp._connection = SimpleNamespace(
                    state=State.OPEN, send=AsyncMock(side_effect=send)
                )
            else:
                cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if reconnect:
            with pytest.raises(HomeAssistantError, match="connection changed"):
                await task
            cp._connection.send.assert_not_awaited()
        else:
            assert await task
            assert 1 not in cp._last_register
            assert cp.triggered_boot_notification
    assert not cp._send_checks


@pytest.mark.parametrize("retry", [False, True])
async def test_missing_boot_report_expires(hass, retry):
    """An accepted trigger cannot mask another boot or suppress retries forever."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    assert await cp.trigger_boot_notification()
    cp._boot_report_deadline = cp.hass.loop.time() - 1
    if retry:
        assert await cp.trigger_boot_notification()
        assert cp.call.await_count == 2
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    assert cp.notify_ha.await_count == int(not retry)


@pytest.mark.parametrize("count", [32, 33, 40])
async def test_rejected_total_survives_history_overflow(hass, count):
    """Retain a lower bound for discarded register timestamps."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    reports = [_reading(13, 101), _reading(3, 103)]
    reports.extend(_reading(i, 102) for i in range(15, 15 + count))
    reports.append(_reading(14, 104))
    cp.on_meter_values(1, reports, transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp.on_meter_values(1, [_reading(15, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(15, 105)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize(
    "reply", ["Accepted", "Rejected", "timeout", "new_session", "newer"]
)
async def test_reading_during_uncertain_boot(hass, reply):
    """A rejected trigger must not lose readings from the new charger clock."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(
            1, [_reading(2, 100.25), _reading(3, 100.5)], transaction_id=tx
        )
        if reply == "new_session":
            new_tx = cp.on_start_transaction(1, "B", 200000).transaction_id
            cp.on_meter_values(1, [_reading(5, 203)], transaction_id=new_tx)
        if reply == "newer":
            cp.on_meter_values(1, [_reading(4, 102)], transaction_id=tx)
        if reply == "timeout":
            raise TimeoutError
        status = "Accepted" if reply == "Accepted" else "Rejected"
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": status})
        )

    cp._connection.send = send
    if reply == "timeout":
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    expected = {"Accepted": 1, "new_session": 3, "newer": 2}.get(reply, 0.5)
    assert cp._metrics[(1, Session.session_energy)].value == expected
    assert (
        cp._last_register[1].highest
        == (200 if reply == "new_session" else 100) + expected
    )


@pytest.mark.parametrize("totals,expected", [([0.5, 1.2], 1.2), ([2], 1)])
async def test_rejected_boot_preserves_mode_and_activity(hass, totals, expected):
    """Use the first low reading and keep activity even if energy stays flat."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp.on_meter_values(1, [_reading(55, 2)], transaction_id=tx)
    cp._tx_indeterminate.add(1)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for t, total in enumerate(totals, 2):
            cp.on_meter_values(1, [_reading(t, total)], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("kind", ["closing", "L1", "L1-N", "total", "phases"])
async def test_boot_settles_after_sensor_refresh(hass, kind):
    """Apply the new clock after HA has refreshed, without overwriting a stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    published = []

    async def publish(cpid):
        published.append(cp._metrics[(1, Session.session_energy)].value)

    cp.update = publish

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        fields = {"phase": kind} if kind.startswith("L1") else {}
        group = _reading(2, 100.5, **fields)
        if kind == "phases":
            for phase, value in [("L1", 34), ("L2", 35)]:
                group["sampled_value"].extend(
                    _reading(2, value, phase=phase)["sampled_value"]
                )
        cp.on_meter_values(1, [group], transaction_id=tx)
        if kind == "closing":
            cp.on_meter_values(
                1, [_reading(3, 103, context="Transaction.End")], transaction_id=tx
            )
        await hass.async_block_till_done()
        assert published
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    expected = 3 if kind == "closing" else 0.5
    assert cp._metrics[(1, Session.session_energy)].value == expected
    assert published[-1] == expected
    if kind == "phases":
        metric = cp._metrics[(1, "Energy.Active.Import.Register")]
        assert metric.value == 100.5
        assert metric.extra_attr["L1"] == 34
        assert metric.extra_attr["L2"] == 35


@pytest.mark.parametrize("kind", ["L1", "L1-N", "voltage"])
@pytest.mark.parametrize("timeout", [True, False])
async def test_boot_activity_without_unphased_total(hass, kind, timeout):
    """A fresh clock can start with one phase or just voltage."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp._tx_indeterminate.add(1)
    cp._tx_started_at[1] -= 120

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if kind == "voltage":
            data = [_reading(2, 234, measurand="Voltage", unit="V")]
        else:
            data = [_reading(3, 100.5, phase=kind), _reading(2, 100.75, phase=kind)]
        cp.on_meter_values(1, data, transaction_id=tx)
        if timeout:
            raise TimeoutError
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    if timeout:
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    assert 1 not in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_time)].value == 2
    assert cp._metrics[(1, Session.session_energy)].value == (
        1 if kind == "voltage" else 0.75
    )


@pytest.mark.parametrize(
    "kind", ["L2", "signed_phase", "signed_voltage", "later_stop", "fresh_voltage"]
)
async def test_provisional_activity_requires_current_stop_and_valid_data(hass, kind):
    """Invalid samples and evidence older than another stop cannot settle it."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_start_transaction(2, "B", 200000)
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp.on_stop_transaction(101000, "2026-12-19T17:04:56Z", 777)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        fields = (
            {"phase": "L2"}
            if kind in ("L2", "signed_phase")
            else {"measurand": "Voltage", "unit": "V"}
        )
        if kind.startswith("signed"):
            fields["format"] = "SignedData"
        cp.on_meter_values(1, [_reading(2, 234, **fields)], transaction_id=tx)
        if kind in ("later_stop", "fresh_voltage"):
            cp.on_stop_transaction(102000, "2026-12-19T17:04:57Z", 778)
        if kind == "fresh_voltage":
            cp.on_meter_values(1, [_reading(3, 235, **fields)], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    assert (1 in cp._tx_indeterminate) == (kind != "fresh_voltage")
    assert (1 in cp._pending_stops[-1]["candidates"]) == (kind != "fresh_voltage")
    assert 2 in cp._tx_indeterminate


@pytest.mark.parametrize("with_outlet_phase", [True, False])
@pytest.mark.parametrize("boot", [True, False])
async def test_phase_history_follows_selected_meter(hass, with_outlet_phase, boot):
    """Do not combine an Outlet reading with Inlet phase attributes."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    if boot:
        cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    def reports():
        inlet = _reading(2, 110, location="Inlet")
        for phase, value in [("L1", 34), ("L2", 35)]:
            inlet["sampled_value"].extend(
                _reading(2, value, location="Inlet", phase=phase)["sampled_value"]
            )
        cp.on_meter_values(1, [inlet], transaction_id=tx)
        outlet = _reading(3, 100.25)
        if with_outlet_phase:
            outlet["sampled_value"].extend(_reading(3, 30, phase="L1")["sampled_value"])
        cp.on_meter_values(1, [outlet], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        reports()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    if boot:
        cp._connection.send = send
        assert not await cp.trigger_boot_notification()
    else:
        reports()
    metric = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert metric.value == 100.25
    assert "L2" not in metric.extra_attr
    assert metric.extra_attr.get("L1") == (30 if with_outlet_phase else None)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("first_outlet,expected", [(102, 2), (0.25, 102)])
async def test_boot_meter_switch(hass, deferred, first_outlet, expected):
    """A rejected trigger must interpret the outlet like a spontaneous boot."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for reading in (
            _reading(2, 101, location="Inlet"),
            _reading(3, first_outlet, location="Outlet"),
            _reading(4, 102, location="Outlet"),
        ):
            cp.on_meter_values(1, [reading], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp.on_meter_values(1, [_reading(55, 0.5)], transaction_id=tx)
    energy = cp._metrics[(1, Session.session_energy)]
    assert energy.value == 0.5
    if deferred:
        cp._connection.send = send
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    assert energy.value == expected
    cp.on_meter_values(1, [_reading(5, 103)], transaction_id=tx)
    assert energy.value == expected + 1


@pytest.mark.parametrize("peer_change", ["stop", "start"])
async def test_boot_meter_switch_independent_mode(hass, peer_change):
    """A peer starting or stopping must not prevent resetting the outlet baseline."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    if peer_change == "stop":
        peer = cp.on_start_transaction(2, "B", 1000).transaction_id
    cp.on_meter_values(1, [_reading(55, 0.5)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_reading(2, 1.1, location="Inlet")], transaction_id=tx)
        cp.on_meter_values(1, [_reading(3, 1.2)], transaction_id=tx)
        if peer_change == "stop":
            cp.on_stop_transaction(2000, "2026-12-19T17:04:04Z", peer)
        else:
            cp.on_start_transaction(2, "B", 1000)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.2)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    "other,expected",
    [(None, 1.2), ("periodic", 0.2), ("inlet", 0.2), ("rollback", 1.2)],
)
@pytest.mark.parametrize(
    "phase,clock_phase",
    [(None, None), ("L1", None), ("L1-N", None), (None, "L1"), (None, "L1-N")],
)
async def test_boot_clock_evidence(hass, deferred, other, expected, phase, clock_phase):
    """Only a selected clock reading can establish direct session reporting."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp.on_meter_values(1, [_reading(55, 0.5)], transaction_id=tx)

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        clock = _reading(5, 0.98, context="Sample.Clock")
        if clock_phase:
            clock["sampled_value"][0]["phase"] = clock_phase
        if other == "periodic":
            clock["sampled_value"].extend(_reading(5, 1.1)["sampled_value"])
        elif other == "inlet":
            clock["sampled_value"].extend(
                _reading(5, 1.15, location="Inlet", context="Sample.Clock")[
                    "sampled_value"
                ]
            )
        for reading in (
            _reading(2, 1.1, location="Inlet"),
            _reading(3, 1),
            *([_reading(4, 1.05, phase=phase)] if phase else []),
            *([_reading(2, 1.1)] if other == "rollback" else []),
            clock,
            _reading(6, 1.2),
        ):
            cp.on_meter_values(1, [reading], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    if deferred:
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    "order,expected", [("first", 100.2), ("last", 0.98), ("only", 0.98)]
)
@pytest.mark.parametrize("second", [3, 56])
async def test_boot_selected_clock_position(hass, deferred, order, expected, second):
    """Keep clock evidence separate from the periodic ordering watermark."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if order == "last":
            cp.on_meter_values(1, [_reading(2, 100.2)], transaction_id=tx)
        cp.on_meter_values(
            1, [_reading(second, 0.98, context="Sample.Clock")], transaction_id=tx
        )
        if order == "first":
            cp.on_meter_values(1, [_reading(4, 100.2)], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    if deferred:
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == pytest.approx(100.2 if order == "last" else 101)


@pytest.mark.parametrize("ports", [(1, 2), (2, 1)])
@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("second", [3, 55, 56])
async def test_boot_replay_follows_arrival(hass, ports, later, second):
    """Do not apply another port's later mode switch to an earlier total."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = {}
    for port in ports:
        tx[port] = cp.on_start_transaction(port, str(port), 100000).transaction_id
        cp.on_meter_values(port, [_reading(55, 101)], transaction_id=tx[port])

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(2, [_reading(2, 100.2)], transaction_id=tx[2])
        cp.on_meter_values(
            1, [_reading(second, 0.5, context="Sample.Clock")], transaction_id=tx[1]
        )
        if later:
            cp.on_meter_values(2, [_reading(4, 100.3)], transaction_id=tx[2])
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.5)
    register = cp._metrics[(2, "Energy.Active.Import.Register")]
    assert register.value == pytest.approx(100.3 if later else 100.2)
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(
        0.3 if later else 0.2
    )


@pytest.mark.parametrize("before_reply", [True, False])
@pytest.mark.parametrize("stop_peer", [False, True])
async def test_boot_replay_preserves_unbuffered_peer_mode(
    hass, before_reply, stop_peer
):
    """A peer without a retained register cannot reassert its mode in replay."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    peer = cp.on_start_transaction(1, "A", 100000).transaction_id
    tx = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(2, [_reading(55, 101)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(2, [_reading(2, 100.2)], transaction_id=tx)
        cp.on_meter_values(
            1, [_reading(56, 0.5, context="Sample.Clock")], transaction_id=peer
        )
        if before_reply:
            cp.on_meter_values(2, [_reading(57, 100.3)], transaction_id=tx)
        if stop_peer:
            cp.on_stop_transaction(100500, "2026-12-19T17:04:57Z", peer)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    if not before_reply:
        assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.2)
        cp.on_meter_values(2, [_reading(57, 100.3)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.3)
    assert cp._metrics[(2, "Energy.Active.Import.Register")].value == pytest.approx(
        100.3
    )
    if not stop_peer:
        cp.on_meter_values(1, [_reading(58, 100.4)], transaction_id=peer)
        await hass.async_block_till_done()
        assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(100.4)


@pytest.mark.parametrize("deferred", [False, True])
async def test_boot_replay_replaces_inlet_mode_with_outlet(hass, deferred):
    """Retain the first outlet total even after a live switch on the old clock."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for sample in (
            _reading(2, 110, location="Inlet"),
            _reading(56, 0.5, context="Sample.Clock"),
            _reading(3, 100.2),
            _reading(4, 0.6, context="Sample.Clock"),
        ):
            cp.on_meter_values(1, [sample], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    if deferred:
        cp._connection.send = send
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == pytest.approx(
        100.2
    )
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.6)


@pytest.mark.parametrize("value", [0, 0.5])
@pytest.mark.parametrize("already_direct", [False, True])
async def test_boot_zero_baseline_switches_before_peer_total(
    hass, already_direct, value
):
    """Match the live parser when the first recovered reading set a zero start."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(2, [_reading(55, 101)], transaction_id=tx)
    cp.on_meter_values(1, [_reading(55, 0)], transaction_id=71)
    assert cp._metrics[(1, Session.meter_start)].value == 0
    if already_direct:
        cp.on_meter_values(1, [_reading(56, 0.1)], transaction_id=71)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_reading(2, value)], transaction_id=71)
        cp.on_meter_values(2, [_reading(3, 100.2)], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(value)
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.2)
    assert cp._metrics[(2, "Energy.Active.Import.Register")].value == pytest.approx(
        100.2
    )


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("peer", [False, True])
@pytest.mark.parametrize("before_reply", [False, True])
async def test_boot_ignores_discarded_low_reading(hass, deferred, peer, before_reply):
    """Only accepted readings on the new clock can establish the next mode."""
    cp = _mk_cp(hass, connectors=2 if peer else 1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    if peer:
        cp.on_start_transaction(2, "B", 100000)

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for second, value in ((3, 100.1), (2, 100.2), (56, 0.5)):
            cp.on_meter_values(1, [_reading(second, value)], transaction_id=tx)

        if before_reply:
            cp.on_meter_values(1, [_reading(57, 100.3)], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    if deferred:
        cp._connection.send = send
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    if not before_reply:
        assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.2)
        cp.on_meter_values(1, [_reading(57, 100.3)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.3)


@pytest.mark.parametrize(
    "source",
    [
        "voltage",
        "batched",
        "energy_first",
        "voltage_first",
        "phases_first",
        "phases_last",
    ],
)
@pytest.mark.parametrize("deferred", [False, True])
async def test_boot_zero_baseline_telemetry(hass, source, deferred):
    """Match live detection for zero starts without a separate energy message."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(2, [_reading(55, 101)], transaction_id=tx)
    if source == "voltage":
        cp.on_meter_values(1, [_reading(55, 0)], transaction_id=71)

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        readings = (
            [_reading(56, 230, measurand="Voltage", unit="V")]
            if source == "voltage"
            else [_reading(1, 0), _reading(2, 0.5)]
        )
        if source in ("energy_first", "voltage_first", "phases_first", "phases_last"):
            readings = [_reading(1, 0)]
            samples = readings[0]["sampled_value"]
            if source.startswith("phases_"):
                samples[:] = [{"value": "0", "phase": p} for p in ("L1", "L2", "L3")]
            samples.append({"measurand": "Voltage", "unit": "V", "value": "230"})
            if source in ("voltage_first", "phases_last"):
                samples.reverse()
        cp.on_meter_values(1, readings, transaction_id=71)
        cp.on_meter_values(2, [_reading(3, 100.2)], transaction_id=tx)

    async def send(message):
        report()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    if deferred:
        cp._connection.send = send
        assert not await cp.trigger_boot_notification()
    else:
        report()
    await hass.async_block_till_done()
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.2)
    cp.on_meter_values(2, [_reading(57, 100.3)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.3)
    assert cp._metrics[(2, "Energy.Active.Import.Register")].value == pytest.approx(
        100.3
    )


@pytest.mark.parametrize("reply", [None, "Accepted", "Rejected"])
@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("independent", [None, 1, 0, "rollback"])
async def test_boot_lifetime_register_after_live_write(
    hass, reply, batched, independent
):
    """A later periodic sample may have already reached the lifetime sensor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    prior = _reading(55, 101)
    prior["sampled_value"].extend(_reading(55, 31, phase="L1")["sampled_value"])
    cp.on_meter_values(1, [prior], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    original = (register.value, register.unit, dict(register.extra_attr))

    published = []

    async def publish(cpid):
        published.append(register.value)

    cp.update = publish

    def report():
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        readings = [_reading(3, 0.98, context="Sample.Clock"), _reading(56, 102)]
        for group in [readings] if batched else [[r] for r in readings]:
            cp.on_meter_values(1, group, transaction_id=tx)

        if independent == "rollback":
            cp.on_meter_values(1, [_reading(4, 105)])
        elif independent is not None:
            cp.on_meter_values(independent, [_reading(57, 105)])

    async def send(message):
        report()
        await hass.async_block_till_done()
        assert published and set(published) <= {101, 105}
        assert published[-1] == (101 if independent is None else 105)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    if reply is None:
        report()
    else:
        cp._connection.send = send
        assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    energy = cp._metrics[(1, Session.session_energy)]
    expected = 105 if independent is not None else (102 if reply == "Accepted" else 101)
    assert register.value == published[-1] == expected
    if reply == "Accepted":
        assert energy.value == 2
    else:
        if independent is None:
            # Existing clock replay clears phase details from the prior timeline.
            value, unit, attributes = original
            if reply == "Rejected":
                attributes.pop("L1")
            assert (register.value, register.unit, register.extra_attr) == (
                value,
                unit,
                attributes,
            )
        assert energy.value == 102
        cp.on_meter_values(1, [_reading(58, 103)], transaction_id=tx)
        await hass.async_block_till_done()
        assert (register.value, energy.value) == (expected, 103)


@pytest.mark.parametrize(
    "event", ["phase", "phase_first", "unbound_phase", "phase_sum", "outlet", "stop"]
)
async def test_accepted_boot_pending_total(hass, event):
    """Only a later total may supersede the pending lifetime write."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    location = "Inlet" if event == "outlet" else "Outlet"
    cp.on_meter_values(1, [_reading(55, 101, location=location)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(
            1,
            [_reading(3, 0.98, context="Sample.Clock", location=location)],
            transaction_id=tx,
        )
        if event == "phase_first":
            cp.on_meter_values(1, [_reading(56, 32, phase="L2")], transaction_id=tx)
        cp.on_meter_values(1, [_reading(56, 102, location=location)], transaction_id=tx)
        assert register.value == 101
        if event == "phase":
            cp.on_meter_values(1, [_reading(57, 32, phase="L2")], transaction_id=tx)
        elif event == "unbound_phase":
            cp.on_meter_values(1, [_reading(57, 32, phase="L2")])
        elif event == "phase_sum":
            total = _reading(57, 35)
            total["sampled_value"] = [
                {
                    "measurand": "Energy.Active.Import.Register",
                    "phase": phase,
                    "value": "35",
                    "unit": "kWh",
                }
                for phase in ("L1", "L2", "L3")
            ]
            cp.on_meter_values(1, [total])
            assert register.value == 105
            assert register.extra_attr["L2"] == 35
        elif event == "outlet":
            cp.on_meter_values(
                1, [_reading(57, 104, location="Outlet")], transaction_id=tx
            )
        elif event == "stop":
            cp.on_stop_transaction(102000, "2026-12-19T17:04:57Z", tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Accepted"})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert register.value == {"outlet": 104, "phase_sum": 105}.get(event, 102)
    if event in ("phase", "phase_first"):
        assert register.extra_attr["L2"] == 32


@pytest.mark.parametrize("batched", [False, True])
async def test_boot_total_before_direct_reading_and_stop(hass, batched):
    """A later direct sample must not reclassify an earlier lifetime reading."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        readings = [_reading(56, 102), _reading(57, 0.98, context="Sample.Clock")]
        for group in [readings] if batched else [[r] for r in readings]:
            cp.on_meter_values(1, group, transaction_id=tx)
        cp.on_stop_transaction(102000, "2026-12-19T17:04:58Z", tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert register.value == 102


@pytest.mark.parametrize("clock", [False, True])
@pytest.mark.parametrize("prior_direct", [False, True])
async def test_boot_direct_at_new_location(hass, clock, prior_direct):
    """A direct Inlet report must not inherit Outlet phases."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    prior = _reading(55, 1 if prior_direct else 101, location="Outlet")
    prior["sampled_value"].extend(
        _reading(55, 31, phase="L1", location="Outlet")["sampled_value"]
    )
    cp.on_meter_values(1, [prior], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    original = register.value
    assert register.extra_attr["L1"] == 31

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        direct = _reading(3, 0.98, location="Inlet")
        if clock:
            direct["sampled_value"][0]["context"] = "Sample.Clock"
        else:
            direct["sampled_value"].extend(
                _reading(3, 0.5, phase="L2", location="Inlet")["sampled_value"]
            )
        cp.on_meter_values(1, [direct], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert register.value == original
    assert "L1" not in register.extra_attr
    if not clock:
        assert register.extra_attr["L2"] == 0.5


@pytest.mark.parametrize(
    "independent", [None, "scalar", "phases", "partial", "known", "mixed"]
)
async def test_boot_discarded_phase_on_rejected_clock(hass, independent):
    """Do not retain a phase update accepted only by the old clock."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    if independent == "known":
        cp.on_meter_values(1, [_reading(55, 33, phase="L2")], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        late = _reading(56, 1)
        late["sampled_value"].extend(_reading(56, 0.33, phase="L1")["sampled_value"])
        for report in (_reading(3, 0.98), _reading(2, 1.1), late):
            cp.on_meter_values(1, [report], transaction_id=tx)
        if independent == "scalar":
            cp.on_meter_values(1, [_reading(57, 105)])
        elif independent == "partial":
            cp.on_meter_values(
                1,
                [
                    _reading(
                        57,
                        32000,
                        phase="L2",
                        unit="Wh",
                        measurand="Energy.Active.Import.Register",
                    )
                ],
            )
        elif independent in ("phases", "known", "mixed"):
            total = _reading(57, 35)
            total["sampled_value"] = [
                {
                    "value": "35",
                    "unit": "kWh",
                    "measurand": "Energy.Active.Import.Register",
                    "phase": p,
                }
                for p in ("L1", "L2", "L3")
            ]
            if independent == "known":
                total["sampled_value"] = total["sampled_value"][:1]
            elif independent == "mixed":
                for sample in total["sampled_value"][1:]:
                    sample["location"] = "Inlet"
            cp.on_meter_values(1, [total])
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert register.value == (105 if independent in ("scalar", "phases") else 101)
    if independent == "partial":
        assert register.extra_attr["L2"] == 32
    if independent in ("phases", "known", "mixed"):
        assert register.extra_attr["L1"] == 35
    else:
        assert "L1" not in register.extra_attr


async def test_boot_pending_total_on_reconnect(hass):
    """Reconnect keeps the live watermark, so a duplicate cannot repair a lost total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def no_ws(tasks):
        for task in tasks:
            task.close()

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(
            1,
            [_reading(3, 0.98, context="Sample.Clock"), _reading(56, 102)],
            transaction_id=tx,
        )
        assert register.value == 101
        await cp.reconnect(SimpleNamespace(state=State.CLOSED, close=AsyncMock()))
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp.run = no_ws
    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    cp.on_meter_values(1, [_reading(56, 102)], transaction_id=tx)
    await hass.async_block_till_done()
    assert register.value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_boot_refresh_after_early_bucket(hass):
    """A discarded final bucket must not suppress a prior telemetry update."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        await hass.async_block_till_done()
        cp.update = AsyncMock()
        cp.on_meter_values(
            1,
            [_reading(3, 230, measurand="Voltage", unit="V"), _reading(55, 101)],
            transaction_id=tx,
        )
        await hass.async_block_till_done()
        assert cp._metrics[(1, "Voltage")].value == 230
        cp.update.assert_awaited()
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Accepted"})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("source", [0, 1])
@pytest.mark.parametrize("order", ["before", "after", "no_switch"])
async def test_boot_independent_total_order(hass, reply, source, order):
    """Only newer lifetime evidence may replace a station or connector total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if order == "before":
            cp.on_meter_values(source, [_reading(1, 100.1)])
        readings = [_reading(2, 100.2)]
        if order != "no_switch":
            readings.extend(
                [_reading(3, 0.98, context="Sample.Clock"), _reading(56, 102)]
            )
        cp.on_meter_values(1, readings, transaction_id=tx)
        if order != "before":
            cp.on_meter_values(source, [_reading(57, 105)])
            assert register.value == 105
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    expected = 105 if order != "before" else (102 if reply == "Accepted" else 100.2)
    assert register.value == expected
    if reply == "Rejected":
        energy = cp._metrics[(1, Session.session_energy)]
        assert energy.value == pytest.approx(0.2 if order == "no_switch" else 102)
        cp.on_meter_values(1, [_reading(58, 106)], transaction_id=tx)
        assert register.value == (106 if order == "no_switch" else expected)
        await hass.async_block_till_done()


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_live_only_total_after_independent_write(hass, reply):
    """The original clock alone accepts the last transaction sample."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(
            1, [_reading(3, 100.1), _reading(2, 100.2)], transaction_id=tx
        )
        cp.on_meter_values(1, [_reading(4, 105)])
        cp.on_meter_values(1, [_reading(56, 100.15)], transaction_id=tx)
        assert register.value == 105
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    assert register.value == (100.15 if reply == "Accepted" else 105)


async def test_boot_bound_phase_sum_is_not_independent(hass):
    """Transaction phases must not block replay on the accepted timeline."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        late = _reading(56, 100.15)
        late["sampled_value"].extend(
            {
                "value": "33",
                "unit": "kWh",
                "measurand": "Energy.Active.Import.Register",
                "phase": phase,
                "context": "Sample.Clock",
            }
            for phase in ("L1", "L2", "L3")
        )
        cp.on_meter_values(
            1, [_reading(3, 100.1), _reading(2, 100.2), late], transaction_id=tx
        )
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": "Rejected"})
        )

    cp._connection.send = send
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 100.2


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("direct", [True, False])
async def test_boot_deferred_phase_units(hass, reply, direct):
    """A pending Wh sum cannot relabel a kWh total or replace newer phase data."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(
            1,
            [_reading(2, 100.2)]
            + ([_reading(3, 0.98, context="Sample.Clock")] if direct else []),
            transaction_id=tx,
        )
        cp.on_meter_values(1, [_reading(4, 105)])
        group = _reading(56, 0)
        group["sampled_value"] = [
            {
                "value": "33000" if direct else "36000",
                "unit": "Wh",
                "measurand": "Energy.Active.Import.Register",
                "phase": phase,
                "context": "Sample.Clock",
            }
            for phase in ("L1", "L2", "L3")
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)
        assert register.unit == "kWh"
        if direct:
            assert register.value == 105
        cp.on_meter_values(1, [_reading(57, 34, phase="L2")], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    assert register.unit == "kWh"
    assert register.extra_attr["L2"] == 34
    assert register.extra_attr["unit"] == "kWh"
    assert (
        register.extra_attr["L1"] == register.extra_attr["L3"] == (33 if direct else 36)
    )
    # The 99 kWh sum is below meterStart and belongs to the session.
    assert register.value == (105 if direct else 108)
    if direct:
        assert cp._metrics[(1, Session.session_energy)].value == 99


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("bound", [True, False, "clock"])
@pytest.mark.parametrize("explicit", [True, False])
async def test_boot_phase_total_then_detail(hass, reply, bound, explicit):
    """Keep the full register and the most recent phase, including OCPP defaults."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        fields = {"measurand": "Energy.Active.Import.Register"} if explicit else {}
        total = _reading(56, 35)
        total["sampled_value"] = [
            _reading(
                56,
                35,
                phase=p,
                context="Sample.Clock" if bound else "Sample.Periodic",
                **fields,
            )["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ]
        if bound == "clock":
            cp.on_meter_values(
                1,
                [total, _reading(57, 36, phase="L2", context="Sample.Clock", **fields)],
                transaction_id=tx,
            )
        elif bound:
            cp.on_meter_values(1, [total], transaction_id=tx)
            cp.on_meter_values(1, [_reading(57, 36, phase="L1", **fields)])
        else:
            cp.on_meter_values(1, [total, _reading(57, 36, phase="L2", **fields)])
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    assert register.value == 105
    assert register.extra_attr["L1" if bound is True else "L2"] == 36


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_boot_clock_detail_respects_selected_watermark(hass, reply):
    """The replacement timeline already passed the late L2 sample."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for reading in (
            _reading(3, 102),
            _reading(58, 101),
            _reading(57, 36, phase="L2", context="Sample.Clock"),
        ):
            cp.on_meter_values(1, [reading], transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    assert register.value == (102 if reply == "Accepted" else 101)
    assert register.extra_attr.get("L2") == (36 if reply == "Accepted" else None)


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
@pytest.mark.parametrize("combined", [True, False])
@pytest.mark.parametrize("clock_last", [True, False])
async def test_boot_mixed_phase_detail_order(hass, reply, combined, clock_last):
    """Clock and periodic details must follow the same order across messages."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        total = _reading(56, 35)
        total["sampled_value"] = [
            _reading(56, 35, phase=p, context="Sample.Clock")["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ]
        groups = [total, _reading(57, 32 if clock_last else 36, phase="L2")]
        if clock_last:
            groups.append(_reading(58, 36, phase="L2", context="Sample.Clock"))
        for batch in [groups] if combined else [[g] for g in groups]:
            cp.on_meter_values(1, batch, transaction_id=tx)
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    register = cp._metrics[(1, "Energy.Active.Import.Register")]
    assert register.value == 105
    assert register.extra_attr["L2"] == 36


@pytest.mark.parametrize("reply", ["Accepted", "Rejected"])
async def test_boot_publish_phase_for_selected_meter(hass, reply):
    """Publish live outlet detail without mixing the inlet into boot replay."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.notify_ha = AsyncMock()
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    register = cp._metrics[(1, "Energy.Active.Import.Register")]

    async def send(message):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        total = _reading(56, 35)
        total["sampled_value"] = [
            _reading(56, 35, phase=p, context="Sample.Clock")["sampled_value"][0]
            for p in ("L1", "L2", "L3")
        ]
        cp.on_meter_values(1, [total], transaction_id=tx)
        cp.update = AsyncMock()
        cp.on_meter_values(1, [_reading(57, 36, phase="L2")], transaction_id=tx)
        cp.update.assert_called_once_with(cp.settings.cpid)
        assert register.extra_attr["L2"] == 36
        cp.on_meter_values(
            1, [_reading(58, 37, phase="L2", location="Inlet")], transaction_id=tx
        )
        cp._response_queue.put_nowait(
            CallResult(json.loads(message)[1], {"status": reply})
        )

    cp._connection.send = send
    assert await cp.trigger_boot_notification() is (reply == "Accepted")
    await hass.async_block_till_done()
    cp.update.assert_awaited()
    assert register.value == 105
    assert register.extra_attr["L2"] == 36
