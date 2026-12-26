// cores/common/sim_soc_base.hpp
// RISC-V 评测平台 · 统一 C++ Verilator 仿真底座（共享 1 MB SRAM + MMIO 外设 + 外部输入加载 + 内存结果区导出）
//
// 统一地址映射（与 Ibex simple_system / PicoRV32 / NEORV32 完全一致）：
//   - 0x0010_0000 ~ 0x001F_FFFF : 1 MB SRAM（加载主程序 .bin 及可选 --load-data 外部输入）
//   - 0x0002_0000               : SIM_CTRL_OUT  （写低 8 位输出字符到串口日志）
//   - 0x0002_0008               : SIM_CTRL_CTRL （写 bit0=1 优雅停机，退出码 0）
//   - 0x0003_0000 / 0x0003_0004 : TIMER_MTIME / TIMER_MTIMEH（64 位每拍自增硬件计时器）
//   - 0x0003_0008 / 0x0003_000C : TIMER_MTIMECMP / TIMER_MTIMECMPH
//
// 统一 CLI 接口：
//   <Vsim> --bin=<image.bin> [--log=<uart.log>] [-c <max_cycles>] [--vcd=<wave.vcd>]
//          [--load-data <file>@<addr>]... [--dump-mem <addr>:<len>:<out_file>]...
//          [--mem-latency <N>] [--mem-stall-seed <seed>] [--mem-stall-max <M>]

#pragma once

#include <algorithm>
#include <cctype>
#include <cerrno>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <string>
#include <type_traits>
#include <unordered_map>
#include <vector>

namespace riscv_eval {

constexpr uint32_t kRamBase     = 0x00100000u;
constexpr uint32_t kRamSize     = 0x00100000u;  // 1 MB
constexpr uint32_t kSimCtrlOut  = 0x00020000u;
constexpr uint32_t kSimCtrlHalt = 0x00020008u;
constexpr uint32_t kTimerMtime  = 0x00030000u;
constexpr uint32_t kTimerMtimeh = 0x00030004u;
constexpr uint32_t kTimerCmp    = 0x00030008u;
constexpr uint32_t kTimerCmph   = 0x0003000Cu;

struct DataLoadSpec {
  std::string path;
  uint32_t addr = 0;
};

struct MemDumpSpec {
  uint32_t addr = 0;
  uint32_t length = 0;
  std::string out_path;
};

struct SimConfig {
  std::string bin_path;
  std::string log_path;
  std::string vcd_path;
  std::string pc_hist_path;      // 可选：输出退休指令 PC 频次直方图，供 dynamic_profile.py 零大日志画像
  uint64_t max_cycles = 2000000ULL;
  uint32_t mem_latency = 0;      // 固定额外访存等待周期（0 = 默认 1 周期基线响应）
  uint32_t mem_stall_seed = 0;   // 非 0 开启确定性伪随机总线反压（xorshift32 种子）
  uint32_t mem_stall_max = 3;    // 随机反压单次最大额外等待拍数（仅 mem_stall_seed != 0 生效）
  std::vector<DataLoadSpec> data_loads;
  std::vector<MemDumpSpec> mem_dumps;

