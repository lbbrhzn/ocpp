"""Implement a test by a simulating an OCPP 2.0.1 chargepoint."""

import asyncio
import copy
from datetime import datetime, timedelta, UTC
import json

from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant, ServiceResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import template as template_helper
from ocpp.v16.enums import Measurand

from custom_components.ocpp.const import CONF_CPIDS, CONF_CPID, DOMAIN
from custom_components.ocpp import CentralSystem
from custom_components.ocpp.enums import (
    HAChargerDetails as cdet,
    HAChargerServices as csvcs,
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
    Profiles,
)
from .charge_point_test import (
    set_switch,
    set_number,
    press_button,
    create_configuration,
    run_charge_point_test,
    remove_configuration,
    wait_ready,
    websocket_port,
)
from .const import MOCK_CONFIG_DATA, MOCK_CONFIG_DATA_3, MOCK_CONFIG_CP_APPEND
from custom_components.ocpp.const import (
    DEFAULT_METER_INTERVAL,
    DOMAIN as OCPP_DOMAIN,
    CONF_PORT,
    EVENT_AUTHORIZATION,
    MEASURANDS,
)
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
)

import ocpp
from ocpp.routing import on
import ocpp.exceptions
from ocpp.v201 import ChargePoint as cpclass, call, call_result
from ocpp.v201.datatypes import (
    ComponentType,
    EVSEType,
    GetVariableResultType,
    SetVariableResultType,
    VariableType,
    VariableAttributeType,
    VariableCharacteristicsType,
    ReportDataType,
)
from ocpp.v201.enums import (
    Action,
    AuthorizationStatusEnumType,
    BootReasonEnumType,
    ChangeAvailabilityStatusEnumType,
    ChargingProfileKindEnumType,
    ChargingProfilePurposeEnumType,
    ChargingProfileStatusEnumType,
    ChargingRateUnitEnumType,
    ChargingStateEnumType,
    ClearChargingProfileStatusEnumType,
    ConnectorStatusEnumType,
    DataEnumType,
    FirmwareStatusEnumType,
    GenericDeviceModelStatusEnumType,
    GetVariableStatusEnumType,
    IdTokenEnumType,
    MeasurandEnumType,
    MutabilityEnumType,
    OperationalStatusEnumType,
    PhaseEnumType,
    ReadingContextEnumType,
    RegistrationStatusEnumType,
    ReportBaseEnumType,
    RequestStartStopStatusEnumType,
    ResetStatusEnumType,
    ResetEnumType,
    SetVariableStatusEnumType,
    ReasonEnumType,
    TransactionEventEnumType,
    MessageTriggerEnumType,
    TriggerMessageStatusEnumType,
    TriggerReasonEnumType,
    UpdateFirmwareStatusEnumType,
)
from ocpp.v16.enums import ChargePointStatus as ChargePointStatusv16


supported_measurands = [
    measurand
    for measurand in MEASURANDS
    if (measurand != Measurand.rpm.value) and (measurand != Measurand.temperature.value)
]


