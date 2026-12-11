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
| ui[7:5]   | SEL: which result byte appears on uo_out (registered: valid 2 clk cycles after SEL changes) |
| uo[7:0]   | Selected result byte |
| uio[0]    | DONE (output): measurement or calibration finished |
| uio[1]    | CAL (input): 1 = calibration mode (change only while ARM=1) |
| uio[2]    | SPI CS_n (input). **Tie high if SPI is not used** |
| uio[3]    | SPI SCK (input), mode 0, at most clk/12 (~4 MHz) |
| uio[4]    | SPI MOSI (input) |
| uio[5]    | SPI MISO (output) |
| uio[6]    | MON (output): ring monitor, selected ring / 2^(MON_DIV+1); 0 when off |
| uio[7]    | TX (output only while TX_EN=1, otherwise high-impedance): pulse/echo mode transmit pulse |

| SEL | TDC mode                 | CAL mode            |
|-----|--------------------------|---------------------|
| 0   | fast laps [7:0] (laps L) | fast cycles [7:0]   |
| 1   | fast laps [15:8] (laps H)| fast cycles [15:8]  |
| 2   | fast laps [23:16]        | fast cycles [23:16] |
| 3   | slow laps [7:0]          | slow cycles [7:0]   |
| 4   | slow laps [15:8]         | slow cycles [15:8]  |
| 5   | slow laps [23:16]        | slow cycles [23:16] |
| 6   | status                   | status              |
| 7   | id = `0xA0 \| sensor_mode<<3 \| cal_running<<2 \| TRIM` | same |

Status byte: bit0 DONE, bit1 HIT (valid catch-up), bit2 OVF_FAST (no catch-up within 4096 laps: the rings may be
swapped by mismatch, so try a larger TRIM), bit3 OVF_SLOW (interval > 2^23 slow laps), bit4 START seen,
bit5 STOP seen, bit6 CAL mode, bit7 armed.

The two counters are shared between the modes, so the laps and the calibration counts come from separate runs.

## Add-ons (SPI, sensor rings, ring monitor, coarse counter, pulse/echo mode)

Everything below is **off after reset**: with CS_n held high the chip behaves exactly like the pin-only design.

### SPI registers

Mode 0 (SCK idles low, data sampled on the rising edge, MSB first), SCK ≤ clk/12. One frame = CS_n low,
a command byte `{R/W#, addr[6:0]}` (1 = read), then data bytes; the address auto-increments.
CS_n, SCK and MOSI are oversampled by `clk`, so `clk` must be running.

