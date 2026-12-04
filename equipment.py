from dataclasses import dataclass, field
import logging
import math
import struct
from typing import Any

from pymodbus.datastore import ModbusSequentialDataBlock, ModbusSlaveContext


Automation = tuple[str, dict[str, Any]]
REGISTER_WIDTHS = {"float32": 2, "int16": 1, "uint16": 1, "uint32": 2}
INTEGER_REGISTER_LIMITS = {
    "int16": (-32768, 32767),
    "uint16": (0, 65535),
    "uint32": (0, 4294967295),
}
CHW_INPUT_REGISTERS = {
    "cycle": (39, "float32"),
    "setpoint": (41, "float32"),
    "kp": (45, "float32"),
    "ti": (47, "int16"),
    "td": (48, "int16"),
    "low": (49, "float32"),
    "high": (51, "float32"),
    "manual": (55, "float32"),
    "startup": (124, "float32"),
    "max_flow": (169, "float32"),
}
CHW_OUTPUT_ADDRESSES = {
    "command": 0, "temperature": 31, "feedback": 37,
    "flow_percent": 126, "flow": 128, "deviation": 148, "delta_t": 167,
}


def sine(amplitude: float, period: float, offset: float) -> Automation:
    return "sine", {"amplitude": amplitude, "period": period, "offset": offset}


def linear(duration: float, start: float, end: float, loop: bool = True) -> Automation:
    return "linear", {"duration": duration, "start": start, "end": end, "loop": loop}


def dew_point_fahrenheit(temperature: Automation, humidity: Automation) -> Automation:
    return "dew_point_fahrenheit", {"temperature": temperature, "humidity": humidity}


def coil_gated(coil: int, source: Automation) -> Automation:
    return "coil_gated", {"coil": coil, "source": source}


def crah_chw(output: str) -> Automation:
    return "crah_chw", {"output": output}


def sum_automation(terms: list[Automation]) -> Automation:
    return "sum", {"terms": terms}


def threshold_alarm(
    value_register: int,
    setpoint_register: int,
    delay_register: int | None = None,
    low: bool = False,
    absolute: bool = False,
) -> Automation:
    return "threshold_alarm", {
        "value_register": value_register,
        "setpoint_register": setpoint_register,
        "low": low,
        "absolute": absolute,
        **({"delay_register": delay_register} if delay_register is not None else {}),
    }


def manual_override(
    auto_coil: int,
    manual_register: int,
    source: Automation,
    manual_scale: float = 1.0,
    manual_coil: int | None = None,
) -> Automation:
    return "manual_override", {
        "auto_coil": auto_coil,
        "manual_register": manual_register,
        "source": source,
        "manual_scale": manual_scale,
        **({"manual_coil": manual_coil} if manual_coil is not None else {}),
    }


def float_to_registers(value: float) -> tuple[int, int]:
    """Pack a float32 into two 16-bit registers [MSW, LSW]."""
    packed = struct.pack(">f", value)
    return struct.unpack(">HH", packed)


def register_width(data_type: str) -> int:
    try:
        return REGISTER_WIDTHS[data_type]
    except KeyError as error:
        raise ValueError(f"Unsupported register data type: {data_type!r}") from error


def register_to_values(value: float, data_type: str) -> tuple[int, ...]:
    register_width(data_type)
    if not math.isfinite(value):
        raise ValueError("Register values must be finite")
    if data_type == "float32":
        try:
            return float_to_registers(value)
        except OverflowError as error:
            raise ValueError("Register value is outside the float32 range") from error

    integer_value = round(value)
    minimum, maximum = INTEGER_REGISTER_LIMITS[data_type]
    if not minimum <= integer_value <= maximum:
        raise ValueError(f"Register value must be between {minimum} and {maximum} for {data_type}")
    if data_type == "uint32":
        return integer_value >> 16, integer_value & 0xFFFF
    return (integer_value & 0xFFFF,)


