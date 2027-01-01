"""Representation of a OCPP Entities."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import contextlib
from dataclasses import replace
import hmac
from http import HTTPStatus
import json
import logging
import re
import ssl

from functools import partial
from homeassistant.config_entries import ConfigEntry, SOURCE_INTEGRATION_DISCOVERY
from homeassistant.const import STATE_OK, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, ServiceResponse
from homeassistant.exceptions import HomeAssistantError
import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from ocpp.exceptions import OCPPError
from websockets.exceptions import ConnectionClosed
from websockets import Subprotocol, NegotiationError
import websockets.server
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import InvalidHeader
from websockets.headers import build_www_authenticate_basic, parse_authorization_basic
from websockets.http11 import Request, Response

from .ocppv16 import ChargePoint as ChargePointv16
from .ocppv201 import ChargePoint as ChargePointv201

from .const import (
    CONF_AUTHORIZATION_KEY,
    DEFAULT_AUTHORIZATION_KEY,
    CentralSystemSettings,
    DOMAIN,
    FOUND_CONNECTORS,
    OCPP_1_6,
    OCPP_2_0,
    OCPP_VERSION_AUTO,
    ChargerSystemSettings,
    settings_from_config,
)
from .enums import (
    HAChargerServices as csvcs,
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
    Profiles as prof,
)
from .chargepoint import SetVariableResult

_LOGGER: logging.Logger = logging.getLogger(__package__)

# Per-connector session metrics: read from the connectors before connector 0.
_SESSION_METRICS: frozenset[str] = frozenset(m.value for m in csess)


class RedactAuthorization(logging.Filter):
    """Hide the credentials in the request headers websockets logs at debug level."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Replace the value of an Authorization header line."""
        if (
            isinstance(record.args, tuple)
            and len(record.args) == 2
            and str(record.args[0]).lower() in ("authorization", "proxy-authorization")
        ):
            record.args = (record.args[0], "[redacted]")
        return True


# With debug logging on, websockets logs every request header, including a charger's
# Basic credentials. The server logs through this child of "websockets.server", so
# enabling "websockets" debug logging still shows the handshake, without the key.
_WS_LOGGER: logging.Logger = logging.getLogger("websockets.server.ocpp")
_WS_LOGGER.addFilter(RedactAuthorization())
# Uncomment these when Debugging
# logging.getLogger("asyncio").setLevel(logging.DEBUG)
# logging.getLogger("websockets").setLevel(logging.DEBUG)

# Schedule reads share the OCPP call lock with stop and limit commands.
_SCHEDULE_READ_TIMEOUT = 1.0

UFW_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Required("firmware_url"): cv.string,
        vol.Optional("delay_hours"): cv.positive_int,
    }
)
CONF_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Required("ocpp_key"): cv.string,
        vol.Required("value"): cv.string,
    }
)
GCONF_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Optional("ocpp_key"): cv.string,
    }
)

# Reject fractional inputs instead of silently querying a different connector.
_SCHEDULE_INTEGER = vol.All(cv.string, vol.Match(r"^[0-9]+$"), vol.Coerce(int))
GCS_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Optional("conn_id", default=1): _SCHEDULE_INTEGER,
        vol.Optional("duration", default=3600): vol.All(
            _SCHEDULE_INTEGER, vol.Range(min=1)
        ),
        vol.Optional("charging_rate_unit"): vol.In(("A", "W")),
    }
)
GDIAG_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Required("upload_url"): cv.string,
    }
)
TRANS_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Required("vendor_id"): cv.string,
        vol.Optional("message_id"): cv.string,
        vol.Optional("data"): cv.string,
    }
)
# Avoid truncating a fractional connector, duration or watt limit.
_START_INTEGER = vol.All(
    cv.string, vol.Match(r"^[0-9]+$"), vol.Coerce(int), vol.Range(min=1)
)


def _start_tag(value: str) -> str:
    """Preserve the exact OCPP 1.6 identifier, including leading zeroes."""
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 20
        or not value.isprintable()
        or value != value.strip()
    ):
        raise vol.Invalid("Expected a printable ID tag of 1 to 20 characters")
    return value


def _validate_start(data: dict) -> dict:
    """Require a charging limit when a schedule duration is supplied."""
    if "duration" in data and not ("limit_amps" in data or "limit_watts" in data):
        raise vol.Invalid("duration requires limit_amps or limit_watts")
    return data


def _exact_tagged_address(data):
    """Do not coerce a tagged request into a different charger address."""
    if isinstance(data, dict) and "id_tag" in data:
        address = data.get("devid")
        if not isinstance(address, str) or address != address.strip():
            raise vol.Invalid("Use the exact HA charger ID for a tagged start")
    return data


_LIMIT_FIELDS = {
    vol.Required("devid"): vol.All(cv.string, str.strip, vol.Length(min=1)),
    vol.Optional("conn_id", default=1): _START_INTEGER,
    vol.Exclusive("limit_amps", "limit"): vol.All(
        cv.string,
        vol.Match(r"^[0-9]+(?:[.][0-9])?$"),
        vol.Coerce(float),
        vol.Range(min=0.1, max=float("inf"), max_included=False),
    ),
    vol.Exclusive("limit_watts", "limit"): _START_INTEGER,
}

