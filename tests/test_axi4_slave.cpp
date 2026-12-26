// tests/test_axi4_slave.cpp -- Full AXI4 Slave 底座独立 C++17 协议单元测试（不依赖 Verilator）
// 覆盖：
//   1. AXI4-Lite 单拍读写与 MMIO（UART / TIMER_MTIME / HALT）零额外等待；
//   2. Full AXI4 INCR 4 拍突发写（含 AW+W 同拍、部分 WSTRB）与 INCR 4 拍突发读 + RREADY 反压保持；
//   3. Full AXI4 WRAP 4 拍回绕突发（模拟 Cache 关键字优先回填，从 cacheline 中间字起读回绕至行首）；
//   4. Full AXI4 FIXED 突发与 W-before-AW 解耦乱序写提交；
//   5. 固定访存延迟（mem_latency=3）与确定性随机总线反压（mem_stall_seed=42）精确复现；
//   6. 协议错误拦截：越界访问 DECERR、WLAST 与 AWLEN 不匹配、非法 WRAP 长度、A3.2.1 VALID 撤销。

#include <cassert>
#include <cstdint>
#include <cstdio>
#include <fstream>
#include <iostream>
#include <string>
#include <vector>

#include "axi4_soc_base.hpp"

using namespace riscv_eval;

static SimConfig make_tmp_cfg(const std::string &tag, uint32_t lat = 0, uint32_t seed = 0, uint32_t smax = 3) {
  const std::string bin_path = "/tmp/axi4_ut_" + tag + ".bin";
  const std::string log_path = "/tmp/axi4_ut_" + tag + ".log";
  std::ofstream fb(bin_path, std::ios::binary | std::ios::trunc);
  // 写入 64 字节初始 SRAM：word[i] = 0x1000_0000 + i
  for (uint32_t i = 0; i < 16; ++i) {
    const uint32_t w = 0x10000000u + i;
    fb.write(reinterpret_cast<const char *>(&w), 4);
  }
  fb.close();

  SimConfig cfg;
  cfg.bin_path       = bin_path;
  cfg.log_path       = log_path;
  cfg.mem_latency    = lat;
  cfg.mem_stall_seed = seed;
  cfg.mem_stall_max  = smax;
  return cfg;
}

static void test_axi4_lite_and_mmio() {
  auto cfg = make_tmp_cfg("lite");
  UnifiedMemoryBus bus;
  assert(bus.init(cfg));
  Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);

  uint64_t cyc = 0;
  // 1) 单拍读 SRAM 0x0010_0008 -> 期望 0x10000002
  Axi4MasterSignals in{};
  in.arvalid = 1;
  in.arid    = 3;
  in.araddr  = kRamBase + 8;
  in.arlen   = 0;
  in.arsize  = 2;
  in.arburst = kAxiBurstIncr;
  in.rready  = 1;
  assert(axi.outputs().arready == 1);
  assert(axi.tick(in, ++cyc));
  assert(axi.outputs().rvalid == 1);
  assert(axi.outputs().rlast == 1);
  assert(axi.outputs().rid == 3);
  assert(axi.outputs().rresp == kAxiRespOkay);
  assert(axi.outputs().rdata == 0x10000002u);

  // 完成 R 握手
  in.arvalid = 0;
  assert(axi.tick(in, ++cyc));
  assert(axi.outputs().rvalid == 0);
  assert(axi.outputs().arready == 1);

  // 2) 读 MMIO TIMER_MTIME (0x0003_0000)
  in.arvalid = 1;
  in.araddr  = kTimerMtime;
  assert(axi.tick(in, ++cyc));
  assert(axi.outputs().rvalid == 1);
  assert(axi.outputs().rdata == static_cast<uint32_t>(cyc));
  in.arvalid = 0;
  assert(axi.tick(in, ++cyc));

  // 3) AW+W 同拍写 UART ('A') 与 HALT (1)
  in = Axi4MasterSignals{};
  in.awvalid = 1;
  in.awid    = 5;
  in.awaddr  = kSimCtrlOut;
  in.wvalid  = 1;
  in.wdata   = static_cast<uint32_t>('A');
  in.wstrb   = 0x1;
  in.wlast   = 1;
  in.bready  = 1;
  assert(axi.tick(in, ++cyc));
  assert(axi.outputs().bvalid == 1);
  assert(axi.outputs().bid == 5);
  assert(axi.outputs().bresp == kAxiRespOkay);
  in.awvalid = 0;
  in.wvalid  = 0;
  assert(axi.tick(in, ++cyc));
  assert(axi.outputs().bvalid == 0);

  in.awvalid = 1;
  in.awaddr  = kSimCtrlHalt;
  in.wvalid  = 1;
  in.wdata   = 1;
  in.wstrb   = 0xF;
  in.wlast   = 1;
  in.bready  = 1;
  assert(axi.tick(in, ++cyc));
  assert(bus.halted());
  bus.close_uart();
  std::cout << "[ OK ] test_axi4_lite_and_mmio\n";
}

