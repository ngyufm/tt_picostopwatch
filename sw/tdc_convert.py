#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""
Convert tt_um_ngyufm_stopwatch readings into picoseconds.

The chip gives you raw counts; this script does the physics:

  1. CAL mode: each ring free-runs for W = 2^16 clk cycles.
         T_slow = W / f_clk / N_slow_cal        T_fast = W / f_clk / N_fast_cal
     Resolution (one LSB) is D = T_slow - T_fast.

  2. TDC mode: START starts the slow ring, STOP the fast ring. When the fast
     edge overtakes the slow edge the chip reports N_fast laps and N_slow laps:
         t_stop - t_start = N_slow*T_slow - N_fast*T_fast - offset

     `offset` is the fixed difference between the START and STOP paths
     (pins, edge-capture flops, ring start-up). Measure it once by driving
     START and STOP from the same edge and pass it with --offset-ps.

"Precise, not accurate": the LSB is tens of ps, but the absolute scale is
only as good as your clk frequency, and the offset must be calibrated.

Readout byte map (ui_in[7:5] selects which byte appears on uo_out):
  0..2  fast counter [7:0] [15:8] [23:16]  (TDC: laps L/H, CAL: fast cycles)
  3..5  slow counter [7:0] [15:8] [23:16]  (TDC: slow laps, CAL: slow cycles)
  6     status
  7     id  = 0xA0 | cal_run<<2 | trim

Examples:
  # 8 raw bytes (byte 0 first), hex or decimal
  python sw/tdc_convert.py --cal "12 9e 03 c9 89 03 c1 a0" --tdc "1f 00 00 24 00 00 93 a0"

  # or plain numbers
  python sw/tdc_convert.py --cal-fast 237847 --cal-slow 235465 --laps 31 --slow-laps 36
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

CAL_WINDOW_CYCLES = 1 << 16
DEFAULT_CLK_HZ = 50_000_000

STATUS_BITS = [
    "done",        # 0
    "hit",         # 1  catch-up detected -> valid measurement
    "ovf_fast",    # 2  fast ring never caught up (trim too fine / rings swapped?)
    "ovf_slow",    # 3  interval longer than 2^23 slow laps
    "start_seen",  # 4
    "stop_seen",   # 5
    "cal_mode",    # 6
    "armed",       # 7
]


@dataclass
class Readout:
    """The eight readout bytes, decoded."""

    fast: int
    slow: int
    status: int
    id: int

    @classmethod
    def from_bytes(cls, b: Sequence[int]) -> "Readout":
        if len(b) != 8:
            raise ValueError(f"expected 8 bytes, got {len(b)}")
        if any(not 0 <= x <= 255 for x in b):
            raise ValueError("bytes must be 0..255")
        return cls(
            fast=b[0] | (b[1] << 8) | (b[2] << 16),
            slow=b[3] | (b[4] << 8) | (b[5] << 16),
            status=b[6],
            id=b[7],
        )

    def flag(self, name: str) -> bool:
        return bool(self.status >> STATUS_BITS.index(name) & 1)

    @property
    def trim(self) -> int:
        return self.id & 3

    def flags(self) -> str:
        return ",".join(n for i, n in enumerate(STATUS_BITS) if self.status >> i & 1) or "-"


@dataclass
class Calibration:
    t_slow_ps: float
    t_fast_ps: float

    @property
    def lsb_ps(self) -> float:
        """Resolution: how much the fast edge gains per lap."""
        return self.t_slow_ps - self.t_fast_ps

    @property
    def max_laps(self) -> float:
        """Laps needed for the worst-case catch-up (one full slow period)."""
        return self.t_slow_ps / self.lsb_ps if self.lsb_ps > 0 else float("inf")


def calibrate(n_slow: int, n_fast: int, clk_hz: float = DEFAULT_CLK_HZ,
              window_cycles: int = CAL_WINDOW_CYCLES) -> Calibration:
    """Ring periods from CAL-mode cycle counts."""
    if n_slow <= 0 or n_fast <= 0:
        raise ValueError("calibration counts must be > 0 (did the rings run?)")
    window_ps = window_cycles / clk_hz * 1e12
    return Calibration(t_slow_ps=window_ps / n_slow, t_fast_ps=window_ps / n_fast)


