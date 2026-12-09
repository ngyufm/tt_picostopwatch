<!---

This file is used to generate your project datasheet. Please fill in the information below and delete any unused
sections.

You can also include images in this folder and reference them in the markdown. Each image must be less than
512 kb in size, and the combined size of all images must be less than 1 MB.
-->

## How it works

This is a **Vernier ring-oscillator time-to-digital converter (TDC)**: a stopwatch that measures the time between a
rising edge on START and a rising edge on STOP with a resolution of tens to hundreds of picoseconds. That is far
finer than the 20 ns period of the 50 MHz system clock. It is *precise, not accurate*: the step size is tiny and
repeatable, but the absolute scale depends on calibration (see below).

### The Vernier principle

There are two gated ring oscillators, a **slow** one (period Ts) and a **fast** one (period Tf), with
Ts − Tf = D ≈ 1–8 % of a period.

1. START enables the slow ring and STOP enables the fast ring. The fast ring's edges start Δ = t_STOP − t_START
   behind the slow ring's.
2. On every lap the fast edge gains D on the slow edge.
3. A **phase detector** (a flop clocked by the fast ring that samples the slow ring) sees the slow signal change
   from 1 to 0 at the lap where the fast edge overtakes a slow edge. Half a fast period later both rings stop.
4. Ripple counters on each ring hold N_fast and N_slow, the number of laps each ring ran:

```
    t_STOP - t_START  =  N_slow * Ts  -  N_fast * Tf  -  offset        (quantised to D)
```

The slow-ring lap count makes the range much longer than one ring period: intervals from slightly negative up to
about 45 ms can be measured, always with resolution D.

### The ring oscillators (intentional combinational loops)

Each ring is built from **explicitly instantiated GF180 standard cells** (`gf180mcu_fd_sc_mcu7t5v0`):

```
 en ─┐
     NAND2 ─ n0 ─ INV ─ INV ─ INV ─ INV ─ INV ─ INV ─ INV ─ n7 ─┬─ branch0 ─┐
  ┌──┘   │                                                       ├─ branch1 ─┤ MUX4 ─┐
  │      └─ INV_2 ─▶ tap (counter + phase detector)              ├─ branch2 ─┤ (TRIM)│
  │                                                              └─ branch3 ─┘       │
  └──────────────────────────────────────────────────────────────────────────────────┘
```

* NAND (1 inversion) + 7 inverters + 1 inverting branch gate = 9 inversions. That's odd, so the loop oscillates
  when `en`=1 and parks in a known state when `en`=0.
* **These are deliberate combinational loops**, the only ones in the design:
  `u_ring_slow` and `u_ring_fast` (module `tdc_ring`, file `src/tdc_ring.v`).
  * Every ring cell has `(* keep *)`, so Yosys cannot simplify the ring away.
  * Every ring instance and net name contains `ringosc`, and `src/config.json` sets `RSZ_DONT_TOUCH_RX = "ringosc"`.
    That stops the OpenROAD resizer from inserting buffers or resizing cells inside the rings.
  * Static timing analysis has no clock for these loops and breaks them; that is expected.
* The **trim** pins pick one of four branch gates through a mux4. Both rings get the same trim value and the same
  mux4 cell, so the mux delay cancels. In the fast ring all four branches are `inv_1`. In the slow ring they are
  progressively slower gates, with their unused inputs tied off:

| TRIM | slow-ring branch | D (3.3 V typ., estimated) | ≈ % of period | max laps |
|------|------------------|---------------------------|---------------|----------|
| 0    | `nand2_1`        | ~52 ps                    | 0.9 %         | ~105     |
| 1    | `nor2_1`         | ~147 ps                   | 2.6 %         | ~38      |
| 2    | `nor3_1`         | ~308 ps                   | 5.5 %         | ~19      |
| 3    | `nor4_1`         | ~447 ps                   | 8 %           | ~13      |

  Ring period ≈ 5.4–5.9 ns (≈ 170–185 MHz). Layout parasitics and random mismatch between two "identical" rings
  can be a few percent, so TRIM 2/3 are a safety margin in case the finer taps end up with the "fast" ring not
  actually being faster. **Always calibrate; the table is only a pre-silicon estimate.**

### Calibration mode

