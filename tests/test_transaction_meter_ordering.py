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
    cp._evse_to_global.clear()
    cp._global_to_evse.clear()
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


@pytest.mark.parametrize("kind", ["Ended", "Updated"])
async def test_offline_history_pressure(hass, kind):
    """Mapped offline history must not evict active or recently ended guards."""
    cp = _mk_cp(hass)
    _event(cp, "C", 0, 0, "Started")
    _event(cp, "C", 1, 1, "Ended")
    _event(cp, "A", 0, 2, "Started")
    _event(cp, "A", 5, 5)
    before = cp.get_transaction_meter_values(1)
    for i in range(1025):
        _event(cp, f"history{i}", 1, 1, kind, offline=True)
    if kind == "Ended":
        _event(cp, "C", 0, 0, "Started")
    else:
        _event(cp, "A", 4, 4, "Ended")
    assert cp.get_transaction_meter_values(1) == before


async def test_conflicting_address(hass):
    """An event for another EVSE cannot consume the real owner's end."""
    cp = _station(hass, 1, 2)
    _event(cp, "T", 0, 0, "Started")
    _event(cp, "T", 1, 1, "Ended", (2,))
    assert cp.session_transaction_id(1) == "T"
    _event(cp, "T", 2, 2, "Ended")
    assert not cp.session_transaction_id(1)


async def test_reused_id_retires_old_display(hass):
    """A retained ID must no longer target another connector after reuse."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    assert cp.session_transaction_id(2) == "T"
    _event(cp, "T", 0, 1, "Started")
    assert not cp.session_transaction_id(2)
    assert cp.session_transaction_id(1) == "T"


async def test_retained_map(hass):
    """A configured floor cannot override two discovered connectors on reboot."""
    cp = _station(hass, 2)
    cp.settings.num_connectors = 1
    cp.post_connect_success = True
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 0, 0, "Started", (1,))
    assert not cp.session_transaction_id(1)


async def test_sole_evse(hass):
    """A known EVSE may report charging without identifying a connector."""
    cp = _station(hass, 2)
    _event(cp, "B", 0, 0, "Started", None, "Charging")
    assert not cp.session_transaction_id(1)
    assert cp._evse_status_v16[1].value == "Charging"


async def test_partial_offline_history(hass):
    """An unrelated historical event must not change live station status."""
    cp = _station(hass, 2)
    _event(cp, "A", 0, 0, "Started", state="Charging")
    _event(cp, "B", 1, 1, "Started", (1,), "SuspendedEV", offline=True)
    assert cp._evse_status_v16[1].value == "Charging"


async def test_stale_malformed_update(hass):
    """A malformed replay may require a response but cannot publish a status."""
    cp = _mk_cp(hass)
    _event(cp, "A", 5, 5, state="SuspendedEV")
    result = _event(
        cp,
        "A",
        4,
        4,
        "Updated",
        (1, 0),
        "Charging",
        id_token={"type": "Local", "id_token": "id"},
    )
    assert result.id_token_info == {"status": "Accepted"}
    assert cp._evse_status_v16[1].value == "SuspendedEV"


async def test_adopt_paused_status(hass):
    """Transfer the actual pending state, not just a cache flag."""
    cp = _station(hass, 1, 1)
    _event(cp, "A", 0, 0, "Started", state="Charging")
    _event(cp, "B", 1, 1, port=None, state="SuspendedEV")
    _event(cp, "B", 2, 2)
    assert _connector_status(cp) == "SuspendedEV"
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_buffer_eviction(hass):
    """Dropping the oldest buffered event must not discard the only pause."""
    from unittest.mock import patch

    cp = _mk_cp(hass)
    cp._inventory = None
    cp._global_to_evse.clear()
    cp._evse_to_global.clear()
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 2):
        _event(cp, "A", 0, 0, state="SuspendedEV")
        _event(cp, "A", 1, 1)
        _event(cp, "A", 2, 2)
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


@pytest.mark.parametrize("tx", ["", None])
async def test_bad_id(hass, tx):
    """Do not retire a real transaction in favour of a missing ID."""
    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started")
    _event(cp, tx, 0, 1, "Started")
    assert cp.session_transaction_id(1) == "A"


@pytest.mark.parametrize(
    "unit",
    [
        "W",
        [],
        {"unit": "W", "multiplier": "invalid"},
        {"unit": "W", "multiplier": 1.5},
        {"unit": "W", "multiplier": 10000},
    ],
)
async def test_bad_unit(hass, unit):
    """Malformed unit data cannot leave a previous reading available."""
    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started")
    timestamp = "2025-01-01T00:00:02Z"
    cp.on_transaction_event(
        "Updated",
        timestamp,
        "MeterValuePeriodic",
        1,
        {"transaction_id": "A"},
        evse={"id": 1},
        meter_value=[
            {
                "timestamp": timestamp,
                "sampled_value": [{"value": 100, "unit_of_measure": unit}],
            }
        ],
    )
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_incomplete_token(hass):
    """A malformed token must not partly apply a transaction."""
    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started")
    _event(cp, "B", 0, 1, "Started", id_token={"type": "Local"})
    assert cp.session_transaction_id(1) == "A"


async def test_partial_conflict(hass):
    """Missing EVSE id must not override a conflicting connector number."""
    cp = _station(hass, 2)
    _event(cp, "A", 0, 0, "Started", (1, 2))
    cp.on_transaction_event(
        "Ended",
        "2025-01-01T00:00:02Z",
        "EVDeparted",
        1,
        {"transaction_id": "A"},
        evse={"connector_id": 1},
    )
    assert cp.session_transaction_id(2) == "A"


async def test_single_dynamic_evse(hass):
    """A sole discovered EVSE need not be numbered one."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._inventory_mapping_pending = False
    cp.settings.num_connectors = 1
    cp._evse_to_global = {(2, 1): 1}
    cp._global_to_evse = {1: (2, 1)}
    _event(cp, "C", 1, 1, port=None)
    assert cp.session_transaction_id(1) == "C"
    assert cp._global_to_evse == {1: (2, 1)}


