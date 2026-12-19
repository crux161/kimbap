/* Phase 1 L2 guest: crosvm enters this ELF in 64-bit mode. Print one marker
 * on COM1, then request a reset through the i8042 so crosvm exits with its
 * reset status (32). Everything lives in .text for a single PT_LOAD segment. */
    .text
    .globl _start
_start:
    lea message(%rip), %rsi
    mov $0x3f8, %dx
1:  lodsb
    test %al, %al
    jz 2f
    out %al, %dx
    jmp 1b
2:  mov $0xfe, %al
    out %al, $0x64
3:  cli
    hlt
    jmp 3b
message:
    .asciz "KIMBAP_L2_READY\r\n"
