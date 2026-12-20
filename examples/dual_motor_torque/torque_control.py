"""Hardware-independent dual-motor torque control kernel.

This module contains control math and state management only. A LabVIEW VI or
other host must provide calibrated sensor samples and apply the returned analog
outputs through a separately validated hardware adapter.
"""

import json
import math
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Optional, Tuple


class ConfigurationError(ValueError):
    pass


class SensorError(ValueError):
    pass


class ControllerError(ValueError):
    pass


class ControllerState(Enum):
    IDLE = "IDLE"
    ARMING = "ARMING"
    RAMPING = "RAMPING"
    HOLD = "HOLD"
    FAULT = "FAULT"
    ESTOP = "ESTOP"


def _finite(value: float, name: str) -> float:
    value = float(value)
    if not math.isfinite(value):
        raise ConfigurationError("{} must be finite".format(name))
    return value


def _required(mapping: dict, key: str, path: str):
    if key not in mapping or mapping[key] is None:
        raise ConfigurationError("{} is required; calibrate/configure it".format(path))
    return mapping[key]


def _clip(value: float, lower: float, upper: float) -> float:
    return min(max(value, lower), upper)


@dataclass(frozen=True)
class SensorCalibration:
    voltage_min_v: float
    voltage_max_v: float
    torque_min_nm: float
    torque_max_nm: float
    zero_offset_nm: float
    filter_alpha: float
    zero_monitor_when_idle: bool
    zero_drift_limit_nm: float

    def __post_init__(self):
        for name in (
            "voltage_min_v",
            "voltage_max_v",
            "torque_min_nm",
            "torque_max_nm",
            "zero_offset_nm",
            "filter_alpha",
            "zero_drift_limit_nm",
        ):
            _finite(getattr(self, name), name)
        if self.voltage_max_v <= self.voltage_min_v:
            raise ConfigurationError("sensor voltage_max_v must exceed voltage_min_v")
        if self.torque_max_nm <= self.torque_min_nm:
            raise ConfigurationError("sensor torque_max_nm must exceed torque_min_nm")
        if not 0.0 <= self.filter_alpha < 1.0:
            raise ConfigurationError("sensor filter_alpha must be in [0, 1)")
        if self.zero_drift_limit_nm <= 0.0:
            raise ConfigurationError("sensor zero_drift_limit_nm must be positive")
        if not isinstance(self.zero_monitor_when_idle, bool):
            raise ConfigurationError("zero_monitor_when_idle must be true or false")

    @classmethod
    def from_dict(cls, data: dict, path: str):
        numeric_fields = (
            "voltage_min_v",
            "voltage_max_v",
            "torque_min_nm",
            "torque_max_nm",
            "zero_offset_nm",
            "filter_alpha",
            "zero_drift_limit_nm",
        )
        values = {
            name: _finite(_required(data, name, path + "." + name), path + "." + name)
            for name in numeric_fields
        }
        values["zero_monitor_when_idle"] = _required(
            data, "zero_monitor_when_idle", path + ".zero_monitor_when_idle"
        )
        return cls(**values)

    def convert(self, voltage_v: Optional[float], name: str) -> float:
        if voltage_v is None:
            raise SensorError("{} sample is missing".format(name))
        try:
            voltage_v = float(voltage_v)
        except (TypeError, ValueError):
            raise SensorError("{} sample is not numeric".format(name))
        if not math.isfinite(voltage_v):
            raise SensorError("{} sample is not finite".format(name))
        if not self.voltage_min_v <= voltage_v <= self.voltage_max_v:
            raise SensorError("{} voltage is outside its calibrated range".format(name))
        fraction = (voltage_v - self.voltage_min_v) / (
            self.voltage_max_v - self.voltage_min_v
        )
        torque = self.torque_min_nm + fraction * (
            self.torque_max_nm - self.torque_min_nm
        )
        return torque - self.zero_offset_nm


