#include "recomp_types.h"
#include "poll/grid_poll.h"
/* Include after the existing canonical FP codec and grid_frame.h. */
#include <windows.h>
#include <stdint.h>
#include <string.h>
#include "grid_fault.h"
#include "grid_first_map.inc"
#include "grid_second_map.inc"
extern const unsigned char gsp_mem_000F527D[];
extern const unsigned char grid_native_code_begin[],grid_native_code_end[];
extern const unsigned char grid_poll_code_begin[],grid_poll_code_end[];
typedef struct GridRegionRegisters {
 uint32_t eax,ecx,edx,esp,ebx,esi,edi,ebp;
} GridRegionRegisters;

/* 1 = supported snapshot; -1 = this region, unresolved exact prefix;
 * -2 = recognized prefix but native ownership ABI mismatch; 0 = unrelated.
 * No recovery path redirects RIP or synthesizes numerical instructions. */
int grid_region_fault_snapshot(const CONTEXT*c,GridFrame*snapshot)
{
 if(!(GRID_FIRST_KNOWN(c->Rip)||GRID_SECOND_KNOWN(c->Rip))&&c->Rip!=(uintptr_t)gsp_mem_000F527D)return 0;
 GridFrame *owner=(GridFrame*)(uintptr_t)c->R14;
 GridRegionRegisters g={(uint32_t)c->Rax,(uint32_t)c->Rcx,(uint32_t)c->Rdx,
  (uint32_t)c->R12,(uint32_t)c->Rbx,(uint32_t)c->Rsi,(uint32_t)c->Rdi,(uint32_t)c->Rbp};
 if(!owner || owner->poll_spills!=c->Rsp)return -2;
 /* The exact supported PUBLIC identities are resolved before owner reads. */
 uint32_t pc=0,fip=0,fdp=0;uint16_t fop=0;
 RecompFpuState entry,live,canonical;
 /* Entry is needed only for the original F527D first-boundary identity. */
 if(c->Rip==(uintptr_t)gsp_mem_000F5182){
  if(!owner || (uintptr_t)owner->poll_spills!=c->Rsp)return -2;
  recomp_fp_load_extended(owner->fx,&entry);
 }

 if(c->Rip==(uintptr_t)gsp_mem_000F51C0||c->Rip==(uintptr_t)gsp_mem_000F51C3){
  pc=c->Rip==(uintptr_t)gsp_mem_000F51C0?0xF51C0:0xF51C3;
  if(g.edi==0){fip=0xF51B6;fdp=g.esp+0x14;fop=0x15C;}
  else{fip=0xF5262;fdp=g.ecx-0x10;fop=0x159;}goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F520A){pc=0xF520A;
  if((int32_t)g.eax<0){fip=0xF5204;fdp=0x346B14;fop=5;}
  else{fip=0xF51FE;fdp=g.esp+0x40;fop=0x344;}goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F5250){pc=0xF5250;
  if((int32_t)g.edx<0){fip=0xF524A;fdp=0x346B14;fop=5;}
  else{fip=0xF5244;fdp=g.esp+0x44;fop=0x344;}goto resolved;
 }

 /* Read only the native caller's existing private host-frame record. */
 if(c->Rip==(uintptr_t)gsp_mem_000F51B0||c->Rip==(uintptr_t)gsp_mem_000F527D){
  if(!owner || owner->poll_spills!=c->Rsp)return -2;
  pc=c->Rip==(uintptr_t)gsp_mem_000F51B0?0xF51B0:0xF527D;
  memcpy(&fip,(const void*)(uintptr_t)(c->Rsp+840),4);
  memcpy(&fdp,(const void*)(uintptr_t)(c->Rsp+844),4);
  uint32_t observed_opcode;memcpy(&observed_opcode,(const void*)(uintptr_t)(c->Rsp+848),4);fop=(uint16_t)observed_opcode;
  goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F51E2||c->Rip==(uintptr_t)gsp_mem_000F51E6||c->Rip==(uintptr_t)gsp_mem_000F51EC){
  if(!owner || owner->poll_spills!=c->Rsp)return -2;
  pc=c->Rip==(uintptr_t)gsp_mem_000F51E2?0xF51E2:c->Rip==(uintptr_t)gsp_mem_000F51E6?0xF51E6:0xF51EC;
  fip=0xF51D8;fop=0x42;
  memcpy(&fdp,(const void*)(uintptr_t)(c->Rsp+852),4);goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F52A1){pc=0xF52A1;if(g.ecx==0){fip=0xF529D;fdp=g.esp+0x20;fop=0x15C;}else{fip=0xF53F5;fdp=g.ebx-24;fop=0x15B;}goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F52B0){pc=0xF52B0;if(g.edi==0){fip=0xF52A7;fdp=g.esp+0x10;fop=0x15C;}else{fip=0xF53F5;fdp=g.ebx-24;fop=0x15B;}goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F52E0||c->Rip==(uintptr_t)gsp_mem_000F53AC||c->Rip==(uintptr_t)gsp_mem_000F53B1||c->Rip==(uintptr_t)gsp_mem_000F53B5||c->Rip==(uintptr_t)gsp_mem_000F53B8){
  pc=c->Rip==(uintptr_t)gsp_mem_000F52E0?0xF52E0:c->Rip==(uintptr_t)gsp_mem_000F53AC?0xF53AC:c->Rip==(uintptr_t)gsp_mem_000F53B1?0xF53B1:c->Rip==(uintptr_t)gsp_mem_000F53B5?0xF53B5:0xF53B8;
  fip=*(const uint32_t*)(uintptr_t)(c->Rsp+840);if(fip==0xF52B3){fdp=0x31A6FC;fop=0x1D;}else if(fip==0xF52D5){fdp=g.esi+0x14;fop=0x15E;}else return -2;goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F52F4||c->Rip==(uintptr_t)gsp_mem_000F5350){pc=c->Rip==(uintptr_t)gsp_mem_000F52F4?0xF52F4:0xF5350;fip=pc==0xF52F4?0xF52F1:0xF534D;fdp=g.esp+4;fop=0x51C;goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F52F9||c->Rip==(uintptr_t)gsp_mem_000F5355){
  pc=c->Rip==(uintptr_t)gsp_mem_000F52F9?0xF52F9:0xF5355;
  memcpy(&fip,(const void*)(uintptr_t)(c->Rsp+840),4);memcpy(&fdp,(const void*)(uintptr_t)(c->Rsp+844),4);
  uint32_t op;memcpy(&op,(const void*)(uintptr_t)(c->Rsp+848),4);fop=(uint16_t)op;
  if(fip==0x23ACA5)fdp=0x34611E;goto resolved;
 }
 if(c->Rip==(uintptr_t)gsp_mem_000F5366||c->Rip==(uintptr_t)gsp_mem_000F536A){pc=c->Rip==(uintptr_t)gsp_mem_000F5366?0xF5366:0xF536A;fip=0xF535C;fdp=g.esp+0x28;fop=0x144;goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F53D0||c->Rip==(uintptr_t)gsp_mem_000F53D4){pc=c->Rip==(uintptr_t)gsp_mem_000F53D0?0xF53D0:0xF53D4;fip=0xF53C8;fdp=*(const uint32_t*)(uintptr_t)(c->Rsp+844);fop=2;goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F53F5){pc=0xF53F5;if((int32_t)g.ecx>0){fip=0xF539E;fdp=*(const uint32_t*)(uintptr_t)(c->Rsp+844);fop=0x41;}else{fip=0xF53F2;fdp=g.eax+4;fop=0x40;}goto resolved;}
 if(c->Rip==(uintptr_t)gsp_mem_000F540C){pc=0xF540C;fip=0xF53F5;fdp=g.ebx-24;fop=0x15B;goto resolved;}


 GRID_FIRST_RESOLVE();
 GRID_SECOND_RESOLVE();
 return -1;
resolved:
 if(!owner || (uintptr_t)owner->poll_spills!=c->Rsp)return -2;
 *snapshot=*owner;
 snapshot->ax=g.eax;snapshot->cx=g.ecx;snapshot->dx=g.edx;snapshot->sp=g.esp;
 snapshot->bx=g.ebx;snapshot->si=g.esi;snapshot->di=g.edi;snapshot->bp=g.ebp;
 if(pc==0xF52F4||pc==0xF5350)snapshot->sp+=4;
 snapshot->flags=(g_eflags&~0x8D5u)|(c->EFlags&0x8D5u);snapshot->pc=pc;
 smt9_grid_materialize_entry_fp();
 recomp_fp_capture(&canonical);
 recomp_fp_load_extended((const unsigned char*)&c->FltSave,&live);
 if(live.control==recomp_fp_control_readout(canonical.control))live.control=canonical.control;
 live.instruction_pointer=fip;live.data_pointer=fdp;live.opcode=fop;
 live.code_selector=8;live.data_selector=0x10;
 live.mxcsr=canonical.mxcsr;memcpy(live.xmm,canonical.xmm,sizeof live.xmm);
 recomp_fp_save_extended(snapshot->fx,&live);
 return 1;
}