With CAL (uio[1]) high, releasing ARM enables **both rings for exactly 2^16 clk cycles** (1.31072 ms at 50 MHz).
The same ripple counters then count ring cycles, which gives:

```
    Ts = 2^16 / f_clk / N_slow_cal        Tf = 2^16 / f_clk / N_fast_cal        D = Ts - Tf
```

A ±1 count error is ~4 ppm, so D is known to a few femtoseconds. Calibrate at the same TRIM, supply and temperature
as the measurement.

### Clock domains and CDC

* **Ring domain:** the START/STOP edge-capture flops (clocked by the pins themselves; synchronising them would destroy
  the timing), the phase detector and the 24-bit **ripple counters** (clocked by the rings). Only a ripple counter
  can keep up with a ~180 MHz ring cheaply: each flop sees half the frequency of the one before it.
* **clk domain:** ARM, CAL and DONE each pass through a **2-flop synchroniser**. The ring domain's asynchronous
  reset comes from a clk-domain flop, so it is glitch-free. CAL is latched only while ARM is high, so it is static
  during a measurement.
* Counters are read only after DONE: the rings have stopped and the ripple has had ≥ 40 ns to settle.

## Pinout and readout

| Pin       | Function |
|-----------|----------|
| ui[0]     | START: rising edge starts the slow ring |
| ui[1]     | STOP: rising edge starts the fast ring |
| ui[2]     | ARM: 1 = clear everything and hold; 1→0 = armed, ready for START/STOP |
| ui[4:3]   | TRIM: slow-ring tap (change only while ARM=1) |
| ui[7:5]   | SEL: which result byte appears on uo_out |
| uo[7:0]   | Selected result byte |
| uio[0]    | DONE (output): measurement or calibration finished |
| uio[1]    | CAL (input): 1 = calibration mode (change only while ARM=1) |

| SEL | TDC mode                 | CAL mode            |
|-----|--------------------------|---------------------|
| 0   | fast laps [7:0] (laps L) | fast cycles [7:0]   |
| 1   | fast laps [15:8] (laps H)| fast cycles [15:8]  |
| 2   | fast laps [23:16]        | fast cycles [23:16] |
| 3   | slow laps [7:0]          | slow cycles [7:0]   |
| 4   | slow laps [15:8]         | slow cycles [15:8]  |
| 5   | slow laps [23:16]        | slow cycles [23:16] |
| 6   | status                   | status              |
| 7   | id = `0xA0 \| cal_running<<2 \| TRIM` | same |

Status byte: bit0 DONE, bit1 HIT (valid catch-up), bit2 OVF_FAST (no catch-up within 4096 laps: the rings may be
swapped by mismatch, so try a larger TRIM), bit3 OVF_SLOW (interval > 2^23 slow laps), bit4 START seen,
bit5 STOP seen, bit6 CAL mode, bit7 armed.

The two counters are shared between the modes, so the laps and the calibration counts come from separate runs.

## How to test

1. Reset. Set ARM=1, START=STOP=0, choose TRIM (start with 1).
2. **Calibrate:** set CAL=1, then ARM=0. Wait for DONE (~1.3 ms) and read bytes 0–5 (fast and slow cycle counts).
   Set ARM=1, then CAL=0.
3. **Zero offset:** ARM=0, then drive START and STOP from the *same* edge. Wait for DONE and read bytes 0–5. This
   gives the fixed path difference between the two inputs.
4. **Measure:** ARM=1→0, apply START then STOP, wait for DONE, check status bit1 (HIT) = 1, read bytes 0–5.
5. Convert:

```
python sw/tdc_convert.py --cal "<8 CAL bytes>" --tdc "<8 TDC bytes>" --offset-ps <zero-run result>
```

The result is truncated: the true interval lies between the reported value and one LSB above it. Averaging many
measurements with a jittery START/STOP phase gives finer-than-LSB results.

If HIT never comes and OVF_FAST is set, the "fast" ring is not faster at that TRIM, so increase TRIM. Ring periods
drift with supply voltage and temperature (that's why it is precise, not accurate), so re-calibrate often.

## External hardware

A signal source with two edges to compare (e.g. two outputs of a microcontroller, a pulse generator, or one
signal split through cables of different lengths). The RP2040 on the Tiny Tapeout demo board can drive
ARM/CAL/SEL and read the result bytes.
