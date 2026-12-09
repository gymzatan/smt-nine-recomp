#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define RECOMP_GENERATED_CODE
#include "recomp_types.h"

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

#include <stdio.h>
#include <time.h>
#define mm0 g_mm0
#define mm1 g_mm1
#define mm2 g_mm2
#define mm3 g_mm3
#define mm4 g_mm4
#define mm5 g_mm5
#define mm6 g_mm6
#define mm7 g_mm7
#define xmm0 g_xmm0
#define xmm1 g_xmm1
#define xmm2 g_xmm2
#define xmm3 g_xmm3
#define xmm4 g_xmm4
#define xmm5 g_xmm5
#define xmm6 g_xmm6
#define xmm7 g_xmm7

#include "kernel/recomp_continuation.h"
#undef RECOMP_ITAIL
#define RECOMP_ITAIL(target) abort()
RECOMP_TLS RecompGprState g_gpr;
RECOMP_TLS uint32_t g_ebp,g_seh_ebp;

#include <setjmp.h>
#include <assert.h>
#include "kernel/recomp_continuation.c"
static void restore_input(void) {
 memset(&g_gpr,0,sizeof g_gpr);g_ebp=g_seh_ebp=0;
 memset(g_fp_stack,0,sizeof g_fp_stack);memset(g_fp_raw,0,sizeof g_fp_raw);
 g_fp_top=0;g_fp_control_word=0x27f;g_fp_status_word=g_fp_cc=0;recomp_fp_tags_set_word(0xffff);g_fp_alias_dirty=0;
 g_mxcsr=0x1f80;_mm_setcsr(g_mxcsr);
}
