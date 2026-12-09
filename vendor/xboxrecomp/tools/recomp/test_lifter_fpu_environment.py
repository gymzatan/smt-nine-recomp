"""Execute CRT x87 save/call/restore semantics and architectural state images."""
from pathlib import Path
from .disasm import Instruction,Operand
from .lifter import Lifter
from .translator import FP_STACK_MACROS
from .test_lifter_pushal import _build_and_run
HEADER=Path(__file__).resolve().parents[4]/'config/recomp_types.h'
PRELUDE=f'#include "{HEADER.as_posix()}"\n'+r'''
RECOMP_TLS double g_fp_stack[8];
RECOMP_TLS int g_fp_top,g_fp_cmp;
RECOMP_TLS uint16_t g_fp_control_word,g_fp_cc,g_fp_status_word;
RECOMP_TLS uint8_t recomp_fp_live_tags[8]={3,3,3,3,3,3,3,3};
RECOMP_TLS RecompFpMetadata g_fp_metadata;
RECOMP_TLS uint32_t g_mxcsr;
RECOMP_TLS uint8_t g_fp_raw[8][10];
RECOMP_TLS uint8_t g_fp_alias_dirty;
RECOMP_TLS RecompMmx g_mm0,g_mm1,g_mm2,g_mm3,g_mm4,g_mm5,g_mm6,g_mm7;
RECOMP_TLS RecompXmm g_xmm0,g_xmm1,g_xmm2,g_xmm3,g_xmm4,g_xmm5,g_xmm6,g_xmm7;
ptrdiff_t g_xbox_mem_offset;
'''
def emit(m,raw=''):
    insn=Instruction(0x239c19,len(bytes.fromhex(raw)) or 2,m,'[ecx + 8]',raw)
    insn.operands=[Operand(type='mem',mem_base='ecx',mem_disp=8,mem_size=4)]
    lifter=Lifter();lifter.architectural_flags=True
    return '\n'.join(lifter.lift_instruction(insn))

def test_trigonometric_c2_range_and_crt_remainder_completion():
    source=PRELUDE+'RECOMP_TLS RecompGprState g_gpr;\n#define eax g_eax\n'+'\n'.join(FP_STACK_MACROS)+'\n'
    for mnemonic in ('fsin','fcos','fsincos','fptan','fprem','fprem1'):
        instruction=Instruction(0x23ac9b,2,mnemonic,'','')
        source+='static void run_'+mnemonic+'(void) {\n'+'\n'.join(Lifter().lift_instruction(instruction))+'\n}\n'
    lifter=Lifter();lifter.architectural_flags=True
    status=Instruction(0x23ac9d,2,'fnstsw','ax','dfe0')
    status.operands=[Operand(type='reg',reg='ax')]
    for mnemonic,instruction in [('fnstsw',status),('sahf',Instruction(0x23ac9f,1,'sahf','','9e'))]:
        source+='static void run_'+mnemonic+'(void) {\n'+'\n'.join(lifter.lift_instruction(instruction))+'\n}\n'
    source+=r'''
int main(void) {
 void (*trig[])(void)={run_fsin,run_fcos,run_fsincos,run_fptan};
 const double inputs[]={0.0,-0.0,0.7853981633974483,-0.7853981633974483,100.0};
 const uint16_t previous[]={0,0x600,0x4500,0x4700};
 for(unsigned op=0;op<4;op++) for(unsigned i=0;i<5;i++) for(unsigned c=0;c<4;c++) {
  recomp_fp_reset();g_fp_top=6;g_fp_control_word=0x27f;
  fp_top()=inputs[i];g_fp_cc=previous[c];trig[op]();
  if(g_fp_cc&0x400u)return 1;
  if(g_fp_top!=(op<2?6:5))return 2;
  double sine=sin(inputs[i]),cosine=cos(inputs[i]);
  if(op==0 && fp_top()!=sine)return 3;
  if(op==1 && fp_top()!=cosine)return 4;
  if(op==2 && (fp_top()!=cosine || fp_st1()!=sine))return 5;
  if(op==3 && (fp_top()!=1.0 || fp_st1()!=tan(inputs[i])))return 6;
 }
 const double large[]={0x1p63,-0x1p63,0x1p100,-0x1p100};
 for(unsigned op=0;op<4;op++) for(unsigned i=0;i<4;i++) {
  unsigned char raw[10];recomp_fp_reset();g_fp_top=7;
  recomp_fp80_store(raw,large[i]);raw[0]|=1u;
  recomp_fp_push_raw(&g_fp_top,raw);g_fp_cc=0;
  unsigned top=g_fp_top;double value=fp_top();uint16_t tag=recomp_fp_tags_get_word();
  uint8_t dirty=g_fp_alias_dirty;
  trig[op]();
  if(!(g_fp_cc&0x400u)||g_fp_top!=top||fp_top()!=value)return 7;
  if(g_fp_alias_dirty!=dirty||recomp_fp_tags_get_word()!=tag||memcmp(g_fp_raw[top],raw,10))return 8;
 }
 /* Captured battle state at the CRT's FPREM1/FNSTSW/SAHF/JP back edge. */
 void (*reduction[])(void)={run_fprem,run_fprem1};
 for(unsigned op=0;op<2;op++) {
  recomp_fp_reset();g_fp_top=6;g_fp_control_word=0x27f;
  fp_top()=-0.7071067769704655;fp_st1()=1.4488038916154245e19;g_fp_cc=0x600;
  unsigned iterations;
  for(iterations=0;iterations<4;iterations++) {
   reduction[op]();
   run_fnstsw();run_sahf();
   if(!(g_eflags&0x4u))break;
  }
  if(iterations!=0||g_fp_top!=6||fp_top()!=-0.7071067769704655)return 9;
 }
 return 0;
}
'''
    run=_build_and_run(source);assert run.returncode==0,('TRIG_C2_EXIT',run.returncode,run.stdout,run.stderr)

