#include "grid_frame.h"
#include "poll/grid_poll.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#ifdef GRID_FAULT_TEST
void grid_fault_test_reloaded(GridFrame *);
#endif

static void grid_import_registers(GridFrame *f, uint32_t bp) {
    _Static_assert(sizeof g_gpr == offsetof(GridFrame, bp), "register layout");
    memcpy(f, &g_gpr, sizeof g_gpr);
    f->bp = bp;
}

static void grid_import(GridFrame *f, uint32_t bp) {
    grid_import_registers(f, bp);
    RecompFpuState live;
    recomp_fp_capture_image(&live);
    recomp_fp_save_extended(f->fx, &live);
}

static void grid_publish_registers(GridFrame *f) {
    f->flags = (g_eflags & ~0x8d5u) | (f->flags & 0x8d5u);
    memcpy(&g_gpr, f, sizeof g_gpr);
    g_ebp = f->bp;
}

static void grid_publish_cpu_state(GridFrame *f, RecompFpuState *live) {
#ifdef GRID_GROUP_OUTER
    smt9_grid_materialize_entry_fp();
#endif
    if (live->control == recomp_fp_control_readout(g_fp_control_word))
        live->control = g_fp_control_word;
    live->code_selector = 8;
    live->data_selector = 0x10;
    recomp_fp_restore(live, 0);
    grid_publish_registers(f);
}

static void grid_publish_cpu(GridFrame *f, uint32_t ip, uint16_t opcode, uint32_t address) {
    RecompFpuState live;
    recomp_fp_load_extended(f->fx, &live);
    live.instruction_pointer = ip;
    live.opcode = opcode;
    live.data_pointer = address;
    grid_publish_cpu_state(f, &live);
}

typedef struct GridLocals {
    uint32_t *bp, *fa, *fb;
    int32_t *fas, *fbs;
    int *cf;
    int published_by_fault;
    void *crt_identity;
    GridFpTransfer *fp;
} GridLocals;
static RECOMP_TLS GridLocals *active_grid_locals;

void smt9_grid_materialize_entry_fp(void)
{
#ifdef GRID_GROUP_OUTER
    if (active_grid_locals && active_grid_locals->fp) {
        GridFpTransfer *fp = active_grid_locals->fp;
        active_grid_locals->fp = NULL;
        fp->publish_entry(fp->entry_context);
    }
#endif
}

static RecompFpMetadata grid_boundary_metadata(const GridFrame *f)
{
    /* The first pass advances ECX before its last x87 store. The second
       advances EBX after its store. Both arithmetic operations wrap at 32 bits. */
    int first = f->pc == 0xF51C0u || f->pc == 0xF51B0u;
    return (RecompFpMetadata){
        .instruction_pointer = first ? 0xF5262u : 0xF53F5u,
        .opcode = first ? 0x159u : 0x15bu,
        .data_pointer = first ? f->cx - 16u : f->bx - 24u,
        .code_selector = 8, .data_selector = 0x10
    };
}

static void grid_publish_boundary_locals(GridFrame *f, GridLocals *locals)
{
    *locals->bp = f->bp;
    int inner = f->pc == 0xF51C0u || f->pc == 0xF52B0u;
    *locals->fa = inner ? f->di : (f->pc == 0xF51B0u ? f->ax : f->cx);
    *locals->fb = inner ? 160u : 60u;
    *locals->fas = (int32_t)*locals->fa;
    *locals->fbs = (int32_t)*locals->fb;
    *locals->cf = *locals->fa < *locals->fb;
}

static void grid_publish_boundary(GridFrame *f, GridLocals *locals)
{
    RecompFpMetadata fp = grid_boundary_metadata(f);
    grid_publish_cpu(f, fp.instruction_pointer, fp.opcode, fp.data_pointer);
    grid_publish_boundary_locals(f, locals);
}