def automation_value(
    automation: Automation,
    elapsed: float,
    coils: dict[int, bool] | None = None,
    holding_values: dict[int, float] | None = None,
) -> float:
    kind, settings = automation

    if kind == "coil_gated":
        if coils is None:
            raise ValueError("Coil-gated automation requires live coil values")
        return automation_value(settings["source"], elapsed, coils, holding_values) if coils[settings["coil"]] else 0.0
    if kind == "manual_override":
        if coils is None or holding_values is None:
            raise ValueError("Manual override automation requires live coils and holding values")
        manual_coil = settings.get("manual_coil")
        if coils[settings["auto_coil"]] and (manual_coil is None or not coils[manual_coil]):
            return automation_value(settings["source"], elapsed, coils, holding_values)
        command = holding_values[settings["manual_register"]]
        if not math.isfinite(command):
            logging.getLogger(__name__).error(
                "Non-finite manual command at holding register %s; forcing output to zero",
                settings["manual_register"],
            )
            return 0.0
        return max(0.0, min(100.0, command)) * settings["manual_scale"]
    if kind == "sum":
        return sum(automation_value(term, elapsed, coils, holding_values) for term in settings["terms"])
    if kind == "sine":
        return settings["offset"] + settings["amplitude"] * math.sin(
            2 * math.pi * elapsed / settings["period"]
        )
    if kind == "linear":
        duration = settings["duration"]
        current = elapsed % duration if settings.get("loop", True) else min(elapsed, duration)
        return settings["start"] + (settings["end"] - settings["start"]) * current / duration
    if kind == "dew_point_fahrenheit":
        temperature_f = automation_value(settings["temperature"], elapsed, coils, holding_values)
        humidity = max(0.1, min(100.0, automation_value(settings["humidity"], elapsed, coils, holding_values)))
        temperature_c = (temperature_f - 32.0) * 5.0 / 9.0
        alpha = math.log(humidity / 100.0) + (17.625 * temperature_c) / (
            243.04 + temperature_c
        )
        dew_point_c = 243.04 * alpha / (17.625 - alpha)
        return dew_point_c * 9.0 / 5.0 + 32.0

    raise ValueError(f"Unsupported automation type: {kind}")


@dataclass(frozen=True)
class Register:
    address: int
    name: str
    automation: Automation
    data_type: str = "float32"


@dataclass(frozen=True)
class WritableRegister:
    address: int
    name: str
    initial_value: float
    data_type: str = "float32"


@dataclass(frozen=True)
class Coil:
    address: int
    name: str
    initial_value: bool = False
    automation: Automation | None = None


@dataclass
class ChwLoop:
    temperature: float
    command: float = 0.0
    feedback: float = 0.0
    integral: float = 0.0
    last_elapsed: float | None = None
    last_pid_elapsed: float | None = None
    previous_temperature: float = 0.0
    was_enabled: bool = False
    was_automatic: bool = False

    def stop(self, elapsed: float) -> None:
        self.command = self.feedback = self.integral = 0.0
        self.last_elapsed = elapsed
        self.last_pid_elapsed = None
        self.was_enabled = self.was_automatic = False

    def step(
        self, values: dict[str, float], enabled: bool, automatic: bool, elapsed: float
    ) -> dict[str, float]:
        required = ["return_temperature", "max_flow"]
        if enabled:
            required += ["cycle", "setpoint", "kp", "ti", "td", "low", "high", "startup"] if automatic else ["manual"]
        if any(not math.isfinite(values[key]) for key in required):
            raise ValueError("CHW loop inputs must be finite")
        if values["max_flow"] < 0:
            raise ValueError("CHW maximum flow must be non-negative")
        if enabled and automatic and (
            values["cycle"] <= 0 or min(values["kp"], values["ti"], values["td"]) < 0
            or not 0 <= values["low"] <= values["high"] <= 100
            or not 0 <= values["startup"] <= 100
        ):
            raise ValueError("CHW PID requires positive cycle time, non-negative tuning, and valid 0-100% limits/startup")

        dt = 0.0 if self.last_elapsed is None else max(0.0, elapsed - self.last_elapsed)
        if not enabled:
            self.stop(elapsed)
        else:
            if not self.was_enabled:
                self.command = (
                    max(values["low"], min(values["high"], values["startup"]))
                    if automatic else max(0.0, min(100.0, values["manual"]))
                )
                self.feedback = self.command
            else:
                self.feedback += (self.command - self.feedback) * -math.expm1(-dt / 3.0)

        flow = self.feedback * values["max_flow"] / 100.0
        equilibrium = values["return_temperature"] - 35.0 * min(flow / 100.0, 1.0)
        self.temperature += (equilibrium - self.temperature) * -math.expm1(-dt / 20.0)
        if enabled:
            error = self.temperature - values["setpoint"]
            proportional = values["kp"] * error
            if not automatic:
                self.command = max(0.0, min(100.0, values["manual"]))
                self.last_pid_elapsed = None
            elif not self.was_enabled or not self.was_automatic:
                self.command = max(values["low"], min(values["high"], self.command))
                self.integral = self.command - proportional
                self.last_pid_elapsed = elapsed
                self.previous_temperature = self.temperature
            elif self.last_pid_elapsed is not None and elapsed - self.last_pid_elapsed >= values["cycle"]:
                period = elapsed - self.last_pid_elapsed
                derivative = values["kp"] * values["td"] * (
                    self.temperature - self.previous_temperature
                ) / period
                integral = self.integral
                if values["ti"] > 0:
                    integral += values["kp"] * error * period / values["ti"]
                output = proportional + integral + derivative
                if not math.isfinite(output):
                    raise ValueError("CHW PID output is not finite")
                self.command = max(values["low"], min(values["high"], output))
                # Back-calculation prevents windup; derivative uses PV to avoid setpoint kick.
                self.integral = self.command - proportional - derivative
                self.last_pid_elapsed = elapsed
                self.previous_temperature = self.temperature
            if automatic:
                self.command = max(values["low"], min(values["high"], self.command))
            self.was_enabled, self.was_automatic = True, automatic
            self.last_elapsed = elapsed
        return {
            "command": self.command, "temperature": self.temperature,
            "feedback": self.feedback, "flow_percent": self.feedback, "flow": flow,
            "deviation": self.command - self.feedback,
            "delta_t": values["return_temperature"] - self.temperature,
        }


