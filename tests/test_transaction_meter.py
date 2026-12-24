"""Read-only HA action and synthetic OCPP 1.6 transaction measurements."""

from datetime import UTC, datetime, timedelta
import json
from unittest.mock import AsyncMock

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.exceptions import HomeAssistantError
import pytest
import voluptuous as vol
from websockets.protocol import State

from custom_components.ocpp import _register_domain_services
from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import DOMAIN
from custom_components.ocpp.transaction_meter import TransactionMeterValues

from .test_v16_transaction_identity import _mk_cp, _mk_entry, _settle

ACTION = "get_transaction_meter_values"


@pytest.fixture
async def meter(hass):
    """Use a real central system and fail on any outbound charger query."""
    entry = _mk_entry(hass)
    central = CentralSystem(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = central
    _register_domain_services(hass)
    cp = _mk_cp(hass, entry=entry)
    await _settle(hass, cp)
    cp._connection.send = AsyncMock()
    cp._connection.state = State.OPEN
    for connector in (1, 2):
        cp.on_status_notification(connector, "NoError", "Charging")
    central.cpids["garage"] = cp.id
    central.charge_points[cp.id] = cp

    async def read(**data):
        return await hass.services.async_call(
            DOMAIN,
            ACTION,
            {"devid": "garage", **data},
            blocking=True,
            return_response=True,
        )

    yield cp, read
    await hass.async_block_till_done()


def _group(timestamp, value="11040"):
    return {
        "timestamp": timestamp,
        "sampled_value": [
            {"value": value, "unit": "W", "measurand": "Power.Active.Import"}
        ],
    }


async def test_transaction_meter_action(meter):
    """Keep distinct groups and a stable key before and after the first sample."""
    cp, read = meter
    assert (await read())["status"] == "no_transaction"
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    before = await read()
    assert before["status"] == "no_matching_sample"
    assert before["transaction_id"] == str(tx)
    assert before["start_observed"] and before["connection_open"]
    assert before["session_key"]
    assert before["meter_values"] == []
    a = datetime.now(UTC).isoformat()
    b = (datetime.now(UTC) + timedelta(microseconds=1)).isoformat()
    payload = {
        "connectorId": 1,
        "transactionId": tx,
        "meterValue": [
            {
                "timestamp": b,
                "sampledValue": [
                    {
                        "value": "16",
                        "unit": "A",
                        "measurand": "Current.Import",
                        "phase": "L1",
                        "location": "Outlet",
                        "context": "Sample.Periodic",
                        "format": "Raw",
                    }
                ],
            },
            {
                "timestamp": a,
                "sampledValue": [
                    {"value": "11040", "unit": "W", "measurand": "Power.Active.Import"}
                ],
            },
        ],
    }
    await cp.route_message(json.dumps([2, "meter", "MeterValues", payload]))
    cp._connection.send.assert_awaited_once()
    assert json.loads(cp._connection.send.await_args.args[0]) == [3, "meter", {}]
    cp._connection.send.reset_mock()
    result = await read(devid=cp.id)
    assert result["status"] == "available"
    assert result["session_key"] == before["session_key"]
    assert datetime.fromisoformat(
        result["transaction_started_at"]
    ) <= datetime.fromisoformat(a)
    assert datetime.fromisoformat(result["received_at"]) >= datetime.fromisoformat(b)
    assert result["meter_values"] == [
        _group(a, 11040.0),
        {
            "timestamp": b,
            "sampled_value": [
                {**payload["meterValue"][0]["sampledValue"][0], "value": 16.0}
            ],
        },
    ]
    json.dumps(result, allow_nan=False)
    result["meter_values"][0]["sampled_value"][0]["value"] = 0
    assert (await read())["meter_values"][0] == _group(a, 11040.0)
    assert (await read(conn_id=2))["status"] == "no_transaction"
    cp._connection.send.assert_not_awaited()


async def test_matching_and_lifecycle(meter):
    """Do not reuse a foreign, untagged, closing or delayed measurement."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    stamp = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(stamp)], transaction_id=tx)
    current = await read()
    assert current["status"] == "available"
    later = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(later)])
    cp.on_meter_values(1, [_group(later)], transaction_id=tx + 1)
    cp.on_meter_values(0, [_group(later)], transaction_id=tx)
    cp.on_meter_values(1, [_group(stamp, "4")], transaction_id=tx)
    assert await read() == current
    cp._tx_indeterminate.add(1)
    assert (await read())["status"] == "no_matching_sample"
    cp._tx_indeterminate.clear()
    cp.on_status_notification(1, "NoError", "SuspendedEV")
    cp.on_status_notification(1, "NoError", "Charging")
    cp.on_meter_values(1, [_group(stamp)], transaction_id=tx)
    assert (await read())["status"] == "no_matching_sample"
    cp.on_meter_values(1, [_group(later, "200")], transaction_id=tx)
    assert (await read())["meter_values"] == [_group(later, 200)]
    cp.on_stop_transaction(1, later, tx)
    assert (await read())["status"] == "no_transaction"
    cp.on_meter_values(1, [_group(later)], transaction_id=tx)
    assert (await read())["status"] == "no_transaction"
    cp.on_start_transaction(1, "tag", 0)
    new = await read()
    assert new["session_key"] != current["session_key"]
    assert new["status"] == "no_matching_sample"
    cp._connection.send.assert_not_awaited()


@pytest.mark.parametrize("boot", [False, True])
async def test_reconnect_boundary(meter, boot):
    """A retained transaction id cannot carry readings across a connection."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    cp.on_meter_values(1, [_group(datetime.now(UTC).isoformat())], transaction_id=tx)
    old = await read()
    if boot:
        cp.triggered_boot_notification = True
        cp._register_boot_notification()
    else:
        cp._reset_protocol_generation_state()
    new = await read()
    assert not new["start_observed"]
    assert new["session_key"] != old["session_key"]
    assert new["status"] == "no_matching_sample"
    assert not new["meter_values"]


async def test_validation(meter):
    """Reject invalid connector numbers and offline or unknown chargers."""
    cp, read = meter
    for value in (0, -1, 1.5, True):
        with pytest.raises(vol.Invalid):
            await read(conn_id=value)
    with pytest.raises(HomeAssistantError):
        await read(devid="unknown")
    cp.status = STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError):
        await read()
    cp._connection.send.assert_not_awaited()


