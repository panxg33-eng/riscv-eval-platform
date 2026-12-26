// cores/common/axi4_soc_base.hpp
// RISC-V 评测平台 · 统一 Full AXI4 Slave C++17 仿真底座（向下兼容 AXI4-Lite 单拍子集）
//
// 核心特性：
//   1. 严格遵循 AMBA AXI4 / AXI4-Lite 五通道握手规范（AR / R / AW / W / B），所有 Slave 输出在时钟上升沿寄存更新，
//      彻底杜绝 VALID->VALID / VALID->READY 组合环路，适配任意 Verilog / SystemVerilog / VHDL / Chisel / SpinalHDL 核；
//   2. 完整支持 32 位地址 / 32 位数据 / 4 位 ID、1~256 拍突发（ARLEN/AWLEN）、1/2/4 字节位宽（ARSIZE/AWSIZE）及
//      FIXED (2'b00) / INCR (2'b01) / WRAP (2'b10) 三种突发地址递进模式（含 Cache 关键字优先回填 WRAP 边界回绕）；
//   3. 读写通道完全独立并发；写通道完全解耦 AW 与 W（同时支持 AW 先于 W、AW+W 同拍、W 先于 AW 三种合法到达顺序）；
//   4. 复用 sim_soc_base.hpp 统一 1 MB SRAM（0x0010_0000）+ MMIO（UART 0x0002_0000 / HALT 0x0002_0008 /
//      MTIME 0x0003_0000）、--load-data / --dump-mem 与 --mem-latency / --mem-stall-seed / --mem-stall-max 访存等待与反压；
//   5. 内置 AXI4 协议合规检查（保留 burst 编码、非法 WRAP 长度、WLAST 与 AWLEN 不匹配、VALID 保持违反、越界访存 DECERR）；
//   6. 提供通用模板驱动 run_axi4_single_port_sim<DutT>() 与 run_axi4_dual_port_sim<DutT>()，
//      符合标准端口命名的新开源核与课程核可免写 C++ 直接接入 Verilator 仿真。

#pragma once

#include <cstdint>
#include <deque>
#include <iostream>
#include <memory>
#include <sstream>
#include <string>

#include "sim_soc_base.hpp"

#ifdef AXI4_ENABLE_VERILATOR_RUNNER
#include <verilated.h>
#if VM_TRACE
#include <verilated_vcd_c.h>
#endif
#endif

namespace riscv_eval {

// AMBA AXI4 突发类型编码
constexpr uint8_t kAxiBurstFixed = 0x0u;
constexpr uint8_t kAxiBurstIncr  = 0x1u;
constexpr uint8_t kAxiBurstWrap  = 0x2u;

// AMBA AXI4 响应编码
constexpr uint8_t kAxiRespOkay   = 0x0u;
constexpr uint8_t kAxiRespSlverr = 0x2u;
constexpr uint8_t kAxiRespDecerr = 0x3u;

// Master -> Slave 输入快照（采样自 DUT 输出端口）
struct Axi4MasterSignals {
  // AW 写地址通道
  uint8_t  awvalid = 0;
  uint8_t  awid    = 0;
  uint32_t awaddr  = 0;
  uint8_t  awlen   = 0;
  uint8_t  awsize  = 2;  // 默认 4 字节（AXI4-Lite 单拍默认）
  uint8_t  awburst = kAxiBurstIncr;

  // W 写数据通道
  uint8_t  wvalid = 0;
  uint32_t wdata  = 0;
  uint8_t  wstrb  = 0xFu;
  uint8_t  wlast  = 1;  // AXI4-Lite 单拍固定为 1

  // B 写响应通道
  uint8_t  bready = 0;

  // AR 读地址通道
  uint8_t  arvalid = 0;
  uint8_t  arid    = 0;
  uint32_t araddr  = 0;
  uint8_t  arlen   = 0;
  uint8_t  arsize  = 2;
  uint8_t  arburst = kAxiBurstIncr;

  // R 读数据通道
  uint8_t  rready = 0;
};

// Slave -> Master 输出快照（驱动至 DUT 输入端口）
struct Axi4SlaveSignals {
  uint8_t  awready = 0;
  uint8_t  wready  = 0;

  uint8_t  bvalid = 0;
  uint8_t  bid    = 0;
  uint8_t  bresp  = kAxiRespOkay;

  uint8_t  arready = 0;

