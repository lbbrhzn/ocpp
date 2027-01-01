"""Exercise remote starts and session limits from the HA action to the OCPP wire."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace

from homeassistant.exceptions import HomeAssistantError
from ocpp.messages import CallError, CallResult
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
import voluptuous as vol
from websockets.protocol import State

from custom_components.ocpp import _register_domain_services
from custom_components.ocpp.api import CentralSystem
from custom_components.ocpp.const import DOMAIN, ChargerSystemSettings
from custom_components.ocpp.enums import HAChargerSession, Profiles
from custom_components.ocpp.ocppv16 import ChargePoint as V16
from custom_components.ocpp.ocppv201 import ChargePoint as V201, InventoryReport

from custom_components.ocpp.switch import SWITCHES, ChargePointSwitch

from .const import MOCK_CONFIG_DATA
from .test_v16_transaction_identity import _meter_values


@pytest.fixture
def station(hass):
    """Attach a charge point to HA and simulate only its transport."""
    entry = MockConfigEntry(domain=DOMAIN, data=deepcopy(MOCK_CONFIG_DATA))
    entry.add_to_hass(hass)
    central = CentralSystem(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = central
    _register_domain_services(hass)

    def attach(version=V16):
        frames = []
        conn = SimpleNamespace(
            state=State.OPEN,
            subprotocol="ocpp2.0.1" if version is V201 else "ocpp1.6",
            config_reply=None,
        )
        settings = ChargerSystemSettings("garage", 32, 60, 60, "", False, False, False)
        cp = version("CP", conn, hass, entry, central.settings, settings)
        cp._attr_supported_features = Profiles.SMART
        cp._rate_units = (True, True)
        cp._max_stack_level = 2
        cp.num_connectors = 2
        central.cpids["garage"] = "CP"
        central.charge_points["CP"] = cp

        async def send(message):
            _, key, action, payload = json.loads(message)
            frames.append((action, payload))
            if action == "GetConfiguration" and conn.config_reply is not None:
                response = CallResult(key, conn.config_reply)
            elif conn.reply is None:
                raise TimeoutError
            elif conn.reply == "error":
                response = CallError(key, "NotSupported", "Start refused", {})
            else:
                response = CallResult(key, {"status": conn.reply})
            cp._response_queue.put_nowait(response)

        conn.send = send

        async def start(reply="Accepted", **data):
            conn.reply = reply
            return await hass.services.async_call(
                DOMAIN,
                "start_transaction",
                {"devid": "garage", **data},
                blocking=True,
            )

        return cp, start, frames

    return attach


@pytest.mark.parametrize(
    ("data", "unit", "value", "extra"),
    [
        ({"limit_watts": 6900}, "W", 6900, {}),
        ({"limit_amps": "10.5", "duration": "60"}, "A", 10.5, {"duration": 60}),
    ],
)
async def test_start_profile(station, data, unit, value, extra):
    """Omit the transaction id and include duration only when requested."""
    cp, start, frames = station()
    await start(conn_id=2, **data)
    assert frames == [
        (
            "RemoteStartTransaction",
            {
                "idTag": cp._remote_id_tag,
                "connectorId": 2,
                "chargingProfile": {
                    "chargingProfileId": 4002,
                    "stackLevel": 0,
                    "chargingProfileKind": "Relative",
                    "chargingProfilePurpose": "TxProfile",
                    "chargingSchedule": {
                        "chargingRateUnit": unit,
                        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": value}],
                        **extra,
                    },
                },
            },
        )
    ]


async def test_plain_start(station):
    """An explicit start without limits works even without Smart Charging."""
    cp, start, frames = station()
    cp._attr_supported_features = Profiles.NONE
    await start()
    assert frames == [
        ("RemoteStartTransaction", {"idTag": cp._remote_id_tag, "connectorId": 1})
    ]


@pytest.mark.parametrize("three_phase", [False, True])
async def test_refuse_watts_on_amps_only(station, three_phase):
    """Refuse limit_watts when the charger only reports amp support."""
    cp, start, frames = station()
    cp.settings.three_phase_supply = three_phase
    cp._rate_units = (True, False)
    with pytest.raises(
        HomeAssistantError,
        match=(
            r"^This charger does not report support for limits in watts; "
            r"use limit_amps instead$"
        ),
    ):
        await start(limit_watts=6900)
    assert not frames


@pytest.mark.parametrize("three_phase", [False, True])
@pytest.mark.parametrize(
    "config_reply",
    [
        {"configurationKey": []},
        {
            "configurationKey": [],
            "unknownKey": ["ChargingScheduleAllowedChargingRateUnit"],
        },
        {
            "configurationKey": [
                {
                    "key": "ChargingScheduleAllowedChargingRateUnit",
                    "readonly": True,
                    "value": "Bogus",
                }
            ]
        },
    ],
    ids=["no_answer", "unknown_key", "unknown_unit"],
)
async def test_refuse_watts_when_units_unreported_or_unknown(
    station, three_phase, config_reply
):
    """Refuse limit_watts without sending a start when watt support is not reported."""
    cp, start, frames = station()
    cp.settings.three_phase_supply = three_phase
    cp._rate_units = None
    cp._connection.config_reply = config_reply
    with pytest.raises(
        HomeAssistantError,
        match=(
            r"^This charger does not report support for limits in watts; "
            r"use limit_amps instead$"
        ),
    ):
        await start(limit_watts=6900)
    assert [action for action, _ in frames] == ["GetConfiguration"]


@pytest.mark.parametrize(
    "units", [(False, True), (True, True)], ids=["watts_only", "both"]
)
@pytest.mark.parametrize("three_phase", [False, True])
async def test_accept_watts_when_supported(station, units, three_phase):
    """Send exact watts on watts-only and dual-unit chargers."""
    cp, start, frames = station()
    cp.settings.three_phase_supply = three_phase
    cp._rate_units = units
    await start(limit_watts=6900)
    assert len(frames) == 1
    schedule = frames[0][1]["chargingProfile"]["chargingSchedule"]
    assert (
        schedule["chargingRateUnit"],
        schedule["chargingSchedulePeriod"][0]["limit"],
    ) == ("W", 6900)


async def test_units_read_by_key(station):
    """A reply that lists another key first does not hide watt support."""
    cp, start, frames = station()
    cp._rate_units = None
    cp._connection.config_reply = {
        "configurationKey": [
            {"key": "HeartbeatInterval", "readonly": False, "value": "60"},
            {
                "key": "ChargingScheduleAllowedChargingRateUnit",
                "readonly": True,
                "value": "Current,Power",
            },
        ]
    }
    await start(limit_watts=6900)
    action, payload = frames[-1]
    assert action == "RemoteStartTransaction"
    schedule = payload["chargingProfile"]["chargingSchedule"]
    assert schedule["chargingRateUnit"] == "W"
    assert schedule["chargingSchedulePeriod"][0]["limit"] == 6900


async def test_stack_level_read_by_key(station):
    """A reply that lists another key first does not set the stack level."""
    cp, _, frames = station()
    cp._max_stack_level = None
    cp._connection.reply = "Accepted"
    cp._connection.config_reply = {
        "configurationKey": [
            {"key": "HeartbeatInterval", "readonly": False, "value": "60"},
            {"key": "ChargeProfileMaxStackLevel", "readonly": True, "value": "3"},
        ]
    }
    assert await cp.set_charge_rate(limit_amps=10)
    action, payload = frames[-1]
    assert action == "SetChargingProfile"
    assert payload["csChargingProfiles"]["stackLevel"] == 3


@pytest.mark.parametrize("three_phase", [False, True])
async def test_refuse_amps_on_watts_only(station, three_phase):
    """Refuse limit_amps with nothing sent on a watts-only charger."""
    cp, start, frames = station()
    cp.settings.three_phase_supply = three_phase
    cp._rate_units = (False, True)
    with pytest.raises(
        HomeAssistantError,
        match=(
            r"^This charger does not report support for limits in amps; "
            r"use limit_watts instead$"
        ),
    ):
        await start(limit_amps=10)
    assert not frames


@pytest.mark.parametrize(
    ("rate_units", "config_reply"),
    [
        ((True, False), None),
        ((True, True), None),
        (
            None,
            {
                "configurationKey": [
                    {
                        "key": "ChargingScheduleAllowedChargingRateUnit",
                        "readonly": True,
                        "value": "Bogus",
                    }
                ]
            },
        ),
        (
            None,
            {
                "configurationKey": [],
                "unknownKey": ["ChargingScheduleAllowedChargingRateUnit"],
            },
        ),
        (None, {"configurationKey": []}),
    ],
    ids=["amps_only", "both", "unknown_unit", "unknown_key", "no_answer"],
)
async def test_accept_amps_when_supported_or_unknown(station, rate_units, config_reply):
    """Send exact amps on amps-only, dual-unit and unknown-unit chargers."""
    cp, start, frames = station()
    cp._rate_units = rate_units
    cp._connection.config_reply = config_reply
    await start(limit_amps=10.5)
    starts = [
        payload for action, payload in frames if action == "RemoteStartTransaction"
    ]
    assert len(starts) == 1
    schedule = starts[0]["chargingProfile"]["chargingSchedule"]
    assert (
        schedule["chargingRateUnit"],
        schedule["chargingSchedulePeriod"][0]["limit"],
    ) == ("A", 10.5)


@pytest.mark.parametrize(
    "data",
    [
        {"limit_amps": 10, "limit_watts": 6900},
        {"duration": 60},
        {"duration": 0, "limit_amps": 10},
        {"duration": 1.5, "limit_watts": 6900},
        {"conn_id": 0},
        {"conn_id": 1.5},
        {"limit_amps": False},
        {"limit_watts": True},
        {"limit_amps": 0},
        {"limit_watts": -1},
        {"limit_amps": float("inf")},
        {"limit_amps": float("nan")},
        {"limit_amps": 1.23},
        {"limit_watt": 6900},
        {"limit_amps": None},
        {"devid": " "},
    ],
)
async def test_invalid_start(station, data):
    """Malformed inputs cannot trigger an unrestricted start."""
    _, start, frames = station()
    with pytest.raises(vol.Invalid):
        await start(**data)
    assert not frames


@pytest.mark.parametrize("reply", ["Rejected", "error", None])
async def test_no_retry(station, reply):
    """The action must fail, even on a CALLERROR or timeout."""
    _, start, frames = station()
    with pytest.raises(HomeAssistantError):
        await start(reply, limit_amps=10)
    assert len(frames) == 1
    assert "chargingProfile" in frames[0][1]


async def test_unsupported(station):
    """No frames when the protocol or smart charging is unsupported."""
    cp, start, frames = station()
    cp._attr_supported_features = Profiles.NONE
    with pytest.raises(HomeAssistantError, match="Smart charging"):
        await start(limit_amps=10)
    assert not frames
    _, start, frames = station(V201)
    with pytest.raises(HomeAssistantError, match="OCPP 1.6"):
        await start(limit_watts=6900)
    assert not frames


async def test_adjust_after_start(station):
    """Keep the slider's id, transaction binding and higher priority."""
    cp, start, frames = station()
    await start(limit_amps=10)
    cp._metrics[(1, HAChargerSession.transaction_id)].value = 42
    await cp.set_session_limit(1, 8)
    assert [action for action, _ in frames] == [
        "RemoteStartTransaction",
        "SetChargingProfile",
    ]
    initial = frames[0][1]["chargingProfile"]
    adjusted = frames[1][1]["csChargingProfiles"]
    assert initial["chargingProfileId"] == 4001
    assert adjusted["chargingProfileId"] == 3001
    assert adjusted["transactionId"] == 42
    assert adjusted["stackLevel"] > initial["stackLevel"]