static void test_incr_wrap_and_rready_backpressure() {
  auto cfg = make_tmp_cfg("burst");
  UnifiedMemoryBus bus;
  assert(bus.init(cfg));
  Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
  uint64_t cyc = 0;

  // 1) 4-beat INCR 写至 0x0010_0100..0x0010_010C（AW 与第 0 拍 W 同拍到达，第 2 拍仅写低 2 字节）
  const uint32_t base = kRamBase + 0x100u;
  const uint32_t wvals[4] = {0xAABBCCDDu, 0x11223344u, 0x55667788u, 0x99887766u};
  for (int b = 0; b < 4; ++b) {
    Axi4MasterSignals in{};
    if (b == 0) {
      in.awvalid = 1;
      in.awid    = 2;
      in.awaddr  = base;
      in.awlen   = 3;
      in.awsize  = 2;
      in.awburst = kAxiBurstIncr;
    }
    in.wvalid = 1;
    in.wdata  = wvals[b];
    in.wstrb  = (b == 2) ? 0x3u : 0xFu;  // 第 2 拍部分字节掩码 -> 低 16 位 0x7788
    in.wlast  = (b == 3) ? 1u : 0u;
    in.bready = 1;
    assert(axi.tick(in, ++cyc));
  }
  assert(axi.outputs().bvalid == 1);
  assert(axi.outputs().bid == 2);
  assert(axi.outputs().bresp == kAxiRespOkay);
  {
    Axi4MasterSignals in{};
    in.bready = 1;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().bvalid == 0);
  }

  // 2) 4-beat WRAP 读：从 base + 0x8 起读 4 字，期望顺序: [2], [3], [0], [1]
  //    并在第 1 拍插入 2 拍 RREADY=0 反压，校验数据/RLAST/RID 稳定不丢
  const uint32_t expect_wrap[4] = {0x00007788u, 0x99887766u, 0xAABBCCDDu, 0x11223344u};
  {
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.arid    = 7;
    in.araddr  = base + 8u;
    in.arlen   = 3;
    in.arsize  = 2;
    in.arburst = kAxiBurstWrap;
    in.rready  = 1;
    assert(axi.tick(in, ++cyc));
  }
  for (int b = 0; b < 4; ++b) {
    assert(axi.outputs().rvalid == 1);
    assert(axi.outputs().rid == 7);
    assert(axi.outputs().rdata == expect_wrap[b]);
    assert(axi.outputs().rlast == (b == 3 ? 1 : 0));

    if (b == 1) {
      // Master 拉低 RREADY 2 拍，校验 Slave 保持信号不变
      for (int s = 0; s < 2; ++s) {
        Axi4MasterSignals hold{};
        hold.rready = 0;
        assert(axi.tick(hold, ++cyc));
        assert(axi.outputs().rvalid == 1);
        assert(axi.outputs().rdata == expect_wrap[1]);
        assert(axi.outputs().rlast == 0);
      }
    }
    Axi4MasterSignals ack{};
    ack.rready = 1;
    assert(axi.tick(ack, ++cyc));
  }
  assert(axi.outputs().rvalid == 0);
  assert(axi.outputs().arready == 1);
  std::cout << "[ OK ] test_incr_wrap_and_rready_backpressure\n";
}

