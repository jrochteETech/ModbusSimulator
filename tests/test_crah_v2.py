from dataclasses import replace
import math
import struct
import unittest

from configuration import (
    document_from_csv,
    document_from_equipment,
    document_to_csv,
    equipment_from_document,
)
from equipment import (
    ChwLoop, Coil, Equipment, Register, WritableRegister, coil_gated, float_to_registers,
    manual_override, sine,
)
from instances.Trainer.devices import CRAH_UNITS


EXPECTED_HOLDING_TYPES = {
    **dict.fromkeys(
        (
            0, 2, 31, 35, 37, 39, 41, 45, 49, 51, 55, 57, 63, 68, 70, 72,
            78, 92, 120, 122, 124, 126, 128, 130, 132, 134, 136, 138, 140,
            142, 144, 146, 148, 150, 153, 156, 159, 162, 165, 167, 169,
        ),
        "float32",
    ),
    **dict.fromkeys((47, 48, 65, 75, 152, 155, 158, 161, 164), "int16"),
    **dict.fromkeys((6, 11, 15, 21, 25, 28, 110, 112), "uint16"),
    **dict.fromkeys((80, 82, 84, 86, 88, 90, 106, 108), "uint32"),
}
EXPECTED_COILS = {
    0, 1, 7, 8, 9, 10, 11, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25,
    *range(100, 108),
}


def read_float(slave, address: int) -> float:
    return struct.unpack(">f", struct.pack(">HH", *slave.getValues(3, address, 2)))[0]


