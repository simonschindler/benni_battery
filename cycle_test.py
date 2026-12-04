#!/usr/bin/env python3
"""Charge/discharge cycle tester for the ZKETECH EBC-A20 over USB serial."""

from __future__ import annotations

import argparse
import csv
import shlex
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

try:
    import serial
    from serial.tools import list_ports as serial_list_ports
except ImportError:
    serial = None
    serial_list_ports = None

START_BYTE = 0xFA
END_BYTE = 0xF8
BAUD_RATE = 9600
INBOUND_FRAME_SIZE = 19
OUTBOUND_FRAME_SIZE = 10

CMD_CONNECT = 0x05
CMD_DISCONNECT = 0x06
CMD_STOP = 0x02
CMD_START_CC_DISCHARGE = 0x01
CMD_START_CP_DISCHARGE = 0x11
CMD_START_CV_CHARGE = 0x21
CMD_TIMER_SYNC = 0x0A

CH340_VENDOR_ID = 0x1A86
CP210X_VENDOR_ID = 0x10C4

FINISHED_CC_DISCHARGE = 0x14
FINISHED_CP_DISCHARGE = 0x15
FINISHED_CHARGE = 0x16

MIN_DISCHARGE_CURRENT_MA = 10
MAX_DISCHARGE_CURRENT_MA = 20000
MIN_CHARGE_CURRENT_MA = 10
MAX_CHARGE_CURRENT_MA = 5000
MIN_CHARGE_CUTOFF_CURRENT_MA = 10
MAX_CHARGE_CUTOFF_CURRENT_MA = 9990
MIN_VOLTAGE_MV = 10
MAX_VOLTAGE_MV = 30000
MAX_CUTOFF_TIME_MIN = 999

DEFAULT_CHARGE_TIMEOUT_S = 6 * 3600.0
DEFAULT_DISCHARGE_TIMEOUT_S = 12 * 3600.0
# The EBC-A20 reports about every 2 s. A "finished" report this soon after a
# Start command, before any "active" one, may predate the command.
FINISH_GRACE_S = 6.0
# Without a report of the started mode this long after Start, send Stop and
# start again, up to START_ATTEMPTS times in total.
START_TIMEOUT_S = 30.0
START_ATTEMPTS = 3
STOP_SETTLE_S = 2.0
# Consecutive idle reports after "active" that end a phase whose single
# "finished" frame was lost.
IDLE_END_REPORTS = 2


class CellFailed(RuntimeError):
    """The current cell cannot continue; a batch moves on to the next cell."""


def encode_base240(value: int) -> tuple[int, int]:
    if not 0 <= value < 0xF0 * 0xF0 + 0xF0:
        raise ValueError(f"Value too large to encode in base240: {value}")
    return value // 0xF0, value % 0xF0


def decode_base240(high: int, low: int) -> int:
    return 0xF0 * high + low


def xor_checksum(data: bytes) -> int:
    checksum = 0
    for byte in data:
        checksum ^= byte
    return checksum


def build_frame(payload: bytes) -> bytes:
    if len(payload) != 7:
        raise ValueError(f"Outbound payload must be 7 bytes, got {len(payload)}")
    return bytes([START_BYTE]) + payload + bytes([xor_checksum(payload), END_BYTE])


def connect_frame() -> bytes:
    return build_frame(bytes([CMD_CONNECT, 0, 0, 0, 0, 0, 0]))


def disconnect_frame() -> bytes:
    return build_frame(bytes([CMD_DISCONNECT, 0, 0, 0, 0, 0, 0]))


def stop_frame() -> bytes:
    return build_frame(bytes([CMD_STOP, 0, 0, 0, 0, 0, 0]))


def _round_to_10(value: int) -> int:
    return int(round(value / 10.0)) * 10


def _check_range(name: str, value: int, low: int, high: int) -> None:
    if not low <= value <= high:
        raise ValueError(f"{name} must be between {low} and {high}, got {value}")


