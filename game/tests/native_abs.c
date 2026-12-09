#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <windows.h>
#include <xmmintrin.h>

#define RECOMP_GENERATED_CODE
#include "recomp_types.h"
#include "kernel/recomp_continuation.h"

RECOMP_TLS RecompGprState g_gpr;
RECOMP_TLS uint32_t g_ebp;
RECOMP_TLS uint32_t g_seh_ebp;
RECOMP_TLS uint32_t g_fs_base;
ptrdiff_t g_xbox_mem_offset;

void baseline(void);
void candidate(void);

void guest_cpu_yield(void) {
    abort();
}

#define RAM_BYTES 8192u
#define NORMAL_STACK 0x800u
#define CROSS_PAGE_STACK 4090u
#define LOCAL_COUNT 6u

/* The helper has no FP operations. Observe the GPRs it can publish and host
 * MXCSR, without reproducing the unrelated x87/MMX/XMM save implementation. */
typedef struct ObservedState {
    RecompGprState registers;
    uint32_t ebp;
    uint32_t seh_ebp;
    uint32_t fs_base;
    unsigned mxcsr;
} ObservedState;

static unsigned char *ram;
static unsigned char initial_ram[RAM_BYTES];
static unsigned char baseline_ram[RAM_BYTES];
static ObservedState baseline_state;
static ObservedState fault_state[2];
static uint32_t fault_locals[2][LOCAL_COUNT];
static unsigned fault_count;
static unsigned current_side;
static unsigned char *guard_page;
static RecompContFrame parent;
static uint32_t parent_value = 0x87654321u;
static const RecompContLocal parent_local = {
    "test_original_caller_local", &parent_value, sizeof parent_value
};

static const uint32_t edge_values[] = {
    0, 1, 15, 16, 17, 0x7fffffffu, 0x80000000u,
    0x80000001u, 0xffffffffu, 0xfffffff0u, 0x7fffff00u
};

static void observe(ObservedState *state) {
    memset(state, 0, sizeof *state);
    state->registers = g_gpr;
    state->ebp = g_ebp;
    state->seh_ebp = g_seh_ebp;
    state->fs_base = g_fs_base;
    state->mxcsr = _mm_getcsr();
}

static void seed(uint32_t input, uint32_t flags, int nested, int cross_page) {
    assert(!recomp_cont_head);
    memcpy(ram, initial_ram, RAM_BYTES);
    memset(&g_gpr, 0x37, sizeof g_gpr);
    g_ebp = 0x12345678u;
    g_seh_ebp = 0x23456789u;
    g_fs_base = 0x34567890u;
    g_df = 1;
    esp = cross_page ? CROSS_PAGE_STACK : NORMAL_STACK;
    MEM32(esp) = 0x2c543u;
    MEM32(esp + 4) = input;
    g_eflags = flags;
    _mm_setcsr(0x1f80);
    if (nested) {
        assert(!recomp_cont_enter(&parent, 0x2c488u, &parent_local, 1));
        /* Original 2C488 call site and return, not execution of its body. */
        recomp_cont_site(&parent, 0x10002c53eULL);
    }
}

static void finish(int nested) {
    assert(recomp_cont_current() == (nested ? &parent : NULL));
    assert(!recomp_cont_snapshot_ready());
    assert(parent_value == 0x87654321u);
    if (nested)
        recomp_cont_leave(&parent);
    assert(!recomp_cont_head);
}

static void check_result(uint32_t input, uint32_t flags, uint32_t initial_stack) {
    uint32_t result = (input & 0x80000000u) ? 0u - input : input;
    unsigned auxiliary = (input & 0x80000000u)
                             ? ((input & 15u) ? 0x10u : 0)
                             : (flags & 0x10u);
    assert(eax == result);
    assert((g_eflags & 0x10u) == auxiliary);
    assert(esp == initial_stack + 4);
}

static void compare_pair(uint32_t input, uint32_t flags, int nested) {
    seed(input, flags, nested, 0);
    baseline();
    check_result(input, flags, NORMAL_STACK);
    observe(&baseline_state);
    memcpy(baseline_ram, ram, RAM_BYTES);
    finish(nested);

    seed(input, flags, nested, 0);
    candidate();
    check_result(input, flags, NORMAL_STACK);
    ObservedState current;
    observe(&current);
    assert(!memcmp(&baseline_state, &current, sizeof current));
    assert(!memcmp(baseline_ram, ram, RAM_BYTES));
    finish(nested);
}

