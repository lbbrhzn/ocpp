User guide
==========

## Installing the OCPP Integration

Follow the [installation guide](installation.md) to install OCPP and connect your charger.
The sections below explain the configuration options in more detail.

## Configuring the Central System

![Central System Configuration](https://user-images.githubusercontent.com/8673442/129494762-08052152-f057-4563-93b5-5aae810dfbfc.png)

The `Central system identity` shown above with a default of `central` can be anything you like up to a **maximum** of **20 characters**.  Whatever is entered in that field will be used as a device identifier in Home Assistant (HA), so it's probably best to avoid spaces and punctuation symbols, but otherwise, enter anything you like.

The `Charge point identity` shown above with a default of `charger` is a little different.  Whatever you enter in that field will determine the prefix of all Charger entities added to Home Assistant (HA).  My recommendation is that it's best left at the default of charger.  If you put anything else in that field, it will be used as the prefix for all Charger entities added to HA during installation, however, new entities subsequently added in later version releases sometimes revert to the default prefix, regardless of what was entered during installation.  So you end up with a mixture of different prefixes which can be avoided simply by leaving `Charge point identity` set to the default of `charger`.

![OCPP Measurands](https://user-images.githubusercontent.com/8673442/129494804-cdff0dfb-a421-490c-af1e-e939f01455b4.png)

Measurands (according to OCPP terminology) are actually metrics provided by the charger.  Each charger supports a subset of the available metrics and for each one supported, a sensor entity is available in HA.  Some of these sensor entities will give erroneous readings whilst others give no readings at all.  Sensor entities not supported by the charger will show as `Unknown` if you try to create a sensor entity for them.  Below is a table of the metrics I've found useful for the Wallbox Pulsar Plus.  Tables for other chargers will follow as contributions come in from owners of each supported charger.

OCPP integration can automatically detect supported measurands. However, some chargers have faulty firmware that causes the detection mechanism to fail. For such chargers, it is possible to disable automatic measurand detection and manually set the measurands to those supported by the charger. When set manually, selected measurands are not checked for compatibility with the charger and are requested from it. See below for OCPP compliance notes and charger-specific instructions in [supported devices](supported-devices).

For chargers with multiple connectors (outlets), the OCPP integration will create one device per connector, named `charger Connector 1`, `charger Connector 2` etc. All measurands and other entities (buttons, numbers, switches, diagnostics sensors) that are connector-specific per the OCPP standard will be found on these devices. Maximum Current is station-wide: every charger has one slider on the charger device, with default entity id `number.<cpid>_maximum_current`, regardless of its connector count. Session Current Limit is per connector: one on the charger device for a single-connector charger, one on each connector device otherwise. See the Maximum Current upgrade notes in the [charge automation guide](Charge_automation) for changes to existing entities and charger compatibility.

On OCPP 1.6 chargers, Home Assistant detects how each connector reports energy independently. If one connector reports energy delivered during the session, a second connector can still report a cumulative meter reading. Home Assistant subtracts the starting reading on that second connector to calculate session energy.

On a single-connector OCPP 1.6 charger, a queued `StopTransaction` arriving first after a Home Assistant restart closes the saved session. Without a usable starting reading, the session closes without calculating session energy. If Home Assistant already shows a newer transaction, the queued stop is ignored.
During an active OCPP 1.6 transaction, Home Assistant ignores an older periodic import total if it does not advance the reading for that connector and meter location. This applies when the timestamp includes a time zone and the group contains a single, unphased import register. Empty, malformed, negative and non-finite periodic totals in such a group are ignored. An explicit zero remains valid. Other measurements in the group are still processed. After a first reading with a usable timestamp, a total can also rise while the charger's clock moves back or has no usable time. Lower totals are ignored until a later reading reaches the highest total. A boot notification clears the ordering history, unless Home Assistant asked for it: an accepted request covers one notification, on the same connection and within the response timeout. If a reading arrives before the charger has answered the request, the order starts over from that reading.

## Removing a charge point

If you decommission a charger — or it was added by mistake — you can remove its device from Home Assistant: **Settings → Devices**, select the charger's device, open the menu (⋮) and choose **Delete**.

Deleting the device removes that charge point from the integration's configuration together with all of its entities, and the integration reloads automatically. The central system itself, any other configured charge points and the websocket server are not affected; the central system device is protected and cannot be deleted this way.

If a charger with the same OCPP charge point id connects again later — including one that is still powered on and reconnects after the reload — it is not re-added silently: the integration starts its normal discovery flow and asks you to configure it again.

## Understanding status

Your charger exposes a connector status sensor:
* Single-connector: `sensor.<charger_id>_status_connector`
* Multi-connector: `sensor.<charger_id>_connector_<connector_number>_status_connector`

For OCPP 1.6, the sensor can show these values:

* **Available** – No EV is connected; the connector is free.
* **Preparing** – EV is connected and/or authenticated but charging hasn’t started yet (handshake, cable lock, internal checks).
* **Charging** – Energy is being delivered.
* **SuspendedEV** – The EV has paused energy transfer (e.g., target SoC reached, schedule, thermal limit).
* **SuspendedEVSE** – The charger has paused energy transfer (e.g., power limit, smart charging profile, grid signal).
* **Finishing** – Charging has stopped, but the session isn’t fully closed yet (typically waiting for the cable to be unplugged).
* **Reserved** – The connector is reserved (via ReserveNow); only the intended user/ID may start. This is not supported by the OCPP integration yet.
* **Unavailable** – Intentionally set out of service (e.g., ChangeAvailability(Inoperative)) or temporarily not usable. (Entities remain available in Home Assistant.)
* **Faulted** – A fault prevents charging (e.g., ground fault, over-temp, lock error). Check the sensor errorCode for details. (Entities remain available in Home Assistant.)

Note
In OCPP 1.6, `connectorId = 0` (station level) only uses Available, Unavailable, or Faulted.<br>
OCPP 2.0.1 simplifies connector status to Available / Occupied / Reserved / Unavailable / Faulted and reports charging progress in TransactionEvent instead. The integration normalises both protocols onto the OCPP 1.6 vocabulary listed above, so the status sensor reads the same whichever version a charger negotiates: `Occupied` is reported as **Preparing**, and **Charging** / **SuspendedEV** / **SuspendedEVSE** come from the transaction's charging state. Automations can use the same conditions on either protocol.

If your integration shows extra attributes on the connector status sensor like availability_change or availability_pending, they indicate that a status change (e.g., after ChangeAvailability) has been accepted or scheduled and will take effect once current conditions allow (e.g., after an active session ends).

## Changing availability

By default, the integration requests that the charger become available during connection setup. For an automation that manages availability, turn off **Enable availability automatically after connection** in that charger's settings. The integration then skips the connection-time request. Manual Availability controls continue to work. A charger can still change its own availability independently.

* **Availability (charger-level) switch**<br>
  Sets the entire charger to `Unavailable` (station-level). All idle connectors switch to `Unavailable` immediately. Any connector with an ongoing session is marked as scheduled and will switch to `Unavailable` after the session ends.

* **Availability (per-connector) switches**<br>
  Set a specific connector to `Unavailable`. If that connector currently has an ongoing session, the change is scheduled and will take effect once the session ends.

* **Charge Control switch**<br>
  Turning off requests a remote stop. The connector typically transitions to `Finishing` and then back to its normal idle state once the cable is unplugged. On OCPP 1.6 chargers, turning the switch off again during `Finishing` sends no further stop request for that transaction. You can stop a new transaction even if the previous status is still displayed. Turning the switch on again resets the session metrics; the charger returns to its previous state (this does not force a new session to start).



## Authorization list

Tags can be accepted or rejected from `configuration.yaml`. `default_authorization_status` is the answer for tags that are not in the list (`Accepted` if not set). `authorization_list` is a mapping: each key is a name of your choice for the entry, and each entry has an `id_tag`, an optional `name` and an optional `authorization_status` (the default status if not set).

```yaml
ocpp:
  default_authorization_status: Invalid
  authorization_list:
    guest_room:
      id_tag: "46aa1ad9"
      name: Guest Room
      authorization_status: Accepted
    old_card:
      id_tag: "12345678"
      authorization_status: Blocked
```

Before configuration validation was added in 0.12.0, `authorization_list` was read as a list of entries:

```yaml
ocpp:
  authorization_list:
    - id_tag: "46aa1ad9"
      name: Guest Room
      authorization_status: Accepted
```

The configuration schema now only accepts the mapping, so convert such a list by giving each entry a key, as above.

## Remote ID tag

Starts from Home Assistant, for example with the Charge Control switch or a dashboard, send an ID tag to the charger. By default the integration generates a random tag for each charger. Set `remote_id_tag` to use the same fixed tag instead. This is useful when a charger, a proxy or a billing service expects a known tag.

```yaml
ocpp:
  remote_id_tag: "MYHOMEASSISTANT"
```

* The tag applies to all chargers and, by default, to every start from Home Assistant. A restart of Home Assistant is needed after a change.
* Put the tag in quotes and use at most 20 characters (spaces around the tag are removed first). An empty, non-text or longer value is ignored with a warning in the log, and a random tag is used.
* With OCPP 1.6, `id_tag` in the `ocpp.start_transaction` action overrides this tag for one start.
* The tag is accepted when the charger presents it, unless `authorization_list` has an entry for the same tag. Use a tag that is not a real card, or give the card the status you want in the list.

## Authorization events

Every authorization decision fires an `ocpp_authorization` event, so automations can react to accepted and rejected tags, for example to notify you when an unknown card is presented. With OCPP 1.6 this includes tags the charger accepts from its own list, which skip Authorize and only arrive with StartTransaction.

The event data contains:

* `charge_point_id`: the id the charger connects with
* `connector_id`: the connector for an OCPP 1.6 StartTransaction, otherwise `null`, since Authorize carries no connector
* `id_tag`: the presented tag
* `authorization_status`: the answer sent to the charger, for example `Accepted`, `Blocked` or `Invalid`. OCPP 2.0.1 token types other than ISO14443, ISO15693 and Central are answered `Unknown`.

```yaml
triggers:
  - trigger: event
    event_type: ocpp_authorization
    event_data:
      authorization_status: Invalid
actions:
  - action: notify.notify
    data:
      message: "Rejected tag {{ trigger.event.data.id_tag }} at {{ trigger.event.data.charge_point_id }}"
```

## Useful Entities for Wallbox Pulsar Plus

### Metrics

* `Energy Active Import Register` or `Energy Session` (they give the same readings)
* `Power Active Import` (instantaneous charging power)
* `Current Offered` (maximum charging current available)
* `Voltage` (single phase models only, doesn't work on 3-phase)
* `Frequency` (single phase models only, doesn't work on 3-phase)
* `Time Session` (elapsed time from start of charging session)

### Diagnostics

* `Status Connector` (shows the current state of available/preparing/charging/finishing/suspended etc)
* `Stop Reason` (reason the charging session was stopped)

### Controls

* `Charge Control`
* `Availability` (must be set to ON before EV is plugged in)
* `Maximum Current` (sets the station-wide maximum charging current available)
* `Session Current Limit` (per connector; limits only the running transaction, available while the connector displays a transaction)
* `Reset`

## Useful Entities for ABB Terra AC

### Metrics

* `Current.Import` (instantaneous current flow to EV)
* `Energy.Active.Import.Register` (active energy imported from the grid)
* `Power.Active.Import` (instantaneous active power imported by EV)
* `Voltage` (instantaneous AC RMS supply voltage)


## Useful Entities for EVBox Elvi

### Metrics

* `Current Offered` (maximum charging current available)
* `Time Session` (elapsed time from start of charging session)
* `Temperature` (internal charger temperature)

### Diagnostics

* `Status Connector` (shows the current state of available/preparing/charging/finishing/suspended etc)
* `Stop Reason` (reason the charging session was stopped)

### Controls

* `Charge Control`
* `Availability` (OFF when something causes a problem or during a reboot etc)
* `Maximum Current` (sets the station-wide maximum charging current available)
* `Session Current Limit` (per connector; limits only the running transaction, available while the connector displays a transaction)
* `Reset`

## Useful Entities and Workarounds for United Chargers Grizzl-E

Comments below relate to Grizzl-E firmware version 5.633, tested Oct-Nov 2022.

### Metrics
The Grizzl-E updates these metrics every 30s during charging sessions:
* `Current Import` (current flowing into EV)
* `Power Active Import` (power flowing into EV)
* `Energy Active Import Register` (cumulative energy supplied to EV during charging session. Resets to zero at start of each session)
* `Time Session` (elapsed time from start of charging session)

### Diagnostics

* `Status Connector` (current charger state: available/preparing/charging/finishing/suspended etc)
* `Stop Reason` (reason the charging session was stopped)
* `Latency Pong` (elapsed time for charger's response to internet ping. Good for diagnosing connectivity issues. Usually less than 1000ms)
* `Version Firmware` (charger firmware version and build)

### Controls

* `Charge Control` (User switches to ON to start charging session, once charger is in Preparing state. Can be automated in HA - see this [comment in Issue #442](https://github.com/lbbrhzn/ocpp/issues/442#issuecomment-1295865797) for details)
* `Availability` (ON when charger is idle. OFF during active charging session, or when something causes a problem)
* `Maximum Current` (sets the station-wide maximum charging current available. Reverts to value set by charger's internal DIP switch following reboots; tweak slider to reload)
* `Session Current Limit` (per connector; limits only the running transaction, available while the connector displays a transaction)

## Useful Entities for Vestel EVC-04 Wallboxes

### Metrics

* `Energy Active Import Register` (cumulative energy supplied to EV during charging session. Resets to zero at start of each session)
* `Energy Active Import Interval` (in case you need the energy spent in total for the current charging session)
* `Power Active Import` (instantaneous charging power)
* `Current Import`
* `Time Session` (elapsed time from start of charging session)

### Diagnostics

* `Status Connector` (shows the current state of available/preparing/charging/finishing/suspended etc)
* `Stop Reason` (reason the charging session was stopped)

### Controls

* `Charge Control`
* `Availability` (must be set to ON before EV is plugged in)
* `Maximum Current` (sets the station-wide maximum charging current available)
* `Session Current Limit` (per connector; limits only the running transaction, available while the connector displays a transaction)
* `Reset`

## Useful Entities for Rolec EVO

### Metrics

* `Current Import`
* `Current Offered` (may be limited by the settings on the charger itself, check the EVO app)
* `Energy Session` (charge for present/last session - kWh)
* `Power Active Import` (active charging power - kW)
* `Temperature` (internal temperature - degrees C)
* `Time Session` (duration of active/last charging session)
* `Voltage` (seems to report a little higher than expected)

There are several other metrics too, I'm not sure what they mean, and also `Export` variants of some of the `Import` entities, but they seem to always be zero for me.

### Diagnostics

* `Status Connector` (Available, Preparing, Charging, etc)

There are many other diagnostic entities about the features, ids, model, firmware etc, not sure if they'd be much practical use.

### Controls

* `Availability` (turning off switches the halo from flashing blue to constant red)
* `Charge Control`
* `Maximum Current` (if `Current Offered` doesn't reach this when charging, raise the current to the max in the EVO app itself, connect via Bluetooth)
* `Session Current Limit` (per connector; limits only the running transaction, available while the connector displays a transaction)
* `Reset` (reboot the charger)
* `Unlock` (I think this will unlock the charging cable, if permanent lock is enabled from the app)

## OCPP Compatibility Issues

### ABB Terra AC

ABB Terra AC firmware 1.8.21 and earlier versions fail to respond correctly when OCPP measurands are automatically detected by the OCPP integration. As of this writing, ABB has been notified, but no corresponding firmware fix is available. As a result, users must configure measurands manually. See the suggested ABB Terra AC configuration in [supported devices](supported-devices.md).

### Grizzl-E

Grizzl-E firmware 5.x has a few OCPP-compliance defects, including responding to certain OCPP server messages with invalid JSON. Firmware 3.x.x on chargers such as the Mini Connect and Ultimate does not seem to have these issues. Symptoms of this problem include repeated reboots of the charger. By editing the OCPP server source code, one can avoid these problematic messages and obtain useful charger behaviour. ChargeLabs (the company working on the Grizzl-E firmware) expects to release version 6 of the firmware in early 2023, which may fix these problems.

The workaround consists of:
- checking the *Skip OCPP schema validation* checkbox during OCPP server configuration
- commenting-out several lines in `/config/custom_components/ocpp/api.py` and adding a few default values to the OCPP server source code. Details are in this [comment in Issue #442](https://github.com/lbbrhzn/ocpp/issues/442#issuecomment-1237651231)
