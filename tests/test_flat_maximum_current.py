"""A Maximum Current entity controls one station ceiling, regardless of connectors."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.number import NumberExtraStoredData
from homeassistant.const import STATE_OK, UnitOfElectricCurrent
from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from ocpp.messages import CallError
from ocpp.v16.enums import Measurand
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.ocpp.const import (
    CONF_CPIDS,
    CONF_MAX_CURRENT,
    CONF_NUM_CONNECTORS,
    CONF_PORT,
    DOMAIN,
    ChargerSystemSettings,
)
from custom_components.ocpp.enums import (
    ConfigurationKey,
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
    Profiles,
)
from custom_components.ocpp.ocppv16 import ChargePoint as ChargePoint16
from custom_components.ocpp.ocppv201 import (
    ChargePoint as ChargePoint201,
    InventoryReport,
)

from .const import MOCK_CONFIG_CP_APPEND, MOCK_CONFIG_DATA
from .lifecycle_asserts import live_entity


@pytest.fixture
def flat_entry(hass):
    """Register a charger before platform setup so tests can seed its registry."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            **MOCK_CONFIG_DATA,
            CONF_PORT: 0,
            CONF_CPIDS: [
                {
                    "CP_flat": {
                        **MOCK_CONFIG_CP_APPEND,
                        CONF_MAX_CURRENT: 48,
                        CONF_NUM_CONNECTORS: 2,
                    }
                }
            ],
        },
        version=2,
        minor_version=2,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
async def setup_flat(hass, bypass_get_data, flat_entry):
    """Start the real integration and clean up any attached protocol object."""

    async def setup():
        assert await hass.config_entries.async_setup(flat_entry.entry_id)
        await hass.async_block_till_done()
        return hass.data[DOMAIN][flat_entry.entry_id]

    yield setup
    central = hass.data.get(DOMAIN, {}).get(flat_entry.entry_id)
    if central is not None:
        central.charge_points.clear()
        assert await hass.config_entries.async_unload(flat_entry.entry_id)


def _settings(entry):
    return entry.data[CONF_CPIDS][0]["CP_flat"]


def _configure(hass, entry, **changes):
    data = {**entry.data, CONF_CPIDS: [{"CP_flat": {**_settings(entry), **changes}}]}
    hass.config_entries.async_update_entry(entry, data=data)


def _register(hass, entry, uid, **kwargs):
    return er.async_get(hass).async_get_or_create(
        "number", DOMAIN, uid, config_entry=entry, **kwargs
    )


def _restore(hass, entity_id, value):
    data = NumberExtraStoredData(48, 0, 1, UnitOfElectricCurrent.AMPERE, value)
    mock_restore_cache_with_extra_data(
        hass, [(State(entity_id, str(value)), data.as_dict())]
    )


def _attach_protocol(hass, entry, central, protocol="1.6"):
    connection = SimpleNamespace(subprotocol=f"ocpp{protocol}")
    cls = ChargePoint16 if protocol == "1.6" else ChargePoint201
    cp = cls(
        "CP_flat",
        connection,
        hass,
        entry,
        central.settings,
        ChargerSystemSettings(**_settings(entry)),
    )
    cp.status = STATE_OK
    cp.num_connectors = 2
    cp._attr_supported_features = Profiles.SMART
    central.cpids["test_cpid"] = "CP_flat"
    central.charge_points["CP_flat"] = cp
    return cp


def _number(hass):
    return live_entity(hass, "number.test_cpid_maximum_current", "number")


@pytest.mark.parametrize("connectors", [1, 2])
async def test_one_master_on_station_device(hass, flat_entry, setup_flat, connectors):
    """Single and multi-connector chargers expose the same configured master."""
    _configure(hass, flat_entry, num_connectors=connectors)
    central = await setup_flat()
    registry = er.async_get(hass)
    numbers = [
        e
        for e in er.async_entries_for_config_entry(registry, flat_entry.entry_id)
        if e.domain == "number"
    ]
    assert len(numbers) == connectors + 1
    master = next(
        entry
        for entry in numbers
        if entry.unique_id == "number.ocpp.test_cpid.maximum_current"
    )
    expected_sessions = (
        {"number.ocpp.test_cpid.session_current_limit"}
        if connectors == 1
        else {
            f"number.ocpp.test_cpid.conn{connector}.session_current_limit"
            for connector in range(1, connectors + 1)
        }
    )
    assert {
        entry.unique_id for entry in numbers if entry is not master
    } == expected_sessions
    entity = _number(hass)
    device = dr.async_get(hass).async_get(master.device_id)
    assert (DOMAIN, "test_cpid") in device.identifiers
    assert entity.connector_id is None
    assert entity._op_connector_id == 0
    assert entity.native_value == entity.native_max_value == 48
    assert entity.native_min_value == 0
    assert entity.native_step == 1
    assert entity._confirmed_value is None
    assert not entity.available
    cp = _attach_protocol(hass, flat_entry, central)
    assert entity.available
    cp._attr_supported_features = Profiles.NONE
    assert not entity.available
    cp._attr_supported_features = Profiles.SMART
    cp.status = "init"
    assert not entity.available


