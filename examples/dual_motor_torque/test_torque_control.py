import unittest
from pathlib import Path
from dataclasses import replace

from torque_control import (
    ConfigurationError,
    ControllerState,
    MotorConfig,
    PID,
    PIDConfig,
    RampPoint,
    SensorCalibration,
    SensorSamples,
    TorqueController,
    ControllerConfig,
    load_config,
)
from simulate import run_simulation


def _sensor(zero_monitor=False, filter_alpha=0.0):
    return SensorCalibration(
        voltage_min_v=0.0,
        voltage_max_v=5.0,
        torque_min_nm=-100.0,
        torque_max_nm=100.0,
        zero_offset_nm=0.0,
        filter_alpha=filter_alpha,
        zero_monitor_when_idle=zero_monitor,
        zero_drift_limit_nm=0.5,
    )


def _pid(kp=0.0, ki=0.0):
    return PIDConfig(
        kp=kp,
        ki=ki,
        kd=0.0,
        integral_min=-2.0,
        integral_max=2.0,
        derivative_alpha=0.0,
    )


def _motor(output_id):
    return MotorConfig(
        output_id=output_id,
        output_min_v=-5.0,
        output_max_v=5.0,
        safe_output_v=0.0,
        output_bias_v=0.0,
        max_abs_torque_nm=20.0,
        pid=_pid(kp=0.1),
    )


def _config(zero_monitor=False, filter_alpha=0.0, load_pid=None):
    return ControllerConfig(
        sample_period_s=0.1,
        initial_common_torque_nm=1.0,
        initial_differential_torque_nm=0.0,
        initial_tolerance_nm=0.1,
        initial_timeout_s=1.0,
        external_hard_limit_nm=30.0,
        load_correction_min_nm=-2.0,
        load_correction_max_nm=2.0,
        load_pid=load_pid or _pid(),
        motor_1_sensor=_sensor(zero_monitor, filter_alpha),
        motor_2_sensor=_sensor(zero_monitor, filter_alpha),
        external_sensor=_sensor(zero_monitor, filter_alpha),
        motor_1=_motor("simulation-only-motor-1"),
        motor_2=_motor("simulation-only-motor-2"),
        ramp_points=(
            RampPoint(0.0, 1.0, 0.0),
            RampPoint(1.0, 5.0, 2.0),
        ),
    )


def _voltage(torque_nm):
    return (torque_nm + 100.0) / 40.0


def _samples(motor_1_nm=1.0, motor_2_nm=1.0, external_nm=2.0):
    return SensorSamples(
        motor_1_v=_voltage(motor_1_nm),
        motor_2_v=_voltage(motor_2_nm),
        external_v=_voltage(external_nm),
    )