def _watch_send_queue(cp):
    """Signal when a request is waiting for the real send lock."""
    waiting = asyncio.Event()

    class Queue(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    cp._call_lock = Queue()
    return waiting


@pytest.mark.parametrize("limit", [None, 6900])
@pytest.mark.parametrize("change", ["socket", "reconnect", "boot", "offline", "cancel"])
async def test_stale_remote_start(station, limit, change):
    """Never carry an unsent start over to a different charger connection."""
    cp, _, frames = station()
    cp._connection.reply = "Accepted"
    waiting = _watch_send_queue(cp)
    async with asyncio.timeout(4):
        async with cp._call_lock:
            pending = asyncio.create_task(cp.start_transaction(1, limit_watts=limit))
            await waiting.wait()
            if change == "socket":
                cp._connection = SimpleNamespace(**vars(cp._connection))
            elif change == "reconnect":
                cp._reconnect_token = object()
            elif change == "boot":
                cp.charger_generation += 1
            elif change == "offline":
                cp.status = "unavailable"
            else:
                pending.cancel()
        if change == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            with pytest.raises(HomeAssistantError, match="Remote start not sent"):
                await pending
    assert not frames
    assert not cp._send_checks


@pytest.mark.parametrize("change", ["connection", "session", "meter"])
async def test_reconnect_during_start_profile(station, monkeypatch, change):
    """Capture the connection before querying the supported units."""
    cp, start, frames = station()
    resolve = cp._resolve_charge_rate

    async def reconnect(*args):
        rate = await resolve(*args)
        if change == "connection":
            cp._connection = SimpleNamespace(**vars(cp._connection))
        elif change == "meter":
            cp.on_meter_values(**_meter_values(42))
            assert cp.session_transaction_id(1) == "42"
        else:
            tx = cp.on_start_transaction(1, "test", 0).transaction_id
            cp.on_stop_transaction(100, "2026-12-18T07:15:00Z", tx)
        return rate

    monkeypatch.setattr(cp, "_resolve_charge_rate", reconnect)
    with pytest.raises(HomeAssistantError, match="Remote start not sent"):
        await start(limit_watts=6900)
    assert not frames
    assert not cp._send_checks
    if change == "meter":
        cp.on_stop_transaction(100, "2026-12-18T07:15:00Z", 42)
    await start()
    assert [action for action, _ in frames] == ["RemoteStartTransaction"]


@pytest.mark.parametrize("port", [1, 2])
@pytest.mark.parametrize("limit", [None, 6900])
@pytest.mark.parametrize("change", ["complete", "meter", "untagged"])
async def test_intervening_session(station, port, limit, change):
    """Only session changes on the requested connector invalidate a start."""
    cp, _, frames = station()
    cp._connection.reply = "Accepted"
    waiting = _watch_send_queue(cp)
    async with asyncio.timeout(4):
        async with cp._call_lock:
            pending = asyncio.create_task(cp.start_transaction(1, limit_watts=limit))
            await waiting.wait()
            if change == "complete":
                tx = cp.on_start_transaction(port, "test", 0).transaction_id
                cp.on_stop_transaction(100, "2026-12-18T07:15:00Z", tx)
            else:
                data = _meter_values(42)
                data["connector_id"] = port
                if change == "untagged":
                    del data["transaction_id"]
                cp.on_meter_values(**data)
                assert cp.session_transaction_id(port) == (
                    "42" if change == "meter" else None
                )
        if port == 1 and change != "untagged":
            with pytest.raises(HomeAssistantError, match="session changed"):
                await pending
            assert not frames
        else:
            assert await pending
            assert [action for action, _ in frames] == ["RemoteStartTransaction"]
    assert not cp._send_checks


@pytest.mark.parametrize("tag", ["00123", "Ab-19", "0" * 20])
async def test_one_shot_tag(station, tag):
    """The tag can accompany a profile and must never leak to the next start."""
    cp, start, frames = station()
    default = cp._remote_id_tag
    await start(conn_id=2, id_tag=tag, limit_watts=6900, duration=60)
    await start(conn_id=2)
    first = frames[0][1]
    assert first["idTag"] == tag
    assert first["connectorId"] == 2
    assert first["chargingProfile"]["chargingSchedule"] == {
        "duration": 60,
        "chargingRateUnit": "W",
        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 6900}],
    }
    assert frames[1] == ("RemoteStartTransaction", {"connectorId": 2, "idTag": default})