static void test_w_before_aw_and_fixed_burst() {
  auto cfg = make_tmp_cfg("wbefore");
  UnifiedMemoryBus bus;
  assert(bus.init(cfg));
  Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
  uint64_t cyc = 0;

  // W 先于 AW 到达（2 拍突发写，AW 在第 3 拍才到达）
  {
    Axi4MasterSignals in{};
    in.wvalid = 1;
    in.wdata  = 0xDEAD0001u;
    in.wstrb  = 0xFu;
    in.wlast  = 0;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().bvalid == 0);

    in.wdata = 0xDEAD0002u;
    in.wlast = 1;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().bvalid == 0);
    assert(axi.outputs().wready == 0);  // 已收齐 WLAST，暂停继续接 W 直到 AW 落地

    in = Axi4MasterSignals{};
    in.awvalid = 1;
    in.awid    = 9;
    in.awaddr  = kRamBase + 0x200u;
    in.awlen   = 1;
    in.awsize  = 2;
    in.awburst = kAxiBurstIncr;
    in.bready  = 1;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().bvalid == 1);
    assert(axi.outputs().bid == 9);
    in.awvalid = 0;
    assert(axi.tick(in, ++cyc));
  }

  // 验证落盘值
  uint32_t v0 = 0, v1 = 0;
  assert(bus.fetch_word(kRamBase + 0x200u, v0) && v0 == 0xDEAD0001u);
  assert(bus.fetch_word(kRamBase + 0x204u, v1) && v1 == 0xDEAD0002u);

  // FIXED 2 拍突发读同一地址
  {
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = kRamBase + 0x200u;
    in.arlen   = 1;
    in.arsize  = 2;
    in.arburst = kAxiBurstFixed;
    in.rready  = 1;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().rdata == 0xDEAD0001u && axi.outputs().rlast == 0);
    in.arvalid = 0;
    assert(axi.tick(in, ++cyc));
    assert(axi.outputs().rdata == 0xDEAD0001u && axi.outputs().rlast == 1);
    assert(axi.tick(in, ++cyc));
  }
  std::cout << "[ OK ] test_w_before_aw_and_fixed_burst\n";
}

static void test_latency_and_deterministic_stall() {
  auto run_seq = [](uint32_t lat, uint32_t seed) -> std::pair<uint64_t, uint64_t> {
    auto cfg = make_tmp_cfg("lat", lat, seed, 3);
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0x1234u, true);
    uint64_t cyc = 0;
    for (uint32_t i = 0; i < 8; ++i) {
      Axi4MasterSignals in{};
      in.arvalid = 1;
      in.araddr  = kRamBase + i * 4u;
      in.arlen   = 0;
      in.arsize  = 2;
      in.arburst = kAxiBurstIncr;
      in.rready  = 1;
      assert(axi.tick(in, ++cyc));
      in.arvalid = 0;
      while (!axi.outputs().rvalid) {
        assert(axi.tick(in, ++cyc));
      }
      assert(axi.outputs().rdata == 0x10000000u + i);
      assert(axi.tick(in, ++cyc));
    }
    return {cyc, axi.stall_cycles()};
  };

  auto [c_lat3, s_lat3] = run_seq(3, 0);
  assert(s_lat3 == 8 * 3);  // 8 笔 SRAM 单拍读 × 固定 3 拍等待 = 24 拍

  auto [c_rnd1, s_rnd1] = run_seq(0, 42);
  auto [c_rnd2, s_rnd2] = run_seq(0, 42);
  assert(c_rnd1 == c_rnd2 && s_rnd1 == s_rnd2 && s_rnd1 > 0);
  std::cout << "[ OK ] test_latency_and_deterministic_stall (lat3_stalls=" << s_lat3
            << ", seed42_stalls=" << s_rnd1 << ")\n";
}

