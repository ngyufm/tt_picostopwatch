# SPDX-FileCopyrightText: © 2026 ngyufm
# SPDX-License-Identifier: Apache-2.0
"""
cocotb tests for tt_um_ngyufm_stopwatch.

RTL simulation uses test/gf180_cells_sim.v (cell models with realistic
delays), so the ring oscillators really oscillate and we can check the TDC
end to end: calibrate, measure known intervals, convert to ps with
sw/tdc_convert.py and compare with the interval we applied.

Gate-level simulation (GATES=yes) uses the PDK's zero-delay cell models. An
enabled ring would oscillate in zero time and hang the simulator, so in GL
mode only the tests that never start a ring are run.
"""

import os
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, Edge, First, Timer
from cocotb.utils import get_sim_time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "sw"))
import tdc_convert as tc  # noqa: E402

GL = os.environ.get("GATES") == "yes"
CLK_PERIOD_NS = 20
CLK_HZ = 1e9 / CLK_PERIOD_NS

# Status bits (byte 6)
ST_DONE, ST_HIT, ST_OVF_FAST, ST_OVF_SLOW, ST_START, ST_STOP, ST_CAL, ST_ARMED = range(8)

# Ring periods implied by the delays in gf180_cells_sim.v (sum of rise+fall
# delays round each loop)
T_FAST_NS = 5.447
T_SLOW_EXTRA_NS = [0.052, 0.147, 0.308, 0.447]


class Pins:
    """Shadow copy of ui_in / uio_in so tests can change one field at a time."""

    def __init__(self, dut):
        self.dut = dut
        self.start = 0
        self.stop = 0
        self.arm = 1
        self.trim = 0
        self.sel = 0
        self.cal = 0
        self.cs_n = 1
        self.sck = 0
        self.mosi = 0

    def apply(self):
        self.dut.ui_in.value = (
            (self.start & 1)
            | (self.stop & 1) << 1
            | (self.arm & 1) << 2
            | (self.trim & 3) << 3
            | (self.sel & 7) << 5
        )
        self.dut.uio_in.value = (
            (self.cal & 1) << 1
            | (self.cs_n & 1) << 2
            | (self.sck & 1) << 3
            | (self.mosi & 1) << 4
        )


async def reset(dut, trim=0, cal=0):
    clock = Clock(dut.clk, CLK_PERIOD_NS, unit="ns")
    cocotb.start_soon(clock.start())
    pins = Pins(dut)
    pins.trim, pins.cal = trim, cal
    dut.ena.value = 1
    pins.apply()
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 5)
    return pins


async def read_byte(dut, pins, sel):
    pins.sel = sel
    pins.apply()
    await ClockCycles(dut.clk, 2)  # uo_out is registered: SEL -> flop -> pin
    await Timer(1, unit="ns")
    return int(dut.uo_out.value)


async def read_all(dut, pins):
    return [await read_byte(dut, pins, s) for s in range(8)]


def done(dut):
    return int(dut.uio_out.value) & 1


async def arm(dut, pins):
    """Pulse ARM (clear), then release it (armed)."""
    pins.start = pins.stop = 0
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    pins.arm = 0
    pins.apply()
    await ClockCycles(dut.clk, 5)  # 2 sync flops + 1 register, plus margin


SPI_HALF_NS = 120  # SCK half period: 4.17 MHz = clk/12, the documented maximum

# SPI register addresses
R_CFG, R_MON, R_SNS = 0x00, 0x01, 0x02
R_VERSION, R_READOUT = 0x07, 0x08


