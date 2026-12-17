/* Include after bridge.inc, sharing its original caller-local publisher.
 * begin/end surround the existing exception consumer; neither redirects RIP. */
#include <windows.h>
extern const unsigned char gsp_crt_AC54[], gsp_crt_E435[], gsp_crt_E444[], gsp_crt_E446[],gsp_crt_AC59[],gsp_crt_AC5B[],gsp_crt_AC60[],gsp_crt_AC68[],gsp_crt_AC76[];
extern const unsigned char gsp_crt_AC93[],gsp_crt_E48E[],gsp_crt_E496[],gsp_crt_E49B[],gsp_crt_E4C0[],gsp_crt_return_pop[],gsp_crt_return_ret[];
typedef struct GridCrtFaultScope {
    GridFrame snapshot;
    RecompFpuState baseline;
    RecompContFrame ac50, e435, ac59, tail;
    RecompContLocal tail_locals[6];
    uint32_t tail_values[6];
    unsigned tail_entered,tail_committed,policy_committed;
    RecompContLocal ac59_locals[7];
    uint32_t ac59_values[7];
    int stage2;
    unsigned comparison_committed;
    uint32_t argument_address;
    int persistent;
    struct GridCrtFaultScope *shared;
    void **slot;
    RecompContLocal ac50_locals[2];
    RecompContFrame *caller;
    uint64_t caller_site;
    uint32_t ebp;
    int cf, nested;
} GridCrtFaultScope;

/* The bypass tail ends in CMP. The ordinary tail either found equality
 * or completed AND, both of which clear CF. A retry keeps any edits. */
static void grid_crt_commit_tail(GridCrtFaultScope *scope, uint32_t value, int bypass){
    if(!scope->tail_committed){
        scope->tail_values[1]=value;scope->tail_values[2]=0x27fu;
        scope->tail_values[3]=(uint32_t)(int32_t)(int16_t)value;scope->tail_values[4]=0x27fu;
        scope->tail_values[5]=bypass && value<0x27fu;
        scope->tail_committed=1;
    }
}

