// cores/cv32e40p_yq/adapter/cv32e40p_clock_gate.sv
// Clean latch-free passthrough clock gate for Verilator simulation (replaces bhv/cv32e40p_sim_clock_gate.sv).

module cv32e40p_clock_gate (
  input  logic clk_i,
  input  logic en_i,
  input  logic scan_cg_en_i,
  output logic clk_o
);

  logic unused_cg;
  assign unused_cg = en_i ^ scan_cg_en_i;
  assign clk_o     = clk_i;

endmodule
