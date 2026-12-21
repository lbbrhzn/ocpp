"""Regression tests for transaction event and sample boundaries."""

from unittest.mock import AsyncMock, patch

import pytest
from websockets.protocol import State
from .test_transaction_meter_ordering import _station, _event, _mk_cp, InventoryReport
from custom_components.ocpp.transaction_meter import _sample


def test_signed_values_are_excluded():
    """Verify signed values are excluded."""
    assert (
        _sample({"value": 5, "signed_meter_value": {"signed_meter_data": "abc"}})
        is None
    )


def test_units_depend_on_protocol_and_measurand():
    """Verify units depend on protocol and measurand."""
    current = {"value": 5, "measurand": "Current.Import"}
    assert _sample(current)["unit"] is None
    assert _sample(current, legacy=True)["unit"] == "Wh"
    assert _sample({"value": 5})["unit"] == "Wh"


async def test_partial_inventory_does_not_infer_connector(hass):
    """Verify partial inventory does not infer connector."""
    cp = _station(hass, 1)
    cp.settings.num_connectors = 2
    _event(cp, "A", 0, 1, "Started", (1,))
    assert not cp.session_transaction_id(1)


async def test_offline_charging_does_not_clear_fault(hass):
    """Verify offline charging does not clear fault."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 1, "Started")
    cp.on_status_notification("2025-01-01T00:00:03Z", "Faulted", 1, 1)
    assert 1 in cp._faulted_meters
    _event(cp, "A", 1, 2, state="Charging", offline=True)
    _event(cp, "A", 2, 4)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_truncated_history_does_not_revive_idle_session(hass):
    """Verify truncated history does not revive idle session."""
    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 2):
        for i, k in enumerate(["C", "X", "Y"]):
            _event(cp, k, 0, 0, "Started", (1 if not i else 2, 1))
            _event(cp, k, 1, 1, "Ended", (1 if not i else 2, 1))
        assert "C" not in cp._tx_event_state
        _event(cp, "C", 0, 0, "Started")
        assert not cp.session_transaction_id(1)


def _reboot(cp):
    cp.triggered_boot_notification = True
    cp.async_update_device_info_v201 = AsyncMock()
    cp.on_boot_notification({}, "PowerUp")


async def test_retiring_preboot_target_refreshes_ha(hass):
    """Verify retiring preboot target refreshes ha."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    cp.update = AsyncMock()
    _event(cp, "T", 0, 1, "Started", None)
    assert not cp.session_transaction_id(2)
    cp.update.assert_called()


async def test_offline_end_does_not_override_unmapped_start(hass):
    """Verify offline end does not override unmapped start."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    _event(cp, "T", 0, 1, "Started", None)
    _event(cp, "T", 8, 0, "Ended", (2, 1), offline=True)
    _event(cp, "T", 1, 2)
    assert cp.session_transaction_id(1) == "T"


async def test_offline_end_retires_preboot_stop_target(hass):
    """Verify offline end retires preboot stop target."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    _event(cp, "T", 1, 1, "Ended", (2, 1), offline=True)
    cp.call = AsyncMock()
    cp._get_inventory = AsyncMock()
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    await cp.stop_transaction(2)
    cp.call.assert_not_awaited()


def _pending(hass):
    cp = _mk_cp(hass)
    cp._inventory = None
    cp._global_to_evse.clear()
    cp._evse_to_global.clear()
    cp._inventory_mapping_pending = True
    return cp


def _custom(cp, seq, sample):
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:02Z",
        "MeterValuePeriodic",
        seq,
        {"transaction_id": "A"},
        evse={"id": 1, "connector_id": 1},
        meter_value=sample,
    )


def _settle(cp):
    cp._inventory = InventoryReport(evse_count=1, connector_count=[1])
    cp._settle_inventory_boundary()


async def test_malformed_samples_do_not_drop_status(hass):
    """Verify malformed samples do not drop status."""
    cp = _pending(hass)
    _custom(cp, 0, [{"timestamp": "2025-01-01T00:00:01Z", "sampled_value": None}])
    cp.on_status_notification("2025-01-01T00:00:03Z", "Faulted", 1, 1)
    assert cp._pending_status_notifications
    _settle(cp)
    assert 1 in cp._faulted_meters