/* 0 unrelated, -1 ownership mismatch, 1 supported first-stage prefix. */
static int grid_crt_fault_begin_local(CONTEXT *c, GridCrtFaultScope *scope,int reuse)
{
    uint32_t pc;
    if (c->Rip == (uintptr_t)gsp_crt_AC54) pc = 0x23AC54u;
    else if (c->Rip == (uintptr_t)gsp_crt_E435) pc = 0x23E435u;
    else if (c->Rip == (uintptr_t)gsp_crt_E444) pc = 0x23E444u;
    else if (c->Rip == (uintptr_t)gsp_crt_E446) pc = 0x23E446u;
    else if(c->Rip==(uintptr_t)gsp_crt_AC59)pc=0x23AC59u;
    else if(c->Rip==(uintptr_t)gsp_crt_AC5B)pc=0x23AC5Bu;
    else if(c->Rip==(uintptr_t)gsp_crt_AC60)pc=0x23AC60u;
    else if(c->Rip==(uintptr_t)gsp_crt_AC68)pc=0x23AC68u;
    else if(c->Rip==(uintptr_t)gsp_crt_AC76)pc=0x23AC76u;
    else if(c->Rip==(uintptr_t)gsp_crt_AC93)pc=0x23AC93u;
    else if(c->Rip==(uintptr_t)gsp_crt_E48E)pc=0x23E48Eu;
    else if(c->Rip==(uintptr_t)gsp_crt_E496)pc=0x23E496u;
    else if(c->Rip==(uintptr_t)gsp_crt_E49B)pc=0x23E49Bu;
    else if(c->Rip==(uintptr_t)gsp_crt_E4C0)pc=0x23E4C0u;
    else if(c->Rip==(uintptr_t)gsp_crt_return_pop)pc=((GridFrame*)(uintptr_t)c->R14)->crt_policy?0x23E499u:0x23E4C3u;
    else if(c->Rip==(uintptr_t)gsp_crt_return_ret)pc=((GridFrame*)(uintptr_t)c->R14)->crt_policy?0x23E49Au:0x23E4C4u;
    else return 0;
    GridFrame *owner = (GridFrame *)(uintptr_t)c->R14;
    RecompContFrame *caller = reuse?scope->caller:recomp_cont_current();
    if(reuse && recomp_cont_current()!=(scope->tail_entered?&scope->tail:&scope->ac59))return -1;
    if (!owner || owner->poll_spills != c->Rsp + 8u || !active_grid_locals ||
        !caller || caller->function != 0xF5140u || recomp_cont_recovering(0xF5140u))
        return -1;
    if ((uint32_t)c->R11 != 0xF52F9u && (uint32_t)c->R11 != 0xF5355u)
        return -1;
    if(!reuse){memset(scope,0,sizeof *scope);scope->caller=caller;scope->caller_site=caller->site;}
    GridFrame *f = &scope->snapshot;
    *f = *owner;
    f->ax = (uint32_t)c->Rax; f->cx = (uint32_t)c->Rcx;
    f->dx = (uint32_t)c->Rdx; f->sp = (uint32_t)c->R12;
    f->bx = (uint32_t)c->Rbx; f->si = (uint32_t)c->Rsi;
    f->di = (uint32_t)c->Rdi; f->bp = (uint32_t)c->Rbp;
    f->flags = (g_eflags & ~0x8D5u) | (c->EFlags & 0x8D5u);
    f->pc = pc; f->crt_return = (uint32_t)c->R11;
    f->crt_entry_flags = (uint32_t)c->R13 & 1u;
    RecompFpuState canonical, live;
    smt9_grid_materialize_entry_fp();
    recomp_fp_capture(&canonical);
    recomp_fp_load_extended((const unsigned char *)&c->FltSave, &live);
    if (live.control == recomp_fp_control_readout(canonical.control))
        live.control = canonical.control;
    /* E444's generated metadata assignment precedes its guest read. */
    int tail=pc>=0x23E48Eu && pc<=0x23E4C4u;
    int stage2=tail || pc==0x23AC93u || pc==0x23AC59u || pc==0x23AC5Bu || pc==0x23AC60u || pc==0x23AC68u || pc==0x23AC76u || pc==0x23AC93u || tail;
    int argument = pc == 0x23E444u || pc == 0x23E446u || stage2;
    live.instruction_pointer = (tail || pc==0x23AC76u)?0x23AC6Eu:pc==0x23AC93u?0x23AC93u:argument ? 0x23E444u :
        (f->crt_return == 0xF52F9u ? 0xF52F1u : 0xF534Du);
    live.opcode = (tail || pc==0x23AC76u)?0x1feu:pc==0x23AC93u?0x32du:argument ? 0x502u : 0x51Cu;
    if(stage2 && !reuse)scope->argument_address=owner->crt_argument;
    live.data_pointer = pc==0x23AC93u?0x34611Eu:stage2?scope->argument_address:argument ? f->dx : f->sp + 8u;
    live.code_selector = 8; live.data_selector = 0x10;
    live.mxcsr = canonical.mxcsr;
    memcpy(live.xmm, canonical.xmm, sizeof live.xmm);
    recomp_fp_save_extended(f->fx, &live);
    recomp_fp_restore(&live, 0);
    memcpy(&g_gpr, f, sizeof g_gpr); g_ebp = f->bp;
    /* Inner CALL return occupies the same stack slot as later saved EDX. */
    if(!reuse)grid_publish_math_caller(f, active_grid_locals, caller);
    if(!reuse){
    scope->ebp = f->bp;
    scope->cf = (int)(f->crt_entry_flags & 1u);
    scope->ac50_locals[0] = (RecompContLocal){"ebp", &scope->ebp, sizeof scope->ebp};
    scope->ac50_locals[1] = (RecompContLocal){"_cf", &scope->cf, sizeof scope->cf};
    if (recomp_cont_enter(&scope->ac50, 0x23AC50u, scope->ac50_locals, 2))
        recomp_cont_invalid();
    if(stage2) {
        static const char *names[7]={"ebp","_flags","_fa","_fb","_fas","_fbs","_cf"};
        scope->stage2=1;
        scope->ac59_values[0]=f->bp;
        scope->ac59_values[6]=f->flags&1u;
        for(unsigned i=0;i<7;i++)scope->ac59_locals[i]=(RecompContLocal){names[i],scope->ac59_values+i,4};
        recomp_cont_site(&scope->ac50,UINT64_C(0x30023AC59));
        if(recomp_cont_enter(&scope->ac59,0x23AC59u,scope->ac59_locals,7))recomp_cont_invalid();
    } else if (pc != 0x23AC54u) {
        recomp_cont_site(&scope->ac50, UINT64_C(0x10023AC54));
        if (recomp_cont_enter(&scope->e435, 0x23E435u, NULL, 0))
            recomp_cont_invalid();
        scope->nested = 1;
    }
    }
    if((pc==0x23AC68u || pc==0x23AC76u || pc==0x23AC93u || tail) && !scope->comparison_committed){
        /* One completed original AC60 WORD read is retained in R10D. */
        uint32_t word=(uint16_t)c->R10;
        scope->ac59_values[2]=word;scope->ac59_values[3]=0x27fu;
        scope->ac59_values[4]=(uint32_t)(int32_t)(int16_t)word;
        scope->ac59_values[5]=0x27fu;scope->ac59_values[6]=word<0x27fu;
        scope->comparison_committed=1;
    }
    if(tail && !scope->policy_committed){
        uint32_t policy=owner->crt_policy;
        scope->ac59_values[2]=policy;scope->ac59_values[3]=0;
        scope->ac59_values[4]=policy;scope->ac59_values[5]=0;scope->ac59_values[6]=0;
        scope->policy_committed=1;
    }
    if(tail && !scope->tail_entered){
        static const char *names[6]={"_flags","_fa","_fb","_fas","_fbs","_cf"};
        int alternate=owner->crt_policy!=0;
        recomp_cont_site(&scope->ac59,alternate?UINT64_C(0x30023AC7D):UINT64_C(0x30023AC8E));
        for(unsigned i=0;i<6;i++)scope->tail_locals[i]=(RecompContLocal){names[i],scope->tail_values+i,4};
        if(recomp_cont_enter(&scope->tail,alternate?0x23E48Eu:0x23E49Bu,scope->tail_locals,6))recomp_cont_invalid();
        scope->tail_entered=1;
    }
    /* At either first load the old word is not available yet. Later
     * fault sites still have the completed operand in R9D. */
    if(tail && pc!=0x23E48Eu && pc!=0x23E49Bu)
        grid_crt_commit_tail(scope,(uint16_t)c->R9,owner->crt_policy!=0);
    recomp_fp_capture(&scope->baseline);
    return 1;
}