  uint8_t  rvalid = 0;
  uint8_t  rid    = 0;
  uint32_t rdata  = 0;
  uint8_t  rresp  = kAxiRespOkay;
  uint8_t  rlast  = 0;
};

// 计算 AXI4 突发下一拍地址（按 AMBA AXI4 规范 A3.4.1 支持 FIXED / INCR / WRAP）
inline uint32_t axi4_next_beat_addr(uint32_t cur_addr, uint32_t start_addr, uint8_t len, uint8_t size, uint8_t burst) {
  const uint32_t nbytes = 1u << (size & 0x7u);
  if (burst == kAxiBurstFixed) {
    return start_addr;
  }
  // AMBA AXI4: 首次非对齐传输后，后续拍自动对齐到传输宽度边界
  const uint32_t aligned_next = (cur_addr & ~(nbytes - 1u)) + nbytes;
  if (burst == kAxiBurstWrap) {
    const uint32_t wrap_bytes = nbytes * (static_cast<uint32_t>(len) + 1u);
    const uint32_t wrap_mask  = wrap_bytes - 1u;
    const uint32_t wrap_base  = start_addr & ~wrap_mask;
    return wrap_base | (aligned_next & wrap_mask);
  }
  return aligned_next;
}

inline bool axi4_is_valid_burst(uint8_t burst, uint8_t len, uint8_t size) {
  if (size > 2u) {
    return false;  // 平台 32 位总线最大支持 4 字节传输（size=0/1/2）
  }
  if (burst == kAxiBurstFixed) {
    // AMBA AXI4 A3.4.1: FIXED 突发长度只能为 1..16 拍（len = 0..15）
    return len <= 15u;
  }
  if (burst == kAxiBurstIncr) {
    return true;
  }
  if (burst == kAxiBurstWrap) {
    // AMBA AXI4 A3.4.1: WRAP 突发长度只能为 2/4/8/16 拍（len = 1/3/7/15）
    return (len == 1u || len == 3u || len == 7u || len == 15u);
  }
  return false;  // 2'b11 为保留编码
}

inline bool axi4_crosses_4kb_boundary(uint32_t start_addr, uint8_t len, uint8_t size, uint8_t burst) {
  if (burst != kAxiBurstIncr || len == 0u) {
    return false;
  }
  const uint64_t nbytes = 1ULL << (size & 0x7u);
  const uint64_t aligned_first = static_cast<uint64_t>(start_addr) & ~(nbytes - 1ULL);
  const uint64_t last_byte = aligned_first + (static_cast<uint64_t>(len) + 1ULL) * nbytes - 1ULL;
  return (static_cast<uint64_t>(start_addr) >> 12) != (last_byte >> 12);
}

class Axi4SlavePort {
 public:
  Axi4SlavePort(
      UnifiedMemoryBus &bus,
      const SimConfig &cfg,
      std::string port_name = "m_axi",
      bool read_only = false,
      uint32_t channel_salt = 0,
      bool abort_on_error = true)
      : bus_(bus),
        rd_wait_gen_(cfg.mem_latency, cfg.mem_stall_seed, cfg.mem_stall_max, channel_salt ^ 0xA1104E01u),
        wr_wait_gen_(cfg.mem_latency, cfg.mem_stall_seed, cfg.mem_stall_max, channel_salt ^ 0xA1104E02u),
        fixed_latency_rd_(cfg.mem_latency),
        random_backpressure_(cfg.mem_stall_seed != 0 && cfg.mem_stall_max > 0),
        port_name_(std::move(port_name)),
        read_only_(read_only),
        abort_on_error_(abort_on_error) {
    reset();
  }

  void reset() {
    out_ = Axi4SlaveSignals{};
    out_.arready = 1;
    out_.awready = read_only_ ? 0 : 1;
    out_.wready  = read_only_ ? 0 : 1;

    rd_active_ = false;
    rd_wait_rem_ = 0;

    aw_latched_ = false;
    wr_beats_committed_ = 0;
    wr_resp_pending_ = false;
    wr_wait_rem_ = 0;
    wr_err_ = false;
    w_queue_.clear();

    prev_ar_stalled_ = false;
    prev_aw_stalled_ = false;
    prev_w_stalled_  = false;

    fatal_error_ = false;
    fatal_msg_.clear();
  }

  const Axi4SlaveSignals &outputs() const { return out_; }
  bool has_error() const { return fatal_error_; }
  const std::string &error_message() const { return fatal_msg_; }
  uint64_t stall_cycles() const { return stall_cycles_; }
  uint64_t read_beats() const { return read_beats_; }
  uint64_t write_beats() const { return write_beats_; }

  // 在时钟上升沿执行一个同步节拍：先按当前端口快照采样 Master 信号，再推进状态机并更新寄存输出。
  // 返回 false 表示检测到致命协议错误或越界访问（且 abort_on_error_ == true）。
  bool tick(const Axi4MasterSignals &in, uint64_t cycles) {
    if (fatal_error_) {
      return false;
    }

    // 0) 先快照本拍上升沿生效的 READY 信号（供 A3.2.1 判定本拍是否真正被反压，避免与更新后的下拍 READY 混淆）
    const uint8_t pre_arready = out_.arready;
    const uint8_t pre_awready = out_.awready;
    const uint8_t pre_wready  = out_.wready;

    // 1) AXI4 Rule A3.2.1：检查上一拍被反压（VALID=1 && READY=0）的通道本拍是否违规撤销 VALID
    check_valid_stability(in, cycles);
    if (fatal_error_ && abort_on_error_) {
      return false;
    }

    // 2) 读通道状态机（AR -> R，与写通道完全独立并发）
    tick_read_channel(in, cycles);
    if (fatal_error_ && abort_on_error_) {
      return false;
    }

    // 3) 写通道状态机（AW + W -> B，支持 AW/W 任意到达顺序）
    if (!read_only_) {
      tick_write_channel(in, cycles);
      if (fatal_error_ && abort_on_error_) {
        return false;
      }
    } else if (in.awvalid || in.wvalid) {
      record_error(cycles, "write channel asserted on read-only instruction AXI4 port");
      if (abort_on_error_) return false;
    }

    // 4) 按上升沿前生效的 READY 记录本拍是否存在 VALID && !READY 反压，供下一拍做 A3.2.1 稳定性校验
    prev_ar_stalled_ = (in.arvalid != 0) && (pre_arready == 0);
    if (prev_ar_stalled_) {
      prev_araddr_ = in.araddr;
      prev_arlen_  = in.arlen;
    }
    prev_aw_stalled_ = !read_only_ && (in.awvalid != 0) && (pre_awready == 0);
    if (prev_aw_stalled_) {
      prev_awaddr_ = in.awaddr;
      prev_awlen_  = in.awlen;
    }
    prev_w_stalled_ = !read_only_ && (in.wvalid != 0) && (pre_wready == 0);
    if (prev_w_stalled_) {
      prev_wdata_ = in.wdata;
      prev_wstrb_ = in.wstrb;
      prev_wlast_ = in.wlast;
    }

    return true;
  }

