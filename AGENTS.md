# AGENT memory — EBC-A20 capacity testing

Last updated: 2026-12-04. Read this first when picking up the work.

## Mission

Measure the real capacity of four 18650 Li-ion cells (advertised 3.7 V / 1200 mAh) that a customer suspects are below spec, then produce a customer report. See `REPORT_NOTES.md` for the report structure, battery provenance notes and observations so far.

## Repo

Git repo. History: upstream import of ebc-battery-tester (`7b65bf4`), cycle test script (`3e1dabb`), batch mode and web UI (`b555b34`), then the fixes from the first hardware run on 2026-12-04 (see `git log`).

## Status

- Tooling is ready and tested: unit/integration tests, `--simulate`, and short hardware runs on cell1 with the EBC-A20: 2 cycles with 2-min discharges, an interrupted run, Connect/Start timing experiments, a 2-cell batch driven through a terminal (swap prompt, stray Enter, same cell as "cell2"), a run stopped by SIGTERM + SIGHUP (tester left idle), and the battery wait's Connect retry against a silent tester.
- **The real 4-cell batch has not run yet.** A first attempt started 2026-12-04 10:48 on the Mac and was stopped at 11:25, during cell1's first charge, to fix the tooling and move the test to another computer. Its data was discarded; observations are in `REPORT_NOTES.md`.
- cell1 has been partly charged and discharged by the hardware checks (a few tens of mAh). That does not matter: cycles 1–2 are conditioning and are left out of the statistics.
- Windows is supported in the code but has not been run on a Windows computer, with or without the tester. `.github/workflows/python_tests.yml` runs the tests and a simulated batch on Windows, Linux and macOS on every push that touches the Python files.
- Next step: run the batch on the other computer (see "Next steps").

### Fixes made after the first hardware run (all covered by tests)

