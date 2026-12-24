"""Simulate OCPP 2.0.1 transaction ownership, response and ordering boundaries."""

from unittest.mock import AsyncMock

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session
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


@pytest.mark.parametrize(
    ("counts", "seq", "second", "ended"),
    [
        ((1,), 2, 3, True),
        ((1,), 2, 1, False),  # not after the latest applied event
        ((1,), 1, 3, False),  # not after the latest sequence number
        ((1, 1), 2, 3, False),
        ((2,), 2, 3, False),
    ],
)
async def test_offline_end_without_evse(hass, counts, seq, second, ended):
    """An advancing end needs no EVSE when only one connector can own it."""
    cp = _station(hass, *counts)
    _event(cp, "T", 0, 0, "Started")
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 1, 2)
    assert cp.session_transaction_id(1) == "T"
    _event(cp, "T", seq, second, "Ended", None, offline=True)
    assert bool(cp.session_transaction_id(1)) != ended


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


@pytest.mark.parametrize("count", [1023, 1024])
async def test_eviction_preserves_remote_stop_owner(hass, count):
    """History pressure cannot let a rejected update become the stop target."""
    cp = _station(hass, 1, 1)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "A", 1, 10, offline=True)
    _event(cp, "C", 0, 5)
    assert cp.session_transaction_id(1) == "A"
    before = cp.get_transaction_meter_values(1)
    for i in range(count):
        _event(cp, f"old{i}", 1, 2, "Ended", None, offline=True)
    assert ("C" in cp._deferred_events) == (count == 1023)
    _event(cp, "C", 0, 5)
    assert cp.get_transaction_meter_values(1) == before
    cp._get_inventory = AsyncMock()
    cp.call = AsyncMock()
    cp.call.return_value.status = "Accepted"
    assert await cp.stop_transaction(1)
    assert cp.call.await_args.args[0].transaction_id == "A"


@pytest.mark.parametrize("count", [1, 2])
async def test_offline_end_only_evse(hass, count):
    """Only an unambiguous EVSE-only end can retire a preboot stop."""
    cp = _station(hass, count)
    _event(cp, "T", 0, 0, "Started")
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")
    _event(cp, "T", 1, 1, "Ended", (1,), offline=True)
    assert bool(cp.session_transaction_id(1)) == (count == 2)


@pytest.mark.parametrize("offline", [False, True])
async def test_empty_token(hass, offline):
    """Accept a start button's empty token, live or buffered (C02.FR.02)."""
    cp = _station(hass, 1)
    token = {"type": "NoAuthorization", "id_token": ""}
    reply = _event(cp, "A", 0, 1, "Started", id_token=token, offline=offline)
    assert reply.id_token_info == {"status": "Accepted"}
    reply = _event(cp, "A", 1, 2, id_token=token)
    assert reply.id_token_info == {"status": "Accepted"}
    assert cp.session_transaction_id(1) == "A"
    assert not cp._metrics[(1, "Id.Tag")].value


@pytest.mark.parametrize(
    "token",
    [
        {"type": "Central", "id_token": ""},
        {"type": "NoAuthorization"},
        {"type": "NoAuthorization", "id_token": None},
        {"id_token": ""},
    ],
)
async def test_malformed_token(hass, token):
    """Only a well-formed tokenless report is accepted without a credential."""
    cp = _station(hass, 1)
    reply = _event(cp, "A", 0, 1, "Started", id_token=token)
    assert reply.id_token_info == {"status": "Invalid"}
    assert not cp.session_transaction_id(1)


def _pending_station(hass, monkeypatch):
    monkeypatch.setattr(
        "custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1
    )
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._global_to_evse.clear()
    cp._evse_to_global.clear()
    return cp


@pytest.mark.parametrize("fault_first", [False, True])
@pytest.mark.parametrize("port", [(1,), (1, 1)])
async def test_evicted_recovery_position(hass, monkeypatch, fault_first, port):
    """An evicted recovery clears only earlier faults."""
    cp = _pending_station(hass, monkeypatch)

    def fault():
        cp.on_status_notification("2025-01-01T00:00:01Z", "Faulted", 1, 1)

    if fault_first:
        fault()
    _event(cp, "A", 1, 2, port=port, state="Charging")
    if not fault_first:
        fault()
    _event(cp, "A", 2, 3)
    _event(cp, "A", 3, 4)
    cp.on_status_notification("2025-01-01T00:00:05Z", "Available", 0, 0)
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    assert (cp.get_transaction_meter_values(1)["status"] == "available") == fault_first