 private:
  struct BufferedWriteBeat {
    uint32_t data = 0;
    uint8_t  strb = 0;
    uint8_t  last = 0;
  };

  void record_error(uint64_t cycles, const std::string &detail) {
    if (!fatal_error_) {
      fatal_error_ = true;
      std::ostringstream oss;
      oss << "[" << port_name_ << "] AXI4 error at cycle=" << cycles << ": " << detail;
      fatal_msg_ = oss.str();
      std::cerr << "[ERROR] " << fatal_msg_ << "\n";
    }
  }

  void check_valid_stability(const Axi4MasterSignals &in, uint64_t cycles) {
    if (prev_ar_stalled_ && (!in.arvalid || in.araddr != prev_araddr_ || in.arlen != prev_arlen_)) {
      record_error(cycles, "AXI4 A3.2.1 violation: ARVALID/ARADDR/ARLEN changed while ARREADY=0");
      return;
    }
    if (prev_aw_stalled_ && (!in.awvalid || in.awaddr != prev_awaddr_ || in.awlen != prev_awlen_)) {
      record_error(cycles, "AXI4 A3.2.1 violation: AWVALID/AWADDR/AWLEN changed while AWREADY=0");
      return;
    }
    if (prev_w_stalled_ && (!in.wvalid || in.wdata != prev_wdata_ || in.wstrb != prev_wstrb_ || in.wlast != prev_wlast_)) {
      record_error(cycles, "AXI4 A3.2.1 violation: WVALID/WDATA/WSTRB/WLAST changed while WREADY=0");
      return;
    }
  }

  void issue_read_beat(uint64_t cycles) {
    uint32_t rdata = 0;
    bool ok = false;
    if (read_only_) {
      ok = bus_.fetch_word(rd_cur_addr_, rdata);
    } else {
      ok = bus_.access_data(rd_cur_addr_, false, 0, 0, cycles, rdata);
    }

    out_.rvalid = 1;
    out_.rid    = rd_id_;
    out_.rdata  = rdata;
    out_.rlast  = (rd_beat_idx_ == rd_len_) ? 1u : 0u;
    if (ok) {
      out_.rresp = kAxiRespOkay;
    } else {
      out_.rresp = kAxiRespDecerr;
      std::ostringstream oss;
      oss << "Out-of-range read addr=0x" << std::hex << rd_cur_addr_
          << " (beat=" << std::dec << static_cast<int>(rd_beat_idx_) << "/" << (static_cast<int>(rd_len_) + 1) << ")";
      record_error(cycles, oss.str());
    }
    ++read_beats_;
  }

  void tick_read_channel(const Axi4MasterSignals &in, uint64_t cycles) {
    // A) 若当前正在输出 RVALID，先检查 Master 是否握手消费该拍
    if (out_.rvalid) {
      if (!in.rready) {
        return;  // AXI4 A3.2.1: Master 未就绪，保持 RVALID/RDATA/RLAST/RRESP/RID 稳定
      }
      out_.rvalid = 0;
      if (out_.rlast) {
        // 整笔突发读完成，释放 ARREADY 迎接下一笔请求
        rd_active_   = false;
        out_.rlast   = 0;
        out_.arready = 1;
        return;
      }
      // 推进至突发下一拍
      ++rd_beat_idx_;
      rd_cur_addr_ = axi4_next_beat_addr(rd_cur_addr_, rd_start_addr_, rd_len_, rd_size_, rd_burst_);
      // 多拍突发在随机反压开启且落于 SRAM 时，可在后续拍插入确定性反压气泡
      if (random_backpressure_ && rd_is_sram_) {
        const uint32_t bw = rd_wait_gen_.next_wait_cycles();
        // 后续拍不重复累加固定首拍延迟，仅施加随机抖动部分
        const uint32_t jitter = (bw > fixed_latency_rd_) ? (bw - fixed_latency_rd_) : 0u;
        if (jitter > 0u) {
          rd_wait_rem_ = jitter - 1u;
          ++stall_cycles_;
          return;
        }
      }
      issue_read_beat(cycles);
      return;
    }

    // B) 若读突发正在等待 SRAM 访问延迟倒计时
    if (rd_active_) {
      if (rd_wait_rem_ > 0u) {
        --rd_wait_rem_;
        ++stall_cycles_;
        return;
      }
      issue_read_beat(cycles);
      return;
    }

    // C) 空闲态：检查 AR 通道握手
    if (in.arvalid && out_.arready) {
      if (!axi4_is_valid_burst(in.arburst, in.arlen, in.arsize)) {
        std::ostringstream oss;
        oss << "Invalid AR burst params: burst=" << static_cast<int>(in.arburst)
            << " len=" << static_cast<int>(in.arlen) << " size=" << static_cast<int>(in.arsize);
        record_error(cycles, oss.str());
        return;
      }
      if (axi4_crosses_4kb_boundary(in.araddr, in.arlen, in.arsize, in.arburst)) {
        std::ostringstream oss;
        oss << "AXI4 A3.4.1 violation: AR INCR burst crosses 4KB boundary (addr=0x"
            << std::hex << in.araddr << std::dec << " len=" << static_cast<int>(in.arlen) << ")";
        record_error(cycles, oss.str());
        return;
      }
      rd_active_     = true;
      rd_id_         = in.arid & 0xFu;
      rd_start_addr_ = in.araddr;
      rd_cur_addr_   = in.araddr;
      rd_len_        = in.arlen;
      rd_size_       = in.arsize & 0x7u;
      rd_burst_      = in.arburst & 0x3u;
      rd_beat_idx_   = 0;
      rd_is_sram_    = UnifiedMemoryBus::is_ram_addr(in.araddr);
      out_.arready   = 0;

      const uint32_t wait_c = rd_is_sram_ ? rd_wait_gen_.next_wait_cycles() : 0u;
      if (wait_c == 0u) {
        issue_read_beat(cycles);
      } else {
        rd_wait_rem_ = wait_c - 1u;
        ++stall_cycles_;
      }
    }
  }

