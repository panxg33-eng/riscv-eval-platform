// m_edge.c -- RV32M 乘除边界专项（自编，覆盖 CoreMark/Embench 基本测不到的边界语义）
// 覆盖指令: mul mulh mulhsu mulhu div divu rem remu
// 覆盖语义: 除零、有符号溢出(INT_MIN / -1)、高位乘法符号组合
// 实现要点: 用 asm volatile + 寄存器操作数，避免编译器常量折叠把边界情形优化掉。
#include "bench_ibex.h"

#define BIN_OP(name, insn)                                              \
  static inline uint32_t name(uint32_t a, uint32_t b) {                 \
    uint32_t r;                                                         \
    asm volatile(insn " %0, %1, %2" : "=r"(r) : "r"(a), "r"(b));        \
    return r;                                                           \
  }
BIN_OP(op_mul, "mul")
BIN_OP(op_mulh, "mulh")
BIN_OP(op_mulhsu, "mulhsu")
BIN_OP(op_mulhu, "mulhu")
BIN_OP(op_div, "div")
BIN_OP(op_divu, "divu")
BIN_OP(op_rem, "rem")
BIN_OP(op_remu, "remu")

int main(void) {
  BENCH_BEGIN("m_edge");
  MEASURE_START();

  const uint32_t INT_MIN_U = 0x80000000u;
  const uint32_t M1 = 0xFFFFFFFFu;

  // --- 除零（RISC-V 规定：不陷入，商全 1，余数为被除数）---
  CHECK_EQ(0x01, op_div(7, 0), 0xFFFFFFFFu);
  CHECK_EQ(0x02, op_divu(7, 0), 0xFFFFFFFFu);
  CHECK_EQ(0x03, op_rem(7, 0), 7);
  CHECK_EQ(0x04, op_remu(7, 0), 7);
  CHECK_EQ(0x05, op_div(INT_MIN_U, 0), 0xFFFFFFFFu);
  CHECK_EQ(0x06, op_rem(INT_MIN_U, 0), INT_MIN_U);

  // --- 有符号溢出：INT_MIN / -1 = INT_MIN，余数 0 ---
  CHECK_EQ(0x11, op_div(INT_MIN_U, M1), INT_MIN_U);
  CHECK_EQ(0x12, op_rem(INT_MIN_U, M1), 0);

  // --- 常规符号组合（余数符号跟随被除数）---
  CHECK_EQ(0x21, op_div((uint32_t)-7, 2), (uint32_t)-3);
  CHECK_EQ(0x22, op_rem((uint32_t)-7, 2), (uint32_t)-1);
  CHECK_EQ(0x23, op_div(7, (uint32_t)-2), (uint32_t)-3);
  CHECK_EQ(0x24, op_rem(7, (uint32_t)-2), 1);
  CHECK_EQ(0x25, op_divu(M1, 2), 0x7FFFFFFFu);
  CHECK_EQ(0x26, op_remu(M1, 16), 15);

  // --- 乘法低位 ---
  CHECK_EQ(0x31, op_mul(M1, M1), 1);                 // (-1)*(-1)
  CHECK_EQ(0x32, op_mul(0x10000, 0x10000), 0);       // 溢出截断
  CHECK_EQ(0x33, op_mul(INT_MIN_U, 2), 0);

  // --- 乘法高位三种符号组合 ---
  CHECK_EQ(0x41, op_mulh(M1, M1), 0);                // (-1)*(-1)=1 -> 高位 0
  CHECK_EQ(0x42, op_mulh(INT_MIN_U, INT_MIN_U), 0x40000000u);
  CHECK_EQ(0x43, op_mulh(INT_MIN_U, 2), M1);         // -2^32 -> 高位 -1
  CHECK_EQ(0x44, op_mulhu(M1, M1), 0xFFFFFFFEu);
  CHECK_EQ(0x45, op_mulhsu(M1, M1), M1);             // (-1)*(2^32-1) -> 高位 -1
  CHECK_EQ(0x46, op_mulhsu(INT_MIN_U, M1), 0x80000000u);
  CHECK_EQ(0x47, op_mulhsu(2, M1), 1);               // 2*(2^32-1) -> 高位 1

  MEASURE_END_AND_REPORT();
  return 0;
}