class CrahV2Tests(unittest.TestCase):
    def test_all_trainer_crahs_match_the_udt_wire_map(self) -> None:
        self.assertEqual([device.unit_id for device in CRAH_UNITS], list(range(4, 14)))
        for device in CRAH_UNITS:
            with self.subTest(unit_id=device.unit_id):
                self.assertTrue(device.zero_based)
                self.assertEqual({coil.address for coil in device.coils}, EXPECTED_COILS)
                registers = [*device.writable_holding_registers, *device.holding_registers]
                self.assertEqual(len(registers), len(EXPECTED_HOLDING_TYPES))
                self.assertEqual(
                    {register.address: register.data_type for register in registers},
                    EXPECTED_HOLDING_TYPES,
                )
                self.assertFalse(device.input_registers)
                by_address = {register.address: register for register in registers}
                for fan, (feedback, ecm) in enumerate(
                    zip((6, 11, 28, 21, 25, 15, 110, 112), (80, 82, 84, 86, 88, 90, 106, 108)),
                    start=1,
                ):
                    self.assertEqual(by_address[feedback].name, f"Fan/Fan_{fan:02d}/Fan_Spd_Fdbk")
                    self.assertEqual(by_address[ecm].name, f"Fan/Fan_{fan:02d}/ECM_Address")
                alias = next(register for register in registers if register.address == 120)
                self.assertIn("RA_Fan_CTRL_SP", alias.name)
                self.assertIn("RAT_High_Lim_SP", alias.name)

    def test_crah_values_use_wire_types_and_keep_writes(self) -> None:
        device = CRAH_UNITS[0]
        slave = device.make_context()
        device.update(slave, 0)

        self.assertTrue(slave.getValues(1, 0, 1)[0])
        self.assertTrue(slave.getValues(1, 8, 1)[0])
        self.assertFalse(slave.getValues(1, 10, 1)[0])
        self.assertAlmostEqual(read_float(slave, 31), 56.0)
        self.assertGreater(slave.getValues(3, 6, 1)[0], 1000)
        self.assertEqual(slave.getValues(3, 80, 2), [0, 1])
        fan_power = sum(read_float(slave, address) for address in range(130, 146, 2))
        self.assertAlmostEqual(read_float(slave, 146), fan_power, places=4)

        slave.setValues(3, 41, list(float_to_registers(60.5)))
        slave.setValues(3, 47, [123])
        device.update(slave, 15)
        self.assertFalse(slave.getValues(1, 10, 1)[0])
        self.assertNotAlmostEqual(read_float(slave, 31), 56.0)
        self.assertAlmostEqual(read_float(slave, 41), 60.5)
        self.assertEqual(slave.getValues(3, 47, 1), [123])

    def test_integer_registers_round_trip_and_reverse_only_32_bit_words(self) -> None:
        device = Equipment(
            name="Typed registers",
            unit_id=1,
            zero_based=True,
            reverse_word_order=True,
            writable_holding_registers=[
                WritableRegister(0, "Unsigned 32", 0x12345678, data_type="uint32"),
                WritableRegister(2, "Signed 16", -3, data_type="int16"),
            ],
            holding_registers=[
                Register(3, "Unsigned 16", sine(0, 60, 1500), data_type="uint16"),
            ],
        )
        document = document_from_equipment([device])
        self.assertEqual(document_from_equipment(equipment_from_document(document)), document)
        self.assertEqual(document_from_csv(document_to_csv(document)), document)

        rebuilt = equipment_from_document(document)[0]
        slave = rebuilt.make_context()
        rebuilt.update(slave, 0)
        self.assertEqual(slave.getValues(3, 0, 4), [0x5678, 0x1234, 0xFFFD, 1500])

    def test_each_fan_breaker_controls_only_its_fan_after_config_round_trip(self) -> None:
        document = document_from_equipment(CRAH_UNITS)
        self.assertEqual(document_from_csv(document_to_csv(document)), document)
        devices = equipment_from_document(document_from_csv(document_to_csv(document)))
        for device in devices:
            slave = device.make_context()
            other_slave = device.make_context()
            device.update(slave, 15)
            device.update(other_slave, 15)
            feedback_addresses = (6, 11, 28, 21, 25, 15, 110, 112)
            speeds = [slave.getValues(3, address, 1)[0] for address in feedback_addresses]
            powers = [read_float(slave, address) for address in range(130, 146, 2)]
            for fan, feedback in enumerate(feedback_addresses):
                with self.subTest(unit_id=device.unit_id, fan=fan + 1):
                    self.assertTrue(slave.getValues(1, 100 + fan, 1)[0])
                    slave.setValues(5, 100 + fan, [False])
                    device.update(slave, 15)
                    self.assertFalse(slave.getValues(1, 100 + fan, 1)[0])
                    for other, address in enumerate(feedback_addresses):
                        self.assertEqual(
                            slave.getValues(3, address, 1)[0], 0 if other == fan else speeds[other]
                        )
                        self.assertAlmostEqual(
                            read_float(slave, 130 + other * 2), 0 if other == fan else powers[other]
                        )
                    self.assertAlmostEqual(
                        read_float(slave, 146), sum(powers) - powers[fan], places=4
                    )
                    self.assertTrue(slave.getValues(1, 10, 1)[0])
                    self.assertEqual(other_slave.getValues(3, feedback, 1)[0], speeds[fan])
                    slave.setValues(5, 100 + fan, [True])
                    device.update(slave, 15)
                    self.assertEqual(slave.getValues(3, feedback, 1)[0], speeds[fan])
                    self.assertAlmostEqual(read_float(slave, 146), sum(powers), places=4)

            slave.setValues(15, 100, [False] * 8)
            device.update(slave, 30)
            self.assertEqual(read_float(slave, 146), 0)
            for address in feedback_addresses:
                self.assertEqual(slave.getValues(3, address, 1)[0], 0)
            for address in range(130, 146, 2):
                self.assertEqual(read_float(slave, address), 0)
            slave.setValues(15, 100, [True] * 8)
            device.update(slave, 30)
            device.update(other_slave, 30)
            self.assertEqual(slave.getValues(3, 0, 171), other_slave.getValues(3, 0, 171))

    def test_coil_gating_respects_one_based_addresses_and_word_order(self) -> None:
        device = Equipment(
            "One-based", 1, reverse_word_order=True,
            coils=[Coil(1, "Breaker", True), Coil(2, "Auto", True)],
            writable_holding_registers=[WritableRegister(3, "Manual command", 25)],
            input_registers=[Register(1, "Power", coil_gated(
                1, manual_override(2, 3, sine(0, 60, 2.5)),
            ))],
        )
        slave = device.make_context()
        device.update(slave, 0)
        self.assertEqual(slave.getValues(4, 0, 2), list(float_to_registers(2.5))[::-1])
        slave.setValues(5, 0, [False])
        device.update(slave, 0)
        self.assertEqual(slave.getValues(4, 0, 2), [0, 0])
        slave.setValues(5, 0, [True])
        slave.setValues(5, 1, [False])
        slave.setValues(16, 2, list(float_to_registers(50))[::-1])
        device.update(slave, 0)
        self.assertEqual(slave.getValues(4, 0, 2), list(float_to_registers(50))[::-1])

    def test_enable_commands_override_manual_and_preserve_controls(self) -> None:
        device = equipment_from_document(document_from_equipment([CRAH_UNITS[0]]))[0]
        slave = device.make_context()
        slave.setValues(5, 7, [False])
        slave.setValues(5, 1, [False])
        slave.setValues(16, 72, list(float_to_registers(50)))
        slave.setValues(16, 55, list(float_to_registers(30)))
        slave.setValues(5, 100, [False])
        device.update(slave, 15)
        expected = slave.getValues(3, 0, 171)

        slave.setValues(5, 0, [False])
        device.update(slave, 20)
        for address in (2, *range(130, 148, 2)):
            self.assertEqual(read_float(slave, address), 0)
        for address in (6, 11, 28, 21, 25, 15, 110, 112):
            self.assertEqual(slave.getValues(3, address, 1)[0], 0)
        self.assertAlmostEqual(read_float(slave, 0), 30)
        self.assertAlmostEqual(read_float(slave, 128), 30)

        slave.setValues(5, 0, [True])
        slave.setValues(5, 8, [False])
        device.update(slave, 25)
        for address in (0, 2, 37, 126, 128, *range(130, 148, 2)):
            self.assertEqual(read_float(slave, address), 0)
        for address in (6, 11, 28, 21, 25, 15, 110, 112):
            self.assertEqual(slave.getValues(3, address, 1)[0], 0)
        self.assertGreater(read_float(slave, 31), 0)
        self.assertGreater(read_float(slave, 78), 0)
        self.assertAlmostEqual(read_float(slave, 55), 30)
        self.assertAlmostEqual(read_float(slave, 72), 50)
        self.assertFalse(slave.getValues(1, 100, 1)[0])
        self.assertTrue(slave.getValues(1, 10, 1)[0])

        slave.setValues(5, 8, [True])
        device.update(slave, 15)
        self.assertEqual(slave.getValues(3, 0, 171), expected)

    def test_auto_manual_modes_follow_live_commands_and_return_to_auto(self) -> None:
        document = document_from_equipment(CRAH_UNITS)
        devices = equipment_from_document(document_from_csv(document_to_csv(document)))
        for device in devices:
            slave = device.make_context()
            device.update(slave, 15)
            auto_command = read_float(slave, 2)
            for auto, pid_manual in ((False, False), (False, True), (True, True)):
                for command, percent in ((50, 50), (25, 25), (-10, 0), (120, 100)):
                    with self.subTest(unit=device.unit_id, auto=auto, pid=pid_manual, command=command):
                        slave.setValues(5, 7, [auto])
                        slave.setValues(5, 18, [pid_manual])
                        slave.setValues(5, 1, [False])
                        slave.setValues(16, 72, list(float_to_registers(command)))
                        slave.setValues(16, 55, list(float_to_registers(command)))
                        device.update(slave, 15)
                        self.assertAlmostEqual(read_float(slave, 2), percent)
                        for address in (6, 11, 28, 21, 25, 15, 110, 112):
                            self.assertEqual(slave.getValues(3, address, 1)[0], percent * 18)
                        self.assertAlmostEqual(read_float(slave, 0), percent)
                        self.assertAlmostEqual(read_float(slave, 126), read_float(slave, 37))
                        self.assertAlmostEqual(read_float(slave, 128), read_float(slave, 37))
                        self.assertAlmostEqual(read_float(slave, 72), command)
                        self.assertAlmostEqual(
                            read_float(slave, 146),
                            sum(read_float(slave, address) for address in range(130, 146, 2)),
                            places=4,
                        )
                        if percent == 0:
                            self.assertEqual(read_float(slave, 146), 0)
                        else:
                            self.assertGreater(read_float(slave, 146), 0)
            slave.setValues(5, 7, [True])
            slave.setValues(5, 18, [False])
            slave.setValues(5, 1, [True])
            device.update(slave, 15)
            self.assertAlmostEqual(read_float(slave, 2), auto_command)
            self.assertAlmostEqual(read_float(slave, 0), 100.0)

    def test_chw_pid_settles_after_setpoint_and_return_temperature_steps(self) -> None:
        original = CRAH_UNITS[0]
        device = replace(original, holding_registers=[
            replace(register, automation=sine(0, 60, 75))
            if register.address == 78 else register
            for register in original.holding_registers
        ])
        document = document_from_equipment([device])
        device = equipment_from_document(document_from_csv(document_to_csv(document)))[0]
        slave = device.make_context()
        for tick in range(4801):
            elapsed = tick / 2
            if elapsed == 1200:
                self.assertLess(abs(read_float(slave, 31) - 56), 0.1)
                slave.setValues(16, 41, list(float_to_registers(60)))
            if elapsed == 1800:
                self.assertLess(abs(read_float(slave, 31) - 60), 0.3)
                device = replace(device, holding_registers=[
                    replace(register, automation=sine(0, 60, 80))
                    if register.address == 78 else register
                    for register in device.holding_registers
                ])
            device.update(slave, elapsed)
            self.assertTrue(0 <= read_float(slave, 0) <= 100)
        self.assertLess(abs(read_float(slave, 31) - 60), 0.3)
        self.assertAlmostEqual(read_float(slave, 128), read_float(slave, 37))
        self.assertAlmostEqual(read_float(slave, 167), 80 - read_float(slave, 31), places=4)

    def test_chw_pid_manual_lag_transfer_limits_and_shutdown(self) -> None:
        device = replace(CRAH_UNITS[0], reverse_word_order=True)
        slave = device.make_context()

        def write(address: int, value: float) -> None:
            slave.setValues(16, address, list(float_to_registers(value))[::-1])

        def read(address: int) -> float:
            return struct.unpack(">f", struct.pack(">HH", *slave.getValues(3, address, 2)[::-1]))[0]

        device.update(slave, 0)
        slave.setValues(5, 1, [False])
        write(55, 80)
        write(169, 200)
        device.update(slave, 0.5)
        self.assertEqual(read(0), 80)
        self.assertLess(read(37), 80)
        self.assertTrue(slave.getValues(1, 17, 1)[0])
        for tick in range(2, 61):
            device.update(slave, tick / 2)
        self.assertAlmostEqual(read(37), 80, delta=0.01)
        self.assertAlmostEqual(read(128), read(126) * 2, places=4)
        self.assertFalse(slave.getValues(1, 17, 1)[0])
        slave.setValues(5, 1, [True])
        device.update(slave, 30)
        self.assertEqual(read(0), 80)
        write(51, 40)
        device.update(slave, 30)
        self.assertEqual(read(0), 40)
        slave.setValues(5, 8, [False])
        device.update(slave, 30.5)
        for address in (0, 37, 126, 128):
            self.assertEqual(read(address), 0)
        self.assertEqual(read(55), 80)
        self.assertGreater(read(31), 0)
        slave.setValues(5, 8, [True])
        write(124, 25)
        device.update(slave, 31)
        self.assertEqual(read(0), 25)
        fresh = device.make_context()
        device.update(fresh, 100)
        fresh_command = struct.unpack(">f", struct.pack(">HH", *fresh.getValues(3, 0, 2)[::-1]))[0]
        self.assertEqual(fresh_command, 20)
        self.assertEqual(read(0), 25)

    def test_chw_pid_terms_cycle_and_anti_windup(self) -> None:
        values = dict(
            return_temperature=75., max_flow=0., cycle=2., setpoint=70.,
            kp=2., ti=10., td=3., low=0., high=100., startup=20., manual=40.,
        )
        loop = ChwLoop(75)
        self.assertEqual(loop.step(values, True, True, 0)["command"], 20)
        self.assertEqual(loop.step(values, True, True, 1)["command"], 20)
        self.assertAlmostEqual(loop.step(values, True, True, 2)["command"], 22)
        values["setpoint"] = 69
        self.assertAlmostEqual(loop.step(values, True, True, 4)["command"], 26.4)
        # With Ti disabled, a setpoint step produces only the proportional change.
        values["ti"], values["setpoint"] = 0, 68
        self.assertAlmostEqual(loop.step(values, True, True, 6)["command"], 28.4)

        derivative_loop = ChwLoop(70)
        values.update(setpoint=70., ti=0., startup=20.)
        derivative_loop.step(values, True, True, 0)
        warming = 5 * (1 - math.exp(-2 / 20))
        expected = 20 + 2 * warming + 2 * 3 * warming / 2
        self.assertAlmostEqual(derivative_loop.step(values, True, True, 2)["command"], expected)

        values.update(setpoint=-100., ti=10., td=0., cycle=1.)
        for tick in range(7, 1007):
            loop.step(values, True, True, tick)
        self.assertEqual(loop.command, 100)
        values["setpoint"] = 100
        self.assertEqual(loop.step(values, True, True, 1007)["command"], 0)
        self.assertLess(abs(loop.integral), 100)

    def test_chw_pid_invalid_live_tuning_closes_valve_and_recovers(self) -> None:
        device = CRAH_UNITS[0]
        for address, value in (
            (39, 0), (45, -1), (47, -1), (48, -1), (49, 101), (51, 101),
            (124, -1), (169, -1), (41, float("nan")),
        ):
            with self.subTest(address=address):
                slave = device.make_context()
                original = next(item for item in device.writable_holding_registers if item.address == address)
                words = [int(value) & 0xFFFF] if original.data_type == "int16" else list(float_to_registers(value))
                slave.setValues(16, address, words)
                with self.assertLogs("equipment", level="ERROR") as logged:
                    device.update(slave, 0)
                self.assertIn("closing CHW valve", logged.output[0])
                for output in (0, 37, 126, 128):
                    self.assertEqual(read_float(slave, output), 0)
                restored = [int(original.initial_value)] if original.data_type == "int16" else list(float_to_registers(original.initial_value))
                slave.setValues(16, address, restored)
                device.update(slave, 0.5)
                self.assertEqual(read_float(slave, 0), 20)

    def test_chw_pid_configuration_rejects_missing_inputs_and_wrong_outputs(self) -> None:
        for change in ("missing_gain", "wrong_type", "wrong_output", "wrong_address"):
            document = document_from_equipment([CRAH_UNITS[0]])
            device = document["devices"][0]
            if change == "missing_gain":
                device["writable_holding_registers"] = [
                    point for point in device["writable_holding_registers"] if point["address"] != 45
                ]
            elif change == "wrong_type":
                device["holding_registers"][0]["data_type"] = "uint16"
            elif change == "wrong_output":
                device["holding_registers"][0]["automation"]["output"] = "unknown"
            else:
                device["holding_registers"][0]["address"] = 200
            with self.subTest(change=change), self.assertRaises(ValueError):
                equipment_from_document(document)

    def test_non_finite_manual_commands_stop_outputs_and_report_error(self) -> None:
        device = CRAH_UNITS[0]
        slave = device.make_context()
        slave.setValues(5, 7, [False])
        slave.setValues(5, 1, [False])
        for value in (float("nan"), float("inf"), float("-inf")):
            slave.setValues(16, 72, list(float_to_registers(value)))
            slave.setValues(16, 55, list(float_to_registers(value)))
            with self.subTest(value=value), self.assertLogs("equipment", level="ERROR") as logged:
                device.update(slave, 0)
                self.assertIn("forcing output to zero", logged.output[0])
                for address in (0, 2, 37, 126, 128, *range(130, 148, 2)):
                    self.assertEqual(read_float(slave, address), 0)
                self.assertEqual(slave.getValues(3, 6, 1)[0], 0)

    def test_invalid_manual_references_and_scales_are_rejected(self) -> None:
        for changes in (
            {"auto_coil": 99}, {"manual_coil": 99}, {"manual_register": 73},
            {"manual_register": 80}, {"manual_register": True},
            {"manual_scale": -1}, {"manual_scale": float("nan")},
        ):
            document = document_from_equipment([CRAH_UNITS[0]])
            document["devices"][0]["holding_registers"][2]["automation"] = {
                "type": "manual_override", "auto_coil": 7, "manual_register": 72,
                "manual_scale": 18,
                "source": {"type": "sine", "amplitude": 0, "period": 60, "offset": 1170},
                **changes,
            }
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                equipment_from_document(document)

    def test_threshold_alarms_include_equality_delay_and_auto_clear(self) -> None:
        cases = (
            (21, 78, 153, 152, 75.0, False),
            (22, 78, 156, 155, 75.0, True),
            (23, 31, 159, 158, 56.0, False),
            (24, 31, 162, 161, 56.0, True),
            (25, 35, 165, 164, 0.25, False),
            (17, 148, 150, None, -10.0, False),
        )
        for coil, reading, setpoint, delay, value, low in cases:
            with self.subTest(coil=coil):
                original = CRAH_UNITS[0]
                device = replace(original, holding_registers=[
                    replace(register, automation=sine(0, 60, value))
                    if register.address == reading else register
                    for register in original.holding_registers
                ])
                document = document_from_equipment([device])
                device = equipment_from_document(document_from_csv(document_to_csv(document)))[0]
                slave = device.make_context()
                slave.setValues(16, setpoint, list(float_to_registers(abs(value))))
                if delay is not None:
                    slave.setValues(6, delay, [2])
                device.update(slave, 10)
                self.assertEqual(bool(slave.getValues(1, coil, 1)[0]), delay is None)
                device.update(slave, 11.5)
                self.assertEqual(bool(slave.getValues(1, coil, 1)[0]), delay is None)
                device.update(slave, 12)
                self.assertTrue(slave.getValues(1, coil, 1)[0])
                normal_setpoint = abs(value) - 1 if low else abs(value) + 1
                slave.setValues(16, setpoint, list(float_to_registers(normal_setpoint)))
                device.update(slave, 12.5)
                self.assertFalse(slave.getValues(1, coil, 1)[0])
                slave.setValues(16, setpoint, list(float_to_registers(abs(value))))
                device.update(slave, 13)
                self.assertEqual(bool(slave.getValues(1, coil, 1)[0]), delay is None)
                device.update(slave, 15)
                self.assertTrue(slave.getValues(1, coil, 1)[0])

    def test_fan_fault_tracks_all_breakers_while_disabled_and_cannot_be_forced_off(self) -> None:
        device = CRAH_UNITS[0]
        slave = device.make_context()
        slave.setValues(5, 8, [False])
        slave.setValues(5, 0, [False])
        slave.setValues(5, 100, [False])
        slave.setValues(5, 107, [False])
        slave.setValues(5, 9, [True])
        device.update(slave, 0)
        self.assertTrue(slave.getValues(1, 10, 1)[0])
        slave.setValues(5, 100, [True])
        slave.setValues(5, 10, [False])
        device.update(slave, 0.5)
        self.assertTrue(slave.getValues(1, 10, 1)[0])
        slave.setValues(5, 107, [True])
        device.update(slave, 1)
        self.assertFalse(slave.getValues(1, 10, 1)[0])
        self.assertTrue(slave.getValues(1, 9, 1)[0])

    def test_alarm_timers_reset_when_normal_and_are_isolated_per_context(self) -> None:
        device = CRAH_UNITS[0]
        slave = device.make_context()
        other = device.make_context()
        slave.setValues(16, 153, list(float_to_registers(70)))
        slave.setValues(6, 152, [2])
        slave.setValues(5, 8, [False])
        device.update(slave, 0)
        device.update(slave, 1)
        self.assertFalse(slave.getValues(1, 21, 1)[0])
        slave.setValues(16, 153, list(float_to_registers(90)))
        device.update(slave, 1.5)
        slave.setValues(16, 153, list(float_to_registers(70)))
        device.update(slave, 2)
        device.update(slave, 3.5)
        self.assertFalse(slave.getValues(1, 21, 1)[0])
        device.update(slave, 4)
        device.update(other, 4)
        self.assertTrue(slave.getValues(1, 21, 1)[0])
        self.assertFalse(other.getValues(1, 21, 1)[0])
        device.update(slave, 0)
        self.assertFalse(slave.getValues(1, 21, 1)[0])
        slave.setValues(6, 152, [0])
        device.update(slave, 0)
        self.assertTrue(slave.getValues(1, 21, 1)[0])
        fresh = device.make_context()
        fresh.setValues(16, 153, list(float_to_registers(70)))
        device.update(fresh, 100)
        self.assertFalse(fresh.getValues(1, 21, 1)[0])

    def test_alarm_reads_respect_address_base_and_word_order(self) -> None:
        document = {
            "version": 1,
            "devices": [{
                "name": "Alarm test", "unit_id": 1, "reverse_word_order": True,
                "coils": [{"address": 1, "name": "High", "automation": {
                    "type": "threshold_alarm", "value_register": 1, "setpoint_register": 3,
                    "delay_register": 5,
                }}],
                "writable_holding_registers": [
                    {"address": 1, "name": "Reading", "initial_value": 5.5},
                    {"address": 3, "name": "Setpoint", "initial_value": 5.5},
                    {"address": 5, "name": "Delay", "initial_value": 0, "data_type": "int16"},
                ],
            }],
        }
        device = equipment_from_document(document)[0]
        slave = device.make_context()
        device.update(slave, 0)
        self.assertTrue(slave.getValues(1, 0, 1)[0])
        slave.setValues(16, 2, list(float_to_registers(6))[::-1])
        device.update(slave, 1)
        self.assertFalse(slave.getValues(1, 0, 1)[0])
        slave.setValues(16, 2, list(float_to_registers(float("nan")))[::-1])
        with self.assertLogs("equipment", level="ERROR"):
            device.update(slave, 2)
        self.assertTrue(slave.getValues(1, 0, 1)[0])
        slave.setValues(16, 2, list(float_to_registers(6))[::-1])
        slave.setValues(6, 4, [0xFFFF])
        with self.assertLogs("equipment", level="ERROR"):
            device.update(slave, 3)
        self.assertTrue(slave.getValues(1, 0, 1)[0])

    def test_invalid_coil_automation_is_rejected(self) -> None:
        for automation in (
            {"type": "any_coil_off", "coils": []},
            {"type": "any_coil_off", "coils": [99]},
            {"type": "any_coil_off", "coils": [10]},
            {"type": "any_coil_off", "coils": [True]},
            {"type": "threshold_alarm", "value_register": 32, "setpoint_register": 153},
            {"type": "threshold_alarm", "value_register": 78, "setpoint_register": 154},
            {"type": "threshold_alarm", "value_register": 78, "setpoint_register": 153, "delay_register": 154},
            {"type": "threshold_alarm", "value_register": 78, "setpoint_register": 153, "low": "false"},
            {"type": "sine", "amplitude": 0, "period": 60, "offset": 1},
        ):
            document = document_from_equipment([CRAH_UNITS[0]])
            document["devices"][0]["coils"][4]["automation"] = automation
            with self.subTest(automation=automation), self.assertRaises(ValueError):
                equipment_from_document(document)

    def test_invalid_breaker_automation_is_rejected(self) -> None:
        for automation in (
            {"type": "coil_gated", "coil": 99, "source": {"type": "sine", "amplitude": 0, "period": 60, "offset": 1}},
            {"type": "coil_gated", "coil": True, "source": {"type": "sine", "amplitude": 0, "period": 60, "offset": 1}},
            {"type": "sum", "terms": []},
            {"type": "sum", "terms": [{"type": "coil_gated", "coil": 99, "source": {"type": "sine", "amplitude": 0, "period": 60, "offset": 1}}]},
            {"type": "coil_gated", "coil": 100, "source": {"type": "sine", "amplitude": 0, "period": 60, "offset": 65536}},
        ):
            document = document_from_equipment([CRAH_UNITS[0]])
            feedback = document["devices"][0]["holding_registers"][2]
            feedback["automation"] = automation
            with self.subTest(automation=automation), self.assertRaises(ValueError):
                equipment_from_document(document)

    def test_invalid_integer_values_and_overlapping_widths_are_rejected(self) -> None:
        cases = [
            Equipment("Bad initial", 1, zero_based=True, writable_holding_registers=[
                WritableRegister(0, "Value", 65536, data_type="uint16"),
            ]),
            Equipment("Fractional initial", 1, zero_based=True, writable_holding_registers=[
                WritableRegister(0, "Value", 1.5, data_type="int16"),
            ]),
            Equipment("Bad automation", 1, zero_based=True, holding_registers=[
                Register(0, "Value", sine(20, 60, 65530), data_type="uint16"),
            ]),
            Equipment("Overlap", 1, zero_based=True, holding_registers=[
                Register(0, "Float", sine(0, 60, 1)),
                Register(1, "Integer", sine(0, 60, 1), data_type="uint16"),
            ]),
        ]
        for device in cases:
            with self.subTest(device=device.name), self.assertRaises(ValueError):
                equipment_from_document(document_from_equipment([device]))

    def test_legacy_csv_still_imports_float_registers(self) -> None:
        content = (
            "device_name,unit_id,zero_based,reverse_word_order,point_type,address,"
            "point_name,initial_value,automation_type,automation_settings\n"
            "Legacy,1,false,false,writable_holding_registers,1,Setpoint,42,,\n"
        )
        device = equipment_from_document(document_from_csv(content))[0]
        self.assertEqual(device.writable_holding_registers[0].data_type, "float32")


if __name__ == "__main__":
    unittest.main()