async def spi_xfer(dut, pins, out_bytes):
    """One CS_n-framed SPI mode-0 transfer; returns the bytes seen on MISO."""
    pins.sck = 0
    pins.cs_n = 0
    pins.apply()
    await Timer(SPI_HALF_NS + 7, unit="ns")  # deliberately not clk-aligned
    got = []
    for b in out_bytes:
        v = 0
        for i in range(7, -1, -1):
            pins.mosi = (b >> i) & 1
            pins.apply()
            await Timer(SPI_HALF_NS, unit="ns")
            v = (v << 1) | ((int(dut.uio_out.value) >> 5) & 1)  # sample MISO at rising edge
            pins.sck = 1
            pins.apply()
            await Timer(SPI_HALF_NS, unit="ns")
            pins.sck = 0
            pins.apply()
        got.append(v)
    await Timer(SPI_HALF_NS, unit="ns")
    pins.cs_n = 1
    pins.apply()
    await Timer(SPI_HALF_NS, unit="ns")
    return got


async def spi_write(dut, pins, addr, data):
    await spi_xfer(dut, pins, [addr & 0x7F] + list(data))


async def spi_read(dut, pins, addr, n):
    return (await spi_xfer(dut, pins, [0x80 | addr] + [0] * n))[1:]


def le(bs):
    return sum(b << (8 * i) for i, b in enumerate(bs))


async def wait_done(dut, max_cycles):
    for _ in range(max_cycles):
        if done(dut):
            return True
        await ClockCycles(dut.clk, 1)
    return bool(done(dut))


async def calibrate(dut, pins, trim):
    """Run one CAL-mode window and return (Readout, Calibration)."""
    pins.trim, pins.cal = trim, 1
    await arm(dut, pins)
    assert await wait_done(dut, (1 << 16) + 200), "CAL mode never asserted DONE"
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    pins.cal = 0
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    return r, tc.calibrate(r.slow, r.fast, CLK_HZ)


async def measure(dut, pins, delta_ps, max_cycles=2000):
    """Apply START, then STOP delta_ps later, and return the Readout."""
    pins.cal = 0
    await arm(dut, pins)
    await Timer(3217, unit="ps")  # START deliberately not aligned to clk
    first, second = ("start", "stop") if delta_ps >= 0 else ("stop", "start")
    setattr(pins, first, 1)
    pins.apply()
    if delta_ps:
        await Timer(abs(delta_ps), unit="ps")
    setattr(pins, second, 1)
    pins.apply()
    assert await wait_done(dut, max_cycles), f"no DONE for delta={delta_ps} ps"
    return tc.Readout.from_bytes(await read_all(dut, pins))


# ----------------------------------------------------------------------------
# Tests that never start a ring: run in RTL *and* gate-level simulation
# ----------------------------------------------------------------------------


@cocotb.test()
async def test_reset_pins_and_idle_readout(dut):
    """After reset: correct uio_oe, DONE low, counters zero, id byte, ARM handshake."""
    pins = await reset(dut, trim=2)

    assert int(dut.uio_oe.value) == 0b0110_0001, "outputs: uio[0] DONE, uio[5] MISO, uio[6] MON"
    assert done(dut) == 0

    b = await read_all(dut, pins)
    dut._log.info("readout while ARM=1: " + " ".join(f"{x:02x}" for x in b))
    assert b[0:6] == [0] * 6, "counters must be cleared"
    assert b[6] & (1 << ST_ARMED) == 0, "ARM held high -> not armed"
    assert b[7] == 0xA0 | 2, "id byte = 0xA0 | trim"

    # Release ARM: the synchronised 'armed' bit must follow, DONE stays low
    pins.arm = 0
    pins.apply()
    await ClockCycles(dut.clk, 5)
    st = await read_byte(dut, pins, 6)
    assert st & (1 << ST_ARMED), "armed bit should be set after ARM goes low"
    assert st & ((1 << ST_START) | (1 << ST_STOP) | (1 << ST_DONE)) == 0
    assert done(dut) == 0

    # Change trim: id byte follows the pins combinationally
    for t in range(4):
        pins.trim = t
        assert await read_byte(dut, pins, 7) == 0xA0 | t


# ----------------------------------------------------------------------------
# Tests that run the rings: RTL only
# ----------------------------------------------------------------------------