@pytest.mark.parametrize(
    "invalid", [None, False, 123, "", " ", " a", "a ", "a\nb", "a" * 21]
)
async def test_invalid_tag(station, invalid):
    """Never coerce an identifier or silently substitute the default."""
    _, start, frames = station()
    with pytest.raises(vol.Invalid):
        await start(id_tag=invalid)
    assert not frames


async def test_tag_authorization(hass, station):
    """Configured and default denials must prevent even the outgoing call."""
    cp, start, frames = station()
    hass.data[DOMAIN]["config"] = {
        "default_authorization_status": "Invalid",
        "authorization_list": {
            "first": {"id_tag": "001", "authorization_status": "Accepted"},
            "second": {"id_tag": "002", "authorization_status": "Blocked"},
        },
    }
    for tag in ("002", "003"):
        with pytest.raises(HomeAssistantError, match="not authorized"):
            await start(id_tag=tag)
    assert not frames
    await start(id_tag="001")
    assert frames == [("RemoteStartTransaction", {"connectorId": 1, "idTag": "001"})]
    assert cp.on_start_transaction(1, "001", 0).id_tag_info["status"] == "Accepted"
    assert cp.on_start_transaction(2, "003", 0).id_tag_info["status"] == "Invalid"


async def test_rejected_tag_no_retry(station):
    """A rejected custom start is never retried under a different identity."""
    cp, start, frames = station()
    default = cp._remote_id_tag
    with pytest.raises(HomeAssistantError, match="rejected"):
        await start("Rejected", id_tag="car2")
    assert frames == [("RemoteStartTransaction", {"connectorId": 1, "idTag": "car2"})]
    await start()
    assert frames[-1][1]["idTag"] == default


