#!/usr/bin/env python3
"""Charge/discharge cycle tester for the ZKETECH EBC-A20 over USB serial."""

from __future__ import annotations

import argparse
import csv
import statistics
import sys
import time
from dataclasses import dataclass, field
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
    return Report(
        cmd=cmd,
        state=state,
        kind=kind,
        voltage_mv=decode_base240(payload[3], payload[4]),
        current_ma=decode_base240(payload[1], payload[2]) * 10,
        capacity_mah=decode_base240(payload[5], payload[6]),
    )


def extract_frames(buffer: bytearray) -> list[bytes]:
    frames: list[bytes] = []
    while True:
        start = buffer.find(START_BYTE)
        if start < 0:
            buffer.clear()
            break
        if start > 0:
            del buffer[:start]
        end = buffer.find(END_BYTE, 1)
        if end < 0:
            break
        frames.append(bytes(buffer[: end + 1]))
        del buffer[: end + 1]
    return frames


@dataclass
class CycleParams:
    cycles: int = 10
    charge_current_ma: int = 600
    charge_voltage_mv: int = 4200
    charge_cutoff_current_ma: int = 50
    discharge_current_ma: int = 600
    discharge_cutoff_voltage_mv: int = 3000
    discharge_cutoff_min: int = 0
    rest_s: float = 30.0
    phase_timeout_s: float = 6 * 3600.0
    connect_timeout_s: float = 15.0
    min_start_voltage_mv: int = 1000

    def validate(self) -> None:
        if self.cycles < 1:
            raise ValueError("cycles must be at least 1")
        if self.rest_s < 0:
            raise ValueError("rest must be >= 0 seconds")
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
    capacity = max(0.0, samples[-1].capacity_mah - samples[0].capacity_mah)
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
    def __init__(self):
        self.is_tty = sys.stdout.isatty()
        self._last_status = 0.0
        self._width = 0

    def log(self, message: str) -> None:
        self._clear()
        print(message)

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
    raise RuntimeError(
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
    log=print,
    clock=time.monotonic,
    sleep=time.sleep,
    on_sample=None,
) -> list[Sample]:
    device.send(start_frame)
    samples: list[Sample] = []
    phase_start_t: float | None = None
    last_sync = clock()
    sync_minutes = 0
    deadline = clock() + params.phase_timeout_s
    while True:
        now = clock()
        if now > deadline:
            raise TimeoutError(
                f"Cycle {cycle} {phase} phase exceeded {params.phase_timeout_s:.0f} s"
            )
        for report in device.read_reports():
            if report.kind != kind or report.state not in ("active", "finished"):
                continue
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
            if phase_start_t is None:
                phase_start_t = sample.t
            if on_sample is not None:
                on_sample(
                    cycle,
                    params.cycles,
                    phase,
                    sample.t - phase_start_t,
                    sample,
                )
            if report.cmd == finished_cmd:
                log(
                    f"Cycle {cycle} {phase} finished: "
                    f"{samples[-1].capacity_mah:.0f} mAh in "
                    f"{samples[-1].t - samples[0].t:.0f} s"
                )
                return samples
        if now - last_sync >= 60.0:
            sync_minutes += 1
            device.send(timer_sync_frame(sync_minutes))
            last_sync = now
        sleep(0.02)