@pytest.mark.parametrize("connectors", [1, 2])
async def test_cleanup_only_legacy_numbers_for_this_charger(
    hass, flat_entry, setup_flat, caplog, connectors
):
    """Clean all stale indices, names and disabled entries without overmatching."""
    _configure(hass, flat_entry, cpid="test.cpid", num_connectors=connectors)
    caplog.set_level(logging.INFO, logger="custom_components.ocpp")
    registry = er.async_get(hass)
    removed = [
        _register(
            hass,
            flat_entry,
            f"number.ocpp.test.cpid.conn{n}.maximum_current",
            suggested_object_id=f"custom_slider_{n}",
            disabled_by=er.RegistryEntryDisabler.USER if n == 2 else None,
        )
        for n in (1, 2, 3, 40)
    ]
    foreign_entry = MockConfigEntry(domain=DOMAIN)
    foreign_entry.add_to_hass(hass)
    kept = [
        _register(hass, flat_entry, "number.ocpp.testXcpid.conn1.maximum_current"),
        _register(
            hass, flat_entry, "number.ocpp.test.cpid_other.conn1.maximum_current"
        ),
        _register(hass, flat_entry, "number.ocpp.test.cpid.conn1.another_number"),
        _register(
            hass, flat_entry, "number.ocpp.test.cpid.conn1.maximum_current.extra"
        ),
        _register(hass, foreign_entry, "number.ocpp.test.cpid.conn5.maximum_current"),
        registry.async_get_or_create(
            "number",
            "other",
            "number.ocpp.test.cpid.conn6.maximum_current",
            config_entry=flat_entry,
        ),
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "number.ocpp.test.cpid.conn7.maximum_current",
            config_entry=flat_entry,
        ),
    ]
    await setup_flat()
    for entry in removed:
        assert registry.async_get(entry.entity_id) is None
        assert (
            sum(
                f"Removing stale connector-level entity {entry.entity_id};" in r.message
                for r in caplog.records
            )
            == 1
        )
    for entry in kept:
        assert registry.async_get(entry.entity_id) == entry


async def test_existing_master_survives_connector_reconfiguration(
    hass, flat_entry, setup_flat
):
    """Keep a renamed flat registry entry, its state and settings through 1 -> 2."""
    _configure(hass, flat_entry, num_connectors=1)
    existing = _register(
        hass,
        flat_entry,
        "number.ocpp.test_cpid.maximum_current",
        suggested_object_id="custom_station_limit",
    )
    existing = er.async_get(hass).async_update_entity(
        existing.entity_id, name="Site ceiling"
    )
    _restore(hass, existing.entity_id, 17)
    await setup_flat()
    entity = live_entity(hass, existing.entity_id, "number")
    assert entity.native_value == entity._confirmed_value == 17
    assert await hass.config_entries.async_unload(flat_entry.entry_id)
    _configure(hass, flat_entry, num_connectors=2)
    await setup_flat()
    reloaded = live_entity(hass, existing.entity_id, "number")
    assert reloaded is not entity
    assert reloaded.native_value == reloaded._confirmed_value == 17
    registry_entry = er.async_get(hass).async_get(existing.entity_id)
    assert registry_entry.id == existing.id
    assert registry_entry.name == "Site ceiling"


@pytest.mark.parametrize("renamed_connector", [False, True])
async def test_new_master_ignores_old_restore_data(
    hass, flat_entry, setup_flat, renamed_connector
):
    """Historical flat state and a renamed connector must never seed confirmation."""
    eid = "number.test_cpid_maximum_current"
    if renamed_connector:
        old = _register(
            hass,
            flat_entry,
            "number.ocpp.test_cpid.conn1.maximum_current",
            suggested_object_id="test_cpid_maximum_current",
        )
        assert old.entity_id == eid
    _restore(hass, eid, 9)
    central = await setup_flat()
    entity = _number(hass)
    assert entity.native_value == 48
    assert entity._confirmed_value is None
    cp = _attach_protocol(hass, flat_entry, central)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    cp.get_configuration = AsyncMock(
        side_effect=lambda key, match_key=False: (
            "Current"
            if key == ConfigurationKey.charging_schedule_allowed_charging_rate_unit
            else "3"
        )
    )
    await entity.async_set_native_value(18)
    central.charge_points.clear()
    assert await hass.config_entries.async_reload(flat_entry.entry_id)
    await hass.async_block_till_done()
    assert _number(hass).native_value == _number(hass)._confirmed_value == 18


