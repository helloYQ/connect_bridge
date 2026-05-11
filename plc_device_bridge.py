import argparse
import json
import logging
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


LOG = logging.getLogger("plc_device_bridge")


class ConfigError(ValueError):
    """Raised when config.json is missing required bridge settings."""


def _require_mapping(config: Dict[str, Any], key: str) -> Dict[str, Any]:
    value = config.get(key)
    if not isinstance(value, dict):
        raise ConfigError(f"'{key}' must be an object")
    return value


def _require_list(config: Dict[str, Any], key: str) -> List[Any]:
    value = config.get(key)
    if not isinstance(value, list):
        raise ConfigError(f"'{key}' must be a list")
    return value


def _positive_int(value: Any, name: str) -> int:
    if not isinstance(value, int) or value <= 0:
        raise ConfigError(f"'{name}' must be a positive integer")
    return value


def _number(value: Any, name: str) -> float:
    if not isinstance(value, (int, float)):
        raise ConfigError(f"'{name}' must be a number")
    return float(value)


def _non_empty_string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"'{name}' must be a non-empty string")
    return value


def load_config(path: Path) -> Dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        config = json.load(handle)
    validate_config(config)
    return config


def validate_config(config: Dict[str, Any]) -> None:
    if not isinstance(config, dict):
        raise ConfigError("config root must be an object")

    _positive_int(config.get("cycle_ms"), "cycle_ms")

    opcua = _require_mapping(config, "opcua")
    _non_empty_string(opcua.get("endpoint"), "opcua.endpoint")
    timeout_ms = opcua.get("timeout_ms", 5000)
    _positive_int(timeout_ms, "opcua.timeout_ms")
    if opcua.get("username") and not isinstance(opcua.get("password", ""), str):
        raise ConfigError("'opcua.password' must be a string when username is set")
    if opcua.get("security_string") is not None and not isinstance(opcua.get("security_string"), str):
        raise ConfigError("'opcua.security_string' must be a string")

    temp_meter = _require_mapping(config, "temperature_meter")
    _non_empty_string(temp_meter.get("port"), "temperature_meter.port")
    _positive_int(temp_meter.get("baudrate", 9600), "temperature_meter.baudrate")
    _positive_int(temp_meter.get("timeout_ms", 2000), "temperature_meter.timeout_ms")
    _non_empty_string(temp_meter.get("read_command", "KRDG? 0"), "temperature_meter.read_command")
    _positive_int(temp_meter.get("query_delay_ms", 300), "temperature_meter.query_delay_ms")

    dc_power = _require_mapping(config, "dc_power")
    _non_empty_string(dc_power.get("visa_resource"), "dc_power.visa_resource")
    _positive_int(dc_power.get("timeout_ms", 5000), "dc_power.timeout_ms")

    safety = _require_mapping(config, "safety")
    _positive_int(safety.get("max_consecutive_errors", 3), "safety.max_consecutive_errors")
    _positive_int(safety.get("setpoint_change_epsilon_mv", 1), "safety.setpoint_change_epsilon_mv")

    mappings = _require_mapping(config, "mappings")
    temperature_channels = _require_list(mappings, "temperature_channels")
    power_channels = _require_list(mappings, "power_channels")

    for idx, item in enumerate(temperature_channels):
        if not isinstance(item, dict):
            raise ConfigError(f"mappings.temperature_channels[{idx}] must be an object")
        channel = _positive_int(item.get("channel"), f"mappings.temperature_channels[{idx}].channel")
        if channel > 8:
            raise ConfigError(f"temperature channel {channel} is out of range 1..8")
        _non_empty_string(item.get("node_id"), f"mappings.temperature_channels[{idx}].node_id")
        if item.get("variant_type") is not None:
            _non_empty_string(item.get("variant_type"), f"mappings.temperature_channels[{idx}].variant_type")

    for idx, item in enumerate(power_channels):
        if not isinstance(item, dict):
            raise ConfigError(f"mappings.power_channels[{idx}] must be an object")
        _positive_int(item.get("channel"), f"mappings.power_channels[{idx}].channel")
        _non_empty_string(item.get("actual_voltage_node_id"), f"mappings.power_channels[{idx}].actual_voltage_node_id")
        _non_empty_string(item.get("actual_current_node_id"), f"mappings.power_channels[{idx}].actual_current_node_id")
        _non_empty_string(item.get("set_voltage_node_id"), f"mappings.power_channels[{idx}].set_voltage_node_id")
        _number(item.get("current_limit"), f"mappings.power_channels[{idx}].current_limit")
        min_voltage = item.get("min_voltage")
        max_voltage = item.get("max_voltage")
        if min_voltage is not None:
            min_voltage = _number(min_voltage, f"mappings.power_channels[{idx}].min_voltage")
        if max_voltage is not None:
            max_voltage = _number(max_voltage, f"mappings.power_channels[{idx}].max_voltage")
        if min_voltage is not None and max_voltage is not None and min_voltage > max_voltage:
            raise ConfigError(f"mappings.power_channels[{idx}] min_voltage cannot exceed max_voltage")
        if item.get("variant_type") is not None:
            _non_empty_string(item.get("variant_type"), f"mappings.power_channels[{idx}].variant_type")