@dataclass(frozen=True)
class PIDConfig:
    kp: float
    ki: float
    kd: float
    integral_min: float
    integral_max: float
    derivative_alpha: float

    def __post_init__(self):
        for name in ("kp", "ki", "kd", "integral_min", "integral_max", "derivative_alpha"):
            _finite(getattr(self, name), name)
        if self.integral_max < self.integral_min:
            raise ConfigurationError("PID integral_max must not be less than integral_min")
        if not 0.0 <= self.derivative_alpha < 1.0:
            raise ConfigurationError("PID derivative_alpha must be in [0, 1)")

    @classmethod
    def from_dict(cls, data: dict, path: str):
        fields = (
            "kp",
            "ki",
            "kd",
            "integral_min",
            "integral_max",
            "derivative_alpha",
        )
        values = {
            name: _finite(_required(data, name, path + "." + name), path + "." + name)
            for name in fields
        }
        return cls(**values)


class PID:
    def __init__(self, config: PIDConfig):
        self.config = config
        self.reset()

    def reset(self):
        self._integral = 0.0
        self._previous_error = None
        self._filtered_derivative = 0.0

    def update(
        self,
        error: float,
        dt_s: float,
        output_min: float,
        output_max: float,
        bias: float = 0.0,
    ) -> float:
        if dt_s <= 0.0 or not math.isfinite(dt_s):
            raise ControllerError("PID dt_s must be finite and positive")

        if self._previous_error is None:
            derivative = 0.0
        else:
            raw_derivative = (error - self._previous_error) / dt_s
            alpha = self.config.derivative_alpha
            derivative = (
                alpha * self._filtered_derivative + (1.0 - alpha) * raw_derivative
            )
        self._previous_error = error
        self._filtered_derivative = derivative

        candidate_integral = _clip(
            self._integral + self.config.ki * error * dt_s,
            self.config.integral_min,
            self.config.integral_max,
        )
        candidate = (
            bias
            + self.config.kp * error
            + candidate_integral
            + self.config.kd * derivative
        )
        saturated = _clip(candidate, output_min, output_max)
        drives_further_into_saturation = (
            (candidate > output_max and error > 0.0)
            or (candidate < output_min and error < 0.0)
        )
        if not drives_further_into_saturation:
            self._integral = candidate_integral
            candidate = (
                bias
                + self.config.kp * error
                + self._integral
                + self.config.kd * derivative
            )
            saturated = _clip(candidate, output_min, output_max)
        return saturated


@dataclass(frozen=True)
class MotorConfig:
    output_id: str
    output_min_v: float
    output_max_v: float
    safe_output_v: float
    output_bias_v: float
    max_abs_torque_nm: float
    pid: PIDConfig

    def __post_init__(self):
        if not self.output_id or not isinstance(self.output_id, str):
            raise ConfigurationError("motor output_id must identify a configured output")
        for name in (
            "output_min_v",
            "output_max_v",
            "safe_output_v",
            "output_bias_v",
            "max_abs_torque_nm",
        ):
            _finite(getattr(self, name), name)
        if self.output_max_v <= self.output_min_v:
            raise ConfigurationError("motor output_max_v must exceed output_min_v")
        if not self.output_min_v <= self.safe_output_v <= self.output_max_v:
            raise ConfigurationError("motor safe_output_v must be within output limits")
        if not self.output_min_v <= self.output_bias_v <= self.output_max_v:
            raise ConfigurationError("motor output_bias_v must be within output limits")
        if self.max_abs_torque_nm <= 0.0:
            raise ConfigurationError("motor max_abs_torque_nm must be positive")

    @classmethod
    def from_dict(cls, data: dict, path: str):
        output_id = _required(data, "output_id", path + ".output_id")
        if not isinstance(output_id, str):
            raise ConfigurationError(path + ".output_id must be a string")
        values = {
            name: _finite(_required(data, name, path + "." + name), path + "." + name)
            for name in (
                "output_min_v",
                "output_max_v",
                "safe_output_v",
                "output_bias_v",
                "max_abs_torque_nm",
            )
        }
        return cls(
            output_id=output_id,
            pid=PIDConfig.from_dict(_required(data, "pid", path + ".pid"), path + ".pid"),
            **values
        )


