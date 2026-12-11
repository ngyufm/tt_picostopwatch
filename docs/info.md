## How it works

A **Vernier ring-oscillator time-to-digital converter (TDC)**: a stopwatch for the time between a rising edge on
START and a rising edge on STOP, with a resolution of tens to hundreds of picoseconds (far finer than the 20 ns
period of the 50 MHz `clk`). It is *precise, not accurate*: the step is small and repeatable, but the absolute
scale comes from an on-chip calibration against `clk`.

### The Vernier principle

Two gated ring oscillators: a **slow** ring (period Ts) and a **fast** ring (period Tf). Their difference
LSB = Ts − Tf is the resolution.

1. START starts the slow ring, STOP starts the fast ring.
2. Every lap the fast ring's edge gains one LSB on the slow ring's edge.
3. A **phase detector** (a flop clocked by the fast ring, sampling the slow ring) sees the lap where the fast edge
   overtakes a slow edge: that is **HIT**. Half a fast period later both rings stop and **DONE** goes high.
4. Ripple counters hold the laps of each ring, Nf and Ns:

```
    t_STOP - t_START  =  Ns * Ts  -  Nf * Tf  -  offset        (truncated to one LSB)
```

`offset` is the fixed delay difference between the START and STOP paths, measured once with START and STOP driven
from the same edge. Counting slow laps extends the range far beyond one ring period: about −15 µs to +33 ms.

### The rings

Each ring is a NAND2 (enable) + 7 inverters + one of four selectable branch gates, built from explicitly
instantiated GF180 cells (`src/tdc_ring.v`). The four branches are progressively slower gates, picked through a
mux4: **TRIM** selects the slow ring's branch, **TRIMF** the fast ring's. With 4 × 4 combinations the LSB can be
trimmed after fabrication, in either direction (see "Choosing the trims" below).

These are the design's only combinational loops, on purpose: the cells are `(* keep *)`, every ring net/instance
name contains `ringosc` and `RSZ_DONT_TOUCH_RX = "ringosc"` keeps the resizer out. Both rings are placed at fixed
positions in an identical pattern (`src/macro.cfg`), because a few fF of extra wire on one ring shifts it by more
than an LSB.

### Calibration (CAL)

In CAL mode, releasing ARM runs **both rings for exactly 2^N `clk` cycles** (N = 16 by default: 1.31 ms at
50 MHz), and the same ripple counters count ring cycles:

```
    Tf = 2^N / f_clk / Nf_cal        Ts = 2^N / f_clk / Ns_cal        LSB = Ts - Tf
```

A ±1 count error is ~4 ppm. Calibrate at the same TRIM/TRIMF, supply and temperature as the measurement.

CAL does **not** switch the START/STOP paths. A `clk`-domain flop (high for the window) is ORed into both ring
enables, the same gate in both rings. START/STOP edges are ignored during CAL.

### Clock domains

* **Ring domain:** the START/STOP edge-capture flops (clocked by the pins directly; a synchroniser would destroy
  the timing), the phase detector and the 24-bit ripple counters (clocked by the rings).
* **`clk` domain:** everything else. ARM, CAL, CS_n/SCK/MOSI and the ring-domain flags pass through 2-flop
  synchronisers. The ring domain's reset is a `clk`-domain flop, so it never glitches. Mode bits (CAL, sensor,
  TX) are latched only while ARM=1, so they are static during a measurement; counters are read only after DONE.

## Pins

| Pin     | Dir | Function |
|---------|-----|----------|
| ui[0]   | in  | START: rising edge = start (ignored in TX mode) |
| ui[1]   | in  | STOP: rising edge = stop |
| ui[2]   | in  | ARM: 1 = clear and hold; falling edge (1→0) arms one measurement or CAL |
| ui[4:3] | in  | TRIM: slow-ring branch (unless overridden over SPI) |
| ui[7:5] | in  | SEL: which result byte appears on uo[7:0] |
| uo[7:0] | out | Result byte selected by SEL (registered: valid 2 `clk` after SEL changes) |
| uio[0]  | out | DONE: measurement or CAL finished |
| uio[1]  | in  | CAL: 1 = the next ARM starts a calibration instead of a measurement |
| uio[2]  | in  | SPI CS_n. **Tie high if SPI is not used** |
| uio[3]  | in  | SPI SCK (mode 0, ≤ `clk`/12) |
| uio[4]  | in  | SPI MOSI |
| uio[5]  | out | SPI MISO |
| uio[6]  | out | MON: ring monitor output, 0 when off |
| uio[7]  | out | TX: pulse/echo transmit pulse; driven only while TX_EN=1, otherwise high-impedance |

