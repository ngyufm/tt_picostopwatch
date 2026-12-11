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
from cocotb.triggers import ClockCycles, Edge, First, RisingEdge, Timer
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
T_SLOW_EXTRA_NS = [0.052, 0.147, 0.308, 0.447]  # slow ring branch: nand2, nor2, nor3, nor4
T_FAST_EXTRA_NS = [0.0, 0.052, 0.147, 0.308]  # fast ring branch (TRIMF): inv, nand2, nor2, nor3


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
R_CFG, R_MON, R_SNS, R_TXC, R_BLANK, R_TRIMF = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
R_VERSION, R_READOUT, R_COARSE = 0x07, 0x08, 0x10
VERSION = 0x03
REG_RESET = [0x60, 0x00, 0x04, 0x00, 0x00, 0x00]

# status2 bits (SPI 0x13)
ST2_OVF, ST2_STOP_S, ST2_START_S, ST2_STOP_EN, ST2_TX, ST2_MODE_TX = 2, 3, 4, 5, 6, 7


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

    assert int(dut.uio_oe.value) == 0b0110_0001, "outputs: uio[0] DONE, uio[5] MISO, uio[6] MON (uio[7] TX off)"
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
    assert await spi_read(dut, pins, R_CFG, 6) == REG_RESET, "reset values"
    assert await spi_read(dut, pins, R_VERSION, 1) == [VERSION]
    assert (int(dut.uio_out.value) >> 6) & 1 == 0, "monitor off after reset"
    assert await spi_read(dut, pins, R_COARSE, 5) == [0, 0, 0, 0, 1 << ST2_STOP_EN], "idle; BLANK=0 -> STOP enabled"
    assert await spi_read(dut, pins, 0x06, 1) == [0], "unused addresses read 0"
    await spi_write(dut, pins, R_TRIMF, [0xFF])
    assert await spi_read(dut, pins, R_TRIMF, 1) == [0x07], "TRIMF has 3 bits"
    await spi_write(dut, pins, R_TRIMF, [0x00])
    assert await spi_read(dut, pins, 0x15, 1) == [0]

    # TX output: uio[7] is an output only while TX_EN = 1; idle level = TX_POL
    await spi_write(dut, pins, R_TXC, [0x01])
    assert int(dut.uio_oe.value) == 0b1110_0001
    assert int(dut.tx_o.value) == 0
    await spi_write(dut, pins, R_TXC, [0xA7, 0x5C])  # TX_W=10, unit 1, POL=1, EN; BLANK=0x5C
    assert await spi_read(dut, pins, R_TXC, 2) == [0xA7, 0x5C]
    assert int(dut.tx_o.value) == 1, "TX_POL=1 -> idle high"
    await spi_write(dut, pins, R_TXC, [0x00, 0x00])
    assert int(dut.uio_oe.value) == 0b0110_0001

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
    await spi_write(dut, pins, R_CFG, REG_RESET)
    assert await spi_read(dut, pins, R_CFG, 6) == REG_RESET


@cocotb.test(skip=GL)
async def test_ring_monitor(dut):
    """MON output = selected ring / 2^(MON_DIV+1), every source, MON_DIV
    clamped at 9 (/1024); sources 0 and 3 are off."""
    pins = await reset(dut, trim=2)

    async def mon_period_ns(n_edges=6, timeout_ns=20000):
        t_edges = []
        last = (int(dut.uio_out.value) >> 6) & 1
        t0 = get_sim_time("ns")
        while len(t_edges) < n_edges and get_sim_time("ns") - t0 < timeout_ns:
            await First(Edge(dut.uio_out), Timer(1000, unit="ns"))
            v = (int(dut.uio_out.value) >> 6) & 1
            if v and not last:
                t_edges.append(get_sim_time("ps") / 1000)
            last = v
        assert len(t_edges) == n_edges, "monitor output not toggling"
        return (t_edges[-1] - t_edges[0]) / (n_edges - 1)

    for ring, div in [(0, 3), (1, 2), (2, 1), (3, 0), (0, 9), (2, 15)]:
        await spi_write(dut, pins, R_MON, [div << 4 | (4 + ring)])
        assert await spi_read(dut, pins, R_MON, 1) == [min(div, 9) << 4 | (4 + ring)], "MON_DIV stored clamped"
        exp = T_SNS_NS[ring] * (1 << (min(div, 9) + 1))
        p = await mon_period_ns(n_edges=4 if div > 5 else 6, timeout_ns=6 * exp + 2000)
        dut._log.info(f"monitor sensor ring {ring} MON_DIV={div:2d}: {p:.3f} ns (expected {exp:.3f})")
        assert abs(p - exp) < 0.05 * exp

    # TDC rings, seen while a CAL window runs (trim 2)
    for src, t_ring in [(1, T_FAST_NS), (2, T_FAST_NS + T_SLOW_EXTRA_NS[2])]:
        await spi_write(dut, pins, R_MON, [1 << 4 | src])
        pins.cal = 1
        await arm(dut, pins)
        p = await mon_period_ns()
        exp = t_ring * 4
        dut._log.info(f"monitor TDC {'fast' if src == 1 else 'slow'} ring /4: {p:.3f} ns (expected {exp:.3f})")
        assert abs(p - exp) < 0.05 * exp
        pins.arm = 1
        pins.cal = 0
        pins.apply()

    # sources 0 (off) and 3 (unused) never toggle, even with a ring running
    for src in (0, 3):
        await spi_write(dut, pins, R_MON, [0 << 4 | src])
        pins.cal = 1
        await arm(dut, pins)
        await ClockCycles(dut.clk, 3)
        seen = []
        t0 = get_sim_time("ns")
        while get_sim_time("ns") - t0 < 3000:
            await First(Edge(dut.uio_out), Timer(500, unit="ns"))
            seen.append((int(dut.uio_out.value) >> 6) & 1)
        assert not any(seen), f"MON_SRC={src} must keep uio[6] low"
        pins.arm = 1
        pins.cal = 0
        pins.apply()

    await spi_write(dut, pins, R_MON, [0x00])
    await ClockCycles(dut.clk, 5)
    assert (int(dut.uio_out.value) >> 6) & 1 == 0


