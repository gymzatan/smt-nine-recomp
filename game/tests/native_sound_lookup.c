#define RECOMP_GENERATED_CODE
#include "recomp_types.h"
#include "kernel/recomp_continuation.h"
#include <windows.h>
#include <assert.h>
#include <stdio.h>
#include <setjmp.h>
#include "sound_row_fault.h"
#include "nv2a/nv2a_mmio_hook.h"
#include "actual_mmio_decoder.c.inc"
RECOMP_TLS RecompGprState g_gpr;
RECOMP_TLS uint32_t g_ebp,g_seh_ebp,g_fs_base;
ptrdiff_t g_xbox_mem_offset;
static unsigned char *ram;
static int relocate_mapping;
static unsigned char *relocated_ram;
static int repeat_argument_fault, mmio_mode;
static unsigned mmio_reads, mmio_faults, materialized_prefixes;
static unsigned char *mmio_window;
static unsigned char original[1220];
static int capture, mutate, yields, save_at, saved_once, protect_second, cross_kind;
static int archive_apc_route;
static RecompGprState saved_gpr;
static unsigned char trace[262144];static size_t trace_size;
void baseline(void);void relative(void);void candidate(void);
static void append(const void *p,size_t n){assert(trace_size+n<=sizeof trace);memcpy(trace+trace_size,p,n);trace_size+=n;}
static RecompContLocal sound_frame_local(const RecompContFrame *frame, size_t index) {
    if (!frame->relative_locals)
        return frame->locals.absolute[index];
    const RecompContLocalOffset *local = frame->locals.relative + index;
    return (RecompContLocal){local->name, (unsigned char *)frame + local->offset, local->size};
}

static void append_sound_frame(void) {
    const RecompContFrame *frame = recomp_cont_current();
    assert(frame && frame->function == 0x1be1fcu && frame->local_count == 6);
    append(&frame->site, sizeof frame->site);
    for (size_t i = 0; i < frame->local_count; ++i) {
        const RecompContLocal local = sound_frame_local(frame, i);
        append(local.name, strlen(local.name) + 1);
        append(local.address, local.size);
    }
}
static int poll_active;
static void eager_poll(void);
void guest_cpu_yield(void){
 if(poll_active)eager_poll();
 if(recomp_cont_recovering(0x00ABC001u)){
  RecompContFrame recovered;
  uint64_t resume=recomp_cont_enter(&recovered,0x00ABC001u,NULL,0);
  assert(resume==0x500ABC001ULL);recomp_cont_leave(&recovered);
 }
 ++yields;
 if(relocate_mapping && yields==1){memcpy(relocated_ram,ram,0x800000);ram=relocated_ram;g_xbox_mem_offset=(ptrdiff_t)ram;}
 if (yields == 1 && repeat_argument_fault) {
     DWORD old;
     assert(VirtualProtect(ram + 0x10000, 4096, PAGE_NOACCESS, &old));
 }
 if (yields == 1 && mmio_mode == 1)
     eax = 0xfd0000ecu;
 if (yields == 1 && mmio_mode == 2)
     esp = 0xfd0001fcu;
 if((cross_kind==1 || cross_kind==3) && yields==1){uint32_t value=59;memcpy(ram+(cross_kind==1?0x529ffe:4),&value,4);eax=cross_kind==1?0x529fea:0xfffffff0u;DWORD old;assert(VirtualProtect(ram+(cross_kind==1?0x52a000:0),4096,PAGE_NOACCESS,&old));}

 if(protect_second && yields==1){DWORD old;assert(VirtualProtect(ram+0x529000,4096,PAGE_NOACCESS,&old));}
 if(capture){
  append(&g_gpr,sizeof g_gpr);
  append_sound_frame();
 }
 if(save_at==yields&&!saved_once){
  RecompContFrame *frame=recomp_cont_current();uint64_t site=frame->site;
  RecompContFrame nested;
  if(archive_apc_route){
   frame->site=0xA001BE209ULL;
   assert(!recomp_cont_enter(&nested,0x00ABC001u,NULL,0));
   recomp_cont_site(&nested,0x500ABC001ULL);
  }
  FILE *f=fopen("saved.cont","wb");assert(f);assert(recomp_cont_save(f));fclose(f);
  if(archive_apc_route)recomp_cont_leave(&nested);
  frame->site=site;saved_gpr=g_gpr;saved_once=1;
 }
 if(mutate&&yields==2)MEM32(esp+4)=MEM32(0x529428+20*3);
}
static void seed(unsigned arg,unsigned flags){memcpy(ram+0x529428,original,sizeof original);memset(&g_gpr,0,sizeof g_gpr);esp=0x10000;MEM32(esp+4)=arg;g_eflags=flags;eax=0x12345678;ecx=0xabcdef01;edx=0x77889900;yields=0;trace_size=0;assert(!recomp_cont_head);}
static unsigned char left[262144];static size_t left_n;static RecompGprState left_regs;static int left_yields;
static void take(void){memcpy(left,trace,trace_size);left_n=trace_size;left_regs=g_gpr;left_yields=yields;}
static void check(void){assert(left_n==trace_size&&!memcmp(left,trace,trace_size));assert(!memcmp(&left_regs,&g_gpr,sizeof g_gpr));assert(left_yields==yields);}
static void observe_original_fault(EXCEPTION_POINTERS *exception) {
    assert(exception->ExceptionRecord->ExceptionCode == EXCEPTION_ACCESS_VIOLATION);
    materialized_prefixes += smt9_sound_lookup_materialize_fault(exception->ContextRecord);
    append(&g_gpr, sizeof g_gpr);
    append_sound_frame();
}