@pytest.mark.parametrize("reconnect", [False, True])
async def test_evicted_start_retry(hass, monkeypatch, reconnect):
    """Apply a fully addressed start once, on the original connection only."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "B", 0, 2, "Started", (2, 1))
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    cp._settle_inventory_boundary()
    if reconnect:
        cp._reset_protocol_generation_state()
    _event(cp, "A", 0, 3, "Started")
    assert not cp.session_transaction_id(1)
    _event(cp, "A", 0, 1, "Started")
    current = cp.get_transaction_meter_values(1)
    assert bool(current.get("start_observed")) == (not reconnect)
    _event(cp, "A", 0, 1, "Started")
    assert current == cp.get_transaction_meter_values(1)


async def test_invalid_local_token_preserves_owner(hass):
    """An empty credential cannot replace an authorized session."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 1, "Started")
    response = _event(
        cp, "B", 0, 2, "Started", id_token={"type": "Local", "id_token": ""}
    )
    assert response.id_token_info == {"status": "Invalid"}
    assert cp.session_transaction_id(1) == "A"


@pytest.mark.parametrize("state", ["Charging", "SuspendedEV"])
async def test_evicted_retry_after_fault(hass, monkeypatch, state):
    """The copy carries the original start, not a fresh recovery."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 1, "Started", state=state)
    cp.on_status_notification("2025-01-01T00:00:02Z", "Faulted", 1, 1)
    _event(cp, "B", 0, 3, "Started", (2, 1))
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    cp._settle_inventory_boundary()
    _event(cp, "A", 0, 1, "Started", state=state)
    data = cp.get_transaction_meter_values(1)
    assert _connector_status(cp) == "Faulted"
    assert cp._metrics[(1, Session.meter_start)].value == pytest.approx(0.101)
    assert data["start_observed"]
    assert data["status"] == "no_matching_sample"
    _event(cp, "A", 1, 1, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, "A", 2, 4, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "available"
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.003)


async def test_cutoff_survives_replacement(hass, monkeypatch):
    """Replacing the owner cannot weaken ordering after a clock correction."""
    monkeypatch.setattr("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 2)
    cp = _station(hass, 1, 1)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "A", 1, 10, offline=True)
    _event(cp, "C", 0, 5)
    _event(cp, "B", 0, 3, "Started")
    for tx in ("X", "Y"):
        _event(cp, tx, 1, 2, "Ended", None, offline=True)
    assert "C" not in cp._deferred_events
    _event(cp, "C", 0, 5)
    assert cp.session_transaction_id(1) == "B"


async def test_evicted_retry_after_successor(hass, monkeypatch):
    """A later owner invalidates the retry regardless of clock correction."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 10, "Started")
    _event(cp, "B", 0, 3, "Started")
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    assert cp.session_transaction_id(1) == "B"
    _event(cp, "B", 1, 4, "Ended")
    _event(cp, "A", 0, 10, "Started")
    assert not cp.session_transaction_id(1)


async def test_history_does_not_cancel_unapplied_start(hass, monkeypatch):
    """An unrelated end does not prove a successor ever owned this connector."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 10, "Started")
    _event(cp, "B", 1, 3, "Ended")
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()
    _event(cp, "A", 0, 10, "Started")
    assert cp.session_transaction_id(1) == "A"


async def test_null_start_reading_preserves_owner(hass):
    """Malformed energy is not grounds for losing the transaction."""
    cp = _station(hass, 1)
    stamp = "2025-01-01T00:00:00Z"
    cp.on_transaction_event(
        "Started",
        stamp,
        "Authorized",
        0,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[{"timestamp": stamp, "sampled_value": [{"value": None}]}],
    )
    assert cp.session_transaction_id(1) == "A"
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


@pytest.mark.parametrize("reverse", [True, False])
async def test_first_register_in_batch(hass, reverse):
    """Use the first register even when a newer sample arrives first."""
    cp = _station(hass, 1)
    groups = [
        {
            "timestamp": f"2025-01-01T00:00:0{i}Z",
            "sampled_value": [{"value": 100000 + 20 * i}],
        }
        for i in range(2)
    ]
    if reverse:
        groups.reverse()
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:01Z",
        "MeterValuePeriodic",
        1,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=groups,
    )
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.02)
    assert not cp._charger_reports_session_energy


async def test_overflow_after_scaling(hass):
    """A bad exponent must not interrupt subsequent updates."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 0, "Started")
    stamp = "2025-01-01T00:00:01Z"
    cp.on_transaction_event(
        "Updated",
        stamp,
        "MeterValuePeriodic",
        1,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[
            {
                "timestamp": stamp,
                "sampled_value": [
                    {"value": 2000, "unit_of_measure": {"multiplier": 305}}
                ],
            }
        ],
    )
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"
    _event(cp, "A", 2, 4)
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.004)