def test_original_crt_save_call_restore_and_image_layout():
    source=PRELUDE+'\n'.join(FP_STACK_MACROS)+r'''
int main(void) {
 unsigned char memory[256];uint32_t ecx=1;g_xbox_mem_offset=(ptrdiff_t)memory;
 recomp_fp_reset();g_fp_control_word=0x127f;g_fp_top=5;
 g_fp_cc=0x4500;g_fp_status_word=0x82a1;recomp_fp_tags_set_word(0xffff);
 fp_push(1.0);fp_push(-0.0);fp_push(3.25);
 g_fp_opcode=0x6db;g_fp_instruction_pointer=0x12345678;g_fp_data_pointer=0x87654321;
 g_fp_code_selector=8;g_fp_data_selector=0x10;g_mxcsr=0x5f80;g_xmm0.u[0]=0x123abc;
 unsigned top=g_fp_top;uint16_t status=recomp_fp_status();
''' +emit('fnsave','dd7108')+r'''
 unsigned char *image=memory+9;
 if(recomp_fp_get16(image)!=0x127f || recomp_fp_get16(image+4)!=status)return 1;
 if(recomp_fp_get32(image+12)!=0x12345678||recomp_fp_get16(image+18)!=0x6db)return 2;
 if(recomp_fp80_load(image+28)!=3.25 || !signbit(recomp_fp80_load(image+38)))return 3;
 if(recomp_fp_tags_get_word()!=0xffff||g_fp_top||g_fp_control_word!=0x37f||recomp_fp_status())return 4;
 fp_push(99);g_fp_control_word=0x777;g_fp_cc=0;
''' +emit('frstor','dd6108')+r'''
 if(g_fp_top!=top||fp_top()!=3.25||fp_st(2)!=1.0||!signbit(fp_st(1)))return 5;
 if(g_fp_control_word!=0x127f||recomp_fp_status()!=status||g_fp_cmp!=2)return 6;
 if(g_fp_instruction_pointer!=0x12345678||g_fp_data_pointer!=0x87654321)return 7;
 if(g_xmm0.u[0]!=0x123abc||g_mxcsr!=0x5f80)return 8;
 if(((recomp_fp_tags_get_word()>>((top+1)*2))&3u)!=1)return 9;
 fp_pop();if(((recomp_fp_tags_get_word()>>(top*2))&3u)!=3)return 10;
 return 0;
}
'''
    run=_build_and_run(source);assert run.returncode==0,(run.returncode,run.stdout,run.stderr)