`clk` is the Tiny Tapeout project clock (50 MHz target; any lower frequency works). Every `clk`-based number
below (CAL window, coarse counter step, TX pulse, blanking, SPI limit) scales with it.

## One measurement, step by step

**ARM is a measurement reset.** While ARM=1 the rings, lap counters, edge flops, flags and the coarse counter are
held cleared; the chip arms when ARM goes low (after the 2-flop synchroniser, about 3 `clk`). Every measurement
and every CAL needs a fresh ARM 1→0. Keep ARM high ≥ 5 `clk`, and give START/STOP edges ≥ 5 `clk` after it falls.

1. ARM 1→0 (CAL=0). The chip waits for edges.
2. START rises: the slow ring starts. STOP rises: the fast ring starts. Only the **first** rising edge of each
   counts; keep both high until DONE (minimum pulse width ~1.2 ns on START, ~0.7 ns on STOP).
3. The rings stop and **DONE** goes high, for one of three reasons, shown in the status byte:
   * **HIT**: the fast ring caught up. The Vernier result (bytes 0–5) is valid.
   * **OVF_FAST**: no catch-up within 4096 fast laps. STOP came more than ~15 µs before START, or the trim
     combination is unusable (LSB too small or of the wrong sign without INV).
   * **OVF_SLOW**: more than 2^23 slow laps (~33 ms): too long for the rings. The coarse counter keeps counting.
4. Read the result, then ARM=1 for the next one. DONE stays high until then.

**Negative intervals (STOP before START) work in normal mode**, down to ~−15 µs, with the same formula. The fast
ring simply runs on alone until START. This has nothing to do with INV, which is about which *ring* is faster.
(The coarse counter reads 0 for negative intervals, and STOP blanking discards them.)

## Result bytes (SEL 0–7, also SPI 0x08–0x0F)

| SEL | Measurement            | CAL                        |
|-----|------------------------|----------------------------|
| 0–2 | Nf: fast laps, LSB first | fast-ring cycles (sensor-CAL: ring A) |
| 3–5 | Ns: slow laps, LSB first | slow-ring cycles (sensor-CAL: ring B) |
| 6   | STATUS                 | STATUS                     |
| 7   | ID = `0xA0 \| sensor_mode<<3 \| cal_running<<2 \| TRIM` | same |

**STATUS** (byte 6) is the main status byte; the DONE pin is its bit 0:

| Bit | Name       | Meaning |
|-----|------------|---------|
| 0   | DONE       | finished (same as the uio[0] pin) |
| 1   | HIT        | fast ring caught up: valid Vernier result |
| 2   | OVF_FAST   | no catch-up within 4096 fast laps |
| 3   | OVF_SLOW   | more than 2^23 slow laps |
| 4   | START seen | a START edge was captured |
| 5   | STOP seen  | a STOP edge was captured |
| 6   | CAL        | this run is a calibration |
| 7   | ARMED      | armed (ARM is low) |

## SPI

Optional: everything it controls is **off after reset**, so with CS_n tied high the chip works from the pins alone.

**Protocol:** mode 0 (SCK idles low, both sides sample on the rising edge), **MSB first**, SCK ≤ `clk`/12
(~4 MHz at 50 MHz; the pins are oversampled by `clk`, so `clk` must run). A frame is CS_n low, a command byte
`{R/W#, addr[6:0]}` (bit 7: 1 = read, 0 = write), then any number of data bytes. CS_n high ends the frame; a
partial byte is dropped.

**Auto-increment:** the address steps by one after every data byte, for reads and writes, and wraps from 0x7F to
0x00. It does not stop at the last register: reading past 0x14 returns 0x00 (one byte per 8 SCK), so to poll a
register, send a new short frame each time. Unused and read-only addresses ignore writes. Each byte is sampled at
the end of the byte before it, so a multi-byte read is not one snapshot: read the coarse counter after it has
stopped.

