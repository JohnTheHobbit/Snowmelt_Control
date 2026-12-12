#!/usr/bin/env python3
"""
Snowmelt Control System - Main Application Entry Point
Controls snowmelt and DHW systems via Raspberry Pi with touchscreen GUI and MQTT integration
"""

import sys
import os
import signal
import logging
import logging.handlers
import argparse
import socket
import threading
import time
from pathlib import Path

import yaml

# Add project directory to path
PROJECT_DIR = Path(__file__).parent.absolute()
sys.path.insert(0, str(PROJECT_DIR))

from sensors import SensorManager, MockSensorManager
from relays import RelayManager, EquipmentMode
from control import ControlLogic
from mqtt_integration import MQTTIntegration
from setpoint_persistence import SetpointPersistence
from health import HealthMonitor
from version import __version__
import limits

# Global references for cleanup
app = None
mqtt_client = None
relay_manager = None
sensor_manager = None
control_thread = None
control = None
api_server = None
shutdown_event = threading.Event()

logger = logging.getLogger(__name__)

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 5
SENSOR_READY_TIMEOUT = 15.0  # max seconds to wait for the first sensor readings


def setup_logging(log_level: str, log_file: str = None):
    """Configure logging"""
    level = getattr(logging, log_level.upper(), logging.INFO)
    
    handlers = [logging.StreamHandler()]
    
    if log_file:
        log_dir = os.path.dirname(log_file)
        if log_dir and not os.path.exists(log_dir):
            os.makedirs(log_dir, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS))
    
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=handlers
    )


def load_config(config_path: str) -> dict:
    """Load configuration from YAML file"""
    with open(config_path, 'r') as f:
        return yaml.safe_load(f)


def load_secrets(secrets_path: str) -> dict:
    """Load secrets from YAML file"""
    if not os.path.exists(secrets_path):
        raise FileNotFoundError(
            f"Secrets file not found: {secrets_path}\n"
            f"Copy secrets.yaml.example to secrets.yaml and configure your MQTT credentials."
        )
    
    with open(secrets_path, 'r') as f:
        return yaml.safe_load(f)


def signal_handler(signum, frame):
    """Handle shutdown signals"""
    logger.info(f"Received signal {signum}, initiating shutdown...")
    shutdown_event.set()
    
    if app:
        app.quit()


def sd_notify(message: str):
    """Send a status message to systemd (no-op when not run by systemd)"""
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return
    if address.startswith('@'):
        address = '\0' + address[1:]  # abstract socket
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(address)
            s.sendall(message.encode())
    except OSError as e:
        logger.warning(f"systemd notify failed: {e}")


def control_loop(control: ControlLogic, interval: float):
    """Control loop. Pings the systemd watchdog only after a successful update,
    so a hung or persistently failing loop gets the service restarted."""
    if not control.sensors.wait_ready(SENSOR_READY_TIMEOUT):
        logger.warning("No sensor readings yet - starting control anyway")
    logger.info("Control loop started")
    
    while not shutdown_event.is_set():
        try:
            control.update()
            sd_notify('WATCHDOG=1')
        except Exception as e:
            logger.error(f"Error in control loop: {e}")
        
        shutdown_event.wait(interval)
    
    logger.info("Control loop stopped")


def run_headless(control: ControlLogic, mqtt: MQTTIntegration, interval: float):
    """Run in headless mode without GUI"""
    logger.info("Running in headless mode (no GUI)")
    
    try:
        control_loop(control, interval)
    except KeyboardInterrupt:
        logger.info("Keyboard interrupt received")
    finally:
        shutdown_event.set()


def start_api(api_config, secrets, control, sensors, relays, health, log_file):
    """Start the role-scoped agent API; returns the server or None"""
    try:
        from api import ApiServer, AuditLog, TokenStore

        tokens = TokenStore((secrets.get('api') or {}).get('tokens'))
        if len(tokens) == 0:
            logger.warning("Agent API not started: no tokens in secrets.yaml (api.tokens). "
                           "Generate one with scripts/make_token.py")
            return None
        audit = AuditLog(str(PROJECT_DIR / 'audit.db'))
        server = ApiServer(control, sensors, relays, health, tokens, audit,
                           api_config, log_file=log_file)
        server.start()
        return server
    except Exception as e:
        logger.error(f"Failed to start agent API: {e}")
        logger.warning("Continuing without agent API")
        return None