def test_control_word_readout_in_crt_and_guest_state_images():
    source=PRELUDE+'''
static void store_control(uint32_t ecx) {
'''+emit('fnstcw','d97808')+'''
}
static void load_control(uint32_t ecx) {
'''+emit('fldcw','d96808')+'''
}
int main(void) {
    uint16_t guest[8]={0};
    unsigned char image[512];
    const uint16_t inputs[]={0x023f,0xffff,0xe080,0x0a12};
    const uint16_t expected[]={0x027f,0x1f7f,0x0040,0x0a52};
    g_xbox_mem_offset=(ptrdiff_t)guest;
    for(unsigned i=0;i<sizeof inputs/sizeof inputs[0];i++) {
        recomp_fp_reset();
        guest[4]=inputs[i];
        load_control(0);
        store_control(0);
        if(guest[4]!=expected[i])return 1;
        /* A restored checkpoint can supply a raw CW directly. */
        g_fp_control_word=inputs[i];
        recomp_fxsave(image);
        if(recomp_fp_get16(image)!=expected[i])return 2;
        for(int narrow=0;narrow<=1;narrow++) {
            g_fp_control_word=inputs[i];
            recomp_fnstenv(image,narrow);
            if(recomp_fp_get16(image)!=expected[i])return 3;
            recomp_fldenv(image,narrow);
            recomp_fnsave(image,narrow);
            if(recomp_fp_get16(image)!=expected[i])return 4;
            recomp_frstor(image,narrow);
            store_control(0);
            if(guest[4]!=expected[i])return 5;
        }
    }
    return 0;
}
'''
    run=_build_and_run(source)
    assert run.returncode==0,(run.returncode,run.stdout,run.stderr)

def test_extended_context_and_binary80_values():
    source=PRELUDE+r'''
int main(void) {
 unsigned char p[513];RecompFpuState s={0},r={0};unsigned char b[10];
 const uint64_t cases[]={0,0x8000000000000000ULL,0x3ff0000000000000ULL,
 0xbff0000000000000ULL,1,0xfffffffffffffULL,0x10000000000000ULL,
 0x7fefffffffffffffULL,0x7ff0000000000000ULL,0xfff0000000000000ULL,0x7ff8123456789abcULL};
 for(unsigned i=0;i<sizeof cases/sizeof *cases;i++) {
  double v,w;uint64_t actual;memcpy(&v,cases+i,8);recomp_fp80_store(b,v);w=recomp_fp80_load(b);memcpy(&actual,&w,8);
  if(actual!=cases[i])return 1;
 }
 recomp_fp80_store(b,1.0);if(recomp_fp_get16(b+8)!=0x3fff||b[7]!=0x80)return 2;
 s.control=0x27f;s.status=0x2800;s.tag=0xffff;s.opcode=0x123;
 s.instruction_pointer=0xfeedbeef;s.data_pointer=0x12345678;s.code_selector=8;s.data_selector=16;s.mxcsr=0x3f80;
 s.stack[5]=2.5;s.stack[6]=-0.0;s.tag&=~(15u<<10);s.xmm[7][15]=0xab;
 recomp_fp_save_extended(p+1,&s);recomp_fp_load_extended(p+1,&r);
 if(p[5]!=0x60||recomp_fp_get32(p+25)!=0x3f80||recomp_fp_get32(p+29)!=0xffbf)return 3;
 if(r.stack[5]!=2.5||!signbit(r.stack[6])||r.xmm[7][15]!=0xab||r.mxcsr!=s.mxcsr)return 4;
 if(r.instruction_pointer!=s.instruction_pointer||r.data_pointer!=s.data_pointer||r.status!=s.status)return 5;
 if(((r.tag>>12)&3u)!=1 || ((r.tag>>10)&3u)!=0 || (r.tag&3u)!=3)return 6;
 recomp_fp_save_legacy(p,&s,1);recomp_fp_load_legacy(p,&r,1);
 if(r.instruction_pointer!=0xbeef||r.data_pointer!=0x5678||r.stack[5]!=2.5)return 7;
 return 0;
}
'''
    run=_build_and_run(source);assert run.returncode==0,(run.returncode,run.stdout,run.stderr)

def test_environment_control_and_unsupported_are_explicit():
    for m in ('fnsave','frstor','fnstenv','fldenv','fxsave','fxrstor'):
        output=emit(m,'66dd7108')
        assert f'recomp_{m}(' in output
        if m not in ('fxsave','fxrstor'):assert ', 1)' in output
    unknown=Lifter().lift_instruction(Instruction(0x1234,2,'fbstp','','df30'))
    assert any('RECOMP_UNIMPL' in line for line in unknown)
    assert 'recomp_fp_reset()' in '\n'.join(Lifter().lift_instruction(Instruction(0,2,'fninit','','dbe3')))
    assert '~0x80ffu' in '\n'.join(Lifter().lift_instruction(Instruction(0,2,'fnclex','','dbe2')))
