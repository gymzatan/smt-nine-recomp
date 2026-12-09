/* Include after the actual latest kernel_bridge.c in the same probe TU.
 * Only integer/pointer operations occur on the prepared empty path. */
#include "grid_poll.h"
#include "kernel/nv2a_progress.h"
#include <assert.h>

void grid_poll_wake_gpu(uintptr_t host_stack);

/* The live TLS address must cross the module boundary as a Win64 pointer. */
_Static_assert(_Generic(&smt9_scan_rebind_thread_window, const uint32_t *(*)(void): 1, default: 0),
               "grid poll thread window requires the pointer-returning kernel declaration");

static GridPollContext *grid_poll_context(GridFrame *frame)
{
    assert(frame && frame->poll_context);
    return (GridPollContext *)frame->poll_context;
}

static void grid_poll_rebind(GridPollContext *context)
{
    if (recomp_cont_head != context->continuation) recomp_cont_invalid();
    context->faulted = 0;
    context->thread_window = smt9_scan_rebind_thread_window();
}

void grid_poll_bind(GridPollContext *context, RecompContFrame *continuation)
{
    assert(context && continuation);
    context->continuation = continuation;
    context->observed = 0;
    context->stage = GRID_POLL_NONE;
    context->pending = 0;
#if defined(GRID_FAULT_TEST)
    context->target = 0;
#endif
    grid_poll_rebind(context);
}

static void grid_poll_site(GridPollContext *context, unsigned target)
{
    context->continuation->site = UINT64_C(0x200000000) | target;
}

static int grid_poll_select(GridPollContext *context, uint32_t stage, uintptr_t observed)
{
    context->stage = stage;
    context->observed = observed;
    context->pending = 1;
    return 1;
}

int grid_poll_note_fault(GridFrame *frame, unsigned target)
{
    GridPollContext *context = grid_poll_context(frame);
    int first = !context->faulted;
    if (first)
        grid_poll_site(context, target);
    context->faulted = 1;
    context->thread_window = NULL;
    return first;
}

int grid_poll(GridFrame *frame, unsigned target)
{
    GridPollContext *context = grid_poll_context(frame);
    assert(!context->pending);
#if defined(GRID_FAULT_TEST)
    context->target = target;
    /* The test observer runs before the guest read and can inspect this site. */
    grid_poll_site(context, target);
#else
    (void)target;
#endif
    /* The native loop keeps its bound frame until a callback or a cold exit.
     * Normal iteration has no consumer for a new continuation site. */
    assert(recomp_cont_head == context->continuation);

    /* A missing window can mean original APC recovery or an ineligible CPU
     * ownership context. No prefix has been consumed: use the original entry. */
    if (!context->thread_window)
        return grid_poll_select(context, SMT9_SCAN_ENTRY, 0);

    /* These are the authoritative existing producers, in original order.
     * The bound window supplies the original held/thread/depth/active gates. */
    const uint64_t requests = smt9_scan_request_snapshot();
    if (requests & SMT9_SCAN_CHECKPOINT_BIT)
        return grid_poll_select(context, SMT9_SCAN_CHECKPOINT, 0);

    if (requests) {
        const int action = nv2a_pb_schedule_progress_worker();
        if (action == NV2A_PROGRESS_SYNCHRONOUS)
            return grid_poll_select(context, SMT9_SCAN_GPU_SYNCHRONOUS, 0);
        if (action == NV2A_PROGRESS_WAKE)
            grid_poll_wake_gpu(frame->poll_spills);
    }

#if defined(GRID_FAULT_TEST)
    uint32_t thread = grid_poll_pending_thread(*context->thread_window, frame);
#else
    uint32_t thread = grid_poll_pending_thread(*context->thread_window);
#endif
    if (thread)
        return grid_poll_select(context, SMT9_SCAN_PENDING_THREAD, thread);

    if (ReadAcquire64(&g_smt9_scan_waiters.both)) {
        /* This is the original eligibility, including one precise clock read,
         * conditional DPC re-read and the original live IRQL/global mask gate.
         * A true result must dispatch handoff, not re-run eligibility. */
        if (smt9_scan_waiter_eligible())
            return grid_poll_select(context, GRID_POLL_HANDOFF_READY, 0);
    }

    if (context->faulted)
        return grid_poll_select(context, GRID_POLL_RELOAD_ONLY, 0);
    return 0;
}

void grid_poll_dispatch(GridFrame *frame)
{
    GridPollContext *context = grid_poll_context(frame);
    assert(context->pending);
    /* The original native poll exit already published its exact backedge PC. */
    grid_poll_site(context, frame->pc);
    uint32_t stage = context->stage;
    uintptr_t observed = context->observed;
    context->pending = 0;
    context->stage = GRID_POLL_NONE;
    context->thread_window = NULL;
    if (stage == GRID_POLL_HANDOFF_READY)
        smt9_scan_waiter_handoff();
    else if (stage != GRID_POLL_RELOAD_ONLY)
        smt9_scan_service(stage, observed);
    grid_poll_rebind(context);
}
