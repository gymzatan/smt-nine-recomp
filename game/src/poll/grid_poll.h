#ifndef GRID_POLL_H
#define GRID_POLL_H

#include <stdint.h>
#include "../grid_frame.h"
#include "kernel/recomp_continuation.h"
#include "kernel/smt9_scan_stage.h"

enum GridPollStage {
    GRID_POLL_NONE = -1,
    GRID_POLL_HANDOFF_READY = 0x100u,
    GRID_POLL_RELOAD_ONLY = 0x101u
};

typedef struct GridPollContext {
    RecompContFrame *continuation;
    const uint32_t *thread_window;
    uintptr_t observed;
    uint32_t stage;
    uint32_t pending;
    uint32_t faulted;
#if defined(GRID_FAULT_TEST)
    uint32_t target;
#endif
} GridPollContext;

/* Bind a caller-owned stack context before entering native arithmetic.
 * GridFrame.poll_context points at this object; no context is archived. */
void grid_poll_bind(GridPollContext *context, RecompContFrame *continuation);

/* target is the actual guest backedge destination (e.g. F52B0/F52A1).
 * Dispatch and the fault observer publish the original kind-two site.
 * Return 1 to leave native arithmetic and call dispatch after publication.
 * If context->faulted is set, canonical handler edits are already authoritative:
 * reload them rather than publishing stale native/frame values over them. */
int grid_poll(GridFrame *frame, unsigned target);
void grid_poll_dispatch(GridFrame *frame);

/* For the parent's precise fault observer. Returns 1 only on this poll's first
 * fault. Never repeats an observed producer or overwrites canonical state.
 * faulted clears only when binding a fresh thread window. */
int grid_poll_note_fault(GridFrame *frame, unsigned target);

#if defined(GRID_FAULT_TEST)
uint32_t grid_poll_pending_thread(uint32_t fs, GridFrame *frame);
#else
uint32_t grid_poll_pending_thread(uint32_t fs);
#endif
extern const unsigned char grid_poll_thread_fault[];
extern const unsigned char grid_poll_pending_fault[];

#endif
