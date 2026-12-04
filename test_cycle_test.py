import contextlib
import csv
import dataclasses
import importlib.util
import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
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


def charge_report(state, capacity_mah, current_ma=110, voltage_mv=4200, cutoff_ma=100):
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


def discharge_report(state, capacity_mah, current_ma=240, voltage_mv=2760):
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
    the last batch repeats, like the real device streaming its final state,
    except that a "finished" report is sent once and then becomes the idle
    report of its mode, as on the EBC-A20. Stop switches to idle reports of
    the mode that was running.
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
        batch = self.batches[0]
        self.batches = [[idle_of(r) if r.state == "finished" else r for r in batch]]
        return list(batch)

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
    def run_one_cycle(self, reactions, log=quiet, **params):
        device = ScriptedDevice(reactions)
        clock = FakeClock()
        result = ct.run_cycle_test(
            device,
            ct.CycleParams(cycles=1, rest_s=0, charge_cutoff_current_ma=100, **params),
            log=log,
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
        # "finished" arrives within the stale-report grace window and is sent
        # once; the idle reports that follow confirm the phase really ended.
        device, result = self.run_one_cycle(
            [[[charge_report("finished", 3)]], DISCHARGE_OK]
        )

        self.assertEqual(len(result.cycles), 1)
        self.assertEqual(
            commands(device), [ct.CMD_START_CV_CHARGE, ct.CMD_START_CC_DISCHARGE]
        )
        self.assertIn("charge ended early", result.cycles[0].flags)

    def test_charge_cut_short_is_logged_and_flagged(self):
        charge = [
            [charge_report("active", 0, current_ma=600)],
            [charge_report("active", 50, current_ma=450)],
            [charge_report("finished", 60, current_ma=0)],
        ]
        messages = []

        _device, result = self.run_one_cycle(
            [charge, DISCHARGE_OK],
            log=messages.append,
            discharge_current_ma=240,
            discharge_cutoff_voltage_mv=2750,
        )

        self.assertIn("charge ended early", result.cycles[0].flags)
        self.assertNotIn("discharge", result.cycles[0].flags)
        warnings = [m for m in messages if m.startswith("WARNING")]
        self.assertEqual(len(warnings), 1)
        self.assertIn("cycle 1 charge", warnings[0])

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
                ct.CMD_CONNECT,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_START_CC_DISCHARGE,
            ],
        )
        self.assertEqual(result.cycles[0].charge_capacity_mah, 120)

    def test_silent_tester_fails_the_cell_within_minutes(self):
        silent = [[charge_report("active", 0)], [charge_report("active", 10)], []]
        clock = FakeClock()

        with self.assertRaisesRegex(ct.CellFailed, "no reports"):
            ct.run_cycle_test(
                ScriptedDevice([silent]),
                ct.CycleParams(cycles=1, rest_s=0),
                log=quiet,
                clock=clock,
                sleep=clock.sleep,
                require_battery=False,
            )
        self.assertLess(clock(), 600)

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

            def send(self, frame):
                pass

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

    def battery_after(self, seconds, clock):
        """Device whose cell is connected only ``seconds`` into the wait."""

        class LateBattery:
            def __init__(self):
                self.sent = []

            def send(self, frame):
                self.sent.append(bytes(frame))

            def reset_input(self):
                pass

            def read_reports(self):
                voltage = 3700 if clock() >= seconds else 0
                return [discharge_report("idle", 0, current_ma=0, voltage_mv=voltage)]

        return LateBattery()

    def test_battery_wait_sends_connect_first(self):
        clock = FakeClock()
        device = self.battery_after(0, clock)

        ct.wait_for_battery(device, ct.CycleParams(), log=quiet, clock=clock, sleep=clock.sleep)

        self.assertEqual(device.sent, [ct.connect_frame()])
        self.assertGreaterEqual(clock(), ct.CONNECT_SETTLE_S)

    def test_wait_fails_after_connect_timeout(self):
        clock = FakeClock()

        with self.assertRaises(ct.CellFailed):
            ct.wait_for_battery(
                self.battery_after(100, clock),
                ct.CycleParams(),
                log=quiet,
                clock=clock,
                sleep=clock.sleep,
            )
        self.assertLess(clock(), 100)

    def test_patient_wait_outlasts_connect_timeout_and_reminds(self):
        clock = FakeClock()
        logs = []

        voltage = ct.wait_for_battery(
            self.battery_after(100, clock),
            ct.CycleParams(),
            log=logs.append,
            clock=clock,
            sleep=clock.sleep,
            patient=True,
        )

        self.assertEqual(voltage, 3700)
        self.assertTrue(any("No battery detected" in line for line in logs))

    def silent_tester(self, seconds, clock, needs_connect=True):
        """Tester that sends nothing until ``seconds`` into the wait.

        With ``needs_connect`` it then streams only after the next Connect,
        like a tester that was reset or lost the link; otherwise it resumes
        on its own. Its cell is connected throughout.
        """

        class SilentTester:
            def __init__(self):
                self.sent = []
                self.streaming = False

            def send(self, frame):
                self.sent.append(bytes(frame))
                if bytes(frame) == ct.connect_frame() and clock() >= seconds:
                    self.streaming = True

            def reset_input(self):
                pass

            def read_reports(self):
                if not (self.streaming or (not needs_connect and clock() >= seconds)):
                    return []
                return [discharge_report("idle", 0, current_ma=0, voltage_mv=3700)]

        return SilentTester()

    def test_wait_resends_connect_until_a_silent_tester_answers(self):
        # A tester reset by a power blip, or a cable bumped during a swap,
        # streams nothing until it gets another Connect.
        clock = FakeClock()
        device = self.silent_tester(10, clock)

        voltage = ct.wait_for_battery(
            device, ct.CycleParams(), log=quiet, clock=clock, sleep=clock.sleep
        )

        self.assertEqual(voltage, 3700)
        self.assertGreater(device.sent.count(ct.connect_frame()), 1)
        # Start must not follow the Connect that woke the tester back-to-back.
        self.assertGreaterEqual(clock(), 10 + ct.CONNECT_SETTLE_S)

    def test_patient_reminder_blames_the_tester_when_it_is_silent(self):
        clock = FakeClock()
        logs = []

        ct.wait_for_battery(
            self.silent_tester(150, clock, needs_connect=False),
            ct.CycleParams(),
            log=logs.append,
            clock=clock,
            sleep=clock.sleep,
            patient=True,
        )

        reminders = [line for line in logs if "waiting" in line]
        self.assertEqual(len(reminders), 2, logs)
        for line in reminders:
            self.assertIn("No reports from the tester", line)

    def test_wait_failure_blames_the_tester_when_it_is_silent(self):
        clock = FakeClock()

        with self.assertRaises(ct.CellFailed) as caught:
            ct.wait_for_battery(
                self.silent_tester(1000, clock),
                ct.CycleParams(),
                log=quiet,
                clock=clock,
                sleep=clock.sleep,
            )

        self.assertIn("No reports from the tester", str(caught.exception))


