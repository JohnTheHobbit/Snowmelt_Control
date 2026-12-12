"""
Snowmelt Control System - Temperature Sensor Module
Handles 1-Wire temperature sensor communication on Raspberry Pi
"""

import os
import glob
import logging
import subprocess
import time
from typing import Dict, Optional
from dataclasses import dataclass
from threading import Lock, Thread, Event
from copy import deepcopy

logger = logging.getLogger(__name__)

# 1-Wire base path on Raspberry Pi
ONEWIRE_BASE_PATH = "/sys/bus/w1/devices"

# Self-healing configuration
FAILURE_THRESHOLD = 5          # consecutive all-sensor-failure cycles (~10s) before reset
MAX_RESET_ATTEMPTS = 3         # max bus resets before giving up
BUS_RESET_RECOVERY_WAIT = 5.0  # seconds to wait after kernel module reload
MANUAL_RESET_COOLDOWN = 300.0  # min seconds between on-request (agent/API) bus resets

# DS18B20 plausibility. 85.000 is the power-on value: the chip reports it, with a
# valid CRC, when it was reset before finishing a conversion.
POWER_ON_RAW = 85000
MIN_VALID_C, MAX_VALID_C = -55.0, 125.0


@dataclass
class SensorReading:
    """Represents a temperature reading from a sensor"""
    address: str
    name: str
    temperature_c: Optional[float]
    temperature_f: Optional[float]
    valid: bool
    error: Optional[str] = None
    read_at: Optional[float] = None  # time.monotonic() of a valid read (immune to clock jumps)


class TemperatureSensor:
    """Manages a single DS18B20 temperature sensor"""
    
    def __init__(self, address: str, name: str, label: str = ""):
        self.address = address
        self.name = name
        self.label = label
        self.device_path = os.path.join(ONEWIRE_BASE_PATH, address, "w1_slave")
        self._last_reading: Optional[SensorReading] = None
        self._lock = Lock()
    
    def read_temperature(self) -> SensorReading:
        """Read temperature from the sensor"""
        with self._lock:
            try:
                if not os.path.exists(self.device_path):
                    return SensorReading(
                        address=self.address,
                        name=self.name,
                        temperature_c=None,
                        temperature_f=None,
                        valid=False,
                        error=f"Sensor not found at {self.device_path}"
                    )
                
                with open(self.device_path, 'r') as f:
                    lines = f.readlines()
                
                # Check for valid CRC
                if len(lines) < 2 or "YES" not in lines[0]:
                    return SensorReading(
                        address=self.address,
                        name=self.name,
                        temperature_c=None,
                        temperature_f=None,
                        valid=False,
                        error="CRC check failed"
                    )
                
                # Extract temperature
                equals_pos = lines[1].find('t=')
                if equals_pos == -1:
                    return SensorReading(
                        address=self.address,
                        name=self.name,
                        temperature_c=None,
                        temperature_f=None,
                        valid=False,
                        error="Temperature value not found"
                    )
                
                temp_string = lines[1][equals_pos + 2:]
                raw = int(temp_string)
                temp_c = raw / 1000.0
                if raw == POWER_ON_RAW or not (MIN_VALID_C <= temp_c <= MAX_VALID_C):
                    return SensorReading(
                        address=self.address,
                        name=self.name,
                        temperature_c=None,
                        temperature_f=None,
                        valid=False,
                        error=f"Implausible reading ({temp_c}°C)"
                    )
                temp_f = (temp_c * 9.0 / 5.0) + 32.0
                
                self._last_reading = SensorReading(
                    address=self.address,
                    name=self.name,
                    temperature_c=round(temp_c, 2),
                    temperature_f=round(temp_f, 2),
                    valid=True,
                    read_at=time.monotonic()
                )
                return self._last_reading
                
            except Exception as e:
                logger.error(f"Error reading sensor {self.name} ({self.address}): {e}")
                return SensorReading(
                    address=self.address,
                    name=self.name,
                    temperature_c=None,
                    temperature_f=None,
                    valid=False,
                    error=str(e)
                )
    
    @property
    def last_reading(self) -> Optional[SensorReading]:
        """Get the last successful reading"""
        return self._last_reading


