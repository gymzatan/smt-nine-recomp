#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define RECOMP_GENERATED_CODE
#include "recomp_types.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
RECOMP_TLS RecompGprState g_gpr;
ptrdiff_t g_xbox_mem_offset;
extern void smt9_voice_pack(uint32_t *, ptrdiff_t, uint32_t, void *, uint32_t);
static uint32_t resume_entry;
static const uint32_t resume_entries[] = {/* RESTORE_ENTRIES */};
static uint32_t final_fields[3];
static void *field_ptrs[3];
void guest_cpu_yield(void) { abort(); }
uint32_t xbox_CpuException(uint32_t a, uint32_t b, uint32_t c) { abort(); }
void xbox_ExceptionContinue(uint32_t a, uint32_t b) { abort(); }

#include "nv2a/nv2a_mmio_hook.h"
#include "actual_mmio_decoder.c.inc"
static unsigned char shadow[65536];
static uint64_t device_read(void *d, uint32_t off, unsigned size) {
    assert(size == 4 && off <= 65532);
    uint32_t v;
    memcpy(&v, shadow + off, 4);
    return v;
}
static void device_write(void *d, uint32_t off, uint64_t v, unsigned size) {
    assert(size == 4 && off <= 65532);
    uint32_t w = (uint32_t)v;
    memcpy(shadow + off, &w, 4);
}
static unsigned char *mem;
static int observe;
static unsigned events;
static unsigned char traces[64][60];
static LONG CALLBACK handler(EXCEPTION_POINTERS *p) {
    DWORD old;
    if (observe == 2 && p->ExceptionRecord->ExceptionCode == EXCEPTION_ACCESS_VIOLATION) {
        events++;
        assert(xbox_mmio_decode(
            p->ContextRecord,
            (uint32_t)(p->ExceptionRecord->ExceptionInformation[1] - (uintptr_t)mem),
            (int)p->ExceptionRecord->ExceptionInformation[0], shadow, device_read, device_write));
        return EXCEPTION_CONTINUE_EXECUTION;
    }
    if (!observe)
        return EXCEPTION_CONTINUE_SEARCH;
    if (p->ExceptionRecord->ExceptionCode == STATUS_GUARD_PAGE_VIOLATION) {
        assert(events < 64);
        unsigned char *q = traces[events++];
        memcpy(q, &g_gpr, 36);
        for (unsigned i = 0; i < 3; i++)
            memcpy(q + 36 + i * 4, field_ptrs[i], 4);
        uint64_t addr = p->ExceptionRecord->ExceptionInformation[1] - (uintptr_t)mem;
        memcpy(q + 48, &addr, 8);
        uint32_t kind = (uint32_t)p->ExceptionRecord->ExceptionInformation[0];
        memcpy(q + 56, &kind, 4);
        p->ContextRecord->EFlags |= 0x100;
        return EXCEPTION_CONTINUE_EXECUTION;
    }
    if (p->ExceptionRecord->ExceptionCode == EXCEPTION_SINGLE_STEP) {
        assert(VirtualProtect(mem + 0x4000, 4096, PAGE_READWRITE | PAGE_GUARD, &old));
        p->ContextRecord->EFlags &= ~0x100;
        return EXCEPTION_CONTINUE_EXECUTION;
    }
    return EXCEPTION_CONTINUE_SEARCH;
}
__declspec(noinline) static void before_segment(void) {
    uint32_t ebp = 0x4100;
    uint32_t _fa = 0x12345678;
    int32_t _fas = 0x76543210;
    int _cf = 1;
    field_ptrs[0] = &_fa;
    field_ptrs[1] = &_fas;
    field_ptrs[2] = &_cf;
    /* RESTORE_SWITCH */
    /* ORIGINAL_VOICE_PACK */
    final_fields[0] = _fa;
    final_fields[1] = (uint32_t)_fas;
    final_fields[2] = _cf;
}
__declspec(noinline) static void candidate_segment(void) {
    uint32_t ebp = 0x4100;
    uint32_t _fa = 0x12345678;
    int32_t _fas = 0x76543210;
    int _cf = 1;
    field_ptrs[0] = &_fa;
    field_ptrs[1] = &_fas;
    field_ptrs[2] = &_cf;
    uint32_t _pack_entry;
    /* RESTORE_SWITCH */
    /* NATIVE_VOICE_PACK */

    final_fields[0] = _fa;
    final_fields[1] = (uint32_t)_fas;
    final_fields[2] = _cf;
}