  bool has_wait_model() const {
    return mem_latency > 0 || mem_stall_seed != 0;
  }
};

// 将退休指令 PC 频次直方图按升序落盘（每行: 0x<8位hex> <count>），仅数 KB 即可无损统计千万拍动态指令占比
inline bool write_pc_histogram(
    const std::string &out_path,
    const std::unordered_map<uint32_t, uint64_t> &hist) {
  if (out_path.empty()) return true;
  std::vector<std::pair<uint32_t, uint64_t>> items(hist.begin(), hist.end());
  std::sort(items.begin(), items.end(), [](const auto &a, const auto &b) { return a.first < b.first; });
  std::ofstream ofs(out_path, std::ios::binary | std::ios::trunc);
  if (!ofs.is_open()) {
    std::cerr << "[ERROR] Cannot write PC histogram file: " << out_path << "\n";
    return false;
  }
  uint64_t total = 0;
  for (const auto &kv : items) total += kv.second;
  ofs << "# format=pc_hist_v1 unique_pcs=" << items.size() << " total_retired=" << total << "\n";
  for (const auto &kv : items) {
    ofs << "0x" << std::hex << std::setw(8) << std::setfill('0') << kv.first
        << " " << std::dec << kv.second << "\n";
  }
  ofs.flush();
  return ofs.good();
}

inline bool parse_u64(const std::string &s, uint64_t &out, int base = 0) {
  if (s.empty()) return false;
  if (std::isspace(static_cast<unsigned char>(s[0])) || s[0] == '-' || s[0] == '+') return false;
  errno = 0;
  char *end = nullptr;
  unsigned long long v = std::strtoull(s.c_str(), &end, base);
  if (errno == ERANGE || !end || *end != '\0') return false;
  out = static_cast<uint64_t>(v);
  return true;
}

inline bool parse_u32(const std::string &s, uint32_t &out) {
  uint64_t v = 0;
  if (!parse_u64(s, v, 0) || v > 0xFFFFFFFFULL) return false;
  out = static_cast<uint32_t>(v);
  return true;
}

inline bool parse_load_data_spec(const std::string &spec, DataLoadSpec &out) {
  const std::size_t at = spec.rfind('@');
  if (at == std::string::npos || at == 0 || at + 1 >= spec.size()) return false;
  out.path = spec.substr(0, at);
  return parse_u32(spec.substr(at + 1), out.addr);
}

inline bool parse_dump_mem_spec(const std::string &spec, MemDumpSpec &out) {
  const std::size_t c1 = spec.find(':');
  if (c1 == std::string::npos || c1 == 0) return false;
  const std::size_t c2 = spec.find(':', c1 + 1);
  if (c2 == std::string::npos || c2 == c1 + 1 || c2 + 1 >= spec.size()) return false;
  if (!parse_u32(spec.substr(0, c1), out.addr)) return false;
  if (!parse_u32(spec.substr(c1 + 1, c2 - c1 - 1), out.length)) return false;
  out.out_path = spec.substr(c2 + 1);
  return out.length > 0 && !out.out_path.empty();
}

inline void print_usage(const char *prog) {
  std::cerr
      << "Usage: " << prog
      << " --bin=<image.bin> [--log=<uart.log>] [-c <max_cycles>] [--vcd=<wave.vcd>]\n"
      << "       [--pc-hist=<pc_hist.txt>] [--load-data <file>@<addr>]... [--dump-mem <addr>:<len>:<out_file>]...\n"
      << "       [--mem-latency <N>] [--mem-stall-seed <seed>] [--mem-stall-max <M>]\n";
}

// 返回值: 0=正常解析继续执行, 1=已打印 --help 应退出 0, -1=参数错误应退出 1
inline int parse_sim_args(int argc, char **argv, const std::string &default_log, SimConfig &cfg) {
  cfg.log_path = default_log;
  for (int i = 1; i < argc; ++i) {
    std::string arg(argv[i]);
    if (arg.rfind("--bin=", 0) == 0) {
      cfg.bin_path = arg.substr(6);
    } else if (arg.rfind("--log=", 0) == 0) {
      cfg.log_path = arg.substr(6);
    } else if (arg.rfind("--pc-hist=", 0) == 0) {
      cfg.pc_hist_path = arg.substr(10);
    } else if (arg == "--pc-hist") {
      if (i + 1 >= argc) {
        std::cerr << "[ERROR] Missing value for --pc-hist\n";
        return -1;
      }
      cfg.pc_hist_path = argv[++i];
    } else if (arg.rfind("--vcd=", 0) == 0) {
      cfg.vcd_path = arg.substr(6);
    } else if (arg == "-c") {
      if (i + 1 >= argc) {
        std::cerr << "[ERROR] Missing value for -c\n";
        return -1;
      }
      if (!parse_u64(argv[++i], cfg.max_cycles, 10) || cfg.max_cycles == 0) {
        std::cerr << "[ERROR] Invalid -c max_cycles: " << argv[i] << "\n";
        return -1;
      }
    } else if (arg.rfind("--max-cycles=", 0) == 0) {
      const std::string val = arg.substr(13);
      if (!parse_u64(val, cfg.max_cycles, 10) || cfg.max_cycles == 0) {
        std::cerr << "[ERROR] Invalid --max-cycles value: " << val << "\n";
        return -1;
      }
    } else if (arg == "--load-data") {
      if (i + 1 >= argc) {
        std::cerr << "[ERROR] Missing value for --load-data\n";
        return -1;
      }
      DataLoadSpec spec;
      if (!parse_load_data_spec(argv[++i], spec)) {
        std::cerr << "[ERROR] Invalid --load-data spec (expected <file>@<addr>): " << argv[i] << "\n";
        return -1;
      }
      cfg.data_loads.push_back(spec);
    } else if (arg.rfind("--load-data=", 0) == 0) {
      DataLoadSpec spec;
      const std::string val = arg.substr(12);
      if (!parse_load_data_spec(val, spec)) {
        std::cerr << "[ERROR] Invalid --load-data spec (expected <file>@<addr>): " << val << "\n";
        return -1;
      }
      cfg.data_loads.push_back(spec);
    } else if (arg == "--dump-mem") {
      if (i + 1 >= argc) {
        std::cerr << "[ERROR] Missing value for --dump-mem\n";
        return -1;
      }
      MemDumpSpec spec;
      if (!parse_dump_mem_spec(argv[++i], spec)) {
        std::cerr << "[ERROR] Invalid --dump-mem spec (expected <addr>:<len>:<out_file>): " << argv[i] << "\n";
        return -1;
      }
      cfg.mem_dumps.push_back(spec);
    } else if (arg.rfind("--dump-mem=", 0) == 0) {
      MemDumpSpec spec;
      const std::string val = arg.substr(11);
      if (!parse_dump_mem_spec(val, spec)) {
        std::cerr << "[ERROR] Invalid --dump-mem spec (expected <addr>:<len>:<out_file>): " << val << "\n";
        return -1;
      }
      cfg.mem_dumps.push_back(spec);
    } else if (arg == "--mem-latency") {
      if (i + 1 >= argc || !parse_u32(argv[++i], cfg.mem_latency)) {
        std::cerr << "[ERROR] Invalid value for --mem-latency (expected uint32 >= 0)\n";
        return -1;
      }
    } else if (arg.rfind("--mem-latency=", 0) == 0) {
      const std::string val = arg.substr(14);
      if (!parse_u32(val, cfg.mem_latency)) {
        std::cerr << "[ERROR] Invalid --mem-latency value: " << val << "\n";
        return -1;
      }
    } else if (arg == "--mem-stall-seed") {
      if (i + 1 >= argc || !parse_u32(argv[++i], cfg.mem_stall_seed)) {
        std::cerr << "[ERROR] Invalid value for --mem-stall-seed (expected uint32 >= 0)\n";
        return -1;
      }
    } else if (arg.rfind("--mem-stall-seed=", 0) == 0) {
      const std::string val = arg.substr(17);
      if (!parse_u32(val, cfg.mem_stall_seed)) {
        std::cerr << "[ERROR] Invalid --mem-stall-seed value: " << val << "\n";
        return -1;
      }
    } else if (arg == "--mem-stall-max") {
      if (i + 1 >= argc || !parse_u32(argv[++i], cfg.mem_stall_max)) {
        std::cerr << "[ERROR] Invalid value for --mem-stall-max (expected uint32 >= 0)\n";
        return -1;
      }
    } else if (arg.rfind("--mem-stall-max=", 0) == 0) {
      const std::string val = arg.substr(16);
      if (!parse_u32(val, cfg.mem_stall_max)) {
        std::cerr << "[ERROR] Invalid --mem-stall-max value: " << val << "\n";
        return -1;
      }
    } else if (arg == "-h" || arg == "--help") {
      print_usage(argv[0]);
      return 1;
    } else if (!arg.empty() && arg[0] == '+') {
      // Ignore Verilator plusargs if passed
    } else {
      std::cerr << "[ERROR] Unknown argument: " << arg << "\n";
      print_usage(argv[0]);
      return -1;
    }
  }

  if (cfg.bin_path.empty()) {
    std::cerr << "[ERROR] Missing --bin=<image.bin>\n";
    print_usage(argv[0]);
    return -1;
  }
  return 0;
}

// 确定性访存等待周期发生器（支持固定多周期延迟 + xorshift32 伪随机反压）
class BusWaitGenerator {
 public:
  BusWaitGenerator(uint32_t fixed_extra = 0, uint32_t seed = 0, uint32_t stall_max = 3, uint32_t channel_salt = 0)
      : fixed_extra_(fixed_extra), stall_max_(stall_max), random_enabled_(seed != 0) {
    if (random_enabled_) {
      rng_ = seed ^ channel_salt;
      if (rng_ == 0) {
        rng_ = 0x6D2B79F5u ^ channel_salt;
        if (rng_ == 0) rng_ = 1u;
      }
    }
  }