async def test_evicted_pause_preserves_sample_cutoff(hass):
    """Verify evicted pause preserves sample cutoff."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 1, state="SuspendedEV")
        _custom(cp, 1, [])
    _settle(cp)
    _event(cp, "A", 2, 1, state="Charging")
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_invalid_timestamp_does_not_evict_valid_start(hass):
    """Verify invalid timestamp does not evict valid start."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        cp.on_transaction_event(
            "Ended",
            "invalid",
            "Authorized",
            5,
            {"transaction_id": "A"},
            evse={"id": 1, "connector_id": 1},
        )
        _event(cp, "A", 0, 1, "Started")
    _settle(cp)
    assert cp.session_transaction_id(1) == "A"


async def test_offline_end_cannot_stop_new_owner(hass):
    """Verify offline end cannot stop new owner."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    _event(cp, "T", 0, 1, "Started", (1, 1))
    _event(cp, "T", 8, 0, "Ended", None, offline=True)
    assert cp.session_transaction_id(1) == "T"


async def test_offline_address_and_generation(hass):
    """Only retire matching retained targets and allow a fresh addressed end."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    _event(cp, "T", 8, 0, "Ended", (1, 1), offline=True)
    assert cp.session_transaction_id(2) == "T"
    _event(cp, "T", 0, 2, "Started", (2, 1))
    cp._reset_protocol_generation_state()
    _event(cp, "T", 8, 1, "Ended", (2, 1), offline=True)
    assert cp.session_transaction_id(2) == "T"
    _event(cp, "T", 1, 3, "Ended", (2, 1), offline=True)
    assert not cp.session_transaction_id(2)


async def test_inventory_precedes_incomplete_map(hass):
    """Complete inventory still identifies the only connector on an EVSE."""
    cp = _station(hass, 1, 1)
    cp.settings.num_connectors = 2
    cp._global_to_evse.pop(2)
    cp._evse_to_global.pop((2, 1))
    _event(cp, "A", 0, 1, "Started", (1,))
    assert cp.session_transaction_id(1) == "A"


async def test_evicted_end_still_fences_later_update(hass):
    """Replayed Ended restores the ordering guard without adopting an ID."""
    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 2):
        for tx, port in (("T", 1), ("X", 2), ("Y", 2)):
            _event(cp, tx, 0, 0, "Started", (port, 1))
            _event(cp, tx, 1, 10, "Ended", (port, 1))
        _event(cp, "T", 2, 10, "Ended")
        _event(cp, "B", 0, 11, "Started")
        _event(cp, "T", 1, 12)
        assert cp.session_transaction_id(1) == "B"


async def test_malformed_evicted_measurements(hass):
    """Malformed pause data cannot prevent the next event being buffered."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        cp.on_transaction_event(
            "Updated",
            "2025-01-01T00:00:01Z",
            "ChargingStateChanged",
            0,
            {"transaction_id": "A", "charging_state": "SuspendedEV"},
            evse={"id": 1, "connector_id": 1},
            meter_value=1,
        )
        _event(cp, "B", 0, 2, "Started")
    _settle(cp)
    assert cp.session_transaction_id(1) == "B"


async def test_unaddressed_pause_does_not_set_cutoff(hass):
    """Eviction cannot promote samples lacking an EVSE to trusted data."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        cp.on_transaction_event(
            "Updated",
            "2025-01-01T00:00:10Z",
            "ChargingStateChanged",
            0,
            {"transaction_id": "A", "charging_state": "SuspendedEV"},
            meter_value=[
                {"timestamp": "2025-01-01T00:00:10Z", "sampled_value": [{"value": 100}]}
            ],
        )
        _event(cp, "A", 1, 9, state="Charging")
    _settle(cp)
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_old_end_after_second_boot(hass):
    """Retained stop evidence must survive repeated boots."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 10, "Started")
    _reboot(cp)
    _reboot(cp)
    _event(cp, "A", 8, 9, "Ended", offline=True)
    assert cp.session_transaction_id(1) == "A"


async def test_partial_offline_pause_after_reuse(hass):
    """A later pause can still use the uniquely identified current owner."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 0, "Started")
    _reboot(cp)
    _event(cp, "A", 0, 10, "Started", state="Charging")
    _event(cp, "A", 1, 11, port=(1,), state="SuspendedEV", offline=True)
    _event(cp, "A", 2, 12)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_partial_inventory_conflicts_with_map(hass):
    """An incomplete report can still rule out a single connector."""
    cp = _station(hass, 1, 2)
    cp.settings.num_connectors = 3
    cp._inventory = InventoryReport(evse_count=1, connector_count=[2])
    _event(cp, "T", 0, 0, "Started", (1,))
    assert not cp.session_transaction_id(1)


