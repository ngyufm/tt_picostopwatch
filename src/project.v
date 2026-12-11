/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * tt_um_ngyufm_stopwatch - Vernier ring-oscillator TDC ("picosecond stopwatch")
 *
 * Measures the time between a rising edge on START and a rising edge on STOP.
 *
 *   START -> starts the SLOW ring (period Ts)
 *   STOP  -> starts the FAST ring (period Tf < Ts)
 *
 * Every lap the fast ring's edge gains D = Ts - Tf on the slow ring's edge.
 * A phase detector (flop sampling the slow ring on fast-ring edges) notices
 * the lap where the fast edge overtakes the slow edge; both rings stop and the
 * two ripple counters hold Nf (fast laps) and Ns (slow laps):
 *
 *     t_stop - t_start  =  Ns*Ts - Nf*Tf - offset     (resolution D)
 *
 * Ts and Tf are measured on-chip in CAL mode (count ring cycles during a
 * window of 2^N clk cycles, N = 16 by default). sw/tdc_convert.py does the
 * arithmetic.
 *
 * Add-ons (all OFF after reset, so with SPI unused the chip behaves exactly
 * like the pin-only design):
 *   - SPI configuration registers (uio[2..5]): trim override, CAL from SPI,
 *     CAL window length 2^10..2^20, sensor / monitor control, readback of
 *     every register and of the 8 result bytes.
 *   - Sensor ring bank: 4 rings of different cell types (inv, nor4, xor2,
 *     mux2). In sensor-CAL mode the two counters count sensor rings A and B
 *     (instead of the TDC rings) over the CAL window -> on-die temperature
 *     and supply estimate.
 *   - Ring monitor output (uio[6]): any ring divided by 2^1..2^10.
 *   - Coarse clk counter (Nutt-style): counts clk cycles from START to STOP
 *     (32 bits, 20 ns steps, up to ~43 s) as an independent coarse result
 *     next to the Vernier rings.
 *   - Pulse/echo mode (uio[7]): the chip itself sends a TX pulse (internal
 *     START) and times the echo on the STOP pin: one-wire measurements down a
 *     cable, conduit or transducer. Optional STOP blanking hides early echoes
 *     / ringing for a programmable time.
 *
 * Clock domains:
 *   clk          : control, synchronisers, SPI, calibration window, DONE
 *   ring domain  : flops clocked by the ring taps or by the START/STOP pins.
 *                  Reset asynchronously by ring_rst_n (a clean clk-domain flop).
 * Every signal entering the clk domain goes through a 2-flop synchroniser.
 * Ripple counters are only read once their ring has stopped (DONE).
 */