class TorqueControllerTests(unittest.TestCase):
    def test_idle_uses_configured_safe_outputs(self):
        result = TorqueController(_config()).update(_samples())
        self.assertEqual(result.state, ControllerState.IDLE)
        self.assertEqual(result.output_voltage_v, {"motor_1": 0.0, "motor_2": 0.0})

    def test_ramp_starts_only_after_initial_torque_is_reached(self):
        controller = TorqueController(_config())
        waiting = controller.update(_samples(0.0, 0.0, 0.0), action="start")
        self.assertEqual(waiting.state, ControllerState.ARMING)
        reached = controller.update(_samples(), dt_s=0.1)
        self.assertEqual(reached.state, ControllerState.RAMPING)
        self.assertAlmostEqual(reached.target_torque_nm["motor_1"], 1.0)
        ramped = controller.update(_samples(), dt_s=0.5)
        self.assertAlmostEqual(ramped.target_torque_nm["motor_1"], 4.0)
        self.assertAlmostEqual(ramped.target_torque_nm["motor_2"], 2.0)

    def test_initial_torque_timeout_latches_safe_fault(self):
        controller = TorqueController(_config())
        controller.update(_samples(0.0, 0.0, 0.0), action="start")
        result = controller.update(_samples(0.0, 0.0, 0.0), dt_s=1.0)
        self.assertEqual(result.state, ControllerState.FAULT)
        self.assertEqual(result.output_voltage_v, {"motor_1": 0.0, "motor_2": 0.0})
        self.assertIn("timeout", result.fault_reason)

    def test_emergency_stop_does_not_wait_for_sensor_readings(self):
        controller = TorqueController(_config())
        result = controller.update(
            SensorSamples(None, None, None, emergency_stop=True)
        )
        self.assertEqual(result.state, ControllerState.ESTOP)
        self.assertEqual(result.output_voltage_v, {"motor_1": 0.0, "motor_2": 0.0})

    def test_missing_sensor_latches_fault_and_reset_returns_to_idle(self):
        controller = TorqueController(_config())
        controller.update(_samples(), action="start")
        result = controller.update(SensorSamples(None, None, None))
        self.assertEqual(result.state, ControllerState.FAULT)
        self.assertIn("missing", result.fault_reason)
        reset = controller.update(_samples(), action="reset")
        self.assertEqual(reset.state, ControllerState.IDLE)

    def test_common_and_differential_torque_are_separate_targets(self):
        controller = TorqueController(_config())
        controller.update(_samples(), action="start")
        controller.update(_samples(), dt_s=0.5)
        result = controller.update(_samples(), dt_s=0.5)
        self.assertAlmostEqual(result.target_torque_nm["motor_1"], 7.0)
        self.assertAlmostEqual(result.target_torque_nm["motor_2"], 3.0)
        self.assertLessEqual(result.output_voltage_v["motor_1"], 5.0)
        self.assertGreaterEqual(result.output_voltage_v["motor_1"], -5.0)

    def test_zero_drift_and_external_overload_trip(self):
        controller = TorqueController(_config(zero_monitor=True))
        drift = controller.update(_samples(1.0, 1.0, 2.0))
        self.assertEqual(drift.state, ControllerState.FAULT)
        self.assertIn("zero drift", drift.fault_reason)

        controller = TorqueController(_config())
        controller.update(_samples(), action="start")
        overload = controller.update(_samples(1.0, 1.0, 31.0))
        self.assertEqual(overload.state, ControllerState.FAULT)
        self.assertIn("hard limit", overload.fault_reason)

    def test_external_overload_is_checked_even_while_idle(self):
        result = TorqueController(_config()).update(_samples(1.0, 1.0, 31.0))
        self.assertEqual(result.state, ControllerState.FAULT)
        self.assertIn("hard limit", result.fault_reason)

    def test_ramp_target_cannot_exceed_external_hard_limit(self):
        config = replace(
            _config(),
            ramp_points=(RampPoint(0.0, 1.0, 0.0), RampPoint(1.0, 16.0, 0.0)),
        )
        controller = TorqueController(config)
        controller.update(_samples(), action="start")
        result = controller.update(_samples(), dt_s=1.0)
        self.assertEqual(result.state, ControllerState.FAULT)
        self.assertIn("requested external torque", result.fault_reason)

    def test_external_feedback_pid_adjusts_common_motor_targets(self):
        controller = TorqueController(_config(load_pid=_pid(kp=0.1)))
        result = controller.update(_samples(1.0, 1.0, 1.0), action="start")
        self.assertAlmostEqual(result.target_torque_nm["motor_1"], 1.1)
        self.assertAlmostEqual(result.target_torque_nm["motor_2"], 1.1)

    def test_hold_freezes_ramp_and_resume_continues(self):
        controller = TorqueController(_config())
        controller.update(_samples(), action="start")
        held = controller.update(_samples(), action="hold", dt_s=0.5)
        self.assertEqual(held.state, ControllerState.HOLD)
        self.assertEqual(held.target_torque_nm["motor_1"], 1.0)
        resumed = controller.update(_samples(), action="resume", dt_s=0.5)
        self.assertEqual(resumed.state, ControllerState.RAMPING)
        self.assertEqual(resumed.target_torque_nm["motor_1"], 4.0)
        advanced = controller.update(_samples(), dt_s=0.5)
        self.assertAlmostEqual(advanced.target_torque_nm["motor_1"], 7.0)

    def test_filter_applies_calibrated_alpha(self):
        controller = TorqueController(_config(filter_alpha=0.5))
        first = controller.update(_samples(0.0, 0.0, 0.0))
        second = controller.update(_samples(10.0, 0.0, 0.0))
        self.assertAlmostEqual(first.motor_torque_nm["motor_1"], 0.0)
        self.assertAlmostEqual(second.motor_torque_nm["motor_1"], 5.0)

    def test_pid_conditional_anti_windup_prevents_integrator_growth(self):
        pid = PID(
            PIDConfig(
                kp=0.0,
                ki=1.0,
                kd=0.0,
                integral_min=-100.0,
                integral_max=100.0,
                derivative_alpha=0.0,
            )
        )
        self.assertEqual(pid.update(100.0, 1.0, -1.0, 1.0), 1.0)
        self.assertEqual(pid.update(-0.5, 1.0, -1.0, 1.0), -0.5)

    def test_pid_output_is_clamped_to_configured_voltage_range(self):
        pid = PID(_pid(kp=100.0))
        self.assertEqual(pid.update(1.0, 0.1, 0.0, 5.0), 5.0)

    def test_synthetic_simulation_reaches_ramp_without_hardware(self):
        trace = run_simulation(3.0)
        self.assertTrue(any(result.state == ControllerState.RAMPING for _, result in trace))
        self.assertFalse(
            any(result.state in (ControllerState.FAULT, ControllerState.ESTOP) for _, result in trace)
        )

    def test_invalid_ramp_and_output_calibration_are_rejected(self):
        with self.assertRaises(ConfigurationError):
            ControllerConfig(
                sample_period_s=0.1,
                initial_common_torque_nm=1.0,
                initial_differential_torque_nm=0.0,
                initial_tolerance_nm=0.1,
                initial_timeout_s=1.0,
                external_hard_limit_nm=30.0,
                load_correction_min_nm=-2.0,
                load_correction_max_nm=2.0,
                load_pid=_pid(),
                motor_1_sensor=_sensor(),
                motor_2_sensor=_sensor(),
                external_sensor=_sensor(),
                motor_1=_motor("motor-1"),
                motor_2=_motor("motor-2"),
                ramp_points=(RampPoint(0.0, 1.0, 0.0),),
            )
        with self.assertRaises(ConfigurationError):
            MotorConfig(
                output_id="invalid",
                output_min_v=-1.0,
                output_max_v=1.0,
                safe_output_v=2.0,
                output_bias_v=0.0,
                max_abs_torque_nm=1.0,
                pid=_pid(),
            )

    def test_unconfigured_calibration_template_is_rejected(self):
        config_path = Path(__file__).with_name("config.template.json")
        with self.assertRaisesRegex(ConfigurationError, "required"):
            load_config(str(config_path))


if __name__ == "__main__":
    unittest.main()