  uint32_t next_wait_cycles() {
    uint32_t w = fixed_extra_;
    if (random_enabled_ && stall_max_ > 0) {
      uint32_t x = rng_;
      x ^= x << 13;
      x ^= x >> 17;
      x ^= x << 5;
      rng_ = x;
      w += (x % (stall_max_ + 1u));
    }
    return w;
  }

 private:
  uint32_t fixed_extra_ = 0;
  uint32_t stall_max_ = 3;
  uint32_t rng_ = 0;
  bool random_enabled_ = false;
};

// 电平保持型总线等待通道（适用于 Valid/Ready、Wishbone CYC/STB、AXI-Lite 等请求保持至 ready/ack 的协议）
// - 每拍上升沿调用 tick(req_active, apply_wait)：
//   * 返回 true  -> 本拍立即完成访存并拉高 ready/ack，且复位为下一笔请求就绪；
//   * 返回 false -> 本拍处于等待反压，保持 ready/ack = 0。
// - 当 fixed_extra == 0 且 seed == 0 时，首次调用即返回 true，与原 1 周期基线 100% 逐位一致。
class LevelWaitChannel {
 public:
  LevelWaitChannel(const SimConfig &cfg, uint32_t channel_salt = 0)
      : gen_(cfg.mem_latency, cfg.mem_stall_seed, cfg.mem_stall_max, channel_salt) {}