@pytest.mark.parametrize("kind", ["unmapped", "offline", "neighbour"])
async def test_other_connector_pressure(hass, kind):
    """Bounded history on one connector must not let old events replace another."""
    cp = _station(hass, 1, 1)
    if kind == "unmapped":
        _event(cp, "C", 1, 1, "Ended", None)
    elif kind == "neighbour":
        _event(cp, "C", 1, 1, "Ended")
    _event(cp, "A", 0, 3, "Started")
    _event(cp, "A", 5, 5)
    before = cp.get_transaction_meter_values(1)
    for i in range(1025):
        if kind == "neighbour":
            _event(cp, f"old{i}", 0, 1, "Started", (2, 1))
            _event(cp, f"old{i}", 1, 2, "Ended", (2, 1))
        elif kind == "unmapped":
            _event(cp, f"old{i}", 1, 1, "Ended", None)
        else:
            _event(cp, f"old{i}", 1, 1, port=(2, 1), offline=True)
    if kind == "offline":
        _event(cp, "A", 4, 4, "Ended")
    else:
        _event(cp, "C", 0, 0, "Started")
    assert cp.get_transaction_meter_values(1) == before


async def test_boot_history_cannot_reclaim_id(hass):
    """An old offline event is insufficient proof of ownership after boot."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 1, 1, port=(2, 1), offline=True)
    _event(cp, "T", 0, 2, "Started")
    assert cp.session_transaction_id(1) == "T"
    assert not cp.session_transaction_id(2)


async def test_stale_pair_does_not_allocate(hass):
    """Reject before allocating a connector from stale historical data."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._inventory_mapping_pending = False
    cp.settings.num_connectors = 2
    cp._evse_to_global.clear()
    cp._global_to_evse.clear()
    _event(cp, "C", 5, 5, "Ended", None)
    _event(cp, "C", 0, 0, "Started", (2, 1))
    assert not cp._global_to_evse


@pytest.mark.parametrize("buffered", [False, True])
async def test_fault_before_adoption(hass, buffered):
    """Adopting a transaction does not cancel an outstanding fault."""
    from unittest.mock import patch

    cp = _mk_cp(hass)
    if buffered:
        cp._inventory = None
        cp._global_to_evse.clear()
        cp._evse_to_global.clear()
        _event(cp, "A", 0, 0, state="Charging")
    cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 1, 2)
    if buffered:
        cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
        cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, "A", 2, 3, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_ambiguous_status_does_not_replace_active(hass):
    """Unknown transactions cannot supersede the state of a live connector."""
    cp = _station(hass, 2)
    _event(cp, "A", 0, 3, "Started", state="Charging")
    _event(cp, "B", 1, 1, port=(1,), state="SuspendedEV")
    assert cp._evse_status_v16[1].value == "Charging"


