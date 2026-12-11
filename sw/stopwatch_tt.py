# SPDX-License-Identifier: Apache-2.0
"""
MicroPython driver + demo for tt_um_ngyufm_stopwatch on the Tiny Tapeout demo
board (TT MicroPython SDK, ttboard.demoboard.DemoBoard).

Copy to the board (e.g. `mpremote cp sw/stopwatch_tt.py :`) and in the REPL:

    import stopwatch_tt
    sw = stopwatch_tt.demo()          # enable, calibrate all trims, measure

or step by step:

    sw = stopwatch_tt.Stopwatch()     # enables the project, clocks it, resets
    cal = sw.calibrate(trim=1)        # -> Cal(Tf_ps, Ts_ps, lsb_ps)
    sw.zero_offset()                  # START and STOP from the same write
    sw.measure_python_edges()         # START, then STOP from a second write

Pin map (from the chip's point of view):
  ui[0] START  ui[1] STOP  ui[2] ARM  ui[4:3] TRIM  ui[7:5] SEL
  uio[0] DONE (out)  uio[1] CAL (in)  uio[2] CS_n  uio[3] SCK  uio[4] MOSI (in)
  uio[5] MISO (out)  uio[6] MON (out)  uio[7] TX (out when TX_EN)

Timing notes
  * The RP2 toggles pins in microseconds, so intervals made by two Python
    writes are microseconds long and jitter by the Python latency. For real
    picosecond work drive START/STOP from your own hardware (or RP2 PIO) and
    use this script for setup / CAL / readout.
  * The chip needs `clk` running; the demo board clocks it with PWM. Pick a
    frequency that divides the RP2 system clock exactly (default 25 MHz =
    125 MHz / 5); the conversion uses CLK_HZ, so its accuracy sets the scale.
  * SPI is bit-banged (a few kHz), far below the clk/12 limit.
"""

import time

try:
    from ttboard.demoboard import DemoBoard
except ImportError:  # running off-board (tests / desktop)
    DemoBoard = None

PROJECT = "tt_um_ngyufm_stopwatch"
CLK_HZ = 25_000_000

# ui_in bits
START, STOP, ARM = 0, 1, 2
# uio bits
U_DONE, U_CAL, U_CS, U_SCK, U_MOSI, U_MISO, U_MON, U_TX = range(8)
RP_DRIVES = (1 << U_CAL) | (1 << U_CS) | (1 << U_SCK) | (1 << U_MOSI)

# SPI registers
R_CFG, R_MON, R_SNS, R_TXC, R_BLANK, R_TRIMF = 0x00, 0x01, 0x02, 0x03, 0x04, 0x05
R_VERSION, R_RESULT, R_COARSE, R_STATUS2 = 0x07, 0x08, 0x10, 0x14

STATUS = ["done", "hit", "ovf_fast", "ovf_slow", "start_seen", "stop_seen", "cal_mode", "armed"]


def _sleep_us(us):
    if hasattr(time, "sleep_us"):
        time.sleep_us(int(us))
    else:
        time.sleep(us / 1e6)


def _ticks_ms():
    return time.ticks_ms() if hasattr(time, "ticks_ms") else int(time.time() * 1000)


# Both are looked up at call time, so a test harness can replace them
# (test/test.py runs this driver against the RTL simulation).
HOOKS = {"sleep_us": _sleep_us, "ticks_ms": _ticks_ms}


def sleep_us(us):
    HOOKS["sleep_us"](us)


def ticks_ms():
    return HOOKS["ticks_ms"]()


class Cal:
    def __init__(self, n_fast, n_slow, window_cycles, clk_hz):
        w_ps = window_cycles / clk_hz * 1e12
        self.n_fast, self.n_slow = n_fast, n_slow
        self.Tf_ps = w_ps / n_fast if n_fast else float("nan")
        self.Ts_ps = w_ps / n_slow if n_slow else float("nan")
        self.lsb_ps = self.Ts_ps - self.Tf_ps

    def __repr__(self):
        return "Cal(Tf=%.1f ps, Ts=%.1f ps, LSB=%.1f ps)" % (self.Tf_ps, self.Ts_ps, self.lsb_ps)


class Result:
    def __init__(self, b):
        self.fast = b[0] | b[1] << 8 | b[2] << 16
        self.slow = b[3] | b[4] << 8 | b[5] << 16
        self.status = b[6]
        self.id = b[7]

    def flag(self, name):
        return bool(self.status >> STATUS.index(name) & 1)

    def flags(self):
        return ",".join(n for i, n in enumerate(STATUS) if self.status >> i & 1) or "-"

    def __repr__(self):
        return "Result(Nf=%d, Ns=%d, %s)" % (self.fast, self.slow, self.flags())


