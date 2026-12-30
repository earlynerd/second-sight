.section .text.sd_visub_hold, "ax", %progbits
.balign 8
.global sd_visub_register
.global sd_visub_hardlink_register
.global sd_visub_expire
.global sd_visub_power_down_ok
.global sd_visub_governor
.global sd_visub_gpd_list
.global sd_visub_gpd_lock
.global sd_visub_pm_wq
.global tail_pm_genpd_init
.global call_ktime_get
.global call_misc_register
.global tail_clk_disable_unused
.global call_mutex_lock
.global call_mutex_unlock
.global call_queue_work_on

// pd_property_parse supplies the real, hardware-derived is_off argument.
sd_visub_register:
    cbnz x1, .Lregister_stock
    cbnz w2, .Lregister_stock
    ldr w9, [x0, #0x6d0]   // vendor power domain ID
    cmp w9, #0xa
    b.ne .Lregister_stock
    ldr w9, [x0, #0x6e8]   // VISUB controller selector
    cmp w9, #0x50, lsl #12
    b.ne .Lregister_stock

    stp x29, x30, [sp, #-0x20]!
    mov x29, sp
    str x0, [sp, #0x10]
call_ktime_get:
    .inst 0
    ldr x9, .Lclock_expiration_ns
    cmp x0, x9
    adr x9, .Lgovernor
    csel x1, x9, xzr, lo
    ldr x0, [sp, #0x10]
    mov w2, wzr
    ldp x29, x30, [sp], #0x20
tail_pm_genpd_init:
.Lregister_stock:
    .inst 0

// The aggregate reaches misc_register only after its components have bound.
sd_visub_hardlink_register:
    stp x29, x30, [sp, #-0x10]!
    mov x29, sp
call_misc_register:
    .inst 0
    cbnz w0, .Lhardlink_return
    bl .Lrelease
    mov w0, wzr
.Lhardlink_return:
    ldp x29, x30, [sp], #0x10
    ret

// Use the stock delayed unused-clock work as a fallback if the probe fails.
sd_visub_expire:
    stp x29, x30, [sp, #-0x20]!
    mov x29, sp
    str x0, [sp, #0x10]
    bl .Lrelease
    ldr x0, [sp, #0x10]
    ldp x29, x30, [sp], #0x20
    stp x29, x30, [sp, #-0x30]!  // replaced clk_disable_unused instruction
tail_clk_disable_unused:
    .inst 0

sd_visub_power_down_ok:
    mov w0, wzr
    ret

.Lrelease:
    stp x29, x30, [sp, #-0x30]!
    mov x29, sp
    stp x19, x20, [sp, #0x10]
    stp x21, x22, [sp, #0x20]

    ldr x19, .Lgpd_list
    ldr x20, .Lgpd_lock
    adr x21, .Lgovernor
    mov x0, x20
call_mutex_lock:
    .inst 0
    ldr x9, [x19]
.Lfind_domain:
    cmp x9, x19
    b.eq .Lunlock_list
    sub x22, x9, #0x538  // gpd_list_node
    ldr x10, [x22, #0x578]  // gov
    cmp x10, x21
    b.eq .Lrelease_domain
    ldr x9, [x9]
    b .Lfind_domain

.Lrelease_domain:
    ldr x9, [x22, #0x670]  // lock_ops
    ldr x9, [x9]
    mov x0, x22
    blr x9
    str xzr, [x22, #0x578]  // restore the native NULL governor
    ldr x9, [x22, #0x670]
    ldr x9, [x9, #0x18]
    mov x0, x22
    blr x9

    mov w0, #4  // WORK_CPU_UNBOUND
    ldr x1, .Lpm_wq
    ldr x1, [x1]
    add x2, x22, #0x580  // power_off_work
call_queue_work_on:
    .inst 0

.Lunlock_list:
    mov x0, x20
call_mutex_unlock:
    .inst 0
    ldp x21, x22, [sp, #0x20]
    ldp x19, x20, [sp, #0x10]
    ldp x29, x30, [sp], #0x30
    ret

.balign 8
sd_visub_governor:
.Lgovernor:
    .quad 0  // power_down_ok
    .quad 0  // suspend_ok
.Lclock_expiration_ns:
    .quad 10000000000
sd_visub_gpd_list:
.Lgpd_list:
    .quad 0
sd_visub_gpd_lock:
.Lgpd_lock:
    .quad 0
sd_visub_pm_wq:
.Lpm_wq:
    .quad 0