@pytest.mark.parametrize(
    "extra",
    [{"value": 40000, "phase": "L1"}, {"value": 0, "context": "Transaction.Begin"}],
)
@pytest.mark.parametrize("reverse", [True, False])
async def test_consistent_start_register(hass, extra, reverse):
    """Select the same register as the energy sensor within a timestamp."""
    cp = _station(hass, 1)
    stamp = "2025-01-01T00:00:00Z"
    values = [extra, {"value": 100000}]
    cp.on_transaction_event(
        "Updated",
        stamp,
        "MeterValuePeriodic",
        1,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[
            {"timestamp": stamp, "sampled_value": values[::-1] if reverse else values}
        ],
    )
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == 0


@pytest.mark.parametrize("phase", [None, "L1", "L1-N"])
async def test_isolated_begin_register(hass, phase):
    """Use a lone Transaction.Begin as a baseline for subsequent consumption."""
    cp = _station(hass, 1)
    for seq, (kind, context, value) in enumerate(
        [
            ("Started", "Transaction.Begin", 100000),
            ("Updated", "Sample.Periodic", 100250),
        ]
    ):
        stamp = f"2025-01-01T00:00:0{seq}Z"
        cp.on_transaction_event(
            kind,
            stamp,
            "MeterValuePeriodic",
            seq,
            {"transaction_id": "A"},
            evse={"id": 1, "connector_id": 1},
            meter_value=[
                {
                    "timestamp": stamp,
                    "sampled_value": [
                        {
                            "value": value,
                            "context": context,
                            **({"phase": phase} if phase and seq == 0 else {}),
                        }
                    ],
                }
            ],
        )
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.25)


async def test_begin_zero_with_periodic_register(hass):
    """Do not infer session-relative reporting from a placeholder begin."""
    cp = _station(hass, 1)
    groups = [
        {
            "timestamp": f"2025-01-01T00:00:0{i}Z",
            "sampled_value": [{"value": 100000 * i, "context": ctx}],
        }
        for i, ctx in enumerate(("Transaction.Begin", "Sample.Periodic"))
    ]
    cp.on_transaction_event(
        "Started",
        groups[0]["timestamp"],
        "Authorized",
        0,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=groups,
    )
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == 0
    assert not cp._charger_reports_session_energy


async def test_three_phase_start_register(hass):
    """Do not subtract the highest individual phase from a total."""
    cp = _station(hass, 1)
    groups = [
        {
            "timestamp": "2025-01-01T00:00:00Z",
            "sampled_value": [
                {"value": v, "phase": p}
                for v, p in [(40000, "L1"), (30000, "L2"), (30000, "L3")]
            ],
        },
        {"timestamp": "2025-01-01T00:00:01Z", "sampled_value": [{"value": 100250}]},
    ]
    cp.on_transaction_event(
        "Started",
        groups[0]["timestamp"],
        "Authorized",
        0,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=groups,
    )
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.25)


async def test_incomplete_start_cannot_inherit_register(hass):
    """A lone L2 is not a total and cannot justify keeping the old baseline."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "A", 1, 2, "Ended")
    stamp = "2025-01-01T00:00:03Z"
    cp.on_transaction_event(
        "Started",
        stamp,
        "Authorized",
        0,
        {"transaction_id": "B"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[
            {
                "timestamp": stamp,
                "sampled_value": [
                    {"value": 100000, "context": "Transaction.Begin", "phase": "L2"}
                ],
            }
        ],
    )
    assert cp._metrics[(1, Session.meter_start)].value is None
    _event(cp, "B", 1, 5)
    assert cp._metrics[(1, Session.session_energy)].value == 0


async def test_two_evicted_starts(hass, monkeypatch):
    """Only the newer of two evicted starts may become a remote stop target."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "B", 0, 2, "Started")
    _event(cp, "C", 0, 3, "Started", (2, 1))
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    cp._settle_inventory_boundary()
    _event(cp, "A", 0, 1, "Started")
    assert not cp.session_transaction_id(1)
    _event(cp, "B", 0, 2, "Started")
    assert cp.session_transaction_id(1) == "B"