def test_movie_packed_lane_order_wraparound_and_full_shift_count():
    source='#define RECOMP_GENERATED_CODE 1\n'+PRELUDE+r"""
int main(void) {
    RecompMmx a,b;
    a.q=UINT64_C(0xFFFF7FFF0001FFFF);
    b.q=UINT64_C(0x0001000100020001);
    if(MMX_PADDW(a,b).q!=UINT64_C(0x0000800000030000))return 1;
    a.q=UINT64_C(0x80000000FFFFFFFF);b.q=UINT64_C(0x8000000000000001);
    if(MMX_PADDD(a,b).q!=0)return 2;
    a.q=UINT64_C(0xAABBCCDD44332211);b.q=UINT64_C(0x0102030488776655);
    if(MMX_PUNPCKLBW(a,b).q!=UINT64_C(0x8844773366225511))return 3;
    a.q=UINT64_C(0x800000007FFFFFFF);
    if(MMX_PSRAD(a,0).q!=a.q || MMX_PSRAD(a,1).q!=UINT64_C(0xC00000003FFFFFFF))return 4;
    const uint64_t shifts[]={31,32,63,64,UINT64_C(1)<<32,UINT64_MAX};
    for(unsigned i=0;i<sizeof(shifts)/sizeof(shifts[0]);i++)
        if(MMX_PSRAD(a,shifts[i]).q!=UINT64_C(0xFFFFFFFF00000000))return 5;
    if(MMX_PSLLD(a,1).q!=UINT64_C(0x00000000FFFFFFFE) ||
       MMX_PSRLD(a,1).q!=UINT64_C(0x400000003FFFFFFF) ||
       MMX_PSRLW(a,15).q!=UINT64_C(0x0001000000000001))return 6;
    for(unsigned i=1;i<sizeof(shifts)/sizeof(shifts[0]);i++)
        if(MMX_PSLLD(a,shifts[i]).q || MMX_PSRLD(a,shifts[i]).q || MMX_PSRLW(a,shifts[i]).q)return 7;
    a.q=UINT64_C(0xAABBCCDD44332211);b.q=UINT64_C(0x0102030488776655);
    if(MMX_PUNPCKHBW(a,b).q!=UINT64_C(0x01AA02BB03CC04DD))return 8;
    if(MMX_PUNPCKLWD(a,b).q!=UINT64_C(0x8877443366552211))return 12;
    if(MMX_PUNPCKHWD(a,b).q!=UINT64_C(0x0102AABB0304CCDD))return 13;
    a.q=UINT64_C(0x010000FFFFFE0000);b.q=UINT64_C(0x00017FFF8000007F);
    if(MMX_PACKUSWB(a,b).q!=UINT64_C(0x01FF007FFFFF0000))return 9;
    a.q=UINT64_C(0x00010000FFFFFFFF);b.q=UINT64_C(0xFFFF000000000002);
    if(MMX_PACKSSDW(a,b).q!=UINT64_C(0x800000027FFFFFFF))return 10;
    if(MMX_PSUBD(a,b).q!=UINT64_C(0x00020000FFFFFFFD))return 11;
    a.q=UINT64_C(0xFFAA00CC80400102);b.q=UINT64_C(0x00AA004580410000);
    if(MMX_PAVGB(a,b).q!=UINT64_C(0x80AA008980410101))return 14;
    if(MMX_PCMPEQB(a,b).q!=UINT64_C(0x00FFFF00FF000000))return 15;
    a.q=UINT64_C(0xFFFE000380008000);b.q=UINT64_C(0x0004FFFB80008000);
    if(MMX_PMADDWD(a,b).q!=UINT64_C(0xFFFFFFE980000000))return 16;
    return 0;
}
"""
    run=_build_and_run(source)
    assert run.returncode==0,(run.returncode,run.stdout,run.stderr)

