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
 * window of 2^16 clk cycles). sw/tdc_convert.py does the arithmetic.
 *
 * Clock domains:
 *   clk          : control, synchronisers, calibration window, DONE
 *   ring domain  : flops clocked by the ring taps or by the START/STOP pins.
 *                  Reset asynchronously by ring_rst_n (a clean clk-domain flop).
 * Every signal entering the clk domain goes through a 2-flop synchroniser.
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
  localparam CAL_LOG2   = 16;  // calibration window = 2^16 clk cycles
  localparam FAST_OVF_B = 12;  // no catch-up after 2^12 fast laps -> give up
  localparam SLOW_OVF_B = 23;  // interval > 2^23 slow laps (~45 ms) -> give up
  localparam [3:0] ID_NIBBLE = 4'hA;

  // ------------------------------------------------------------------
  // Pin map
  // ------------------------------------------------------------------
  wire       start_in = ui_in[0];  // rising edge = START
  wire       stop_in  = ui_in[1];  // rising edge = STOP
  wire       arm_in   = ui_in[2];  // 1 = clear/hold, 0 = armed
  wire [1:0] trim     = ui_in[4:3];
  wire [2:0] sel      = ui_in[7:5];
  wire       cal_in   = uio_in[1]; // 1 = calibration mode

  // ------------------------------------------------------------------
  // clk domain: synchronisers for everything coming in asynchronously
  // ------------------------------------------------------------------
  wire arm_s, cal_s, tdc_done_s;
  wire tdc_done_raw;  // from the ring domain (see below)

  sync2 u_sync_arm  (.clk(clk), .rst_n(rst_n), .d(arm_in),       .q(arm_s));
  sync2 u_sync_cal  (.clk(clk), .rst_n(rst_n), .d(cal_in),       .q(cal_s));
  sync2 u_sync_done (.clk(clk), .rst_n(rst_n), .d(tdc_done_raw), .q(tdc_done_s));

  // ring_rst_n: glitch-free (it is a flop) async reset for the ring domain.
  // mode_cal:   CAL pin, latched only while ARM is high so it is static during
  //             a measurement (ring-domain logic uses it without a synchroniser).
  reg ring_rst_n;
  reg mode_cal;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      ring_rst_n <= 1'b0;
      mode_cal   <= 1'b0;
    end else begin
      ring_rst_n <= ~arm_s;
      if (arm_s) mode_cal <= cal_s;
    end

  // ------------------------------------------------------------------
  // clk domain: calibration window
  // cal_run is high for exactly 2^CAL_LOG2 clk cycles, then DONE follows
  // 16 cycles later (rings stopped, ripple counters settled).
  // ------------------------------------------------------------------
  reg [CAL_LOG2:0] cal_cnt;
  reg              cal_run;
  reg              cal_done;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      cal_cnt  <= 0;
      cal_run  <= 1'b0;
      cal_done <= 1'b0;
    end else if (!ring_rst_n || !mode_cal) begin
      cal_cnt  <= 0;
      cal_run  <= 1'b0;
      cal_done <= 1'b0;
    end else if (!cal_done) begin
      cal_cnt  <= cal_cnt + 1'b1;
      cal_run  <= ~cal_cnt[CAL_LOG2];
      cal_done <= (cal_cnt == {1'b1, {(CAL_LOG2 - 4) {1'b0}}, 4'hF});
    end

  // TDC done: one more flop after the synchroniser gives the ripple counters
  // >= 40 ns to settle after the rings stop.
  reg tdc_done_q;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) tdc_done_q <= 1'b0;
    else tdc_done_q <= tdc_done_s & ring_rst_n & ~mode_cal;

  wire done = mode_cal ? cal_done : tdc_done_q;

  // ------------------------------------------------------------------
  // Ring domain
  // ------------------------------------------------------------------
  wire rr_n = ring_rst_n;

  // START / STOP edge capture. These flops are clocked directly by the pins
  // (no synchroniser - that would destroy the timing we want to measure).
  reg start_seen, stop_seen;
  always @(posedge start_in or negedge rr_n)
    if (!rr_n) start_seen <= 1'b0;
    else start_seen <= ~mode_cal;

  always @(posedge stop_in or negedge rr_n)
    if (!rr_n) stop_seen <= 1'b0;
    else stop_seen <= ~mode_cal;

  wire              slow_tap, fast_tap;
  wire [CNT_W-1:0]  slow_cnt, fast_cnt;
  reg               hit;     // set on the fast RISING edge after catch-up
  reg               halt_q;  // set on the following fast FALLING edge

  wire ovf_fast = fast_cnt[FAST_OVF_B] & ~mode_cal;  // fast never caught up
  wire ovf_slow = slow_cnt[SLOW_OVF_B] & ~mode_cal;  // interval far too long
  wire halt     = halt_q | ovf_fast | ovf_slow;

  // Each term is a flop output that changes at most once per measurement,
  // so these enables do not glitch.
  wire en_slow = (start_seen & ~halt) | cal_run;
  wire en_fast = (stop_seen  & ~halt) | cal_run;

  tdc_ring #(.SLOW(1)) u_ring_slow (.en(en_slow), .trim(trim), .tap(slow_tap));
  tdc_ring #(.SLOW(0)) u_ring_fast (.en(en_fast), .trim(trim), .tap(fast_tap));

  // Ripple counters: TDC mode = laps until catch-up, CAL mode = cycles in window
  ripple_counter #(.W(CNT_W)) u_cnt_slow (.clk(slow_tap), .rst_n(rr_n), .q(slow_cnt));
  ripple_counter #(.W(CNT_W)) u_cnt_fast (.clk(fast_tap), .rst_n(rr_n), .q(fast_cnt));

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
  // Readout
  // ------------------------------------------------------------------
  wire [7:0] status = {ring_rst_n,  // [7] armed
                       mode_cal,    // [6] calibration mode
                       stop_seen,   // [5] STOP edge seen
                       start_seen,  // [4] START edge seen
                       ovf_slow,    // [3] interval too long
                       ovf_fast,    // [2] fast ring never caught up (bad trim?)
                       hit,         // [1] catch-up detected = valid measurement
                       done};       // [0] DONE

  wire [7:0] id_byte = {ID_NIBBLE, 1'b0, cal_run, trim};

  reg [7:0] rd;
  always @(*) begin
    case (sel)
      3'd0: rd = fast_cnt[7:0];    // laps L  (CAL: fast cycles [7:0])
      3'd1: rd = fast_cnt[15:8];   // laps H
      3'd2: rd = fast_cnt[23:16];
      3'd3: rd = slow_cnt[7:0];    // slow laps L (CAL: slow cycles [7:0])
      3'd4: rd = slow_cnt[15:8];
      3'd5: rd = slow_cnt[23:16];
      3'd6: rd = status;
      default: rd = id_byte;
    endcase
  end

  assign uo_out  = rd;
  assign uio_out = {7'b0, done};
  assign uio_oe  = 8'b0000_0001;  // uio[0] = DONE output, everything else input

  // List all unused inputs to prevent warnings
  wire _unused = &{ena, uio_in[7:2], uio_in[0], 1'b0};

endmodule
