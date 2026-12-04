import json
import os
import subprocess
import sys
import textwrap
import unittest
import urllib.request
from pathlib import Path

import cycle_test as ct
import cycle_web as cw

HERE = Path(__file__).resolve().parent


def summary(capacity_mah, cycle=1):
    return ct.CycleSummary(
        cycle=cycle,
        charge_duration_s=3600,
        charge_capacity_mah=capacity_mah + 20,
        charge_energy_wh=4.0,
        discharge_duration_s=3600,
        discharge_capacity_mah=capacity_mah,
        discharge_energy_wh=3.7,
    )


class SnapshotTest(unittest.TestCase):
    def test_snapshot_downsamples_and_includes_cells(self):
        state = cw.LiveState()
        params = ct.CycleParams(cycles=5)
        state.start_batch(["cell1", "cell2"], params, rated_mah=1200)
        state.start_cell(0, "cell1")
        state.set_phase(2, "discharge")
        for i in range(5000):
            state.add_sample(
                ct.Sample(
                    t=i * 0.1,
                    cycle=2,
                    phase="discharge",
                    state="active",
                    voltage_v=3.8,
                    current_a=0.24,
                    capacity_mah=i * 0.01,
                )
            )
        state.set_cycles([summary(1000)])
        state.complete_cell()

        snap = state.snapshot()

        self.assertEqual(snap["total_cycles"], 5)
        self.assertEqual(snap["current"]["label"], "cell1")
        self.assertEqual(snap["current"]["cycle"], 2)
        self.assertEqual(snap["current"]["phase"], "discharge")
        self.assertAlmostEqual(snap["current"]["voltage_v"], 3.8)
        self.assertLessEqual(len(snap["current"]["samples"]), cw.MAX_POINTS + 1)
        self.assertGreater(len(snap["current"]["samples"]), 100)
        self.assertAlmostEqual(snap["current"]["samples"][-1][0], 499.9)
        self.assertEqual(snap["cells"][0]["status"], "done")
        self.assertAlmostEqual(snap["cells"][0]["pct_of_rated"], 83.33, places=2)
        self.assertEqual(snap["cells"][1]["status"], "pending")


class ConditioningTest(unittest.TestCase):
    def state_with(self, discharge_caps):
        state = cw.LiveState()
        state.start_batch(
            ["cell1"], ct.CycleParams(cycles=5, conditioning_cycles=2), rated_mah=1200
        )
        state.start_cell(0, "cell1")
        state.set_cycles(
            [summary(cap, number) for number, cap in enumerate(discharge_caps, 1)]
        )
        return state.snapshot()

    def test_cells_table_averages_only_post_conditioning_cycles(self):
        snap = self.state_with([900, 950, 1080])

        self.assertEqual(snap["reported_cycles"], "3-5")
        self.assertAlmostEqual(snap["cells"][0]["mean_discharge_capacity_mah"], 1080.0)
        self.assertAlmostEqual(snap["cells"][0]["pct_of_rated"], 90.0)

    def test_cells_table_has_no_capacity_before_first_reported_cycle(self):
        snap = self.state_with([900, 950])

        self.assertNotIn("pct_of_rated", snap["cells"][0])
        self.assertEqual(snap["cells"][0]["cycles_completed"], 2)

    def test_cells_table_has_no_spread_or_change_from_a_single_reported_cycle(self):
        snap = self.state_with([900, 950, 1080])

        self.assertNotIn("capacity_change_pct", snap["cells"][0])
        self.assertNotIn("std_discharge_capacity_mah", snap["cells"][0])

    def test_cells_table_reports_change_across_reported_cycles(self):
        snap = self.state_with([900, 950, 1000, 1020])

        self.assertAlmostEqual(snap["cells"][0]["capacity_change_pct"], 2.0)


class FlagTest(unittest.TestCase):
    def test_cycle_flags_reach_the_web_state(self):
        state = cw.LiveState()
        state.start_batch(["cell1"], ct.CycleParams(cycles=5), rated_mah=1200)
        state.start_cell(0, "cell1")
        flagged = summary(900, 1)
        flagged.flags = "charge ended early: current was still 0.450 A"

        state.set_cycles([flagged])

        cycles = state.snapshot()["current"]["cycle_summaries"]
        self.assertEqual(cycles[0]["flags"], flagged.flags)


class HttpTest(unittest.TestCase):
    def test_serves_index_and_state(self):
        state = cw.LiveState()
        state.start_batch(["cell1"], ct.CycleParams(cycles=5), rated_mah=1200)
        state.start_cell(0, "cell1")
        server, thread = cw.start_server(state, port=0)
        port = server.server_address[1]
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as response:
                html = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertIn("EBC-A20", html)

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/state"
            ) as response:
                payload = json.loads(response.read())
            self.assertEqual(payload["current"]["label"], "cell1")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class EncodingTest(unittest.TestCase):
    def test_page_reaches_the_browser_intact_under_a_non_utf8_locale(self):
        # Windows reads text files with its ANSI code page (cp1252) unless
        # told otherwise, so the page's "..." and middle dot arrived garbled.
        # A Latin-1 locale without UTF-8 mode does the same on macOS/Linux.
        # The page must arrive byte for byte, also from a CRLF checkout.
        script = textwrap.dedent(
            """
            import locale, sys, urllib.request
            import cycle_web as cw
            if locale.getencoding().lower().replace("-", "") == "utf8":
                sys.stdout.write("utf-8 locale")
                sys.exit()
            server, thread = cw.start_server(cw.LiveState(), port=0)
            try:
                url = f"http://127.0.0.1:{server.server_address[1]}/"
                with urllib.request.urlopen(url) as response:
                    served = response.read()
            finally:
                server.shutdown()
                server.server_close()
            page = cw.index_path().read_bytes()
            if served == page:
                sys.stdout.write("intact")
            else:
                at = next(
                    (i for i, (a, b) in enumerate(zip(served, page)) if a != b),
                    min(len(served), len(page)),
                )
                sys.stdout.write(
                    f"differs at byte {at}: served {served[at:at + 12]!r}, "
                    f"file {page[at:at + 12]!r}"
                )
            """
        )
        env = dict(os.environ, LC_ALL="en_US.ISO8859-1", PYTHONUTF8="0")
        result = subprocess.run(
            [sys.executable, "-X", "utf8=0", "-c", script],
            cwd=HERE,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.stdout == "utf-8 locale":
            self.skipTest("no non-UTF-8 locale on this system")
        self.assertEqual(result.stdout, "intact", result.stderr)


if __name__ == "__main__":
    unittest.main()