class SwapPromptTest(unittest.TestCase):
    def test_prompt_needs_a_terminal(self):
        with self.assertRaisesRegex(RuntimeError, "interactive terminal"):
            ct.wait_for_enter(io.StringIO("\n"))

    @unittest.skipUnless(
        hasattr(os, "openpty") and importlib.util.find_spec("termios"),
        "needs a POSIX terminal",
    )
    def test_enter_typed_before_the_prompt_is_ignored(self):
        master, slave = os.openpty()
        stream = os.fdopen(slave, "r", encoding="utf-8")
        answered = threading.Event()

        def prompt():
            ct.wait_for_enter(stream)
            answered.set()

        try:
            os.write(master, b"\n")  # Enter pressed during the run
            threading.Thread(target=prompt, daemon=True).start()
            self.assertFalse(answered.wait(0.5), "an earlier Enter answered the prompt")
            os.write(master, b"\n")
            self.assertTrue(answered.wait(5))
        finally:
            stream.close()
            os.close(master)


def phase_samples(phase, values, step_s=2.0):
    """Active samples of one phase, then the device's "finished" sample.

    ``values`` are currents in A for a charge, voltages in V for a discharge.
    """
    samples = []
    for index, value in enumerate(values):
        charge = phase == "charge"
        samples.append(
            ct.Sample(
                t=index * step_s,
                cycle=1,
                phase=phase,
                state="active",
                voltage_v=4.2 if charge else value,
                current_a=value if charge else 0.24,
                capacity_mah=float(index),
            )
        )
    end = dataclasses.replace(samples[-1], t=samples[-1].t + 1.0, state="finished")
    return samples + [end]


