#pragma once
#include <stdint.h>
#include <stddef.h>
#include "kernel/recomp_fpu_state.h"

typedef struct __declspec(align(16)) GridFrame {
    uint32_t ax, cx, dx, sp, bx, si, di, flags, direction, bp;
    uint32_t pc, error;
    void *poll_context;
    uintptr_t poll_spills;
    unsigned char fx[512];
    uint32_t crt_return, crt_entry_flags, crt_last_fp_pc, crt_ac60_word;
    void **crt_identity_slot;
    uint32_t crt_argument,crt_policy,crt_tail_word,crt_tail_fa,crt_tail_kind;
} GridFrame;

_Static_assert(offsetof(GridFrame, pc) == 40, "assembly resume slot");
_Static_assert(offsetof(GridFrame, poll_context) == 48, "assembly polling context");
_Static_assert(offsetof(GridFrame, fx) == 64, "aligned hardware floating state");
_Static_assert(offsetof(GridFrame, crt_return) == 576, "original math call site");
_Static_assert(offsetof(GridFrame, crt_ac60_word) == 588 && offsetof(GridFrame,crt_identity_slot)==592 && sizeof(GridFrame) == 624,
               "original control-word comparison operand");
void grid_second_pass(GridFrame *frame, unsigned char *memory);
struct RecompContFrame;
typedef struct {
    unsigned char *image;
    RecompFpMetadata metadata;
    void (*publish_entry)(void *);
    void *entry_context;
    int result_ready;
} GridFpTransfer;
int smt9_grid_run_middle(uint64_t site, struct RecompContFrame *cont, uint32_t *locals,
                         GridFpTransfer *fp);
void smt9_grid_materialize_entry_fp(void);

_Static_assert(offsetof(GridFrame,crt_argument)==600 && offsetof(GridFrame,crt_policy)==604 && offsetof(GridFrame,crt_tail_word)==608 && offsetof(GridFrame,crt_tail_fa)==612 && offsetof(GridFrame,crt_tail_kind)==616,"native CRT observation operands");
