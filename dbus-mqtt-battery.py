#!/usr/bin/python3
"""
dbus-mqtt-battery - MQTT to D-Bus Bridge for JBD BMS via ESP32
=============================================================

Receives battery data from ESP32 (ESPHome) via MQTT and publishes to Victron D-Bus.
Fully compatible with Victron GUI v2.

Architecture:
    [JBD BMS] <--BLE--> [ESP32 + ESPHome] <--MQTT--> [This Script] --> D-Bus --> Victron GX

MQTT Topics (from ESPHome with topic_prefix: battery):
    battery/sensor/voltage_bms1/state
    battery/sensor/current_bms1/state
    battery/sensor/soc_bms1/state
    battery/sensor/capacity_remaining_bms1/state
    battery/sensor/voltage_cell1_bms1/state
    battery/sensor/voltage_total/state
    battery/sensor/current_total/state
    ...

Usage:
    ./dbus-mqtt-battery.py --broker 192.168.160.150 --batteries 4
"""

from __future__ import annotations

import json
import logging
import os
import sys
from time import monotonic, sleep, time
from typing import Any

# Add Victron library path
sys.path.insert(
    1,
    os.path.join(
        os.path.dirname(__file__),
        "/opt/victronenergy/dbus-systemcalc-py/ext/velib_python",
    ),
)

# Add the bundled runtime package path
sys.path.insert(
    2,
    os.path.join(
        os.path.dirname(__file__),
        "dbus_mqtt_battery",
    ),
)

# Import bundled D-Bus helpers
from vedbus import VeDbusService

# Import service-specific components from local package
from dbus_mqtt_battery import (
    DVCC_CELLS_PER_BMS,
    PATH_DC_CURRENT,
    PATH_DC_POWER,
    PATH_DC_VOLTAGE,
    PATH_TIME_TO_GO,
    POLL_INTERVAL_MS,
    STALE_TIMEOUT,
    VERSION,
    Config,
    MqttBatteryClient,
    create_poll_function,
    get_bus,
    load_config,
    register_signal_handlers,
    run_main_loop,
    setup_dbus_paths_alarms,
    setup_dbus_paths_common,
    setup_dbus_paths_dc,
    setup_main_loop,
)

# First-party imports (local modules)
from dvcc import (
    DVCC_CELL_MAX_VOLTAGE,
    DVCC_MAX_CHARGE_CURRENT,
    DVCC_MAX_DISCHARGE_CURRENT,
    DVCC_MIN_CHARGE_CURRENT,
    DvccController,
    DvccProfile,
)

# Shared protocol identifiers keep publication and update paths consistent.
DBUS_CAPACITY_PATH = "/Capacity"
DBUS_MIN_CELL_VOLTAGE_PATH = "/System/MinCellVoltage"
DBUS_MAX_CELL_VOLTAGE_PATH = "/System/MaxCellVoltage"
DBUS_VOLTAGE_SUM_PATH = "/Voltages/Sum"
DBUS_VOLTAGE_DIFF_PATH = "/Voltages/Diff"
DBUS_ALLOW_CHARGE_PATH = "/Io/AllowToCharge"
DBUS_ALLOW_DISCHARGE_PATH = "/Io/AllowToDischarge"
DBUS_TELEMETRY_STATE_PATH = "/Info/TelemetryState"
DBUS_TELEMETRY_SOURCE_PATH = "/Info/TelemetrySource"
DBUS_TELEMETRY_PARTIAL_PATH = "/Info/TelemetryPartial"
DBUS_MISSING_DATA_PATH = "/Info/MissingData"
DBUS_DATA_COMPLETE_PATH = "/Info/DataComplete"
DBUS_DATA_AGE_PATH = "/Info/DataAge"
DBUS_LAST_MEASUREMENT_PATH = "/Info/LastMeasurementMonotonic"
DBUS_MAX_CHARGE_CURRENT_PATH = "/Info/MaxChargeCurrent"
DBUS_MAX_DISCHARGE_CURRENT_PATH = "/Info/MaxDischargeCurrent"
CELL_VOLTAGE_FORMAT = "%.3fV"

# Logging setup
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("MqttBattery")

# =============================================================================
# CONFIGURATION
# =============================================================================

DEFAULT_MQTT_BROKER = "localhost"
DEFAULT_MQTT_PORT = 1883


# D-Bus alarm paths (values: 0 = OK, 1 = Warning, 2 = Alarm/Critical)
ALARM_PATH_LOW_SOC = "/Alarms/LowSoc"
ALARM_PATH_LOW_CELL_VOLTAGE = "/Alarms/LowCellVoltage"
ALARM_PATH_HIGH_CELL_VOLTAGE = "/Alarms/HighCellVoltage"
ALARM_PATH_CELL_IMBALANCE = "/Alarms/CellImbalance"
ALARM_PATH_HIGH_TEMPERATURE = "/Alarms/HighTemperature"
ALARM_PATH_LOW_TEMPERATURE = "/Alarms/LowTemperature"
ALARM_PATH_INTERNAL_FAILURE = "/Alarms/InternalFailure"
ALARM_PATH_LOW_VOLTAGE = "/Alarms/LowVoltage"
ALARM_PATH_HIGH_VOLTAGE = "/Alarms/HighVoltage"

# Alias for backward compatibility
CELLS_PER_BMS = DVCC_CELLS_PER_BMS


def _gettext_fmt(fmt: str):
    """Build a gettextcallback rendering values with fmt (e.g. "%.1fAh"); empty when falsy."""
    return lambda _a, x: (fmt % x) if x else ""


# =============================================================================
# D-BUS SERVICE
# =============================================================================


