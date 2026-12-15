"""
Configuration module for dbus-mqtt-battery.

Supports both config file and CLI arguments:
- Config file: /etc/dbus-mqtt-battery.conf, ~/.config/dbus-mqtt-battery.conf, ./config.ini
- CLI args override config file values

Example config file:
    [mqtt]
    broker = 192.168.1.100
    port = 1883
    topic_prefix = battery

    [battery]
    count = 4
    capacity = 280
    cells_per_bms = 4
    temps_per_bms = 2
    ; Must be >= densest per-BMS temperature sensor index (never shrink at runtime).
    bms_first = 1

    [dbus]
    instance = 512
    service_suffix = mqtt_chain
    product_name = JBD Battery Chain
"""

from __future__ import annotations

import argparse
import configparser
import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .topology import ChainTopology

# Version
VERSION = "0.0.0+state"

# Default values
DEFAULT_MQTT_BROKER = "localhost"
DEFAULT_MQTT_PORT = 1883
DEFAULT_BATTERY_COUNT = 4
DEFAULT_INSTALLED_CAPACITY = 280.0
DEFAULT_CELLS_PER_BMS = 4
DEFAULT_TEMPS_PER_BMS = 2
DEFAULT_BMS_FIRST = 1
DEFAULT_DEVICE_INSTANCE = 512
DEFAULT_SERVICE_SUFFIX = "mqtt_chain"
DEFAULT_PRODUCT_NAME = "JBD Battery Chain"
DEFAULT_TOPIC_PREFIX = "battery"

# Alarm thresholds
DEFAULT_ALARM_LOW_SOC = 10  # % - Low state of charge warning
DEFAULT_ALARM_LOW_SOC_CRITICAL = 5  # % - Critical low SoC
DEFAULT_ALARM_LOW_CELL_VOLTAGE = 2.9  # V - Low cell voltage warning
DEFAULT_ALARM_LOW_CELL_CRITICAL = 2.7  # V - Critical low cell voltage
DEFAULT_ALARM_HIGH_CELL_VOLTAGE = 3.55  # V - High cell voltage warning
DEFAULT_ALARM_HIGH_CELL_CRITICAL = 3.65  # V - Critical high cell voltage
DEFAULT_ALARM_CELL_IMBALANCE = 0.1  # V - Cell imbalance warning
DEFAULT_ALARM_HIGH_TEMP = 45  # °C - High temperature warning
DEFAULT_ALARM_HIGH_TEMP_CRITICAL = 55  # °C - Critical high temperature
DEFAULT_ALARM_LOW_TEMP = 0  # °C - Low temperature warning
DEFAULT_ALARM_LOW_TEMP_CRITICAL = -10  # °C - Critical low temperature

# Poll interval (milliseconds)
POLL_INTERVAL_MS = 2000

# Stale data timeout (seconds before data considered stale)
STALE_TIMEOUT = 60

# Cells per BMS module
DVCC_CELLS_PER_BMS = DEFAULT_CELLS_PER_BMS

# Config file search paths
CONFIG_FILE_LOCATIONS = [
    "/etc/dbus-mqtt-battery.conf",
    "/data/dbus-mqtt-battery.conf",
    os.path.expanduser("~/.config/dbus-mqtt-battery.conf"),
    os.path.expanduser("~/.config/dbus-mqtt-battery.ini"),
    "config.ini",
    "dbus-mqtt-battery.ini",
]


@dataclass
class MqttConfig:
    """MQTT connection settings."""

    broker: str = DEFAULT_MQTT_BROKER
    port: int = DEFAULT_MQTT_PORT
    topic_prefix: str = DEFAULT_TOPIC_PREFIX
    telemetry_mode: str = "atomic"
    local_only: bool = False


def local_broker_address(broker: str) -> str:
    """Pin a local-only connection to a numeric loopback address without DNS."""
    if broker.lower() == "localhost":
        return "127.0.0.1"
    try:
        address = ipaddress.ip_address(broker)
    except ValueError as exc:
        raise ValueError("local_only requires localhost or a numeric loopback address") from exc
    if not address.is_loopback:
        raise ValueError("local_only requires localhost or a numeric loopback address")
    return str(address)


