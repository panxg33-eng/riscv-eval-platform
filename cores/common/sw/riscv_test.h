/* cores/common/sw/riscv_test.h -- 平台统一受保护的 riscv-tests 零侵入裸机适配头
 *
 * 与 bench/riscv_tests/env/riscv_test.h 输出协议 100% 一致：
 *   BENCH_BEGIN <name>
 *   TOHOST=<8-hex>
 *   CYCLES=<8-hex>       （统一采用平台外置 MMIO TIMER_MTIME @ 0x00030000）
 *   INSTRET=<8-hex>      （可选：-DBENCH_NO_CSR 时省略，实现零 CSR 依赖）
 *   RESULT: PASS | FAIL <8-hex>
 */
#ifndef _ENV_PLATFORM_COMMON_RISCV_TEST_H
#define _ENV_PLATFORM_COMMON_RISCV_TEST_H

#define SIM_CTRL_OUT_ADDR   0x00020000
#define SIM_CTRL_HALT_ADDR  0x00020008
#define TIMER_MTIME_ADDR    0x00030000

#ifndef TEST_NAME
#define TEST_NAME riscv_test
#endif
#define _PLAT_RT_STR1(x) #x
#define _PLAT_RT_STR(x)  _PLAT_RT_STR1(x)

#define TESTNUM gp

#define RVTEST_RV32U  .macro init; .endm
#define RVTEST_RV64U  RVTEST_RV32U
#define RVTEST_RV32M  RVTEST_RV32U
#define RVTEST_RV64M  RVTEST_RV32U
#define RVTEST_RV32S  RVTEST_RV32U
#define RVTEST_RV64S  RVTEST_RV32U

#define _PLAT_RT_INIT_XREG \
  li x1,  0; li x2,  0; li x3,  0; li x4,  0; \
  li x5,  0; li x6,  0; li x7,  0; li x8,  0; \
  li x9,  0; li x10, 0; li x11, 0; li x12, 0; \
  li x13, 0; li x14, 0; li x15, 0; li x16, 0; \
  li x17, 0; li x18, 0; li x19, 0; li x20, 0; \
  li x21, 0; li x22, 0; li x23, 0; li x24, 0; \
  li x25, 0; li x26, 0; li x27, 0; li x28, 0; \
  li x29, 0; li x30, 0; li x31, 0;

#ifdef BENCH_NO_CSR
#define _PLAT_RT_SAVE_I0
#define _PLAT_RT_READ_I1
#define _PLAT_RT_PRINT_I1
#else
#ifdef BENCH_CSR_MINSTRET
#define _PLAT_RT_RD_INSTRET(reg) csrr reg, minstret
#else
#define _PLAT_RT_RD_INSTRET(reg) rdinstret reg
#endif
#define _PLAT_RT_SAVE_I0 \
  _PLAT_RT_RD_INSTRET(t1); \
  la        t2, _plat_i0;  \
  sw        t1, 0(t2);
#define _PLAT_RT_READ_I1 \
  _PLAT_RT_RD_INSTRET(s1); \
  la        t5, _plat_i0;  \
  lw        t6, 0(t5);     \
  sub       s1, s1, t6;
#define _PLAT_RT_PRINT_I1 \
  la a0, _plat_str_instret; jal ra, _plat_puts;   \
  mv a0, s1;                jal ra, _plat_puthex; \
  la a0, _plat_str_nl;      jal ra, _plat_puts;
#endif

#define RVTEST_CODE_BEGIN                                             \
  .pushsection .vectors, "ax";                                        \
  .option push;                                                       \
  .option norvc;                                                      \
  .org 0x00;                                                          \
  .rept 32;                                                           \
    jal x0, _start;                                                   \
  .endr;                                                              \
  .org 0x80;                                                          \
    jal x0, _start;                                                   \
  .option pop;                                                        \
  .popsection;                                                        \
                                                                      \
  .pushsection .rodata;                                               \