class EarlyEndTest(unittest.TestCase):
    params = ct.CycleParams(charge_cutoff_current_ma=100, discharge_cutoff_voltage_mv=2750)

    def problem(self, phase, values, step_s=2.0, params=None):
        return ct.phase_end_problem(
            phase, phase_samples(phase, values, step_s), params or self.params
        )

    def test_charge_ending_at_cutoff_is_normal(self):
        self.assertEqual(self.problem("charge", [0.6, 0.3, 0.12, 0.11, 0.11]), "")

    def test_charge_cut_short_is_flagged(self):
        problem = self.problem("charge", [0.6, 0.6, 0.6, 0.45, 0.40, 0.30])

        self.assertIn("0.450 A", problem)
        self.assertIn("0.100 A", problem)

    def test_glitch_report_just_before_the_end_does_not_hide_a_cut_short_charge(self):
        self.assertNotEqual(self.problem("charge", [0.6, 0.35, 0.30, 0.0]), "")

    def test_cutoff_below_device_minimum_is_judged_against_applied_cutoff(self):
        params = ct.CycleParams(charge_cutoff_current_ma=60)

        self.assertEqual(
            self.problem("charge", [0.3, 0.2, 0.13, 0.12, 0.11], params=params), ""
        )

    def test_discharge_ending_at_cutoff_is_normal(self):
        self.assertEqual(self.problem("discharge", [3.6, 3.0, 2.85, 2.8, 2.77, 2.76]), "")

    def test_discharge_cut_short_is_flagged(self):
        problem = self.problem("discharge", [3.8, 3.75, 3.7, 3.65, 3.62, 3.6])

        self.assertIn("3.650 V", problem)
        self.assertIn("2.750 V", problem)

    def test_discharge_ended_by_its_time_limit_is_normal(self):
        params = ct.CycleParams(discharge_cutoff_voltage_mv=2750, discharge_cutoff_min=2)

        self.assertEqual(
            self.problem("discharge", [4.1, 4.05, 4.03], step_s=60, params=params), ""
        )

    def test_phase_without_active_report_is_flagged(self):
        finished = dataclasses.replace(
            phase_samples("charge", [0.1])[-1], state="finished"
        )

        self.assertNotEqual(ct.phase_end_problem("charge", [finished], self.params), "")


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
    def test_compute_stats_reports_mean_and_capacity_change(self):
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
        # Negative means the capacity dropped from the first to the last cycle.
        self.assertAlmostEqual(stats["capacity_change_pct"], -4.081632, places=4)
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
        self.assertEqual(row["capacity_change_pct"], "2.00")

    def two_cycle_result(self):
        result = ct.CycleResult(cycles=[cycle(1, 900), cycle(2, 950)])
        result.status = "complete"
        return result

    def test_cells_summary_leaves_spread_and_change_blank_for_a_single_reported_cycle(self):
        params = ct.CycleParams(cycles=2, conditioning_cycles=1)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_cells_summary(
                [self.two_cycle_result()], ["cell1"], params, 1200, Path(tmp)
            )
            with (Path(tmp) / "cells.csv").open() as fh:
                row = next(csv.DictReader(fh))

        self.assertEqual(row["mean_discharge_capacity_mah"], "950.0")
        self.assertEqual(row["std_discharge_capacity_mah"], "")
        self.assertEqual(row["capacity_change_pct"], "")

    def test_stats_file_has_no_spread_or_change_from_a_single_reported_cycle(self):
        params = ct.CycleParams(cycles=2, conditioning_cycles=1)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_outputs(
                self.two_cycle_result(), params, Path(tmp), rated_mah=1200, echo=False
            )
            text = (Path(tmp) / "stats.txt").read_text()

        self.assertIn("Mean discharge capacity: 950.0 mAh (n=1)", text)
        self.assertNotIn("+/-", text)
        self.assertNotIn("Capacity change", text)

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
        self.assertIn("Capacity change (cycle 3 to 5): 2.00 %", lines)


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