- **Charge cutoff:** the EBC-A20 cannot end a charge below 0.10 A. A 60 mA request was echoed and applied as 100 mA. The default is now 0.1 A. The script reads the setpoints the device echoes and logs `Device setpoints: …` once per phase, plus `WARNING: device applied … (requested …)` on any mismatch.
- **Conditioning:** `--conditioning-cycles N` leaves cycles 1..N out of `stats.txt`, `cells.csv` and the web UI.
- **No data loss:** every report is streamed to `samples.csv` and flushed. `cycles.csv`, `stats.txt` and the plots are rewritten after every cycle. `run.log` records the command line, settings, device setpoints, warnings, phase results and errors.
- **Clean abort:** on Ctrl-C, SIGTERM (shutdown, `kill`), SIGHUP (terminal closed, tmux killed), on Windows Ctrl-Break or a closed console window, a serial error or a USB unplug the script sends Stop + Disconnect, writes partial results, marks the cell `aborted: <reason>` and writes `cells.csv`. Exit code 130 (Ctrl-C), 143 (SIGTERM), 129 (SIGHUP), 149 (Windows: Ctrl-Break or closed window) or 1. After the first SIGTERM or SIGHUP both are ignored: a shutdown sends SIGTERM and, as tmux exits, SIGHUP right after, and the second must not cut the cleanup short. When both arrive at once, SIGHUP is handled first (exit 129) and Python prints a harmless `Signal 15 ignored due to race condition` on stderr. Checked on the tester.
- **Timeouts and failed cells:** `--charge-timeout` (default 6 h) and `--discharge-timeout` (default twice the time the rated capacity needs, else 12 h); `--phase-timeout` sets both. A cell is marked `failed: <reason>` when a phase times out, the tester sends no report for 120 s, no battery is detected (single-cell runs only), or the device ignores Start three times (Stop and Connect are sent between attempts). The batch then continues at the next swap prompt.
- **Swap safety:** the swap prompt ignores anything typed before it. An Enter pressed during a run (for example to check the tmux pane) used to answer the next prompt at once, so the next label was tested on the same cell. After a swap the batch waits for the new cell, with a reminder every minute, instead of failing it after 15 s. A batch refuses to start without an interactive terminal.
- **Reconnect:** Connect is sent before every battery wait and Start retry, and a battery wait resends it every 5 s while the tester sends nothing. Connect is harmless when connected and brings back a tester that was reset (power blip) or lost the link, which streams nothing until Connect. A wait that hears nothing says `No reports from the tester` (check its power supply and USB cable) instead of `No battery detected`.
- **Early-end check:** the tester also ends a phase when a contact opens (current below the charge cutoff, or voltage below the discharge cutoff). A phase whose last active reports were far from its cutoff (charge current above 1.5× the applied cutoff, discharge voltage more than 0.15 V above the cutoff, unless a discharge time limit ended it) is logged as `WARNING: cycle N <phase> may have ended early …` and flagged in `cycles.csv` (`flags`), `stats.txt` (a `WARNING:` line) and `cells.csv` (`flagged_cycles`), and marked ⚠ in the web UI. Flagged cycles still count in the mean; decide per case and say so in the report.
- **Windows:** Ctrl-Break arrives as SIGBREAK and stops the run like SIGTERM (`terminated by SIGBREAK`). Closing the console window (or a logoff) calls a console handler on another thread. It hands the stop to the main thread and waits up to 4.5 s while the script sends Stop + Disconnect and writes the results (`console window closed`); Windows ends the process 5 s after the window closes. The script blocks idle sleep itself (`Windows will not sleep while the test runs.` in `run.log`). The web page is read as UTF-8; Windows' default cp1252 garbled two characters. On Windows the batch's no-terminal refusal names Windows Terminal, PowerShell or cmd, because Python does not see Git Bash's window as a terminal.
- **Results are never overwritten by accident:** a run refuses an `--out` directory that already holds `samples.csv` for one of its cells unless `--overwrite` is given.
- **Statistics wording:** "capacity change" (first to last reported cycle, negative = loss) replaces "fade". Std and change are left blank when only one cycle is reported. `cells.csv` is rewritten after each cell, not only at the end.
- **Stale reports:** input buffered during a cell swap is dropped before battery detection. A "finished" report left over from the previous run no longer ends a new phase. Capacity is counted from the phase's lowest reading, because the counter resets at Start.
- **Phase end:** the device sends the "finished" report only once. A phase now also ends after two consecutive idle reports that follow active ones, and a "finished" report that arrives before any active one (the phase ended at once) is accepted when idle reports follow.
- **Framing:** frames are cut at the fixed 19-byte length. Before, a frame whose checksum byte was 0xF8 was truncated and dropped (about 1 in 256).
- **Rest data:** rest periods are recorded in `samples.csv` as phase `rest`.
- **`FRAMES.md`:** parity is 8O1 (not 8E1), the checksum example ends `4e f8`, reports come about every 2 s, setpoint echo scaling is ×10, and the finished report is sent once.

## Hardware and protocol facts (verified on this unit, firmware 3.0.8)

- Tester: ZKETECH EBC-A20 via the CH340 USB serial cable, VID `0x1a86`, PID `0x7523`. `cycle_test.py` auto-detects it; `--list-ports` lists ports.
- Ports:
  - macOS: `/dev/cu.usbserial-*`, built-in `AppleUSBCHCOM` driver. It was `/dev/cu.usbserial-1130` on the Mac. Use `cu.*`, not `tty.*`.
  - Linux: `/dev/ttyUSB0`. The user needs to be in the `dialout` group (`uucp` on Arch).
  - Windows: `COMx`, with the CH340 driver.
- Serial settings: 9600 baud, 8 data bits, **odd** parity, 1 stop bit (8O1).
- Frames:
  - Outbound: 10 bytes `[0xFA, cmd, p1..p6, xor, 0xF8]`.
  - Inbound: 19 bytes `[0xFA, 16-byte payload, xor, 0xF8]`.
  - Values are base-240 encoded with an XOR checksum. Details are in `FRAMES.md` and `src/device.rs`.