def test_filter_groups():
    """Exclude future, invalid, pre-session and closing data without mixing groups."""
    cache = TransactionMeterValues("tx")
    start = datetime(2025, 1, 1, tzinfo=UTC)

    def stamp(n):
        return (start + timedelta(seconds=n)).isoformat()

    bad = _group(stamp(1))
    bad["sampled_value"] = [
        {"value": "nan"},
        {"value": "oops"},
        {"value": True},
        {"value": "22", "format": "SignedData"},
        {"value": "1", "context": "Transaction.End"},
    ]
    cache.record(
        [
            _group("bad"),
            _group("2025-01-01"),
            _group(stamp(-1)),
            _group(stamp(3)),
            bad,
            _group(stamp(2)),
        ],
        start.timestamp() + 2,
        start.timestamp(),
    )
    assert cache.meter_values == [_group(stamp(2), 11040)]
    cache.record([_group(stamp(1))], start.timestamp() + 5, start.timestamp())
    assert cache.received_at == start.timestamp() + 2


async def test_adopted_transaction(meter):
    """A first observation after restart does not prove a session start time."""
    cp, read = meter
    stamp = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(stamp)], transaction_id=55)
    data = await read()
    assert data["status"] == "available"
    assert data["transaction_started_at"] is None
    assert not data["start_observed"]
    assert data["transaction_id"] == "55"
    end = _group(datetime.now(UTC).isoformat())
    end["sampled_value"][0]["context"] = "Transaction.End"
    cp.on_meter_values(1, [end], transaction_id=55)
    assert not (await read())["meter_values"]


async def test_two_connectors(meter):
    """Keep simultaneous measurements independent even with identical timestamps."""
    cp, read = meter
    first = cp.on_start_transaction(1, "a", 0).transaction_id
    second = cp.on_start_transaction(2, "b", 0).transaction_id
    stamp = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(stamp, "100")], transaction_id=first)
    cp.on_meter_values(2, [_group(stamp, "200")], transaction_id=second)
    assert (await read())["meter_values"] == [_group(stamp, 100)]
    assert (await read(conn_id=2))["meter_values"] == [_group(stamp, 200)]


