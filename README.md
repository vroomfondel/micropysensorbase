[![mypy and pytests](https://github.com/vroomfondel/micropysensorbase/actions/workflows/mypynpytests.yml/badge.svg)](https://github.com/vroomfondel/micropysensorbase/actions/workflows/mypynpytests.yml)
![Cumulative Clones](https://img.shields.io/endpoint?logo=github&url=https://gist.githubusercontent.com/vroomfondel/c17ace0474819e400a8369e269c21dc6/raw/micropysensorbase_clone_count.json)

![Gemini_Generated_Image_micropysensorbase_ja0mtqja0mtqja0m_250x250.png](Gemini_Generated_Image_micropysensorbase_ja0mtqja0mtqja0m_250x250.png)

# Some esp32 micropython sensor projectbase

Project containing base-logic / configurable boilerplate for connecting sensors via esp32 via mqtt to nodered/whatever

## Description

Initial/Main project goal was to setup a device (or to be precise a couple of those) to be put in drainage 
systems in the field(s) to monitor the water-levels in the drainage system shafts and thus the proper functioning 
of the drainage pumps and their triggering.


### Extended description

This repository provides a reusable MicroPython-based foundation for building ESP32 sensor nodes that publish
telemetry to an MQTT broker for downstream processing in Node-RED, time-series storage (e.g., InfluxDB), and
monitoring/alerting (e.g., Uptime Kuma). The reference implementation focuses on hydrostatic water-level
monitoring for agricultural drainage shafts and pump supervision, but the architecture is intentionally modular
to support additional sensors and use-cases.

- Purpose and scope
  - Enable rapid provisioning of one or more ESP32 devices that read sensor data (current, voltage, illumination,
    custom analog values, etc.) and reliably publish messages via Wi‑Fi/MQTT.
  - Provide configuration-driven setup (Wi‑Fi, MQTT, I2C, sensor parameters) without reflashing firmware.
  - Offer an opinionated example flow for transforming and visualizing the data using Node‑RED and InfluxDB,
    as well as basic uptime/health monitoring.

- Architecture at a glance
  - Device firmware: MicroPython running on ESP32 with boot/main entry points and a small set of modules for
    connectivity, configuration, sensor I/O (e.g., INA226), and MQTT publishing.
  - Transport: MQTT (tested with Mosquitto) using topic conventions that are easy to consume from Node‑RED.
  - Backend/visualization: Example Node‑RED flows for normalization/calibration and routing to time-series
    storage and monitoring dashboards (InfluxDB, Uptime Kuma). Grafana can be added if desired.

- Hardware reference (water‑level monitoring)
  - ESP32 board with Wi‑Fi
  - INA226-based current/voltage measurement and a DC‑DC boost converter (XL6009/XL6019) to power 24 V sensors
  - Hydrostatic water level sensor (e.g., TL‑136)
  - Optional custom PCB (KiCAD files provided) and simple printed enclosure (FreeCAD/STL provided)

- Software components
  - Wi‑Fi management with retry and configurable credentials
  - MQTT client wrapper for robust publish/subscribe behavior on lossy links
  - INA226 measurement driver and helpers for shunt/expected‑amps configuration
  - Simple logging and diagnostics utilities suitable for constrained devices

- Data flow (typical)
  1) Sensor read cycle on the ESP32 collects samples (e.g., current/voltage correlated to water level)
  2) Values are formatted and published to MQTT topics
  3) Node‑RED consumes topics, applies calibration/offsets, and forwards to InfluxDB
  4) Uptime‑Kuma (or similar) monitors device and pump activity for alerting

