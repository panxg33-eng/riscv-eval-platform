// mem_align.c -- 字节/半字访存专项（自编）
// 覆盖指令: lb lbu lh lhu lw sb sh sw
// 考察点: ①符号扩展 vs 零扩展 ②小端字节序 ③子字存储不能破坏相邻字节（字节通道/写掩码）
// 注意: 只测自然对齐访问。非对齐访问在规范里是“实现定义”，不同核行为不同，另作专项。
#include "bench_ibex.h"

static volatile uint32_t buf[4] __attribute__((aligned(16)));

#define LOAD(insn, addr, out) asm volatile(insn " %0, 0(%1)" : "=r"(out) : "r"(addr) : "memory")
#define STORE(insn, addr, val) asm volatile(insn " %0, 0(%1)" : : "r"(val), "r"(addr) : "memory")

int main(void) {
  BENCH_BEGIN("mem_align");
  MEASURE_START();

  volatile uint8_t *b = (volatile uint8_t *)buf;
  uint32_t r;

  // 1) 写入已知字，再用不同宽度读回
  buf[0] = 0x8180FF7Fu;   // 小端: b[0]=0x7F b[1]=0xFF b[2]=0x80 b[3]=0x81
  LOAD("lbu", &b[0], r); CHECK_EQ(0x01, r, 0x7F);
  LOAD("lbu", &b[1], r); CHECK_EQ(0x02, r, 0xFF);          // 零扩展
  LOAD("lb",  &b[1], r); CHECK_EQ(0x03, r, 0xFFFFFFFFu);   // 符号扩展
  LOAD("lb",  &b[3], r); CHECK_EQ(0x04, r, 0xFFFFFF81u);
  LOAD("lhu", &b[0], r); CHECK_EQ(0x05, r, 0xFF7Fu);       // 低半字，零扩展
  LOAD("lh",  &b[2], r); CHECK_EQ(0x06, r, 0xFFFF8180u);   // 高半字，符号扩展
  LOAD("lhu", &b[2], r); CHECK_EQ(0x07, r, 0x8180u);

  // 2) 子字存储只改目标字节，不破坏邻居
  buf[1] = 0xFFFFFFFFu;
  STORE("sb", &b[4], 0x12u);               // 只改 b[4]
  CHECK_EQ(0x11, buf[1], 0xFFFFFF12u);
  STORE("sb", &b[7], 0x34u);               // 只改 b[7]
  CHECK_EQ(0x12, buf[1], 0x34FFFF12u);
  buf[2] = 0u;
  STORE("sh", &b[8], 0xBEEFu);             // 低半字
  CHECK_EQ(0x13, buf[2], 0x0000BEEFu);
  STORE("sh", &b[10], 0xDEADu);            // 高半字
  CHECK_EQ(0x14, buf[2], 0xDEADBEEFu);

  // 3) 字存储后字节读回（验证小端排布）
  STORE("sw", &buf[3], 0x04030201u);
  LOAD("lbu", &b[12], r); CHECK_EQ(0x21, r, 0x01);
  LOAD("lbu", &b[15], r); CHECK_EQ(0x22, r, 0x04);

  MEASURE_END_AND_REPORT();
  return 0;
}
