// cores/common/axi4_template/core_axi4_dual_top.sv
// RISC-V 评测平台 · 标准哈佛双口 AXI4 顶层包装模板（I-Bus 只读 AXI4 + D-Bus 读写 AXI4）
//
// 适用对象：
//   - 哈佛双口开源核（如 Ibex OBI->AXI4、NEORV32 XBUS->AXI4、VexRiscv AXI4、CV32E40P 等）；
//   - 本科生课程自研五级流水线（取指口接 i_axi_*，访存口接 d_axi_*，各自支持独立并发与突发/单拍）。
// 使用方式：
//   无需编写 sim_main.cpp，直接在 build_sim.sh 中编译 cores/common/axi4_template/sim_main_dual.cpp！
`timescale 1ns / 1ps

module core_axi4_dual_top (
  input  wire        clk,
  input  wire        resetn,          // 低有效复位（上电拉低 10 拍后释放）
  output wire        trap,            // 致命错误/非法指令标志（无则恒置 1'b0）

  // ================ Instruction Bus (Read-Only AXI4) ================
  output wire        i_axi_arvalid,
  input  wire        i_axi_arready,
  output wire [ 3:0] i_axi_arid,      // AXI4-Lite 置 4'd0
  output wire [31:0] i_axi_araddr,
  output wire [ 7:0] i_axi_arlen,     // AXI4-Lite 置 8'd0；8 字 I$ 回填置 8'd7
  output wire [ 2:0] i_axi_arsize,    // 置 3'd2（4 字节）
  output wire [ 1:0] i_axi_arburst,   // 2'b01=INCR 或 2'b10=WRAP（Cache 关键字优先回填）

  input  wire        i_axi_rvalid,
  output wire        i_axi_rready,
  input  wire [ 3:0] i_axi_rid,
  input  wire [31:0] i_axi_rdata,
  input  wire [ 1:0] i_axi_rresp,
  input  wire        i_axi_rlast,

  // ================ Data Bus (Read/Write AXI4) ======================
  output wire        d_axi_awvalid,
  input  wire        d_axi_awready,
  output wire [ 3:0] d_axi_awid,
  output wire [31:0] d_axi_awaddr,
  output wire [ 7:0] d_axi_awlen,
  output wire [ 2:0] d_axi_awsize,
  output wire [ 1:0] d_axi_awburst,

  output wire        d_axi_wvalid,
  input  wire        d_axi_wready,
  output wire [31:0] d_axi_wdata,
  output wire [ 3:0] d_axi_wstrb,
  output wire        d_axi_wlast,

  input  wire        d_axi_bvalid,
  output wire        d_axi_bready,
  input  wire [ 3:0] d_axi_bid,
  input  wire [ 1:0] d_axi_bresp,

  output wire        d_axi_arvalid,
  input  wire        d_axi_arready,
  output wire [ 3:0] d_axi_arid,
  output wire [31:0] d_axi_araddr,
  output wire [ 7:0] d_axi_arlen,
  output wire [ 2:0] d_axi_arsize,
  output wire [ 1:0] d_axi_arburst,

  input  wire        d_axi_rvalid,
  output wire        d_axi_rready,
  input  wire [ 3:0] d_axi_rid,
  input  wire [31:0] d_axi_rdata,
  input  wire [ 1:0] d_axi_rresp,
  input  wire        d_axi_rlast

  // 可选：动态指令画像只读观测口（取消注释即可自动启用 --pc-hist，不声明则零报错兼容）
  // ,output wire        retire_valid    // 该拍有指令退休（1 拍脉冲）
  // ,output wire [31:0] retire_pc       // 本拍退休指令的字节 PC
);

  // 在此处例化你的双口处理器核（确保复位首条取指 PC = 32'h0010_0080）

endmodule
