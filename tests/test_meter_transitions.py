"""Meter evidence across transaction boundaries."""

from custom_components.ocpp.enums import HAChargerSession as Session
from .test_v16_boot_recovery import _station, _trigger
from .test_v16_delayed_register import _reading
from .test_v16_transaction_identity import _mk_cp, _settle


REGISTER = "Energy.Active.Import.Register"


async def test_closed_meter(hass):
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