@pytest.fixture
async def slider16(hass, flat_entry, setup_flat):
    """Attach a real 1.6 protocol object behind the real number and API."""
    central = await setup_flat()
    cp = _attach_protocol(hass, flat_entry, central)
    cp._active_tx = {1: 111, 2: 222}

    async def configuration(key, match_key=False):
        return (
            "Current"
            if key == ConfigurationKey.charging_schedule_allowed_charging_rate_unit
            else "3"
        )

    cp.get_configuration = AsyncMock(side_effect=configuration)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    return _number(hass), cp, central


async def test_slider16_sends_only_station_ceiling(slider16):
    """Acceptance sends one station profile, including when set to the maximum."""
    entity, cp, _ = slider16
    for limit in (16, 48):
        cp.call.reset_mock()
        await entity.async_set_native_value(limit)
        cp.call.assert_awaited_once()
        req = cp.call.call_args.args[0]
        assert cp.call.call_args.kwargs == {"suppress": False}
        assert req.connector_id == 0
        assert req.cs_charging_profiles == {
            "chargingProfileId": 1000,
            "stackLevel": 3,
            "chargingProfilePurpose": "ChargePointMaxProfile",
            "chargingProfileKind": "Relative",
            "chargingSchedule": {
                "chargingRateUnit": "A",
                "chargingSchedulePeriod": [{"startPeriod": 0, "limit": float(limit)}],
            },
        }
        assert entity.native_value == entity._confirmed_value == limit


@pytest.mark.parametrize(
    "failure", ["Rejected", "NotSupported", TimeoutError("no reply")]
)
@pytest.mark.parametrize("confirmed", [None, 24])
async def test_slider16_refusal_reverts_without_fallback(slider16, failure, confirmed):
    """Refusals preserve the last confirmed value and reason with active transactions."""
    entity, cp, _ = slider16
    entity._confirmed_value = confirmed
    if isinstance(failure, Exception):
        cp.call.side_effect = failure
    else:
        cp.call.return_value = SimpleNamespace(status=failure)
    with pytest.raises(HomeAssistantError) as exc:
        await entity.async_set_native_value(16)
    reason = (
        "the charger did not answer the station limit"
        if isinstance(failure, TimeoutError)
        else str(failure)
    )
    assert reason in str(exc.value.translation_placeholders["message"])
    assert entity.native_value == entity._confirmed_value == confirmed
    cp.call.assert_awaited_once()
    assert (
        cp.call.call_args.args[0].cs_charging_profiles["chargingProfilePurpose"]
        == "ChargePointMaxProfile"
    )


async def test_slider16_callerror_through_library(slider16):
    """Route a real CALLERROR through the OCPP queue and preserve the charger's reason."""
    entity, cp, _ = slider16
    sent = []

    async def send(frame):
        message = json.loads(frame)
        sent.append(message)
        response = CallError(
            message[1], "NotSupported", "station profile unsupported", {}
        )
        await cp.route_message(response.to_json())

    cp._connection.send = send
    cp.call = AsyncMock(wraps=ChargePoint16.call.__get__(cp))
    with pytest.raises(HomeAssistantError) as exc:
        await asyncio.wait_for(entity.async_set_native_value(16), timeout=2)
    assert "NotSupported" in exc.value.translation_placeholders["message"]
    assert (
        "station profile unsupported" in exc.value.translation_placeholders["message"]
    )
    assert len(sent) == 1
    assert sent[0][2] == "SetChargingProfile"
    assert cp.call.call_args.kwargs == {"suppress": False}
    assert entity.native_value is None


async def test_slider16_watt_only_conversion(slider16):
    """The station route retains the action's measured three-phase watt conversion."""
    entity, cp, _ = slider16
    cp.get_configuration = AsyncMock(side_effect=["Power", "3"])
    metric = cp._metrics[(1, Measurand.voltage.value)]
    metric.value = 240
    metric.extra_attr = {"L1": 240, "L2": 240, "L3": 240}
    await entity.async_set_native_value(16)
    schedule = cp.call.call_args.args[0].cs_charging_profiles["chargingSchedule"]
    assert schedule["chargingRateUnit"] == "W"
    assert schedule["chargingSchedulePeriod"] == [{"startPeriod": 0, "limit": 11520}]


async def test_station_without_smart_charging_sends_nothing(slider16):
    """The backend also guards unsupported chargers when called directly."""
    entity, cp, _ = slider16
    cp._attr_supported_features = Profiles.NONE
    with pytest.raises(HomeAssistantError, match="Smart charging"):
        await entity.async_set_native_value(16)
    cp.call.assert_not_awaited()
    cp.get_configuration.assert_not_awaited()
    assert entity.native_value is None


@pytest.mark.parametrize("connector", [None, 0, 2])
async def test_service_fails_when_the_station_ceiling_is_refused(slider16, connector):
    """The action sends only the station ceiling, and a refusal fails it."""
    _, cp, central = slider16
    cp.call.side_effect = [SimpleNamespace(status="Rejected")]
    data = {"devid": "test_cpid", "limit_amps": 16}
    if connector is not None:
        data["conn_id"] = connector
    with pytest.raises(HomeAssistantError, match="ChargePointMaxProfile: Rejected"):
        await central.handle_set_charge_rate(SimpleNamespace(data=data))
    requests = [c.args[0] for c in cp.call.call_args_list]
    assert [
        (r.connector_id, r.cs_charging_profiles["chargingProfilePurpose"])
        for r in requests
    ] == [(0, "ChargePointMaxProfile")]