int main(void) {
    mem = VirtualAlloc(0, 65536, MEM_RESERVE | MEM_COMMIT, PAGE_READWRITE);
    assert(mem);
    g_xbox_mem_offset = (ptrdiff_t)mem;
    assert(AddVectoredExceptionHandler(1, handler));
    unsigned char *initial = malloc(65536), *expected = malloc(65536);
    assert(initial && expected);
    unsigned checks = 0;
    for (unsigned k = 0; k < 174; k++)
        for (unsigned layout = 0; layout < (k >= 128 ? 1u : 5u); layout++) {
            resume_entry = k >= 128 ? resume_entries[k - 128] : 0;
            uint32_t rng = k + 1;
            for (unsigned i = 0; i < 65536; i++) {
                rng = rng * 1664525 + 1013904223;
                mem[i] = (unsigned char)(rng >> 24);
            }
            /* Output either lies outside the inputs or overlaps a later read. */
            static const uint32_t output_addresses[] = {
                0x4800, 0x4100 - 60, 0x4100 - 52, 0x4100 - 56, 0x4108
            };
            MEM32(0x4108) = output_addresses[layout];
            if (layout == 4)
                for (unsigned i = 0; i < 8; i++)
                    MEM32(0x4100 - 72 + i * 4) = 0;
            memcpy(initial, mem, 65536);
            memset(&g_gpr, 0x5a, sizeof g_gpr);
            g_ebx = 0;
            if (k >= 128) {
                g_eax = g_ecx = g_edx = g_esi = 0x4800;
            }
            RecompGprState start = g_gpr, expected_gpr;
            uint32_t expected_fields[3];
            unsigned count = 0;
            unsigned char expected_trace[64][60];
            for (unsigned side = 0; side < 2; side++) {
                memcpy(mem, initial, 65536);
                g_gpr = start;
                events = 0;
                observe = (k == 0 && layout == 0) || k >= 128;
                DWORD old;
                if (observe)
                    assert(VirtualProtect(mem + 0x4000, 4096, PAGE_READWRITE | PAGE_GUARD, &old));
                if (side)
                    candidate_segment();
                else
                    before_segment();
                observe = 0;
                assert(VirtualProtect(mem + 0x4000, 4096, PAGE_READWRITE, &old));
                if (!side) {
                    memcpy(expected, mem, 65536);
                    expected_gpr = g_gpr;
                    memcpy(expected_fields, final_fields, 12);
                    count = events;
                    memcpy(expected_trace, traces, sizeof traces);
                } else {
                    assert(!memcmp(expected, mem, 65536));
                    assert(!memcmp(&expected_gpr, &g_gpr, sizeof g_gpr));
                    assert(!memcmp(expected_fields, final_fields, 12));
                    assert(count == events);
                    if (count && memcmp(expected_trace, traces, count * 60)) {
                        for (unsigned j = 0; j < count; j++)
                            if (memcmp(expected_trace[j], traces[j], 60)) {
                                fprintf(stderr, "faultprefix mismatch event%u\n", j);
                                for (unsigned z = 0; z < 15; z++)
                                    fprintf(stderr, "%08x/%08x ",
                                            ((uint32_t *)expected_trace[j])[z],
                                            ((uint32_t *)traces[j])[z]);
                                break;
                            }
                        return 2;
                    }
                }
            }
            if (k == 0) {
                memcpy(mem, initial, 65536);
                memcpy(shadow, initial, 65536);
                g_gpr = start;
                events = 0;
                observe = 2;
                DWORD old;
                assert(VirtualProtect(mem, 65536, PAGE_NOACCESS, &old));
                candidate_segment();
                observe = 0;
                assert(VirtualProtect(mem, 65536, PAGE_READWRITE, &old));
                assert(events == 13);
                assert(!memcmp(expected, shadow, 65536));
                assert(!memcmp(&expected_gpr, &g_gpr, sizeof g_gpr));
                assert(!memcmp(expected_fields, final_fields, 12));
            }
            checks++;
        }
    printf("segment alias/random checks=%u; all46resume entries and every remaining guest guard "
           "fault canonicalGPR/local prefix comparison passed;5alias layouts actualNOACCESS-MMIO "
           "decoder13MOV passes\n",
           checks);
    return 0;
}