class DbusAggregateService:
    """D-Bus service for aggregate battery (GUI v2 compatible)"""

    def __init__(
        self,
        mqtt_client: MqttBatteryClient,
        device_instance: int = 512,
        service_suffix: str = "mqtt_chain",
        product_name: str = "JBD Battery Chain",
        config: Config | None = None,
    ):
        self.mqtt = mqtt_client
        self.device_instance = device_instance
        self.product_name = product_name
        self.config = config if config is not None else Config()
        if mqtt_client.topology and mqtt_client.topology.output != "managed":
            raise ValueError("offline topology cannot register a D-Bus battery service")
        if mqtt_client.topology:
            from dataclasses import replace

            profile = mqtt_client.topology.protection_profile
            if profile is None:
                raise ValueError("managed topology requires an explicit protection profile")
            self.config = replace(
                self.config,
                battery=replace(
                    self.config.battery,
                    alarm_low_cell_critical=profile.discharge_cell_cutoff,
                    alarm_low_cell_voltage=profile.discharge_cell_start_limit,
                    alarm_high_cell_critical=profile.cell_cutoff,
                    alarm_high_cell_voltage=profile.cell_near_full,
                    alarm_cell_imbalance=profile.imbalance_aggressive,
                    alarm_low_temp=profile.temp_full_current_min,
                    alarm_low_temp_critical=profile.temp_stop_charge,
                    alarm_high_temp=profile.temp_full_current_max,
                    alarm_high_temp_critical=profile.temp_stop_charge_high,
                ),
            )

        # Initialize DVCC controller for dynamic current limiting
        total_cells = mqtt_client.total_cells
        self.dvcc = DvccController(
            total_cells,
            mqtt_client.battery_count,
            profile=mqtt_client.topology.protection_profile if mqtt_client.topology else None,
        )
        self._control_profile = (
            mqtt_client.topology.protection_profile if mqtt_client.topology else None
        )
        self.dvcc_log_interval = 30  # Log DVCC status every N seconds
        self.last_dvcc_log = 0.0
        self._soc_alarm_log_state: int | None = None
        self._soc_alarm_log_time = 0.0
        self._comm_alarm_active = False  # For log-on-transition of CommunicationError
        self._has_ready_data = False
        self._previous_limits: tuple[float, float] | None = None

        service_name = f"com.victronenergy.battery.{service_suffix}"
        self._dbusservice = VeDbusService(service_name, get_bus(), register=False)

        self._setup_paths()
        # Prepare the first truthful snapshot before announcing the service.
        # A restart with ready data must not briefly advertise a zero DCL.
        self.update()
        self._dbusservice.register()
        logger.info("D-Bus service registered: %s", service_name)
        logger.info(
            "DVCC enabled: %d cells, CVL=%.1fV, CCL max=%sA, DCL max=%sA",
            total_cells,
            (
                self._control_profile.cell_max_voltage
                if self._control_profile
                else DVCC_CELL_MAX_VOLTAGE
            )
            * total_cells,
            self._control_profile.max_charge_current
            if self._control_profile
            else DVCC_MAX_CHARGE_CURRENT,
            self._control_profile.max_discharge_current
            if self._control_profile
            else DVCC_MAX_DISCHARGE_CURRENT,
        )

    def _setup_paths(self):
        """Setup D-Bus paths for Victron GUI v2 compatibility"""

        # Common paths (management, device identification)
        setup_dbus_paths_common(
            self._dbusservice,
            process_name=__file__,
            version=VERSION,
            connection="MQTT ESP32",
            device_instance=self.device_instance,
            product_name=self.product_name,
            hardware_version="ESP32 BLE Proxy",
        )

        # DC measurements
        setup_dbus_paths_dc(self._dbusservice, include_formats=True)

        # State of charge
        self._dbusservice.add_path("/Soc", None, writeable=True)
        self._dbusservice.add_path(
            DBUS_CAPACITY_PATH,
            None,
            writeable=True,
            gettextcallback=_gettext_fmt("%.1fAh"),
        )
        self._dbusservice.add_path(
            "/InstalledCapacity",
            None,
            writeable=True,
            gettextcallback=_gettext_fmt("%.0fAh"),
        )
        self._dbusservice.add_path(
            "/ConsumedAmphours",
            None,
            writeable=True,
            gettextcallback=_gettext_fmt("%.1fAh"),
        )

        # Battery system configuration (GUI v2 System menu)
        self._dbusservice.add_path("/System/NrOfBatteries", self.mqtt.battery_count, writeable=True)
        self._dbusservice.add_path("/System/BatteriesParallel", 1, writeable=True)
        self._dbusservice.add_path(
            "/System/BatteriesSeries", self.mqtt.battery_count, writeable=True
        )
        self._dbusservice.add_path(
            "/System/NrOfCellsPerBattery", self.mqtt.uniform_cells_per_bms, writeable=True
        )

        # Cell voltages (GUI v2)
        self._dbusservice.add_path(
            DBUS_MIN_CELL_VOLTAGE_PATH,
            None,
            writeable=True,
            gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
        )
        self._dbusservice.add_path("/System/MinVoltageCellId", None, writeable=True)
        self._dbusservice.add_path(
            DBUS_MAX_CELL_VOLTAGE_PATH,
            None,
            writeable=True,
            gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
        )
        self._dbusservice.add_path("/System/MaxVoltageCellId", None, writeable=True)
        self._dbusservice.add_path(
            DBUS_VOLTAGE_SUM_PATH,
            None,
            writeable=True,
            gettextcallback=_gettext_fmt("%.2fV"),
        )
        self._dbusservice.add_path(
            DBUS_VOLTAGE_DIFF_PATH,
            None,
            writeable=True,
            gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
        )

        # Individual cell voltages for GUI v2
        # Total cells = battery_count × cells_per_battery
        total_cells = self.mqtt.total_cells

        # Add /System/NrOfCells - required for GUI v2 to know how many cells to display
        self._dbusservice.add_path("/System/NrOfCells", total_cells, writeable=True)

        # GUI v2 standard paths: /Cell/{i}/Voltage (0-indexed)
        for i in range(total_cells):
            self._dbusservice.add_path(
                f"/Cell/{i}/Voltage",
                None,
                writeable=True,
                gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
            )
            # Balancing status per cell (for color coding in GUI)
            self._dbusservice.add_path(f"/Cell/{i}/Balance", None, writeable=True)

        # Legacy paths for backward compatibility (dbus-serialbattery format: /Voltages/Cell1..CellN)
        for i in range(1, total_cells + 1):
            self._dbusservice.add_path(
                f"/Voltages/Cell{i}",
                None,
                writeable=True,
                gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
            )
            self._dbusservice.add_path(f"/Balances/Cell{i}", None, writeable=True)

        # Temperature sensors (dbus-serialbattery format)
        # Temperature1..4 = individual battery temperatures
        # Note: /Dc/0/Temperature is already added above
        temperature_slots = self.mqtt.battery_count if self.mqtt.topology else 4
        for i in range(1, temperature_slots + 1):
            self._dbusservice.add_path(f"/System/Temperature{i}", None, writeable=True)
            self._dbusservice.add_path(f"/System/Temperature{i}Name", f"BMS {i}", writeable=True)
        self._dbusservice.add_path("/System/MOSTemperature", None, writeable=True)
        if self.mqtt.topology:
            self._dbusservice.add_path("/Info/TopologyId", self.mqtt.topology.id)
            self._dbusservice.add_path("/Info/TelemetrySchema", self.mqtt.topology.telemetry_schema)
            for slot, member in enumerate(self.mqtt.topology.members, 1):
                self._dbusservice.add_path(f"/Members/{slot}/BmsId", member.bms_id)
                self._dbusservice.add_path(f"/Members/{slot}/CellCount", member.cells)
                self._dbusservice.add_path(
                    f"/Members/{slot}/CellOffset", self.mqtt.topology.cell_offsets[slot - 1]
                )

        # Min/Max temperature with IDs
        self._dbusservice.add_path("/System/MinCellTemperature", None, writeable=True)
        self._dbusservice.add_path("/System/MinTemperatureCellId", None, writeable=True)
        self._dbusservice.add_path("/System/MaxCellTemperature", None, writeable=True)
        self._dbusservice.add_path("/System/MaxTemperatureCellId", None, writeable=True)

        # Battery modules
        self._dbusservice.add_path("/System/NrOfModulesOnline", None, writeable=True)
        self._dbusservice.add_path("/System/NrOfModulesOffline", None, writeable=True)
        self._dbusservice.add_path("/System/NrOfModulesBlockingCharge", None, writeable=True)
        self._dbusservice.add_path("/System/NrOfModulesBlockingDischarge", None, writeable=True)

        # History
        self._dbusservice.add_path("/History/ChargeCycles", None, writeable=True)
        self._dbusservice.add_path(PATH_TIME_TO_GO, None, writeable=True)

        # Never announce a controlling BMS (non-null CVL) before the first
        # complete physical snapshot. No synthetic bootstrap permissions.
        self._dbusservice.add_path(
            DBUS_MAX_CHARGE_CURRENT_PATH,
            0.0,
            writeable=True,
            gettextcallback=_gettext_fmt("%.1fA"),
        )
        self._dbusservice.add_path(
            DBUS_MAX_DISCHARGE_CURRENT_PATH,
            0.0,
            writeable=True,
            gettextcallback=_gettext_fmt("%.1fA"),
        )
        self._dbusservice.add_path(
            "/Info/MaxChargeVoltage",
            None,
            writeable=True,
            gettextcallback=_gettext_fmt("%.2fV"),
        )
        self._dbusservice.add_path(
            "/Info/MaxChargeCellVoltage",
            None,
            writeable=True,
            gettextcallback=_gettext_fmt(CELL_VOLTAGE_FORMAT),
        )

        # IO
        self._dbusservice.add_path(DBUS_ALLOW_CHARGE_PATH, 0, writeable=True)
        self._dbusservice.add_path(DBUS_ALLOW_DISCHARGE_PATH, 0, writeable=True)
        self._dbusservice.add_path("/Io/AllowToBalance", 0, writeable=True)

        # Alarms
        setup_dbus_paths_alarms(self._dbusservice)

        # Reliability: stale data indicator (0=fresh, 1=stale)
        self._dbusservice.add_path("/System/StaleData", 0, writeable=True)
        self._dbusservice.add_path(DBUS_TELEMETRY_STATE_PATH, "INITIALIZING")
        self._dbusservice.add_path(DBUS_TELEMETRY_SOURCE_PATH, self.mqtt.telemetry_source)
        self._dbusservice.add_path(DBUS_TELEMETRY_PARTIAL_PATH, 0)
        self._dbusservice.add_path(DBUS_MISSING_DATA_PATH, "")
        self._dbusservice.add_path(DBUS_DATA_COMPLETE_PATH, 0)
        self._dbusservice.add_path(DBUS_DATA_AGE_PATH, None)
        self._dbusservice.add_path("/Info/DataTimeout", float(STALE_TIMEOUT))
        self._dbusservice.add_path(DBUS_LAST_MEASUREMENT_PATH, None)

    def _set_communication_error(self, stale: bool) -> None:
        """Update /Alarms/CommunicationError and /System/StaleData from MQTT freshness."""
        alarm = 0
        if stale:
            alarm = 2 if self._has_ready_data else 1
        self._dbusservice["/Alarms/CommunicationError"] = alarm
        self._dbusservice["/System/StaleData"] = 1 if stale else 0
        if stale != self._comm_alarm_active:
            self._comm_alarm_active = stale
            if stale:
                if self._has_ready_data:
                    logger.error(
                        "ALARM: BMS telemetry is missing, offline or older than %ss", STALE_TIMEOUT
                    )
                else:
                    logger.info(
                        "Waiting for first complete live BMS snapshot; discharge remains blocked"
                    )
            else:
                logger.info("All configured BMS telemetry is fresh, CommunicationError cleared")

    def _update_module_status(self, data: dict[str, Any] | None) -> None:
        """Publish counts from the same snapshot used for charge permissions."""
        counts = data or {
            "modules_online": 0,
            "modules_offline": self.mqtt.battery_count,
            "modules_blocking_charge": self.mqtt.battery_count,
            "modules_blocking_discharge": self.mqtt.battery_count,
        }
        for suffix, key in (
            ("Online", "modules_online"),
            ("Offline", "modules_offline"),
            ("BlockingCharge", "modules_blocking_charge"),
            ("BlockingDischarge", "modules_blocking_discharge"),
        ):
            self._dbusservice[f"/System/NrOfModules{suffix}"] = counts[key]

    def _set_unavailable(self, data: dict[str, Any] | None) -> None:
        """Fail closed until the entire configured series chain is fresh."""
        self._dbusservice["/Connected"] = 0
        self._set_communication_error(True)
        self._dbusservice[ALARM_PATH_INTERNAL_FAILURE] = 2 if self._has_ready_data else 0
        self._dbusservice[DBUS_TELEMETRY_STATE_PATH] = (
            "STALE" if self._has_ready_data else "INITIALIZING"
        )
        self._dbusservice[DBUS_TELEMETRY_SOURCE_PATH] = self.mqtt.telemetry_source
        self._dbusservice[DBUS_TELEMETRY_PARTIAL_PATH] = int(self.mqtt.telemetry_partial)
        self._dbusservice[DBUS_MISSING_DATA_PATH] = (
            data["missing_data"] if data else self.mqtt.missing_data_reason()
        )
        self._dbusservice[DBUS_DATA_COMPLETE_PATH] = 0
        self._dbusservice[DBUS_DATA_AGE_PATH] = None
        self._dbusservice[DBUS_LAST_MEASUREMENT_PATH] = None
        if self._has_ready_data:
            self._previous_limits = (0.0, 0.0)
        self._update_module_status(data)
        for path in (
            DBUS_ALLOW_CHARGE_PATH,
            DBUS_ALLOW_DISCHARGE_PATH,
            DBUS_MAX_CHARGE_CURRENT_PATH,
            DBUS_MAX_DISCHARGE_CURRENT_PATH,
        ):
            self._dbusservice[path] = 0
        for path in (
            PATH_DC_VOLTAGE,
            PATH_DC_CURRENT,
            PATH_DC_POWER,
            "/Dc/0/Temperature",
            "/Soc",
            DBUS_CAPACITY_PATH,
            PATH_TIME_TO_GO,
            DBUS_MIN_CELL_VOLTAGE_PATH,
            DBUS_MAX_CELL_VOLTAGE_PATH,
            DBUS_VOLTAGE_SUM_PATH,
            DBUS_VOLTAGE_DIFF_PATH,
        ):
            self._dbusservice[path] = None
        for index in range(self.mqtt.total_cells):
            self._dbusservice[f"/Cell/{index}/Voltage"] = None
            self._dbusservice[f"/Voltages/Cell{index + 1}"] = None

    def update(self):
        """Publish one consistent measurement/permission change notification."""
        publisher = self._dbusservice
        with publisher as transaction:
            self._dbusservice = transaction
            try:
                self._publish_snapshot(self.mqtt.get_aggregate_data())
            except Exception:
                # Even a failed calculation must not leave prior permissions
                # paired with partially updated measurements.
                self._set_unavailable(None)
                raise
            finally:
                self._dbusservice = publisher

    def _publish_snapshot(self, data: dict[str, Any] | None) -> None:
        if not data or not data["data_complete"]:
            self._set_unavailable(data)
            return

        self._has_ready_data = True
        self._dbusservice["/Connected"] = 1
        self._dbusservice[DBUS_TELEMETRY_SOURCE_PATH] = data["telemetry_source"]
        self._dbusservice[DBUS_TELEMETRY_PARTIAL_PATH] = int(data["telemetry_partial"])
        self._dbusservice[DBUS_MISSING_DATA_PATH] = data["missing_data"]
        self._dbusservice[DBUS_DATA_COMPLETE_PATH] = 1
        self._dbusservice[DBUS_DATA_AGE_PATH] = max(0.0, monotonic() - data["oldest_sample_time"])
        self._dbusservice[DBUS_LAST_MEASUREMENT_PATH] = data["oldest_sample_time"]

        self._set_communication_error(False)

        # DC measurements
        self._dbusservice[PATH_DC_VOLTAGE] = round(data["voltage"], 2)
        self._dbusservice[PATH_DC_CURRENT] = round(data["current"], 2)
        self._dbusservice[PATH_DC_POWER] = round(data["power"], 0)
        self._dbusservice["/Dc/0/Temperature"] = round(data["temperature"], 1)

        # State of charge
        self._dbusservice["/Soc"] = round(data["soc"], 1)
        self._dbusservice[DBUS_CAPACITY_PATH] = (
            round(data["capacity"], 1) if data["capacity"] is not None else None
        )
        if data.get("capacity_full") and data["capacity_full"] > 0:
            self._dbusservice["/InstalledCapacity"] = round(data["capacity_full"], 0)

        self._update_time_to_go(data)

        # Cell voltages with IDs
        self._dbusservice["/System/NrOfCellsPerBattery"] = self.mqtt.uniform_cells_per_bms
        self._update_cell_voltages(data)

        # Per-battery temperatures plus min/max with IDs
        self._update_temperature_paths(data)

        # Modules status
        self._update_module_status(data)

        # History
        self._dbusservice["/History/ChargeCycles"] = data["cycles"]

        # Charge/discharge control
        self._dbusservice[DBUS_ALLOW_CHARGE_PATH] = 1 if data["allow_charge"] else 0
        self._dbusservice[DBUS_ALLOW_DISCHARGE_PATH] = 1 if data["allow_discharge"] else 0

        # Update alarms based on data
        self._update_alarms(data)

        # DVCC: Dynamic Voltage and Current Control
        # Calculate and publish CCL/DCL/CVL for Victron to use
        self._update_dvcc(data)
        self._apply_partial_frame_limits(data)

    def _apply_partial_frame_limits(self, data: dict[str, Any]) -> None:
        """Publish limits and state without relaxing a partial frame's protection."""
        # A partial round can tighten limits from newly observed protections,
        # but cannot lift a previously published block or reduced current limit.
        limit_paths = (DBUS_MAX_CHARGE_CURRENT_PATH, DBUS_MAX_DISCHARGE_CURRENT_PATH)
        if data["telemetry_partial"] and self._previous_limits is not None:
            for path, previous in zip(limit_paths, self._previous_limits):
                self._dbusservice[path] = min(self._dbusservice[path], previous)
        self._previous_limits = tuple(self._dbusservice[path] for path in limit_paths)
        if self._control_profile is None or data["telemetry_partial"]:
            # Keep the legacy partial-frame hold and published-limit feedback.
            self.dvcc.last_ccl, self.dvcc.last_dcl = self._previous_limits
        # Complete explicit frames keep the controller's unrounded state so
        # recovery increments smaller than 0.1 A accumulate over several polls.
        for path, limit in zip(
            (DBUS_ALLOW_CHARGE_PATH, DBUS_ALLOW_DISCHARGE_PATH), self._previous_limits
        ):
            if limit == 0:
                self._dbusservice[path] = 0
        if (
            self._dbusservice[DBUS_MAX_CHARGE_CURRENT_PATH] == 0
            or self._dbusservice[DBUS_MAX_DISCHARGE_CURRENT_PATH] == 0
        ):
            telemetry_state = "PROTECTION"
        elif data["telemetry_partial"]:
            telemetry_state = "DEGRADED"
        else:
            telemetry_state = "READY"
        self._dbusservice[DBUS_TELEMETRY_STATE_PATH] = telemetry_state

    def _update_time_to_go(self, data: dict[str, Any]) -> None:
        """Compute and publish estimated time-to-go (in seconds)."""
        current = data["current"]
        capacity = data["capacity"]
        capacity_full = data.get("capacity_full", 0)
        if capacity is None:
            self._dbusservice[PATH_TIME_TO_GO] = None
            return

        # Sanity check: capacity_full should be reasonable (< 10x remaining capacity)
        if not self.mqtt.topology and (capacity_full > capacity * 10 or capacity_full < capacity):
            capacity_full = capacity * 100 / max(10, data["soc"])

        if current < -0.5 and capacity > 0:
            # Discharging: time = remaining capacity / discharge current
            hours = capacity / abs(current)
            # Cap at 7 days max
            self._dbusservice[PATH_TIME_TO_GO] = min(int(hours * 3600), 7 * 24 * 3600)
        elif current > 0.5 and capacity_full > capacity:
            # Charging: time = (full - remaining) / charge current
            hours = (capacity_full - capacity) / current
            # Cap at 7 days max
            self._dbusservice[PATH_TIME_TO_GO] = min(int(hours * 3600), 7 * 24 * 3600)
        else:
            # Idle or very low current - no meaningful time-to-go
            self._dbusservice[PATH_TIME_TO_GO] = None

    def _update_cell_voltages(self, data: dict[str, Any]) -> None:
        """Publish min/max cell info and per-cell voltages for GUI v2."""
        if data["min_cell"] is not None:
            self._dbusservice[DBUS_MIN_CELL_VOLTAGE_PATH] = round(data["min_cell"], 3)
            self._dbusservice["/System/MinVoltageCellId"] = data.get("min_cell_id", 1)
        if data["max_cell"] is not None:
            self._dbusservice[DBUS_MAX_CELL_VOLTAGE_PATH] = round(data["max_cell"], 3)
            self._dbusservice["/System/MaxVoltageCellId"] = data.get("max_cell_id", 1)
        if data["min_cell"] and data["max_cell"]:
            self._dbusservice[DBUS_VOLTAGE_SUM_PATH] = round(data["voltage"], 2)
            self._dbusservice[DBUS_VOLTAGE_DIFF_PATH] = round(
                data["max_cell"] - data["min_cell"], 3
            )

        # Update individual cell voltages for GUI v2
        all_cells = data.get("all_cells", [])
        total_cells = self.mqtt.total_cells

        # Update /System/NrOfCells
        self._dbusservice["/System/NrOfCells"] = total_cells

        for cell_id, voltage in all_cells:
            # cell_id is 1-indexed from get_aggregate_data
            # Convert to 0-indexed for /Cell/{i}/Voltage
            cell_idx_0 = cell_id - 1

            if 0 <= cell_idx_0 < total_cells:
                voltage_rounded = round(voltage, 3)
                try:
                    # GUI v2 standard path (0-indexed)
                    self._dbusservice[f"/Cell/{cell_idx_0}/Voltage"] = voltage_rounded
                    self._dbusservice[f"/Cell/{cell_idx_0}/Balance"] = 0

                    # Legacy path for backward compatibility (1-indexed)
                    self._dbusservice[f"/Voltages/Cell{cell_id}"] = voltage_rounded
                    self._dbusservice[f"/Balances/Cell{cell_id}"] = 0
                except (KeyError, TypeError, ValueError):
                    logger.debug("Failed to write cell voltage to D-Bus for cell %d", cell_id)

    def _update_temperature_paths(self, data: dict[str, Any]) -> None:
        """Publish per-battery temperatures plus min/max with IDs."""
        temps = data.get("temperatures", {})
        for bms_id, temp in temps.items():
            if temp is not None:
                try:
                    self._dbusservice[f"/System/Temperature{bms_id}"] = round(temp, 1)
                except (KeyError, TypeError, ValueError):
                    logger.debug("Failed to write temperature to D-Bus for BMS %d", bms_id)

        # Temperature with IDs
        if data.get("min_temp") is not None:
            self._dbusservice["/System/MinCellTemperature"] = round(data["min_temp"], 1)
            # None when temps_per_bms is undersized (IDs withheld); never invent an ID.
            self._dbusservice["/System/MinTemperatureCellId"] = data.get("min_temp_id")
        if data.get("max_temp") is not None:
            self._dbusservice["/System/MaxCellTemperature"] = round(data["max_temp"], 1)
            self._dbusservice["/System/MaxTemperatureCellId"] = data.get("max_temp_id")

    def _update_soc_alarm(self, data: dict[str, Any]):
        """Publish every sample; log transitions and a two-minute reminder.

        The displayed /Soc is a high percentile, but a low member must still
        raise the alarm because it limits the usable series string.
        """
        soc = data.get("soc_min", data.get("soc", 100))
        if soc <= self.config.battery.alarm_low_soc_critical:
            severity = 2
        elif soc <= self.config.battery.alarm_low_soc:
            severity = 1
        else:
            severity = 0
        self._dbusservice[ALARM_PATH_LOW_SOC] = severity
        now = time()
        previous = getattr(self, "_soc_alarm_log_state", None)
        last_log = getattr(self, "_soc_alarm_log_time", 0.0)
        if severity != previous or (severity and now - last_log >= 120):
            if severity:
                logger.warning("%s: Low SoC (%s%%)", "ALARM" if severity == 2 else "WARNING", soc)
            elif previous:
                logger.info("Low SoC alarm cleared (%s%%)", soc)
            self._soc_alarm_log_time = now
        self._soc_alarm_log_state = severity

    def _update_low_cell_voltage_alarm(self, min_cell, min_cell_id):
        """Update low cell voltage alarm."""
        if min_cell is None:
            return
        if min_cell <= self.config.battery.alarm_low_cell_critical:
            self._dbusservice[ALARM_PATH_LOW_CELL_VOLTAGE] = 2
            logger.warning(
                "ALARM: Critical Low Cell Voltage (%.3fV, Cell %s)",
                min_cell,
                min_cell_id,
            )
        elif min_cell <= self.config.battery.alarm_low_cell_voltage:
            self._dbusservice[ALARM_PATH_LOW_CELL_VOLTAGE] = 1
            logger.warning(
                "WARNING: Low Cell Voltage (%.3fV, Cell %s)",
                min_cell,
                min_cell_id,
            )
        else:
            self._dbusservice[ALARM_PATH_LOW_CELL_VOLTAGE] = 0

    def _update_high_cell_voltage_alarm(self, max_cell, max_cell_id):
        """Update high cell voltage alarm."""
        if max_cell is None:
            return
        if max_cell >= self.config.battery.alarm_high_cell_critical:
            self._dbusservice[ALARM_PATH_HIGH_CELL_VOLTAGE] = 2
            logger.warning(
                "ALARM: Critical High Cell Voltage (%.3fV, Cell %s)",
                max_cell,
                max_cell_id,
            )
        elif max_cell >= self.config.battery.alarm_high_cell_voltage:
            self._dbusservice[ALARM_PATH_HIGH_CELL_VOLTAGE] = 1
            logger.warning(
                "WARNING: High Cell Voltage (%.3fV, Cell %s)",
                max_cell,
                max_cell_id,
            )
        else:
            self._dbusservice[ALARM_PATH_HIGH_CELL_VOLTAGE] = 0

    def _update_cell_imbalance_alarm(self, min_cell, max_cell):
        """Update cell imbalance alarm."""
        if min_cell is None or max_cell is None:
            return
        diff = max_cell - min_cell
        critical = (
            self._control_profile.imbalance_critical
            if self._control_profile
            else self.config.battery.alarm_cell_imbalance * 2
        )
        if diff >= critical:
            self._dbusservice[ALARM_PATH_CELL_IMBALANCE] = 2
            logger.warning("ALARM: High Cell Imbalance (%.3fV)", diff)
        elif diff >= self.config.battery.alarm_cell_imbalance:
            self._dbusservice[ALARM_PATH_CELL_IMBALANCE] = 1
        else:
            self._dbusservice[ALARM_PATH_CELL_IMBALANCE] = 0

    def _update_temperature_alarms(self, data: dict[str, Any]):
        """Update high/low temperature alarms."""
        max_temp = data.get("max_temp", 25)
        min_temp = data.get("min_temp", 25)

        if max_temp >= self.config.battery.alarm_high_temp_critical:
            self._dbusservice[ALARM_PATH_HIGH_TEMPERATURE] = 2
            logger.warning("ALARM: Critical High Temperature (%s°C)", max_temp)
        elif max_temp >= self.config.battery.alarm_high_temp:
            self._dbusservice[ALARM_PATH_HIGH_TEMPERATURE] = 1
            logger.warning("WARNING: High Temperature (%s°C)", max_temp)
        else:
            self._dbusservice[ALARM_PATH_HIGH_TEMPERATURE] = 0

        if min_temp <= self.config.battery.alarm_low_temp_critical:
            self._dbusservice[ALARM_PATH_LOW_TEMPERATURE] = 2
            logger.warning("ALARM: Critical Low Temperature (%s°C)", min_temp)
        elif min_temp <= self.config.battery.alarm_low_temp:
            self._dbusservice[ALARM_PATH_LOW_TEMPERATURE] = 1
            logger.warning("WARNING: Low Temperature (%s°C)", min_temp)
        else:
            self._dbusservice[ALARM_PATH_LOW_TEMPERATURE] = 0

    def _update_internal_failure_alarm(self, data: dict[str, Any]):
        """Update BMS protection / internal failure alarm.

        Triggered when discharging is blocked but should be discharging,
        indicating the BMS has entered protection mode.
        """
        modules_blocking = data.get("modules_blocking_discharge", 0)
        modules_offline = data.get("modules_offline", 0)

        if modules_offline > 0:
            # Some modules are offline - critical alarm
            self._dbusservice[ALARM_PATH_INTERNAL_FAILURE] = 2
            logger.warning("ALARM: %d module(s) OFFLINE!", modules_offline)
        elif modules_blocking > 0:
            # Some modules are blocking discharge - warning
            self._dbusservice[ALARM_PATH_INTERNAL_FAILURE] = 1
            logger.warning(
                "WARNING: %d module(s) blocking discharge (BMS protection active)",
                modules_blocking,
            )
        else:
            self._dbusservice[ALARM_PATH_INTERNAL_FAILURE] = 0

    def _update_voltage_alarms(self, data: dict[str, Any]):
        """Update low/high aggregate voltage alarms."""
        voltage = data.get("voltage", 0)
        if voltage <= 0:
            return

        cell_count = data.get("cell_count", 16)
        if self.mqtt.topology:
            profile = self.mqtt.topology.protection_profile
            if profile is None:
                raise ValueError("managed topology requires an explicit protection profile")
            self._apply_profile_voltage_alarms(voltage, cell_count, profile)
            return
        self._apply_legacy_voltage_alarms(voltage, cell_count)

    def _apply_profile_voltage_alarms(
        self, voltage: float, cell_count: int, profile: DvccProfile
    ) -> None:
        """Apply the commissioned protection thresholds to both voltage alarms."""
        if voltage <= cell_count * profile.discharge_cell_cutoff:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 2
        elif voltage <= cell_count * profile.discharge_cell_start_limit:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 1
        else:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 0
        if voltage >= cell_count * profile.cell_cutoff:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 2
        elif voltage >= cell_count * profile.cell_near_full:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 1
        else:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 0

    def _apply_legacy_voltage_alarms(self, voltage: float, cell_count: int) -> None:
        """Apply LiFePO4 heuristic thresholds when no profile is configured."""
        expected_nominal = cell_count * 3.2  # LiFePO4 nominal
        expected_min = cell_count * 2.8
        expected_max = cell_count * 3.65

        if voltage <= expected_min:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 2
        elif voltage <= expected_nominal * 0.9:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 1
        else:
            self._dbusservice[ALARM_PATH_LOW_VOLTAGE] = 0

        if voltage >= expected_max:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 2
        elif voltage >= expected_nominal * 1.1:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 1
        else:
            self._dbusservice[ALARM_PATH_HIGH_VOLTAGE] = 0

    def _update_alarms(self, data: dict[str, Any]):
        """Update alarm states based on battery data.

        Alarm values: 0 = OK, 1 = Warning, 2 = Alarm/Critical
        """
        min_cell = data.get("min_cell")
        max_cell = data.get("max_cell")

        self._update_soc_alarm(data)
        self._update_low_cell_voltage_alarm(min_cell, data.get("min_cell_id", "?"))
        self._update_high_cell_voltage_alarm(max_cell, data.get("max_cell_id", "?"))
        self._update_cell_imbalance_alarm(min_cell, max_cell)
        self._update_temperature_alarms(data)
        self._update_internal_failure_alarm(data)
        self._update_voltage_alarms(data)

    def _update_dvcc(self, data: dict[str, Any]):
        """
        Update DVCC (Dynamic Voltage and Current Control) values.

        This is the critical function that tells Victron how much current
        the battery can accept. When a cell voltage is high, we reduce CCL
        to give balancers time to work and prevent BMS emergency cutoff.

        Victron MPPT/Inverter will respect these limits when DVCC is enabled
        in the GX device settings.
        """
        # Calculate DVCC parameters. The SOC taper deliberately keeps using the
        # weakest member even though /Soc displays the high percentile.
        dvcc = self.dvcc.calculate({**data, "soc": data.get("soc_min", data.get("soc"))})

        ccl = dvcc["ccl"]
        dcl = dvcc["dcl"]
        cvl = dvcc["cvl"]
        ccl_reason = dvcc["ccl_reason"]
        # dcl_reason is intentionally not used
        _ = dvcc["dcl_reason"]
        max_cell = dvcc.get("max_cell_voltage")
        max_cell_id = dvcc.get("max_cell_id")
        cell_delta = dvcc.get("cell_delta")

        # Update D-Bus values for Victron DVCC
        self._dbusservice[DBUS_MAX_CHARGE_CURRENT_PATH] = ccl
        self._dbusservice[DBUS_MAX_DISCHARGE_CURRENT_PATH] = dcl
        self._dbusservice["/Info/MaxChargeVoltage"] = cvl

        # Update max cell voltage for reference
        if max_cell is not None:
            self._dbusservice["/Info/MaxChargeCellVoltage"] = round(max_cell, 3)

        # Log DVCC status periodically or on significant changes
        now = time()
        should_log = False
        maximum = (
            self._control_profile.max_charge_current
            if self._control_profile
            else DVCC_MAX_CHARGE_CURRENT
        )
        is_limiting = ccl < maximum * 0.9

        # Log when heavily limited; otherwise periodic (interval, or 4x interval when not limiting)
        if ccl < maximum * 0.5:
            should_log = True
        else:
            log_interval = self.dvcc_log_interval if is_limiting else self.dvcc_log_interval * 4
            should_log = (now - self.last_dvcc_log) > log_interval

        if should_log:
            self.last_dvcc_log = self._log_dvcc_status(
                now,
                ccl,
                ccl_reason,
                dcl,
                cvl,
                max_cell_id,
                max_cell,
                cell_delta,
            )

        # If CCL is critically low, log warning with cell info
        minimum = (
            self._control_profile.min_charge_current
            if self._control_profile
            else DVCC_MIN_CHARGE_CURRENT
        )
        if ccl <= minimum and ccl_reason not in (
            "normal",
            "soc_ok",
            "temp_ok",
            "balanced",
        ):
            cell_info = (
                f"Cell {max_cell_id}={max_cell:.3f}V"
                if max_cell is not None and max_cell_id is not None
                else ccl_reason
            )
            logger.warning("DVCC: Charge current limited to %.1fA! Reason: %s", ccl, cell_info)

    def _log_dvcc_status(
        self,
        now: float,
        ccl: float,
        ccl_reason: str,
        dcl: float,
        cvl: float,
        max_cell_id: int | None,
        max_cell: float | None,
        cell_delta: float | None,
    ) -> float:
        """Log DVCC status and return updated last_dvcc_log."""
        delta_str = f", Δ={cell_delta:.3f}V" if cell_delta is not None else ""
        cell_info = (
            f"Cell {max_cell_id}={max_cell:.3f}V"
            if max_cell is not None and max_cell_id is not None
            else ""
        )

        maximum = (
            self._control_profile.max_charge_current
            if self._control_profile
            else DVCC_MAX_CHARGE_CURRENT
        )
        if ccl < maximum * 0.5:
            logger.info(
                "DVCC limiting current to %.1fA because of %s%s",
                ccl,
                cell_info,
                delta_str,
            )
        else:
            logger.info(
                "DVCC: CCL=%.1fA (%s), DCL=%.1fA, CVL=%.1fV, %s%s",
                ccl,
                ccl_reason,
                dcl,
                cvl,
                cell_info,
                delta_str,
            )
        return now