class SensorManager:
    """Manages all temperature sensors in the system with async reads"""

    def __init__(self, sensor_config: Dict):
        self.sensors: Dict[str, TemperatureSensor] = {}
        self._readings: Dict[str, SensorReading] = {}
        self._cached_readings: Dict[str, SensorReading] = {}
        self._lock = Lock()
        self._stop_event = Event()
        self._first_cycle_done = Event()
        self._read_thread: Optional[Thread] = None

        # Self-healing state
        self._consecutive_all_failures = 0
        self._reset_attempts = 0

        # Diagnostics (epoch seconds)
        self._started_at = time.time()
        self._last_cycle_time: Optional[float] = None
        self._cycle_count = 0
        self._bus_reset_count = 0
        self._last_bus_reset: Optional[float] = None
        self._last_bus_reset_reason: Optional[str] = None
        self._manual_reset_requested = Event()
        self._stats: Dict[str, Dict] = {}

        # Initialize sensors from config
        for sensor_id, config in sensor_config.items():
            self.sensors[sensor_id] = TemperatureSensor(
                address=config['address'],
                name=config['name'],
                label=config.get('label', '')
            )
            self._stats[sensor_id] = {
                'last_valid_time': None, 'consecutive_failures': 0,
                'total_failures': 0, 'total_reads': 0, 'last_error': None,
                'last_error_time': None,
            }
            logger.info(f"Initialized sensor: {config['name']} ({config['address']})")

        # Start background reading thread
        self._start_read_thread()

    def _start_read_thread(self):
        """Start background sensor reading thread"""
        self._stop_event.clear()
        self._read_thread = Thread(target=self._read_loop, daemon=True)
        self._read_thread.start()
        logger.info("Sensor read thread started")

    def _read_loop(self):
        """Background loop that continuously reads sensors"""
        while not self._stop_event.is_set():
            try:
                # On-request bus reset (agent/API) - handled here so it never
                # runs concurrently with a read cycle
                if self._manual_reset_requested.is_set():
                    self._manual_reset_requested.clear()
                    self._do_bus_reset("requested")
                    self._stop_event.wait(BUS_RESET_RECOVERY_WAIT)
                    continue

                # Read all sensors (this is the slow operation)
                new_readings = {}
                for sensor_id, sensor in self.sensors.items():
                    reading = sensor.read_temperature()
                    new_readings[sensor_id] = reading
                    if reading.valid:
                        logger.debug(f"{sensor.name}: {reading.temperature_f}°F")
                    else:
                        logger.warning(f"{sensor.name}: {reading.error}")

                # Quick lock to update cached readings and diagnostics
                now = time.time()
                with self._lock:
                    self._readings = new_readings
                    self._cached_readings = deepcopy(new_readings)
                    self._last_cycle_time = now
                    self._cycle_count += 1
                    for sensor_id, reading in new_readings.items():
                        st = self._stats[sensor_id]
                        st['total_reads'] += 1
                        if reading.valid:
                            st['last_valid_time'] = now
                            st['consecutive_failures'] = 0
                        else:
                            st['consecutive_failures'] += 1
                            st['total_failures'] += 1
                            st['last_error'] = reading.error
                            st['last_error_time'] = now
                self._first_cycle_done.set()

                # Self-healing: detect total sensor failure and attempt bus reset
                total = len(new_readings)
                valid_count = sum(1 for r in new_readings.values() if r.valid)

                if total > 0 and valid_count == 0:
                    self._consecutive_all_failures += 1
                    logger.warning(
                        f"All {total} sensors failed "
                        f"(consecutive failures: {self._consecutive_all_failures})"
                    )

                    if self._consecutive_all_failures >= FAILURE_THRESHOLD:
                        if self._reset_attempts < MAX_RESET_ATTEMPTS:
                            self._reset_attempts += 1
                            logger.warning(
                                f"Attempting 1-Wire bus reset "
                                f"(attempt {self._reset_attempts}/{MAX_RESET_ATTEMPTS})"
                            )
                            self._do_bus_reset("auto: all sensors failed")
                            self._consecutive_all_failures = 0
                            # Wait for bus to stabilize, but stay responsive to shutdown
                            self._stop_event.wait(BUS_RESET_RECOVERY_WAIT)
                            continue  # Re-read sensors immediately
                        else:
                            logger.error(
                                "Max 1-Wire bus reset attempts reached. "
                                "Manual intervention required."
                            )
                else:
                    if self._consecutive_all_failures > 0:
                        logger.info(
                            f"Sensors recovered after "
                            f"{self._consecutive_all_failures} consecutive all-sensor failures"
                        )
                    if self._reset_attempts > 0:
                        logger.info("1-Wire bus recovery successful. Resetting attempt counter.")
                    self._consecutive_all_failures = 0
                    self._reset_attempts = 0

            except Exception as e:
                logger.error(f"Error in sensor read loop: {e}")

            # Wait before next read cycle (sensors update slowly anyway)
            self._stop_event.wait(2.0)

    def wait_ready(self, timeout: float) -> bool:
        """Block until every sensor has been read once (or timeout)"""
        return self._first_cycle_done.wait(timeout)

    def _do_bus_reset(self, reason: str):
        """Reset the 1-Wire bus and record it for diagnostics"""
        self._reset_onewire_bus()
        with self._lock:
            self._bus_reset_count += 1
            self._last_bus_reset = time.time()
            self._last_bus_reset_reason = reason

    def request_bus_reset(self) -> Dict:
        """Ask the read thread to reset the 1-Wire bus (rate limited).

        Returns {'accepted': bool, 'reason': str, 'retry_after': seconds}.
        """
        with self._lock:
            last = self._last_bus_reset
        if last is not None:
            wait = MANUAL_RESET_COOLDOWN - (time.time() - last)
            if wait > 0:
                return {'accepted': False, 'reason': 'cooldown', 'retry_after': int(wait) + 1}
        if self._manual_reset_requested.is_set():
            return {'accepted': False, 'reason': 'already pending', 'retry_after': 0}
        self._manual_reset_requested.set()
        logger.warning("1-Wire bus reset requested remotely")
        return {'accepted': True, 'reason': 'queued', 'retry_after': 0}

    def get_diagnostics(self) -> Dict:
        """Snapshot of sensor subsystem health (epoch-second timestamps)"""
        with self._lock:
            sensors = {}
            for sensor_id, sensor in self.sensors.items():
                st = dict(self._stats[sensor_id])
                reading = self._cached_readings.get(sensor_id)
                st.update({
                    'name': sensor.name, 'address': sensor.address, 'label': sensor.label,
                    'valid': bool(reading and reading.valid),
                    'temperature_f': reading.temperature_f if reading else None,
                    'device_present': os.path.exists(os.path.dirname(sensor.device_path)),
                })
                sensors[sensor_id] = st
            return {
                'mock': False,
                'read_thread_alive': bool(self._read_thread and self._read_thread.is_alive()),
                'started_at': self._started_at,
                'last_cycle_time': self._last_cycle_time,
                'cycle_count': self._cycle_count,
                'consecutive_all_failures': self._consecutive_all_failures,
                'auto_reset_attempts': self._reset_attempts,
                'max_auto_reset_attempts': MAX_RESET_ATTEMPTS,
                'auto_reset_exhausted': self._reset_attempts >= MAX_RESET_ATTEMPTS
                                        and self._consecutive_all_failures >= FAILURE_THRESHOLD,
                'bus_reset_count': self._bus_reset_count,
                'last_bus_reset': self._last_bus_reset,
                'last_bus_reset_reason': self._last_bus_reset_reason,
                'reset_pending': self._manual_reset_requested.is_set(),
                'onewire_bus_present': os.path.isdir(ONEWIRE_BASE_PATH),
                'sensors': sensors,
            }

    @staticmethod
    def _reset_onewire_bus():
        """Reload 1-Wire kernel modules to recover from bus failure"""
        try:
            logger.warning("Unloading 1-Wire kernel modules...")
            subprocess.run(
                ['sudo', 'modprobe', '-r', 'w1_therm', 'w1_gpio'],
                capture_output=True, timeout=10
            )
            time.sleep(1.0)

            logger.warning("Reloading w1_gpio module...")
            subprocess.run(
                ['sudo', 'modprobe', 'w1_gpio'],
                capture_output=True, timeout=10
            )

            logger.warning("Reloading w1_therm module...")
            subprocess.run(
                ['sudo', 'modprobe', 'w1_therm'],
                capture_output=True, timeout=10
            )

            logger.warning("1-Wire bus reset complete")
        except Exception as e:
            logger.error(f"Failed to reset 1-Wire bus: {e}")

    def read_all(self) -> Dict[str, SensorReading]:
        """Return cached readings (non-blocking)"""
        with self._lock:
            return deepcopy(self._cached_readings)

    def get_reading(self, sensor_id: str) -> Optional[SensorReading]:
        """Get the last reading for a specific sensor (non-blocking)"""
        with self._lock:
            return self._cached_readings.get(sensor_id)

    def get_temperature_f(self, sensor_id: str) -> Optional[float]:
        """Get temperature in Fahrenheit for a specific sensor"""
        reading = self.get_reading(sensor_id)
        if reading and reading.valid:
            return reading.temperature_f
        return None

    def get_all_readings(self) -> Dict[str, SensorReading]:
        """Get all current readings (non-blocking)"""
        with self._lock:
            return deepcopy(self._cached_readings)

    def shutdown(self):
        """Stop the background read thread"""
        self._stop_event.set()
        if self._read_thread and self._read_thread.is_alive():
            self._read_thread.join(timeout=3.0)
        logger.info("Sensor manager shutdown")

    @staticmethod
    def discover_sensors() -> list:
        """Discover all connected 1-Wire sensors"""
        try:
            devices = glob.glob(os.path.join(ONEWIRE_BASE_PATH, "28-*"))
            addresses = [os.path.basename(d) for d in devices]
            logger.info(f"Discovered {len(addresses)} temperature sensors")
            return addresses
        except Exception as e:
            logger.error(f"Error discovering sensors: {e}")
            return []