- Reports arrive about every 2 s. For about 15 s after Connect, firmware reports (cmd `0x64`–`0x70`) are interleaved.
- Reports echo the active setpoints:
  - set current ×10 mA;
  - set voltage ×10 mV (charge voltage or discharge cutoff);
  - charge cutoff current ×10 mA;
  - CC discharge time limit in minutes.
  The upstream Rust GUI decodes voltage and cutoff without the ×10. This is a display bug in the GUI and is not fixed there.
- The minimum charge cutoff is **0.10 A**.
- Finished states:
  - `0x14` CC discharge done;
  - `0x15` CP discharge done;
  - `0x16` charge done.
  Each is sent **once**, followed at once by an idle report of the same mode (`0x00`/`0x01`/`0x02`). Idle reports keep the run's capacity.
- A charge started on an already-full cell still reports active for about 4 s before it finishes.
- Start works directly after a finished run; no Stop is needed. The capacity counter restarts at 0 on each Start.
- Repeated Connect while idle is harmless (reports continue). A Start sent back-to-back with Connect is ignored; 0.3 s, 1 s and 2 s later it works. The script waits 1 s after Connect.
- After Disconnect the tester sends nothing; the next Connect brings the reports back within 0.1 s. Once, right after an aborted run, it answered no Connect for between 30 s and 1.5 min, then recovered on its own; the cause is unknown and it did not happen again in the same sequence. The battery wait's Connect retry covers this.
- The device occasionally sends a bad checksum (firmware bug). Such frames are still accepted.
- Firmware report constants on this unit are 2981 and 2094; `FRAMES.md` lists 2988/2087 from the upstream author's unit.
- Resolution is 10 mA / 10 mV (hobby grade).

## Batteries under test

- Four 18650 Li-ion cells, 1200 mAh advertised, 3.7 V nominal.
- The customer suspects the real capacity is below the advertised value.
- **Important:** the producer soldered cables directly to the cell contacts instead of using a proper battery housing/holder. Soldering can irreversibly damage cells through heat and mechanical stress. Record this in the report as a pre-existing condition and a plausible contributing factor, not a proven cause.
- Inspect for swelling, leakage or damage before and during testing. Stop a cell that overheats.

## Test protocol chosen

Rated capacity is normally measured at 0.2C to 2.75 V. Match that for a fair comparison:

- Charge 0.6 A (0.5C) CC/CV to 4.2 V, cutoff 0.10 A. The plan was 60 mA (C/20), but 0.10 A is the device minimum. This biases capacity about 0.5 % low; see `REPORT_NOTES.md`.
- Rest 1 h after charge and after discharge.
- Discharge 0.24 A (0.2C) to 2.75 V.
- 5 cycles per cell. `--conditioning-cycles 2` leaves out cycles 1–2, so the reported value is mean ± std of cycles 3–5.
- 20–25 °C; record the actual temperature.
- Label the cells `cell1`..`cell4`.

Command (macOS):

```bash
caffeinate -dimsu .venv/bin/python cycle_test.py --cells 4 --cycles 5 \
  --conditioning-cycles 2 \
  --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.1 \
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
  --rest 3600 --rated-mah 1200 --out results --web --web-host 0.0.0.0
```

Command (Windows PowerShell; in cmd end the lines with `^` instead of a backtick):

```powershell
.venv\Scripts\python cycle_test.py --cells 4 --cycles 5 `
  --conditioning-cycles 2 `
  --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.1 `
  --discharge-current 0.24 --discharge-cutoff-voltage 2.75 `
  --rest 3600 --rated-mah 1200 --out results --web --web-host 0.0.0.0
```

