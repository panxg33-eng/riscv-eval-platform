// jump_link.c -- 跳转/链接/立即数构造专项（自编）
// 覆盖指令: jal jalr lui auipc
// 考察点: ①jal/jalr 写回的链接地址 = 指令地址+4 ②jalr 目标地址最低位被清零 ③rd==rs1 时先读后写
//         ④lui/auipc 立即数左移 12 位的语义 ⑤经函数指针的调用与返回 ⑥向后跳 (负偏移)
// 全部用 .option norvc 固定为 4 字节指令，使“+4”的算术成立（压缩指令会是 +2）。
#include "bench_ibex.h"

static uint32_t callee_add3(uint32_t x) { return x + 3; }
static uint32_t (*volatile fp)(uint32_t) = callee_add3;  // volatile: 禁止编译器去虚化成直接调用
// 从内存加载 lui 期望值，避免编译器再用一条 lui 构造常量导致“用 lui 测 lui”的自证缺陷
static volatile const uint32_t g_lui_expect[2] = {0x12345000u, 0xFFFFF000u};

int main(void) {
  BENCH_BEGIN("jump_link");
  MEASURE_START();

  uint32_t link, pc, r;

  // 1) jal: 链接寄存器 = jal 地址 + 4 = 下一条指令地址；auipc 0 取得“自身地址”，二者应相等
  asm volatile(
      ".option push\n.option norvc\n"
      "jal  %0, 1f\n"
      "1: auipc %1, 0\n"
      ".option pop\n"
      : "=r"(link), "=r"(pc));
  CHECK_EQ(0x01, link, pc);

  // 2) jalr: 链接地址 = jalr 地址 + 4；目标用 la 取得标号地址
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 2f\n"
      "jalr %0, 0(t0)\n"
      "2: auipc %1, 0\n"
      ".option pop\n"
      : "=r"(link), "=r"(pc) : : "t0");
  CHECK_EQ(0x02, link, pc);

  // 3) jalr 目标最低位清零：目标地址 +1 仍应跳到 4 字节对齐的标号
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 3f\n"
      "addi t0, t0, 1\n"
      "jalr zero, 0(t0)\n"
      "li   %0, 0xBAD\n"          // 若 LSB 没被清零，会跳到 3f+1(非法)；若不跳则落到这里
      "j    4f\n"
      "3: li %0, 0x600D\n"
      "4:\n"
      ".option pop\n"
      : "=r"(r) : : "t0");
  CHECK_EQ(0x03, r, 0x600D);

  // 4) rd==rs1: jalr t0, 0(t0) 必须先用旧 t0 作目标，再把链接地址 (jalr+4) 写入 t0
  uint32_t expected_link;
  asm volatile(
      ".option push\n.option norvc\n"
      "la   t0, 5f\n"
      "jalr t0, 0(t0)\n"
      "41:  li   %0, 0xBAD\n"      // 紧随 jalr 之后，地址正好等于 jalr+4；若未跳则落入此处
      "li   %1, 0\n"
      "li   %2, 1\n"
      "j    6f\n"
      "5:   li   %0, 0x600D\n"     // 正确到达目标：显式写入 %0（修复原先未赋值导致的未定义寄存器行为）
      "mv   %1, t0\n"              // 导出 jalr 写回的链接地址
      "la   %2, 41b\n"             // 取得期望链接地址 (jalr 指令地址 + 4)
      "6:\n"
      ".option pop\n"
      : "=&r"(r), "=&r"(link), "=&r"(expected_link) : : "t0");
  CHECK_EQ(0x04, r, 0x600D);
  CHECK_EQ(0x05, link, expected_link);

  // 5) lui / auipc 立即数（.option norvc 保证测到 32 位 lui；期望值经内存加载防止同指令自证）
  asm volatile(".option push\n.option norvc\nlui %0, 0x12345\n.option pop\n" : "=r"(r));
  CHECK_EQ(0x11, r, g_lui_expect[0]);
  asm volatile(".option push\n.option norvc\nlui %0, 0xFFFFF\n.option pop\n" : "=r"(r));
  CHECK_EQ(0x12, r, g_lui_expect[1]);              // 高位全 1，低 12 位补 0
  asm volatile(
      ".option push\n.option norvc\n"
      "auipc %0, 0x1\n"                            // pc + 0x1000
      "auipc %1, 0x0\n"                            // pc + 4  (紧随其后)
      ".option pop\n"
      : "=r"(r), "=r"(pc));
  CHECK_EQ(0x13, r, pc - 4 + 0x1000);              // 两条 auipc 相隔 4 字节

  // 6) 函数指针调用与返回 (jalr ra, ... / ret)
  CHECK_EQ(0x21, fp(39), 42);

  // 7) 向后跳 (jal 负偏移): 倒数循环 5 次
  uint32_t cnt = 0;
  asm volatile(
      "li   t0, 5\n"
      "7: addi %0, %0, 1\n"
      "addi t0, t0, -1\n"
      "beqz t0, 8f\n"
      "j    7b\n"                                  // j = jal zero，向后
      "8:\n"
      : "+r"(cnt) : : "t0");
  CHECK_EQ(0x31, cnt, 5);

  MEASURE_END_AND_REPORT();
  return 0;
}
