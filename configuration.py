import csv
from collections.abc import Sequence
from io import StringIO
import json
import math
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from equipment import (
    INTEGER_REGISTER_LIMITS,
    CHW_INPUT_REGISTERS,
    CHW_OUTPUT_ADDRESSES,
    Coil,
    Equipment,
    Register,
    WritableRegister,
    register_to_values,
    register_width,
)


CONFIG_VERSION = 1
CSV_FIELDS = [
    "device_name", "unit_id", "zero_based", "reverse_word_order", "point_type",
    "address", "point_name", "initial_value", "automation_type", "automation_settings",
    "data_type",
]


def automation_to_dict(automation: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    kind, settings = automation
    return {
        "type": kind,
        **{
            key: automation_to_dict(value)
            if key in {"temperature", "humidity", "source"}
            else [automation_to_dict(term) for term in value]
            if key == "terms"
            else value
            for key, value in settings.items()
        },
    }


def automation_from_dict(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    settings = {
        key: automation_from_dict(value)
        if key in {"temperature", "humidity", "source"}
        else [automation_from_dict(term) for term in value]
        if key == "terms"
        else value
        for key, value in data.items()
        if key != "type"
    }
    return str(data["type"]), settings


def equipment_to_dict(equipment: Equipment) -> dict[str, Any]:
    return {
        "name": equipment.name,
        "unit_id": equipment.unit_id,
        "zero_based": equipment.zero_based,
        "reverse_word_order": equipment.reverse_word_order,
        "coils": [
            {
                "address": item.address, "name": item.name, "initial_value": item.initial_value,
                **({"automation": automation_to_dict(item.automation)} if item.automation is not None else {}),
            }
            for item in equipment.coils
        ],
        "writable_holding_registers": [
            {
                "address": item.address, "name": item.name, "initial_value": item.initial_value,
                **({"data_type": item.data_type} if item.data_type != "float32" else {}),
            }
            for item in equipment.writable_holding_registers
        ],
        "holding_registers": [
            {
                "address": item.address, "name": item.name,
                "automation": automation_to_dict(item.automation),
                **({"data_type": item.data_type} if item.data_type != "float32" else {}),
            }
            for item in equipment.holding_registers
        ],
        "input_registers": [
            {
                "address": item.address, "name": item.name,
                "automation": automation_to_dict(item.automation),
                **({"data_type": item.data_type} if item.data_type != "float32" else {}),
            }
            for item in equipment.input_registers
        ],
    }


def equipment_from_dict(data: dict[str, Any]) -> Equipment:
    return Equipment(
        name=str(data["name"]),
        unit_id=int(data["unit_id"]),
        zero_based=bool(data.get("zero_based", False)),
        reverse_word_order=bool(data.get("reverse_word_order", False)),
        coils=[
            Coil(
                int(item["address"]), str(item["name"]), bool(item.get("initial_value", False)),
                automation=automation_from_dict(item["automation"]) if "automation" in item else None,
            )
            for item in data.get("coils", [])
        ],
        writable_holding_registers=[
            WritableRegister(
                int(item["address"]), str(item["name"]), float(item.get("initial_value", 0)),
                data_type=str(item.get("data_type", "float32")),
            )
            for item in data.get("writable_holding_registers", [])
        ],
        holding_registers=[
            Register(
                int(item["address"]), str(item["name"]), automation_from_dict(item["automation"]),
                data_type=str(item.get("data_type", "float32")),
            )
            for item in data.get("holding_registers", [])
        ],
        input_registers=[
            Register(
                int(item["address"]), str(item["name"]), automation_from_dict(item["automation"]),
                data_type=str(item.get("data_type", "float32")),
            )
            for item in data.get("input_registers", [])
        ],
    )


def document_from_equipment(equipment: list[Equipment]) -> dict[str, Any]:
    return {"version": CONFIG_VERSION, "devices": [equipment_to_dict(item) for item in equipment]}


def equipment_from_document(document: dict[str, Any]) -> list[Equipment]:
    if document.get("version") != CONFIG_VERSION:
        raise ValueError(f"Unsupported configuration version: {document.get('version')}")
    devices = [equipment_from_dict(item) for item in document.get("devices", [])]
    validate_equipment(devices)
    return devices


def document_to_csv(document: dict[str, Any]) -> str:
    equipment_from_document(document)
    output = StringIO()
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for device in document["devices"]:
        common = {
            "device_name": device["name"],
            "unit_id": device["unit_id"],
            "zero_based": str(device.get("zero_based", False)).lower(),
            "reverse_word_order": str(device.get("reverse_word_order", False)).lower(),
        }
        wrote_point = False
        for point_type in ("coils", "writable_holding_registers", "holding_registers", "input_registers"):
            for point in device.get(point_type, []):
                automation = point.get("automation")
                writer.writerow({
                    **common,
                    "point_type": point_type,
                    "address": point["address"],
                    "point_name": point["name"],
                    "initial_value": point.get("initial_value", ""),
                    "automation_type": automation.get("type", "") if automation else "",
                    "automation_settings": json.dumps(
                        {key: value for key, value in automation.items() if key != "type"},
                        separators=(",", ":"),
                    ) if automation else "",
                    "data_type": point.get("data_type", ""),
                })
                wrote_point = True
        if not wrote_point:
            writer.writerow(common)
    return output.getvalue()


def document_from_csv(content: str) -> dict[str, Any]:
    devices: dict[int, dict[str, Any]] = {}
    reader = csv.DictReader(StringIO(content))
    if reader.fieldnames not in (CSV_FIELDS, CSV_FIELDS[:-1]):
        raise ValueError("CSV columns do not match the exported device format")
    for row_number, row in enumerate(reader, start=2):
        try:
            unit_id = int(row["unit_id"])
            device = devices.setdefault(unit_id, {
                "name": row["device_name"],
                "unit_id": unit_id,
                "zero_based": _csv_bool(row["zero_based"]),
                "reverse_word_order": _csv_bool(row["reverse_word_order"]),
                "coils": [],
                "writable_holding_registers": [],
                "holding_registers": [],
                "input_registers": [],
            })
            if device["name"] != row["device_name"]:
                raise ValueError(f"unit {unit_id} has inconsistent device names")
            point_type = row["point_type"]
            if not point_type:
                continue
            if point_type not in {"coils", "writable_holding_registers", "holding_registers", "input_registers"}:
                raise ValueError(f"unknown point type {point_type}")
            point: dict[str, Any] = {"address": int(row["address"]), "name": row["point_name"]}
            if row.get("data_type"):
                if point_type == "coils":
                    raise ValueError("coils cannot have a register data type")
                point["data_type"] = row["data_type"]
            if point_type == "coils":
                point["initial_value"] = _csv_bool(row["initial_value"])
                if row["automation_type"]:
                    settings = json.loads(row["automation_settings"] or "{}")
                    point["automation"] = {"type": row["automation_type"], **settings}
            elif point_type == "writable_holding_registers":
                point["initial_value"] = float(row["initial_value"])
            else:
                settings = json.loads(row["automation_settings"] or "{}")
                point["automation"] = {"type": row["automation_type"], **settings}
            device[point_type].append(point)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise ValueError(f"CSV row {row_number}: {error}") from error
    document = {"version": CONFIG_VERSION, "devices": list(devices.values())}
    equipment_from_document(document)
    return document


def _csv_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"invalid boolean value {value!r}")
    return normalized in {"true", "1", "yes"}


def validate_equipment(devices: list[Equipment]) -> None:
    unit_ids: set[int] = set()
    for device in devices:
        if not device.name.strip():
            raise ValueError("Device names cannot be empty")
        if not 1 <= device.unit_id <= 247:
            raise ValueError(f"{device.name}: unit ID must be between 1 and 247")
        if device.unit_id in unit_ids:
            raise ValueError(f"Unit ID {device.unit_id} is used more than once")
        unit_ids.add(device.unit_id)

        _validate_points(device, "coils", device.coils)
        _validate_points(
            device,
            "holding registers",
            [*device.writable_holding_registers, *device.holding_registers],
        )
        _validate_points(device, "input registers", device.input_registers)
        for coil in device.coils:
            if coil.automation is not None:
                _validate_coil_automation(device, coil)
        for register in device.writable_holding_registers:
            label = f"{device.name}: {register.name}"
            try:
                register_to_values(register.initial_value, register.data_type)
                if (
                    register.data_type in INTEGER_REGISTER_LIMITS
                    and register.initial_value != round(register.initial_value)
                ):
                    raise ValueError("Integer register initial values must be whole numbers")
            except ValueError as error:
                raise ValueError(f"{label}: {error}") from error
        for register in [*device.holding_registers, *device.input_registers]:
            label = f"{device.name}: {register.name}"
            if register.automation[0] == "crah_chw":
                _validate_chw_output(device, register)
                continue
            _validate_automation(
                register.automation, label, {coil.address for coil in device.coils},
                {point.address for point in device.writable_holding_registers if point.data_type == "float32"},
            )
            _validate_integer_automation(register, label)


def _validate_chw_output(device: Equipment, register: Register) -> None:
    label = f"{device.name}: {register.name}"
    output = register.automation[1].get("output")
    if not isinstance(output, str) or output not in CHW_OUTPUT_ADDRESSES:
        raise ValueError(f"{label}: unknown CRAH CHW output {output!r}")
    if (
        not device.zero_based or register not in device.holding_registers
        or register.address != CHW_OUTPUT_ADDRESSES[output] or register.data_type != "float32"
    ):
        raise ValueError(f"{label}: CRAH CHW outputs require the zero-based CRAH float32 holding map")
    writable = {point.address: point for point in device.writable_holding_registers}
    for address, data_type in CHW_INPUT_REGISTERS.values():
        if address not in writable or writable[address].data_type != data_type:
            raise ValueError(f"{label}: CRAH CHW requires writable {data_type} at {address}")
    return_temperature = next((point for point in device.holding_registers if point.address == 78), None)
    if (
        return_temperature is None or return_temperature.data_type != "float32"
        or return_temperature.automation[0] == "crah_chw"
    ):
        raise ValueError(f"{label}: CRAH CHW requires an independent return-air temperature at 78")
    manual_coils = {coil.address for coil in device.coils if coil.automation is None}
    if not {1, 8} <= manual_coils:
        raise ValueError(f"{label}: CRAH CHW requires manual auto/enable coils 1 and 8")


def _validate_coil_automation(device: Equipment, coil: Coil) -> None:
    if coil.automation is None:
        return
    kind, settings = coil.automation
    label = f"{device.name}: {coil.name}"
    if kind == "any_coil_off":
        addresses = settings.get("coils")
        manual_coils = {point.address for point in device.coils if point.automation is None}
        if not isinstance(addresses, list) or not addresses or any(
            isinstance(address, bool) or not isinstance(address, int) or address not in manual_coils
            for address in addresses
        ):
            raise ValueError(f"{label}: coils must be a non-empty list of manually controlled coil addresses")
    elif kind == "threshold_alarm":
        registers = {
            register.address
            for register in [*device.writable_holding_registers, *device.holding_registers]
        }
        for key in ("value_register", "setpoint_register", "delay_register"):
            if key == "delay_register" and key not in settings:
                continue
            address = settings.get(key)
            if isinstance(address, bool) or not isinstance(address, int) or address not in registers:
                raise ValueError(f"{label}: {key} must reference a configured holding register")
        for key in ("low", "absolute"):
            if key in settings and not isinstance(settings[key], bool):
                raise ValueError(f"{label}: {key} must be a boolean")
    else:
        raise ValueError(f"{label}: unsupported coil automation type {kind!r}")


def _validate_points(
    device: Equipment,
    group_name: str,
    points: Sequence[Coil | Register | WritableRegister],
) -> None:
    occupied: set[int] = set()
    for point in points:
        if not point.name.strip():
            raise ValueError(f"{device.name}: point names cannot be empty")
        start = device.protocol_address(point.address)
        width = 1 if isinstance(point, Coil) else register_width(point.data_type)
        span = set(range(start, start + width))
        if max(span) >= device.datastore_size:
            raise ValueError(f"{device.name}: address {point.address} exceeds the datastore size")
        if occupied & span:
            raise ValueError(f"{device.name}: address {point.address} overlaps another {group_name} point")
        occupied.update(span)


def _validate_integer_automation(register: Register, label: str) -> None:
    limits = INTEGER_REGISTER_LIMITS.get(register.data_type)
    if limits is None:
        return
    low, high = _automation_range(register.automation, label)
    if low < limits[0] or high > limits[1]:
        raise ValueError(
            f"{label}: automation range must be between {limits[0]} and {limits[1]} "
            f"for {register.data_type}"
        )


def _automation_range(
    automation: tuple[str, dict[str, Any]], label: str
) -> tuple[float, float]:
    kind, settings = automation
    if kind == "sine":
        amplitude = abs(settings["amplitude"])
        return settings["offset"] - amplitude, settings["offset"] + amplitude
    if kind == "linear":
        return min(settings["start"], settings["end"]), max(settings["start"], settings["end"])
    if kind == "coil_gated":
        low, high = _automation_range(settings["source"], label)
        return min(0, low), max(0, high)
    if kind == "manual_override":
        low, high = _automation_range(settings["source"], label)
        return min(0, low), max(100 * settings["manual_scale"], high)
    if kind == "sum":
        ranges = [_automation_range(term, label) for term in settings["terms"]]
        return sum(low for low, _ in ranges), sum(high for _, high in ranges)
    raise ValueError(f"{label}: integer registers require sine or linear sources")


def _validate_automation(
    automation: tuple[str, dict[str, Any]], label: str, coils: set[int],
    writable_floats: set[int],
) -> None:
    kind, settings = automation
    required = {
        "sine": ("amplitude", "period", "offset"),
        "linear": ("duration", "start", "end"),
        "dew_point_fahrenheit": ("temperature", "humidity"),
        "coil_gated": ("coil", "source"),
        "sum": ("terms",),
        "manual_override": ("auto_coil", "manual_register", "manual_scale", "source"),
    }
    if kind not in required:
        raise ValueError(f"{label}: unsupported automation type {kind!r}")
    missing = [key for key in required[kind] if key not in settings]
    if missing:
        raise ValueError(f"{label}: missing automation setting {missing[0]!r}")
    if kind in {"coil_gated", "manual_override"}:
        coil_keys = ["coil"] if kind == "coil_gated" else ["auto_coil"]
        if kind == "manual_override" and "manual_coil" in settings:
            coil_keys.append("manual_coil")
        for key in coil_keys:
            coil = settings[key]
            if isinstance(coil, bool) or not isinstance(coil, int) or coil not in coils:
                raise ValueError(f"{label}: {key} must reference a configured coil address")
        if kind == "manual_override":
            address = settings["manual_register"]
            if isinstance(address, bool) or not isinstance(address, int) or address not in writable_floats:
                raise ValueError(f"{label}: manual_register must reference a writable float32 register")
            scale = settings["manual_scale"]
            if isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(scale) or scale < 0:
                raise ValueError(f"{label}: manual_scale must be a non-negative finite number")
        _validate_automation(settings["source"], f"{label} source", coils, writable_floats)
        return
    if kind == "sum":
        if not isinstance(settings["terms"], list) or not settings["terms"]:
            raise ValueError(f"{label}: sum terms must be a non-empty list")
        for term in settings["terms"]:
            _validate_automation(term, f"{label} term", coils, writable_floats)
        return
    if kind == "dew_point_fahrenheit":
        _validate_automation(settings["temperature"], f"{label} temperature", coils, writable_floats)
        _validate_automation(settings["humidity"], f"{label} humidity", coils, writable_floats)
        return
    for key in required[kind]:
        value = settings[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{label}: automation setting {key!r} must be a finite number")
    duration_key = "period" if kind == "sine" else "duration"
    if settings[duration_key] <= 0:
        raise ValueError(f"{label}: {duration_key} must be greater than zero")


class ConfigurationStore:
    def __init__(self, path: Path, defaults: list[Equipment]) -> None:
        self.path = path
        if not path.exists():
            self.save(defaults)

    def load_document(self) -> dict[str, Any]:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def load(self) -> list[Equipment]:
        return equipment_from_document(self.load_document())

    def save_document(self, document: dict[str, Any]) -> list[Equipment]:
        devices = equipment_from_document(document)
        self.save(devices)
        return devices

    def save(self, devices: list[Equipment]) -> None:
        validate_equipment(devices)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        document = document_from_equipment(devices)
        with NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False) as temporary:
            json.dump(document, temporary, indent=2)
            temporary.write("\n")
            temporary_path = Path(temporary.name)
        temporary_path.replace(self.path)