Change CFG, SNS, TXC, BLANK and TRIMF only while ARM=1. MON can be changed any time.

| Addr      | Name    | R/W | Reset | Purpose |
|-----------|---------|-----|-------|---------|
| 0x00      | CFG     | R/W | 0x60  | Slow-ring trim source, CAL from SPI, CAL window length |
| 0x01      | MON     | R/W | 0x00  | Ring monitor on uio[6]: which ring, divided by how much |
| 0x02      | SNS     | R/W | 0x04  | Sensor-CAL: which two sensor rings to count, on/off |
| 0x03      | TXC     | R/W | 0x00  | Pulse/echo mode: on/off, TX polarity, TX width, blanking unit |
| 0x04      | BLANK   | R/W | 0x00  | STOP blanking time, in BLANK_UNITs (0 = off) |
| 0x05      | TRIMF   | R/W | 0x00  | Fast-ring trim and INV mode |
| 0x07      | VERSION | R   | 0x03  | Design version |
| 0x08–0x0F | RESULT  | R   |       | The 8 result bytes, same order as SEL 0–7 |
| 0x10–0x13 | COARSE  | R   |       | Coarse `clk` counter, 32 bits, LSB first (CAL: window counter) |
| 0x14      | STATUS2 | R   |       | Coarse-counter / pulse-echo status |

| Register | Bits |
|----------|------|
| CFG      | [1:0] TRIM_SPI: slow-ring trim value used when TRIM_SRC=1. [2] TRIM_SRC: 0 = TRIM from pins ui[4:3], 1 = from TRIM_SPI (the pins are then ignored). [3] CAL_SPI: OR'd with the CAL pin. [7:4] CALW: CAL window = 2^(10 + min(CALW, 10)) `clk` = 20 µs … 21 ms at 50 MHz; reset 6 → 2^16 |
| MON      | [2:0] MON_SRC: 0 off, 1 TDC fast ring, 2 TDC slow ring, 3 reserved (no ring, use 0), 4–7 sensor ring 0–3. [7:4] MON_DIV: uio[6] = ring frequency / 2^(MON_DIV+1), a square wave; 0 → /2, 3 → /16, 9 → /1024 (values > 9 are stored as 9) |
| SNS      | [1:0] SNS_A, [3:2] SNS_B: sensor rings (0 inv, 1 nor4, 2 xor2, 3 mux2) counted in the fast / slow counter. [4] SNS_EN: 1 = the next CAL is a sensor-CAL |
| TXC      | [0] TX_EN: pulse/echo mode, uio[7] becomes an output. [1] TX_POL: 0 = idle low, pulse high; 1 = idle high, pulse low. [3:2] BLANK_UNIT: 1, 16, 256 or 65536 `clk`. [7:4] TX_W: TX pulse width = 2^TX_W `clk` (20 ns … 655 µs at 50 MHz) |
| BLANK    | [7:0] STOP is ignored until BLANK × BLANK_UNIT `clk` after START (TX mode: after the TX edge). 0 = no blanking |
| TRIMF    | [1:0] fast-ring branch: 0 inv (default), 1 nand2, 2 nor2, 3 nor3. [2] INV: inverted mode, for a combination where the "fast" ring is the slower one |

**STATUS2** (0x14) is a second status byte for the add-ons, which did not fit in STATUS; there is no other status
byte. With BLANK=0 it idles at 0x20.

| Bit | Meaning |
|-----|---------|
| 7   | TX mode active (latched at ARM) |
| 6   | TX pulse is being sent |
| 5   | STOP accepted (BLANK=0 or the blanking time is over) |
| 4   | START seen by the coarse counter (synchronised to `clk`) |
| 3   | STOP seen by the coarse counter: **the coarse count is final** |
| 2   | Coarse counter overflow (≥ 2^31 `clk`) |
| 1:0 | 0 |

## Features

### Choosing the trims (TRIM, TRIMF, INV)

Post-layout LSB = Ts − Tf in ps (ngspice with GF180 transistor models and the extracted wiring of both rings,
3.3 V), as **tt (ss / ff)**:

