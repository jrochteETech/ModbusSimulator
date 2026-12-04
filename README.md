# Modbus Simulator

The simulator exposes a web UI for changing devices and point maps while it is running. Configuration changes are validated, saved, and applied to the live Modbus server without restarting the container.

## Run

The external `ignition_ignition-net` Docker network must already exist.

```powershell
docker compose up --build -d
```

| Instance | Modbus TCP | Web UI |
| --- | --- | --- |
| Interview | `localhost:8052` | http://localhost:8082 |
| Trainer | `localhost:8053` | http://localhost:8083 |

Use **Apply changes** after editing a device or point. The new map takes effect immediately. Existing client connections may need to reconnect after unit IDs or point maps change.

## Configuration

Interview seeds `instances/Interview/devices.json` from its `devices.py` on first startup. That host-mounted JSON file preserves its web edits across restarts and redeploys. Delete it and restart Interview to regenerate its defaults.

Trainer runs the code packaged in the image, without host-file overrides. It seeds `/tmp/modbus-trainer/devices.json` inside the container from its packaged `devices.py`. Web edits survive ordinary container restarts, but recreating the container discards them and loads the image's defaults. Host-side Trainer JSON files are not used.

The UI imports and exports both JSON and CSV. CSV is convenient for spreadsheet editing and uses these columns:

```text
device_name,unit_id,zero_based,reverse_word_order,point_type,address,point_name,initial_value,automation_type,automation_settings,data_type
```

`point_type` is one of `coils`, `writable_holding_registers`, `holding_registers`, or `input_registers`. Register `data_type` is `float32` (the default when blank), `int16`, `uint16`, or `uint32`. Integer registers support sine and linear sources, including coil-controlled sources and sums. Older CSV exports without the `data_type` column can still be imported. Automated registers store their parameters as JSON in `automation_settings`, which preserves nested definitions.

The `coil_gated` automation uses a configured coil address and a nested `source`: `{"type":"coil_gated","coil":100,"source":{"type":"sine","amplitude":0.18,"period":55,"offset":1.6}}`. A false coil produces zero; a true coil evaluates the source at the current simulation time. The `sum` automation adds a non-empty list of nested automations in `terms`. Both support JSON/CSV import/export and the web point editor.

The `manual_override` automation uses `auto_coil`, `manual_register` (a writable float32 point), `manual_scale`, and a nested automatic `source`. When `auto_coil` is false, or its optional `manual_coil` is true, the live manual value is clamped to 0-100 and multiplied by `manual_scale`. Otherwise the automatic source runs. Non-finite manual commands log an error and force the affected output to zero. This automation also round-trips through JSON/CSV and the point editor.

Coils can have optional alarm `automation`, preserved through JSON/CSV (using the existing automation columns) and editable in the coil dialog. `threshold_alarm` compares holding-register points using `value_register` and `setpoint_register`, with optional `delay_register` in seconds, `low` (default false), and `absolute` (default false). `any_coil_off` takes a non-empty `coils` list of manually controlled coil addresses. Addresses use the device's configured base. Automated coils are recalculated each update, so direct writes are overwritten; coils without automation remain manually controlled.

The map-specific `crah_chw` automation exposes one shared CHW PID/plant model per CRAH context, using an `output` of `command`, `temperature`, `feedback`, `flow_percent`, `flow`, `deviation`, or `delta_t`. These outputs must use the corresponding zero-based CRAH float32 holding addresses below, with the required tuning registers and enable/mode coils present. Definitions round-trip through JSON/CSV and the point editor; they are not nested source automations.

## Trainer CRAH_V2

Trainer units 4-13 use the supplied CRAH_V2 map with eight fans and zero-based addresses. Configure the Ignition Modbus connection for zero-based addressing and matching 32-bit word order. Set each UDT's `Device` parameter to the connection name and `UnitID` to the corresponding unit. The CHWV PID controls supply-air temperature; enable, auto/manual, and breaker controls affect simulated outputs, and alarm setpoints/delays control the mapped alarm coils. Fan PID tuning and return-air control setpoints remain stored values without closed-loop control.

The UDT's `RA_Fan_CTRL_SP` and `RAT_High_Lim_SP` both address `HRF120` and therefore share one value. The 33 UDT tags without OPC item paths cannot be mapped.

