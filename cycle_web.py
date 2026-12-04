"""Live web status for the EBC-A20 cycle tester (stdlib only)."""

from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from cycle_test import (
    CycleParams,
    CycleSummary,
    Sample,
    compute_stats,
    planned_cycle_range,
    reported_cycles,
)

MAX_POINTS = 2000


@dataclass
class CellRun:
    label: str
    samples: list[Sample] = field(default_factory=list)
    cycles: list[CycleSummary] = field(default_factory=list)
    status: str = "pending"


def _downsample(samples: list[Sample]) -> list[list[float]]:
    if not samples:
        return []
    stride = max(1, math.ceil(len(samples) / MAX_POINTS))
    points = [
        [round(sample.t, 3), round(sample.voltage_v, 4), round(sample.current_a, 4)]
        for sample in samples[::stride]
    ]
    last = samples[-1]
    last_point = [round(last.t, 3), round(last.voltage_v, 4), round(last.current_a, 4)]
    if not points or points[-1][0] != last_point[0]:
        points.append(last_point)
    return points


def _cycle_dict(cycle: CycleSummary) -> dict[str, float]:
    return {
        "cycle": cycle.cycle,
        "charge_duration_s": round(cycle.charge_duration_s, 1),
        "charge_capacity_mah": round(cycle.charge_capacity_mah, 1),
        "charge_energy_wh": round(cycle.charge_energy_wh, 4),
        "discharge_duration_s": round(cycle.discharge_duration_s, 1),
        "discharge_capacity_mah": round(cycle.discharge_capacity_mah, 1),
        "discharge_energy_wh": round(cycle.discharge_energy_wh, 4),
        "coulombic_efficiency_pct": round(cycle.coulombic_efficiency_pct, 3),
        "energy_efficiency_pct": round(cycle.energy_efficiency_pct, 3),
        "flags": cycle.flags,
    }


def _cell_summary(
    cell: CellRun, rated_mah: float | None, params: CycleParams | None
) -> dict:
    data = {
        "label": cell.label,
        "status": cell.status,
        "cycles_completed": len(cell.cycles),
        "cycle_summaries": [_cycle_dict(cycle) for cycle in cell.cycles],
    }
    # Statistics cover only the cycles after the conditioning ones.
    reported = reported_cycles(cell.cycles, params) if params else cell.cycles
    if reported:
        stats = compute_stats(reported)
        keys = [
            "mean_charge_capacity_mah",
            "mean_discharge_capacity_mah",
            "mean_charge_energy_wh",
            "mean_discharge_energy_wh",
            "mean_coulombic_efficiency_pct",
            "mean_energy_efficiency_pct",
        ]
        if len(reported) > 1:  # spread and change need two cycles
            keys += [
                "std_charge_capacity_mah",
                "std_discharge_capacity_mah",
                "capacity_change_pct",
            ]
        for key in keys:
            data[key] = round(stats[key], 3)
        if rated_mah:
            data["pct_of_rated"] = round(
                stats["mean_discharge_capacity_mah"] / rated_mah * 100.0, 2
            )
    return data


class LiveState:
    def __init__(self):
        self._lock = threading.Lock()
        self.params: CycleParams | None = None
        self.rated_mah: float | None = None
        self.cells: list[CellRun] = []
        self.current_index = -1
        self.cycle = 0
        self.phase: str | None = None
        self.status = "idle"
        self.message = ""

    def start_batch(
        self, labels: list[str], params: CycleParams, rated_mah: float | None = None
    ) -> None:
        with self._lock:
            self.params = params
            self.rated_mah = rated_mah
            self.cells = [CellRun(label) for label in labels]
            self.current_index = -1
            self.cycle = 0
            self.phase = None
            self.status = "running"
            self.message = ""

    def start_cell(self, index: int, label: str | None = None) -> None:
        with self._lock:
            self.current_index = index
            self.cells[index].status = "running"
            if label is not None:
                self.cells[index].label = label
            self.cycle = 0
            self.phase = None
            self.status = "running"
            self.message = ""

    def set_phase(self, cycle: int, phase: str) -> None:
        with self._lock:
            self.cycle = cycle
            self.phase = phase

    def add_sample(self, sample: Sample) -> None:
        with self._lock:
            if 0 <= self.current_index < len(self.cells):
                self.cells[self.current_index].samples.append(sample)

    def set_cycles(self, cycles: list[CycleSummary]) -> None:
        with self._lock:
            if 0 <= self.current_index < len(self.cells):
                self.cells[self.current_index].cycles = list(cycles)

    def complete_cell(self, result=None, status: str = "done") -> None:
        with self._lock:
            if 0 <= self.current_index < len(self.cells):
                if result is not None:
                    self.cells[self.current_index].cycles = list(result.cycles)
                self.cells[self.current_index].status = status

    def wait_for_swap(self, message: str) -> None:
        with self._lock:
            self.status = "waiting"
            self.message = message

    def resume(self) -> None:
        with self._lock:
            self.status = "running"
            self.message = ""

    def finish(self, message: str = "") -> None:
        with self._lock:
            self.status = "done"
            self.message = message

    def set_error(self, message: str) -> None:
        with self._lock:
            self.status = "error"
            self.message = message
            if 0 <= self.current_index < len(self.cells):
                cell = self.cells[self.current_index]
                if cell.status == "running":
                    cell.status = "aborted"

    def snapshot(self) -> dict:
        with self._lock:
            current = None
            if 0 <= self.current_index < len(self.cells):
                cell = self.cells[self.current_index]
                last = cell.samples[-1] if cell.samples else None
                current = {
                    "label": cell.label,
                    "index": self.current_index,
                    "status": cell.status,
                    "cycle": self.cycle,
                    "phase": self.phase,
                    "voltage_v": round(last.voltage_v, 4) if last else None,
                    "current_a": round(last.current_a, 4) if last else None,
                    "capacity_mah": round(last.capacity_mah, 1) if last else None,
                    "elapsed_s": round(last.t, 3) if last else 0.0,
                    "samples": _downsample(cell.samples),
                    "cycle_summaries": [_cycle_dict(cycle) for cycle in cell.cycles],
                }
            return {
                "status": self.status,
                "message": self.message,
                "rated_mah": self.rated_mah,
                "total_cycles": self.params.cycles if self.params else 0,
                "reported_cycles": planned_cycle_range(self.params) if self.params else "",
                "current": current,
                "cells": [
                    _cell_summary(cell, self.rated_mah, self.params) for cell in self.cells
                ],
            }


def index_path() -> Path:
    return Path(__file__).resolve().parent / "web" / "index.html"


def make_server(
    state: LiveState, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    path = index_path()
    # Served byte for byte: no decoding, so neither Windows' cp1252 default
    # nor a CRLF checkout changes the page.
    index_html = path.read_bytes() if path.exists() else b"<h1>EBC-A20 live</h1>"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            route = self.path.split("?", 1)[0]
            if route in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", index_html)
            elif route == "/api/state":
                body = json.dumps(state.snapshot()).encode()
                self._send(200, "application/json", body)
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")

        def _send(self, code: int, content_type: str, body: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    return ThreadingHTTPServer((host, port), Handler)


def start_server(
    state: LiveState, host: str = "127.0.0.1", port: int = 8765
) -> tuple[ThreadingHTTPServer, threading.Thread]:
    server = make_server(state, host, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread
