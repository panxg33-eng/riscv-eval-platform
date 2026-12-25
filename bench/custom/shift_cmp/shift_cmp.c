// shift_cmp.c -- 移位与比较边界专项（自编）
// 覆盖指令: sll srl sra slli srli srai slt sltu slti sltiu
// 考察点: ①寄存器移位只取低 5 位（移 32 等于移 0，移 33 等于移 1）②sra 保持符号、srl 补 0
//         ③slt(有符号) 与 sltu(无符号) 在 INT_MIN / -1 / 0 上结论相反 ④sltiu 的立即数先符号扩展再按无符号比较
#include "bench_ibex.h"

#define BIN_OP(name, insn)                                       \
  static inline uint32_t name(uint32_t a, uint32_t b) {          \
    uint32_t r;                                                  \
    asm volatile(insn " %0, %1, %2" : "=r"(r) : "r"(a), "r"(b)); \
    return r;                                                    \
  }
BIN_OP(op_sll, "sll")
BIN_OP(op_srl, "srl")
BIN_OP(op_sra, "sra")
BIN_OP(op_slt, "slt")
BIN_OP(op_sltu, "sltu")

#define IMM_OP(name, insn, imm)                              \
  static inline uint32_t name(uint32_t a) {                  \
    uint32_t r;                                              \
    asm volatile(insn " %0, %1, " #imm : "=r"(r) : "r"(a));  \
    return r;                                                \
  }
IMM_OP(op_slli31, "slli", 31)
IMM_OP(op_srli31, "srli", 31)
IMM_OP(op_srai31, "srai", 31)
IMM_OP(op_srai0, "srai", 0)
IMM_OP(op_slti_m1, "slti", -1)      // 立即数 -1
IMM_OP(op_sltiu_m1, "sltiu", -1)    // 立即数符号扩展为 0xFFFFFFFF 后无符号比较
IMM_OP(op_sltiu_1, "sltiu", 1)      // 等价于 seqz

int main(void) {
  BENCH_BEGIN("shift_cmp");
  MEASURE_START();

  const uint32_t MIN = 0x80000000u, M1 = 0xFFFFFFFFu;

  // --- 寄存器移位: 移位量只取低 5 位 ---
  CHECK_EQ(0x01, op_sll(1, 31), MIN);
  CHECK_EQ(0x02, op_sll(1, 32), 1);              // 32 -> 低 5 位 = 0
  CHECK_EQ(0x03, op_sll(1, 33), 2);              // 33 -> 1
  CHECK_EQ(0x04, op_srl(MIN, 31), 1);
  CHECK_EQ(0x05, op_srl(M1, 0xFFFFFFE4u), 0x0FFFFFFFu);  // 低 5 位 = 4
  CHECK_EQ(0x06, op_sra(MIN, 31), M1);           // 符号位扩展
  CHECK_EQ(0x07, op_sra(0x7FFFFFFFu, 31), 0);    // 正数补 0
  CHECK_EQ(0x08, op_sra(MIN, 32), MIN);          // 移 0

  // --- 立即数移位 ---
  CHECK_EQ(0x11, op_slli31(1), MIN);
  CHECK_EQ(0x12, op_srli31(MIN), 1);
  CHECK_EQ(0x13, op_srai31(MIN), M1);
  CHECK_EQ(0x14, op_srai0(MIN), MIN);

  // --- 有符号/无符号比较在边界上结论相反 ---
  CHECK_EQ(0x21, op_slt(MIN, 0), 1);             // INT_MIN < 0
  CHECK_EQ(0x22, op_sltu(MIN, 0), 0);            // 0x80000000 > 0 (无符号)
  CHECK_EQ(0x23, op_slt(M1, 0), 1);              // -1 < 0
  CHECK_EQ(0x24, op_sltu(M1, 0), 0);
  CHECK_EQ(0x25, op_sltu(0, M1), 1);
  CHECK_EQ(0x26, op_slt(5, 5), 0);               // 相等不小于

  // --- 立即数比较 ---
  CHECK_EQ(0x31, op_slti_m1(M1), 0);             // -1 < -1 ? 否
  CHECK_EQ(0x32, op_slti_m1(MIN), 1);
  CHECK_EQ(0x33, op_sltiu_m1(5), 1);             // 5 <u 0xFFFFFFFF
  CHECK_EQ(0x34, op_sltiu_m1(M1), 0);
  CHECK_EQ(0x35, op_sltiu_1(0), 1);              // seqz(0)=1
  CHECK_EQ(0x36, op_sltiu_1(7), 0);

  MEASURE_END_AND_REPORT();
  return 0;
}
