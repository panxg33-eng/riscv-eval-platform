// hazard_chain.c -- 流水线冒险专项（自编）：数据相关链、load-use、store->load 转发、分支方向
// 目的: 为微架构压力维度提供可复现的小负载；功能检查 + 周期/指令数采集。
// 实现要点: 全部用 asm volatile 固定指令序列，避免编译器重排。
#include "bench_ibex.h"

// 1) 背靠背 ALU 相关链: x = ((((a+b)^c)+d)-e)<<1 ，每条依赖上一条
static uint32_t alu_chain(uint32_t a, uint32_t b, uint32_t c, uint32_t d, uint32_t e) {
  uint32_t r;
  asm volatile(
      "add  %0, %1, %2\n"
      "xor  %0, %0, %3\n"
      "add  %0, %0, %4\n"
      "sub  %0, %0, %5\n"
      "slli %0, %0, 1\n"
      : "=&r"(r)
      : "r"(a), "r"(b), "r"(c), "r"(d), "r"(e));
  return r;
}

// 2) load-use: 指针追逐，lw 结果立即作为下一条 lw 的地址
static volatile uint32_t chase_tab[8];
static uint32_t load_use_chain(uint32_t hops) {
  uint32_t p = (uint32_t)&chase_tab[0];
  while (hops--) {
    asm volatile("lw %0, 0(%0)" : "+r"(p));
  }
  return p;
}

// 3) store -> load 紧邻（同地址，考察转发/访存顺序）
static uint32_t st_ld_forward(uint32_t v) {
  static volatile uint32_t slot;
  uint32_t r;
  asm volatile(
      "sw %2, 0(%1)\n"
      "lw %0, 0(%1)\n"
      : "=&r"(r)
      : "r"(&slot), "r"(v)
      : "memory");
  return r;
}

// 4) 分支方向: 循环 n 次，奇数次走 taken，偶数次走 not-taken，统计 taken 数
static uint32_t branch_pattern(uint32_t n) {
  uint32_t taken = 0, i = 0;
  asm volatile(
      "1:\n"
      "andi t0, %1, 1\n"
      "beqz t0, 2f\n"        // 偶数 i: 跳过自增
      "addi %0, %0, 1\n"
      "2:\n"
      "addi %1, %1, 1\n"
      "blt  %1, %2, 1b\n"
      : "+r"(taken), "+r"(i)
      : "r"(n)
      : "t0");
  return taken;
}

int main(void) {
  BENCH_BEGIN("hazard_chain");

  // 构造环形链表: tab[i] 存 &tab[(i+1)%8]
  for (int i = 0; i < 8; i++) {
    chase_tab[i] = (uint32_t)&chase_tab[(i + 1) % 8];
  }

  MEASURE_START();

  CHECK_EQ(0x01, alu_chain(5, 3, 0xFF, 10, 4), (((5u + 3u) ^ 0xFFu) + 10u - 4u) << 1);
  CHECK_EQ(0x02, alu_chain(0, 0, 0, 0, 0), 0);

  // 走 64 步（8 的倍数）回到起点；走 3 步到 tab[3]
  CHECK_EQ(0x11, load_use_chain(64), (uint32_t)&chase_tab[0]);
  CHECK_EQ(0x12, load_use_chain(3), (uint32_t)&chase_tab[3]);

  CHECK_EQ(0x21, st_ld_forward(0xA5A5A5A5u), 0xA5A5A5A5u);
  CHECK_EQ(0x22, st_ld_forward(0x12345678u), 0x12345678u);

  CHECK_EQ(0x31, branch_pattern(100), 50);
  CHECK_EQ(0x32, branch_pattern(1), 0);

  MEASURE_END_AND_REPORT();
  return 0;
}
