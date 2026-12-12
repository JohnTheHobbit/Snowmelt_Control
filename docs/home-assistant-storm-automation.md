# Storm automation: what Home Assistant needs to do

**Audience:** whoever builds this in the Home Assistant project, a person or an AI assistant.

The goal is to turn the driveway snowmelt on ahead of forecast snow and off again afterwards. The automation belongs in the Home Assistant project. The snowmelt controller (a Raspberry Pi) only provides the entities below and knows nothing about weather.

This document covers the interface and the required behavior. How to build it (automation, blueprint, helpers) is up to the Home Assistant project.

**Requires:** snowmelt controller version 2.3.0 or later.

## How the controller behaves

- When snowmelt is **on**, the controller runs the pumps and valve itself, based on glycol temperature. Home Assistant only turns the system on and off. It should not control pumps or the valve for this feature.
- The on/off setting and the shutdown timer survive a controller restart.
- The controller publishes changes about every 5 seconds, so allow 10 seconds before checking a result.
- The **Agent Control** lock on the touchscreen does not block Home Assistant.

## Entities to use

All of them are on the MQTT device **Snowmelt Control System** and are created by MQTT discovery. Entity IDs depend on the Home Assistant installation, so look them up on the device page rather than guessing. The names and unique IDs below are fixed.

| Name | Type | Unique ID | Use |
|---|---|---|---|
| Snowmelt System | switch | `snowmelt_snowmelt_enabled` | Turn snowmelt on and off |
| Shutdown Timer | number | `snowmelt_shutdown_timer` | Run limit in whole minutes, 1 to 1440. `0` cancels. Shows the minutes that were set, not the time left |
| Shutdown Timer End | sensor (timestamp) | `snowmelt_shutdown_timer_end` | When the timer will turn snowmelt off. Unknown when no timer is running |
| Snowmelt State | sensor | `snowmelt_snowmelt_state` | `idle`, `heating`, `bypass` or `error` (see below) |
| Health | sensor | `snowmelt_health` | `ok`, `degraded` or `fault`. Attributes: `reasons` (readable text) and `codes` |
| Problem | binary sensor | `snowmelt_problem` | On whenever Health is not `ok` |
| Glycol Return Temperature | sensor (°F) | `snowmelt_glycol_return` | The temperature the controller regulates. Useful in notifications |
| Glycol Supply Temperature | sensor (°F) | `snowmelt_glycol_supply` | Useful in notifications |

**Snowmelt states**

| State | Meaning |
|---|---|
| `idle` | Snowmelt is turned off |
| `heating` | On, and adding heat to the glycol |
| `bypass` | On and warm enough: glycol circulates without added heat. Normal during a storm |
| `error` | On, but the glycol return sensor has failed. No heat is added until it recovers |

All entities become unavailable when the controller is offline.

### MQTT topics

Prefer the entities. These are for reference and troubleshooting, using the default base topic `snowmelt`.

| Purpose | State topic | Command topic | Command payload |
|---|---|---|---|
| Snowmelt on/off | `snowmelt/system/snowmelt` | `snowmelt/system/snowmelt/set` | `ON` / `OFF` |
| Shutdown timer | `snowmelt/timer/shutdown` | `snowmelt/timer/shutdown/set` | `0` to `1440` |
| Timer end time | `snowmelt/timer/shutdown/end` | none | |
| Health | `snowmelt/health` | none | |
| Health details (JSON) | `snowmelt/health/attributes` | none | |
| Problem | `snowmelt/problem` | none | |
| Controller online/offline | `snowmelt/status` | none | |

**Never publish commands with the retain flag.** A retained command is replayed each time the controller reconnects, and would override what someone chose at the touchscreen.

## Required behavior

Starting values; make them easy to change.

