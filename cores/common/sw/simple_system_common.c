// cores/common/sw/simple_system_common.c
// 平台统一受保护的串口输出、仿真停机与外置 64-bit MMIO 计时器读取实现
#include "simple_system_common.h"

int putchar(int c) {
  DEV_WRITE(SIM_CTRL_BASE + SIM_CTRL_OUT, (uint32_t)(unsigned char)c);
  return c;
}

int puts(const char *str) {
  while (*str) {
    putchar(*str++);
  }
  return 0;
}

void puthex(uint32_t h) {
  for (int i = 0; i < 8; i++) {
    uint32_t cur_digit = h >> 28;
    if (cur_digit < 10) {
      putchar((int)('0' + cur_digit));
    } else {
      putchar((int)('A' - 10 + cur_digit));
    }
    h <<= 4;
  }
}

void sim_halt(void) {
  DEV_WRITE(SIM_CTRL_BASE + SIM_CTRL_CTRL, 1u);
}

uint64_t timer_read(void) {
  uint32_t hi, lo;
  do {
    hi = DEV_READ(TIMER_BASE + TIMER_MTIMEH, 0);
    lo = DEV_READ(TIMER_BASE + TIMER_MTIME, 0);
  } while (hi != DEV_READ(TIMER_BASE + TIMER_MTIMEH, 0));
  return ((uint64_t)hi << 32) | lo;
}