# Development/Testing mock for systems without actual sensors
class MockSensorManager:
    """Mock sensor manager for development and testing"""

    def __init__(self, sensor_config: Dict):
        self.sensors: Dict[str, TemperatureSensor] = {}
        self._readings: Dict[str, SensorReading] = {}
        self._lock = Lock()
        self._mock_temps: Dict[str, float] = {}

        # Initialize with mock temperatures
        default_temps = {
            'glycol_return': 95.0,
            'glycol_supply': 105.0,
            'heat_exchanger_in': 140.0,
            'heat_exchanger_out': 120.0,
            'dhw_tank': 118.0
        }

        for sensor_id, config in sensor_config.items():
            self.sensors[sensor_id] = TemperatureSensor(
                address=config['address'],
                name=config['name'],
                label=config.get('label', '')
            )
            self._mock_temps[sensor_id] = default_temps.get(sensor_id, 70.0)
            logger.info(f"Initialized MOCK sensor: {config['name']}")

    def wait_ready(self, timeout: float) -> bool:
        """Mock readings are always available"""
        return True

    def set_mock_temperature(self, sensor_id: str, temp_f: Optional[float]):
        """Set mock temperature for testing (None simulates a failed sensor)"""
        with self._lock:
            self._mock_temps[sensor_id] = temp_f

    def request_bus_reset(self) -> Dict:
        """No-op for mock sensors"""
        logger.info("Mock 1-Wire bus reset requested (no-op)")
        return {'accepted': True, 'reason': 'mock (no-op)', 'retry_after': 0}

    def get_diagnostics(self) -> Dict:
        """Mock diagnostics in the same shape as SensorManager"""
        now = time.time()
        with self._lock:
            sensors = {}
            for sensor_id, sensor in self.sensors.items():
                temp = self._mock_temps.get(sensor_id)
                sensors[sensor_id] = {
                    'name': sensor.name, 'address': sensor.address, 'label': sensor.label,
                    'valid': temp is not None, 'temperature_f': temp,
                    'last_valid_time': now if temp is not None else None,
                    'consecutive_failures': 0 if temp is not None else 1,
                    'total_failures': 0, 'total_reads': 0,
                    'last_error': None if temp is not None else 'mock failure',
                    'last_error_time': None, 'device_present': True,
                }
            return {
                'mock': True, 'read_thread_alive': True, 'started_at': now,
                'last_cycle_time': now, 'cycle_count': 0,
                'consecutive_all_failures': 0, 'auto_reset_attempts': 0,
                'max_auto_reset_attempts': MAX_RESET_ATTEMPTS,
                'auto_reset_exhausted': False, 'bus_reset_count': 0,
                'last_bus_reset': None, 'last_bus_reset_reason': None,
                'reset_pending': False, 'onewire_bus_present': True,
                'sensors': sensors,
            }

    def read_all(self) -> Dict[str, SensorReading]:
        """Return mock readings"""
        with self._lock:
            for sensor_id, sensor in self.sensors.items():
                temp_f = self._mock_temps.get(sensor_id, 70.0)
                if temp_f is None:
                    self._readings[sensor_id] = SensorReading(
                        address=sensor.address, name=sensor.name,
                        temperature_c=None, temperature_f=None,
                        valid=False, error="mock failure")
                    continue
                temp_c = (temp_f - 32.0) * 5.0 / 9.0
                self._readings[sensor_id] = SensorReading(
                    address=sensor.address,
                    name=sensor.name,
                    temperature_c=round(temp_c, 2),
                    temperature_f=round(temp_f, 2),
                    valid=True,
                    read_at=time.monotonic()
                )
            return deepcopy(self._readings)

    def get_reading(self, sensor_id: str) -> Optional[SensorReading]:
        """Get the last reading for a specific sensor"""
        with self._lock:
            return self._readings.get(sensor_id)

    def get_temperature_f(self, sensor_id: str) -> Optional[float]:
        """Get temperature in Fahrenheit for a specific sensor"""
        reading = self.get_reading(sensor_id)
        if reading and reading.valid:
            return reading.temperature_f
        return None

    def get_all_readings(self) -> Dict[str, SensorReading]:
        """Get all current readings"""
        with self._lock:
            return deepcopy(self._readings)

    def shutdown(self):
        """No-op for mock manager"""
        pass