async def test_service_fails_on_a_refused_custom_profile(slider16):
    """A custom profile the charger rejects fails the action too."""
    _, cp, central = slider16
    cp.call.side_effect = [SimpleNamespace(status="Rejected")]
    profile = {
        "chargingProfileId": 9001,
        "stackLevel": 1,
        "chargingProfilePurpose": "TxDefaultProfile",
        "chargingProfileKind": "Relative",
        "chargingSchedule": {
            "chargingRateUnit": "A",
            "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 10}],
        },
    }
    data = {"devid": "test_cpid", "conn_id": 1, "custom_profile": profile}
    with pytest.raises(HomeAssistantError) as err:
        await central.handle_set_charge_rate(SimpleNamespace(data=data))
    assert err.value.translation_placeholders["message"] == "custom profile: Rejected"


@pytest.mark.parametrize(
    "limit,status",
    [
        (16, "Accepted"),
        (16, "Rejected"),
        (48, "Accepted"),
        (48, "Rejected"),
        (48, "Unknown"),
    ],
)
async def test_slider201_uses_existing_station_path(
    hass, flat_entry, setup_flat, limit, status
):
    """The new hook retains EVSE 0, the configured clear threshold and refusals."""
    central = await setup_flat()
    cp = _attach_protocol(hass, flat_entry, central, "2.0.1")
    # A cached report keeps the on-use refresh out of the counted traffic.
    cp._inventory = InventoryReport()
    cp.call = AsyncMock(
        return_value=SimpleNamespace(status=status, status_info="charger reason")
    )
    entity = _number(hass)
    entity._confirmed_value = 24
    if status == "Rejected":
        with pytest.raises(HomeAssistantError):
            await entity.async_set_native_value(limit)
        assert entity.native_value == 24
    else:
        await entity.async_set_native_value(limit)
        assert entity.native_value == limit
    cp.call.assert_awaited_once()
    req = cp.call.call_args.args[0]
    if limit < 48:
        assert req.evse_id == 0
        assert (
            req.charging_profile["charging_profile_purpose"]
            == "ChargingStationMaxProfile"
        )
    else:
        assert type(req).__name__ == "ClearChargingProfile"
        assert req.charging_profile_criteria == {
            "charging_profile_purpose": "ChargingStationMaxProfile"
        }


@pytest.mark.parametrize(
    ("connectors", "stale_uids", "expected_session_uids"),
    [
        (
            1,
            (
                "number.ocpp.test_cpid.conn1.session_current_limit",
                "number.ocpp.test_cpid.conn2.session_current_limit",
            ),
            {"number.ocpp.test_cpid.session_current_limit"},
        ),
        (
            2,
            ("number.ocpp.test_cpid.session_current_limit",),
            {
                "number.ocpp.test_cpid.conn1.session_current_limit",
                "number.ocpp.test_cpid.conn2.session_current_limit",
            },
        ),
    ],
)
async def test_session_entities_follow_connector_topology_without_orphans(
    hass,
    flat_entry,
    setup_flat,
    connectors,
    stale_uids,
    expected_session_uids,
):
    """Discovery-driven one/many transitions remove the obsolete entity shape."""
    _configure(hass, flat_entry, num_connectors=connectors)
    registry = er.async_get(hass)
    stale = [_register(hass, flat_entry, uid) for uid in stale_uids]
    foreign = _register(
        hass, flat_entry, "number.ocpp.other.conn1.session_current_limit"
    )

    await setup_flat()

    assert all(registry.async_get(entry.entity_id) is None for entry in stale)
    assert registry.async_get(foreign.entity_id) == foreign
    session_uids = {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(registry, flat_entry.entry_id)
        if entry.platform == DOMAIN
        and entry.domain == "number"
        and entry.unique_id.endswith("session_current_limit")
        and ".test_cpid." in entry.unique_id
    }
    assert session_uids == expected_session_uids


async def test_session_entities_follow_a_malformed_or_oversized_connector_count(
    hass, flat_entry, setup_flat, caplog
):
    """A bad count falls back to one entity; a count over the cap stops at it."""
    _configure(hass, flat_entry, num_connectors="many")
    await setup_flat()
    registry = er.async_get(hass)
    session_uids = {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(registry, flat_entry.entry_id)
        if "session_current_limit" in entry.unique_id
    }
    assert session_uids == {"number.ocpp.test_cpid.session_current_limit"}

    await hass.config_entries.async_unload(flat_entry.entry_id)
    _configure(hass, flat_entry, num_connectors=12)
    await setup_flat()
    session_uids = {
        entry.unique_id
        for entry in er.async_entries_for_config_entry(registry, flat_entry.entry_id)
        if "conn" in entry.unique_id and "session_current_limit" in entry.unique_id
    }
    assert len(session_uids) == 10
    assert "limited to connectors 1..10" in caplog.text