- Keep the computer awake for the whole batch:
  - macOS: `caffeinate -dimsu`.
  - Linux: replace it with `systemd-inhibit --what=idle:sleep`, or disable suspend.
  - Windows: the script blocks idle sleep itself. Keep a laptop on mains power with the lid open (or set the lid action to "Do nothing"), and pause Windows Update for the length of the batch (Settings → Windows Update → Pause updates): an update restart ends the run without a clean stop.
- Run the batch inside `tmux` (`tmux new -s ebc`; detach with Ctrl-b d; reattach with `tmux attach -t ebc`). The batch then survives a closed terminal or SSH session. The swap prompt needs an interactive terminal.
  - Windows has no tmux. Run the batch in Windows Terminal, PowerShell or cmd (not Git Bash) and leave the window open: closing it stops the tester cleanly but ends the batch.
- `--web` serves the live web UI at `http://127.0.0.1:8765/`. It shows a live V/I chart, the current cell's cycles and a completed-cells table. The page only displays data; it cannot control the tester.
  - `--web-host 0.0.0.0` (in the commands above) shares it on every network the computer is on, Tailscale included. On another device in the tailnet open `http://<tailscale-ip>:8765/`; `tailscale ip -4` on the test computer prints the address. Devices on the same LAN or Wi-Fi can open it too. `--web-host <tailscale-ip>` shares it on the tailnet only, but the run then refuses to start while Tailscale is down. Without `--web-host` it listens on this computer only.
  - Windows asks on the first shared run whether Python may accept incoming connections: click Allow access with Private networks ticked (Tailscale marks its network private; this needs admin rights). macOS asks the same if its firewall is on.
  - Add `--no-open` on a headless machine.
  - Without `--web-host`, from another machine over SSH: `ssh -L 8765:127.0.0.1:8765 <host>`, then open `http://127.0.0.1:8765/`.
  - The web UI only lives while the process runs; results persist in `results/`.
- Between cells the CLI prints `Cell cell1 done. Swap to cell2, then press Enter.` and waits. Swap the physical cell, inspect it, then press Enter. A failed cell shows `Cell cell1 failed: <reason>. …` instead.
- Expected duration: each cycle takes about 8–9 h (about 2 h charge, 1 h rest, about 5 h discharge, 1 h rest), so about 42 h per cell and about 7–8 days for all 4 cells, plus the time a swap waits for a person.

## Tooling

- `cycle_test.py`: the CLI. Contains the protocol codec, cycle runner, batch mode, live status line, and CSV/stats/plot output.
- `cycle_web.py` + `web/index.html`: stdlib live web UI (`/api/state` JSON, no external deps).
- `test_cycle_test.py`, `test_cycle_web.py`: unit and integration tests (`.venv/bin/python -m unittest`).
- `pyproject.toml` + `uv.lock`: the dependencies (pyserial, matplotlib) for uv, locked for macOS, Linux and Windows. `.python-version` pins Python 3.14, which every hardware run used; the tests also pass on 3.11, the minimum. `requirements.txt` lists the same packages, unpinned, for pip. The venv is `.venv/` (gitignored).
- `.opencode/skills/ebc-cycle-test/SKILL.md`: agent usage skill (flags, outputs, failure handling, troubleshooting).
- `.github/workflows/python_tests.yml`: GitHub Actions. On pushes that touch the Python files it runs the tests and a simulated 2-cell batch on Windows, Linux and macOS with Python 3.14, and on Linux with 3.11.
- Upstream Rust app: build with `cargo build --release`; the binary is `target/release/ebc_battery_tester`. It is not needed for the test. Quit it if it is running, because it holds the port.

Set up on a new computer:

```bash
git clone <remote> benni && cd benni
uv sync
.venv/bin/python -m unittest
.venv/bin/python cycle_test.py --list-ports
```

- `uv sync` builds `.venv` from `uv.lock` with Python 3.14, downloading Python if the computer lacks it. Install uv first: https://docs.astral.sh/uv/getting-started/installation/.
- `uv run cycle_test.py …` also works; it checks the environment first. The commands here call `.venv/bin/python` directly, as in every tested run.
- Without uv: `python3 -m venv .venv && .venv/bin/pip install -r requirements.txt` (newest package versions, not the locked ones).
- On Windows use `.venv\Scripts\python` in place of `.venv/bin/python`.

