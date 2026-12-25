// cores/common/axi4_template/core_axi4_single_top.sv
// RISC-V 评测平台 · 标准单口 AXI4 顶层包装模板（向下兼容 AXI4-Lite 单拍子集）
//
// 使用方式：
//   1. 复制为 cores/<core>/adapter/<core>_soc.sv（或 .v），并将模块名改为 <core>_soc；
//   2. 在内部例化你的处理器核（确保复位首条取指 PC = 32'h0010_0080）；
//   3. 若被测核仅为 AXI4-Lite（单拍无突发），按下方注释将 *id=4'd0 / *len=8'd0 / *size=3'd2 / *burst=2'b01 / wlast=1'b1 接死即可；
//   4. 无需编写 sim_main.cpp，直接在 build_sim.sh 中编译 cores/common/axi4_template/sim_main_single.cpp！
`timescale 1ns / 1ps

module core_axi4_single_top (
  input  wire        clk,
  input  wire        resetn,          // 低有效同步/异步复位（仿真器上电拉低 10 拍后释放）
  output wire        trap,            // 非法指令/致命停机标志（无则恒置 1'b0）

  // ---------------- AXI4 Write Address (AW) ----------------
  output wire        m_axi_awvalid,
  input  wire        m_axi_awready,
  output wire [ 3:0] m_axi_awid,      // AXI4-Lite 置 4'd0
  output wire [31:0] m_axi_awaddr,
  output wire [ 7:0] m_axi_awlen,     // AXI4-Lite 置 8'd0（1 拍）
  output wire [ 2:0] m_axi_awsize,    // AXI4-Lite 置 3'd2（4 字节）
  output wire [ 1:0] m_axi_awburst,   // AXI4-Lite 置 2'b01 (INCR)

  // ---------------- AXI4 Write Data (W) --------------------
  output wire        m_axi_wvalid,
  input  wire        m_axi_wready,
  output wire [31:0] m_axi_wdata,
  output wire [ 3:0] m_axi_wstrb,
  output wire        m_axi_wlast,     // AXI4-Lite 置 1'b1

  // ---------------- AXI4 Write Response (B) ----------------
  input  wire        m_axi_bvalid,
  output wire        m_axi_bready,
  input  wire [ 3:0] m_axi_bid,       // AXI4-Lite 可忽略
  input  wire [ 1:0] m_axi_bresp,     // 2'b00=OKAY, 2'b11=DECERR

  // ---------------- AXI4 Read Address (AR) -----------------
  output wire        m_axi_arvalid,
  input  wire        m_axi_arready,
  output wire [ 3:0] m_axi_arid,      // AXI4-Lite 置 4'd0
  output wire [31:0] m_axi_araddr,
  output wire [ 7:0] m_axi_arlen,     // AXI4-Lite 置 8'd0（1 拍）
  output wire [ 2:0] m_axi_arsize,    // AXI4-Lite 置 3'd2（4 字节）
  output wire [ 1:0] m_axi_arburst,   // AXI4-Lite 置 2'b01 (INCR)

  // ---------------- AXI4 Read Data (R) ---------------------
  input  wire        m_axi_rvalid,
  output wire        m_axi_rready,
  input  wire [ 3:0] m_axi_rid,       // AXI4-Lite 可忽略
  input  wire [31:0] m_axi_rdata,
  input  wire [ 1:0] m_axi_rresp,     // 2'b00=OKAY, 2'b11=DECERR
  input  wire        m_axi_rlast      // AXI4-Lite 可忽略

  // 可选：动态指令画像只读观测口（取消注释即可自动启用 --pc-hist，不声明则零报错兼容）
  // ,output wire        retire_valid    // 该拍有指令退休（1 拍脉冲）
  // ,output wire [31:0] retire_pc       // 本拍退休指令的字节 PC
);

  // 在此处例化你的处理器核或 AXI4 桥接模块（参考 cores/picorv32/adapter/picorv32_soc.v）

endmodule