@dataclass
class BatteryConfig:
    """Battery-related settings."""

    count: int = DEFAULT_BATTERY_COUNT
    capacity: float = DEFAULT_INSTALLED_CAPACITY
    cells_per_bms: int = DEFAULT_CELLS_PER_BMS
    temps_per_bms: int = DEFAULT_TEMPS_PER_BMS
    bms_first: int = DEFAULT_BMS_FIRST
    alarm_low_soc: int = DEFAULT_ALARM_LOW_SOC
    alarm_low_soc_critical: int = DEFAULT_ALARM_LOW_SOC_CRITICAL
    alarm_low_cell_voltage: float = DEFAULT_ALARM_LOW_CELL_VOLTAGE
    alarm_low_cell_critical: float = DEFAULT_ALARM_LOW_CELL_CRITICAL
    alarm_high_cell_voltage: float = DEFAULT_ALARM_HIGH_CELL_VOLTAGE
    alarm_high_cell_critical: float = DEFAULT_ALARM_HIGH_CELL_CRITICAL
    alarm_cell_imbalance: float = DEFAULT_ALARM_CELL_IMBALANCE
    alarm_high_temp: float = DEFAULT_ALARM_HIGH_TEMP
    alarm_high_temp_critical: float = DEFAULT_ALARM_HIGH_TEMP_CRITICAL
    alarm_low_temp: float = DEFAULT_ALARM_LOW_TEMP
    alarm_low_temp_critical: float = DEFAULT_ALARM_LOW_TEMP_CRITICAL


@dataclass
class DbusConfig:
    """D-Bus service settings."""

    instance: int = DEFAULT_DEVICE_INSTANCE
    service_suffix: str = DEFAULT_SERVICE_SUFFIX
    product_name: str = DEFAULT_PRODUCT_NAME


@dataclass
class Config:
    """Main configuration container."""

    mqtt: MqttConfig = field(default_factory=MqttConfig)
    battery: BatteryConfig = field(default_factory=BatteryConfig)
    dbus: DbusConfig = field(default_factory=DbusConfig)
    topology: ChainTopology | None = None

    def validate(self) -> None:
        """Raise ValueError for configuration that cannot export safe temperature IDs."""
        if self.mqtt.local_only:
            local_broker_address(self.mqtt.broker)
        if self.battery.temps_per_bms < 1:
            raise ValueError("temps_per_bms must be >= 1")
        if self.mqtt.telemetry_mode not in ("atomic", "legacy"):
            raise ValueError("telemetry_mode must be atomic or legacy")

    @classmethod
    def from_file(cls, path: str | Path) -> Config:
        """Load configuration from INI file."""
        config = configparser.ConfigParser()
        config.read(path)

        mqtt = MqttConfig()
        battery = BatteryConfig()
        dbus = DbusConfig()

        if "mqtt" in config:
            mqtt.local_only = config.getboolean("mqtt", "local_only", fallback=mqtt.local_only)
            mqtt.broker = config.get("mqtt", "broker", fallback=mqtt.broker)
            mqtt.port = config.getint("mqtt", "port", fallback=mqtt.port)
            mqtt.topic_prefix = config.get("mqtt", "topic_prefix", fallback=mqtt.topic_prefix)
            mqtt.telemetry_mode = config.get("mqtt", "telemetry_mode", fallback=mqtt.telemetry_mode)

        if "battery" in config:
            battery.count = config.getint("battery", "count", fallback=battery.count)
            battery.capacity = config.getfloat("battery", "capacity", fallback=battery.capacity)
            battery.cells_per_bms = config.getint(
                "battery", "cells_per_bms", fallback=battery.cells_per_bms
            )
            battery.temps_per_bms = config.getint(
                "battery", "temps_per_bms", fallback=battery.temps_per_bms
            )
            battery.bms_first = config.getint("battery", "bms_first", fallback=battery.bms_first)
            battery.alarm_low_soc = config.getint(
                "battery", "alarm_low_soc", fallback=battery.alarm_low_soc
            )
            battery.alarm_low_soc_critical = config.getint(
                "battery", "alarm_low_soc_critical", fallback=battery.alarm_low_soc_critical
            )
            battery.alarm_low_cell_voltage = config.getfloat(
                "battery", "alarm_low_cell_voltage", fallback=battery.alarm_low_cell_voltage
            )
            battery.alarm_low_cell_critical = config.getfloat(
                "battery", "alarm_low_cell_critical", fallback=battery.alarm_low_cell_critical
            )
            battery.alarm_high_cell_voltage = config.getfloat(
                "battery", "alarm_high_cell_voltage", fallback=battery.alarm_high_cell_voltage
            )
            battery.alarm_high_cell_critical = config.getfloat(
                "battery", "alarm_high_cell_critical", fallback=battery.alarm_high_cell_critical
            )
            battery.alarm_cell_imbalance = config.getfloat(
                "battery", "alarm_cell_imbalance", fallback=battery.alarm_cell_imbalance
            )
            battery.alarm_high_temp = config.getint(
                "battery", "alarm_high_temp", fallback=battery.alarm_high_temp
            )
            battery.alarm_high_temp_critical = config.getint(
                "battery", "alarm_high_temp_critical", fallback=battery.alarm_high_temp_critical
            )
            battery.alarm_low_temp = config.getint(
                "battery", "alarm_low_temp", fallback=battery.alarm_low_temp
            )
            battery.alarm_low_temp_critical = config.getint(
                "battery", "alarm_low_temp_critical", fallback=battery.alarm_low_temp_critical
            )

        if "dbus" in config:
            dbus.instance = config.getint("dbus", "instance", fallback=dbus.instance)
            dbus.service_suffix = config.get("dbus", "service_suffix", fallback=dbus.service_suffix)
            dbus.product_name = config.get("dbus", "product_name", fallback=dbus.product_name)

        return cls(mqtt=mqtt, battery=battery, dbus=dbus)

    @classmethod
    def find_and_load_config(cls) -> Config:
        """Find and load config from standard locations."""
        for path in CONFIG_FILE_LOCATIONS:
            if os.path.exists(path):
                return cls.from_file(path)
        return cls()


