#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Read the Tang Primer 20K self-test lines from the USB-UART and convert them
to picoseconds with sw/tdc_convert.py.

    pip install pyserial
    python fpga/host_monitor.py COM5            (Windows)
    python fpga/host_monitor.py /dev/ttyUSB1    (Linux)
    python fpga/host_monitor.py --file log.txt  (replay a saved log)

The FPGA applies START->STOP intervals of exactly k clk cycles
(k * 37.037 ns at 27 MHz), so every result can be checked against the truth.
The k=0 run of each sweep is used as the zero offset.

FPGA numbers say nothing about the ASIC's resolution: on the FPGA the rings
are LUT chains with ns-scale delays. This only proves the logic works.
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sw"))
import tdc_convert as tc  # noqa: E402

CLK_HZ = 27e6


def lines_from(args):
    if args.file:
        with open(args.file) as f:
            yield from f
    else:
        import serial  # pyserial

        with serial.Serial(args.port, 115200, timeout=2) as s:
            while True:
                raw = s.readline()
                if raw:
                    yield raw.decode("ascii", "replace")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("port", nargs="?", help="serial port, e.g. COM5 or /dev/ttyUSB1")
    p.add_argument("--file", help="read lines from a file instead of a serial port")
    args = p.parse_args()
    if not args.port and not args.file:
        p.error("give a serial port or --file")

    cal = {}     # trim -> Calibration
    offset = {}  # trim -> ps
    for line in lines_from(args):
        parts = line.split()
        if len(parts) != 4 or parts[0] not in ("C", "T"):
            continue
        mode, trim, k, hexbytes = parts[0], int(parts[1]), int(parts[2], 16), parts[3]
        r = tc.Readout.from_bytes([int(hexbytes[i:i + 2], 16) for i in range(0, 16, 2)])

        if mode == "C":
            try:
                cal[trim] = c = tc.calibrate(r.slow, r.fast, CLK_HZ)
            except ValueError as e:
                print(f"CAL trim {trim}: {e}")
                continue
            print(f"CAL trim {trim}: Ts={c.t_slow_ps:.0f} ps  Tf={c.t_fast_ps:.0f} ps  "
                  f"LSB={c.lsb_ps:.0f} ps  [{r.flags()}]")
            continue

        if trim not in cal:
            continue
        c = cal[trim]
        if not r.flag("hit"):
            print(f"  k={k:2d}  Nf={r.fast:5d} Ns={r.slow:5d}  NO HIT [{r.flags()}]")
            continue
        raw = tc.interval_ps(r.slow, r.fast, c)
        if k == 0:
            offset[trim] = raw
        est = raw - offset.get(trim, 0.0)
        truth = k * 1e12 / CLK_HZ
        print(f"  k={k:2d}  Nf={r.fast:5d} Ns={r.slow:5d}  measured {est / 1000:9.3f} ns  "
              f"applied {truth / 1000:9.3f} ns  err {(est - truth):8.0f} ps")


if __name__ == "__main__":
    main()