def check_calibration(cal: Calibration, inverted: bool = False) -> None:
    """Raise ValueError if this trim combination cannot measure in this mode.

    Normal mode needs the 'fast' ring to really be faster (LSB = Ts - Tf > 0).
    If it is slower, the phase detector fires on the slow ring's falling edge
    instead; that is only a valid measurement with the INV bit set (TRIMF[2],
    which stops the rings at that edge). Inverted mode needs LSB < 0.
    The interval formula is the same in both modes; the resolution is |LSB|
    and the zero-offset calibration must be done in the same mode.
    """
    if not inverted and cal.lsb_ps <= 0:
        raise ValueError(
            f"LSB = {cal.lsb_ps:.1f} ps: the fast ring is not faster than the slow ring at this "
            "trim combination - increase TRIM, decrease TRIMF, or set INV (TRIMF[2])")
    if inverted and cal.lsb_ps >= 0:
        raise ValueError(f"LSB = {cal.lsb_ps:.1f} ps: INV mode needs the fast ring to be the slower one")


def interval_ps(n_slow: int, n_fast: int, cal: Calibration, offset_ps: float = 0.0) -> float:
    """START->STOP interval from TDC-mode lap counts."""
    return n_slow * cal.t_slow_ps - n_fast * cal.t_fast_ps - offset_ps


def _parse_bytes(text: str) -> list[int]:
    out = []
    for tok in text.replace(",", " ").split():
        out.append(int(tok, 0) if tok.lower().startswith(("0x", "0b")) else int(tok, 16))
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--clk-hz", type=float, default=DEFAULT_CLK_HZ, help="clk frequency (default 50e6)")
    p.add_argument("--window", type=int, default=CAL_WINDOW_CYCLES, help="calibration window in clk cycles")
    p.add_argument("--cal", help="8 CAL-mode readout bytes (hex), byte 0 first")
    p.add_argument("--tdc", action="append", default=[], help="8 TDC-mode readout bytes (hex); may repeat")
    p.add_argument("--cal-fast", type=int, help="CAL fast-ring cycle count")
    p.add_argument("--cal-slow", type=int, help="CAL slow-ring cycle count")
    p.add_argument("--laps", type=int, help="TDC fast laps (bytes 0-2)")
    p.add_argument("--slow-laps", type=int, help="TDC slow laps (bytes 3-5)")
    p.add_argument("--offset-ps", type=float, default=0.0, help="zero offset to subtract (from a START=STOP run)")
    a = p.parse_args(argv)

    if a.cal:
        c = Readout.from_bytes(_parse_bytes(a.cal))
        if not c.flag("cal_mode") or not c.flag("done"):
            print(f"warning: CAL readout status = {c.flags()} (expected cal_mode,done)", file=sys.stderr)
        n_slow, n_fast = c.slow, c.fast
    elif a.cal_fast is not None and a.cal_slow is not None:
        n_slow, n_fast = a.cal_slow, a.cal_fast
    else:
        p.error("need --cal or both --cal-fast and --cal-slow")

    cal = calibrate(n_slow, n_fast, a.clk_hz, a.window)
    print(f"T_slow = {cal.t_slow_ps:9.2f} ps  ({1e6 / cal.t_slow_ps:7.2f} MHz)")
    print(f"T_fast = {cal.t_fast_ps:9.2f} ps  ({1e6 / cal.t_fast_ps:7.2f} MHz)")
    print(f"LSB    = {cal.lsb_ps:9.2f} ps  ({100 * cal.lsb_ps / cal.t_slow_ps:.2f} % difference, "
          f"<= {cal.max_laps:.0f} laps per period)")
    try:
        check_calibration(cal)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    readings = [Readout.from_bytes(_parse_bytes(t)) for t in a.tdc]
    if a.laps is not None:
        readings.append(Readout(fast=a.laps, slow=a.slow_laps if a.slow_laps is not None else a.laps,
                                status=0b10, id=0))
    for r in readings:
        if a.tdc and not r.flag("hit"):
            print(f"Nf={r.fast:6d} Ns={r.slow:6d}  INVALID (status {r.flags()})")
            continue
        t = interval_ps(r.slow, r.fast, cal, a.offset_ps)
        print(f"Nf={r.fast:6d} Ns={r.slow:6d}  ->  {t:10.1f} ps  (+/- {cal.lsb_ps / 2:.1f} ps quantisation)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