def configured_power_channels(config: Dict[str, Any]) -> List[int]:
    return [int(item["channel"]) for item in config["mappings"]["power_channels"]]


def sleep_ms(milliseconds: int) -> None:
    time.sleep(milliseconds / 1000.0)


@dataclass
class DryRunState:
    enabled: bool
    connect_real_io: bool

    @property
    def simulated(self) -> bool:
        return self.enabled and not self.connect_real_io


class TempMeterClient:
    def __init__(self, config: Dict[str, Any], dry_run: DryRunState):
        self.config = config
        self.dry_run = dry_run
        self.serial_module = None
        self.connection = None

    def connect(self) -> None:
        if self.dry_run.simulated:
            LOG.info("dry-run: skipping temperature meter serial connection")
            return

        try:
            import serial
        except ImportError as exc:
            raise RuntimeError("pyserial is required for temperature meter communication") from exc

        self.serial_module = serial
        self.connection = serial.Serial(
            port=self.config["port"],
            baudrate=int(self.config.get("baudrate", 9600)),
            bytesize=self._serial_constant("bytesize", "SEVENBITS"),
            stopbits=self._serial_constant("stopbits", "STOPBITS_ONE"),
            parity=self._serial_constant("parity", "PARITY_ODD"),
            timeout=float(self.config.get("timeout_ms", 2000)) / 1000.0,
        )
        LOG.info("temperature meter connected on %s", self.config["port"])
        sleep_ms(int(self.config.get("connect_delay_ms", 500)))

    def _serial_constant(self, config_key: str, default_name: str) -> Any:
        assert self.serial_module is not None
        value = self.config.get(config_key, default_name)
        if isinstance(value, (int, float)):
            return value
        name = str(value)
        if hasattr(self.serial_module, name):
            return getattr(self.serial_module, name)
        return name

    def identify(self) -> str:
        if self.dry_run.simulated:
            identity = str(self.config.get("sample_id", "DRY-RUN-TEMP-METER"))
            LOG.info("dry-run: temperature meter identity would be %s", identity)
            return identity
        identity = self.send_command(str(self.config.get("id_command", "*IDN?")))
        LOG.info("temperature meter identity: %s", identity)
        return identity

    def send_command(self, command: str) -> str:
        if self.connection is None:
            raise RuntimeError("temperature meter is not connected")

        if hasattr(self.connection, "reset_input_buffer"):
            self.connection.reset_input_buffer()
        else:
            self.connection.flushInput()

        terminator = str(self.config.get("command_terminator", "\r\n"))
        encoding = str(self.config.get("encoding", "utf-8"))
        self.connection.write((command + terminator).encode(encoding))
        sleep_ms(int(self.config.get("query_delay_ms", 300)))
        response = self.connection.read_all()
        return response.decode(encoding, errors="ignore").strip()

    def read_selected_temperatures(self, channels: Iterable[int]) -> Dict[int, float]:
        if self.dry_run.simulated:
            samples = self.config.get("sample_temperatures", {})
            result = {}
            for channel in channels:
                result[int(channel)] = float(samples.get(str(channel), samples.get(channel, 0.0)))
            LOG.info("dry-run: sampled temperature values %s", result)
            return result

        data = self.send_command(str(self.config.get("read_command", "KRDG? 0")))
        parts = [part.strip() for part in data.split(",") if part.strip()]
        if len(parts) < 8:
            raise RuntimeError(f"temperature meter returned {len(parts)} values, expected 8: {data!r}")

        values = [float(part) for part in parts[:8]]
        return {int(channel): values[int(channel) - 1] for channel in channels}

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None
            LOG.info("temperature meter serial connection closed")


