/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * Asynchronous ripple counter.
 *
 * Bit 0 toggles on every rising edge of `clk`; bit i toggles on every falling
 * edge of bit i-1. Each flop only ever sees 1/2^i of the input frequency, so
 * only the first flop has to keep up with a ~180 MHz ring - a synchronous
 * counter would need a 24-bit carry chain to settle in one ring period.
 *
 * The price: the outputs ripple (are briefly inconsistent) while counting, so
 * the value may only be read once the input clock has STOPPED and the ripple
 * has settled (~W flop delays). The top level guarantees this by stopping the
 * rings and synchronising DONE through several clk flops before anyone reads.
 */

`default_nettype none

module ripple_counter #(
    parameter W = 24
) (
    input  wire         clk,    // count input (a ring oscillator tap)
    input  wire         rst_n,  // asynchronous clear
    output wire [W-1:0] q
);

  // One separate reg per bit (rather than one vector written from several
  // always blocks) keeps linters happy about multiple drivers.
  genvar i;
  generate
    for (i = 0; i < W; i = i + 1) begin : g_bit
      reg b;
      if (i == 0) begin : g_first
        always @(posedge clk or negedge rst_n)
          if (!rst_n) b <= 1'b0;
          else b <= ~b;
      end else begin : g_next
        always @(negedge q[i-1] or negedge rst_n)
          if (!rst_n) b <= 1'b0;
          else b <= ~b;
      end
      assign q[i] = b;
    end
  endgenerate

endmodule