# ----------------------------------------------------------------------------
# Coarse counter, pulse/echo (TX) mode, STOP blanking, mode latching, ARM abort
# ----------------------------------------------------------------------------

T_CLK_PS = CLK_PERIOD_NS * 1000


async def read_coarse(dut, pins):
    """Coarse counter (SPI 0x10..0x13, 32 bits) and status2 (0x14)."""
    b = await spi_read(dut, pins, R_COARSE, 5)
    return le(b[:4]), b[4]


async def wait_done_long(dut, max_ns, chunk_ns=10_000):
    """Wait for DONE without a Python wakeup every clk cycle."""
    t0 = get_sim_time("ns")
    while not done(dut):
        if get_sim_time("ns") - t0 > max_ns:
            return False
        await First(RisingEdge(dut.done_o), Timer(chunk_ns, unit="ns"))
    return True


async def stop_pulses(pins, times_ps, width_ps=40_000):
    """Pulse STOP high for width_ps at each time (ps, relative to now)."""
    t = 0
    for at in sorted(times_ps):
        assert at > t, "STOP pulses overlap"
        await Timer(at - t, unit="ps")
        pins.stop = 1
        pins.apply()
        await Timer(width_ps, unit="ps")
        pins.stop = 0
        pins.apply()
        t = at + width_ps


async def tx_run(dut, pins, echoes_ps, tx_w, blank_unit=0, blank=0, pol=0, max_ns=200_000):
    """Pulse/echo measurement: the chip sends its TX pulse, the testbench
    answers with STOP pulses echoes_ps after the TX edge. Returns
    (readout, coarse, status2, list of (time_ps, active) TX edges)."""
    pins.start = pins.stop = 0
    pins.cal = 0
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_TXC, [tx_w << 4 | blank_unit << 2 | pol << 1 | 1, blank])
    await ClockCycles(dut.clk, 5)
    assert int(dut.tx_o.value) == pol, "TX idle level = TX_POL"
    assert (int(dut.uio_oe.value) >> 7) & 1, "uio[7] must be an output in TX mode"

    edges = []

    async def watch():
        while True:
            await Edge(dut.tx_o)
            edges.append((get_sim_time("ps"), int(dut.tx_o.value) ^ pol))

    async def echo():
        while True:
            await Edge(dut.tx_o)
            if int(dut.tx_o.value) ^ pol:
                break
        await stop_pulses(pins, echoes_ps)

    tw = cocotb.start_soon(watch())
    te = cocotb.start_soon(echo())
    pins.arm = 0
    pins.apply()
    ok = await wait_done_long(dut, max_ns)
    await ClockCycles(dut.clk, 5)
    te.cancel()
    tw.cancel()
    assert ok, f"no DONE in TX mode (echoes {echoes_ps})"
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    coarse, st2 = await read_coarse(dut, pins)
    return r, coarse, st2, edges


async def tdc_offset(dut, pins, cal):
    """Raw TDC result for START and STOP on the same edge (the fixed offset)."""
    r = await measure(dut, pins, 0)
    assert r.flag("hit")
    return tc.interval_ps(r.slow, r.fast, cal)


def tdc_tol_ps(cal, interval_ps):
    # 1 LSB + 1 ps, plus 10 ppm of the interval for the period calibration
    # (counts in a 2^16 window are quantised to ~4 ppm)
    return 1.05 * cal.lsb_ps + 1 + 10e-6 * abs(interval_ps)


@cocotb.test(skip=GL)
async def test_arm_aborts_cal(dut):
    """ARM in the middle of a CAL window: everything clears, rings stop, no
    DONE. The next CAL then runs a full, correct window, and a TDC measurement
    after it works too."""
    pins = await reset(dut, trim=2)
    pins.cal = 1
    await arm(dut, pins)
    await ClockCycles(dut.clk, 5000)
    assert done(dut) == 0
    id_b = await read_byte(dut, pins, 7)
    assert id_b & 0x04, "cal_run (id bit 2) must be high inside the window"
    mid = tc.Readout.from_bytes(await spi_read(dut, pins, R_READOUT, 8))
    coarse, _ = await read_coarse(dut, pins)
    dut._log.info(f"mid-window: fast={mid.fast} slow={mid.slow} window counter={coarse}")
    assert mid.fast > 10_000 and mid.slow > 10_000 and 5000 < coarse < 1 << 16

    # abort
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    b = await read_all(dut, pins)
    assert b[0:6] == [0] * 6, "counters must clear on ARM"
    assert not b[6] & (1 << ST_DONE) and not b[7] & 0x04, "no DONE, cal_run low"
    assert done(dut) == 0
    assert (await read_coarse(dut, pins))[0] == 0
    await ClockCycles(dut.clk, 200)
    assert (await read_all(dut, pins))[0:6] == [0] * 6, "rings must stay stopped"

    # a fresh CAL is complete and exact
    pins.arm = 0
    pins.apply()
    assert await wait_done(dut, (1 << 16) + 200)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    coarse, _ = await read_coarse(dut, pins)
    window_ns = (1 << 16) * CLK_PERIOD_NS
    dut._log.info(f"re-CAL: fast={r.fast} slow={r.slow} window counter={coarse}")
    assert r.flag("cal_mode") and r.flag("done")
    assert abs(r.fast - window_ns / T_FAST_NS) <= 3
    assert abs(r.slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[2])) <= 3
    assert coarse == (1 << 16) + 16, "window counter stops 16 cycles after the window"
    cal = tc.calibrate(r.slow, r.fast, CLK_HZ)

    # abort a second CAL right at the start, then go straight to TDC mode
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    pins.arm = 0
    pins.apply()
    await ClockCycles(dut.clk, 3)
    pins.arm = 1
    pins.cal = 0
    pins.apply()
    await ClockCycles(dut.clk, 5)
    assert (await read_all(dut, pins))[0:6] == [0] * 6
    off = await tdc_offset(dut, pins, cal)
    r = await measure(dut, pins, 2345)
    est = tc.interval_ps(r.slow, r.fast, cal) - off
    dut._log.info(f"TDC after aborted CAL: 2345 ps -> {est:.1f} ps")
    assert r.flag("hit") and abs(est - 2345) <= tdc_tol_ps(cal, 2345)