### Enable and auto/manual controls

| Point | Meaning |
| --- | --- |
| `C8` | Unit enable. False zeros fan command, all fan speeds/power, valve command/feedback, and CHW flow/flow percent. |
| `C0` | Fan enable. False zeros fan command and all fan speeds/power, without changing CHW valve operation. |
| `C7` | Fan auto mode. False selects the manual speed command. |
| `C18` | Fan PID manual mode. True selects the manual speed command even when `C7` is true. |
| `HRF72` | Manual fan speed command, in percent. |
| `C1` | CHW valve auto mode. False selects the manual valve command. |
| `HRF55` | Manual CHW valve position command, in percent. |

All addresses are zero-based. For example, unit 4's fan enable is `ns=1;s=[Trainer]4.C0` and its manual speed is `ns=1;s=[Trainer]4.HRF72`.

Enables and individual breakers override manual commands. Disabling a unit/fans does not rewrite mode coils, breaker states, or manual setpoints; re-enabling resumes the selected mode. Manual commands are limited to 0-100% for simulation without changing the stored value. Fan speed feedback is 18 RPM per percent; manual fan power is a simple linear estimate relative to each unit's nominal speed/power. A zero manual fan command produces zero speed and power. CHW valve feedback and flow now respond gradually as described below.

Fan automatic mode retains its existing waveforms. Temperature/pressure sensors and communications remain active when disabled.

### CHWV PID and cooling response

With `C8` enabled and `C1` in auto, the valve modulates to maintain supply-air temperature, **not a separate flow setpoint**:

| Point | Meaning |
| --- | --- |
| `HRF41` | Supply-air temperature setpoint (degrees F) |
| `HRF39` | PID cycle time (seconds, positive; default 1) |
| `HRF45` | Proportional gain (% valve output per degree F; default 1) |
| `HR47` | Integral time (int16 seconds; default 60; zero disables integration) |
| `HR48` | Derivative time (int16 seconds; default 0) |
| `HRF49`, `HRF51` | Automatic output low/high limits (0-100%) |
| `HRF124` | Startup valve position (%; default 20), constrained by auto limits |
| `HRF169` | Maximum CHW flow at 100% valve position (default 100 simulated flow units) |
| `HRF0`, `HRF37` | Valve command and simulated feedback (%) |
| `HRF126`, `HRF128` | Flow percent and actual flow (`feedback / 100 * maximum flow`) |
| `HRF31` | Simulated supply-air temperature |
| `HRF148`, `HRF167` | Command minus feedback deviation, and return-air minus supply-air delta T |

For example, write `ns=1;s=[Trainer]4.HRF41` to change unit 4's temperature target. Existing addresses and wire types are unchanged; no additional Ignition tags are required.

The cooling controller uses error `SAT - SAT_SP` so warmer air opens the valve. It applies proportional, integral (`Kp / Ti`), and derivative-on-measurement (`Kp * Td`) terms, with a tracked output bias for startup/manual transfer, output limiting, and back-calculation anti-windup. Manual-to-auto transfer retains the current valve command where allowed by auto limits. Tuning and setpoint writes take effect live; PID evaluation runs at the requested cycle time, no faster than the simulator's 0.5-second update. Temperature and valve response update every simulation tick. The default conservative tuning takes several simulated minutes to settle.

This is a simple training plant: valve feedback has a 3-second first-order lag; SAT has a 20-second lag toward `RAT - 35 * min(flow / 100, 1)` degrees F. Thus greater flow cools more, up to 35 degrees below return air. SAT starts at the configured initial SAT setpoint; changing the live target does not jump the temperature. Return air retains its simulated waveform. The model does not include pump pressure, chilled-water temperature, or fan-dependent heat transfer, so unreachable targets saturate at the configured output limit rather than being forced to match.

`C1` false bypasses PID and uses `HRF55` (0-100%) while feedback/flow/temperature continue to respond gradually. `C8` false immediately closes the valve, zeros feedback/flow, and resets controller tracking; SAT then warms gradually toward return air. Re-enabling in auto uses startup position. Fan disable alone does not close the valve. Controller/plant state is independent per device and resets on configuration apply/import, restart, or rewinding simulation time.

