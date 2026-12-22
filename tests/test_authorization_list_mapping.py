"""The YAML ``authorization_list`` is a mapping of entry name to entry (#2296)."""

from types import SimpleNamespace

import pytest
from ocpp.v16.enums import AuthorizationStatus

from custom_components.ocpp import CONFIG_SCHEMA, async_setup
from custom_components.ocpp.chargepoint import ChargePoint
from custom_components.ocpp.const import (
    CONF_AUTH_LIST,
    CONF_AUTH_STATUS,
    CONF_DEFAULT_AUTH_STATUS,
    CONF_ID_TAG,
    CONFIG,
    DOMAIN,
)


def _lookup(config: dict, id_tag: str) -> str:
    """Run the real lookup against a validated ocpp config."""
    charge_point = SimpleNamespace(
        _remote_id_tag=None,
        hass=SimpleNamespace(data={DOMAIN: {CONFIG: config}}),
    )
    return ChargePoint._lookup_authorization_status(charge_point, id_tag)


def _yaml_config() -> dict:
    """Return the configuration.yaml from #2296, validated like Home Assistant does."""
    return CONFIG_SCHEMA(
        {
            DOMAIN: {
                CONF_DEFAULT_AUTH_STATUS: "Invalid",
                CONF_AUTH_LIST: {
                    "whisky_room": {
                        CONF_ID_TAG: "46aa1ad9",
                        "name": "Guest Room",
                        CONF_AUTH_STATUS: "Accepted",
                    },
                    "no_status": {CONF_ID_TAG: "TAG_NO_STATUS"},
                },
            }
        }
    )[DOMAIN]


def test_a_tag_in_the_yaml_mapping_is_matched() -> None:
    """The documented configuration form must not crash on the first entry."""
    assert _lookup(_yaml_config(), "46aa1ad9") == AuthorizationStatus.accepted.value


def test_a_mapping_entry_without_status_uses_the_default() -> None:
    """An entry with no status falls back to the configured default."""
    assert _lookup(_yaml_config(), "TAG_NO_STATUS") == "Invalid"


def test_an_unknown_tag_uses_the_default() -> None:
    """A tag that is in no entry gets the default status."""
    assert _lookup(_yaml_config(), "unknown") == "Invalid"


@pytest.mark.parametrize("tag", ["A", "B"])
def test_a_plain_list_of_entries_still_works(tag: str) -> None:
    """A list of entries is still accepted."""
    config = {
        CONF_DEFAULT_AUTH_STATUS: "Blocked",
        CONF_AUTH_LIST: [
            {CONF_ID_TAG: "A", CONF_AUTH_STATUS: "Expired"},
            {CONF_ID_TAG: "B"},
        ],
    }
    expected = {"A": "Expired", "B": "Blocked"}[tag]
    assert _lookup(config, tag) == expected


async def test_setup_keeps_authorization_list_out_of_logs(hass, caplog):
    """Loading YAML must not log card IDs, entry keys or display names."""
    config = _yaml_config()
    with caplog.at_level("DEBUG", logger="custom_components.ocpp"):
        assert await async_setup(hass, {DOMAIN: config})
    assert hass.data[DOMAIN][CONFIG] == _yaml_config()
    for private in (
        "46aa1ad9",
        "TAG_NO_STATUS",
        "whisky_room",
        "no_status",
        "Guest Room",
    ):
        assert private not in caplog.text


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("46aa1ad9", "Accepted"),
        ("TAG_NO_STATUS", "Invalid"),
        ("UNKNOWN_CARD", "Invalid"),
    ],
)
def test_authorization_lookup_keeps_tag_out_of_logs(caplog, tag, expected):
    """Protect both configured and unrecognized tags without changing decisions."""
    with caplog.at_level("DEBUG", logger="custom_components.ocpp"):
        assert _lookup(_yaml_config(), tag) == expected
    assert tag not in caplog.text