@cocotb.test(skip=GL)
async def test_coarse_counter(dut):
    """Nutt-style coarse counter: clk cycles from START to STOP agree with the
    interval (+-1 clk) and with the Vernier result."""
    pins = await reset(dut, trim=1)
    _, cal = await calibrate(dut, pins, 1)
    pins.trim = 1
    off = await tdc_offset(dut, pins, cal)

    for delta_ps in [5_000, 1_000_000, 10_000_300, 123_456_789]:
        r = await measure(dut, pins, delta_ps)
        coarse, st2 = await read_coarse(dut, pins)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        dut._log.info(
            f"delta={delta_ps / 1e3:12.3f} ns  coarse={coarse:7d} clk ({coarse * CLK_PERIOD_NS} ns)  "
            f"vernier={est / 1e3:12.3f} ns  status2={st2:02x}"
        )
        assert r.flag("hit") and not (r.flag("ovf_fast") or r.flag("ovf_slow"))
        assert abs(coarse - delta_ps / T_CLK_PS) <= 1.0, "coarse count off by more than 1 clk"
        assert abs(est - delta_ps) <= tdc_tol_ps(cal, delta_ps)
        assert st2 & (1 << ST2_START_S) and st2 & (1 << ST2_STOP_S)
        assert st2 & (1 << ST2_STOP_EN) and not st2 & ((1 << ST2_MODE_TX) | (1 << ST2_OVF) | (1 << ST2_TX))


@cocotb.test(skip=GL)
async def test_tx_pulse_echo(dut):
    """Pulse/echo mode: the TX pulse on uio[7] has width 2^TX_W clk, starts
    the slow ring internally, and the echo on STOP is timed by both the
    Vernier rings and the coarse counter."""
    pins = await reset(dut, trim=1)
    _, cal = await calibrate(dut, pins, 1)
    pins.trim = 1
    off = await tdc_offset(dut, pins, cal)

    ks = []
    for tx_w, d_ps, pol in [
        (2, 500_000, 0),
        (2, 1_234_567, 0),
        (0, 777_777, 0),
        (3, 2_000_013, 1),
        (4, 5_000_000, 0),
        (10, 30_000_123, 0),
    ]:
        r, coarse, st2, edges = await tx_run(dut, pins, [d_ps], tx_w, pol=pol)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        rise = [t for t, a in edges if a]
        fall = [t for t, a in edges if not a]
        assert len(rise) == 1 and len(fall) == 1, f"exactly one TX pulse, got {edges}"
        width = fall[0] - rise[0]
        k = coarse - d_ps / T_CLK_PS
        ks.append(k)
        dut._log.info(
            f"TX_W={tx_w:2d} pol={pol} width={width / 1e3:8.1f} ns  echo {d_ps / 1e3:10.3f} ns -> "
            f"vernier {est / 1e3:10.3f} ns, coarse {coarse} (coarse - d/Tclk = {k:+.2f})"
        )
        assert width == (1 << tx_w) * T_CLK_PS, "TX pulse width must be 2^TX_W clk"
        assert r.flag("hit") and r.flag("start_seen") and r.flag("stop_seen")
        assert abs(est - d_ps) <= tdc_tol_ps(cal, d_ps), "Vernier must time TX edge -> echo"
        assert st2 & (1 << ST2_MODE_TX) and st2 & (1 << ST2_STOP_S) and not st2 & (1 << ST2_TX)
    assert max(ks) - min(ks) < 1.1, f"coarse offset must be constant (+-1 clk): {ks}"

    # echo arriving while the TX pulse is still high ends the pulse early
    r, coarse, st2, edges = await tx_run(dut, pins, [500_000], tx_w=6)
    width = edges[1][0] - edges[0][0]
    dut._log.info(f"early echo: TX width {width / 1e3:.1f} ns (nominal {64 * CLK_PERIOD_NS} ns)")
    assert 500_000 < width < 500_000 + 4 * T_CLK_PS and r.flag("hit")

    # without TX_EN the same sequence is a normal measurement: no TX pulse, no START
    await spi_write(dut, pins, R_TXC, [0x00])
    await arm(dut, pins)
    await ClockCycles(dut.clk, 50)
    assert int(dut.tx_o.value) == 0 and (int(dut.uio_oe.value) >> 7) & 1 == 0
    st = await read_byte(dut, pins, 6)
    assert not st & (1 << ST_START)


