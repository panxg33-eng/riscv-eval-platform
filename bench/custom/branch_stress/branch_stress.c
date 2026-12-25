// branch_stress.c -- 分支方向压力专项（自编）
// 目的: 用 4 种分支模式考察前端/分支处理：全跳、全不跳、交替、伪随机。
//       不同核（有/无预测器、预测器强弱）在伪随机模式下周期数差异最大，是区分微架构的探针。
// 设计: 分支条件来自运行时填充的 volatile 位表 -> 编译器无法常量折叠；
//       期望值用 C 侧 popcount 独立算出，与 asm 循环里实际“跳转次数”互相核对。
#include "bench_ibex.h"

#define N 64
static volatile uint32_t pat[N];

// 对表 pat[0..n) 逐项: 若 pat[i] 非 0 则走 taken 分支并计数。返回 taken 次数。
static uint32_t run_pattern(uint32_t n) {
  uint32_t taken = 0, i = 0, v;
  asm volatile(
      "1:\n"
      "slli %2, %1, 2\n"          // v = i*4 (字节偏移)
      "add  %2, %2, %3\n"         // v = &pat[i]
      "lw   %2, 0(%2)\n"          // v = pat[i]   <- 紧跟着 beqz 使用: load-use + 分支
      "beqz %2, 2f\n"             // pat[i]==0: 不计数，直接跳到 2
      "addi %0, %0, 1\n"          // pat[i]!=0: taken++
      "2:\n"
      "addi %1, %1, 1\n"
      "blt  %1, %4, 1b\n"         // 循环回边（几乎总是 taken）
      : "+r"(taken), "+r"(i), "=&r"(v)
      : "r"(pat), "r"(n)
      : "memory");
  return taken;
}

static uint32_t popcnt_table(uint32_t n) {  // C 侧独立计数（参考值）
  uint32_t c = 0;
  for (uint32_t i = 0; i < n; i++) c += (pat[i] != 0);
  return c;
}

static void fill_all(uint32_t val) { for (int i = 0; i < N; i++) pat[i] = val; }
static void fill_alt(void) { for (int i = 0; i < N; i++) pat[i] = (i & 1); }
static void fill_lfsr(void) {  // 16 位 Galois LFSR (x^16+x^14+x^13+x^11+1)，种子固定 -> 可复现
  uint32_t s = 0xACE1u;
  for (int i = 0; i < N; i++) {
    uint32_t lsb = s & 1u;
    s >>= 1;
    if (lsb) s ^= 0xB400u;
    pat[i] = s & 1u;
  }
}

int main(void) {
  BENCH_BEGIN("branch_stress");
  MEASURE_START();

  fill_all(1);   CHECK_EQ(0x01, run_pattern(N), N);          // 全 taken
  fill_all(0);   CHECK_EQ(0x02, run_pattern(N), 0);          // 全 not-taken
  fill_alt();    CHECK_EQ(0x03, run_pattern(N), N / 2);      // 交替
  fill_lfsr();   CHECK_EQ(0x04, run_pattern(N), popcnt_table(N));  // 伪随机
  CHECK_EQ(0x05, popcnt_table(N) != 0 && popcnt_table(N) != N, 1); // 防呆: LFSR 序列既非全 0 也非全 1
  CHECK_EQ(0x06, run_pattern(0 + 1), (pat[0] != 0));         // 边界: 只跑 1 项

  MEASURE_END_AND_REPORT();
  return 0;
}
