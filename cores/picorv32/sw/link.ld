/* cores/picorv32/sw/link.ld -- 统一 1 MB SRAM 分区布局（与 Ibex simple_system 二进制布局完全对齐）
 *
 * 平台统一 1 MB SRAM（0x0010_0000 ~ 0x001F_FFFF，共 0x10_0000 B）逻辑分区：
 *   - 0x0010_0000 ~ 0x0012_FFFF (192 kB): 程序区 ram（.vectors/.text/.rodata/.data/.bss，严格对齐 Ibex）
 *   - 0x0013_0000 ~ 0x0013_7FFF ( 32 kB): 栈区 stack（_stack_start = 0x0013_8000，跨核同地址零偏差）
 *   - 0x0014_0000 ~ 0x0017_FFFF (256 kB): 外部测试输入加载预留区（--load-data，如 mem_io_checksum/sig_stream）
 *   - 0x0018_0000 ~ 0x001F_FFFF (512 kB): 内存结果区与签名导出预留区（--dump-mem）
 */
OUTPUT_ARCH(riscv)

MEMORY
{
    ram   (rwx) : ORIGIN = 0x00100000, LENGTH = 0x30000 /* 192 kB（位于 1 MB 统一 SRAM 头部） */
    stack (rw)  : ORIGIN = 0x00130000, LENGTH = 0x8000  /* 32 kB（栈顶 0x0013_8000） */
}

_min_stack   = 0x2000;
_stack_len   = LENGTH(stack);
_stack_start = ORIGIN(stack) + LENGTH(stack);

_entry_point = _vectors_start + 0x80;
ENTRY(_entry_point)

tohost   = 0x20008;
fromhost = _stack_start + 0x10;

SECTIONS
{
    .vectors :
    {
        . = ALIGN(4);
        _vectors_start = .;
        KEEP(*(.vectors))
        _vectors_end = .;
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
        _bss_start = .;
        *(.sbss)
        *(.sbss.*)
        *(.bss)
        *(.bss.*)
        *(COMMON)
        . = ALIGN(4);
        _bss_end = .;
    } > ram

    .stack (NOLOAD) :
    {
        . = ALIGN(4);
        . = . + _min_stack;
        . = ALIGN(4);
        stack = .;
        _stack = .;
    } > stack
}