@pytest.mark.parametrize(("port", "flat"), [(1, True), (2, False)])
async def test_remote_start_target(hass, station, port, flat):
    """Use the same address for the charge switch and the action."""
    cp, start, frames = station()
    central = next(
        v for v in hass.data[DOMAIN].values() if isinstance(v, CentralSystem)
    )
    cp.num_connectors = 1 if flat else 2
    switch = ChargePointSwitch(central, "garage", SWITCHES[0], port, flat)
    await switch.async_update()
    attrs = switch.extra_state_attributes
    assert attrs == {
        "devid": "garage",
        "conn_id": port,
        "charger_generation": cp.charger_generation,
        "transaction_id": None,
    }
    other = ChargePointSwitch(central, "garage", SWITCHES[1])
    await other.async_update()
    assert other.extra_state_attributes is None
    await start(devid=attrs["devid"], conn_id=attrs["conn_id"], id_tag="001")
    assert frames == [("RemoteStartTransaction", {"connectorId": port, "idTag": "001"})]
    tx = cp.on_start_transaction(port, "001", 0)
    await switch.async_update()
    assert switch.extra_state_attributes["transaction_id"] == str(tx.transaction_id)


@pytest.mark.parametrize("limit", [None, 6900])
async def test_tag_revoked_while_queued(hass, station, limit):
    """The authorization policy at dispatch takes precedence over an earlier check."""
    cp, start, frames = station()
    waiting = _watch_send_queue(cp)
    async with asyncio.timeout(4):
        async with cp._call_lock:
            options = {"limit_watts": limit} if limit else {}
            pending = asyncio.create_task(start(id_tag="001", **options))
            await waiting.wait()
            hass.data[DOMAIN]["config"] = {
                "default_authorization_status": "Accepted",
                "authorization_list": {
                    "car": {"id_tag": "001", "authorization_status": "Blocked"}
                },
            }
        with pytest.raises(HomeAssistantError, match="not authorized"):
            await pending
    assert not frames
    await start(id_tag="002")
    assert frames == [("RemoteStartTransaction", {"connectorId": 1, "idTag": "002"})]