class ChargePoint(cpclass):
    """Representation of real client Charge Point."""

    remote_starts: list[call.RequestStartTransaction] = []
    remote_stops: list[str] = []
    task: asyncio.Task | None = None
    remote_start_tx_id: str = "remotestart"
    operative: bool | None = None
    tx_updated_interval: int | None = None
    tx_updated_measurands: list[str] | None = None
    tx_start_time: datetime | None = None
    component_instance_used: str | None = None
    variable_instance_used: str | None = None
    charge_profiles_set: list[call.SetChargingProfile] = []
    charge_profiles_cleared: list[call.ClearChargingProfile] = []
    accept_reset: bool = True
    resets: list[call.Reset] = []

    @on(Action.get_base_report)
    def _on_base_report(self, request_id: int, report_base: str, **kwargs):
        assert report_base == ReportBaseEnumType.full_inventory.value
        self.task = asyncio.create_task(self._send_full_inventory(request_id))
        return call_result.GetBaseReport(
            GenericDeviceModelStatusEnumType.accepted.value
        )

    @on(Action.request_start_transaction)
    def _on_remote_start(
        self, id_token: dict, remote_start_id: int, **kwargs
    ) -> call_result.RequestStartTransaction:
        self.remote_starts.append(
            call.RequestStartTransaction(id_token, remote_start_id, *kwargs)
        )
        self.task = asyncio.create_task(
            self._start_transaction_remote_start(id_token, remote_start_id)
        )
        return call_result.RequestStartTransaction(
            RequestStartStopStatusEnumType.accepted.value
        )

    @on(Action.request_stop_transaction)
    def _on_remote_stop(self, transaction_id: str, **kwargs):
        assert transaction_id == self.remote_start_tx_id
        self.remote_stops.append(transaction_id)
        return call_result.RequestStopTransaction(
            RequestStartStopStatusEnumType.accepted.value
        )

    @on(Action.set_variables)
    def _on_set_variables(self, set_variable_data: list[dict], **kwargs):
        result: list[SetVariableResultType] = []
        for input in set_variable_data:
            if (input["component"] == {"name": "SampledDataCtrlr"}) and (
                input["variable"] == {"name": "TxUpdatedInterval"}
            ):
                self.tx_updated_interval = int(input["attribute_value"])
            if (input["component"] == {"name": "SampledDataCtrlr"}) and (
                input["variable"] == {"name": "TxUpdatedMeasurands"}
            ):
                self.tx_updated_measurands = input["attribute_value"].split(",")

            attr_result: SetVariableStatusEnumType
            if input["variable"] == {"name": "RebootRequired"}:
                attr_result = SetVariableStatusEnumType.reboot_required
            elif input["variable"] == {"name": "BadVariable"}:
                attr_result = SetVariableStatusEnumType.unknown_variable
            elif input["variable"] == {"name": "VeryBadVariable"}:
                raise ocpp.exceptions.InternalError()
            else:
                attr_result = SetVariableStatusEnumType.accepted
                self.component_instance_used = input["component"].get("instance", None)
                self.variable_instance_used = input["variable"].get("instance", None)

            result.append(
                SetVariableResultType(
                    attr_result,
                    ComponentType(input["component"]["name"]),
                    VariableType(input["variable"]["name"]),
                )
            )
        return call_result.SetVariables(result)

    @on(Action.get_variables)
    def _on_get_variables(self, get_variable_data: list[dict], **kwargs):
        result: list[GetVariableResultType] = []
        for input in get_variable_data:
            value: str | None = None
            if (input["component"] == {"name": "SampledDataCtrlr"}) and (
                input["variable"] == {"name": "TxUpdatedInterval"}
            ):
                value = str(self.tx_updated_interval)
            elif input["variable"]["name"] == "TestInstance":
                value = (
                    input["component"]["instance"] + "," + input["variable"]["instance"]
                )
            elif input["variable"] == {"name": "VeryBadVariable"}:
                raise ocpp.exceptions.InternalError()
            result.append(
                GetVariableResultType(
                    GetVariableStatusEnumType.accepted
                    if value is not None
                    else GetVariableStatusEnumType.unknown_variable,
                    ComponentType(input["component"]["name"]),
                    VariableType(input["variable"]["name"]),
                    attribute_value=value,
                )
            )
        return call_result.GetVariables(result)

    @on(Action.change_availability)
    def _on_change_availability(self, operational_status: str, **kwargs):
        if operational_status == OperationalStatusEnumType.operative.value:
            self.operative = True
        elif operational_status == OperationalStatusEnumType.inoperative.value:
            self.operative = False
        else:
            assert False
        return call_result.ChangeAvailability(
            ChangeAvailabilityStatusEnumType.accepted.value
        )

    @on(Action.set_charging_profile)
    def _on_set_charging_profile(self, evse_id: int, charging_profile: dict, **kwargs):
        self.charge_profiles_set.append(
            call.SetChargingProfile(evse_id, charging_profile)
        )
        unit = charging_profile["charging_schedule"][0]["charging_rate_unit"]
        limit = charging_profile["charging_schedule"][0]["charging_schedule_period"][0][
            "limit"
        ]
        if (unit == ChargingRateUnitEnumType.amps.value) and (limit < 6):
            return call_result.SetChargingProfile(
                ChargingProfileStatusEnumType.rejected.value
            )
        return call_result.SetChargingProfile(
            ChargingProfileStatusEnumType.accepted.value
        )

    @on(Action.clear_charging_profile)
    def _on_clear_charging_profile(self, **kwargs):
        self.charge_profiles_cleared.append(
            call.ClearChargingProfile(
                kwargs.get("charging_profile_id", None),
                kwargs.get("charging_profile_criteria", None),
            )
        )
        return call_result.ClearChargingProfile(
            ClearChargingProfileStatusEnumType.accepted.value
        )

    @on(Action.reset)
    def _on_reset(self, type: str, **kwargs):
        self.resets.append(call.Reset(type, kwargs.get("evse_id", None)))
        return call_result.Reset(
            ResetStatusEnumType.accepted.value
            if self.accept_reset
            else ResetStatusEnumType.rejected.value
        )

    async def _start_transaction_remote_start(
        self, id_token: dict, remote_start_id: int
    ):
        # As if AuthorizeRemoteStart is set
        authorize_resp: call_result.Authorize = await self.call(
            call.Authorize(id_token)
        )
        assert (
            authorize_resp.id_token_info["status"]
            == AuthorizationStatusEnumType.accepted.value
        )

        self.tx_start_time = datetime.now(tz=UTC)
        request = call.TransactionEvent(
            TransactionEventEnumType.started.value,
            self.tx_start_time.isoformat(),
            TriggerReasonEnumType.remote_start.value,
            0,
            transaction_info={
                "transaction_id": self.remote_start_tx_id,
                "remote_start_id": remote_start_id,
            },
            meter_value=[
                {
                    "timestamp": self.tx_start_time.isoformat(),
                    "sampled_value": [
                        {
                            "value": 0,
                            "measurand": Measurand.power_active_import.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                    ],
                },
            ],
            id_token=id_token,
        )
        await self.call(request)

    async def _send_full_inventory(self, request_id: int):
        # Cannot send all at once because of a bug in python ocpp module
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                0,
                [
                    ReportDataType(
                        ComponentType("SmartChargingCtrlr"),
                        VariableType("Available"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    )
                ],
                tbc=True,
            )
        )
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                1,
                [
                    ReportDataType(
                        ComponentType("ReservationCtrlr"),
                        VariableType("Available"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    ),
                ],
                tbc=True,
            )
        )
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                2,
                [
                    ReportDataType(
                        ComponentType("LocalAuthListCtrlr"),
                        VariableType("Available"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    ),
                ],
                tbc=True,
            )
        )
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                3,
                [
                    ReportDataType(
                        ComponentType("EVSE", evse=EVSEType(1)),
                        VariableType("Available"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    ),
                ],
                tbc=True,
            )
        )
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                4,
                [
                    ReportDataType(
                        ComponentType("Connector", evse=EVSEType(1, connector_id=1)),
                        VariableType("Available"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    ),
                ],
                tbc=True,
            )
        )
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                5,
                [
                    ReportDataType(
                        ComponentType("SampledDataCtrlr"),
                        VariableType("TxUpdatedMeasurands"),
                        [VariableAttributeType(value="", persistent=True)],
                        VariableCharacteristicsType(
                            DataEnumType.member_list,
                            False,
                            values_list=",".join(supported_measurands),
                        ),
                    ),
                ],
            )
        )


