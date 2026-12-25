/* bench/riscv_tests/env/riscv_test.h -- 面向 Ibex simple_system 的 riscv-tests 适配层
 *
 * 设计目标：
 *   1. 上游 riscv-tests/isa/{rv64ui,rv32um}/*.S 源码一字不改，零侵入复用；
 *   2. 跳过上游 env/p 中 Ibex 未实现的特权 CSR（mnstatus/satp/medeleg/pmp）与 U-mode mret，
 *      全程运行在 M 模式，并按 Ibex 要求将 mtvec 设为 256 字节对齐的向量模式 (_vectors_start | 1)；
 *   3. 保留完整 tohost 协议（PASS: tohost=1；FAIL: tohost=(TESTNUM<<1)|1），同时在 ecall/异常
 *      入口立即冻结 mcycle/minstret 计数器，将结果通过 SIM_CTRL_OUT (0x20000) 按平台统一格式打印：
 *        BENCH_BEGIN <name>
 *        TOHOST=<8-hex>
 *        CYCLES=<8-hex>
 *        INSTRET=<8-hex>
 *        RESULT: PASS | FAIL <8-hex>
 *      最后向 SIM_CTRL_CTRL (0x20008) 写 1 优雅停机，避免 PASS/FAIL 写 tohost 最低位均为 1 导致无法区分。
 */

#ifndef _ENV_IBEX_RISCV_TEST_H
#define _ENV_IBEX_RISCV_TEST_H

/* Ibex/NEORV32 simple_system 统一 MMIO 地址（见 simple_system_regs.h） */
#define SIM_CTRL_OUT_ADDR   0x20000
#define SIM_CTRL_HALT_ADDR  0x20008
#define TIMER_MTIME_ADDR    0x30000

/* 标准 RISC-V 同步异常原因码 */
#define CAUSE_MISALIGNED_LOAD   4
#define CAUSE_MISALIGNED_STORE  6
#define CAUSE_USER_ECALL        8
#define CAUSE_SUPERVISOR_ECALL  9
#define CAUSE_MACHINE_ECALL     11

/* 测试名字符串化（由构建脚本通过 -DTEST_NAME=<name> 传入） */
#ifndef TEST_NAME
#define TEST_NAME riscv_test
#endif
#define _IBEX_STR1(x) #x
#define _IBEX_STR(x)  _IBEX_STR1(x)

/* 测试编号寄存器，与上游 riscv-tests 保持一致 */
#define TESTNUM gp

/*-----------------------------------------------------------------------
 * 架构声明宏：Ibex 为纯 RV32 M-mode 嵌入式核，统一映射为空 init
 *-----------------------------------------------------------------------*/
#define RVTEST_RV32U  .macro init; .endm
#define RVTEST_RV64U  RVTEST_RV32U
#define RVTEST_RV32M  RVTEST_RV32U
#define RVTEST_RV64M  RVTEST_RV32U
#define RVTEST_RV32S  RVTEST_RV32U
#define RVTEST_RV64S  RVTEST_RV32U

/*-----------------------------------------------------------------------
 * 清零通用寄存器 x1..x31
 *-----------------------------------------------------------------------*/
#define _IBEX_INIT_XREG \
  li x1,  0; li x2,  0; li x3,  0; li x4,  0; \
  li x5,  0; li x6,  0; li x7,  0; li x8,  0; \
  li x9,  0; li x10, 0; li x11, 0; li x12, 0; \
  li x13, 0; li x14, 0; li x15, 0; li x16, 0; \
  li x17, 0; li x18, 0; li x19, 0; li x20, 0; \
  li x21, 0; li x22, 0; li x23, 0; li x24, 0; \
  li x25, 0; li x26, 0; li x27, 0; li x28, 0; \
  li x29, 0; li x30, 0; li x31, 0;

/*-----------------------------------------------------------------------
 * 代码区开始宏：向量表 + 启动初始化 + 陷入/tohost/UART 汇报 + 停机
 *-----------------------------------------------------------------------*/
#define RVTEST_CODE_BEGIN                                             \
  /* 1) Ibex 向量表：基址 0x00100000，同步异常进 +0x00，复位进 +0x80 */ \
  .pushsection .vectors, "ax";                                        \
  .option push;                                                       \
  .option norvc;                                                      \
  .org 0x00;                                                          \
  .rept 32;                                                           \
    jal x0, _ibex_trap_vector;                                        \
  .endr;                                                              \
  .org 0x80;                                                          \
    jal x0, _start;                                                   \
  .option pop;                                                        \
  .popsection;                                                        \
                                                                      \
  /* 2) 固定提示字符串放进 .rodata */                                  \
  .pushsection .rodata;                                               \