@dataclass(frozen=True)
class RampPoint:
    time_s: float
    common_torque_nm: float
    differential_torque_nm: float

    @classmethod
    def from_dict(cls, data: dict, path: str):
        values = {
            name: _finite(_required(data, name, path + "." + name), path + "." + name)
            for name in ("time_s", "common_torque_nm", "differential_torque_nm")
        }
        return cls(**values)


@dataclass(frozen=True)
class ControllerConfig:
    sample_period_s: float
    initial_common_torque_nm: float
    initial_differential_torque_nm: float
    initial_tolerance_nm: float
    initial_timeout_s: float
    external_hard_limit_nm: float
    load_correction_min_nm: float
    load_correction_max_nm: float
    load_pid: PIDConfig
    motor_1_sensor: SensorCalibration
    motor_2_sensor: SensorCalibration
    external_sensor: SensorCalibration
    motor_1: MotorConfig
    motor_2: MotorConfig
    ramp_points: Tuple[RampPoint, ...]

    def __post_init__(self):
        for name in (
            "sample_period_s",
            "initial_common_torque_nm",
            "initial_differential_torque_nm",
            "initial_tolerance_nm",
            "initial_timeout_s",
            "external_hard_limit_nm",
            "load_correction_min_nm",
            "load_correction_max_nm",
        ):
            _finite(getattr(self, name), name)
        if self.sample_period_s <= 0.0:
            raise ConfigurationError("sample_period_s must be positive")
        if self.initial_tolerance_nm <= 0.0 or self.initial_timeout_s <= 0.0:
            raise ConfigurationError("initial tolerance and timeout must be positive")
        if self.external_hard_limit_nm <= 0.0:
            raise ConfigurationError("external_hard_limit_nm must be positive")
        if self.load_correction_max_nm < self.load_correction_min_nm:
            raise ConfigurationError("load correction maximum must not be below minimum")
        if len(self.ramp_points) < 2:
            raise ConfigurationError("ramp_points must contain at least two points")
        if self.ramp_points[0].time_s != 0.0:
            raise ConfigurationError("first ramp point time_s must be zero")
        if (
            self.ramp_points[0].common_torque_nm != self.initial_common_torque_nm
            or self.ramp_points[0].differential_torque_nm
            != self.initial_differential_torque_nm
        ):
            raise ConfigurationError(
                "first ramp point must match the initial common and differential torque"
            )
        for previous, current in zip(self.ramp_points, self.ramp_points[1:]):
            if current.time_s <= previous.time_s:
                raise ConfigurationError("ramp point times must be strictly increasing")

    @classmethod
    def from_dict(cls, data: dict):
        ramp_data = _required(data, "ramp_points", "ramp_points")
        if not isinstance(ramp_data, list):
            raise ConfigurationError("ramp_points must be an array")
        try:
            ramp_points = tuple(
                RampPoint.from_dict(point, "ramp_points[{}]".format(index))
                for index, point in enumerate(ramp_data)
            )
        except (TypeError, AttributeError):
            raise ConfigurationError("each ramp point must be an object")

        def sensor(name: str) -> SensorCalibration:
            return SensorCalibration.from_dict(
                _required(data, name, name), name
            )

        motor_data = _required(data, "motors", "motors")
        scalar_fields = (
            "sample_period_s",
            "initial_common_torque_nm",
            "initial_differential_torque_nm",
            "initial_tolerance_nm",
            "initial_timeout_s",
            "external_hard_limit_nm",
            "load_correction_min_nm",
            "load_correction_max_nm",
        )
        values = {name: _required(data, name, name) for name in scalar_fields}
        values = {name: _finite(value, name) for name, value in values.items()}
        return cls(
            **values,
            load_pid=PIDConfig.from_dict(_required(data, "load_pid", "load_pid"), "load_pid"),
            motor_1_sensor=sensor("motor_1_sensor"),
            motor_2_sensor=sensor("motor_2_sensor"),
            external_sensor=sensor("external_sensor"),
            motor_1=MotorConfig.from_dict(
                _required(motor_data, "motor_1", "motors.motor_1"), "motors.motor_1"
            ),
            motor_2=MotorConfig.from_dict(
                _required(motor_data, "motor_2", "motors.motor_2"), "motors.motor_2"
            ),
            ramp_points=ramp_points
        )