| TRIM \ TRIMF | 0 (inv)            | 1 (nand2)       | 2 (nor2)           | 3 (nor3)           |
|--------------|--------------------|-----------------|--------------------|--------------------|
| 0 (nand2)    | 124 (177 / 90)     | −25 (−31 / −22) | −238 (−341 / −175) | −567 (−815 / −415) |
| 1 (nor2)     | 172 (249 / 123)    | 23 (41 / 11)    | −190 (−269 / −142) | −519 (−743 / −382) |
| 2 (nor3)     | 358 (515 / 262)    | 209 (307 / 149) | −3 (−3 / −4)       | −332 (−477 / −244) |
| 3 (nor4)     | 536 (772 / 392)    | 387 (564 / 280) | 174 (254 / 127)    | −155 (−220 / −113) |

Ring periods: about 3.7–4.4 ns (tt), 5.2–6.2 ns (ss), 2.8–3.3 ns (ff). Real silicon adds random mismatch (not
simulated), so measure every combination with CAL on your own chip (`stopwatch_tt.pick_trims()` does this).

* **LSB > 0** (fast ring really faster): normal mode, INV=0.
* **LSB < 0** (the "fast" ring is slower): set **INV**. The phase detector then fires on the slow ring's falling
  edge, which is just as deterministic; the rings stop right there, and the chip measures with resolution |LSB|,
  same formula. Without INV such a result is meaningless (HIT is still set) and `sw/tdc_convert.py` rejects it.
* Avoid values near 0 (e.g. TRIM 2 + TRIMF 2): they drift through zero with temperature and supply. Pick the
  smallest |LSB| that stays well clear of it, and do the zero-offset run with the same TRIM/TRIMF/INV.

PCB capacitance does not affect the LSB: the rings are entirely on the die. It only slows the pin edges, which is
part of the offset.

### Coarse counter (Nutt-style)

A 32-bit counter in the `clk` domain counts `clk` cycles from START to STOP (SPI 0x10–0x13), up to 2^31 cycles
(~43 s at 50 MHz, then it stops and sets STATUS2 bit 2). Its scale is your clock, independent of the ring
calibration, so it cross-checks the Vernier result and extends the range.

It is **±1 `clk`**: START and STOP are asynchronous to `clk`, and each is seen at the next `clk` edge after it
arrives, so the same 30 ns interval gives 1 or 2 depending on where it falls between clock edges. The Vernier
result supplies the fine part.

After OVF_SLOW (~33 ms) the rings stop and DONE goes high, but the coarse counter keeps counting until STOP: for
long intervals, wait for STATUS2 bit 3 instead of DONE.

### Pulse/echo mode (TX)

With TX_EN=1 the chip makes its own START: after ARM 1→0 it sends a pulse of 2^TX_W `clk` on uio[7] (TX_POL
selects high-going or low-going) and starts the slow ring from that pulse internally; the START pin is ignored.
Anything that returns an edge to STOP is timed: an echo down a cable or through a transducer, or a microcontroller
answering the pulse. The result is TX edge → STOP edge + a fixed offset (output pad, external driver and
comparator); calibrate it once by looping uio[7] straight back to STOP. The coarse counter counts from the TX
edge (+4 `clk` constant in simulation).

The internal START comes through a 2:1 mux in front of the START capture flop. Its select is latched while ARM=1,
so it cannot switch during a measurement; in pin mode it is just a fixed extra delay on START, removed by the
zero-offset run. It is included in the transistor-level simulation below.

**STOP blanking** is a STOP-ignore window that starts at START (TX mode: at the TX edge): STOP edges arriving
before BLANK × BLANK_UNIT `clk` (± a few `clk`) are ignored, and the first one after it counts. Use it to skip
transducer ringing, near reflections or crosstalk from the TX pulse (an accepted echo during the pulse ends the
pulse early). Up to 255 × 65536 `clk` ≈ 334 ms. An edge right at the end of the window may or may not be accepted.
It is not the dead time between measurements.

### Sensor rings (on-die temperature and supply)