@cocotb.test(skip=GL)
async def test_stop_blanking(dut):
    """STOP edges are ignored until BLANK * unit clk cycles after the TX edge
    (TX mode) or after START (external mode); BLANK = 0 disables it."""
    pins = await reset(dut, trim=1)
    _, cal = await calibrate(dut, pins, 1)
    pins.trim = 1
    off = await tdc_offset(dut, pins, cal)

    echoes = [300_000, 3_000_000, 5_000_000, 8_000_000, 90_000_000, 1_400_000_000]
    ks = []
    for unit, blank, ech, expect in [
        (0, 0, echoes, 300_000),  # no blanking: first echo
        (0, 50, [940_000, 1_060_000, 3_000_000], 1_060_000),  # 50 clk = 1000 ns boundary
        (0, 100, echoes, 3_000_000),  # 2.0 us
        (0, 255, echoes, 8_000_000),  # 5.1 us
        (1, 7, echoes, 3_000_000),  # 7 * 16 clk = 2.24 us
        (1, 10, echoes, 5_000_000),  # 3.2 us
        (2, 1, echoes, 8_000_000),  # 256 clk = 5.12 us
        (2, 255, echoes, 1_400_000_000),  # 255 * 256 clk = 1.3056 ms
        (3, 1, echoes, 1_400_000_000),  # 65536 clk = 1.31072 ms
    ]:
        r, coarse, st2, _ = await tx_run(dut, pins, ech, tx_w=1, blank_unit=unit, blank=blank, max_ns=1_600_000)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        dut._log.info(
            f"unit {unit} BLANK {blank:3d}: blanked for {blank * [1, 16, 256, 65536][unit] * CLK_PERIOD_NS / 1e3:8.2f} us -> "
            f"echo at {est / 1e3:9.3f} ns (expected {expect / 1e3:.3f}), coarse {coarse}"
        )
        assert r.flag("hit") and abs(est - expect) <= tdc_tol_ps(cal, expect)
        ks.append(coarse - expect / T_CLK_PS)
        assert st2 & (1 << ST2_STOP_EN)
    assert max(ks) - min(ks) < 1.1, f"coarse offset must be constant (+-1 clk): {ks}"

    # external START: blanking counts from (synchronised) START; a STOP before
    # START is ignored while blanking is on
    await spi_write(dut, pins, R_TXC, [0 << 2, 100])  # TX off, unit 1 clk, 2 us
    await arm(dut, pins)
    t_start = 1_003_217
    start_task = cocotb.start_soon(stop_pulses(pins, [t_start - 100_000, t_start + 300_000, t_start + 3_000_000]))
    await Timer(t_start, unit="ps")
    pins.start = 1
    pins.apply()
    assert await wait_done_long(dut, 10_000)
    await start_task
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    est = tc.interval_ps(r.slow, r.fast, cal) - off
    coarse, _ = await read_coarse(dut, pins)
    dut._log.info(f"external START, BLANK 2 us: STOP accepted at {est / 1e3:.3f} ns, coarse {coarse}")
    assert r.flag("hit") and abs(est - 3_000_000) <= tdc_tol_ps(cal, 3_000_000)
    assert abs(coarse - 3_000_000 / T_CLK_PS) <= 1
    await spi_write(dut, pins, R_TXC, [0, 0])


@cocotb.test(skip=GL)
async def test_cal_window_lengths(dut):
    """CALW selects a 2^(10+CALW) window, clamped at 2^20 (CALW >= 10)."""
    pins = await reset(dut, trim=0)
    for calw in [0, 1, 4, 9, 15]:
        n = 10 + min(calw, 10)
        await spi_write(dut, pins, R_CFG, [calw << 4 | 0x08])  # CAL_SPI
        await arm(dut, pins)
        assert await wait_done_long(dut, (1 << n) * CLK_PERIOD_NS + 10_000)
        r = tc.Readout.from_bytes(await read_all(dut, pins))
        coarse, _ = await read_coarse(dut, pins)
        window_ns = (1 << n) * CLK_PERIOD_NS
        exp_f, exp_s = window_ns / T_FAST_NS, window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[0])
        dut._log.info(f"CALW={calw:2d}: window 2^{n}, counter={coarse}, fast={r.fast} (~{exp_f:.0f}) slow={r.slow} (~{exp_s:.0f})")
        assert coarse == (1 << n) + 16
        assert abs(r.fast - exp_f) <= 3 and abs(r.slow - exp_s) <= 3
        assert r.flag("cal_mode") and r.flag("done") and not r.flag("hit")
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_CFG, [0x60])


