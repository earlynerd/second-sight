.section .text.sd_mctf_clocks, "ax", %progbits
.balign 8
.global sd_mctf_register
.global sd_mctf_clock_names
.global tail_visub_register
.global tail_power_on
.global tail_power_off
.global call_find_mctf_node
.global call_clk_get_by_name
.global call_clk_bulk_prepare
.global call_clk_bulk_enable
.global call_clk_bulk_disable
.global call_clk_bulk_unprepare
.global call_clk_bulk_put

.equ mctf_clock_count, 5
.equ bulk_data, 0x50

// Install the clock-aware callbacks for the hardware MCTF subdomain only.
sd_mctf_register:
    ldr w9, [x0, #0x6d0]
    cmp w9, #0xb
    b.ne .Lregister
    ldr w9, [x0, #0x6e8]
    cmp w9, #0x80, lsl #12
    b.ne .Lregister
    adr x9, .Lpower_on
    str x9, [x0, #0x5f0]
    adr x9, .Lpower_off
    str x9, [x0, #0x5e8]
.Lregister:
tail_visub_register:
    .inst 0

.Lpower_on:
    adr x1, .Lstock_power_on
    b .Lwith_clocks
.Lpower_off:
    adr x1, .Lstock_power_off
    b .Lwith_clocks
.Lstock_power_on:
tail_power_on:
    .inst 0
.Lstock_power_off:
tail_power_off:
    .inst 0

// The provider enters with the genpd mutex held. Take clock references
// before the stock callback changes power, reset, or the bus idle request.
.Lwith_clocks:
    stp x29, x30, [sp, #-0xa0]!
    mov x29, sp
    stp x19, x20, [sp, #0x10]
    stp x21, x22, [sp, #0x20]
    stp x23, x24, [sp, #0x30]
    str x25, [sp, #0x40]
    mov x19, x0
    mov x20, x1

    mov x0, xzr
    mov x1, xzr
    adr x2, .Lmctf_compatible
call_find_mctf_node:
    .inst 0
    cbz x0, .Lmissing_node
    mov x21, x0
    adr x22, .Lclock_names
    mov w23, wzr
    add x24, sp, #bulk_data

    // Supported retail builds use a static OF tree, so this node needs no refcount put.
.Lget_clock:
    ldr w1, [x22, w23, uxtw #2]
    add x1, x22, w1, uxtw
    str x1, [x24]
    mov x0, x21
call_clk_get_by_name:
    .inst 0
    cmn x0, #1, lsl #12
    b.hi .Lget_failed
    cbz x0, .Lmissing_clock
    str x0, [x24, #8]
    add x24, x24, #0x10
    add w23, w23, #1
    cmp w23, #mctf_clock_count
    b.ne .Lget_clock

    mov w0, w23
    add x1, sp, #bulk_data
call_clk_bulk_prepare:
    .inst 0
    mov w25, w0
    cbnz w0, .Lput_clocks

    mov w0, w23
    add x1, sp, #bulk_data
call_clk_bulk_enable:
    .inst 0
    mov w25, w0
    cbnz w0, .Lunprepare_clocks

    mov x0, x19
    blr x20
    mov w25, w0
    mov w0, w23
    add x1, sp, #bulk_data
call_clk_bulk_disable:
    .inst 0
.Lunprepare_clocks:
    mov w0, w23
    add x1, sp, #bulk_data
call_clk_bulk_unprepare:
    .inst 0
.Lput_clocks:
    mov w0, w23
    add x1, sp, #bulk_data
call_clk_bulk_put:
    .inst 0
.Lreturn:
    mov w0, w25
    ldr x25, [sp, #0x40]
    ldp x23, x24, [sp, #0x30]
    ldp x21, x22, [sp, #0x20]
    ldp x19, x20, [sp, #0x10]
    ldp x29, x30, [sp], #0xa0
    ret

.Lmissing_node:
    mov w25, #-19  // ENODEV
    b .Lreturn
.Lmissing_clock:
    mov w0, #-2  // ENOENT
.Lget_failed:
    mov w25, w0
    b .Lput_clocks

.balign 4
sd_mctf_clock_names:
.Lclock_names:
    .word .Lcore_axi - .Lclock_names
    .word .Lwrap_axi - .Lclock_names
    .word .Lcore_cfg - .Lclock_names
    .word .Lwrap_cfg - .Lclock_names
    .word .Ltop_hclk - .Lclock_names
.Lcore_axi:
    .asciz "mctf_noc_mctf_axi_clk"
.Lwrap_axi:
    .asciz "mctf_noc_mctf_wrap_axi_clk"
.Lcore_cfg:
    .asciz "mctf_noc_mctf_cfg_clk"
.Lwrap_cfg:
    .asciz "mctf_noc_mctf_wrap_cfg_clk"
.Ltop_hclk:
    .asciz "mctf_top_hclk"
.Lmctf_compatible:
    .asciz "dji,mctf2"