class DCPowerClient:
    def __init__(self, config: Dict[str, Any], dry_run: DryRunState):
        self.config = config
        self.dry_run = dry_run
        self.client = None
        self.resource_manager = None

    def connect(self) -> None:
        if self.dry_run.simulated:
            LOG.info("dry-run: skipping DC power VISA connection")
            return

        try:
            import pyvisa
        except ImportError as exc:
            raise RuntimeError("pyvisa is required for DC power communication") from exc

        backend = self.config.get("visa_backend")
        self.resource_manager = pyvisa.ResourceManager(backend) if backend else pyvisa.ResourceManager()
        if bool(self.config.get("log_available_resources", True)):
            LOG.info("VISA resources: %s", self.resource_manager.list_resources())

        self.client = self.resource_manager.open_resource(self.config["visa_resource"])
        self.client.timeout = int(self.config.get("timeout_ms", 5000))
        LOG.info("DC power connected: %s", self.config["visa_resource"])

    def identify(self) -> str:
        if self.dry_run.simulated:
            identity = str(self.config.get("sample_id", "DRY-RUN-DC-POWER"))
            LOG.info("dry-run: DC power identity would be %s", identity)
            return identity
        if self.client is None:
            raise RuntimeError("DC power is not connected")
        identity = self.client.query("*IDN?").strip()
        LOG.info("DC power identity: %s", identity)
        return identity

    def enable_channel(self, channel: int) -> None:
        self._write_output_state(channel, True)

    def disable_channel(self, channel: int) -> None:
        self._write_output_state(channel, False)

    def _write_output_state(self, channel: int, enabled: bool) -> None:
        state = "ON" if enabled else "OFF"
        command = f":OUTPut:STATe CH{channel}, {state}"
        if self.dry_run.enabled:
            LOG.info("dry-run: would write DC power command: %s", command)
            return
        if self.client is None:
            raise RuntimeError("DC power is not connected")
        self.client.write(command)
        LOG.info("DC power channel %s output %s", channel, state)

    def read_output(self, channel: int) -> Dict[str, float]:
        if self.dry_run.simulated:
            samples = self.config.get("sample_outputs", {})
            sample = samples.get(str(channel), samples.get(channel, {}))
            result = {
                "voltage": float(sample.get("voltage", 0.0)),
                "current": float(sample.get("current", 0.0)),
            }
            LOG.info("dry-run: sampled DC power channel %s output %s", channel, result)
            return result

        if self.client is None:
            raise RuntimeError("DC power is not connected")
        voltage = float(self.client.query(f":MEASure:VOLTage? CH{channel}").strip())
        current = float(self.client.query(f":MEASure:CURRent? CH{channel}").strip())
        return {"voltage": voltage, "current": current}

    def set_output(self, channel: int, voltage: float, current_limit: float) -> None:
        commands = [
            f":INSTrument:NSELect {channel}",
            f":SOURce{channel}:VOLTage {voltage}",
            f":SOURce{channel}:CURRent {current_limit}",
        ]
        if self.dry_run.enabled:
            for command in commands:
                LOG.info("dry-run: would write DC power command: %s", command)
            return
        if self.client is None:
            raise RuntimeError("DC power is not connected")
        for command in commands:
            self.client.write(command)
        LOG.info("DC power channel %s set to %.6g V, %.6g A limit", channel, voltage, current_limit)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()
            self.client = None
            LOG.info("DC power VISA connection closed")
        if self.resource_manager is not None:
            self.resource_manager.close()
            self.resource_manager = None