  bool tick(bool req_active, bool apply_wait) {
    if (!req_active) {
      active_ = false;
      rem_ = 0;
      return false;
    }
    if (!active_) {
      const uint32_t w = apply_wait ? gen_.next_wait_cycles() : 0u;
      if (w == 0u) {
        return true;
      }
      active_ = true;
      rem_ = w - 1u;
      ++stall_cycles_;
      return false;
    }
    if (rem_ == 0u) {
      active_ = false;
      return true;
    }
    --rem_;
    ++stall_cycles_;
    return false;
  }

  uint64_t stall_cycles() const { return stall_cycles_; }

 private:
  BusWaitGenerator gen_;
  bool active_ = false;
  uint32_t rem_ = 0;
  uint64_t stall_cycles_ = 0;
};

// 单拍脉冲请求型总线等待通道（适用于 NEORV32 ibus/dbus、OBI 等 stb 仅拉高 1 拍随后进入 PENDING 等 ack 的协议）
// - 收到 stb_pulse 时锁存请求内容 in_req；若 w == 0 立即返回 true（与原 1 周期基线一致）；
// - 若 w > 0 则保持 ack = 0 并在倒计数归零当拍通过 out_req 释放锁存请求、返回 true。
template <typename ReqT>
class PulseWaitChannel {
 public:
  PulseWaitChannel(const SimConfig &cfg, uint32_t channel_salt = 0)
      : gen_(cfg.mem_latency, cfg.mem_stall_seed, cfg.mem_stall_max, channel_salt) {}

