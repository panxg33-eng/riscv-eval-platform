// platform/probes/isa_probe/isa_probe.c
// RISC-V 硬件 ISA 自动探针固件（零外部依赖，支持全核通用探测）：
//   模式 1（默认 PROBE_TARGET_ALL_TRAP）：安装 M-mode 异常恢复句柄，单次仿真通过执行原始
//     .word/.half 机器码探测 I / M / C / Zicsr / Zifencei / Zicntr / A / B / F 与 M-mode 特权，
//     并读取 misa CSR 交叉比对。
//   模式 2（独立微探针 PROBE_TARGET_<EXT>）：针对无标准 M-mode 异常句柄的处理器核（如 PicoRV32），
//     每次只探测单个扩展，不支持时由硬件 trap/非法指令停机，由 platform/isa_probe.py 汇总判定。
//
// 强制以纯基础架构 -march=rv32i_zicsr 编译，确保除显式原始编码外不引入任何高阶扩展指令。

#include <stdint.h>
#include "simple_system_common.h"

#if !defined(PROBE_TARGET_I) && !defined(PROBE_TARGET_M) && !defined(PROBE_TARGET_C) &&         \
    !defined(PROBE_TARGET_ZICSR) && !defined(PROBE_TARGET_ZIFENCEI) &&                         \
    !defined(PROBE_TARGET_ZICNTR) && !defined(PROBE_TARGET_A) && !defined(PROBE_TARGET_B) &&   \
    !defined(PROBE_TARGET_F) && !defined(PROBE_TARGET_PRIV_M)
#define PROBE_TARGET_ALL_TRAP 1
#endif

static void print_probe_ext(const char *ext, int supported, const char *detail) {
  puts("PROBE_EXT ");
  puts(ext);
  puts(supported ? "=1" : "=0");
  if (detail && detail[0]) {
    puts(" detail=");
    puts(detail);
  }
  puts("\n");
}

static void print_probe_priv(const char *mode, int supported, const char *detail) {
  puts("PROBE_PRIV ");
  puts(mode);
  puts(supported ? "=1" : "=0");
  if (detail && detail[0]) {
    puts(" detail=");
    puts(detail);
  }
  puts("\n");
}

#ifdef PROBE_TARGET_ALL_TRAP

// 异常恢复状态：采用显式 g_resume_pc 跳转，完全兼容 16-bit 压缩指令与 32-bit 非压缩指令陷阱
static volatile uint32_t g_trap_cnt = 0;
static volatile uint32_t g_trap_cause = 0;
static volatile uint32_t g_resume_pc = 0;

__attribute__((naked, aligned(256))) static void isa_probe_trap_handler(void) {
  asm volatile(
      ".option push\n"
      ".option norvc\n"
      "addi sp, sp, -16\n"
      "sw   t0, 0(sp)\n"
      "sw   t1, 4(sp)\n"
      "csrr t0, mcause\n"
      "la   t1, g_trap_cause\n"
      "sw   t0, 0(t1)\n"
      "la   t1, g_trap_cnt\n"
      "lw   t0, 0(t1)\n"
      "addi t0, t0, 1\n"
      "sw   t0, 0(t1)\n"
      "la   t1, g_resume_pc\n"
      "lw   t0, 0(t1)\n"
      "csrw mepc, t0\n"
      "lw   t0, 0(sp)\n"
      "lw   t1, 4(sp)\n"
      "addi sp, sp, 16\n"
      "mret\n"
      ".option pop\n");
}

static int probe_base_i(void) {
  uint32_t before = g_trap_cnt;
  register uint32_t res asm("a0") = 0;
  // 校验标准算术与高位寄存器 x28..x30（可区分 RV32I 与仅 16 寄存器的 RV32E）
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      "li   x28, 0x135\n"
      "li   x29, 0x246\n"
      "add  x30, x28, x29\n"
      "mv   a0, x30\n"
      "1:\n"
      ".option pop\n"
      : "=r"(res)
      :
      : "t0", "t1", "x28", "x29", "x30", "memory");
  return (g_trap_cnt == before) && (res == (0x135u + 0x246u));
}

static int probe_ext_m(void) {
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 7;
  register uint32_t a2 asm("a2") = 6;
  // mul a0, a1, a2 => 0x02c58533 (7 * 6 = 42)
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x02c58533\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1), "r"(a2)
      : "t0", "t1", "memory");
  if (g_trap_cnt != before || a0 != 42u) return 0;

  before = g_trap_cnt;
  a0 = 0;
  a1 = 42;
  a2 = 6;
  // div a0, a1, a2 => 0x02c5c533 (42 / 6 = 7)
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x02c5c533\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1), "r"(a2)
      : "t0", "t1", "memory");
  if (g_trap_cnt != before || a0 != 7u) return 0;

  before = g_trap_cnt;
  a0 = 0;
  a1 = 43;
  a2 = 6;
  // rem a0, a1, a2 => 0x02c5e533 (43 % 6 = 1)
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x02c5e533\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1), "r"(a2)
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (a0 == 1u);
}

