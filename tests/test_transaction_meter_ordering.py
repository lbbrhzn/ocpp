"""Simulate OCPP 2.0.1 transaction ownership, response and ordering boundaries."""

from unittest.mock import AsyncMock

import pytest

from custom_components.ocpp.ocppv201 import InventoryReport

from .test_v201_connector_charge_state import _connector_status, _mk_cp


def _event(cp, tx, seq, second, kind="Updated", port=(1, 1), state=None, **kwargs):
    info = {"transaction_id": tx}
    if state:
        info["charging_state"] = state
    timestamp = f"2025-01-01T00:00:{second:02d}Z"
    evse = {"id": port[0]} if port else None
    if port and len(port) == 2:
        evse["connector_id"] = port[1]
    return cp.on_transaction_event(
        kind,
        timestamp,
        "MeterValuePeriodic",
        seq,
        info,
        evse=evse,
        meter_value=[
            {"timestamp": timestamp, "sampled_value": [{"value": 100 + second}]}
        ]
        if port and kind != "Ended"
        else [],
        **kwargs,
    )


def _station(hass, *counts):
    cp = _mk_cp(hass)
    cp._inventory = InventoryReport(
        evse_count=len(counts), connector_count=list(counts)
    )
    cp._build_connector_map()
    return cp


@pytest.mark.parametrize("count", [1022, 1023, 1025])
async def test_history_eviction(hass, count):
    """The live session must survive a replay even after the ended record is evicted."""
    cp = _station(hass, 2)
    _event(cp, "C", 0, 0, "Started")
    _event(cp, "C", 1, 1, "Ended")
    _event(cp, "A", 0, 3, "Started")
    before = cp.get_transaction_meter_values(1)
    assert before["transaction_id"] == "A"
    for i in range(count):
        _event(cp, f"old{i}", 1, 2, "Ended", None, offline=True)
    _event(cp, "C", 0, 0, "Started")
    assert cp.get_transaction_meter_values(1) == before
    _event(cp, "B", 0, 4, "Started")
    assert cp.session_transaction_id(1) == "B"


@pytest.mark.parametrize("port", [(1, 1), (0, 0)])
async def test_rejected_event_token(hass, port):
    """Answer the token even when no connector state may be changed."""
    cp = _station(hass, 1, 1)
    _event(cp, "C", 5, 5, "Ended", None)
    response = _event(
        cp, "C", 0, 0, "Started", port, id_token={"type": "Local", "id_token": "local"}
    )
    assert response.id_token_info == {"status": "Accepted"}
    assert not cp.session_transaction_id(1)


@pytest.mark.parametrize("source", ["offline", "unmapped", "fault"])
async def test_suppression_until_charging(hass, source):
    """A later measurement alone cannot establish that charging resumed."""
    cp = _station(hass, 1, 1)
    if source != "unmapped":
        _event(cp, "C", 0, 0, "Started", state="Charging")
        assert cp.get_transaction_meter_values(1)["status"] == "available"
    if source == "offline":
        cp._reset_protocol_generation_state()
        _event(cp, "C", 1, 1, state="SuspendedEV", offline=True)
        assert _connector_status(cp) == "SuspendedEV"
    elif source == "unmapped":
        _event(cp, "C", 1, 1, port=None, state="SuspendedEV")
        assert not cp.session_transaction_id(1)
    else:
        cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)
    _event(cp, "C", 2, 2)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, "C", 3, 3, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_boot_invalidates_owner(hass):
    """A retained remote-stop ID cannot prove ownership after ID reuse."""
    cp = _station(hass, 1, 1)
    _event(cp, "C", 0, 0, "Started", (2, 1), "Charging")
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    before = _connector_status(cp, 2)
    for seq in (1, 2):
        _event(cp, "C", seq, seq, port=None, state="SuspendedEV")
        assert _connector_status(cp, 2) == before
    _event(cp, "C", 3, 3, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_end_without_connector(hass):
    """A unique transaction on the stated EVSE can end without connectorId."""
    cp = _station(hass, 2)
    _event(cp, "T", 0, 0, "Started", (1, 2))
    assert cp.get_transaction_meter_values(2)["status"] == "available"
    _event(cp, "T", 2, 2, "Ended", (1,))
    assert cp.get_transaction_meter_values(2)["status"] == "no_transaction"
    _event(cp, "T", 1, 3, port=(1, 2))
    assert cp.get_transaction_meter_values(2)["status"] == "no_transaction"


@pytest.mark.parametrize("pending", [False, True])
async def test_fault_order(hass, pending):
    """Inventory replay must preserve arrival order across message types."""
    cp = _mk_cp(hass)
    if pending:
        cp._inventory = None
        cp._evse_to_global.clear()
        cp._global_to_evse.clear()
        cp._inventory_mapping_pending = True
    _event(cp, "T", 0, 0, "Started", state="Charging")
    cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)
    if pending:
        cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
        cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    assert _connector_status(cp) == "Faulted"


async def test_sequence_independent_of_sample_time(hass):
    """Use newer samples to isolate the sequence guard from the timestamp filter."""
    cp = _mk_cp(hass)
    _event(cp, "T", 2, 2)
    before = cp.get_transaction_meter_values(1)
    assert before["status"] == "available"
    for seq in (1, 2):
        _event(cp, "T", seq, 3 + seq)
        assert cp.get_transaction_meter_values(1) == before


async def test_partial_map_rejects_stale_unattributed_status(hass):
    """No connector guess or stale station state while topology is incomplete."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._inventory_mapping_pending = False
    cp.settings.num_connectors = 2
    _event(cp, "T", 5, 5, port=(1,), state="SuspendedEV")
    _event(cp, "T", 4, 6, port=(1,), state="Charging")
    assert not cp.session_transaction_id(1)
    assert cp._evse_status_v16[1].value == "SuspendedEV"
    _event(cp, "T", 6, 7)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_interleaved_inventory_status(hass):
    """A later explicit charging event supersedes a buffered fault."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._evse_to_global.clear()
    cp._global_to_evse.clear()
    _event(cp, "T", 0, 0, "Started", state="Charging")
    cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)
    _event(cp, "T", 1, 2, state="Charging")
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "available"
    assert _connector_status(cp) == "Charging"