  bool tick(bool stb_pulse, const ReqT &in_req, bool apply_wait, ReqT &out_req) {
    if (stb_pulse) {
      const uint32_t w = apply_wait ? gen_.next_wait_cycles() : 0u;
      if (w == 0u) {
        pending_ = false;
        rem_ = 0;
        out_req = in_req;
        return true;
      }
      latched_ = in_req;
      pending_ = true;
      rem_ = w - 1u;
      ++stall_cycles_;
      return false;
    }
    if (!pending_) {
      return false;
    }
    if (rem_ == 0u) {
      pending_ = false;
      out_req = latched_;
      return true;
    }
    --rem_;
    ++stall_cycles_;
    return false;
  }

  uint64_t stall_cycles() const { return stall_cycles_; }

 private:
  BusWaitGenerator gen_;
  ReqT latched_{};
  bool pending_ = false;
  uint32_t rem_ = 0;
  uint64_t stall_cycles_ = 0;
};

class UnifiedMemoryBus {
 public:
  UnifiedMemoryBus() : ram_(kRamSize, 0) {}

  static bool is_ram_addr(uint32_t addr) {
    return addr >= kRamBase && addr < (kRamBase + kRamSize);
  }

  bool init(const SimConfig &cfg) {
    // 1) 加载主程序镜像到 kRamBase (0x0010_0000)
    if (!load_file_into_ram(cfg.bin_path, kRamBase, "binary image")) {
      return false;
    }
    // 2) 加载所有外部输入数据文件（--load-data <file>@<addr>）
    for (const auto &spec : cfg.data_loads) {
      if (!load_file_into_ram(spec.path, spec.addr, "external data")) {
        return false;
      }
      std::cout << "Loaded external data: " << spec.path << " @ 0x" << std::hex << spec.addr << std::dec << "\n";
    }
    // 3) 打开串口日志
    uart_log_.open(cfg.log_path, std::ios::binary | std::ios::trunc);
    if (!uart_log_) {
      std::cerr << "[ERROR] Cannot open UART log file: " << cfg.log_path << "\n";
      return false;
    }
    return true;
  }

  // 指令总线只读访问（仅允许落在 SRAM 区间）
  bool fetch_word(uint32_t addr, uint32_t &rdata) const {
    if (addr >= kRamBase && addr < (kRamBase + kRamSize)) {
      const uint32_t word_off = (addr - kRamBase) & ~3u;
      rdata = read_word_le(word_off);
      return true;
    }
    rdata = 0;
    return false;
  }