async def test_evicted_update_still_fences_reordered_replay(hass):
    """A rejected replay can still supply an ordering bound."""
    cp = _station(hass, 1, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 2):
        for tx, port in (("T", 1), ("X", 2), ("Y", 2)):
            _event(cp, tx, 0, 0, "Started", (port, 1))
            _event(cp, tx, 3, 3, "Ended", (port, 1))
        _event(cp, "T", 2, 2)
        _event(cp, "B", 0, 4, "Started")
        _event(cp, "T", 1, 5)
        assert cp.session_transaction_id(1) == "B"


def test_mixed_signed_group_is_rejected():
    """Exclude the entire timestamp but keep separate unsigned readings."""
    from custom_components.ocpp.transaction_meter import TransactionMeterValues

    cache = TransactionMeterValues("A")
    clean = {
        "value": 2,
        "measurand": "Current.Import",
        "unit_of_measure": {"unit": "A"},
    }
    mixed = {**clean, "signed_meter_value": {"signed_meter_data": "abc"}}
    cache.record(
        [
            {"timestamp": "2025-01-01T00:00:00Z", "sampled_value": [clean]},
            {"timestamp": "2025-01-01T00:00:01Z", "sampled_value": [mixed, clean]},
            {"timestamp": "2025-01-01T00:00:01Z", "sampled_value": [clean]},
        ],
        1735689610,
        None,
    )
    assert cache.meter_values == [
        {
            "timestamp": "2025-01-01T00:00:00Z",
            "sampled_value": [{"value": 2, "measurand": "Current.Import", "unit": "A"}],
        }
    ]


async def test_evicted_ambiguous_pause_does_not_transfer_cutoff(hass):
    """A cutoff without a connector cannot discard a sibling's valid reading."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 10, port=(1,), state="SuspendedEV")
        _event(cp, "A", 1, 9, state="Charging")
    cp._inventory = InventoryReport(evse_count=1, connector_count=[2])
    cp._settle_inventory_boundary()
    assert cp.get_transaction_meter_values(1)["status"] == "available"


async def test_retired_replay_guard_survives_another_boot(hass):
    """Retirement of the stop ID must not permit reuse of an old offline end."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 10, "Started")
    _reboot(cp)
    _event(cp, "A", 8, 11, "Ended", offline=True)
    assert not cp.session_transaction_id(1)
    _reboot(cp)
    _event(cp, "A", 8, 11, "Ended", offline=True)
    _event(cp, "A", 0, 12, "Started")
    assert cp.session_transaction_id(1) == "A"


async def test_reused_id_ended_with_only_evse(hass):
    """Resolve an omitted connector from the unique fresh owner on this EVSE."""
    cp = _station(hass, 1, 1)
    _event(cp, "T", 0, 0, "Started", (2, 1))
    _reboot(cp)
    _event(cp, "T", 0, 10, "Started")
    _event(cp, "T", 1, 11, "Ended", (1,), offline=True)
    assert not cp.session_transaction_id(1)


async def test_pause_cutoff_survives_address_form_change(hass):
    """Do not regress the high-water mark on a delayed EVSE-only sample."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 10, state="SuspendedEV")
        _event(cp, "A", 1, 9, port=(1,), state="SuspendedEV")
        _event(cp, "A", 2, 10, state="Charging")
    _settle(cp)
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_complete_map_can_resolve_partial_inventory(hass):
    """An incomplete report does not negate a matching complete connector map."""
    cp = _station(hass, 1, 2)
    cp.settings.num_connectors = 3
    cp._inventory = InventoryReport(evse_count=2, connector_count=[1, 1])
    _event(cp, "T", 0, 0, "Started", (1,))
    assert cp.session_transaction_id(1) == "T"


async def test_invalid_meter_container_keeps_session(hass):
    """A malformed meter container cannot replace session identity."""
    cp = _station(hass, 1)
    _event(cp, "A", 0, 1, "Started", state="SuspendedEV")
    before = cp.get_transaction_meter_values(1)
    assert before["transaction_id"] == "A"
    _custom(cp, 1, 1)
    assert cp.get_transaction_meter_values(1)["session_key"] == before["session_key"]
    assert cp.session_transaction_id(1) == "A"
    assert cp.get_transaction_meter_values(1)["status"] == "no_matching_sample"


async def test_replay_exception_preserves_later_status(hass):
    """Isolate a conversion failure during replay from the next fault."""
    cp = _pending(hass)
    _event(cp, "A", 0, 1)
    cp.on_status_notification("2025-01-01T00:00:02Z", "Faulted", 1, 1)
    with patch.object(cp, "_convert_samples", side_effect=ValueError) as convert:
        _settle(cp)
        convert.assert_called_once()
    assert 1 in cp._faulted_meters


async def test_evicted_duplicate_pause_does_not_change_bound(hass):
    """A repeated sequence with a later timestamp cannot suppress fresh data."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 1, state="SuspendedEV")
        _event(cp, "X", 0, 1, "Ended")
        assert "A" in cp._deferred_events
        _event(cp, "A", 0, 3, state="SuspendedEV")
        _event(cp, "A", 1, 2, state="Charging")
    _settle(cp)
    result = cp.get_transaction_meter_values(1)
    assert result["status"] == "available"
    assert result["transaction_id"] == "A"
    assert result["meter_values"][0]["timestamp"] == "2025-01-01T00:00:02Z"