  void commit_write_beat(const BufferedWriteBeat &beat, uint64_t cycles) {
    const uint32_t expected_beats = static_cast<uint32_t>(aw_len_) + 1u;
    const bool is_expected_last = (wr_beats_committed_ + 1u == expected_beats);
    if ((beat.last != 0) != is_expected_last) {
      std::ostringstream oss;
      oss << "WLAST mismatch: got wlast=" << static_cast<int>(beat.last)
          << " at beat " << (wr_beats_committed_ + 1u) << "/" << expected_beats;
      record_error(cycles, oss.str());
      wr_err_ = true;
    }

    uint32_t dummy_rdata = 0;
    if (!bus_.access_data(wr_cur_addr_, true, beat.data, beat.strb & 0xFu, cycles, dummy_rdata)) {
      std::ostringstream oss;
      oss << "Out-of-range write addr=0x" << std::hex << wr_cur_addr_
          << " wstrb=0x" << static_cast<int>(beat.strb & 0xFu);
      record_error(cycles, oss.str());
      wr_err_ = true;
    }

    ++wr_beats_committed_;
    ++write_beats_;

    if (is_expected_last || beat.last != 0) {
      // 整笔突发写数据收齐，进入 B 响应阶段（若提前收到多余 W 拍，清理残余缓冲避免污染下笔事务）
      if (wr_err_) {
        w_queue_.clear();
      }
      wr_resp_pending_ = true;
      out_.awready = 0;
      out_.wready  = 0;
      const uint32_t wait_c = wr_is_sram_ ? wr_wait_gen_.next_wait_cycles() : 0u;
      if (wait_c == 0u) {
        out_.bvalid = 1;
        out_.bid    = aw_id_;
        out_.bresp  = wr_err_ ? kAxiRespDecerr : kAxiRespOkay;
      } else {
        wr_wait_rem_ = wait_c - 1u;
        ++stall_cycles_;
      }
    } else {
      wr_cur_addr_ = axi4_next_beat_addr(wr_cur_addr_, aw_start_addr_, aw_len_, aw_size_, aw_burst_);
    }
  }

  void tick_write_channel(const Axi4MasterSignals &in, uint64_t cycles) {
    // A) 若正在输出 BVALID，等待 Master 拉高 BREADY 完成整笔写事务
    if (out_.bvalid) {
      if (!in.bready) {
        return;  // AXI4 A3.2.1 保持 BVALID/BID/BRESP 稳定
      }
      out_.bvalid      = 0;
      aw_latched_      = false;
      wr_resp_pending_ = false;
      wr_err_          = false;
      wr_beats_committed_ = 0;
      w_queue_.clear();
      out_.awready     = 1;
      out_.wready      = 1;
      return;
    }

    // B) 若写数据已收齐、正在等待 SRAM 写延迟倒计时
    if (wr_resp_pending_) {
      if (wr_wait_rem_ > 0u) {
        --wr_wait_rem_;
        ++stall_cycles_;
        return;
      }
      out_.bvalid = 1;
      out_.bid    = aw_id_;
      out_.bresp  = wr_err_ ? kAxiRespDecerr : kAxiRespOkay;
      return;
    }

    // C) 解耦接收 AW 与 W：允许 AW 先到、AW+W 同拍、或 W 先于 AW 到达
    if (in.awvalid && out_.awready) {
      if (!axi4_is_valid_burst(in.awburst, in.awlen, in.awsize)) {
        std::ostringstream oss;
        oss << "Invalid AW burst params: burst=" << static_cast<int>(in.awburst)
            << " len=" << static_cast<int>(in.awlen) << " size=" << static_cast<int>(in.awsize);
        record_error(cycles, oss.str());
        return;
      }
      if (axi4_crosses_4kb_boundary(in.awaddr, in.awlen, in.awsize, in.awburst)) {
        std::ostringstream oss;
        oss << "AXI4 A3.4.1 violation: AW INCR burst crosses 4KB boundary (addr=0x"
            << std::hex << in.awaddr << std::dec << " len=" << static_cast<int>(in.awlen) << ")";
        record_error(cycles, oss.str());
        return;
      }
      aw_latched_         = true;
      aw_id_              = in.awid & 0xFu;
      aw_start_addr_      = in.awaddr;
      wr_cur_addr_        = in.awaddr;
      aw_len_             = in.awlen;
      aw_size_            = in.awsize & 0x7u;
      aw_burst_           = in.awburst & 0x3u;
      wr_is_sram_         = UnifiedMemoryBus::is_ram_addr(in.awaddr);
      wr_beats_committed_ = 0;
      wr_err_             = false;
      out_.awready        = 0;
    }

    if (in.wvalid && out_.wready) {
      if (w_queue_.size() >= 256u) {
        record_error(cycles, "W channel overflow (>256 beats without matching AW/WLAST)");
        return;
      }
      BufferedWriteBeat beat{in.wdata, static_cast<uint8_t>(in.wstrb & 0xFu), static_cast<uint8_t>(in.wlast ? 1u : 0u)};
      w_queue_.push_back(beat);
      if (beat.last) {
        // 收齐 WLAST 后暂停继续接收下一笔突发的 W，直到本笔写事务完成 B 握手
        out_.wready = 0;
      }
    }

    // D) 只要 AW 已锁存且队列中有 W 拍，立即按序落盘提交（支持 W 先到后由 AW 到达当拍一次性冲刷）
    while (aw_latched_ && !wr_resp_pending_ && !w_queue_.empty()) {
      const BufferedWriteBeat beat = w_queue_.front();
      w_queue_.pop_front();
      commit_write_beat(beat, cycles);
      if (fatal_error_ && abort_on_error_) {
        return;
      }
    }
  }