static void grid_crt_fault_end_local(CONTEXT *c, GridCrtFaultScope *scope, int retry)
{
    if(!scope->persistent){
    if(scope->stage2)recomp_cont_leave(&scope->ac59);
    if (scope->nested) recomp_cont_leave(&scope->e435);
    recomp_cont_leave(&scope->ac50);
    recomp_cont_site(scope->caller, scope->caller_site);
    }
    if (!retry) return;
    /* Guest DF is a canonical field, not the host ABI's direction flag.
     * Preserve consumer edits in the owning native frame across the retry. */
    if ((uint32_t)g_df != scope->snapshot.direction)
        ((GridFrame *)(uintptr_t)c->R14)->direction = (uint32_t)g_df;
    /* Preserve decoder edits to host scratch/destination registers. Only a
     * distinct guest-global edit overrides its corresponding native register. */
#define GRID_CRT_MERGE(guest, field, member) \
    do { if ((guest) != scope->snapshot.field) c->member = (uint32_t)(guest); } while (0)
    GRID_CRT_MERGE(g_eax, ax, Rax); GRID_CRT_MERGE(g_ecx, cx, Rcx);
    GRID_CRT_MERGE(g_edx, dx, Rdx); GRID_CRT_MERGE(g_esp, sp, R12);
    GRID_CRT_MERGE(g_ebx, bx, Rbx); GRID_CRT_MERGE(g_esi, si, Rsi);
    GRID_CRT_MERGE(g_edi, di, Rdi); GRID_CRT_MERGE(g_ebp, bp, Rbp);
#undef GRID_CRT_MERGE
    if (g_eflags != scope->snapshot.flags)
        c->EFlags = (c->EFlags & ~0x8D5u) | (g_eflags & 0x8D5u);
    RecompFpuState now;
    recomp_fp_capture(&now);
    if (now.control != scope->baseline.control || now.status != scope->baseline.status ||
        now.tag != scope->baseline.tag || memcmp(now.raw, scope->baseline.raw, sizeof now.raw)) {
        __declspec(align(16)) unsigned char image[512];
        recomp_fp_save_extended(image, &now);
        /* Keep live host SSE state and MXCSR, replacing only x87 fields. */
        memcpy(&c->FltSave, image, 24);
        memcpy((unsigned char *)&c->FltSave + 32, image + 32, 128);
    }
}