| Setting | Value |
|---|---|
| Look-ahead: turn on when snow is forecast within | 4 hours |
| Temperature at or below | 34 °F |
| Turn off after no snow, now or in the forecast, for | 3 hours |
| Shutdown timer (run limit) | 240 minutes |
| Renew the shutdown timer every | 60 minutes |

### Turn on
1. When snow is falling or forecast within the look-ahead, and the temperature condition is met, check whether snowmelt is already on.
2. **If it is off:** turn it on, **then** set the shutdown timer. Remember that the automation turned it on, and send a notification.
3. **If it is already on:** a person turned it on. Leave it and its timer alone, and do not take ownership.

### During the storm
4. While the automation owns the run, keep renewing the shutdown timer. This is the safety net: if Home Assistant stops working mid-storm, the controller still turns snowmelt off when the timer runs out. Setting the same number again restarts the countdown.

### Turn off
5. When there has been no snow now or in the forecast for the set time, and the automation owns the run, turn snowmelt off, **set the shutdown timer to 0**, and give up ownership. A timer left running would cut short the next time someone turns snowmelt on by hand.
6. Never turn off a run the automation does not own.

### A person always wins
7. If someone turns snowmelt off during a storm, leave it off until that storm has passed, then start fresh for the next one.
8. The timer running out also turns the switch off, so tell the two apart. Wait 10 seconds after the switch turns off, then look at Shutdown Timer:
   - **Above 0:** a person turned it off. Set the timer to 0, so it cannot cut short a later run, and follow rule 7.
   - **0:** the timer ran out, normally because Home Assistant was down and could not renew it. If it is still snowing, turning on again is fine.

### Reliability
9. Ownership, the "leave it off for this storm" flag and the time snow was last seen must survive a Home Assistant restart. Re-check everything at startup.
10. If the weather forecast is unavailable, change nothing and let the shutdown timer do its job. Do not read missing data as "no snow".
11. If the controller is unavailable, retry when it returns, and notify if it is still unavailable when snow is close.

## Phone alerts

- **Urgent:** Health becomes `fault`. Heating has stopped or the controller needs attention.
- **Worth knowing:** Problem is on for 10 minutes or more. This includes `degraded`.
- **Offline:** Health is unavailable for 10 minutes or more, especially when snow is forecast.

Put the `reasons` attribute in the message; it is already plain text. Codes that matter most during a storm:

| Code | Meaning |
|---|---|
| `snowmelt_error` | Glycol return sensor failed, so no heat is being added |
| `snowmelt_not_warming` | Heating for 2 hours and the glycol return has not risen. It may be a failed pump or water heater, or just a very cold slab |
| `sensor_invalid` | A temperature sensor has stopped reading |
| `manual_override` | A pump or valve is set to On or Off by hand. Returns to Auto after 4 hours |

## Decisions for the Home Assistant project

- [ ] Which weather source? It must provide an **hourly** forecast with snow conditions and temperature.
- [ ] Which conditions count as snow? Suggested: `snowy` and `snowy-rainy`. Decide separately about freezing rain.
- [ ] Is a minimum snow amount or probability needed? False alarms cost water heater fuel.
- [ ] Who gets notified, and how?
- [ ] Is the 4-hour look-ahead long enough for this slab? Check Glycol Return Temperature during the first storm.

## Test checklist

- [ ] **Controls:** turn Snowmelt System on and set Shutdown Timer to 5 by hand. The touchscreen shows the countdown, and the switch turns off after about 5 minutes.
- [ ] **Notification-only trial:** run the automation through at least one forecast with the switch actions replaced by notifications. Compare its timing with the real weather.
- [ ] **Full run** with simulated snow: turns on, sets the timer, renews it, turns off, and leaves the timer at 0.
- [ ] **Already on:** turn snowmelt on by hand first. The automation never turns it off.
- [ ] **Person wins:** turn snowmelt off mid-storm. It stays off until the storm ends.
- [ ] **Home Assistant restart mid-storm:** it picks up where it left off.
- [ ] **Forecast unavailable:** nothing changes.