static void test_protocol_and_oob_checks() {
  // 1) 越界读触发 DECERR 与错误拦截
  {
    auto cfg = make_tmp_cfg("oob");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = 0xDEADBEE0u;
    assert(!axi.tick(in, 1));
    assert(axi.has_error());
    assert(axi.outputs().rresp == kAxiRespDecerr);
  }
  // 2) 非法 WRAP 长度 (len=2 -> 3 beats, AXI4 禁止)
  {
    auto cfg = make_tmp_cfg("badwrap");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = kRamBase;
    in.arlen   = 2;
    in.arburst = kAxiBurstWrap;
    assert(!axi.tick(in, 1));
    assert(axi.has_error());
  }
  // 3) WLAST 提前拉高与 AWLEN 不匹配
  {
    auto cfg = make_tmp_cfg("badwlast");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.awvalid = 1;
    in.awaddr  = kRamBase;
    in.awlen   = 3;  // 声明 4 拍
    in.wvalid  = 1;
    in.wdata   = 0x12345678u;
    in.wstrb   = 0xFu;
    in.wlast   = 1;  // 第 1 拍就拉 WLAST -> 报错
    assert(!axi.tick(in, 1));
    assert(axi.has_error());
  }
  // 4) AXI4 A3.2.1：ARVALID 在 ARREADY=0 时被违规撤回
  {
    auto cfg = make_tmp_cfg("a321", 2, 0, 0);
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = kRamBase;
    assert(axi.tick(in, 1));            // 接受第 1 笔，arready -> 0
    in.araddr = kRamBase + 4;
    assert(axi.tick(in, 2));            // arvalid=1 && arready=0，记为 stalled
    in.arvalid = 0;                     // 违规撤销 ARVALID！
    assert(!axi.tick(in, 3));
    assert(axi.has_error());
  }
  std::cout << "[ OK ] test_protocol_and_oob_checks\n";
}

struct DummyNoRetire {};
struct DummyWithRetire {
  uint8_t retire_valid = 0;
  uint32_t retire_pc = 0;
};

static void test_pc_hist_and_retire_trait() {
  static_assert(!HasRetireTrace<DummyNoRetire>::value, "DummyNoRetire must not match HasRetireTrace");
  static_assert(HasRetireTrace<DummyWithRetire>::value, "DummyWithRetire must match HasRetireTrace");

  // 1) 参数解析支持 --pc-hist=<path> 与 --pc-hist <path>
  {
    SimConfig cfg;
    char arg0[] = "sim";
    char arg1[] = "--bin=/tmp/a.bin";
    char arg2[] = "--pc-hist=/tmp/pc_hist_eq.txt";
    char *argv[] = {arg0, arg1, arg2};
    assert(parse_sim_args(3, argv, "def.log", cfg) == 0);
    assert(cfg.pc_hist_path == "/tmp/pc_hist_eq.txt");
  }
  {
    SimConfig cfg;
    char arg0[] = "sim";
    char arg1[] = "--bin=/tmp/a.bin";
    char arg2[] = "--pc-hist";
    char arg3[] = "/tmp/pc_hist_sp.txt";
    char *argv[] = {arg0, arg1, arg2, arg3};
    assert(parse_sim_args(4, argv, "def.log", cfg) == 0);
    assert(cfg.pc_hist_path == "/tmp/pc_hist_sp.txt");
  }
  {
    SimConfig cfg;
    char arg0[] = "sim";
    char arg1[] = "--bin=/tmp/a.bin";
    char arg2[] = "--pc-hist";
    char *argv[] = {arg0, arg1, arg2};
    assert(parse_sim_args(3, argv, "def.log", cfg) == -1);
  }

  // 2) 直方图输出按 PC 升序、8 位零填充 hex 且头信息 total_retired 准确
  const std::string out_path = "/tmp/axi4_ut_pc_hist.txt";
  std::unordered_map<uint32_t, uint64_t> hist;
  hist[0x00100088u] = 42;
  hist[0x00100080u] = 1;
  assert(write_pc_histogram(out_path, hist));
  std::ifstream ifs(out_path);
  std::string l0, l1, l2;
  assert(std::getline(ifs, l0));
  assert(std::getline(ifs, l1));
  assert(std::getline(ifs, l2));
  assert(l0 == "# format=pc_hist_v1 unique_pcs=2 total_retired=43");
  assert(l1 == "0x00100080 1");
  assert(l2 == "0x00100088 42");
  std::remove(out_path.c_str());
  std::cout << "[ OK ] test_pc_hist_and_retire_trait\n";
}