def _rest(device, seconds: float, log=print, clock=time.monotonic, sleep=time.sleep):
    if seconds <= 0:
        return
    log(f"Resting for {seconds:.0f} s")
    end = clock() + seconds
    while clock() < end:
        device.read_reports()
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
) -> CycleResult:
    params.validate()
    if require_battery:
        wait_for_battery(device, params, log=log, clock=clock, sleep=sleep)
    result = CycleResult()
    test_start = clock()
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
            log=log,
            clock=clock,
            sleep=sleep,
            on_sample=on_sample,
        )
        result.samples.extend(charge)
        if on_phase is not None:
            on_phase(cycle, "rest")
        _rest(device, params.rest_s, log=log, clock=clock, sleep=sleep)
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
            log=log,
            clock=clock,
            sleep=sleep,
            on_sample=on_sample,
        )
        result.samples.extend(discharge)
        if on_phase is not None:
            on_phase(cycle, "rest")
        _rest(device, params.rest_s, log=log, clock=clock, sleep=sleep)
        summary = summarize_cycle(cycle, charge, discharge)
        result.cycles.append(summary)
        log(
            f"Cycle {cycle}: charge {summary.charge_capacity_mah:.0f} mAh, "
            f"discharge {summary.discharge_capacity_mah:.0f} mAh, "
            f"coulombic {summary.coulombic_efficiency_pct:.1f} %"
        )
        if on_cycle is not None:
            on_cycle(result)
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
) -> list[CycleResult]:
    results: list[CycleResult] = []
    for index, label in enumerate(labels):
        if index > 0 and gate is not None:
            gate(index, label)
        if on_cell_start is not None:
            on_cell_start(index, label)
        result = run_cycle_test(
            device,
            params,
            log=log,
            clock=clock,
            sleep=sleep,
            require_battery=require_battery,
            on_cycle=on_cycle,
            on_phase=on_phase,
            on_sample=on_sample,
        )
        results.append(result)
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

    def send(self, frame: bytes) -> None:
        self.sent.append(bytes(frame))
        cmd = frame[1]
        if cmd == CMD_START_CV_CHARGE:
            self.mode = "charge"
            self.started = time.monotonic()
        elif cmd == CMD_START_CC_DISCHARGE:
            self.mode = "discharge"
            self.started = time.monotonic()
        elif cmd in (CMD_STOP, CMD_DISCONNECT):
            self.mode = None

    def read_reports(self) -> list[Report]:
        if self.mode is None:
            return [
                Report(0x64, "idle", "firmware", 3700, 0, 0),
            ]
        elapsed = time.monotonic() - self.started
        frac = min(elapsed / self.phase_seconds, 1.0)
        finished = frac >= 1.0
        nominal_mah = 1200.0
        if self.mode == "charge":
            voltage = int((3.2 + (4.2 - 3.2) * frac) * 1000)
            current = int(
                self.params.charge_current_ma * (1.0 - 0.9 * max(0.0, (frac - 0.7) / 0.3))
            )
            capacity = int(nominal_mah * frac)
            cmd = FINISHED_CHARGE if finished else 0x0C
            kind = "charge"
        else:
            voltage = int((4.2 - (4.2 - 3.0) * frac) * 1000)
            current = self.params.discharge_current_ma
            capacity = int(nominal_mah * frac)
            cmd = FINISHED_CC_DISCHARGE if finished else 0x0A
            kind = "discharge_cc"
        return [
            Report(
                cmd=cmd,
                state="finished" if finished else "active",
                kind=kind,
                voltage_mv=max(voltage, 0),
                current_ma=max(current, 0),
                capacity_mah=capacity,
            )
        ]

    def close(self) -> None:
        self.mode = None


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