static LONG CALLBACK retry_original_read(PEXCEPTION_POINTERS exception) {
    if (exception->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        !guard_page)
        return EXCEPTION_CONTINUE_SEARCH;

    uintptr_t address = exception->ExceptionRecord->ExceptionInformation[1];
    assert(address >= (uintptr_t)guard_page);
    assert(address < (uintptr_t)guard_page + 4096);
    assert(exception->ExceptionRecord->ExceptionInformation[0] == 0);
    RecompContFrame *frame = recomp_cont_current();
    assert(frame && frame->function == 0x239fdbu && frame->site == 0);
    assert(frame->local_count == LOCAL_COUNT && frame->parent == &parent);
    assert(!recomp_cont_snapshot_ready());
    observe(&fault_state[current_side]);
    for (unsigned i = 0; i < LOCAL_COUNT; ++i) {
        assert(frame->locals.absolute[i].size == sizeof(uint32_t));
        memcpy(&fault_locals[current_side][i],
               frame->locals.absolute[i].address, sizeof(uint32_t));
    }
    DWORD old_protection;
    assert(VirtualProtect(guard_page, 4096, PAGE_READWRITE, &old_protection));
    guard_page = NULL;
    ++fault_count;
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void check_fault_pair(uint32_t input, uint32_t flags, int cross_page) {
    for (current_side = 0; current_side < 2; ++current_side) {
        seed(input, flags, 1, cross_page);
        guard_page = ram + (cross_page ? 4096 : 0);
        DWORD old_protection;
        assert(VirtualProtect(guard_page, 4096, PAGE_NOACCESS, &old_protection));
        (current_side ? candidate : baseline)();
        assert(!guard_page);
        check_result(input, flags, cross_page ? CROSS_PAGE_STACK : NORMAL_STACK);
        ObservedState current;
        observe(&current);
        if (!current_side) {
            baseline_state = current;
            memcpy(baseline_ram, ram, RAM_BYTES);
        } else {
            assert(!memcmp(&baseline_state, &current, sizeof current));
            assert(!memcmp(baseline_ram, ram, RAM_BYTES));
        }
        finish(1);
    }
    assert(!memcmp(&fault_state[0], &fault_state[1], sizeof fault_state[0]));
    assert(!memcmp(fault_locals[0], fault_locals[1], sizeof fault_locals[0]));
}

int main(void) {
    ram = VirtualAlloc(NULL, RAM_BYTES, MEM_COMMIT | MEM_RESERVE, PAGE_READWRITE);
    assert(ram);
    g_xbox_mem_offset = (ptrdiff_t)ram;
    memset(initial_ram, 0xa5, sizeof initial_ram);
    unsigned pairs = 0;
    for (int nested = 0; nested < 2; ++nested) {
        for (uint32_t flags = 0; flags < 4096; flags += 17) {
            for (unsigned i = 0; i < sizeof edge_values / sizeof edge_values[0]; ++i) {
                compare_pair(edge_values[i], flags | 0xa5000000u, nested);
                ++pairs;
            }
            for (uint32_t i = 0; i < 256; ++i) {
                uint32_t input = (i * 0x9e3779b9u) ^ ((i & 1) ? 0x80000000u : 0);
                compare_pair(input, flags | 0xa5000000u, nested);
                ++pairs;
            }
        }
    }
    printf("PASS %u complete GPR/RAM/MXCSR pairs\n", pairs);

    PVOID handler = AddVectoredExceptionHandler(1, retry_original_read);
    assert(handler);
    for (int cross_page = 0; cross_page < 2; ++cross_page) {
        for (unsigned i = 0; i < sizeof edge_values / sizeof edge_values[0]; ++i) {
            for (uint32_t flags = 0; flags < 4096; flags += 257)
                check_fault_pair(edge_values[i], flags | 0xa5000000u, cross_page);
        }
    }
    assert(RemoveVectoredExceptionHandler(handler));
    printf("PASS %u actual read faults and same-instruction retries\n", fault_count);
    assert(VirtualFree(ram, 0, MEM_RELEASE));
    return 0;
}