@cocotb.test(skip=GL)
async def test_calibration(dut):
    """CAL mode counts each ring for exactly 2^16 clk cycles."""
    pins = await reset(dut)
    window_ns = (1 << 16) * CLK_PERIOD_NS

    for trim in (0, 3):
        r, cal = await calibrate(dut, pins, trim)
        dut._log.info(
            f"trim {trim}: fast={r.fast} slow={r.slow} status={r.flags()} -> "
            f"Tf={cal.t_fast_ps:.1f} ps Ts={cal.t_slow_ps:.1f} ps LSB={cal.lsb_ps:.1f} ps"
        )
        assert r.flag("cal_mode") and r.flag("done")
        assert not r.flag("hit"), "phase detector must be disabled in CAL mode"
        assert r.trim == trim

        exp_fast = window_ns / T_FAST_NS
        exp_slow = window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[trim])
        assert abs(r.fast - exp_fast) <= 3, f"fast count {r.fast}, expected ~{exp_fast:.0f}"
        assert abs(r.slow - exp_slow) <= 3, f"slow count {r.slow}, expected ~{exp_slow:.0f}"
        assert abs(cal.lsb_ps - 1000 * T_SLOW_EXTRA_NS[trim]) < 2.0


@cocotb.test(skip=GL)
async def test_tdc_measurements(dut):
    """Measure known START->STOP intervals; result must be within 1 LSB."""
    pins = await reset(dut)

    for trim, deltas_ps in [
        (1, [0, 400, 1234, 2999, 5000, 7777, 25_000, 123_456, -1500]),
        (0, [0, 100, 1500, 3333, 47_000]),
    ]:
        _, cal = await calibrate(dut, pins, trim)
        dut._log.info(f"trim {trim}: Ts={cal.t_slow_ps:.1f} Tf={cal.t_fast_ps:.1f} LSB={cal.lsb_ps:.1f} ps")
        pins.trim = trim

        # Zero-offset calibration: START and STOP from the same edge
        offset = None
        for delta in deltas_ps:
            r = await measure(dut, pins, delta)
            assert r.flag("hit") and r.flag("done"), f"bad status {r.flags()}"
            assert not (r.flag("ovf_fast") or r.flag("ovf_slow"))
            raw = tc.interval_ps(r.slow, r.fast, cal)
            if offset is None:
                assert delta == 0
                offset = raw
            est = raw - offset
            err = est - delta
            dut._log.info(
                f"  delta={delta:7d} ps  Nf={r.fast:4d} Ns={r.slow:5d}  est={est:10.1f} ps  err={err:7.1f} ps"
            )
            assert abs(err) <= 1.05 * cal.lsb_ps + 1, f"error {err:.1f} ps > 1 LSB ({cal.lsb_ps:.1f} ps)"

            # ARM must clear everything again
            await arm(dut, pins)
            assert (await read_all(dut, pins))[0:6] == [0] * 6
            assert done(dut) == 0


@cocotb.test(skip=GL)
async def test_resolution_steps(dut):
    """Sweep the interval in sub-LSB steps: the result must be monotonic and
    move in steps of one LSB."""
    pins = await reset(dut)
    trim = 1
    _, cal = await calibrate(dut, pins, trim)
    pins.trim = trim
    results = []
    for delta in range(2000, 2000 + int(4 * cal.lsb_ps), 20):
        r = await measure(dut, pins, delta)
        results.append((delta, tc.interval_ps(r.slow, r.fast, cal)))
    ests = [e for _, e in results]
    assert all(b >= a - 0.5 for a, b in zip(ests, ests[1:])), "TDC output must be monotonic"
    steps = sorted({round(b - a, 1) for a, b in zip(ests, ests[1:]) if abs(b - a) > 0.5})
    dut._log.info(f"distinct output steps: {steps} ps (LSB {cal.lsb_ps:.1f} ps)")
    assert steps and all(abs(s - cal.lsb_ps) < 2 for s in steps)