_plat_str_begin:   .asciz "BENCH_BEGIN " _PLAT_RT_STR(TEST_NAME) "\n"; \
_plat_str_tohost:  .asciz "TOHOST=";                                  \
_plat_str_cycles:  .asciz "CYCLES=";                                  \
_plat_str_instret: .asciz "INSTRET=";                                 \
_plat_str_pass:    .asciz "RESULT: PASS\n";                           \
_plat_str_fail:    .asciz "RESULT: FAIL ";                            \
_plat_str_nl:      .asciz "\n";                                       \
  .popsection;                                                        \
                                                                      \
  .pushsection .data;                                                 \
  .align 4;                                                           \
_plat_c0: .word 0;                                                    \
_plat_i0: .word 0;                                                    \
  .popsection;                                                        \
                                                                      \
  .section .text.init, "ax";                                          \
  .align 4;                                                           \
  .globl _start;                                                      \
_start:                                                               \
  _PLAT_RT_INIT_XREG                                                  \
  _PLAT_RT_SAVE_I0                                                    \
  li        t0, TIMER_MTIME_ADDR;                                     \
  lw        t1, 0(t0);                                                \
  la        t2, _plat_c0;                                             \
  sw        t1, 0(t2);                                                \
  li        t0, 0;                                                    \
  li        t1, 0;                                                    \
  li        t2, 0;                                                    \
  j         _plat_test_body;                                          \
                                                                      \
  .align 4;                                                           \
_plat_tohost_exit:                                                    \
  li        t5, TIMER_MTIME_ADDR;                                     \
  lw        s0, 0(t5);                                                \
  la        t5, _plat_c0;                                             \
  lw        t6, 0(t5);                                                \
  sub       s0, s0, t6;                                               \
  _PLAT_RT_READ_I1                                                    \
  mv        s2, TESTNUM;                                              \
  la        t5, tohost;                                               \
  sw        s2, 0(t5);                                                \
  sw        zero, 4(t5);                                              \
  la a0, _plat_str_begin;   jal ra, _plat_puts;                       \
  la a0, _plat_str_tohost;  jal ra, _plat_puts;                       \
  mv a0, s2;                jal ra, _plat_puthex;                     \
  la a0, _plat_str_nl;      jal ra, _plat_puts;                       \
  la a0, _plat_str_cycles;  jal ra, _plat_puts;                       \
  mv a0, s0;                jal ra, _plat_puthex;                     \
  la a0, _plat_str_nl;      jal ra, _plat_puts;                       \
  _PLAT_RT_PRINT_I1                                                   \
  li t0, 1;                                                           \
  bne s2, t0, _plat_print_fail;                                       \
  la a0, _plat_str_pass;    jal ra, _plat_puts;                       \
  j _plat_halt;                                                       \
                                                                      \
_plat_print_fail:                                                     \
  la a0, _plat_str_fail;    jal ra, _plat_puts;                       \
  srli a0, s2, 1;           jal ra, _plat_puthex;                     \
  la a0, _plat_str_nl;      jal ra, _plat_puts;                       \
                                                                      \
_plat_halt:                                                           \
  li t0, SIM_CTRL_HALT_ADDR;                                          \
  li t1, 1;                                                           \
  sw t1, 0(t0);                                                       \
_plat_sleep:                                                          \
  j _plat_sleep;                                                      \
                                                                      \
_plat_puts:                                                           \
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
_plat_puthex:                                                         \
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
_plat_test_body:

#define RVTEST_CODE_END \
  unimp

#define RVTEST_PASS     \
  fence;                \
  li TESTNUM, 1;        \
  j _plat_tohost_exit

#define RVTEST_FAIL         \
  fence;                    \
  bnez TESTNUM, 1f;         \
  li TESTNUM, 0x7FFF;       \
1:                          \
  slli TESTNUM, TESTNUM, 1; \
  ori  TESTNUM, TESTNUM, 1; \
  j _plat_tohost_exit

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

#endif /* _ENV_PLATFORM_COMMON_RISCV_TEST_H */