@cocotb.test(skip=GL)
async def test_trim_override_and_mode_latching(dut):
    """TRIM_SRC/TRIM_SPI change the rings; CAL (pin or SPI) and TX_EN are
    only taken while ARM is high; CAL wins over TX."""
    pins = await reset(dut, trim=0)
    window_ns = (1 << 10) * CLK_PERIOD_NS

    async def cal_counts():
        await arm(dut, pins)
        assert await wait_done(dut, (1 << 10) + 100)
        return tc.Readout.from_bytes(await read_all(dut, pins))

    # TRIM_SPI=3 overrides the pins (trim 0)
    await spi_write(dut, pins, R_CFG, [0x0F])  # CALW=0, CAL_SPI, TRIM_SRC, TRIM_SPI=3
    r = await cal_counts()
    dut._log.info(f"TRIM_SPI=3: slow={r.slow} id={r.id:02x}")
    assert r.trim == 3 and abs(r.slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[3])) <= 3
    # TRIM_SRC=0: the pins rule again
    pins.trim = 1
    await spi_write(dut, pins, R_CFG, [0x0A])  # TRIM_SPI=2 but TRIM_SRC=0
    r = await cal_counts()
    assert r.trim == 1 and abs(r.slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[1])) <= 3

    # CAL pin raised while armed in TDC mode: ignored until the next ARM
    await spi_write(dut, pins, R_CFG, [0x00])  # CALW=0, nothing else
    pins.cal = 0
    await arm(dut, pins)
    pins.cal = 1
    pins.apply()
    await ClockCycles(dut.clk, 20)
    st = await read_byte(dut, pins, 6)
    assert not st & (1 << ST_CAL) and not (await read_byte(dut, pins, 7)) & 0x04
    # ... and CAL_SPI written while armed: also ignored
    await spi_write(dut, pins, R_CFG, [0x08])
    st = await read_byte(dut, pins, 6)
    assert not st & (1 << ST_CAL)
    # the armed TDC measurement still works
    await Timer(1111, unit="ps")
    pins.start = 1
    pins.apply()
    await Timer(3000, unit="ps")
    pins.stop = 1
    pins.apply()
    assert await wait_done(dut, 2000)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    assert r.flag("hit") and not r.flag("cal_mode")

    # CAL pin dropped while armed in CAL mode: the window still completes
    await spi_write(dut, pins, R_CFG, [0x00])  # CALW=0 (2^10), CAL from the pin only
    pins.cal = 1
    await arm(dut, pins)
    await ClockCycles(dut.clk, 100)
    pins.cal = 0
    pins.apply()
    assert await wait_done(dut, (1 << 10) + 100)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    assert r.flag("cal_mode") and abs(r.fast - window_ns / T_FAST_NS) <= 3

    # TX_EN together with CAL: CAL wins, no TX pulse
    await spi_write(dut, pins, R_TXC, [0x01])
    await spi_write(dut, pins, R_CFG, [0x08])
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    tx_edges = []

    async def watch():
        while True:
            await Edge(dut.tx_o)
            tx_edges.append(get_sim_time("ns"))

    tw = cocotb.start_soon(watch())
    pins.arm = 0
    pins.apply()
    assert await wait_done(dut, (1 << 10) + 100)
    tw.cancel()
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    _, st2 = await read_coarse(dut, pins)
    assert r.flag("cal_mode") and not tx_edges and not st2 & (1 << ST2_MODE_TX)
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_CFG, REG_RESET)


@cocotb.test(skip=GL)
async def test_long_interval_overflows(dut):
    """START without STOP for > 2^23 slow laps (~46 ms): the chip gives up
    with ovf_slow + DONE; the coarse counter keeps counting (saturation at 2^31 checked by preloading)."""
    pins = await reset(dut, trim=0)
    await arm(dut, pins)
    pins.start = 1
    pins.apply()
    await ClockCycles(dut.clk, 1000)
    c1, st2 = await read_coarse(dut, pins)
    await ClockCycles(dut.clk, 1000)
    c2, _ = await read_coarse(dut, pins)
    assert st2 & (1 << ST2_START_S) and not st2 & (1 << ST2_STOP_S)
    assert c2 > c1 > 1000, "coarse counter runs after START"
    t0 = get_sim_time("ns")
    assert await wait_done_long(dut, 60_000_000, chunk_ns=1_000_000), "no overflow DONE"
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    coarse, st2 = await read_coarse(dut, pins)
    t_ms = get_sim_time("ns") / 1e6
    dut._log.info(f"overflow after ~{t_ms:.1f} ms sim time: slow={r.slow} fast={r.fast} {r.flags()} coarse={coarse} st2={st2:02x}")
    assert r.flag("ovf_slow") and r.flag("done") and not r.flag("hit") and not r.flag("ovf_fast")
    assert r.slow == 1 << 23 and r.fast == 0
    # the coarse counter does NOT stop with the rings: it keeps counting to STOP
    assert coarse > 2_000_000 and not st2 & (1 << ST2_OVF), "coarse still counting after OVF_SLOW"
    await ClockCycles(dut.clk, 1000)
    c3, _ = await read_coarse(dut, pins)
    assert c3 > coarse
    # 2^31 clk (~43 s) is too long to simulate: preload the counter just below
    # 2^31 (a deposit, the RTL keeps counting from there) and check that it
    # saturates exactly at 2^31 with the overflow bit
    dut.user_project.cal_cnt.value = (1 << 31) - 100
    await ClockCycles(dut.clk, 300)
    c4, st2 = await read_coarse(dut, pins)
    dut._log.info(f"coarse after preload to 2^31-100: {c4:#x}, status2 {st2:02x}")
    assert c4 == 1 << 31 and st2 & (1 << ST2_OVF)
    # STOP now: the counter stays saturated, STOP is seen
    pins.stop = 1
    pins.apply()
    await ClockCycles(dut.clk, 10)
    c5, st2 = await read_coarse(dut, pins)
    assert c5 == 1 << 31 and st2 & (1 << ST2_STOP_S)
    assert get_sim_time("ns") - t0 > 40_000_000


