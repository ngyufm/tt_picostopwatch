![](../../workflows/gds/badge.svg) ![](../../workflows/docs/badge.svg) ![](../../workflows/test/badge.svg)

# Picosecond Stopwatch: a Vernier ring-oscillator TDC for Tiny Tapeout (GF180)

`tt_um_ngyufm_stopwatch` measures the time between a rising edge on START and a rising edge on STOP with
~25–550 ps resolution (selectable with the TRIM pins and, over SPI, the fast-ring trim). The design uses two gated ring oscillators built from
hand-instantiated GF180 standard cells, a phase detector, ripple lap counters and an on-chip calibration mode.
Add-ons, all off after reset: SPI configuration registers, a bank of four sensor ring oscillators for on-die
temperature/supply estimation, a ring-monitor output, a Nutt-style coarse clk counter, and a pulse/echo mode
(TX pulse on uio[7], echo timed on STOP, with programmable STOP blanking) for one-wire measurements.

- **Datasheet / theory of operation:** [docs/info.md](docs/info.md)
- **Converting readings to picoseconds:** [sw/tdc_convert.py](sw/tdc_convert.py)
- **FPGA functional check (Tang Primer 20K):** [fpga/](fpga/)

## Repository layout

| Path | What |
|------|------|
| `src/project.v` | Top level: pins, CDC, calibration window, phase detector, readout |
| `src/tdc_ring.v` | The TDC ring oscillators: explicit GF180 cells (intentional combinational loops) |
| `src/sns_ring.v` | Sensor ring oscillators (inv / nor4 / xor2 / mux2) |
| `src/spi_slave.v` | SPI mode-0 slave, oversampled by clk |
| `src/ripple_counter.v`, `src/sync2.v` | Ripple counter, 2-flop synchroniser |
| `src/config.json` | LibreLane config; `RSZ_DONT_TOUCH_RX = "ringosc"` protects the rings |
| `test/` | cocotb tests; `gf180_cells_sim.v` gives the cells realistic delays for RTL sim |
| `sw/tdc_convert.py` | CAL + TDC readings → periods, LSB and interval in ps |
| `sw/stopwatch_tt.py` | MicroPython driver + demo for the Tiny Tapeout demo board (also run against the RTL sim) |
| `fpga/` | Tang Primer 20K wrapper, constraints, Makefile and UART host monitor |

## Running the tests

```sh
cd test
make            # RTL: rings oscillate with behavioural delays, ~40 s
```

Gate-level simulation (`GATES=yes`, run by CI after hardening) uses the PDK's zero-delay cell models. A running
ring would hang the simulator there, so only the tests that never start a ring run at gate level.

## FPGA (Tang Primer 20K + Dock)

```sh
cd fpga
make            # yosys + nextpnr-himbaechel + gowin_pack (OSS CAD Suite)
make prog       # openFPGALoader -b tangprimer20k
python host_monitor.py COM5     # 115200 baud self-test log, converted to ps
```

On the FPGA the rings are LUT chains, so the numbers say nothing about the chip. It checks the logic only.

## What is Tiny Tapeout?

Tiny Tapeout is an educational project that aims to make it easier and cheaper than ever to get your digital and
analog designs manufactured on a real chip. To learn more and get started, visit https://tinytapeout.com.