static void test_boundary_4kb_fixed_len_and_head_tail_mtime() {
  // 1) AMBA AXI4 A3.4.1: FIXED 突发长度 > 16 (len=16) 必须拒绝
  {
    auto cfg = make_tmp_cfg("badfixed");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = kRamBase;
    in.arlen   = 16;
    in.arsize  = 2;
    in.arburst = kAxiBurstFixed;
    assert(!axi.tick(in, 1));
    assert(axi.has_error());
  }

  // 2) AMBA AXI4 A3.4.1: INCR 突发跨越 4KB 边界 (0x0010_0FFC -> 0x0010_1000) 必须拒绝
  {
    auto cfg = make_tmp_cfg("cross4k");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, true);
    Axi4MasterSignals in{};
    in.arvalid = 1;
    in.araddr  = kRamBase + 0x0FFCu;
    in.arlen   = 1;
    in.arsize  = 2;
    in.arburst = kAxiBurstIncr;
    assert(!axi.tick(in, 1));
    assert(axi.has_error());
  }

  // 3) abort_on_error=false 时 W 先于 AW 推入多余拍后，残余 w_queue_ 自动清空不污染下一笔写事务
  {
    auto cfg = make_tmp_cfg("wqclear");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    Axi4SlavePort axi(bus, cfg, "m_axi", false, 0, false);
    uint64_t cyc = 0;

    Axi4MasterSignals w1{};
    w1.wvalid = 1; w1.wdata = 0x11111111u; w1.wstrb = 0xFu; w1.wlast = 0;
    assert(axi.tick(w1, ++cyc));
    w1.wdata = 0x22222222u; w1.wlast = 1;
    assert(axi.tick(w1, ++cyc));

    // AW 仅声明 1 拍 (awlen=0)，触发 WLAST mismatch 并进入 B 响应
    Axi4MasterSignals aw1{};
    aw1.awvalid = 1; aw1.awaddr = kRamBase + 0x300u; aw1.awlen = 0; aw1.awsize = 2; aw1.awburst = kAxiBurstIncr;
    aw1.bready  = 1;
    assert(axi.tick(aw1, ++cyc));
    assert(axi.outputs().bvalid == 1 && axi.outputs().bresp == kAxiRespDecerr);

    // 重置错误状态后执行下一笔合法 1 拍写，确认先前残余的 0x22222222 未泄漏覆盖新地址
    axi.reset();
    Axi4MasterSignals ok_wr{};
    ok_wr.awvalid = 1; ok_wr.awaddr = kRamBase + 0x304u; ok_wr.awlen = 0; ok_wr.awsize = 2; ok_wr.awburst = kAxiBurstIncr;
    ok_wr.wvalid  = 1; ok_wr.wdata  = 0xCAFEBABEu; ok_wr.wstrb = 0xFu; ok_wr.wlast = 1; ok_wr.bready = 1;
    assert(axi.tick(ok_wr, ++cyc));
    uint32_t check_w = 0;
    assert(bus.fetch_word(kRamBase + 0x304u, check_w) && check_w == 0xCAFEBABEu);
  }

  // 4) UnifiedMemoryBus 首尾双窗口计时采样：连续读取 40 次 TIMER_MTIME，首拍与末拍均无损保留
  {
    auto cfg = make_tmp_cfg("mtime40");
    UnifiedMemoryBus bus;
    assert(bus.init(cfg));
    uint32_t rdata = 0;
    for (uint64_t i = 1; i <= 40; ++i) {
      assert(bus.access_data(kTimerMtime, false, 0, 0, i * 100ULL, rdata));
    }
    assert(bus.mtime_read_count() == 40);
    assert(bus.mtime_cycle_span() == 3900ULL);
    const auto &samples = bus.mtime_samples();
    assert(!samples.empty());
    assert(samples.front() == 100ULL);
    assert(samples.back() == 4000ULL);
    const std::string fmt = bus.format_mtime_samples();
    assert(fmt.find("100,") == 0);
    assert(fmt.rfind(",4000") == fmt.size() - 5);
  }
  std::cout << "[ OK ] test_boundary_4kb_fixed_len_and_head_tail_mtime\n";
}

int main() {
  test_axi4_lite_and_mmio();
  test_incr_wrap_and_rready_backpressure();
  test_w_before_aw_and_fixed_burst();
  test_latency_and_deterministic_stall();
  test_protocol_and_oob_checks();
  test_pc_hist_and_retire_trait();
  test_boundary_4kb_fixed_len_and_head_tail_mtime();
  std::cout << "[PASS] All Full AXI4 Slave C++17 protocol unit tests passed!\n";
  return 0;
}