class FlagOutputTest(unittest.TestCase):
    def flagged_result(self):
        result = ct.CycleResult(
            cycles=[cycle(1, 900), cycle(2, 950), cycle(3, 1000), cycle(4, 700), cycle(5, 1010)]
        )
        result.cycles[3].flags = "charge ended early: current was still 0.450 A"
        result.status = "complete"
        return result

    def test_flags_reach_cycles_csv_stats_and_cells_csv(self):
        params = ct.CycleParams(cycles=5, conditioning_cycles=2)
        with tempfile.TemporaryDirectory() as tmp:
            ct.write_outputs(self.flagged_result(), params, Path(tmp), 1200, echo=False)
            ct.write_cells_summary([self.flagged_result()], ["cell1"], params, 1200, Path(tmp))
            with (Path(tmp) / "cycles.csv").open() as fh:
                rows = list(csv.DictReader(fh))
            stats = (Path(tmp) / "stats.txt").read_text()
            with (Path(tmp) / "cells.csv").open() as fh:
                cell = next(csv.DictReader(fh))

        self.assertEqual([row["flags"] != "" for row in rows], [False, False, False, True, False])
        warning = next(line for line in stats.splitlines() if line.startswith("WARNING"))
        self.assertIn("cycle 4", warning)
        self.assertEqual(cell["flagged_cycles"], "4")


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
                ct.CMD_CONNECT,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_CONNECT,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_STOP,
                ct.CMD_START_CV_CHARGE,
                ct.CMD_START_CC_DISCHARGE,
            ],
        )

    def test_batch_waits_for_the_next_cell_after_a_swap(self):
        clock = FakeClock()
        device = SwapDevice([CHARGE_OK, DISCHARGE_OK, CHARGE_OK, DISCHARGE_OK], clock, 60)

        results = ct.run_batch(
            device,
            ct.CycleParams(cycles=1, rest_s=0),
            ["cell1", "cell2"],
            log=quiet,
            gate=lambda index, label: device.swap(),
            clock=clock,
            sleep=clock.sleep,
        )

        self.assertEqual([result.status for result in results], ["complete", "complete"])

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


class SwapDevice(ScriptedDevice):
    """Reads no battery for ``absent_s`` after each swap, then the new cell."""

    def __init__(self, reactions, clock, absent_s):
        super().__init__(reactions, initial=[discharge_report("idle", 0, current_ma=0)])
        self.clock = clock
        self.absent_s = absent_s
        self.absent_until = -1.0

    def swap(self):
        self.absent_until = self.clock() + self.absent_s

    def read_reports(self):
        reports = super().read_reports()
        if self.clock() < self.absent_until:
            return [dataclasses.replace(report, voltage_mv=0) for report in reports]
        return reports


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

    def test_cells_csv_is_written_after_each_cell(self):
        params = ct.CycleParams(cycles=1, rest_s=0.0)
        seen = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)

            def gate(index, label):
                with (out / "cells.csv").open() as fh:
                    seen.extend(row["cell"] for row in csv.DictReader(fh))

            with contextlib.redirect_stdout(io.StringIO()):
                ct.run_session(
                    ct.SimDevice(params, phase_seconds=0.02),
                    params,
                    ["cell1", "cell2"],
                    out,
                    console=ct.Console(log_path=out / "run.log"),
                    gate=gate,
                )

        self.assertEqual(seen, ["cell1"])

    def test_termination_signal_writes_partial_results_and_stops_device(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, device, cells = self.run_aborting_session(
                ct.Terminated(signal.SIGTERM), tmp
            )

        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertEqual(cells[0]["status"], "aborted: terminated by SIGTERM")
        self.assertEqual(device.sent[-2:], [ct.stop_frame(), ct.disconnect_frame()])


def run_simulation_and_signal(signum, **popen_kwargs):
    """Start a simulated run, send ``signum`` once samples flow; (code, stats)."""
    with tempfile.TemporaryDirectory() as tmp:
        proc = subprocess.Popen(
            [
                sys.executable,
                "cycle_test.py",
                "--simulate",
                "--cycles", "1",
                "--rest", "0",
                "--sim-phase-seconds", "30",
                "--out", tmp,
                "--yes",
            ],
            cwd=Path(__file__).resolve().parent,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **popen_kwargs,
        )
        samples = Path(tmp) / "samples.csv"
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if samples.exists() and len(samples.read_text().splitlines()) > 2:
                break
            time.sleep(0.05)
        proc.send_signal(signum)
        proc.wait(timeout=20)
        stats_path = Path(tmp) / "stats.txt"
        stats = stats_path.read_text() if stats_path.exists() else ""
    return proc.returncode, stats


@unittest.skipUnless(hasattr(signal, "SIGHUP"), "needs POSIX signals")
class SignalTest(unittest.TestCase):
    def run_and_signal(self, signum):
        return run_simulation_and_signal(signum)

    def test_sigterm_aborts_cleanly(self):
        code, stats = self.run_and_signal(signal.SIGTERM)

        self.assertEqual(code, 128 + signal.SIGTERM)
        self.assertIn("Status: aborted: terminated by SIGTERM", stats)

    def test_sighup_aborts_cleanly(self):
        code, stats = self.run_and_signal(signal.SIGHUP)

        self.assertEqual(code, 128 + signal.SIGHUP)
        self.assertIn("Status: aborted: terminated by SIGHUP", stats)

    def test_a_second_termination_signal_cannot_interrupt_the_cleanup(self):
        # A shutdown sends SIGTERM to every process; tmux exiting then sends
        # SIGHUP. The second signal must not cut the Stop and the writes short.
        saved = {signum: signal.getsignal(signum) for signum in ct.TERMINATION_SIGNALS}
        for signum, handler in saved.items():
            self.addCleanup(signal.signal, signum, handler)
        ct.install_termination_handlers()

        with self.assertRaises(ct.Terminated):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)  # the handler raises here at the latest

        for signum in ct.TERMINATION_SIGNALS:
            self.assertIs(signal.getsignal(signum), signal.SIG_IGN, signal.Signals(signum).name)