  UnifiedMemoryBus &bus_;
  BusWaitGenerator rd_wait_gen_;
  BusWaitGenerator wr_wait_gen_;
  uint32_t fixed_latency_rd_ = 0;
  bool random_backpressure_ = false;
  std::string port_name_;
  bool read_only_ = false;
  bool abort_on_error_ = true;

  Axi4SlaveSignals out_{};

  // 读通道状态
  bool     rd_active_     = false;
  uint8_t  rd_id_         = 0;
  uint32_t rd_start_addr_ = 0;
  uint32_t rd_cur_addr_   = 0;
  uint8_t  rd_len_        = 0;
  uint8_t  rd_size_       = 2;
  uint8_t  rd_burst_      = kAxiBurstIncr;
  uint8_t  rd_beat_idx_   = 0;
  bool     rd_is_sram_    = false;
  uint32_t rd_wait_rem_   = 0;

  // 写通道状态
  bool     aw_latched_         = false;
  uint8_t  aw_id_              = 0;
  uint32_t aw_start_addr_      = 0;
  uint32_t wr_cur_addr_        = 0;
  uint8_t  aw_len_             = 0;
  uint8_t  aw_size_            = 2;
  uint8_t  aw_burst_           = kAxiBurstIncr;
  bool     wr_is_sram_         = false;
  uint32_t wr_beats_committed_ = 0;
  bool     wr_resp_pending_    = false;
  uint32_t wr_wait_rem_        = 0;
  bool     wr_err_             = false;
  std::deque<BufferedWriteBeat> w_queue_;

  // A3.2.1 VALID 稳定性监测快照
  bool     prev_ar_stalled_ = false;
  uint32_t prev_araddr_     = 0;
  uint8_t  prev_arlen_      = 0;
  bool     prev_aw_stalled_ = false;
  uint32_t prev_awaddr_     = 0;
  uint8_t  prev_awlen_      = 0;
  bool     prev_w_stalled_  = false;
  uint32_t prev_wdata_      = 0;
  uint8_t  prev_wstrb_      = 0;
  uint8_t  prev_wlast_      = 0;

