# Dual-motor torque control kernel (portable prototype)

This folder is a **hardware-independent Python prototype**, not a LabVIEW VI,
DAQmx driver, or validated motor controller. It is intentionally isolated from
the repository's LabVIEW 2019 gRPC VIs. The repository does not contain a
LabVIEW 2016 motor-control project, and this prototype does not claim to
compile or run in LabVIEW 2016.

The kernel implements:

- Two independent motor-torque PID loops, a common-mode ramp and differential
  torque command.
- A calibrated external torque sensor with linear unit conversion and
  configurable first-order filtering; its PID supplies a common-mode load
  correction.
- Initial-torque acquisition before the loading profile begins, plus hold,
  resume, and stop state transitions.
- Voltage and torque clamping, conditional-integrator anti-windup, missing or
  out-of-range sensor faults, optional unloaded-idle zero-drift monitoring,
  overload trips, and a latched emergency-stop state.

## Calibration and hardware integration

`config.template.json` is intentionally incomplete. Every `null` must be
replaced with measured, reviewed values before `load_config()` accepts it:
sample period; sensor voltage and torque endpoints, zero offsets, filter
coefficients and drift thresholds; output identifiers, voltage limits, safe
outputs and biases; torque limits; PID gains and integral bounds; initial
targets, tolerance, timeout; external-load limits; and ramp points.
`output_id` is only a logical identifier here; it does not select or open a
physical channel.

Motor PID gains map torque error to volts; its integral bounds are volts. The
external-load PID maps total-load torque error to a per-motor common-mode
correction; its integral bounds and output limits are also per-motor torque.
Use measured, stable tuning values and confirm loop polarity before enabling a
drive.

The prototype requires two motor-torque feedback samples and one external
load-torque sample on every control update. A single shared load sensor cannot
by itself close two independent motor-torque loops. If the real rig lacks
per-motor feedback, its topology must be resolved before claiming individual
motor torque control.

The host must acquire all three channels at the configured interval, pass
`None` for missing or stale samples, execute the returned output voltages, and
provide an independent hardware emergency-stop path. The configured
`safe_output_v` is an application choice, not a guarantee of safe de-energized
hardware behavior. Confirm output polarity, drive enable behavior, limits,
interlocks, and mechanical guarding with the actual drive and test rig before
any hardware use. Idle zero-drift monitoring is only appropriate when the rig
is known to be unloaded; otherwise leave it disabled and use a validated
calibration procedure.

No acquisition loop, user interface, real-time scheduling, DAQmx integration,
hardware calibration, or LabVIEW wrapper is included. These require the actual
LabVIEW 2016 project, target hardware, sensor topology, and verified output
adapter. Do not copy the synthetic test values into a hardware configuration.

## Run the synthetic tests

From the repository root, using Python 3.7 or newer:

```powershell
python -m unittest discover -s examples/dual_motor_torque -p "test_*.py" -v
```

For a printed synthetic torque/output trace (duration in seconds):

```powershell
python examples/dual_motor_torque/simulate.py 3
```

Tests use synthetic torque and voltage values only; they verify controller
logic, not a real plant, the analog hardware, or LabVIEW compilation.