static unsigned crt_identity_created,crt_identity_released;
static void grid_crt_scope_release(RecompContFrame *frame){
    GridCrtFaultScope *scope=(GridCrtFaultScope *)((char*)frame - offsetof(GridCrtFaultScope,ac50));
    assert(scope->slot && *scope->slot==scope);
    *scope->slot=0;++crt_identity_released;free(scope);
}
static int grid_crt_fault_begin(CONTEXT *context,GridCrtFaultScope *scope){
    int stage2=context->Rip==(uintptr_t)gsp_crt_AC93 || context->Rip==(uintptr_t)gsp_crt_E48E || context->Rip==(uintptr_t)gsp_crt_E496 || context->Rip==(uintptr_t)gsp_crt_E49B || context->Rip==(uintptr_t)gsp_crt_E4C0 || context->Rip==(uintptr_t)gsp_crt_return_pop || context->Rip==(uintptr_t)gsp_crt_return_ret || context->Rip==(uintptr_t)gsp_crt_AC59 || context->Rip==(uintptr_t)gsp_crt_AC5B || context->Rip==(uintptr_t)gsp_crt_AC60 || context->Rip==(uintptr_t)gsp_crt_AC68 || context->Rip==(uintptr_t)gsp_crt_AC76;
    if(!stage2)return grid_crt_fault_begin_local(context,scope,0);
    GridFrame *owner=(GridFrame *)(uintptr_t)context->R14;
    if(!owner || !owner->crt_identity_slot)return -1;
    GridCrtFaultScope *identity=*owner->crt_identity_slot;
    if(!identity){
        identity=calloc(1,sizeof *identity);assert(identity);
        int result=grid_crt_fault_begin_local(context,identity,0);
        if(result!=1){free(identity);return result;}
        identity->persistent=1;identity->slot=owner->crt_identity_slot;
        *identity->slot=identity;
        identity->ac50.on_leave=grid_crt_scope_release;
        ++crt_identity_created;
    }else{
        if(identity->slot!=owner->crt_identity_slot)return -1;
        int result=grid_crt_fault_begin_local(context,identity,1);if(result!=1)return result;
    }
    memset(scope,0,sizeof *scope);scope->shared=identity;return 1;
}
static void grid_crt_fault_end(CONTEXT *context,GridCrtFaultScope *scope,int retry){
    grid_crt_fault_end_local(context,scope->shared?scope->shared:scope,retry);
}
#ifdef GRID_CRT_IDENTITY_TEST
void grid_crt_identity_test_finished(void);
#endif
static void grid_crt_identity_release(GridFrame *owner){
    GridCrtFaultScope *identity=owner->crt_identity_slot?*owner->crt_identity_slot:0;
    if(!identity)return;
    RecompContFrame *caller=identity->caller;uint64_t site=identity->caller_site;
    if(recomp_cont_current()==&identity->tail)recomp_cont_leave(&identity->tail);
    if(recomp_cont_current()==&identity->ac59)recomp_cont_leave(&identity->ac59);
    assert(recomp_cont_current()==&identity->ac50);
    recomp_cont_leave(&identity->ac50); /* original on_leave releases the identity */
    recomp_cont_site(caller,site);
#ifdef GRID_CRT_IDENTITY_TEST
    grid_crt_identity_test_finished();
#endif
}

void grid_crt_identity_complete(GridFrame *owner){
    if(owner->error)return; /* An original guest call remains active on a cold exit. */
    grid_crt_identity_release(owner);
}
void grid_crt_generated_resume_ac59(unsigned,uint32_t,RecompContFrame *);
void grid_crt_generated_resume_tail(RecompContFrame *);
int grid_crt_resume_identity(GridFrame *owner,GridLocals *locals,RecompContFrame *caller){
    GridCrtFaultScope *identity=owner->crt_identity_slot?*owner->crt_identity_slot:0;
    unsigned phase=owner->error;
    if(phase==1){assert(!identity);return 0;} /* AC59 has not been entered. */
    if(!identity)return 0; /* Preserve the existing unobserved original cold entry. */
    assert((phase==2 || phase==3) && identity->caller==caller);
    assert(recomp_cont_current()==(identity->tail_entered?&identity->tail:&identity->ac59));
    uint32_t return_pc=owner->crt_return;
    uint32_t ip=owner->crt_last_fp_pc;
    grid_publish_cpu(owner,ip,0x1feu,ip==0x23ACA5u?0x34611eu:owner->sp+8u);
    if(identity->tail_entered){assert(phase==3);grid_crt_commit_tail(identity,owner->crt_tail_fa,0);grid_crt_generated_resume_tail(&identity->tail);recomp_cont_leave(&identity->ac59);}
    else grid_crt_generated_resume_ac59(phase,owner->crt_ac60_word,&identity->ac59);
    assert(recomp_cont_current()==&identity->ac50);
    grid_crt_identity_release(owner);
    owner->pc=return_pc;owner->error=0;
    (void)locals;
    return 1;
}
