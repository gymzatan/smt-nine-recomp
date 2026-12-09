#ifndef XBOXRECOMP_NV2A_PROGRESS_H
#define XBOXRECOMP_NV2A_PROGRESS_H

#if defined(_WIN32)
#include <windows.h>
#include "smt9_scan_stage.h"
#endif

#ifdef __cplusplus
extern "C" {
#endif

void nv2a_pb_request_progress(void);
#if defined(_WIN32)
static FORCEINLINE uint64_t nv2a_pb_completion_count(void)
{
    return smt9_scan_request_snapshot() & ~SMT9_SCAN_CHECKPOINT_BIT;
}
void nv2a_pb_request_progress_nonempty(void);
/* The Win64 scan branches on zero and sign. Scheduling publishes the queue
 * bit. Only the caller that receives WAKE needs to signal the worker event. */
enum Nv2aProgressDispatch {
    NV2A_PROGRESS_SYNCHRONOUS = 0,
    NV2A_PROGRESS_QUEUED = 1,
    NV2A_PROGRESS_WAKE = -1
};
/* Win64 reads the original PFIFO fields directly. The FIFO owner checks
 * these offsets and the queue bit against its C layout. */
#define SMT9_NV2A_FIFO_THREAD_OFFSET 0x8510
#define SMT9_NV2A_FIFO_KICK_OFFSET 0x8528
#define SMT9_NV2A_FIFO_PROGRESS_BIT 0x4

/* Called with live guest FP state by the Win64 scan. Keep the scheduling
 * path integer-only. Waking the worker and collecting queries stay separate. */
int nv2a_pb_schedule_progress_worker(void);
struct NV2AState;
int nv2a_pb_publish_progress_worker(struct NV2AState *device);
void nv2a_pb_request_progress_without_worker(void);

static FORCEINLINE int nv2a_pb_request_progress_pending(void)
{
    return nv2a_pb_completion_count() != 0;
}

static FORCEINLINE void nv2a_pb_request_progress_observed(void)
{
    nv2a_pb_request_progress_nonempty();
}

static FORCEINLINE int nv2a_pb_request_progress_inline(void)
{
    if (!nv2a_pb_request_progress_pending()) return 0;
    nv2a_pb_request_progress_observed();
    return 1;
}
#else
static inline void nv2a_pb_request_progress_without_worker(void) {}
static inline int nv2a_pb_request_progress_pending(void) { return 0; }
static inline void nv2a_pb_request_progress_observed(void) {}
static inline int nv2a_pb_request_progress_inline(void)
{
    return 0;
}
#endif

#ifdef __cplusplus
}
#endif
#endif
