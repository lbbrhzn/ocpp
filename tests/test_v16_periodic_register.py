"""Ordering of scalar periodic import energy for active OCPP 1.6 sessions."""

from types import SimpleNamespace

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_transaction_identity import _mk_cp, _settle, frozen_time  # noqa: F401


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


@pytest.mark.parametrize(
    "stamp",
    [
        None,
        "bad",
        "2026-12-19T17:04:13",
        "2099-12-19X17:04:13Z",
        "2099-02-30T17:04:13Z",
    ],
)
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
    "extra", [{"context": "Sample.Clock"}, {"phase": "L1"}, {"location": "Inlet"}]
)
async def test_unrelated_register_does_not_order_outlet(hass, extra):
    """Neither phases nor a different context or meter can date an Outlet total."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(
        1, [_reading(25, 110, **extra), _reading(1, 101)], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_missing_transaction_cannot_establish_order(hass):
    """Independent meter updates have no transaction timestamp."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(50, 150)])
    cp.on_meter_values(1, [_reading(40, 105)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5


async def test_boot_starts_another_clock(hass):
    """Do not compare readings on opposite sides of a boot notification."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.triggered_boot_notification = True
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(50, 105)], transaction_id=tx)
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    cp.on_meter_values(1, [_reading(40, 102)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_mixed_registers_keep_existing_priority(hass):
    """A competing clock sample must not inherit the periodic sample's priority."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    group = _reading(35, 105)
    group["sampled_value"].append({"value": "110000", "context": "Sample.Clock"})
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    cp.on_meter_values(1, [_reading(25, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("value", [102, "NaN", "-1", ""])
@pytest.mark.parametrize("layout", ["alone", "together", "split", "reversed"])
async def test_stale_bucket_cannot_confirm_activity(hass, layout, value, frozen_time):  # noqa: F811
    """A queued energy report cannot settle an unattributed stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_start_transaction(2, "b", 200000)
    cp.on_meter_values(1, [_reading(50, 105)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:51Z", 4242)
    assert 1 in cp._tx_indeterminate
    frozen_time["now"] += 300
    delayed = _reading(40, value)
    reports = [delayed]
    voltage = _reading(40, 231, measurand="Voltage", unit="V")
    if layout == "together":
        delayed["sampled_value"].extend(voltage["sampled_value"])
    elif layout in ("split", "reversed"):
        voltage["timestamp"] = "2026-12-19T18:04:40+01:00"
        reports = [delayed, voltage] if layout == "split" else [voltage, delayed]
    cp.on_meter_values(1, reports, transaction_id=tx)
    if layout != "alone":
        assert cp._metrics[(1, "Voltage")].value == 231
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 5
    assert cp._metrics[(1, Session.session_time)].value == 0
    cp.on_meter_values(1, [_reading(52, 106)], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_time)].value == 5


@pytest.mark.parametrize(
    "first, duplicate", [("100.0003", "100000.3"), ("101", "101000")]
)
async def test_equivalent_wh_cannot_move_register_time_back(hass, first, duplicate):
    """The same reading in Wh must not admit a later replay below meter start."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(
        1,
        [_reading(13, first), _reading(2, duplicate, unit="Wh"), _reading(5, 99)],
        transaction_id=tx,
    )
    cp.on_meter_values(1, [_reading(14, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("value", ["1e306", "1e400"])
async def test_overflow_does_not_replace_register_or_advance_time(hass, value):
    """A value that cannot be expressed in Wh must not poison later readings."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 101)], transaction_id=tx)
    cp.on_meter_values(1, [_reading(3, value)], transaction_id=tx)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 101
    cp.on_meter_values(1, [_reading(2, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_failed_publication_does_not_advance_register_time(hass, monkeypatch):
    """A failed batch must not suppress a valid retry."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 101)], transaction_id=tx)

    def fail(*args, **kwargs):
        raise RuntimeError("publication failed")

    with monkeypatch.context() as patch:
        patch.setattr(cp, "process_measurands", fail)
        with pytest.raises(RuntimeError, match="publication failed"):
            cp.on_meter_values(1, [_reading(3, 103)], transaction_id=tx)
    cp.on_meter_values(1, [_reading(2, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_fractional_clock_order(hass):
    """Sub-microsecond timestamps can still identify a delayed reading."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    later = _reading(1, 101)
    earlier = _reading(1, 99)
    later["timestamp"] = "2026-12-19T17:04:01.1234562Z"
    earlier["timestamp"] = "2026-12-19T17:04:01.12345619Z"
    cp.on_meter_values(1, [later, earlier], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1


@pytest.mark.parametrize("reverse", [False, True])
async def test_progress_at_replayed_time_can_confirm_activity(hass, reverse):
    """A real advance is independent evidence even beside an older reading."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_start_transaction(2, "b", 200000)
    cp.on_meter_values(1, [_reading(50, 105)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:51Z", 4242)
    assert 1 in cp._tx_indeterminate
    reports = [_reading(40, 102), _reading(40, 106)]
    cp.on_meter_values(1, reports[::-1] if reverse else reports, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 6
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "invalid",
        "_101",
        "101000\u001c",
        "1e-1999999999999999997",
        "1e-322",
        "0e99999999999999999999",
    ],
)
@pytest.mark.parametrize("second", [2, 30])
async def test_invalid_periodic_total_is_not_zero(hass, value, second):
    """Invalid totals must not reset energy, change meter mode or block a retry."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 2437540).transaction_id
    cp.on_meter_values(1, [_reading(13, 2437.55)], transaction_id=tx)
    invalid = _reading(second, value, unit="Wh")
    invalid["sampled_value"].insert(
        0, {"measurand": "Voltage", "unit": "V", "value": "231"}
    )
    cp.on_meter_values(1, [invalid], transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.01)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == pytest.approx(
        2437.55
    )
    cp.on_meter_values(1, [_reading(20, 2437.56)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.02)


async def test_zero_periodic_total_still_starts_direct_session(hass):
    """An explicit zero is a valid session reading."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 0)], transaction_id=tx)
    cp.on_meter_values(1, [_reading(2, 101)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 101


async def _hold_connector(hass):
    """Leave connector 1 with a running transaction and an unattributed stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_start_transaction(2, "b", 200000)
    cp.on_meter_values(1, [_reading(50, "100.0003")], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:51Z", 4242)
    assert 1 in cp._tx_indeterminate
    return cp, tx


@pytest.mark.parametrize("unit", ["varh", "W"])
@pytest.mark.parametrize("value", ["", "invalid", "NaN"])
async def test_invalid_total_in_other_unit_is_not_activity(
    hass,
    value,
    unit,
    frozen_time,  # noqa: F811
):
    """An unusable total cannot settle a held connector, whatever its unit."""
    cp, tx = await _hold_connector(hass)
    frozen_time["now"] += 300
    cp.on_meter_values(1, [_reading(55, value, unit=unit)], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_time)].value == 0
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 100.0003


async def test_valid_total_in_other_unit_is_still_activity(hass):
    """A readable value in an unsupported unit still shows a live session."""
    cp, tx = await _hold_connector(hass)
    cp.on_meter_values(1, [_reading(55, 5, unit="varh")], transaction_id=tx)
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "voltage_stamp, held",
    [("2026-12-19T17:04:55", True), ("2026-12-19T17:04:56", False)],
)
async def test_invalid_total_only_hides_its_own_timestamp(
    hass, voltage_stamp, held, reverse
):
    """Timestamps without an offset are unordered, but not all the same."""
    cp, tx = await _hold_connector(hass)
    invalid = _reading(55, "")
    invalid["timestamp"] = "2026-12-19T17:04:55"
    voltage = _reading(56, 231, measurand="Voltage", unit="V")
    voltage["timestamp"] = voltage_stamp
    reports = [invalid, voltage]
    cp.on_meter_values(1, reports[::-1] if reverse else reports, transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert (1 in cp._tx_indeterminate) is held


async def test_delayed_equivalent_wh_is_not_activity(hass, frozen_time):  # noqa: F811
    """The same delayed total in Wh is neither an advance nor activity."""
    cp, tx = await _hold_connector(hass)
    frozen_time["now"] += 300
    cp.on_meter_values(1, [_reading(40, "100000.3", unit="Wh")], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_time)].value == 0


@pytest.mark.parametrize("stamp", [[], {}])
@pytest.mark.parametrize("value, held", [("", True), ("101", False)])
async def test_malformed_timestamp_does_not_drop_the_message(
    hass,
    stamp,
    value,
    held,
    frozen_time,  # noqa: F811
):
    """Without schema validation, a timestamp can be of any type."""
    cp, tx = await _hold_connector(hass)
    frozen_time["now"] += 300
    voltage = _reading(1, 231, measurand="Voltage", unit="V")
    reports = [_reading(1, value), voltage]
    for report in reports:
        report["timestamp"] = stamp
    cp.on_meter_values(1, reports, transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert (1 in cp._tx_indeterminate) is held
    assert cp._metrics[(1, Session.session_time)].value == (0 if held else 5)


async def _advance_after_clock_change(hass, advance, held):
    """Read 101 kWh at 17:04:55, then an advance without a later timestamp."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_start_transaction(2, "b", 200000)
    cp.on_meter_values(1, [_reading(55, 101)], transaction_id=tx)
    cp.on_meter_values(1, [advance], transaction_id=tx)
    if held:
        cp.on_stop_transaction(150000, "2026-12-19T17:04:59Z", 4242)
        assert 1 in cp._tx_indeterminate
    return cp, tx


def _at(stamp, kwh, **fields):
    return {**_reading(0, kwh, **fields), "timestamp": stamp}


UNUSABLE_STAMPS = [None, "bad", "2026-12-19T17:04:56"]


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize(
    "advance", [_reading(3, 103), *(_at(stamp, 103) for stamp in UNUSABLE_STAMPS)]
)
@pytest.mark.parametrize(
    "queued",
    [
        _reading(55, 101),
        _reading(55, 101000, unit="Wh"),
        _reading(56, 102),
        _reading(4, 102),
        *(_at(stamp, 102) for stamp in UNUSABLE_STAMPS),
    ],
)
async def test_queued_total_after_clock_change(
    hass,
    advance,
    queued,
    held,
    frozen_time,  # noqa: F811
):
    """A lower total is old, whatever its time, once the clock has moved."""
    cp, tx = await _advance_after_clock_change(hass, advance, held)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    before = cp._metrics[(1, Session.session_time)].value
    frozen_time["now"] += 300
    cp.on_meter_values(1, [queued], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 103
    assert cp._metrics[(1, Session.session_time)].value == before
    assert (1 in cp._tx_indeterminate) is held
    cp.on_meter_values(1, [_reading(5, 104)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert 1 not in cp._tx_indeterminate


@pytest.mark.parametrize("stamp", UNUSABLE_STAMPS)
async def test_lower_total_without_order_is_still_shown(hass, stamp):
    """Without a clock change, a lower total that has no usable time is kept."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    cp.on_meter_values(1, [_reading(55, 103)], transaction_id=tx)
    cp.on_meter_values(1, [_at(stamp, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    # It says nothing about time or order, so 103 remains the limit.
    cp.on_meter_values(1, [_reading(50, 102.5)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_queued_totals_in_one_message(hass):
    """Order is kept between the buckets of a single message."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    batch = [_reading(55, 101), _reading(3, 103), _reading(56, 102), _reading(55, 101)]
    cp.on_meter_values(1, batch, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize(
    "repeat", [_reading(3, 103), _reading(55, 103), _at(None, 103)]
)
async def test_repeated_highest_total_is_not_activity(hass, repeat):
    """Repeating the highest total neither proves activity nor reopens the window."""
    cp, tx = await _advance_after_clock_change(hass, _reading(3, 103), True)
    cp.on_meter_values(1, [repeat], transaction_id=tx)
    assert 1 in cp._tx_indeterminate
    cp.on_meter_values(1, [_reading(56, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 3


@pytest.mark.parametrize("total", [103, 104])
async def test_later_reading_restores_normal_order(hass, total):
    """Once the clock and the total have caught up, a correction is possible."""
    cp, tx = await _advance_after_clock_change(hass, _reading(3, 103), False)
    cp.on_meter_values(1, [_reading(57, total)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == total - 100
    cp.on_meter_values(1, [_reading(58, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_clock_change_history_is_scoped(hass):
    """Another connector, a boot and a new session do not inherit the total."""
    cp, tx = await _advance_after_clock_change(hass, _reading(3, 103), False)
    other = cp._active_tx[2]
    cp.on_meter_values(2, [_reading(4, 201)], transaction_id=other)
    assert cp._metrics[(2, Session.session_energy)].value == 1
    cp.post_connect_success = True
    cp.triggered_boot_notification = True
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    cp.on_meter_values(1, [_reading(4, 102)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    cp.on_meter_values(1, [_reading(3, 103)], transaction_id=tx)
    cp.on_stop_transaction(103000, "2026-12-19T17:04:59Z", tx)
    new = cp.on_start_transaction(1, "c", 10000).transaction_id
    cp.on_meter_values(1, [_reading(1, 13)], transaction_id=new)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "report", [None, _reading(40, 102), _reading(52, 106)], ids=["none", "old", "new"]
)
async def test_stop_after_finishing_does_not_end_another_session(hass, report):
    """A stop belongs to the connector that a status has already settled."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    other = cp.on_start_transaction(2, "b", 200000).transaction_id
    ends = []
    cp.session_controller = SimpleNamespace(
        on_transaction_end=lambda *ended: ends.append(ended)
    )
    cp.on_meter_values(1, [_reading(50, 105)], transaction_id=tx)
    cp.on_stop_transaction(150000, "2026-12-19T17:04:51Z", 4242)
    if report:
        cp.on_meter_values(1, [report], transaction_id=tx)
    cp.on_meter_values(2, [_reading(53, 201)], transaction_id=other)
    cp.on_status_notification(1, "NoError", "Finishing")
    cp.on_stop_transaction(106000, "2026-12-19T17:04:55Z", tx, reason="Local")
    assert (cp._active_tx[1], cp._active_tx[2]) == (0, other)
    assert ends == [(1, tx)]
    assert cp._metrics[(1, "Stop.Reason")].value == "Local"
    assert cp._metrics[(2, "Stop.Reason")].value != "Local"
    assert cp._metrics[(1, Session.session_energy)].value == 6
    assert cp._metrics[(2, Session.session_energy)].value == 1


@pytest.mark.parametrize("peer", [False, True])
async def test_late_stop_does_not_end_a_newer_session(hass, peer):
    """A stop for a session that has ended leaves an adopted newer one alone."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    other = cp.on_start_transaction(2, "b", 200000).transaction_id if peer else 0
    ends = []
    cp.session_controller = SimpleNamespace(
        on_transaction_end=lambda *ended: ends.append(ended)
    )
    cp.on_stop_transaction(101000, "2026-12-19T17:04:01Z", tx)
    newer = tx + 10
    cp.on_meter_values(1, [_reading(10, 102)], transaction_id=newer)
    cp.on_stop_transaction(101000, "2026-12-19T17:04:01Z", tx)
    assert (cp._active_tx[1], cp._active_tx.get(2, 0)) == (newer, other)
    assert not cp._tx_indeterminate
    assert ends == [(1, tx)]


@pytest.mark.parametrize("repeats", [1, 2])
async def test_late_stop_when_every_session_has_ended(hass, repeats):
    """The final reading and the reason still belong to the ended session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    other = cp.on_start_transaction(2, "b", 200000).transaction_id
    cp.on_stop_transaction(150000, "2026-12-19T17:04:51Z", 4242)
    cp.on_status_notification(1, "NoError", "Finishing")
    cp.on_stop_transaction(201000, "2026-12-19T17:04:53Z", other, reason="Remote")
    token = cp._session_tokens[1]
    current = _reading(54, 8, measurand="Current.Import", unit="A")
    cp.on_meter_values(1, [current])
    cp.on_stop_transaction(106000, "2026-12-19T17:04:55Z", tx, reason="Local")
    assert cp._metrics[(1, "Current.Import")].value == 0
    if repeats == 2:
        cp.on_stop_transaction(101000, "2026-12-19T17:04:56Z", tx)
    assert cp._metrics[(1, Session.session_energy)].value == 6
    assert cp._metrics[(1, "Stop.Reason")].value == "Local"
    assert cp._metrics[(2, Session.session_energy)].value == 1
    assert cp._metrics[(2, "Stop.Reason")].value == "Remote"
    # Nothing changed for a remote start that waits to be sent.
    assert cp._session_tokens[1] is token


async def test_repeated_stop_does_not_end_another_session(hass):
    """A session that has received its stop takes no other one."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "a", 100000).transaction_id
    other = cp.on_start_transaction(2, "b", 200000).transaction_id
    cp.on_stop_transaction(106000, "2026-12-19T17:04:51Z", tx, reason="Local")
    cp.on_stop_transaction(101000, "2026-12-19T17:04:52Z", tx)
    assert cp._active_tx[2] == other
    assert not cp._tx_indeterminate
    assert cp._metrics[(1, Session.session_energy)].value == 6
    assert cp._metrics[(1, "Stop.Reason")].value == "Local"
