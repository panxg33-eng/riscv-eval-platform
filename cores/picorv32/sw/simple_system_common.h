// cores/picorv32/sw/simple_system_common.h
// PicoRV32 极简运行时兼容头：对外暴露与 Ibex simple_system_common.h 相同的 API，
// 将性能计数器映射至 PicoRV32 原生支持的只读用户计数器 rdcycle / rdinstret，
// 使 bench/ 下 40 个非特权测试源码无需任何修改即可直接编译运行。
#ifndef SIMPLE_SYSTEM_COMMON_H__
#define SIMPLE_SYSTEM_COMMON_H__

#include <stdint.h>
#include "simple_system_regs.h"

#define DEV_WRITE(addr, val) (*((volatile uint32_t *)(addr)) = (val))
#define DEV_READ(addr, val)  (*((volatile uint32_t *)(addr)))

/* PicoRV32 无 M-mode mcycle/minstret CSR，映射为只读 cycle / instret (0xC00 / 0xC02) */
#define _PICO_CSR_mcycle   cycle
#define _PICO_CSR_minstret instret
#define _PICO_CSR_cycle    cycle
#define _PICO_CSR_instret  instret
#define _PICO_STR1(x)      #x
#define _PICO_STR(x)       _PICO_STR1(x)
#define PCOUNT_READ(name, dst) \
  asm volatile("csrr %0, " _PICO_STR(_PICO_CSR_##name) ";" : "=r"(dst))

int putchar(int c);
int puts(const char *str);
void puthex(uint32_t h);
void sim_halt(void);

/* PicoRV32 计数器上电常开，无需写 mcountinhibit (0x320) */
static inline void pcount_enable(int enable) { (void)enable; }
static inline void pcount_reset(void) {}
static inline void icache_enable(int enable) { (void)enable; }

uint64_t timer_read(void);

#endif  // SIMPLE_SYSTEM_COMMON_H__
