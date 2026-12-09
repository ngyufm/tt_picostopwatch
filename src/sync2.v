/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * Classic two-flop synchroniser. The first flop may go metastable when `d`
 * changes close to a clk edge; it gets a whole clock period (20 ns) to
 * resolve before the second flop samples it.
 */

`default_nettype none

module sync2 (
    input  wire clk,
    input  wire rst_n,
    input  wire d,      // asynchronous input
    output wire q       // synchronised to clk
);

  reg s1, s2;
  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      s1 <= 1'b0;
      s2 <= 1'b0;
    end else begin
      s1 <= d;
      s2 <= s1;
    end

  assign q = s2;

endmodule