class Stopwatch:
    def __init__(self, tt=None, clk_hz=CLK_HZ, trim=1):
        if tt is None:
            tt = DemoBoard.get() if hasattr(DemoBoard, "get") else DemoBoard()
        self.tt = tt
        getattr(tt.shuttle, PROJECT).enable()
        tt.uio_oe_pico.value = RP_DRIVES
        self.ui = (1 << ARM) | (trim & 3) << 3  # ARM high, START/STOP low
        self._ui()
        self._uio(U_CS, 1)
        self._uio(U_SCK, 0)
        self._uio(U_CAL, 0)
        tt.clock_project_PWM(int(clk_hz))
        self.clk_hz = float(getattr(tt, "auto_clocking_freq", clk_hz) or clk_hz)
        tt.reset_project(True)
        sleep_us(100)
        tt.reset_project(False)
        sleep_us(100)
        self.cal = None
        self.offset_ps = 0.0
        self.inverted = False
        ver = self.spi_read(R_VERSION, 1)[0]
        print("stopwatch: clk %.3f MHz, SPI version 0x%02x" % (self.clk_hz / 1e6, ver))

    # ------------------------------------------------------------ pins
    def _ui(self):
        self.tt.ui_in.value = self.ui

    def _set(self, bit, v):
        self.ui = (self.ui | (1 << bit)) if v else (self.ui & ~(1 << bit))
        self._ui()

    def _uio(self, bit, v):
        self.tt.uio_in[bit] = 1 if v else 0

    def _uio_out(self, bit):
        return (int(self.tt.uio_out.value) >> bit) & 1

    def done(self):
        return self._uio_out(U_DONE)

    def set_trim(self, trim):
        """Slow-ring trim from the pins (change only while ARM=1)."""
        self.ui = (self.ui & ~(3 << 3)) | (trim & 3) << 3
        self._ui()

    def arm(self, start=0, stop=0):
        """ARM=1 (clear), START/STOP low, then ARM=0 (armed)."""
        self.ui &= ~((1 << START) | (1 << STOP))
        self._set(ARM, 1)
        sleep_us(5)
        self._set(ARM, 0)
        sleep_us(5)  # >= 5 clk before the first START edge

    def disarm(self):
        self._set(ARM, 1)

    def wait_done(self, timeout_ms=100):
        t0 = ticks_ms()
        while not self.done():
            if ticks_ms() - t0 > timeout_ms:
                return False
        return True

    def read_byte(self, sel):
        self.ui = (self.ui & 0x1F) | (sel & 7) << 5
        self._ui()
        sleep_us(1)  # uo_out is registered: valid 2 clk after SEL
        return int(self.tt.uo_out.value)

    def read_result(self):
        return Result([self.read_byte(s) for s in range(8)])

    # ------------------------------------------------------------ SPI (mode 0)
    def spi_xfer(self, out):
        got = []
        self._uio(U_SCK, 0)
        self._uio(U_CS, 0)
        for byte in out:
            v = 0
            for i in range(7, -1, -1):
                self._uio(U_MOSI, (byte >> i) & 1)
                v = (v << 1) | self._uio_out(U_MISO)  # MISO valid before the rising edge
                self._uio(U_SCK, 1)
                self._uio(U_SCK, 0)
            got.append(v)
        self._uio(U_CS, 1)
        return got

    def spi_write(self, addr, data):
        self.spi_xfer([addr & 0x7F] + list(data))

    def spi_read(self, addr, n):
        return self.spi_xfer([0x80 | addr] + [0] * n)[1:]

    def coarse(self):
        """(coarse clk count, STATUS2) - STATUS2 bit3 = STOP seen."""
        b = self.spi_read(R_COARSE, 5)
        return b[0] | b[1] << 8 | b[2] << 16 | b[3] << 24, b[4]

    # ------------------------------------------------------------ CAL
    def calibrate(self, trim=None, trimf=0, inverted=False, calw=6):
        """CAL window 2^(10+calw) clk (default 2^16). Returns Cal and keeps it."""
        self.disarm()
        if trim is not None:
            self.set_trim(trim)
        self.inverted = bool(inverted)
        self.spi_write(R_TRIMF, [(trimf & 3) | (4 if inverted else 0)])
        self.spi_write(R_CFG, [(calw & 15) << 4 | 0x08])  # CAL_SPI, trim from pins
        self.arm()
        window = 1 << (10 + min(calw, 10))
        if not self.wait_done(timeout_ms=int(window / self.clk_hz * 1000) + 50):
            raise RuntimeError("CAL: no DONE")
        r = self.read_result()
        self.disarm()
        self.spi_write(R_CFG, [(calw & 15) << 4])  # CAL off again
        self.cal = Cal(r.fast, r.slow, window, self.clk_hz)
        return self.cal

    def check_cal(self):
        c = self.cal
        if c is None:
            raise RuntimeError("calibrate first")
        if not self.inverted and c.lsb_ps <= 0:
            raise RuntimeError("%r: fast ring not faster - other trim, or inverted=True" % c)
        if self.inverted and c.lsb_ps >= 0:
            raise RuntimeError("%r: inverted mode needs LSB < 0" % c)

    def interval_ps(self, r):
        return r.slow * self.cal.Ts_ps - r.fast * self.cal.Tf_ps - self.offset_ps

    # ------------------------------------------------------------ measurements
    def _finish(self, timeout_ms=100):
        if not self.wait_done(timeout_ms):
            return None
        return self.read_result()

    def zero_offset(self, n=8):
        """START and STOP from one write (same edge): the fixed path offset."""
        self.check_cal()
        vals = []
        for _ in range(n):
            self.arm()
            self.ui |= (1 << START) | (1 << STOP)  # one write = the same edge
            self._ui()
            r = self._finish()
            if r and r.flag("hit"):
                vals.append(r.slow * self.cal.Ts_ps - r.fast * self.cal.Tf_ps)
        self.disarm()
        if not vals:
            raise RuntimeError("zero-offset runs gave no HIT")
        self.offset_ps = sum(vals) / len(vals)
        print("offset %.1f ps (spread %.1f ps over %d runs)" % (self.offset_ps, max(vals) - min(vals), len(vals)))
        return self.offset_ps

    def measure_python_edges(self, delay_us=0):
        """START, then STOP from a second write (+delay_us). Microsecond intervals."""
        self.check_cal()
        self.arm()
        self._set(START, 1)
        if delay_us:
            sleep_us(delay_us)
        self._set(STOP, 1)
        r = self._finish()
        c = self.coarse()
        self.disarm()
        if r is None:
            print("no DONE")
            return None
        t = self.interval_ps(r) if r.flag("hit") else None
        print("%r  vernier=%s  coarse=%d clk (%.1f ns)" % (
            r, "%.1f ps" % t if t is not None else "INVALID", c[0], c[0] / self.clk_hz * 1e9))
        return t

    def measure_external(self, timeout_ms=100):
        """Arm, then wait for START/STOP from YOUR hardware on ui[0]/ui[1]
        (the RP2 must not drive those two pins - see notes)."""
        self.check_cal()
        self.arm()
        r = self._finish(timeout_ms)
        c = self.coarse()
        self.disarm()
        return r, (self.interval_ps(r) if r and r.flag("hit") else None), c

    # ------------------------------------------------------------ extras
    def pulse_echo(self, tx_w=4, blank_unit=0, blank=0, pol=0, timeout_ms=100):
        """TX pulse of 2^tx_w clk on uio[7]; echo on STOP (ui[1]). Needs the
        echo path wired to ui[1] (and the RP2 not driving ui[1])."""
        self.disarm()
        self.spi_write(R_TXC, [(tx_w & 15) << 4 | (blank_unit & 3) << 2 | (pol & 1) << 1 | 1, blank & 255])
        self.arm()
        r = self._finish(timeout_ms)
        c = self.coarse()
        self.disarm()
        self.spi_write(R_TXC, [0, 0])
        return r, (self.interval_ps(r) if r and r.flag("hit") else None), c

    def sensor_cal(self, a=0, b=1, calw=6):
        """Count sensor rings a and b over the CAL window (temperature / supply)."""
        self.spi_write(R_SNS, [0x10 | (b & 3) << 2 | (a & 3)])
        self.disarm()
        self.spi_write(R_CFG, [(calw & 15) << 4 | 0x08])
        self.arm()
        window = 1 << (10 + min(calw, 10))
        self.wait_done(int(window / self.clk_hz * 1000) + 50)
        r = self.read_result()
        self.disarm()
        self.spi_write(R_CFG, [(calw & 15) << 4])
        self.spi_write(R_SNS, [0x04])
        return r.fast, r.slow  # ring a cycles, ring b cycles

    def monitor(self, src, div):
        """uio[6] = ring / 2^(div+1). src: 0 off, 1 TDC fast, 2 TDC slow, 4..7 sensor 0..3."""
        self.spi_write(R_MON, [(div & 15) << 4 | (src & 7)])


