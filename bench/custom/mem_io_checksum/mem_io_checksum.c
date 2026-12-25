// bench/custom/mem_io_checksum/mem_io_checksum.c
// 示范用例 1（外部输入加载 + 内存结果区逐字节比对 memory_compare）：
//   1. 仿真前由底座将外部二进制文件 input_vec.dat (64B) 加载到 SRAM 0x0014_0000；
//   2. CPU 读取 16 个 32-bit 输入字，执行纯 RV32I 搅拌与前缀校验运算，写入结果区 0x0018_0000 (64B)；
//   3. 串口仅上报 CYCLES/INSTRET（不输出 PASS/FAIL），最终由仿真器导出 0x0018_0000 内存并由宿主机逐字节比对 expected_mem.dat。

#include "bench_ibex.h"

#define INPUT_ADDR   0x00140000u
#define OUTPUT_ADDR  0x00180000u
#define WORD_COUNT   16u
#define REGION_BYTES (WORD_COUNT * 4u)

int main(void) {
  BENCH_BEGIN("mem_io_checksum");

  const volatile uint32_t *in_buf = (const volatile uint32_t *)(uintptr_t)INPUT_ADDR;
  volatile uint32_t *out_buf = (volatile uint32_t *)(uintptr_t)OUTPUT_ADDR;

  MEASURE_START();
  uint32_t acc = 0x13579BDFu;
  uint32_t step = 0x01010101u;
  for (uint32_t i = 0; i < WORD_COUNT; ++i) {
    uint32_t v = in_buf[i];
    uint32_t rot = (acc << 5) | (acc >> 27);
    acc = (acc ^ v) + rot + step;
    out_buf[i] = acc ^ (v >> 3) ^ (v << 7);
    step += 0x01010101u;
  }
  MEASURE_STOP();

  BENCH_DUMP_REGION_IF_NEEDED(OUTPUT_ADDR, REGION_BYTES);
  BENCH_REPORT_METRICS_ONLY();
  return 0;
}
