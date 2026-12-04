---
name: ebc-cycle-test
description: Use when running repeated charge/discharge cycle tests on a ZKETECH EBC-A20 battery tester over USB, or when asked to cycle, capacity-test, or measure one or more 18650/Li-ion batteries with cycle_test.py and log, plot, or report the results.
---

# EBC-A20 Cycle Test

`cycle_test.py` drives repeated CV-charge / CC-discharge cycles over the CH340 serial link and writes per-sample CSV, per-cycle CSV, statistics, plots, and an optional live web view.

## Before running

- Quit the GUI app (`ebc_battery_tester`). Only one process can own `/dev/cu.usbserial-*`.
- Install dependencies: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
- Connect a battery to the tester.

## Workflow

1. Find the port (auto-detected if omitted):
   ```bash
   .venv/bin/python cycle_test.py --list-ports
   ```
2. Smoke-test without hardware:
   ```bash
   .venv/bin/python cycle_test.py --simulate --cycles 2 --sim-phase-seconds 2 --out /tmp/ebc-sim
   ```
3. Confirm the protocol with the user: chemistry, charge voltage, charge current, cutoff current, discharge current, discharge cutoff voltage, cycles, rest, and whether the cell is being compared to a rated capacity.
4. Run the test. Defaults are 0.6 A charge to 4.2 V / 50 mA cutoff, 0.6 A discharge to 3.0 V, 30 s rest, 10 cycles:
   ```bash
   .venv/bin/python cycle_test.py --yes
   ```
5. Report `results/stats.txt`: first/last discharge capacity, coulombic efficiency, energy efficiency, capacity fade, and percent of rated if `--rated-mah` was given.

## Rated-capacity comparison (e.g. customer dispute)

Match the advertised test conditions; a typical 18650 rating is a 0.2C discharge to 2.75 V. Five cycles are enough: discard 1–2 as conditioning, report the mean of the last three.

```bash
.venv/bin/python cycle_test.py --cycles 5 \
  --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.06 \
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
  --rest 3600 --rated-mah 1200 --out results/cellA --yes
```

## Batch of cells

`--cells N` or `--labels a,b,c,d` runs cells sequentially and writes `results/<label>/` per cell plus `results/cells.csv`. Between cells it prints `Cell 1 done. Swap to cell 2, then press Enter` and blocks until Enter is pressed; verify the swap physically. A batch with more than one cell needs an interactive terminal (skipped in `--simulate`).

```bash
.venv/bin/python cycle_test.py --cells 4 --cycles 5 \
  --charge-current 0.6 --charge-cutoff-current 0.06 \
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
  --rest 3600 --rated-mah 1200 --out results --web
```

## Live web UI and status

- `--web` serves `http://127.0.0.1:8765/` (`--web-port` to change, `--no-open` to suppress the browser). It shows the current cell's live V/I chart and cycle table, plus a completed-cells table with mean discharge capacity and percent of rated. It stops when the process exits.
- In a terminal the CLI shows a live line:
  `cycle 2/5 | discharge | 01:23:45 | 3.820 V | 0.240 A | 412 mAh`
- Keep the Mac awake during long runs: prefix with `caffeinate -dimsu`.

Run `cycle_test.py --help` for every flag. `--simulate` never touches hardware.

## Output

Single cell (`--out DIR`): `samples.csv`, `cycles.csv`, `stats.txt`, `curves.png`, `capacity_vs_cycle.png`.
Batch: `DIR/<label>/…` plus `DIR/cells.csv`.

## Safety rules

- Never start without a connected battery; the script refuses below `--min-start-voltage` (default 1.0 V).
- Do not exceed the cell's datasheet limits. For Li-ion default to 4.2 V charge and 3.0 V discharge cutoff.
- The script sends Stop + Disconnect on exit and on Ctrl-C; do not kill it with SIGKILL while a mode is running.
- At 0.2C a 1200 mAh cell takes roughly 2 h charge + 5 h discharge per cycle; four cells × 5 cycles is ~7–8 days. Warn the user.
- Check `stats.txt`, `cells.csv`, and the plots before summarizing results.

## Troubleshooting

- `No EBC-A20 serial port found` → run `--list-ports`, then pass `--port /dev/cu.usbserial-XXXX`.
- `No battery detected` → verify the battery/cable is connected and the cell is above the start-voltage threshold.
- `Cell swap requires an interactive terminal` → run the batch from a real terminal, not a pipe.
- Tests: `.venv/bin/python -m unittest -v`
