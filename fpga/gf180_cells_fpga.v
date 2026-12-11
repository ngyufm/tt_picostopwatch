/*
 * FPGA ONLY (Gowin GW2A, e.g. Tang Primer 20K) - stand-ins for the GF180
 * standard cells used by src/tdc_ring.v.
 *
 * Every gate is an explicitly instantiated Gowin LUT with (* keep *), so the
 * ring stays a real chain of LUTs instead of being collapsed by synthesis.
 *
 * On an FPGA all LUTs have roughly the same delay, so nand2/nor2/nor3/nor4
 * would NOT be slower than an inverter as they are on silicon. To keep the
 * Vernier working on the FPGA, the slow-ring branch gates add 1/2/3/4 extra
 * kept LUT buffers (FPGA_EXTRA). Absolute numbers on the FPGA mean nothing for
 * the ASIC - this is a functional check only.
 */

`default_nettype none

// N kept LUT1 buffers in series
module fpga_delay #(
    parameter N = 1
) (
    input  wire a,
    output wire y
);
  (* keep *) wire [N:0] d;
  assign d[0] = a;
  genvar i;
  generate
    for (i = 0; i < N; i = i + 1) begin : g
      (* keep *) LUT1 #(.INIT(2'b10)) u_buf (.I0(d[i]), .F(d[i+1]));
    end
  endgenerate
  assign y = d[N];
endmodule

module gf180mcu_fd_sc_mcu7t5v0__inv_1 (input wire I, output wire ZN);
  (* keep *) LUT1 #(.INIT(2'b01)) u (.I0(I), .F(ZN));
endmodule

module gf180mcu_fd_sc_mcu7t5v0__inv_2 (input wire I, output wire ZN);
  (* keep *) LUT1 #(.INIT(2'b01)) u (.I0(I), .F(ZN));
endmodule

// Gowin LUT: F = INIT[{I1,I0}] ; nand2 = 0111
// nand2 is used as the enable gate in BOTH rings and as slow branch 0, so
// giving every nand2 one extra buffer nets out to +1 LUT for slow trim 0.
module gf180mcu_fd_sc_mcu7t5v0__nand2_1 (input wire A1, input wire A2, output wire ZN);
  (* keep *) wire g;
  (* keep *) LUT2 #(.INIT(4'b0111)) u (.I0(A1), .I1(A2), .F(g));
  fpga_delay #(.N(1)) d (.a(g), .y(ZN));
endmodule

// The slow-ring branch gates (their extra inputs are tied to 0 in tdc_ring.v,
// so they behave as inverters). Each adds kept buffers to be slower than inv_1.
module gf180mcu_fd_sc_mcu7t5v0__nor2_1 (input wire A1, input wire A2, output wire ZN);
  (* keep *) wire g;
  (* keep *) LUT2 #(.INIT(4'b0001)) u (.I0(A1), .I1(A2), .F(g));
  fpga_delay #(.N(2)) d (.a(g), .y(ZN));
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nor3_1 (input wire A1, input wire A2, input wire A3, output wire ZN);
  (* keep *) wire g;
  (* keep *) LUT3 #(.INIT(8'h01)) u (.I0(A1), .I1(A2), .I2(A3), .F(g));
  fpga_delay #(.N(3)) d (.a(g), .y(ZN));
endmodule

module gf180mcu_fd_sc_mcu7t5v0__nor4_1 (input wire A1, input wire A2, input wire A3, input wire A4,
                                        output wire ZN);
  (* keep *) wire g;
  (* keep *) LUT4 #(.INIT(16'h0001)) u (.I0(A1), .I1(A2), .I2(A3), .I3(A4), .F(g));
  fpga_delay #(.N(4)) d (.a(g), .y(ZN));
endmodule

module gf180mcu_fd_sc_mcu7t5v0__mux4_1 (input wire I0, input wire I1, input wire I2, input wire I3,
                                        input wire S0, input wire S1, output wire Z);
  (* keep *) wire lo, hi;
  // F = INIT[{I2,I1,I0}] with I0=a, I1=b, I2=sel  ->  sel ? b : a  = 8'hCA
  (* keep *) LUT3 #(.INIT(8'hCA)) u_lo (.I0(I0), .I1(I1), .I2(S0), .F(lo));
  (* keep *) LUT3 #(.INIT(8'hCA)) u_hi (.I0(I2), .I1(I3), .I2(S0), .F(hi));
  (* keep *) LUT3 #(.INIT(8'hCA)) u_z  (.I0(lo), .I1(hi), .I2(S1), .F(Z));
endmodule

// Sensor-ring cells (src/sns_ring.v). On the FPGA they only need to oscillate.
module gf180mcu_fd_sc_mcu7t5v0__xor2_1 (input wire A1, input wire A2, output wire Z);
  (* keep *) wire g;
  (* keep *) LUT2 #(.INIT(4'b0110)) u (.I0(A1), .I1(A2), .F(g));
  fpga_delay #(.N(1)) d (.a(g), .y(Z));
endmodule

module gf180mcu_fd_sc_mcu7t5v0__mux2_1 (input wire I0, input wire I1, input wire S, output wire Z);
  (* keep *) LUT3 #(.INIT(8'hCA)) u (.I0(I0), .I1(I1), .I2(S), .F(Z));
endmodule