@pytest.mark.parametrize(
    "status", ["Preparing", "SuspendedEV", "Available", "Finishing"]
)
async def test_non_charging_readings(meter, status):
    """Neither a cached reading nor a replay from a pause proves fresh current."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    cp.on_meter_values(1, [_group(datetime.now(UTC).isoformat())], transaction_id=tx)
    assert (await read())["status"] == "available"
    cp.on_status_notification(1, "NoError", status)
    assert (await read())["status"] == "no_matching_sample"
    paused = _group(datetime.now(UTC).isoformat())
    cp.on_meter_values(1, [paused], transaction_id=tx)
    cp.on_status_notification(1, "NoError", "Charging")
    cp.on_meter_values(1, [paused], transaction_id=tx)
    assert (await read())["status"] == "no_matching_sample"
    cp.on_meter_values(1, [_group(datetime.now(UTC).isoformat())], transaction_id=tx)
    assert (await read())["status"] == "available"
    cp._connection.state = State.CLOSED
    assert not (await read())["connection_open"]


@pytest.mark.parametrize("split", [True, False])
async def test_invalid_duplicate(meter, split):
    """A broken duplicate must not leave a plausible partial or previous reading."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    cp.on_meter_values(1, [_group(datetime.now(UTC).isoformat())], transaction_id=tx)
    stamp = datetime.now(UTC).isoformat()
    groups = [_group(stamp)]
    if split:
        groups.append(_group(stamp, "nan"))
    else:
        groups[0]["sampled_value"].append({"value": "nan"})
    cp.on_meter_values(1, groups, transaction_id=tx)
    cp.on_meter_values(1, [_group(stamp)], transaction_id=tx)
    assert (await read())["status"] == "no_matching_sample"


async def test_offline_alias_cannot_select_another_charger(hass, meter):
    """A configured HA name remains reserved while its owner is offline."""
    cp, read = meter
    hass.config_entries.async_update_entry(
        cp.entry,
        data={
            **cp.entry.data,
            "cpids": [{"offline": {"cpid": cp.id}}, {cp.id: {"cpid": "garage"}}],
        },
    )
    cp.on_start_transaction(1, "tag", 0)
    assert (await read())["start_observed"]
    with pytest.raises(HomeAssistantError):
        await read(devid=cp.id)
    owner = _mk_cp(hass, entry=cp.entry)
    await _settle(hass, owner)
    central = hass.data[DOMAIN][cp.entry.entry_id]
    central.cpids[cp.id] = "offline"
    central.charge_points["offline"] = owner
    assert (await read(devid=cp.id))["status"] == "no_transaction"


