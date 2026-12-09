/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * Gated ring oscillator for the Vernier TDC, built ONLY from explicitly
 * instantiated GF180 standard cells (gf180mcu_fd_sc_mcu7t5v0).
 *
 *   en ──┐
 *        NAND2 ─ n0 ─ INV ─ n1 ─ ... ─ INV ─ n7 ─┬─ BR0 ─┐
 *     ┌──┘  │                                     ├─ BR1 ─┤ MUX4 ─ fb ─┐
 *     │     └─ INV_2 ─ tap (to counters / PD)     ├─ BR2 ─┤ (S=trim)   │
 *     │                                           └─ BR3 ─┘            │
 *     └────────────────────────────────────────────────────────────────┘
 *
 * Inversions around the loop: NAND(1) + 7 INV + branch(1) = 9 = odd, so the
 * loop oscillates when en=1. When en=0 the NAND output is forced high and the
 * ring settles into a known rest state (n0=1, tap=0).
 *
 * THIS IS AN INTENTIONAL COMBINATIONAL LOOP. Every cell carries (* keep *)
 * so Yosys cannot optimise it away, and every instance/net name contains
 * "ringosc" so that RSZ_DONT_TOUCH_RX in src/config.json stops the OpenROAD
 * resizer from buffering, resizing or removing anything in the ring.
 *
 * Fast ring (SLOW=0): all four branches are inv_1           -> period Tf
 * Slow ring (SLOW=1): branches are progressively slower gates:
 *   trim=0 nand2_1  (~ +52 ps per period at 3.3 V typ, ~0.9 %)
 *   trim=1 nor2_1   (~ +147 ps, ~2.6 %)
 *   trim=2 nor3_1   (~ +308 ps, ~5.5 %)
 *   trim=3 nor4_1   (~ +447 ps, ~8 %)
 * Both rings use the SAME trim select on identical mux4 cells, so the mux
 * delay cancels out and only the branch gate differs between the rings.
 * Unused NAND/NOR inputs are tied to their non-controlling value.
 */

`default_nettype none

module tdc_ring #(
    parameter SLOW = 0  // 0 = fast (reference) ring, 1 = slow (trimmable) ring
) (
    input  wire       en,    // 1 = run, 0 = stop and settle to rest state
    input  wire [1:0] trim,  // branch select (see table above)
    output wire       tap    // buffered output; rest = 0, first edge after en = rising
);

  localparam N_INV = 7;  // must be odd (see inversion count above)

  (* keep *) wire [N_INV:0] ringosc_n;   // chain nodes n0..n7
  (* keep *) wire [3:0]     ringosc_br;  // branch outputs into the mux
  (* keep *) wire           ringosc_fb;  // mux output, fed back to the NAND

  // Enable gate: n0 = ~(en & fb)
  (* keep, dont_touch = "true" *)
  gf180mcu_fd_sc_mcu7t5v0__nand2_1 ringosc_nand (
      .A1(en),
      .A2(ringosc_fb),
      .ZN(ringosc_n[0])
  );

  // Inverter chain
  genvar i;
  generate
    for (i = 0; i < N_INV; i = i + 1) begin : g_ringosc_inv
      (* keep, dont_touch = "true" *)
      gf180mcu_fd_sc_mcu7t5v0__inv_1 ringosc_inv (
          .I (ringosc_n[i]),
          .ZN(ringosc_n[i+1])
      );
    end
  endgenerate

  // Four parallel branch gates (each one inverting)
  generate
    if (SLOW) begin : g_ringosc_slow_br
      (* keep, dont_touch = "true" *)
      gf180mcu_fd_sc_mcu7t5v0__nand2_1 ringosc_br0 (
          .A1(ringosc_n[N_INV]),
          .A2(1'b1),
          .ZN(ringosc_br[0])
      );
      (* keep, dont_touch = "true" *)
      gf180mcu_fd_sc_mcu7t5v0__nor2_1 ringosc_br1 (
          .A1(ringosc_n[N_INV]),
          .A2(1'b0),
          .ZN(ringosc_br[1])
      );
      (* keep, dont_touch = "true" *)
      gf180mcu_fd_sc_mcu7t5v0__nor3_1 ringosc_br2 (
          .A1(ringosc_n[N_INV]),
          .A2(1'b0),
          .A3(1'b0),
          .ZN(ringosc_br[2])
      );
      (* keep, dont_touch = "true" *)
      gf180mcu_fd_sc_mcu7t5v0__nor4_1 ringosc_br3 (
          .A1(ringosc_n[N_INV]),
          .A2(1'b0),
          .A3(1'b0),
          .A4(1'b0),
          .ZN(ringosc_br[3])
      );
    end else begin : g_ringosc_fast_br
      genvar j;
      for (j = 0; j < 4; j = j + 1) begin : g_br
        (* keep, dont_touch = "true" *)
        gf180mcu_fd_sc_mcu7t5v0__inv_1 ringosc_fbr (
            .I (ringosc_n[N_INV]),
            .ZN(ringosc_br[j])
        );
      end
    end
  endgenerate

  // Trim mux closes the loop
  (* keep, dont_touch = "true" *)
  gf180mcu_fd_sc_mcu7t5v0__mux4_1 ringosc_mux (
      .I0(ringosc_br[0]),
      .I1(ringosc_br[1]),
      .I2(ringosc_br[2]),
      .I3(ringosc_br[3]),
      .S0(trim[0]),
      .S1(trim[1]),
      .Z (ringosc_fb)
  );

  // Output tap: a separate inverter on n0, so the counter / phase-detector
  // flops hanging off `tap` do not load the ring itself unevenly.
  (* keep, dont_touch = "true" *)
  gf180mcu_fd_sc_mcu7t5v0__inv_2 ringosc_tap (
      .I (ringosc_n[0]),
      .ZN(tap)
  );

endmodule
