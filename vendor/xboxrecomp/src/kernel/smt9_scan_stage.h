#ifndef SMT9_SCAN_STAGE_H
#define SMT9_SCAN_STAGE_H

#include <stdint.h>
#include "platform/xbox_winnt.h"

enum Smt9ScanStage {
    SMT9_SCAN_ENTRY = 0,
    SMT9_SCAN_CHECKPOINT = 1,
    SMT9_SCAN_HOOK = 2,
    SMT9_SCAN_GPU = 3,
    SMT9_SCAN_PENDING_THREAD = 4,
    SMT9_SCAN_WAITERS = 5,
    SMT9_SCAN_HANDOFF_READY = 6,
    SMT9_SCAN_GPU_SYNCHRONOUS = 7,
    SMT9_SCAN_APC_READY = 8
};

#define SMT9_KPCR_CURRENT_THREAD_OFFSET 0x28
#define SMT9_KTHREAD_APC_PENDING_OFFSET 0x49
#define SMT9_KTHREAD_APC_ENABLE_OFFSET 0x4b

/* Authoritative producers shared by C and the Win64 scan. */
/* The checkpoint flag owns the sign bit. The other bits are the exact
 * graphics completion count, updated by the graphics lock's owner. */
#define SMT9_SCAN_CHECKPOINT_BIT (UINT64_C(1) << 63)
extern volatile LONG64 g_smt9_scan_requests;

static inline uint64_t smt9_scan_request_snapshot(void)
{
#if defined(_WIN32)
    return (uint64_t)ReadAcquire64(&g_smt9_scan_requests);
#else
    return (uint64_t)__atomic_load_n(&g_smt9_scan_requests, __ATOMIC_ACQUIRE);
#endif
}

static inline int smt9_scan_checkpoint_requested(void)
{
    return (smt9_scan_request_snapshot() & SMT9_SCAN_CHECKPOINT_BIT) != 0;
}
#ifdef SMT9_CHECKPOINT_TEST_HOOK
extern void (*g_checkpoint_hook)(void);
#endif
/* Each owner updates only its own 32-bit lane with Interlocked operations.
 * The shared scans acquire the aligned pair with a single 64-bit read. */
typedef union Smt9ScanWaiters {
    struct {
        volatile LONG guest;
        volatile LONG dpc;
    } counts;
    volatile LONG64 both;
} Smt9ScanWaiters;
extern Smt9ScanWaiters g_smt9_scan_waiters;

/* Win64: returns the current thread's FS-base storage in RAX, or zero.
 * A nonzero window authorizes the sequential observed-stage protocol until
 * the next service. Rebind after every service; never reuse across callbacks. */
/* If requested, returns the same owner's live quantum origin. This stays
 * valid for the bound host thread and observes any restart of its quantum. */
const uint32_t *smt9_scan_thread_window(const uint64_t **origin);
/* Recheck window eligibility when this host thread already bound its origin. */
const uint32_t *smt9_scan_rebind_thread_window(void);

/* Win64 ECX=stage, RDX=observation. Stages 1..5 require a nonzero window and
 * all preceding scan predicates to have been consumed in original order.
 * The test hook observation is its exact function address. A pending observation is the
 * guest thread address after its nonzero +0x49 read. Other stages ignore it.
 * WAITERS consumes only the initial waiter OR; later reads remain.
 * HANDOFF_READY also consumes a true result from smt9_scan_waiter_eligible()
 * for the same observation. GPU_SYNCHRONOUS consumes a synchronous result
 * from scheduling progress for the observed GPU producer.
 * APC_READY consumes the enabled-thread read and a true result from the
 * live APC eligibility gate. Its observation is the selected guest thread.
 * Publish guest state before delivering any of these services. */
void smt9_scan_service(uint32_t stage, uintptr_t observed);

/* Shares the live IRQL and interrupt state check with legacy APC delivery. */
int smt9_scan_apc_eligible(uint32_t thread);

/* After observing a nonzero waiter OR, consume the original clock, DPC,
 * IRQL and interrupt-mask gates exactly once. This does not release the CPU
 * or call guest observers. A false result retains the scan's resident state.
 * The scan materializes its comparison only before an eligible handoff. */
int smt9_scan_waiter_eligible(void);
/* Final live IRQL/global-mask gate, after the shared clock/DPC decisions.
 * This C symbol belongs to the kernel; it does not depend on any game object. */
int smt9_scan_waiter_gate(void);

/* Requires the true eligibility result from this same waiter observation.
 * Guest comparison state must already be published, including any previous
 * fault-handler edits. Runs the sole original handoff body, without checking
 * eligibility again. Rebind the scan after it returns. Generic stage 5 uses
 * this same eligibility/handoff pair. */
void smt9_scan_waiter_handoff(void);

#endif