Negative gain/integral/derivative times, non-positive cycle time, invalid auto limits/startup, negative maximum flow, or non-finite active inputs log an error and close the valve/zero flow. Manual operation bypasses auto tuning validation; unit disable always overrides output. Correcting invalid values allows operation to resume.

### Automatic alarm coils

| Coil | Trigger | Setpoint | Continuous delay (seconds) |
| --- | --- | --- | --- |
| `C10` Fan Fault | Any fan breaker `C100`-`C107` is open | None | Immediate |
| `C17` CHW valve deviating | Absolute deviation `HRF148` >= setpoint | `HRF150` | Immediate |
| `C21` Return-air high | `HRF78` >= setpoint | `HRF153` | `HR152` (int16) |
| `C22` Return-air low | `HRF78` <= setpoint | `HRF156` | `HR155` (int16) |
| `C23` Supply-air high | `HRF31` >= setpoint | `HRF159` | `HR158` (int16) |
| `C24` Supply-air low | `HRF31` <= setpoint | `HRF162` | `HR161` (int16) |
| `C25` Filter differential pressure high | `HRF35` >= setpoint | `HRF165` | `HR164` (int16) |

Threshold alarms include equality. The condition must stay active for the configured delay (default 30 seconds; zero triggers immediately). Returning to normal clears the alarm and resets its timer immediately, without latching or hysteresis. Changing a live setpoint or delay affects the next simulation update. Timers belong to each device context and reset on configuration apply/import or restart.

These alarms remain active even with fans or the unit disabled. Fan Fault clears only when all eight breakers are closed; a normal fan/unit disable alone does not cause a fault. Smoke, leak, and supervisor communication-loss coils remain manually controlled because no threshold sources are mapped. Valve deviation now follows command minus lagged feedback, so fast valve movements can trigger its alarm transiently. Supply-air alarms use the cooling model's temperature.

The filter alarm delay `HR164` is now writable rather than overwritten by automation. Negative delays or non-finite readings/setpoints/delays log an error and force the affected alarm on until valid values return.

### Individual fan breakers in Ignition

Each Trainer CRAH has eight additional writable Boolean coils. These are simulator extensions, not existing CRAH_V2 UDT tags. Add Boolean OPC tags to your UDT or screen's tag folder:

| Fan | Breaker coil | Example OPC item path (connection `Trainer`, unit 4) |
| --- | --- | --- |
| 1 | 100 | `ns=1;s=[Trainer]4.C100` |
| 2 | 101 | `ns=1;s=[Trainer]4.C101` |
| 3 | 102 | `ns=1;s=[Trainer]4.C102` |
| 4 | 103 | `ns=1;s=[Trainer]4.C103` |
| 5 | 104 | `ns=1;s=[Trainer]4.C104` |
| 6 | 105 | `ns=1;s=[Trainer]4.C105` |
| 7 | 106 | `ns=1;s=[Trainer]4.C106` |
| 8 | 107 | `ns=1;s=[Trainer]4.C107` |

Replace `Trainer` with your Ignition connection name and `4` with the CRAH's unit ID (4-13). Bind each Ignition switch to its Boolean tag with write-back enabled:

- **True / On / breaker closed:** the fan follows its auto/manual command if the unit and fans are enabled.
- **False / Off / breaker open:** only that fan's speed feedback and power become zero.
- Total fan power follows the remaining running fans. Opening any breaker activates Fan Fault (`C10`).
- Changes take effect on the next simulation update (every 0.5 seconds), plus Ignition's polling delay.

All breakers default to **on**. Live writes remain until another write, configuration apply/import, or simulator restart; applies/restarts restore configured initial states. These switches do not model coast-down or temperature effects.

Rebuild the image and recreate Trainer to load the new control definitions (a restart alone keeps the saved map):

```powershell
docker compose up --build --force-recreate -d modbus-trainer
```

This resets all saved Trainer UI customizations. Interview is unchanged. Rebuilding an image without recreating the running Trainer container does not reset its configuration.

## Tests

```powershell
$env:PYTHONPATH="$PWD\instances\Interview;$PWD"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v

$env:PYTHONPATH="$PWD\instances\Trainer;$PWD"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```