Four extra ring oscillators of different cell types: 0 = inverters, 1 = NOR4, 2 = XOR2, 3 = mux2 + inverters.
All slow down by ~0.24 %/°C and speed up by ~0.03 %/mV, but the ratio of the two effects differs slightly by cell
type, so counting **two** of them over the same window gives two equations in (ΔT, ΔV).

**Sensor-CAL:** set SNS_EN=1, choose SNS_A and SNS_B, then run a normal CAL. Both rings come from this bank:
ring A is counted in the "fast" counter (bytes 0–2), ring B in the "slow" counter (bytes 3–5). The TDC rings stay
off; "fast" and "slow" only name the counters here. ID bit 3 shows sensor mode.

ngspice sweeps (tt/ss/ff, −20…85 °C) give ~5–9 m°C per ppm of count noise for the best pairs; the best partner
for the inverter ring is NOR4 at tt/ff and mux2 at ss. Calibrate the coefficients on your chip, and keep the
supply very stable (1 mV looks like ~0.14 °C).

### Ring monitor

uio[6] outputs the ring selected by MON_SRC, divided by 2^(MON_DIV+1), for a frequency counter or scope.
Selecting a sensor ring also starts it; a TDC ring only runs during a measurement or CAL. The TDC rings run at
230–360 MHz, so use MON_DIV ≥ 4 to keep the pin below ~11 MHz. Don't monitor a sensor ring while sensor-CALing it.

## Working range (50 MHz `clk`, 3.3 V, tt)

| Quantity | Value |
|----------|-------|
| Vernier, positive | up to 2^23 slow laps: ~32–35 ms (ss ~45–50 ms, ff ~24–27 ms) |
| Vernier, negative (STOP first) | down to ~−15 µs (ss ~−21 µs, ff ~−11 µs) |
| Vernier LSB | 23–536 ps, see the trim table |
| Coarse counter | 0 … 2^31 `clk` ≈ 43 s, ±1 `clk` |
| Dead time | catch-up (Ts / LSB laps, ~0.1–0.7 µs) + a few `clk` for DONE + your readout and ARM |
| TX pulse | 2^0 … 2^15 `clk` (20 ns … 655 µs) |
| STOP blanking | up to 255 × 65536 `clk` ≈ 334 ms |

Precision is best for short intervals. For long ones the period calibration (≈3 ppm with the 2^16 window, ≈0.2 ppm
with 2^20) and ring jitter accumulated over many laps dominate (not simulated; expect tens of ps at 1 µs, growing
to ns at tens of ms). The coarse counter anchors long intervals to the clock.

## Input signals

* **Edge speed:** START and STOP pass through the pad, the Tiny Tapeout input mux and an on-chip buffer before the
  capture flop; each stage regenerates the edge. Transistor-level simulation from the design's input port gave
  identical results for edges from 10 ps to 3 ns, so you do **not** need picosecond edges. A clean edge of ~1–2 ns
  from a logic gate or comparator is good: slow edges turn noise into jitter. Drive START and STOP with the same
  kind of driver, as in the zero-offset run. (The pad and the TT mux were not part of that simulation.)
* **Wrong-time inputs (tested):** edges while ARM=1 are ignored; an input already high when ARM falls does nothing
  until it goes low and high again; later edges and bounces are ignored; START/STOP during CAL are ignored;
  changing TRIM during a run gives a wrong result but never hangs, and ARM always recovers; runt ARM pulses are
  ignored or re-arm cleanly; SPI garbage changes nothing.

## Verification

* **RTL (cocotb):** 19 tests, including CAL, measurement accuracy, negative intervals, overflows, INV mode, all
  trims, coarse counter, pulse/echo, blanking, sensor-CAL, monitor, SPI and wrong-time inputs, plus the MicroPython
  driver running against the simulation.
* **Transistor level (ngspice):** the whole asynchronous part (input buffers, START mux, edge-capture flops, ring
  enables, both rings, counter clock muxes, both ripple counters, phase detector, halt/overflow logic and reset
  tree) from the routed netlist with its extracted wiring. START→STOP 1000–1750 ps in 50 ps steps: one count per
  LSB, monotonic, within one LSB; INV mode the same with |LSB|; no glitches on ring enables or counter clocks.