async def test_reconnect_keeps_rejected_timestamp(meter):
    """A pause reading cannot be made fresh by retrying it on a new socket."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "tag", 0).transaction_id
    before = await read()
    cp.on_status_notification(1, "NoError", "SuspendedEV")
    group = _group(datetime.now(UTC).isoformat())
    cp.on_meter_values(1, [group], transaction_id=tx)
    cp._reset_protocol_generation_state()
    cp.on_status_notification(1, "NoError", "Charging")
    cp.on_meter_values(1, [group], transaction_id=tx)
    after = await read()
    assert after["status"] == "no_matching_sample"
    assert after["session_key"] != before["session_key"]
    assert not after["start_observed"]
    cp.on_meter_values(1, [_group(datetime.now(UTC).isoformat())], transaction_id=tx)
    assert (await read())["status"] == "available"


async def test_adopted_session_rejects_foreign_and_malformed_data(hass):
    """The shared cache must neither invent a start nor accept partial groups."""
    from custom_components.ocpp.enums import HAChargerSession

    from .test_charge_point_core import _mk_cp as make_base_cp

    cp = make_base_cp(hass)
    cp._metrics[(1, HAChargerSession.transaction_id)].value = "current"
    initial = cp.get_transaction_meter_values(1)
    assert initial["transaction_started_at"] is None
    assert not initial["start_observed"]
    group = _group("2025-01-01T00:00:00Z")
    received = datetime(2025, 1, 1, 0, 0, 1, tzinfo=UTC).timestamp()
    cp._record_transaction_meter_values(1, "other", [group], received_at=received)
    assert cp.get_transaction_meter_values(1) == initial
    group["sampled_value"].append(None)
    cp._record_transaction_meter_values(1, "current", [group], received_at=received)
    assert cp.get_transaction_meter_values(1) == initial


@pytest.mark.parametrize(
    "bad",
    [
        {"value": "nan"},
        {"value": "oops"},
        {"value": True},
        {"value": "22", "format": "SignedData"},
        {"value": "1", "context": "Transaction.End"},
        {"value": "2", "unit_of_measure": "W"},
    ],
)
def test_bad_sample_invalidates_timestamp(bad):
    """Each invalid sample alone invalidates its group and later duplicates."""
    cache = TransactionMeterValues("tx")
    timestamp = "2025-01-01T00:00:00Z"
    group = _group(timestamp)
    group["sampled_value"].append(bad)
    cache.record([group], 1735689601, None)
    assert cache.meter_values == []
    cache.record([_group(timestamp)], 1735689602, None)
    assert cache.meter_values == []


async def test_unattributed_stop_hides_samples_until_each_connector_settles(meter):
    """An unknown stop must not expose one connector's cached data on another."""
    cp, read = meter
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    other = cp.on_start_transaction(2, "B", 0).transaction_id
    stamp = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(stamp, "7000")], transaction_id=tx)
    cp.on_meter_values(2, [_group(stamp, "3000")], transaction_id=other)
    before = await read()
    assert before["status"] == "available"
    assert (await read(conn_id=2))["status"] == "available"

    cp.on_stop_transaction(5000, stamp, max(tx, other) + 1)
    for port in (1, 2):
        held = await read(conn_id=port)
        assert held["status"] == "no_matching_sample"
        assert held["meter_values"] == []
        assert held["session_key"] is None

    fresh = datetime.now(UTC).isoformat()
    cp.on_meter_values(1, [_group(fresh, "4500")], transaction_id=tx)
    current = await read()
    assert current["session_key"] == before["session_key"]
    assert current["meter_values"] == [_group(fresh, 4500)]
    assert (await read(conn_id=2))["status"] == "no_matching_sample"
    cp.on_status_notification(2, "NoError", "Available")
    assert (await read(conn_id=2))["status"] == "no_transaction"
    assert await read() == current
    cp._connection.send.assert_not_awaited()


async def test_charger_start_boundary(meter):
    """Use source time even when HA handles the start later."""
    cp, read = meter
    stamp = "2025-01-01T01:00:00+01:00"
    tx = cp.on_start_transaction(1, "tag", 0, timestamp=stamp).transaction_id
    cp.on_meter_values(
        1, [_group("2024-12-31T23:59:59Z"), _group(stamp)], transaction_id=tx
    )
    data = await read()
    assert data["transaction_started_at"] == "2025-01-01T00:00:00+00:00"
    assert [g["timestamp"] for g in data["meter_values"]] == [stamp]
    assert (
        cp._tx_store_snapshot()["connectors"]["1"]["charger_started_at"]
        == datetime.fromisoformat(stamp).timestamp()
    )


@pytest.mark.parametrize("second", [1, 2])
async def test_late_start_revalidates_cache(meter, second):
    """Adopted starts stay estimates until the store supplies a real boundary."""
    cp, read = meter
    groups = [_group(f"2025-01-01T00:00:0{i}Z") for i in range(2)]
    cp.on_meter_values(1, groups, transaction_id=71)
    cp.on_start_transaction(2, "tag", 0)
    assert cp._tx_store_snapshot()["connectors"]["1"]["start_confirmed"] is False
    assert len((await read(conn_id=1))["meter_values"]) == 2
    cp._tx_store.async_load = AsyncMock(
        return_value={
            "connectors": {
                "1": {
                    "tx_id": 71,
                    "started_at": 1735689610,
                    "start_confirmed": True,
                    "charger_started_at": 1735689600.0 + second,
                }
            }
        }
    )
    await cp._async_load_tx_store()
    data = await read(conn_id=1)
    assert len(data["meter_values"]) == 2 - second
    assert (data["received_at"] is None) == (second == 2)