static int probe_ext_c(void) {
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0;
  // c.li a0, 15 (0x453d) + c.addi a0, 7 (0x051d) => a0 = 22
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".balign 4\n"
      ".half 0x453d\n"
      ".half 0x051d\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      :
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (a0 == 22u);
}

static int probe_ext_zicsr(uint32_t *misa_out, int *misa_ok) {
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 0xA5A55A5Au;
  uint32_t saved = 0;
  // 读取并写入 mscratch (0x340) 验证完整 CSR 读写语义
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      "csrrw %0, 0x340, %2\n"
      "csrr  %1, 0x340\n"
      "csrw  0x340, %0\n"
      "1:\n"
      ".option pop\n"
      : "=&r"(saved), "=&r"(a0)
      : "r"(a1)
      : "t0", "t1", "memory");
  int ok = (g_trap_cnt == before) && (a0 == 0xA5A55A5Au);

  // 额外探测 misa (0x301)
  before = g_trap_cnt;
  uint32_t misa = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x30102573\n"  // csrr a0, misa
      "mv   %0, a0\n"
      "1:\n"
      ".option pop\n"
      : "=r"(misa)
      :
      : "a0", "t0", "t1", "memory");
  *misa_ok = (g_trap_cnt == before);
  *misa_out = misa;
  return ok;
}

static int probe_ext_zifencei(void) {
  uint32_t before = g_trap_cnt;
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x0000100f\n"  // fence.i
      "1:\n"
      ".option pop\n"
      :
      :
      : "t0", "t1", "memory");
  return g_trap_cnt == before;
}

static int probe_ext_zicntr(void) {
  pcount_enable(1);
  uint32_t before = g_trap_cnt;
  uint32_t c1 = 0, c2 = 0, i1 = 0, i2 = 0;
  // 优先探测标准用户态只读影子计数器 cycle(0xC00) / instret(0xC02)，若陷入则回退 mcycle(0xB00) / minstret(0xB02)
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      "csrr %0, 0xC00\n"
      "csrr %2, 0xC02\n"
      "nop; nop; nop; nop; nop; nop; nop; nop\n"
      "csrr %1, 0xC00\n"
      "csrr %3, 0xC02\n"
      "1:\n"
      ".option pop\n"
      : "=&r"(c1), "=&r"(c2), "=&r"(i1), "=&r"(i2)
      :
      : "t0", "t1", "memory");
  if (g_trap_cnt == before && c2 != c1 && i2 != i1) {
    return 1;
  }

  before = g_trap_cnt;
  c1 = c2 = i1 = i2 = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      "csrr %0, 0xB00\n"
      "csrr %2, 0xB02\n"
      "nop; nop; nop; nop; nop; nop; nop; nop\n"
      "csrr %1, 0xB00\n"
      "csrr %3, 0xB02\n"
      "1:\n"
      ".option pop\n"
      : "=&r"(c1), "=&r"(c2), "=&r"(i1), "=&r"(i2)
      :
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (c2 != c1) && (i2 != i1);
}

static volatile uint32_t g_amo_slot __attribute__((aligned(4))) = 10;

static int probe_ext_a(void) {
  g_amo_slot = 10;
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = (uint32_t)&g_amo_slot;
  register uint32_t a2 asm("a2") = 5;
  // amoadd.w a0, a2, (a1) => 0x00c5a52f
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x00c5a52f\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1), "r"(a2)
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (a0 == 10u) && (g_amo_slot == 15u);
}

static int probe_ext_b(void) {
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 5;
  register uint32_t a2 asm("a2") = 3;
  // sh1add a0, a1, a2 (Zba) => 0x20c5a533, expect (5<<1)+3 = 13
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x20c5a533\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1), "r"(a2)
      : "t0", "t1", "memory");
  if (g_trap_cnt != before || a0 != 13u) return 0;

  before = g_trap_cnt;
  a0 = 0;
  a1 = 0x00100000u;
  // clz a0, a1 (Zbb) => 0x60059513, expect 11
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x60059513\n"
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      : "r"(a1)
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (a0 == 11u);
}