@cocotb.test(skip=GL)
async def test_fast_ring_trim(dut):
    """TRIMF selects the fast ring's branch gate. CAL sees the new period, a
    positive Ts - Tf combination measures correctly, and a negative one (fast
    ring slower than slow ring) ends cleanly in OVF_FAST instead of hanging."""
    pins = await reset(dut, trim=3)
    window_ns = (1 << 10) * CLK_PERIOD_NS

    for tf in range(4):
        await spi_write(dut, pins, R_TRIMF, [tf])
        await spi_write(dut, pins, R_CFG, [0x08])  # CAL_SPI, 2^10
        await arm(dut, pins)
        assert await wait_done(dut, (1 << 10) + 100)
        r = tc.Readout.from_bytes(await read_all(dut, pins))
        exp = window_ns / (T_FAST_NS + T_FAST_EXTRA_NS[tf])
        dut._log.info(f"TRIMF={tf}: fast={r.fast} (~{exp:.0f}) slow={r.slow}")
        assert abs(r.fast - exp) <= 3
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_CFG, [0x60])

    # slow trim 3 (nor4) against fast trim 3 (nor3): LSB ~ 139 ps
    _, cal = await calibrate(dut, pins, 3)
    pins.trim = 3
    dut._log.info(f"TRIMF=3, trim=3: LSB {cal.lsb_ps:.1f} ps")
    assert abs(cal.lsb_ps - 1000 * (T_SLOW_EXTRA_NS[3] - T_FAST_EXTRA_NS[3])) < 2
    off = await tdc_offset(dut, pins, cal)
    for d in [777, 3333, 20_000]:
        r = await measure(dut, pins, d)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        dut._log.info(f"  {d} ps -> {est:.1f} ps")
        assert r.flag("hit") and abs(est - d) <= tdc_tol_ps(cal, d)

    # slow trim 0 (nand2) against fast trim 3 (nor3): the fast ring is now the
    # SLOWER one. CAL shows it (negative LSB). In normal mode the result would
    # be meaningless (tdc_convert rejects it); with INV (TRIMF[2]) the phase
    # detector's trigger on the slow ring's falling edge is used and the rings
    # stop at once, so the chip still measures with resolution |LSB|.
    _, cal_neg = await calibrate(dut, pins, 0)
    dut._log.info(f"TRIMF=3, trim=0: LSB {cal_neg.lsb_ps:.1f} ps (fast ring slower)")
    assert cal_neg.lsb_ps < 0
    try:
        tc.check_calibration(cal_neg)
        raise AssertionError("tdc_convert must reject a negative LSB in normal mode")
    except ValueError:
        pass
    tc.check_calibration(cal_neg, inverted=True)
    await spi_write(dut, pins, R_TRIMF, [0x04 | 3])  # INV + fast trim 3
    pins.trim = 0
    off = await tdc_offset(dut, pins, cal_neg)
    lsb = abs(cal_neg.lsb_ps)
    ests = []
    for d in [0, 333, 1234, 2999, 7777, 25_000, 123_456] + list(range(2000, 2000 + int(3 * lsb), 37)):
        r = await measure(dut, pins, d)
        est = tc.interval_ps(r.slow, r.fast, cal_neg) - off
        ests.append((d, est))
        assert r.flag("hit") and not r.flag("ovf_fast"), r.flags()
        assert abs(est - d) <= 1.05 * lsb + 1 + 10e-6 * d, f"INV mode: {d} ps -> {est:.1f} ps (LSB {lsb:.1f})"
    dut._log.info("INV mode: " + ", ".join(f"{d}->{e:.0f}" for d, e in ests[:7]) + " ps")
    sweep = [e for d, e in ests[7:]]
    assert all(b >= a - 0.5 for a, b in zip(sweep, sweep[1:])), "INV mode must be monotonic"
    pins.arm = 1
    pins.apply()
    await spi_write(dut, pins, R_TRIMF, [0])


# ----------------------------------------------------------------------------
# Garbage in: inputs that arrive at the wrong time or in the wrong order
# ----------------------------------------------------------------------------


async def pulse_pin(pins, name, width_ps, gap_ps=0):
    setattr(pins, name, 1)
    pins.apply()
    await Timer(width_ps, unit="ps")
    setattr(pins, name, 0)
    pins.apply()
    if gap_ps:
        await Timer(gap_ps, unit="ps")