  // 数据总线/统一总线访问（覆盖 SRAM + UART + SIM_CTRL_HALT + 64-bit MTIME/MTIMECMP）
  bool access_data(uint32_t addr, bool is_write, uint32_t wdata, uint8_t wstrb, uint64_t cycles, uint32_t &rdata) {
    rdata = 0;
    if (addr >= kRamBase && addr < (kRamBase + kRamSize)) {
      const uint32_t word_off = (addr - kRamBase) & ~3u;
      if (is_write) {
        if (wstrb & 0x1u) ram_[word_off + 0] = static_cast<uint8_t>((wdata >>  0) & 0xFFu);
        if (wstrb & 0x2u) ram_[word_off + 1] = static_cast<uint8_t>((wdata >>  8) & 0xFFu);
        if (wstrb & 0x4u) ram_[word_off + 2] = static_cast<uint8_t>((wdata >> 16) & 0xFFu);
        if (wstrb & 0x8u) ram_[word_off + 3] = static_cast<uint8_t>((wdata >> 24) & 0xFFu);
      } else {
        rdata = read_word_le(word_off);
      }
      return true;
    }
    if (addr == kSimCtrlOut) {
      if (is_write) {
        const char ch = static_cast<char>(wdata & 0xFFu);
        uart_log_.put(ch);
        if (ch == '\n') {
          uart_log_.flush();
        }
      }
      return true;
    }
    if (addr == kSimCtrlHalt) {
      if (is_write && (wdata & 0x1u) != 0) {
        halted_ = true;
      }
      return true;
    }
    if (addr == kTimerMtime) {
      if (!is_write) {
        rdata = static_cast<uint32_t>(cycles & 0xFFFFFFFFULL);
        if (mtime_read_count_ == 0) {
          first_mtime_cycle_ = cycles;
        }
        last_mtime_cycle_ = cycles;
        ++mtime_read_count_;
        if (mtime_head_samples_.size() < 16) {
          mtime_head_samples_.push_back(cycles);
        } else {
          if (mtime_tail_samples_.size() >= 16) {
            mtime_tail_samples_.erase(mtime_tail_samples_.begin());
          }
          mtime_tail_samples_.push_back(cycles);
        }
        mtime_samples_dirty_ = true;
      }
      return true;
    }
    if (addr == kTimerMtimeh) {
      if (!is_write) rdata = static_cast<uint32_t>((cycles >> 32) & 0xFFFFFFFFULL);
      return true;
    }
    if (addr == kTimerCmp) {
      if (is_write) timer_cmp_lo_ = wdata; else rdata = timer_cmp_lo_;
      return true;
    }
    if (addr == kTimerCmph) {
      if (is_write) timer_cmp_hi_ = wdata; else rdata = timer_cmp_hi_;
      return true;
    }
    return false;
  }

  bool halted() const { return halted_; }
  uint64_t mtime_read_count() const { return mtime_read_count_; }
  uint64_t mtime_cycle_span() const {
    return (mtime_read_count_ >= 2 && last_mtime_cycle_ >= first_mtime_cycle_)
               ? (last_mtime_cycle_ - first_mtime_cycle_)
               : 0ULL;
  }
  const std::vector<uint64_t> &mtime_samples() const {
    if (mtime_samples_dirty_) {
      mtime_merged_samples_.clear();
      mtime_merged_samples_.reserve(mtime_head_samples_.size() + mtime_tail_samples_.size());
      for (uint64_t v : mtime_head_samples_) {
        mtime_merged_samples_.push_back(v);
      }
      for (uint64_t v : mtime_tail_samples_) {
        if (mtime_merged_samples_.empty() || v >= mtime_merged_samples_.back()) {
          mtime_merged_samples_.push_back(v);
        }
      }
      mtime_samples_dirty_ = false;
    }
    return mtime_merged_samples_;
  }
  std::string format_mtime_samples(std::size_t limit = 32) const {
    const auto &samples = mtime_samples();
    std::string out;
    if (samples.size() <= limit) {
      for (std::size_t i = 0; i < samples.size(); ++i) {
        if (i > 0) out.push_back(',');
        out += std::to_string(samples[i]);
      }
      return out;
    }
    const std::size_t head_n = limit / 2;
    const std::size_t tail_n = limit - head_n;
    for (std::size_t i = 0; i < head_n; ++i) {
      if (i > 0) out.push_back(',');
      out += std::to_string(samples[i]);
    }
    for (std::size_t i = samples.size() - tail_n; i < samples.size(); ++i) {
      if (!out.empty()) out.push_back(',');
      out += std::to_string(samples[i]);
    }
    return out;
  }

