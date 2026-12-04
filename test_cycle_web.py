import json
import unittest
import urllib.request

import cycle_test as ct
import cycle_web as cw


def summary(capacity_mah):
    return ct.CycleSummary(
        cycle=1,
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


if __name__ == "__main__":
    unittest.main()
