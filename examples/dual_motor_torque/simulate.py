"""Run a synthetic, hardware-free demonstration of the torque control kernel."""

import sys

from torque_control import (
    ControllerConfig,
    PIDConfig,
    RampPoint,
    MotorConfig,
    SensorCalibration,
    SensorSamples,
    TorqueController,
)


def _synthetic_sensor():
    return SensorCalibration(
        voltage_min_v=0.0,
        voltage_max_v=5.0,
        torque_min_nm=-25.0,
        torque_max_nm=25.0,
        zero_offset_nm=0.0,
        filter_alpha=0.5,
        zero_monitor_when_idle=False,
        zero_drift_limit_nm=0.5,
    )


def _synthetic_pid(kp, ki, lower, upper):
    return PIDConfig(
        kp=kp,
        ki=ki,
        kd=0.0,
        integral_min=lower,
        integral_max=upper,
        derivative_alpha=0.5,
    )


def synthetic_config():
    """Return invented parameters for simulation only, never for hardware."""
    motor_pid = _synthetic_pid(0.1, 0.3, -2.0, 2.0)
    motor_1 = MotorConfig(
        output_id="SIMULATION_ONLY_MOTOR_1",
        output_min_v=0.0,
        output_max_v=5.0,
        safe_output_v=2.5,
        output_bias_v=2.5,
        max_abs_torque_nm=20.0,
        pid=motor_pid,
    )
    motor_2 = MotorConfig(
        output_id="SIMULATION_ONLY_MOTOR_2",
        output_min_v=0.0,
        output_max_v=5.0,
        safe_output_v=2.5,
        output_bias_v=2.5,
        max_abs_torque_nm=20.0,
        pid=motor_pid,
    )
    return ControllerConfig(
        sample_period_s=0.01,
        initial_common_torque_nm=1.0,
        initial_differential_torque_nm=0.0,
        initial_tolerance_nm=0.2,
        initial_timeout_s=3.0,
        external_hard_limit_nm=40.0,
        load_correction_min_nm=-3.0,
        load_correction_max_nm=3.0,
        load_pid=_synthetic_pid(0.01, 0.02, -1.0, 1.0),
        motor_1_sensor=_synthetic_sensor(),
        motor_2_sensor=_synthetic_sensor(),
        external_sensor=_synthetic_sensor(),
        motor_1=motor_1,
        motor_2=motor_2,
        ramp_points=(
            RampPoint(0.0, 1.0, 0.0),
            RampPoint(2.0, 5.0, 2.0),
        ),
    )


def _voltage_from_torque(torque_nm):
    return (torque_nm + 25.0) / 10.0


def run_simulation(duration_s=3.0):
    """Return controller telemetry from an intentionally simple synthetic plant."""
    config = synthetic_config()
    controller = TorqueController(config)
    torque = {"motor_1": 0.0, "motor_2": 0.0}
    period = config.sample_period_s
    step_count = int(duration_s / period)
    trace = []

    for index in range(step_count):
        samples = SensorSamples(
            motor_1_v=_voltage_from_torque(torque["motor_1"]),
            motor_2_v=_voltage_from_torque(torque["motor_2"]),
            external_v=_voltage_from_torque(torque["motor_1"] + torque["motor_2"]),
        )
        result = controller.update(
            samples,
            action="start" if index == 0 else None,
            dt_s=period,
        )
        trace.append((index * period, result))
        if result.state.value in ("FAULT", "ESTOP"):
            break

        for name in ("motor_1", "motor_2"):
            requested = (result.output_voltage_v[name] - 2.5) * 10.0
            requested = max(-20.0, min(20.0, requested))
            torque[name] += 0.1 * (requested - torque[name])
    return trace


def main():
    try:
        duration_s = float(sys.argv[1]) if len(sys.argv) > 1 else 3.0
    except ValueError:
        print("duration must be numeric", file=sys.stderr)
        return 2
    if duration_s <= 0.0:
        print("duration must be positive", file=sys.stderr)
        return 2

    print("SYNTHETIC SIMULATION ONLY - no hardware is accessed")
    print("time_s,state,motor_1_Nm,motor_2_Nm,external_Nm,out_1_V,out_2_V,status")
    config = synthetic_config()
    display_stride = max(1, int(0.1 / config.sample_period_s))
    for index, (time_s, result) in enumerate(run_simulation(duration_s)):
        if index % display_stride == 0:
            print(
                "{:.2f},{},{:.3f},{:.3f},{:.3f},{:.3f},{:.3f},{}".format(
                    time_s,
                    result.state.value,
                    result.motor_torque_nm.get("motor_1", 0.0),
                    result.motor_torque_nm.get("motor_2", 0.0),
                    result.external_torque_nm or 0.0,
                    result.output_voltage_v["motor_1"],
                    result.output_voltage_v["motor_2"],
                    result.status,
                )
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