def test_mmx_mixed_image_changes_only_destination_register():
    insn=Instruction(0x10000,3,'pxor','mm0, mm0','0fefc0')
    insn.operands=[Operand(type='reg',reg='mm0'),Operand(type='reg',reg='mm0')]
    operation='\n'.join(Lifter().lift_instruction(insn))
    source='#define RECOMP_GENERATED_CODE 1\n'+PRELUDE+r"""
int main(void) {
 unsigned char image[512],saved[512];RecompFpuState state={0};
 state.control=0x37f;state.mxcsr=0x1f80;state.tag=0;
 for(unsigned i=0;i<8;i++) {state.stack[i]=1.25+i;recomp_fp80_store(state.raw[i],state.stack[i]);}
 /* Preserve an extended low significand bit that the double view cannot hold. */
 state.raw[3][0]=1;
 recomp_fp_save_extended(image,&state);recomp_fp_load_extended(image,&state);
 recomp_fp_save_extended(saved,&state);
 if(memcmp(image,saved,512))return 1;
 recomp_fp_restore(&state,1);
"""+operation+r"""
 recomp_fxsave(saved);
 if(recomp_fp_get16(saved+40)!=0xffffu)return 2;
 uint64_t result;memcpy(&result,saved+32,8);if(result!=0)return 3;
 for(unsigned i=1;i<8;i++)if(memcmp(image+32+16*i,saved+32+16*i,10))return 4;
 if(recomp_fp_tags_get_word())return 5;
 recomp_fp_restore(&state,1);
"""+operation+r"""
 recomp_fnsave(saved,0);recomp_frstor(saved,0);recomp_fnsave(image,0);
 if(memcmp(image,saved,108))return 6;
"""+'\n'.join(Lifter().lift_instruction(Instruction(0,2,'emms','','0f77')))+r"""
 if(recomp_fp_tags_get_word()!=0xffff)return 7;
 /* Same-value arithmetic must retire a precise raw80 load, not compare doubles. */
 unsigned char precise[10],canonical[10],observed[10];
 recomp_fp80_store(precise,1.0);precise[0]=1;
 recomp_fp_push_raw(&g_fp_top,precise);unsigned original=g_fp_top;
 recomp_fp_commit(original);
 if(!(g_fp_alias_dirty&(1u<<original))||memcmp(g_fp_raw[original],precise,10))return 8;
 recomp_fp_copy((original+1)&7u,original);recomp_fp_exchange(original,(original+2)&7u);
 /* Reset changes tags, not the pending values; sync must not reclassify tags. */
 recomp_fp_reset();recomp_fp_store_raw(observed,(original+2)&7u);
 recomp_fp80_store(canonical,1.0);
 if(memcmp(observed,canonical,10)||recomp_fp_tags_get_word()!=0xffff)return 9;
 recomp_mmx_enter();
 if(g_fp_alias_dirty||memcmp(g_fp_raw[(original+1)&7u],canonical,10))return 10;
 /* Many writes to one slot defer every raw80 conversion until this observer. */
 unsigned char retained[10];memcpy(retained,g_fp_raw[original],10);
 for(unsigned i=0;i<256;i++){g_fp_stack[original]=(double)i+0.5;recomp_fp_commit(original);}
 if(memcmp(retained,g_fp_raw[original],10)||g_fp_alias_dirty!=(1u<<original))return 11;
 recomp_fp_store_raw(observed,original);recomp_fp80_store(canonical,255.5);
 if(g_fp_alias_dirty||memcmp(observed,canonical,10))return 12;
 return 0;
}
"""
    run=_build_and_run(source, msvc_x64_asm=HEADER.parents[1]/'game/src/native_fp_alias.asm')
    assert run.returncode==0,(run.returncode,run.stdout,run.stderr)