@cocotb.test(skip=GL)
async def test_garbage_inputs(dut):
    """Edges before ARM, inputs already high at ARM, bouncing / repeated
    edges, edges during CAL, STOP long before START, TRIM changed mid-run,
    runt ARM pulses: nothing hangs, nothing is captured that shouldn't be,
    and a normal measurement afterwards is still correct."""
    pins = await reset(dut, trim=1)
    _, cal = await calibrate(dut, pins, 1)
    pins.trim = 1
    off = await tdc_offset(dut, pins, cal)

    async def check_normal(tag):
        r = await measure(dut, pins, 2345)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        assert r.flag("hit") and abs(est - 2345) <= tdc_tol_ps(cal, 2345), f"after {tag}: {est:.1f} ps {r.flags()}"

    # 1. START/STOP edges while ARM is still high: held in reset, ignored
    pins.start = pins.stop = 0
    pins.arm = 1
    pins.apply()
    for _ in range(3):
        await pulse_pin(pins, "stop", 3000, 1000)
        await pulse_pin(pins, "start", 3000, 1000)
    pins.arm = 0
    pins.apply()
    await ClockCycles(dut.clk, 200)
    b = await read_all(dut, pins)
    assert b[0:6] == [0] * 6 and not b[6] & ((1 << ST_START) | (1 << ST_STOP) | (1 << ST_DONE)), \
        "edges before arming must not be captured"
    await check_normal("edges before ARM")

    # 2. START and STOP already high when ARM is released: no rising edge, no run
    pins.arm = 1
    pins.start = pins.stop = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)
    pins.arm = 0
    pins.apply()
    await ClockCycles(dut.clk, 200)
    b = await read_all(dut, pins)
    assert b[0:6] == [0] * 6 and not b[6] & ((1 << ST_START) | (1 << ST_STOP) | (1 << ST_DONE))
    #    ... then low and high again: that IS a measurement (fresh edges while armed)
    pins.start = pins.stop = 0
    pins.apply()
    await Timer(5000, unit="ps")
    pins.start = 1
    pins.apply()
    await Timer(2345, unit="ps")
    pins.stop = 1
    pins.apply()
    assert await wait_done(dut, 2000)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    est = tc.interval_ps(r.slow, r.fast, cal) - off
    assert r.flag("hit") and abs(est - 2345) <= tdc_tol_ps(cal, 2345)

    # 3. bouncing first edges and extra pulses afterwards: only the FIRST rising
    #    edge of each input counts
    await arm(dut, pins)
    await Timer(3217, unit="ps")
    await pulse_pin(pins, "start", 300, 200)  # first START edge = t0
    await pulse_pin(pins, "start", 300, 200)
    pins.start = 1
    pins.apply()
    await Timer(2345 - 1000, unit="ps")
    await pulse_pin(pins, "stop", 300, 200)  # first STOP edge = t0 + 2345 ps
    pins.stop = 1
    pins.apply()
    for _ in range(5):  # garbage after both edges
        await Timer(700, unit="ps")
        pins.start ^= 1
        pins.stop ^= 1
        pins.apply()
    assert await wait_done(dut, 2000)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    est = tc.interval_ps(r.slow, r.fast, cal) - off
    dut._log.info(f"bouncing edges: {est:.1f} ps (true 2345)")
    assert r.flag("hit") and abs(est - 2345) <= tdc_tol_ps(cal, 2345)

    # 4. START/STOP edges during CAL: ignored, CAL counts unaffected
    pins.trim, pins.cal = 1, 1
    await arm(dut, pins)
    for _ in range(20):
        await pulse_pin(pins, "start", 1500, 800)
        await pulse_pin(pins, "stop", 1500, 800)
    assert await wait_done(dut, (1 << 16) + 200)
    r = tc.Readout.from_bytes(await read_all(dut, pins))
    window_ns = (1 << 16) * CLK_PERIOD_NS
    assert not (r.flag("start_seen") or r.flag("stop_seen") or r.flag("hit"))
    assert abs(r.fast - window_ns / T_FAST_NS) <= 3 and abs(r.slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[1])) <= 3
    pins.cal = 0
    pins.arm = 1
    pins.apply()
    await ClockCycles(dut.clk, 5)

    # 5. STOP long BEFORE START: the formula still holds (negative interval)
    #    while the fast ring needs < 4096 laps in total; beyond that OVF_FAST
    for d in [-5_000, -50_000, -1_000_000]:
        r = await measure(dut, pins, d, max_cycles=3000)
        est = tc.interval_ps(r.slow, r.fast, cal) - off
        dut._log.info(f"STOP {-d} ps before START: {est:.1f} ps, Nf={r.fast} {r.flags()}")
        assert r.flag("hit") and abs(est - d) <= tdc_tol_ps(cal, d)
    r = await measure(dut, pins, -30_000_000, max_cycles=3000)  # 30 us: > 4096 fast laps
    dut._log.info(f"STOP 30 us before START: Nf={r.fast} {r.flags()}")
    assert r.flag("ovf_fast") and r.flag("done") and not r.flag("hit")

    # 6. TRIM pins changed in the middle of a run (misuse: the trim mux is live).
    #    The result may be wrong, but the chip must finish or be clearable by ARM.
    await arm(dut, pins)
    pins.start = 1
    pins.apply()
    for t in (3, 0, 2, 1):
        await Timer(1700, unit="ps")
        pins.trim = t
        pins.apply()
    pins.stop = 1
    pins.apply()
    await wait_done(dut, 5000)
    dut._log.info(f"TRIM changed mid-run: status {tc.Readout.from_bytes(await read_all(dut, pins)).flags()}")
    pins.trim = 1
    await check_normal("TRIM change mid-run")

    # 7. ARM runt pulses (shorter than the 2-flop synchroniser can see) and an
    #    ARM bounce: either ignored or a clean re-arm, never a stuck state
    await arm(dut, pins)
    pins.start = 1
    pins.apply()
    await Timer(5000, unit="ps")
    for w in (3_000, 7_000, 15_000, 25_000):  # < 1 clk .. > 1 clk
        await pulse_pin(pins, "arm", w, 50_000)
    await ClockCycles(dut.clk, 20)
    st = await read_byte(dut, pins, 6)
    dut._log.info(f"after ARM runts: status {st:02x}")
    await check_normal("ARM runt pulses")

    # 8. Random SPI garbage to unused addresses, broken frames, random lengths:
    #    the configuration registers must not change
    import random
    rnd = random.Random(1234)
    before = await spi_read(dut, pins, R_CFG, 6)
    for _ in range(25):
        addr = rnd.choice([0x06] + list(range(0x14, 0x80)))
        data = [rnd.randrange(256) for _ in range(rnd.randrange(0, 4))]
        if rnd.random() < 0.5:
            await spi_xfer(dut, pins, [addr] + data)  # write to an unused address
        else:
            await spi_xfer(dut, pins, [0x80 | rnd.randrange(128)] + data)  # random read
        if rnd.random() < 0.3:  # a frame cut off after a few bits
            pins.cs_n = 0
            pins.apply()
            await Timer(400, unit="ns")
            for _ in range(rnd.randrange(1, 8)):
                pins.mosi = rnd.randrange(2)
                pins.sck = 1
                pins.apply()
                await Timer(SPI_HALF_NS, unit="ns")
                pins.sck = 0
                pins.apply()
                await Timer(SPI_HALF_NS, unit="ns")
            pins.cs_n = 1
            pins.apply()
            await Timer(400, unit="ns")
    after = await spi_read(dut, pins, R_CFG, 6)
    assert before == after, f"SPI garbage changed registers: {before} -> {after}"
    await check_normal("SPI garbage")