START_TRANSACTION_SERVICE_DATA_SCHEMA = vol.Schema(
    vol.All(
        _exact_tagged_address,
        {
            **_LIMIT_FIELDS,
            vol.Optional("id_tag"): _start_tag,
            vol.Optional("duration"): _START_INTEGER,
        },
        _validate_start,
    )
)


def _require_session_limit(data: dict) -> dict:
    """Require one of the mutually exclusive limit fields."""
    if "limit_amps" not in data and "limit_watts" not in data:
        raise vol.Invalid("Specify limit_amps or limit_watts")
    return data


SET_SESSION_LIMIT_SERVICE_DATA_SCHEMA = vol.Schema(
    vol.All(_LIMIT_FIELDS, _require_session_limit)
)
CHRGR_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Optional("limit_amps"): cv.positive_float,
        vol.Optional("limit_watts"): cv.positive_int,
        vol.Optional("conn_id"): cv.positive_int,
        # Keep a mapping returned by Home Assistant's template engine as a
        # mapping. cv.string deliberately unwraps ResultWrapper dictionaries
        # to their rendered text, so it must be tried after dict.
        vol.Optional("custom_profile"): vol.Any(dict, cv.string),
    }
)
CUSTMSG_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Required("requested_message"): cv.string,
    }
)


def _connector_id(value) -> int:
    """Validate an integral, positive connector ID.

    ``vol.Coerce(int)`` would silently truncate fractional values
    (``1.9`` -> ``1``), changing the meaning of the request. Reject
    those instead.
    """
    if isinstance(value, bool):
        raise vol.Invalid("conn_id must be an integer")
    if isinstance(value, int):
        as_int = value
    elif isinstance(value, float):
        # float() rounding must not turn a fraction into a valid id, and
        # inf/nan must not reach int()
        if not value.is_integer():
            raise vol.Invalid("conn_id must be an integer, not a fraction")
        as_int = int(value)
    elif isinstance(value, str):
        text = value.strip()
        if not (text.isdigit() or (text.startswith("-") and text[1:].isdigit())):
            raise vol.Invalid("conn_id must be an integer")
        as_int = int(text)
    else:
        raise vol.Invalid("conn_id must be an integer")
    if as_int < 1:
        raise vol.Invalid("conn_id must be a positive integer")
    return as_int