def test_continuous_mmx_keeps_mixed_raw_images_without_reloading_aliases():
    counted='#define RECOMP_GENERATED_CODE 1\n#include "kernel/recomp_fpu_state.h"\n'+r'''
static unsigned raw_loads;
static double counted_raw_load(const void *p) {++raw_loads;return recomp_fp80_load(p);}
#define recomp_fp80_load counted_raw_load
'''
    source=counted+PRELUDE+'\n'.join(FP_STACK_MACROS)+r'''
static void accepted_enter(void) {
    RecompMmx *mm[]={&g_mm0,&g_mm1,&g_mm2,&g_mm3,&g_mm4,&g_mm5,&g_mm6,&g_mm7};
    for(unsigned i=0;i<8;i++) {
        double previous=recomp_fp80_load(g_fp_raw[i]);uint64_t a,b;
        memcpy(&a,&previous,8);memcpy(&b,&g_fp_stack[i],8);
        if(a!=b)recomp_fp_commit(i);
        memcpy(&mm[i]->q,g_fp_raw[i],8);
    }
    recomp_fp_tags_set_word(0);g_fp_top=0;
}
static void calculation(void) {
    g_mm0=MMX_PXOR(g_mm0,g_mm1);recomp_mmx_commit(0);
    g_mm2=MMX_PADDW(g_mm2,g_mm0);recomp_mmx_commit(2);
}
int main(void) {
    RecompFpuState start,expected,actual,other;
    unsigned char left[512],right[512],raw[10];unsigned old_work=0,new_work=0;
    recomp_fp_reset();
    for(unsigned i=0;i<8;i++)fp_push((double)i+1.25);
    recomp_fp80_store(raw,3.25);raw[0]=1;
    recomp_fp_push_raw(&g_fp_top,raw);
    recomp_fp_capture(&other);
    for(unsigned i=0;i<256;i++) {
        if(i%16==0) {
            /* Real eager x87 writes interleaved with a complete context switch. */
            recomp_fp_restore(&other,1);fp_push((double)i-17.5);
            fp_top()=-fp_top();recomp_fp_commit(g_fp_top);
            recomp_fxsave(left);recomp_fxrstor(left);
        }
        memset(&start,0,sizeof start);recomp_fp_capture(&start);
        recomp_fp_restore(&start,1);raw_loads=0;accepted_enter();old_work+=raw_loads;
        calculation();memset(&expected,0,sizeof expected);recomp_fp_capture(&expected);recomp_fxsave(left);
        recomp_fp_restore(&start,1);raw_loads=0;recomp_mmx_enter();new_work+=raw_loads;
        calculation();memset(&actual,0,sizeof actual);recomp_fp_capture(&actual);recomp_fxsave(right);
        if(memcmp(&expected,&actual,sizeof actual)||memcmp(left,right,512))return 1;
        if(g_fp_top||recomp_fp_tags_get_word())return 2;
    }
    if(old_work!=256*8||new_work!=0)return 3;
    printf("continuous MMX images equal; enter raw loads old=%u new=%u\n",old_work,new_work);
    return 0;
}
'''
    run=_build_and_run(source);assert run.returncode==0,(run.returncode,run.stdout,run.stderr)
    print(run.stdout)


def test_mmx_publish_preserves_pending_arithmetic_tag_and_raw_load_keeps_its_class():
    source = '#define RECOMP_GENERATED_CODE 1\n' + PRELUDE + r'''
int main(void) {
    const double previous[] = {2.5, -0.0};
    for (unsigned use_value = 0; use_value < 2; ++use_value)
    for (unsigned expected = 0; expected < 2; ++expected) {
        recomp_fp_reset();
        g_fp_stack[0] = previous[expected];
        recomp_fp_commit(0);
        g_mm0.q = 1;
        if (use_value) recomp_mmx_commit_value(0, g_mm0.q);
        else recomp_mmx_publish(0);
        if (use_value && (g_fp_alias_dirty & 1u)) return 4;
        if (recomp_fp_tag(g_fp_stack[0]) != 2) return 1;
        if ((recomp_fp_tags_get_word() & 3u) != expected) return 2;
    }
    /* The smallest normal extended value rounds to zero in the double view. */
    const uint8_t raw[10] = {0,0,0,0,0,0,0,0x80,1,0};
    _mm_setcsr(0x1f80);
    g_fp_top = 1;
    recomp_fp_push_raw(&g_fp_top, raw);
    if (g_fp_stack[0] != 0 || (recomp_fp_tags_get_word() & 3u) != 0) return 3;
    return 0;
}
'''
    run = _build_and_run(source)
    assert run.returncode == 0, (run.returncode, run.stdout, run.stderr)