Simulate without hardware:

```bash
.venv/bin/python cycle_test.py --simulate --cycles 2 --sim-phase-seconds 2 --out /tmp/ebc-sim
```

## Outputs

- `results/run.log`: timestamped command line, settings, device setpoints, warnings, phase results (with end voltage and current) and errors.
- `results/<cell>/samples.csv`: every report (about every 2 s), streamed as it arrives. Phases are `charge`, `discharge` and `rest`; there is a `state` column.
- `results/<cell>/cycles.csv` (with a `flags` column), `stats.txt` (starts with `Status:`), `curves.png`, `capacity_vs_cycle.png`: rewritten after every cycle.
- `results/cells.csv`: per cell, the status, cycles completed, reported cycles, mean and std discharge mAh, % of rated, charge mAh, efficiencies, capacity change and flagged cycles. Rewritten after each cell.
- A single-cell run (no `--cells`/`--labels`) writes the per-cell files directly into `--out`.

## Failures and re-runs

- A failed or aborted cell keeps its partial data; its `stats.txt` and `cells.csv` row say why.
- The exit code is 0 only if every cell completed.
- To re-run some cells, use `--labels cell3,cell4` with a **new** `--out` directory. The script refuses a directory that already holds results for one of its cells; `--overwrite` replaces them.

## Gotchas / decisions

- A standalone pyserial CLI was chosen over a headless Rust mode: faster, the protocol was already documented, and no app refactor was needed.
- Only one process can own the serial port. Quit the GUI app and any other run before starting.
- The GUI app enumerates devices at startup (there is a refresh button) and showed duplicate `cu.*`/`tty.*` entries on macOS.
- `--yes` skips the start confirmation, not the physical cell-swap gate.
- A charge cutoff request below 0.1 A has no effect on this device; the script warns.
- The EBC-A20 is hobby grade (10 mA / 10 mV). State this and the test conditions in the customer report. Re-test with a calibrated instrument if the shortfall is borderline.

## Next steps (on the new computer)

1. Clone, run `uv sync`, run the tests (all must pass; on Windows the tests that need POSIX signals or a pty are skipped) and `--list-ports`.
2. Make sure nothing else uses the port.
3. On Windows only, check the abort path once with the tester, since it has not run on Windows before: start `.venv\Scripts\python cycle_test.py --cycles 1 --discharge-time 1 --rest 10 --out check`, close the window during the charge, then confirm that `check\run.log` ends with `Aborted (console window closed); device stopped.` and the tester shows idle. Delete `check`.
4. Inspect the four cells and note any damage, especially around the soldered contacts. Record the room temperature.
5. Start the batch in `tmux` (on Windows: in a Windows Terminal, PowerShell or cmd window) with the command above (add `--no-open` if headless). Check that `results/run.log` shows `Device setpoints: charge 0.600 A to 4.200 V, cutoff 0.100 A` and no `WARNING:`. Open `http://<tailscale-ip>:8765/` on another tailnet device to check the sharing (on Windows, allow Python through the firewall first).
6. Swap cells at each prompt, about every 42 h, and inspect each cell while swapping.
7. After the run, read `results/cells.csv`, each `results/<cell>/stats.txt`, the plots and any `WARNING:` lines in `run.log`. Check `flagged_cycles`: a flagged cycle may have been cut short by a contact problem; inspect its curve, then exclude it or re-test the cell, and say which in the report.
8. Fill in the results table in `REPORT_NOTES.md`. Write the customer report using its outline, including:
   - the soldered-contact provenance note;
   - the 0.10 A charge cutoff;
   - the measurement caveats.
9. Ask the customer for the datasheet / rated test conditions and the cell history, if not already known.