def create_argument_parser() -> argparse.ArgumentParser:
    """Create argument parser with all CLI options."""
    parser = argparse.ArgumentParser(
        description="MQTT to D-Bus Battery Bridge for Victron",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"dbus-mqtt-battery {VERSION}")
    parser.add_argument(
        "--config",
        "-c",
        type=str,
        help="Path to config file (INI format). CLI args override file values.",
    )
    parser.add_argument("--topology", help="Explicit versioned topology manifest")
    parser.add_argument("--chain", help="Chain ID selected from the topology manifest")
    parser.add_argument(
        "--validate-topology", action="store_true", help="Validate and exit without connecting"
    )
    parser.add_argument(
        "--observe-seconds",
        type=int,
        default=0,
        help="Read MQTT and print diagnostics without registering a D-Bus service",
    )

    # MQTT settings
    mqtt_group = parser.add_argument_group("MQTT settings")
    mqtt_group.add_argument(
        "--broker", default=argparse.SUPPRESS, help="MQTT broker address (default: localhost)"
    )
    mqtt_group.add_argument(
        "--port", type=int, default=argparse.SUPPRESS, help="MQTT broker port (default: 1883)"
    )
    mqtt_group.add_argument(
        "--topic-prefix", default=argparse.SUPPRESS, help="MQTT topic prefix (default: battery)"
    )
    mqtt_group.add_argument(
        "--telemetry-mode",
        choices=("atomic", "legacy"),
        default=argparse.SUPPRESS,
        help="Require coherent producer telemetry (default: atomic); legacy opts into weaker freshness",
    )

    mqtt_group.add_argument(
        "--local-only",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Allow only a numeric loopback broker; localhost is pinned to IPv4 loopback",
    )

    # Battery settings
    battery_group = parser.add_argument_group("Battery settings")
    battery_group.add_argument(
        "--batteries",
        "--count",
        type=int,
        default=argparse.SUPPRESS,
        dest="battery_count",
        help="Number of batteries (default: 4)",
    )
    battery_group.add_argument(
        "--capacity",
        type=float,
        default=argparse.SUPPRESS,
        help="Installed capacity in Ah (default: 280)",
    )
    battery_group.add_argument(
        "--cells-per-bms",
        type=int,
        default=argparse.SUPPRESS,
        help="Number of cells per BMS module (default: 4)",
    )
    battery_group.add_argument(
        "--temps-per-bms",
        type=int,
        default=argparse.SUPPRESS,
        help="Configured temperature-ID stride per BMS (default: 2). Must be >= densest per-BMS sensor index; undersized configs withhold IDs instead of renumbering or emitting collisions.",
    )
    battery_group.add_argument(
        "--bms-first",
        type=int,
        default=argparse.SUPPRESS,
        help="First MQTT BMS index for this chain (default: 1)",
    )
    battery_group.add_argument(
        "--alarm-low-soc",
        type=int,
        default=argparse.SUPPRESS,
        help="Low state of charge warning threshold in percent (default: 10)",
    )
    battery_group.add_argument(
        "--alarm-low-soc-critical",
        type=int,
        default=argparse.SUPPRESS,
        help="Critical low state of charge threshold in percent (default: 5)",
    )
    battery_group.add_argument(
        "--alarm-low-cell-voltage",
        type=float,
        default=argparse.SUPPRESS,
        help="Low cell voltage warning threshold in volts (default: 2.9)",
    )
    battery_group.add_argument(
        "--alarm-low-cell-critical",
        type=float,
        default=argparse.SUPPRESS,
        help="Critical low cell voltage threshold in volts (default: 2.7)",
    )
    battery_group.add_argument(
        "--alarm-high-cell-voltage",
        type=float,
        default=argparse.SUPPRESS,
        help="High cell voltage warning threshold in volts (default: 3.55)",
    )
    battery_group.add_argument(
        "--alarm-high-cell-critical",
        type=float,
        default=argparse.SUPPRESS,
        help="Critical high cell voltage threshold in volts (default: 3.65)",
    )
    battery_group.add_argument(
        "--alarm-cell-imbalance",
        type=float,
        default=argparse.SUPPRESS,
        help="Cell imbalance warning threshold in volts (default: 0.1)",
    )
    battery_group.add_argument(
        "--alarm-high-temp",
        type=int,
        default=argparse.SUPPRESS,
        help="High temperature warning threshold in Celsius (default: 45)",
    )
    battery_group.add_argument(
        "--alarm-high-temp-critical",
        type=int,
        default=argparse.SUPPRESS,
        help="Critical high temperature threshold in Celsius (default: 55)",
    )
    battery_group.add_argument(
        "--alarm-low-temp",
        type=int,
        default=argparse.SUPPRESS,
        help="Low temperature warning threshold in Celsius (default: 0)",
    )
    battery_group.add_argument(
        "--alarm-low-temp-critical",
        type=int,
        default=argparse.SUPPRESS,
        help="Critical low temperature threshold in Celsius (default: -10)",
    )

    # D-Bus settings
    dbus_group = parser.add_argument_group("D-Bus settings")
    dbus_group.add_argument(
        "--instance",
        type=int,
        default=argparse.SUPPRESS,
        help="D-Bus device instance (default: 512)",
    )
    dbus_group.add_argument(
        "--service-suffix",
        default=argparse.SUPPRESS,
        help="D-Bus service suffix (default: mqtt_chain)",
    )
    dbus_group.add_argument(
        "--product-name",
        default=argparse.SUPPRESS,
        help="Product name displayed in GUI (default: JBD Battery Chain)",
    )

    return parser