- Configuration
  - Central JSON config governs Wi‑Fi networks, MQTT broker credentials, I2C pin mapping, and sensor specifics
    (shunt value, expected current range, etc.). Hardware is switched on with `<section>.enabled` flags, never
    by a code change.
  - Three layers, merged at boot: `micropysensorbase/esp32config.json` (checked in, placeholders, the schema of
    record) ← `esp32config.local.json` (gitignored, your secrets) ← the section inside the local config whose
    key is the device's Wi‑Fi MAC without colons. One local file can therefore configure a whole fleet.
  - For memory-constrained nodes a compact per-device config can be generated on the host, see
    [Compact per-device configs](#compact-per-device-configs).

- Reliability and operations
  - Designed to run unattended in outdoor enclosures; on boot, devices connect, read, and publish on a schedule.
  - Hardware watchdog, a daily scheduled restart and retry budgets instead of immediate resets; every reset
    reports its reason and the last program phase on the next boot (`lastreset` topic).
  - Boot modes (`normal`, `nomeasure`, `safe`, `update`) can be set remotely through a retained MQTT message;
    a node that keeps crashing shortly after boot falls back to safe mode on its own, see
    [Automatic safe mode](#automatic-safe-mode-crash-loop-failsafe).
  - Example Node‑RED flows include basic normalization and can be extended for fault detection.
  - Power draw of pumps can be correlated using separate smart plugs (e.g., Tasmota) to verify actuation events.

- Security considerations
  - Use unique MQTT credentials per device and, where possible, TLS‑enabled brokers.
  - Isolate the IoT network segment and restrict broker access to trusted clients.

- Extensibility
  - Add new sensors by implementing lightweight drivers and publishing to the existing topic structure.
  - Swap storage/visualization backends with minimal changes on the server side.



## Getting Started

### Dependencies

#### hydrostatic water-level monitoring :: hardware / environment
  * hydrostatic water level sensor TL-136
  * esp32
  * INA226
  * XL6009 DC-DC boost converter (TL-136 wants 24V which will be created by this converter 
    from the voltage/current supplied by the esp32's voltage(regulator))
  * wiring / breadboard / soldering iron
  * waterproof box (used this one in the end: https://www.amazon.de/gp/product/B0751QPFKM)

#### **(Update 2025-11-09)** KiCAD :: PCB :: hydrostatic water-level monitoring :: hardware / environment
  * KiCAD project files for PCB creation (used https://aisler.net/ for this): [kicad_ina226_xl6019_esp32_EXPORT.zip](PCB/kicad_ina226_xl6019_esp32_EXPORT.zip)
  * [<img src="media/3d_pcb_render.jpg" width="650"/>](media/3d_pcb_render.jpg)
  * [<img src="media/ina226_xl6019_esp32_pcb.png" width="650">](media/ina226_xl6019_esp32_pcb.png)
  * [<img src="media/ina226_xl6019_esp32_schematic.png" width="650">](media/ina226_xl6019_esp32_schematic.pdf)
  * Received Board:<br/>
    [<img src="media/PXL_20251117_095251478_CUT.png" width="650">](...)
  * Soldered+Assembled (broke one unused socket from the pin header):<br/>
    [<img src="media/PXL_20251118_094316034.png" width="650">](...)
    [<img src="media/PXL_20251118_094311591.png" width="650">](...)

#### **(Update 2025-11-22)** FreeCAD :: PCB :: Enclosure
  * [<img src="media/Bildschirmfoto_freecad_espbox_sideview.png" width="650">](media/esp32ina226pcbbox-sideview.pdf)
  * [esp32ina226pcbbox.FCStd](media/esp32ina226pcbbox.FCStd)
  * [esp32ina226pcbbox-BoxBase.stl](media/esp32ina226pcbbox-BoxBase.stl)
  * [esp32ina226pcbbox-BoxLid.stl](media/esp32ina226pcbbox-BoxLid.stl)

#### software / environment
  * wifi
  * installed mqtt-server (we used a local mosquitto instance for that purpose)
  * not needed, but pretty much the sense of it all: installed monitoring solution (we chose uptime-kuma)
  * installed node-red (used for some data mapping for monitoring the levels in uptime-kuma and 
    normalizing data (also used for applying "calibration"-/offset-data gathered beforehand))
  * installed influxdb (used for storing data over time and also for displaying 
    metrics (i do not really like to configure grafana - which is of course a wonderful tool))

#### Notes
* Could also be adapted to be used via esp-now -> but that would need quite hefty (but manageable) adaption 
  in regards to the mqtt-logic
* nodered-screenshot does not contains flow for monitoring the power-draw/-usage by the pumps which are connected 
  via a tasmota-enabled switchable socket (nous-A1T)


### Installing

* install a fresh version of micropython on an esp32 with wifi capabilities (currently used: 1.29.0)
* create `esp32config.local.json` next to this README (start from a copy of
  `micropysensorbase/esp32config.json`) and adapt settings therein such as:
  * wifi-networks credentials
  * mqtt-broker credentials
  * webrepl password
  * enable i2c and set pins appropriately
  * enable INA226 and set shunt and expected amps appropriately
* copy the code to the device. [package.json](package.json) lists every file that ships; the modules go to
  `/lib/micropysensorbase`, `boot.py`, `main.py` and `esp32config.local.json` to `/`:
  * via USB: `./deploy_locally.sh` (compiles with `mpy-cross`, copies with `mpremote`)
  * over the air to a running node: `./deploy_webrepl.sh --ip <addr> --all` (or single files)
  * from the device itself: `import mip; mip.install("github:vroomfondel/micropysensorbase")`
* create proper logic in node red/monitoring in uptime-kuma

#### Compact per-device configs

A fleet config with a section per device is convenient, but each node has to parse all of it at boot.
`scripts/make_device_configs.py` does the merge on the host and writes one small, complete file per device to
`device_configs/<hostname>/esp32config.local.json` (marked `"config_complete": true`). The node then loads only
that file and skips the base config. The files contain your secrets and are gitignored.

```bash
scripts/make_device_configs.py                 # every device of esp32config.local.json
scripts/make_device_configs.py --match hydro   # only hostnames containing "hydro"

# regenerate and upload to a running node over WebREPL (as .tmp, size-checked, renamed)
scripts/push_device_config.py mynode           # active at the next boot
scripts/push_device_config.py mynode --reset   # plus a restart that does not count as a crash
scripts/push_device_config.py mynode --ip 192.168.1.42
```

Re-run it after every change to the fleet config.

### Remote maintenance

* `scripts/bootcontrol.sh mynode show|safe|nomeasure|update|normal|send <word> [<arg>]` - set the boot mode of a node
  through a retained MQTT message, or send a command (`reboot`, `switchap`, `rescanwifi`) to the running node
* `scripts/wificmd.sh mynode rescan [best|<dB>]` / `switch <target>` - send `rescanwifi` or `switchap` to the
  running node and show its answer from `wififeed`
* `deploy_webrepl.sh` - compile and upload single modules or everything to a running node
* `scripts/udplog_receiver.py` - receive the optional UDP copy of the log (config section `udplog`,
  off by default)

#### Changing the wifi of a running node (`rescanwifi`, `switchap`)

A node only chooses its wifi while it is disconnected, so after a short outage of `wifi1` it can stay on
`wifi2` until the next reboot. Two commands on the `controlfeed` (`scripts/bootcontrol.sh mynode send <command> [<arg>]`)
fix that without a reboot. The mqtt worker thread executes them (without the worker, the command handler does).

* `rescanwifi` - scan once and switch only if it is better: a slot with higher priority is visible (or, with
  `wifi_select_by_rssi`, a stronger one), or the current SSID is visible at another access point that is at least
  `wifi_roam_min_gain_db` stronger than the current link. Only slots with `retries > 0` count. Otherwise nothing
  happens, so it is safe to send repeatedly.
  Optional argument: `rescanwifi <dB>` uses that minimum gain for this one call instead of
  `wifi_roam_min_gain_db`, `rescanwifi best` switches to any stronger access point (1 dB).
* `switchap <target>` - forced switch, even to a weaker or lower-priority network. `<target>` is a slot name
  (`wifi1`), an SSID of a configured slot, or a BSSID (12 hex digits, colons optional) whose SSID belongs to a
  configured slot. Not persistent: the next disconnect or reboot uses the normal rules.

Both only disconnect if the target is in the scan. If it does not connect within `wifi_switch_timeout_s`, the node
disconnects and the normal wifi loop takes over (no reset). At most one action per `wifi_action_min_interval_s`;
earlier commands are dropped. After the action (and the mqtt reconnect) the node publishes one non-retained JSON
message on `mosquitto.wififeed` (optional, default `esp32/{clientid}/wifi`):

```json
{"action": "rescan", "arg": null, "switched": true, "reason": "higher slot visible",
 "from": {"slot": "wifi2", "ssid": "fallbacknet", "rssi": -89},
 "to": {"slot": "wifi1", "ssid": "mainnet", "bssid": "aabbccddeeff", "rssi": -64},
 "candidates": [["wifi1", "mainnet", -64], ["wifi2", "fallbacknet", -88]]}
```

`scripts/wificmd.sh` sends the command and prints that answer:

[<img src="media/Bildschirmfoto_wificmd_rescan.png" width="650">](media/Bildschirmfoto_wificmd_rescan.png)

Config keys (all integers, top level of the config):

| key                          | default | meaning                                                                      |
|------------------------------|---------|------------------------------------------------------------------------------|
| `wifi_roam_min_gain_db`      | 8       | `rescanwifi`: minimum gain for a switch to another BSSID of the same SSID    |
| `wifi_switch_timeout_s`      | 20      | wait for the new connection before falling back to the normal wifi loop      |
| `wifi_action_min_interval_s` | 60      | minimum time between two actions                                             |
| `wifi_rescan_period_s`       | 0       | periodic `rescanwifi` (0 = off, 3600 recommended for outdoor nodes)          |
| `wifi_rescan_below_rssi`     | -75     | periodic rescan runs only in a fallback slot or when the link RSSI is lower  |

The periodic rescan needs the mqtt worker thread (`mqtt_thread`, default on).

#### Automatic safe mode (crash-loop failsafe)

A node that keeps crashing right after boot switches to safe mode by itself (`resetlog.py`, `bootcontrol.py`).

* A reboot counts as a **short boot** if the previous run
  * lasted less than `crashloop_min_uptime_s` (default 120 s),
  * did not end in a *benign* reset, and
  * left a record in RTC memory. Power-on and power loss clear the record, so the counter starts at 0.

  Otherwise the counter goes back to 0, so a single run longer than 120 s resets it. Benign resets never count:
  the boot-mode commands (`safe`, `nomeasure`, `normal`, `update`), updates and the end of safe mode. The daily
  scheduled restart and the `reboot` command are not benign, but they only count if they come within 120 s of
  boot.
* Once the counter reaches `crashloop_max_short_boots` (default 3), the node boots into safe mode with
  `bootcontrol/state` source `crashloop`. A retained `bootcontrol` message (`safe` or `normal`) always wins.
  `crashloop_max_short_boots: 0` turns the detection off.
* Every safe mode is limited to `failsafe_duration_s` (default 600 s). After that the node makes a benign reset
  ("failsafe over, trying normal mode"), which sets the counter back to 0, and tries normal mode again. If the
  scheduler hangs, the hardware watchdog resets the node after `safe_hard_reset_s` (default `failsafe_duration_s`
  + 600 s).
* Resets from a retry budget (e.g. `mqtt failing for 325s ...`) only happen after several minutes of uptime,
  so they can never trigger safe mode.
* Every reset reports its reason, `benign` flag, `short_boots` counter and last program phase on the next boot
  (retained `lastreset` topic).

### Executing program

* since the code is placed in boot.py and main.py just booting/resetting the esp32 should make this work


## Authors

Contributors names and contact info

* This repo's owner
* Other people mentioned/credited in the files

## Version History

* -0.42
    * there will be no proper versioning
    * earlier versions used INA219, but INA226 seems to be 
      more accurate and can additionally/also monitor voltage on the high side whilst 
      monitoring current on the low side.
  

## License

This project is licensed under the LGPL where applicable/possible License - see the [LICENSE.md](LICENSE.md) file for details.
Some files/part of files could be governed by different/other licenses and/or licensors, 
such as (e.g., but not limited to) [MIT](LICENSEMIT.md) | [GPL](LICENSEGPL.md) | [LGPL](LICENSELGPL.md); so please also 
regard/pay attention to comments in regards to that throughout the codebase / files / part of files.

## Acknowledgments

Inspiration, code snippets, etc.
* please see comments in files for that


## some pictures of it
* [<img src="media/53604859770_0842156e31_o_noexif.jpg" width="650"/>](media/53604859770_0842156e31_o_noexif.jpg)
* [<img src="media/Bildschirmfoto_influxdb.png" width="650"/>](media/Bildschirmfoto_influxdb.png)
* [<img src="media/Bildschirmfoto_mqtt_explorer.png" width="650"/>](media/Bildschirmfoto_mqtt_explorer.png)
* [<img src="media/Bildschirmfoto_nodered.png" width="650"/>](media/Bildschirmfoto_nodered.png)
* [<img src="media/Bildschirmfoto_uptimekuma.png" width="650"/>](media/Bildschirmfoto_uptimekuma.png)


#### btw. removing (relevant) exif-data from jpg-files should be quite easy
* ```for i in *jpg ; do exif -o ${i%.jpg}_noexif.jpg --remove $i ; done```


## TODO
* could make it pull needed files from this repo based on actual enable config-options
* exception-handling // stacktrace-printing has a lot of duplicated code throughout the codebase
* use more subflows in nodered and not just copy-paste custom-nodes :slightly_frowning_face:
* provide (fritzing?!) wiring diagram maybe ?!
* freeze the modules into the firmware (or use romfs) to get the bytecode out of the heap


## "Bonus content"
### tasmota-rules used on the switchable socket
* ```{"Rule1":{"State":"ON","Once":"OFF","StopOnError":"OFF","Length":258,"Free":253,"Rules":"ON Time#Minute|5 DO BackLog WebQuery http://somehost.in.the.internet.de/ GET ENDON ON WebQuery#Data=Done DO Publish stat/tasmota_112233/CONNECTIVITY OK ENDON ON WebQuery#Data$!Done DO BackLog AP 0 ; Delay 400; Publish stat/tasmota_112233/CONNECTIVITY FAILED ENDON"}}```
* ```{"Rule2":{"State":"ON","Once":"OFF","StopOnError":"OFF","Length":313,"Free":198,"Rules":"ON Power1#state=1 DO var1 ON ENDON ON Power1#state=0 DO var1 OFF ENDON ON system#boot do Backlog Power1 ON; var1 ON; Publish2 tele/tasmota_112233/POWER_STATE %var1% ENDON ON Time#Minute|1 DO Publish2 tele/tasmota_112233/POWER_STATE %var1% ENDON on Energy#Power>0 do Publish tele/tasmota_112233/POWER %value% endon"}}```
* ```{"Rule3":{"State":"ON","Once":"ON","StopOnError":"OFF","Length":216,"Free":295,"Rules":"on Energy#Power>=10 do Publish tele/tasmota_112233/POWERTRIGGER 1 endon on Energy#Power<10 do Publish tele/tasmota_112233/POWERTRIGGER 0 endon on Energy#Power<=0.001 do Publish tele/tasmota_112233/POWER %value% endon"}}```
