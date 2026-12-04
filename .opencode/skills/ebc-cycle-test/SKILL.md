---
name: ebc-cycle-test
description: Use when running repeated charge/discharge cycle tests on a ZKETECH EBC-A20 battery tester over USB, or when asked to cycle, capacity-test, or measure one or more 18650/Li-ion batteries with cycle_test.py and log, plot, or report the results.
---

# EBC-A20 Cycle Test

`cycle_test.py` drives repeated CV-charge / CC-discharge cycles over the CH340 serial link (9600 baud, 8O1). It streams every report to CSV, writes per-cycle CSV, statistics and plots after every cycle, logs the run to `run.log`, and can serve a live web view.

## Before running

- Quit the GUI app (`ebc_battery_tester`) and anything else using the port. Only one process can own it.
- Install dependencies: `uv sync` (builds `.venv` from `uv.lock`). Without uv: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`.
- Connect a battery to the tester.

## Workflow

1. Find the port (auto-detected if omitted). macOS `/dev/cu.usbserial-*`, Linux `/dev/ttyUSB*` (user in `dialout`), Windows `COMx`:
   ```bash
   .venv/bin/python cycle_test.py --list-ports
   ```
2. Smoke-test without hardware:
   ```bash
   .venv/bin/python cycle_test.py --simulate --cycles 2 --sim-phase-seconds 2 --out /tmp/ebc-sim
   ```
3. Confirm the protocol with the user: chemistry, charge voltage, charge current, cutoff current, discharge current, discharge cutoff voltage, cycles, conditioning cycles, rest, and whether the cell is compared to a rated capacity.
4. Run the test. Defaults are 0.6 A charge to 4.2 V / 0.1 A cutoff, 0.6 A discharge to 3.0 V, 30 s rest, 10 cycles:
   ```bash
   .venv/bin/python cycle_test.py --yes
   ```
5. Read `run.log` for warnings, then report `stats.txt`: mean ± std discharge capacity of the reported cycles, percent of rated if `--rated-mah` was given, efficiencies and capacity change (first to last reported cycle; negative = loss). Check flagged cycles first (see below).

## Device facts that change results

- The EBC-A20 applies a charge cutoff of **at least 0.1 A**. A lower request is raised to 0.1 A; the script logs `WARNING: device applied charge cutoff current 0.100 A (requested ...)`. State the cutoff actually used in any report.
- Each phase logs `Device setpoints: ...` from the settings the device echoes. A `WARNING: device applied ...` line means the device is not running what was requested.
- The tester also ends a phase when a contact opens. A phase that ended far from its cutoff logs `WARNING: cycle N <phase> may have ended early ...` and is flagged in `cycles.csv` (`flags`), `stats.txt` and `cells.csv` (`flagged_cycles`), and marked ⚠ in the web UI. Flagged cycles still count in the mean: inspect the curve, then exclude the cycle or re-test the cell, and state which.

## Rated-capacity comparison (e.g. customer dispute)

Match the advertised test conditions; a typical 18650 rating is a 0.2C discharge to 2.75 V. Five cycles are enough: `--conditioning-cycles 2` leaves cycles 1–2 out of every statistic (stats.txt, cells.csv, web UI), so the mean covers cycles 3–5.

```bash
.venv/bin/python cycle_test.py --cycles 5 --conditioning-cycles 2 \
  --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.1 \
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
  --rest 3600 --rated-mah 1200 --out results/cellA --yes
```

## Batch of cells

`--cells N` or `--labels a,b,c,d` runs cells sequentially and writes `DIR/<label>/` per cell plus `DIR/cells.csv`. Between cells it prints `Cell cell1 done. Swap to cell2, then press Enter.` and blocks until Enter is pressed; keys typed before the prompt are ignored, so a stray Enter during the run cannot skip a swap. Verify the swap physically. After Enter it waits for the new cell (reminder every minute). A batch with more than one cell refuses to start without an interactive terminal; run it in `tmux` or `screen` so it survives a closed terminal (no prompts in `--simulate`).

```bash
.venv/bin/python cycle_test.py --cells 4 --cycles 5 --conditioning-cycles 2 \
  --charge-current 0.6 --charge-cutoff-current 0.1 \
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
  --rest 3600 --rated-mah 1200 --out results --web
