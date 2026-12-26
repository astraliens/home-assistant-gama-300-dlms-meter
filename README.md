# Home Assistant ELGAMA GAMA300 DLMS over TCPIP or serial port
Home Assistant Integration for reading data from ELGAMA GAMA300 electricity meter (GAMA100 not tested, but possibly supported too) via RS485-TCP Gateway or RS485 adapter connected directly to the machine with HA

Minimum Home Assistant version is 2026.10.0.

The integration only reads data, nothing is written to the meter.

## Features

- Get most of live values from meter
- Add energy sensors for integration with energy usage
- Tracks daily / total energy consumption
- Warnings for frequency, voltage and load, with limits you can edit
- Identify meter manufacturer and model

## Connecting meter to gateway and HA

There are two ways to connect: network (RS485->TCP gateway, described here) or [serial port](#connecting-meter-to-serial-port).

First your meter must support RS485 interface (check your meter manual or model number to ensure your meter support it, but also you can try to connect optical reader to gateway). To connect meter to HA you need any RS485->TCP gateway (I've used HI-FLYING HF5142B, coz prefer wires, but you can use any other or try to connect it with esp32 / 8266 with RS485 converter bridging it to TCP socket).
On gateway side you should configure TCP server to forward data from RS485 port, it should be tcp server without authorization, you can choose any port to listen.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=astraliens&repository=home-assistant-gama-300-dlms-meter&category=integration)

#### RS485 params:
- Baud rate: 9600
- Data bit: 8
- Stop bit: 1
- Parity: None

![HF5142B_connection](https://raw.githubusercontent.com/astraliens/home-assistant-gama-300-dlms-meter/main/images/HF5142B_connection.jpg)
![HF5142B_TCP_Server](https://raw.githubusercontent.com/astraliens/home-assistant-gama-300-dlms-meter/main/images/HF5142B_TCP_Server.jpg)

After connecting meter you need to add `home-assistant-gama-300-dlms-meter` integration using HACS to your HA. In you HA go to *Main Menu -> HACS -> Integrations*, in top right corner press 3 dots and click to "Custom Repositories". Add repository `https://github.com/astraliens/home-assistant-gama-300-dlms-meter` and category `Integration`. After this step close modal add repository window and press "Explore & Download Repositories" blue button at the bottom right corner of screen and search for `Gama 300 DLMS Meter` integration. Press on it and in right bottom corner of screen press "Download" button. 
After this you can simply add it like regular integration: choose *Network (TCP gateway)*, specify IP and port of gateway and your meter serial number (you can find it on meter itself). In several seconds integration get data from meter, create all found sensors and will update them constantly.

Pinout of meter shown on photo:

![gama_300_rs485_pinout](https://raw.githubusercontent.com/astraliens/home-assistant-gama-300-dlms-meter/main/images/gama_300_rs485_pinout.jpg)

## Connecting meter to serial port

Serial connection was not tested on real hardware, only with a simulated port.

If the meter is close to the machine with HA, a USB-RS485 adapter is enough, no gateway needed. When adding the integration choose *Serial port (RS485 adapter)* and fill in:

- Serial port: better use the permanent path like `/dev/serial/by-id/usb-...`, because `/dev/ttyUSB0` can change after reboot. In HA OS you can find it in *Settings -> System -> Hardware -> All hardware*
- Meter serial number
- Baud rate, data bits, parity, stop bits: 9600, 8, none, 1 by default. Speeds from 1800 to 19200 are supported, slower ones cannot read all values in time

HA must see the adapter:
- HA OS in a virtual machine (Proxmox and others): pass the USB device to the VM
- Docker: add `--device /dev/serial/by-id/usb-...:/dev/ttyUSB0` and use `/dev/ttyUSB0` in settings
- HA Core on Linux: the user running HA needs access to the port, usually it is the `dialout` group

For serial port set poll interval of live values to 10-30 seconds. One full read takes about 2 seconds at 9600 and about 7 seconds at 2400, so with default 3 seconds the line is busy most of the time.

Limitations:
- One port is for one meter, several meters on one adapter are not supported
- Only one program can use the port. Do not connect a second reader (gateway, other software) to the same RS485 line, they will break each other's data
- Adapters which echo sent data, or need RTS to switch direction, may not work
- For ser2net, ESPHome and other serial over network bridges use the network connection

| Message | What to check |
|---------|---------------|
| Serial port not found | Path, adapter is plugged in and passed to VM or container |
| No permission to open this serial port | Permissions of the port |
| This serial port is already used | Other integration, add-on or program which uses this port |
| Failed to connect | Meter serial number, baud rate and other line settings, A/B wires (try to swap them) |

## Changing settings later

Poll interval: *Settings -> Devices & services -> Gama 300 DLMS Meter -> Configure*. Live values are read every 3 seconds by default, you can set that from 3 seconds up to 1 hour. Diagnostic values (model, firmware and so on) are read every 10 minutes, from 1 minute up to 1 day.

Connection: *Reconfigure* on the same integration entry. Put in the new IP and port or serial port settings, you can also switch between network and serial port. The device, sensor names and history stay. Serial number belongs to the meter you added and cannot be edited here; a different meter is a separate entry.

## Frequency, voltage and load warnings

On the device page, under Configuration, there are limits. Saving one applies immediately. Nothing is written to the meter.

- Frequency min / max
- Voltage min / max with hysteresis
- Grid outage
- Max power L1 / L2 / L3 / with hysteresis
- Frequency problem, Voltage problem, Grid outage
- L1 / L2 / L3 overload, Total power overload. Power is compared by absolute value, so export over the limit counts too.

If values go out of the limits - sensors goes to "Problem" state

Frequency problem, Voltage problem and Grid outage also turn on when the meter stops answering, because usually it means the power is lost. It takes about 20 seconds. A broken cable or a switched off gateway looks the same.

## Energy consumption monitoring

You can add `Sum Li Active power+ (QI+QIV) Time integral 1 Rate 0` sensor to your energy consumption monitoring to calculate your overall spents

## DLMS Protocol

Many thanks to <a href="https://www.gurux.fi/Gurux.DLMS">Gurux</a> for Python library implementation which used in this integration to retrieve data from meter

## Donations

You can say thanks by donating for buying pizza at:

<a href="https://www.buymeacoffee.com/astraliens" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-orange.png" alt="Buy Me A Pizza" height="41" width="174"></a>