async def _test_transaction(hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    # Token types the integration does not look up still fire an event
    events = async_capture_events(hass, EVENT_AUTHORIZATION)
    authorize_resp = await cp.call(
        call.Authorize({"id_token": "EMAID1", "type": IdTokenEnumType.e_maid.value})
    )
    assert (
        authorize_resp.id_token_info["status"]
        == AuthorizationStatusEnumType.unknown.value
    )
    await hass.async_block_till_done()
    assert [e.data for e in events] == [
        {
            "charge_point_id": cp_id,
            "connector_id": None,
            "id_tag": "EMAID1",
            "authorization_status": AuthorizationStatusEnumType.unknown.value,
        }
    ]

    await set_switch(hass, cpid, "charge_control", True)
    assert len(cp.remote_starts) == 1
    assert cp.remote_starts[0].id_token == {
        "id_token": cs.charge_points[cs.cpids[cpid]]._remote_id_tag,
        "type": IdTokenEnumType.central.value,
    }
    while cs.get_metric(cpid, csess.transaction_id) is None:
        await asyncio.sleep(0.1)
    assert cs.get_metric(cpid, csess.transaction_id) == cp.remote_start_tx_id

    tx_start_time = cp.tx_start_time
    await cp.call(
        call.StatusNotification(
            tx_start_time.isoformat(), ConnectorStatusEnumType.occupied, 1, 1
        )
    )
    assert cs.get_metric(cpid, cstat.status_connector) == ChargePointStatusv16.preparing

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.cable_plugged_in.value,
            1,
            transaction_info={
                "transaction_id": cp.remote_start_tx_id,
            },
        )
    )
    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.charging_state_changed.value,
            2,
            transaction_info={
                "transaction_id": cp.remote_start_tx_id,
                "charging_state": ChargingStateEnumType.charging.value,
            },
            meter_value=[
                {
                    "timestamp": tx_start_time.isoformat(),
                    "sampled_value": [
                        {
                            "value": 0,
                            "measurand": Measurand.current_export.value,
                            "phase": PhaseEnumType.l1.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.current_export.value,
                            "phase": PhaseEnumType.l2.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.current_export.value,
                            "phase": PhaseEnumType.l3.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 1.1,
                            "measurand": Measurand.current_import.value,
                            "phase": PhaseEnumType.l1.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 2.2,
                            "measurand": Measurand.current_import.value,
                            "phase": PhaseEnumType.l2.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 3.3,
                            "measurand": Measurand.current_import.value,
                            "phase": PhaseEnumType.l3.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 12.1,
                            "measurand": Measurand.current_offered.value,
                            "phase": PhaseEnumType.l1.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 12.2,
                            "measurand": Measurand.current_offered.value,
                            "phase": PhaseEnumType.l2.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 12.3,
                            "measurand": Measurand.current_offered.value,
                            "phase": PhaseEnumType.l3.value,
                            "unit_of_measure": {"unit": "A"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.energy_active_export_register.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                        {
                            "value": 0.1,
                            "measurand": Measurand.energy_active_import_register.value,
                            "unit_of_measure": {"unit": "Wh", "multiplier": 3},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.energy_reactive_export_register.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.energy_reactive_import_register.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                        {
                            "value": 50,
                            "measurand": Measurand.frequency.value,
                            "unit_of_measure": {"unit": "Hz"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.power_active_export.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                        {
                            "value": 1518,
                            "measurand": Measurand.power_active_import.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                        {
                            "value": 8418,
                            "measurand": Measurand.power_offered.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                        {
                            "value": 1,
                            "measurand": Measurand.power_factor.value,
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.power_reactive_export.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                        {
                            "value": 0,
                            "measurand": Measurand.power_reactive_import.value,
                            "unit_of_measure": {"unit": "W"},
                        },
                        {
                            "value": 69,
                            "measurand": Measurand.soc.value,
                            "unit_of_measure": {"unit": "percent"},
                        },
                        {
                            "value": 229.9,
                            "measurand": Measurand.voltage.value,
                            "phase": PhaseEnumType.l1_n.value,
                            "unit_of_measure": {"unit": "V"},
                        },
                        {
                            "value": 230,
                            "measurand": Measurand.voltage.value,
                            "phase": PhaseEnumType.l2_n.value,
                            "unit_of_measure": {"unit": "V"},
                        },
                        {
                            "value": 230.4,
                            "measurand": Measurand.voltage.value,
                            "phase": PhaseEnumType.l3_n.value,
                            "unit_of_measure": {"unit": "V"},
                        },
                        {
                            # Not among enabled measurands, will be ignored
                            "value": 1111,
                            "measurand": MeasurandEnumType.energy_active_net.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                    ],
                }
            ],
        )
    )
    assert cs.get_metric(cpid, cstat.status_connector) == ChargePointStatusv16.charging
    assert cs.get_metric(cpid, Measurand.current_export.value) == 0
    assert cs.get_metric(cpid, Measurand.current_import.value) == pytest.approx(2.2)
    assert cs.get_metric(cpid, Measurand.current_offered.value) == pytest.approx(12.2)
    assert cs.get_metric(cpid, Measurand.energy_active_export_register.value) == 0
    assert cs.get_metric(cpid, Measurand.energy_active_import_register.value) == 0.1
    assert cs.get_metric(cpid, Measurand.energy_reactive_export_register.value) == 0
    assert cs.get_metric(cpid, Measurand.energy_reactive_import_register.value) == 0
    assert cs.get_metric(cpid, Measurand.frequency.value) == 50
    assert cs.get_metric(cpid, Measurand.power_active_export.value) == 0
    assert cs.get_metric(cpid, Measurand.power_active_import.value) == 1.518
    assert cs.get_metric(cpid, Measurand.power_offered.value) == 8.418
    assert cs.get_metric(cpid, Measurand.power_reactive_export.value) == 0
    assert cs.get_metric(cpid, Measurand.power_reactive_import.value) == 0
    assert cs.get_metric(cpid, Measurand.soc.value) == 69
    assert cs.get_metric(cpid, Measurand.voltage.value) == 230.1
    assert cs.get_metric(cpid, csess.session_energy) == 0
    assert cs.get_metric(cpid, csess.session_time) == 0

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            (tx_start_time + timedelta(seconds=60)).isoformat(),
            TriggerReasonEnumType.meter_value_periodic.value,
            3,
            transaction_info={
                "transaction_id": cp.remote_start_tx_id,
                "charging_state": ChargingStateEnumType.charging.value,
            },
            meter_value=[
                {
                    "timestamp": (tx_start_time + timedelta(seconds=60)).isoformat(),
                    "sampled_value": [
                        {
                            "value": 256,
                            "measurand": Measurand.energy_active_import_register.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                    ],
                }
            ],
        )
    )
    assert cs.get_metric(cpid, csess.session_energy) == 0.156
    assert cs.get_metric(cpid, csess.session_time) == 1

    await set_switch(hass, cpid, "charge_control", False)
    assert len(cp.remote_stops) == 1

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.ended.value,
            (tx_start_time + timedelta(seconds=120)).isoformat(),
            TriggerReasonEnumType.remote_stop.value,
            4,
            transaction_info={
                "transaction_id": cp.remote_start_tx_id,
                "charging_state": ChargingStateEnumType.ev_connected.value,
                "stopped_reason": ReasonEnumType.remote.value,
            },
            meter_value=[
                {
                    "timestamp": (tx_start_time + timedelta(seconds=120)).isoformat(),
                    "sampled_value": [
                        {
                            "value": 333,
                            "context": ReadingContextEnumType.transaction_end,
                            "measurand": Measurand.energy_active_import_register.value,
                            "unit_of_measure": {"unit": "Wh"},
                        },
                    ],
                }
            ],
        )
    )
    assert cs.get_metric(cpid, Measurand.current_import.value) == 0
    assert cs.get_metric(cpid, Measurand.current_offered.value) == 0
    assert cs.get_metric(cpid, Measurand.energy_active_import_register.value) == 0.333
    assert cs.get_metric(cpid, Measurand.frequency.value) == 0
    assert cs.get_metric(cpid, Measurand.power_active_import.value) == 0
    assert cs.get_metric(cpid, Measurand.power_offered.value) == 0
    assert cs.get_metric(cpid, Measurand.power_reactive_import.value) == 0
    assert cs.get_metric(cpid, Measurand.soc.value) == 0
    assert cs.get_metric(cpid, Measurand.voltage.value) == 0
    assert cs.get_metric(cpid, csess.session_energy) == 0.233
    assert cs.get_metric(cpid, csess.session_time) == 2

    # Now with energy reading in a new transaction. Transaction ids are
    # unique within a charger generation; replaying the ended id is correctly
    # rejected by the server's ordering guard.
    second_tx_id = f"{cp.remote_start_tx_id}-second"
    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.started.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.cable_plugged_in.value,
            0,
            transaction_info={
                "transaction_id": second_tx_id,
                "charging_state": ChargingStateEnumType.ev_connected.value,
            },
            meter_value=[
                {
                    "timestamp": tx_start_time.isoformat(),
                    "sampled_value": [
                        {
                            "value": 1000,
                            "measurand": Measurand.energy_active_import_register.value,
                            "unit_of_measure": {"unit": "kWh", "multiplier": -3},
                        },
                    ],
                },
            ],
        )
    )
    assert cs.get_metric(cpid, cstat.status_connector) == ChargePointStatusv16.preparing
    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.charging_state_changed.value,
            1,
            transaction_info={
                "transaction_id": second_tx_id,
                "charging_state": ChargingStateEnumType.charging.value,
            },
            meter_value=[
                {
                    "timestamp": tx_start_time.isoformat(),
                    "sampled_value": [
                        {
                            "value": 1234,
                            "measurand": Measurand.energy_active_import_register.value,
                            "unit_of_measure": {"unit": "kWh", "multiplier": -3},
                        },
                    ],
                },
            ],
        )
    )
    assert cs.get_metric(cpid, csess.session_energy) == 0.234

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.charging_state_changed.value,
            2,
            transaction_info={
                "transaction_id": second_tx_id,
                "charging_state": ChargingStateEnumType.suspended_ev.value,
            },
        )
    )
    assert (
        cs.get_metric(cpid, cstat.status_connector) == ChargePointStatusv16.suspended_ev
    )

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.updated.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.charging_state_changed.value,
            3,
            transaction_info={
                "transaction_id": second_tx_id,
                "charging_state": ChargingStateEnumType.suspended_evse.value,
            },
        )
    )
    assert (
        cs.get_metric(cpid, cstat.status_connector)
        == ChargePointStatusv16.suspended_evse
    )

    await cp.call(
        call.TransactionEvent(
            TransactionEventEnumType.ended.value,
            tx_start_time.isoformat(),
            TriggerReasonEnumType.ev_communication_lost.value,
            4,
            transaction_info={
                "transaction_id": second_tx_id,
                "charging_state": ChargingStateEnumType.idle.value,
                "stopped_reason": ReasonEnumType.ev_disconnected.value,
            },
        )
    )
    assert cs.get_metric(cpid, cstat.status_connector) == ChargePointStatusv16.available


