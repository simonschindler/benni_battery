---
name: ebc-cycle-test
description: Use when running repeated charge/discharge cycle tests on a ZKETECH EBC-A20 battery tester over USB, or when asked to cycle, capacity-test, or measure an 18650/Li-ion battery with cycle_test.py and log or plot the results.
---

# EBC-A20 Cycle Test

`cycle_test.py` drives repeated CV-charge / CC-discharge cycles over the CH340 serial link and writes per-sample CSV, per-cycle CSV, statistics, and plots.

## Before running

- Quit the GUI app (`ebc_battery_tester`). Only one process can own `/dev/cu.usbserial-*`.
- Install dependencies: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt`
- Connect the battery to the tester.

## Workflow

1. Find the port (auto-detected if omitted):
   ```bash
   .venv/bin/python cycle_test.py --list-ports
   ```
2. Smoke-test the environment without hardware:
   ```bash
   .venv/bin/python cycle_test.py --simulate --cycles 2 --sim-phase-seconds 2 --out /tmp/ebc-sim
   ```
3. Confirm the protocol with the user before touching a real cell: chemistry, charge voltage, charge current, cutoff current, discharge current, discharge cutoff voltage, cycles, rest.
4. Run the real test (defaults: 0.6 A charge to 4.2 V / 50 mA cutoff, 0.6 A discharge to 3.0 V, 30 s rest, 10 cycles):
   ```bash
   .venv/bin/python cycle_test.py --yes
   ```
5. Report `results/stats.txt`. Mention first/last discharge capacity, coulombic efficiency, energy efficiency, and capacity fade.

## Common overrides

```bash
.venv/bin/python cycle_test.py \
  --cycles 10 \
  --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.05 \
  --discharge-current 0.6 --discharge-cutoff-voltage 3.0 \
  --rest 30 --out results
```

Run `cycle_test.py --help` for every flag. `--yes` skips the confirmation prompt (use it only after the parameters are agreed). `--simulate` never touches hardware.

## Output (`--out`, default `results/`)

- `samples.csv` — timestamp, cycle, phase, state, voltage, current, capacity
- `cycles.csv` — per-cycle capacity, energy, duration, efficiencies
- `stats.txt` — means, standard deviations, capacity fade
- `curves.png` — voltage and current vs elapsed time
- `capacity_vs_cycle.png` — capacity and coulombic efficiency per cycle

## Safety rules

- Never start without a connected battery; the script refuses below `--min-start-voltage` (default 1.0 V).
- Do not exceed the cell's datasheet limits. For Li-ion default to 4.2 V charge and 3.0 V discharge cutoff.
- The script sends Stop + Disconnect on exit and on Ctrl-C; do not kill it with SIGKILL while a mode is running.
- At 0.6 A a 1200 mAh cell takes roughly 2 h per charge and 2 h per discharge, so 10 cycles is ~40+ h. Warn the user.
- Check `stats.txt` and the plots before summarizing results.

## Troubleshooting

- `No EBC-A20 serial port found` → run `--list-ports`, then pass `--port /dev/cu.usbserial-XXXX`.
- `No battery detected` → verify the battery/cable is connected and the cell is above the start-voltage threshold.
- Tests: `.venv/bin/python -m unittest -v`