class OpcUaClientWrapper:
    def __init__(self, config: Dict[str, Any], dry_run: DryRunState):
        self.config = config
        self.dry_run = dry_run
        self.client = None
        self.ua_module = None
        self.nodes: Dict[str, Any] = {}

    def connect(self) -> None:
        if self.dry_run.simulated:
            LOG.info("dry-run: skipping OPC UA connection")
            return

        try:
            from opcua import Client, ua
        except ImportError as exc:
            raise RuntimeError("opcua is required for PLC OPC UA communication") from exc

        self.ua_module = ua
        timeout_seconds = float(self.config.get("timeout_ms", 5000)) / 1000.0
        self.client = Client(self.config["endpoint"], timeout=timeout_seconds)

        security_string = str(self.config.get("security_string", "")).strip()
        if security_string:
            self.client.set_security_string(security_string)

        username = str(self.config.get("username", "")).strip()
        if username:
            self.client.set_user(username)
            self.client.set_password(str(self.config.get("password", "")))

        self.client.connect()
        LOG.info("OPC UA connected: %s", self.config["endpoint"])

    def cache_nodes(self, mappings: Dict[str, Any]) -> None:
        node_ids = set()
        for item in mappings["temperature_channels"]:
            node_ids.add(item["node_id"])
        for item in mappings["power_channels"]:
            node_ids.add(item["actual_voltage_node_id"])
            node_ids.add(item["actual_current_node_id"])
            node_ids.add(item["set_voltage_node_id"])

        if self.dry_run.simulated:
            for node_id in sorted(node_ids):
                self.nodes[node_id] = node_id
            LOG.info("dry-run: cached %s OPC UA node ids", len(node_ids))
            return

        if self.client is None:
            raise RuntimeError("OPC UA client is not connected")
        for node_id in sorted(node_ids):
            self.nodes[node_id] = self.client.get_node(node_id)
        LOG.info("cached %s OPC UA node ids", len(self.nodes))

    def write_value(self, node_id: str, value: float, variant_type_name: Optional[str] = None) -> None:
        if self.dry_run.enabled:
            LOG.info("dry-run: would write OPC UA node %s = %s", node_id, value)
            return

        node = self.nodes[node_id]
        variant_type = self._variant_type(variant_type_name)
        if variant_type is None:
            node.set_value(float(value))
        else:
            node.set_value(float(value), variant_type)

    def read_value(self, node_id: str, sample_value: float = 0.0) -> float:
        if self.dry_run.simulated:
            LOG.info("dry-run: sampled OPC UA node %s = %s", node_id, sample_value)
            return float(sample_value)

        node = self.nodes[node_id]
        value = node.get_value()
        return float(value)

    def _variant_type(self, variant_type_name: Optional[str]) -> Any:
        if not variant_type_name:
            return None
        if self.ua_module is None:
            return None
        try:
            return getattr(self.ua_module.VariantType, variant_type_name)
        except AttributeError as exc:
            raise ConfigError(f"unsupported OPC UA variant type: {variant_type_name}") from exc

    def close(self) -> None:
        if self.client is not None:
            self.client.disconnect()
            self.client = None
            LOG.info("OPC UA connection closed")