static int probe_ext_f(void) {
  uint32_t before = g_trap_cnt;
  register uint32_t a0 asm("a0") = 0x3F800000u;  // 1.0f
  // 尝试置位 mstatus.FS (bit 13)，再执行 fmv.w.x f0, a0 + fmv.x.w a0, f0
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      "li   t0, 0x2000\n"
      "csrs mstatus, t0\n"
      ".word 0xf0050053\n"  // fmv.w.x f0, a0
      "li   a0, 0\n"
      ".word 0xe0000553\n"  // fmv.x.w a0, f0
      "1:\n"
      ".option pop\n"
      : "+r"(a0)
      :
      : "t0", "t1", "memory");
  return (g_trap_cnt == before) && (a0 == 0x3F800000u);
}

static int probe_priv_m(void) {
  uint32_t before = g_trap_cnt;
  g_trap_cause = 0;
  // 主动触发 ecall，校验精确陷入 mcause == 11 (Environment call from M-mode)
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 1f\n"
      "la   t1, g_resume_pc\n"
      "sw   t0, 0(t1)\n"
      ".word 0x00000073\n"  // ecall
      "1:\n"
      ".option pop\n"
      :
      :
      : "t0", "t1", "memory");
  return (g_trap_cnt == before + 1u) && (g_trap_cause == 11u);
}

int main(void) {
  puts("ISA_PROBE_BEGIN\n");
  puts("ISA_PROBE_MODE=TRAP_SAFE\n");

  // 安装 256B 对齐异常向量（无论核支持 direct=0 还是 vectored=1，同步异常都跳 base+0）
  asm volatile("csrw mtvec, %0" : : "r"((uint32_t)&isa_probe_trap_handler));

  int has_i = probe_base_i();
  int has_m = probe_ext_m();
  int has_c = probe_ext_c();
  uint32_t misa_raw = 0;
  int misa_ok = 0;
  int has_zicsr = probe_ext_zicsr(&misa_raw, &misa_ok);
  int has_zifencei = probe_ext_zifencei();
  int has_zicntr = probe_ext_zicntr();
  int has_a = probe_ext_a();
  int has_b = probe_ext_b();
  int has_f = probe_ext_f();
  int has_priv_m = probe_priv_m();

  if (misa_ok) {
    puts("MISA_RAW=0x");
    puthex(misa_raw);
    puts("\n");
  } else {
    puts("MISA_RAW=UNREADABLE\n");
  }

  print_probe_ext("I", has_i, has_i ? "x16..x31+alu" : "trapped");
  print_probe_ext("M", has_m, has_m ? "mul+div+rem" : "illegal_insn");
  print_probe_ext("C", has_c, has_c ? "c.li+c.addi" : "illegal_insn");
  print_probe_ext("Zicsr", has_zicsr, has_zicsr ? "mscratch_rw" : "illegal_insn");
  print_probe_ext("Zifencei", has_zifencei, has_zifencei ? "fence.i" : "illegal_insn");
  print_probe_ext("Zicntr", has_zicntr, has_zicntr ? "cycle+instret" : "unsupported");
  print_probe_ext("A", has_a, has_a ? "amoadd.w" : "illegal_insn");
  print_probe_ext("B", has_b, has_b ? "sh1add+clz" : "illegal_insn");
  print_probe_ext("F", has_f, has_f ? "fmv.w.x" : "illegal_insn");
  print_probe_priv("M", has_priv_m, has_priv_m ? "ecall_mcause_11" : "no_trap_vector");

  puts("RESULT: PASS\n");
  sim_halt();
  return 0;
}

#else
// ============================================================================
// 隔离单扩展微探针模式：适用于无标准 M-mode 异常句柄的处理器核（如 PicoRV32）
// 若被测指令非法，处理器会直接触发硬件 trap 退出仿真，不输出 =1。
// ============================================================================
#ifdef PROBE_TARGET_A
static volatile uint32_t g_amo_slot __attribute__((aligned(4))) = 10;
#endif

int main(void) {
  puts("ISA_PROBE_BEGIN\n");
  puts("ISA_PROBE_MODE=ISOLATED\n");

#if defined(PROBE_TARGET_I)
  register uint32_t res asm("a0") = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "li   x28, 0x135\n"
      "li   x29, 0x246\n"
      "add  x30, x28, x29\n"
      "mv   a0, x30\n"
      ".option pop\n"
      : "=r"(res)
      :
      : "x28", "x29", "x30");
  print_probe_ext("I", res == (0x135u + 0x246u), "x16..x31+alu");