```

## Failures and timeouts

- `--charge-timeout` (default 6 h) and `--discharge-timeout` (default twice the time a cell at `--rated-mah` needs, else 12 h) end a phase that never finishes. `--phase-timeout` sets both.
- A cell that times out, gets no report from the tester for 120 s, shows no battery (single-cell run), or whose phase the device does not start (Stop and Connect, then Start again; 3 attempts) is stopped and marked `failed: <reason>`; the batch continues at the next swap prompt.
- Ctrl-C, SIGTERM, SIGHUP (terminal closed, tmux killed), on Windows Ctrl-Break or closing the console window, or a serial error (USB unplugged) stops the device, marks the current cell `aborted: <reason>` and writes partial results and `cells.csv`. Re-run the remaining cells with `--labels` into a new `--out` directory.
- A run refuses an `--out` directory that already holds `samples.csv` for one of its cells; `--overwrite` replaces them.
- Exit code 0 only if every cell completed; 130 Ctrl-C, 143 SIGTERM, 129 SIGHUP, 149 Ctrl-Break or closed console window (Windows).

## Live web UI and status

- `--web` serves `http://127.0.0.1:8765/` (`--web-port` to change, `--no-open` to suppress the browser). It shows the current cell's live V/I chart (including rests) and cycle table, plus a cells table with the reported-cycle mean and percent of rated. It stops when the process exits. The page is read-only. It listens on this computer only unless `--web-host` is given: `--web-host 0.0.0.0` shares it on every network the computer is on (Tailscale, LAN), `--web-host <address>` on that address only, and the run exits with code 2 if the address cannot be used. Without `--web-host`, from another machine: `ssh -L 8765:127.0.0.1:8765 <host>`.
- In a terminal the CLI shows a live line:
  `cycle 2/5 | discharge | 01:23:45 | 3.820 V | 0.240 A | 412 mAh`
- Keep the computer awake during long runs: macOS `caffeinate -dimsu <command>`, Linux `systemd-inhibit --what=idle:sleep <command>`.

Run `cycle_test.py --help` for every flag. `--simulate` never touches hardware.

## Output

- `DIR/run.log`: timestamped command line, settings, device setpoints, warnings, phase results (with end voltage and current) and errors.
- Per cell (`DIR/` for one cell, `DIR/<label>/` in a batch):
  - `samples.csv`: every report (~2 s), streamed as it arrives; phases `charge`, `discharge`, `rest`.
  - `cycles.csv` (with `flags`), `stats.txt`, `curves.png`, `capacity_vs_cycle.png`: rewritten after every cycle. `stats.txt` starts with `Status:`.
- `DIR/cells.csv` (batch, rewritten after each cell): status, cycles completed, reported cycles, mean and std discharge mAh, percent of rated, charge mAh, efficiencies, capacity change, flagged cycles. Std and change stay blank with one reported cycle.

## Safety rules

- Never start without a connected battery; the script refuses below `--min-start-voltage` (default 1.0 V).
- Do not exceed the cell's datasheet limits. For Li-ion default to 4.2 V charge and 3.0 V discharge cutoff.
- The script sends Stop + Disconnect on exit, on errors, on Ctrl-C, SIGTERM and SIGHUP (after the first of SIGTERM/SIGHUP, both are ignored so the cleanup finishes); do not kill it with SIGKILL while a mode is running.
- At 0.2C a 1200 mAh cell takes roughly 2 h charge + 5 h discharge per cycle; four cells × 5 cycles is ~8 days. Warn the user.
- Check `run.log`, `stats.txt`, `cells.csv`, and the plots before summarizing results.

## Troubleshooting

- `No EBC-A20 serial port found` → run `--list-ports`, then pass `--port`.
- `No battery detected` → verify the battery/cable is connected and the cell is above the start-voltage threshold.
- `No reports from the tester` → the tester sends nothing: check its power supply and the USB cable. The battery wait resends Connect every 5 s, so a tester that comes back is picked up without a restart.
- `Cell swap requires an interactive terminal` or `needs an interactive terminal` → run the batch from a real terminal (or tmux), not a pipe. On Windows use Windows Terminal, PowerShell or cmd; Python does not see Git Bash's window as a terminal.
- Windows: the script blocks idle sleep itself while it runs; pause Windows Update for a multi-day batch, because an update restart ends the run without a clean stop.
- `No charge reports 30 s after Start` → the device ignored a Start; the script retries. Repeated failures: check the cable and that no other program uses the port.
- Tests: `.venv/bin/python -m unittest -v`