async def test_tagged_target_collision(hass, station):
    """A raw identity must not intercept or ambiguously receive a supplied tag."""
    cp, start, frames = station()
    central = next(
        v for v in hass.data[DOMAIN].values() if isinstance(v, CentralSystem)
    )
    with pytest.raises(HomeAssistantError, match="unambiguous"):
        await start(devid="CP", id_tag="001")
    central.cpids["shed"] = "garage"
    with pytest.raises(HomeAssistantError, match="unambiguous"):
        await start(id_tag="001")
    del central.cpids["shed"]
    central.charge_points["garage"] = object()
    with pytest.raises(HomeAssistantError, match="unambiguous"):
        await start(id_tag="001")
    assert frames == []
    await start()
    assert frames[0][1]["idTag"] == cp._remote_id_tag
    del central.charge_points["CP"]
    central.charge_points["garage"] = cp
    central.cpids["garage"] = "garage"
    await start(id_tag="001")
    assert frames[1][1]["idTag"] == "001"


async def test_denied_tag_before_profile_discovery(hass, station, monkeypatch):
    """Do not query charger capabilities for a denied RFID start."""
    from unittest.mock import AsyncMock

    cp, start, frames = station()
    resolve = AsyncMock()
    monkeypatch.setattr(cp, "_resolve_charge_rate", resolve)
    hass.data[DOMAIN]["config"] = {"default_authorization_status": "Blocked"}
    with pytest.raises(HomeAssistantError, match="not authorized"):
        await start(id_tag="001", limit_amps=10)
    resolve.assert_not_awaited()
    assert not frames