async def _set_variable(
    hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint, key: str, value: str
) -> tuple[ServiceResponse, HomeAssistantError]:
    response: ServiceResponse | None = None
    error: HomeAssistantError | None = None
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid
    try:
        response = await hass.services.async_call(
            DOMAIN,
            csvcs.service_configure,
            service_data={"devid": cpid, "ocpp_key": key, "value": value},
            blocking=True,
            return_response=True,
        )
    except HomeAssistantError as e:
        error = e
    return response, error


async def _get_variable(
    hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint, key: str
) -> tuple[ServiceResponse, HomeAssistantError]:
    response: ServiceResponse | None = None
    error: HomeAssistantError | None = None
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid
    try:
        response = await hass.services.async_call(
            DOMAIN,
            csvcs.service_get_configuration,
            service_data={"devid": cpid, "ocpp_key": key},
            blocking=True,
            return_response=True,
        )
    except HomeAssistantError as e:
        error = e
    return response, error


async def _test_services(hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint):
    service_response: ServiceResponse
    error: HomeAssistantError

    service_response, error = await _set_variable(
        hass, cs, cp, "SampledDataCtrlr/TxUpdatedInterval", "17"
    )
    assert service_response == {"reboot_required": False}
    assert cp.tx_updated_interval == 17

    service_response, error = await _set_variable(
        hass, cs, cp, "SampledDataCtrlr/RebootRequired", "17"
    )
    assert service_response == {"reboot_required": True}

    service_response, error = await _set_variable(
        hass, cs, cp, "TestComponent(CompInstance)/TestVariable(VarInstance)", "17"
    )
    assert service_response == {"reboot_required": False}
    assert cp.component_instance_used == "CompInstance"
    assert cp.variable_instance_used == "VarInstance"

    service_response, error = await _set_variable(
        hass, cs, cp, "SampledDataCtrlr/BadVariable", "17"
    )
    assert error is not None
    assert str(error).startswith("Failed to set variable")

    service_response, error = await _set_variable(
        hass, cs, cp, "SampledDataCtrlr/VeryBadVariable", "17"
    )
    assert error is not None
    assert str(error).startswith("OCPP call failed: InternalError")

    service_response, error = await _set_variable(
        hass, cs, cp, "does not compute", "17"
    )
    assert error is not None
    assert str(error) == "Invalid OCPP key"

    service_response, error = await _get_variable(
        hass, cs, cp, "SampledDataCtrlr/TxUpdatedInterval"
    )
    assert service_response == {"value": "17"}

    service_response, error = await _get_variable(
        hass, cs, cp, "TestComponent(CompInstance)/TestInstance(VarInstance)"
    )
    assert service_response == {"value": "CompInstance,VarInstance"}

    service_response, error = await _get_variable(
        hass, cs, cp, "SampledDataCtrlr/BadVariale"
    )
    assert error is not None
    assert str(error).startswith("Failed to get variable")

    service_response, error = await _get_variable(
        hass, cs, cp, "SampledDataCtrlr/VeryBadVariable"
    )
    assert error is not None
    assert str(error).startswith("OCPP call failed: InternalError")


async def _set_charge_rate_service(
    hass: HomeAssistant, data: dict
) -> HomeAssistantError:
    try:
        await hass.services.async_call(
            DOMAIN,
            csvcs.service_set_charge_rate,
            service_data=data,
            blocking=True,
        )
    except HomeAssistantError as e:
        return e
    return None