CLEAR_PROFILE_SERVICE_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional("devid"): cv.string,
        vol.Optional("conn_id"): _connector_id,
    }
)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _invalid_custom_profile(message: str) -> HomeAssistantError:
    """Create a caller-visible error without exposing the supplied profile."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="invalid_custom_profile",
        translation_placeholders={"message": message},
    )


def _json_error_message(error: json.JSONDecodeError) -> str:
    """Describe a JSON syntax error without including the input document."""
    return f"invalid JSON: {error.msg} at line {error.lineno}, column {error.colno}"


def redact_authorization_keys(cpids: list) -> list:
    """Return the charger configs with each authorization key hidden, for logging."""
    return [
        {
            cp_id: {**settings, CONF_AUTHORIZATION_KEY: "**REDACTED**"}
            if settings.get(CONF_AUTHORIZATION_KEY)
            else settings
            for cp_id, settings in cpid.items()
        }
        for cpid in cpids
    ]


def _parse_custom_profile(custom_profile: dict | str, cp_id: str) -> dict:
    """Return a custom profile mapping, preserving valid JSON verbatim."""
    if isinstance(custom_profile, dict):
        return custom_profile

    if not isinstance(custom_profile, str):
        raise _invalid_custom_profile(
            f"expected a mapping or JSON object, got {type(custom_profile).__name__}"
        )

    used_legacy_fallback = False
    try:
        profile = json.loads(custom_profile)
    except json.JSONDecodeError as original_error:
        if "'" not in custom_profile:
            raise _invalid_custom_profile(
                _json_error_message(original_error)
            ) from original_error

        try:
            profile = json.loads(custom_profile.replace("'", '"'))
        except json.JSONDecodeError as legacy_error:
            raise _invalid_custom_profile(
                f"{_json_error_message(original_error)}; "
                "legacy single-quote compatibility parsing also failed"
            ) from legacy_error
        except (ValueError, RecursionError) as legacy_error:
            raise _invalid_custom_profile(
                f"{_json_error_message(original_error)}; legacy single-quote "
                "compatibility parsing exceeded JSON parser limits"
            ) from legacy_error
        used_legacy_fallback = True
    except (ValueError, RecursionError) as parser_error:
        raise _invalid_custom_profile(
            "JSON could not be decoded within parser limits"
        ) from parser_error

    if not isinstance(profile, dict):
        raise _invalid_custom_profile(
            f"expected a JSON object, got {type(profile).__name__}"
        )

    if used_legacy_fallback:
        _LOGGER.debug(
            "%s: parsed custom_profile using legacy single-quote compatibility; "
            "prefer a mapping or valid JSON object",
            cp_id,
        )

    return profile


class CentralSystem:
    """Server for handling OCPP connections."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        """Instantiate instance of a CentralSystem."""
        self.hass = hass
        self.entry = entry
        self.settings = settings_from_config(CentralSystemSettings, entry.data)
        self.subprotocols = self._resolve_subprotocols(self.settings)
        self._server = None
        self.id = self.settings.csid
        self.charge_points = {}  # uses cp_id as reference to charger instance
        self._schedule_reads: set[str] = set()
        self.cpids = {}  # dict of {cpid:cp_id}
        self.connections = 0
        # Whether async_setup_entry forwarded the entity platforms. Unload
        # has to mirror that exact decision - deriving it from anything
        # live (connection count, current entry data) diverges from what
        # setup actually did whenever state changed in between.
        self.platforms_forwarded = False
        # The entry data a charger's setup last saved, so the update listener
        # can tell that save from a change that needs a reload
        self.saved_by_setup: dict | None = None
        # The connector counts chargers reported, by OCPP id, kept as soon as
        # they're found. They're in hass.data, so the setup after a reload
        # reads them, as it did when they were written into the entry's data.
        # There, any save of the entry would store them, including a fallback
        # after a failed read. Saving the count is #2268.
        self.found_connectors: dict[str, int] = (
            hass.data.setdefault(DOMAIN, {})
            .setdefault(FOUND_CONNECTORS, {})
            .setdefault(entry.entry_id, {})
        )

        # Service registration is performed globally by the integration setup
        # (custom_components/ocpp/__init__.py) so that multiple central system
        # instances do not overwrite each other's handlers.  See
        # _register_domain_services() in __init__.py.

    @staticmethod
    async def create(hass: HomeAssistant, entry: ConfigEntry):
        """Create instance and start listening for OCPP connections on given port."""
        self = CentralSystem(hass, entry)

        if self.settings.ssl:
            self.ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            # see https://community.home-assistant.io/t/certificate-authority-and-self-signed-certificate-for-ssl-tls/196970
            localhost_certfile = self.settings.ssl_certfile_path
            localhost_keyfile = self.settings.ssl_keyfile_path
            await self.hass.async_add_executor_job(
                partial(
                    self.ssl_context.load_cert_chain,
                    localhost_certfile,
                    keyfile=localhost_keyfile,
                )
            )
        else:
            self.ssl_context = None

        server = await websockets.serve(
            self.on_connect,
            self.settings.host,
            self.settings.port,
            select_subprotocol=self.select_subprotocol,
            subprotocols=self.subprotocols,
            ping_interval=None,  # ping interval is not used here, because we send pings mamually in ChargePoint.monitor_connection()
            ping_timeout=None,
            close_timeout=self.settings.websocket_close_timeout,
            ssl=self.ssl_context,
            process_request=self.process_request,
            logger=_WS_LOGGER,
        )
        self._server = server
        return self

    @staticmethod
    def _norm_conn(connector_id: int | None) -> int:
        if connector_id is None:
            return 0
        try:
            return int(connector_id)
        except Exception:
            return 0

    @staticmethod
    def _resolve_subprotocols(settings: CentralSystemSettings) -> list:
        """Return the websocket subprotocols the server should advertise.

        When the user pins an OCPP version (config-flow "OCPP version" field is
        not ``auto``), advertise only that version's subprotocol so a charger
        that offers several versions cannot negotiate the wrong one. ``auto``
        advertises everything the integration supports, preserving the previous
        behaviour.
        """
        ocpp_version = settings.ocpp_version
        if ocpp_version and ocpp_version != OCPP_VERSION_AUTO:
            return [f"ocpp{ocpp_version}"]
        return list(settings.subprotocols)

    def select_subprotocol(
        self, connection: ServerConnection, subprotocols
    ) -> Subprotocol | None:
        """Override default subprotocol selection."""

        _LOGGER.debug("Charger offered subprotocols: %s", list(subprotocols or []))

        # Returning None here (rather than raising, as the websockets default
        # does) is a deliberate deviation that lets a charger offering no
        # subprotocol default to OCPP 1.6, and it is kept. It is only valid
        # while the server is actually willing to talk 1.6: when the version is
        # pinned to 2.x, accepting such a connection would create a v1.6
        # ChargePoint that then poisons the charge point cache for the
        # follow-up connection, so reject instead.
        if not subprotocols:
            if OCPP_1_6 in self.subprotocols:
                return None
            raise NegotiationError(
                "no subprotocol offered; expected one of "
                + ", ".join(self.subprotocols)
            )

        # Server and client both offer subprotocols. Look for a shared one,
        # iterating the server's ordered list - the documented websockets
        # behaviour this function overrides ("pick the first one in the list
        # declared the server"). This loop previously iterated the client's
        # offer as a set instead, so for a charger offering several
        # subprotocols the negotiated version depended on set-iteration order
        # and varied between handshakes. Pinning an OCPP version leaves a
        # single entry in self.subprotocols, which is how a charger is held to
        # a version other than the default preference.
        proposed_subprotocols = set(subprotocols)
        for subprotocol in self.subprotocols:
            if subprotocol in proposed_subprotocols:
                return subprotocol

        # No common subprotocol was found.
        raise NegotiationError(
            "invalid subprotocol; expected one of " + ", ".join(self.subprotocols)
        )

    @staticmethod
    def _negotiated_ocpp_version(websocket: ServerConnection) -> str:
        """Return the ocpp version string implied by the negotiated subprotocol.

        Mirrors how ``ChargePoint._ocpp_version`` is derived in the v16/v201
        subclasses: ``ocpp1.6`` -> ``1.6``, ``ocpp2.0.1`` -> ``2.0.1``,
        ``ocpp2.1`` -> ``2.1``. A charger that offers no subprotocol defaults
        to 1.6.
        """
        subprotocol = websocket.subprotocol
        if not subprotocol:
            return "1.6"
        return subprotocol.replace("ocpp", "")

    def _build_charge_point(self, cp_id: str, websocket: ServerConnection, cp_settings):
        """Construct the ChargePoint matching this connection's subprotocol."""
        if websocket.subprotocol and websocket.subprotocol.startswith(OCPP_2_0):
            return ChargePointv201(
                cp_id, websocket, self.hass, self.entry, self.settings, cp_settings
            )
        return ChargePointv16(
            cp_id, websocket, self.hass, self.entry, self.settings, cp_settings
        )

    @staticmethod
    def charger_id_from_path(path: str) -> str:
        """Return the charger id, the last segment of the websocket path."""
        cp_id = path.strip("/")
        return cp_id[cp_id.rfind("/") + 1 :]

    def authorization_key(self, cp_id: str) -> str:
        """Return the authorization key configured for a charger, if any."""
        for cfg in self.settings.cpids:
            if settings := cfg.get(cp_id):
                return settings.get(CONF_AUTHORIZATION_KEY, DEFAULT_AUTHORIZATION_KEY)
        return DEFAULT_AUTHORIZATION_KEY

    def process_request(
        self, connection: ServerConnection, request: Request
    ) -> Response | None:
        """Check HTTP Basic authentication for chargers with an authorization key.

        This is OCPP Security Profile 1 (ws) and 2 (wss): the username is the
        charger id and the password its authorization key. It runs before the
        websocket handshake, so a connection with missing or wrong credentials
        never reaches on_connect and cannot replace the charger's session.
        """
        cp_id = self.charger_id_from_path(request.path)
        if not (key := self.authorization_key(cp_id)):
            return None
        try:
            username, password = parse_authorization_basic(
                request.headers["Authorization"]
            )
            password_bytes = password.encode()
        # UnicodeError covers both versions websockets allows: 14.x decodes the password
        # as strict UTF-8 and raises UnicodeDecodeError; later versions keep the bytes as
        # surrogates, so encoding the password raises UnicodeEncodeError.
        except (LookupError, InvalidHeader, UnicodeError):
            username, password_bytes = "", b""
        if username == cp_id and hmac.compare_digest(password_bytes, key.encode()):
            return None
        _LOGGER.warning("Rejected charger %s: missing or wrong credentials", cp_id)
        response = connection.respond(HTTPStatus.UNAUTHORIZED, "Invalid credentials\n")
        response.headers["WWW-Authenticate"] = build_www_authenticate_basic("OCPP")
        return response

    async def on_connect(self, websocket: ServerConnection):
        """Request handler executed for every new OCPP connection."""
        if websocket.subprotocol is not None:
            _LOGGER.info("Websocket Subprotocol matched: %s", websocket.subprotocol)
        else:
            _LOGGER.info(
                "Websocket Subprotocol not provided by charger: default to ocpp1.6"
            )

        _LOGGER.info(f"Charger websocket path={websocket.request.path}")
        cp_id = self.charger_id_from_path(websocket.request.path)
        if cp_id not in self.charge_points:
            try:
                config_flow = False
                for cfg in self.settings.cpids:
                    if cfg.get(cp_id):
                        config_flow = True
                        cp_settings = settings_from_config(
                            ChargerSystemSettings, list(cfg.values())[0]
                        )
                        cp_settings.num_connectors = self.found_connectors.get(
                            cp_id, cp_settings.num_connectors
                        )
                        _LOGGER.info(
                            f"Charger match found for {cp_settings.cpid}:{cp_id}"
                        )
                        settings = replace(
                            self.settings,
                            cpids=redact_authorization_keys(self.settings.cpids),
                        )
                        _LOGGER.debug(f"Central settings: {settings}")

                if not config_flow:
                    # discovery_info for flow
                    info = {"cp_id": cp_id, "entry": self.entry}
                    await self.hass.config_entries.flow.async_init(
                        DOMAIN,
                        context={"source": SOURCE_INTEGRATION_DISCOVERY},
                        data=info,
                    )
                    # use return to wait for config entry to reload after discovery
                    return

                self.cpids.update({cp_settings.cpid: cp_id})
            except Exception as e:
                _LOGGER.error(f"Failed to setup charger {cp_id}: {str(e)}")
                return

            charge_point = self._build_charge_point(cp_id, websocket, cp_settings)
            self.charge_points[cp_id] = charge_point
            self.connections += 1
            _LOGGER.info(
                f"Charger {cp_settings.cpid}:{cp_id} connected to {self.settings.host}:{self.settings.port}."
            )
            _LOGGER.info(
                f"{self.connections} charger(s): {self.cpids} now connected to central system:{self.settings.csid}."
            )
            await charge_point.start()
        else:
            charge_point = self.charge_points[cp_id]
            negotiated_version = self._negotiated_ocpp_version(websocket)
            if negotiated_version != charge_point._ocpp_version:
                # The charger reconnected negotiating a different OCPP version
                # than the cached ChargePoint was built with. The cached object
                # carries a fixed validator / message set / entity model, so
                # reusing it would validate the new version's payloads against
                # the old version's schema (e.g. a 2.0.1 BootNotification
                # against the 1.6 schema), raising FormatViolationError on
                # every reconnect until the config entry is reloaded. Some
                # chargers (e.g. FoxESS A-series) make a short-lived 1.6 probe
                # connection right after a version switch, which is exactly
                # what plants the mismatched object. Rebuild the ChargePoint
                # from this handshake's negotiated subprotocol instead. See
                # issue #2008.
                _LOGGER.info(
                    f"Charger {cp_id} reconnected with a different OCPP version "
                    f"({charge_point._ocpp_version} -> {negotiated_version}); "
                    f"rebuilding charge point."
                )
                # stop() closes the websocket before cancelling its tasks, so a
                # failure to close would otherwise leave the stale instance's
                # monitor_connection running against a charger that has already
                # been replaced here - duplicate pings and metric writes.
                # Cancel them explicitly if stop() does not get that far.
                try:
                    await charge_point.stop()
                except Exception:
                    _LOGGER.debug(
                        "Error stopping stale charge point %s during rebuild; "
                        "cancelling its tasks directly",
                        cp_id,
                        exc_info=True,
                    )
                    for task in getattr(charge_point, "tasks", None) or []:
                        task.cancel()
                charge_point = self._build_charge_point(
                    cp_id, websocket, charge_point.settings
                )
                self.charge_points[cp_id] = charge_point
                await charge_point.start()
            else:
                _LOGGER.info(
                    f"Charger {cp_id} reconnected to {self.settings.host}:{self.settings.port}."
                )
                await charge_point.reconnect(websocket)

    def _get_metrics(self, id: str):
        """Return (cp_id, metrics mapping, cp instance, safe int num_connectors)."""
        cp_id = self.cpids.get(id, id)
        cp = self.charge_points.get(cp_id)

        def _safe_int(value, default=1):
            try:
                iv = int(value)
                return iv if iv > 0 else default
            except Exception:
                return default

        n_connectors = _safe_int(getattr(cp, "num_connectors", 1), default=1)

        return (
            (cp_id, cp._metrics, cp, n_connectors)
            if cp is not None
            else (None, None, None, None)
        )

    def get_metric(self, id: str, measurand: str, connector_id: int | None = None):
        """Return last known value for given measurand."""
        cp_id, m, cp, n_connectors = self._get_metrics(id)
        if cp is None:
            return None

        def _try_val(key):
            with contextlib.suppress(Exception):
                val = m[key].value
                return val
            return None

        # 1) Explicit connector_id (including 0): just get it
        if connector_id is not None:
            conn = self._norm_conn(connector_id)
            return _try_val((conn, measurand))

        # 2) A session metric (transaction id, meter start, session energy and
        # time) belongs to a connector, never to the charge point. Connector 0
        # holds a placeholder for it: on 1.6 its transaction id is settled to 0
        # by the station meter's MeterValues (#2170), and its meter start is
        # restored once and never updated. Read first, either one hid the
        # running session from the charger-level sensor of a single-connector
        # charger for good, so the connectors come first here.
        if measurand in _SESSION_METRICS:
            for c in range(1, int(n_connectors) + 1):
                val = _try_val((c, measurand))
                if val is not None:
                    return val

        # 3) No connector_id: try CHARGER level (conn=0)
        val = _try_val((0, measurand))
        if val is not None:
            return val

        # 3) Legacy "flat" key (before the connector support)
        with contextlib.suppress(Exception):
            val = m[measurand].value
            if val is not None:
                return val

        # 4) Fallback to connector 1 (old tests often expect this)
        if n_connectors >= 1:
            val = _try_val((1, measurand))
            if val is not None:
                return val

        # 5) Last resort: find the first connector 2..N with value
        for c in range(2, int(n_connectors) + 1):
            val = _try_val((c, measurand))
            if val is not None:
                return val

        return None

    def is_transaction_indeterminate(
        self, id: str, connector_id: int | None = None
    ) -> bool:
        """Return whether a connector's transaction state is held as unresolved.

        An OCPP 1.6 charge point holds a connector when a StopTransaction
        could not be attributed to it with certainty; controls that act on
        the connector's transaction stay unavailable until the charger's
        next status report settles it.
        """
        cp_id = self.cpids.get(id, id)
        cp = self.charge_points.get(cp_id)
        unsafe = getattr(cp, "transaction_is_unsafe", None)
        if unsafe is None:
            held = getattr(cp, "_tx_indeterminate", None)
            return bool(held) and connector_id in held
        # The same rule stop_transaction applies: held, or sharing its id
        # with a held connector, so the entity never offers a stop that the
        # charge point would refuse.
        return bool(unsafe(connector_id))

    def get_availability_status(self, id: str):
        """Return the status that drives the charger availability switch.

        A station-level status is authoritative when the charger reports one.
        Some single-connector chargers only send StatusNotification for
        connector 1, so use that connector's status only while the station
        status is absent. Never apply this fallback to a charger known to have
        multiple connectors.
        """
        _, _, cp, runtime_connectors = self._get_metrics(id)
        if cp is None:
            return None

        station_status = self.get_metric(id, cstat.status, connector_id=0)
        if station_status is not None:
            # Metrics carry no observation timestamp, so presence is the only
            # reliable precedence signal; once reported, station status stays
            # authoritative over the connector fallback.
            return station_status

        configured_connectors = getattr(
            getattr(cp, "settings", None), "num_connectors", 1
        )
        try:
            configured_connectors = int(configured_connectors)
        except (TypeError, ValueError):
            configured_connectors = 1
        if configured_connectors < 1:
            configured_connectors = 1

        # During startup the runtime count begins at one until discovery
        # finishes. If either source already identifies a multi-connector
        # charger, remain conservative and do not borrow connector 1's state.
        if max(runtime_connectors, configured_connectors) != 1:
            return None

        return self.get_metric(id, cstat.status_connector, connector_id=1)

    def del_metric(self, id: str, measurand: str, connector_id: int | None = None):
        """Set given measurand to None."""
        cp_id, m, cp, n_connectors = self._get_metrics(id)

        if m is None:
            return None

        conn = self._norm_conn(connector_id)
        try:
            m[(conn, measurand)].value = None
        except Exception:
            if conn == 0:
                with contextlib.suppress(Exception):
                    m[measurand].value = None
        return None

    def get_unit(self, id: str, measurand: str, connector_id: int | None = None):
        """Return unit of given measurand."""
        cp_id, m, cp, n_connectors = self._get_metrics(id)

        if cp is None:
            return None

        def _try_unit(key):
            with contextlib.suppress(Exception):
                val = m[key].unit
                if isinstance(val, str) and val.strip() == "":
                    return None
                return val
            return None

        if connector_id is not None:
            conn = self._norm_conn(connector_id)
            return _try_unit((conn, measurand))

        val = _try_unit((0, measurand))
        if val is not None:
            return val

        with contextlib.suppress(Exception):
            val = m[measurand].unit
            if isinstance(val, str) and val.strip() == "":
                val = None
            if val is not None:
                return val

        if n_connectors >= 1:
            val = _try_unit((1, measurand))
            if val is not None:
                return val

        for c in range(2, int(n_connectors) + 1):
            val = _try_unit((c, measurand))
            if val is not None:
                return val

        return None

    def get_ha_unit(self, id: str, measurand: str, connector_id: int | None = None):
        """Return home assistant unit of given measurand."""
        cp_id, m, cp, n_connectors = self._get_metrics(id)

        if cp is None:
            return None

        def _try_ha_unit(key):
            with contextlib.suppress(Exception):
                val = m[key].ha_unit
                if isinstance(val, str) and val.strip() == "":
                    return None
                return val
            return None

        if connector_id is not None:
            conn = self._norm_conn(connector_id)
            return _try_ha_unit((conn, measurand))

        val = _try_ha_unit((0, measurand))
        if val is not None:
            return val

        with contextlib.suppress(Exception):
            val = m[measurand].ha_unit
            if isinstance(val, str) and val.strip() == "":
                val = None
            if val is not None:
                return val

        if n_connectors >= 1:
            val = _try_ha_unit((1, measurand))
            if val is not None:
                return val

        for c in range(2, int(n_connectors) + 1):
            val = _try_ha_unit((c, measurand))
            if val is not None:
                return val

        return None

    def get_extra_attr(self, id: str, measurand: str, connector_id: int | None = None):
        """Return extra attributes for given measurand."""
        cp_id, m, cp, n_connectors = self._get_metrics(id)

        if cp is None:
            return None

        def _try_extra(key):
            with contextlib.suppress(Exception):
                val = m[key].extra_attr
                if isinstance(val, dict) and not val:
                    return None
                return val
            return None

        if connector_id is not None:
            conn = self._norm_conn(connector_id)
            return _try_extra((conn, measurand))

        val = _try_extra((0, measurand))
        if val is not None:
            return val

        with contextlib.suppress(Exception):
            val = m[measurand].extra_attr
            if isinstance(val, dict) and not val:
                val = None
            if val is not None:
                return val

        if n_connectors >= 1:
            val = _try_extra((1, measurand))
            if val is not None:
                return val

        for c in range(2, int(n_connectors) + 1):
            val = _try_extra((c, measurand))
            if val is not None:
                return val

        return None

    def get_available(self, id: str, connector_id: int | None = None):
        """Return whether the charger is connected.

        Only a lost connection makes entities unavailable, whatever connector_id
        is. A connector's status, Faulted included, is something to show, not a
        reason to hide it.
        """
        _cp_id, _m, cp, _n = self._get_metrics(id)

        if cp is None:
            return None

        return cp.status == STATE_OK

    def get_supported_features(self, id: str):
        """Return what profiles the charger supports."""
        # allow id to be either cpid or cp_id
        cp_id = self.cpids.get(id, id)

        if cp_id in self.charge_points:
            return self.charge_points[cp_id].supported_features
        return 0

    def session_transaction_id(self, id: str, connector_id: int) -> str | None:
        """Return the transaction id displayed for a connector, or None."""
        cp_id, m, cp, _n = self._get_metrics(id)
        if cp is None:
            return None
        value = None
        with contextlib.suppress(Exception):
            value = m[(self._norm_conn(connector_id), csess.transaction_id)].value
        if value in (None, "", 0):
            return None
        return str(value)

    def charger_generation(self, id: str) -> int:
        """Return how many BootNotifications the charger has sent, or 0."""
        _cp_id, _m, cp, _n = self._get_metrics(id)
        return int(getattr(cp, "charger_generation", 0) or 0) if cp else 0

    def session_limit_available(self, id: str, connector_id: int) -> bool:
        """Whether a connector's session limit can be set right now.

        The charger must be up with SmartCharging, the connector must read
        Charging or Suspended, a transaction id must be displayed, and on 1.6
        the connector must not be held after an unattributed stop. The charger
        itself rejects a TxProfile whose transaction id no longer matches, so
        this is a filter, not a guarantee.
        """
        cp_id, m, cp, _n = self._get_metrics(id)
        if cp is None or cp.status != STATE_OK:
            return False
        if not bool(cp.supported_features & prof.SMART):
            return False
        conn = self._norm_conn(connector_id)
        status_val = None
        with contextlib.suppress(Exception):
            status_val = m[(conn, cstat.status_connector)].value
        if _norm(str(status_val or "")) not in {
            "charging",
            "suspendedev",
            "suspendedevse",
        }:
            return False
        if self.session_transaction_id(id, conn) is None:
            return False
        unsafe = getattr(cp, "transaction_is_unsafe", None)
        if unsafe is not None and unsafe(conn):
            return False
        return True

    def session_limit_check(self, id: str, connector_id: int):
        """Bind a queued slider change to its original OCPP 1.6 charger."""
        cp_id = self.cpids.get(id, id)
        cp = self.charge_points.get(cp_id)
        if not isinstance(cp, ChargePointv16):
            return None
        check_session = cp.session_limit_check(connector_id)

        def check() -> None:
            if self.charge_points.get(self.cpids.get(id, id)) is not cp:
                raise HomeAssistantError(
                    "Charger changed while session limit was queued"
                )
            check_session()

        return check

    async def set_session_charge_rate_amps(
        self,
        id: str,
        connector_id: int,
        value: float,
    ) -> bool:
        """Set a connector's session limit; the maximum is a limit like any other."""
        cp_id = self.cpids.get(id, id)
        cp = self.charge_points.get(cp_id)
        if cp is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unavailable",
                translation_placeholders={"message": id},
            )
        return await cp.set_session_limit(int(connector_id), float(value))

    def session_default_limit_available(self, id: str, connector_id: int) -> bool:
        """Whether a connector's default session limit can be set right now.

        The charger must be up with SmartCharging and have said where the
        connector's profile goes. A TxDefaultProfile needs no transaction, so
        the connector's status does not matter. The charge point checks the
        target again before sending.
        """
        _cp_id, _m, cp, _n = self._get_metrics(id)
        if cp is None or cp.status != STATE_OK:
            return False
        if not bool(cp.supported_features & prof.SMART):
            return False
        return bool(cp.session_default_target_known(self._norm_conn(connector_id)))

    async def set_session_default_charge_rate_amps(
        self,
        id: str,
        connector_id: int,
        value: float,
    ) -> bool:
        """Set a connector's default session limit."""
        cp_id = self.cpids.get(id, id)
        cp = self.charge_points.get(cp_id)
        if cp is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unavailable",
                translation_placeholders={"message": id},
            )
        return await cp.set_session_default_limit(int(connector_id), float(value))

    async def set_max_charge_rate_amps(
        self, id: str, value: float, connector_id: int = 0
    ):
        """Set the station maximum in amps; connector_id is retained but unused."""
        # allow id to be either cpid or cp_id
        cp_id = self.cpids.get(id, id)

        if cp_id in self.charge_points:
            return await self.charge_points[cp_id].set_station_charge_rate(
                limit_amps=value
            )
        return False

    async def set_charger_state(
        self,
        id: str,
        service_name: str,
        state: bool = True,
        connector_id: int | None = 1,
    ):
        """Carry out requested service/state change on connected charger."""
        # allow id to be either cpid or cp_id
        cp_id = self.cpids.get(id, id)

        resp = False
        if cp_id in self.charge_points:
            try:
                if service_name == csvcs.service_availability.name:
                    resp = await self.charge_points[cp_id].set_availability(
                        state, connector_id=connector_id
                    )
                if service_name == csvcs.service_charge_start.name:
                    resp = await self.charge_points[cp_id].start_transaction(
                        connector_id=connector_id
                    )
                if service_name == csvcs.service_charge_stop.name:
                    resp = await self.charge_points[cp_id].stop_transaction(
                        connector_id=connector_id
                    )
                if service_name == csvcs.service_reset.name:
                    resp = await self.charge_points[cp_id].reset()
                if service_name == csvcs.service_unlock.name:
                    resp = await self.charge_points[cp_id].unlock(
                        connector_id=connector_id
                    )
            except TimeoutError as ex:
                # A charger that doesn't answer is reported to the caller instead
                # of surfacing as an unexpected exception in Home Assistant.
                raise HomeAssistantError(
                    f"the charger did not answer the {service_name} request"
                ) from ex
        return resp

    def device_info(self):
        """Return device information."""
        return {
            "identifiers": {(DOMAIN, self.id)},
        }

    @staticmethod
    def check_charger_available(
        func: Callable[..., Awaitable],
    ) -> Callable[..., Awaitable]:
        """Check charger is available before executing service with Decorator."""

        async def wrapper(self, call, *args, **kwargs):
            devid = call.data.get("devid") or ""
            # Accept either the HA charger id (cpid) or the OCPP charger id (cp_id).
            cp_id = self.cpids.get(devid, devid)
            cp = self.charge_points.get(cp_id)
            if cp is None:
                # An omitted devid still falls back to a charge point of this
                # instance, which is what legacy service calls relied on. A
                # devid that was supplied and did not match is an error: the
                # caller named a charger, so running the action against a
                # different one would be worse than failing.
                if devid or not self.charge_points:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="not_found",
                        translation_placeholders={"message": devid},
                    )
                cp_id, cp = next(iter(self.charge_points.items()))
            if cp.status == STATE_UNAVAILABLE:
                _LOGGER.warning(f"{cp_id}: charger is currently unavailable")
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="unavailable",
                    translation_placeholders={"message": cp_id},
                )
            return await func(self, call, cp, *args, **kwargs)

        return wrapper

    # Define custom service handles for charge point
    @check_charger_available
    async def handle_trigger_custom_message(self, call, cp):
        """Handle the message request with a custom message."""
        requested_message = call.data.get("requested_message")
        await cp.trigger_custom_message(requested_message)

    @check_charger_available
    async def handle_clear_profile(self, call, cp):
        """Handle the clear profile service call."""
        conn_id = call.data.get("conn_id")
        await cp.clear_profile(conn_id=conn_id)

    @check_charger_available
    async def handle_update_firmware(self, call, cp):
        """Handle the firmware update service call."""
        url = call.data.get("firmware_url")
        delay = int(call.data.get("delay_hours", 0))
        await cp.update_firmware(url, delay)

    @check_charger_available
    async def handle_get_diagnostics(self, call, cp):
        """Handle the get get diagnostics service call."""
        url = call.data.get("upload_url")
        await cp.get_diagnostics(url)

    @check_charger_available
    async def handle_data_transfer(self, call, cp):
        """Handle the data transfer service call."""
        vendor = call.data.get("vendor_id")
        message = call.data.get("message_id", "")
        data = call.data.get("data", "")
        await cp.data_transfer(vendor, message, data)

    @check_charger_available
    async def handle_start_transaction(self, call, cp, *, check_target=None):
        """Send one start request and surface failures to the caller."""
        if not isinstance(cp, ChargePointv16):
            raise HomeAssistantError("start_transaction requires OCPP 1.6")
        try:
            accepted = await cp.start_transaction(
                connector_id=call.data["conn_id"],
                id_tag=call.data.get("id_tag"),
                check_target=check_target,
                limit_amps=call.data.get("limit_amps"),
                limit_watts=call.data.get("limit_watts"),
                duration=call.data.get("duration"),
            )
        except TimeoutError as ex:
            raise HomeAssistantError(
                "The charger did not answer RemoteStartTransaction"
            ) from ex
        except HomeAssistantError:
            raise
        except Exception as ex:
            raise HomeAssistantError("RemoteStartTransaction failed") from ex
        if not accepted:
            raise HomeAssistantError("The charger rejected RemoteStartTransaction")

    @check_charger_available
    async def handle_set_session_limit(self, call, cp):
        """Set a transaction-bound session limit in amps or watts."""
        if not (int(cp.supported_features or 0) & prof.SMART):
            raise HomeAssistantError("Smart charging is not supported by this charger")
        await cp.set_session_limit(
            call.data["conn_id"],
            call.data.get("limit_amps"),
            limit_watts=call.data.get("limit_watts"),
            strict_unit=True,
        )

    @check_charger_available
    async def handle_set_charge_rate(self, call, cp):
        """Handle the charge-rate service call."""
        amps = call.data.get("limit_amps", None)
        watts = call.data.get("limit_watts", None)
        conn_id = call.data.get("conn_id", 0)
        custom_profile = call.data.get("custom_profile", None)
        if custom_profile is not None:
            profile = _parse_custom_profile(custom_profile, cp.id)
            await cp.set_charge_rate(profile=profile, conn_id=conn_id)
        elif watts is not None:
            await cp.set_charge_rate(limit_watts=watts, conn_id=conn_id)
        elif amps is not None:
            await cp.set_charge_rate(limit_amps=amps, conn_id=conn_id)

    @check_charger_available
    async def handle_configure(self, call, cp) -> ServiceResponse:
        """Handle the configure service call."""
        key = call.data.get("ocpp_key")
        value = call.data.get("value")
        result: SetVariableResult = await cp.configure(key, value)
        return {"reboot_required": result == SetVariableResult.reboot_required}

    @check_charger_available
    async def handle_get_configuration(self, call, cp) -> ServiceResponse:
        """Handle the get configuration service call."""
        key = call.data.get("ocpp_key", "")
        value = await cp.get_configuration(key)
        return {"value": value}

    @check_charger_available
    async def handle_get_composite_schedule(self, call, cp) -> ServiceResponse:
        """Handle the get composite schedule service call."""
        # Key by the resolved charger so using a different alias cannot queue
        # more reads. Check and reserve before the first await.
        if cp.id in self._schedule_reads:
            raise HomeAssistantError(
                "GetCompositeSchedule already in progress for this charger"
            )
        self._schedule_reads.add(cp.id)
        try:
            # Include time queued behind another command in the read budget.
            async with asyncio.timeout(_SCHEDULE_READ_TIMEOUT):
                return await cp.get_composite_schedule(
                    conn_id=call.data["conn_id"],
                    duration=call.data["duration"],
                    charging_rate_unit=call.data.get("charging_rate_unit"),
                )
        except TimeoutError as ex:
            raise HomeAssistantError("GetCompositeSchedule timed out") from ex
        except (OCPPError, ConnectionClosed) as ex:
            raise HomeAssistantError(f"GetCompositeSchedule failed: {ex}") from ex
        finally:
            self._schedule_reads.discard(cp.id)