void grid_fault_publish(GridFrame *snapshot) {
    GridLocals *locals = active_grid_locals;
    assert(locals && !locals->published_by_fault);
    grid_publish_boundary(snapshot, locals);
    locals->published_by_fault = 1;
}

/* One publication entry, reusing the existing codec and poll-local service path. */
void grid_fault_publish_native(GridFrame *snapshot, unsigned poll)
{
    if (poll) {
        grid_fault_publish(snapshot);
        return;
    }
    RecompFpuState live;
    recomp_fp_load_extended(snapshot->fx, &live);
    grid_publish_cpu_state(snapshot, &live);
}

static void grid_publish_math_caller(GridFrame *f, GridLocals *locals, RecompContFrame *cont)
{
    int first_call = f->crt_return == 0xF52F9u;
    g_seh_ebp = *locals->bp = f->bp;
    if (first_call) {
        *locals->fa = f->sp + 8u;
        *locals->fb = 8;
        *locals->cf = (f->sp + 16u) < 8u;
    } else {
        /* SUB EAX,EDX followed by SAR EAX,1 in the original caller. */
        uint32_t sign = (int32_t)f->di < 0 ? UINT32_MAX : 0;
        uint32_t shifted = f->di - sign;
        *locals->fa = (uint32_t)((int32_t)shifted >> 1);
        *locals->fb = sign;
        *locals->cf = shifted & 1u;
    }
    *locals->fas = (int32_t)*locals->fa;
    *locals->fbs = (int32_t)*locals->fb;
    recomp_cont_site(cont, first_call ? UINT64_C(0x1000F52F4) : UINT64_C(0x1000F5350));
}

int grid_crt_resume_identity(GridFrame *,GridLocals *,RecompContFrame *);
#ifdef GRID_GENERATED_CRT
void grid_crt_generated_finish(unsigned phase, uint32_t flags, uint32_t ac60_word);

static void grid_finish_math_call(GridFrame *f, GridLocals *locals, RecompContFrame *cont)
{
    uint32_t phase = f->error, first_call = f->crt_return == 0xF52F9u;
    if(grid_crt_resume_identity(f,locals,cont))return;
    assert(first_call || f->crt_return == 0xF5355u);
    /* The classifier has yet to load the nonfinite argument. Both later
       exits follow a real FSIN, sometimes preceded by extended range reduction. */
    uint32_t ip = phase == 1 ? (first_call ? 0xF52F1u : 0xF534Du) : f->crt_last_fp_pc;
    uint32_t dp = ip == 0x23ACA5u ? 0x34611Eu : f->sp + 8u;
    grid_publish_cpu(f, ip, phase == 1 ? 0x51Cu : 0x1FEu, dp);
    grid_publish_math_caller(f, locals, cont);
    grid_crt_generated_finish(phase, f->crt_entry_flags, f->crt_ac60_word);
    recomp_cont_site(cont, 0);
    f->pc = f->crt_return;
    f->error = 0;
}
#endif