async def _test_charge_profiles(
    hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint
):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    error: HomeAssistantError = await _set_charge_rate_service(
        hass, {"devid": cpid, "limit_watts": 3000}
    )

    assert error is None
    assert len(cp.charge_profiles_set) == 1
    assert cp.charge_profiles_set[-1].evse_id == 0
    assert cp.charge_profiles_set[-1].charging_profile == {
        "id": 1,
        "stack_level": 0,
        "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile,
        "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
        "charging_schedule": [
            {
                "id": 1,
                "charging_schedule_period": [{"start_period": 0, "limit": 3000}],
                "charging_rate_unit": ChargingRateUnitEnumType.watts.value,
            },
        ],
    }

    error = await _set_charge_rate_service(hass, {"devid": cpid, "limit_amps": 16})
    assert error is None
    assert len(cp.charge_profiles_set) == 2
    assert cp.charge_profiles_set[-1].evse_id == 0
    assert cp.charge_profiles_set[-1].charging_profile == {
        "id": 1,
        "stack_level": 0,
        "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile,
        "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
        "charging_schedule": [
            {
                "id": 1,
                "charging_schedule_period": [{"start_period": 0, "limit": 16}],
                "charging_rate_unit": ChargingRateUnitEnumType.amps.value,
            },
        ],
    }

    error = await _set_charge_rate_service(
        hass,
        {
            "devid": cpid,
            "custom_profile": """{
            'id': 2,
            'stack_level': 1,
            'charging_profile_purpose': 'TxProfile',
            'charging_profile_kind': 'Relative',
            'charging_schedule': [{
                'id': 1,
                'charging_rate_unit': 'A',
                'charging_schedule_period': [{'start_period': 0, 'limit': 6}]
            }]
        }""",
        },
    )
    assert error is None
    assert len(cp.charge_profiles_set) == 3
    assert cp.charge_profiles_set[-1].evse_id == 0
    assert cp.charge_profiles_set[-1].charging_profile == {
        "id": 2,
        "stack_level": 1,
        "charging_profile_purpose": ChargingProfilePurposeEnumType.tx_profile.value,
        "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
        "charging_schedule": [
            {
                "id": 1,
                "charging_schedule_period": [{"start_period": 0, "limit": 6}],
                "charging_rate_unit": ChargingRateUnitEnumType.amps.value,
            },
        ],
    }

    transaction_id = "x','id':2,'transactionId':'y"

    def custom_tx_profile(profile_id: int) -> dict:
        return {
            "id": profile_id,
            "stackLevel": 1,
            "chargingProfilePurpose": "TxProfile",
            "chargingProfileKind": "Relative",
            "transactionId": transaction_id,
            "chargingSchedule": [
                {
                    "id": 1,
                    "chargingRateUnit": "A",
                    "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 6}],
                }
            ],
        }

    json_profile = custom_tx_profile(3)
    error = await _set_charge_rate_service(
        hass,
        {
            "devid": cpid,
            "conn_id": 1,
            "custom_profile": json.dumps(json_profile),
        },
    )
    assert error is None
    assert len(cp.charge_profiles_set) == 4
    assert cp.charge_profiles_set[-1].evse_id == 1
    assert cp.charge_profiles_set[-1].charging_profile["id"] == 3
    assert (
        cp.charge_profiles_set[-1].charging_profile["transaction_id"] == transaction_id
    )

    wrapped_profile = template_helper._parse_result(repr(custom_tx_profile(4)))
    assert isinstance(wrapped_profile, dict)
    error = await _set_charge_rate_service(
        hass,
        {
            "devid": cpid,
            "conn_id": 1,
            "custom_profile": wrapped_profile,
        },
    )
    assert error is None
    assert len(cp.charge_profiles_set) == 5
    assert cp.charge_profiles_set[-1].evse_id == 1
    assert cp.charge_profiles_set[-1].charging_profile["id"] == 4
    assert (
        cp.charge_profiles_set[-1].charging_profile["transaction_id"] == transaction_id
    )

    await set_number(hass, cpid, "maximum_current", 12)
    assert len(cp.charge_profiles_set) == 6
    assert cp.charge_profiles_set[-1].evse_id == 0
    assert cp.charge_profiles_set[-1].charging_profile == {
        "id": 1,
        "stack_level": 0,
        "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile.value,
        "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
        "charging_schedule": [
            {
                "id": 1,
                "charging_schedule_period": [{"start_period": 0, "limit": 12}],
                "charging_rate_unit": ChargingRateUnitEnumType.amps.value,
            },
        ],
    }

    error = await _set_charge_rate_service(hass, {"devid": cpid, "limit_amps": 5})
    assert error is not None
    assert str(error).startswith("Failed to set charging current limit: Rejected")

    assert len(cp.charge_profiles_cleared) == 0
    await set_number(hass, cpid, "maximum_current", 32)
    assert len(cp.charge_profiles_cleared) == 1
    assert cp.charge_profiles_cleared[-1].charging_profile_id is None
    assert cp.charge_profiles_cleared[-1].charging_profile_criteria == {
        "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile.value
    }


