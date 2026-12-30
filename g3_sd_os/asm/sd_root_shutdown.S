.section .text.sd_root_shutdown, "ax", %progbits
.balign 8

/* Named call sites are resolved against the verified per-build symbol map. */
.macro call target
    .global call_\target
call_\target:
    .inst 0
.endm

/* Field offsets are checked against the native VFS and ext4 instructions. */
.equ DENTRY_NAME, 0x28
.equ DENTRY_SB, 0xa8
.equ SB_TYPE, 0x28
.equ SB_FLAGS, 0x50
.equ SB_ROOT, 0x68
.equ SB_UMOUNT, 0x70
.equ SB_BDEV, 0xf8
.equ SB_FS_INFO, 0x540
.equ SB_USER_NS, 0x660
.equ EXT4_SB_ON_DISK, 0x68
.equ EXT4_INCOMPAT, 0x60
.equ EXT4_UUID, 0x68

.global sd_root_shutdown
sd_root_shutdown:
    stp x29, x30, [sp, #-0x50]!
    mov x29, sp
    stp x19, x20, [sp, #0x10]
    stp x21, x22, [sp, #0x20]
    str x23, [sp, #0x30]

    adr x0, .Lslash
    mov w1, #1                       // LOOKUP_FOLLOW
    add x2, sp, #0x40                 // struct path
    call kern_path
    cbnz w0, .Lshutdown

    ldr x19, [sp, #0x48]              // path.dentry
    ldr x0, [x19, #DENTRY_NAME]
    adr x1, .Lsubtree
    call strcmp
    cbnz w0, .Lrelease_path

    ldr x19, [x19, #DENTRY_SB]
    ldr x0, [x19, #SB_BDEV]
    cbz x0, .Lrelease_path
    ldr x0, [x19, #SB_TYPE]
    ldr x0, [x0]                     // file_system_type.name
    adr x1, .Lext4
    call fs_type_strcmp
    cbnz w0, .Lrelease_path

    ldr x20, [x19, #SB_FS_INFO]
    cbz x20, .Lrelease_path
    ldr x20, [x20, #EXT4_SB_ON_DISK]
    cbz x20, .Lrelease_path
    add x0, x20, #EXT4_UUID
    adr x1, .Luuid
    mov w2, #16
    call memcmp
    cbnz w0, .Lrelease_path

    /* Close any open SD-backed /dev/unrd files before read-only remount. */
    ldr x21, .Lunrd_lock
    mov x0, x21
    call _mutex_lock
    ldr x22, .Lunrd_procs
    mov w23, #4
.Lunrd_loop:
    ldr w0, [x22, #0x1c]             // slot->refcount
    cbz w0, .Lunrd_next
    ldr x0, [x22, #0x08]             // slot->filp
    cbz x0, .Lunrd_next
    cmn x0, #0x1000                  // IS_ERR(filp)
    b.hi .Lunrd_next
    str xzr, [x22, #0x00]            // slot->ctx = NULL
    mov x1, #-19                     // ERR_PTR(-ENODEV)
    str x1, [x22, #0x08]             // slot->filp = ERR_PTR(-ENODEV)
    str wzr, [x22, #0x1c]            // slot->refcount = 0
    mov x1, xzr                      // id = NULL
    call filp_close
.Lunrd_next:
    add x22, x22, #0x58
    subs w23, w23, #1
    b.ne .Lunrd_loop
    mov x0, x21
    call _mutex_unlock

    add x21, x19, #SB_UMOUNT
    mov x0, x21
    call down_write
    mov w22, #-1                     // -EPERM
    ldr x0, [x19, #SB_USER_NS]
    mov w1, #21                      // CAP_SYS_ADMIN
    call ns_capable
    tbz w0, #0, .Lunlock

    ldr w0, [x19, #SB_FLAGS]
    tbnz w0, #0, .Lcheck_clean
    ldr x0, [x19, #SB_ROOT]
    mov w1, #1                       // SB_RDONLY, without SB_FORCE
    mov w2, #1                       // change only SB_RDONLY
    call fs_context_for_reconfigure
    mov x23, x0
    mov w22, w0
    cmn x0, #0x1000
    b.hi .Lunlock

    mov x1, xzr
    call parse_monolithic_mount_data
    mov w22, w0
    cbnz w0, .Lrelease_context
    mov x0, x23
    call reconfigure_super
    mov w22, w0
.Lrelease_context:
    mov x0, x23
    call put_fs_context
    cbnz w22, .Lunlock

.Lcheck_clean:
    mov w22, #-5                     // -EIO if the transition is incomplete
    ldr w0, [x19, #SB_FLAGS]
    tbz w0, #0, .Lunlock
    ldr w0, [x20, #EXT4_INCOMPAT]
    tbnz w0, #2, .Lunlock             // ext4 INCOMPAT_RECOVER
    mov w22, wzr

.Lunlock:
    mov x0, x21
    call up_write
    adr x0, .Lresult
    mov w1, w22
    call printk
.Lrelease_path:
    add x0, sp, #0x40
    call path_put
.Lshutdown:
    ldr x23, [sp, #0x30]
    ldp x21, x22, [sp, #0x20]
    ldp x19, x20, [sp, #0x10]
    ldp x29, x30, [sp], #0x50
    .global tail_device_shutdown
tail_device_shutdown:
    .inst 0

.Lslash:
    .asciz "/"
.global sd_root_subtree
sd_root_subtree:
.Lsubtree:
    .asciz ".g3-android-BUILD"
.Lext4:
    .asciz "ext4"
.Lresult:
    .asciz "\0015g3-sd: root read-only remount rc=%d\n"
.balign 8
.global sd_root_uuid
sd_root_uuid:
.Luuid:
    .zero 16
.global sd_unrd_lock
sd_unrd_lock:
.Lunrd_lock:
    .quad 0
.global sd_unrd_procs
sd_unrd_procs:
.Lunrd_procs:
    .quad 0