extern const unsigned char grid_poll_thread_fault[],grid_poll_pending_fault[];
extern uint32_t smt9_cmp32_flags(uint32_t, uint32_t);
extern const unsigned char gsp_poll_return_F5265[],gsp_poll_return_F5277[],gsp_poll_return_F5402[],gsp_poll_return_F5410[];
static int grid_poll_fault_materialize(EXCEPTION_POINTERS *exception)
{
    CONTEXT *original = exception->ContextRecord;
    EXCEPTION_RECORD *record = exception->ExceptionRecord;
    if (record->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        record->NumberParameters < 2 || record->ExceptionInformation[0] != 0 ||
        (original->Rip != (uintptr_t)grid_poll_thread_fault &&
         original->Rip != (uintptr_t)grid_poll_pending_fault)) return 0;

    CONTEXT walk = *original;
    NT_TIB *tib = (NT_TIB *)NtCurrentTeb();
    const uintptr_t low = (uintptr_t)tib->StackLimit;
    const uintptr_t high = (uintptr_t)tib->StackBase;
    unsigned depth;
    for (depth = 0; depth != 32; ++depth) {
        if (walk.Rip == (uintptr_t)gsp_poll_return_F5265 ||
            walk.Rip == (uintptr_t)gsp_poll_return_F5277 ||
            walk.Rip == (uintptr_t)gsp_poll_return_F5402 ||
            walk.Rip == (uintptr_t)gsp_poll_return_F5410) break;
        if (walk.Rsp < low || walk.Rsp > high - sizeof(uint64_t)) return -1;
        DWORD64 image = 0;
        PRUNTIME_FUNCTION entry = RtlLookupFunctionEntry(walk.Rip, &image, NULL);
        if (entry) {
            PVOID data;
            DWORD64 establisher;
            RtlVirtualUnwind(UNW_FLAG_NHANDLER, image, walk.Rip, entry,
                             &walk, &data, &establisher, NULL);
        } else {
            /* The Windows release polling helper uses the standard leaf unwind. */
            memcpy(&walk.Rip, (void *)(uintptr_t)walk.Rsp, sizeof walk.Rip);
            walk.Rsp += sizeof(uint64_t);
        }
    }
    if (depth == 32) return -1;

    GridFrame *frame = (GridFrame *)(uintptr_t)walk.R14;
    uintptr_t stack = (uintptr_t)walk.Rsp;
    if (stack < low || stack > high - 576 || !frame ||
        (uintptr_t)frame->poll_spills != stack) return -1;
    const unsigned char *spills = (const unsigned char *)stack;
    uint32_t target;
    memcpy(&target, spills + 568, sizeof target);
    if (target != (walk.Rip == (uintptr_t)gsp_poll_return_F5265 ? 0xF51C0u :
                   walk.Rip == (uintptr_t)gsp_poll_return_F5277 ? 0xF51B0u :
                   walk.Rip == (uintptr_t)gsp_poll_return_F5402 ? 0xF52B0u : 0xF52A1u)) return -1;
    if (!grid_poll_note_fault(frame, target)) return 2;

    GridFrame snapshot = *frame;
    memcpy(&snapshot.ax, spills + 544, 4);
    memcpy(&snapshot.cx, spills + 548, 4);
    snapshot.dx = (uint32_t)walk.R13;
    snapshot.pc = target;
    snapshot.bx = (uint32_t)walk.Rbx;
    snapshot.si = (uint32_t)walk.Rsi;
    snapshot.di = (uint32_t)walk.Rdi;
    snapshot.bp = (uint32_t)walk.Rbp;
    snapshot.sp = (uint32_t)walk.R12;
    /* The loop comparison completed before entering the poll. Restore
     * its arithmetic flags from the original operands, without a guest read. */
    uint32_t left, right;
    grid_boundary_operands(&snapshot, &left, &right);
    snapshot.flags = smt9_cmp32_flags(left, right);
    /* The original exception contains the continuously owned hardware x87;
     * the unwound context is only the source of nonvolatile integer registers. */
    memcpy(snapshot.fx, &original->FltSave, sizeof snapshot.fx);
    grid_fault_publish_native(&snapshot,1);
    return 1;
}

int grid_fault_materialize(EXCEPTION_POINTERS *exception){
 if(exception->ExceptionRecord->ExceptionCode!=EXCEPTION_ACCESS_VIOLATION && exception->ExceptionRecord->ExceptionCode!=STATUS_GUARD_PAGE_VIOLATION)return 0;
 /* Reject only RIPs outside both maintained MASM regions, before exact identity
  * lookup or owner reads. Unknown instructions inside retain the original path. */
 uintptr_t rip=(uintptr_t)exception->ContextRecord->Rip;
 if(rip-(uintptr_t)grid_native_code_begin >=
        (uintptr_t)grid_native_code_end-(uintptr_t)grid_native_code_begin &&
    rip-(uintptr_t)grid_poll_code_begin >=
        (uintptr_t)grid_poll_code_end-(uintptr_t)grid_poll_code_begin)return 0;
 int result=grid_poll_fault_materialize(exception);if(result)return result;
 GridFrame snapshot;result=grid_region_fault_snapshot(exception->ContextRecord,&snapshot);
 if(result==1)grid_fault_publish_native(&snapshot,0);
 return result;
}