  bool dump_memory(const std::vector<MemDumpSpec> &dumps) const {
    for (const auto &spec : dumps) {
      if (spec.addr < kRamBase) {
        std::cerr << "[ERROR] --dump-mem addr out of SRAM range: 0x" << std::hex << spec.addr << std::dec << "\n";
        return false;
      }
      const uint64_t off = static_cast<uint64_t>(spec.addr) - static_cast<uint64_t>(kRamBase);
      if (off + static_cast<uint64_t>(spec.length) > static_cast<uint64_t>(kRamSize)) {
        std::cerr << "[ERROR] --dump-mem range exceeds SRAM: addr=0x" << std::hex << spec.addr
                  << " len=" << std::dec << spec.length << "\n";
        return false;
      }
      const std::filesystem::path out_fs_path(spec.out_path);
      if (out_fs_path.has_parent_path()) {
        std::error_code ec;
        std::filesystem::create_directories(out_fs_path.parent_path(), ec);
      }
      std::ofstream fout(spec.out_path, std::ios::binary | std::ios::trunc);
      if (!fout) {
        std::cerr << "[ERROR] Cannot open --dump-mem output file: " << spec.out_path << "\n";
        return false;
      }
      fout.write(reinterpret_cast<const char *>(ram_.data() + off), static_cast<std::streamsize>(spec.length));
      if (!fout) {
        std::cerr << "[ERROR] Failed writing --dump-mem output file: " << spec.out_path << "\n";
        return false;
      }
      fout.close();
      std::cout << "Memory dumped: " << spec.out_path << " (" << spec.length
                << " bytes @ 0x" << std::hex << spec.addr << std::dec << ")\n";
    }
    return true;
  }

  void close_uart() {
    if (uart_log_.is_open()) {
      uart_log_.flush();
      uart_log_.close();
    }
  }

 private:
  uint32_t read_word_le(uint32_t word_off) const {
    return static_cast<uint32_t>(ram_[word_off + 0])
         | (static_cast<uint32_t>(ram_[word_off + 1]) << 8)
         | (static_cast<uint32_t>(ram_[word_off + 2]) << 16)
         | (static_cast<uint32_t>(ram_[word_off + 3]) << 24);
  }

  bool load_file_into_ram(const std::string &path, uint32_t addr, const char *label) {
    if (addr < kRamBase || addr >= (kRamBase + kRamSize)) {
      std::cerr << "[ERROR] Target address for " << label << " out of SRAM range: 0x"
                << std::hex << addr << std::dec << "\n";
      return false;
    }
    std::ifstream fin(path, std::ios::binary | std::ios::ate);
    if (!fin) {
      std::cerr << "[ERROR] Cannot open " << label << ": " << path << "\n";
      return false;
    }
    const std::streamsize sz = fin.tellg();
    const uint64_t off = static_cast<uint64_t>(addr) - static_cast<uint64_t>(kRamBase);
    if (sz <= 0 || off + static_cast<uint64_t>(sz) > static_cast<uint64_t>(kRamSize)) {
      std::cerr << "[ERROR] Invalid " << label << " size (" << sz << " bytes) for addr 0x"
                << std::hex << addr << std::dec << "\n";
      return false;
    }
    fin.seekg(0, std::ios::beg);
    if (!fin.read(reinterpret_cast<char *>(ram_.data() + off), sz)) {
      std::cerr << "[ERROR] Failed to read " << label << ": " << path << "\n";
      return false;
    }
    return true;
  }

  std::vector<uint8_t> ram_;
  std::ofstream uart_log_;
  uint32_t timer_cmp_lo_ = 0;
  uint32_t timer_cmp_hi_ = 0;
  uint64_t mtime_read_count_ = 0;
  uint64_t first_mtime_cycle_ = 0;
  uint64_t last_mtime_cycle_ = 0;
  std::vector<uint64_t> mtime_head_samples_;
  std::vector<uint64_t> mtime_tail_samples_;
  mutable std::vector<uint64_t> mtime_merged_samples_;
  mutable bool mtime_samples_dirty_ = false;
  bool halted_ = false;
};

}  // namespace riscv_eval