# ----------------------------------------------------------------------------
# The MicroPython demo-board driver (sw/stopwatch_tt.py), run unchanged against
# this simulation through a fake DemoBoard (cocotb bridge/resume threads)
# ----------------------------------------------------------------------------


@cocotb.test(skip=GL)
async def test_micropython_driver(dut):
    """sw/stopwatch_tt.py drives the simulated chip exactly like it would the
    real one on the demo board: SPI, CAL, zero offset, measurements, coarse
    counter, sensor CAL."""
    from cocotb._bridge import bridge, resume

    import stopwatch_tt as drv

    WRITE_NS = 200  # time one pin write takes (MicroPython takes ~10 us)
    clock = Clock(dut.clk, CLK_PERIOD_NS, unit="ns")
    cocotb.start_soon(clock.start())
    dut.ena.value = 1
    dut.ui_in.value = 0b100
    dut.uio_in.value = 0b100
    dut.rst_n.value = 1

    @resume
    async def write(sig, v):
        sig.value = v
        await Timer(WRITE_NS, unit="ns")

    @resume
    async def read(sig):
        await Timer(1, unit="ns")
        return int(sig.value)

    @resume
    async def wait_ns(ns):
        await Timer(max(1, int(ns)), unit="ns")

    @resume
    async def now_ns():
        return get_sim_time("ns")

    class Port:
        def __init__(self, sig, writable):
            self.sig, self.shadow, self.writable = sig, 0, writable

        @property
        def value(self):
            return read(self.sig) if not self.writable else self.shadow

        @value.setter
        def value(self, v):
            self.shadow = int(v) & 0xFF
            write(self.sig, self.shadow)

        def __setitem__(self, bit, v):
            self.value = (self.shadow & ~(1 << bit)) | ((1 if v else 0) << bit)

    class Shuttle:
        class _P:
            def enable(self):
                pass

        def __getattr__(self, name):
            assert name == "tt_um_ngyufm_stopwatch"
            return Shuttle._P()

    class FakeTT:
        def __init__(self):
            self.shuttle = Shuttle()
            self.ui_in = Port(dut.ui_in, True)
            self.uio_in = Port(dut.uio_in, True)
            self.uo_out = Port(dut.uo_out, False)
            self.uio_out = Port(dut.uio_out, False)
            self.uio_oe_pico = type("OE", (), {"value": 0})()
            self.auto_clocking_freq = CLK_HZ

        def clock_project_PWM(self, hz):
            pass  # the cocotb Clock is already running at CLK_HZ

        def reset_project(self, on):
            write(dut.rst_n, 0 if on else 1)

    drv.HOOKS["sleep_us"] = lambda us: wait_ns(us * 1000)
    drv.HOOKS["ticks_ms"] = lambda: int(now_ns() / 1e6)

    @bridge
    def run():
        out = {}
        sw = drv.Stopwatch(FakeTT())
        out["version"] = sw.spi_read(drv.R_VERSION, 1)[0]
        out["cal"] = sw.calibrate(trim=1, trimf=0, calw=0)
        out["cal_neg"] = sw.calibrate(trim=0, trimf=3, calw=0)
        try:
            sw.check_cal()
            out["neg_rejected"] = False
        except RuntimeError:
            out["neg_rejected"] = True
        sw.calibrate(trim=1, trimf=0, calw=0)
        out["offset"] = sw.zero_offset(n=2)
        t0 = now_ns()
        out["m0"] = sw.measure_python_edges(delay_us=0)
        out["m1"] = sw.measure_python_edges(delay_us=1)
        out["coarse"] = sw.coarse()
        out["sns"] = sw.sensor_cal(a=0, b=1, calw=0)
        out["regs"] = sw.spi_read(drv.R_CFG, 6)
        out["elapsed_ns"] = now_ns() - t0
        return out

    o = await run()
    window_ns = (1 << 10) * CLK_PERIOD_NS
    dut._log.info(f"driver results: {o}")
    assert o["version"] == VERSION
    c = o["cal"]
    assert abs(c.n_fast - window_ns / T_FAST_NS) <= 3 and abs(c.n_slow - window_ns / (T_FAST_NS + T_SLOW_EXTRA_NS[1])) <= 3
    assert o["cal_neg"].lsb_ps < 0 and o["neg_rejected"]
    # START then STOP from two consecutive writes: one write = WRITE_NS apart
    lsb = c.lsb_ps
    assert abs(o["m0"] - WRITE_NS * 1000) <= 1.05 * lsb + 1000 * 0.05, o["m0"]
    assert abs(o["m1"] - (WRITE_NS + 1000) * 1000) <= 1.05 * lsb + 1000 * 0.05 + 2 * WRITE_NS * 1000, o["m1"]
    a_cnt, b_cnt = o["sns"]
    assert abs(a_cnt - window_ns / T_SNS_NS[0]) <= 3 and abs(b_cnt - window_ns / T_SNS_NS[1]) <= 3
    assert o["regs"][2] == 0x04 and o["regs"][3:] == [0, 0, 0], "driver leaves SNS / TXC / BLANK / TRIMF at defaults"
