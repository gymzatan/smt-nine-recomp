static unsigned char *memory,*initial,*expected_ram;
static const size_t ram_bytes=4194304;
static int timing_mode,resume_mode,yield_count,fault_snapshot_mode;
static jmp_buf restart;
static FILE *resume_file;
typedef struct Snap {
 RecompFpuState fp;RecompGprState regs;uint32_t ebp_value,seh;
 double stack[8];uint8_t raw[8][10],dirty;unsigned mxcsr;
 uint64_t ram,locals,site;
} Snap;
static Snap trace_rows[16];
static uint64_t hash_bytes(const void *data,size_t size) {
 const unsigned char *p=data;uint64_t h=1469598103934665603ULL;
 while(size--)h=(h^*p++)*1099511628211ULL;return h;
}
static void snapshot(Snap *s,int at_yield) {
 memset(s,0,sizeof *s);s->regs=g_gpr;s->ebp_value=g_ebp;s->seh=g_seh_ebp;s->dirty=g_fp_alias_dirty;s->mxcsr=_mm_getcsr();
 memcpy(s->stack,g_fp_stack,sizeof s->stack);memcpy(s->raw,g_fp_raw,sizeof s->raw);
 recomp_fp_capture(&s->fp);s->ram=fault_snapshot_mode?0:hash_bytes(memory,ram_bytes);
 if(at_yield){RecompContFrame *f=recomp_cont_current();assert(f && f->function==0x002C6EABu && f->local_count==6);s->site=f->site;
  for(size_t i=0;i<f->local_count;i++){RecompContLocal l=f->locals.absolute[i];s->locals=s->locals*1099511628211ULL^hash_bytes(l.name,strlen(l.name))^hash_bytes(l.address,l.size);}
 }
}
void guest_cpu_yield(void) {
 if(timing_mode)return;
 assert(yield_count<16);snapshot(&trace_rows[yield_count++],1);
 if(resume_mode && yield_count==1){
  resume_file=tmpfile();assert(resume_file && recomp_cont_snapshot_ready() && recomp_cont_save(resume_file));
  if(resume_mode==2){uint64_t site;assert(!fseek(resume_file,14,SEEK_SET));assert(fread(&site,8,1,resume_file)==1);site|=UINT64_C(8)<<32;assert(!fseek(resume_file,14,SEEK_SET));assert(fwrite(&site,8,1,resume_file)==1);}
  rewind(resume_file);recomp_cont_discard_root();longjmp(restart,1);
 }
}
static void prepare(unsigned flags) {
 recomp_cont_discard_root();memcpy(memory,initial,ram_bytes);restore_input();
 g_esp=0x100000;g_ecx=0x10000;g_edx=0x200000;
 g_eax=flags*0x1367u;g_eflags=(flags*0x145u)^0xa53u;
 MEM32(g_ecx)=flags&32?0:flags*0x9182a361u;
 MEM32(g_ecx+4)=(flags%3==0)?(uint32_t)-3:(flags%3==1?1:32);
 MEM32(g_ecx+8)=0x300000;MEM32(0x300000)=flags&32?0:flags*0xa839ab31u;
 MEM16(0x200000)=(uint16_t)(flags%15+1);
 if(flags&32)MEM16(0x200002)=0;
 yield_count=0;memset(trace_rows,0,sizeof trace_rows);resume_file=NULL;
}
static void call_leaf(void (*leaf)(void)) {
 if(setjmp(restart)==0)leaf();
 else {assert(resume_file);if(resume_mode==2){assert(!recomp_cont_load(resume_file));fclose(resume_file);resume_file=NULL;return;}assert(recomp_cont_load(resume_file));fclose(resume_file);resume_file=NULL;leaf();}
 assert(!recomp_cont_active());
}
static Snap fault_snap;
static int observe_fault(unsigned code) {assert(code==EXCEPTION_ACCESS_VIOLATION);snapshot(&fault_snap,1);return EXCEPTION_EXECUTE_HANDLER;}
static void call_fault(void(*leaf)(void)) {__try {leaf();assert(0);} __except(observe_fault(GetExceptionCode())) {}}
int main(int argc,char **argv) {
 assert(argc==3);memory=VirtualAlloc(NULL,ram_bytes,MEM_COMMIT|MEM_RESERVE,PAGE_READWRITE);initial=calloc(1,ram_bytes);expected_ram=calloc(1,ram_bytes);assert(memory&&initial&&expected_ram);
 for(unsigned i=0x200000;i<0x220000;i+=2)*(uint16_t *)(initial+i)=0x121;
 g_xbox_mem_offset=(ptrdiff_t)memory;
 if(!strcmp(argv[2],"fault")) {
  Snap expected;fault_snapshot_mode=1;
  for(int side=0;side<2;side++) {
   prepare(5);g_edx=0x200ffe;MEM16(g_edx)=5;MEM32(g_ecx)=0;
   DWORD old,unused;assert(VirtualProtect(memory+0x201000,4096,PAGE_NOACCESS,&old));
   call_fault(side?candidate_leaf:original_leaf);
   assert(VirtualProtect(memory+0x201000,4096,old,&unused));
   if(!side)expected=fault_snap;else assert(!memcmp(&expected,&fault_snap,sizeof expected));
   recomp_cont_discard_root();
  }
  puts("Original Windows access fault: GPR/FPU/raw/dirty/flags and all6 canonical locals identical");return 0;
 }
 if(!strcmp(argv[2],"correctness")){
  for(unsigned flags=0;flags<64;flags++)for(unsigned mode=0;mode<3;mode++){
   Snap expected[16],final_expected,final_actual;resume_mode=mode;
   prepare(flags);call_leaf(original_leaf);int count=yield_count;memcpy(expected,trace_rows,sizeof expected);snapshot(&final_expected,0);memcpy(expected_ram,memory,ram_bytes);
   prepare(flags);call_leaf(candidate_leaf);snapshot(&final_actual,0);
   assert(count==yield_count && !memcmp(expected,trace_rows,sizeof expected));
   assert(!memcmp(&final_expected,&final_actual,sizeof final_actual) && !memcmp(expected_ram,memory,ram_bytes));
   printf("flags=%u resume=%u yields=%d RAM4MiB/GPR/EBP/SEH/FPU/MMX/XMM/raw/dirty/MXCSR/locals identical %s\n",flags,mode,count,mode==2?"negative_A_leaf_rejected":"completed");fflush(stdout);
  }
  puts("ALL FULL LEAF AND ORIGINAL CONTINUATION ENTRY CASES PASS");return 0;
 }
 assert(0);return 1;
}
