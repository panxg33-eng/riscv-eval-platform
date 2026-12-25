// cores/picorv32/adapter/picorv32_soc.v
// PicoRV32 统一 AXI4 平台适配顶层：
//   - 零改上游例化 YosysHQ 官方 picorv32_axi（按 cores/picorv32/core.yaml 固定 RV32IMC 参数）；
//   - 对外暴露平台标准单口 Full AXI4 接口（m_axi_*，按 AXI4-Lite 单拍子集固定 *id=0 / *len=0 / *size=2 / *burst=INCR / wlast=1）；
//   - 直连 cores/common/axi4_soc_base.hpp 统一 1 MB SRAM/MMIO/波形/反压仿真底座，作为每次改动平台的标准冒烟核。
`timescale 1ns / 1ps

module picorv32_soc (
  input  wire        clk,
  input  wire        resetn,
  output wire        trap,

  // ---------------- Platform Standard Single-Port AXI4 ----------------
  output wire        m_axi_awvalid,
  input  wire        m_axi_awready,
  output wire [ 3:0] m_axi_awid,
  output wire [31:0] m_axi_awaddr,
  output wire [ 7:0] m_axi_awlen,
  output wire [ 2:0] m_axi_awsize,
  output wire [ 1:0] m_axi_awburst,

  output wire        m_axi_wvalid,
  input  wire        m_axi_wready,
  output wire [31:0] m_axi_wdata,
  output wire [ 3:0] m_axi_wstrb,
  output wire        m_axi_wlast,

  input  wire        m_axi_bvalid,
  output wire        m_axi_bready,
  input  wire [ 3:0] m_axi_bid,
  input  wire [ 1:0] m_axi_bresp,

  output wire        m_axi_arvalid,
  input  wire        m_axi_arready,
  output wire [ 3:0] m_axi_arid,
  output wire [31:0] m_axi_araddr,
  output wire [ 7:0] m_axi_arlen,
  output wire [ 2:0] m_axi_arsize,
  output wire [ 1:0] m_axi_arburst,

  input  wire        m_axi_rvalid,
  output wire        m_axi_rready,
  input  wire [ 3:0] m_axi_rid,
  input  wire [31:0] m_axi_rdata,
  input  wire [ 1:0] m_axi_rresp,
  input  wire        m_axi_rlast,

  // 可选动态指令画像退休观测口（零功能/周期影响）
  output wire        retire_valid,
  output wire [31:0] retire_pc
);

  // AXI4-Lite 单拍子集固定常量（向下兼容平台 Full AXI4 Slave 底座）
  assign m_axi_awid    = 4'd0;
  assign m_axi_awlen   = 8'd0;
  assign m_axi_awsize  = 3'd2;   // 4 bytes
  assign m_axi_awburst = 2'b01;  // INCR
  assign m_axi_wlast   = 1'b1;

  assign m_axi_arid    = 4'd0;
  assign m_axi_arlen   = 8'd0;
  assign m_axi_arsize  = 3'd2;   // 4 bytes
  assign m_axi_arburst = 2'b01;  // INCR

  /* verilator lint_off UNUSED */
  wire [2:0] unused_awprot;
  wire [2:0] unused_arprot;
  wire       unused_axi_aux = (^m_axi_bid) ^ (^m_axi_bresp) ^ (^m_axi_rid) ^ (^m_axi_rresp) ^ m_axi_rlast;
  /* verilator lint_on UNUSED */

  picorv32_axi #(
    .ENABLE_COUNTERS     (1),
    .ENABLE_COUNTERS64   (1),
    .ENABLE_REGS_16_31   (1),
    .ENABLE_REGS_DUALPORT(1),
    .TWO_STAGE_SHIFT     (1),
    .BARREL_SHIFTER      (1),
    .TWO_CYCLE_COMPARE   (0),
    .TWO_CYCLE_ALU       (0),
    .COMPRESSED_ISA      (1),
    .CATCH_MISALIGN      (1),
    .CATCH_ILLINSN       (1),
    .ENABLE_PCPI         (0),
    .ENABLE_MUL          (1),
    .ENABLE_FAST_MUL     (1),
    .ENABLE_DIV          (1),
    .ENABLE_IRQ          (0),
    .ENABLE_TRACE        (0),
    .REGS_INIT_ZERO      (1),
    .PROGADDR_RESET      (32'h0010_0080)
  ) u_picorv32_axi (
    .clk            (clk),
    .resetn         (resetn),
    .trap           (trap),

    .mem_axi_awvalid(m_axi_awvalid),
    .mem_axi_awready(m_axi_awready),
    .mem_axi_awaddr (m_axi_awaddr),
    .mem_axi_awprot (unused_awprot),

    .mem_axi_wvalid (m_axi_wvalid),
    .mem_axi_wready (m_axi_wready),
    .mem_axi_wdata  (m_axi_wdata),
    .mem_axi_wstrb  (m_axi_wstrb),

    .mem_axi_bvalid (m_axi_bvalid),
    .mem_axi_bready (m_axi_bready),

    .mem_axi_arvalid(m_axi_arvalid),
    .mem_axi_arready(m_axi_arready),
    .mem_axi_araddr (m_axi_araddr),
    .mem_axi_arprot (unused_arprot),

    .mem_axi_rvalid (m_axi_rvalid),
    .mem_axi_rready (m_axi_rready),
    .mem_axi_rdata  (m_axi_rdata),

    .pcpi_valid     (),
    .pcpi_insn      (),
    .pcpi_rs1       (),
    .pcpi_rs2       (),
    .pcpi_wr        (1'b0),
    .pcpi_rd        (32'h0),
    .pcpi_wait      (1'b0),
    .pcpi_ready     (1'b0),

    .irq            (32'h0),
    .eoi            (),

    .trace_valid    (),
    .trace_data     ()
  );

  // 零侵入监听 picorv32_core 内部退休指令计数跳变与当前指令 PC（仅在仿真器传入 --pc-hist 时采样）
  reg [63:0] prev_count_instr;
  always @(posedge clk) begin
    if (!resetn) begin
      prev_count_instr <= 64'd0;
    end else begin
      prev_count_instr <= u_picorv32_axi.picorv32_core.count_instr;
    end
  end
  assign retire_valid = resetn && (u_picorv32_axi.picorv32_core.count_instr != prev_count_instr);
  assign retire_pc    = u_picorv32_axi.picorv32_core.reg_pc;

endmodule
