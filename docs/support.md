# Support

- [General](#general)
- [FAQ](#faq)
  - [Too many notifications in Home Assistant](#too-many-notifications-in-home-assistant)
  - [Unstable behavior when setting the charger maximum current](#unstable-behavior-when-setting-the-charger-maximum-current)

## General

If you need help, check out our [forum](https://github.com/lbbrhzn/ocpp/discussions) or submit an [issue](https://github.com/lbbrhzn/ocpp/issues).

## FAQ

### Too many notifications in Home Assistant

The OCPP integration can send notifications about charger events, including when a charger reboots due to a bad network connection.

If you do not want notifications from a charger, turn off Home Assistant notifications when configuring that charger.

If you prefer to keep notifications enabled but automatically dismiss them (for example, to silence only nightly reboots), they can also be managed with automations in Home Assistant. (see https://github.com/lbbrhzn/ocpp/discussions/938)

Example:

```
trigger:
  - platform: persistent_notification
    update_type:
      - added
    notification_id: ""
condition:
  - condition: template
    value_template: "{{ trigger.notification.title | lower == \"ocpp integration\" }}"
action:
  - delay:
      hours: 0
      minutes: 10
      seconds: 0
      milliseconds: 0
  - service: persistent_notification.dismiss
    data:
      notification_id: "{{ trigger.notification.notification_id }}"
mode: parallel
max: 10
```

### Unstable behavior when setting the charger maximum current

If your charger behaves unexpectedly when you change **Maximum Current** or use `ocpp.set_charge_rate`, clearing stored charging profiles may help.

**Before you run the example below**, make sure you can restore any limits you need. The profiles it clears depend on the OCPP version:

- **OCPP 1.6** clears all charging profiles on the charger, including custom profiles.
- **OCPP 2.0.1** clears all station-wide maximum profiles (`ChargingStationMaxProfile`), including custom profiles of that type. Transaction and default profiles stay in place.

Run the following action (from Developer Tools):

```
    - action: ocpp.clear_profile
      data:
        devid: charger
```

Where <mark>charger</mark> refers to your selected charger device identity.
