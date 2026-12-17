#ifndef RECOMP_CONTINUATION_H
#define RECOMP_CONTINUATION_H
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>

typedef struct RecompContLocal {
    const char *name;
    void *address;
    size_t size;
} RecompContLocal;

typedef struct RecompContLocalOffset {
    const char *name;
    size_t offset;
    size_t size;
} RecompContLocalOffset;

typedef union RecompContLocalList {
    const RecompContLocal *absolute;
    const RecompContLocalOffset *relative;
} RecompContLocalList;

typedef struct RecompContFrame {
    uint32_t function;
    uint64_t site;
    RecompContLocalList locals;
    size_t local_count;
    struct RecompContFrame *parent;
    void *jumps;
    void (*on_leave)(struct RecompContFrame *);
    void (*on_unwind)(struct RecompContFrame *);
    int retained; /* Native frame rebuild preserves its guest-owned resources. */
    int relative_locals;
} RecompContFrame;

uint64_t recomp_cont_enter(RecompContFrame *, uint32_t,
                          const RecompContLocal *, size_t);
/* The enclosing native record begins at its RecompContFrame member. */
int recomp_cont_enter_relative(RecompContFrame *, uint32_t,
                               const RecompContLocalOffset *, size_t);
void recomp_cont_leave(RecompContFrame *);
void recomp_cont_site(RecompContFrame *, uint64_t);
void recomp_cont_invalid(void);

#if defined(_MSC_VER)
extern __declspec(thread) RecompContFrame *recomp_cont_head;
#else
extern __thread RecompContFrame *recomp_cont_head;
#endif

static inline void recomp_cont_site_inline(RecompContFrame *frame, uint64_t site)
{
    if (recomp_cont_head != frame) recomp_cont_invalid();
    frame->site = site;
}

#if defined(_MSC_VER)
#define RECOMP_CONT_INLINE __forceinline
#else
#define RECOMP_CONT_INLINE inline
#endif

/* Internal to the checked exit below. The owner must already match. */
void recomp_cont_leave_with_jumps(RecompContFrame *);
static RECOMP_CONT_INLINE void recomp_cont_unlink(RecompContFrame *f) {
    recomp_cont_head = f->parent;
    if (f->on_leave) f->on_leave(f);
}

static RECOMP_CONT_INLINE void recomp_cont_leave_inline(RecompContFrame *f) {
    if (recomp_cont_head != f) {
        recomp_cont_invalid();
        return;
    }
    if (f->jumps) {
        recomp_cont_leave_with_jumps(f);
        return;
    }
    recomp_cont_unlink(f);
}

#undef RECOMP_CONT_INLINE

int recomp_cont_active(void);
int recomp_cont_recovering(uint32_t function);
int recomp_cont_restore_pending(void);
int recomp_cont_snapshot_ready(void);
uint32_t recomp_cont_root_function(void);
/* One pending producer per thread. It must publish before another
 * continuation is entered or the live chain is inspected. */
void recomp_cont_defer(void (*publish)(void));
RecompContFrame *recomp_cont_current(void);
void recomp_cont_jump_bind(RecompContFrame *, uint32_t, uint64_t);
size_t recomp_cont_jump_count(const RecompContFrame *);
uint32_t recomp_cont_jump_buffer(const RecompContFrame *, size_t);
int recomp_cont_jump_known(const RecompContFrame *, uint32_t);
void recomp_cont_unwind(RecompContFrame *, uint32_t);
void recomp_cont_prepare_unwind(RecompContFrame *);
uint64_t recomp_cont_jump_restore(RecompContFrame *, uint32_t);
uint64_t recomp_cont_jump_return(RecompContFrame *);
int recomp_cont_save(FILE *);
int recomp_cont_load(FILE *);
int recomp_cont_validate(FILE *, uint32_t *root_function, uint64_t *leaf_site);
RecompContFrame *recomp_cont_transfer_owner(uint32_t frame_ebp);
void recomp_cont_prepare_transfer(uint32_t frame_ebp, uint32_t target);
void recomp_cont_prepare_jump_transfer(RecompContFrame *owner, uint32_t buffer);
void xbox_ContinueGuestJump(RecompContFrame *owner, uint32_t buffer);
void xbox_ExceptionContinue(uint32_t target, uint32_t frame_ebp);
void recomp_cont_discard_root(void);
#endif
