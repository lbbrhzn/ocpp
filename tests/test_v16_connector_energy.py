"""Check OCPP 1.6 energy reporting across simultaneous transactions."""

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_transaction_identity import _mk_cp, _settle


def _reading(second, kwh):
    return {
        "timestamp": f"2026-12-19T17:04:{second:02d}Z",
        "sampled_value": [{"value": str(kwh), "unit": "kWh"}],
    }


@pytest.mark.parametrize("direct, cumulative", [(1, 2), (2, 1)])
@pytest.mark.parametrize("baseline", [0, 100000])
async def test_independent_energy_modes(hass, direct, cumulative, baseline):
    """Keep transaction-relative readings out of another port's register."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(direct, "A", baseline).transaction_id
    second = cp.on_start_transaction(cumulative, "B", 100000).transaction_id
    cp.on_meter_values(direct, [_reading(1, 1)], transaction_id=first)
    cp.on_meter_values(cumulative, [_reading(2, 102)], transaction_id=second)
    assert cp._metrics[(direct, Session.session_energy)].value == 1
    assert cp._metrics[(cumulative, Session.session_energy)].value == 2
    assert cp._metrics[(cumulative, "Energy.Active.Import.Register")].value == 102
    cp.on_stop_transaction(103000, "2026-12-19T17:04:03Z", second)
    assert cp._metrics[(cumulative, Session.session_energy)].value == 3
    cp.on_meter_values(direct, [_reading(4, 105)], transaction_id=first)
    assert cp._metrics[(direct, Session.session_energy)].value == 105
    cp.on_stop_transaction(106000, "2026-12-19T17:04:05Z", first)
    assert cp._metrics[(direct, Session.session_energy)].value == 105


async def test_restored_zero_register_does_not_change_peer(hass):
    """A zero followed by telemetry during recovery must not change a peer."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    peer = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(1, [_reading(1, 0), _reading(2, 0.5)], transaction_id=71)
    cp.on_meter_values(2, [_reading(3, 100.2)], transaction_id=peer)
    assert cp._metrics[(2, Session.session_energy)].value == pytest.approx(0.2)
    cp.on_stop_transaction(1000, "2026-12-19T17:04:04Z", 71)
    nxt = cp.on_start_transaction(1, "C", 105000).transaction_id
    cp.on_meter_values(1, [_reading(5, 106)], transaction_id=nxt)
    assert cp._metrics[(1, Session.session_energy)].value == 1
    await hass.async_block_till_done()


async def test_negative_total_does_not_outrank_a_valid_one(hass):
    """A negative total is unusable, even in the preferred context."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    reading = _reading(1, -1)
    reading["sampled_value"].append(
        {"value": "102", "unit": "kWh", "context": "Sample.Clock"}
    )
    cp.on_meter_values(1, [reading], transaction_id=tx)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2
    await hass.async_block_till_done()
