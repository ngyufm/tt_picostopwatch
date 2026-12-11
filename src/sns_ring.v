/*
 * Copyright (c) 2026 ngyufm
 * SPDX-License-Identifier: Apache-2.0
 *
 * Temperature/voltage sensor ring oscillator, built ONLY from explicitly
 * instantiated GF180 standard cells (gf180mcu_fd_sc_mcu7t5v0).
 *
 *   en ── NAND2 ─ n0 ─ stage ─ n1 ─ ... ─ stage ─ nN ─┐
 *          └──────────────────────────────────────────┘
 *              └─ INV_2 ─ tap (to counter / monitor)
 *
 * All rings slow down by ~0.24 %/°C and speed up by ~0.03 %/mV (3.3 V), but
 * the ratio between the two differs slightly between cell types. Counting two
 * DIFFERENT rings over the same window gives two equations in (dT, dV), so
 * temperature can be separated from supply drift. ngspice sweeps (typical,
 * ss and ff corners, -20..85 °C) picked these types:
 *
 *   TYPE 0  inv    : NAND2 + 8 x inv_1              reference ring
 *   TYPE 1  nor4   : NAND2 + 8 x nor4_1             best partner at tt / ff
 *   TYPE 2  xor2   : NAND2 + 8 x xor2_1 (A2 = 1)    consistent hedge at all corners
 *   TYPE 3  mux2   : NAND2 + 4 x (mux2_1 + inv_1)   best partner at ss
 *
 * (A delay-cell ring was dropped: the dly* cells are excluded from the flow
 * because the resizer used them as 4.6 ns "buffers".)
 *
 * Inversions round each loop are odd (9 or 5), so the loop oscillates when
 * en=1 and settles with n0=1 / tap=0 when en=0.
 *
 * INTENTIONAL COMBINATIONAL LOOP: every instance/net name contains "ringosc",
 * so RSZ_DONT_TOUCH_RX (src/config.json) keeps the resizer away from it.
 */

`default_nettype none

module sns_ring #(
    parameter TYPE = 0
) (
    input  wire en,   // 1 = run, 0 = stop
    output wire tap   // buffered output, rest = 0
);

  localparam N_NODES = 9;  // n0..n8 (8 cells after the enable NAND)

  (* keep *) wire [N_NODES-1:0] ringosc_n;

  (* keep, dont_touch = "true" *)
  gf180mcu_fd_sc_mcu7t5v0__nand2_1 ringosc_en (
      .A1(en),
      .A2(ringosc_n[N_NODES-1]),
      .ZN(ringosc_n[0])
  );

  genvar i;
  generate
    for (i = 0; i < N_NODES - 1; i = i + 1) begin : g_ringosc_st
      if (TYPE == 1) begin : g_nor4
        (* keep, dont_touch = "true" *)
        gf180mcu_fd_sc_mcu7t5v0__nor4_1 ringosc_c (
            .A1(ringosc_n[i]),
            .A2(1'b0),
            .A3(1'b0),
            .A4(1'b0),
            .ZN(ringosc_n[i+1])
        );
      end else if (TYPE == 2) begin : g_xor
        (* keep, dont_touch = "true" *)
        gf180mcu_fd_sc_mcu7t5v0__xor2_1 ringosc_c (
            .A1(ringosc_n[i]),
            .A2(1'b1),
            .Z (ringosc_n[i+1])
        );
      end else if (TYPE == 3 && (i % 2 == 0)) begin : g_mux
        (* keep, dont_touch = "true" *)
        gf180mcu_fd_sc_mcu7t5v0__mux2_1 ringosc_c (
            .I0(ringosc_n[i]),
            .I1(1'b0),
            .S (1'b0),
            .Z (ringosc_n[i+1])
        );
      end else begin : g_inv
        (* keep, dont_touch = "true" *)
        gf180mcu_fd_sc_mcu7t5v0__inv_1 ringosc_c (
            .I (ringosc_n[i]),
            .ZN(ringosc_n[i+1])
        );
      end
    end
  endgenerate

  (* keep, dont_touch = "true" *)
  gf180mcu_fd_sc_mcu7t5v0__inv_2 ringosc_tap (
      .I (ringosc_n[0]),
      .ZN(tap)
  );

endmodule