def _merge_mqtt_args(config: Config, args: argparse.Namespace) -> None:
    """Apply explicitly supplied mqtt overrides in command-line order."""
    if hasattr(args, "local_only"):
        config.mqtt.local_only = args.local_only
    if hasattr(args, "broker"):
        config.mqtt.broker = args.broker
    if hasattr(args, "port"):
        config.mqtt.port = args.port
    if hasattr(args, "topic_prefix"):
        config.mqtt.topic_prefix = args.topic_prefix
    if hasattr(args, "telemetry_mode"):
        config.mqtt.telemetry_mode = args.telemetry_mode


def _merge_battery_args(config: Config, args: argparse.Namespace) -> None:
    """Apply explicitly supplied battery overrides in command-line order."""
    if hasattr(args, "battery_count"):
        config.battery.count = args.battery_count
    if hasattr(args, "capacity"):
        config.battery.capacity = args.capacity
    if hasattr(args, "cells_per_bms"):
        config.battery.cells_per_bms = args.cells_per_bms
    if hasattr(args, "temps_per_bms"):
        config.battery.temps_per_bms = args.temps_per_bms
    if hasattr(args, "bms_first"):
        config.battery.bms_first = args.bms_first


def _merge_alarms_args(config: Config, args: argparse.Namespace) -> None:
    """Apply explicitly supplied alarms overrides in command-line order."""
    if hasattr(args, "alarm_low_soc"):
        config.battery.alarm_low_soc = args.alarm_low_soc
    if hasattr(args, "alarm_low_soc_critical"):
        config.battery.alarm_low_soc_critical = args.alarm_low_soc_critical
    if hasattr(args, "alarm_low_cell_voltage"):
        config.battery.alarm_low_cell_voltage = args.alarm_low_cell_voltage
    if hasattr(args, "alarm_low_cell_critical"):
        config.battery.alarm_low_cell_critical = args.alarm_low_cell_critical
    if hasattr(args, "alarm_high_cell_voltage"):
        config.battery.alarm_high_cell_voltage = args.alarm_high_cell_voltage
    if hasattr(args, "alarm_high_cell_critical"):
        config.battery.alarm_high_cell_critical = args.alarm_high_cell_critical
    if hasattr(args, "alarm_cell_imbalance"):
        config.battery.alarm_cell_imbalance = args.alarm_cell_imbalance
    if hasattr(args, "alarm_high_temp"):
        config.battery.alarm_high_temp = args.alarm_high_temp
    if hasattr(args, "alarm_high_temp_critical"):
        config.battery.alarm_high_temp_critical = args.alarm_high_temp_critical
    if hasattr(args, "alarm_low_temp"):
        config.battery.alarm_low_temp = args.alarm_low_temp
    if hasattr(args, "alarm_low_temp_critical"):
        config.battery.alarm_low_temp_critical = args.alarm_low_temp_critical


