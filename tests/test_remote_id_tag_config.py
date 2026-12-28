"""The ``remote_id_tag`` option in configuration.yaml sets the tag for starts from Home Assistant."""

from types import SimpleNamespace

import pytest

from custom_components.ocpp.chargepoint import ChargePoint
from custom_components.ocpp.const import (
    CONF_AUTH_LIST,
    CONF_AUTH_STATUS,
    CONF_DEFAULT_AUTH_STATUS,
    CONF_ID_TAG,
    CONF_REMOTE_ID_TAG,
    CONFIG,
    DOMAIN,
)


def _charge_point(data: dict, remote_id_tag: str | None = None) -> SimpleNamespace:
    """Return a stand-in charge point with the given hass.data."""
    return SimpleNamespace(
        id="cp_test", _remote_id_tag=remote_id_tag, hass=SimpleNamespace(data=data)
    )


def _get_tag(config: dict | None) -> str:
    data = {} if config is None else {DOMAIN: {CONFIG: config}}
    return ChargePoint.get_remote_id_tag(_charge_point(data))


def test_a_configured_tag_is_used() -> None:
    """A tag from configuration.yaml is used as it is."""
    assert _get_tag({CONF_REMOTE_ID_TAG: "MYHOMEASSISTANT"}) == "MYHOMEASSISTANT"


def test_a_tag_of_exactly_20_characters_is_used() -> None:
    """The IdToken limit of 20 characters is allowed."""
    tag = "A" * 20
    assert _get_tag({CONF_REMOTE_ID_TAG: tag}) == tag


def test_whitespace_is_stripped() -> None:
    """Leading and trailing spaces are removed."""
    assert _get_tag({CONF_REMOTE_ID_TAG: "  TAG1  "}) == "TAG1"


@pytest.mark.parametrize("bad", ["", "   ", "A" * 21, 12345])
def test_an_invalid_tag_falls_back_to_a_random_one(bad, caplog) -> None:
    """An empty, non-text or too long value gives a random tag and a warning."""
    tag = _get_tag({CONF_REMOTE_ID_TAG: bad})
    assert 0 < len(tag) <= 20
    assert tag != bad
    assert CONF_REMOTE_ID_TAG in caplog.text


def test_no_option_gives_a_random_tag_without_warning(caplog) -> None:
    """Without the option each charger gets its own random tag, silently."""
    first, second = _get_tag({}), _get_tag({})
    assert len(first) == 16 and first != second
    assert CONF_REMOTE_ID_TAG not in caplog.text


def test_no_ocpp_yaml_section_does_not_crash() -> None:
    """With no ``ocpp:`` section hass.data has no ocpp entry yet or no CONFIG key."""
    assert len(_get_tag(None)) == 16
    assert len(ChargePoint.get_remote_id_tag(_charge_point({DOMAIN: {}}))) == 16


def _lookup(config: dict, id_tag: str, remote: str) -> str:
    cp = _charge_point({DOMAIN: {CONFIG: config}}, remote)
    return ChargePoint._lookup_authorization_status(cp, id_tag)


def test_the_remote_tag_is_accepted_when_not_listed() -> None:
    """The remote tag is accepted even when the default status is Invalid."""
    config = {CONF_DEFAULT_AUTH_STATUS: "Invalid", CONF_AUTH_LIST: {}}
    assert _lookup(config, "MYTAG", "MYTAG") == "Accepted"


def test_a_blocked_list_entry_wins_over_the_remote_tag() -> None:
    """A list entry for the same tag decides, so a Blocked card stays blocked."""
    config = {
        CONF_DEFAULT_AUTH_STATUS: "Invalid",
        CONF_AUTH_LIST: {"card": {CONF_ID_TAG: "MYTAG", CONF_AUTH_STATUS: "Blocked"}},
    }
    assert _lookup(config, "MYTAG", "MYTAG") == "Blocked"


def test_a_generated_tag_is_accepted_when_hass_data_is_empty() -> None:
    """Generating a tag and then authorizing it works before the ocpp data exists."""
    cp = _charge_point({})
    cp._remote_id_tag = ChargePoint.get_remote_id_tag(cp)
    assert ChargePoint._lookup_authorization_status(cp, cp._remote_id_tag) == "Accepted"


def test_a_padded_20_character_tag_is_accepted_after_stripping() -> None:
    """The 20 character limit applies to the stripped tag."""
    assert _get_tag({CONF_REMOTE_ID_TAG: "  " + "A" * 20 + "  "}) == "A" * 20