@pytest.mark.parametrize("change", ["collision", "replaced", "moved", "unloaded"])
async def test_tag_target_while_queued(hass, station, change):
    """The selected HA identity may become ambiguous or change before dispatch."""
    cp, start, frames = station()
    central = next(
        v for v in hass.data[DOMAIN].values() if isinstance(v, CentralSystem)
    )
    waiting = _watch_send_queue(cp)
    async with asyncio.timeout(4):
        async with cp._call_lock:
            pending = asyncio.create_task(start(id_tag="001", limit_watts=6900))
            await waiting.wait()
            if change == "collision":
                central.cpids["shed"] = "garage"
            elif change == "replaced":
                central.charge_points["CP"] = object()
            elif change == "moved":
                central.cpids["garage"] = "other"
                central.charge_points["other"] = cp
            else:
                hass.data[DOMAIN] = {}
        with pytest.raises(HomeAssistantError):
            await pending
    assert not frames


@pytest.mark.parametrize("address", [" garage ", "garage\n", 12])
async def test_exact_address_for_tagged_starts(station, address):
    """Do not strip or coerce a tagged destination into another identifier."""
    _, start, frames = station()
    with pytest.raises(vol.Invalid):
        await start(devid=address, id_tag="001")
    assert not frames
    await start(devid=" garage ")
    assert len(frames) == 1


async def test_tag_collision_across_central_systems(hass, station):
    """Reject an alias in another system without changing plain starts."""
    cp, start, frames = station()
    entry = MockConfigEntry(domain=DOMAIN, data=deepcopy(MOCK_CONFIG_DATA))
    entry.add_to_hass(hass)
    other = CentralSystem(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = other
    other.cpids["shed"] = "garage"
    with pytest.raises(HomeAssistantError, match="unambiguous"):
        await start(id_tag="001")
    assert not frames
    await start()
    assert frames[0][1]["idTag"] == cp._remote_id_tag
    other.cpids["shed"] = "Other"
    await start(id_tag="001")
    assert frames[1] == ("RemoteStartTransaction", {"connectorId": 1, "idTag": "001"})


def _session(station, version=V16, units="W"):
    """Set up a running transaction on the second connector."""
    cp, _, frames = station(version)
    cp._connection.reply = "Accepted"
    if version is V16:
        cp._rate_units = ("A" in units, "W" in units)
        cp._active_tx[2] = 77
    else:
        cp._inventory = InventoryReport(
            evse_count=2, connector_count=[1, 1], charging_rate_units=frozenset(units)
        )
        cp._build_connector_map()
    cp._metrics[(2, HAChargerSession.transaction_id)].value = (
        77 if version is V16 else "77"
    )
    return cp, frames


async def _limit(hass, **data):
    await hass.services.async_call(
        DOMAIN,
        "set_session_limit",
        {"devid": "garage", "conn_id": 2, **data},
        blocking=True,
    )


@pytest.mark.parametrize("version", [V16, V201])
@pytest.mark.parametrize(
    "units, field, value, unit",
    [
        ("W", "limit_watts", 6900, "W"),
        ("AW", "limit_watts", 3575, "W"),
        ("A", "limit_amps", 10.5, "A"),
    ],
)
async def test_session_limit(hass, station, version, units, field, value, unit):
    """Send the requested unit and value unchanged to the active transaction."""
    _, frames = _session(station, version, units)
    await _limit(hass, **{field: value})
    ((action, payload),) = frames
    assert action == "SetChargingProfile"
    if version is V16:
        assert payload["connectorId"] == 2
        profile = payload["csChargingProfiles"]
        schedule = profile["chargingSchedule"]
    else:
        assert payload["evseId"] == 2
        profile = payload["chargingProfile"]
        (schedule,) = profile["chargingSchedule"]
    assert profile["chargingProfilePurpose"] == "TxProfile"
    assert profile["transactionId"] == (77 if version is V16 else "77")
    assert schedule["chargingRateUnit"] == unit
    assert schedule["chargingSchedulePeriod"] == [{"startPeriod": 0, "limit": value}]


async def test_session_limit_without_reported_units_v201(hass, station):
    """Accept only amps when the OCPP 2.0.1 inventory reports no rate units."""
    _, frames = _session(station, V201, units="")
    with pytest.raises(HomeAssistantError, match="use limit_amps"):
        await _limit(hass, limit_watts=6900)
    assert not frames

    await _limit(hass, limit_amps=10.5)
    ((action, payload),) = frames
    assert action == "SetChargingProfile"
    (schedule,) = payload["chargingProfile"]["chargingSchedule"]
    assert schedule["chargingRateUnit"] == "A"
    assert schedule["chargingSchedulePeriod"] == [{"startPeriod": 0, "limit": 10.5}]


@pytest.mark.parametrize("version", [V16, V201])
@pytest.mark.parametrize(
    "units, data", [("A", {"limit_watts": 6900}), ("W", {"limit_amps": 10})]
)
async def test_session_limit_no_conversion(hass, station, version, units, data):
    """Reject the wrong unit before writing a profile."""
    _, frames = _session(station, version, units)
    with pytest.raises(HomeAssistantError, match="use limit_"):
        await _limit(hass, **data)
    assert not frames


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"limit_amps": 10, "limit_watts": 6900},
        {"limit_watts": 0},
        {"limit_watts": 3.5},
        {"limit_amps": -1},
    ],
)
async def test_invalid_session_limit(hass, station, data):
    """Require one positive limit."""
    _, frames = _session(station)
    with pytest.raises(vol.Invalid):
        await _limit(hass, **data)
    assert not frames


async def test_session_limit_requires_smart_charging(hass, station):
    """Reject the action before sending a profile to a non-smart charger."""
    cp, frames = _session(station)
    cp._attr_supported_features = Profiles.NONE
    with pytest.raises(HomeAssistantError, match="Smart charging is not supported"):
        await _limit(hass, limit_watts=6900)
    assert not frames


@pytest.mark.parametrize("data", [{}, {"limit_amps": 10, "limit_watts": 6900}])
async def test_direct_session_limit_requires_one_unit(station, data):
    """Protect callers that bypass the Home Assistant service schema."""
    cp, frames = _session(station)
    with pytest.raises(HomeAssistantError, match="Provide exactly one"):
        await cp.set_session_limit(2, **data)
    assert not frames


async def test_queued_watts_cannot_follow_a_new_transaction(hass, station):
    """Recheck the transaction after waiting for the OCPP send lock."""
    cp, frames = _session(station)
    waiting = _watch_send_queue(cp)
    async with asyncio.timeout(4):
        async with cp._call_lock:
            pending = asyncio.create_task(_limit(hass, limit_watts=6900))
            await waiting.wait()
            cp._active_tx[2] = 78
            cp._metrics[(2, HAChargerSession.transaction_id)].value = 78
        with pytest.raises(HomeAssistantError, match="Session limit not sent"):
            await pending
    assert not frames


async def test_session_limit_requires_transaction_and_acceptance(hass, station):
    """Fail without a transaction and propagate a refusal on the active one."""
    cp, frames = _session(station)
    with pytest.raises(HomeAssistantError, match="no active transaction"):
        await _limit(hass, conn_id=1, limit_watts=6900)
    assert not frames
    cp._connection.reply = "Rejected"
    with pytest.raises(HomeAssistantError, match="rejected"):
        await _limit(hass, limit_watts=6900)
    assert len(frames) == 1


async def test_session_slider_keeps_amp_conversion(station):
    """Keep the original positional call working on a watt-only charger."""
    cp, frames = _session(station)
    cp.settings.three_phase_supply = True
    await cp.set_session_limit(2, 10)
    schedule = frames[0][1]["csChargingProfiles"]["chargingSchedule"]
    assert schedule["chargingRateUnit"] == "W"
    assert schedule["chargingSchedulePeriod"][0]["limit"] == 6900
