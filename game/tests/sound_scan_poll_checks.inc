/* Component bindings for the staged scan; these do not replace the kernel scheduler. */
#include "kernel/smt9_scan_stage.h"

__declspec(align(8)) volatile LONG64 g_smt9_scan_requests;
__declspec(align(8)) Smt9ScanWaiters g_smt9_scan_waiters;
void (*g_checkpoint_hook)(void) = guest_cpu_yield;
static int force_legacy, full_service;
static unsigned stage_hits[6], pending_calls, waiter_calls;
static unsigned eligibility_reads;
static int test_eligible = 1;
int smt9_scan_waiter_eligible(void) {
    ++eligibility_reads;
    return test_eligible;
}
/* This fixture controls only the final gate for state/fault comparisons.
 * Real clock cutoffs and kernel gate behavior are checked by the kernel suite. */
int smt9_scan_waiter_gate(void) {
    return smt9_scan_waiter_eligible();
}
void smt9_scan_service(unsigned stage, uintptr_t observed);
void smt9_scan_waiter_handoff(void) {
    smt9_scan_service(5, 0);
}

const uint32_t *smt9_scan_thread_window(const uint64_t **origin) {
    static const uint64_t quantum_origin;
    if (origin)
        *origin = &quantum_origin;
    return force_legacy ? NULL : &g_fs_base;
}

static void poll_pending_observed(uint32_t thread) {
    assert(thread == 0x31000);
    ++pending_calls;
}

static void poll_waiter_observed(void) {
    ++waiter_calls;
}

void smt9_scan_service(unsigned stage, uintptr_t observed) {
    assert(stage < 6);
    ++stage_hits[stage];
    if (stage == 2) {
        assert(observed == (uintptr_t)guest_cpu_yield);
        ((void (*)(void))observed)();
    } else if (stage == 4) {
        poll_pending_observed((uint32_t)observed);
        if (poll_active && (g_smt9_scan_waiters.counts.guest || g_smt9_scan_waiters.counts.dpc) && smt9_scan_waiter_eligible())
            poll_waiter_observed();
        if (full_service) guest_cpu_yield();
    } else if (stage == 5) {
        poll_waiter_observed();
        if (full_service) guest_cpu_yield();
    } else {
        guest_cpu_yield();
    }
}

static void eager_poll(void) {
    uint32_t thread = g_fs_base ? *(volatile uint32_t *)(ram + g_fs_base + 0x28) : 0;
    if (thread && *(volatile unsigned char *)(ram + thread + 0x49))
        poll_pending_observed(thread);
    if ((g_smt9_scan_waiters.counts.guest || g_smt9_scan_waiters.counts.dpc) && smt9_scan_waiter_eligible())
        poll_waiter_observed();
}

static unsigned gate_faults, gate_kind, gate_mutate, gate_double;
static void *gate_page;