@pytest.mark.parametrize("reverse", [False, True])
async def test_positive_begin_precedes_periodic(hass, reverse):
    """Keep delivered energy between a real begin and a later periodic reading."""
    cp = _station(hass, 1)
    groups = [
        {
            "timestamp": f"2025-01-01T00:00:0{i}Z",
            "sampled_value": [{"value": 100000 + 250 * i, "context": ctx}],
        }
        for i, ctx in enumerate(
            ("Transaction.Begin", "Sample.Periodic", "Sample.Periodic")
        )
    ]
    cp.on_transaction_event(
        "Started",
        groups[0]["timestamp"],
        "Authorized",
        0,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=groups[1::-1] if reverse else groups[:2],
    )
    cp.on_transaction_event(
        "Updated",
        groups[2]["timestamp"],
        "MeterValuePeriodic",
        1,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=groups[2:],
    )
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.5)


@pytest.mark.parametrize("case", ["total", "phase", "begin"])
async def test_consistent_phase_energy(hass, case):
    """Use the total despite periodic L1 or a set of three start registers."""
    cp = _station(hass, 1)
    first = [
        {"value": 100000, "context": "Sample.Clock"},
        {"value": 40000, "phase": "L1", "context": "Sample.Periodic"},
    ]
    if case == "begin":
        first = [
            {"value": v, "phase": p, "context": "Transaction.Begin"}
            for p, v in zip(("L1", "L2", "L3"), (40000, 30000, 30000), strict=True)
        ]
    elif case == "phase":
        first.reverse()
    for seq, values in enumerate((first, [{"value": 100250}])):
        stamp = f"2025-01-01T00:00:0{seq}Z"
        cp.on_transaction_event(
            "Updated" if seq else "Started",
            stamp,
            "MeterValuePeriodic",
            seq,
            {"transaction_id": "A"},
            evse={"id": 1, "connector_id": 1},
            meter_value=[{"timestamp": stamp, "sampled_value": values}],
        )
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(0.25)
    assert not cp._charger_reports_session_energy


@pytest.mark.parametrize("port", [(1,), None])
async def test_retained_connector_disagrees_with_inventory(hass, port):
    """Matching counts cannot establish a connector when the IDs differ."""
    cp = _mk_cp(hass)
    cp.settings.num_connectors = 1
    cp._evse_to_global = {(1, 2): 1}
    cp._global_to_evse = {1: (1, 2)}
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._build_connector_map()
    _event(cp, "A", 0, 1, "Started", port)
    assert not cp.session_transaction_id(1)
    assert not cp.get_transaction_meter_values(1)["meter_values"]
    cp._get_inventory = AsyncMock()
    cp.call = AsyncMock()
    assert not await cp.stop_transaction(1)
    cp.call.assert_not_awaited()
    _event(cp, "A", 1, 2, port=(1, 2))
    assert cp.session_transaction_id(1) == "A"


@pytest.mark.parametrize("port", [1, 2])
async def test_idle_invalidates_evicted_start(hass, monkeypatch, port):
    """Only idle on the same connector rules out the buffered start."""
    cp = _pending_station(hass, monkeypatch)
    _event(cp, "A", 0, 1, "Started")
    _event(cp, "B", 0, 2, "Started", (2, 1))
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    cp._settle_inventory_boundary()
    cp.on_status_notification("2025-01-01T00:00:03Z", "Available", port, 1)
    _event(cp, "A", 0, 1, "Started")
    assert bool(cp.session_transaction_id(1)) == (port != 1)


@pytest.mark.parametrize(
    "stamp", ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]
)
async def test_out_of_range_utc_start(hass, stamp):
    """An unusable source instant must not consume the sequence or the owner."""
    cp = _station(hass, 1)
    cp.on_transaction_event(
        "Started",
        stamp,
        "Authorized",
        0,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
    )
    assert not cp.session_transaction_id(1)
    _event(cp, "A", 0, 1, "Started")
    assert cp.get_transaction_meter_values(1)["start_observed"]


@pytest.mark.parametrize("order", ["before", "after", "both"])
async def test_buffered_idle_order(hass, monkeypatch, order):
    """Only a later Available report can invalidate an evicted start."""
    cp = _pending_station(hass, monkeypatch)
    if order != "after":
        cp.on_status_notification("2025-01-01T00:00:00Z", "Available", 1, 1)
    _event(cp, "A", 0, 1, "Started")
    if order != "before":
        cp.on_status_notification("2025-01-01T00:00:02Z", "Available", 1, 1)
    _event(cp, "B", 0, 3, "Started", (2, 1))
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    cp._settle_inventory_boundary()
    assert not cp.session_transaction_id(1)
    _event(cp, "A", 0, 1, "Started")
    assert cp.session_transaction_id(2) == "B"
    if order == "before":
        assert cp.session_transaction_id(1) == "A"
        assert cp.get_transaction_meter_values(1)["start_observed"]
    else:
        assert not cp.session_transaction_id(1)
