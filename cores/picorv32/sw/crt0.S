// cores/picorv32/sw/crt0.S
// PicoRV32 裸机启动代码：入口固定在 0x0010_0080（与 Ibex 对齐），无特权 CSR/wfi 指令
#include "simple_system_regs.h"

.section .text

reset_handler:
  mv  x1, x0
  mv  x2, x0
  mv  x3, x0
  mv  x4, x0
  mv  x5, x0
  mv  x6, x0
  mv  x7, x0
  mv  x8, x0
  mv  x9, x0
  mv x10, x0
  mv x11, x0
  mv x12, x0
  mv x13, x0
  mv x14, x0
  mv x15, x0
  mv x16, x0
  mv x17, x0
  mv x18, x0
  mv x19, x0
  mv x20, x0
  mv x21, x0
  mv x22, x0
  mv x23, x0
  mv x24, x0
  mv x25, x0
  mv x26, x0
  mv x27, x0
  mv x28, x0
  mv x29, x0
  mv x30, x0
  mv x31, x0

  /* 初始化栈指针 */
  la   x2, _stack_start

.globl _start
_start:
  /* 清零 .bss 段（使用严格无符号比较 bltu，避免多写 1 字） */
  la   x26, _bss_start
  la   x27, _bss_end
  bgeu x26, x27, zero_loop_end
zero_loop:
  sw   x0, 0(x26)
  addi x26, x26, 4
  bltu x26, x27, zero_loop
zero_loop_end:

  /* 调用 main(0, 0) */
  li   x10, 0
  li   x11, 0
  jal  x1, main

  /* 优雅停机（向 SIM_CTRL_CTRL 写 1） */
  li   x5, SIM_CTRL_BASE + SIM_CTRL_CTRL
  li   x6, 1
  sw   x6, 0(x5)

halt_loop:
  j    halt_loop

/* 向量占位段：确保二进制从 0x0010_0000 起连续，复位入口位于 +0x80 */
.section .vectors, "ax"
.option push
.option norvc
.org 0x00
  .rept 32
  jal x0, reset_handler
  .endr
.org 0x80
  jal x0, reset_handler
.option pop
