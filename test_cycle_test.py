import unittest

import cycle_test as ct


def inbound(cmd, current_ma, voltage_mv, capacity_mah, device_type=0x09):
    payload = (
        bytes([cmd])
        + bytes(ct.encode_base240(current_ma // 10))
        + bytes(ct.encode_base240(voltage_mv))
        + bytes(ct.encode_base240(capacity_mah))
        + b"\x00\x00"
        + bytes(ct.encode_base240(302))
        + b"\x00\x00\x00\x00"
        + bytes([device_type])
    )
    assert len(payload) == 16, len(payload)
    return b"\xfa" + payload + bytes([ct.xor_checksum(payload)]) + b"\xf8"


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

    def test_extract_frames_handles_partial_and_concatenated(self):
        first = inbound(0x0A, 600, 3900, 10)
        second = inbound(0x14, 600, 3000, 1200)
        third = inbound(0x0C, 420, 4150, 300)
        buf = bytearray(b"\x00\x01" + first + second + third[:-3])

        frames = ct.extract_frames(buf)

        self.assertEqual(frames, [first, second])
        self.assertEqual(bytes(buf), third[:-3])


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
            log=lambda *_args: None,
            gate=lambda index, label: gates.append((index, label)),
        )

        self.assertEqual(gates, [(1, "cell2")])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(len(result.cycles) == 1 for result in results))


class SimulatedRunTest(unittest.TestCase):
    def test_simulated_run_produces_cycles_and_samples(self):
        params = ct.CycleParams(cycles=2, rest_s=0.0)
        device = ct.SimDevice(params, phase_seconds=0.03)

        result = ct.run_cycle_test(device, params, log=lambda *_args: None)

        self.assertEqual(len(result.cycles), 2)
        self.assertTrue(result.samples)
        self.assertTrue(all(s.voltage_v > 0 for s in result.samples))
        self.assertTrue(all(c.charge_capacity_mah > 0 for c in result.cycles))
        self.assertTrue(all(c.discharge_capacity_mah > 0 for c in result.cycles))


if __name__ == "__main__":
    unittest.main()
