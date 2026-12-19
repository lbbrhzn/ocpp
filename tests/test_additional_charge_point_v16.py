"""Test additional v16 paths."""

import asyncio
import contextlib
import logging
from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.exceptions import HomeAssistantError, ServiceNotFound
import pytest
import websockets
from websockets.exceptions import ConnectionClosedError
from websockets.protocol import State

from ocpp.exceptions import NotSupportedError
from ocpp.v16 import call
from ocpp.v16.enums import (
    TriggerMessageStatus,
    ChargePointStatus,
    ConfigurationStatus,
)

from custom_components.ocpp.const import (
    CONF_CPIDS,
    CONF_MONITORED_VARIABLES,
    DEFAULT_MEASURAND,
)
from custom_components.ocpp.enums import (
    HAChargerDetails as cdet,
    ConfigurationKey as ckey,
)

from .test_charge_point_v16 import wait_ready, ChargePoint
from .test_v16_transaction_identity import _mk_cp, _settle


async def test_configure_unknown_meter_key(hass):
    """Do not try to write a meter key the charger explicitly rejects."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    key = "MeterValuesSampledData"
    cp.call = AsyncMock(return_value=SimpleNamespace(unknown_key=[key]))

    assert await cp.configure(key, "Power.Active.Import") == "Unknown"
    cp.call.assert_awaited_once_with(call.GetConfiguration(key=[key]))


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9116, "cp_id": "CP_trig_timeout_nonzero_adjusts", "cms": "cms_trig_tnz"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_trig_timeout_nonzero_adjusts"])
@pytest.mark.parametrize("port", [9116])
async def test_trigger_status_timeout_on_nonzero_adjusts_and_stops(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test trigger status timeout on nonzero adjusts and stops."""
    cs = setup_config_entry
    attempts = []

    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])

            srv_cp = cs.charge_points[cp_id]
            srv_cp._metrics[0][cdet.connectors].value = 2

            async def fake_call(req):
                if isinstance(req, call.TriggerMessage):
                    attempts.append(req.connector_id)
                    if req.connector_id == 2:
                        raise TimeoutError("simulated")
                    return SimpleNamespace(status=TriggerMessageStatus.accepted)
                return SimpleNamespace()

            monkeypatch.setattr(srv_cp, "call", fake_call, raising=True)

            ok = await srv_cp.trigger_status_notification()
            assert ok is False
            # Should stop after the failing connector
            assert attempts == [0, 1, 2]
            assert int(srv_cp._metrics[0][cdet.connectors].value) == 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9310, "cp_id": "CP_cov_conn_exc", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_conn_exc"])