_ibex_str_begin:   .asciz "BENCH_BEGIN " _IBEX_STR(TEST_NAME) "\n";   \
_ibex_str_mcause:  .asciz "TRAP_MCAUSE=";                             \
_ibex_str_mepc:    .asciz "TRAP_MEPC=";                               \
_ibex_str_tohost:  .asciz "TOHOST=";                                  \
_ibex_str_cycles:  .asciz "CYCLES=";                                  \
_ibex_str_instret: .asciz "INSTRET=";                                 \
_ibex_str_pass:    .asciz "RESULT: PASS\n";                           \
_ibex_str_fail:    .asciz "RESULT: FAIL ";                            \
_ibex_str_nl:      .asciz "\n";                                       \
  .popsection;                                                        \
                                                                      \
  /* 2b) MMIO 计时起点保存在 .data（避免被测试体覆写 GPR） */          \
  .pushsection .data;                                                 \
  .align 4;                                                           \
_ibex_c0: .word 0;                                                    \
  .popsection;                                                        \
                                                                      \
  /* 3) 启动代码与陷入/汇报例程放进 .text.init */                      \
  .section .text.init, "ax";                                          \
  .align 4;                                                           \
  .weak mtvec_handler;                                                \
  .globl _start;                                                      \
_start:                                                               \
  _IBEX_INIT_XREG                                                     \
  la t0, _vectors_start;                                              \
  ori t0, t0, 1;                  /* Ibex 向量模式: base | 1 */        \
  csrw mtvec, t0;                                                     \
  csrwi 0x320, 0;                 /* mcountinhibit = 0: 开 minstret */ \
  csrw minstret, x0;                                                  \
  csrw minstreth, x0;                                                 \
  li t0, TIMER_MTIME_ADDR;                                            \
  lw t1, 0(t0);                                                       \
  la t2, _ibex_c0;                                                    \
  sw t1, 0(t2);                                                       \
  li t0, 0;                                                           \
  li t1, 0;                                                           \
  li t2, 0;                                                           \
  j _ibex_test_body;                                                  \
                                                                      \
  /* 统一陷入入口：ecall 走 tohost 汇报，其他异常先查 mtvec_handler */  \
  .align 4;                                                           \
_ibex_trap_vector:                                                    \
  csrwi 0x320, 5;                 /* 第一时间冻结计数器 */             \
  csrr t5, mcause;                                                    \
  li t6, CAUSE_MACHINE_ECALL;                                         \
  beq t5, t6, _ibex_tohost_exit;                                      \
  li t6, CAUSE_USER_ECALL;                                            \
  beq t5, t6, _ibex_tohost_exit;                                      \
  li t6, CAUSE_SUPERVISOR_ECALL;                                      \
  beq t5, t6, _ibex_tohost_exit;                                      \
  la t6, mtvec_handler;                                               \
  beqz t6, _ibex_unexpected_trap;                                     \
  csrwi 0x320, 0;                 /* 交由自定义 handler 时恢复计数 */  \
  jr t6;                                                              \
                                                                      \
  /* 意外异常（非法指令/总线错等）：强制构造非 1 的奇数 tohost 并报 FAIL */\
_ibex_unexpected_trap:                                                \
  li t5, TIMER_MTIME_ADDR;                                            \
  lw s0, 0(t5);                                                       \
  la t5, _ibex_c0;                                                    \
  lw t6, 0(t5);                                                       \
  sub s0, s0, t6;                                                     \
  csrr s1, minstret;                                                  \
  csrr s3, mepc;                                                      \
  csrr s4, mcause;                                                    \
  slli s2, TESTNUM, 1;                                                \
  ori  s2, s2, 1;                                                     \
  li   t0, 1;                                                         \
  bne  s2, t0, 1f;                                                    \
  li   s2, 0x00000A73;            /* (1337 << 1) | 1 */               \
1:                                                                    \
  la t5, tohost;                                                      \
  sw s2, 0(t5);                                                       \
  sw zero, 4(t5);                                                     \
  la a0, _ibex_str_begin;   jal ra, _ibex_puts;                       \
  la a0, _ibex_str_mcause;  jal ra, _ibex_puts;                       \
  mv a0, s4;                jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
  la a0, _ibex_str_mepc;    jal ra, _ibex_puts;                       \
  mv a0, s3;                jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
  j _ibex_print_common;                                               \
                                                                      \
  /* 正常 ecall 退出（来自 RVTEST_PASS 或 RVTEST_FAIL） */            \
