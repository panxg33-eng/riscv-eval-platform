// bench/custom/sig_stream/sig_stream.c
// 示范用例 2（外部种子输入加载 + RISCOF 风格 32-bit 十六进制签名比对 signature）：
//   1. 仿真前由底座将外部二进制文件 input_seed.dat (32B) 加载到 SRAM 0x0014_0100；
//   2. CPU 读取 8 个种子字，各自执行 4 轮 xorshift32 并链式反馈，将 8 个签名词写入 0x0018_0100 (32B)；
//   3. 串口仅上报 CYCLES/INSTRET，最终由仿真器导出 0x0018_0100 并与 expected.sig 逐行比对。

#include "bench_ibex.h"

#define SEED_ADDR    0x00140100u
#define SIG_ADDR     0x00180100u
#define SIG_WORDS    8u
#define SIG_BYTES    (SIG_WORDS * 4u)

static inline uint32_t xorshift32_step(uint32_t x) {
  x ^= x << 13;
  x ^= x >> 17;
  x ^= x << 5;
  return x;
}

int main(void) {
  BENCH_BEGIN("sig_stream");

  const volatile uint32_t *seeds = (const volatile uint32_t *)(uintptr_t)SEED_ADDR;
  volatile uint32_t *sig_out = (volatile uint32_t *)(uintptr_t)SIG_ADDR;

  MEASURE_START();
  uint32_t prev = 0xA5A55A5Au;
  for (uint32_t i = 0; i < SIG_WORDS; ++i) {
    uint32_t x = seeds[i] ^ prev;
    for (uint32_t r = 0; r < 4u; ++r) {
      x = xorshift32_step(x);
    }
    if ((x & 1u) != 0u) {
      x ^= 0x9E3779B9u;
    } else {
      x += 0x7F4A7C15u;
    }
    sig_out[i] = x;
    prev = x;
  }
  MEASURE_STOP();

  BENCH_DUMP_REGION_IF_NEEDED(SIG_ADDR, SIG_BYTES);
  BENCH_REPORT_METRICS_ONLY();
  return 0;
}