def write_outputs(
    result: CycleResult,
    params: CycleParams,
    out_dir: Path,
    rated_mah: float | None = None,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "samples.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            ["timestamp_s", "cycle", "phase", "state", "voltage_v", "current_a", "capacity_mah"]
        )
        for sample in result.samples:
            writer.writerow(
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
    with (out_dir / "cycles.csv").open("w", newline="") as fh:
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
    stats = compute_stats(result.cycles)
    lines = [
        f"Cycles: {int(stats['cycles'])}",
        f"Charge voltage: {params.charge_voltage_mv / 1000.0:.3f} V",
        f"Charge current: {params.charge_current_ma / 1000.0:.3f} A",
        f"Charge cutoff current: {params.charge_cutoff_current_ma / 1000.0:.3f} A",
        f"Discharge current: {params.discharge_current_ma / 1000.0:.3f} A",
        f"Discharge cutoff voltage: {params.discharge_cutoff_voltage_mv / 1000.0:.3f} V",
        "",
        f"Mean charge capacity: {stats['mean_charge_capacity_mah']:.1f} mAh",
        f"Std charge capacity: {stats['std_charge_capacity_mah']:.1f} mAh",
        f"Mean discharge capacity: {stats['mean_discharge_capacity_mah']:.1f} mAh",
        f"Std discharge capacity: {stats['std_discharge_capacity_mah']:.1f} mAh",
        f"Mean charge energy: {stats['mean_charge_energy_wh']:.3f} Wh",
        f"Mean discharge energy: {stats['mean_discharge_energy_wh']:.3f} Wh",
        f"Mean coulombic efficiency: {stats['mean_coulombic_efficiency_pct']:.2f} %",
        f"Mean energy efficiency: {stats['mean_energy_efficiency_pct']:.2f} %",
        f"Capacity fade: {stats['capacity_fade_pct']:.2f} %",
        f"First/last discharge capacity: "
        f"{stats['first_discharge_capacity_mah']:.1f} / "
        f"{stats['last_discharge_capacity_mah']:.1f} mAh",
    ]
    if rated_mah:
        lines.append(
            f"Mean discharge capacity vs rated {rated_mah:.0f} mAh: "
            f"{stats['mean_discharge_capacity_mah'] / rated_mah * 100.0:.2f} %"
        )
    (out_dir / "stats.txt").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    try:
        plot_results(result, out_dir)
    except ImportError:
        print("matplotlib not installed; skipping plots", file=sys.stderr)


def write_cells_summary(
    results: list[CycleResult],
    labels: list[str],
    rated_mah: float | None,
    out_dir: Path,
) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "cells.csv").open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "cell",
                "cycles",
                "mean_charge_capacity_mah",
                "mean_discharge_capacity_mah",
                "pct_of_rated",
                "mean_coulombic_efficiency_pct",
                "mean_energy_efficiency_pct",
                "capacity_fade_pct",
            ]
        )
        for label, result in zip(labels, results):
            stats = compute_stats(result.cycles)
            writer.writerow(
                [
                    label,
                    len(result.cycles),
                    f"{stats['mean_charge_capacity_mah']:.1f}",
                    f"{stats['mean_discharge_capacity_mah']:.1f}",
                    (
                        f"{stats['mean_discharge_capacity_mah'] / rated_mah * 100:.2f}"
                        if rated_mah
                        else ""
                    ),
                    f"{stats['mean_coulombic_efficiency_pct']:.2f}",
                    f"{stats['mean_energy_efficiency_pct']:.2f}",
                    f"{stats['capacity_fade_pct']:.2f}",
                ]
            )


