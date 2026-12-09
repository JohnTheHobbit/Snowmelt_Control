---
name: snowmelt-control
description: Inspect, diagnose and (role permitting) operate the home snowmelt and domestic hot water (DHW) controller through the snowmelt-control MCP tools. Use for questions about driveway snowmelt, glycol loop, heat exchanger, hot water recirculation temperatures, pump/valve state, or when the controller reports degraded/fault health.
---

# Snowmelt & DHW controller

A Raspberry Pi controls two independent hydronic systems. Temperatures are °F, times are 24-hour Central Time.

## The plant

| System | Equipment (relay id) | Sensors (sensor id) |
|---|---|---|
| **Snowmelt**: heats the driveway slab with glycol | `glycol_pump`, `primary_pump`, `bypass_valve` | `glycol_return` (control), `glycol_supply`, `heat_exchanger_in`, `heat_exchanger_out` |
| **DHW recirculation**: keeps the hot water holding tank hot | `dhw_pump` | `dhw_tank` (control) |

**Snowmelt logic:**
- When snowmelt is enabled, the glycol pump always runs.
- When glycol return ≤ high − ΔT, the state is **heating**: the bypass valve and primary pump are energized, so glycol flows through the heat exchanger.
- When glycol return ≥ high, the state is **bypass**: the valve and primary pump are off, so glycol circulates through the slab only.
- Between those two points is a deadband, where the system holds its current state.

**DHW logic:**
- When tank ≤ high − ΔT, the recirculation pump runs (**heating**).
- When tank ≥ high, the pump stops (**idle**).
- During the eco window (`eco_start`–`eco_end`), the eco setpoints replace the DHW setpoints.

**Safe mode (state `error`):** if a system's control sensor fails, that system stops heating. The glycol pump keeps running for snowmelt. Heating resumes when the sensor recovers.

## Roles

Your token determines which tools you have.

| Role | Tools |
|---|---|
| observer | `get_health`, `get_state`, `get_sensors`, `get_relays`, `get_setpoints`, `get_metrics`, `describe_api` |
| diagnostician | Observer tools plus `get_diagnostics`, `tail_logs` and `get_audit`. Read-only |
| operator | Diagnostician tools plus `set_system_enabled`, `set_setpoint`, `set_eco_schedule`, `start_shutdown_timer`, `cancel_shutdown_timer` and `reset_sensor_bus` |
| maintainer | Operator tools plus `override_relay` (always time-limited) and `restart_service` |

## Rules of engagement

1. **Always start with `get_health`.** Its `reasons[].code` values drive the playbook below.
2. **Before every write, call it with `dry_run: true`**, then apply it.
3. **HTTP 423 (`locked`)** means a person locked remote control at the touchscreen. Stop and report it. Do not retry.
4. **Never leave a relay override in place as a fix.** Overrides are a diagnostic tool, and they expire back to auto on their own. Set `mode: auto` when you are done.
5. **Setpoint limits are enforced on the server.** Read `get_setpoints` for the allowed ranges rather than guessing.
6. **Escalate to a human** when any of these hold:
   - A `fault` persists after your role's remedies.
   - Hardware is suspect (a sensor or device is missing, the 1-Wire auto-reset is exhausted).
   - Any change would affect comfort or safety beyond the person's request.

## Diagnosis playbook

| Health code | Meaning | Next steps |
|---|---|---|
| `sensor_invalid` / `sensor_stale` | One probe isn't reading | `get_diagnostics`: check that sensor's `last_error`, `consecutive_failures` and `device_present`. `device_present: false` means a wiring or probe fault, so escalate. A CRC error is intermittent noise; watch it. |
| `all_sensors_failing` | Whole 1-Wire bus down | The controller self-heals with up to 3 bus resets. If the problem persists, an operator may call `reset_sensor_bus` once (there is a 5 min cooldown). |
| `onewire_reset_exhausted` | Auto-recovery gave up | Try `reset_sensor_bus` once. If it fails, escalate: a power cycle or wiring check is needed. |
| `snowmelt_error` / `dhw_error` | System in safe mode (critical sensor lost) | Fix the sensor issue first. The system recovers automatically. |
| `control_loop_stale` / `control_loop_not_running` | Control software is hung | `tail_logs level=ERROR`. A maintainer may `restart_service`. Escalate if it recurs. |
| `control_loop_errors` | Recent exception in the loop | Run `tail_logs level=ERROR` and report the traceback. |
| `manual_override` | A relay was forced on or off | Check `get_relays` for `mode_source` and expiry, and `get_audit` for who set it. Overrides with no expiry were set at the touchscreen or Home Assistant, so ask before changing them. |
| `mqtt_disconnected` | Home Assistant link down | The controller still runs locally. Check `get_diagnostics.mqtt`, then check the broker. |
| `cpu_hot` / `disk_low` | Pi host problem | Report it. Not fixable via the API. |

**Performance questions:**
- **Heat exchanger ΔT** (`hx_delta_t`, HX in − HX out): near 0 while snowmelt is heating suggests no hot-water flow. Possible causes are the primary pump, the tankless heaters, or the valve.
- **Glycol supply vs return**: during heating, supply should run above return.
- **DHW pump cycling**: compare `get_metrics.dhw` cycles and average run per cycle over today, 7 days and 30 days. Many short cycles suggest a ΔT setting that is too small.