class EquipmentContext(ModbusSlaveContext):
    def __init__(self, datastore_size: int) -> None:
        super().__init__(
            co=ModbusSequentialDataBlock(0, [0] * datastore_size),
            di=ModbusSequentialDataBlock(0, [0] * datastore_size),
            hr=ModbusSequentialDataBlock(0, [0] * datastore_size),
            ir=ModbusSequentialDataBlock(0, [0] * datastore_size),
            zero_mode=True,
        )
        self.alarm_started: dict[int, float] = {}
        self.alarm_elapsed: float | None = None
        self.chw_loop: ChwLoop | None = None


@dataclass(frozen=True)
class Equipment:
    name: str
    unit_id: int
    zero_based: bool = False
    reverse_word_order: bool = False
    coils: list[Coil] = field(default_factory=list)
    writable_holding_registers: list[WritableRegister] = field(default_factory=list)
    holding_registers: list[Register] = field(default_factory=list)
    input_registers: list[Register] = field(default_factory=list)
    datastore_size: int = 65536

    def make_context(self) -> EquipmentContext:
        context = EquipmentContext(self.datastore_size)
        for coil in self.coils:
            context.setValues(1, self.protocol_address(coil.address), [coil.initial_value])
        for register in self.writable_holding_registers:
            values = register_to_values(register.initial_value, register.data_type)
            if self.reverse_word_order:
                values = values[::-1]
            context.setValues(3, self.protocol_address(register.address), list(values))
        return context

    def protocol_address(self, configured_address: int) -> int:
        address = configured_address if self.zero_based else configured_address - 1
        if address < 0:
            base = 0 if self.zero_based else 1
            raise ValueError(f"{self.name} addresses must start at {base}")
        return address

    def update(self, slave: EquipmentContext, elapsed: float) -> None:
        coils = {
            coil.address: bool(slave.getValues(1, self.protocol_address(coil.address), 1)[0])
            for coil in self.coils
        }
        holding_values: dict[int, float] = {}
        for register in self.writable_holding_registers:
            if register.data_type != "float32":
                continue
            holding_values[register.address] = self._holding_value(slave, register)
        self._update_registers(slave, 3, self.holding_registers, elapsed, coils, holding_values)
        self._update_registers(slave, 4, self.input_registers, elapsed, coils, holding_values)
        self._update_chw(slave, elapsed, coils)
        self._update_alarms(slave, elapsed, coils)

    def _update_chw(
        self, slave: EquipmentContext, elapsed: float, coils: dict[int, bool]
    ) -> None:
        outputs = [register for register in self.holding_registers if register.automation[0] == "crah_chw"]
        if not outputs:
            return
        writable = {register.address: register for register in self.writable_holding_registers}
        if slave.chw_loop is None or (
            slave.chw_loop.last_elapsed is not None and elapsed < slave.chw_loop.last_elapsed
        ):
            slave.chw_loop = ChwLoop(temperature=writable[41].initial_value)
        loop = slave.chw_loop
        values = {
            key: self._holding_value(slave, writable[address])
            for key, (address, _) in CHW_INPUT_REGISTERS.items()
        }
        return_register = next(register for register in self.holding_registers if register.address == 78)
        values["return_temperature"] = self._holding_value(slave, return_register)
        try:
            readings = loop.step(values, coils[8], coils[1], elapsed)
        except ValueError as error:
            logging.getLogger(__name__).error("%s: %s; closing CHW valve", self.name, error)
            loop.stop(elapsed)
            readings = {
                "command": 0.0, "feedback": 0.0, "flow_percent": 0.0, "flow": 0.0,
                "temperature": loop.temperature, "deviation": 0.0,
                "delta_t": values["return_temperature"] - loop.temperature
                if math.isfinite(values["return_temperature"]) else 0.0,
            }
        for register in outputs:
            words = register_to_values(readings[register.automation[1]["output"]], register.data_type)
            if self.reverse_word_order:
                words = words[::-1]
            slave.setValues(3, self.protocol_address(register.address), list(words))

    def _holding_value(
        self, slave: ModbusSlaveContext, register: Register | WritableRegister
    ) -> float:
        values = slave.getValues(
            3, self.protocol_address(register.address), register_width(register.data_type)
        )
        if self.reverse_word_order:
            values = values[::-1]
        formats = {"float32": ">f", "int16": ">h", "uint16": ">H", "uint32": ">I"}
        packed = struct.pack(">" + "H" * len(values), *values)
        return struct.unpack(formats[register.data_type], packed)[0]

    def _update_alarms(
        self, slave: EquipmentContext, elapsed: float, coils: dict[int, bool]
    ) -> None:
        if slave.alarm_elapsed is not None and elapsed < slave.alarm_elapsed:
            slave.alarm_started.clear()
        slave.alarm_elapsed = elapsed
        registers = {
            register.address: register
            for register in [*self.writable_holding_registers, *self.holding_registers]
        }
        for coil in self.coils:
            if coil.automation is None:
                continue
            kind, settings = coil.automation
            delay = 0.0
            if kind == "any_coil_off":
                condition = any(not coils[address] for address in settings["coils"])
            elif kind == "threshold_alarm":
                value = self._holding_value(slave, registers[settings["value_register"]])
                setpoint = self._holding_value(slave, registers[settings["setpoint_register"]])
                if settings.get("absolute", False):
                    value = abs(value)
                if "delay_register" in settings:
                    delay = self._holding_value(slave, registers[settings["delay_register"]])
                if not all(math.isfinite(number) for number in (value, setpoint, delay)) or delay < 0:
                    logging.getLogger(__name__).error(
                        "%s: invalid alarm reading, setpoint, or delay for %s; forcing alarm on",
                        self.name, coil.name,
                    )
                    condition, delay = True, 0.0
                else:
                    condition = value <= setpoint if settings.get("low", False) else value >= setpoint
            else:
                raise ValueError(f"Unsupported coil automation type: {kind}")
            if condition:
                started = slave.alarm_started.setdefault(coil.address, elapsed)
                active = elapsed - started >= delay
            else:
                slave.alarm_started.pop(coil.address, None)
                active = False
            slave.setValues(1, self.protocol_address(coil.address), [active])

    def _update_registers(
        self,
        slave: ModbusSlaveContext,
        function_code: int,
        registers: list[Register],
        elapsed: float,
        coils: dict[int, bool],
        holding_values: dict[int, float],
    ) -> None:
        for register in registers:
            if register.automation[0] == "crah_chw":
                continue
            values = register_to_values(
                automation_value(register.automation, elapsed, coils, holding_values), register.data_type
            )
            if self.reverse_word_order:
                values = values[::-1]
            slave.setValues(
                function_code,
                self.protocol_address(register.address),
                list(values),
            )