`default_nettype none

module tt_um_ngyufm_stopwatch (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  // ------------------------------------------------------------------
  // Parameters
  // ------------------------------------------------------------------
  localparam CNT_W      = 24;  // width of each ring's ripple counter
  localparam CALC_W     = 32;  // CAL window (max 2^20 + 15) / coarse counter (sat. at 2^31)
  localparam FAST_OVF_B = 12;  // no catch-up after 2^12 fast laps -> give up
  localparam SLOW_OVF_B = 23;  // interval > 2^23 slow laps (~45 ms) -> give up
  localparam MON_W      = 10;  // ring monitor divider: /2 .. /1024
  localparam [3:0] ID_NIBBLE = 4'hA;
  localparam [7:0] VERSION   = 8'h03;

  // ------------------------------------------------------------------
  // Pin map
  // ------------------------------------------------------------------
  wire       start_in = ui_in[0];  // rising edge = START
  wire       stop_in  = ui_in[1];  // rising edge = STOP
  wire       arm_in   = ui_in[2];  // 1 = clear/hold, 0 = armed
  wire [1:0] trim_pin = ui_in[4:3];
  wire [2:0] sel      = ui_in[7:5];
  wire       cal_in   = uio_in[1]; // 1 = calibration mode
  wire       spi_cs_n = uio_in[2];
  wire       spi_sck  = uio_in[3];
  wire       spi_mosi = uio_in[4];
  wire       spi_miso;             // -> uio[5]
  wire       mon_out;              // -> uio[6]
  wire       tx_out;               // -> uio[7] (output only when TX_EN = 1)

  // ------------------------------------------------------------------
  // Reset synchroniser: rst_n asserts asynchronously, but is released
  // synchronously to clk, so the large clk-domain reset tree always has a
  // full clock period (no recovery/removal violations).
  // ------------------------------------------------------------------
  reg rst_s1, rst_n_s;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      rst_s1  <= 1'b0;
      rst_n_s <= 1'b0;
    end else begin
      rst_s1  <= 1'b1;
      rst_n_s <= rst_s1;
    end

  // ------------------------------------------------------------------
  // SPI configuration registers (clk domain)
  //   0x00 CFG : [1:0] TRIM_SPI  [2] TRIM_SRC (1 = use TRIM_SPI)
  //              [3] CAL_SPI (OR'd with the CAL pin)  [7:4] CALW
  //              CAL window = 2^(10 + min(CALW,10)) clk cycles; reset CALW=6 -> 2^16
  //   0x01 MON : [2:0] MON_SRC (0 off, 1 TDC fast, 2 TDC slow, 4..7 sensor ring 0..3)
  //              [7:4] MON_DIV (uio[6] = ring / 2^(MON_DIV+1); values > 9 are stored as 9)
  //   0x02 SNS : [1:0] SNS_A  [3:2] SNS_B  [4] SNS_EN
  //              SNS_EN=1: CAL counts sensor ring A (in the "fast" counter) and
  //              sensor ring B (in the "slow" counter); the TDC rings stay off.
  //   0x03 TXC : [0] TX_EN (pulse/echo mode, uio[7] becomes the TX output)
  //              [1] TX_POL (1 = idle high, pulse low)
  //              [3:2] BLANK_UNIT: 1, 16, 256, 65536 clk cycles
  //              [7:4] TX_W: TX pulse width = 2^TX_W clk cycles
  //   0x04 BLANK: STOP is ignored until BLANK * unit clk cycles after START
  //              (TX mode: after the TX edge). 0 = no blanking.
  //   0x05 TRIMF: [1:0] fast-ring trim (0 inv = reference, 1 nand2, 2 nor2,
  //              3 nor3). Lets you compensate wiring mismatch between the rings.
  //              [2] INV: inverted mode, for a chip/trim where the "fast" ring is
  //              actually SLOWER (CAL: Tf > Ts). See the phase detector below.
  // ------------------------------------------------------------------
  wire       spi_wr;
  wire [6:0] spi_addr;
  wire [7:0] spi_wdata;
  reg  [7:0] spi_rdata;

  reg [7:0] r_cfg;
  reg [6:0] r_mon;  // {MON_DIV, MON_SRC}
  reg [4:0] r_sns;
  reg [7:0] r_txc;
  reg [7:0] r_blank;
  reg [2:0] r_trimf;
  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) begin
      r_cfg   <= 8'h60;
      r_mon   <= 7'h00;
      r_sns   <= 5'h04;  // A = inv ring, B = nor4 ring, sensor mode off
      r_txc   <= 8'h00;
      r_blank <= 8'h00;
      r_trimf <= 3'd0;
    end else if (spi_wr) begin
      case (spi_addr)
        7'h00: r_cfg   <= spi_wdata;
        // MON_DIV clamped to 9 here (not after the register) to keep the
        // comparator out of the register -> mux -> uio[6] output path
        7'h01: r_mon   <= {(spi_wdata[7:4] > 4'd9) ? 4'd9 : spi_wdata[7:4], spi_wdata[2:0]};
        7'h02: r_sns   <= spi_wdata[4:0];
        7'h03: r_txc   <= spi_wdata;
        7'h04: r_blank <= spi_wdata;
        7'h05: r_trimf <= spi_wdata[2:0];
        default: ;
      endcase
    end

  wire [1:0] trim     = r_cfg[2] ? r_cfg[1:0] : trim_pin;  // slow ring
  wire [1:0] trim_f   = r_trimf[1:0];                       // fast ring
  wire       pd_inv   = r_trimf[2];                         // inverted mode
  wire       cal_spi  = r_cfg[3];
  wire [3:0] calw     = (r_cfg[7:4] > 4'd10) ? 4'd10 : r_cfg[7:4];
  wire [2:0] mon_src  = r_mon[2:0];
  wire [3:0] mon_div  = r_mon[6:3];  // already clamped to 0..9
  wire [1:0] sns_a    = r_sns[1:0];
  wire [1:0] sns_b    = r_sns[3:2];
  wire       sns_en   = r_sns[4];
  wire       tx_en    = r_txc[0];
  wire       tx_pol   = r_txc[1];
  wire [1:0] blank_u  = r_txc[3:2];
  wire [3:0] tx_w     = r_txc[7:4];
  wire       blank_0  = (r_blank == 8'd0);

  spi_slave u_spi (
      .clk(clk), .rst_n(rst_n_s),
      .cs_n_in(spi_cs_n), .sck_in(spi_sck), .mosi_in(spi_mosi), .miso(spi_miso),
      .wr_en(spi_wr), .addr(spi_addr), .wr_data(spi_wdata), .rd_data(spi_rdata)
  );

  // ------------------------------------------------------------------
  // clk domain: synchronisers for everything coming in asynchronously
  // ------------------------------------------------------------------
  wire arm_s, cal_s, tdc_done_s, start_s, stop_s;
  wire tdc_done_raw;  // from the ring domain (see below)
  reg  start_seen, stop_seen;  // ring domain (see below)

  sync2 u_sync_arm  (.clk(clk), .rst_n(rst_n_s), .d(arm_in),       .q(arm_s));
  sync2 u_sync_cal  (.clk(clk), .rst_n(rst_n_s), .d(cal_in),       .q(cal_s));
  sync2 u_sync_done (.clk(clk), .rst_n(rst_n_s), .d(tdc_done_raw), .q(tdc_done_s));
  sync2 u_sync_strt (.clk(clk), .rst_n(rst_n_s), .d(start_seen),   .q(start_s));
  sync2 u_sync_stop (.clk(clk), .rst_n(rst_n_s), .d(stop_seen),    .q(stop_s));

  // ring_rst_n: glitch-free (it is a flop) async reset for the ring domain.
  //             It drives a large reset tree, so it is NOT used as data in the
  //             clk domain; armed_q (built from arm_s, rises one cycle later,
  //             falls together with ring_rst_n) is used there instead.
  //             This keeps the long reset-tree delay out of clk-domain paths
  //             (fixes the ss/125C setup violation of the first version).
  // mode_cal / mode_sns / mode_tx: latched only while ARM is high, so they
  //             are static during a measurement. CAL wins over TX.
  reg ring_rst_n;
  reg arm_d;
  reg armed_q;
  reg mode_cal;
  reg mode_sns;
  reg mode_tx;
  reg cnt_clr_q;  // = ~armed_q, a separate flop just for the window/coarse
                  // counter block (keeps its 30-flop fanout off armed_q;
                  // written as an OR so synthesis cannot merge the two)
  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) begin
      ring_rst_n <= 1'b0;
      arm_d      <= 1'b1;
      armed_q    <= 1'b0;
      cnt_clr_q  <= 1'b1;
      mode_cal   <= 1'b0;
      mode_sns   <= 1'b0;
      mode_tx    <= 1'b0;
    end else begin
      ring_rst_n <= ~arm_s;
      arm_d      <= arm_s;
      armed_q    <= ~arm_s & ~arm_d;
      cnt_clr_q  <= arm_s | arm_d;
      if (arm_s) begin
        mode_cal <= cal_s | cal_spi;
        mode_sns <= (cal_s | cal_spi) & sns_en;
        mode_tx  <= ~(cal_s | cal_spi) & tx_en;
      end
    end

  // ------------------------------------------------------------------
  // clk domain: one counter, two jobs (mode is static while armed)
  //
  // CAL mode: calibration window. cal_run is high for exactly 2^N clk cycles
  //   (N = 10 + calw), then DONE follows 16 cycles later (rings stopped,
  //   ripple counters settled). Counting stops at DONE, long before bit N+1
  //   could be reached, so bit N alone tells "window over".
  //
  // TDC mode: coarse (Nutt-style) clk counter. Counts while the synchronised
  //   START is seen and the synchronised STOP is not, so
  //   coarse = interval / Tclk  (+-1, both synchronisers have the same delay).
  //   TX mode: counts from ARM instead; the TX pulse rises on the clk edge
  //   where the count goes 0 -> 1 and lasts 2^TX_W cycles (it ends early if
  //   the echo arrives before that - use BLANK to prevent it), so
  //   coarse = interval / Tclk + const.
  //   Saturates at 2^31 (~43 s at 50 MHz) = coarse overflow. It keeps counting
  //   after the rings give up (OVF_SLOW + DONE, ~31-46 ms) until STOP arrives.
  //
  // STOP blanking: stop_open_q rises once the count reaches BLANK * unit;
  //   until then STOP edges are ignored (only if BLANK != 0).
  // ------------------------------------------------------------------
  reg [CALC_W-1:0] cal_cnt;
  reg              cal_run;
  reg              cal_done;
  reg              tx_q;
  reg              stop_open_q;
  wire [10:0]      cal_hi  = cal_cnt[20:10];
  wire             cal_bit = cal_hi[calw];
  wire             cnt_ovf = cal_cnt[CALC_W-1];

  // Increment enable, registered (cnt_inc_q) so that the mode / START / STOP
  // decoding is not in front of the 22-bit counter's next-state logic (that
  // path failed setup at ss/125C). Everything therefore starts and stops one
  // cycle later, which only shifts the coarse count by a constant.
  reg  cnt_inc_q;

  // The 32-bit increment is split in two 16-bit halves: the upper half steps
  // when the lower half wraps, using a REGISTERED "lower half is all ones"
  // flag, so the longest carry chain is 16 bits (a 32-bit chain failed setup
  // at ss/125C). The count is exactly the same as a plain 32-bit counter.
  reg         lo_ones_q;  // cal_cnt[15:0] == 16'hFFFF
  wire [15:0] cnt_lo_next = cal_cnt[15:0] + 16'd1;
  wire cnt_inc      = cnt_inc_q & ~cnt_ovf;
  wire cal_done_set = cal_bit & (cal_cnt[3:0] == 4'hF);
  wire cnt_inc_d    = mode_cal ? ~cal_done & ~(cnt_inc & cal_done_set)
                               : ~stop_s & (mode_tx | start_s);

  // TX pulse: high while count < 2^TX_W
  wire [15:0] tx_hmask;  // bit i set when i >= TX_W
  genvar gi;
  generate
    for (gi = 0; gi < 16; gi = gi + 1) begin : g_txm
      assign tx_hmask[gi] = (tx_w <= gi);
    end
  endgenerate
  wire tx_on = ~|(cal_cnt[15:0] & tx_hmask) & ~|cal_cnt[CALC_W-1:16];

  // Blanking compare: count (in units) >= BLANK
  reg [7:0] cnt_unit;
  reg       cnt_unit_hi;  // count in units >= 256
  always @(*) begin
    case (blank_u)
      2'd0: begin cnt_unit = cal_cnt[7:0];   cnt_unit_hi = |cal_cnt[31:8];  end
      2'd1: begin cnt_unit = cal_cnt[11:4];  cnt_unit_hi = |cal_cnt[31:12]; end
      2'd2: begin cnt_unit = cal_cnt[15:8];  cnt_unit_hi = |cal_cnt[31:16]; end
      default: begin cnt_unit = cal_cnt[23:16]; cnt_unit_hi = |cal_cnt[31:24]; end
    endcase
  end
  wire blank_over = cnt_unit_hi | (cnt_unit >= r_blank);

  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) begin
      cal_cnt     <= 0;
      cal_run     <= 1'b0;
      cal_done    <= 1'b0;
      tx_q        <= 1'b0;
      stop_open_q <= 1'b0;
      cnt_inc_q   <= 1'b0;
      lo_ones_q   <= 1'b0;
    end else if (cnt_clr_q) begin
      cal_cnt     <= 0;
      cal_run     <= 1'b0;
      cal_done    <= 1'b0;
      tx_q        <= 1'b0;
      stop_open_q <= 1'b0;
      cnt_inc_q   <= 1'b0;
      lo_ones_q   <= 1'b0;
    end else begin
      cnt_inc_q <= cnt_inc_d;
      if (cnt_inc) begin
        cal_cnt[15:0] <= cnt_lo_next;
        lo_ones_q     <= (cnt_lo_next == 16'hFFFF);
        if (lo_ones_q) cal_cnt[CALC_W-1:16] <= cal_cnt[CALC_W-1:16] + 1'b1;
      end
      if (mode_cal) begin
        if (cnt_inc) begin
          cal_run <= ~cal_bit;
          if (cal_done_set) cal_done <= 1'b1;
        end
      end else begin
        // an accepted echo (or counter overflow) ends the pulse early
        tx_q <= mode_tx & tx_on & cnt_inc & ~stop_s;
        if ((mode_tx | start_s) & blank_over) stop_open_q <= 1'b1;
      end
    end

  // STOP enable for the ring domain: a flop (or a static config bit), so
  // it never glitches. A STOP edge right at the end of the blanking time may
  // or may not be accepted.
  wire stop_en = blank_0 | stop_open_q;

  // TDC done: one more flop after the synchroniser gives the ripple counters
  // >= 40 ns to settle after the rings stop.
  reg tdc_done_q;
  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) tdc_done_q <= 1'b0;
    else tdc_done_q <= tdc_done_s & armed_q & ~mode_cal;

  wire done = mode_cal ? cal_done : tdc_done_q;

  // ------------------------------------------------------------------
  // Ring domain: TDC
  // ------------------------------------------------------------------
  wire rr_n = ring_rst_n;

  // START / STOP edge capture. These flops are clocked directly by the pins
  // (no synchroniser - that would destroy the timing we want to measure).
  // In TX mode START comes from the TX flop instead of the pin (static mux).
  wire start_clk = mode_tx ? tx_q : start_in;
  always @(posedge start_clk or negedge rr_n)
    if (!rr_n) start_seen <= 1'b0;
    else start_seen <= ~mode_cal;

  always @(posedge stop_in or negedge rr_n)
    if (!rr_n) stop_seen <= 1'b0;
    else stop_seen <= ~mode_cal & stop_en;

  wire              slow_tap, fast_tap;
  wire [CNT_W-1:0]  slow_cnt, fast_cnt;
  reg               hit;     // set on the fast RISING edge after catch-up
  reg               halt_q;  // set on the following fast FALLING edge

  wire ovf_fast = fast_cnt[FAST_OVF_B] & ~mode_cal;  // fast never caught up
  wire ovf_slow = slow_cnt[SLOW_OVF_B] & ~mode_cal;  // interval far too long
  // Inverted mode (pd_inv, Tf > Ts): the fast edge now DRIFTS AWAY from the
  // slow edge, and the same 1,1,0 sample pattern marks the fast edge passing
  // the slow ring's FALLING edge - a deterministic point, so the result is
  // still Ns*Ts - Nf*Tf + const (resolution |Ts - Tf|, the constant is removed
  // by the zero-offset calibration). But there the NEXT slow rising edge is
  // ~Ts/2 after `hit`, i.e. right where halt_q would stop the rings - so in
  // this mode the rings are stopped by `hit` itself (static config bit AND a
  // flop: glitch-free).
  wire halt     = halt_q | (pd_inv & hit) | ovf_fast | ovf_slow;

  // Each term is a flop output that changes at most once per measurement,
  // so these enables do not glitch.
  wire cal_tdc = cal_run & ~mode_sns;
  wire en_slow = (start_seen & ~halt) | cal_tdc;
  wire en_fast = (stop_seen  & ~halt) | cal_tdc;

  tdc_ring #(.SLOW(1)) u_ring_slow (.en(en_slow), .trim(trim), .tap(slow_tap));
  tdc_ring #(.SLOW(0)) u_ring_fast (.en(en_fast), .trim(trim_f), .tap(fast_tap));

  // ------------------------------------------------------------------
  // Sensor ring bank (temperature / supply)
  // Sensor-CAL (CAL with SNS_EN=1): rings A and B run for the CAL window and
  // are counted by the fast / slow counters. A ring selected as monitor
  // source also runs (any time). Enables are ANDs of flops and static config
  // bits -> no glitches.
  // ------------------------------------------------------------------
  wire [3:0] sns_tap;
  genvar g;
  generate
    for (g = 0; g < 4; g = g + 1) begin : g_sns
      wire en = (cal_run & mode_sns & ((sns_a == g) | (sns_b == g)))
              | (mon_src == (3'd4 + g));
      sns_ring #(.TYPE(g)) u_ring (.en(en), .tap(sns_tap[g]));
    end
  endgenerate

  // Counter clock select (static during a run)
  wire cnt_fast_clk = mode_sns ? sns_tap[sns_a] : fast_tap;
  wire cnt_slow_clk = mode_sns ? sns_tap[sns_b] : slow_tap;

  // Ripple counters: TDC mode = laps until catch-up, CAL mode = cycles in window
  ripple_counter #(.W(CNT_W)) u_cnt_slow (.clk(cnt_slow_clk), .rst_n(rr_n), .q(slow_cnt));
  ripple_counter #(.W(CNT_W)) u_cnt_fast (.clk(cnt_fast_clk), .rst_n(rr_n), .q(fast_cnt));

  // Phase detector, clocked by the fast ring.
  //   pd_q    = slow ring level sampled at this fast edge (may go metastable;
  //             it has a whole ring period to resolve before it is used)
  //   pd_prev = the previous sample
  // The slow tap is high during the first half of each slow period, so the
  // sample sequence ...1,1,0 means the fast edge just moved from "after" to
  // "before" a slow rising edge: catch-up.
  reg pd_q, pd_prev;
  always @(posedge fast_tap or negedge rr_n)
    if (!rr_n) begin
      pd_q    <= 1'b0;
      pd_prev <= 1'b0;
      hit     <= 1'b0;
    end else begin
      pd_q    <= slow_tap;
      pd_prev <= pd_q;
      if (pd_prev & ~pd_q & ~mode_cal) hit <= 1'b1;
    end

  // Stop BOTH rings half a fast period after `hit`. Why not stop them at
  // `hit` directly? At that instant the slow ring's next rising edge is only
  // D..2D (tens to hundreds of ps) away, so whether it still gets counted
  // would be a race against the stop path -> Ns randomly off by one, i.e. an
  // error of a whole period. Half a period later the slow tap is safely in
  // its high phase (its edge happened 0..2D ago, the next one is ~Ts/2 away)
  // and the fast tap is low, so both rings stop with a deterministic count.
  always @(negedge fast_tap or negedge rr_n)
    if (!rr_n) halt_q <= 1'b0;
    else if (hit) halt_q <= 1'b1;

  // DONE source in TDC mode (monotonic 0->1 during a run, so a single
  // synchroniser on the OR is safe)
  assign tdc_done_raw = halt;

  // ------------------------------------------------------------------
  // Ring monitor: selected ring / 2^(MON_DIV+1) on uio[6]
  // ------------------------------------------------------------------
  reg mon_rst_n;
  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) mon_rst_n <= 1'b0;
    else mon_rst_n <= (mon_src != 3'd0);

  reg mon_tap;
  always @(*) begin
    case (mon_src)
      3'd1: mon_tap = fast_tap;
      3'd2: mon_tap = slow_tap;
      3'd4: mon_tap = sns_tap[0];
      3'd5: mon_tap = sns_tap[1];
      3'd6: mon_tap = sns_tap[2];
      3'd7: mon_tap = sns_tap[3];
      default: mon_tap = 1'b0;
    endcase
  end

  wire [MON_W-1:0] mon_cnt;
  ripple_counter #(.W(MON_W)) u_cnt_mon (.clk(mon_tap), .rst_n(mon_rst_n), .q(mon_cnt));
  assign mon_out = mon_cnt[mon_div];

  // ------------------------------------------------------------------
  // Readout
  // ------------------------------------------------------------------
  wire [7:0] status = {armed_q,     // [7] armed
                       mode_cal,    // [6] calibration mode
                       stop_seen,   // [5] STOP edge seen
                       start_seen,  // [4] START edge seen
                       ovf_slow,    // [3] interval too long
                       ovf_fast,    // [2] fast ring never caught up (bad trim?)
                       hit,         // [1] catch-up detected = valid measurement
                       done};       // [0] DONE

  wire [7:0] id_byte = {ID_NIBBLE, mode_sns, cal_run, trim};

  // The 8 result bytes (parallel readout via SEL, and SPI 0x08..0x0F)
  wire [7:0] rb[0:7];
  assign rb[0] = fast_cnt[7:0];    // laps L  (CAL: fast / sensor A cycles)
  assign rb[1] = fast_cnt[15:8];   // laps H
  assign rb[2] = fast_cnt[23:16];
  assign rb[3] = slow_cnt[7:0];    // slow laps L (CAL: slow / sensor B cycles)
  assign rb[4] = slow_cnt[15:8];
  assign rb[5] = slow_cnt[23:16];
  assign rb[6] = status;
  assign rb[7] = id_byte;

  // Coarse counter status
  wire [7:0] status2 = {mode_tx,     // [7] pulse/echo (TX) mode
                        tx_q,        // [6] TX pulse active
                        stop_en,     // [5] STOP accepted (blanking over)
                        start_s,     // [4] START seen (synchronised)
                        stop_s,      // [3] STOP seen (synchronised)
                        cnt_ovf & ~mode_cal,  // [2] coarse counter overflow
                        2'b00};

  // SPI register map (read)
  //   0x00..0x05 configuration registers
  //   0x07       VERSION
  //   0x08..0x0F the 8 result bytes (same order as SEL 0..7)
  //   0x10..0x13 coarse counter (CAL mode: window counter), 0x14 status2
  always @(*) begin
    casez (spi_addr)
      7'h00:      spi_rdata = r_cfg;
      7'h01:      spi_rdata = {r_mon[6:3], 1'b0, r_mon[2:0]};
      7'h02:      spi_rdata = {3'b000, r_sns};
      7'h03:      spi_rdata = r_txc;
      7'h04:      spi_rdata = r_blank;
      7'h05:      spi_rdata = {5'd0, r_trimf};
      7'h07:      spi_rdata = VERSION;
      7'b0001???: spi_rdata = rb[spi_addr[2:0]];
      7'h10:      spi_rdata = cal_cnt[7:0];
      7'h11:      spi_rdata = cal_cnt[15:8];
      7'h12:      spi_rdata = cal_cnt[23:16];
      7'h13:      spi_rdata = cal_cnt[31:24];
      7'h14:      spi_rdata = status2;
      default:    spi_rdata = 8'h00;
    endcase
  end

  // Registered parallel readout: SEL (async pin) -> flop -> uo_out. Adds one
  // clk cycle of latency but makes the pin-to-pin path synchronous (the
  // combinational SEL -> uo_out path broke the 4 ns + 4 ns IO budget at ss).
  reg [7:0] uo_q;
  always @(posedge clk or negedge rst_n_s)
    if (!rst_n_s) uo_q <= 8'h00;
    else uo_q <= rb[sel];

  // TX output: tx_q is a flop, TX_POL a static config bit
  assign tx_out  = tx_q ^ tx_pol;

  assign uo_out  = uo_q;
  //               [7]     [6]      [5]       [4:1] inputs  [0]
  assign uio_out = {tx_out, mon_out, spi_miso, 4'b0000,     done};
  // DONE, MISO, MON are always outputs; uio[7] (TX) only when TX_EN = 1
  assign uio_oe  = {tx_en, 7'b110_0001};

  // List all unused inputs to prevent warnings
  wire _unused = &{ena, uio_in[7:5], uio_in[0], 1'b0};

endmodule