| Addr      | Name     | Bits |
|-----------|----------|------|
| 0x00      | CFG      | [1:0] TRIM_SPI, [2] TRIM_SRC (1 = use TRIM_SPI instead of the pins), [3] CAL_SPI (OR'd with the CAL pin), [7:4] CALW: CAL window = 2^(10+min(CALW,10)) clk cycles. Reset 0x60 (2^16) |
| 0x01      | MON      | [2:0] MON_SRC: 0 off, 1 TDC fast ring, 2 TDC slow ring, 4–7 sensor ring 0–3; [7:4] MON_DIV (values above 9 are stored as 9). Reset 0x00 |
| 0x02      | SNS      | [1:0] SNS_A, [3:2] SNS_B, [4] SNS_EN. Reset 0x04 (A = inv, B = nor4, off) |
| 0x03      | TXC      | [0] TX_EN (pulse/echo mode, uio[7] = TX output), [1] TX_POL (1 = idle high, pulse low), [3:2] BLANK_UNIT: 1 / 16 / 256 / 65536 clk, [7:4] TX_W: TX pulse = 2^TX_W clk. Reset 0x00 |
| 0x04      | BLANK    | STOP ignored until BLANK × unit clk cycles after START (TX mode: after the TX edge); 0 = off. Reset 0x00 |
| 0x05      | TRIMF    | [1:0] fast-ring trim: 0 inv (default, the reference), 1 nand2, 2 nor2, 3 nor3; [2] INV: inverted mode for a combination where the "fast" ring is the slower one. Reset 0x00 |
| 0x07      | VERSION  | 0x03 (read only) |
| 0x08–0x0F | RESULT   | the 8 result bytes, same order as SEL 0–7 (read only) |
| 0x10–0x13 | COARSE   | coarse clk counter [7:0] [15:8] [23:16] [31:24] (CAL mode: the window counter, 2^N + 16 when done) |
| 0x14      | STATUS2  | bit2 coarse overflow (≥ 2^31 clk), bit3 STOP seen (synchronised), bit4 START seen (synchronised), bit5 STOP enabled (blanking over), bit6 TX pulse active, bit7 TX mode |

Like TRIM and CAL, change CFG/SNS/TXC/BLANK/TRIMF only while ARM=1. CAL_SPI, SNS_EN and TX_EN are latched while ARM is
high. CAL wins over TX_EN.

### Sensor rings (on-die temperature and supply)

Four extra ring oscillators built from different cells: 0 = inverters, 1 = NOR4, 2 = XOR2, 3 = mux2 +
inverters. All of them slow down by ~0.24 %/°C, and they speed up by ~0.03 %/mV at
3.3 V, but the ratio between the two effects differs slightly between cell types. Counting two different
rings over the same window gives two equations in (ΔT, ΔV).

**Sensor-CAL:** set SNS_EN=1 and choose SNS_A / SNS_B, then run a normal calibration (CAL pin or CAL_SPI,
ARM 1→0, wait for DONE). The "fast" counter (bytes 0–2) then holds ring A's cycle count and the "slow" counter
(bytes 3–5) ring B's; the TDC rings stay off. id bit 3 shows sensor mode.

ngspice sweeps (GF180 models, typical/ss/ff corners, −20…85 °C) give roughly 5–9 m°C of temperature error per
1 ppm of count noise for the best pairs. The best partner for the inverter ring depends on the process corner
(NOR4 at tt/ff, mux2 at ss), which is why there are several. Calibrate the coefficients on your own chip
(vary temperature at a fixed supply, then the supply at a fixed temperature). The supply must be very stable:
at 3.3 V, 1 mV looks like ~0.14 °C.

### Ring monitor

MON_SRC selects a ring, and uio[6] outputs that ring divided by 2^(MON_DIV+1), so the ring frequency can be
measured directly with a frequency counter or scope. Selecting a sensor ring as the source also starts it. A TDC
ring only runs during a measurement or CAL. Don't monitor a sensor ring while you sensor-CAL with it.

### Coarse counter (Nutt-style)

A 32-bit counter in the `clk` domain counts clock cycles from the (synchronised) START to the (synchronised)
STOP: `coarse ≈ interval / Tclk ± 1`, up to 2^31 cycles (~43 s at 50 MHz, then it saturates and sets the
overflow bit). Up to ~31–46 ms the Vernier result covers the same interval, so the coarse count is an
independent cross-check with an absolute scale set by your (TCXO) clock rather than by the ring calibration.
Beyond that the rings give up (OVF_SLOW + DONE) but the coarse counter keeps counting until STOP: for long
intervals, wait for STATUS2 bit 3 (STOP seen) instead of DONE. Read it over SPI (0x10–0x13).

### Working range (50 MHz clk, 3.3 V)

| Quantity | Value |
|----------|-------|
| Vernier, positive intervals | up to 2^23 slow laps: ~32–35 ms (tt), ~45–50 ms (ss), ~24–27 ms (ff) |
| Vernier, negative (STOP before START) | down to ~−15 µs (tt), ~−21 µs (ss), ~−11 µs (ff): 4096 fast laps in total |
| Vernier LSB | see the ring table below (pin trims 124–536 ps at tt; ~23 ps and others with TRIMF/INV) |
| Coarse counter | 0 … 2^31 clk ≈ 43 s, ±1 clk (20 ns), scale = your clk |
| Min. pulse width at the pins | ~1.2 ns START, ~0.7 ns STOP |
| Dead time | catch-up ≤ Ts/LSB laps after STOP (~0.2 µs at TRIM 0) + a few clk for DONE + readout/ARM |
| TX pulse / STOP blanking | 2^0 … 2^15 clk / up to 255 × 65536 clk ≈ 334 ms |

Precision is best for short intervals: for long ones the period calibration (≈3 ppm with the default 2^16
CAL window, ≈0.2 ppm with 2^20) and ring jitter accumulating over the laps dominate (not simulated; expect
tens of ps at 1 µs growing to ns at tens of ms). The coarse counter anchors long intervals to the clock.

### Pulse/echo mode (one-wire)

With TX_EN=1 the chip makes its own START: after ARM 1→0 it drives a pulse of 2^TX_W clk cycles (20 ns to
655 µs at 50 MHz) on uio[7] and starts the slow ring on that pulse's edge internally (the START pin is ignored).
Anything that returns an edge on the STOP pin is timed: an echo down a cable, conduit or transducer, or a
microcontroller that answers the TX pulse. The result is `TX edge → STOP edge` plus a fixed offset (the uio[7]
output path and the external driver/comparator), which you calibrate once with a known delay or by looping uio[7]
straight back to STOP. The coarse counter in this mode counts from the TX edge (`coarse = interval / Tclk + 4`
in simulation).

If an echo arrives while the TX pulse is still high, the pulse ends early. Use STOP blanking to prevent that and
to skip transducer ringing or near reflections: with BLANK ≠ 0, STOP edges are ignored until BLANK × unit clk
cycles after the TX edge (or, without TX mode, after START); units 1, 16, 256 or 65536 clk. An edge right at the end of the blanking time may or
may not be accepted. Use a clean, fast edge on STOP (an external comparator), because the STOP input is
edge-triggered: the first accepted rising edge wins.

### Ring matching and the fast-ring trim (TRIMF)

The LSB is the difference of two ring periods (tens to hundreds of ps out of ~4–5 ns), so a few fF of extra
wiring capacitance on one ring moves it by more than an LSB. Post-layout simulation (the routed RC parasitics
in ngspice) of an earlier, freely placed layout showed the "fast" ring ~0.5–1 ns *slower* than the slow ring.
This version keeps the placer out of a reserved region and puts both rings there in an identical pattern, and
the fast ring got its own trim (TRIMF): slow-trim × fast-trim gives 16 combinations, with LSBs from about
−130 to +240 ps before mismatch, so leftover mismatch in either direction can be trimmed out on the real chip.

Post-layout result for the submitted layout (ngspice, GF180 transistor models + the routed RC parasitics of
both rings, 3.3 V, 25 °C; ring wiring 22.0 fF fast vs 24.5 fF slow), LSB = Ts − Tf in ps with the default
TRIMF = 0:

| TRIM (slow branch) | tt    | ss    | ff    |
|--------------------|-------|-------|-------|
| 0 (nand2)          | 123.9 | 177.2 | 90.4  |
| 1 (nor2)           | 171.8 | 249.4 | 123.2 |
| 2 (nor3)           | 358.3 | 515.4 | 261.5 |
| 3 (nor4)           | 535.8 | 772.2 | 392.2 |

More combinations at tt: TRIM 1 + TRIMF 1 ≈ 23 ps, TRIM 3 + TRIMF 2 ≈ 174 ps, TRIM 2 + TRIMF 1 ≈ 209 ps, and
with INV (negative LSBs) e.g. TRIM 0 + TRIMF 1 ≈ −25 ps, TRIM 3 + TRIMF 3 ≈ −155 ps. Values near zero (e.g.
TRIM 2 + TRIMF 2 ≈ −3 ps) can change sign with temperature or supply: avoid them. Ring periods are about
3.7–4.4 ns (tt), 5.2–6.2 ns (ss), 2.8–3.3 ns (ff). Real silicon adds random transistor mismatch (not
simulated), so measure the LSB of every combination on your own chip with CAL (`stopwatch_tt.pick_trims()`).

**Always check the CAL result.** Normally the fast ring has the *larger* CAL count (LSB = Ts − Tf > 0). If a
combination has the fast ring slower (LSB < 0), the phase detector triggers on the slow ring's *falling* edge
instead of a catch-up. That point is just as deterministic, so set **INV** (TRIMF bit 2): the rings then stop
right at that edge (in normal mode they stop half a period later, which would race the slow ring's next rising
edge) and the chip measures with resolution |LSB|, using the same formula `Ns·Ts − Nf·Tf − offset`. Do the
zero-offset run in the same mode. Without INV, a negative-LSB result is meaningless (HIT is still set), and
`sw/tdc_convert.py` refuses it. So whichever ring ends up faster on your chip, it can measure. Pick the
combination with the smallest |LSB| that stays clear of zero (it drifts with temperature and supply). PCB
capacitance does not matter here: it only slows the START/STOP pin edges (a constant offset), the ring wiring
is inside the die.

### Transistor-level check of the whole asynchronous part

The asynchronous part (START/STOP input buffers, edge-capture flops, ring enables, both rings, taps, counter
clock muxes, both 24-bit ripple counters, phase detector, halt, overflow logic and the reset tree, plus the first
gate of everything they drive) was simulated together in ngspice from the routed netlist with its extracted RC
parasitics, the clock domain frozen in the armed state:

- START→STOP from 1000 to 1750 ps in 50 ps steps: counts step once per LSB, monotonic, every result within one
  LSB after the zero-offset correction. START and STOP on the same edge: clean HIT.
- START/STOP edge times from 10 ps to 3 ns at the pin: identical results (the on-chip input buffer drives a long
  wire, so every edge arrives at the capture flop with about 1 ns rise time anyway; that path delay is part of
  the zero-offset).
- Minimum pulse width at the pins: about 1.2 ns on START and 0.7 ns on STOP; shorter pulses are ignored, longer
  ones give exactly the same result as a held level. The design expects START/STOP to stay high until DONE
  (only the rising edge matters), so keep pulses comfortably long, e.g. from an echo comparator.
- INV mode with the fast ring 272 ps slower (TRIM 0 + TRIMF 2): counts step once per |LSB|, monotonic, every
  result within one |LSB|, no whole-period jumps.
- No glitches on the ring enables or counter clocks.

### Inputs at the wrong time (tested)

- START/STOP edges while ARM=1 are ignored (the edge flops are held in reset). Inputs that are already high when
  ARM is released do nothing until they go low and high again.
- Only the first rising edge of START and of STOP counts; bounces and later pulses are ignored.
- START/STOP during CAL are ignored.
- STOP *before* START is measured as a negative interval (same formula), as long as the fast ring needs fewer
  than 4096 laps in total (down to about −14 µs); beyond that the run ends with OVF_FAST and DONE.
- Changing TRIM during a run gives a wrong result but never hangs; ARM always recovers. Runt ARM pulses are
  either ignored or re-arm cleanly. SPI garbage (unused addresses, cut-off frames) changes nothing.

### Timing sign-off notes

The Tiny Tapeout GF180 flow signs off at the typical corner (tt, 25 °C, 3.3 V: +9.0 ns setup slack at 50 MHz).
At the slow corner (ss, 125 °C, 3.0 V) STA lists one path at −0.40 ns, from the counter-clear flop to the
window/coarse counter. It is multi-cycle by construction: the clear is held for the whole ARM pulse (≥ 5 clk),
and when it is released the counter is already 0 and does not step for another cycle. In other builds, paths
from the SPI address / chip-select registers showed up there too; those are multi-cycle as well (the address is
stable for many SCK edges before it is used, read data is loaded 3 clk cycles after the address changes, CS_n
only changes while SCK is idle). All other paths meet timing at every corner.

## How to test

1. Reset. Set ARM=1, START=STOP=0, choose TRIM (start with 1).
2. **Calibrate:** set CAL=1, then ARM=0. Wait for DONE (~1.3 ms) and read bytes 0–5 (fast and slow cycle counts).
   Set ARM=1, then CAL=0.
3. **Zero offset:** ARM=0, then drive START and STOP from the *same* edge. Wait for DONE and read bytes 0–5. This
   gives the fixed path difference between the two inputs.
4. **Measure:** ARM=1→0, apply START then STOP, wait for DONE, check status bit1 (HIT) = 1, read bytes 0–5.
5. Optional SPI check: read address 0x07, which should return 0x03.
6. Convert:

```
python sw/tdc_convert.py --cal "<8 CAL bytes>" --tdc "<8 TDC bytes>" --offset-ps <zero-run result>
```

The result is truncated: the true interval lies between the reported value and one LSB above it. Averaging many
measurements with a jittery START/STOP phase gives finer-than-LSB results.

If HIT never comes and OVF_FAST is set, or the CAL counts show the fast ring is not faster, increase TRIM
(or, over SPI, lower TRIMF). Ring periods
drift with supply voltage and temperature (that's why it is precise, not accurate), so re-calibrate often.

## Using it from a microcontroller

`sw/stopwatch_tt.py` is a ready-to-use MicroPython driver for the Tiny Tapeout demo board (TT MicroPython SDK):
copy it to the board (`mpremote cp sw/stopwatch_tt.py :`) and run `import stopwatch_tt; sw = stopwatch_tt.demo()`.
It calibrates all 16 trim combinations, picks the smallest |LSB| ≥ 30 ps, measures the zero offset and a few
intervals made by RP2 pin writes. The same file runs unchanged against the RTL simulation in `test/test.py`
(test_micropython_driver). Python pin writes take microseconds, so for picosecond work drive START/STOP from your
own hardware (`sw.measure_external()`) and use the script for setup, CAL and readout.

The sequence, for any MCU:

```
power-up:   clk running; rst_n low >= 10 clk, then high; ARM=1, START=STOP=0, CAL=0, CS_n=1
config:     (SPI mode 0, SCK <= clk/12, only while ARM=1) TRIMF 0x05, CFG 0x00, TXC/BLANK 0x03/0x04

calibrate:  ARM=1; set TRIM (pins or CFG); CAL=1 (pin or CFG.CAL_SPI)
            ARM=0; wait DONE                       # 2^16 clk = 1.31 ms at 50 MHz
            Nf_cal = bytes 0..2, Ns_cal = bytes 3..5   # SEL=k, wait 2 clk, read uo  (or SPI 0x08..0x0D)
            Tf = W/Nf_cal, Ts = W/Ns_cal  with W = 2^16 / f_clk
            LSB = Ts - Tf; if LSB <= 0: other TRIM/TRIMF, or set INV (TRIMF bit 2) and use |LSB|
            ARM=1; CAL=0

offset:     ARM=1 -> 0; wait >= 5 clk; START and STOP from the SAME edge; wait DONE
            offset = Ns*Ts - Nf*Tf                  # same TRIM/TRIMF/INV as the measurements

measure:    ARM=1 (>= 5 clk), START=STOP=0
            ARM=0; wait >= 5 clk                    # earlier edges are ignored
            START rises ... STOP rises (keep both high)
            wait DONE; status = byte 6
              HIT      -> interval = Ns*Ts - Nf*Tf - offset    (bytes 0..5)
              OVF_SLOW -> longer than ~31 ms: wait for STATUS2 bit 3, use coarse (SPI 0x10..0x13) * Tclk
              OVF_FAST -> STOP > ~14 us before START, or a bad trim
            optional: coarse = SPI 0x10..0x13 (+-1 clk cross-check)
            repeat; re-calibrate when the temperature or supply changes

pulse/echo: write TXC (TX_EN, TX_W, BLANK_UNIT) and BLANK, then "measure" without driving START:
            the chip sends TX on uio[7] ~2 clk after ARM falls; STOP = your echo comparator
```

## External hardware

A signal source with two edges to compare (e.g. two outputs of a microcontroller, a pulse generator, or one
signal split through cables of different lengths). The RP2040 on the Tiny Tapeout demo board can drive
ARM/CAL/SEL and read the result bytes. For pulse/echo measurements: a driver for the TX pulse and a fast
comparator to turn the returning echo into a clean STOP edge.