async def _run_test(hass: HomeAssistant, cs: CentralSystem, cp: ChargePoint):
    boot_res: call_result.BootNotification = await cp.call(
        call.BootNotification(
            {
                "serial_number": "SERIAL",
                "model": "MODEL",
                "vendor_name": "VENDOR",
                "firmware_version": "VERSION",
            },
            BootReasonEnumType.power_up.value,
        )
    )
    assert boot_res.status == RegistrationStatusEnumType.accepted.value
    assert boot_res.status_info is None
    # OCPP 2.0.1 allows at most three decimals; the EVBox Livo appears to drop
    # the connection when it receives microseconds.
    datetime.strptime(boot_res.current_time, "%Y-%m-%dT%H:%M:%SZ")
    # Regression: a station-level StatusNotification (evseId=0/connectorId=0,
    # which the spec permits and which e.g. the FoxESS A-series sends on every
    # boot) must not enter the per-connector bookkeeping. It previously indexed
    # _connector_status[-1], raising IndexError while that list was still empty
    # and aborting post_connect. A deliberately different status is used here so
    # the assertions below also catch it being written to the connector's slot.
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(),
            ConnectorStatusEnumType.unavailable,
            0,
            0,
        )
    )
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(), ConnectorStatusEnumType.available, 1, 1
        )
    )

    heartbeat_resp: call_result.Heartbeat = await cp.call(call.Heartbeat())
    heartbeat_time = datetime.fromisoformat(heartbeat_resp.current_time)

    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    # Checking only the reply let a metric-less handler pass for the bug's
    # whole life: the sensor's backing metric must hold the same instant
    # the charger was told (which is sent in whole seconds).
    recorded = cs.get_metric(cpid, cstat.heartbeat)
    assert recorded.replace(microsecond=0) == heartbeat_time

    await wait_ready(cs.charge_points[cp_id])

    # Junk report to be ignored
    await cp.call(call.NotifyReport(2, datetime.now(tz=UTC).isoformat(), 0))

    assert cs.get_metric(cpid, cdet.serial, connector_id=0) == "SERIAL"
    assert cs.get_metric(cpid, cdet.model, connector_id=0) == "MODEL"
    assert cs.get_metric(cpid, cdet.vendor, connector_id=0) == "VENDOR"
    assert cs.get_metric(cpid, cdet.firmware_version, connector_id=0) == "VERSION"
    assert (
        cs.get_metric(cpid, cdet.features, connector_id=0)
        == Profiles.CORE | Profiles.SMART | Profiles.RES | Profiles.AUTH
    )
    assert (
        cs.get_metric(cpid, cstat.status_connector)
        == ConnectorStatusEnumType.available.value
    )
    # The station-level notification landed on the charger-level Status metric
    # (the key the OCPP 1.6 handler uses for connectorId=0 and the availability
    # switch reads) and did not overwrite the connector's own status above.
    server_cp = cs.charge_points[cp_id]
    assert (
        server_cp._metrics[(0, cstat.status)].value
        == ConnectorStatusEnumType.unavailable.value
    )
    # (0, Status.Connector) stays owned by the EVSE aggregation - a
    # station-level 'Unavailable' written there would mask the connector's real
    # state through the flattened sensor's fallback chain.
    assert (
        server_cp._metrics[(0, cstat.status_connector)].value
        != ConnectorStatusEnumType.unavailable.value
    )
    assert cp.tx_updated_interval == DEFAULT_METER_INTERVAL
    assert cp.tx_updated_measurands == supported_measurands

    while cp.operative is None:
        await asyncio.sleep(0.1)
    assert cp.operative

    await _test_transaction(hass, cs, cp)
    await _test_services(hass, cs, cp)
    await _test_charge_profiles(hass, cs, cp)

    await press_button(hass, cpid, "reset")
    assert len(cp.resets) == 1
    assert cp.resets[0].type == ResetEnumType.immediate.value
    assert cp.resets[0].evse_id is None

    error: HomeAssistantError = None
    cp.accept_reset = False
    try:
        await press_button(hass, cpid, "reset")
    except HomeAssistantError as e:
        error = e
    assert error is not None
    assert str(error) == "OCPP call failed: Rejected"

    await set_switch(hass, cpid, "availability", False)
    assert not cp.operative
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(), ConnectorStatusEnumType.unavailable, 1, 1
        )
    )
    assert (
        cs.get_metric(cpid, cstat.status_connector)
        == ConnectorStatusEnumType.unavailable.value
    )

    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(), ConnectorStatusEnumType.faulted, 1, 1
        )
    )
    assert (
        cs.get_metric(cpid, cstat.status_connector)
        == ConnectorStatusEnumType.faulted.value
    )

    await cp.call(
        call.FirmwareStatusNotification(FirmwareStatusEnumType.installed.value)
    )


class ChargePointAllFeatures(ChargePoint):
    """A charge point which also supports UpdateFirmware and TriggerMessage."""

    triggered_status_notification: list[EVSEType] = []

    @on(Action.update_firmware)
    def _on_update_firmware(self, request_id: int, firmware: dict, **kwargs):
        return call_result.UpdateFirmware(UpdateFirmwareStatusEnumType.rejected.value)

    @on(Action.trigger_message)
    def _on_trigger_message(self, requested_message: str, **kwargs):
        if (requested_message == MessageTriggerEnumType.status_notification) and (
            "evse" in kwargs
        ):
            self.triggered_status_notification.append(
                EVSEType(kwargs["evse"]["id"], kwargs["evse"]["connector_id"])
            )
        return call_result.TriggerMessage(TriggerMessageStatusEnumType.rejected.value)


async def _extra_features_test(
    hass: HomeAssistant,
    cs: CentralSystem,
    cp: ChargePointAllFeatures,
):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    await cp.call(
        call.BootNotification(
            {
                "serial_number": "SERIAL",
                "model": "MODEL",
                "vendor_name": "VENDOR",
                "firmware_version": "VERSION",
            },
            BootReasonEnumType.power_up.value,
        )
    )
    await wait_ready(cs.charge_points[cp_id])

    assert (
        cs.get_metric(cpid, cdet.features, connector_id=0)
        == Profiles.CORE
        | Profiles.SMART
        | Profiles.RES
        | Profiles.AUTH
        | Profiles.FW
        | Profiles.REM
    )

    while len(cp.triggered_status_notification) < 1:
        await asyncio.sleep(0.1)
    assert cp.triggered_status_notification[0].id == 1
    assert cp.triggered_status_notification[0].connector_id == 1


class ChargePointReportUnsupported(ChargePointAllFeatures):
    """A charge point which does not support GetBaseReport."""

    @on(Action.get_base_report)
    def _on_base_report(self, request_id: int, report_base: str, **kwargs):
        raise ocpp.exceptions.NotImplementedError("This is not implemented")


class ChargePointReportFailing(ChargePointAllFeatures):
    """A charge point which keeps failing GetBaseReport."""

    @on(Action.get_base_report)
    def _on_base_report(self, request_id: int, report_base: str, **kwargs):
        raise ocpp.exceptions.InternalError("Test failure")


class ChargePointIncompleteInventory(ChargePointAllFeatures):
    """A charge point accepting GetBaseReport but reporting no connectors.

    Mirrors the FoxESS A-series: the FullInventory contains only a
    charging-station-level EVSE component (evse.id=0) and no Connector
    components, even though the charger has a real connector which it reports
    via StatusNotification(evseId=1, connectorId=1).
    """

    @on(Action.get_base_report)
    def _on_base_report(self, request_id: int, report_base: str, **kwargs):
        assert report_base == ReportBaseEnumType.full_inventory.value
        self.task = asyncio.create_task(self._send_incomplete_inventory(request_id))
        return call_result.GetBaseReport(
            GenericDeviceModelStatusEnumType.accepted.value
        )

    async def _send_incomplete_inventory(self, request_id: int):
        # The real charger's StatusNotifications arrive before the inventory
        # exchange completes; give them time to land first so they are
        # buffered when the report below finishes.
        await asyncio.sleep(1)
        await self.call(
            call.NotifyReport(
                request_id,
                datetime.now(tz=UTC).isoformat(),
                0,
                [
                    ReportDataType(
                        ComponentType("EVSE", evse=EVSEType(0)),
                        VariableType("AllowReset"),
                        [
                            VariableAttributeType(
                                value="true", mutability=MutabilityEnumType.read_only
                            )
                        ],
                    ),
                ],
            )
        )