  // 诊断统计
  bool        fatal_error_  = false;
  std::string fatal_msg_;
  uint64_t    stall_cycles_ = 0;
  uint64_t    read_beats_   = 0;
  uint64_t    write_beats_  = 0;
};

// 可选退休指令观测口 SFINAE 探测（retire_valid + retire_pc，纯 C++17 无 Verilator 依赖，零侵入兼容未声明该端口的所有 AXI4 核）
template <typename T, typename = void>
struct HasRetireTrace : std::false_type {};

template <typename T>
struct HasRetireTrace<
    T,
    std::void_t<decltype(std::declval<T *>()->retire_valid),
                decltype(std::declval<T *>()->retire_pc)>> : std::true_type {};

#ifdef AXI4_ENABLE_VERILATOR_RUNNER

// 将标准单口 AXI4 DUT 端口（m_axi_*）绑定到 Axi4SlavePort
template <typename DutT>
inline Axi4MasterSignals sample_single_port_axi4(const DutT *dut) {
  Axi4MasterSignals s;
  s.awvalid = dut->m_axi_awvalid;
  s.awid    = dut->m_axi_awid;
  s.awaddr  = dut->m_axi_awaddr;
  s.awlen   = dut->m_axi_awlen;
  s.awsize  = dut->m_axi_awsize;
  s.awburst = dut->m_axi_awburst;
  s.wvalid  = dut->m_axi_wvalid;
  s.wdata   = dut->m_axi_wdata;
  s.wstrb   = dut->m_axi_wstrb;
  s.wlast   = dut->m_axi_wlast;
  s.bready  = dut->m_axi_bready;
  s.arvalid = dut->m_axi_arvalid;
  s.arid    = dut->m_axi_arid;
  s.araddr  = dut->m_axi_araddr;
  s.arlen   = dut->m_axi_arlen;
  s.arsize  = dut->m_axi_arsize;
  s.arburst = dut->m_axi_arburst;
  s.rready  = dut->m_axi_rready;
  return s;
}

template <typename DutT>
inline void drive_single_port_axi4(DutT *dut, const Axi4SlaveSignals &o) {
  dut->m_axi_awready = o.awready;
  dut->m_axi_wready  = o.wready;
  dut->m_axi_bvalid  = o.bvalid;
  dut->m_axi_bid     = o.bid;
  dut->m_axi_bresp   = o.bresp;
  dut->m_axi_arready = o.arready;
  dut->m_axi_rvalid  = o.rvalid;
  dut->m_axi_rid     = o.rid;
  dut->m_axi_rdata   = o.rdata;
  dut->m_axi_rresp   = o.rresp;
  dut->m_axi_rlast   = o.rlast;
}

// 将标准哈佛双口 AXI4 DUT 端口（i_axi_* + d_axi_*）绑定到双 Axi4SlavePort
template <typename DutT>
inline Axi4MasterSignals sample_ibus_axi4(const DutT *dut) {
  Axi4MasterSignals s;
  s.arvalid = dut->i_axi_arvalid;
  s.arid    = dut->i_axi_arid;
  s.araddr  = dut->i_axi_araddr;
  s.arlen   = dut->i_axi_arlen;
  s.arsize  = dut->i_axi_arsize;
  s.arburst = dut->i_axi_arburst;
  s.rready  = dut->i_axi_rready;
  return s;
}

template <typename DutT>
inline void drive_ibus_axi4(DutT *dut, const Axi4SlaveSignals &o) {
  dut->i_axi_arready = o.arready;
  dut->i_axi_rvalid  = o.rvalid;
  dut->i_axi_rid     = o.rid;
  dut->i_axi_rdata   = o.rdata;
  dut->i_axi_rresp   = o.rresp;
  dut->i_axi_rlast   = o.rlast;
}

template <typename DutT>
inline Axi4MasterSignals sample_dbus_axi4(const DutT *dut) {
  Axi4MasterSignals s;
  s.awvalid = dut->d_axi_awvalid;
  s.awid    = dut->d_axi_awid;
  s.awaddr  = dut->d_axi_awaddr;
  s.awlen   = dut->d_axi_awlen;
  s.awsize  = dut->d_axi_awsize;
  s.awburst = dut->d_axi_awburst;
  s.wvalid  = dut->d_axi_wvalid;
  s.wdata   = dut->d_axi_wdata;
  s.wstrb   = dut->d_axi_wstrb;
  s.wlast   = dut->d_axi_wlast;
  s.bready  = dut->d_axi_bready;
  s.arvalid = dut->d_axi_arvalid;
  s.arid    = dut->d_axi_arid;
  s.araddr  = dut->d_axi_araddr;
  s.arlen   = dut->d_axi_arlen;
  s.arsize  = dut->d_axi_arsize;
  s.arburst = dut->d_axi_arburst;
  s.rready  = dut->d_axi_rready;
  return s;
}

template <typename DutT>
inline void drive_dbus_axi4(DutT *dut, const Axi4SlaveSignals &o) {
  dut->d_axi_awready = o.awready;
  dut->d_axi_wready  = o.wready;
  dut->d_axi_bvalid  = o.bvalid;
  dut->d_axi_bid     = o.bid;
  dut->d_axi_bresp   = o.bresp;
  dut->d_axi_arready = o.arready;
  dut->d_axi_rvalid  = o.rvalid;
  dut->d_axi_rid     = o.rid;
  dut->d_axi_rdata   = o.rdata;
  dut->d_axi_rresp   = o.rresp;
  dut->d_axi_rlast   = o.rlast;
}

// 通用单口 AXI4 Verilator 仿真主控模板（标准顶层端口：clk, resetn, trap, m_axi_*）
template <typename DutT>
inline int run_axi4_single_port_sim(
    int argc,
    char **argv,
    const std::string &default_log,
    const std::string &trap_tag = "CORE_TRAP") {
  Verilated::commandArgs(argc, argv);

  SimConfig cfg;
  const int arg_rc = parse_sim_args(argc, argv, default_log, cfg);
  if (arg_rc != 0) {
    return (arg_rc > 0) ? 0 : 1;
  }

  UnifiedMemoryBus bus;
  if (!bus.init(cfg)) {
    return 1;
  }
  Axi4SlavePort axi(bus, cfg, "m_axi", false, 0xA1400001u, true);

  if (cfg.has_wait_model()) {
    std::cout << "Memory wait model: fixed_extra_cycles=" << cfg.mem_latency
              << " stall_seed=" << cfg.mem_stall_seed
              << " stall_max=" << cfg.mem_stall_max << "\n";
  }

  auto dut = std::make_unique<DutT>();
  uint64_t sim_time = 0;

#if VM_TRACE
  std::unique_ptr<VerilatedVcdC> tfp;
  if (!cfg.vcd_path.empty()) {
    Verilated::traceEverOn(true);
    tfp = std::make_unique<VerilatedVcdC>();
    dut->trace(tfp.get(), 99);
    tfp->open(cfg.vcd_path.c_str());
    if (!tfp->isOpen()) {
      std::cerr << "[ERROR] Cannot open VCD waveform file: " << cfg.vcd_path << "\n";
      return 1;
    }
  }
#else
  if (!cfg.vcd_path.empty()) {
    std::cerr << "[WARN] Simulator was built without --trace; ignoring --vcd=" << cfg.vcd_path << "\n";
  }
#endif

  auto dump_wave = [&]() {
#if VM_TRACE
    if (tfp) tfp->dump(sim_time);
#endif
    sim_time += 5;  // 10 ns period (100 MHz nominal)
  };

  dut->clk    = 0;
  dut->resetn = 0;
  drive_single_port_axi4(dut.get(), axi.outputs());
  dut->eval();
  dump_wave();

  // Hold reset for 10 cycles
  for (int i = 0; i < 10; ++i) {
    dut->clk = 1;
    dut->eval();
    dump_wave();
    dut->clk = 0;
    dut->eval();
    dump_wave();
  }
  dut->resetn = 1;
  dut->eval();

  uint64_t cycles = 0;
  int exit_code = 0;
  std::unordered_map<uint32_t, uint64_t> pc_hist;
  const bool collect_pc_hist = !cfg.pc_hist_path.empty();
  if constexpr (!HasRetireTrace<DutT>::value) {
    if (collect_pc_hist) {
      std::cerr << "[WARN] DUT does not expose retire_valid/retire_pc; skipping --pc-hist="
                << cfg.pc_hist_path << "\n";
    }
  }

  while (cycles < cfg.max_cycles) {
    // 先采样上升沿前的 Master 端口信号（与同步 Verilog AXI4 Slave 的上升沿采样完全一致）
    const Axi4MasterSignals m_in = sample_single_port_axi4(dut.get());

    dut->clk = 1;
    dut->eval();
    ++cycles;

    if constexpr (HasRetireTrace<DutT>::value) {
      if (collect_pc_hist && dut->retire_valid) {
        ++pc_hist[static_cast<uint32_t>(dut->retire_pc)];
      }
    }

    if (dut->trap) {
      dump_wave();
      std::cerr << "[ERROR] " << trap_tag << " asserted at cycle=" << cycles
                << " araddr=0x" << std::hex << m_in.araddr
                << " awaddr=0x" << m_in.awaddr << std::dec << "\n";
      exit_code = 2;
      break;
    }

    if (!axi.tick(m_in, cycles)) {
      drive_single_port_axi4(dut.get(), axi.outputs());
      dut->eval();
      dump_wave();
      exit_code = 3;
      break;
    }

    drive_single_port_axi4(dut.get(), axi.outputs());
    dut->eval();
    dump_wave();

    dut->clk = 0;
    dut->eval();
    dump_wave();

    if (bus.halted()) {
      break;
    }
  }

#if VM_TRACE
  if (tfp) {
    tfp->flush();
    tfp->close();
    std::cout << "Waveform written: " << cfg.vcd_path << "\n";
  }
#endif

  bus.close_uart();

  if (exit_code == 0 && !bus.halted() && cycles >= cfg.max_cycles) {
    std::cout << "Simulation timeout of " << cfg.max_cycles << " cycles reached\n";
    exit_code = 124;
  } else if (exit_code == 0) {
    if (!bus.dump_memory(cfg.mem_dumps)) {
      return 4;
    }
  }
  std::cout << "Executed cycles: " << cycles << "\n";
  std::cout << "Host timer reads: count=" << bus.mtime_read_count()
            << " span=" << bus.mtime_cycle_span();
  if (!bus.mtime_samples().empty()) {
    std::cout << " samples=" << bus.format_mtime_samples();
  }
  std::cout << "\n";
  if constexpr (HasRetireTrace<DutT>::value) {
    if (collect_pc_hist) {
      if (!write_pc_histogram(cfg.pc_hist_path, pc_hist)) {
        return 5;
      }
      std::cout << "PC histogram written: " << cfg.pc_hist_path
                << " (unique_pcs=" << pc_hist.size() << ")\n";
    }
  }
  if (cfg.has_wait_model()) {
    std::cout << "Bus stall cycles: total=" << axi.stall_cycles() << "\n";
  }
  return exit_code;
}

// 通用哈佛双口 AXI4 Verilator 仿真主控模板（标准顶层端口：clk, resetn, trap, i_axi_*, d_axi_*）
template <typename DutT>
inline int run_axi4_dual_port_sim(
    int argc,
    char **argv,
    const std::string &default_log,
    const std::string &trap_tag = "CORE_TRAP") {
  Verilated::commandArgs(argc, argv);

  SimConfig cfg;
  const int arg_rc = parse_sim_args(argc, argv, default_log, cfg);
  if (arg_rc != 0) {
    return (arg_rc > 0) ? 0 : 1;
  }

  UnifiedMemoryBus bus;
  if (!bus.init(cfg)) {
    return 1;
  }
  Axi4SlavePort ibus_axi(bus, cfg, "i_axi", true,  0xA1401111u, true);
  Axi4SlavePort dbus_axi(bus, cfg, "d_axi", false, 0xA1402222u, true);

  if (cfg.has_wait_model()) {
    std::cout << "Memory wait model: fixed_extra_cycles=" << cfg.mem_latency
              << " stall_seed=" << cfg.mem_stall_seed
              << " stall_max=" << cfg.mem_stall_max << "\n";
  }

  auto dut = std::make_unique<DutT>();
  uint64_t sim_time = 0;

#if VM_TRACE
  std::unique_ptr<VerilatedVcdC> tfp;
  if (!cfg.vcd_path.empty()) {
    Verilated::traceEverOn(true);
    tfp = std::make_unique<VerilatedVcdC>();
    dut->trace(tfp.get(), 99);
    tfp->open(cfg.vcd_path.c_str());
    if (!tfp->isOpen()) {
      std::cerr << "[ERROR] Cannot open VCD waveform file: " << cfg.vcd_path << "\n";
      return 1;
    }
  }
#else
  if (!cfg.vcd_path.empty()) {
    std::cerr << "[WARN] Simulator was built without --trace; ignoring --vcd=" << cfg.vcd_path << "\n";
  }
#endif

  auto dump_wave = [&]() {
#if VM_TRACE
    if (tfp) tfp->dump(sim_time);
#endif
    sim_time += 5;
  };

  dut->clk    = 0;
  dut->resetn = 0;
  drive_ibus_axi4(dut.get(), ibus_axi.outputs());
  drive_dbus_axi4(dut.get(), dbus_axi.outputs());
  dut->eval();
  dump_wave();

  for (int i = 0; i < 10; ++i) {
    dut->clk = 1;
    dut->eval();
    dump_wave();
    dut->clk = 0;
    dut->eval();
    dump_wave();
  }
  dut->resetn = 1;
  dut->eval();

  uint64_t cycles = 0;
  int exit_code = 0;
  std::unordered_map<uint32_t, uint64_t> pc_hist;
  const bool collect_pc_hist = !cfg.pc_hist_path.empty();
  if constexpr (!HasRetireTrace<DutT>::value) {
    if (collect_pc_hist) {
      std::cerr << "[WARN] DUT does not expose retire_valid/retire_pc; skipping --pc-hist="
                << cfg.pc_hist_path << "\n";
    }
  }

  while (cycles < cfg.max_cycles) {
    const Axi4MasterSignals i_in = sample_ibus_axi4(dut.get());
    const Axi4MasterSignals d_in = sample_dbus_axi4(dut.get());

    dut->clk = 1;
    dut->eval();
    ++cycles;

    if constexpr (HasRetireTrace<DutT>::value) {
      if (collect_pc_hist && dut->retire_valid) {
        ++pc_hist[static_cast<uint32_t>(dut->retire_pc)];
      }
    }

    if (dut->trap) {
      dump_wave();
      std::cerr << "[ERROR] " << trap_tag << " asserted at cycle=" << cycles
                << " ibus_araddr=0x" << std::hex << i_in.araddr
                << " dbus_araddr=0x" << d_in.araddr
                << " dbus_awaddr=0x" << d_in.awaddr << std::dec << "\n";
      exit_code = 2;
      break;
    }

    const bool ok_i = ibus_axi.tick(i_in, cycles);
    const bool ok_d = ok_i ? dbus_axi.tick(d_in, cycles) : false;
    drive_ibus_axi4(dut.get(), ibus_axi.outputs());
    drive_dbus_axi4(dut.get(), dbus_axi.outputs());
    dut->eval();
    dump_wave();

    if (!ok_i || !ok_d) {
      exit_code = 3;
      break;
    }

    dut->clk = 0;
    dut->eval();
    dump_wave();

    if (bus.halted()) {
      break;
    }
  }

#if VM_TRACE
  if (tfp) {
    tfp->flush();
    tfp->close();
    std::cout << "Waveform written: " << cfg.vcd_path << "\n";
  }
#endif

  bus.close_uart();

  if (exit_code == 0 && !bus.halted() && cycles >= cfg.max_cycles) {
    std::cout << "Simulation timeout of " << cfg.max_cycles << " cycles reached\n";
    exit_code = 124;
  } else if (exit_code == 0) {
    if (!bus.dump_memory(cfg.mem_dumps)) {
      return 4;
    }
  }
  std::cout << "Executed cycles: " << cycles << "\n";
  std::cout << "Host timer reads: count=" << bus.mtime_read_count()
            << " span=" << bus.mtime_cycle_span();
  if (!bus.mtime_samples().empty()) {
    std::cout << " samples=" << bus.format_mtime_samples();
  }
  std::cout << "\n";
  if constexpr (HasRetireTrace<DutT>::value) {
    if (collect_pc_hist) {
      if (!write_pc_histogram(cfg.pc_hist_path, pc_hist)) {
        return 5;
      }
      std::cout << "PC histogram written: " << cfg.pc_hist_path
                << " (unique_pcs=" << pc_hist.size() << ")\n";
    }
  }
  if (cfg.has_wait_model()) {
    std::cout << "Bus stall cycles: ibus=" << ibus_axi.stall_cycles()
              << " dbus=" << dbus_axi.stall_cycles()
              << " total=" << (ibus_axi.stall_cycles() + dbus_axi.stall_cycles()) << "\n";
  }
  return exit_code;
}

#endif  // AXI4_ENABLE_VERILATOR_RUNNER

}  // namespace riscv_eval