_ibex_tohost_exit:                                                    \
  li t5, TIMER_MTIME_ADDR;                                            \
  lw s0, 0(t5);                                                       \
  la t5, _ibex_c0;                                                    \
  lw t6, 0(t5);                                                       \
  sub s0, s0, t6;                                                     \
  csrr s1, minstret;                                                  \
  mv   s2, TESTNUM;                                                   \
  la t5, tohost;                                                      \
  sw s2, 0(t5);                                                       \
  sw zero, 4(t5);                                                     \
  la a0, _ibex_str_begin;   jal ra, _ibex_puts;                       \
                                                                      \
_ibex_print_common:                                                   \
  la a0, _ibex_str_tohost;  jal ra, _ibex_puts;                       \
  mv a0, s2;                jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
  la a0, _ibex_str_cycles;  jal ra, _ibex_puts;                       \
  mv a0, s0;                jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
  la a0, _ibex_str_instret; jal ra, _ibex_puts;                       \
  mv a0, s1;                jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
  li t0, 1;                                                           \
  bne s2, t0, _ibex_print_fail;                                       \
  la a0, _ibex_str_pass;    jal ra, _ibex_puts;                       \
  j _ibex_halt;                                                       \
                                                                      \
_ibex_print_fail:                                                     \
  la a0, _ibex_str_fail;    jal ra, _ibex_puts;                       \
  srli a0, s2, 1;           jal ra, _ibex_puthex;                     \
  la a0, _ibex_str_nl;      jal ra, _ibex_puts;                       \
                                                                      \
_ibex_halt:                                                           \
  li t0, SIM_CTRL_HALT_ADDR;                                          \
  li t1, 1;                                                           \
  sw t1, 0(t0);                                                       \
_ibex_sleep:                                                          \
  wfi;                                                                \
  j _ibex_sleep;                                                      \
                                                                      \
  /* 无栈串口辅助函数：只动 t0..t3, a0，不破坏 s0..s4 */               \
_ibex_puts:                                                           \
  li t0, SIM_CTRL_OUT_ADDR;                                           \
1:                                                                    \
  lbu t1, 0(a0);                                                      \
  beqz t1, 2f;                                                        \
  sw t1, 0(t0);                                                       \
  addi a0, a0, 1;                                                     \
  j 1b;                                                               \
2:                                                                    \
  ret;                                                                \
                                                                      \
_ibex_puthex:                                                         \
  li t0, SIM_CTRL_OUT_ADDR;                                           \
  li t1, 8;                                                           \
1:                                                                    \
  srli t2, a0, 28;                                                    \
  li t3, 10;                                                          \
  bltu t2, t3, 2f;                                                    \
  addi t2, t2, ('A' - 10);                                            \
  j 3f;                                                               \
2:                                                                    \
  addi t2, t2, '0';                                                   \
3:                                                                    \
  sw t2, 0(t0);                                                       \
  slli a0, a0, 4;                                                     \
  addi t1, t1, -1;                                                    \
  bnez t1, 1b;                                                        \
  ret;                                                                \
                                                                      \
  .align 4;                                                           \
_ibex_test_body:

/*-----------------------------------------------------------------------
 * 代码区结束与 PASS/FAIL 宏（完全兼容上游 tohost 编码协议）
 *-----------------------------------------------------------------------*/
#define RVTEST_CODE_END \
  unimp

#define RVTEST_PASS     \
  fence;                \
  li TESTNUM, 1;        \
  li a7, 93;            \
  li a0, 0;             \
  ecall

#define RVTEST_FAIL         \
  fence;                    \
  bnez TESTNUM, 1f;         \
  li TESTNUM, 0x7FFF;       \
1:                          \
  slli TESTNUM, TESTNUM, 1; \
  ori  TESTNUM, TESTNUM, 1; \
  li a7, 93;                \
  addi a0, TESTNUM, 0;      \
  ecall

/*-----------------------------------------------------------------------
 * 数据段与 .tohost 符号定义
 *-----------------------------------------------------------------------*/
#define EXTRA_DATA

#define RVTEST_DATA_BEGIN                                               \
  EXTRA_DATA                                                            \
  .pushsection .tohost,"aw",@progbits;                                  \
  .align 6; .global tohost;   tohost:   .dword 0; .size tohost, 8;      \
  .align 6; .global fromhost; fromhost: .dword 0; .size fromhost, 8;    \
  .popsection;                                                          \
  .align 4; .global begin_signature; begin_signature:

#define RVTEST_DATA_END \
  .align 4; .global end_signature; end_signature:

#endif /* _ENV_IBEX_RISCV_TEST_H */
