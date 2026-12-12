"""
Snowmelt Control System - MQTT Integration Module
Handles Home Assistant integration via MQTT with auto-discovery
"""

import json
import logging
import time
from typing import Dict, Optional, Callable
from threading import Thread, Event
from dataclasses import asdict

import paho.mqtt.client as mqtt

from relays import EquipmentMode, RelayState
from control import ControlState, ControlLogic
from version import __version__
import limits

logger = logging.getLogger(__name__)

MAX_TIMER_MINUTES = 24 * 60  # same limit as the touchscreen and the agent API


class MQTTIntegration:
    """Manages MQTT connection and Home Assistant integration"""
    
    def __init__(self, mqtt_config: Dict, control: ControlLogic):
        self.config = mqtt_config
        self.control = control
        
        self.broker = mqtt_config['broker']
        self.port = mqtt_config.get('port', 1883)
        self.username = mqtt_config.get('username')
        self.password = mqtt_config.get('password')
        self.base_topic = mqtt_config.get('base_topic', 'snowmelt')
        self.discovery_prefix = mqtt_config.get('discovery_prefix', 'homeassistant')
        
        self.client: Optional[mqtt.Client] = None
        self._connected = False
        self._stop_event = Event()
        self._publish_thread: Optional[Thread] = None
        
        # Track last published states to avoid redundant publishes
        self._last_states: Dict[str, str] = {}

        # Diagnostics (epoch seconds)
        self._last_connect_time: Optional[float] = None
        self._last_disconnect_time: Optional[float] = None
        self._disconnect_count = 0
        self._last_connect_rc: Optional[int] = None
        self._rejected_commands = 0
        self._health = None  # HealthMonitor, set by main.py
        
        logger.info(f"MQTT integration initialized for broker {self.broker}:{self.port}")
    
    def set_health_monitor(self, health):
        """Publish this monitor's status to Home Assistant"""
        self._health = health

    def connect(self):
        """Connect to MQTT broker"""
        try:
            self.client = mqtt.Client(client_id=f"snowmelt_control_{int(time.time())}")
            
            if self.username and self.password:
                self.client.username_pw_set(self.username, self.password)
            
            self.client.on_connect = self._on_connect
            self.client.on_disconnect = self._on_disconnect
            self.client.on_message = self._on_message
            
            # Set last will for availability
            self.client.will_set(
                f"{self.base_topic}/status",
                payload="offline",
                retain=True
            )
            
            logger.info(f"Connecting to MQTT broker {self.broker}:{self.port}")
            # Async connect: the network thread keeps retrying, including when the
            # broker is not up yet (e.g. everything rebooting after a power outage)
            self.client.reconnect_delay_set(min_delay=1, max_delay=60)
            self.client.connect_async(self.broker, self.port, keepalive=60)
            self.client.loop_start()
            
            # Start publish thread
            self._stop_event.clear()
            self._publish_thread = Thread(target=self._publish_loop, daemon=True)
            self._publish_thread.start()
            
        except Exception as e:
            logger.error(f"Failed to connect to MQTT broker: {e}")
            raise
    
    def _on_connect(self, client, userdata, flags, rc):
        """Handle MQTT connection"""
        self._last_connect_rc = rc
        if rc == 0:
            logger.info("Connected to MQTT broker")
            self._last_states.clear()  # republish everything; the broker may have lost it
            self._connected = True
            self._last_connect_time = time.time()
            
            # Publish online status
            self.client.publish(f"{self.base_topic}/status", "online", retain=True)
            
            # Subscribe to command topics
            self._subscribe_to_commands()
            
            # Publish discovery configs
            self._publish_discovery()
            
        else:
            logger.error(f"Failed to connect to MQTT broker, code: {rc}")
            self._connected = False
    
    def _on_disconnect(self, client, userdata, rc):
        """Handle MQTT disconnection"""
        logger.warning(f"Disconnected from MQTT broker, code: {rc}")
        self._connected = False
        self._disconnect_count += 1
        self._last_disconnect_time = time.time()

    @property
    def connected(self) -> bool:
        return self._connected

    def get_diagnostics(self) -> Dict:
        """MQTT link health snapshot (no credentials)"""
        return {
            'broker': f"{self.broker}:{self.port}",
            'connected': self._connected,
            'last_connect_time': self._last_connect_time,
            'last_disconnect_time': self._last_disconnect_time,
            'disconnect_count': self._disconnect_count,
            'last_connect_rc': self._last_connect_rc,
            'rejected_commands': self._rejected_commands,
        }
    
    def _subscribe_to_commands(self):
        """Subscribe to command topics"""
        topics = [
            f"{self.base_topic}/+/mode/set",      # Equipment mode commands
            f"{self.base_topic}/system/+/set",    # System enable commands
            f"{self.base_topic}/setpoint/+/set",  # Setpoint commands
            f"{self.base_topic}/timer/+/set",     # Shutdown timer command
        ]
        
        for topic in topics:
            self.client.subscribe(topic)
            logger.debug(f"Subscribed to {topic}")
    
    def _on_message(self, client, userdata, msg):
        """Handle incoming MQTT messages"""
        try:
            topic = msg.topic
            payload = msg.payload.decode('utf-8')
            logger.debug(f"MQTT message: {topic} = {payload}")
            
            # Parse topic structure
            parts = topic.split('/')
            if len(parts) < 3:
                return
            
            # Equipment mode commands: snowmelt/{equipment}/mode/set
            if len(parts) == 4 and parts[2] == 'mode' and parts[3] == 'set':
                equipment_id = parts[1]
                self._handle_mode_command(equipment_id, payload)
            
            # System enable commands: snowmelt/system/{system}/set
            elif len(parts) == 4 and parts[1] == 'system' and parts[3] == 'set':
                system_name = parts[2]
                self._handle_system_command(system_name, payload)
            
            # Setpoint commands: snowmelt/setpoint/{setpoint}/set
            elif len(parts) == 4 and parts[1] == 'setpoint' and parts[3] == 'set':
                setpoint_name = parts[2]
                self._handle_setpoint_command(setpoint_name, payload)
            
            # Shutdown timer: snowmelt/timer/shutdown/set
            elif len(parts) == 4 and parts[1] == 'timer' and parts[3] == 'set':
                self._handle_timer_command(parts[2], payload)
                
        except Exception as e:
            logger.error(f"Error processing MQTT message: {e}")
    
    def _handle_mode_command(self, equipment_id: str, mode_str: str):
        """Handle equipment mode change command"""
        try:
            mode = EquipmentMode(mode_str.lower())
            self.control.set_equipment_mode(equipment_id, mode, source="home-assistant")
            logger.info(f"MQTT: Set {equipment_id} mode to {mode.value}")
        except ValueError:
            logger.error(f"Invalid mode value: {mode_str}")
    
    def _handle_system_command(self, system_name: str, payload: str):
        """Handle system enable/disable command"""
        enabled = payload.lower() in ('on', 'true', '1', 'enable')
        
        if system_name == 'snowmelt':
            self.control.set_snowmelt_enabled(enabled)
        elif system_name == 'dhw':
            self.control.set_dhw_enabled(enabled)
        elif system_name == 'eco':
            self.control.set_eco_enabled(enabled)
        else:
            logger.warning(f"Unknown system: {system_name}")
    
    def _handle_timer_command(self, timer_name: str, payload: str):
        """Start the shutdown timer (whole minutes) or cancel it (0)"""
        try:
            if timer_name != 'shutdown':
                raise ValueError("unknown timer")
            value = float(payload.strip())
            if not value.is_integer() or not 0 <= value <= MAX_TIMER_MINUTES:
                raise ValueError(f"expected whole minutes, 0-{MAX_TIMER_MINUTES}")
            if value == 0:
                self.control.cancel_shutdown_timer()
            else:
                self.control.start_shutdown_timer(0, int(value))
        except ValueError as e:
            self._rejected_commands += 1
            logger.error(f"Rejected timer command {timer_name}={payload!r}: {e}")
        finally:
            # Re-publish so HA reverts a rejected value to the real one
            self._last_states.clear()

    def _apply_setpoint(self, group: str, high_temp: float, delta_t: float):
        """Route a setpoint pair to the matching control setter"""
        setter = {
            'glycol': self.control.set_glycol_setpoints,
            'dhw': self.control.set_dhw_setpoints,
            'eco': self.control.set_eco_setpoints,
        }[group]
        setter(high_temp, delta_t)

    def _handle_setpoint_command(self, setpoint_name: str, payload: str):
        """Handle setpoint change command.

        Accepts two forms:
          snowmelt/setpoint/{glycol|dhw|eco}/set  JSON {"high_temp": .., "delta_t": ..}
          snowmelt/setpoint/eco_schedule/set      JSON {"start": "HH:MM", "end": "HH:MM"}
          snowmelt/setpoint/{group}_{high|delta}/set  plain number (HA number entities)
        Out-of-range values are rejected by ControlLogic (ValueError).
        """
        try:
            # Per-field topics published by Home Assistant number entities
            if '_' in setpoint_name and setpoint_name.rsplit('_', 1)[1] in ('high', 'delta') \
                    and setpoint_name.rsplit('_', 1)[0] in limits.SETPOINT_GROUPS:
                group, field = setpoint_name.rsplit('_', 1)
                value = float(payload.strip())
                current = getattr(self.control.get_state(), f'{group}_setpoints')
                high = value if field == 'high' else current.high_temp
                delta = value if field == 'delta' else current.delta_t
                self._apply_setpoint(group, high, delta)
                return

            data = json.loads(payload)
            if not isinstance(data, dict):
                raise ValueError(f"Expected JSON object, got {payload!r}")

            if setpoint_name in limits.SETPOINT_GROUPS:
                current = getattr(self.control.get_state(), f'{setpoint_name}_setpoints')
                high_temp = float(data.get('high_temp', data.get('high', current.high_temp)))
                delta_t = float(data.get('delta_t', data.get('delta', current.delta_t)))
                self._apply_setpoint(setpoint_name, high_temp, delta_t)
            elif setpoint_name == 'eco_schedule':
                state = self.control.get_state()
                start = data.get('start', state.eco_start)
                end = data.get('end', state.eco_end)
                self.control.set_eco_schedule(start, end)
            else:
                logger.warning(f"Unknown setpoint: {setpoint_name}")

        except (json.JSONDecodeError, ValueError, TypeError) as e:
            self._rejected_commands += 1
            logger.error(f"Rejected setpoint command {setpoint_name}={payload!r}: {e}")
        finally:
            # Re-publish so HA reverts a rejected value to the real one
            self._last_states.clear()
    
    def _publish_discovery(self):
        """Publish Home Assistant MQTT discovery configurations"""
        device_info = {
            "identifiers": ["snowmelt_control"],
            "name": "Snowmelt Control System",
            "model": "RPi Snowmelt Controller",
            "manufacturer": "John Boyd",
            "sw_version": __version__
        }
        
        # Temperature sensors
        sensors = [
            ("glycol_return", "Glycol Return Temperature", "°F"),
            ("glycol_supply", "Glycol Supply Temperature", "°F"),
            ("hx_in", "Heat Exchanger In", "°F"),
            ("hx_out", "Heat Exchanger Out", "°F"),
            ("dhw_tank", "DHW Tank Temperature", "°F"),
            ("hx_delta_t", "Heat Exchanger Delta T", "°F"),
            ("glycol_loop_delta_t", "Glycol Loop Delta T", "°F"),
        ]
        
        for sensor_id, name, unit in sensors:
            config = {
                "name": name,
                "unique_id": f"snowmelt_{sensor_id}",
                "state_topic": f"{self.base_topic}/sensor/{sensor_id}",
                "unit_of_measurement": unit,
                "device_class": "temperature" if unit == "°F" else None,
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            config = {k: v for k, v in config.items() if v is not None}
            
            self.client.publish(
                f"{self.discovery_prefix}/sensor/snowmelt/{sensor_id}/config",
                json.dumps(config),
                retain=True
            )
        
        # Equipment switches (with mode select)
        equipment = [
            ("glycol_pump", "Glycol Pump"),
            ("primary_pump", "Primary Pump"),
            ("bypass_valve", "Bypass Valve"),
            ("dhw_pump", "DHW Recirculation Pump"),
        ]
        
        for equip_id, name in equipment:
            # Binary sensor for actual state
            state_config = {
                "name": f"{name} State",
                "unique_id": f"snowmelt_{equip_id}_state",
                "state_topic": f"{self.base_topic}/{equip_id}/state",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            self.client.publish(
                f"{self.discovery_prefix}/binary_sensor/snowmelt/{equip_id}_state/config",
                json.dumps(state_config),
                retain=True
            )
            
            # Select for mode
            mode_config = {
                "name": f"{name} Mode",
                "unique_id": f"snowmelt_{equip_id}_mode",
                "state_topic": f"{self.base_topic}/{equip_id}/mode",
                "command_topic": f"{self.base_topic}/{equip_id}/mode/set",
                "options": ["auto", "on", "off"],
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            self.client.publish(
                f"{self.discovery_prefix}/select/snowmelt/{equip_id}_mode/config",
                json.dumps(mode_config),
                retain=True
            )
        
        # System switches
        systems = [
            ("snowmelt", "Snowmelt System"),
            ("dhw", "DHW System"),
            ("eco", "Eco Mode"),
        ]
        
        for sys_id, name in systems:
            switch_config = {
                "name": name,
                "unique_id": f"snowmelt_{sys_id}_enabled",
                "state_topic": f"{self.base_topic}/system/{sys_id}",
                "command_topic": f"{self.base_topic}/system/{sys_id}/set",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            self.client.publish(
                f"{self.discovery_prefix}/switch/snowmelt/{sys_id}/config",
                json.dumps(switch_config),
                retain=True
            )
        
        # Number inputs for setpoints
        setpoints = [
            ("glycol_high", "Glycol High Setpoint"),
            ("glycol_delta", "Glycol Delta T"),
            ("dhw_high", "DHW High Setpoint"),
            ("dhw_delta", "DHW Delta T"),
            ("eco_high", "Eco High Setpoint"),
            ("eco_delta", "Eco Delta T"),
        ]

        for sp_id, name in setpoints:
            lim = limits.get(sp_id)
            min_val, max_val, step = lim.min, lim.max, lim.step
            number_config = {
                "name": name,
                "unique_id": f"snowmelt_{sp_id}",
                "state_topic": f"{self.base_topic}/setpoint/{sp_id}",
                "command_topic": f"{self.base_topic}/setpoint/{sp_id}/set",
                "min": min_val,
                "max": max_val,
                "step": step,
                "unit_of_measurement": "°F",
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            self.client.publish(
                f"{self.discovery_prefix}/number/snowmelt/{sp_id}/config",
                json.dumps(number_config),
                retain=True
            )
        
        # System state sensors
        state_sensors = [
            ("snowmelt_state", "Snowmelt State"),
            ("dhw_state", "DHW State"),
            ("eco_active", "Eco Mode Active"),
        ]
        
        for state_id, name in state_sensors:
            config = {
                "name": name,
                "unique_id": f"snowmelt_{state_id}",
                "state_topic": f"{self.base_topic}/state/{state_id}",
                "device": device_info,
                "availability_topic": f"{self.base_topic}/status"
            }
            self.client.publish(
                f"{self.discovery_prefix}/sensor/snowmelt/{state_id}/config",
                json.dumps(config),
                retain=True
            )
        
        # Health, and the snowmelt shutdown timer
        common = {"device": device_info, "availability_topic": f"{self.base_topic}/status"}
        extra = [
            ("sensor", "health", {
                "name": "Health",
                "state_topic": f"{self.base_topic}/health",
                "json_attributes_topic": f"{self.base_topic}/health/attributes",
                "icon": "mdi:heart-pulse",
            }),
            ("binary_sensor", "problem", {
                "name": "Problem",
                "state_topic": f"{self.base_topic}/problem",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device_class": "problem",
            }),
            ("number", "shutdown_timer", {
                "name": "Shutdown Timer",
                "state_topic": f"{self.base_topic}/timer/shutdown",
                "command_topic": f"{self.base_topic}/timer/shutdown/set",
                "min": 0,
                "max": MAX_TIMER_MINUTES,
                "step": 1,
                "mode": "box",
                "unit_of_measurement": "min",
                "icon": "mdi:timer-off-outline",
            }),
            ("sensor", "shutdown_timer_end", {
                "name": "Shutdown Timer End",
                "state_topic": f"{self.base_topic}/timer/shutdown/end",
                "device_class": "timestamp",
            }),
        ]
        for component, object_id, config in extra:
            self.client.publish(
                f"{self.discovery_prefix}/{component}/snowmelt/{object_id}/config",
                json.dumps({**config, "unique_id": f"snowmelt_{object_id}", **common}),
                retain=True
            )

        logger.info("Published Home Assistant discovery configurations")
    
    def _publish_loop(self):
        """Background thread for publishing state updates"""
        while not self._stop_event.is_set():
            if self._connected:
                try:
                    self._publish_state()
                except Exception as e:
                    logger.error(f"Error publishing state: {e}")
            
            self._stop_event.wait(5)  # Publish every 5 seconds
    
    def _publish_state(self):
        """Publish current system state to MQTT"""
        state = self.control.get_state()
        relay_states = self.control.relays.get_all_states()
        
        # Publish temperatures
        temps = {
            'glycol_return': state.glycol_return_temp,
            'glycol_supply': state.glycol_supply_temp,
            'hx_in': state.hx_in_temp,
            'hx_out': state.hx_out_temp,
            'dhw_tank': state.dhw_tank_temp,
            'hx_delta_t': state.hx_delta_t,
            'glycol_loop_delta_t': state.glycol_loop_delta_t,
        }
        
        for sensor_id, temp in temps.items():
            # HA turns "None" into an unknown state; other text is an error on a numeric sensor
            value = str(round(temp, 1)) if temp is not None else "None"
            self._publish_if_changed(f"{self.base_topic}/sensor/{sensor_id}", value)
        
        # Publish equipment states and modes
        for equip_id, relay_state in relay_states.items():
            state_value = "ON" if relay_state.is_energized else "OFF"
            self._publish_if_changed(f"{self.base_topic}/{equip_id}/state", state_value)
            self._publish_if_changed(f"{self.base_topic}/{equip_id}/mode", relay_state.mode.value)
        
        # Publish system states
        self._publish_if_changed(
            f"{self.base_topic}/system/snowmelt",
            "ON" if state.snowmelt_enabled else "OFF"
        )
        self._publish_if_changed(
            f"{self.base_topic}/system/dhw",
            "ON" if state.dhw_enabled else "OFF"
        )
        self._publish_if_changed(
            f"{self.base_topic}/system/eco",
            "ON" if state.eco_enabled else "OFF"
        )
        
        # Publish state values
        self._publish_if_changed(
            f"{self.base_topic}/state/snowmelt_state",
            state.snowmelt_state.value
        )
        self._publish_if_changed(
            f"{self.base_topic}/state/dhw_state",
            state.dhw_state.value
        )
        self._publish_if_changed(
            f"{self.base_topic}/state/eco_active",
            "ON" if state.eco_active else "OFF"
        )
        
        # Publish setpoints
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/glycol_high",
            str(state.glycol_setpoints.high_temp)
        )
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/glycol_delta",
            str(state.glycol_setpoints.delta_t)
        )
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/dhw_high",
            str(state.dhw_setpoints.high_temp)
        )
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/dhw_delta",
            str(state.dhw_setpoints.delta_t)
        )
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/eco_high",
            str(state.eco_setpoints.high_temp)
        )
        self._publish_if_changed(
            f"{self.base_topic}/setpoint/eco_delta",
            str(state.eco_setpoints.delta_t)
        )

        # Publish shutdown timer (0 / None = not running)
        end = state.shutdown_timer_end_time if state.shutdown_timer_enabled else None
        self._publish_if_changed(
            f"{self.base_topic}/timer/shutdown",
            str(state.shutdown_timer_duration_minutes if end else 0)
        )
        self._publish_if_changed(
            f"{self.base_topic}/timer/shutdown/end",
            end.astimezone().isoformat(timespec='seconds') if end else "None"
        )

        self._publish_health()

    def _publish_health(self):
        """Publish health when the set of problems changes.

        Most reason messages contain running counters, so they are not compared;
        otherwise every publish would be a new state in HA's history.
        """
        if self._health is None:
            return
        health = self._health.health()
        key = (health['status'], sorted(
            (r['code'], str(r.get('sensor') or ''),
             r['message'] if r['code'] == 'manual_override' else '')
            for r in health['reasons']))
        if self._last_states.get('health') == key:
            return
        self.client.publish(f"{self.base_topic}/health/attributes", json.dumps({
            'reasons': [r['message'] for r in health['reasons']],
            'codes': [r['code'] for r in health['reasons']],
        }), retain=True)
        self.client.publish(f"{self.base_topic}/health", health['status'], retain=True)
        self.client.publish(f"{self.base_topic}/problem",
                            "OFF" if health['status'] == 'ok' else "ON", retain=True)
        self._last_states['health'] = key
    
    def _publish_if_changed(self, topic: str, value: str):
        """Only publish if value has changed"""
        if self._last_states.get(topic) != value:
            self.client.publish(topic, value, retain=True)
            self._last_states[topic] = value
    
    def publish_now(self):
        """Force immediate state publish"""
        if self._connected:
            self._publish_state()
    
    def disconnect(self):
        """Disconnect from MQTT broker"""
        self._stop_event.set()
        
        if self.client:
            self.client.publish(f"{self.base_topic}/status", "offline", retain=True)
            self.client.disconnect()
            self.client.loop_stop()
        
        logger.info("Disconnected from MQTT broker")