void grid_crt_identity_complete(GridFrame *);
static void grid_execute_middle(uint32_t start, RecompContFrame *cont, uint32_t *bp,
                                uint32_t *fa, uint32_t *fb, int32_t *fas, int32_t *fbs, int *cf,
                                GridFpTransfer *fp) {
    GridPollContext polling;
    GridFrame f = {0};
    GridLocals locals = {bp, fa, fb, fas, fbs, cf, 0, NULL, fp};
    GridLocals *parent = active_grid_locals;
    active_grid_locals = &locals;
    f.pc = start;
    f.poll_context = &polling;
    f.crt_identity_slot=&locals.crt_identity;
    grid_poll_bind(&polling, cont);
#ifdef GRID_GROUP_OUTER
    __try {
#endif
    for (;;) {
#ifdef GRID_GROUP_OUTER
        if (locals.fp) {
            grid_import_registers(&f, *bp);
            /* An FXSAVE image already contains all eight x87 and guest XMM slots. */
            memcpy(f.fx, fp->image, 160 + 8 * 16);
            recomp_fp_put16(f.fx + 6, fp->metadata.opcode & 0x7ffu);
            recomp_fp_put32(f.fx + 8, fp->metadata.instruction_pointer);
            recomp_fp_put32(f.fx + 12, fp->metadata.code_selector);
            recomp_fp_put32(f.fx + 16, fp->metadata.data_pointer);
            recomp_fp_put32(f.fx + 20, fp->metadata.data_selector);
        } else
#endif
        grid_import(&f, *bp);
#ifdef GRID_FAULT_TEST
        grid_fault_test_reloaded(&f);
#endif
        grid_second_pass(&f, (unsigned char *)g_xbox_mem_offset);
#ifdef GRID_GENERATED_CRT
        if (f.error >= 1 && f.error <= 3) {
#ifdef GRID_GROUP_OUTER
            smt9_grid_materialize_entry_fp();
#endif
            grid_finish_math_call(&f, &locals, cont);
            grid_poll_bind(&polling, cont);
            continue;
        }
#endif
        if (f.error) {
            fprintf(stderr, "Unsupported native path %u, guest PC %08x\n", f.error, f.pc);
            abort();
        }
#ifdef GRID_GROUP_OUTER
        if (f.pc == 0xF5416u && locals.fp) {
            grid_publish_registers(&f);
            grid_publish_boundary_locals(&f, &locals);
            /* Keep the group's guest SSE and MXCSR across calls made by the grid. */
            memcpy(fp->image, f.fx, 24);
            memcpy(fp->image + 32, f.fx + 32, 128);
            fp->metadata = grid_boundary_metadata(&f);
            fp->result_ready = 1;
            break;
        }
#endif
        if (!locals.published_by_fault)
            grid_publish_boundary(&f, &locals);
        locals.published_by_fault = 0;
        if (f.pc == 0xF5416u) break;
        assert(f.pc == 0xF51C0u || f.pc == 0xF51B0u ||
               f.pc == 0xF52B0u || f.pc == 0xF52A1u);
        grid_poll_dispatch(&f);
    }
#ifdef GRID_GROUP_OUTER
    } __finally {
        if (AbnormalTermination())
            smt9_grid_materialize_entry_fp();
        active_grid_locals = parent;
    }
#else
    active_grid_locals = parent;
#endif
}

#ifndef GRID_GROUP_OUTER
static void run_grid_second(uint32_t start, RecompContFrame *cont, uint32_t *bp,
                            uint32_t *fa, uint32_t *fb, int32_t *fas, int32_t *fbs, int *cf)
{
    grid_execute_middle(start, cont, bp, fa, fb, fas, fbs, cf, NULL);
}
#else
void sub_0023AC50(void);

int smt9_grid_run_middle(uint64_t site, RecompContFrame *cont, uint32_t *locals, GridFpTransfer *fp)
{
    uint32_t start = (uint32_t)site;
    switch (site) {
    case 0:
        start = 0xF5182u;
        recomp_cont_site_inline(cont, 0);
        break;
    case UINT64_C(0x1000F52F4):
    case UINT64_C(0x1000F5350):
        /* The archived CALL already owns its return address on the guest stack. */
        RECOMP_ABI_CALL(0x0023AC50u, sub_0023AC50);
        recomp_cont_site_inline(cont, 0);
        start += 5;
        break;
    case UINT64_C(0xA000F51B0):
    case UINT64_C(0xA000F51C0):
    case UINT64_C(0xA000F52A1):
    case UINT64_C(0xA000F52B0):
        guest_cpu_yield();
        break;
    case UINT64_C(0x2000F51B0):
    case UINT64_C(0x2000F51C0):
    case UINT64_C(0x2000F52A1):
    case UINT64_C(0x2000F52B0):
        break;
    default:
        return 0;
    }
    grid_execute_middle(start, cont, &locals[6], &locals[1], &locals[2],
                        (int32_t *)&locals[3], (int32_t *)&locals[4], (int *)&locals[5], fp);
    return 1;
}
#endif
