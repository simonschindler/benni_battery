# Customer report notes — EBC-A20 capacity testing

Working notes for the capacity report. Fill in the results after the tests run.

## Subject

Four 18650 Li-ion cells.

- Nominal voltage: 3.7 V
- Advertised capacity: 1200 mAh
- Quantity: 4

## Customer concern

The customer suspects the cells do not deliver the advertised capacity.

## Provenance and physical condition (IMPORTANT — include in report)

The producer **soldered cables directly to the cell contacts instead of using a proper battery housing/holder**.

- Soldering applies localized heat and mechanical stress to the cell terminals. This can irreversibly damage Li-ion cells (seal/insulator damage, increased internal resistance, electrolyte degradation, venting risk).
- The cells may therefore have been degraded **before** testing. Document this as a pre-existing condition/observation.
- Do not state that soldering is the proven cause of any measured shortfall; state that it is a plausible contributing factor and a handling/provenance concern.
- Also note any visible damage, deformation, discoloration, odor, or damaged insulation found during inspection, and stop testing any cell that shows swelling, leakage, or overheating.

## Test method (planned / used)

- Equipment: ZKETECH EBC-A20 battery tester over USB (CH340, 9600 8O1).
- Environment: 20–25 °C; record the actual temperature.
- Charge: 0.6 A (0.5C) CC/CV to 4.2 V, cutoff 0.10 A. The plan was 60 mA (C/20), but the EBC-A20 cannot end a charge below 0.10 A: it raised a 60 mA request to 0.10 A (seen in its echoed settings and in the charge ending at 0.100 A).
- Rest: 1 h after charge and after discharge.
- Discharge: 0.24 A (0.2C) to 2.75 V.
- Cycles: 5 per cell; discard cycles 1–2 as conditioning; report mean ± std of cycles 3–5 (`--conditioning-cycles 2` makes `stats.txt` and `cells.csv` report exactly that).
- Per-cell labels: cell1, cell2, cell3, cell4 (rename to serial numbers if known).
- Command used:
  ```bash
  caffeinate -dimsu .venv/bin/python cycle_test.py --cells 4 --cycles 5 \
    --conditioning-cycles 2 \
    --charge-current 0.6 --charge-voltage 4.2 --charge-cutoff-current 0.1 \
    --discharge-current 0.24 --discharge-cutoff-voltage 2.75 \
    --rest 3600 --rated-mah 1200 --out results --web
  ```
  (On Linux use `systemd-inhibit --what=idle:sleep` instead of `caffeinate -dimsu`; on Windows drop `caffeinate -dimsu` and use `.venv\Scripts\python`, see `AGENTS.md`. The exact command line is recorded at the top of `results/run.log`.)

### Measurement caveats

- The EBC-A20 is a hobby-grade instrument (10 mA / 10 mV resolution). State this in the report.
- Capacity depends strongly on discharge rate, cutoff voltage, temperature, and rest. Report the conditions alongside every number.
- If the shortfall is small or the claim is disputed, have a calibrated lab re-test the cells.
- Charge termination at 0.10 A (about C/12) instead of C/20 leaves each cell slightly less than full. Rough estimate from cell1's constant-voltage taper (time constant about 9.6 min): about 6 mAh, roughly 0.5 % of 1200 mAh, per cycle. Small, but it biases the measured capacity slightly low; state it.

## Results (fill after the run)

Per cell, from `results/<cell>/stats.txt` and `results/cells.csv`:

| Cell | Mean discharge (mAh) | Std (mAh) | % of 1200 mAh | Coulombic eff. (%) | Energy eff. (%) | Capacity change (%) |
| ---- | -------------------- | --------- | ------------- | ------------------ | --------------- | ----------------- |
| cell1 | | | | | | |
| cell2 | | | | | | |
| cell3 | | | | | | |
| cell4 | | | | | | |

Capacity change runs from cycle 3 to cycle 5; negative means the capacity dropped.

Before filling in the table, check `flagged_cycles` in `cells.csv` and the `WARNING:` lines in `run.log`. The tester also ends a phase when a contact opens, and with soldered leads that is plausible. A flagged cycle may have been cut short: inspect its curve, then exclude it or re-test the cell, and state which in the report.

Attach or reference `curves.png` and `capacity_vs_cycle.png` per cell. `samples.csv` also holds the rest periods, which show how far the voltage relaxes after charge and recovers after discharge.

## Observations so far

- cell1, 2026-12-04, first run (stopped during cycle 1 to fix the tooling; no results kept):
  - 3.98 V at the start of the test.
  - First charge: 167 mAh in 25 min (8.5 min at 0.6 A, then constant voltage at 4.2 V), ended at 0.100 A.
  - After that charge the open-circuit voltage fell from 4.20 V to 4.085 V within about 13 min, and to 4.076 V after about 28 min. Compare with the other cells' rest data before reading anything into it.
- cell1, 2026-12-04, short tool checks after the first run: a few partial cycles of 8–13 mAh between about 4.03 V and 4.20 V. Not capacity data. They do not affect the planned results, because cycles 1–2 are conditioning.
  - Apparent resistance from the voltage steps when the current switches: about 0.13 Ω at the start of a 0.6 A charge (4.075 → 4.154 V) and about 0.10 Ω at the end of a 0.24 A discharge (4.033 → 4.056 V). This includes the cables, the soldered joints and the tester's contacts, so it is not a cell internal-resistance measurement. Use it only to compare the cells with each other; a much higher value on one cell would be worth a note.

## Report outline

1. Summary of findings (measured capacity vs advertised).
2. Samples and provenance — include the soldered-contact observation and possible irreversible damage.
3. Test method and conditions.
4. Results table and plots (mean of cycles 3–5, with all cycles in appendix).
5. Observations — physical condition, anomalies, cell-to-cell variation.
6. Limitations — instrument accuracy, sample size, no datasheet conditions if unavailable.
7. Conclusion — whether the measured capacity supports the customer's concern.

## Open questions

- Is there a datasheet for the advertised 1200 mAh, and at what rate/cutoff was it rated?
- Cell age, storage history, and whether they were ever deep-discharged?
- Are the four cells from the same batch/lot?