def _session_number(hass):
    return live_entity(hass, "number.test_cpid_session_current_limit", "number")


def _charging(cp, connector: int, transaction_id: int | None) -> None:
    cp._metrics[(connector, cstat.status_connector)].value = "Charging"
    cp._metrics[(connector, csess.transaction_id)].value = transaction_id
    if transaction_id:
        cp._active_tx[connector] = transaction_id
    else:
        cp._active_tx.pop(connector, None)


async def test_session_entity_follows_the_displayed_transaction(
    hass, flat_entry, setup_flat, monkeypatch
):
    """Available while a transaction is displayed; the value is what was accepted."""
    from ocpp.v16.enums import ChargingProfileStatus

    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    assert not entity.available
    assert entity.native_value is None

    cp = _attach_protocol(hass, flat_entry, central)
    assert not entity.available  # no transaction displayed yet
    _charging(cp, 1, 55)
    assert entity.available
    assert entity.native_value is None
    assert entity.extra_state_attributes["transaction_id"] == "55"
    assert entity.extra_state_attributes["profile_id"] == 3001

    sent = []

    async def configuration(key, match_key=False):
        if key == ConfigurationKey.charging_schedule_allowed_charging_rate_unit:
            return "Current"
        if key == ConfigurationKey.charge_profile_max_stack_level:
            return "8"
        return None

    async def accept(request):
        sent.append(request)
        return SimpleNamespace(status=ChargingProfileStatus.accepted)

    monkeypatch.setattr(cp, "get_configuration", configuration)
    monkeypatch.setattr(cp, "call", accept)

    await entity.async_set_native_value(10)
    assert entity.native_value == 10
    assert (
        hass.states.get(entity.entity_id).attributes["profile_purpose"] == "TxProfile"
    )
    profile = sent[-1].cs_charging_profiles
    assert sent[-1].connector_id == 1
    assert profile["chargingProfileId"] == 3001
    assert profile["stackLevel"] == 8
    assert profile["transactionId"] == 55
    assert profile["chargingProfilePurpose"] == "TxProfile"
    assert profile["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"] == 10.0

    async def reject(request):
        sent.append(request)
        return SimpleNamespace(status=ChargingProfileStatus.rejected)

    monkeypatch.setattr(cp, "call", reject)
    with pytest.raises(HomeAssistantError, match="rejected"):
        await entity.async_set_native_value(6)
    assert entity.native_value == 10  # back to the last accepted value

    monkeypatch.setattr(cp, "call", accept)
    # The maximum is a limit like any other: a profile is sent, nothing cleared.
    await entity.async_set_native_value(entity.native_max_value)
    assert type(sent[-1]).__name__ == "SetChargingProfile"
    profile = sent[-1].cs_charging_profiles
    assert profile["chargingProfileId"] == 3001
    assert profile["transactionId"] == 55
    period = profile["chargingSchedule"]["chargingSchedulePeriod"][0]
    assert period["limit"] == float(entity.native_max_value)
    assert entity.native_value == entity.native_max_value

    await entity.async_set_native_value(12)
    assert entity.native_value == 12
    _charging(cp, 1, 56)  # the charger moved on: that profile died with 55
    assert entity.native_value is None
    assert entity.available
    _charging(cp, 1, None)
    assert not entity.available
    with pytest.raises(HomeAssistantError, match="no active transaction"):
        await entity.async_set_native_value(8)


async def test_session_entity_reports_charger_errors_and_reverts(
    hass, flat_entry, setup_flat, monkeypatch
):
    """A timeout or a transport failure surfaces as an error, value kept."""
    from ocpp.v16.enums import ChargingProfileStatus

    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central)
    _charging(cp, 1, 55)

    async def configuration(key, match_key=False):
        return "Current" if "Unit" in str(key) else "3"

    async def accept(_request):
        return SimpleNamespace(status=ChargingProfileStatus.accepted)

    monkeypatch.setattr(cp, "get_configuration", configuration)
    monkeypatch.setattr(cp, "call", accept)
    await entity.async_set_native_value(9)
    assert entity.native_value == 9

    async def timeout(_request):
        raise TimeoutError("no reply")

    monkeypatch.setattr(cp, "call", timeout)
    with pytest.raises(HomeAssistantError, match="did not answer"):
        await entity.async_set_native_value(7)
    assert entity.native_value == 9

    monkeypatch.setattr(cp, "call", accept)
    await entity.async_set_native_value(11)

    async def broken(_request):
        raise RuntimeError("socket closed")

    monkeypatch.setattr(cp, "call", broken)
    with pytest.raises(HomeAssistantError, match="failed"):
        await entity.async_set_native_value(5)
    assert entity.native_value == 11