def test_mmx_commit_special_bits_match_original_raw_observer_without_fp_effects():
    source='#define RECOMP_GENERATED_CODE 1\n'+PRELUDE+r'''
int main(void) {
    const uint64_t edges[]={0,1,1023,1024,2047,2048,UINT64_C(0x8000000000000000),
      UINT64_C(0xffffffffffffffff),UINT64_C(0x8000000000000001),UINT64_C(0x7fffffffffffffff)};
    uint64_t random=UINT64_C(0xa4e6f391bb7c2941);
    RecompMmx *slots[]={&g_mm0,&g_mm1,&g_mm2,&g_mm3,&g_mm4,&g_mm5,&g_mm6,&g_mm7};
    for(unsigned rounding=0;rounding<4;rounding++)for(unsigned n=0;n<10000;n++) {
        random^=random<<13;random^=random>>7;random^=random<<17;
        uint64_t value=n<sizeof edges/sizeof *edges?edges[n]:random;
        unsigned slot=n&7u;uint8_t raw[10],before[8][10];
        memset(g_fp_raw,0x65,sizeof g_fp_raw);memcpy(before,g_fp_raw,sizeof before);
        g_fp_alias_dirty=0xff;recomp_fp_tags_set_word(0x1234);g_fp_top=6;slots[slot]->q=value;
        memcpy(raw,&value,8);recomp_fp_put16(raw+8,0xffff);
        double expected=recomp_fp80_load(raw);uint64_t a,b;memcpy(&a,&expected,8);
        unsigned mxcsr=0x1f80u|(rounding<<13)|0x21u;_mm_setcsr(mxcsr);
        recomp_mmx_publish(slot);memcpy(&b,&g_fp_stack[slot],8);
        if(a!=b || memcmp(raw,g_fp_raw[slot],10) || g_fp_alias_dirty!=0xff)return 4;
        if(_mm_getcsr()!=mxcsr || g_fp_top!=6 || recomp_fp_tags_get_word()!=0x1234)return 5;
        recomp_mmx_commit(slot);memcpy(&b,&g_fp_stack[slot],8);
        if(a!=b || memcmp(raw,g_fp_raw[slot],10) || g_fp_alias_dirty!=(uint8_t)(0xffu&~(1u<<slot)))return 1;
        if(_mm_getcsr()!=mxcsr || g_fp_top!=6 || recomp_fp_tags_get_word()!=0x1234)return 2;
        for(unsigned i=0;i<8;i++)if(i!=slot && memcmp(before[i],g_fp_raw[i],10))return 3;
        memset(g_fp_raw,0x65,sizeof g_fp_raw);
        g_fp_alias_dirty=0xff;recomp_fp_tags_set_word(0x1234);
        recomp_mmx_commit_value(slot,value);memcpy(&b,&g_fp_stack[slot],8);
        if(a!=b || memcmp(raw,g_fp_raw[slot],10) || g_fp_alias_dirty!=(uint8_t)(0xffu&~(1u<<slot)))return 6;
        if(_mm_getcsr()!=mxcsr || g_fp_top!=6 || recomp_fp_tags_get_word()!=0x1234 || slots[slot]->q!=value)return 7;
        for(unsigned i=0;i<8;i++)if(i!=slot && memcmp(before[i],g_fp_raw[i],10))return 8;
    }
    puts("40000 MMX direct/raw special-bit, alias, untouched-slot and MXCSR cases pass");return 0;
}
'''
    run=_build_and_run(source);assert run.returncode==0,(run.returncode,run.stdout,run.stderr)



def test_binary80_special_fraction_truncation_preserves_low_payload():
    source=PRELUDE+r'''
int main(void) {
    for(unsigned sign=0;sign<2;sign++)for(unsigned integer=0;integer<2;integer++) {
        uint16_t exponent=(uint16_t)(0x7fff|(sign<<15));
        for(uint64_t fraction=0;fraction<8192;fraction++) {
            uint64_t significand=fraction|((uint64_t)integer<<63);
            uint64_t expected=UINT64_C(0x7ff0000000000000)|(fraction>>11);
            if(fraction && !(fraction>>11))expected|=1;
            expected|=(uint64_t)sign<<63;
            double value=recomp_fp80_special(significand,exponent);uint64_t actual;
            memcpy(&actual,&value,8);
            if(actual!=expected)return 1;
            uint8_t raw[10];memcpy(raw,&significand,8);memcpy(raw+8,&exponent,2);
            value=recomp_fp80_load(raw);memcpy(&actual,&value,8);
            if(actual!=expected)return 2;
        }
    }
    return 0;
}
'''
    run=_build_and_run(source)
    assert run.returncode==0,(run.returncode,run.stdout,run.stderr)