async def _unsupported_base_report_test(
    hass: HomeAssistant,
    cs: CentralSystem,
    cp: ChargePoint,
):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    await cp.call(
        call.BootNotification(
            {
                "serial_number": "SERIAL",
                "model": "MODEL",
                "vendor_name": "VENDOR",
                "firmware_version": "VERSION",
            },
            BootReasonEnumType.power_up.value,
        )
    )
    await wait_ready(cs.charge_points[cp_id])
    # This charger answers no GetBaseReport, so nothing is detectable from an
    # inventory and SMART can only come from force_smart_charging, which the
    # test charger enables (tests/const.py). Before the override was honoured
    # on 2.0.1 this expectation omitted SMART.
    assert (
        cs.get_metric(cpid, cdet.features, connector_id=0)
        == Profiles.CORE | Profiles.REM | Profiles.FW | Profiles.SMART
    )

    # Regression: a charger whose GetBaseReport yields no connectors (either
    # because it does not implement/answer it, or because — like the FoxESS
    # A-series — it reports only a charging-station-level EVSE with id=0 and no
    # Connector components) must still be treated as having at least one
    # connector. Otherwise the base post_connect connector-slot init loop is
    # empty, session metrics never receive their units, and switching the
    # charger between OCPP 1.6 and 2.0.1 raises a spurious `units_changed`
    # repair (issue #2008 companion). See get_number_of_connectors in ocppv201.
    server_cp = cs.charge_points[cp_id]
    assert server_cp.num_connectors >= 1
    assert server_cp._metrics[(1, csess.session_time)].unit == UnitOfTime.MINUTES

    # Creating the connector slots is only half the job: a StatusNotification
    # must still be routable to them. A GetBaseReport answered with a CallError
    # leaves _inventory None, so acquisition would never be marked complete and
    # every StatusNotification would be buffered forever - the connector
    # entities would exist but permanently read unknown.
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(),
            ConnectorStatusEnumType.occupied.value,
            1,
            1,
        )
    )
    while (
        cs.get_metric(cpid, cstat.status_connector, connector_id=1)
        != ChargePointStatusv16.preparing.value
    ):
        await asyncio.sleep(0.1)
    assert server_cp._pending_status_notifications == []


async def _incomplete_inventory_test(
    hass: HomeAssistant,
    cs: CentralSystem,
    cp: ChargePoint,
    evse_id: int = 1,
):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    await cp.call(
        call.BootNotification(
            {
                "serial_number": "SERIAL",
                "model": "MODEL",
                "vendor_name": "VENDOR",
                "firmware_version": "VERSION",
            },
            BootReasonEnumType.power_up.value,
        )
    )
    # The real charger reports a station-level status (evseId=0/connectorId=0)
    # followed by its connector status right after boot, before the inventory
    # exchange completes, so both land in _pending_status_notifications while
    # the EVSE map is not yet built. The station-level entry must not break
    # the flush (regression: it previously raised IndexError via
    # _connector_status[-1] on an empty list, aborting post_connect).
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(),
            ConnectorStatusEnumType.available.value,
            0,
            0,
        )
    )
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(),
            ConnectorStatusEnumType.occupied.value,
            evse_id,
            1,
        )
    )
    await wait_ready(cs.charge_points[cp_id])

    server_cp = cs.charge_points[cp_id]
    # Inventory reported zero connectors -> normalised to the topology
    # observed in the buffered StatusNotification: one real connector.
    assert server_cp.num_connectors == 1
    assert server_cp._metrics[(1, csess.session_time)].unit == UnitOfTime.MINUTES
    # The buffered StatusNotification must be applied once the fallback
    # connector map is built - not held in _pending_status_notifications -
    # and must land on global connector 1, i.e. the map must reflect the
    # charger's real (evse_id, connector_id) pair rather than an assumed
    # (1, 1).
    while (
        cs.get_metric(cpid, cstat.status_connector, connector_id=1)
        != ChargePointStatusv16.preparing.value
    ):
        await asyncio.sleep(0.1)
    assert server_cp._pending_status_notifications == []
    assert server_cp._evse_to_global == {(evse_id, 1): 1}
    # The station-level notification must land on the charger-level Status
    # metric (the key the OCPP 1.6 handler uses for connectorId=0 and the
    # availability switch reads) - NOT on (0, Status.Connector), which is
    # owned by the EVSE aggregation and would mask the connector's state via
    # the flattened sensor's fallback chain.
    assert (
        server_cp._metrics[(0, cstat.status)].value
        == ConnectorStatusEnumType.available.value
    )


async def _incomplete_inventory_late_evidence_test(
    hass: HomeAssistant,
    cs: CentralSystem,
    cp: ChargePoint,
):
    cp_id = cp.id[:-7]
    cpid = cs.charge_points[cp_id].settings.cpid

    # No StatusNotification before or during the inventory exchange: the
    # charger stays quiet until after setup has finished.
    await cp.call(
        call.BootNotification(
            {
                "serial_number": "SERIAL",
                "model": "MODEL",
                "vendor_name": "VENDOR",
                "firmware_version": "VERSION",
            },
            BootReasonEnumType.power_up.value,
        )
    )
    await wait_ready(cs.charge_points[cp_id])

    server_cp = cs.charge_points[cp_id]
    # One logical connector is exposed (so entities and units exist), and no
    # mapping is invented from nothing.
    assert server_cp.num_connectors == 1
    assert server_cp._evse_to_global == {}

    # The charger's first status arrives only after setup. With no
    # inventory-derived map and no flush ever coming, it must route through
    # the dynamic allocation - the first reported pair becomes connector 1 -
    # rather than being buffered forever with the sensor stuck on unknown.
    # Here the pair is (2, 2): the single-connector entities follow the
    # charger's real connector wherever it lives.
    await cp.call(
        call.StatusNotification(
            datetime.now(tz=UTC).isoformat(),
            ConnectorStatusEnumType.occupied.value,
            2,
            2,
        )
    )
    while (
        cs.get_metric(cpid, cstat.status_connector, connector_id=1)
        != ChargePointStatusv16.preparing.value
    ):
        await asyncio.sleep(0.1)
    assert server_cp._evse_to_global == {(2, 2): 1}
    assert server_cp.num_connectors == 1


