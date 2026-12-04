import contextlib
import csv
import dataclasses
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import serial

import cycle_test as ct

# Idle CV-charge report captured from an EBC-A20 (firmware 3.0.8) right after
# a charge requested at 0.6 A / 4.2 V / 0.06 A cutoff. The device echoes the
# settings it applied: 600 mA, 4.20 V and a 0.10 A cutoff (it clamped 0.06 A).
CAPTURED_IDLE_CHARGE = bytes.fromhex("fa020000110500a70000003c01b4000a093bf8")


def inbound(
    cmd, current_ma, voltage_mv, capacity_mah, f9=302, f11=0, f13=0, device_type=0x09
):
    payload = (
        bytes([cmd])
        + bytes(ct.encode_base240(current_ma // 10))
        + bytes(ct.encode_base240(voltage_mv))
        + bytes(ct.encode_base240(capacity_mah))
        + b"\x00\x00"
        + bytes(ct.encode_base240(f9))
        + bytes(ct.encode_base240(f11))
        + bytes(ct.encode_base240(f13))
        + bytes([device_type])
    )
    assert len(payload) == 16, len(payload)
    return b"\xfa" + payload + bytes([ct.xor_checksum(payload)]) + b"\xf8"


CHARGE_CMDS = {"idle": 0x02, "active": 0x0C, "finished": 0x16}
DISCHARGE_CMDS = {"idle": 0x00, "active": 0x0A, "finished": 0x14}


def charge_report(state, capacity_mah, current_ma=300, voltage_mv=4150, cutoff_ma=100):
    return ct.Report(
        cmd=CHARGE_CMDS[state],
        state=state,
        kind="charge",
        voltage_mv=voltage_mv,
        current_ma=current_ma,
        capacity_mah=capacity_mah,
        set_current_ma=600,
        set_voltage_mv=4200,
        set_cutoff_current_ma=cutoff_ma,
    )


def discharge_report(state, capacity_mah, current_ma=240, voltage_mv=3700):
    return ct.Report(
        cmd=DISCHARGE_CMDS[state],
        state=state,
        kind="discharge_cc",
        voltage_mv=voltage_mv,
        current_ma=current_ma,
        capacity_mah=capacity_mah,
        set_current_ma=240,
        set_voltage_mv=2750,
        set_time_min=0,
    )


def idle_of(report):
    cmds = CHARGE_CMDS if report.kind == "charge" else DISCHARGE_CMDS
    return dataclasses.replace(report, state="idle", cmd=cmds["idle"], current_ma=0)


CHARGE_OK = [[charge_report("active", 0)], [charge_report("finished", 120)]]
DISCHARGE_OK = [[discharge_report("active", 0)], [discharge_report("finished", 100)]]
IGNORED_START = [[discharge_report("finished", 900)]]


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ScriptedDevice:
    """Device double: each Start command plays the next scripted reaction.

    A reaction is a list of report batches. One batch is returned per read and
    the last batch repeats, like the real device streaming its final state.
    Stop switches to idle reports of the mode that was running.
    """

    def __init__(self, reactions, initial=None):
        self.reactions = list(reactions)
        self.batches = [initial or []]
        self.sent = []

    def send(self, frame):
        self.sent.append(bytes(frame))
        if frame[1] in (ct.CMD_START_CV_CHARGE, ct.CMD_START_CC_DISCHARGE):
            self.batches = list(self.reactions.pop(0)) if self.reactions else [[]]
        elif frame[1] == ct.CMD_STOP:
            self.batches = [[idle_of(report) for report in self.batches[-1]]]

    def read_reports(self):
        if len(self.batches) > 1:
            return list(self.batches.pop(0))
        return list(self.batches[0])

    def reset_input(self):
        pass

    def close(self):
        self.send(ct.stop_frame())
        self.send(ct.disconnect_frame())


def commands(device):
    return [frame[1] for frame in device.sent if frame[1] != ct.CMD_TIMER_SYNC]


def quiet(*_args):
    return None


class CodecTest(unittest.TestCase):
    def test_base240_roundtrip(self):
        for value in (0, 1, 20, 239, 240, 330, 302, 3000):
            h, l = ct.encode_base240(value)
            self.assertEqual(ct.decode_base240(h, l), value)

    def test_connect_frame(self):
        self.assertEqual(ct.connect_frame(), bytes.fromhex("fa0500000000000005f8"))

    def test_disconnect_frame(self):
        self.assertEqual(ct.disconnect_frame(), bytes.fromhex("fa0600000000000006f8"))

    def test_stop_frame(self):
        self.assertEqual(ct.stop_frame(), bytes.fromhex("fa0200000000000002f8"))

    def test_timer_sync_frame(self):
        self.assertEqual(
            ct.timer_sync_frame(1), bytes.fromhex("fa0a0001000000000bf8")
        )

    def test_cc_discharge_matches_protocol_doc(self):
        frame = ct.start_cc_discharge_frame(200, 3300)
        self.assertEqual(frame, bytes.fromhex("fa010014015a00004ef8"))

    def test_cv_charge_frame(self):
        frame = ct.start_cv_charge_frame(3000, 4200, 100)
        self.assertEqual(frame, bytes.fromhex("fa21013c01b4000aa3f8"))

    def test_parse_cc_finished_report(self):
        report = ct.parse_frame(inbound(0x14, 600, 3900, 1180))

        self.assertEqual(report.state, "finished")
        self.assertEqual(report.kind, "discharge_cc")
        self.assertEqual(report.voltage_mv, 3900)
        self.assertEqual(report.current_ma, 600)
        self.assertEqual(report.capacity_mah, 1180)

    def test_parse_charge_active_report(self):
        report = ct.parse_frame(inbound(0x0C, 420, 4150, 300))

        self.assertEqual(report.state, "active")
        self.assertEqual(report.kind, "charge")

    def test_parse_firmware_report_is_ignored_by_phase_matching(self):
        report = ct.parse_frame(inbound(0x6E, 0, 4000, 0))

        self.assertEqual(report.state, "active")
        self.assertEqual(report.kind, "firmware")

    def test_parse_reads_device_applied_charge_setpoints(self):
        report = ct.parse_frame(CAPTURED_IDLE_CHARGE)

        self.assertEqual((report.kind, report.state), ("charge", "idle"))
        self.assertEqual(report.voltage_mv, 4085)
        self.assertEqual(report.capacity_mah, 167)
        self.assertEqual(report.set_current_ma, 600)
        self.assertEqual(report.set_voltage_mv, 4200)
        self.assertEqual(report.set_cutoff_current_ma, 100)

    def test_parse_reads_cc_discharge_setpoints(self):
        report = ct.parse_frame(inbound(0x0A, 240, 3900, 12, f9=24, f11=275, f13=2))

        self.assertEqual(report.set_current_ma, 240)
        self.assertEqual(report.set_voltage_mv, 2750)
        self.assertEqual(report.set_time_min, 2)

    def test_extract_frames_handles_partial_and_concatenated(self):
        first = inbound(0x0A, 600, 3900, 10)
        second = inbound(0x14, 600, 3000, 1200)
        third = inbound(0x0C, 420, 4150, 300)
        buf = bytearray(b"\x00\x01" + first + second + third[:-3])

        frames = ct.extract_frames(buf)

        self.assertEqual(frames, [first, second])
        self.assertEqual(bytes(buf), third[:-3])


    def test_extract_frames_keeps_frame_whose_checksum_is_the_end_byte(self):
        # Charge report (55 mAh) whose XOR checksum happens to be 0xF8.
        tricky = bytes.fromhex("fa0c001e114600370000003c01b4000a09f8f8")
        normal = inbound(0x0C, 300, 4150, 56)
        buf = bytearray(tricky + normal)

        self.assertEqual(ct.extract_frames(buf), [tricky, normal])
        self.assertEqual(ct.parse_frame(tricky).capacity_mah, 55)


class SetpointTest(unittest.TestCase):
    def test_warns_when_device_clamps_charge_cutoff(self):
        params = ct.CycleParams(
            charge_current_ma=600, charge_voltage_mv=4200, charge_cutoff_current_ma=60
        )

        warnings = ct.setpoint_warnings(ct.parse_frame(CAPTURED_IDLE_CHARGE), params)

        self.assertEqual(len(warnings), 1)
        self.assertIn("0.100 A", warnings[0])
        self.assertIn("0.060 A", warnings[0])

    def test_no_warning_when_device_applied_requested_charge(self):
        params = ct.CycleParams(
            charge_current_ma=600, charge_voltage_mv=4200, charge_cutoff_current_ma=100
        )

        self.assertEqual(
            ct.setpoint_warnings(ct.parse_frame(CAPTURED_IDLE_CHARGE), params), []
        )

    def test_warns_when_device_discharge_current_differs(self):
        params = ct.CycleParams(discharge_current_ma=300, discharge_cutoff_voltage_mv=2750)

        warnings = ct.setpoint_warnings(discharge_report("active", 0), params)

        self.assertEqual(len(warnings), 1)
        self.assertIn("0.240 A", warnings[0])
        self.assertIn("0.300 A", warnings[0])

    def test_phase_logs_warning_for_clamped_cutoff(self):
        device = ScriptedDevice([CHARGE_OK, DISCHARGE_OK])
        clock = FakeClock()
        messages = []
        params = ct.CycleParams(
            cycles=1,
            rest_s=0,
            charge_cutoff_current_ma=60,
            discharge_current_ma=240,
            discharge_cutoff_voltage_mv=2750,
        )

        ct.run_cycle_test(
            device,
            params,
            log=messages.append,
            clock=clock,
            sleep=clock.sleep,
            require_battery=False,
        )

        warnings = [m for m in messages if m.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("0.100 A", warnings[0])


class PhaseRobustnessTest(unittest.TestCase):
    def run_one_cycle(self, reactions, **params):
        device = ScriptedDevice(reactions)
        clock = FakeClock()
        result = ct.run_cycle_test(
            device,
            ct.CycleParams(cycles=1, rest_s=0, charge_cutoff_current_ma=100, **params),
            log=quiet,
            clock=clock,
            sleep=clock.sleep,
            require_battery=False,
        )
        return device, result

    def test_stale_finished_report_right_after_start_does_not_end_charge(self):
        charge = [
            [charge_report("finished", 500)],
            [charge_report("active", 0)],
            [charge_report("active", 60)],
            [charge_report("finished", 120)],
        ]

        _device, result = self.run_one_cycle([charge, DISCHARGE_OK])

        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_charge_capacity_survives_counter_reset_after_first_report(self):
        charge = [
            [charge_report("active", 1100)],
            [charge_report("active", 0)],
            [charge_report("active", 60)],
            [charge_report("finished", 120)],
        ]

        _device, result = self.run_one_cycle([charge, DISCHARGE_OK])

        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_charge_that_finishes_before_any_active_report_still_completes(self):
        _device, result = self.run_one_cycle(
            [[[charge_report("finished", 3)]], DISCHARGE_OK]
        )

        self.assertEqual(len(result.cycles), 1)

    def test_charge_ends_when_device_goes_idle_without_finished_report(self):
        # The EBC-A20 sends a single "finished" frame, then idle reports. If
        # that frame is lost, idle after active still ends the phase.
        charge = [
            [charge_report("active", 0)],
            [charge_report("active", 60)],
            [charge_report("idle", 120, current_ma=0)],
        ]

        _device, result = self.run_one_cycle([charge, DISCHARGE_OK])

        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_single_idle_report_mid_charge_does_not_end_phase(self):
        charge = [
            [charge_report("active", 0)],
            [charge_report("idle", 30, current_ma=0)],
            [charge_report("active", 60)],
            [charge_report("finished", 120)],
        ]

        _device, result = self.run_one_cycle([charge, DISCHARGE_OK])

        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_ignored_start_is_retried_after_stop(self):
        device, result = self.run_one_cycle([IGNORED_START, CHARGE_OK, DISCHARGE_OK])

        self.assertEqual(
            commands(device),
            [
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_START_CC_DISCHARGE,
            ],
        )
        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_rest_records_voltage_samples(self):
        params = ct.CycleParams(cycles=1, rest_s=0.1)
        device = ct.SimDevice(params, phase_seconds=0.02)

        result = ct.run_cycle_test(device, params, log=quiet)

        rest = [s for s in result.samples if s.phase == "rest"]
        self.assertTrue(rest)
        self.assertTrue(all(s.voltage_v > 0 for s in rest))


class BatteryWaitTest(unittest.TestCase):
    def test_waits_on_fresh_reports_not_stale_buffer(self):
        class BufferedDevice:
            def __init__(self):
                self.stale = [discharge_report("finished", 900, voltage_mv=3300)]
                self.fresh = [discharge_report("finished", 0, voltage_mv=3700)]

            def reset_input(self):
                self.stale = []

            def read_reports(self):
                if self.stale:
                    stale, self.stale = self.stale, []
                    return stale
                return self.fresh

        clock = FakeClock()

        voltage = ct.wait_for_battery(
            BufferedDevice(), ct.CycleParams(), log=quiet, clock=clock, sleep=clock.sleep
        )

        self.assertEqual(voltage, 3700)


class TimeoutParamsTest(unittest.TestCase):
    def params(self, *argv):
        return ct.params_from_args(ct.build_parser().parse_args(list(argv)))

    def test_discharge_timeout_defaults_to_twice_rated_duration(self):
        params = self.params("--rated-mah", "1200", "--discharge-current", "0.24")

        self.assertEqual(params.discharge_timeout_s, 36000)  # 2 x 1200 mAh / 240 mA
        self.assertEqual(params.charge_timeout_s, 21600)

    def test_explicit_timeouts_override_defaults(self):
        params = self.params(
            "--rated-mah", "1200", "--charge-timeout", "7000", "--discharge-timeout", "5000"
        )

        self.assertEqual((params.charge_timeout_s, params.discharge_timeout_s), (7000, 5000))

    def test_phase_timeout_sets_both_timeouts(self):
        params = self.params("--rated-mah", "1200", "--phase-timeout", "100")

        self.assertEqual((params.charge_timeout_s, params.discharge_timeout_s), (100, 100))


def cycle(number, discharge_mah, charge_mah=None):
    return ct.CycleSummary(
        cycle=number,
        charge_duration_s=7200,
        charge_capacity_mah=charge_mah if charge_mah is not None else discharge_mah + 20,
        charge_energy_wh=4.0,
        discharge_duration_s=18000,
        discharge_capacity_mah=discharge_mah,
        discharge_energy_wh=3.7,
    )


class StatsTest(unittest.TestCase):
    def test_compute_stats_reports_mean_and_fade(self):
        cycles = [
            ct.CycleSummary(
                cycle=1,
                charge_duration_s=3600,
                charge_capacity_mah=1000,
                charge_energy_wh=4.0,
                discharge_duration_s=3600,
                discharge_capacity_mah=980,
                discharge_energy_wh=3.7,
            ),
            ct.CycleSummary(
                cycle=2,
                charge_duration_s=3600,
                charge_capacity_mah=960,
                charge_energy_wh=3.8,
                discharge_duration_s=3500,
                discharge_capacity_mah=940,
                discharge_energy_wh=3.5,
            ),
        ]

        stats = ct.compute_stats(cycles)

        self.assertAlmostEqual(stats["mean_charge_capacity_mah"], 980.0)
        self.assertAlmostEqual(stats["mean_discharge_capacity_mah"], 960.0)
        self.assertAlmostEqual(stats["capacity_fade_pct"], -4.081632, places=4)
        self.assertAlmostEqual(
            stats["mean_coulombic_efficiency_pct"], 97.958333, places=4
        )

    def five_cycle_result(self):
        result = ct.CycleResult(
            cycles=[cycle(1, 900), cycle(2, 950), cycle(3, 1000), cycle(4, 1010), cycle(5, 1020)]
        )
        result.status = "complete"
        return result

    def test_cells_summary_averages_only_post_conditioning_cycles(self):
        params = ct.CycleParams(cycles=5, conditioning_cycles=2)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_cells_summary(
                [self.five_cycle_result()], ["cell1"], params, 1200, Path(tmp)
            )
            with (Path(tmp) / "cells.csv").open() as fh:
                row = next(csv.DictReader(fh))

        self.assertEqual(row["status"], "complete")
        self.assertEqual(row["reported_cycles"], "3-5")
        self.assertEqual(row["mean_discharge_capacity_mah"], "1010.0")
        self.assertEqual(row["std_discharge_capacity_mah"], "10.0")
        self.assertEqual(row["pct_of_rated"], "84.17")
        self.assertEqual(row["capacity_fade_pct"], "2.00")

    def two_cycle_result(self):
        result = ct.CycleResult(cycles=[cycle(1, 900), cycle(2, 950)])
        result.status = "complete"
        return result

    def test_cells_summary_leaves_fade_blank_for_a_single_reported_cycle(self):
        params = ct.CycleParams(cycles=2, conditioning_cycles=1)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_cells_summary(
                [self.two_cycle_result()], ["cell1"], params, 1200, Path(tmp)
            )
            with (Path(tmp) / "cells.csv").open() as fh:
                row = next(csv.DictReader(fh))

        self.assertEqual(row["mean_discharge_capacity_mah"], "950.0")
        self.assertEqual(row["capacity_fade_pct"], "")

    def test_stats_file_has_no_fade_from_a_single_reported_cycle(self):
        params = ct.CycleParams(cycles=2, conditioning_cycles=1)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_outputs(
                self.two_cycle_result(), params, Path(tmp), rated_mah=1200, echo=False
            )
            text = (Path(tmp) / "stats.txt").read_text()

        self.assertIn("Mean discharge capacity: 950.0", text)
        self.assertNotIn("Capacity fade", text)

    def test_stats_file_reports_post_conditioning_mean(self):
        params = ct.CycleParams(cycles=5, conditioning_cycles=2)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_outputs(
                self.five_cycle_result(), params, Path(tmp), rated_mah=1200, echo=False
            )
            lines = (Path(tmp) / "stats.txt").read_text().splitlines()

        mean_line = next(l for l in lines if l.startswith("Mean discharge capacity:"))
        self.assertIn("1010.0", mean_line)
        self.assertIn("10.0", mean_line)
        self.assertTrue(any("3-5" in l for l in lines))


def sample(t, cycle_number, voltage_v=4.0, current_a=0.6):
    return ct.Sample(
        t=t,
        cycle=cycle_number,
        phase="charge",
        state="active",
        voltage_v=voltage_v,
        current_a=current_a,
        capacity_mah=0.0,
    )


class PlotTest(unittest.TestCase):
    def plot(self, result):
        """Run plot_results and return the figures it saves, by file name."""
        from matplotlib.figure import Figure

        figures = {}

        def keep(fig, path, *args, **kwargs):
            figures[Path(path).name] = fig

        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            Figure, "savefig", keep
        ):
            ct.plot_results(result, Path(tmp))
        return figures

    def two_cycle_result(self):
        result = ct.CycleResult(cycles=[cycle(1, 900), cycle(2, 950)])
        result.samples = [sample(0, 1), sample(10, 1), sample(20, 2), sample(30, 2)]
        return result

    def test_curves_legend_names_each_cycle(self):
        figures = self.plot(self.two_cycle_result())

        legend = figures["curves.png"].axes[0].get_legend()
        self.assertIsNotNone(legend)
        self.assertEqual(
            [text.get_text() for text in legend.get_texts()], ["Cycle 1", "Cycle 2"]
        )

    def test_capacity_plot_ticks_whole_cycles(self):
        figures = self.plot(self.two_cycle_result())

        ticks = figures["capacity_vs_cycle.png"].axes[0].get_xticks()
        self.assertEqual(list(ticks), [1, 2])


class StatusLineTest(unittest.TestCase):
    def test_format_status_line(self):
        sample = ct.Sample(
            t=3661.0,
            cycle=2,
            phase="discharge",
            state="active",
            voltage_v=3.82,
            current_a=0.24,
            capacity_mah=412.4,
        )

        line = ct.format_status_line(2, 5, "discharge", 3661.0, sample)

        self.assertEqual(
            line, "cycle 2/5 | discharge | 01:01:01 | 3.820 V | 0.240 A | 412 mAh"
        )


class BatchTest(unittest.TestCase):
    def test_run_batch_gates_between_cells(self):
        params = ct.CycleParams(cycles=1, rest_s=0.0)
        device = ct.SimDevice(params, phase_seconds=0.02)
        gates = []

        results = ct.run_batch(
            device,
            params,
            ["cell1", "cell2"],
            log=quiet,
            gate=lambda index, label: gates.append((index, label)),
        )

        self.assertEqual(gates, [(1, "cell2")])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(len(result.cycles) == 1 for result in results))

    def run_two_cells(self, reactions, **params):
        device = ScriptedDevice(reactions)
        clock = FakeClock()
        gates = []
        results = ct.run_batch(
            device,
            ct.CycleParams(cycles=1, rest_s=0, charge_cutoff_current_ma=100, **params),
            ["cell1", "cell2"],
            log=quiet,
            gate=lambda index, label: gates.append(label),
            require_battery=False,
            clock=clock,
            sleep=clock.sleep,
        )
        return device, results, gates

    def test_charge_that_never_starts_fails_cell_and_batch_continues(self):
        device, results, gates = self.run_two_cells(
            [IGNORED_START] * 3 + [CHARGE_OK, DISCHARGE_OK]
        )

        self.assertTrue(results[0].status.startswith("failed"))
        self.assertEqual(results[1].status, "complete")
        self.assertEqual(gates, ["cell2"])
        self.assertEqual(
            commands(device),
            [
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_START_CC_DISCHARGE,
            ],
        )

    def test_discharge_timeout_stops_device_and_fails_only_that_cell(self):
        never_ends = [[discharge_report("active", 50)]]

        device, results, _gates = self.run_two_cells(
            [CHARGE_OK, never_ends, CHARGE_OK, DISCHARGE_OK], discharge_timeout_s=120
        )

        self.assertTrue(results[0].status.startswith("failed"))
        self.assertIn("timeout", results[0].status)
        self.assertEqual(results[1].status, "complete")
        self.assertEqual(
            commands(device)[:3],
            [ct.CMD_START_CV_CHARGE, ct.CMD_START_CC_DISCHARGE, ct.CMD_STOP],
        )


class FailingSimDevice(ct.SimDevice):
    """SimDevice that fails on the first read after its Nth discharge start.

    Records what was already on disk at that moment, to prove streaming.
    """

    def __init__(self, params, error, fail_on_discharge, out_dir):
        super().__init__(params, phase_seconds=0.02)
        self.error = error
        self.fail_on_discharge = fail_on_discharge
        self.out_dir = out_dir
        self.discharges = 0
        self.rows_on_disk = None
        self.cycles_on_disk = None

    def send(self, frame):
        super().send(frame)
        if frame[1] == ct.CMD_START_CC_DISCHARGE:
            self.discharges += 1

    def read_reports(self):
        if self.discharges >= self.fail_on_discharge:
            with (self.out_dir / "cell1" / "samples.csv").open() as fh:
                self.rows_on_disk = sum(1 for _ in fh) - 1
            with (self.out_dir / "cell1" / "cycles.csv").open() as fh:
                self.cycles_on_disk = sum(1 for _ in fh) - 1
            raise self.error
        return super().read_reports()


class SessionAbortTest(unittest.TestCase):
    def run_aborting_session(self, error, tmp):
        params = ct.CycleParams(cycles=3, rest_s=0.0)
        out = Path(tmp)
        device = FailingSimDevice(params, error, fail_on_discharge=2, out_dir=out)
        with contextlib.redirect_stdout(io.StringIO()):
            code = ct.run_session(
                device,
                params,
                ["cell1", "cell2"],
                out,
                rated_mah=1200,
                console=ct.Console(log_path=out / "run.log"),
                gate=lambda index, label: None,
            )
        with (out / "cells.csv").open() as fh:
            cells = list(csv.DictReader(fh))
        return code, device, cells

    def test_serial_error_keeps_streamed_data_and_writes_partial_results(self):
        error = serial.SerialException(
            "device reports readiness to read but returned no data"
        )
        with tempfile.TemporaryDirectory() as tmp:
            code, device, cells = self.run_aborting_session(error, tmp)
            stats = (Path(tmp) / "cell1" / "stats.txt").read_text()
            run_log = (Path(tmp) / "run.log").read_text()

        self.assertEqual(code, 1)
        self.assertGreater(device.rows_on_disk, 0)
        self.assertEqual(device.cycles_on_disk, 1)
        self.assertIn("aborted", stats)
        self.assertEqual(len(cells), 1)
        self.assertTrue(cells[0]["status"].startswith("aborted"))
        self.assertIn("returned no data", run_log)
        self.assertEqual(device.sent[-2:], [ct.stop_frame(), ct.disconnect_frame()])

    def test_interrupt_writes_partial_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, _device, cells = self.run_aborting_session(KeyboardInterrupt(), tmp)

        self.assertEqual(code, 130)
        self.assertEqual(cells[0]["status"], "aborted: interrupted")


class MainTest(unittest.TestCase):
    def test_simulated_cli_run_records_command_and_settings_in_run_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = [
                "--simulate",
                "--cycles", "1",
                "--rest", "0",
                "--sim-phase-seconds", "0.02",
                "--charge-cutoff-current", "0.1",
                "--out", tmp,
            ]
            with contextlib.redirect_stdout(io.StringIO()):
                code = ct.main(argv)
            run_log = (Path(tmp) / "run.log").read_text()
            stats = (Path(tmp) / "stats.txt").read_text()

        self.assertEqual(code, 0)
        self.assertIn("--sim-phase-seconds 0.02", run_log)
        self.assertIn("Charge: 0.600 A to 4.200 V, cutoff 0.100 A", run_log)
        self.assertIn("Status: complete", stats)


class SimulatedRunTest(unittest.TestCase):
    def test_simulated_run_produces_cycles_and_samples(self):
        params = ct.CycleParams(cycles=2, rest_s=0.0)
        device = ct.SimDevice(params, phase_seconds=0.03)

        result = ct.run_cycle_test(device, params, log=quiet)

        self.assertEqual(len(result.cycles), 2)
        self.assertTrue(result.samples)
        self.assertTrue(all(s.voltage_v > 0 for s in result.samples))
        self.assertTrue(all(c.charge_capacity_mah > 0 for c in result.cycles))
        self.assertTrue(all(c.discharge_capacity_mah > 0 for c in result.cycles))


if __name__ == "__main__":
    unittest.main()