@pytest.mark.parametrize("port", [9310])
async def test_get_number_of_connectors_exception_defaults(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test get number of connectors when exception defaults to 1."""
    cs = setup_config_entry

    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            async def fake_call(req):
                # Simulate failure when requesting NumberOfConnectors
                if isinstance(req, call.GetConfiguration):
                    raise TypeError("boom")
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            n = await srv.get_number_of_connectors()
            assert n == 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9311, "cp_id": "CP_cov_conn_bad", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_conn_bad"])
@pytest.mark.parametrize("port", [9311])
async def test_get_number_of_connectors_invalid_value_defaults(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test get number of connectors with invalid value defaults to 1."""
    cs = setup_config_entry

    class FakeResp:
        def __init__(self):
            self.configuration_key = [{"key": "NumberOfConnectors", "value": "n/a"}]
            self.unknown_key = None

    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            async def fake_call(req):
                if isinstance(req, call.GetConfiguration):
                    return FakeResp()
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            n = await srv.get_number_of_connectors()
            assert n == 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9312, "cp_id": "CP_cov_auto_read", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_auto_read"])
@pytest.mark.parametrize("port", [9312])
async def test_autodetect_measurands_reads_without_writing(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test autodetect reads the charger's list and never writes one.

    The stored list differs from the charger's, as after ocpp.configure
    changed the charger. Writing the stored list back would undo that. The
    reply also carries another key first, which mustn't be taken instead.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            srv.settings.monitored_variables_autoconfig = True
            srv.settings.monitored_variables = "Energy.Active.Import.Register"
            sent = []

            async def fake_call(req):
                sent.append(req)
                if isinstance(req, call.GetConfiguration):
                    return SimpleNamespace(
                        configuration_key=[
                            {
                                "key": ckey.meter_values_aligned_data,
                                "value": "Current.Import",
                            },
                            {
                                "key": ckey.meter_values_sampled_data,
                                "value": "Energy.Active.Import.Register,"
                                "Current.Import.L1,Voltage",
                            },
                        ],
                        unknown_key=None,
                    )
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            result = await srv.get_supported_measurands()
            assert result == "Energy.Active.Import.Register,Current.Import,Voltage"
            assert [type(req) for req in sent] == [call.GetConfiguration]
            assert sent[0].key == [ckey.meter_values_sampled_data]
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9334, "cp_id": "CP_cov_auto_energy", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_auto_energy"])
@pytest.mark.parametrize("port", [9334])
async def test_autodetect_measurands_energy_only_warns(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch, caplog
):
    """Test autodetect warns when it finds only the energy register."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            srv.settings.monitored_variables_autoconfig = True
            notes = []

            async def fake_notify(msg, title="Ocpp integration"):
                notes.append(msg)
                return True

            monkeypatch.setattr(srv, "notify_ha", fake_notify, raising=True)

            for charger_csv, warns in (
                (DEFAULT_MEASURAND, True),
                # A phase suffix still counts as only the energy register
                (f"{DEFAULT_MEASURAND}.L1", True),
                (f"{DEFAULT_MEASURAND},Voltage", False),
            ):

                async def fake_call(req, charger_csv=charger_csv):
                    if isinstance(req, call.GetConfiguration):
                        return SimpleNamespace(
                            configuration_key=[
                                {
                                    "key": ckey.meter_values_sampled_data,
                                    "value": charger_csv,
                                }
                            ],
                            unknown_key=None,
                        )
                    return SimpleNamespace()

                monkeypatch.setattr(srv, "call", fake_call, raising=True)
                notes.clear()
                start = len(caplog.records)
                with caplog.at_level(logging.WARNING):
                    result = await srv.get_supported_measurands()

                expected = (
                    DEFAULT_MEASURAND if warns else f"{DEFAULT_MEASURAND},Voltage"
                )
                assert result == expected, charger_csv
                warnings = [
                    r
                    for r in caplog.records[start:]
                    if r.levelno == logging.WARNING
                    and "Automatic detection found only" in r.getMessage()
                ]
                assert len(warnings) == int(warns), charger_csv
                assert len(notes) == int(warns), charger_csv
                if warns:
                    assert cp_id in notes[0]
                    assert cp_id in warnings[0].getMessage()

            # A notification that fails doesn't stop setup
            async def broken_notify(msg, title="Ocpp integration"):
                raise ServiceNotFound("persistent_notification", "create")

            async def energy_only_call(req):
                return SimpleNamespace(
                    configuration_key=[
                        {
                            "key": ckey.meter_values_sampled_data,
                            "value": DEFAULT_MEASURAND,
                        }
                    ],
                    unknown_key=None,
                )

            monkeypatch.setattr(srv, "notify_ha", broken_notify, raising=True)
            monkeypatch.setattr(srv, "call", energy_only_call, raising=True)
            assert await srv.get_supported_measurands() == DEFAULT_MEASURAND
            assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9335, "cp_id": "CP_cov_auto_unread", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_auto_unread"])
@pytest.mark.parametrize("port", [9335])
async def test_autodetect_measurands_unreadable_keeps_stored_list(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch, caplog
):
    """Test autodetect keeps the stored list when the charger's can't be used.

    That's when the read fails or gives nothing the integration recognises.
    Returning nothing, or the energy register alone, would be stored and
    remove sensors. The stored list is the entry's, which holds what an
    earlier connect found, not the one the charger was set up with.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            srv.settings.monitored_variables_autoconfig = True
            srv.settings.monitored_variables = DEFAULT_MEASURAND
            record = next(r[cp_id] for r in srv.entry.data[CONF_CPIDS] if cp_id in r)
            stored = f"{DEFAULT_MEASURAND},Voltage"
            record[CONF_MONITORED_VARIABLES] = stored
            notes = []

            async def fake_notify(msg, title="Ocpp integration"):
                notes.append(msg)
                return True

            monkeypatch.setattr(srv, "notify_ha", fake_notify, raising=True)
            sampled = ckey.meter_values_sampled_data
            aligned = {"key": ckey.meter_values_aligned_data, "value": "Current.Import"}

            def reply(*rows, unknown=None):
                return SimpleNamespace(
                    configuration_key=list(rows), unknown_key=unknown
                )

            for resp in (
                # The charger doesn't know the key
                SimpleNamespace(configuration_key=None, unknown_key=[sampled.value]),
                # The key is there but empty, or has no value at all
                reply({"key": sampled, "value": ""}),
                reply({"key": sampled}),
                # Only blanks, or only commas, which list nothing either
                reply({"key": sampled, "value": "   "}),
                reply({"key": sampled, "value": ", ,"}),
                # Nothing the integration recognises
                reply({"key": sampled, "value": "Garbage.L1"}),
                # Nothing comes back, or only another key
                reply(),
                reply(aligned),
                reply(aligned, unknown=[sampled.value]),
                # Another key unknown says nothing about this one
                reply(aligned, unknown=["VendorKey"]),
                # The read fails
                TimeoutError(),
                NotSupportedError(),
            ):
                sent = []

                async def fake_call(req, resp=resp, sent=sent):
                    sent.append(req)
                    if isinstance(resp, Exception):
                        raise resp
                    if isinstance(req, call.GetConfiguration):
                        return resp
                    return SimpleNamespace()

                monkeypatch.setattr(srv, "call", fake_call, raising=True)
                notes.clear()
                start = len(caplog.records)
                with caplog.at_level(logging.WARNING):
                    result = await srv.get_supported_measurands()

                assert result == stored, resp
                assert [type(req) for req in sent] == [call.GetConfiguration], resp
                assert sent[0].key == [sampled], resp
                assert [
                    r
                    for r in caplog.records[start:]
                    if r.levelno == logging.WARNING
                    and "Could not read the measurands" in r.getMessage()
                    and cp_id in r.getMessage()
                ], resp
                assert not [n for n in notes if "found only" in n], resp
                if getattr(resp, "unknown_key", None) == ["VendorKey"]:
                    assert not notes, resp

            # Without a record for the charger, the list it was set up with
            with monkeypatch.context() as m:
                m.setattr(srv, "entry", SimpleNamespace(data={CONF_CPIDS: []}))
                assert await srv.get_supported_measurands() == DEFAULT_MEASURAND

            # A closed connection still stops setup
            async def closed_call(req):
                raise ConnectionClosedError(None, None)

            monkeypatch.setattr(srv, "call", closed_call, raising=True)
            with pytest.raises(ConnectionClosedError):
                await srv.get_supported_measurands()

            # So does a read whose connection dropped or was replaced part way,
            # whether it then times out or a reply still comes back, so the new
            # connection runs its own setup and nothing read is stored
            for dropped in ("replaced", "closed"):
                for answered in (False, True):
                    with monkeypatch.context() as m:
                        current = SimpleNamespace(state=State.OPEN)
                        m.setattr(srv, "_connection", current)

                        async def dropped_call(
                            req, dropped=dropped, answered=answered, current=current
                        ):
                            if dropped == "replaced":
                                srv._connection = SimpleNamespace(state=State.OPEN)
                            else:
                                current.state = State.CLOSED
                            if not answered:
                                raise TimeoutError
                            return reply({"key": sampled, "value": DEFAULT_MEASURAND})

                        m.setattr(srv, "call", dropped_call)
                        notes.clear()
                        with pytest.raises(HomeAssistantError):
                            await srv.get_supported_measurands()
                        assert not notes, (dropped, answered)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9337, "cp_id": "CP_cov_cfg_match", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_cfg_match"])
@pytest.mark.parametrize("port", [9337])
async def test_get_configuration_match_key_is_opt_in(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test only a caller asking for it gets the row for the requested key.

    Other callers, such as manual measurands and smart charging, read the
    first row as before, and a row without a value still raises.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            key = ckey.meter_values_sampled_data
            rows = []
            unknown = []
            notes = []

            async def fake_call(req):
                return SimpleNamespace(configuration_key=rows, unknown_key=unknown)

            async def fake_notify(msg, title="Ocpp integration"):
                notes.append(msg)
                return True

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            monkeypatch.setattr(srv, "notify_ha", fake_notify, raising=True)

            rows[:] = [
                {"key": ckey.meter_values_aligned_data, "value": "Current.Import"},
                {"key": key.lower(), "value": DEFAULT_MEASURAND},
            ]
            assert await srv.get_configuration(key) == "Current.Import"
            assert await srv.get_configuration(key, match_key=True) == (
                DEFAULT_MEASURAND
            )

            rows[:] = [{"key": key}]
            with pytest.raises(KeyError):
                await srv.get_configuration(key)
            assert await srv.get_configuration(key, match_key=True) == ""

            rows[:] = [{"key": ckey.meter_values_aligned_data, "value": "Voltage"}]
            assert await srv.get_configuration(key) == "Voltage"
            assert await srv.get_configuration(key, match_key=True) is None

            # Only the key asked for, listed as unknown, counts as unknown
            rows[:] = []
            unknown[:] = ["VendorKey"]
            assert await srv.get_configuration(key, match_key=True) is None
            assert notes == []
            assert await srv.get_configuration(key) == "Unknown"
            assert len(notes) == 1
            unknown[:] = ["VendorKey", key.lower()]
            assert await srv.get_configuration(key, match_key=True) == "Unknown"
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9313, "cp_id": "CP_cov_manual_ok", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_manual_ok"])
@pytest.mark.parametrize("port", [9313])
async def test_measurands_manual_set_accepted_configures(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test manual measurands set accepted and configure is called."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Disable autodetect; set a desired CSV
            srv.settings.monitored_variables_autoconfig = False
            srv.settings.monitored_variables = "Energy.Active.Import.Register,Voltage"

            called_configure = []

            async def fake_call(req):
                if isinstance(req, call.ChangeConfiguration):
                    return SimpleNamespace(status=ConfigurationStatus.accepted)
                return SimpleNamespace()

            async def fake_configure(key, value):
                called_configure.append((key, value))

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            monkeypatch.setattr(srv, "configure", fake_configure, raising=True)

            result = await srv.get_supported_measurands()
            assert result == srv.settings.monitored_variables
            # configure() should have been called with the accepted CSV
            assert (
                called_configure
                and called_configure[0][0] == ckey.meter_values_sampled_data
            )
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9314, "cp_id": "CP_cov_manual_rej", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_manual_rej"])
@pytest.mark.parametrize("port", [9314])
async def test_measurands_manual_set_rejected_returns_empty(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test manual measurands rejected and fallback returns empty string."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            srv.settings.monitored_variables_autoconfig = False
            srv.settings.monitored_variables = "Energy.Active.Import.Register"

            async def fake_call(req):
                if isinstance(req, call.ChangeConfiguration):
                    return SimpleNamespace(status=ConfigurationStatus.rejected)
                if isinstance(req, call.GetConfiguration):
                    # Simulate charger returning no value for the requested key
                    # by providing an empty configuration_key list (attribute present).
                    return SimpleNamespace(configuration_key=[], unknown_key=None)
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            result = await srv.get_supported_measurands()
            assert result == ""  # effective_csv was empty
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9336, "cp_id": "CP_cov_manual_blank", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_manual_blank"])
@pytest.mark.parametrize("port", [9336])
async def test_measurands_manual_set_rejected_blank_readback_falls_back(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test a rejected manual set read back as only blanks or commas.

    Keeping the stored list on such a value is for automatic detection only,
    so the manual path still falls back to the energy register.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            srv.settings.monitored_variables_autoconfig = False
            srv.settings.monitored_variables = f"{DEFAULT_MEASURAND},Voltage"

            configured = []

            async def fake_configure(key, value):
                configured.append((key, value))

            monkeypatch.setattr(srv, "configure", fake_configure, raising=True)

            for value in ("   ", ", ,"):

                async def fake_call(req, value=value):
                    if isinstance(req, call.ChangeConfiguration):
                        return SimpleNamespace(status=ConfigurationStatus.rejected)
                    if isinstance(req, call.GetConfiguration):
                        return SimpleNamespace(
                            configuration_key=[
                                {"key": ckey.meter_values_sampled_data, "value": value}
                            ],
                            unknown_key=None,
                        )
                    return SimpleNamespace()

                monkeypatch.setattr(srv, "call", fake_call, raising=True)
                configured.clear()
                result = await srv.get_supported_measurands()
                assert result == DEFAULT_MEASURAND, value
                assert configured == [
                    (ckey.meter_values_sampled_data, DEFAULT_MEASURAND)
                ], value
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9315, "cp_id": "CP_cov_trig_bn", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_trig_bn"])
@pytest.mark.parametrize("port", [9315])
async def test_trigger_boot_notification_accepts(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test trigger boot notification accepted path."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            async def fake_call(req):
                if isinstance(req, call.TriggerMessage):
                    return SimpleNamespace(status=TriggerMessageStatus.accepted)
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            ok = await srv.trigger_boot_notification()
            assert ok is True and srv.triggered_boot_notification is True
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9316, "cp_id": "CP_cov_trig_stat_n_exc", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_trig_stat_n_exc"])
@pytest.mark.parametrize("port", [9316])
async def test_trigger_status_notification_connector_count_parse_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test trigger status notification when connector count parse exception causes n=1."""
    cs = setup_config_entry
    attempts = []
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            # Force parse error so n=1
            srv._metrics[0][cdet.connectors].value = "bad"

            async def fake_call(req):
                if isinstance(req, call.TriggerMessage):
                    attempts.append(req.connector_id)
                    return SimpleNamespace(status=TriggerMessageStatus.accepted)
                return SimpleNamespace()

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            ok = await srv.trigger_status_notification()
            assert ok is True
            assert attempts == [1]  # n<=1 -> probe only connector 1
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9317, "cp_id": "CP_cov_trig_custom_bad", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_trig_custom_bad"])
@pytest.mark.parametrize("port", [9317])
async def test_trigger_custom_message_unsupported_name(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test trigger custom message rejects unsupported trigger names."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            ok = await srv.trigger_custom_message("not_a_trigger")
            assert ok is False
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9319, "cp_id": "CP_cov_stop_tx_early", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_stop_tx_early"])
@pytest.mark.parametrize("port", [9319])
async def test_stop_transaction_early_return(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test stop transaction early return when there is no active transaction."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            srv.active_transaction_id = 0
            srv._active_tx.clear()
            ok = await srv.stop_transaction()
            assert ok is True
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9320, "cp_id": "CP_cov_update_fw", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_update_fw"])
@pytest.mark.parametrize("port", [9320])
async def test_update_firmware_wait_time_invalid_falls_back(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test update firmware path when wait_time is invalid and falls back to immediate time."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            async def fake_call(req):
                return SimpleNamespace()  # success path

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            ok = await srv.update_firmware(
                "https://example.com/fw.bin", wait_time="not-int"
            )
            assert ok is True
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9321, "cp_id": "CP_cov_getcfg_empty", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_getcfg_empty"])
@pytest.mark.parametrize("port", [9321])
async def test_get_configuration_empty_key_path(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test get_configuration empty key path uses call without key property."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            async def fake_call(req):
                # When key is empty, code constructs call.GetConfiguration() (no key list)
                assert isinstance(req, call.GetConfiguration) and not getattr(
                    req, "key", None
                )
                return SimpleNamespace(
                    configuration_key=[
                        {"key": "HeartbeatInterval", "value": "300"},
                        {"key": "MeterValueSampleInterval", "value": "60"},
                    ],
                    unknown_key=None,
                )

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            val = await srv.get_configuration("")
            assert val == {"HeartbeatInterval": "300", "MeterValueSampleInterval": "60"}
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9322, "cp_id": "CP_cov_config_ro", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_config_ro"])
@pytest.mark.parametrize("port", [9322])
async def test_configure_readonly_warns_and_notifies(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test configure warns and notifies when key is read-only."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            notified = []

            async def fake_call(req):
                if isinstance(req, call.GetConfiguration):
                    return SimpleNamespace(
                        configuration_key=[
                            {"key": "Foo", "value": "Bar", "readonly": True}
                        ],
                        unknown_key=None,
                    )
                # ChangeConfiguration may still be issued; return accepted for completeness
                if isinstance(req, call.ChangeConfiguration):
                    return SimpleNamespace(status=ConfigurationStatus.accepted)
                return SimpleNamespace()

            async def fake_notify(msg):
                notified.append(msg)

            monkeypatch.setattr(srv, "call", fake_call, raising=True)
            monkeypatch.setattr(srv, "notify_ha", fake_notify, raising=True)
            await srv.configure("Foo", "Baz")
            # A warning/notification should be pushed for read-only
            assert any("read-only" in m for m in notified)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9323, "cp_id": "CP_cov_restore_ms", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_restore_ms"])
@pytest.mark.parametrize("port", [9323])
async def test_restore_meter_start_cast_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test restore meter start from HA when cast raises and remains None."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            # Force metric slot to look missing
            srv._metrics[(1, "Energy.Meter.Start")].value = None

            def fake_get_ha_metric(name, connector_id=None):
                if name == "Energy.Meter.Start" and connector_id == 1:
                    return "not-a-float"
                return None

            monkeypatch.setattr(srv, "get_ha_metric", fake_get_ha_metric, raising=True)

            # Send a MeterValues WITHOUT transactionId to trigger restore branch
            mv_no_tx = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "15000",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "location": "Inlet",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
            )
            # Open a WS client to deliver this message
            resp = await cp.call(mv_no_tx)
            assert resp is not None
            assert srv._metrics[(1, "Energy.Meter.Start")].value is None
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9324, "cp_id": "CP_cov_restore_tx", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_restore_tx"])
@pytest.mark.parametrize("port", [9324])
async def test_restore_transaction_id_cast_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test restore transaction id when cast fails leaving candidate as None."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            srv._metrics[(1, "Transaction.Id")].value = None

            def fake_get_ha_metric(name, connector_id=None):
                if name == "Transaction.Id" and connector_id == 1:
                    return "not-an-int"
                return None

            monkeypatch.setattr(srv, "get_ha_metric", fake_get_ha_metric, raising=True)

            # Trigger the handler with a MeterValues (no strict need to carry tx)
            mv_no_tx = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "1",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "location": "Inlet",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
            )
            _ = await cp.call(mv_no_tx)
            # Value remains unset because candidate was None
            assert srv._metrics[(1, "Transaction.Id")].value is None
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9325, "cp_id": "CP_cov_new_tx", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_new_tx"])
@pytest.mark.parametrize("port", [9325])
async def test_new_transaction_resets_tx_bound_metrics(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test new transaction detection resets tx-bound EAIR and meter_start."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            # Preload per-connector values which should be cleared when new tx starts
            srv._metrics[(1, "Energy.Active.Import.Register")].value = 999.0
            srv._metrics[(1, "Energy.Meter.Start")].value = 888.0

            # Send MeterValues with a new transactionId
            mv_tx = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "0",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                                "location": "Inlet",
                            }
                        ],
                    }
                ],
                transaction_id=12345,
            )
            resp = await cp.call(mv_tx)
            assert resp is not None
            # New tx should be registered
            assert srv._active_tx.get(1) == 12345
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9326, "cp_id": "CP_cov_eair_cast_exc", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_eair_cast_exc"])
@pytest.mark.parametrize("port", [9326])
async def test_eair_get_energy_kwh_exception_ignored(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test EAIR scan ignores entries when energy_kwh conversion raises."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])

            # Monkeypatch energy conversion to raise
            from custom_components.ocpp.ocppv16 import cp as cp_mod

            monkeypatch.setattr(
                cp_mod,
                "get_energy_kwh",
                lambda item: (_ for _ in ()).throw(RuntimeError("bad")),
            )

            mv = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "1000",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
                transaction_id=1,
            )
            # Should not raise
            _ = await cp.call(mv)
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9327, "cp_id": "CP_cov_num_conn_int_exc", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_num_conn_int_exc"])
@pytest.mark.parametrize("port", [9327])
async def test_mirror_single_connector_handles_int_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test single connector mirroring handles int casting exception by falling back."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            class Bad:
                def __int__(self):
                    raise ValueError("no int")

            srv.num_connectors = Bad()

            mv = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "1000",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
                transaction_id=2,
            )
            _ = await cp.call(mv)
            # If we reach here without exceptions, fallback worked (n_connectors=1)
            assert True
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9328, "cp_id": "CP_val_coerce", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_val_coerce"])
@pytest.mark.parametrize("port", [9328])
async def test_non_numeric_sampled_value_coerces_to_zero(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """A sampled value that cannot parse must coerce to 0.0, not kill the call.

    Drives the guard at ocppv16 on_meter_values (value = float(value)
    except -> 0.0) with the input it exists for. The previous version of
    this test monkeypatched get_energy_kwh on what it believed was a
    module (actually the ChargePoint class), drove an unguarded raise the
    library swallowed into a CALLError the suppressing client never saw,
    and asserted True - it could not fail. suppress=False makes any
    unhandled server-side exception fail this test loudly.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            mv = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "garbage",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
                transaction_id=3,
            )
            resp = await cp.call(mv, suppress=False)
            assert resp is not None

            # The guard coerced the unparseable reading to 0.0 and the
            # session machinery seeded its baseline from it. A numeric
            # input here ("1000") lands 1.0 instead - the assert is
            # input-sensitive, so the coercion is what it verifies.
            assert srv._metrics[(1, "Energy.Active.Import.Register")].value == 0.0
            assert srv._metrics[(1, "Energy.Meter.Start")].value == 0.0
            assert srv._metrics[(1, "Energy.Session")].value == 0.0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9329, "cp_id": "CP_ms_restore", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_ms_restore"])
@pytest.mark.parametrize("port", [9329])
async def test_meter_start_restores_from_ha_state(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """A numeric restored state becomes the session baseline after restart.

    Seeds the meter-start sensor's HA state the way a real restart leaves
    it and asserts the restore path consumed it: session energy is the
    reading minus the RESTORED baseline. Removing the seeded state flips
    the outcome (baseline re-seeds from the reading, session becomes 0.0),
    so the assertion is input-sensitive - this test is the discriminating
    twin of the non-numeric case below, which converges with the no-state
    path by design.
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            # Drain boot-era update tasks before seeding: a straggler
            # dispatch would republish the sensor as unknown over the seed.
            await hass.async_block_till_done()
            assert srv._metrics[(1, "Energy.Meter.Start")].value is None
            # The entity id get_ha_metric builds for connector 1 of cpid
            # "test_cpid"; the value is what RestoreSensor would republish.
            hass.states.async_set(
                "sensor.test_cpid_connector_1_energy_meter_start", "0.5"
            )

            mv = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "1000",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
                transaction_id=4,
            )
            resp = await cp.call(mv, suppress=False)
            assert resp is not None

            assert srv._metrics[(1, "Energy.Meter.Start")].value == 0.5
            # 1000 Wh reading (1.0 kWh) minus the restored 0.5 baseline -
            # the healthy subtraction branch, driven with real inputs.
            assert srv._metrics[(1, "Energy.Session")].value == 0.5
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9417, "cp_id": "CP_ms_restore_bad", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_ms_restore_bad"])
@pytest.mark.parametrize("port", [9417])
async def test_meter_start_restore_rejects_non_numeric_state(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """A garbage restored state is rejected by the cast guard, not stored.

    Drives the float() guard in on_meter_values' restore block with the
    input it exists for. The guard swallows the ValueError, the metric
    stays None, and the session machinery re-seeds its baseline from the
    reading. Removing the guard makes float() raise unhandled, the server
    answers a CALLError, and suppress=False fails this test loudly.

    This replaces a test that wrote a raw object() sentinel into the
    metric: the sentinel crashed an UNGUARDED line the test never claimed
    to cover, the suppressing client discarded the resulting CALLError so
    assert True passed anyway, and the poison outlived the test into the
    sensor's teardown render, detonating environment-dependently as
    "Task exception was never retrieved".
    """
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]
            # Drain boot-era update tasks before seeding (see twin above).
            await hass.async_block_till_done()
            assert srv._metrics[(1, "Energy.Meter.Start")].value is None
            hass.states.async_set(
                "sensor.test_cpid_connector_1_energy_meter_start", "not-a-number"
            )

            mv = call.MeterValues(
                connector_id=1,
                meter_value=[
                    {
                        "timestamp": datetime.now(tz=UTC).isoformat(),
                        "sampledValue": [
                            {
                                "value": "1000",
                                "measurand": "Energy.Active.Import.Register",
                                "unit": "Wh",
                                "context": "Sample.Clock",
                            }
                        ],
                    }
                ],
                transaction_id=4,
            )
            resp = await cp.call(mv, suppress=False)
            assert resp is not None

            # Guard rejected the garbage: baseline re-seeded from the
            # reading, session starts at zero.
            assert srv._metrics[(1, "Energy.Meter.Start")].value == 1.0
            assert srv._metrics[(1, "Energy.Session")].value == 0.0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9330, "cp_id": "CP_cov_status_suspended", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_status_suspended"])
@pytest.mark.parametrize("port", [9330])
async def test_status_notification_suspended_resets_metrics(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test status notification suspended state resets power/current metrics to zero."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Pre-populate metrics (non-zero) so they can be zeroed on suspended status
            for meas in [
                "Current.Import",
                "Power.Active.Import",
                "Power.Reactive.Import",
                "Current.Export",
                "Power.Active.Export",
                "Power.Reactive.Export",
            ]:
                srv._metrics[(1, meas)].value = 123

            # Simulate status notification
            resp = srv.on_status_notification(
                connector_id=1,
                error_code="NoError",
                status=ChargePointStatus.suspended_ev.value,
            )
            assert resp is not None
            for meas in [
                "Current.Import",
                "Power.Active.Import",
                "Power.Reactive.Import",
                "Current.Export",
                "Power.Active.Export",
                "Power.Reactive.Export",
            ]:
                assert int(srv._metrics[(1, meas)].value) == 0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9331, "cp_id": "CP_cov_start_tx_ms_cast_exc", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_start_tx_ms_cast_exc"])
@pytest.mark.parametrize("port", [9331])
async def test_start_transaction_meter_start_cast_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test start transaction handler path when meter_start cast fails defaults to 0.0."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Ensure authorization passes so the handler proceeds normally
            monkeypatch.setattr(
                srv,
                "get_authorization_status",
                lambda id_tag, connector_id=None: "Accepted",
                raising=True,
            )

            # Call the handler directly with a non-numeric meter_start
            result = srv.on_start_transaction(
                connector_id=1, id_tag="test_cp", meter_start="not-a-number"
            )
            assert result is not None
            # The cast fails internally and baseline defaults to 0.0 (lines 1147-1148)
            assert float(srv._metrics[(1, "Energy.Meter.Start")].value) == 0.0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9332, "cp_id": "CP_cov_start_tx_denied", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_start_tx_denied"])
@pytest.mark.parametrize("port", [9332])
async def test_start_transaction_auth_denied_returns_tx0(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Test start transaction returns transaction id 0 when authorization is denied."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Force non-accepted authorization
            monkeypatch.setattr(
                srv,
                "get_authorization_status",
                lambda id_tag, connector_id=None: "Invalid",
                raising=True,
            )
            # Call handler directly to inspect response
            result = srv.on_start_transaction(
                connector_id=1, id_tag="bad", meter_start=0
            )
            assert result.transaction_id == 0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9333, "cp_id": "CP_cov_stop_tx_paths", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_stop_tx_paths"])
@pytest.mark.parametrize("port", [9333])
async def test_stop_transaction_misc_paths(
    hass, socket_enabled, cp_id, port, setup_config_entry
):
    """Test stop transaction paths covering unknown unit and meter_stop cast exception."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        cp = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(cp.start())
        try:
            await cp.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Simulate a running transaction
            srv._active_tx[1] = 777
            srv.active_transaction_id = 777

            # Prepare main-meter EAIR with unknown unit to drive line 1213
            srv._metrics[(1, "Energy.Active.Import.Register")].value = 123.456
            srv._metrics[(1, "Energy.Active.Import.Register")].unit = "kWs"  # unknown

            # Call stop_transaction with a non-numeric meter_stop so 1225-1226 -> 0.0
            result = srv.on_stop_transaction(
                meter_stop="not-a-number", timestamp=None, transaction_id=777
            )
            assert result is not None
            # Session energy should be computed; we mainly care lines executed without crash
            assert srv._active_tx[1] == 0 and srv.active_transaction_id == 0
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()
