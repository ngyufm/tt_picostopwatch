/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * SPI slave (mode 0: SCK idles low, sample on rising edge, MSB first),
 * fully synchronous to clk.
 *
 * CS_n, SCK and MOSI are oversampled through 2-flop synchronisers, so the
 * whole block is ordinary clk-domain logic (no extra clock domain to time).
 * Price: SCK must be slow compared with clk. Keep SCK <= clk/12
 * (about 4 MHz at clk = 50 MHz).
 *
 * One 8-bit shift register serves both directions: every SCK rising edge
 * shifts MOSI in at the bottom and moves the next MISO bit to the top
 * (MISO = sh[7]). MISO changes ~3 clk cycles after the rising edge (~6 for
 * the first bit of a read byte, which is loaded 3 cycles after the address), long
 * after the master has sampled it, and is stable again well before the next
 * rising edge.
 *
 * Frame (CS_n low for the whole frame):
 *   byte 0       : {R/W#, addr[6:0]}  1 = read, 0 = write
 *   byte 1, 2, ..: write -> data written to addr, addr+1, ...
 *                  read  -> MISO returns reg[addr], reg[addr+1], ...
 * CS_n high aborts/finishes the frame at any time. A partial byte is dropped.
 */

`default_nettype none

module spi_slave (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       cs_n_in,
    input  wire       sck_in,
    input  wire       mosi_in,
    output wire       miso,
    // register interface (clk domain)
    output wire       wr_en,    // 1-cycle strobe, wr_data valid with it
    output reg  [6:0] addr,     // address of the current data byte
    output wire [7:0] wr_data,
    input  wire [7:0] rd_data   // combinational read of reg[addr]
);

  wire sel, sck_s, mosi_s;
  sync2 u_sync_cs   (.clk(clk), .rst_n(rst_n), .d(~cs_n_in), .q(sel));  // 1 = selected
  sync2 u_sync_sck  (.clk(clk), .rst_n(rst_n), .d(sck_in),   .q(sck_s));
  sync2 u_sync_mosi (.clk(clk), .rst_n(rst_n), .d(mosi_in),  .q(mosi_s));

  reg       sck_q;
  reg [2:0] bitn;
  reg [7:0] sh;
  reg       first;     // next complete byte is the command byte
  reg       is_read;
  reg [2:0] load;      // one-hot delay: rd_data is loaded into sh 3 clk cycles
                       // after addr changes, so the read mux has 3 cycles to
                       // settle (a 1-cycle path failed setup at ss/125C).
                       // SCK <= clk/12 leaves plenty of time before MISO is used.

  wire       sck_rise = sel & sck_s & ~sck_q;
  wire [7:0] byte_in  = {sh[6:0], mosi_s};
  wire       byte_end = sck_rise & (bitn == 3'd7);

  assign wr_en   = byte_end & ~first & ~is_read;
  assign wr_data = byte_in;

  always @(posedge clk or negedge rst_n)
    if (!rst_n) begin
      sck_q   <= 1'b0;
      bitn    <= 3'd0;
      sh      <= 8'd0;
      first   <= 1'b1;
      is_read <= 1'b0;
      load    <= 3'd0;
      addr    <= 7'd0;
    end else begin
      sck_q <= sck_s;
      load  <= {load[1:0], 1'b0};
      if (!sel) begin
        bitn  <= 3'd0;
        first <= 1'b1;
        sh    <= 8'd0;
        load  <= 3'd0;
      end else if (load[2]) begin
        sh <= rd_data;  // addr was updated 3 cycles ago
      end else if (sck_rise) begin
        sh   <= byte_in;
        bitn <= bitn + 1'b1;
        if (bitn == 3'd7) begin
          if (first) begin
            first   <= 1'b0;
            is_read <= byte_in[7];
            addr    <= byte_in[6:0];
            load    <= {2'b00, byte_in[7]};
          end else begin
            addr <= addr + 1'b1;  // write: wr_en used the old addr this cycle
            load <= {2'b00, is_read};
          end
        end
      end
    end

  assign miso = sh[7];

endmodule