@unittest.skipUnless(sys.platform == "win32", "Windows console events")
class CtrlBreakTest(unittest.TestCase):
    def test_ctrl_break_aborts_cleanly(self):
        code, stats = run_simulation_and_signal(
            signal.CTRL_BREAK_EVENT,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )

        self.assertEqual(code, 128 + signal.SIGBREAK)
        self.assertIn("Status: aborted: terminated by SIGBREAK", stats)


class ConsoleCloseTest(unittest.TestCase):
    """Windows calls the console handler on its own thread and ends the
    process as soon as it returns: the main thread must stop the tester and
    write the results first."""

    def setUp(self):
        saved = {signum: signal.getsignal(signum) for signum in ct.TERMINATION_SIGNALS}
        for signum, handler in saved.items():
            self.addCleanup(signal.signal, signum, handler)
        patcher = mock.patch.object(ct, "cleanup_done", threading.Event())
        self.cleanup_done = patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(ct.console_close.update, reason=None)

    def test_closing_the_window_stops_the_run_before_the_handler_returns(self):
        ct.install_termination_handlers()
        returned = []
        handler = threading.Thread(
            target=lambda: returned.append(ct.on_console_event(ct.CTRL_CLOSE_EVENT))
        )

        with self.assertRaises(ct.Terminated) as caught:
            handler.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:  # the main thread at work
                time.sleep(0.01)

        self.assertEqual(str(caught.exception), "console window closed")
        handler.join(0.3)
        self.assertEqual(returned, [], "the handler returned before the cleanup")
        self.cleanup_done.set()
        handler.join(5)
        self.assertEqual(returned, [True])

    def test_ctrl_c_and_ctrl_break_go_to_the_signal_handlers(self):
        self.assertFalse(ct.on_console_event(ct.CTRL_C_EVENT))
        self.assertFalse(ct.on_console_event(ct.CTRL_BREAK_EVENT))
        self.assertIsNone(ct.console_close["reason"])

    def test_main_reports_the_cleanup_done(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--simulate", "--cycles", "1", "--rest", "0",
                    "--sim-phase-seconds", "0.2", "--out", tmp, "--yes"]
            with contextlib.redirect_stdout(io.StringIO()):
                code = ct.main(argv)

        self.assertEqual(code, 0)
        self.assertTrue(self.cleanup_done.is_set())