def main():
    global app, mqtt_client, relay_manager, sensor_manager, control_thread, control, api_server
    
    # Parse command line arguments
    parser = argparse.ArgumentParser(description='Snowmelt Control System')
    parser.add_argument(
        '--config', '-c',
        default=str(PROJECT_DIR / 'config.yaml'),
        help='Path to configuration file'
    )
    parser.add_argument(
        '--secrets', '-s',
        default=str(PROJECT_DIR / 'secrets.yaml'),
        help='Path to secrets file'
    )
    parser.add_argument(
        '--no-gui',
        action='store_true',
        help='Run without GUI (headless mode)'
    )
    parser.add_argument(
        '--no-mqtt',
        action='store_true',
        help='Run without MQTT integration'
    )
    parser.add_argument(
        '--no-api',
        action='store_true',
        help='Run without the agent REST API'
    )
    parser.add_argument(
        '--mock-sensors',
        action='store_true',
        help='Use mock sensors for testing'
    )
    parser.add_argument(
        '--debug',
        action='store_true',
        help='Enable debug logging'
    )
    
    args = parser.parse_args()
    
    # Load configuration
    try:
        config = load_config(args.config)
        if not args.no_mqtt:
            secrets = load_secrets(args.secrets)  # MQTT credentials are required
        elif os.path.exists(args.secrets):
            secrets = load_secrets(args.secrets)  # optional: API tokens
        else:
            secrets = {}
    except Exception as e:
        print(f"Error loading configuration: {e}")
        sys.exit(1)
    
    # Setup logging
    log_level = 'DEBUG' if args.debug else config.get('system', {}).get('log_level', 'INFO')
    log_file = config.get('system', {}).get('log_file')
    setup_logging(log_level, log_file)
    
    logger.info("=" * 60)
    logger.info(f"Snowmelt Control System {__version__} Starting")
    logger.info("=" * 60)

    # Apply any setpoint limit overrides before GUI/MQTT read them
    limits.load_overrides(config.get('limits'))
    
    # Register signal handlers
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)
    
    try:
        system_config = config.get('system', {}) or {}

        # Initialize sensor manager (starts background read thread for real sensors)
        if args.mock_sensors:
            logger.info("Using mock sensors for testing")
            sensor_manager = MockSensorManager(config['sensors'])
        else:
            sensor_manager = SensorManager(config['sensors'])

        # Initialize relay manager
        relay_manager = RelayManager(config['relays'])

        # Initialize setpoint persistence
        persistence = SetpointPersistence()

        # Initialize control logic
        control = ControlLogic(
            sensor_manager=sensor_manager,
            relay_manager=relay_manager,
            setpoint_config=config['setpoints'],
            eco_config=config['eco_schedule'],
            persistence=persistence,
            sensor_max_age=system_config.get('sensor_max_age_seconds', 30),
            manual_override_hours=system_config.get('manual_override_hours', 4),
            alarm_config=config.get('alarms')
        )
        
        # Initialize MQTT integration
        mqtt_client = None
        if not args.no_mqtt:
            try:
                mqtt_client = MQTTIntegration(secrets['mqtt'], control)
                mqtt_client.connect()
                logger.info("MQTT integration enabled")
            except Exception as e:
                logger.error(f"Failed to initialize MQTT: {e}")
                logger.warning("Continuing without MQTT integration")
        
        # Get polling interval
        poll_interval = config.get('system', {}).get('poll_interval', 5)

        # Health is shown on the dashboard, published to MQTT and served by the API
        health = HealthMonitor(control, sensor_manager, relay_manager, mqtt_client,
                               poll_interval, mqtt_expected=not args.no_mqtt)
        if mqtt_client:
            mqtt_client.set_health_monitor(health)

        # Initialize agent REST API
        api_config = config.get('api', {}) or {}
        if not args.no_api and api_config.get('enabled', True):
            api_server = start_api(api_config, secrets, control, sensor_manager, relay_manager,
                                   health, log_file=system_config.get('log_file'))
        
        if args.no_gui:
            # Run headless
            run_headless(control, mqtt_client, poll_interval)
        else:
            # Import GUI module (requires display)
            from gui import create_gui
            
            # Start control loop in background thread
            control_thread = threading.Thread(
                target=control_loop,
                args=(control, poll_interval),
                daemon=True
            )
            control_thread.start()
            
            # Create and run GUI
            gui_config = config.get('gui') or {}
            app, window = create_gui(control, health, gui_config.get('idle_return_minutes', 5))

            # Pass MQTT integration to GUI for status monitoring
            if mqtt_client:
                window.set_mqtt_integration(mqtt_client)

            logger.info("GUI started")
            exit_code = app.exec_()
            
            # Signal shutdown
            shutdown_event.set()
            
            sys.exit(exit_code)
            
    except Exception as e:
        logger.exception(f"Fatal error: {e}")
        sys.exit(1)
    
    finally:
        # Cleanup
        logger.info("Shutting down...")
        shutdown_event.set()

        if api_server:
            api_server.stop()

        if control:
            control.shutdown()

        if mqtt_client:
            mqtt_client.disconnect()

        if sensor_manager:
            sensor_manager.shutdown()

        if relay_manager:
            relay_manager.shutdown()

        logger.info("Shutdown complete")


if __name__ == '__main__':
    main()