def load_config(path: str) -> ControllerConfig:
    with open(path, "r", encoding="utf-8") as config_file:
        data = json.load(config_file)
    if not isinstance(data, dict):
        raise ConfigurationError("configuration root must be a JSON object")
    return ControllerConfig.from_dict(data)


@dataclass(frozen=True)
class SensorSamples:
    motor_1_v: Optional[float]
    motor_2_v: Optional[float]
    external_v: Optional[float]
    emergency_stop: bool = False


@dataclass(frozen=True)
class ControllerOutput:
    state: ControllerState
    status: str
    fault_reason: Optional[str]
    motor_torque_nm: Dict[str, float]
    external_torque_nm: Optional[float]
    target_torque_nm: Dict[str, float]
    output_voltage_v: Dict[str, float]


class _LowPassFilter:
    def __init__(self, alpha: float):
        self.alpha = alpha
        self.value = None

    def reset(self):
        self.value = None

    def update(self, sample: float) -> float:
        if self.value is None:
            self.value = sample
        else:
            self.value = self.alpha * self.value + (1.0 - self.alpha) * sample
        return self.value


class TorqueController:
    ACTIONS = ("start", "stop", "hold", "resume", "emergency_stop", "reset")

    def __init__(self, config: ControllerConfig):
        self.config = config
        self.state = ControllerState.IDLE
        self.fault_reason = None
        self._arm_elapsed_s = 0.0
        self._ramp_elapsed_s = 0.0
        self._held_reference = None
        self._resume_state = None
        self._filters = {
            "motor_1": _LowPassFilter(config.motor_1_sensor.filter_alpha),
            "motor_2": _LowPassFilter(config.motor_2_sensor.filter_alpha),
            "external": _LowPassFilter(config.external_sensor.filter_alpha),
        }
        self._motor_pids = {
            "motor_1": PID(config.motor_1.pid),
            "motor_2": PID(config.motor_2.pid),
        }
        self._load_pid = PID(config.load_pid)
        self._last_torque = {}
        self._last_external_torque = None
        self._last_target = {}

    def update(
        self,
        samples: SensorSamples,
        action: Optional[str] = None,
        dt_s: Optional[float] = None,
    ) -> ControllerOutput:
        dt = self.config.sample_period_s if dt_s is None else float(dt_s)
        if not math.isfinite(dt) or dt <= 0.0:
            raise ControllerError("dt_s must be finite and positive")
        if action is not None and action not in self.ACTIONS:
            raise ControllerError("unknown action: {}".format(action))
        if not isinstance(samples.emergency_stop, bool):
            raise ControllerError("emergency_stop must be true or false")

        if samples.emergency_stop or action == "emergency_stop":
            self.state = ControllerState.ESTOP
            self.fault_reason = "emergency stop is active"
            self._reset_pids()
            return self._output()
        if self.state in (ControllerState.FAULT, ControllerState.ESTOP) and action != "reset":
            return self._output()

        try:
            torque = self._read_torques(samples)
        except SensorError as error:
            if self.state != ControllerState.ESTOP:
                self._latch_fault(str(error))
            return self._output()
        self._last_torque = torque
        self._last_external_torque = torque["external"]

        if self.state in (ControllerState.FAULT, ControllerState.ESTOP):
            if action == "reset":
                self.state = ControllerState.IDLE
                self.fault_reason = None
                self._reset_pids()
                self._reset_timing()
            return self._output()

        self._check_torque_limits(torque)
        if self.state == ControllerState.FAULT:
            return self._output()

        if self.state == ControllerState.IDLE:
            self._check_zero_drift(torque)
            if self.state == ControllerState.FAULT:
                return self._output()

        was_ramping = self.state == ControllerState.RAMPING
        if action == "stop":
            self.state = ControllerState.IDLE
            self.fault_reason = None
            self._reset_pids()
            self._reset_timing()
            self._last_target = {}
        elif action == "start":
            if self.state != ControllerState.IDLE:
                raise ControllerError("start is valid only while IDLE")
            self.state = ControllerState.ARMING
            self._arm_elapsed_s = 0.0
            self._ramp_elapsed_s = 0.0
            self.fault_reason = None
            self._reset_pids()
        elif action == "hold":
            if self.state not in (ControllerState.ARMING, ControllerState.RAMPING):
                raise ControllerError("hold is valid only while ARMING or RAMPING")
            self._held_reference = self._base_reference()
            self._resume_state = self.state
            self.state = ControllerState.HOLD
        elif action == "resume":
            if self.state != ControllerState.HOLD or self._resume_state is None:
                raise ControllerError("resume is valid only while HOLD")
            self.state = self._resume_state
            self._held_reference = None
        advance_ramp = was_ramping or (
            action == "resume" and self.state == ControllerState.RAMPING
        )
        if self.state == ControllerState.RAMPING and advance_ramp:
            self._ramp_elapsed_s += dt

        if self.state == ControllerState.IDLE:
            self._check_zero_drift(torque)
            if self.state == ControllerState.FAULT:
                return self._output()
            self._last_target = {}
            return self._output()

        if self.state in (
            ControllerState.ARMING,
            ControllerState.RAMPING,
            ControllerState.HOLD,
        ):
            if self.state == ControllerState.ARMING:
                if self._initial_target_reached(torque):
                    self.state = ControllerState.RAMPING
                    self._ramp_elapsed_s = 0.0
                else:
                    self._arm_elapsed_s += dt
                    if self._arm_elapsed_s >= self.config.initial_timeout_s:
                        self._latch_fault("initial torque target was not reached before timeout")
                        return self._output()

        if self.state == ControllerState.HOLD:
            common, differential = self._held_reference
        elif self.state == ControllerState.ARMING:
            common = self.config.initial_common_torque_nm
            differential = self.config.initial_differential_torque_nm
        else:
            common, differential = self._ramp_reference(self._ramp_elapsed_s)

        if abs(2.0 * common) > self.config.external_hard_limit_nm:
            self._latch_fault("requested external torque exceeds configured hard limit")
            return self._output()

        base_targets = {
            "motor_1": common + differential,
            "motor_2": common - differential,
        }
        if any(
            abs(base_targets[name]) > motor.max_abs_torque_nm
            for name, motor in (
                ("motor_1", self.config.motor_1),
                ("motor_2", self.config.motor_2),
            )
        ):
            self._latch_fault("requested motor torque exceeds configured torque limit")
            return self._output()

        load_error = 2.0 * common - torque["external"]
        load_correction = self._load_pid.update(
            load_error,
            dt,
            self.config.load_correction_min_nm,
            self.config.load_correction_max_nm,
        )
        targets = {
            "motor_1": base_targets["motor_1"] + load_correction,
            "motor_2": base_targets["motor_2"] + load_correction,
        }
        if abs(targets["motor_1"] + targets["motor_2"]) > self.config.external_hard_limit_nm:
            self._latch_fault("load correction would exceed external torque hard limit")
            return self._output()
        if any(
            abs(targets[name]) > motor.max_abs_torque_nm
            for name, motor in (
                ("motor_1", self.config.motor_1),
                ("motor_2", self.config.motor_2),
            )
        ):
            self._latch_fault("load correction would exceed configured motor torque limit")
            return self._output()

        outputs = {
            "motor_1": self._motor_pids["motor_1"].update(
                targets["motor_1"] - torque["motor_1"],
                dt,
                self.config.motor_1.output_min_v,
                self.config.motor_1.output_max_v,
                self.config.motor_1.output_bias_v,
            ),
            "motor_2": self._motor_pids["motor_2"].update(
                targets["motor_2"] - torque["motor_2"],
                dt,
                self.config.motor_2.output_min_v,
                self.config.motor_2.output_max_v,
                self.config.motor_2.output_bias_v,
            ),
        }
        self._last_target = targets
        return self._output(outputs)

    def _read_torques(self, samples: SensorSamples) -> Dict[str, float]:
        values = {
            "motor_1": self.config.motor_1_sensor.convert(samples.motor_1_v, "motor_1"),
            "motor_2": self.config.motor_2_sensor.convert(samples.motor_2_v, "motor_2"),
            "external": self.config.external_sensor.convert(
                samples.external_v, "external torque sensor"
            ),
        }
        return {
            name: self._filters[name].update(value) for name, value in values.items()
        }

    def _initial_target_reached(self, torque: Dict[str, float]) -> bool:
        common = self.config.initial_common_torque_nm
        differential = self.config.initial_differential_torque_nm
        tolerance = self.config.initial_tolerance_nm
        return (
            abs(torque["motor_1"] - (common + differential)) <= tolerance
            and abs(torque["motor_2"] - (common - differential)) <= tolerance
            and abs(torque["external"] - 2.0 * common) <= tolerance
        )

    def _ramp_reference(self, elapsed_s: float) -> Tuple[float, float]:
        points = self.config.ramp_points
        if elapsed_s <= points[0].time_s:
            return points[0].common_torque_nm, points[0].differential_torque_nm
        for first, second in zip(points, points[1:]):
            if elapsed_s <= second.time_s:
                fraction = (elapsed_s - first.time_s) / (second.time_s - first.time_s)
                common = first.common_torque_nm + fraction * (
                    second.common_torque_nm - first.common_torque_nm
                )
                differential = first.differential_torque_nm + fraction * (
                    second.differential_torque_nm - first.differential_torque_nm
                )
                return common, differential
        last = points[-1]
        return last.common_torque_nm, last.differential_torque_nm

    def _base_reference(self) -> Tuple[float, float]:
        if self.state == ControllerState.ARMING:
            return (
                self.config.initial_common_torque_nm,
                self.config.initial_differential_torque_nm,
            )
        return self._ramp_reference(self._ramp_elapsed_s)

    def _check_torque_limits(self, torque: Dict[str, float]):
        if abs(torque["motor_1"]) > self.config.motor_1.max_abs_torque_nm:
            self._latch_fault("motor_1 torque exceeded configured limit")
        elif abs(torque["motor_2"]) > self.config.motor_2.max_abs_torque_nm:
            self._latch_fault("motor_2 torque exceeded configured limit")
        elif abs(torque["external"]) > self.config.external_hard_limit_nm:
            self._latch_fault("external torque exceeded configured hard limit")

    def _check_zero_drift(self, torque: Dict[str, float]):
        sensors = (
            ("motor_1", self.config.motor_1_sensor),
            ("motor_2", self.config.motor_2_sensor),
            ("external", self.config.external_sensor),
        )
        for name, sensor in sensors:
            if (
                sensor.zero_monitor_when_idle
                and abs(torque[name]) > sensor.zero_drift_limit_nm
            ):
                self._latch_fault(
                    "{} zero drift exceeded configured idle limit".format(name)
                )
                return

    def _latch_fault(self, reason: str):
        if self.state != ControllerState.ESTOP:
            self.state = ControllerState.FAULT
        self.fault_reason = reason
        self._reset_pids()

    def _reset_pids(self):
        for pid in self._motor_pids.values():
            pid.reset()
        self._load_pid.reset()

    def _reset_timing(self):
        self._arm_elapsed_s = 0.0
        self._ramp_elapsed_s = 0.0
        self._held_reference = None
        self._resume_state = None

    def _output(self, outputs: Optional[Dict[str, float]] = None) -> ControllerOutput:
        if outputs is None or self.state in (
            ControllerState.IDLE,
            ControllerState.FAULT,
            ControllerState.ESTOP,
        ):
            outputs = {
                "motor_1": self.config.motor_1.safe_output_v,
                "motor_2": self.config.motor_2.safe_output_v,
            }
        if self.state in (ControllerState.FAULT, ControllerState.ESTOP):
            status = self.fault_reason or self.state.value
        elif self.state == ControllerState.IDLE:
            status = "stopped; outputs at configured safe values"
        elif self.state == ControllerState.ARMING:
            status = "waiting for initial torque target"
        elif self.state == ControllerState.RAMPING:
            status = "ramp loading"
        else:
            status = "holding torque"
        return ControllerOutput(
            state=self.state,
            status=status,
            fault_reason=self.fault_reason,
            motor_torque_nm=dict(self._last_torque),
            external_torque_nm=self._last_external_torque,
            target_torque_nm=dict(self._last_target),
            output_voltage_v=dict(outputs),
        )