# =============================================================================
# MAIN
# =============================================================================


def main():
    """Main entry point for MQTT battery D-Bus service."""
    config, _args = load_config()
    if _args.validate_topology:
        from dataclasses import asdict

        print(json.dumps(asdict(config.topology), indent=2, allow_nan=False))
        return
    if config.topology and config.topology.output == "offline" and not _args.observe_seconds:
        raise SystemExit("offline topology requires --observe-seconds; no D-Bus service registered")

    logger.info("=== dbus-mqtt-battery v%s ===", VERSION)
    logger.info("MQTT Broker: %s:%s", config.mqtt.broker, config.mqtt.port)
    logger.info("Topic prefix: %s", config.mqtt.topic_prefix)
    logger.info(
        "Number of batteries: %s, MQTT BMS index starts at: %s",
        config.battery.count,
        config.battery.bms_first,
    )
    logger.info("D-Bus service: com.victronenergy.battery.%s", config.dbus.service_suffix)

    # Setup D-Bus main loop
    mainloop = setup_main_loop() if not _args.observe_seconds else None

    # Variables for cleanup
    mqtt_client = None

    # Register signal handlers
    if mainloop is not None:
        register_signal_handlers(mainloop)

    # Create MQTT client
    mqtt_client = MqttBatteryClient(
        config.mqtt.broker,
        config.mqtt.port,
        config.battery.count,
        config.mqtt.topic_prefix,
        config.battery.capacity,
        config.battery.bms_first,
        config.battery.cells_per_bms,
        config.battery.temps_per_bms,
        config.mqtt.telemetry_mode,
        local_only=config.mqtt.local_only,
        topology=config.topology,
    )
    if not mqtt_client.connect():
        logger.warning("Failed to connect to MQTT broker")
        sys.exit(1)
    if _args.observe_seconds:
        from dbus_mqtt_battery.observe import observe

        try:
            report = observe(mqtt_client, _args.observe_seconds)
            print(json.dumps(report, indent=2, allow_nan=False))
        finally:
            mqtt_client.disconnect()
        if not report["complete_samples"]:
            raise SystemExit(2)
        return

    # Wait for initial data
    logger.info("Waiting for MQTT data...")

    sleep(5)

    # Create D-Bus service
    dbus_service = DbusAggregateService(
        mqtt_client,
        config.dbus.instance,
        config.dbus.service_suffix,
        config.dbus.product_name,
        config=config,
    )

    # Heartbeat file for watchdog
    heartbeat_file = "/run/dbus-mqtt-battery.alive"

    # Create poll function with GC and heartbeat
    poll_fn = create_poll_function(dbus_service, heartbeat_file)

    # Start polling and run main loop
    run_main_loop(mainloop, POLL_INTERVAL_MS, poll_fn)


if __name__ == "__main__":
    main()
