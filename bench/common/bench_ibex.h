// bench_ibex.h -- 测试程序统一裸机运行环境与 MMIO 计时封装
// 兼容 Ibex / NEORV32 / PicoRV32 / VexRiscv 及无 CSR 的纯 RV32I 教学核：
//   - 周期计时 (CYCLES) 100% 统一走平台外置硬件 MMIO 计时器 TIMER_MTIME (TIMER_BASE + 0x0)，
//     不依赖核内 mcycle / rdcycle CSR；
//   - 退休指令计数 (INSTRET) 为可选辅助指标：支持 Zicsr/Zicntr 的核默认采集用于 CPI 与指令流自证；
//     无 CSR 的纯 RV32I 核通过 -DBENCH_NO_CSR 编译宏彻底屏蔽全部 CSR 指令，实现零 CSR 依赖运行。
//
// 输出约定（供 checker 从串口日志解析）：
//   BENCH_BEGIN <name>
//   CHECK_FAIL <id>          （每个失败检查一行，可为 0 行）
//   CYCLES=0x........        （MMIO TIMER_MTIME 差值，16 进制）
//   INSTRET=0x........       （可选：minstret/rdinstret 差值，-DBENCH_NO_CSR 时省略）
//   RESULT: PASS | FAIL <n>
#ifndef BENCH_IBEX_H
#define BENCH_IBEX_H

#include <stdint.h>
#include "simple_system_common.h"

// 单文件测试默认内部定义状态；多文件基准（如 Embench/CoreMark）可在辅文件中定义
// BENCH_IBEX_EXTERN_STATE，仅在主文件中定义实际计数变量，避免多份副本。
#ifdef BENCH_IBEX_EXTERN_STATE
extern uint32_t g_fail_count;
#else
static uint32_t g_fail_count = 0;
#endif

#define BENCH_BEGIN(name)      \
  do {                         \
    puts("BENCH_BEGIN " name "\n"); \
  } while (0)

#define CHECK_EQ(id, got, expect)                \
  do {                                           \
    if ((uint32_t)(got) != (uint32_t)(expect)) { \
      g_fail_count++;                            \
      puts("CHECK_FAIL ");                       \
      puthex(id);                                \
      puts("\n");                                \
    }                                            \
  } while (0)

// 平台统一主计时源：直接读取 TB 外置 MMIO 计时器 TIMER_MTIME 低 32 位（每时钟周期 +1，纯 lw 指令、零 CSR 依赖）
static inline uint32_t rd_mmio_mtime_lo(void) {
  return *(volatile uint32_t *)(uintptr_t)(TIMER_BASE + TIMER_MTIME);
}

// 兼容旧符号名：统一收口至 MMIO TIMER_MTIME，严禁走核内 CSR 计时
static inline uint32_t rd_mcycle(void) {
  return rd_mmio_mtime_lo();
}

#ifndef BENCH_NO_CSR
static inline uint32_t rd_minstret(void) {
  uint32_t v;
  PCOUNT_READ(minstret, v);
  return v;
}
#define BENCH_PCOUNT_ENABLE() pcount_enable(1)
#define BENCH_RD_INSTRET()    rd_minstret()
#define BENCH_PRINT_INSTRET(delta_i)          \
  do {                                        \
    puts("INSTRET=");                         \
    puthex((uint32_t)(delta_i));              \
    puts("\n");                               \
  } while (0)
#else
static inline uint32_t rd_minstret(void) {
  return 0u;
}
#define BENCH_PCOUNT_ENABLE() do {} while (0)
#define BENCH_RD_INSTRET()    (0u)
#define BENCH_PRINT_INSTRET(delta_i) do { (void)(delta_i); } while (0)
#endif

// 在被测区域前后取 MMIO 周期差值（及可选 minstret 差值）并插入编译器内存屏障，防止 -O2 把计算移出计时窗口。
// 若需在计时结束后先打印辅助信息再汇报，可分别调用 MEASURE_STOP() 与 BENCH_REPORT()。
#define MEASURE_START()                 \
  uint32_t _c0, _i0, _c1 = 0, _i1 = 0;  \
  BENCH_PCOUNT_ENABLE();                \
  asm volatile("" ::: "memory");        \
  _i0 = BENCH_RD_INSTRET();             \
  _c0 = rd_mmio_mtime_lo();             \
  asm volatile("" ::: "memory")

#define MEASURE_STOP()                  \
  do {                                  \
    asm volatile("" ::: "memory");      \
    _c1 = rd_mmio_mtime_lo();           \
    _i1 = BENCH_RD_INSTRET();           \
    asm volatile("" ::: "memory");      \
  } while (0)

#define BENCH_REPORT()                                \
  do {                                                \
    puts("CYCLES=");   puthex(_c1 - _c0); puts("\n"); \
    BENCH_PRINT_INSTRET(_i1 - _i0);                   \
    if (g_fail_count == 0) {                          \
      puts("RESULT: PASS\n");                         \
    } else {                                          \
      puts("RESULT: FAIL ");                          \
      puthex(g_fail_count);                           \
      puts("\n");                                     \
    }                                                 \
    sim_halt();                                       \
  } while (0)

#define MEASURE_END_AND_REPORT()        \
  do {                                  \
    MEASURE_STOP();                     \
    BENCH_REPORT();                     \
  } while (0)

// 内存结果区 / 签名比对专用：仅上报 MMIO 周期与可选指令数并停机（不打印 PASS/FAIL，完全由宿主机比对内存 dump）
#define BENCH_REPORT_METRICS_ONLY()                   \
  do {                                                \
    puts("CYCLES=");   puthex(_c1 - _c0); puts("\n"); \
    BENCH_PRINT_INSTRET(_i1 - _i0);                   \
    sim_halt();                                       \
  } while (0)

// PicoRV32 / NEORV32 / VexRiscv 由 cores/common/sim_soc_base.hpp 直接 --dump-mem，此宏展开为空；
// Ibex 官方仿真器无 --dump-mem 参数，flow/run_ibex.sh 仅在 DUMP_MEM 非空时注入 -DBENCH_UART_MEMDUMP 以便停表后回传内存区。
#ifdef BENCH_UART_MEMDUMP
static inline void bench_uart_dump_region(uint32_t addr, uint32_t len_bytes) {
  const volatile uint32_t *p = (const volatile uint32_t *)(uintptr_t)addr;
  uint32_t words = (len_bytes + 3u) >> 2;
  puts("MEMDUMP_BEGIN ");
  puthex(addr);
  puts(" ");
  puthex(len_bytes);
  puts("\n");
  for (uint32_t i = 0; i < words; ++i) {
    puts("MEMDUMP_WORD ");
    puthex(p[i]);
    puts("\n");
  }
  puts("MEMDUMP_END\n");
}
#define BENCH_DUMP_REGION_IF_NEEDED(addr, len_bytes) bench_uart_dump_region((addr), (len_bytes))
#else
#define BENCH_DUMP_REGION_IF_NEEDED(addr, len_bytes) do { (void)(addr); (void)(len_bytes); } while (0)
#endif

#endif  // BENCH_IBEX_H
