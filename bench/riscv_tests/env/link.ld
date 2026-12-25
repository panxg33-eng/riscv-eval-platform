/* bench/riscv_tests/env/link.ld -- Ibex simple_system 专用的 riscv-tests 链接脚本
 *
 * 与上游 riscv-tests/env/p/link.ld 的核心区别：
 *   1. 上游默认起始地址 0x80000000（Spike/QEMU DRAM），而 Ibex simple_system
 *      的 1 MB SRAM 位于 0x00100000，硬件复位 PC = boot_addr_i + 0x80 = 0x00100080；
 *   2. Ibex 的 mtvec 仅支持向量模式且要求基址 256 字节对齐，因此将 .vectors
 *      固定放在 0x00100000，偏移 0x00 放异常入口、偏移 0x80 放复位入口。
 */

OUTPUT_ARCH("riscv")
ENTRY(_entry_point)

MEMORY
{
  ram (rwx) : ORIGIN = 0x00100000, LENGTH = 0x100000
}

_entry_point = _vectors_start + 0x80;

SECTIONS
{
  .vectors :
  {
    . = ALIGN(256);
    _vectors_start = .;
    KEEP(*(.vectors))
    _vectors_end = .;
  } > ram

  .text.init :
  {
    . = ALIGN(4);
    KEEP(*(.text.init))
  } > ram

  .text :
  {
    . = ALIGN(4);
    *(.text)
    *(.text.*)
  } > ram

  .rodata :
  {
    . = ALIGN(4);
    *(.srodata)
    *(.srodata.*)
    *(.rodata)
    *(.rodata.*)
  } > ram

  .tohost :
  {
    . = ALIGN(64);
    *(.tohost)
  } > ram

  .data :
  {
    . = ALIGN(4);
    *(.sdata)
    *(.sdata.*)
    *(.data)
    *(.data.*)
  } > ram

  .bss :
  {
    . = ALIGN(4);
    *(.sbss)
    *(.sbss.*)
    *(.bss)
    *(.bss.*)
    *(COMMON)
  } > ram

  _end = .;
}