class KeepAwakeTest(unittest.TestCase):
    def kernel32(self, result):
        calls = []

        class Kernel32:
            def SetThreadExecutionState(self, flags):
                calls.append(flags)
                return result

        return Kernel32(), calls

    def test_blocks_idle_sleep_on_windows(self):
        kernel32, calls = self.kernel32(result=ct.ES_CONTINUOUS)
        logs = []

        ct.keep_awake(logs.append, kernel32=kernel32)

        self.assertEqual(calls, [ct.ES_CONTINUOUS | ct.ES_SYSTEM_REQUIRED])
        self.assertEqual(logs, ["Windows will not sleep while the test runs."])

    def test_warns_when_windows_refuses(self):
        kernel32, _calls = self.kernel32(result=0)
        logs = []

        ct.keep_awake(logs.append, kernel32=kernel32)

        self.assertEqual(len(logs), 1)
        self.assertTrue(logs[0].startswith("WARNING:"), logs)

    @unittest.skipIf(sys.platform == "win32", "on Windows it calls the real API")
    def test_does_nothing_elsewhere(self):
        logs = []

        ct.keep_awake(logs.append)

        self.assertEqual(logs, [])

    @unittest.skipUnless(sys.platform == "win32", "Windows API")
    def test_real_windows_api_accepts_the_request(self):
        import ctypes

        self.addCleanup(ctypes.windll.kernel32.SetThreadExecutionState, ct.ES_CONTINUOUS)
        logs = []

        ct.keep_awake(logs.append)

        self.assertEqual(logs, ["Windows will not sleep while the test runs."])

    def test_main_keeps_the_computer_awake(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = ["--simulate", "--cycles", "1", "--rest", "0",
                    "--sim-phase-seconds", "0.2", "--out", tmp, "--yes"]
            with mock.patch.object(ct, "keep_awake") as keep_awake:
                with contextlib.redirect_stdout(io.StringIO()):
                    ct.main(argv)

        keep_awake.assert_called_once()


class ConsoleTest(unittest.TestCase):
    def test_log_reaches_run_log_when_the_terminal_is_gone(self):
        class ClosedTerminal(io.StringIO):
            def write(self, _text):
                raise OSError(5, "Input/output error")

        with tempfile.TemporaryDirectory() as tmp:
            console = ct.Console(log_path=Path(tmp) / "run.log")
            with contextlib.redirect_stdout(ClosedTerminal()):
                console.log("Aborted (terminated by SIGHUP); device stopped.")
            run_log = (Path(tmp) / "run.log").read_text()

        self.assertIn("terminated by SIGHUP", run_log)


class MainTest(unittest.TestCase):
    def sim_argv(self, out, *extra):
        return [
            "--simulate",
            "--cycles", "1",
            "--rest", "0",
            "--sim-phase-seconds", "0.02",
            "--out", out,
            *extra,
        ]

    def run_main(self, argv):
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            code = ct.main(argv)
        return code, stderr.getvalue()

    def test_existing_results_are_not_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "samples.csv").write_text("keep me\n")

            code, stderr = self.run_main(self.sim_argv(tmp))
            kept = (Path(tmp) / "samples.csv").read_text()

        self.assertEqual(code, 2)
        self.assertEqual(kept, "keep me\n")
        self.assertIn("--overwrite", stderr)

    def test_batch_refuses_existing_cell_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "cell2").mkdir()
            (Path(tmp) / "cell2" / "samples.csv").write_text("keep me\n")

            code, _stderr = self.run_main(self.sim_argv(tmp, "--cells", "2"))

        self.assertEqual(code, 2)

    def test_overwrite_flag_reuses_the_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "samples.csv").write_text("old\n")

            code, _stderr = self.run_main(self.sim_argv(tmp, "--overwrite"))
            header = (Path(tmp) / "samples.csv").read_text().splitlines()[0]

        self.assertEqual(code, 0)
        self.assertTrue(header.startswith("timestamp_s"))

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


class StartupChecksTest(unittest.TestCase):
    def test_batch_without_terminal_is_refused_before_opening_the_port(self):
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            ct.sys, "stdin", io.StringIO("")
        ), mock.patch.object(
            ct, "SerialDevice", side_effect=AssertionError("port opened")
        ), contextlib.redirect_stderr(stderr):
            code = ct.main(
                ["--cells", "2", "--port", "/dev/no-such-port", "--yes", "--out", tmp]
            )

        self.assertEqual(code, 2)
        self.assertIn("interactive terminal", stderr.getvalue())

    def test_windows_refusal_names_terminals_that_work(self):
        # Python under Git Bash's terminal (mintty) sees no console.
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
            ct.sys, "stdin", io.StringIO("")
        ), mock.patch.object(ct.sys, "platform", "win32"), mock.patch.object(
            ct, "SerialDevice", side_effect=AssertionError("port opened")
        ), contextlib.redirect_stderr(stderr):
            code = ct.main(["--cells", "2", "--port", "COM9", "--yes", "--out", tmp])

        self.assertEqual(code, 2)
        self.assertIn("PowerShell", stderr.getvalue())
        self.assertIn("Git Bash", stderr.getvalue())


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

    def test_simulated_phases_end_at_their_cutoffs(self):
        # One fake clock for simulator and run keeps the sample spacing
        # fixed. In real time a slow machine (a CI runner) overshoots each
        # sleep, samples the end of a phase too coarsely and gets flagged.
        clock = FakeClock()
        params = ct.CycleParams(cycles=1, rest_s=0.0, discharge_cutoff_voltage_mv=2750)
        device = ct.SimDevice(params, phase_seconds=0.5, clock=clock)

        result = ct.run_cycle_test(
            device, params, log=quiet, clock=clock, sleep=clock.sleep
        )

        self.assertEqual(result.cycles[0].flags, "")


if __name__ == "__main__":
    unittest.main()
