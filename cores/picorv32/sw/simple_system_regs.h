// cores/picorv32/sw/simple_system_regs.h
// 与 Ibex simple_system 保持完全一致的平台统一 MMIO 寄存器地址定义
#ifndef SIMPLE_SYSTEM_REGS_H__
#define SIMPLE_SYSTEM_REGS_H__

#define SIM_CTRL_BASE  0x00020000u
#define SIM_CTRL_OUT   0x0u
#define SIM_CTRL_CTRL  0x8u

#define TIMER_BASE     0x00030000u
#define TIMER_MTIME    0x0u
#define TIMER_MTIMEH   0x4u
#define TIMER_MTIMECMP 0x8u
#define TIMER_MTIMECMPH 0xCu

#endif  // SIMPLE_SYSTEM_REGS_H__