def pick_trims(sw, min_lsb_ps=30.0, calw=6, verbose=True):
    """CAL all 16 TRIM x TRIMF combinations and return (trim, trimf, inverted, Cal)
    with the smallest |LSB| that is still >= min_lsb_ps (margin for drift).
    Negative LSBs are usable in inverted mode."""
    best = None
    for trim in range(4):
        for trimf in range(4):
            c = sw.calibrate(trim=trim, trimf=trimf, calw=calw)
            if verbose:
                print("  TRIM %d TRIMF %d: %r" % (trim, trimf, c))
            if abs(c.lsb_ps) >= min_lsb_ps and (best is None or abs(c.lsb_ps) < abs(best[3].lsb_ps)):
                best = (trim, trimf, c.lsb_ps < 0, c)
    if best is None:
        raise RuntimeError("no trim combination with |LSB| >= %.0f ps" % min_lsb_ps)
    return best


def demo(tt=None, min_lsb_ps=30.0):
    sw = Stopwatch(tt)
    print("calibrating all 16 trim combinations ...")
    trim, trimf, inv, c = pick_trims(sw, min_lsb_ps)
    print("using TRIM %d TRIMF %d%s, %r" % (trim, trimf, " INV" if inv else "", c))
    sw.calibrate(trim=trim, trimf=trimf, inverted=inv)
    sw.zero_offset()
    for d in (0, 10, 100, 1000):
        sw.measure_python_edges(delay_us=d)
    return sw