static int fault_filter(EXCEPTION_POINTERS *exception) {
    observe_original_fault(exception);
    return EXCEPTION_EXECUTE_HANDLER;
}

static void fault_call(void(*fn)(void)){__try{fn();assert(0);}__except(fault_filter(GetExceptionInformation())){}recomp_cont_head=0;}
static void *retry_page;static unsigned retry_faults;
static LONG CALLBACK retry_fault(EXCEPTION_POINTERS *p){
 if(p->ExceptionRecord->ExceptionCode!=EXCEPTION_ACCESS_VIOLATION || p->ExceptionRecord->ExceptionInformation[1]<(uintptr_t)retry_page || p->ExceptionRecord->ExceptionInformation[1]>=(uintptr_t)retry_page+4096)return EXCEPTION_CONTINUE_SEARCH;
 observe_original_fault(p);
 uint32_t guest=(uint32_t)(p->ExceptionRecord->ExceptionInformation[1]-(uintptr_t)ram);append(&guest,4);append(&p->ContextRecord->MxCsr,4);
 if(cross_kind==1){assert(guest==0x52a000&&eax==0x529ffe&&ecx==0);}else if(cross_kind==2)assert(guest==0x11000&&esp==0x10ffa);else if (cross_kind == 3) assert(guest==4&&eax==4&&ecx==0&&(g_eflags&1u));
 else assert(cross_kind==4&&guest==0x10004&&eax==0x52943c&&ecx==1);
 DWORD old;assert(VirtualProtect(retry_page,4096,PAGE_READWRITE,&old));++retry_faults;return EXCEPTION_CONTINUE_EXECUTION;
}
static void verify_cross_page_retry(void){
 void*handler=AddVectoredExceptionHandler(1,retry_fault);assert(handler);
 for(unsigned kind=1;kind<=3;kind++)for(unsigned side=0;side<2;side++){
  seed(kind==2?0:59,0xa95);cross_kind=kind;retry_faults=0;retry_page=ram+(kind==1?0x52a000:kind==2?0x11000:0);
  if(kind==2){esp=0x10ffa;uint32_t zero=0;memcpy(ram+0x10ffe,&zero,4);DWORD old;assert(VirtualProtect(retry_page,4096,PAGE_NOACCESS,&old));}
  (side?candidate:baseline)();assert(retry_faults==1);assert(!recomp_cont_head);cross_kind=0;if(!side)take();else check();
 }
 assert(RemoveVectoredExceptionHandler(handler));puts("PASS cross-page/wrapped DWORD table/argument single-instruction retry and full fault state");
}
static uint64_t device_read(void *device, uint32_t offset, unsigned size) {
    assert(device == mmio_window && size == 4);
    assert(offset == (mmio_mode == 1 ? 0x100u : 0x200u));
    ++mmio_reads;
    return mmio_mode == 1 ? 59u : 1u;
}

