/*
 * SIMULATION ONLY - behavioural models of the GF180 standard cells that
 * src/tdc_ring.v instantiates, with #(rise, fall) delays.
 *
 * The official PDK "functional" models have ZERO delay, so a ring built from
 * them would oscillate infinitely fast and hang the simulator. These models
 * give the rings a realistic period instead. Delays are taken from the
 * gf180mcu_fd_sc_mcu7t5v0 tt_025C_3v30 liberty tables (input slew ~0.25 ns,
 * load ~7-20 fF), i.e. the corner Tiny Tapeout signs off GF180 at.
 *
 * Continuous-assign delays are inertial: pulses shorter than the delay are
 * swallowed, just like a real gate would.
 *
 * Expected periods (period = sum of rise+fall delays round the loop):
 *   fast ring : nand 0.442 + 7*inv 0.39 + inv 0.39 + mux 1.885 = 5.447 ns
 *   slow ring : trim0 +0.052 / trim1 +0.147 / trim2 +0.308 / trim3 +0.447 ns
 *   sensor rings (sns_ring.v): inv 3.562, nor4 7.138, xor2 7.082, mux2 5.682 ns
 */

`timescale 1ns / 1ps
`default_nettype none

module gf180mcu_fd_sc_mcu7t5v0__inv_1 (input wire I, output wire ZN);
  assign #(0.240, 0.150) ZN = ~I;
endmodule

module gf180mcu_fd_sc_mcu7t5v0__inv_2 (input wire I, output wire ZN);
  assign #(0.260, 0.160) ZN = ~I;
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nand2_1 (input wire A1, input wire A2, output wire ZN);
  // Used both as the ring enable gate and as slow branch 0. A real enable gate
  // drives a heavier load, but what matters here is that both rings share it.
  assign #(0.248, 0.194) ZN = ~(A1 & A2);
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nor2_1 (input wire A1, input wire A2, output wire ZN);
  assign #(0.350, 0.187) ZN = ~(A1 | A2);
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nor3_1 (input wire A1, input wire A2, input wire A3, output wire ZN);
  assign #(0.480, 0.218) ZN = ~(A1 | A2 | A3);
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nor4_1 (input wire A1, input wire A2, input wire A3, input wire A4,
                                        output wire ZN);
  assign #(0.584, 0.253) ZN = ~(A1 | A2 | A3 | A4);
endmodule

module gf180mcu_fd_sc_mcu7t5v0__mux4_1 (input wire I0, input wire I1, input wire I2, input wire I3,
                                        input wire S0, input wire S1, output wire Z);
  wire sel = S1 ? (S0 ? I3 : I2) : (S0 ? I1 : I0);
  assign #(0.855, 1.030) Z = sel;
endmodule

// Sensor-ring cells (src/sns_ring.v). Delays scaled from the ngspice ring
// sweeps (C:\Users\Joel\eda\ringsim), scaled like inv_1 above.
module gf180mcu_fd_sc_mcu7t5v0__xor2_1 (input wire A1, input wire A2, output wire Z);
  assign #(0.420, 0.410) Z = A1 ^ A2;
endmodule

module gf180mcu_fd_sc_mcu7t5v0__mux2_1 (input wire I0, input wire I1, input wire S, output wire Z);
  assign #(0.460, 0.460) Z = S ? I1 : I0;
endmodule