#elif defined(PROBE_TARGET_M)
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 7;
  register uint32_t a2 asm("a2") = 6;
  asm volatile(".option push\n.option norvc\n.word 0x02c58533\n.option pop\n"
               : "+r"(a0) : "r"(a1), "r"(a2));
  int ok1 = (a0 == 42u);
  a0 = 0; a1 = 42; a2 = 6;
  asm volatile(".option push\n.option norvc\n.word 0x02c5c533\n.option pop\n"
               : "+r"(a0) : "r"(a1), "r"(a2));
  int ok2 = (a0 == 7u);
  a0 = 0; a1 = 43; a2 = 6;
  asm volatile(".option push\n.option norvc\n.word 0x02c5e533\n.option pop\n"
               : "+r"(a0) : "r"(a1), "r"(a2));
  int ok3 = (a0 == 1u);
  print_probe_ext("M", ok1 && ok2 && ok3, "mul+div+rem");

#elif defined(PROBE_TARGET_C)
  register uint32_t a0 asm("a0") = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      ".balign 4\n"
      ".half 0x453d\n"
      ".half 0x051d\n"
      ".option pop\n"
      : "+r"(a0));
  print_probe_ext("C", a0 == 22u, "c.li+c.addi");

#elif defined(PROBE_TARGET_ZICSR)
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 0xA5A55A5Au;
  uint32_t saved = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "csrrw %0, 0x340, %2\n"
      "csrr  %1, 0x340\n"
      "csrw  0x340, %0\n"
      ".option pop\n"
      : "=&r"(saved), "=&r"(a0) : "r"(a1));
  print_probe_ext("Zicsr", a0 == 0xA5A55A5Au, "mscratch_rw");

#elif defined(PROBE_TARGET_ZIFENCEI)
  asm volatile(".option push\n.option norvc\n.word 0x0000100f\n.option pop\n" ::: "memory");
  print_probe_ext("Zifencei", 1, "fence.i");

#elif defined(PROBE_TARGET_ZICNTR)
  pcount_enable(1);
  uint32_t c1 = 0, c2 = 0, i1 = 0, i2 = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "csrr %0, 0xC00\n"
      "csrr %2, 0xC02\n"
      "nop; nop; nop; nop; nop; nop; nop; nop\n"
      "csrr %1, 0xC00\n"
      "csrr %3, 0xC02\n"
      ".option pop\n"
      : "=&r"(c1), "=&r"(c2), "=&r"(i1), "=&r"(i2) :: "memory");
  print_probe_ext("Zicntr", (c2 != c1) && (i2 != i1), "cycle+instret");

#elif defined(PROBE_TARGET_A)
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = (uint32_t)&g_amo_slot;
  register uint32_t a2 asm("a2") = 5;
  asm volatile(".option push\n.option norvc\n.word 0x00c5a52f\n.option pop\n"
               : "+r"(a0) : "r"(a1), "r"(a2) : "memory");
  print_probe_ext("A", (a0 == 10u) && (g_amo_slot == 15u), "amoadd.w");

#elif defined(PROBE_TARGET_B)
  register uint32_t a0 asm("a0") = 0;
  register uint32_t a1 asm("a1") = 5;
  register uint32_t a2 asm("a2") = 3;
  asm volatile(".option push\n.option norvc\n.word 0x20c5a533\n.option pop\n"
               : "+r"(a0) : "r"(a1), "r"(a2));
  int ok1 = (a0 == 13u);
  a0 = 0; a1 = 0x00100000u;
  asm volatile(".option push\n.option norvc\n.word 0x60059513\n.option pop\n"
               : "+r"(a0) : "r"(a1));
  print_probe_ext("B", ok1 && (a0 == 11u), "sh1add+clz");

#elif defined(PROBE_TARGET_F)
  register uint32_t a0 asm("a0") = 0x3F800000u;
  asm volatile(
      ".option push\n.option norvc\n"
      ".word 0xf0050053\n"
      "li   a0, 0\n"
      ".word 0xe0000553\n"
      ".option pop\n"
      : "+r"(a0));
  print_probe_ext("F", a0 == 0x3F800000u, "fmv.w.x");

#elif defined(PROBE_TARGET_PRIV_M)
  // 写入 mtvec 读取校验（无 M-mode 核会触发非法指令 trap）
  uint32_t old = 0, readback = 0;
  asm volatile(
      ".option push\n.option norvc\n"
      "csrr %0, mtvec\n"
      "csrw mtvec, %0\n"
      "csrr %1, mtvec\n"
      ".option pop\n"
      : "=&r"(old), "=&r"(readback));
  print_probe_priv("M", readback == old, "mtvec_rw");
#endif

  puts("RESULT: PASS\n");
  sim_halt();
  return 0;
}
#endif
