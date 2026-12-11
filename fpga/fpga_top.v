/*
 * Tang Primer 20K (GW2A-LV18PG256C8/I7) + Dock: functional check of
 * tt_um_ngyufm_stopwatch.
 *
 * The TT design runs directly on the 27 MHz board clock (no PLL), so use
 * --clk-hz 27e6 when converting. An automatic sequencer exercises it:
 *
 *   step 0      : CAL run (2^16 clk cycles)
 *   step 1..16  : TDC run with STOP exactly k = step-1 clk cycles after START
 *                 (k * 37.037 ns - a known interval to check the TDC against)
 *
 * After every step the 8 result bytes are sent over the USB-UART
 * (115200 8N1) as one text line:
 *
 *     C 1 00 47A1000046A000C1A1        (mode, trim, k, bytes 0..7 in hex)
 *     T 1 05 1F000024000093A1
 *
 * fpga/host_monitor.py turns those lines into picoseconds.
 *
 * Keys (active low): S0 (T10) reset, S1 (T3) trim+1, S2 (T2) pause/resume.
 * LEDs (active low): 0 DONE, 1 HIT, 2 OVF_FAST, 3/4 trim, 5 paused.
 */

`default_nettype none

module fpga_top (
    input  wire       clk27,
    input  wire [2:0] key_n,
    output wire [5:0] led_n,
    output wire       uart_tx
);

  // ---------------- reset & keys ----------------
  reg [7:0] por = 0;
  always @(posedge clk27) if (!por[7]) por <= por + 1'b1;

  // ~1.2 kHz key sampling = debounce
  reg [14:0] presc = 0;
  always @(posedge clk27) presc <= presc + 1'b1;
  reg [2:0] k_q0 = 3'b111, k_q1 = 3'b111, k_db = 3'b111, k_prev = 3'b111;
  always @(posedge clk27) begin
    k_q0 <= key_n;
    k_q1 <= k_q0;
    if (presc == 0) k_db <= k_q1;
    k_prev <= k_db;
  end
  wire key0_down = ~k_db[0];
  wire key1_press = k_prev[1] & ~k_db[1];
  wire key2_press = k_prev[2] & ~k_db[2];

  wire rst_n = por[7] & ~key0_down;

  reg [1:0] trim = 2'd1;
  reg paused = 1'b0;
  always @(posedge clk27 or negedge rst_n)
    if (!rst_n) begin
      trim <= 2'd1;
      paused <= 1'b0;
    end else begin
      if (key1_press) trim <= trim + 1'b1;
      if (key2_press) paused <= ~paused;
    end

  // ---------------- device under test ----------------
  reg start = 0, stop = 0, arm = 1, cal = 0;
  reg [2:0] sel = 0;
  wire [7:0] uo_out, uio_out, uio_oe;

  tt_um_ngyufm_stopwatch dut (
      .ui_in  ({sel, trim, arm, stop, start}),
      .uo_out (uo_out),
      .uio_in ({5'b0, 1'b1, cal, 1'b0}),  // CS_n (uio[2]) held high: SPI idle
      .uio_out(uio_out),
      .uio_oe (uio_oe),
      .ena    (1'b1),
      .clk    (clk27),
      .rst_n  (rst_n)
  );
  wire done = uio_out[0];

  // ---------------- sequencer ----------------
  localparam S_CLEAR = 0, S_RELEASE = 1, S_FIRE = 2, S_WAIT = 3, S_READ = 4, S_SEND = 5, S_GAP = 6;
  reg [2:0]  state = S_CLEAR;
  reg [4:0]  step = 0;          // 0 = CAL, 1..16 = TDC with k = step-1
  reg [22:0] t = 0;             // general-purpose timer
  reg [7:0]  res [0:7];
  reg        send_go = 0;
  wire       send_busy;
  wire [3:0] k = step[3:0] - 4'd1;
  wire       is_cal = (step == 0);

  always @(posedge clk27 or negedge rst_n)
    if (!rst_n) begin
      state <= S_CLEAR;
      step <= 0;
      t <= 0;
      start <= 0;
      stop <= 0;
      arm <= 1;
      cal <= 0;
      sel <= 0;
      send_go <= 0;
    end else begin
      send_go <= 1'b0;
      t <= t + 1'b1;
      case (state)
        S_CLEAR: begin  // ARM high, set mode
          arm <= 1; start <= 0; stop <= 0;
          cal <= is_cal;
          if (t == 31) begin t <= 0; state <= S_RELEASE; end
        end
        S_RELEASE: begin  // ARM low, wait for the synchronisers
          arm <= 0;
          if (t == 15) begin t <= 0; state <= is_cal ? S_WAIT : S_FIRE; end
        end
        S_FIRE: begin  // START at t=0, STOP at t=k (same edge when k=0)
          if (t == 0) start <= 1;
          if (t[3:0] == k) begin stop <= 1; t <= 0; state <= S_WAIT; end
        end
        S_WAIT: begin  // wait for DONE (timeout ~0.3 s)
          if (done || &t) begin t <= 0; sel <= 0; state <= S_READ; end
        end
        S_READ: begin  // 4 cycles per byte for the combinational readout mux
          if (t[1:0] == 2'd3) begin
            res[sel] <= uo_out;
            sel <= sel + 1'b1;
            if (sel == 3'd7) begin t <= 0; state <= S_SEND; send_go <= 1'b1; end
          end
        end
        S_SEND: begin
          if (t > 2 && !send_busy) begin t <= 0; state <= S_GAP; end
        end
        default: begin  // S_GAP
          arm <= 1; start <= 0; stop <= 0;
          if (t == 1000 && !paused) begin
            t <= 0;
            step <= (step == 16) ? 5'd0 : step + 1'b1;
            state <= S_CLEAR;
          end else if (t == 1000) t <= 0;
        end
      endcase
    end

  // ---------------- UART line formatter ----------------
  // "M T KK BBBBBBBBBBBBBBBB\r\n" = 25 characters
  function [7:0] hex(input [3:0] n);
    hex = (n < 10) ? ("0" + n) : ("A" + n - 10);
  endfunction

  reg  [4:0] ci = 0;
  reg        sending = 0;
  reg  [7:0] ch;
  reg        tx_go = 0;
  wire       tx_busy;
  reg  [3:0] k_l = 0;
  reg        cal_l = 0;
  reg  [1:0] trim_l = 0;

  always @(*) begin
    case (ci)
      5'd0:  ch = cal_l ? "C" : "T";
      5'd1:  ch = " ";
      5'd2:  ch = "0" + trim_l;
      5'd3:  ch = " ";
      5'd4:  ch = "0";
      5'd5:  ch = hex(k_l);
      5'd6:  ch = " ";
      5'd23: ch = 8'h0D;
      5'd24: ch = 8'h0A;
      default: begin  // 7..22: 16 hex digits, byte 0 first, high nibble first
        ch = hex((ci[0]) ? res[(ci - 7) >> 1][7:4] : res[(ci - 7) >> 1][3:0]);
      end
    endcase
  end

  always @(posedge clk27 or negedge rst_n)
    if (!rst_n) begin
      ci <= 0; sending <= 0; tx_go <= 0;
    end else begin
      tx_go <= 1'b0;
      if (send_go) begin
        sending <= 1'b1; ci <= 0;
        k_l <= k; cal_l <= is_cal; trim_l <= trim;
      end else if (sending && !tx_busy && !tx_go) begin
        tx_go <= 1'b1;
        if (ci == 5'd24) sending <= 1'b0;
      end
      if (tx_go) ci <= ci + 1'b1;
    end
  assign send_busy = sending | tx_busy | tx_go;

  uart_tx #(.CLKS_PER_BIT(234)) u_tx (  // 27e6 / 115200 = 234.4
      .clk  (clk27),
      .rst_n(rst_n),
      .go   (tx_go),
      .data (ch),
      .busy (tx_busy),
      .tx   (uart_tx)
  );

  // ---------------- LEDs (active low) ----------------
  assign led_n = ~{paused, trim, res[6][2], res[6][1], done};

endmodule

module uart_tx #(
    parameter CLKS_PER_BIT = 234
) (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       go,
    input  wire [7:0] data,
    output wire       busy,
    output reg        tx
);
  reg [9:0] sh;
  reg [3:0] nbits;
  reg [8:0] cnt;
  assign busy = (nbits != 0);
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      tx <= 1'b1; nbits <= 0; cnt <= 0; sh <= 10'h3FF;
    end else if (go && !busy) begin
      sh <= {1'b1, data, 1'b0};  // stop, data (LSB first), start
      nbits <= 4'd10;
      cnt <= 0;
    end else if (busy) begin
      tx <= sh[0];
      if (cnt == CLKS_PER_BIT - 1) begin
        cnt <= 0;
        sh <= {1'b1, sh[9:1]};
        nbits <= nbits - 1'b1;
      end else cnt <= cnt + 1'b1;
    end else tx <= 1'b1;
endmodule