async def test_session_entity_error_paths_and_ordering(
    hass, flat_entry, setup_flat, monkeypatch
):
    """Generic failures, a False reply, a no-op revert, and strict ordering."""
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    from custom_components.ocpp.const import DATA_UPDATED

    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central)
    _charging(cp, 1, 55)

    # A dispatcher payload that is not a collection still refreshes the entity.
    async_dispatcher_send(hass, DATA_UPDATED, 5)
    await hass.async_block_till_done()

    async def explode(_id, _connector, _value):
        raise RuntimeError("boom")

    monkeypatch.setattr(central, "set_session_charge_rate_amps", explode)
    with pytest.raises(HomeAssistantError):
        await entity.async_set_native_value(10)
    assert entity.native_value is None

    async def refused(_id, _connector, _value):
        return False

    monkeypatch.setattr(central, "set_session_charge_rate_amps", refused)
    with pytest.raises(HomeAssistantError, match="did not accept"):
        await entity.async_set_native_value(10)
    assert entity.native_value is None

    async def accepted(_id, _connector, _value):
        return True

    monkeypatch.setattr(central, "set_session_charge_rate_amps", accepted)
    await entity.async_set_native_value(10)
    assert entity.native_value == 10
    monkeypatch.setattr(central, "set_session_charge_rate_amps", refused)
    with pytest.raises(HomeAssistantError):
        await entity.async_set_native_value(10)  # same target: nothing to revert
    assert entity.native_value == 10

    # A set spends its first round trips in capability discovery, so a request
    # asked for just behind it must wait its turn rather than overtake it.
    calls = []
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def gated(_id, _connector, value):
        calls.append(value)
        if value == 6:
            first_started.set()
            await release_first.wait()
        return True

    monkeypatch.setattr(central, "set_session_charge_rate_amps", gated)
    first = asyncio.create_task(entity.async_set_native_value(6))
    await first_started.wait()
    second = asyncio.create_task(entity.async_set_native_value(entity.native_max_value))
    await asyncio.sleep(0)
    assert calls == [6]  # the second request has not been sent yet
    release_first.set()
    await first
    await second
    assert calls == [6, entity.native_max_value]
    assert entity.native_value == entity.native_max_value  # the later one stands


async def test_session_entity_shows_the_first_request_while_pending(
    hass, flat_entry, setup_flat, monkeypatch
):
    """The optimistic value is visible from the first request of a transaction."""
    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central)
    _charging(cp, 1, 55)
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated(_id, _connector, _value):
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(central, "set_session_charge_rate_amps", gated)
    task = asyncio.create_task(entity.async_set_native_value(9))
    await started.wait()
    assert entity.native_value == 9
    assert hass.states.get(entity.entity_id).state == "9.0"
    release.set()
    await task
    assert entity.native_value == 9


async def test_session_entity_forgets_a_confirmation_after_a_boot(
    hass, flat_entry, setup_flat, monkeypatch
):
    """A reused transaction id after a BootNotification is a new transaction."""
    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central, protocol="2.0.1")
    cp._active_tx = {}
    cp._metrics[(1, cstat.status_connector)].value = "Charging"
    cp._metrics[(1, csess.transaction_id)].value = "same"

    async def accepted(_id, _connector, _value):
        return True

    monkeypatch.setattr(central, "set_session_charge_rate_amps", accepted)
    await entity.async_set_native_value(6)
    assert entity.native_value == 6
    assert entity.extra_state_attributes["charger_generation"] == 0

    cp.triggered_boot_notification = True  # keep the boot's side effects quiet
    cp._register_boot_notification()
    assert entity.extra_state_attributes["charger_generation"] == 1
    assert entity.native_value is None  # same id, new charger generation
    assert entity.extra_state_attributes["transaction_id"] == "same"

    await entity.async_set_native_value(7)
    assert entity.native_value == 7


def _restore_session(hass, value, attributes):
    entity_id = "number.test_cpid_session_current_limit"
    data = NumberExtraStoredData(48, 0, 1, UnitOfElectricCurrent.AMPERE, value)
    mock_restore_cache_with_extra_data(
        hass, [(State(entity_id, str(value), attributes), data.as_dict())]
    )