@cocotb.test(skip=GL)
async def test_stop_without_start_overflows(dut):
    """STOP without START: the fast ring can never catch the (stopped) slow
    ring, so after 4096 laps the chip must give up with ovf_fast + DONE."""
    pins = await reset(dut, trim=1)
    await arm(dut, pins)
    pins.stop = 1
    pins.apply()
    assert await wait_done(dut, 3000), "overflow should end the measurement"
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    dut._log.info(f"fast={r.fast} slow={r.slow} status={r.flags()}")
    assert r.flag("ovf_fast") and not r.flag("hit")
    assert r.flag("stop_seen") and not r.flag("start_seen")
    assert r.fast == 4096 and r.slow == 0


@cocotb.test(skip=GL)
async def test_start_only_keeps_running_until_arm(dut):
    """START without STOP: slow ring runs, no DONE; ARM clears it."""
    pins = await reset(dut, trim=0)
    await arm(dut, pins)
    pins.start = 1
    pins.apply()
    await ClockCycles(dut.clk, 50)
    assert done(dut) == 0
    st = await read_byte(dut, pins, 6)
    assert st & (1 << ST_START) and not st & (1 << ST_STOP)
    slow_l = await read_byte(dut, pins, 3)
    assert slow_l != 0, "slow ring should be counting"
    await arm(dut, pins)
    b = await read_all(dut, pins)
    assert b[0:6] == [0] * 6 and not b[6] & (1 << ST_START)


# ----------------------------------------------------------------------------
# Add-ons: SPI registers, CAL window length, sensor rings, ring monitor
# ----------------------------------------------------------------------------

T_SNS_NS = [3.562, 7.138, 7.082, 5.682]  # sensor ring periods in gf180_cells_sim.v


@cocotb.test()
async def test_spi_registers(dut):
    """Reset values, write/readback, auto-increment, trim override, version."""
    pins = await reset(dut, trim=1)
    assert await spi_read(dut, pins, R_CFG, 3) == [0x60, 0x00, 0x04], "reset values"
    assert await spi_read(dut, pins, R_VERSION, 1) == [0x02]
    assert (int(dut.uio_out.value) >> 6) & 1 == 0, "monitor off after reset"

    # parallel readout mirror: id byte follows the trim pins while TRIM_SRC = 0
    assert await spi_read(dut, pins, R_READOUT + 7, 1) == [0xA0 | 1]

    # multi-byte write with auto-increment, then read back
    await spi_write(dut, pins, R_CFG, [0x56, 0x00, 0x0B])  # TRIM_SPI=2, TRIM_SRC=1, CALW=5
    assert await spi_read(dut, pins, R_CFG, 3) == [0x56, 0x00, 0x0B]

    # TRIM_SRC=1, TRIM_SPI=2 overrides the pins (pins still say 1)
    assert await read_byte(dut, pins, 7) == 0xA0 | 2
    assert await spi_read(dut, pins, R_READOUT + 7, 1) == [0xA0 | 2]

    # back to pin trim
    await spi_write(dut, pins, R_CFG, [0x60])
    assert await read_byte(dut, pins, 7) == 0xA0 | 1

    # a frame aborted half-way through a byte must not write anything
    pins.cs_n = 0
    pins.apply()
    await Timer(300, unit="ns")
    for bit in (0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1):  # cmd "write 0x00" + 3 data bits
        pins.mosi = bit
        pins.apply()
        await Timer(SPI_HALF_NS, unit="ns")
        pins.sck = 1
        pins.apply()
        await Timer(SPI_HALF_NS, unit="ns")
        pins.sck = 0
        pins.apply()
    pins.cs_n = 1
    pins.apply()
    await Timer(300, unit="ns")
    assert await spi_read(dut, pins, R_CFG, 1) == [0x60]