static LONG CALLBACK poll_fault_handler(EXCEPTION_POINTERS *exception) {
    uintptr_t address = exception->ExceptionRecord->ExceptionInformation[1];
    if (exception->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        address < (uintptr_t)gate_page || address >= (uintptr_t)gate_page + 4096)
        return EXCEPTION_CONTINUE_SEARCH;

    observe_original_fault(exception);
    uint32_t guest = (uint32_t)(address - (uintptr_t)ram);
    append(&guest, sizeof guest);
    assert(guest == (gate_kind == 1 ? 0x30028 : 0x31049));
    if (!gate_faults && gate_mutate) {
        /* A second fault at the same instruction must preserve these observer edits. */
        eax = 0x529428 + 20 * 2;
        ecx = 2;
        edx = 0x12345678;
        g_eflags = 0x246;
        RecompContFrame *frame = recomp_cont_current();
        for (size_t i = 0; i < frame->local_count; ++i) {
            const RecompContLocal local = sound_frame_local(frame, i);
            if (!strcmp(local.name, "_fa"))
                *(uint32_t *)local.address = 0x76543210;
        }
    }
    ++gate_faults;
    if (gate_double && gate_faults == 1)
        return EXCEPTION_CONTINUE_EXECUTION;
    DWORD previous;
    assert(VirtualProtect(gate_page, 4096, PAGE_READWRITE, &previous));
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void verify_protected_poll_reads(void) {
    capture = 0;
    g_checkpoint_hook = NULL;
    void *handler = AddVectoredExceptionHandler(1, poll_fault_handler);
    assert(handler);
    unsigned executions = 0;
    /* Address/mutation/retry/pending pairs also cover no waiter, ordinary
     * waiter and DPC waiter, each with eligible and ineligible outcomes:
     * 2 x 2 x 2 x 2 x 3 x 2 = 96 paired configurations. */
    for (unsigned kind = 1; kind <= 2; ++kind)
    for (unsigned mutation = 0; mutation < 2; ++mutation)
    for (unsigned twice = 0; twice < 2; ++twice)
    for (unsigned pending = 0; pending < 2; ++pending)
    for (unsigned waiter_kind = 0; waiter_kind < 3; ++waiter_kind)
    for (unsigned eligible = 0; eligible < 2; ++eligible)
    for (unsigned side = 0; side < 2; ++side) {
        g_smt9_scan_waiters.counts.guest = waiter_kind == 1;
        g_smt9_scan_waiters.counts.dpc = waiter_kind == 2;
        test_eligible = eligible;
        eligibility_reads = 0;
        seed(4, 0xa95);
        g_fs_base = 0x30000;
        MEM32(0x30028) = 0x31000;
        ram[0x31049] = (unsigned char)pending;
        gate_kind = kind;
        gate_mutate = mutation;
        gate_double = twice;
        gate_faults = 0;
        gate_page = ram + (kind == 1 ? 0x30000 : 0x31000);
        pending_calls = waiter_calls = 0;
        DWORD previous;
        assert(VirtualProtect(gate_page, 4096, PAGE_NOACCESS, &previous));
        poll_active = 1;
        (side ? candidate : baseline)();
        poll_active = 0;
        ++executions;
        assert(gate_faults == 1 + twice && !recomp_cont_head);
        append(&pending_calls, sizeof pending_calls);
        append(&waiter_calls, sizeof waiter_calls);
        append(&eligibility_reads, sizeof eligibility_reads);
        /* Native empty polls need no observer call; compare faults and final state. */
        if (!side) {
            take();
        } else {
            assert(left_n == trace_size && !memcmp(left, trace, trace_size));
            assert(!memcmp(&left_regs, &g_gpr, sizeof g_gpr));
        }
    }
    assert(executions == 192);
    g_smt9_scan_waiters.counts.guest = g_smt9_scan_waiters.counts.dpc = 0; test_eligible = 1;
    assert(RemoveVectoredExceptionHandler(handler));
    g_checkpoint_hook = guest_cpu_yield;
    puts("PASS PCR DWORD/pending byte fault state, retry and observer mutation: 96 pairs, 192 executions; ordinary/DPC eligibility and r12 invalidation");
}

static void verify_poll_stage_delegation(void) {
    for (unsigned stage = 0; stage < 6; ++stage) {
        for (unsigned side = 0; side < 2; ++side) {
            seed(4, 0xa95);
            capture = 1;
            poll_active = 0;
            full_service = 1;
            memset(stage_hits, 0, sizeof stage_hits);
            g_smt9_scan_waiters.counts.guest = g_smt9_scan_waiters.counts.dpc = 0;
            g_smt9_scan_requests = 0;
            force_legacy = stage == 0;
            g_checkpoint_hook = stage == 2 ? guest_cpu_yield : NULL;
            g_smt9_scan_requests = stage == 1 ? (LONG64)SMT9_SCAN_CHECKPOINT_BIT : stage == 3;
            g_smt9_scan_waiters.counts.guest = stage == 5;
            g_fs_base = 0x30000;
            MEM32(0x30028) = 0x31000;
            ram[0x31049] = stage == 4;
            (side ? candidate : baseline)();
            if (!side) {
                take();
            } else {
                check();
                assert(stage_hits[stage] == 4);
            }
        }
    }
    full_service = force_legacy = capture = 0;
    g_smt9_scan_waiters.counts.guest = g_smt9_scan_waiters.counts.dpc = 0;
    g_smt9_scan_requests = 0;
    g_checkpoint_hook = guest_cpu_yield;
    puts("PASS stage0..5 delegation: per-row GPRs/six locals/sites via test service bindings");
}
