/* Component bindings for the staged scan; these do not replace the kernel scheduler. */
#include "kernel/smt9_scan_stage.h"

__declspec(align(8)) volatile LONG64 g_smt9_scan_requests;
__declspec(align(8)) Smt9ScanWaiters g_smt9_scan_waiters;
void (*g_checkpoint_hook)(void) = guest_cpu_yield;
static int force_legacy, full_service;
static unsigned stage_hits[6], pending_calls, waiter_calls;
static unsigned eligibility_reads, protect_next_argument;
static int test_eligible = 1;
int smt9_scan_waiter_eligible(void) {
    if (protect_next_argument && !eligibility_reads) {
        DWORD previous;
        assert(VirtualProtect(ram + 0x10000, 4096, PAGE_NOACCESS, &previous));
    }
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

static unsigned late_row_faults, move_stack;

static LONG CALLBACK queue_apc_during_row_fault(EXCEPTION_POINTERS *exception) {
    if (exception->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        exception->ExceptionRecord->ExceptionInformation[1] != (uintptr_t)(ram+0x52a008))
        return EXCEPTION_CONTINUE_SEARCH;
    observe_original_fault(exception);
    /* The faulting load must still expose the last completed key. */
    assert(ecx == 0x70123456u);
    ++late_row_faults;
    if (move_stack) {
        /* Match the current row only through the observer's new stack. */
        esp = 0x12000;
        MEM32(esp + 4) = 1;
    }
    ram[0x31049] = 1;
    DWORD previous;
    assert(VirtualProtect(ram+0x52a000, 4096, PAGE_READWRITE, &previous));
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void verify_pending_apc_after_late_row_fault(void) {
    g_checkpoint_hook = NULL;
    void *handler = AddVectoredExceptionHandler(1, queue_apc_during_row_fault);
    assert(handler);
    for (unsigned waiting = 0; waiting < 2; ++waiting)
    for (move_stack = 0; move_stack < 2; ++move_stack)
    for (unsigned native = 0; native < 2; ++native) {
        g_smt9_scan_waiters.counts.guest = waiting;
        test_eligible = 0;
        seed(99, 0xa95);
        for (unsigned row = 0; row < 153; ++row)
            MEM32(0x529428+20*row) = 1;
        MEM32(0x529428+20*151) = 0x70123456u;
        MEM32(0x529428+20*153) = 99;
        late_row_faults = pending_calls = 0;
        g_fs_base = 0x30000;
        MEM32(0x30028) = 0x31000;
        ram[0x31049] = 0;
        DWORD previous;
        assert(VirtualProtect(ram+0x52a000, 4096, PAGE_NOACCESS, &previous));
        poll_active = 1;
        (native ? candidate : baseline)();
        poll_active = 0;
        assert(late_row_faults == 1 && pending_calls == !move_stack);
        assert(!recomp_cont_head);
        if (move_stack)
            assert(esp == 0x12004 && ecx == 1 && eax == 0x52a008);
        else
            assert(ecx == 99 && eax == 0x52a01c);
        if (!native)
            take();
        else
            assert(left_n == trace_size && !memcmp(left, trace, trace_size) &&
                   !memcmp(&left_regs, &g_gpr, sizeof g_gpr));
    }
    assert(RemoveVectoredExceptionHandler(handler));
    g_checkpoint_hook = guest_cpu_yield;
    g_smt9_scan_waiters.counts.guest = 0;
    test_eligible = 1;
    puts("PASS late row fault delivers APC before match or observes replaced ESP");
}

static unsigned argument_retries;
static LONG CALLBACK interrupt_argument_read(EXCEPTION_POINTERS *event) {
    if (event->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION ||
        event->ExceptionRecord->ExceptionInformation[1] != (uintptr_t)(ram + 0x10004))
        return EXCEPTION_CONTINUE_SEARCH;
    observe_original_fault(event);
    ++argument_retries;
    ram[0x31049] = 1;
    DWORD previous;
    assert(VirtualProtect(ram + 0x10000, 4096, PAGE_READWRITE, &previous));
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void verify_scan_thread_observation(void) {
    void *handler = AddVectoredExceptionHandler(1, interrupt_argument_read);
    assert(handler);
    g_checkpoint_hook = 0;
    for (unsigned window = 0; window < 3; ++window)
    for (unsigned waiting = 0; waiting < 3; ++waiting)
    for (unsigned eligible = 0; eligible <= 1; ++eligible)
    for (unsigned native = 0; native < 2; ++native) {
        /* Missing FS, absent thread, or an empty APC interrupted after
         * entry to the uninterrupted row loop. */
        if (window == 2 && (!waiting || eligible)) continue;
        seed(2, 0xa95);
        g_fs_base = window ? 0x30000 : 0;
        MEM32(0x30028) = window == 2 ? 0x31000 : 0;
        ram[0x31049] = 0;
        g_smt9_scan_waiters.counts.guest = waiting == 1;
        g_smt9_scan_waiters.counts.dpc = waiting == 2;
        test_eligible = eligible;
        protect_next_argument = window == 2;
        pending_calls = waiter_calls = eligibility_reads = argument_retries = 0;
        poll_active = 1;
        (native ? candidate : baseline)();
        poll_active = 0;
        assert(argument_retries == protect_next_argument);
        assert(pending_calls == protect_next_argument);
        assert(eligibility_reads == (waiting ? 2u : 0u));
        assert(waiter_calls == (waiting && eligible ? 2u : 0u));
        assert(!recomp_cont_head);
        if (!native)
            take();
        else {
            assert(left_n == trace_size && !memcmp(left, trace, trace_size));
            assert(!memcmp(&left_regs, &g_gpr, sizeof g_gpr));
        }
    }
    protect_next_argument = 0;
    g_smt9_scan_waiters.counts.guest = g_smt9_scan_waiters.counts.dpc = 0;
    test_eligible = 1;
    assert(RemoveVectoredExceptionHandler(handler));
    g_checkpoint_hook = guest_cpu_yield;
    puts("PASS absent threads and interrupted repeated argument reads");
}

#ifdef SMT9_SCAN_RELEASE_TEST
/* Change the live words immediately before the first row on the next page.
 * A host guard resumes the MOV directly, without running a guest handler. */
static LONG64 row_requests;
static unsigned row_waiters, row_guards;
static LONG CALLBACK switch_row_requests(EXCEPTION_POINTERS *event) {
    if (event->ExceptionRecord->ExceptionCode != EXCEPTION_GUARD_PAGE ||
        event->ExceptionRecord->ExceptionInformation[1] != (uintptr_t)(ram + 0x52a008))
        return EXCEPTION_CONTINUE_SEARCH;
    ++row_guards;
    g_smt9_scan_requests = row_requests;
    g_smt9_scan_waiters.counts.guest = row_waiters;
    return EXCEPTION_CONTINUE_EXECUTION;
}

static void verify_row_transition(void) {
    static const uint64_t requests[] = {0, 1, UINT64_C(1) << 32, SMT9_SCAN_CHECKPOINT_BIT,
                                        SMT9_SCAN_CHECKPOINT_BIT | 1};
    void *handler = AddVectoredExceptionHandler(1, switch_row_requests);
    assert(handler);
    test_eligible = 0;
    for (unsigned waiting = 0; waiting < 2; ++waiting)
    for (row_waiters = 0; row_waiters < 2; ++row_waiters)
    for (unsigned i = 0; i < sizeof requests / sizeof *requests; ++i) {
        seed(99, 0xa95);
        g_fs_base = 0x30000;
        MEM32(0x30028) = 0x31000;
        ram[0x31049] = 0;
        g_smt9_scan_waiters.counts.guest = waiting;
        g_smt9_scan_requests = 0;
        row_requests = (LONG64)requests[i];
        row_guards = eligibility_reads = 0;
        memset(stage_hits, 0, sizeof stage_hits);
        for (unsigned row = 0; row < 155; ++row)
            MEM32(0x529428 + 20*row) = 1;
        MEM32(0x529428 + 20*155) = 99;
        DWORD previous;
        assert(VirtualProtect(ram + 0x52a000, 4096, PAGE_READWRITE | PAGE_GUARD, &previous));
        candidate();
        assert(row_guards == 1 && !recomp_cont_head);
        assert(esp == 0x10004 && eax == 0x529428 + 20*155 && ecx == 99);
        assert(eligibility_reads == waiting*152 + (row_requests ? 0 : row_waiters*3));
        assert(stage_hits[SMT9_SCAN_CHECKPOINT] == (row_requests < 0 ? 3u : 0u));
        assert(stage_hits[SMT9_SCAN_GPU] == (row_requests > 0 ? 3u : 0u));
        assert(yields == (row_requests ? 3 : 0));
    }
    assert(RemoveVectoredExceptionHandler(handler));
    g_smt9_scan_requests = 0;
    g_smt9_scan_waiters.counts.guest = 0;
    test_eligible = 1;
    puts("PASS repeated row transitions and request priority");
}
#endif