class BridgeRunner:
    def __init__(self, config: Dict[str, Any], dry_run_override: bool = False):
        dry_run_enabled = bool(dry_run_override or config.get("dry_run", False))
        dry_run_connect = bool(config.get("dry_run_connect", False))
        self.dry_run = DryRunState(enabled=dry_run_enabled, connect_real_io=dry_run_connect)
        self.config = config
        self.stop_requested = False
        self.consecutive_errors = 0
        self.last_voltage_setpoints: Dict[int, float] = {}
        self.temp_meter = TempMeterClient(config["temperature_meter"], self.dry_run)
        self.dc_power = DCPowerClient(config["dc_power"], self.dry_run)
        self.opcua = OpcUaClientWrapper(config["opcua"], self.dry_run)

    def request_stop(self, *_args: Any) -> None:
        self.stop_requested = True

    def start(self) -> None:
        LOG.info("bridge starting%s", " in dry-run mode" if self.dry_run.enabled else "")
        self.temp_meter.connect()
        self.dc_power.connect()
        self.opcua.connect()

        self.temp_meter.identify()
        self.dc_power.identify()
        self.opcua.cache_nodes(self.config["mappings"])

        if bool(self.config["dc_power"].get("auto_enable_outputs", True)):
            for channel in configured_power_channels(self.config):
                self.dc_power.enable_channel(channel)

    def run_forever(self, once: bool = False) -> None:
        self.start()
        cycle_seconds = float(self.config["cycle_ms"]) / 1000.0
        max_errors = int(self.config["safety"].get("max_consecutive_errors", 3))

        while not self.stop_requested:
            started_at = time.monotonic()
            try:
                self.run_once()
                self.consecutive_errors = 0
            except Exception:
                self.consecutive_errors += 1
                LOG.exception("bridge cycle failed (%s/%s)", self.consecutive_errors, max_errors)
                if self.consecutive_errors >= max_errors:
                    raise

            if once:
                break

            elapsed = time.monotonic() - started_at
            remaining = cycle_seconds - elapsed
            if remaining > 0:
                time.sleep(remaining)

    def run_once(self) -> None:
        mappings = self.config["mappings"]
        self._transfer_temperatures(mappings["temperature_channels"])
        self._transfer_power_measurements(mappings["power_channels"])
        sleep_ms(int(self.config.get("post_measurement_delay_ms", 100)))
        self._apply_power_setpoints(mappings["power_channels"])

    def _transfer_temperatures(self, temp_mappings: List[Dict[str, Any]]) -> None:
        channels = [int(item["channel"]) for item in temp_mappings]
        values = self.temp_meter.read_selected_temperatures(channels)
        for item in temp_mappings:
            channel = int(item["channel"])
            self.opcua.write_value(item["node_id"], values[channel], item.get("variant_type"))
            LOG.debug("temperature channel %s -> %s = %s", channel, item["node_id"], values[channel])

    def _transfer_power_measurements(self, power_mappings: List[Dict[str, Any]]) -> None:
        for item in power_mappings:
            channel = int(item["channel"])
            output = self.dc_power.read_output(channel)
            self.opcua.write_value(item["actual_voltage_node_id"], output["voltage"], item.get("variant_type"))
            self.opcua.write_value(item["actual_current_node_id"], output["current"], item.get("variant_type"))
            LOG.debug("DC power channel %s actual output %s", channel, output)

    def _apply_power_setpoints(self, power_mappings: List[Dict[str, Any]]) -> None:
        epsilon = float(self.config["safety"].get("setpoint_change_epsilon_mv", 1)) / 1000.0
        for item in power_mappings:
            channel = int(item["channel"])
            sample_setpoint = float(item.get("sample_set_voltage", item.get("min_voltage", 0.0) or 0.0))
            set_voltage = self.opcua.read_value(item["set_voltage_node_id"], sample_setpoint)
            if not self._voltage_in_range(item, set_voltage):
                LOG.warning("rejecting channel %s setpoint %.6g V outside configured range", channel, set_voltage)
                continue

            previous = self.last_voltage_setpoints.get(channel)
            if previous is not None and abs(previous - set_voltage) < epsilon:
                continue

            self.dc_power.set_output(channel, set_voltage, float(item["current_limit"]))
            self.last_voltage_setpoints[channel] = set_voltage

    @staticmethod
    def _voltage_in_range(item: Dict[str, Any], voltage: float) -> bool:
        min_voltage = item.get("min_voltage")
        max_voltage = item.get("max_voltage")
        if min_voltage is not None and voltage < float(min_voltage):
            return False
        if max_voltage is not None and voltage > float(max_voltage):
            return False
        return True

    def shutdown(self) -> None:
        close_outputs = bool(self.config["dc_power"].get("close_outputs_on_shutdown", True))
        if close_outputs:
            for channel in configured_power_channels(self.config):
                try:
                    self.dc_power.disable_channel(channel)
                except Exception:
                    LOG.exception("failed to disable DC power channel %s during shutdown", channel)

        for name, close_func in (
            ("temperature meter", self.temp_meter.close),
            ("DC power", self.dc_power.close),
            ("OPC UA", self.opcua.close),
        ):
            try:
                close_func()
            except Exception:
                LOG.exception("failed to close %s connection", name)
        LOG.info("bridge stopped")


def configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bridge temperature meter, DC power supply, and PLC OPC UA nodes.")
    parser.add_argument("--config", default="config.json", help="Path to bridge configuration JSON.")
    parser.add_argument("--validate-config", action="store_true", help="Validate config and exit.")
    parser.add_argument("--once", action="store_true", help="Run exactly one bridge cycle.")
    parser.add_argument("--dry-run", action="store_true", help="Override config and suppress all physical/OPC UA writes.")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    configure_logging(args.verbose)

    try:
        config = load_config(Path(args.config))
    except (OSError, json.JSONDecodeError, ConfigError) as exc:
        LOG.error("configuration error: %s", exc)
        return 2

    if args.validate_config:
        LOG.info("configuration is valid: %s", args.config)
        return 0

    runner = BridgeRunner(config, dry_run_override=args.dry_run)
    signal.signal(signal.SIGINT, runner.request_stop)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, runner.request_stop)

    try:
        runner.run_forever(once=args.once)
    except KeyboardInterrupt:
        runner.request_stop()
    except Exception:
        LOG.exception("bridge stopped because of an unrecoverable error")
        return_code = 1
    else:
        return_code = 0
    finally:
        runner.shutdown()

    return return_code


if __name__ == "__main__":
    sys.exit(main())