@cocotb.test(skip=GL)
async def test_spi_cal_window_and_sensor_rings(dut):
    """CAL started from SPI with a 2^10 window. Normal CAL counts the TDC
    rings; sensor-CAL (SNS_EN) counts sensor rings A and B instead."""
    pins = await reset(dut, trim=0)
    window_ns = (1 << 10) * CLK_PERIOD_NS

    async def run_cal():
        await arm(dut, pins)  # CAL pin stays 0: CAL comes from SPI
        assert await wait_done(dut, (1 << 10) + 100), "no DONE in SPI-started CAL"
        par = tc.Readout.from_bytes(await read_all(dut, pins))
        ser = tc.Readout.from_bytes(await spi_read(dut, pins, R_READOUT, 8))
        assert par == ser, "SPI readout must match the parallel readout"
        return par

    await spi_write(dut, pins, R_CFG, [0x08])  # CALW=0 -> 2^10, CAL_SPI=1, pin trim
    r = await run_cal()
    dut._log.info(f"TDC CAL 2^10: fast={r.fast} slow={r.slow} id={r.id:02x}")
    assert r.flag("cal_mode") and r.flag("done") and not r.id & 0x08
    assert abs(r.fast - window_ns / T_FAST_NS) <= 3
    assert abs(r.slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[0])) <= 3

    for a, b in [(0, 1), (2, 3), (1, 1)]:
        await spi_write(dut, pins, R_SNS, [0x10 | b << 2 | a])
        r = await run_cal()
        exp_a, exp_b = window_ns / T_SNS_NS[a], window_ns / T_SNS_NS[b]
        dut._log.info(f"sensor CAL A={a} B={b}: A={r.fast} (~{exp_a:.0f}) B={r.slow} (~{exp_b:.0f}) id={r.id:02x}")
        assert r.flag("cal_mode") and r.flag("done") and r.id & 0x08, "id bit 3 = sensor mode"
        assert abs(r.fast - exp_a) <= 3 and abs(r.slow - exp_b) <= 3

    # back to defaults: plain CAL from the pin again counts the TDC rings with 2^16
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_CFG, [0x60, 0x00, 0x04])
    assert await spi_read(dut, pins, R_CFG, 3) == [0x60, 0x00, 0x04]


@cocotb.test(skip=GL)
async def test_ring_monitor(dut):
    """MON output = selected ring / 2^(MON_DIV+1)."""
    pins = await reset(dut)

    async def mon_period_ns(n_edges=6):
        t_edges = []
        last = (int(dut.uio_out.value) >> 6) & 1
        t0 = get_sim_time("ns")
        while len(t_edges) < n_edges and get_sim_time("ns") - t0 < 20000:
            await First(Edge(dut.uio_out), Timer(1000, unit="ns"))
            v = (int(dut.uio_out.value) >> 6) & 1
            if v and not last:
                t_edges.append(get_sim_time("ps") / 1000)
            last = v
        assert len(t_edges) == n_edges, "monitor output not toggling"
        return (t_edges[-1] - t_edges[0]) / (n_edges - 1)

    for ring, div in [(0, 3), (1, 2), (3, 0)]:
        await spi_write(dut, pins, R_MON, [div << 4 | (4 + ring)])
        p = await mon_period_ns()
        exp = T_SNS_NS[ring] * (1 << (div + 1))
        dut._log.info(f"monitor sensor ring {ring} /2^{div + 1}: {p:.3f} ns (expected {exp:.3f})")
        assert abs(p - exp) < 0.05 * exp

    # TDC fast ring, seen while a CAL window runs
    await spi_write(dut, pins, R_MON, [1 << 4 | 1])
    pins.cal = 1
    await arm(dut, pins)
    p = await mon_period_ns()
    exp = T_FAST_NS * 4
    dut._log.info(f"monitor TDC fast ring /4: {p:.3f} ns (expected {exp:.3f})")
    assert abs(p - exp) < 0.05 * exp
    pins.arm = 1
    pins.cal = 0
    pins.apply()

    await spi_write(dut, pins, R_MON, [0x00])
    await ClockCycles(dut.clk, 5)
    assert (int(dut.uio_out.value) >> 6) & 1 == 0