def _merge_dbus_args(config: Config, args: argparse.Namespace) -> None:
    """Apply explicitly supplied dbus overrides in command-line order."""
    if hasattr(args, "instance"):
        config.dbus.instance = args.instance
    if hasattr(args, "service_suffix"):
        config.dbus.service_suffix = args.service_suffix
    if hasattr(args, "product_name"):
        config.dbus.product_name = args.product_name


def merge_config_and_args(config: Config, args: argparse.Namespace) -> Config:
    """Merge config file values with CLI arguments (CLI wins)."""
    _merge_mqtt_args(config, args)
    _merge_battery_args(config, args)
    _merge_alarms_args(config, args)
    _merge_dbus_args(config, args)
    config.validate()
    return config


def load_config() -> tuple[Config, argparse.Namespace]:
    """
    Load configuration from file and CLI arguments.

    Returns:
        Tuple of (Config object, parsed args namespace)
    """
    parser = create_argument_parser()
    args = parser.parse_args()

    if args.observe_seconds < 0 or args.observe_seconds > 3600:
        parser.error("--observe-seconds must be between 0 and 3600")
    if (args.chain or args.validate_topology) and not args.topology:
        parser.error("--chain and --validate-topology require --topology")
    if args.topology:
        config = _build_topology_config(parser, args)
        return config, args

    # Load from config file if specified
    if hasattr(args, "config") and args.config:
        config = Config.from_file(args.config)
    else:
        config = Config.find_and_load_config()

    # Apply non-default CLI args (args with SUPPRESS default won't be in namespace if not provided)
    config = merge_config_and_args(config, args)

    return config, args


def _build_topology_config(parser: argparse.ArgumentParser, args: argparse.Namespace) -> Config:
    """Build the self-contained configuration for one explicitly chosen chain."""
    from .topology import load_topology  # optional capability; old path is unchanged

    conflicts = {
        "battery_count",
        "capacity",
        "cells_per_bms",
        "temps_per_bms",
        "bms_first",
        "topic_prefix",
        "telemetry_mode",
        "instance",
        "service_suffix",
        "product_name",
    }
    conflicts.update(name for name in vars(args) if name.startswith("alarm_"))
    if conflicts.intersection(vars(args)):
        parser.error(
            "topology cannot be combined with legacy inventory, identity or alarm overrides"
        )
    # A new manifest is self-contained. Only an explicitly chosen transport
    # INI is read; ambient legacy battery settings cannot leak into it.
    config = Config.from_file(args.config) if args.config else Config()
    config.battery, config.dbus = BatteryConfig(), DbusConfig()
    try:
        chain = load_topology(args.topology, args.chain)
    except (OSError, ValueError, TypeError) as error:
        parser.error(str(error))
    config.topology = chain
    config.mqtt.topic_prefix = chain.topic_prefix
    config.mqtt.telemetry_mode = "atomic"
    config.battery.count = chain.member_count
    config.battery.cells_per_bms = chain.members[0].cells
    config.battery.temps_per_bms = max(member.temperatures for member in chain.members)
    config.battery.bms_first = chain.members[0].bms_id
    config.battery.capacity = chain.installed_capacity or 0.0
    config.dbus.instance = chain.device_instance
    config.dbus.service_suffix = chain.service_suffix
    config.dbus.product_name = chain.product_name
    _merge_mqtt_args(config, args)
    config.validate()
    return config
