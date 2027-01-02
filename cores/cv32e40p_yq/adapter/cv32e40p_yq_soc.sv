// cores/cv32e40p_yq/adapter/cv32e40p_yq_soc.sv
// OpenHW Group CV32E40P-YQ (RV32IMC, 4-stage, 无 Cache) 双口 AXI4-Lite 顶层桥接包装：
//   - 例化 Quanlucky/cv32e40p (Apache-2.0 WITH SHL-2.1, commit f0cf9cee，基于 openhwfoundation/cv32e40p@b353438f 仅含 Verilator 5.020 BLKANDNBLK 4 行语法修复) 的 cv32e40p_top
//   - boot_addr_i = 32'h0010_0080 -> 复位直接从 0x0010_0080 取首条指令；mtvec_addr_i = 32'h0010_0000
//   - 内置零额外延迟的 OBI -> 双口 AXI4-Lite 保序桥接（读写严格保序，兼容固定多拍访存延迟与随机总线反压）

module cv32e40p_yq_soc (
  input  wire        clk,
  input  wire        resetn,          // 低有效复位（上电拉低 10 拍后释放）
  output wire        trap,            // 致命错误标志（CV32E40P 无独立 double_fault 输出，恒置 1'b0）

  // ================ Instruction Bus (Read-Only AXI4) ================
  output wire        i_axi_arvalid,
  input  wire        i_axi_arready,
  output wire [ 3:0] i_axi_arid,
  output wire [31:0] i_axi_araddr,
  output wire [ 7:0] i_axi_arlen,
  output wire [ 2:0] i_axi_arsize,
  output wire [ 1:0] i_axi_arburst,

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
);

  assign trap          = 1'b0;

  // Single 32-bit OBI transfer mapped onto AXI4 single-beat sub-protocol.
  assign i_axi_arid    = 4'd0;
  assign i_axi_arlen   = 8'd0;
  assign i_axi_arsize  = 3'd2;
  assign i_axi_arburst = 2'b01;

  assign d_axi_arid    = 4'd0;
  assign d_axi_arlen   = 8'd0;
  assign d_axi_arsize  = 3'd2;
  assign d_axi_arburst = 2'b01;

  assign d_axi_awid    = 4'd0;
  assign d_axi_awlen   = 8'd0;
  assign d_axi_awsize  = 3'd2;
  assign d_axi_awburst = 2'b01;
  assign d_axi_wlast   = 1'b1;

  // Register resetn so the core's asynchronous active-low reset observes a clean falling edge.
  logic cv32_resetn = 1'b1;
  always_ff @(posedge clk) begin
    cv32_resetn <= resetn;
  end

  // CV32E40P 原生 OBI 双总线信号
  logic        instr_req, instr_gnt, instr_rvalid;
  logic [31:0] instr_addr, instr_rdata;

  logic        data_req, data_gnt, data_rvalid, data_we;
  logic [ 3:0] data_be;
  logic [31:0] data_addr, data_wdata, data_rdata;

  // =========================================================================
  // 1. I-Bus OBI -> M_AXI_I 零额外延迟直通桥
  // =========================================================================
  assign i_axi_arvalid = instr_req;
  assign i_axi_araddr  = {instr_addr[31:2], 2'b00};
  assign instr_gnt     = i_axi_arready;

  assign i_axi_rready  = 1'b1;
  assign instr_rvalid  = i_axi_rvalid;
  assign instr_rdata   = i_axi_rdata;

  // =========================================================================
  // 2. D-Bus OBI -> M_AXI_D 保序桥接（零延迟基线 + 随机反压下严格不乱序）
  //    CV32E40P LSU 要求所有 data_rvalid 严格按 data_gnt 顺序返回：
  //      - 写后读：等在途写 BVALID 到达当拍即可放行读（0 额外惩罚）；
  //      - 读后写：等在途读全部 RVALID 到达当拍即可放行写（0 额外惩罚）；
  //      - 因而 RVALID 与 BVALID 永不同拍冲突，随机等待周期下仍严格保序。
  // =========================================================================
  logic       d_aw_ack;
  logic       d_w_ack;
  logic       d_write_pending;
  logic [1:0] d_read_cnt;

  wire d_is_read  = data_req && !data_we;
  wire d_is_write = data_req &&  data_we;

  wire d_reads_clear = (d_read_cnt == 2'd0) || ((d_read_cnt == 2'd1) && d_axi_rvalid);
  wire read_ok       = !d_write_pending || d_axi_bvalid;
  wire write_ok      = (!d_write_pending || d_axi_bvalid) && d_reads_clear;

  // 读通道（AR + R）
  assign d_axi_arvalid = d_is_read && read_ok;
  assign d_axi_araddr  = {data_addr[31:2], 2'b00};

  // 写通道（AW + W + B），支持 AW/W 同拍或分拍握手
  assign d_axi_awvalid = d_is_write && write_ok && !d_aw_ack;
  assign d_axi_awaddr  = {data_addr[31:2], 2'b00};

  assign d_axi_wvalid  = d_is_write && write_ok && !d_w_ack;
  assign d_axi_wdata   = data_wdata;
  assign d_axi_wstrb   = data_be;

  wire d_aw_done    = d_aw_ack || (d_axi_awvalid && d_axi_awready);
  wire d_w_done     = d_w_ack  || (d_axi_wvalid  && d_axi_wready);
  wire d_write_fire = d_is_write && write_ok && d_aw_done && d_w_done;
  wire d_read_fire  = d_axi_arvalid && d_axi_arready;

  assign data_gnt = d_is_read ? d_read_fire : d_write_fire;

  assign d_axi_rready = 1'b1;
  assign d_axi_bready = 1'b1;
  assign data_rvalid  = d_axi_rvalid || d_axi_bvalid;
  assign data_rdata   = d_axi_rdata;

  wire d_r_resp_fire = d_axi_rvalid && d_axi_rready;
  wire d_b_resp_fire = d_axi_bvalid && d_axi_bready;

  always_ff @(posedge clk) begin
    if (!resetn) begin
      d_aw_ack        <= 1'b0;
      d_w_ack         <= 1'b0;
      d_write_pending <= 1'b0;
      d_read_cnt      <= 2'd0;
    end else begin
      if (d_write_fire) begin
        d_aw_ack <= 1'b0;
        d_w_ack  <= 1'b0;
      end else if (d_is_write && write_ok) begin
        if (d_axi_awvalid && d_axi_awready) d_aw_ack <= 1'b1;
        if (d_axi_wvalid  && d_axi_wready)  d_w_ack  <= 1'b1;
      end else begin
        d_aw_ack <= 1'b0;
        d_w_ack  <= 1'b0;
      end

      if (d_write_fire) begin
        d_write_pending <= 1'b1;
      end else if (d_b_resp_fire) begin
        d_write_pending <= 1'b0;
      end

      d_read_cnt <= d_read_cnt + {1'b0, d_read_fire} - {1'b0, d_r_resp_fire};
    end
  end

  // =========================================================================
  // 3. 例化官方 OpenHW CV32E40P 顶层（纯 RV32IMC，COREV_PULP=0，FPU=0）
  // =========================================================================
  cv32e40p_top #(
    .COREV_PULP       (0),
    .COREV_CLUSTER    (0),
    .FPU              (0),
    .FPU_ADDMUL_LAT   (0),
    .FPU_OTHERS_LAT   (0),
    .ZFINX            (0),
    .NUM_MHPMCOUNTERS (1)
  ) u_cv32e40p (
    .clk_i               (clk),
    .rst_ni              (cv32_resetn),

    .pulp_clock_en_i     (1'b0),
    .scan_cg_en_i        (1'b1),

    .boot_addr_i         (32'h0010_0080),
    .mtvec_addr_i        (32'h0010_0000),
    .dm_halt_addr_i      (32'h0010_0000),
    .hart_id_i           (32'h0000_0000),
    .dm_exception_addr_i (32'h0010_0000),

    .instr_req_o         (instr_req),
    .instr_gnt_i         (instr_gnt),
    .instr_rvalid_i      (instr_rvalid),
    .instr_addr_o        (instr_addr),
    .instr_rdata_i       (instr_rdata),

    .data_req_o          (data_req),
    .data_gnt_i          (data_gnt),
    .data_rvalid_i       (data_rvalid),
    .data_we_o           (data_we),
    .data_be_o           (data_be),
    .data_addr_o         (data_addr),
    .data_wdata_o        (data_wdata),
    .data_rdata_i        (data_rdata),

    .irq_i               (32'h0),
    .irq_ack_o           (),
    .irq_id_o            (),

    .debug_req_i         (1'b0),
    .debug_havereset_o   (),
    .debug_running_o     (),
    .debug_halted_o      (),

    .fetch_enable_i      (1'b1),
    .core_sleep_o        ()
  );

  wire _unused_ok = &{
    1'b0,
    instr_addr[1:0],
    data_addr[1:0],
    i_axi_rid,
    i_axi_rresp,
    i_axi_rlast,
    d_axi_bid,
    d_axi_bresp,
    d_axi_rid,
    d_axi_rresp,
    d_axi_rlast
  };

endmodule