async def test_preboot_history_is_bounded(hass):
    """Keep the most recent ID when boot evidence reaches capacity."""
    cp = _station(hass, 1)
    with patch("custom_components.ocpp.ocppv201._MAX_ORDERING_RECORDS", 1):
        _event(cp, "A", 0, 1, "Started")
        _reboot(cp)
        _event(cp, "B", 0, 2, "Started")
        _reboot(cp)
    assert set(cp._preboot_ids) == {"B"}
    _event(cp, "C", 0, 3, "Started")
    _reboot(cp)
    assert set(cp._preboot_ids) == {"B", "C"}


def test_malformed_measurand_is_not_energy():
    """Reject invalid measurand types before interpreting unit defaults."""
    assert _sample({"value": 5})["unit"] == "Wh"
    assert _sample({"value": 5, "measurand": None}) is None


@pytest.mark.parametrize("state", ["SuspendedEV", "SuspendedEVSE"])
@pytest.mark.parametrize(
    "replayed", ["2025-01-01T00:00:00Z", "2025-01-01T00:00:01Z"], ids=["older", "equal"]
)
async def test_evicted_offline_pause(hass, state, replayed):
    """Reject the paused sample on resume but accept a later observation."""
    cp = _pending(hass)
    cp._connection.state = State.OPEN
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 1, state=state, offline=True)
        _custom(cp, 1, [])
    _settle(cp)
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:03Z",
        "MeterValuePeriodic",
        2,
        {"transaction_id": "A", "charging_state": "Charging"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[{"timestamp": replayed, "sampled_value": [{"value": 101}]}],
    )
    result = cp.get_transaction_meter_values(1)
    assert result["connection_open"]
    assert result["status"] == "no_matching_sample"
    assert result["meter_values"] == []
    fresh = "2025-01-01T00:00:01.001Z"
    cp.on_transaction_event(
        "Updated",
        "2025-01-01T00:00:04Z",
        "MeterValuePeriodic",
        3,
        {"transaction_id": "A", "charging_state": "Charging"},
        evse={"id": 1, "connector_id": 1},
        meter_value=[{"timestamp": fresh, "sampled_value": [{"value": 102}]}],
    )
    resumed = cp.get_transaction_meter_values(1)
    assert resumed["status"] == "available"
    assert resumed["transaction_id"] == "A"
    assert resumed["connector_id"] == 1
    [group] = resumed["meter_values"]
    assert group["timestamp"] == fresh
    assert group["sampled_value"][0]["value"] == 102


@pytest.mark.parametrize("seq,state", [(0, "SuspendedEV"), (1, "Charging")])
async def test_evicted_history_cannot_mask_live_sample(hass, seq, state):
    """Neither an old sequence nor offline charging can advance a pause cutoff."""
    cp = _pending(hass)
    with patch("custom_components.ocpp.ocppv201._MAX_PENDING_TRANSACTION_EVENTS", 1):
        _event(cp, "A", 0, 1, state="SuspendedEV", offline=True)
        _event(cp, "A", seq, 5, state=state, offline=True)
        _custom(cp, 2, [])
    _settle(cp)
    _event(cp, "A", 3, 3, state="Charging")
    result = cp.get_transaction_meter_values(1)
    assert result["status"] == "available"
    assert result["transaction_id"] == "A"
    [group] = result["meter_values"]
    assert group["timestamp"] == "2025-01-01T00:00:03Z"
    assert group["sampled_value"][0]["value"] == 103