def start_cc_discharge_frame(
    current_ma: int, cutoff_mv: int, cutoff_time_min: int = 0
) -> bytes:
    current_ma = _round_to_10(current_ma)
    cutoff_mv = _round_to_10(cutoff_mv)
    _check_range(
        "Discharge current",
        current_ma,
        MIN_DISCHARGE_CURRENT_MA,
        MAX_DISCHARGE_CURRENT_MA,
    )
    _check_range("Cutoff voltage", cutoff_mv, MIN_VOLTAGE_MV, MAX_VOLTAGE_MV)
    _check_range("Cutoff time", cutoff_time_min, 0, MAX_CUTOFF_TIME_MIN)
    payload = bytes(
        [
            CMD_START_CC_DISCHARGE,
            *encode_base240(current_ma // 10),
            *encode_base240(cutoff_mv // 10),
            *encode_base240(cutoff_time_min),
        ]
    )
    return build_frame(payload)


def start_cv_charge_frame(
    current_ma: int, charge_voltage_mv: int, cutoff_current_ma: int
) -> bytes:
    current_ma = _round_to_10(current_ma)
    charge_voltage_mv = _round_to_10(charge_voltage_mv)
    cutoff_current_ma = _round_to_10(cutoff_current_ma)
    _check_range("Charge current", current_ma, MIN_CHARGE_CURRENT_MA, MAX_CHARGE_CURRENT_MA)
    _check_range("Charge voltage", charge_voltage_mv, MIN_VOLTAGE_MV, MAX_VOLTAGE_MV)
    _check_range(
        "Charge cutoff current",
        cutoff_current_ma,
        MIN_CHARGE_CUTOFF_CURRENT_MA,
        MAX_CHARGE_CUTOFF_CURRENT_MA,
    )
    payload = bytes(
        [
            CMD_START_CV_CHARGE,
            *encode_base240(current_ma // 10),
            *encode_base240(charge_voltage_mv // 10),
            *encode_base240(cutoff_current_ma // 10),
        ]
    )
    return build_frame(payload)


def timer_sync_frame(minutes: int) -> bytes:
    payload = bytes(
        [CMD_TIMER_SYNC, *encode_base240(minutes), 0, 0, 0, 0]
    )
    return build_frame(payload)


@dataclass(frozen=True)
class Report:
    cmd: int
    state: str
    kind: str
    voltage_mv: int
    current_ma: int
    capacity_mah: int
    # Settings the device reports it is using (bytes 9-14). Charge and CC
    # discharge reports only; 0 otherwise.
    set_current_ma: int = 0
    set_voltage_mv: int = 0
    set_cutoff_current_ma: int = 0
    set_time_min: int = 0


def _classify(cmd: int) -> tuple[str, str]:
    if cmd in (0x64, 0x65, 0x66):
        return "idle", "firmware"
    if cmd in (0x6E, 0x6F, 0x70):
        return "active", "firmware"
    if cmd == 0x00:
        return "idle", "discharge_cc"
    if cmd == 0x0A:
        return "active", "discharge_cc"
    if cmd == FINISHED_CC_DISCHARGE:
        return "finished", "discharge_cc"
    if cmd == 0x01:
        return "idle", "discharge_cp"
    if cmd == 0x0B:
        return "active", "discharge_cp"
    if cmd == FINISHED_CP_DISCHARGE:
        return "finished", "discharge_cp"
    if cmd == 0x02:
        return "idle", "charge"
    if cmd == 0x0C:
        return "active", "charge"
    if cmd == FINISHED_CHARGE:
        return "finished", "charge"
    return "unknown", "unknown"


def parse_frame(raw: bytes) -> Report:
    if len(raw) != INBOUND_FRAME_SIZE:
        raise ValueError(
            f"Frame length mismatch: expected {INBOUND_FRAME_SIZE}, got {len(raw)}"
        )
    if raw[0] != START_BYTE:
        raise ValueError(f"Invalid start byte: {raw[0]:#04x}")
    if raw[-1] != END_BYTE:
        raise ValueError(f"Invalid end byte: {raw[-1]:#04x}")
    payload = raw[1:-2]
    cmd = payload[0]
    state, kind = _classify(cmd)
    set_current = set_voltage = set_cutoff_current = set_time = 0
    if kind in ("charge", "discharge_cc"):
        # Echoed settings use the outbound units: current and voltage in
        # 10 mA / 10 mV steps (verified on an EBC-A20, firmware 3.0.8).
        set_current = decode_base240(payload[9], payload[10]) * 10
        set_voltage = decode_base240(payload[11], payload[12]) * 10
        limit = decode_base240(payload[13], payload[14])
        if kind == "charge":
            set_cutoff_current = limit * 10
        else:
            set_time = limit
    return Report(
        cmd=cmd,
        state=state,
        kind=kind,
        voltage_mv=decode_base240(payload[3], payload[4]),
        current_ma=decode_base240(payload[1], payload[2]) * 10,
        capacity_mah=decode_base240(payload[5], payload[6]),
        set_current_ma=set_current,
        set_voltage_mv=set_voltage,
        set_cutoff_current_ma=set_cutoff_current,
        set_time_min=set_time,
    )


def extract_frames(buffer: bytearray) -> list[bytes]:
    """Split complete inbound frames off the front of ``buffer``.

    Inbound frames are always 19 bytes. Cutting at the fixed length, not at
    the first 0xF8, keeps frames whose checksum byte happens to be 0xF8.
    """
    frames: list[bytes] = []
    while True:
        start = buffer.find(START_BYTE)
        if start < 0:
            buffer.clear()
            break
        if start > 0:
            del buffer[:start]
        if len(buffer) < INBOUND_FRAME_SIZE:
            break
        if buffer[INBOUND_FRAME_SIZE - 1] == END_BYTE:
            frames.append(bytes(buffer[:INBOUND_FRAME_SIZE]))
            del buffer[:INBOUND_FRAME_SIZE]
        else:
            # Not a frame start (noise, or a frame that lost a byte): resync.
            del buffer[:1]
    return frames


@dataclass
class CycleParams:
    cycles: int = 10
    charge_current_ma: int = 600
    charge_voltage_mv: int = 4200
    charge_cutoff_current_ma: int = 100
    discharge_current_ma: int = 600
    discharge_cutoff_voltage_mv: int = 3000
    discharge_cutoff_min: int = 0
    rest_s: float = 30.0
    charge_timeout_s: float = DEFAULT_CHARGE_TIMEOUT_S
    discharge_timeout_s: float = DEFAULT_DISCHARGE_TIMEOUT_S
    connect_timeout_s: float = 15.0
    min_start_voltage_mv: int = 1000
    # Leading cycles left out of the reported statistics.
    conditioning_cycles: int = 0

    def validate(self) -> None:
        if self.cycles < 1:
            raise ValueError("cycles must be at least 1")
        if not 0 <= self.conditioning_cycles < self.cycles:
            raise ValueError("conditioning cycles must be >= 0 and less than cycles")
        if self.rest_s < 0:
            raise ValueError("rest must be >= 0 seconds")
        if self.charge_timeout_s <= 0 or self.discharge_timeout_s <= 0:
            raise ValueError("timeouts must be positive")
        _check_range(
            "Charge current",
            _round_to_10(self.charge_current_ma),
            MIN_CHARGE_CURRENT_MA,
            MAX_CHARGE_CURRENT_MA,
        )
        _check_range(
            "Charge voltage",
            _round_to_10(self.charge_voltage_mv),
            MIN_VOLTAGE_MV,
            MAX_VOLTAGE_MV,
        )
        _check_range(
            "Charge cutoff current",
            _round_to_10(self.charge_cutoff_current_ma),
            MIN_CHARGE_CUTOFF_CURRENT_MA,
            MAX_CHARGE_CUTOFF_CURRENT_MA,
        )
        _check_range(
            "Discharge current",
            _round_to_10(self.discharge_current_ma),
            MIN_DISCHARGE_CURRENT_MA,
            MAX_DISCHARGE_CURRENT_MA,
        )
        _check_range(
            "Discharge cutoff voltage",
            _round_to_10(self.discharge_cutoff_voltage_mv),
            MIN_VOLTAGE_MV,
            MAX_VOLTAGE_MV,
        )
        _check_range(
            "Discharge cutoff time", self.discharge_cutoff_min, 0, MAX_CUTOFF_TIME_MIN
        )
        if self.charge_voltage_mv > 4250:
            print(
                f"WARNING: charge voltage {self.charge_voltage_mv} mV is above the "
                "usual 4.2 V Li-ion limit.",
                file=sys.stderr,
            )


def _format_setting(value: int, unit: str) -> str:
    if unit == "min":
        return f"{value} min"
    return f"{value / 1000.0:.3f} {unit}"


def _setpoint_checks(report: Report, params: CycleParams) -> list[tuple[str, int, int, str]]:
    if report.kind == "charge":
        return [
            ("charge current", report.set_current_ma, _round_to_10(params.charge_current_ma), "A"),
            ("charge voltage", report.set_voltage_mv, _round_to_10(params.charge_voltage_mv), "V"),
            (
                "charge cutoff current",
                report.set_cutoff_current_ma,
                _round_to_10(params.charge_cutoff_current_ma),
                "A",
            ),
        ]
    if report.kind == "discharge_cc":
        return [
            (
                "discharge current",
                report.set_current_ma,
                _round_to_10(params.discharge_current_ma),
                "A",
            ),
            (
                "discharge cutoff voltage",
                report.set_voltage_mv,
                _round_to_10(params.discharge_cutoff_voltage_mv),
                "V",
            ),
            ("discharge time limit", report.set_time_min, params.discharge_cutoff_min, "min"),
        ]
    return []


def setpoint_warnings(report: Report, params: CycleParams) -> list[str]:
    """Settings the device reports using that differ from the requested ones."""
    return [
        f"device applied {name} {_format_setting(applied, unit)} "
        f"(requested {_format_setting(requested, unit)})"
        for name, applied, requested, unit in _setpoint_checks(report, params)
        if applied != requested
    ]


def describe_setpoints(report: Report) -> str:
    if report.kind == "charge":
        return (
            f"charge {report.set_current_ma / 1000.0:.3f} A to "
            f"{report.set_voltage_mv / 1000.0:.3f} V, cutoff "
            f"{report.set_cutoff_current_ma / 1000.0:.3f} A"
        )
    if report.kind == "discharge_cc":
        limit = f"{report.set_time_min} min" if report.set_time_min else "off"
        return (
            f"discharge {report.set_current_ma / 1000.0:.3f} A to "
            f"{report.set_voltage_mv / 1000.0:.3f} V, time limit {limit}"
        )
    return "unknown"


@dataclass
class Sample:
    t: float
    cycle: int
    phase: str
    state: str
    voltage_v: float
    current_a: float
    capacity_mah: float


@dataclass
class CycleSummary:
    cycle: int
    charge_duration_s: float
    charge_capacity_mah: float
    charge_energy_wh: float
    discharge_duration_s: float
    discharge_capacity_mah: float
    discharge_energy_wh: float

    @property
    def coulombic_efficiency_pct(self) -> float:
        if self.charge_capacity_mah <= 0:
            return 0.0
        return self.discharge_capacity_mah / self.charge_capacity_mah * 100.0

    @property
    def energy_efficiency_pct(self) -> float:
        if self.charge_energy_wh <= 0:
            return 0.0
        return self.discharge_energy_wh / self.charge_energy_wh * 100.0


@dataclass
class CycleResult:
    samples: list[Sample] = field(default_factory=list)
    cycles: list[CycleSummary] = field(default_factory=list)
    # "running", "complete", "failed: <reason>" or "aborted: <reason>".
    status: str = "running"


def _energy_wh(samples: list[Sample]) -> float:
    energy = 0.0
    for a, b in zip(samples, samples[1:]):
        dt = b.t - a.t
        power = (a.voltage_v * a.current_a + b.voltage_v * b.current_a) / 2.0
        energy += power * dt
    return energy / 3600.0


def _summarize_phase(samples: list[Sample]) -> tuple[float, float, float]:
    if not samples:
        return 0.0, 0.0, 0.0
    duration = samples[-1].t - samples[0].t
    # The device counts mAh per run. Measuring from the lowest reading keeps a
    # first report taken before the counter reset from cancelling the phase.
    lowest = min(sample.capacity_mah for sample in samples)
    capacity = max(0.0, samples[-1].capacity_mah - lowest)
    return duration, capacity, _energy_wh(samples)


def summarize_cycle(
    cycle: int, charge: list[Sample], discharge: list[Sample]
) -> CycleSummary:
    charge_duration, charge_capacity, charge_energy = _summarize_phase(charge)
    discharge_duration, discharge_capacity, discharge_energy = _summarize_phase(
        discharge
    )
    return CycleSummary(
        cycle=cycle,
        charge_duration_s=charge_duration,
        charge_capacity_mah=charge_capacity,
        charge_energy_wh=charge_energy,
        discharge_duration_s=discharge_duration,
        discharge_capacity_mah=discharge_capacity,
        discharge_energy_wh=discharge_energy,
    )


def _mean_std(values: list[float]) -> tuple[float, float]:
    if not values:
        return 0.0, 0.0
    mean = statistics.fmean(values)
    std = statistics.stdev(values) if len(values) > 1 else 0.0
    return mean, std


def compute_stats(cycles: list[CycleSummary]) -> dict[str, float]:
    charge_caps = [c.charge_capacity_mah for c in cycles]
    discharge_caps = [c.discharge_capacity_mah for c in cycles]
    charge_energies = [c.charge_energy_wh for c in cycles]
    discharge_energies = [c.discharge_energy_wh for c in cycles]
    coulombic = [c.coulombic_efficiency_pct for c in cycles]
    energy_eff = [c.energy_efficiency_pct for c in cycles]
    mean_charge_cap, std_charge_cap = _mean_std(charge_caps)
    mean_discharge_cap, std_discharge_cap = _mean_std(discharge_caps)
    mean_charge_energy, _ = _mean_std(charge_energies)
    mean_discharge_energy, _ = _mean_std(discharge_energies)
    mean_coulombic, _ = _mean_std(coulombic)
    mean_energy_eff, _ = _mean_std(energy_eff)
    if discharge_caps and discharge_caps[0] > 0:
        fade = (
            (discharge_caps[-1] - discharge_caps[0]) / discharge_caps[0] * 100.0
        )
    else:
        fade = 0.0
    return {
        "cycles": float(len(cycles)),
        "mean_charge_capacity_mah": mean_charge_cap,
        "std_charge_capacity_mah": std_charge_cap,
        "mean_discharge_capacity_mah": mean_discharge_cap,
        "std_discharge_capacity_mah": std_discharge_cap,
        "mean_charge_energy_wh": mean_charge_energy,
        "mean_discharge_energy_wh": mean_discharge_energy,
        "mean_coulombic_efficiency_pct": mean_coulombic,
        "mean_energy_efficiency_pct": mean_energy_eff,
        "capacity_fade_pct": fade,
        "first_discharge_capacity_mah": discharge_caps[0] if discharge_caps else 0.0,
        "last_discharge_capacity_mah": discharge_caps[-1] if discharge_caps else 0.0,
    }


def reported_cycles(cycles: list[CycleSummary], params: CycleParams) -> list[CycleSummary]:
    """Cycles that count for the statistics: all after the conditioning ones."""
    skip = params.conditioning_cycles
    return list(cycles[skip:]) if len(cycles) > skip else []


def cycle_range(cycles: list[CycleSummary]) -> str:
    if not cycles:
        return ""
    first, last = cycles[0].cycle, cycles[-1].cycle
    return str(first) if first == last else f"{first}-{last}"


def planned_cycle_range(params: CycleParams) -> str:
    first = params.conditioning_cycles + 1
    return str(first) if first == params.cycles else f"{first}-{params.cycles}"


def _format_hms(seconds: float) -> str:
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_status_line(
    cycle: int,
    total_cycles: int,
    phase: str,
    elapsed_s: float,
    sample: Sample,
) -> str:
    return (
        f"cycle {cycle}/{total_cycles} | {phase:<9} | {_format_hms(elapsed_s)} | "
        f"{sample.voltage_v:.3f} V | {sample.current_a:.3f} A | "
        f"{sample.capacity_mah:.0f} mAh"
    )


class Console:
    def __init__(self, log_path: Path | None = None):
        self.is_tty = sys.stdout.isatty()
        self._last_status = 0.0
        self._width = 0
        self._log_path = log_path

    def log(self, message: str) -> None:
        self._clear()
        print(message)
        if self._log_path is not None:
            # Open per message so every line is on disk even if the run dies.
            self._log_path.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().isoformat(timespec="seconds")
            with self._log_path.open("a", encoding="utf-8") as fh:
                for line in message.splitlines() or [""]:
                    fh.write(f"{stamp} {line}\n")

    def status(
        self,
        cycle: int,
        total_cycles: int,
        phase: str,
        elapsed_s: float,
        sample: Sample,
    ) -> None:
        if not self.is_tty:
            return
        now = time.monotonic()
        if now - self._last_status < 1.0:
            return
        self._last_status = now
        line = format_status_line(cycle, total_cycles, phase, elapsed_s, sample)
        self._width = max(self._width, len(line))
        print("\r" + line.ljust(self._width), end="", flush=True)

    def _clear(self) -> None:
        if self.is_tty and self._width:
            print("\r" + " " * self._width + "\r", end="", flush=True)
            self._width = 0


def wait_for_battery(
    device,
    params: CycleParams,
    log=print,
    clock=time.monotonic,
    sleep=time.sleep,
) -> int:
    # Drop reports buffered while nobody was reading (e.g. during a cell
    # swap) so the detected voltage belongs to the cell now connected.
    device.reset_input()
    deadline = clock() + params.connect_timeout_s
    last_voltage = 0
    while clock() < deadline:
        for report in device.read_reports():
            if report.voltage_mv > 0:
                last_voltage = report.voltage_mv
            if report.voltage_mv >= params.min_start_voltage_mv:
                log(f"Battery detected at {report.voltage_mv / 1000.0:.3f} V")
                return report.voltage_mv
        sleep(0.05)
    raise CellFailed(
        "No battery detected "
        f"(last voltage {last_voltage} mV, threshold {params.min_start_voltage_mv} mV). "
        "Connect a battery and check the cables."
    )


def _run_phase(
    device,
    params: CycleParams,
    cycle: int,
    phase: str,
    start_frame: bytes,
    finished_cmd: int,
    kind: str,
    test_start: float,
    timeout_s: float,
    log=print,
    clock=time.monotonic,
    sleep=time.sleep,
    on_sample=None,
) -> list[Sample]:
    samples: list[Sample] = []
    attempts = 0
    seen_active = False
    idle_reports = 0
    checked_setpoints = False
    deadline = clock() + timeout_s
    started_at = last_sync = clock()
    sync_minutes = 0

    def start() -> None:
        nonlocal attempts, started_at, last_sync, sync_minutes
        attempts += 1
        device.send(start_frame)
        started_at = last_sync = clock()
        sync_minutes = 0

    start()
    while True:
        now = clock()
        if now > deadline:
            raise CellFailed(
                f"cycle {cycle} {phase} exceeded the {timeout_s:.0f} s timeout"
            )
        for report in device.read_reports():
            if report.kind != kind:
                continue
            if report.state == "idle":
                # The device sends one "finished" frame and then idle reports.
                # Idle twice in a row after "active" means the phase ended even
                # if that single frame was lost.
                if not seen_active:
                    continue
                idle_reports += 1
                if idle_reports < IDLE_END_REPORTS:
                    continue
            elif report.state in ("active", "finished"):
                idle_reports = 0
                if report.state == "active":
                    seen_active = True
                elif not seen_active and now - started_at < FINISH_GRACE_S:
                    continue
            else:
                continue
            if not checked_setpoints:
                checked_setpoints = True
                log(f"Device setpoints: {describe_setpoints(report)}")
                for warning in setpoint_warnings(report, params):
                    log(f"WARNING: {warning}")
            sample = Sample(
                t=now - test_start,
                cycle=cycle,
                phase=phase,
                state=report.state,
                voltage_v=report.voltage_mv / 1000.0,
                current_a=report.current_ma / 1000.0,
                capacity_mah=float(report.capacity_mah),
            )
            samples.append(sample)
            if on_sample is not None:
                on_sample(cycle, params.cycles, phase, sample.t - samples[0].t, sample)
            if report.cmd == finished_cmd or report.state == "idle":
                if report.state == "idle":
                    log(f"Cycle {cycle} {phase}: device idle without a finished report")
                duration, capacity, _energy = _summarize_phase(samples)
                end = samples[-2] if report.state == "idle" and len(samples) > 1 else sample
                log(
                    f"Cycle {cycle} {phase} finished: {capacity:.0f} mAh in "
                    f"{duration:.0f} s (end {end.voltage_v:.3f} V, "
                    f"{end.current_a:.3f} A)"
                )
                return samples
        if not samples and now - started_at >= START_TIMEOUT_S:
            if attempts >= START_ATTEMPTS:
                raise CellFailed(
                    f"device did not start cycle {cycle} {phase} after {attempts} attempts"
                )
            log(
                f"No {phase} reports {START_TIMEOUT_S:.0f} s after Start; "
                "sending Stop and retrying"
            )
            device.send(stop_frame())
            sleep(STOP_SETTLE_S)
            start()
            continue
        if now - last_sync >= 60.0:
            sync_minutes += 1
            device.send(timer_sync_frame(sync_minutes))
            last_sync = now
        sleep(0.02)


def _rest(
    device,
    params: CycleParams,
    cycle: int,
    test_start: float,
    log=print,
    clock=time.monotonic,
    sleep=time.sleep,
    on_sample=None,
) -> list[Sample]:
    """Wait without load, recording the relaxing open-circuit voltage."""
    samples: list[Sample] = []
    if params.rest_s <= 0:
        return samples
    log(f"Resting for {params.rest_s:.0f} s")
    rest_start = clock()
    end = rest_start + params.rest_s
    while True:
        now = clock()
        if now >= end:
            return samples
        for report in device.read_reports():
            if report.kind in ("firmware", "unknown"):
                continue
            sample = Sample(
                t=now - test_start,
                cycle=cycle,
                phase="rest",
                state=report.state,
                voltage_v=report.voltage_mv / 1000.0,
                current_a=report.current_ma / 1000.0,
                capacity_mah=float(report.capacity_mah),
            )
            samples.append(sample)
            if on_sample is not None:
                on_sample(cycle, params.cycles, "rest", now - rest_start, sample)
        sleep(0.05)


def run_cycle_test(
    device,
    params: CycleParams,
    log=print,
    clock=time.monotonic,
    sleep=time.sleep,
    require_battery=True,
    on_cycle=None,
    on_phase=None,
    on_sample=None,
    result: CycleResult | None = None,
) -> CycleResult:
    """Run all cycles on one cell, filling ``result`` as it goes.

    Pass ``result`` to keep the partial data if a phase raises.
    """
    params.validate()
    if result is None:
        result = CycleResult()
    if require_battery:
        wait_for_battery(device, params, log=log, clock=clock, sleep=sleep)
    test_start = clock()
    timing = {"log": log, "clock": clock, "sleep": sleep, "on_sample": on_sample}
    for cycle in range(1, params.cycles + 1):
        log(f"=== Cycle {cycle}/{params.cycles} ===")
        if on_phase is not None:
            on_phase(cycle, "charge")
        log("Charging")
        charge = _run_phase(
            device,
            params,
            cycle,
            "charge",
            start_cv_charge_frame(
                params.charge_current_ma,
                params.charge_voltage_mv,
                params.charge_cutoff_current_ma,
            ),
            FINISHED_CHARGE,
            "charge",
            test_start,
            params.charge_timeout_s,
            **timing,
        )
        result.samples.extend(charge)
        if on_phase is not None:
            on_phase(cycle, "rest")
        result.samples.extend(_rest(device, params, cycle, test_start, **timing))
        if on_phase is not None:
            on_phase(cycle, "discharge")
        log("Discharging")
        discharge = _run_phase(
            device,
            params,
            cycle,
            "discharge",
            start_cc_discharge_frame(
                params.discharge_current_ma,
                params.discharge_cutoff_voltage_mv,
                params.discharge_cutoff_min,
            ),
            FINISHED_CC_DISCHARGE,
            "discharge_cc",
            test_start,
            params.discharge_timeout_s,
            **timing,
        )
        result.samples.extend(discharge)
        if on_phase is not None:
            on_phase(cycle, "rest")
        result.samples.extend(_rest(device, params, cycle, test_start, **timing))
        summary = summarize_cycle(cycle, charge, discharge)
        result.cycles.append(summary)
        log(
            f"Cycle {cycle}: charge {summary.charge_capacity_mah:.0f} mAh, "
            f"discharge {summary.discharge_capacity_mah:.0f} mAh, "
            f"coulombic {summary.coulombic_efficiency_pct:.1f} %"
        )
        if on_cycle is not None:
            on_cycle(result)
    result.status = "complete"
    return result


def run_batch(
    device,
    params: CycleParams,
    labels: list[str],
    log=print,
    gate=None,
    on_cell_start=None,
    on_cell_complete=None,
    on_cycle=None,
    on_phase=None,
    on_sample=None,
    require_battery=True,
    clock=time.monotonic,
    sleep=time.sleep,
    results: list[CycleResult] | None = None,
) -> list[CycleResult]:
    """Test cells one after another.

    A cell that fails (timeout, no battery, device not starting) is stopped
    and marked failed; the batch continues with the next cell. Each cell's
    result is appended to ``results`` before it starts, so a caller that
    passes the list keeps partial data when an error aborts the batch.
    """
    if results is None:
        results = []
    for index, label in enumerate(labels):
        if index > 0 and gate is not None:
            gate(index, label)
        result = CycleResult()
        results.append(result)
        if on_cell_start is not None:
            on_cell_start(index, label)
        try:
            run_cycle_test(
                device,
                params,
                log=log,
                clock=clock,
                sleep=sleep,
                require_battery=require_battery,
                on_cycle=on_cycle,
                on_phase=on_phase,
                on_sample=on_sample,
                result=result,
            )
        except CellFailed as error:
            device.send(stop_frame())
            result.status = f"failed: {error}"
            log(f"Cell {label} FAILED: {error}")
        if on_cell_complete is not None:
            on_cell_complete(index, label, result)
    return results


class SerialDevice:
    def __init__(self, port: str):
        if serial is None:
            raise RuntimeError("pyserial is not installed (pip install pyserial)")
        self.port_name = port
        self.buffer = bytearray()
        self._closed = False
        self.ser = serial.Serial(
            port,
            BAUD_RATE,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_ODD,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
        )
        time.sleep(0.2)
        self.ser.reset_input_buffer()
        self.send(connect_frame())

    def send(self, frame: bytes) -> None:
        if len(frame) != OUTBOUND_FRAME_SIZE:
            raise ValueError("Outbound frame must be 10 bytes")
        self.ser.write(frame)
        self.ser.flush()

    def reset_input(self) -> None:
        self.ser.reset_input_buffer()
        self.buffer.clear()

    def read_reports(self) -> list[Report]:
        waiting = self.ser.in_waiting
        data = self.ser.read(waiting or 1)
        if data:
            self.buffer.extend(data)
        reports = []
        for raw in extract_frames(self.buffer):
            try:
                reports.append(parse_frame(raw))
            except ValueError:
                continue
        return reports

    def close(self) -> None:
        if self._closed:
            return
        try:
            self.send(stop_frame())
            self.send(disconnect_frame())
        except Exception:
            pass
        try:
            self.ser.close()
        except Exception:
            pass
        self._closed = True


class SimDevice:
    def __init__(self, params: CycleParams, phase_seconds: float = 4.0):
        self.params = params
        self.phase_seconds = phase_seconds
        self.mode: str | None = None
        self.started = 0.0
        self.sent: list[bytes] = []
        # Settings echoed in reports, decoded from the last Start command.
        self.setpoints = (0, 0, 0)

    def send(self, frame: bytes) -> None:
        self.sent.append(bytes(frame))
        cmd = frame[1]
        current = decode_base240(frame[2], frame[3]) * 10
        voltage = decode_base240(frame[4], frame[5]) * 10
        limit = decode_base240(frame[6], frame[7])
        if cmd == CMD_START_CV_CHARGE:
            self.mode = "charge"
            self.started = time.monotonic()
            self.setpoints = (current, voltage, limit * 10)
        elif cmd == CMD_START_CC_DISCHARGE:
            self.mode = "discharge"
            self.started = time.monotonic()
            self.setpoints = (current, voltage, limit)
        elif cmd in (CMD_STOP, CMD_DISCONNECT):
            self.mode = None

    def reset_input(self) -> None:
        pass

    def read_reports(self) -> list[Report]:
        if self.mode is None:
            return [
                Report(0x64, "idle", "firmware", 3700, 0, 0),
            ]
        elapsed = time.monotonic() - self.started
        frac = min(elapsed / self.phase_seconds, 1.0)
        finished = frac >= 1.0
        nominal_mah = 1200.0
        set_current, set_voltage, set_limit = self.setpoints
        if self.mode == "charge":
            voltage = int((3.2 + (4.2 - 3.2) * frac) * 1000)
            current = int(
                self.params.charge_current_ma * (1.0 - 0.9 * max(0.0, (frac - 0.7) / 0.3))
            )
            capacity = int(nominal_mah * frac)
            cmd = FINISHED_CHARGE if finished else 0x0C
            kind = "charge"
            limits = {"set_cutoff_current_ma": set_limit}
        else:
            voltage = int((4.2 - (4.2 - 3.0) * frac) * 1000)
            current = self.params.discharge_current_ma
            capacity = int(nominal_mah * frac)
            cmd = FINISHED_CC_DISCHARGE if finished else 0x0A
            kind = "discharge_cc"
            limits = {"set_time_min": set_limit}
        return [
            Report(
                cmd=cmd,
                state="finished" if finished else "active",
                kind=kind,
                voltage_mv=max(voltage, 0),
                current_ma=max(current, 0),
                capacity_mah=capacity,
                set_current_ma=set_current,
                set_voltage_mv=set_voltage,
                **limits,
            )
        ]

    def close(self) -> None:
        self.send(stop_frame())
        self.send(disconnect_frame())


def find_ebc_port() -> str | None:
    if serial_list_ports is None:
        return None
    candidates = [
        port
        for port in serial_list_ports.comports()
        if port.vid in (CH340_VENDOR_ID, CP210X_VENDOR_ID)
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (0 if "/cu." in p.device else 1, p.device))
    return candidates[0].device


def list_serial_ports() -> None:
    if serial_list_ports is None:
        print("pyserial is not installed", file=sys.stderr)
        return
    for port in serial_list_ports.comports():
        vid = f"{port.vid:04x}" if port.vid is not None else "----"
        pid = f"{port.pid:04x}" if port.pid is not None else "----"
        print(f"{port.device}  {vid}:{pid}  {port.description}")


SAMPLE_FIELDS = [
    "timestamp_s",
    "cycle",
    "phase",
    "state",
    "voltage_v",
    "current_a",
    "capacity_mah",
]


class SampleWriter:
    """Appends samples to a CSV as they arrive, so a crash keeps the data."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("w", newline="", encoding="utf-8")
        self._writer = csv.writer(self._fh)
        self._writer.writerow(SAMPLE_FIELDS)
        self._fh.flush()

    def write(self, sample: Sample) -> None:
        self._writer.writerow(
            [
                f"{sample.t:.3f}",
                sample.cycle,
                sample.phase,
                sample.state,
                f"{sample.voltage_v:.4f}",
                f"{sample.current_a:.4f}",
                f"{sample.capacity_mah:.1f}",
            ]
        )
        self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


def format_stats(
    result: CycleResult, params: CycleParams, rated_mah: float | None = None
) -> list[str]:
    discharge = (
        f"Discharge: {params.discharge_current_ma / 1000.0:.3f} A CC to "
        f"{params.discharge_cutoff_voltage_mv / 1000.0:.3f} V"
    )
    if params.discharge_cutoff_min:
        discharge += f", time limit {params.discharge_cutoff_min} min"
    lines = [
        f"Status: {result.status}",
        f"Cycles completed: {len(result.cycles)} of {params.cycles}",
        f"Charge: {params.charge_current_ma / 1000.0:.3f} A CC/CV to "
        f"{params.charge_voltage_mv / 1000.0:.3f} V, cutoff "
        f"{params.charge_cutoff_current_ma / 1000.0:.3f} A",
        discharge,
        f"Rest: {params.rest_s:.0f} s after each charge and discharge",
        "",
    ]
    skip = params.conditioning_cycles
    note = ""
    if skip:
        discarded = "cycle 1" if skip == 1 else f"cycles 1-{skip}"
        note = f" ({discarded} discarded as conditioning)"
    reported = reported_cycles(result.cycles, params)
    if reported:
        stats = compute_stats(reported)
        lines.append(f"Reported cycles: {cycle_range(reported)}{note}")
        lines.append(
            f"Mean discharge capacity: {stats['mean_discharge_capacity_mah']:.1f} "
            f"+/- {stats['std_discharge_capacity_mah']:.1f} mAh (n={len(reported)})"
        )
        if rated_mah:
            lines.append(
                f"Mean discharge capacity vs rated {rated_mah:.0f} mAh: "
                f"{stats['mean_discharge_capacity_mah'] / rated_mah * 100.0:.2f} %"
            )
        lines += [
            f"Mean charge capacity: {stats['mean_charge_capacity_mah']:.1f} "
            f"+/- {stats['std_charge_capacity_mah']:.1f} mAh",
            f"Mean discharge energy: {stats['mean_discharge_energy_wh']:.3f} Wh",
            f"Mean charge energy: {stats['mean_charge_energy_wh']:.3f} Wh",
            f"Mean coulombic efficiency: {stats['mean_coulombic_efficiency_pct']:.2f} %",
            f"Mean energy efficiency: {stats['mean_energy_efficiency_pct']:.2f} %",
        ]
        if len(reported) > 1:
            lines.append(
                f"Capacity fade (cycle {reported[0].cycle} to {reported[-1].cycle}): "
                f"{stats['capacity_fade_pct']:.2f} %"
            )
    else:
        lines.append(f"Reported cycles: none completed yet{note}")
    lines += [
        "",
        "Per cycle:",
        "cycle  charge_mAh  discharge_mAh  coulombic_%  energy_eff_%",
    ]
    for summary in result.cycles:
        lines.append(
            f"{summary.cycle:>5}  {summary.charge_capacity_mah:>10.1f}  "
            f"{summary.discharge_capacity_mah:>13.1f}  "
            f"{summary.coulombic_efficiency_pct:>11.2f}  "
            f"{summary.energy_efficiency_pct:>12.2f}"
        )
    return lines


def write_outputs(
    result: CycleResult,
    params: CycleParams,
    out_dir: Path,
    rated_mah: float | None = None,
    echo: bool = True,
) -> None:
    """Write cycles.csv, stats.txt and plots (samples.csv is streamed)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "cycles.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "cycle",
                "charge_duration_s",
                "charge_capacity_mah",
                "charge_energy_wh",
                "discharge_duration_s",
                "discharge_capacity_mah",
                "discharge_energy_wh",
                "coulombic_efficiency_pct",
                "energy_efficiency_pct",
            ]
        )
        for cycle in result.cycles:
            writer.writerow(
                [
                    cycle.cycle,
                    f"{cycle.charge_duration_s:.1f}",
                    f"{cycle.charge_capacity_mah:.1f}",
                    f"{cycle.charge_energy_wh:.4f}",
                    f"{cycle.discharge_duration_s:.1f}",
                    f"{cycle.discharge_capacity_mah:.1f}",
                    f"{cycle.discharge_energy_wh:.4f}",
                    f"{cycle.coulombic_efficiency_pct:.3f}",
                    f"{cycle.energy_efficiency_pct:.3f}",
                ]
            )
    lines = format_stats(result, params, rated_mah)
    (out_dir / "stats.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if echo:
        print("\n".join(lines))
    try:
        plot_results(result, out_dir)
    except ImportError:
        print("matplotlib not installed; skipping plots", file=sys.stderr)


CELL_FIELDS = [
    "cell",
    "status",
    "cycles_completed",
    "reported_cycles",
    "mean_discharge_capacity_mah",
    "std_discharge_capacity_mah",
    "pct_of_rated",
    "mean_charge_capacity_mah",
    "mean_coulombic_efficiency_pct",
    "mean_energy_efficiency_pct",
    "capacity_fade_pct",
]


def write_cells_summary(
    results: list[CycleResult],
    labels: list[str],
    params: CycleParams,
    rated_mah: float | None,
    out_dir: Path,
) -> None:
    """One row per attempted cell; statistics cover the reported cycles only."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "cells.csv").open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(CELL_FIELDS)
        for label, result in zip(labels, results):
            reported = reported_cycles(result.cycles, params)
            row = [label, result.status, len(result.cycles), cycle_range(reported)]
            if reported:
                stats = compute_stats(reported)
                mean = stats["mean_discharge_capacity_mah"]
                row += [
                    f"{mean:.1f}",
                    f"{stats['std_discharge_capacity_mah']:.1f}",
                    f"{mean / rated_mah * 100:.2f}" if rated_mah else "",
                    f"{stats['mean_charge_capacity_mah']:.1f}",
                    f"{stats['mean_coulombic_efficiency_pct']:.2f}",
                    f"{stats['mean_energy_efficiency_pct']:.2f}",
                    # Fade needs at least two reported cycles.
                    f"{stats['capacity_fade_pct']:.2f}" if len(reported) > 1 else "",
                ]
            else:
                row += [""] * (len(CELL_FIELDS) - len(row))
            writer.writerow(row)


def plot_results(result: CycleResult, out_dir: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    # Include a cycle that is still in progress (partial results after an abort).
    cycle_ids = sorted({sample.cycle for sample in result.samples})
    colors = plt.cm.viridis(
        [i / max(len(cycle_ids) - 1, 1) for i in range(len(cycle_ids))]
    )
    color_of = dict(zip(cycle_ids, colors))

    fig, (ax_v, ax_i) = plt.subplots(2, 1, sharex=True, figsize=(11, 7))
    for cycle_id in cycle_ids:
        points = [s for s in result.samples if s.cycle == cycle_id]
        if not points:
            continue
        times = [s.t / 3600.0 for s in points]
        color = color_of[cycle_id]
        ax_v.plot(
            times,
            [s.voltage_v for s in points],
            color=color,
            linewidth=0.9,
            label=f"Cycle {cycle_id}",
        )
        ax_i.plot(times, [s.current_a for s in points], color=color, linewidth=0.9)
    ax_v.set_ylabel("Voltage (V)")
    ax_i.set_ylabel("Current (A)")
    ax_i.set_xlabel("Elapsed time (h)")
    ax_v.set_title("Measured charge/discharge curves")
    ax_v.grid(True, alpha=0.3)
    ax_i.grid(True, alpha=0.3)
    if cycle_ids:
        # Outside the axes so it never hides data; colours apply to both panels.
        ax_v.legend(loc="upper left", bbox_to_anchor=(1.01, 1.0), fontsize="small")
    fig.tight_layout()
    fig.savefig(out_dir / "curves.png", dpi=150, bbox_inches="tight")
    plt.close(fig)

    summary_ids = [cycle.cycle for cycle in result.cycles]
    fig, ax = plt.subplots(figsize=(9, 5))
    ax.plot(
        summary_ids,
        [c.charge_capacity_mah for c in result.cycles],
        "o-",
        label="Charge capacity",
    )
    ax.plot(
        summary_ids,
        [c.discharge_capacity_mah for c in result.cycles],
        "s-",
        label="Discharge capacity",
    )
    ax.set_xlabel("Cycle")
    ax.set_xticks(summary_ids)
    ax.set_ylabel("Capacity (mAh)")
    ax.grid(True, alpha=0.3)
    ax2 = ax.twinx()
    ax2.plot(
        summary_ids,
        [c.coulombic_efficiency_pct for c in result.cycles],
        "d--",
        color="gray",
        label="Coulombic efficiency",
    )
    ax2.set_ylabel("Coulombic efficiency (%)")
    lines1, labels1 = ax.get_legend_handles_labels()
    lines2, labels2 = ax2.get_legend_handles_labels()
    ax.legend(lines1 + lines2, labels1 + labels2, loc="lower left")
    ax.set_title("Capacity and efficiency per cycle")
    fig.tight_layout()
    fig.savefig(out_dir / "capacity_vs_cycle.png", dpi=150)
    plt.close(fig)


def _amps_to_ma(value: float) -> int:
    return _round_to_10(int(round(value * 1000)))


def _volts_to_mv(value: float) -> int:
    return _round_to_10(int(round(value * 1000)))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run repeated charge/discharge cycles on an EBC-A20 and log results."
    )
    parser.add_argument("--port", help="Serial port (default: auto-detect CH340/CP210x)")
    parser.add_argument("--list-ports", action="store_true", help="List serial ports and exit")
    parser.add_argument("--cycles", type=int, default=10)
    parser.add_argument("--charge-current", type=float, default=0.6, help="Charge current in A")
    parser.add_argument("--charge-voltage", type=float, default=4.2, help="Charge voltage in V")
    parser.add_argument(
        "--charge-cutoff-current",
        type=float,
        default=0.1,
        help="Charge termination current in A (the EBC-A20 applies at least 0.1 A)",
    )
    parser.add_argument(
        "--discharge-current", type=float, default=0.6, help="Discharge current in A"
    )
    parser.add_argument(
        "--discharge-cutoff-voltage",
        type=float,
        default=3.0,
        help="Discharge cutoff voltage in V",
    )
    parser.add_argument(
        "--discharge-time", type=int, default=0, help="Discharge cutoff time in minutes (0=off)"
    )
    parser.add_argument("--rest", type=float, default=30.0, help="Rest between phases in s")
    parser.add_argument(
        "--charge-timeout",
        type=float,
        help=f"Charge phase timeout in s (default {DEFAULT_CHARGE_TIMEOUT_S:.0f})",
    )
    parser.add_argument(
        "--discharge-timeout",
        type=float,
        help=(
            "Discharge phase timeout in s (default: twice the time a cell at "
            f"--rated-mah needs, else {DEFAULT_DISCHARGE_TIMEOUT_S:.0f})"
        ),
    )
    parser.add_argument(
        "--phase-timeout",
        type=float,
        help="Timeout in s for both phases unless set separately (legacy)",
    )
    parser.add_argument(
        "--conditioning-cycles",
        type=int,
        default=0,
        help="Leading cycles excluded from the reported statistics (default 0)",
    )
    parser.add_argument(
        "--min-start-voltage",
        type=float,
        default=1.0,
        help="Refuse to start below this battery voltage (V)",
    )
    parser.add_argument("--out", type=Path, default=Path("results"), help="Output directory")
    parser.add_argument(
        "--cells",
        type=int,
        default=1,
        help="Number of cells to test in one batch (default 1)",
    )
    parser.add_argument(
        "--labels",
        help="Comma-separated cell labels; implies a batch, e.g. cellA,cellB,cellC,cellD",
    )
    parser.add_argument(
        "--rated-mah",
        type=float,
        help="Advertised capacity in mAh, used to report percent of rated",
    )
    parser.add_argument(
        "--web", action="store_true", help="Serve a live web UI on localhost"
    )
    parser.add_argument(
        "--web-port", type=int, default=8765, help="Web UI port (default 8765)"
    )
    parser.add_argument(
        "--no-open", action="store_true", help="Do not open the browser automatically"
    )
    parser.add_argument("--simulate", action="store_true", help="Run against a fake device")
    parser.add_argument(
        "--sim-phase-seconds",
        type=float,
        default=4.0,
        help="Real seconds per simulated phase",
    )
    parser.add_argument(
        "--yes", action="store_true", help="Skip the interactive confirmation"
    )
    return parser


def default_discharge_timeout(rated_mah: float | None, discharge_current_ma: int) -> float:
    """Twice the time a cell at rated capacity needs, so good cells never time out."""
    if rated_mah and discharge_current_ma > 0:
        return max(3600.0, 2.0 * rated_mah / discharge_current_ma * 3600.0)
    return DEFAULT_DISCHARGE_TIMEOUT_S


def params_from_args(args: argparse.Namespace) -> CycleParams:
    discharge_current_ma = _amps_to_ma(args.discharge_current)
    charge_timeout = args.charge_timeout
    discharge_timeout = args.discharge_timeout
    if args.phase_timeout is not None:
        if charge_timeout is None:
            charge_timeout = args.phase_timeout
        if discharge_timeout is None:
            discharge_timeout = args.phase_timeout
    if charge_timeout is None:
        charge_timeout = DEFAULT_CHARGE_TIMEOUT_S
    if discharge_timeout is None:
        discharge_timeout = default_discharge_timeout(args.rated_mah, discharge_current_ma)
    return CycleParams(
        cycles=args.cycles,
        charge_current_ma=_amps_to_ma(args.charge_current),
        charge_voltage_mv=_volts_to_mv(args.charge_voltage),
        charge_cutoff_current_ma=_amps_to_ma(args.charge_cutoff_current),
        discharge_current_ma=discharge_current_ma,
        discharge_cutoff_voltage_mv=_volts_to_mv(args.discharge_cutoff_voltage),
        discharge_cutoff_min=args.discharge_time,
        rest_s=args.rest,
        charge_timeout_s=charge_timeout,
        discharge_timeout_s=discharge_timeout,
        min_start_voltage_mv=_volts_to_mv(args.min_start_voltage),
        conditioning_cycles=args.conditioning_cycles,
    )


def labels_from_args(args: argparse.Namespace) -> list[str]:
    if args.labels:
        labels = [label.strip() for label in args.labels.split(",") if label.strip()]
        if not labels:
            raise ValueError("--labels must contain at least one label")
        return labels
    if args.cells > 1:
        return [f"cell{index}" for index in range(1, args.cells + 1)]
    return ["cell"]


def run_session(
    device,
    params: CycleParams,
    labels: list[str],
    out_dir: Path,
    rated_mah: float | None = None,
    state=None,
    console: Console | None = None,
    gate=None,
) -> int:
    """Run the batch and always leave a usable record on disk.

    Samples stream to ``samples.csv`` and every finished cycle rewrites
    ``cycles.csv``, ``stats.txt`` and the plots. On an error or Ctrl-C the
    device is stopped and the partial results are written. ``gate(index,
    label)`` blocks until the next cell is connected. Returns the exit code.
    """
    batch = len(labels) > 1
    out_dir.mkdir(parents=True, exist_ok=True)
    if console is None:
        console = Console(log_path=out_dir / "run.log")
    results: list[CycleResult] = []
    writers: dict[int, SampleWriter] = {}
    current = {"index": -1}

    def cell_dir(index: int) -> Path:
        return out_dir / labels[index] if batch else out_dir

    def on_cell_start(index: int, label: str) -> None:
        current["index"] = index
        if state is not None:
            state.start_cell(index, label)
        console.log(f"\n=== Cell {label} ({index + 1}/{len(labels)}) ===")
        writers[index] = SampleWriter(cell_dir(index) / "samples.csv")

    def on_phase(cycle: int, phase: str) -> None:
        if state is not None:
            state.set_phase(cycle, phase)

    def on_sample(
        cycle: int, total_cycles: int, phase: str, elapsed_s: float, sample: Sample
    ) -> None:
        if state is not None:
            state.add_sample(sample)
        writers[current["index"]].write(sample)
        console.status(cycle, total_cycles, phase, elapsed_s, sample)

    def on_cycle(result: CycleResult) -> None:
        if state is not None:
            state.set_cycles(result.cycles)
        write_outputs(result, params, cell_dir(current["index"]), rated_mah, echo=False)

    def finish_cell(index: int, result: CycleResult) -> None:
        writer = writers.pop(index, None)
        if writer is not None:
            writer.close()
        write_outputs(result, params, cell_dir(index), rated_mah)
        console.log(f"Wrote results to {cell_dir(index)}")

    def on_cell_complete(index: int, label: str, result: CycleResult) -> None:
        if state is not None:
            status = "done" if result.status == "complete" else "failed"
            state.complete_cell(result, status=status)
        finish_cell(index, result)

    def swap_gate(index: int, label: str) -> None:
        previous = results[index - 1].status
        outcome = "done" if previous == "complete" else previous
        message = f"Cell {labels[index - 1]} {outcome}. Swap to {label}, then press Enter."
        console.log(message)
        if state is not None:
            state.wait_for_swap(message)
        if gate is not None:
            gate(index, label)
        if state is not None:
            state.resume()

    code, reason = 0, ""
    try:
        run_batch(
            device,
            params,
            labels,
            log=console.log,
            gate=swap_gate if batch else None,
            on_cell_start=on_cell_start,
            on_cell_complete=on_cell_complete,
            on_cycle=on_cycle,
            on_phase=on_phase,
            on_sample=on_sample,
            results=results,
        )
    except KeyboardInterrupt:
        code, reason = 130, "interrupted"
    except (OSError, RuntimeError) as error:  # serial.SerialException is an OSError
        code, reason = 1, str(error) or type(error).__name__
    finally:
        device.close()

    if code:
        console.log(f"Aborted ({reason}); device stopped.")
        if results and results[-1].status == "running":
            results[-1].status = f"aborted: {reason}"
            finish_cell(len(results) - 1, results[-1])
        if state is not None:
            state.set_error(reason)
    if batch:
        write_cells_summary(results, labels, params, rated_mah, out_dir)
        console.log(f"Wrote batch summary to {out_dir / 'cells.csv'}")
    if code == 0:
        if state is not None:
            state.finish()
        if any(result.status != "complete" for result in results):
            code = 1
    return code


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list_ports:
        list_serial_ports()
        return 0
    try:
        params = params_from_args(args)
        params.validate()
        labels = labels_from_args(args)
    except ValueError as error:
        print(f"Invalid parameters: {error}", file=sys.stderr)
        return 2

    if args.simulate:
        device = SimDevice(params, phase_seconds=args.sim_phase_seconds)
        port_name = "simulated device"
    else:
        if serial is None:
            print("pyserial is not installed. Run: pip install pyserial", file=sys.stderr)
            return 2
        port_name = args.port or find_ebc_port()
        if not port_name:
            print(
                "No EBC-A20 serial port found. Use --list-ports or pass --port.",
                file=sys.stderr,
            )
            return 2
        try:
            device = SerialDevice(port_name)
        except Exception as error:
            print(f"Failed to open {port_name}: {error}", file=sys.stderr)
            return 1

    reported = ""
    if params.conditioning_cycles:
        span = planned_cycle_range(params)
        reported = f" (statistics from {'cycles' if '-' in span else 'cycle'} {span})"
    discharge_limit = (
        f", time limit {params.discharge_cutoff_min} min" if params.discharge_cutoff_min else ""
    )
    console = Console(log_path=args.out / "run.log")
    cli_args = sys.argv[1:] if argv is None else argv
    console.log("Command: cycle_test.py " + " ".join(shlex.quote(arg) for arg in cli_args))
    console.log(
        f"Device: {port_name}\n"
        f"Cells: {', '.join(labels)}\n"
        f"Cycles per cell: {params.cycles}{reported}\n"
        f"Charge: {params.charge_current_ma / 1000:.3f} A to "
        f"{params.charge_voltage_mv / 1000:.3f} V, cutoff "
        f"{params.charge_cutoff_current_ma / 1000:.3f} A\n"
        f"Discharge: {params.discharge_current_ma / 1000:.3f} A to "
        f"{params.discharge_cutoff_voltage_mv / 1000:.3f} V{discharge_limit}\n"
        f"Rest: {params.rest_s:.0f} s\n"
        f"Timeouts: charge {params.charge_timeout_s / 3600:.1f} h, "
        f"discharge {params.discharge_timeout_s / 3600:.1f} h\n"
        f"Output: {args.out}"
    )
    if not args.simulate and not args.yes and sys.stdin.isatty():
        answer = input("Start the test? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            device.close()
            print("Aborted.")
            return 1

    state = None
    if args.web:
        from cycle_web import LiveState, start_server

        state = LiveState()
        state.start_batch(labels, params, rated_mah=args.rated_mah)
        try:
            server, _thread = start_server(state, port=args.web_port)
        except OSError as error:
            device.close()
            print(
                f"Failed to start web server on port {args.web_port}: {error}",
                file=sys.stderr,
            )
            return 2
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        print(f"Live web UI: {url}")
        if not args.no_open:
            import webbrowser

            webbrowser.open(url)

    def wait_for_enter(_index: int, _label: str) -> None:
        if args.simulate:
            return
        if not sys.stdin.isatty():
            raise RuntimeError("Cell swap requires an interactive terminal")
        try:
            input()
        except EOFError as error:
            raise RuntimeError("Cell swap requires an interactive terminal") from error

    return run_session(
        device,
        params,
        labels,
        args.out,
        rated_mah=args.rated_mah,
        state=state,
        console=console,
        gate=wait_for_enter,
    )


if __name__ == "__main__":
    raise SystemExit(main())