async def test_default_profile_session_entity_needs_no_transaction(
    hass, flat_entry, setup_flat, monkeypatch
):
    """With the option on, the slider writes a connector TxDefaultProfile."""
    from ocpp.v16.enums import ChargingProfileStatus

    from custom_components.ocpp.number import SessionDefaultLimitNumber

    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    central = await setup_flat()
    entity = _session_number(hass)
    assert isinstance(entity, SessionDefaultLimitNumber)
    assert not entity.available
    assert entity.native_value is None

    cp = _attach_protocol(hass, flat_entry, central)
    assert entity.available  # no transaction, connector status unknown
    assert entity.extra_state_attributes == {
        "profile_purpose": "TxDefaultProfile",
        "profile_id": 2001,
        "confirmed_current": None,
    }

    sent = []

    async def configuration(key, match_key=False):
        if key == ConfigurationKey.charging_schedule_allowed_charging_rate_unit:
            return "Current"
        if key == ConfigurationKey.charge_profile_max_stack_level:
            return "5"
        return None

    async def accept(request):
        sent.append(request)
        return SimpleNamespace(status=ChargingProfileStatus.accepted)

    monkeypatch.setattr(cp, "get_configuration", configuration)
    monkeypatch.setattr(cp, "call", accept)

    await entity.async_set_native_value(10)
    assert entity.native_value == 10
    assert sent[-1].connector_id == 1
    profile = sent[-1].cs_charging_profiles
    assert profile["chargingProfileId"] == 2001
    assert profile["stackLevel"] == 5
    assert profile["chargingProfilePurpose"] == "TxDefaultProfile"
    assert "transactionId" not in profile
    assert profile["chargingSchedule"]["chargingSchedulePeriod"][0]["limit"] == 10.0
    assert hass.states.get(entity.entity_id).attributes["profile_purpose"] == (
        "TxDefaultProfile"
    )

    # The profile outlives transactions, so the value does too.
    _charging(cp, 1, 55)
    assert entity.native_value == 10
    _charging(cp, 1, None)
    assert entity.native_value == 10
    assert entity.available

    async def not_supported(request):
        sent.append(request)
        return SimpleNamespace(status="NotSupported")

    monkeypatch.setattr(cp, "call", not_supported)
    with pytest.raises(HomeAssistantError, match="NotSupported"):
        await entity.async_set_native_value(6)
    assert entity.native_value == 10  # back to the last accepted value
    assert entity.extra_state_attributes["confirmed_current"] == 10

    cp._attr_supported_features = 0
    assert not entity.available


async def test_default_profile_session_entity_works_on_201(
    hass, flat_entry, setup_flat, monkeypatch
):
    """On 2.0.1 the slider is available without a transaction and sets the EVSE default."""
    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central, protocol="2.0.1")
    cp._inventory = InventoryReport(
        evse_count=1,
        connector_count=[1],
        charging_rate_units=frozenset({"A"}),
        profile_stack_level=3,
    )
    cp._build_connector_map()
    assert entity.available
    sent = []

    async def accept(request):
        sent.append(request)
        return SimpleNamespace(status="Accepted")

    monkeypatch.setattr(cp, "call", accept)
    await entity.async_set_native_value(12)
    assert entity.native_value == 12
    assert sent[-1].evse_id == 1
    profile = sent[-1].charging_profile
    assert (profile["id"], profile["stack_level"]) == (2001, 3)
    assert profile["charging_profile_purpose"] == "TxDefaultProfile"


async def test_default_profile_session_entity_waits_for_the_evse_mapping_on_201(
    hass, flat_entry, setup_flat, monkeypatch
):
    """No persistent profile goes to a guessed EVSE before the charger names it."""
    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central, protocol="2.0.1")
    cp.post_connect_success = True
    cp.num_connectors = 1
    # Capabilities without connector topology: no mapping can be built yet.
    cp._inventory = InventoryReport(
        charging_rate_units=frozenset({"A"}), profile_stack_level=3
    )
    cp._inventory_mapping_pending = False
    sent = []

    async def accept(request):
        sent.append(request)
        return SimpleNamespace(status="Accepted")

    monkeypatch.setattr(cp, "call", accept)
    assert not entity.available
    with pytest.raises(HomeAssistantError, match="which EVSE connector 1 is on"):
        await entity.async_set_native_value(6)
    assert sent == []
    assert entity.native_value is None

    # The first reported pair becomes logical connector 1.
    cp.on_status_notification("2026-10-04T00:00:00Z", "Available", 2, 1)
    assert entity.available
    await entity.async_set_native_value(6)
    assert sent[-1].evse_id == 2
    assert entity.native_value == 6


@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({"profile_purpose": "TxDefaultProfile"}, 12),
        ({"transaction_id": "55", "profile_id": 3001}, None),
        ({"profile_purpose": "TxProfile", "transaction_id": "55"}, None),
        ({}, None),
    ],
)
async def test_default_profile_session_entity_restores_only_its_own_value(
    hass, flat_entry, setup_flat, attributes, expected
):
    """The charger keeps a default profile; a transaction-bound value has ended."""
    _restore_session(hass, 12, attributes)
    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    await setup_flat()
    entity = _session_number(hass)
    assert entity.native_value == expected
    assert entity.extra_state_attributes["confirmed_current"] == expected


async def test_default_profile_session_entity_ignores_an_unknown_restored_value(
    hass, flat_entry, setup_flat
):
    """A restored state with no number stays unknown."""
    _restore_session(hass, None, {"profile_purpose": "TxDefaultProfile"})
    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    await setup_flat()
    assert _session_number(hass).native_value is None