static void device_write(void *device, uint32_t offset, uint64_t value, unsigned size) {
    abort();
}

static LONG CALLBACK decode_original_mmio(EXCEPTION_POINTERS *exception) {
    if (exception->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION)
        return EXCEPTION_CONTINUE_SEARCH;
    uintptr_t address = exception->ExceptionRecord->ExceptionInformation[1];
    if (address < (uintptr_t)mmio_window || address >= (uintptr_t)mmio_window + 65536)
        return EXCEPTION_CONTINUE_SEARCH;

    /* Use the same projection as the production VEH before observing state. */
    observe_original_fault(exception);
    append(&exception->ContextRecord->MxCsr, sizeof exception->ContextRecord->MxCsr);
    DWORD64 previous_pc = exception->ContextRecord->Rip;
    uint32_t offset = (uint32_t)(address - (uintptr_t)ram) - 0xfd000000u;
    assert(xbox_mmio_decode(exception->ContextRecord, offset, 0, mmio_window,
                            device_read, device_write));
    assert(exception->ContextRecord->Rip > previous_pc);
    ++mmio_faults;
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void verify_repeat_argument_and_device_skip(void) {
    for (unsigned side = 0; side < 2; ++side) {
        seed(59, 0xa95);
        repeat_argument_fault = 1;
        fault_call(side ? candidate : baseline);
        repeat_argument_fault = 0;
        DWORD old;
        assert(VirtualProtect(ram + 0x10000, 4096, PAGE_READWRITE, &old));
        if (!side) take(); else check();
    }

    void *handler = AddVectoredExceptionHandler(1, retry_fault);
    assert(handler);
    for (unsigned side = 0; side < 2; ++side) {
        seed(59, 0xa95);
        cross_kind = 4;
        repeat_argument_fault = 1;
        retry_page = ram + 0x10000;
        retry_faults = 0;
        (side ? candidate : baseline)();
        assert(retry_faults == 1);
        repeat_argument_fault = 0;
        cross_kind = 0;
        if (!side) take(); else check();
    }
    assert(RemoveVectoredExceptionHandler(handler));

    mmio_window = VirtualAlloc(ram + 0xfd000000ull, 65536,
                              MEM_RESERVE | MEM_COMMIT, PAGE_NOACCESS);
    assert(mmio_window == ram + 0xfd000000ull);
    handler = AddVectoredExceptionHandler(1, decode_original_mmio);
    assert(handler);
    for (int kind = 1; kind <= 2; ++kind) {
        for (unsigned side = 0; side < 2; ++side) {
            seed(59, 0xa95);
            mmio_mode = kind;
            mmio_reads = mmio_faults = 0;
            (side ? candidate : baseline)();
            assert(mmio_reads == 1 && mmio_faults == 1);
            mmio_mode = 0;
            if (!side) take(); else check();
        }
    }
    assert(RemoveVectoredExceptionHandler(handler));
    assert(VirtualFree(mmio_window, 0, MEM_RELEASE));
    assert(materialized_prefixes >= 6);
    puts("PASS repeat argument faults/retry and actual MMIO decoder: table/argument MOV skip once");
}

static void mapping_test(void) {
 unsigned char *initial=ram;relocated_ram=VirtualAlloc(0,0x800000,MEM_COMMIT|MEM_RESERVE,PAGE_READWRITE);assert(relocated_ram);
 unsigned char *expected=malloc(0x800000);assert(expected);
 for(unsigned side=0;side<2;side++) {
  ram=initial;g_xbox_mem_offset=(ptrdiff_t)ram;seed(51,0xa95);relocate_mapping=1;
  (side?candidate:baseline)();relocate_mapping=0;assert(ram==relocated_ram && !recomp_cont_head);
  if(!side){take();memcpy(expected,ram,0x800000);}else {check();assert(!memcmp(expected,ram,0x800000));}
 }
 ram=initial;g_xbox_mem_offset=(ptrdiff_t)ram;free(expected);VirtualFree(relocated_ram,0,MEM_RELEASE);
 puts("PASS current mapping reloaded after original yield with full8MiBRAM and archived state");
}

#include "sound_scan_poll_checks.inc"
int main(void){ram=VirtualAlloc(0,0x800000,MEM_COMMIT|MEM_RESERVE,PAGE_READWRITE);assert(ram);g_xbox_mem_offset=(ptrdiff_t)ram;FILE *f=fopen("table.bin","rb");assert(f&&fread(original,sizeof original,1,f)==1);fclose(f);
#ifdef SMT9_SCAN_RELEASE_TEST
 verify_row_transition();
 verify_pending_apc_after_late_row_fault();
 verify_scan_thread_observation();
 return 0;
#endif
 const unsigned miss_counts[] = {0, 1, 59};
 for (unsigned i = 0; i < sizeof miss_counts / sizeof miss_counts[0]; ++i) {
     seed(miss_counts[i], 0xa95);
     candidate();
     assert(yields == (int)miss_counts[i]);
     assert(eax == 0x529428u + miss_counts[i] * 20u);
     assert(!recomp_cont_head);
 }
 puts("PASS zero, one and multiple misses retain their original yields");
 void(*variants[])(void)={relative,candidate};capture=1;
 for(unsigned v=0;v<2;v++)for(unsigned m=0;m<2;m++)for(unsigned i=0;i<64;i++)for(unsigned flag=0;flag<4096;flag+=17){unsigned arg=i<60?*(unsigned*)(original+i*20):(i==60?0x7fffffff:i==61?0xffffffff:i==62?0x80000000:14);mutate=m;seed(arg,flag);baseline();take();seed(arg,flag);variants[v]();check();}
 puts("PASS original table/misses/flags/yield traces and argument mutation");
 mutate=0;
 for(unsigned sitekind=0;sitekind<2;sitekind++){
  archive_apc_route=(int)sitekind;save_at=3;saved_once=0;seed(59,0xa95);baseline();save_at=0;
  for(unsigned v=0;v<2;v++)for(unsigned side=0;side<2;side++){
   f=fopen("saved.cont","rb");assert(f&&recomp_cont_load(f));fclose(f);g_gpr=saved_gpr;
   yields=0;trace_size=0;(side?variants[v]:baseline)();if(!side)take();else check();
  }
 }
 archive_apc_route=0;
 puts("PASS original saved archive cross-read at scan2 and APC-resume10 routes");
 saved_once=0;save_at=3;seed(59,0xa95);candidate();save_at=0;
 for(unsigned side=0;side<2;side++){
  f=fopen("saved.cont","rb");assert(f&&recomp_cont_load(f));fclose(f);g_gpr=saved_gpr;
  yields=0;trace_size=0;(side?candidate:baseline)();if(!side)take();else check();
 }
 puts("PASS candidate archive writer to original/current row reader at same scan resume");

 for(unsigned kind=0;kind<2;kind++)for(unsigned v=0;v<2;v++)for(unsigned side=0;side<2;side++){
  seed(59,0xa95);DWORD old;void *page=ram+(kind?0x10000:0x529000);assert(VirtualProtect(page,4096,PAGE_NOACCESS,&old));fault_call(side?variants[v]:baseline);assert(VirtualProtect(page,4096,old,&old));if(!side)take();else check();
 }
 puts("PASS actual read faults retain guest regs and continuation site");
 for(unsigned side=0;side<2;side++){
  seed(59,0xa95);protect_second=1;DWORD old;fault_call(side?candidate:baseline);protect_second=0;
  assert(VirtualProtect(ram+0x529000,4096,PAGE_READWRITE,&old));
  assert(eax==0x52943c && ecx==MEM32(0x529428));if(!side)take();else check();
 }
 puts("PASS second-row ADD-before-table-read actualAV fullGPR/sixlocals/site equality");

 verify_cross_page_retry();
 verify_repeat_argument_and_device_skip();
 mapping_test();
 verify_protected_poll_reads();
 verify_poll_stage_delegation();
 verify_pending_apc_after_late_row_fault();
 verify_scan_thread_observation();
 return 0;}