@pytest.mark.timeout(360)
async def test_cms_responses_v201(hass, socket_enabled, monkeypatch):
    """Test central system responses to a charger."""

    # Should not have to do this ideally, however web socket in the CSMS
    # restarts if measurands reported by the charger differ from the list
    # from the configuration, which a real charger can deal with but this
    # test cannot
    # config_data[CONF_MONITORED_VARIABLES] = ",".join(supported_measurands)
    cp_id = "CP_2"
    config_data = copy.deepcopy(MOCK_CONFIG_DATA)
    config_data[CONF_CPIDS].append({cp_id: copy.deepcopy(MOCK_CONFIG_CP_APPEND)})
    config_data[CONF_CPIDS][-1][cp_id][CONF_CPID] = "test_v201_cpid"

    config_data[CONF_PORT] = 0

    config_entry = MockConfigEntry(
        domain=OCPP_DOMAIN,
        data=config_data,
        entry_id="test_v201_cms",
        title="test_v201_cms",
        version=2,
        minor_version=0,
    )
    cs: CentralSystem = await create_configuration(hass, config_entry)
    # threading in async validation causes tests to fail
    monkeypatch.setattr(ocpp.messages, "ASYNC_VALIDATION", False)
    await run_charge_point_test(
        websocket_port(cs),
        cp_id,
        ["ocpp2.0.1"],
        lambda ws: ChargePoint("CP_2_client", ws),
        [lambda cp: _run_test(hass, cs, cp)],
    )

    # add v2.1 charger to config entry
    entry = hass.config_entries._entries.get_entries_for_domain(OCPP_DOMAIN)[0]
    cp_id3 = "CP_2_1_allfeatures"
    entry.data[CONF_CPIDS].append({cp_id3: MOCK_CONFIG_CP_APPEND.copy()})
    entry.data[CONF_CPIDS][-1][cp_id3][CONF_CPID] = "test_v21_cpid3"
    # need to reload to setup sensors etc for new charger
    await hass.config_entries.async_reload(entry.entry_id)
    cs = hass.data[DOMAIN][entry.entry_id]

    await run_charge_point_test(
        websocket_port(cs),
        cp_id3,
        ["ocpp2.1"],
        lambda ws: ChargePointAllFeatures("CP_2_1_allfeatures_client", ws),
        [lambda cp: _extra_features_test(hass, cs, cp)],
    )

    await remove_configuration(hass, config_entry)

    cp_id = "CP_2_noreport"
    config_data = copy.deepcopy(MOCK_CONFIG_DATA_3)
    config_data[CONF_CPIDS].append({cp_id: copy.deepcopy(MOCK_CONFIG_CP_APPEND)})
    config_data[CONF_CPIDS][-1][cp_id][CONF_CPID] = "test_v201_cpid"

    config_data[CONF_PORT] = 0

    config_entry = MockConfigEntry(
        domain=OCPP_DOMAIN,
        data=config_data,
        entry_id="test_v201_cms",
        title="test_v201_cms",
        version=2,
        minor_version=0,
    )
    cs = await create_configuration(hass, config_entry)

    await run_charge_point_test(
        websocket_port(cs),
        cp_id,
        ["ocpp2.0.1"],
        lambda ws: ChargePointReportUnsupported("CP_2_noreport_client", ws),
        [lambda cp: _unsupported_base_report_test(hass, cs, cp)],
    )

    cp_id2 = "CP_2_report_fail"
    entry = hass.config_entries._entries.get_entries_for_domain(OCPP_DOMAIN)[0]
    entry.data[CONF_CPIDS].append({cp_id2: MOCK_CONFIG_CP_APPEND.copy()})
    entry.data[CONF_CPIDS][-1][cp_id2][CONF_CPID] = "test_v201_cpid2"
    # need to reload to setup sensors etc for new charger
    await hass.config_entries.async_reload(entry.entry_id)
    cs = hass.data[DOMAIN][entry.entry_id]

    await run_charge_point_test(
        websocket_port(cs),
        cp_id2,
        ["ocpp2.0.1"],
        lambda ws: ChargePointReportFailing("CP_2_report_fail_client", ws),
        [lambda cp: _unsupported_base_report_test(hass, cs, cp)],
    )

    cp_id3 = "CP_2_incomplete"
    entry = hass.config_entries._entries.get_entries_for_domain(OCPP_DOMAIN)[0]
    entry.data[CONF_CPIDS].append({cp_id3: MOCK_CONFIG_CP_APPEND.copy()})
    entry.data[CONF_CPIDS][-1][cp_id3][CONF_CPID] = "test_v201_cpid3"
    # need to reload to setup sensors etc for new charger
    await hass.config_entries.async_reload(entry.entry_id)
    cs = hass.data[DOMAIN][entry.entry_id]

    await run_charge_point_test(
        websocket_port(cs),
        cp_id3,
        ["ocpp2.0.1"],
        lambda ws: ChargePointIncompleteInventory("CP_2_incomplete_client", ws),
        [lambda cp: _incomplete_inventory_test(hass, cs, cp)],
    )

    # Same incomplete inventory, but the charger's real connector lives on
    # EVSE 2: the fallback topology must follow the observed
    # StatusNotification, not assume (1, 1).
    cp_id4 = "CP_2_incomplete_evse2"
    entry = hass.config_entries._entries.get_entries_for_domain(OCPP_DOMAIN)[0]
    entry.data[CONF_CPIDS].append({cp_id4: MOCK_CONFIG_CP_APPEND.copy()})
    entry.data[CONF_CPIDS][-1][cp_id4][CONF_CPID] = "test_v201_cpid4"
    # need to reload to setup sensors etc for new charger
    await hass.config_entries.async_reload(entry.entry_id)
    cs = hass.data[DOMAIN][entry.entry_id]

    await run_charge_point_test(
        websocket_port(cs),
        cp_id4,
        ["ocpp2.0.1"],
        lambda ws: ChargePointIncompleteInventory("CP_2_incomplete_evse2_client", ws),
        [lambda cp: _incomplete_inventory_test(hass, cs, cp, evse_id=2)],
    )

    # Same incomplete inventory, but no StatusNotification arrives until after
    # setup completes: no mapping exists yet (nothing is provisioned from
    # nothing), so the first observed real pair must bind connector 1 via the
    # dynamic allocation.
    cp_id5 = "CP_2_incomplete_late"
    entry = hass.config_entries._entries.get_entries_for_domain(OCPP_DOMAIN)[0]
    entry.data[CONF_CPIDS].append({cp_id5: MOCK_CONFIG_CP_APPEND.copy()})
    entry.data[CONF_CPIDS][-1][cp_id5][CONF_CPID] = "test_v201_cpid5"
    # need to reload to setup sensors etc for new charger
    await hass.config_entries.async_reload(entry.entry_id)
    cs = hass.data[DOMAIN][entry.entry_id]

    await run_charge_point_test(
        websocket_port(cs),
        cp_id5,
        ["ocpp2.0.1"],
        lambda ws: ChargePointIncompleteInventory("CP_2_incomplete_late_client", ws),
        [lambda cp: _incomplete_inventory_late_evidence_test(hass, cs, cp)],
    )

    await remove_configuration(hass, config_entry)