async def test_invalid_pair_status_is_ordered(hass):
    """Protect EVSE-only state from out-of-order status on malformed pairs."""
    cp = _mk_cp(hass)
    _event(cp, "B", 5, 5, port=(1, 0), state="SuspendedEV")
    _event(cp, "B", 4, 4, port=(1, 0), state="Charging")
    assert cp._evse_status_v16[1].value == "SuspendedEV"


async def test_live_records_are_not_evicted(hass):
    """Refuse overflow when no inactive ordering record can be reclaimed."""
    from unittest.mock import patch

    cp = _station(hass, 1, 1)
    _event(cp, "A", 0, 0, "Started")
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 1):
        _event(cp, "B", 0, 1, "Started", (2, 1))
    assert cp.session_transaction_id(1) == "A"
    assert not cp.session_transaction_id(2)


async def test_elapsed_time_and_idle(hass):
    """An advancing sequence may carry an older clock and an explicit idle state."""
    from custom_components.ocpp.enums import HAChargerSession as session

    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started", state="Charging")
    for seq, minute in ((1, 2), (2, 1)):
        cp.on_transaction_event(
            "Updated",
            f"2025-01-01T00:0{minute}:00Z",
            "MeterValuePeriodic",
            seq,
            {"transaction_id": "A"},
            evse={"id": 1},
        )
        assert cp._metrics[(1, session.session_time)].value == 2
    _event(cp, "A", 3, 5, state="Idle")
    assert _connector_status(cp) not in ("Charging", "Available")
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_pause_cutoff_across_offline_replay(hass):
    """An offline pause defines a cutoff even though its data is not published."""
    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started", state="Charging")
    _event(cp, "A", 1, 2, state="SuspendedEV", offline=True)
    _event(cp, "A", 2, 2, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, "A", 3, 3)
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_fault_survives_occupancy(hass):
    """Occupied is not proof of charging after a fault."""
    cp = _mk_cp(hass)
    cp.on_status_notification("2025-01-01T00:00:00Z", "Faulted", 1, 1)
    cp.on_status_notification("2025-01-01T00:00:01Z", "Occupied", 1, 1)
    _event(cp, "A", 2, 2)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_deferred_charging(hass):
    """A later identified session should inherit its own state."""
    cp = _station(hass, 1, 1)
    _event(cp, "A", 0, 0, "Started", state="SuspendedEV")
    _event(cp, "B", 1, 1, port=None, state="Charging")
    _event(cp, "B", 2, 2)
    assert _connector_status(cp) == "Charging"
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_sole_nondefault_connector(hass):
    """Use a discovered connector number instead of assuming one."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp.settings.num_connectors = 1
    cp._evse_to_global = {(2, 3): 1}
    cp._global_to_evse = {1: (2, 3)}
    _event(cp, "T", 0, 0, "Started", (2,))
    assert cp.session_transaction_id(1) == "T"


async def test_conflicting_sole_connector(hass):
    """Do not override an explicit connector when only one is known."""
    cp = _mk_cp(hass)
    _event(cp, "A", 0, 0, "Started")
    cp.on_transaction_event(
        "Started",
        "2025-01-01T00:00:02Z",
        "Authorized",
        0,
        {"transaction_id": "B"},
        evse={"connector_id": 2},
    )
    assert cp.session_transaction_id(1) == "A"


async def test_old_offline_end_after_boot(hass):
    """An unattributed end on an old generation cannot fence out a reused ID."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 8, 1, "Ended", None, offline=True)
    _event(cp, "T", 0, 2, "Started")
    assert cp.session_transaction_id(1) == "T"
    assert not cp.session_transaction_id(2)


async def test_reuse_with_unknown_connector(hass):
    """With a different EVSE known after boot, the former target is stale."""
    cp = _station(hass, 2, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 0, 1, "Started", (1,))
    assert not cp.session_transaction_id(3)
    assert not cp.session_transaction_id(1)


async def test_empty_connector_history_after_clock_change(hass):
    """Backlog on an idle connector must not displace live ordering history."""
    from unittest.mock import patch

    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 2):
        _event(cp, "C", 0, 10, "Started")
        _event(cp, "C", 1, 11, "Ended")
        _event(cp, "A", 0, 3, "Started")
        _event(cp, "old", 1, 1, port=(2, 1), offline=True)
        _event(cp, "C", 0, 10, "Started")
    assert cp.session_transaction_id(1) == "A"