async def test_default_profile_session_entity_saves_only_what_was_accepted(
    hass, flat_entry, setup_flat, monkeypatch
):
    """A request in flight is never saved as a limit, and a cancel reverts it."""
    _configure(hass, flat_entry, num_connectors=1, session_limit_default_profile=True)
    central = await setup_flat()
    entity = _session_number(hass)
    _attach_protocol(hass, flat_entry, central)

    async def accepted(_id, _connector, _value):
        return True

    monkeypatch.setattr(central, "set_session_default_charge_rate_amps", accepted)
    await entity.async_set_native_value(32)

    started = asyncio.Event()

    async def stalled(_id, _connector, _value):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(central, "set_session_default_charge_rate_amps", stalled)
    task = asyncio.create_task(entity.async_set_native_value(6))
    await started.wait()
    assert entity.native_value == 6  # optimistic display
    assert entity.extra_restore_state_data.native_value == 32
    assert entity.extra_state_attributes["confirmed_current"] == 32

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert entity.native_value == 32
    assert hass.states.get(entity.entity_id).state == "32.0"


@pytest.mark.parametrize("queue", ["entity", "ocpp"])
@pytest.mark.parametrize(
    "change",
    [
        "stop",
        "replace",
        "reconnect",
        "boot",
        "held",
        "reuse",
        "initialize",
        "retiring",
        "cancel",
        "mismatch",
    ],
)
async def test_queued_session_limit_stays_with_its_session(
    hass, flat_entry, setup_flat, queue, change
):
    """Neither queue may transfer a waiting limit to another session."""
    from ocpp.messages import CallResult

    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    cp = _attach_protocol(hass, flat_entry, central)
    _charging(cp, 1, 55)
    if change != "initialize":
        cp._tx_started_at[1] = 100
    cp._rate_units = (True, True)
    cp._max_stack_level = 2
    frames = []

    async def send(message):
        _, key, action, payload = json.loads(message)
        frames.append((action, payload))
        cp._response_queue.put_nowait(CallResult(key, {"status": "Accepted"}))

    cp._connection.send = send
    waiting = asyncio.Event()

    class Queue(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    lock = Queue()
    if queue == "entity":
        entity._operation_lock = lock
    else:
        cp._call_lock = lock
    async with asyncio.timeout(3):
        async with lock:
            pending = asyncio.create_task(entity.async_set_native_value(8))
            await waiting.wait()
            if change == "stop":
                _charging(cp, 1, None)
            elif change == "replace":
                _charging(cp, 1, 56)
            elif change == "reconnect":
                cp._connection = SimpleNamespace(**vars(cp._connection))
            elif change == "retiring":
                cp._reconnect_token = object()
            elif change == "mismatch":
                cp._active_tx[1] = 56
            elif change == "cancel":
                pending.cancel()
            elif change == "boot":
                cp.charger_generation += 1
            elif change == "held":
                cp._tx_indeterminate.add(1)
            elif change == "initialize":
                cp._ensure_session_start(1, 55)
                assert cp._tx_started_at[1] is not None
            else:
                cp._tx_started_at[1] = 200
        if change == "initialize":
            await pending
            assert not cp._send_checks
            assert len(frames) == 1
            action, payload = frames[0]
            assert action == "SetChargingProfile"
            assert payload["connectorId"] == 1
            assert payload["csChargingProfiles"]["transactionId"] == 55
            assert entity.native_value == 8
            return
        error = asyncio.CancelledError if change == "cancel" else HomeAssistantError
        with pytest.raises(error):
            await pending
    assert not cp._send_checks
    assert frames == []
    assert entity.native_value is None

    cp._tx_indeterminate.clear()
    _charging(cp, 1, 57)
    await entity.async_set_native_value(9)
    assert len(frames) == 1
    action, payload = frames[0]
    assert action == "SetChargingProfile"
    assert payload["connectorId"] == 1
    assert payload["csChargingProfiles"]["transactionId"] == 57
    assert entity.native_value == 9


async def test_queued_session_limit_rejects_replaced_charger(
    hass, flat_entry, setup_flat
):
    """A rebuilt charger with the same name and transaction is a different target."""
    _configure(hass, flat_entry, num_connectors=1)
    central = await setup_flat()
    entity = _session_number(hass)
    original = _attach_protocol(hass, flat_entry, central)
    _charging(original, 1, 55)
    async with entity._operation_lock:
        pending = asyncio.create_task(entity.async_set_native_value(8))
        await asyncio.sleep(0)
        replacement = _attach_protocol(hass, flat_entry, central)
        _charging(replacement, 1, 55)
        replacement.set_session_limit = AsyncMock(return_value=True)
    with pytest.raises(HomeAssistantError, match="Charger changed"):
        await pending
    replacement.set_session_limit.assert_not_awaited()
    assert entity.native_value is None
