Installation
============

## Home Assistant 2026.11 and later

1. As an administrator, open **Settings → Marketplace**.
2. If this is your first visit, review and accept the [Marketplace warning](https://www.home-assistant.io/integrations/marketplace/) to enable installation.
3. Search for **OCPP** and select **Open Charge Point Protocol (OCPP)**.
4. Select **Install**, review the version and select **Install** again.
5. When setup opens, configure the Central System as described below. If Home Assistant requests a restart, restart it first.

If setup doesn't open or you closed it, go to **Settings → Devices & services → Add integration** and search for **OCPP**.

## Home Assistant 2026.9 and 2026.10

1. Set up [HACS](https://hacs.xyz/) if you haven't already.
2. Open HACS, search for **OCPP** and download **Open Charge Point Protocol (OCPP)**.
3. Restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration** and search for **OCPP**.

## Configure the Central System
### Host address and port
- The default host address '0.0.0.0' will listen to all interfaces on your home assistant server.
- The default port number is 9000 but can be changed for your needs.
<img width="580" src="https://user-images.githubusercontent.com/25015949/229121761-6a0f4a71-9282-4c44-a06d-cecdc2f832da.png">


### Secure Connection
If you are using [Let’s Encrypt](https://github.com/home-assistant/addons/tree/master/letsencrypt), [Duck DNS](https://www.home-assistant.io/integrations/duckdns/) or other add-on that enables secure HTTPS for your Home Assistant instance, you can get a secure WSS connection for OCPP.
To use a secure connection:
- Enable the option _Secure connection_
- Provide the pathways to your HA's SSL certificate and key files. These are typically located in the /config or /ssl folder, and typically named fullchain.pem and privkey.pem respectively.
- If you provide incorrect pathways, the integration will fail to setup with no clear indication of why.

If you do not use HTTPS for your Home Assistant instance:
- Disable the option _Secure connection_
- _Path to SSL certificate/key_ will be ignored.
<img width="576" src="https://user-images.githubusercontent.com/25015949/229125441-210554ee-8edf-4c3f-bb27-02c4634f2c6b.png">


### Charger authentication
The integration accepts any device that connects with a charger's id. A device that connects with the id of a charger that is already connected takes over that charger's session: Home Assistant's commands go to that device, and its meter values become the charger's sensors.

To prevent that, set an _Authorization key_ for the charger, and set the same password on the charger (in the charger's settings it may be called the authorization key, the Basic authentication password, or the password for OCPP security profile 1 or 2). The charger then has to connect with HTTP Basic authentication, with its charge point id as the username and the key as the password, and the integration refuses connections without them. Use it together with _Secure connection_ (security profile 2), because without TLS the password is sent unencrypted.
- The key is set per charger, when you add the charger or in its options. Leave it empty to accept the charger without authentication, as before.
- Chargers that are not set up yet can still connect, so that they can be discovered.
- Refused connections are logged as warnings.
- If the port can be reached from the internet, set a key for every charger.

### Measurands
- Most chargers only support a subset of all possible measurands. This depends most on the Feature profiles that are supported by the charger.
- On an OCPP 1.6 charger with _Automatic detection of OCPP Measurands_ on, the integration reads the measurands the charger is set to sample while setting the charger up, the first time it connects after the integration loads. It doesn't change what the charger samples, so a list set on the charger, or with the `ocpp.configure` action, is left alone.
- Detection only adds to the charger's measurands. When it finds one that isn't stored, either in the list the charger samples or in the values the charger sends, the integration stores it, logs a warning, and with _Enable Home Assistant notifications_ on, shows a notification. Sensors are created when the integration loads, so reload it to add sensors for the new ones. It never removes a measurand, since values can also arrive in clock-aligned data, and if it can't read the list, or recognises nothing in it, the stored measurands stay as they are.
- Many 1.6 chargers sample only `Energy.Active.Import.Register` out of the box, even when they support more. If that's all automatic detection finds, the integration logs a warning, and with notifications on, shows a notification.
- To choose the measurands, or to have fewer sensors, turn off automatic detection and select them. The selection decides which sensors there are, and on 1.6 the integration also sets it on the charger when it connects. If the charger sends a measurand that isn't selected, the integration logs a warning.
- OCPP 2.0.1 chargers work differently: the integration takes the measurands from what the charger reports about itself, rather than reading a list. With automatic detection on, it adds new ones the same way, and with it off, the selection decides the sensors. Some 2.0.1 measurands, like `Energy.Active.Net`, can't be selected, and if the charger sends one that has no sensor, the integration logs a warning.

## Add the entities to your Dashboard
- On the OCPP integration, click on devices to navigate to your Charge Point device.

![image](https://user-images.githubusercontent.com/8673442/129495402-526a1863-9e9f-4a83-85de-d8add63a64ba.png)

- At the bottom of the Entities panel, click on 'Add to Lovelace' to add the entities to your dashboard.

![image](https://user-images.githubusercontent.com/8673442/129495159-611f4f86-aa90-4320-a69c-ce0870f6ee8c.png)

- An entity will have the value 'Unavailable' until the charger successfully connects.
- An entity will have the value 'Unknown' until its value has been read from the charger.

## Configure your Charger

- Configure your charger to use the OCPP websocket of your Central System (e.g. ws://homeassistant.local:9000). This is charger specific, so consult your manual.
- Some chargers require the protocol section 'ws://' to be removed, or require the url to end with a '/'.
- If you have configured _Secure connection_ in previous step, you should use 'wss://'
- Some chargers require the url to be specified as an IP address, i.e. '192.168.178.1:9000'
- You may need to reboot your charger before the changes become effective.
- If your charger has multiple connectors, wait until the charger device has populated its data (e.g., the Connectors sensor). Then reload the integration. A separate device will be created for each connector, and you’ll find all connector-specific entities there.

![image](https://user-images.githubusercontent.com/8673442/129495720-2ed9f0d6-b736-409a-8e14-fbd447dea078.png)

## Start Charging
- Use the charge control switch to start the charging process.

![image](https://user-images.githubusercontent.com/8673442/129495891-91f40bf9-f48e-4ced-b303-bf0fb77898f3.png)