* **Timing:** the GF180 flow signs off at tt (+9.0 ns setup slack at 50 MHz). At ss (125 °C, 3.0 V) one path shows
  −0.40 ns, counter-clear → coarse counter; it is multi-cycle by construction (the clear is held ≥ 5 `clk`, and the
  counter is already 0 when it is released). All other paths meet timing at every corner.

## How to test

1. Reset. Set ARM=1, START=STOP=0, CS_n=1, choose TRIM (start with 1).
2. **Calibrate:** CAL=1, then ARM=0. Wait for DONE (~1.3 ms), read bytes 0–5. Then ARM=1, CAL=0.
3. **Zero offset:** ARM=0, drive START and STOP from the *same* edge, wait for DONE, read bytes 0–5.
4. **Measure:** ARM=1→0, apply START then STOP, wait for DONE, check STATUS bit 1 (HIT), read bytes 0–5.
5. Optional: SPI read of 0x07 returns 0x03.
6. Convert:

```
python sw/tdc_convert.py --cal "<8 CAL bytes>" --tdc "<8 TDC bytes>" --offset-ps <zero-run result>
```

The true interval lies between the reported value and one LSB above it. Averaging many measurements with a
jittery START/STOP phase gives finer-than-LSB results. If HIT never comes (OVF_FAST), or CAL shows the fast ring
is not faster, change TRIM/TRIMF or use INV. Re-calibrate when the temperature or supply changes.

## Using it from a microcontroller

`sw/stopwatch_tt.py` is a MicroPython driver for the Tiny Tapeout demo board: `mpremote cp sw/stopwatch_tt.py :`,
then `import stopwatch_tt; sw = stopwatch_tt.demo()`. It calibrates all 16 trim combinations, picks the smallest
|LSB| ≥ 30 ps, measures the zero offset and a few intervals made by RP2 pin writes. Python pin writes take
microseconds, so for picosecond work drive START/STOP from your own hardware (`sw.measure_external()`). The same
file runs against the RTL simulation (`test_micropython_driver`).

The sequence, for any MCU:

```
power-up:   clk running; rst_n low >= 10 clk, then high; ARM=1, START=STOP=0, CAL=0, CS_n=1
config:     (SPI, only while ARM=1) TRIMF 0x05, CFG 0x00, TXC 0x03, BLANK 0x04

calibrate:  ARM=1; set TRIM (pins or CFG); CAL=1 (pin or CFG.CAL_SPI)
            ARM=0; wait DONE                           # 2^16 clk = 1.31 ms at 50 MHz
            Nf_cal = bytes 0..2, Ns_cal = bytes 3..5   # SEL=k, wait 2 clk, read uo (or SPI 0x08..0x0D)
            Tf = W/Nf_cal, Ts = W/Ns_cal  with W = 2^16 / f_clk
            LSB = Ts - Tf; if LSB < 0: set INV (TRIMF bit 2) and use |LSB|; if ~0: other TRIM/TRIMF
            ARM=1; CAL=0

offset:     ARM=1 -> 0; wait >= 5 clk; START and STOP from the SAME edge; wait DONE
            offset = Ns*Ts - Nf*Tf                     # same TRIM/TRIMF/INV as the measurements

measure:    ARM=1 (>= 5 clk), START=STOP=0
            ARM=0; wait >= 5 clk
            START rises ... STOP rises (keep both high)
            wait DONE; status = byte 6
              HIT      -> interval = Ns*Ts - Nf*Tf - offset          (bytes 0..5)
              OVF_SLOW -> longer than ~33 ms: wait for STATUS2 bit 3, interval = coarse * Tclk
              OVF_FAST -> STOP > ~15 us before START, or a bad trim
            optional: coarse = SPI 0x10..0x13 (+-1 clk cross-check)

pulse/echo: write TXC (TX_EN, TX_POL, TX_W, BLANK_UNIT) and BLANK, then "measure" without driving START:
            the chip sends TX on uio[7] ~2 clk after ARM falls; STOP = your echo comparator
```

## External hardware

Two edges to compare: two outputs of a microcontroller, a pulse generator, or one signal split through cables of
different length. The RP2040 on the demo board can drive ARM/CAL/SEL/SPI and read the results. For pulse/echo: a
driver for the TX pulse and a fast comparator that turns the echo into a clean STOP edge.
