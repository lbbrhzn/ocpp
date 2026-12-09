"""Regression tests for OCPP 1.6 feature profile separators."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.ocpp.enums import Profiles
from custom_components.ocpp.ocppv16 import ChargePoint


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "Core,FirmwareManagement,LocalAuthListManagement,Reservation,"
        "SmartCharging,RemoteTrigger",
        "Core;FirmwareManagement;LocalAuthListManagement;Reservation;"
        "SmartCharging;RemoteTrigger",
        "Core; FirmwareManagement, LocalAuthListManagement; Reservation,"
        " SmartCharging; RemoteTrigger",
    ],
    ids=["standard", "evpoint", "mixed"],
)
async def test_supported_feature_profile_separators(value):
    """Detect every advertised profile without forcing SmartCharging."""
    charger = SimpleNamespace(
        settings=SimpleNamespace(force_smart_charging=False),
        call=AsyncMock(
            return_value=SimpleNamespace(
                configuration_key=[
                    {
                        "key": "SupportedFeatureProfiles",
                        "readonly": True,
                        "value": value,
                    }
                ]
            )
        ),
        notify_ha=AsyncMock(),
    )

    features = await ChargePoint.get_supported_features(charger)

    assert features == (
        Profiles.CORE
        | Profiles.FW
        | Profiles.AUTH
        | Profiles.RES
        | Profiles.SMART
        | Profiles.REM
    )
    charger.notify_ha.assert_not_called()