async def test_stale_bad_timestamp(hass):
    """Return token information without parsing obsolete invalid data."""
    cp = _mk_cp(hass)
    _event(cp, "T", 5, 5)
    result = cp.on_transaction_event(
        "Updated",
        "invalid",
        "Authorized",
        4,
        {"transaction_id": "T"},
        evse={"id": 1},
        id_token={"type": "Local", "id_token": "tag"},
    )
    assert result.id_token_info == {"status": "Accepted"}


async def test_missing_value(hass):
    """A missing value cannot abort replay or preserve a previous reading."""
    cp = _mk_cp(hass)
    _event(cp, "T", 0, 0, "Started")
    timestamp = "2025-01-01T00:00:02Z"
    cp.on_transaction_event(
        "Updated",
        timestamp,
        "MeterValuePeriodic",
        1,
        {"transaction_id": "T"},
        evse={"id": 1},
        meter_value=[{"timestamp": timestamp, "sampled_value": [{}]}],
    )
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


@pytest.mark.parametrize("limit", [2, 1024])
async def test_clock_change_after_eviction(hass, limit):
    """A clock correction can make an evicted start look newer than a live one."""
    from unittest.mock import patch

    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", limit):
        _event(cp, "C", 0, 10, "Started")
        _event(cp, "C", 1, 11, "Ended")
        _event(cp, "A", 0, 3, "Started")
        before = cp.get_transaction_meter_values(1)
        assert before["transaction_id"] == "A"
        for i in range(limit - 1):
            _event(cp, str(i), 0, 4, "Started", (2, 1))
            _event(cp, str(i), 1, 5, "Ended", (2, 1))
        assert "C" not in cp._tx_event_state
        with patch.object(cp, "_report_transaction_end") as end:
            _event(cp, "C", 0, 10, "Started")
            end.assert_not_called()
        assert cp.get_transaction_meter_values(1) == before
        _event(cp, "D", 0, 12, "Started")
        assert cp.session_transaction_id(1) == "D"


async def test_partial_inventory_is_ambiguous(hass):
    """An EVSE with no reported connectors still counts for address resolution."""
    cp = _station(hass, 1, 0)
    cp.settings.num_connectors = 1
    _event(cp, "A", 0, 0, "Started")
    before = cp.get_transaction_meter_values(1)
    _event(cp, "B", 0, 1, "Started", None)
    assert cp.get_transaction_meter_values(1) == before


async def test_boot_ambiguous_same_evse(hass):
    """A new start after boot cannot inherit a specific stop target."""
    cp = _station(hass, 2)
    _event(cp, "T", 0, 0, "Started", (1, 2))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 0, 1, "Started", (1,))
    assert not cp.session_transaction_id(2)


async def test_invalid_unmapped_timestamp(hass):
    """Malformed historical data must not prevent a later valid start."""
    cp = _station(hass, 2)
    cp.on_transaction_event(
        "Ended", "invalid", "Authorized", 5, {"transaction_id": "T"}, evse={"id": 1}
    )
    _event(cp, "T", 0, 0, "Started")
    assert cp.session_transaction_id(1) == "T"


async def test_retry_deferred_at_capacity(hass):
    """An unsuccessful promotion must leave pending evidence intact."""
    from unittest.mock import patch

    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 1):
        _event(cp, "A", 0, 0, "Started")
        _event(cp, "B", 1, 1, port=None, state="SuspendedEV")
        _event(cp, "B", 2, 2, port=(2, 1))
        _event(cp, "A", 1, 3, "Ended")
        _event(cp, "B", 2, 2, port=(2, 1))
        assert cp.get_transaction_meter_values(2)["status"] == "no_matching_sample"


async def test_boot_discards_pending_fault(hass):
    """Do not replay an old connector fault into the next generation."""
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._evse_to_global.clear()
    cp._global_to_evse.clear()
    cp._inventory_mapping_pending = True
    cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)
    assert cp._pending_status_notifications
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 0, 2, "Started")
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_boot_no_evse_stop_target(hass):
    """A new start without an EVSE invalidates a pre-boot stop target."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 0, 1, "Started", None)
    cp._get_inventory = AsyncMock()
    cp.call = AsyncMock()
    assert not await cp.stop_transaction(2)
    cp.call.assert_not_awaited()
    assert not cp.session_transaction_id(1)
    assert not cp.session_transaction_id(2)
    _event(cp, "T", 1, 2)
    assert cp.session_transaction_id(1) == "T"