@pytest.mark.parametrize(
    "stamp", ["bad", "9999-12-31T23:59:59-01:00", "2025-01-01T00:00:00"]
)
async def test_unusable_source_start(meter, stamp):
    """Invalid source times fall back to the existing HA baseline."""
    cp, read = meter
    cp.on_start_transaction(1, "tag", 0, timestamp=stamp)
    assert (await read())["transaction_started_at"] == datetime.fromtimestamp(
        cp._tx_started_at[1], UTC
    ).isoformat()


@pytest.mark.parametrize("late", [False, True])
async def test_unmarked_start_is_not_a_sample_cutoff(hass, meter, late):
    """Legacy first sightings preserve duration without excluding earlier samples."""
    cp, read = meter
    cp._tx_store.async_load = AsyncMock(
        return_value={"connectors": {"1": {"tx_id": 71, "started_at": 1735689610}}}
    )
    if not late:
        await cp._async_load_tx_store()
    cp.on_meter_values(1, [_group("2025-01-01T00:00:00Z")], transaction_id=71)
    if late:
        await cp._async_load_tx_store()
    result = await read(conn_id=1)
    assert result["transaction_started_at"] is None
    assert result["status"] == "available"
    assert cp._tx_started_at[1] == 1735689610
    assert cp._tx_store_snapshot()["connectors"]["1"]["start_confirmed"] is False
    assert cp._last_tx_id >= 71

    again = _mk_cp(hass)
    await _settle(hass, again)
    again._tx_store.async_load = AsyncMock(return_value=cp._tx_store_snapshot())
    await again._async_load_tx_store()
    again.on_meter_values(1, [_group("2025-01-01T00:00:00Z")], transaction_id=71)
    assert again._tx_started_at[1] == 1735689610
    assert again._meter_session_start(1) is None
    await hass.async_block_till_done()


async def test_restored_hint_survives_peer_write(meter):
    """A retained hint is not a live owner and expires on a stop."""
    cp, _ = meter
    cp._restore_session_start(1, {"tx_id": 71, "started_at": 1735689610})
    cp.on_start_transaction(2, "tag", 0)
    assert cp._tx_store_snapshot()["connectors"]["1"]["started_at"] == 1735689610
    assert not cp._active_tx.get(1)
    cp.on_meter_values(1, [_group("2025-01-01T00:00:00Z")], transaction_id=71)
    cp.on_stop_transaction(1000, "2025-01-01T00:01:00Z", 71)
    assert "1" not in cp._tx_store_snapshot()["connectors"]
    cp._restore_session_start(1, {"tx_id": 71, "started_at": 1735689610})
    assert 1 not in cp._persisted_tx


async def test_late_load_keeps_held_time_frozen(meter):
    """The persisted start can change while a held timer remains frozen."""
    cp, _ = meter
    cp.on_meter_values(1, [_group("2025-01-01T00:00:00Z")], transaction_id=71)
    cp.on_start_transaction(2, "tag", 0)
    cp.on_stop_transaction(1000, "2025-01-01T00:01:00Z", 999)
    assert 1 in cp._tx_indeterminate
    cp._restore_session_start(1, {"tx_id": 71, "started_at": 1735689610})
    assert cp._metrics[(1, "Time.Session")].value == 0
    assert cp._tx_started_at[1] == 1735689610


async def test_restored_start_requires_matching_transaction(meter):
    """Neither an invalid owner nor a different active ID can supply the start."""
    cp, _ = meter
    cp.on_meter_values(1, [_group("2025-01-01T00:00:00Z")], transaction_id=71)
    before = cp._tx_started_at[1]
    row = {"tx_id": 72, "started_at": 1735689610, "start_confirmed": True}
    cp._restore_session_start(0, row)
    cp._restore_session_start(2, {**row, "tx_id": 0})
    assert not cp._persisted_tx
    cp._restore_session_start(1, row)
    assert cp._tx_started_at[1] == before
    assert cp._meter_session_start(1) is None
    assert cp._tx_store_snapshot()["connectors"]["1"]["tx_id"] == 71
