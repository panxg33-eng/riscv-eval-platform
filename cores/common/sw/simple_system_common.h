// cores/common/sw/simple_system_common.h
// 平台统一受保护的裸机运行时头文件：锁定标准 MMIO 读写与性能计数器访问契约
#ifndef SIMPLE_SYSTEM_COMMON_H__
#define SIMPLE_SYSTEM_COMMON_H__

#include <stdint.h>
#include "simple_system_regs.h"

#define DEV_WRITE(addr, val) (*((volatile uint32_t *)(addr)) = (val))
#define DEV_READ(addr, val)  (*((volatile uint32_t *)(addr)))

#ifdef BENCH_CSR_MINSTRET
#define _PLAT_CSR_mcycle   mcycle
#define _PLAT_CSR_minstret minstret
#else
#define _PLAT_CSR_mcycle   cycle
#define _PLAT_CSR_minstret instret
#endif
#define _PLAT_CSR_cycle    cycle
#define _PLAT_CSR_instret  instret
#define _PLAT_STR1(x)      #x
#define _PLAT_STR(x)       _PLAT_STR1(x)
#define PCOUNT_READ(name, dst) \
  asm volatile("csrr %0, " _PLAT_STR(_PLAT_CSR_##name) ";" : "=r"(dst))

int putchar(int c);
int puts(const char *str);
void puthex(uint32_t h);
void sim_halt(void);

static inline void pcount_enable(int enable) { (void)enable; }
static inline void pcount_reset(void) {}
static inline void icache_enable(int enable) { (void)enable; }

uint64_t timer_read(void);

#endif  // SIMPLE_SYSTEM_COMMON_H__