def plot_results(result: CycleResult, out_dir: Path) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    cycle_ids = [cycle.cycle for cycle in result.cycles]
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
        ax_v.plot(times, [s.voltage_v for s in points], color=color, linewidth=0.9)
        ax_i.plot(times, [s.current_a for s in points], color=color, linewidth=0.9)
    ax_v.set_ylabel("Voltage (V)")
    ax_i.set_ylabel("Current (A)")
    ax_i.set_xlabel("Elapsed time (h)")
    ax_v.set_title("Measured charge/discharge curves")
    ax_v.grid(True, alpha=0.3)
    ax_i.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_dir / "curves.png", dpi=150)
    plt.close(fig)

    fig, ax = plt.subplots(figsize=(9, 5))
    ax.plot(
        cycle_ids,
        [c.charge_capacity_mah for c in result.cycles],
        "o-",
        label="Charge capacity",
    )
    ax.plot(
        cycle_ids,
        [c.discharge_capacity_mah for c in result.cycles],
        "s-",
        label="Discharge capacity",
    )
    ax.set_xlabel("Cycle")
    ax.set_ylabel("Capacity (mAh)")
    ax.grid(True, alpha=0.3)
    ax2 = ax.twinx()
    ax2.plot(
        cycle_ids,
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
        default=0.05,
        help="Charge termination current in A",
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
        "--phase-timeout", type=float, default=6 * 3600.0, help="Per-phase timeout in s"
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


def params_from_args(args: argparse.Namespace) -> CycleParams:
    return CycleParams(
        cycles=args.cycles,
        charge_current_ma=_amps_to_ma(args.charge_current),
        charge_voltage_mv=_volts_to_mv(args.charge_voltage),
        charge_cutoff_current_ma=_amps_to_ma(args.charge_cutoff_current),
        discharge_current_ma=_amps_to_ma(args.discharge_current),
        discharge_cutoff_voltage_mv=_volts_to_mv(args.discharge_cutoff_voltage),
        discharge_cutoff_min=args.discharge_time,
        rest_s=args.rest,
        phase_timeout_s=args.phase_timeout,
        min_start_voltage_mv=_volts_to_mv(args.min_start_voltage),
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


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list_ports:
        list_serial_ports()
        return 0
    params = params_from_args(args)
    try:
        params.validate()
        labels = labels_from_args(args)
    except ValueError as error:
        print(f"Invalid parameters: {error}", file=sys.stderr)
        return 2
    batch = len(labels) > 1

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

    print(
        f"Device: {port_name}\n"
        f"Cells: {', '.join(labels)}\n"
        f"Cycles per cell: {params.cycles}\n"
        f"Charge: {params.charge_current_ma / 1000:.3f} A to "
        f"{params.charge_voltage_mv / 1000:.3f} V, cutoff "
        f"{params.charge_cutoff_current_ma / 1000:.3f} A\n"
        f"Discharge: {params.discharge_current_ma / 1000:.3f} A to "
        f"{params.discharge_cutoff_voltage_mv / 1000:.3f} V\n"
        f"Rest: {params.rest_s:.0f} s"
    )
    if not args.simulate and not args.yes and sys.stdin.isatty():
        answer = input("Start the test? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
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

    console = Console()

    def on_phase(cycle: int, phase: str) -> None:
        if state is not None:
            state.set_phase(cycle, phase)

    def on_sample(
        cycle: int,
        total_cycles: int,
        phase: str,
        elapsed_s: float,
        sample: Sample,
    ) -> None:
        if state is not None:
            state.add_sample(sample)
        console.status(cycle, total_cycles, phase, elapsed_s, sample)

    def on_cycle(result: CycleResult) -> None:
        if state is not None:
            state.set_cycles(result.cycles)

    def cell_out_dir(label: str) -> Path:
        return args.out / label if batch else args.out

    def on_cell_start(index: int, label: str) -> None:
        if state is not None:
            state.start_cell(index, label)
        console.log(f"\n=== Cell {label} ({index + 1}/{len(labels)}) ===")

    def on_cell_complete(index: int, label: str, result: CycleResult) -> None:
        if state is not None:
            state.complete_cell(result)
        out_dir = cell_out_dir(label)
        write_outputs(result, params, out_dir, rated_mah=args.rated_mah)
        console.log(f"Wrote results to {out_dir}")

    def gate(index: int, label: str) -> None:
        message = f"Cell {labels[index - 1]} done. Swap to {label}, then press Enter."
        console.log(message)
        if state is not None:
            state.wait_for_swap(message)
        if args.simulate:
            if state is not None:
                state.resume()
            return
        if not sys.stdin.isatty():
            raise RuntimeError("Cell swap requires an interactive terminal")
        try:
            input()
        except EOFError as error:
            raise RuntimeError("Cell swap requires an interactive terminal") from error
        if state is not None:
            state.resume()

    try:
        results = run_batch(
            device,
            params,
            labels,
            log=console.log,
            gate=gate if batch else None,
            on_cell_start=on_cell_start,
            on_cell_complete=on_cell_complete,
            on_cycle=on_cycle,
            on_phase=on_phase,
            on_sample=on_sample,
        )
    except KeyboardInterrupt:
        if state is not None:
            state.set_error("interrupted")
        print("\nInterrupted; stopping the device.", file=sys.stderr)
        return 130
    except (RuntimeError, TimeoutError) as error:
        if state is not None:
            state.set_error(str(error))
        print(f"Error: {error}", file=sys.stderr)
        return 1
    finally:
        device.close()

    if batch:
        write_cells_summary(results, labels, args.rated_mah, args.out)
        print(f"\nWrote batch summary to {args.out / 'cells.csv'}")
    if state is not None:
        state.finish()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
