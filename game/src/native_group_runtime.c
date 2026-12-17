#include "native_group_runtime.h"
#include "native_block.h"
#include "native_group_index.h"

#include "recomp_types.h"
#include "kernel/recomp_continuation.h"
#include "kernel/kernel.h"
#include "kernel/smt9_scan_stage.h"
#include <stdio.h>
#include <stdlib.h>

typedef struct NativeGroupFunction {
    uint32_t pc, first, count, features, fault_first, fault_count, external_resume;
    uint16_t frame_base, local_words;
} NativeGroupFunction;
typedef struct NativeGroupCall {
    uint32_t function, callee, pc, return_pc;
    // Direct native calls use a one-based descriptor index. Indirect calls use a domain offset.
    uint32_t target_index, target_count, target_slot, argument_slot, kernel_import, fault_slot;
    uint32_t runtime_call, transfer, indexed_first, indexed_count;
} NativeGroupCall;
typedef struct NativeGroupPatchedCall {
    uint32_t function, pc;
    uint64_t archive_site;
} NativeGroupPatchedCall;
enum { NATIVE_GROUP_INDIRECT_TAIL_CALL = 1, NATIVE_GROUP_INHERITED_EBP_CALL };
enum { NATIVE_GROUP_DIRECT_SERVICE = 2 };
enum { NATIVE_GROUP_EXCEPTION_TAIL = 3 };
typedef struct NativeGroupPoll { uint32_t target, function; } NativeGroupPoll;
typedef struct NativeGroupJump {
    uint32_t function, pc, return_pc, buffer_slot, value_slot;
    const unsigned char *call_entry;
} NativeGroupJump;
enum { NATIVE_TRACE_ENTRY = 1, NATIVE_TRACE_RETURN, NATIVE_TRACE_STACK, NATIVE_TRACE_AFTER_CALL };
typedef struct NativeGroupTrace {
    uint32_t function, pc, kind;
    const char *name, *tag;
} NativeGroupTrace;

#include "native_group/resume_sites.inc"
#if defined(NATIVE_GROUP_RESIDENT_IMPORTS) && defined(NATIVE_GROUP_GROW_CALL_LOG_EXIT)
#define NATIVE_GROUP_DEFER_IMPORTS
#endif
#ifdef NATIVE_GROUP_GRID_MIDDLE_EXIT
#include "grid_frame.h"
_Static_assert(NATIVE_GROUP_EBP_SLOT == 6, "street grid relative frame ABI");
#endif

typedef Smt9NativeRegisters NativeGroupRegisters;

#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
typedef struct NativeGroupCallRecord {
    uint32_t return_pc, target, arguments, bp;
} NativeGroupCallRecord;
#endif

typedef struct {
    const uint64_t *origin;
    uint64_t tick, milliseconds;
    uint32_t multiplier;
} NativeWaiterClock;

#ifdef NATIVE_GROUP_RESIDENT_FP_AT
typedef struct __declspec(align(16)) {
    unsigned char host_x87_image[160];
    uint32_t active;
} NativeGroupHardwareFp;
_Static_assert(offsetof(NativeGroupHardwareFp, active) == 160, "native host x87 image ABI");
#endif

typedef struct __declspec(align(16)) NativeGroupState {
    Smt9NativeRegisterView regs;
    uint32_t pc, result, stage, features;
    uintptr_t host_stack;
    unsigned char fx[512];
    unsigned char env[28];
    RecompFpMetadata entry_fp;
    uint16_t raw_control, mmx_tags;
    uint32_t fp_producer;
#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
    uint32_t scan_argument;
#endif
    uint64_t fp_address;
    const uint32_t *thread_window;
    uintptr_t observed;
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    NativeGroupCallRecord *call_begin, *call_cursor;
    uintptr_t call_limit_bias;
#else
    uint32_t call_depth, call_returns[NATIVE_GROUP_MAX_DEPTH];
    uint32_t call_targets[NATIVE_GROUP_MAX_DEPTH];
    uint32_t call_arguments[NATIVE_GROUP_MAX_DEPTH];
#endif
    uint32_t direction;
#ifndef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    uint32_t call_bases[NATIVE_GROUP_MAX_DEPTH];
#endif
    uint32_t published_bp, published_seh, link_runtime;
#ifdef NATIVE_GROUP_TRACE
    uint32_t trace_entries, trace_details, trace_resume;
#endif
    const unsigned char *fp_resume;
    uint32_t logical_root;
#ifdef NATIVE_GROUP_IMPORT_SSE_AT
    uint32_t import_sse_parked;
#endif
    NativeWaiterClock waiter_clock;
#ifdef NATIVE_GROUP_RESIDENT_FP_AT
    NativeGroupHardwareFp *hardware_fp;
#endif
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
    uint32_t service_return;
#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
    NativeGroupActivation *service_parent;
#endif
#endif
#ifdef NATIVE_GROUP_RESIDENT_IMPORTS
    struct NativeGroupStack *owner;
#endif
} NativeGroupState;
#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
_Static_assert(offsetof(NativeGroupState, scan_argument) == NATIVE_GROUP_SCAN_ARGUMENT_AT,
               "native scan argument ABI");
#endif

typedef struct {
    RecompContFrame frame;
    uint32_t target;
    uint32_t entry_sp;
    uint32_t bp;
    uint32_t service_target;
    uint32_t service_return;
} NativeBlockContinuation;

typedef struct {
    Smt9NativeBlockRun run;
    NativeGroupState *group;
    NativeBlockContinuation *continuation;
} ActiveNativeBlock;

static const RecompContLocalOffset dynamic_block_locals[] = {
    {"entry_sp", offsetof(NativeBlockContinuation, entry_sp), sizeof(uint32_t)},
    {"bp", offsetof(NativeBlockContinuation, bp), sizeof(uint32_t)},
    {"service_target", offsetof(NativeBlockContinuation, service_target), sizeof(uint32_t)},
    {"service_return", offsetof(NativeBlockContinuation, service_return), sizeof(uint32_t)}
};

static void enter_dynamic_block_continuation(NativeBlockContinuation *execution)
{
    recomp_cont_enter_relative(&execution->frame, execution->target, dynamic_block_locals,
                               sizeof dynamic_block_locals / sizeof *dynamic_block_locals);
}

static void dynamic_block_site(NativeBlockContinuation *execution, uint64_t site)
{
    if (!execution->frame.function)
        enter_dynamic_block_continuation(execution);
    recomp_cont_site_inline(&execution->frame, site);
}

_Static_assert(SMT9_SCAN_CHECKPOINT == 1 && SMT9_SCAN_HOOK == 2 && SMT9_SCAN_GPU == 3 &&
               SMT9_SCAN_PENDING_THREAD == 4 && SMT9_SCAN_WAITERS == 5 &&
               SMT9_KPCR_CURRENT_THREAD_OFFSET == 0x28 && SMT9_KTHREAD_APC_PENDING_OFFSET == 0x49,
               "dynamic Win64 scan ABI");

static RECOMP_TLS ActiveNativeBlock *active_native_block;
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
// Continuations on this page must keep their addresses until their group has left.
static RECOMP_TLS NativeGroupActivation group_spill_page[NATIVE_GROUP_MAX_DEPTH];
static RECOMP_TLS int group_spill_in_use;
#endif

typedef struct NativeGroupStack {
    NativeGroupActivation local[NATIVE_GROUP_MAX_DEPTH];
#ifdef NATIVE_GROUP_DEFER_IMPORTS
    NativeGroupActivation *exposed_import;
    int inside_import;
#endif
    NativeGroupState *state;
    size_t active;
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    NativeGroupCallRecord inline_log[NATIVE_GROUP_MAX_DEPTH + 1];
    NativeGroupActivation *first_page;
    NativeGroupActivation **pages;
    size_t page_count, page_capacity;
#endif
} NativeGroupStack;

#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
#define GROUP_RETURN(frame, i) ((frame)->call_begin[i].return_pc)
#define GROUP_TARGET(frame, i) ((frame)->call_begin[i].target)
#define GROUP_ARGUMENTS(frame, i) ((frame)->call_begin[i].arguments)
#define GROUP_BP(frame, i) ((frame)->call_begin[i].bp)

static size_t group_depth(const NativeGroupState *frame)
{
    return (size_t)(frame->call_cursor - frame->call_begin);
}

static void bind_call_log(NativeGroupState *frame, NativeGroupCallRecord *begin, size_t capacity)
{
    /* The first record in the allocation precedes the logical journal.
     * A short native return may inspect it before testing for an outer exit. */
    begin[-1].return_pc = 0;
    frame->call_begin = begin;
    /* Reserve the last slot exactly as in the native growth check. */
    frame->call_limit_bias = (uintptr_t)0 - (uintptr_t)(begin + capacity - 1);
}

static size_t group_capacity(const NativeGroupState *frame)
{
    const uintptr_t limit = (uintptr_t)0 - frame->call_limit_bias;
    return (limit - (uintptr_t)frame->call_begin) / sizeof *frame->call_begin + 1;
}

static void set_group_depth(NativeGroupState *frame, size_t depth)
{
    frame->call_cursor = frame->call_begin + depth;
}

static void grow_call_log(NativeGroupStack *stack)
{
    NativeGroupState *frame = stack->state;
    const size_t capacity = group_capacity(frame);
    const size_t depth = group_depth(frame);
    if (capacity > (SIZE_MAX / sizeof *frame->call_begin - 1) / 2)
        recomp_cont_invalid();
    const size_t size = (capacity * 2 + 1) * sizeof *frame->call_begin;
    NativeGroupCallRecord *log;
    if (frame->call_begin == stack->inline_log + 1) {
        log = malloc(size);
        if (!log)
            recomp_cont_invalid();
        memcpy(log + 1, frame->call_begin, depth * sizeof *log);
    } else {
        log = realloc(frame->call_begin - 1, size);
        if (!log)
            recomp_cont_invalid();
    }
    bind_call_log(frame, log + 1, capacity * 2);
    set_group_depth(frame, depth);
}

#else
#define GROUP_RETURN(frame, i) ((frame)->call_returns[i])
#define GROUP_TARGET(frame, i) ((frame)->call_targets[i])
#define GROUP_ARGUMENTS(frame, i) ((frame)->call_arguments[i])
#define GROUP_BP(frame, i) ((frame)->call_bases[i])
#define group_depth(frame) ((frame)->call_depth)
#define group_capacity(frame) NATIVE_GROUP_MAX_DEPTH
#define set_group_depth(frame, depth) ((frame)->call_depth = (uint32_t)(depth))
#endif

static void release_group_stack(RecompContFrame *root)
{
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    NativeGroupStack *stack = (NativeGroupStack *)root;
    if (stack->state->call_begin != stack->inline_log + 1)
        free(stack->state->call_begin - 1);
    for (size_t i = 0; i < stack->page_count; ++i) {
        NativeGroupActivation *page = stack->pages[i];
        if (page == group_spill_page)
            group_spill_in_use = 0;
        else
            free(page);
    }
    if (stack->pages != &stack->first_page)
        free(stack->pages);
#else
    (void)root;
#endif
}

void smt9_native_group_capture_apc_ebp(const RecompContFrame *caller, uint32_t *ebp)
{
    _Static_assert(offsetof(NativeGroupStack, local) == 0 &&
                   offsetof(NativeGroupActivation, cont) == 0, "root owns group storage");
    if (!caller || !caller->relative_locals)
        return;
    const uintptr_t locals = (uintptr_t)caller->locals.relative;
    const uintptr_t start = (uintptr_t)native_group_locals;
    if (locals < start || locals - start > sizeof native_group_locals)
        return;
    for (const RecompContFrame *frame = caller; frame; frame = frame->parent) {
        if (frame->on_leave == release_group_stack) {
            const NativeGroupStack *stack = (const NativeGroupStack *)frame;
            *ebp = stack->state->regs.bp;
            return;
        }
    }
    recomp_cont_invalid();
}

#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
static __declspec(noinline) NativeGroupActivation *allocate_group_activation_page(NativeGroupStack *stack)
{
    // Allocated pages keep suspended continuation records at stable addresses.
    if (stack->page_count == stack->page_capacity) {
        size_t capacity = stack->page_capacity;
        if (capacity > SIZE_MAX / sizeof *stack->pages / 2)
            recomp_cont_invalid();
        capacity *= 2;
        NativeGroupActivation **pages;
        if (stack->pages == &stack->first_page) {
            pages = malloc(capacity * sizeof *pages);
        } else {
            pages = realloc(stack->pages, capacity * sizeof *pages);
        }
        if (!pages)
            recomp_cont_invalid();
        if (stack->pages == &stack->first_page)
            pages[0] = stack->first_page;
        stack->pages = pages;
        stack->page_capacity = capacity;
    }
    NativeGroupActivation *slots;
    if (!group_spill_in_use) {
        group_spill_in_use = 1;
        slots = group_spill_page;
    } else {
        slots = malloc(sizeof stack->local);
        if (!slots)
            recomp_cont_invalid();
    }
    stack->pages[stack->page_count++] = slots;
    return slots;
}
#endif

static __forceinline NativeGroupActivation *group_activation(NativeGroupStack *stack, size_t index)
{
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    if (index >= NATIVE_GROUP_MAX_DEPTH) {
        const size_t page = index / NATIVE_GROUP_MAX_DEPTH - 1;
        NativeGroupActivation *slots = page == stack->page_count
            ? allocate_group_activation_page(stack) : stack->pages[page];
        return slots + index % NATIVE_GROUP_MAX_DEPTH;
    }
#endif
    return stack->local + index;
}

_Static_assert(offsetof(NativeGroupState, regs.gpr) == 0 &&
               offsetof(NativeGroupState, regs.flags) == 28 &&
               offsetof(NativeGroupState, regs.bp) == 36 &&
               offsetof(NativeGroupState, pc) == 40 &&
               offsetof(NativeGroupState, stage) == 48 &&
               offsetof(NativeGroupState, host_stack) == 56 &&
               offsetof(NativeGroupState, fx) == 64 &&
               offsetof(NativeGroupState, env) == 576, "native group assembly ABI");

_Static_assert(offsetof(RecompGprState, r_eax) == 0 &&
               offsetof(RecompGprState, r_ecx) == 4 &&
               offsetof(RecompGprState, r_edx) == 8 &&
               offsetof(RecompGprState, r_esp) == 12 &&
               offsetof(RecompGprState, r_ebx) == 16 &&
               offsetof(RecompGprState, r_esi) == 20 &&
               offsetof(RecompGprState, r_edi) == 24, "native guest register ABI");

void native_run_group(NativeGroupState *, unsigned char *);
#ifdef NATIVE_GROUP_RESIDENT_FP_AT
_Static_assert(offsetof(NativeGroupState, hardware_fp) == NATIVE_GROUP_RESIDENT_FP_AT,
               "native x87 residency ABI");
#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
_Static_assert(offsetof(NativeGroupState, service_return) == NATIVE_GROUP_RESIDENT_FP_AT + 8,
               "native direct service origin ABI");
#endif
void native_flush_resident_fp(NativeGroupState *, NativeGroupHardwareFp *);
#endif
extern unsigned char native_group_code_begin[], native_group_code_end[];

typedef struct NativeGroupFpProducer {
    const unsigned char *host;
    uint32_t pc;
    uint16_t guest_opcode;
    uint16_t clear_mmx_on_fault;
} NativeGroupFpProducer;

typedef struct NativeGroupFaultSite {
    const unsigned char *host, *divide_exit, *retry;
    uint32_t pc, first, count;
    uint16_t state_flags;
    uint8_t repeat_kind;
    uint16_t fp_owner_count;
    uint32_t fp_owner_first;
} NativeGroupFaultSite;

typedef struct NativeGroupFpResume {
    uint32_t function, pc;
    const unsigned char *host;
} NativeGroupFpResume;

#include "native_group/fault_sites.inc"

static NativeGroupIndex native_fault_by_ip;
static NativeGroupIndex native_x87_by_owner;
static NativeGroupIndex native_call_by_pc;
static NativeGroupIndex native_call_by_return;

static uint64_t owner_address_key(uint32_t owner, uint32_t address)
{
    return ((uint64_t)owner << 32) | address;
}

int smt9_native_group_prepare(void)
{
    const size_t faults = sizeof native_group_fault_sites / sizeof *native_group_fault_sites;
    const size_t calls = sizeof native_group_calls / sizeof *native_group_calls - 1;
    size_t fp_owners = 0;
    for (size_t i = 0; i < faults; ++i)
        fp_owners += native_group_fault_sites[i].fp_owner_count;

    if (!native_group_index_allocate(&native_fault_by_ip, faults) ||
        !native_group_index_allocate(&native_x87_by_owner, fp_owners) ||
        !native_group_index_allocate(&native_call_by_pc, calls) ||
        !native_group_index_allocate(&native_call_by_return, calls))
        return 0;
    for (size_t i = 0; i < faults; ++i) {
        const NativeGroupFaultSite *site = native_group_fault_sites + i;
        native_group_index_add(&native_fault_by_ip, (uintptr_t)site->host, i + 1);
        for (uint16_t owner = 0; owner < site->fp_owner_count; ++owner) {
            const uint32_t function = native_group_fp_owners[site->fp_owner_first + owner];
            native_group_index_add(&native_x87_by_owner, owner_address_key(function, site->pc), 1);
        }
    }
    for (size_t i = 0; i < calls; ++i) {
        const NativeGroupCall *call = native_group_calls + i;
        native_group_index_add(&native_call_by_pc, owner_address_key(call->function, call->pc), (uintptr_t)call);
        native_group_index_add(&native_call_by_return, owner_address_key(call->function, call->return_pc), (uintptr_t)call);
    }
    return 1;
}

_Static_assert(offsetof(NativeGroupState, regs.fs_base) == NATIVE_GROUP_FS_BASE_AT &&
               offsetof(NativeGroupState, features) == NATIVE_GROUP_FEATURES_AT &&
               offsetof(NativeGroupState, raw_control) == NATIVE_GROUP_RAW_CONTROL_AT &&
               offsetof(NativeGroupState, mmx_tags) == NATIVE_GROUP_RAW_CONTROL_AT + 2 &&
               offsetof(NativeGroupState, fp_resume) == NATIVE_GROUP_FP_RESUME_AT &&
               offsetof(NativeGroupState, fp_producer) == NATIVE_GROUP_FP_PRODUCER_AT &&
               offsetof(NativeGroupState, fp_address) == NATIVE_GROUP_FP_ADDRESS_AT,
               "native group floating publication ABI");
_Static_assert(offsetof(NativeGroupState, thread_window) == NATIVE_GROUP_POLL_WINDOW_AT &&
               offsetof(NativeGroupState, observed) == NATIVE_GROUP_POLL_OBSERVED_AT &&
               offsetof(NativeGroupState, waiter_clock) == NATIVE_GROUP_FP_RESUME_AT + 16 &&
               offsetof(NativeWaiterClock, origin) == 0 &&
               offsetof(NativeWaiterClock, tick) == 8 &&
               offsetof(NativeWaiterClock, milliseconds) == 16 &&
               offsetof(NativeWaiterClock, multiplier) == 24, "native group scheduler ABI");
_Static_assert(
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
               offsetof(NativeGroupState, call_begin) == NATIVE_GROUP_LOG_BEGIN_AT &&
               offsetof(NativeGroupState, call_cursor) == NATIVE_GROUP_LOG_CURSOR_AT &&
               offsetof(NativeGroupState, call_limit_bias) == NATIVE_GROUP_LOG_LIMIT_BIAS_AT &&
               sizeof(NativeGroupCallRecord) == 16 &&
               offsetof(NativeGroupCallRecord, target) == 4 &&
               offsetof(NativeGroupCallRecord, arguments) == 8 &&
               offsetof(NativeGroupCallRecord, bp) == 12 &&
#else
               offsetof(NativeGroupState, call_depth) == NATIVE_GROUP_CALL_DEPTH_AT &&
               offsetof(NativeGroupState, call_returns) == NATIVE_GROUP_CALL_RETURNS_AT &&
               offsetof(NativeGroupState, call_targets) == NATIVE_GROUP_CALL_TARGETS_AT &&
               offsetof(NativeGroupState, call_arguments) == NATIVE_GROUP_CALL_ARGUMENTS_AT &&
               offsetof(NativeGroupState, call_bases) == NATIVE_GROUP_CALL_BASES_AT &&
#endif
               offsetof(NativeGroupState, direction) == NATIVE_GROUP_DIRECTION_AT &&
               offsetof(NativeGroupState, published_bp) == NATIVE_GROUP_PUBLISHED_BP_AT &&
               offsetof(NativeGroupState, published_seh) == NATIVE_GROUP_PUBLISHED_SEH_AT,
               "native group call journal ABI");
#ifdef NATIVE_GROUP_RUNTIME_LINKS
_Static_assert(offsetof(NativeGroupState, link_runtime) == NATIVE_GROUP_LINK_RUNTIME_AT,
               "native group runtime dispatch ABI");
#endif
#ifdef NATIVE_GROUP_TRACE
_Static_assert(offsetof(NativeGroupState, trace_entries) == NATIVE_GROUP_LINK_RUNTIME_AT + 4 &&
               offsetof(NativeGroupState, trace_details) == NATIVE_GROUP_LINK_RUNTIME_AT + 8 &&
               offsetof(NativeGroupState, trace_resume) == NATIVE_GROUP_LINK_RUNTIME_AT + 12,
               "native group trace ABI");
#endif
#ifdef NATIVE_GROUP_IMPORT_SSE_AT
_Static_assert(offsetof(NativeGroupState, import_sse_parked) == NATIVE_GROUP_IMPORT_SSE_AT,
               "native parked import SSE ABI");
#endif
#ifdef NATIVE_GROUP_LOGICAL_ROOT_AT
_Static_assert(offsetof(NativeGroupState, logical_root) == NATIVE_GROUP_LOGICAL_ROOT_AT,
               "native group logical owner ABI");
#endif

typedef struct NativeX87RetryPatch {
    uint32_t instruction;
    uint16_t opcode, padding;
    uint32_t data, reserved;
    uint64_t retry;
} NativeX87RetryPatch;

_Static_assert(offsetof(NativeX87RetryPatch, instruction) == 0 &&
               offsetof(NativeX87RetryPatch, opcode) == 4 &&
               offsetof(NativeX87RetryPatch, data) == 8 &&
               offsetof(NativeX87RetryPatch, retry) == 16, "native group retry ABI");

static int in_native_group(uintptr_t ip)
{
    return ip - (uintptr_t)native_group_code_begin <
           (uintptr_t)native_group_code_end - (uintptr_t)native_group_code_begin;
}

static inline void stage_group_fp(NativeGroupState *frame, const RecompFpuState *fp)
{
    /* FLDENV installs the guest masks after FXRSTOR. An already pending
     * exception must first be delivered by a waiting guest instruction. */
    recomp_fp_save_extended_images(frame->fx, frame->env, fp);
}

__declspec(noinline) void smt9_native_stage_group_fp(NativeGroupState *frame)
{
    RecompFpuState fp;
    recomp_fp_capture_image(&fp);
    frame->entry_fp = g_fp_metadata;
    frame->raw_control = fp.control;
#ifdef NATIVE_GROUP_MMX
    frame->mmx_tags = fp.tag == 0 && !(fp.status & 0x3800u);
#endif
    frame->fp_producer = 0;
    /* A native memory x87 operation writes R9D and clears this marker. A pure
     * register x87 operation leaves the architectural data address alone. */
    frame->fp_address = UINT64_C(0x100000000) | fp.data_pointer;
    stage_group_fp(frame, &fp);
}

enum { NATIVE_ARITHMETIC_FLAGS = 0x8d5u };

static uint32_t poll_compare_flags(uint32_t flags, uint32_t left, uint32_t right)
{
    const uint32_t result = left - right;
    /* PUSHFQ clears RF and VM. Preserve the other control bits. */
    return (flags & ~(NATIVE_ARITHMETIC_FLAGS | 0x30000u)) |
           (left < right ? 1u : 0u) | (RECOMP_PARITY8(result) ? 0x4u : 0u) |
           ((left ^ right ^ result) & 0x10u) | (result == 0 ? 0x40u : 0u) |
           ((result >> 24) & 0x80u) |
           (((left ^ right) & (left ^ result)) >> 20 & 0x800u);
}

static uint32_t native_rflags(uint32_t guest_flags)
{
    return (guest_flags & NATIVE_ARITHMETIC_FLAGS) | 0x202u;
}

static uint32_t guest_eflags(uint32_t hardware_flags)
{
    return (g_eflags & ~NATIVE_ARITHMETIC_FLAGS) | (hardware_flags & NATIVE_ARITHMETIC_FLAGS);
}

#ifdef NATIVE_GROUP_FLAGS_STACK
uint32_t smt9_native_read_eflags(const NativeGroupState *frame, uint32_t hardware_flags)
{
    return recomp_eflags_snapshot(guest_eflags(hardware_flags), frame->direction);
}

uint32_t smt9_native_write_eflags(NativeGroupState *frame, uint32_t value, uint32_t width)
{
    recomp_write_eflags(value, width);
    frame->direction = (uint32_t)g_df;
    return native_rflags(g_eflags);
}
#endif

#ifdef NATIVE_GROUP_CPUID
void smt9_native_cpuid(uint32_t leaf, uint32_t result[4])
{
    recomp_cpuid(leaf, &result[0], &result[1], &result[2], &result[3]);
}
#endif

static __forceinline void load_group(NativeGroupState *frame, uint32_t live_bp, int fp_ready,
                                     const uint64_t **waiter_origin, int bind_window)
{
    /* The Win64 group entry selects only OF and the five SAHF bits. */
    frame->regs.flags = g_eflags;
    frame->regs.fs_base = (frame->features & NATIVE_GROUP_FEATURE_FS) ? g_fs_base : 0;
    if (frame->features & NATIVE_GROUP_FEATURE_BP_STATE) {
        frame->regs.bp = live_bp;
        frame->published_bp = g_ebp;
        frame->published_seh = g_seh_ebp;
    } else {
        frame->regs.bp = (frame->features & NATIVE_GROUP_FEATURE_INHERITED_BP) ? g_seh_ebp : g_ebp;
#ifdef NATIVE_GROUP_ARGUMENT_HOOKS
        frame->published_bp = g_ebp;
#endif
    }
    if (frame->features & NATIVE_GROUP_FEATURE_DIRECTION)
        frame->direction = (uint32_t)g_df;
    if ((frame->features & NATIVE_GROUP_FEATURE_FP) && !fp_ready)
        smt9_native_stage_group_fp(frame);
    if (bind_window && (frame->features & NATIVE_GROUP_FEATURE_POLL)) {
        frame->thread_window = waiter_origin ? smt9_scan_thread_window(waiter_origin)
                                            : smt9_scan_rebind_thread_window();
    }
}

static __forceinline void publish_flags_and_base(const NativeGroupState *frame, uint32_t flags, uint32_t bp)
{
    if (frame->features & NATIVE_GROUP_FEATURE_BP_STATE) {
        g_ebp = frame->published_bp;
        g_seh_ebp = frame->published_seh;
    } else if (!(frame->features & NATIVE_GROUP_FEATURE_INHERITED_BP)) {
        g_ebp = bp;
    }
    g_eflags = guest_eflags(flags);
}

static __forceinline void publish_group_flags_and_base(const NativeGroupState *frame, uint32_t flags, uint32_t bp)
{
    publish_flags_and_base(frame, flags, bp);
    if (frame->features & NATIVE_GROUP_FEATURE_DIRECTION)
        g_df = (int)frame->direction;
}

static void publish_guest_registers(const NativeGroupRegisters *regs)
{
    g_eax = regs->ax;
    g_ecx = regs->cx;
    g_edx = regs->dx;
    g_esp = regs->sp;
    g_ebx = regs->bx;
    g_esi = regs->si;
    g_edi = regs->di;
}

static void decode_group_fp(const NativeGroupState *frame, const void *fx, RecompFpMetadata meta,
                            RecompFpuState *fp)
{
    recomp_fp_load_extended(fx, fp);
#ifdef NATIVE_GROUP_MMX
    // FXSAVE marks occupancy but cannot encode the legacy MMX valid tags.
    if (frame->mmx_tags && ((const uint8_t *)fx)[4] == 0xff && !(fp->status & 0x3800u))
        fp->tag = 0;
#endif
    if (fp->control == recomp_fp_control_readout(frame->raw_control))
        fp->control = frame->raw_control;
    fp->instruction_pointer = meta.instruction_pointer;
    fp->data_pointer = meta.data_pointer;
    fp->opcode = meta.opcode;
    fp->code_selector = meta.code_selector;
    fp->data_selector = meta.data_selector;
}

static __declspec(noinline) void publish_group_fp(const NativeGroupState *frame, const void *fx,
                                                 RecompFpMetadata meta)
{
    RecompFpuState fp;
    decode_group_fp(frame, fx, meta, &fp);
    recomp_fp_restore(&fp, 1);
}

static RecompFpMetadata producer_metadata(const NativeGroupState *frame,
                                          const NativeGroupFpProducer *producer, uint64_t address)
{
    RecompFpMetadata fp = frame->entry_fp;
    if (producer->host) {
        fp.instruction_pointer = producer->pc;
        fp.opcode = producer->guest_opcode;
        fp.code_selector = 8;
    }
    if (address <= UINT32_MAX) {
        fp.data_pointer = (uint32_t)address;
        fp.data_selector = 0x10;
    }
    return fp;
}

static void reuse_group_fp_image(NativeGroupState *frame, RecompFpMetadata meta)
{
    unsigned char *fx = frame->fx;
    RecompFpuState fp;
    fp.control = recomp_fp_get16(fx);
    fp.status = recomp_fp_get16(fx + 2);
    const unsigned top = (fp.status >> 11) & 7u;
    if (fp.control == recomp_fp_control_readout(frame->raw_control))
        fp.control = frame->raw_control;

    uint16_t tags = 0;
#ifdef NATIVE_GROUP_MMX
    if (!(frame->mmx_tags && fx[4] == 0xff && !top))
#endif
    for (unsigned logical = 0; logical < 8; ++logical) {
        const unsigned physical = (top + logical) & 7u;
        tags |= (uint16_t)(recomp_fp_extended_slot_tag(fx, logical, physical) << (2 * physical));
    }

    fp.instruction_pointer = meta.instruction_pointer;
    fp.data_pointer = meta.data_pointer;
    fp.opcode = meta.opcode;
    fp.code_selector = meta.code_selector;
    fp.data_selector = meta.data_selector;
    fp.mxcsr = recomp_fp_get32(fx + 24);
    const uint16_t masked = (uint16_t)(recomp_fp_control_readout(fp.control) | 0x3fu);
    recomp_fp_write_extended_header(fx, &fp, masked);
    recomp_fp_write_environment(frame->env, &fp, 0, tags);
    for (unsigned logical = 0; logical < 8; ++logical) {
        recomp_fp_put16(fx + 42 + 16 * logical, 0);
        recomp_fp_put32(fx + 44 + 16 * logical, 0);
    }
    memset(fx + 160 + sizeof fp.xmm, 0, sizeof frame->fx - 160 - sizeof fp.xmm);

    frame->entry_fp = meta;
    frame->raw_control = fp.control;
#ifdef NATIVE_GROUP_MMX
    frame->mmx_tags = !tags && !top;
#endif
    frame->fp_producer = 0;
    frame->fp_address = UINT64_C(0x100000000) | meta.data_pointer;
}

#ifdef NATIVE_GROUP_LEGACY_X87_IMAGE_AT
_Static_assert(offsetof(NativeGroupState, entry_fp) == NATIVE_GROUP_ENTRY_FP_AT &&
               sizeof(RecompFpMetadata) == 16 &&
               NATIVE_GROUP_LEGACY_X87_IMAGE_AT - offsetof(NativeGroupState, fx) ==
               160 + sizeof(((RecompFpuState *)0)->xmm) &&
               NATIVE_GROUP_LEGACY_X87_IMAGE_AT + 108 <=
               offsetof(NativeGroupState, fx) + sizeof(((NativeGroupState *)0)->fx),
               "native legacy x87 image staging");

void smt9_native_x87_image(NativeGroupState *frame, uint32_t producer, uint64_t address, uint32_t operation)
{
    unsigned char *image = (unsigned char *)frame + NATIVE_GROUP_LEGACY_X87_IMAGE_AT;
    RecompFpuState fp;
    const int narrow = operation & 1;
    if (producer >= sizeof native_group_fp_producers / sizeof *native_group_fp_producers)
        recomp_cont_invalid();
    RecompFpMetadata meta = producer_metadata(frame, native_group_fp_producers + producer, address);
    decode_group_fp(frame, frame->fx, meta, &fp);
    if (!(operation & 2)) {
        fp.tag = recomp_fp_get16(image + 8);
        recomp_fp_save_legacy(image, &fp, narrow);
        return;
    }

    recomp_fp_load_legacy(image, &fp, narrow);
    frame->entry_fp = (RecompFpMetadata){
        .instruction_pointer = fp.instruction_pointer, .data_pointer = fp.data_pointer,
        .opcode = fp.opcode, .code_selector = fp.code_selector, .data_selector = fp.data_selector
    };
    frame->fp_address = UINT64_C(0x100000000) | fp.data_pointer;
    frame->raw_control = fp.control;
    frame->mmx_tags = fp.tag == 0 && !(fp.status & 0x3800u);
    stage_group_fp(frame, &fp);
}
#endif

static RecompFpMetadata completed_group_fp(const NativeGroupState *frame)
{
    if (frame->fp_producer >= sizeof native_group_fp_producers / sizeof *native_group_fp_producers)
        recomp_cont_invalid();
    return producer_metadata(frame, native_group_fp_producers + frame->fp_producer,
                             frame->fp_address);
}

static void publish_completed_group_fp(void *context)
{
    NativeGroupState *frame = context;
#ifdef NATIVE_GROUP_RESIDENT_FP_AT
    if (frame->hardware_fp->active)
        native_flush_resident_fp(frame, frame->hardware_fp);
#endif
    publish_group_fp(frame, frame->fx, completed_group_fp(frame));
}

static const NativeGroupFaultSite *find_fault_site(uintptr_t ip)
{
    const size_t match = native_group_index_find(&native_fault_by_ip, ip);
    return match ? native_group_fault_sites + match - 1 : NULL;
}

static const NativeGroupFpProducer *find_fault_producer(const NativeGroupFaultSite *site, const CONTEXT *cpu)
{
    const uint32_t *history = native_group_fault_history + site->first;
    if (site->count == 1)
        return native_group_fp_producers + history[0];
    if (site->state_flags & NATIVE_GROUP_FAULT_MATRIX_RESUME) {
        // Only direct entry at this instruction can skip its immediate predecessor.
        return native_group_fp_producers + history[(uint32_t)cpu->R8 != site->pc];
    }
    if (site->state_flags & NATIVE_GROUP_FAULT_FP_FROM_ADDRESS) {
        // The sorted pair is the entry image followed by one memory producer.
        // Writing R9D clears the entry marker, even for the address 0xffffffff.
        return native_group_fp_producers + history[cpu->R9 <= UINT32_MAX];
    }
    const uint32_t identity = (uint32_t)cpu->R8;
    uint32_t first = 0, end = site->count;
    while (first < end) {
        const uint32_t middle = first + (end - first) / 2;
        const uint32_t producer = history[middle];
        if (producer == identity)
            return native_group_fp_producers + identity;
        if (producer < identity)
            first = middle + 1;
        else
            end = middle;
    }
    return NULL;
}

#ifdef NATIVE_GROUP_MATRIX_FIRST_OBSERVER
static void restore_matrix_operand(const NativeGroupFaultSite *site, CONTEXT *cpu)
{
    const uint32_t index = site->pc - NATIVE_GROUP_MATRIX_FIRST_OBSERVER;
    const uint32_t distance = native_matrix_operands[index].distance;
    // A later continuation skipped this operand and still owns its entry FDP.
    if (!distance || (uint32_t)cpu->R8 > site->pc - distance)
        return;
    const uint32_t base = (uint32_t)(native_matrix_operands[index].use_bp ? cpu->Rbp : cpu->Rax);
    cpu->R9 = base + (uint32_t)native_matrix_operands[index].displacement;
    // Freeze the committed address across retries that may change EAX/EBP.
    // This marker is after its source but before the current instruction,
    // so it cannot be mistaken for a direct entry or skip the next operand.
    cpu->R8 = site->pc - 1;
}
#endif

static int is_x87_exception(DWORD code)
{
    switch (code) {
    case EXCEPTION_FLT_DENORMAL_OPERAND:
    case EXCEPTION_FLT_DIVIDE_BY_ZERO:
    case EXCEPTION_FLT_INEXACT_RESULT:
    case EXCEPTION_FLT_INVALID_OPERATION:
    case EXCEPTION_FLT_OVERFLOW:
    case EXCEPTION_FLT_STACK_CHECK:
    case EXCEPTION_FLT_UNDERFLOW:
        return 1;
    }
    return 0;
}

#ifdef NATIVE_GROUP_POSE_FP
unsigned smt9_pose_f32_compare(double left, double right);

unsigned smt9_native_pose_extend(double *output, uint32_t operand)
{
    float input;
    DWORD fault;
    memcpy(&input, &operand, sizeof input);
    __try {
        *output = (double)input;
    } __except (is_x87_exception(fault = GetExceptionCode()) ? EXCEPTION_EXECUTE_HANDLER :
                                                              EXCEPTION_CONTINUE_SEARCH) {
        return fault;
    }
    return 0;
}

unsigned smt9_native_pose_compare(const unsigned char *source, uint32_t operand)
{
    DWORD fault;
    float input;
    memcpy(&input, &operand, sizeof input);
    unsigned cc;
    __try {
        const double left = recomp_fp80_load(source);
        cc = smt9_pose_f32_compare(left, (double)input) & 0x4500u;
    } __except (is_x87_exception(fault = GetExceptionCode()) ? EXCEPTION_EXECUTE_HANDLER :
                                                              EXCEPTION_CONTINUE_SEARCH) {
        return fault;
    }
    return cc;
}
#endif

uint64_t smt9_native_scaled_store(const unsigned char *raw_input)
{
    DWORD fault;
    __try {
        const float narrowed = (float)recomp_fp80_load(raw_input);
        const float scaled = narrowed * 0.75f;
        uint32_t bits;
        memcpy(&bits, &scaled, sizeof bits);
        return bits;
    } __except (is_x87_exception(fault = GetExceptionCode()) ? EXCEPTION_EXECUTE_HANDLER :
                                                              EXCEPTION_CONTINUE_SEARCH) {
        return (uint64_t)fault << 32;
    }
}

static unsigned native_block_repeat_pointers(uintptr_t pc)
{
    if (!pc)
        return 0;
    /* The instruction jump table also identifies the live biased pointers. */
    for (unsigned i = 0; i < SMT9_NATIVE_REPEAT_FORMS; ++i)
        if (smt9_native_block_repeat_instructions[i] == pc)
            return (i & SMT9_NATIVE_REPEAT_SOURCE) ? 2 : 1;
    return 0;
}

static int native_block_fault(EXCEPTION_POINTERS *exception,
                              Smt9GridExceptionConsumer consume, LONG *result)
{
    ActiveNativeBlock *active = active_native_block;
    if (!active || !active->run.host_stack)
        return 0;
    const CONTEXT *cpu = exception->ContextRecord;
    const DWORD code = exception->ExceptionRecord->ExceptionCode;
    const int divide = code == EXCEPTION_INT_DIVIDE_BY_ZERO || code == EXCEPTION_INT_OVERFLOW;
    if (!divide && code != EXCEPTION_ACCESS_VIOLATION && code != STATUS_GUARD_PAGE_VIOLATION)
        return 0;
    const uintptr_t ip = (uintptr_t)cpu->Rip;
    const unsigned repeat = divide ? 0 : native_block_repeat_pointers(ip);
    const int scan = ip == (uintptr_t)smt9_native_block_thread_access ||
                     ip == (uintptr_t)smt9_native_block_pending_access;
    uint32_t pc;
    if (divide)
        pc = smt9_native_block_divide_fault_pc(active->run.block, ip);
    else if (repeat)
        pc = active->run.next_pc;
    else if (ip == (uintptr_t)smt9_native_block_ret_access)
        pc = (uint32_t)cpu->R11;
    else if (ip == (uintptr_t)smt9_native_block_call_access)
        pc = (uint32_t)cpu->R8;
    else if (scan)
        pc = (uint32_t)cpu->R11;
    else
        pc = smt9_native_block_memory_fault_pc(active->run.block, ip);
    if (!pc)
        return 0;
    if (cpu->R14 != (uintptr_t)&active->run ||
        active->run.host_stack != cpu->Rsp + (repeat ? sizeof(uintptr_t) : 0) ||
        cpu->R15 != (uintptr_t)g_xbox_mem_offset)
        return -1;
    if (divide) {
        exception->ContextRecord->R10 = cpu->R11;
        exception->ContextRecord->R11 = pc;
        exception->ContextRecord->Rip = (uintptr_t)smt9_native_block_divide_gate;
        *result = EXCEPTION_CONTINUE_EXECUTION;
        return 1;
    }
    NativeGroupRegisters regs = {
        (uint32_t)cpu->Rax, (uint32_t)cpu->Rcx, (uint32_t)cpu->Rdx, (uint32_t)cpu->R12,
        (uint32_t)cpu->Rbx, (uint32_t)cpu->Rsi, (uint32_t)cpu->Rdi,
        scan ? (uint32_t)cpu->R13 : repeat ? (uint32_t)cpu->R11 : cpu->EFlags, 0, (uint32_t)cpu->Rbp
    };
    if (repeat) {
        regs.cx += (uint32_t)cpu->R13;
        regs.di -= (uint32_t)cpu->R15;
        if (repeat == 2)
            regs.si -= (uint32_t)cpu->R15;
    }
    if (pc == active->run.repeat_compare_pc)
        regs.flags = active->run.repeat_compare_flags;
    if (scan) {
        active->continuation->bp = regs.bp;
        dynamic_block_site(active->continuation, UINT64_C(0x200000000) | pc);
    } else if (!active->continuation->frame.function) {
        enter_dynamic_block_continuation(active->continuation);
    }
    publish_guest_registers(&regs);
    publish_flags_and_base(active->group, regs.flags, regs.bp);
    *result = consume(exception);
    if (!scan && !repeat && cpu->Rip == ip && *result == EXCEPTION_CONTINUE_EXECUTION)
        exception->ContextRecord->Rip = smt9_native_block_memory_retry(active->run.block, ip);
    if (scan && *result == EXCEPTION_CONTINUE_EXECUTION) {
        /* Finish the observation on retry, then return to the dispatcher to
         * rebind before entering another linked block. */
        active->run.thread_window = NULL;
        recomp_cont_site_inline(&active->continuation->frame, 0);
    }
    if (*result == EXCEPTION_CONTINUE_SEARCH)
        fprintf(stderr, "[NATIVE] dynamic code fault at guest PC %08X\n", pc);
    return 1;
}

#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
static void expose_scan_fault(NativeGroupState *, const NativeGroupFaultSite *, const NativeGroupRegisters *);
#endif

int smt9_native_group_try_exception(EXCEPTION_POINTERS *exception, Smt9GridExceptionConsumer consume, LONG *result)
{
    CONTEXT *cpu = exception->ContextRecord;
    if (!in_native_group((uintptr_t)cpu->Rip))
        return native_block_fault(exception, consume, result);
    DWORD code = exception->ExceptionRecord->ExceptionCode;
    const int divide_error = code == EXCEPTION_INT_DIVIDE_BY_ZERO || code == EXCEPTION_INT_OVERFLOW;
    const int x87_error = is_x87_exception(code);
    if (!divide_error && !x87_error && code != EXCEPTION_ACCESS_VIOLATION &&
        code != STATUS_GUARD_PAGE_VIOLATION)
        return 0;

    const NativeGroupFaultSite *site = find_fault_site((uintptr_t)cpu->Rip);
    const NT_TIB *tib = (const NT_TIB *)NtCurrentTeb();
    uintptr_t top = (uintptr_t)tib->StackBase;
    uintptr_t owner = (uintptr_t)cpu->R14;
    if (!site || owner < (uintptr_t)tib->StackLimit || owner > top - sizeof(NativeGroupState) ||
        owner <= (uintptr_t)cpu->Rsp)
        return -1;
    NativeGroupState *frame = (NativeGroupState *)owner;
    if (frame->host_stack != (uintptr_t)cpu->Rsp ||
        (uintptr_t)cpu->R15 != (uintptr_t)g_xbox_mem_offset)
        return -1;
    if (divide_error) {
        if (!site->divide_exit)
            return 0;
        /* Reenter the generated epilogue before calling guest SEH. Its
         * handlers may wait, save a checkpoint or unwind the host stack. */
        cpu->Rip = (uintptr_t)site->divide_exit;
        *result = EXCEPTION_CONTINUE_EXECUTION;
        return 1;
    }
    const int floating = (frame->features & NATIVE_GROUP_FEATURE_FP) != 0;
    if (site->state_flags & NATIVE_GROUP_FAULT_HOST_SSE) {
        if (!floating || !x87_error)
            return 0;
        /* The guest read completed. Resume the SSE cleanup with the same
         * error result as the former protected Windows helper. */
        cpu->R10 = code;
        cpu->Rip = (uintptr_t)site->retry;
        *result = EXCEPTION_CONTINUE_EXECUTION;
        return 1;
    }
    if (x87_error && (!floating || !site->fp_owner_count))
        return 0;
    const NativeGroupFpProducer *producer = NULL;
    if (floating) {
        producer = find_fault_producer(site, cpu);
        if (!producer)
            return -1;
#ifdef NATIVE_GROUP_MATRIX_FIRST_OBSERVER
        if (site->state_flags & NATIVE_GROUP_FAULT_MATRIX_RESUME)
            restore_matrix_operand(site, cpu);
#endif
        // Only a completed producer can override the entry's MMX tags.
        if (producer->clear_mmx_on_fault)
            frame->mmx_tags = 0;
    }
    if (x87_error) {
        // The normal epilogue captures the pending x87 state and restores
        // Windows' floating-point state before entering the guest dispatcher.
        frame->pc = site->pc;
        frame->stage = code;
        frame->fp_producer = (uint32_t)(producer - native_group_fp_producers);
        frame->result = NATIVE_GROUP_X87_EXCEPTION_EXIT;
        cpu->Rip = (uintptr_t)native_x87_exception_exit;
        *result = EXCEPTION_CONTINUE_EXECUTION;
        return 1;
    }
    NativeX87RetryPatch patch;
    RecompFpMetadata meta;
    if (floating) {
        meta = producer_metadata(frame, producer, cpu->R9);
        patch = (NativeX87RetryPatch){
            .instruction = meta.instruction_pointer,
            .opcode = meta.opcode,
            .data = meta.data_pointer + (cpu->R9 <= UINT32_MAX ? (uint32_t)cpu->R15 : 0)
        };
        if (producer->host) {
            patch.instruction = (uint32_t)(uintptr_t)producer->host;
            const unsigned char *opcode = producer->host;
            if ((*opcode & 0xf0u) == 0x40u)
                ++opcode;
            patch.opcode = (uint16_t)(((*opcode & 7u) << 8) | opcode[1]);
        }
    }
    NativeGroupRegisters regs = {
        (uint32_t)cpu->Rax, (uint32_t)cpu->Rcx, (uint32_t)cpu->Rdx, (uint32_t)cpu->R12,
        (uint32_t)cpu->Rbx, (uint32_t)cpu->Rsi, (uint32_t)cpu->Rdi,
        site->state_flags & NATIVE_GROUP_FAULT_SAVED_FLAGS ? (uint32_t)cpu->R11 : cpu->EFlags, 0, (uint32_t)cpu->Rbp
    };
    /* SETO in AL and LAHF in AH give bit 9 set and bit 1 clear.
     * A full PUSHFQ always sets bit 1. A deferred operand holds only 0 or 1. */
    if ((site->state_flags & NATIVE_GROUP_FAULT_POLL_FLAGS) && (cpu->R11 & 0x202u) == 0x200u) {
        regs.flags = (cpu->EFlags & ~(NATIVE_ARITHMETIC_FLAGS | 0x30000u)) |
                     ((uint32_t)(cpu->R11 >> 8) & 0xd5u) | (((uint32_t)cpu->R11 & 1u) << 11);
        cpu->R11 = regs.flags;
    }
    if ((site->state_flags & NATIVE_GROUP_FAULT_POLL_FLAGS) && cpu->R11 <= 1) {
        /* Recover the arithmetic flags before the observer can edit the operands. */
        switch (site->pc) {
#define RESTORE_POLL_COMPARE(address, left, right) \
        case address: regs.flags = poll_compare_flags(cpu->EFlags, regs.left, right); break;
        NATIVE_GROUP_DEFERRED_POLL_COMPARE_CASES(RESTORE_POLL_COMPARE)
#undef RESTORE_POLL_COMPARE
        /* DEC leaves CF unchanged. The saved counter is already decremented. */
#define RESTORE_POLL_DECREMENT(address, reg) \
        case address: \
            regs.flags = (poll_compare_flags(cpu->EFlags, regs.reg + 1u, 1u) & ~1u) | (uint32_t)cpu->R11; \
            break;
        NATIVE_GROUP_DEFERRED_POLL_DECREMENT_CASES(RESTORE_POLL_DECREMENT)
#undef RESTORE_POLL_DECREMENT
        case NATIVE_GROUP_WORD_TEST_PC:
            /* TEST AX,AX uses bit 15 for the sign and the low byte for parity. */
            regs.flags = poll_compare_flags(cpu->EFlags, (uint32_t)(int16_t)regs.ax, 0);
            break;
        case NATIVE_GROUP_BYTE_TEST_PC:
            /* TEST DL,DL has the same flags as comparing sign-extended DL with zero. */
            regs.flags = poll_compare_flags(cpu->EFlags, (uint32_t)(int8_t)regs.dx, 0);
            break;
        default: return -1;
        }
        cpu->R11 = regs.flags;
    }
    if (site->state_flags & NATIVE_GROUP_FAULT_COMPARE_FLAGS)
        regs.flags = _byteswap_ulong((uint32_t)(cpu->R10 >> 32));
    if (site->repeat_kind) {
        /* Keep the hardware context biased for instruction restart, while
         * publishing the guest pointers and residual count to the consumer. */
        regs.cx += (uint32_t)cpu->R13;
        regs.di -= (uint32_t)cpu->R15;
        if (site->repeat_kind == 2)
            regs.si -= (uint32_t)cpu->R15;
    }
#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
    /* A parked return starts at the faultable CMP. Later instructions
     * own their live flags. Restore the entry bits for the handler and
     * any retry before the parked image is exposed below. */
    if (frame->result == NATIVE_GROUP_SOUND_SSE_IN_FRAME && frame->pc == site->pc) {
        cpu->EFlags = (cpu->EFlags & ~NATIVE_ARITHMETIC_FLAGS) | (frame->regs.flags & NATIVE_ARITHMETIC_FLAGS);
        regs.flags = cpu->EFlags;
    }
#endif
    uintptr_t host_stack = (uintptr_t)cpu->Rsp;
    const unsigned deferred_pose = site->state_flags & NATIVE_GROUP_FAULT_DEFERRED_X87;
    const unsigned restore_arithmetic_flags =
        (deferred_pose && (site->state_flags & NATIVE_GROUP_FAULT_SAVED_FLAGS)) ||
        (site->state_flags & NATIVE_GROUP_FAULT_APU_TAIL_FLAGS);
    if (restore_arithmetic_flags)
        cpu->EFlags = (cpu->EFlags & ~NATIVE_ARITHMETIC_FLAGS) | (regs.flags & NATIVE_ARITHMETIC_FLAGS);
    if (deferred_pose) {
        if (!floating)
            return -1;
        uint8_t *stage = (uint8_t *)(host_stack + NATIVE_GROUP_POSE_STAGE_AT);
        const unsigned pose_slot = site->state_flags & NATIVE_GROUP_FAULT_HARDWARE_POSE;
        if (pose_slot && (*stage == NATIVE_GROUP_POSE_REUSED_STAGE ||
                          *stage == NATIVE_GROUP_POSE_HARDWARE_STAGE)) {
            /* Publish the completed FLD before dispatching the right read
             * fault. The first load retained a normal binary32 or signed
             * zero. Repeated loads already have the value in the free slot. */
            M128A *slots = cpu->FltSave.FloatRegisters;
            M128A value = slots[7];
            if (*stage == NATIVE_GROUP_POSE_HARDWARE_STAGE) {
                float input;
                memcpy(&input, (const void *)(host_stack + NATIVE_GROUP_POSE_SLOT_AT), sizeof(input));
                recomp_fp80_store(&value, (double)input);
            }
            const unsigned status = cpu->FltSave.StatusWord;
            const unsigned top = ((status >> 11) - 1u) & 7u;
            memmove(slots + 1, slots, 7 * sizeof(*slots));
            slots[0] = value;
            cpu->FltSave.TagWord |= (uint8_t)(1u << top);
            cpu->FltSave.StatusWord = (uint16_t)((status & 0xc7ffu) | (top << 11));
        } else {
            const unsigned char *env = (const unsigned char *)(host_stack + NATIVE_GROUP_FAULT_ENV_AT);
            cpu->FltSave.ControlWord = recomp_fp_get16(env);
            cpu->FltSave.StatusWord = recomp_fp_get16(env + 4);
        }
        /* Retry publishes the live state and reuses the widened-value slot
         * for its pointer patch. The comparison must read x87 thereafter. */
        *stage = 0;
    }
    publish_guest_registers(&regs);
    publish_group_flags_and_base(frame, regs.flags, regs.bp);
    if (floating) {
#if defined(NATIVE_GROUP_IMPORT_SSE_AT) || defined(NATIVE_GROUP_SOUND_SSE_IN_FRAME)
        int parked = 0;
#ifdef NATIVE_GROUP_IMPORT_SSE_AT
        parked = frame->import_sse_parked;
        frame->import_sse_parked = 0;
#endif
#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
        if (frame->result == NATIVE_GROUP_SOUND_SSE_IN_FRAME) {
            if (frame->features & NATIVE_GROUP_FEATURE_POLL)
                frame->thread_window = smt9_scan_rebind_thread_window();
            frame->result = 0;
            parked = 1;
        }
#endif
        if (parked) {
            /* The interrupted integer run still has the Windows MXCSR.
             * Rebuild the two host values before exposing guest state. */
            memcpy((void *)host_stack, frame->hardware_fp->host_x87_image, sizeof(uint16_t));
            memcpy((void *)(host_stack + 24), &cpu->MxCsr, sizeof(cpu->MxCsr));
            /* Expose all guest lanes before the handler can edit them.
             * The retry now uses hardware, including the live x87 masks. */
            cpu->MxCsr = cpu->FltSave.MxCsr = recomp_fp_get32(frame->fx + 24);
            memcpy(cpu->FltSave.XmmRegisters, frame->fx + 160, sizeof(((RecompFpuState *)0)->xmm));
        }
#endif
        publish_group_fp(frame, &cpu->FltSave, meta);
    }
#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
    if (site->pc >= 0x1be1fcu && site->pc <= 0x1be218u)
        expose_scan_fault(frame, site, &regs);
#endif
    *result = consume(exception);
    if (*result == EXCEPTION_CONTINUE_EXECUTION && in_native_group((uintptr_t)cpu->Rip)) {
        if ((uintptr_t)cpu->Rsp != host_stack || (uintptr_t)cpu->R14 != owner)
            return -1;
        if (site->state_flags & NATIVE_GROUP_FAULT_MATRIX_BASES) {
            // The handler may have changed either guest pointer before retry.
            cpu->R10 = cpu->R15 + (uint32_t)cpu->Rbp;
            cpu->R11 = cpu->R15 + (uint32_t)cpu->Rax;
        }
        /* A retried or emulated resource read may have queued an APC. */
        if (site->state_flags & NATIVE_GROUP_FAULT_RESOURCE_SCAN)
            cpu->R13 = (uintptr_t)frame->thread_window;
        /* The handler may have changed live control flags. */
        if (site->state_flags & NATIVE_GROUP_FAULT_POLL_FLAGS)
            cpu->R11 |= UINT64_C(1) << NATIVE_GROUP_POLL_FULL_FLAGS_BIT;
        if ((site->state_flags & NATIVE_GROUP_FAULT_MIX_POLL_STORE) &&
            cpu->Rip == (uintptr_t)NATIVE_GROUP_MIX_POLL_STORE_NEXT)
            cpu->Rip = (uintptr_t)NATIVE_GROUP_MIX_POLL_BRANCH_ENTRY;
        if (restore_arithmetic_flags)
            cpu->R11 = cpu->EFlags;
        if (site->retry && cpu->Rip == (uintptr_t)site->host)
            cpu->Rip = (uintptr_t)site->retry;
        /* Some MMIO handlers consume the instruction and advance the context.
         * Restore the pointers before resuming at the handler-selected address. */
        if (floating) {
            /* Keep the original producer identity across the retry. */
            cpu->R8 = (uint32_t)cpu->R8;
            patch.retry = cpu->Rip;
            memcpy((void *)(uintptr_t)(cpu->Rsp + NATIVE_GROUP_FAULT_PATCH_AT), &patch, sizeof patch);
            cpu->Rip = (uintptr_t)native_retry_after_x87;
        }
    }
    return 1;
}

static const NativeGroupFunction *find_function(uint32_t pc)
{
    const size_t bucket = (pc >> NATIVE_GROUP_FUNCTION_BUCKET_SHIFT) - NATIVE_GROUP_FUNCTION_FIRST_BUCKET;
    if (bucket < sizeof native_group_function_bounds / sizeof *native_group_function_bounds - 1) {
        size_t first = native_group_function_bounds[bucket];
        size_t end = native_group_function_bounds[bucket + 1];
        while (first < end) {
            const size_t mid = first + (end - first) / 2;
            const NativeGroupFunction *entry = native_group_functions + mid;
            if (entry->pc == pc)
                return entry;
            if (entry->pc < pc)
                first = mid + 1;
            else
                end = mid;
        }
    }
    recomp_cont_invalid();
}

_Static_assert(sizeof(NativeGroupFunction) == 32 &&
               sizeof(((NativeGroupActivation *)0)->locals) / sizeof(uint32_t) <= UINT16_MAX,
               "native group frame descriptor");

static uint64_t enter_group_frame(NativeGroupActivation *activation, const NativeGroupFunction *description,
                                  uint32_t flags, uint32_t bp, uint32_t seh)
{
    // The group shares a maximum-sized activation. The descriptor bounds this function's slots.
    memset(activation->locals, 0, NATIVE_GROUP_INLINE_LOCAL_WORDS * sizeof(uint32_t));
    if (description->local_words > NATIVE_GROUP_INLINE_LOCAL_WORDS)
        memset(activation->locals + NATIVE_GROUP_INLINE_LOCAL_WORDS, 0,
               (description->local_words - NATIVE_GROUP_INLINE_LOCAL_WORDS) * sizeof(uint32_t));
    /* No binding can match a plain return until the parent is linked. */
    activation->active_binding = UINT64_C(1) << 32;
    activation->locals[5] = flags & 1u;
    activation->tracks_ebp = description->frame_base != 0;
    if (activation->tracks_ebp)
        activation->locals[NATIVE_GROUP_EBP_SLOT] =
            description->frame_base == NATIVE_GROUP_EBP_FROM_SEH ? seh : bp;
    else if (description->fault_count ||
             (description->features & (NATIVE_GROUP_FEATURE_INHERITED_BP | NATIVE_GROUP_FEATURE_ARCHIVE_SEH_BP)))
        activation->locals[NATIVE_GROUP_EBP_SLOT] = seh;
    if (!recomp_cont_enter_relative(&activation->cont, description->pc, native_group_locals + description->first,
                                     description->count))
        return 0;
#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
    const size_t jumps = recomp_cont_jump_count(&activation->cont);
    for (size_t i = 0; i < jumps; ++i)
        recomp_bind_native_jump(recomp_cont_jump_buffer(&activation->cont, i));
#endif
    return activation->cont.site;
}

#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
static const NativeGroupJump *find_crt_jump(uint32_t function, uint32_t pc)
{
    for (const NativeGroupJump *jump = native_group_jumps;
         jump < native_group_jumps + sizeof native_group_jumps / sizeof *native_group_jumps;
         ++jump) {
        if (jump->function == function && jump->pc == pc)
            return jump;
    }
    return NULL;
}

static void transfer_guest_jump(NativeGroupActivation *owner, const NativeGroupJump *jump)
{
    if (!recomp_guest_longjmp(owner->locals[jump->buffer_slot], owner->locals[jump->value_slot]))
        recomp_cont_invalid();
}

static void call_crt_jump(NativeGroupState *frame, NativeGroupActivation *owner)
{
    const NativeGroupJump *jump = find_crt_jump(owner->cont.function, frame->pc);
    if (!jump)
        recomp_cont_invalid();
    owner->locals[jump->buffer_slot] = frame->stage;
    if (jump->call_entry) {
        recomp_cont_jump_bind(&owner->cont, frame->stage, UINT64_C(0x400000000) | frame->pc);
        recomp_bind_native_jump(frame->stage);
        frame->fp_resume = jump->call_entry;
    } else {
        owner->locals[jump->value_slot] = (uint32_t)frame->observed;
        recomp_cont_site(&owner->cont, UINT64_C(0x100000000) | frame->pc);
        transfer_guest_jump(owner, jump);
    }
}
#endif

static const NativeGroupCall *find_call(uint32_t function, uint32_t address, int return_address)
{
    const NativeGroupIndex *index = return_address ? &native_call_by_return : &native_call_by_pc;
    const size_t match = native_group_index_find(index, owner_address_key(function, address));
    if (!match)
        recomp_cont_invalid();
    // Both indexes refer directly to immutable process-local call descriptors.
    return (const NativeGroupCall *)(uintptr_t)match;
}

static inline const NativeGroupCall *find_live_service(uint32_t function, uint32_t first)
{
    if (first >= NATIVE_GROUP_SERVICE_CALL_COUNT)
        recomp_cont_invalid();

    const NativeGroupCall *call = &native_group_calls[first];
    if (call->function == function)
        return call;

    const uint32_t pc = call->pc;
    const NativeGroupCall *end = native_group_calls + NATIVE_GROUP_SERVICE_CALL_COUNT;
    for (++call; call != end && call->pc == pc; ++call) {
        if (call->function == function)
            return call;
    }
    recomp_cont_invalid();
}

#ifdef NATIVE_GROUP_PATCHED_CALLS
static __declspec(noinline) uint64_t patched_call_site(const NativeGroupCall *call, uint64_t site)
{
    const size_t count = sizeof native_group_patched_calls / sizeof *native_group_patched_calls;
    for (size_t i = 0; i < count; ++i) {
        const NativeGroupPatchedCall *patched = native_group_patched_calls + i;
        if (patched->function == call->function && patched->pc == call->pc)
            return patched->archive_site;
    }
    return site;
}
#endif

static __forceinline uint64_t call_site(const NativeGroupCall *call)
{
    _Static_assert(NATIVE_GROUP_TAIL_RETURN == 0x80000000u, "native tail archive kind");
    const uint64_t tail = (uint64_t)(call->return_pc & NATIVE_GROUP_TAIL_RETURN) << 2;
    const uint64_t site = UINT64_C(0x100000000) | tail | call->pc;
#ifdef NATIVE_GROUP_PATCHED_CALLS
    if (call->pc >= native_group_patched_calls[0].pc)
        return patched_call_site(call, site);
#endif
    return site;
}

#ifdef NATIVE_GROUP_PATCHED_CALLS
static uint32_t patched_call_address(uint32_t function, uint64_t saved)
{
    const size_t count = sizeof native_group_patched_calls / sizeof *native_group_patched_calls;
    for (size_t i = 0; i < count; ++i) {
        const NativeGroupPatchedCall *patched = native_group_patched_calls + i;
        if (patched->function == function && patched->archive_site == saved)
            return patched->pc;
    }
    return 0;
}
#endif

static int native_target_in_range(uint32_t first, uint32_t count, uint32_t target)
{
    const uint32_t *targets = native_group_call_targets;
    uint32_t end = first + count;
    while (first < end) {
        const uint32_t mid = first + (end - first) / 2;
        if (targets[mid] == target)
            return 1;
        if (targets[mid] < target)
            first = mid + 1;
        else
            end = mid;
    }
    return 0;
}

static int has_native_target(const NativeGroupCall *call, uint32_t target)
{
    return native_target_in_range(call->target_index, call->target_count, target) ||
           native_target_in_range(call->indexed_first, call->indexed_count, target);
}

static uint32_t call_callee(const NativeGroupCall *call, const uint32_t *selected_target)
{
    if (call->callee)
        return call->callee;
    const uint32_t target = *selected_target;
    if (has_native_target(call, target))
        return target;
    recomp_cont_invalid();
}

static inline const NativeGroupFunction *call_callee_description(const NativeGroupCall *call, uint32_t target)
{
    if (call->callee)
        return native_group_functions + (call->target_index - 1);
    return find_function(target);
}

static inline void bind_group_call(NativeGroupActivation *parent, const NativeGroupCall *call,
                                   uint32_t target, uint64_t site)
{
    /* Variable fields follow the fixed flag locals. Both slot numbers
     * fit in a local index as checked by the frame descriptor assertion. */
    parent->active_binding = call->return_pc | ((uint64_t)call->target_slot << 32) |
                             ((uint64_t)call->argument_slot << 48);
    parent->active_target = target;
    parent->active_site = site;
}

static inline int active_group_call(NativeGroupActivation *parent,
    uint32_t return_pc, const uint32_t *reported_target, const NativeGroupActivation *child,
    const NativeGroupCall **first_changed)
{
    /* Only a linked parent can have a nonzero return. Refresh the live
     * locals below even when no descriptor lookup is needed. */
    if (parent->active_return && parent->active_return == return_pc && parent->active_site == parent->cont.site &&
        (!parent->active_target_slot || *reported_target == parent->active_target))
        return 1;

    const NativeGroupCall *call = find_call(parent->cont.function, return_pc, 1);
    const uint32_t target = call_callee(call, reported_target);
    const uint64_t site = call_site(call);
    if (site != parent->cont.site || target != child->cont.function) {
        *first_changed = call;
        return 0;
    }
    bind_group_call(parent, call, target, site);
    return 1;
}

/* Specialize the shared walk once per exit. The overlapping portion can
 * fit in the inline page even if the journal or the old chain is deeper.
 * A caller that already resolved the changed edge needs only live bases
 * refreshed on the checked direct prefix. */
static __forceinline size_t sync_group_prefix(NativeGroupStack *stack, const NativeGroupState *frame,
                                             size_t limit, int local, const NativeGroupCall **first_changed)
{
    size_t common = 1;
    while (common < limit) {
        const size_t slot = common - 1;
        NativeGroupActivation *parent = local ? &stack->local[slot] : group_activation(stack, slot);
        const NativeGroupActivation *child = local ? &stack->local[common] : group_activation(stack, common);
        const uint32_t ret = GROUP_RETURN(frame, slot);
        /* Direct calls without locals have both slot fields clear. */
        if (first_changed && (parent->active_binding != ret || parent->active_site != parent->cont.site)) {
            if (!active_group_call(parent, ret, &GROUP_TARGET(frame, slot), child, first_changed))
                break;
            if (parent->active_target_slot)
                parent->locals[parent->active_target_slot] = parent->active_target;
            if (parent->active_argument_slot)
                parent->locals[parent->active_argument_slot] = GROUP_ARGUMENTS(frame, slot);
        }
        if (parent->tracks_ebp)
            parent->locals[NATIVE_GROUP_EBP_SLOT] = GROUP_BP(frame, slot);
        ++common;
    }
    return common;
}

static int resume_service_call(const NativeGroupState *frame, const NativeGroupCall *call,
                               const NativeGroupActivation *parent)
{
    if (call->runtime_call == NATIVE_GROUP_DIRECT_SERVICE)
        return 1;
    if (!call->runtime_call)
        return call->kernel_import != 0;
    const uint32_t target = parent->locals[call->target_slot];
    if (!frame->link_runtime || !has_native_target(call, target))
        return 1;
    return !(frame->features & NATIVE_GROUP_FEATURE_FP) &&
           (find_function(target)->features & NATIVE_GROUP_FEATURE_FP);
}

static inline void observe_resolved_native_service(uint32_t pc, uint32_t target)
{
    RECOMP_ICALL_OBSERVE_SITE(pc, target);
    RECOMP_ICALL_OBSERVE(target, RECOMP_ICALL_SEEN_RESOLVED);
}

static void call_resolved_native_service(uint32_t pc, uint32_t target, recomp_func_t entry)
{
    observe_resolved_native_service(pc, target);
    RECOMP_ABI_ICALL(target, entry);
}

static void reload_dynamic_control(Smt9NativeRegisterView *regs, uint32_t bp)
{
    regs->flags = native_rflags(g_eflags);
    regs->fs_base = g_fs_base;
    regs->bp = bp;
}

static uint32_t resume_dynamic_divide(uint32_t pc, uint32_t *bp)
{
    const uint32_t target = xbox_CpuException(EXCEPTION_INT_DIVIDE_BY_ZERO, pc, *bp);
    *bp = g_ebp;
    return target;
}

static void call_dynamic_block(NativeGroupState *frame, const NativeGroupCall *call,
                               uint32_t target, uint32_t *live_bp)
{
    if (!recomp_cont_recovering(target))
        RECOMP_BEFORE_ICALL(target);
    NativeBlockContinuation execution;
    execution.frame.function = 0;
    execution.target = target;
    execution.entry_sp = g_esp;
    execution.bp = *live_bp;
    execution.service_target = 0;
    execution.service_return = 0;
    /* The native blocks only need an archive frame when control becomes
     * observable. A saved call still claims its frame before entering code. */
    uint64_t resume = 0;
    if (recomp_cont_restore_pending()) {
        enter_dynamic_block_continuation(&execution);
        resume = execution.frame.site;
    }
    uint32_t pc = target;
    if (resume) {
        if (!(uint32_t)resume)
            recomp_cont_invalid();
        if (resume >> 32 == 2) {
            pc = (uint32_t)resume;
            smt9_scan_service(SMT9_SCAN_ENTRY, 0);
        } else if (resume >> 32 == 1 && execution.service_return) {
            const recomp_func_t entry = recomp_resolve_indirect(execution.service_target);
            if (!entry)
                recomp_cont_invalid();
            call_resolved_native_service((uint32_t)resume, execution.service_target, entry);
            pc = execution.service_return;
        } else if (resume >> 32 == 3) {
            pc = resume_dynamic_divide((uint32_t)resume, &execution.bp);
        } else {
            recomp_cont_invalid();
        }
        recomp_cont_site_inline(&execution.frame, 0);
    }
    ActiveNativeBlock active = {
        .run = {
            .regs.gpr = frame->regs.gpr,
            .forward_budget = SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS,
            .entry_sp = execution.entry_sp,
            .thread_window = smt9_scan_rebind_thread_window()
        },
        .group = frame,
        .continuation = &execution
    };
    reload_dynamic_control(&active.run.regs, execution.bp);
    ActiveNativeBlock *const previous = active_native_block;
    active_native_block = &active;
    int resolved_call = 0;
    __try {
        for (;;) {
            const uintptr_t bias = (uintptr_t)g_xbox_mem_offset;
            active.run.block = smt9_native_block_entry(pc, bias);
            if (!active.run.block)
                recomp_cont_invalid();
            if (resolved_call)
                smt9_native_block_admit_call(active.run.block);
            active.run.block_pc = pc;
            smt9_run_native_block(smt9_native_block_code(active.run.block), &active.run, bias);
            if (active.run.exit == SMT9_NATIVE_BLOCK_INVALID_TARGET)
                recomp_cont_invalid();
            pc = active.run.block_pc;
            uint32_t next = active.run.next_pc;
            if (active.run.exit == SMT9_NATIVE_BLOCK_RETURN && active.run.return_stack_address == execution.entry_sp) {
                if (next != call->return_pc)
                    recomp_cont_invalid();
                break;
            }
            if (active.run.exit == SMT9_NATIVE_BLOCK_DIVIDE) {
                execution.bp = active.run.regs.bp;
                publish_flags_and_base(frame, active.run.regs.flags, execution.bp);
                dynamic_block_site(&execution, UINT64_C(0x300000000) | next);
                pc = resume_dynamic_divide(next, &execution.bp);
                recomp_cont_site_inline(&execution.frame, 0);
                reload_dynamic_control(&active.run.regs, execution.bp);
                active.run.thread_window = smt9_scan_rebind_thread_window();
                active.run.forward_budget = SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS;
                resolved_call = 0;
                continue;
            }
            const int calling = active.run.exit == SMT9_NATIVE_BLOCK_CALL;
            const recomp_func_t entry = calling ? recomp_resolve_indirect(next) : NULL;
            if (entry) {
                execution.service_target = next;
                execution.service_return = active.run.call_return_pc;
                execution.bp = active.run.regs.bp;
                publish_flags_and_base(frame, active.run.regs.flags, active.run.regs.bp);
                dynamic_block_site(&execution, UINT64_C(0x100000000) | active.run.call_instruction);
                call_resolved_native_service(active.run.call_instruction, execution.service_target, entry);
                recomp_cont_site_inline(&execution.frame, 0);
                reload_dynamic_control(&active.run.regs, execution.bp);
                next = execution.service_return;
            }
            const int observed_poll = active.run.exit == SMT9_NATIVE_BLOCK_POLL;
            const int at_poll = observed_poll || next <= pc || !--active.run.forward_budget;
            if (at_poll) {
                const uint32_t stage = observed_poll ? active.run.scan_stage : SMT9_SCAN_ENTRY;
                if (stage != SMT9_NATIVE_BLOCK_IDLE_POLL) {
                    execution.bp = active.run.regs.bp;
                    publish_flags_and_base(frame, active.run.regs.flags, active.run.regs.bp);
                    dynamic_block_site(&execution, UINT64_C(0x200000000) | next);
                    smt9_scan_service(stage, observed_poll ? active.run.scan_observed : 0);
                    recomp_cont_site_inline(&execution.frame, 0);
                    reload_dynamic_control(&active.run.regs, execution.bp);
                }
                active.run.forward_budget = SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS;
            }
            if (entry || at_poll)
                active.run.thread_window = smt9_scan_rebind_thread_window();
            resolved_call = calling && !entry;
            pc = next;
        }
    } __finally {
        active_native_block = previous;
    }
    publish_flags_and_base(frame, active.run.regs.flags, active.run.regs.bp);
    *live_bp = active.run.regs.bp;
    if (execution.frame.function)
        recomp_cont_leave(&execution.frame);
}

static int call_service_with_native_fp(NativeGroupState *frame, const NativeGroupCall *call,
                                       uint32_t target, recomp_func_t entry)
{
    int untouched = 0;
    xbox_DeferGuestFp(publish_completed_group_fp, frame);
    __try {
        if (call->runtime_call == NATIVE_GROUP_DIRECT_SERVICE) {
            RECOMP_ABI_ICALL(target, entry);
        } else {
            /* The deferred non-direct entry was returned by the import resolver. */
            observe_resolved_native_service(call->pc, target);
            RECOMP_CHECKED_CALL(target, entry, RECOMP_BEFORE_KERNEL_IMPORT);
        }
    } __finally {
        if (AbnormalTermination()) {
#ifdef NATIVE_GROUP_DEFER_IMPORTS
            recomp_cont_current();
#endif
            xbox_MaterializeGuestFp();
        }
        untouched = xbox_EndDeferredGuestFp();
    }
#ifdef NATIVE_GROUP_RESIDENT_FP_AT
    if (frame->hardware_fp->active) {
        if (untouched) {
            if (frame->fp_producer ||
                frame->fp_address != (UINT64_C(0x100000000) | frame->entry_fp.data_pointer)) {
                frame->entry_fp = completed_group_fp(frame);
                frame->fp_address = UINT64_C(0x100000000) | frame->entry_fp.data_pointer;
                frame->fp_producer = 0;
            }
        } else {
            // The observer may have replaced the guest image with a saved context.
            native_flush_resident_fp(frame, frame->hardware_fp);
        }
        return untouched;
    }
#endif
    if (untouched)
        reuse_group_fp_image(frame, completed_group_fp(frame));
    return untouched;
}

static __forceinline int finish_service(NativeGroupState *frame, NativeGroupActivation *parent,
                                        uint32_t return_pc, int fp_ready)
{
    recomp_cont_site(&parent->cont, 0);
    frame->pc = return_pc;
    return fp_ready;
}

#ifdef NATIVE_GROUP_DIRECT_SERVICES
static __forceinline int call_direct_service(NativeGroupState *frame, NativeGroupActivation *parent,
                                             const NativeGroupCall *call, uint32_t target, int publish_fp)
{
    int fp_ready = 0;
    int preserves_fp = 0;
    const recomp_func_t entry = native_group_direct_entry(target, &preserves_fp);
    const uint32_t return_pc = call->return_pc;
    if (!entry || !return_pc)
        recomp_cont_invalid();
    if (publish_fp && !preserves_fp)
        publish_completed_group_fp(frame);
    recomp_cont_site(&parent->cont, call_site(call));
    if (publish_fp && preserves_fp)
        fp_ready = call_service_with_native_fp(frame, call, target, entry);
    else
        RECOMP_ABI_ICALL(target, entry);
    return finish_service(frame, parent, return_pc, fp_ready);
}
#endif

#ifdef NATIVE_GROUP_DEFER_IMPORTS
static __forceinline void record_import(NativeGroupState *frame, const NativeGroupCall *call);
#endif

/* The resident import entry knows the call kind before crossing into C.
 * Keep its resolver, observation, exception and continuation handling shared
 * with normal exits and restored calls. */
static __forceinline int call_service(NativeGroupState *frame, NativeGroupActivation *parent,
                                      const NativeGroupCall *call, uint32_t *live_bp,
                                      int publish_fp, int resident_import)
{
    int fp_ready = 0;
#ifdef NATIVE_GROUP_DIRECT_SERVICES
    if (!resident_import && call->runtime_call == NATIVE_GROUP_DIRECT_SERVICE)
        return call_direct_service(frame, parent, call, call->callee, publish_fp);
#endif
    const uint32_t return_pc = call->return_pc;
    {
        const uint32_t target = parent ? parent->locals[call->target_slot] : frame->stage;
        int preserves_fp = 0;
        const recomp_func_t entry = (resident_import || call->kernel_import)
            ? xbox_kernel_resolve_import(call->kernel_import, target, publish_fp ? &preserves_fp : NULL)
            : recomp_resolve_indirect(target);
        if (publish_fp && !preserves_fp)
            publish_completed_group_fp(frame);
        if (!entry && (resident_import || !call->runtime_call || call->kernel_import || RECOMP_ICALL_IS_KERNEL(target)))
            recomp_cont_invalid();
        if (!return_pc && (!entry || entry != recomp_lookup_kernel(target)))
            recomp_cont_invalid();
#ifdef NATIVE_GROUP_DEFER_IMPORTS
        if (!parent) {
            record_import(frame, call);
            if (!preserves_fp)
                recomp_cont_current();
        } else
#endif
            recomp_cont_site(&parent->cont, call_site(call));
        if (preserves_fp) {
            fp_ready = call_service_with_native_fp(frame, call, target, entry);
        } else if (entry) {
            call_resolved_native_service(call->pc, target, entry);
        } else {
            RECOMP_ICALL_OBSERVE_SITE(call->pc, target);
            call_dynamic_block(frame, call, target, live_bp);
            RECOMP_ICALL_OBSERVE(target, RECOMP_ICALL_SEEN_RESOLVED);
        }
    }
    /* Only a non-returning kernel service may enter with no return PC. */
    if (!return_pc)
        recomp_cont_invalid();
#ifdef NATIVE_GROUP_DEFER_IMPORTS
    if (!parent) {
        NativeGroupStack *stack = frame->owner;
        stack->inside_import = 0;
        parent = stack->exposed_import;
        if (!parent) {
            frame->pc = return_pc;
            return fp_ready;
        }
    }
#endif
    return finish_service(frame, parent, return_pc, fp_ready);
}

static __forceinline int dispatch_live_service(NativeGroupState *frame, NativeGroupActivation *leaf,
                                               uint32_t *live_bp, int publish_fp, int resident_import,
                                               uint32_t first)
{
    const NativeGroupCall *call = leaf ? find_live_service(leaf->cont.function, first)
                                       : native_group_calls + first;
    frame->pc = call->pc;
    if (resident_import ? (!call->kernel_import || call->runtime_call)
                        : (!call->kernel_import && !call->runtime_call))
        recomp_cont_invalid();
    if (leaf && (resident_import || call->runtime_call != NATIVE_GROUP_DIRECT_SERVICE)) {
        leaf->locals[call->target_slot] = frame->stage;
        leaf->locals[call->argument_slot] = (uint32_t)frame->observed;
    }
    const int fp_ready = call_service(frame, leaf, call, live_bp, publish_fp, resident_import);
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
    if (!resident_import && call->runtime_call == NATIVE_GROUP_DIRECT_SERVICE) {
        frame->service_return = frame->pc;
#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
        frame->service_parent = leaf;
#endif
    }
#endif
    return fp_ready;
}

#ifdef NATIVE_GROUP_SOUND_SSE_IN_FRAME
/* The generated integer chain cannot push or pop an activation. Only a
 * synchronized direct return can enter here, with guest SSE already saved. */
uintptr_t smt9_native_continue_sound(NativeGroupState *frame, uint32_t flags, uint32_t first)
{
    NativeGroupActivation *leaf = frame->service_parent;
    if (first >= NATIVE_GROUP_SERVICE_CALL_COUNT ||
        native_group_service_origins[first] != frame->service_return)
        recomp_cont_invalid();
    uint32_t live_bp = frame->regs.bp;
    /* The verified integer region only compares, pops, pushes and calls.
     * The saved frame pointers and direction still match the thread.
     * A fault returns through full publication, including handler edits. */
    g_eflags = guest_eflags(flags);
    if (leaf->tracks_ebp)
        leaf->locals[NATIVE_GROUP_EBP_SLOT] = live_bp;
    const NativeGroupCall *call = find_live_service(leaf->cont.function, first);
    if (call->runtime_call != NATIVE_GROUP_DIRECT_SERVICE || call->callee != NATIVE_GROUP_SOUND_TARGET)
        recomp_cont_invalid();
    frame->pc = call->pc;
    const int fp_ready = call_direct_service(frame, leaf, call, NATIVE_GROUP_SOUND_TARGET, 1);
    frame->service_return = frame->pc;
    const uintptr_t bias = (uintptr_t)g_xbox_mem_offset;
    /* The verified integer continuation cannot poll before its next
     * service. Both a side exit and a fault bind before leaving it. */
    load_group(frame, live_bp, fp_ready, 0, 0);
    return bias;
}
#endif

static void call_indirect_tail(NativeGroupActivation *parent, const NativeGroupCall *call, uint32_t ebp)
{
    recomp_cont_site(&parent->cont, call_site(call));
    const uint32_t target = parent->locals[call->target_slot];
    if (call->runtime_call == NATIVE_GROUP_EXCEPTION_TAIL) {
        xbox_ExceptionContinue(target, ebp);
        recomp_cont_invalid();
    }
    RECOMP_ITAIL(target);
}

static void call_divide_exception(NativeGroupState *frame, NativeGroupActivation *parent,
                                  const NativeGroupCall *call, int resumed)
{
    uint32_t *fault = parent->locals + call->fault_slot;
    if (!resumed) {
        fault[0] = EXCEPTION_INT_DIVIDE_BY_ZERO;
        fault[1] = call->pc;
        fault[2] = parent->locals[NATIVE_GROUP_EBP_SLOT];
    }
    recomp_cont_site(&parent->cont, call_site(call));
    uint32_t target = xbox_CpuException(fault[0], fault[1], fault[2]);
    fault[3] = target;
    parent->locals[NATIVE_GROUP_EBP_SLOT] = g_ebp;

    const NativeGroupFunction *function = find_function(parent->cont.function);
    const uint32_t *returns = native_group_fault_returns + function->fault_first;
    for (uint32_t i = 0; i < function->fault_count; ++i) {
        if (returns[i] == target) {
            recomp_cont_site(&parent->cont, 0);
            frame->pc = target;
            return;
        }
    }
    xbox_ExceptionContinue(target, g_ebp);
    recomp_cont_invalid();
}

static int is_x87_delivery(uint32_t function, uint32_t pc)
{
    return native_group_index_find(&native_x87_by_owner, owner_address_key(function, pc)) != 0;
}

static const unsigned char *find_x87_resume(uint32_t function, uint32_t pc)
{
    size_t first = 0, end = sizeof native_group_fp_resumes / sizeof *native_group_fp_resumes - 1;
    while (first < end) {
        const size_t mid = first + (end - first) / 2;
        const NativeGroupFpResume *entry = native_group_fp_resumes + mid;
        if (entry->function == function && entry->pc == pc)
            return entry->host;
        if (entry->function < function || (entry->function == function && entry->pc < pc))
            first = mid + 1;
        else
            end = mid;
    }
    return NULL;
}

static void call_x87_exception(NativeGroupState *frame, NativeGroupActivation *parent,
                               uint32_t pc, uint32_t code, uint32_t ebp)
{
    recomp_cont_site(&parent->cont, UINT64_C(0x100000000) | pc);
    // For a saved exception, the existing kernel frame supplies code, EIP
    // and EBP from its archived locals before it resumes the dispatcher.
    const uint32_t target = xbox_CpuException(code, pc, ebp);
    const unsigned char *host = find_x87_resume(parent->cont.function, target);
    if (!host) {
        xbox_ExceptionContinue(target, g_ebp);
        recomp_cont_invalid();
    }
    if (parent->tracks_ebp)
        parent->locals[NATIVE_GROUP_EBP_SLOT] = g_ebp;
    recomp_cont_site(&parent->cont, 0);
    frame->pc = target;
    frame->fp_resume = host;
}

static uint64_t poll_site(uint32_t function, uint32_t pc)
{
    size_t first = 0, end = sizeof native_group_polls / sizeof *native_group_polls - 1;
    while (first < end) {
        const size_t mid = first + (end - first) / 2;
        const NativeGroupPoll *poll = native_group_polls + mid;
        if (poll->target < pc || (poll->target == pc && poll->function < function))
            first = mid + 1;
        else
            end = mid;
    }
    const NativeGroupPoll *poll = native_group_polls + first;
    if (!pc || poll->target != pc || poll->function != function)
        recomp_cont_invalid();
    return UINT64_C(0x200000000) | pc;
}

#ifdef NATIVE_GROUP_FRAME_WAIT_PC
void smt9_game_frame_begin(void);

static void call_frame_wait(RecompContFrame *frame)
{
    if (frame->function != NATIVE_GROUP_FRAME_WAIT_PC)
        recomp_cont_invalid();
    recomp_cont_site(frame, UINT64_C(0x200000000) | NATIVE_GROUP_FRAME_WAIT_PC);
    smt9_game_frame_begin();
    recomp_cont_site(frame, 0);
}
#endif

#ifdef NATIVE_GROUP_TRACE
unsigned recomp_trace_mode(void);

static void observe_trace(const NativeGroupTrace *site)
{
    if (site->kind == NATIVE_TRACE_ENTRY)
        recomp_trace_enter(site->name, site->function);
    else if (site->kind == NATIVE_TRACE_RETURN)
        recomp_trace_exit(site->name, site->function);
    else
        recomp_trace_esp(site->name, site->tag);
}

static void observe_frame_trace(uint32_t function, uint32_t pc, uint32_t kind)
{
    for (size_t i = 1; i < sizeof native_group_trace / sizeof *native_group_trace; ++i) {
        const NativeGroupTrace *site = native_group_trace + i;
        if (site->function == function && site->pc == pc && site->kind == kind) {
            observe_trace(site);
            return;
        }
    }
}
#endif

static int finish_external_tail(NativeGroupState *frame, NativeGroupStack *stack,
                                uint32_t *live_bp, unsigned trace_mode)
{
#ifndef NATIVE_GROUP_TRACE
    (void)trace_mode;
#endif
    while (group_depth(frame)) {
        const size_t depth = group_depth(frame) - 1;
        set_group_depth(frame, depth);
        const uint32_t ret = GROUP_RETURN(frame, depth);
        recomp_cont_leave(&group_activation(stack, --stack->active)->cont);
        if (ret & NATIVE_GROUP_TAIL_RETURN)
            continue;
        RecompContFrame *caller = &group_activation(stack, stack->active - 1)->cont;
        recomp_cont_site(caller, 0);
        frame->pc = ret;
#ifdef NATIVE_GROUP_ADJACENT_RETURNS
        for (size_t i = 0; i < sizeof native_group_adjacent_returns / sizeof *native_group_adjacent_returns; ++i) {
            if (native_group_adjacent_returns[i].pc == ret) {
                frame->fp_resume = native_group_adjacent_returns[i].host;
                break;
            }
        }
#endif
#ifdef NATIVE_GROUP_TRACE
        if (trace_mode & 2)
            observe_frame_trace(caller->function, ret, NATIVE_TRACE_AFTER_CALL);
#endif
        *live_bp = g_ebp;
        const NativeGroupCall *call = find_call(caller->function, ret, 1);
        if (call->transfer == NATIVE_GROUP_INHERITED_EBP_CALL) {
            *live_bp = GROUP_BP(frame, depth);
            return 1;
        }
        for (size_t i = stack->active; i; --i) {
            const NativeGroupActivation *parent = group_activation(stack, i - 1);
            if (parent->tracks_ebp) {
                *live_bp = parent->locals[NATIVE_GROUP_EBP_SLOT];
                break;
            }
        }
        return 1;
    }
    return 0;
}

static __forceinline NativeGroupActivation *sync_group_stack(NativeGroupStack *stack, NativeGroupState *frame,
                                                              size_t depth, uint32_t origin, uint32_t live_bp,
                                                              uint32_t flags, uint32_t bp, uint32_t seh,
                                                              const NativeGroupCall *first_changed)
{
    /* Keep the still-active prefix, then reconstruct only changed caller
     * frames using the actual native CALL return addresses. */
#ifndef NATIVE_GROUP_SERVICE_ORIGINS
    (void)origin;
#endif
    size_t common;
    /* A retired branch leaves only checked direct ancestors, with no
     * target or argument slots. Their live frame bases still need refresh.
     * The next edge is already resolved for the surviving parent. */
    if (first_changed) {
        common = sync_group_prefix(stack, frame, stack->active, 1, 0);
    } else
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
    /* Only the next native run can reuse a direct service's synchronized
     * ancestors. The leaf still publishes its current registers and site. */
    if (origin && stack->active == depth + 1 && frame->result == NATIVE_GROUP_SERVICE_EXIT &&
        frame->pc < NATIVE_GROUP_SERVICE_CALL_COUNT && native_group_service_origins[frame->pc] == origin) {
        common = stack->active;
    } else
#endif
    {
        const size_t overlap = stack->active <= depth ? stack->active : depth + 1;
        common = overlap <= NATIVE_GROUP_MAX_DEPTH
            ? sync_group_prefix(stack, frame, overlap, 1, &first_changed)
            : sync_group_prefix(stack, frame, overlap, 0, &first_changed);
    }
    while (stack->active > common)
        recomp_cont_leave(&group_activation(stack, --stack->active)->cont);
    /* Activation pages stay put while the journal grows. Carry each new child
     * into the next edge and leave the final frame ready for the service. */
    NativeGroupActivation *leaf = group_activation(stack, stack->active - 1);
    while (stack->active <= depth) {
        const size_t slot = stack->active - 1;
        NativeGroupActivation *parent = leaf;
        /* The first changed edge was already resolved for this surviving parent.
         * Leaving its children does not change the native call journal. */
        const NativeGroupCall *call = first_changed;
        first_changed = 0;
        if (!call)
            call = find_call(parent->cont.function, GROUP_RETURN(frame, slot), 1);
        const uint32_t target = call_callee(call, &GROUP_TARGET(frame, slot));
        if (!call->callee)
            parent->locals[call->target_slot] = target;
        if (call->argument_slot)
            parent->locals[call->argument_slot] = GROUP_ARGUMENTS(frame, slot);
        if (call->return_pc & NATIVE_GROUP_TAIL_RETURN)
            parent->locals[NATIVE_GROUP_EBP_SLOT] = seh;
        if (parent->tracks_ebp)
            parent->locals[NATIVE_GROUP_EBP_SLOT] = GROUP_BP(frame, slot);
        bind_group_call(parent, call, target, call_site(call));
        recomp_cont_site(&parent->cont, parent->active_site);
        leaf = group_activation(stack, stack->active++);
        if (enter_group_frame(leaf, call_callee_description(call, target), flags, bp, seh))
            recomp_cont_invalid();
    }
    if (leaf->tracks_ebp)
        leaf->locals[NATIVE_GROUP_EBP_SLOT] = live_bp;
    return leaf;
}

#ifdef NATIVE_GROUP_DEFER_IMPORTS
/* Only ordinary resident imports can run without publishing a frame. One
 * thread has at most one unpublished group: entering a new continuation
 * first observes its parent. Journal storage is private to this thread,
 * not multiplied by native recursion depth. */
typedef struct {
    NativeGroupCallRecord log[NATIVE_GROUP_MAX_DEPTH];
    const NativeGroupCall *call;
    uint32_t depth, flags, bp, seh, live_bp, target, arguments;
} PendingImport;

static RECOMP_TLS struct {
    NativeGroupStack *owner;
    unsigned count;
    PendingImport calls[8];
} pending_imports;

/* At the next synchronous exit, a whole completed subtree may be dead.
 * The common ancestors must already be linked, with unchanged direct
 * calls. Their tracked bases will be refreshed by the next sync. The
 * diverging edges must not write any parent locals. */
static const NativeGroupCall *retire_import_branch(NativeGroupStack *stack, size_t depth)
{
    const NativeGroupCallRecord *live = stack->state->call_begin;
    const PendingImport *last = pending_imports.calls + pending_imports.count - 1;
    /* Check the linked ancestors as we find the first different edge.
     * The last journal already matches every preceding live return. */
    size_t split = 0;
    size_t limit = depth < last->depth ? depth : last->depth;
    if (limit > stack->active)
        limit = stack->active;
    while (split < limit) {
        const uint32_t ret = live[split].return_pc;
        if (last->log[split].return_pc != ret)
            break;
        const NativeGroupActivation *parent = &stack->local[split];
        if (parent->active_binding != ret || parent->active_site != parent->cont.site)
            return 0;
        ++split;
    }
    if (split == limit)
        return 0;
    const uint32_t owner = stack->local[split].cont.function;
    const NativeGroupCall *previous = 0;
    for (const PendingImport *item = pending_imports.calls; item <= last; ++item) {
        if (item != last) {
            if (item->depth <= split)
                return 0;
            size_t i = 0;
            for (; i + 1 < split; i += 2) {
                if (item->log[i].return_pc != live[i].return_pc ||
                    item->log[i + 1].return_pc != live[i + 1].return_pc)
                    return 0;
            }
            if (i < split && item->log[i].return_pc != live[i].return_pc)
                return 0;
        }
        const uint32_t ret = item->log[split].return_pc;
        if (!ret || (ret & NATIVE_GROUP_TAIL_RETURN))
            return 0;
        if (!previous || ret != previous->return_pc) {
            previous = find_call(owner, ret, 1);
            if (!previous->callee || previous->target_slot || previous->argument_slot)
                return 0;
        }
    }
    /* Two archive sites may share an owner. Require a different direct
     * callee so the existing prefix comparison also drops this child. */
    const NativeGroupCall *next = find_call(owner, live[split].return_pc, 1);
    if (!next->callee || next->callee == previous->callee)
        return 0;
    /* Even a return to the old branch must create a fresh child. */
    while (stack->active > split + 1)
        recomp_cont_leave(&group_activation(stack, --stack->active)->cont);
    return next;
}

static void publish_imports(void)
{
    NativeGroupStack *stack = pending_imports.owner;
    const unsigned count = pending_imports.count;
    pending_imports.count = 0;
    NativeGroupState history;
    for (unsigned i = 0; i < count; ++i) {
        PendingImport *item = pending_imports.calls + i;
        history.call_begin = item->log;
        NativeGroupActivation *leaf = sync_group_stack(stack, &history, item->depth, 0, item->live_bp,
                                                        item->flags, item->bp, item->seh, 0);
        const NativeGroupCall *call = item->call;
        if (leaf->cont.function != call->function)
            recomp_cont_invalid();
        leaf->locals[call->target_slot] = item->target;
        leaf->locals[call->argument_slot] = item->arguments;
        if (i + 1 == count && stack->inside_import) {
            recomp_cont_site(&leaf->cont, call_site(call));
            stack->exposed_import = leaf;
        } else {
            recomp_cont_site(&leaf->cont, 0);
        }
    }
}

static const NativeGroupCall *flush_imports(NativeGroupStack *stack, size_t depth)
{
    if (pending_imports.count) {
        if (pending_imports.owner != stack || stack->inside_import)
            recomp_cont_invalid();
        recomp_cont_defer(0);
        const NativeGroupCall *next = retire_import_branch(stack, depth);
        if (next) {
            pending_imports.count = 0;
            return next;
        }
        publish_imports();
    }
    return 0;
}

#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
/* The original six-word continuation keeps _flags untouched. The two
 * signed operands have the same representation as the unsigned pair. */
static void scan_operands(NativeGroupActivation *leaf, uint32_t left, uint32_t right, uint32_t flags)
{
    leaf->locals[1] = leaf->locals[3] = left;
    leaf->locals[2] = leaf->locals[4] = right;
    leaf->locals[5] = flags & 1u;
}

static void expose_scan_fault(NativeGroupState *frame, const NativeGroupFaultSite *site,
                              const NativeGroupRegisters *regs)
{
    /* A native CALL can have moved to this scan while its preceding
     * imports are still deferred. Materialize the real interrupted leaf. */
    NativeGroupStack *stack = frame->owner;
    const size_t depth = group_depth(frame);
    const NativeGroupCall *next = flush_imports(stack, depth);
    NativeGroupActivation *leaf = sync_group_stack(stack, frame, depth, 0, regs->bp,
                                                   g_eflags, g_ebp, g_seh_ebp, next);
    if (leaf->cont.function != 0x1be1fcu)
        recomp_cont_invalid();
    const int initial = site->host == native_sound_initial_argument;
    if (site->pc == 0x1be1fcu || initial) {
        recomp_cont_site(&leaf->cont, 0);
        scan_operands(leaf, 0, 0, regs->flags);
        if (initial)
            leaf->locals[1] = regs->cx;
        return;
    }
    if (site->pc == 0x1be210u || site->pc == 0x1be212u) {
        /* ADD already committed. Only the left operand of CMP has
         * changed if the row read also completed. */
        scan_operands(leaf, regs->ax, 0x14u, regs->flags);
        if (site->pc == 0x1be212u)
            leaf->locals[1] = regs->cx;
    } else if (site->pc == 0x1be218u) {
        /* A matching CMP and a terminating TEST both compare equal keys. */
        scan_operands(leaf, regs->cx, regs->cx, regs->flags);
    } else {
        scan_operands(leaf, regs->cx, frame->scan_argument, regs->flags);
    }
    recomp_cont_site(&leaf->cont, poll_site(leaf->cont.function, 0x1be209u));
}
#endif

static __forceinline void record_import(NativeGroupState *frame, const NativeGroupCall *call)
{
    NativeGroupStack *stack = frame->owner;
    if (!pending_imports.count) {
        pending_imports.owner = stack;
        recomp_cont_defer(publish_imports);
    }
    PendingImport *item = pending_imports.calls + pending_imports.count++;
    const size_t depth = group_depth(frame);
    const NativeGroupCallRecord *log = frame->call_begin;

    /* Each arm enters the same descending copy at the last live record. */
    _Static_assert(NATIVE_GROUP_MAX_DEPTH <= 16, "inline import snapshot range");
    switch (depth) {
    case 15: memcpy(&item->log[14], &log[14], sizeof *log);
    case 14: memcpy(&item->log[13], &log[13], sizeof *log);
    case 13: memcpy(&item->log[12], &log[12], sizeof *log);
    case 12: memcpy(&item->log[11], &log[11], sizeof *log);
    case 11: memcpy(&item->log[10], &log[10], sizeof *log);
    case 10: memcpy(&item->log[9], &log[9], sizeof *log);
    case 9: memcpy(&item->log[8], &log[8], sizeof *log);
    case 8: memcpy(&item->log[7], &log[7], sizeof *log);
    case 7: memcpy(&item->log[6], &log[6], sizeof *log);
    case 6: memcpy(&item->log[5], &log[5], sizeof *log);
    case 5: memcpy(&item->log[4], &log[4], sizeof *log);
    case 4: memcpy(&item->log[3], &log[3], sizeof *log);
    case 3: memcpy(&item->log[2], &log[2], sizeof *log);
    case 2: memcpy(&item->log[1], &log[1], sizeof *log);
    case 1: memcpy(&item->log[0], &log[0], sizeof *log);
    }
    item->depth = (uint32_t)depth;
    item->call = call;
    item->flags = g_eflags;
    item->bp = g_ebp;
    item->seh = g_seh_ebp;
    item->live_bp = frame->regs.bp;
    item->target = frame->stage;
    item->arguments = (uint32_t)frame->observed;
    stack->inside_import = 1;
    stack->exposed_import = 0;
}
#endif

#ifdef NATIVE_GROUP_RESIDENT_IMPORTS
/* Shared calls and restored activations require a published caller.
 * Keeping this path together also leaves the deferred call's target and
 * arguments in the native frame until an observer requests the chain. */
static __declspec(noinline) int dispatch_active_import(NativeGroupState *frame, size_t depth,
                                                       uint32_t *live_bp, uint32_t first)
{
    const NativeGroupCall *next = 0;
#ifdef NATIVE_GROUP_DEFER_IMPORTS
    next = flush_imports(frame->owner, depth);
#endif
    NativeGroupActivation *leaf = sync_group_stack(frame->owner, frame, depth, 0, *live_bp,
                                                   g_eflags, g_ebp, g_seh_ebp, next);
    return dispatch_live_service(frame, leaf, live_bp, 1, 1, first);
}

/* The same journal and continuation chain as a dispatcher exit. The caller
 * has parked guest SSE and restored the Windows control state. */
uintptr_t smt9_native_continue_import(NativeGroupState *frame)
{
    frame->fp_resume = NULL;
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
    frame->service_return = 0;
#endif
    uint32_t live_bp = frame->regs.bp;
    const size_t depth = group_depth(frame);
    if (depth >= group_capacity(frame))
        recomp_cont_invalid();
    publish_group_flags_and_base(frame, frame->regs.flags, live_bp);
    int bind_window = 1;
    int fp_ready;
    const uint32_t first = frame->pc;
#ifdef NATIVE_GROUP_DEFER_IMPORTS
    if (first >= NATIVE_GROUP_SERVICE_CALL_COUNT)
        recomp_cont_invalid();
    /* A shared guest PC needs the exact caller to choose its descriptor.
     * A restored chain or a deep call also needs the live activation now. */
    const int shared = NATIVE_GROUP_SHARED_IMPORT(first);
    const int immediate = shared || depth >= NATIVE_GROUP_MAX_DEPTH || recomp_cont_restore_pending();
    if (!immediate) {
        if (pending_imports.count == sizeof pending_imports.calls / sizeof *pending_imports.calls)
            /* The next logged call owns the live prefix. Use the same
             * retirement check as a synchronous exit before reusing the
             * journal. The next observation resolves its own first edge. */
            (void)flush_imports(frame->owner, depth);
        fp_ready = dispatch_live_service(frame, 0, &live_bp, 1, 1, first);
        /* A deferred leaf returns on the same guest thread. Leaving the
         * CPU materializes FP, and an observer exposes the journal. Keep
         * only a previously eligible TLS address, never its contents. */
        if (fp_ready && !frame->owner->exposed_import &&
            (frame->features & NATIVE_GROUP_FEATURE_POLL) && frame->thread_window)
            bind_window = 0;
    } else
#endif
        fp_ready = dispatch_active_import(frame, depth, &live_bp, first);
    const uintptr_t bias = (uintptr_t)g_xbox_mem_offset;
    load_group(frame, live_bp, fp_ready, 0, bind_window);
    return bias;
}
#endif

void smt9_native_group_entry_from(uint32_t index, uint32_t pc)
{
    NativeGroupStack stack;
    if (index >= sizeof native_group_functions / sizeof *native_group_functions)
        recomp_cont_invalid();
    const NativeGroupFunction *entry = native_group_functions + index;
    const uint32_t root = entry->pc;
    NativeGroupState frame;
    frame.regs.gpr = &g_gpr;
    frame.features = entry->features;
    frame.pc = pc;
#ifdef NATIVE_GROUP_LOGICAL_ROOT_AT
    frame.logical_root = root;
#endif
    stack.state = &frame;
#ifdef NATIVE_GROUP_DEFER_IMPORTS
    stack.inside_import = 0;
#endif
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
    stack.pages = &stack.first_page;
    stack.page_count = 0;
    stack.page_capacity = 1;
    bind_call_log(&frame, stack.inline_log + 1, NATIVE_GROUP_MAX_DEPTH);
#endif
    set_group_depth(&frame, 0);
    frame.fp_resume = NULL;
#if defined(NATIVE_GROUP_RUNTIME_LINKS) && !defined(RECOMP_ABI_CHECK) && \
    !defined(RECOMP_CALL_PROFILE) && !defined(RECOMP_ICALL_FEEDBACK)
    frame.link_runtime = 1;
#else
    frame.link_runtime = 0;
#endif
#ifdef NATIVE_GROUP_RESIDENT_IMPORTS
    frame.owner = &stack;
#endif
    stack.active = 1;
    uint32_t live_bp = entry->frame_base == NATIVE_GROUP_EBP_FROM_SEH ? g_seh_ebp : g_ebp;
    unsigned trace_mode = 0;
#ifdef NATIVE_GROUP_TRACE
    frame.trace_entries = 0;
    frame.trace_details = 0;
    frame.trace_resume = 0;
    trace_mode = (frame.features & NATIVE_GROUP_FEATURE_TRACE) ? recomp_trace_mode() : 0;
    if (trace_mode)
        observe_frame_trace(root, root, NATIVE_TRACE_ENTRY);
#endif
#ifdef NATIVE_GROUP_RESIDENT_FP_AT
    NativeGroupHardwareFp hardware_fp;
    hardware_fp.active = 0;
    frame.hardware_fp = &hardware_fp;
    if (!trace_mode)
        frame.features |= NATIVE_GROUP_FEATURE_RESIDENT_FP;
#endif
    NativeGroupActivation *root_activation = group_activation(&stack, 0);
    uint64_t saved = enter_group_frame(root_activation, entry, g_eflags, g_ebp, g_seh_ebp);
    root_activation->cont.on_leave = release_group_stack;
#ifdef NATIVE_GROUP_FRAME_WAIT_PC
    if (!saved && root == NATIVE_GROUP_FRAME_WAIT_PC)
        call_frame_wait(&root_activation->cont);
#endif
    int restored_bp_owner = 0;
    while (saved) {
        NativeGroupActivation *parent = group_activation(&stack, stack.active - 1);
#ifdef NATIVE_GROUP_GRID_MIDDLE_EXIT
        if (parent->cont.function == NATIVE_GROUP_GRID_OWNER &&
            smt9_grid_run_middle(saved, &parent->cont, parent->locals, NULL)) {
            frame.pc = NATIVE_GROUP_GRID_DRAW;
            live_bp = parent->locals[NATIVE_GROUP_EBP_SLOT];
            saved = 0;
            break;
        }
#endif
        const uint64_t kind = saved >> 32;
        uint32_t pc = (uint32_t)saved;
        if (kind != 1 && kind != 3) {
#ifdef NATIVE_GROUP_PATCHED_CALLS
            pc = patched_call_address(parent->cont.function, saved);
            if (!pc)
#endif
                break;
        }
        if (parent->tracks_ebp) {
            live_bp = parent->locals[NATIVE_GROUP_EBP_SLOT];
            restored_bp_owner = 1;
        }
        if (saved >> 32 == 1 && is_x87_delivery(parent->cont.function, (uint32_t)saved)) {
            call_x87_exception(&frame, parent, (uint32_t)saved, 0, live_bp);
            live_bp = g_ebp;
            saved = 0;
            break;
        }
#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
        const NativeGroupJump *jump = find_crt_jump(parent->cont.function, (uint32_t)saved);
        if (jump && !jump->call_entry) {
            if (saved >> 32 != 1)
                recomp_cont_invalid();
            transfer_guest_jump(parent, jump);
        }
#endif
        const NativeGroupCall *call = find_call(parent->cont.function, pc, 0);
        if (call_site(call) != saved)
            recomp_cont_invalid();
        /* The archived continuation is after the original EBP publication.
         * A suspended callee can already own the saved SEH value. */
        if (call->transfer == NATIVE_GROUP_INDIRECT_TAIL_CALL &&
            !(frame.link_runtime && has_native_target(call, parent->locals[call->target_slot]))) {
            call_indirect_tail(parent, call, live_bp);
            if (!finish_external_tail(&frame, &stack, &live_bp, trace_mode)) {
                recomp_cont_leave(&root_activation->cont);
                return;
            }
            saved = 0;
            break;
        }
        if (call->fault_slot) {
            call_divide_exception(&frame, parent, call, 1);
            live_bp = g_ebp;
            saved = 0;
            break;
        }
        if (resume_service_call(&frame, call, parent)) {
            /* The dispatch entry consumes its own saved frame. */
            frame.regs.bp = live_bp;
            call_service(&frame, parent, call, &live_bp, 0, 0);
            /* A resumed kernel callback can own g_ebp at entry. Use the
             * register it restores unless a caller supplied its own EBP. */
            if (call->kernel_import && !restored_bp_owner)
                live_bp = g_ebp;
            saved = 0;
            break;
        }
        if (stack.active >= group_capacity(&frame))
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
            grow_call_log(&stack);
#else
            recomp_cont_invalid();
#endif
        const size_t slot = group_depth(&frame);
        set_group_depth(&frame, slot + 1);
        GROUP_RETURN(&frame, slot) = call->return_pc;
        if (parent->tracks_ebp || call->transfer == NATIVE_GROUP_INHERITED_EBP_CALL)
            GROUP_BP(&frame, slot) = live_bp;
        if (!call->callee) {
            GROUP_TARGET(&frame, slot) = parent->locals[call->target_slot];
        }
        /* A direct call can use this word for an archived caller local. */
        if (call->argument_slot)
            GROUP_ARGUMENTS(&frame, slot) = parent->locals[call->argument_slot];
        const uint32_t target = call_callee(call, &GROUP_TARGET(&frame, slot));
#ifdef NATIVE_GROUP_LOGICAL_ROOT_AT
        GROUP_TARGET(&frame, slot) = target;
#endif
#ifdef NATIVE_GROUP_TRACE
        if (trace_mode)
            observe_frame_trace(target, target, NATIVE_TRACE_ENTRY);
#endif
        saved = enter_group_frame(group_activation(&stack, stack.active++), call_callee_description(call, target),
                                  g_eflags, g_ebp, g_seh_ebp);
        if (!saved)
            recomp_cont_invalid();
    }
    NativeGroupActivation *resuming = group_activation(&stack, stack.active - 1);
    if (saved >> 32 == 7 && find_function(resuming->cont.function)->external_resume) {
        RECOMP_ITAIL((uint32_t)saved);
        if (!finish_external_tail(&frame, &stack, &live_bp, trace_mode)) {
            recomp_cont_leave(&root_activation->cont);
            return;
        }
        saved = 0;
    }
#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
    if (saved >> 32 == 4) {
        const NativeGroupJump *jump = find_crt_jump(resuming->cont.function, (uint32_t)saved);
        if (!jump || !jump->call_entry)
            recomp_cont_invalid();
        recomp_cont_site(&resuming->cont, 0);
        frame.pc = jump->return_pc;
        live_bp = g_seh_ebp;
        if (resuming->tracks_ebp)
            resuming->locals[NATIVE_GROUP_EBP_SLOT] = live_bp;
        saved = 0;
    }
#endif
    if (saved) {
        RecompContFrame *leaf = &resuming->cont;
        if (resuming->tracks_ebp)
            live_bp = resuming->locals[NATIVE_GROUP_EBP_SLOT];
        frame.pc = (uint32_t)saved;
#ifdef NATIVE_GROUP_FRAME_WAIT_PC
        if (saved == (UINT64_C(0x200000000) | NATIVE_GROUP_FRAME_WAIT_PC)
                && leaf->function == NATIVE_GROUP_FRAME_WAIT_PC) {
            call_frame_wait(leaf);
        } else
#endif
        {
            uint64_t site = poll_site(leaf->function, frame.pc);
            if (saved == (site | UINT64_C(0x800000000))) {
                recomp_cont_site(leaf, site);
                smt9_scan_service(SMT9_SCAN_ENTRY, 0);
            } else if (saved != site) {
                recomp_cont_invalid();
            }
        }
    }

    /* The Win64 waiter helper reads the live quantum origin through a stable
     * address on this host thread. Refresh window eligibility after services. */
    if (frame.features & NATIVE_GROUP_FEATURE_POLL) {
        frame.waiter_clock.tick = UINT64_MAX;
        frame.waiter_clock.multiplier = 0;
    }
    int fp_ready = 0;
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
    frame.service_return = 0;
#endif
    const uint64_t **waiter_origin = &frame.waiter_clock.origin;
    for (;;) {
        uintptr_t bias = (uintptr_t)g_xbox_mem_offset;
#ifdef NATIVE_GROUP_TRACE
        if (trace_mode) {
            trace_mode = recomp_trace_mode();
            frame.trace_entries = trace_mode & 1;
            frame.trace_details = trace_mode & 2;
        }
#endif
        load_group(&frame, live_bp, fp_ready, waiter_origin, 1);
        waiter_origin = NULL;
        fp_ready = 0;
        native_run_group(&frame, (unsigned char *)bias);
#ifdef NATIVE_GROUP_SERVICE_ORIGINS
        const uint32_t origin = frame.service_return;
        frame.service_return = 0;
#else
        const uint32_t origin = 0;
#endif
        frame.fp_resume = NULL;
        live_bp = frame.regs.bp;
        const size_t depth = group_depth(&frame);
        if ((frame.result > 1 && frame.result != NATIVE_GROUP_SERVICE_EXIT &&
             frame.result != NATIVE_GROUP_DIVIDE_EXIT &&
             frame.result != NATIVE_GROUP_X87_EXCEPTION_EXIT &&
             frame.result != NATIVE_GROUP_INDIRECT_TAIL_EXIT
#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
             && frame.result != NATIVE_GROUP_CRT_JUMP_EXIT
#endif
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
             && frame.result != NATIVE_GROUP_GROW_CALL_LOG_EXIT
#endif
#ifdef NATIVE_GROUP_FRAME_WAIT_EXIT
             && frame.result != NATIVE_GROUP_FRAME_WAIT_EXIT
#endif
#ifdef NATIVE_GROUP_GRID_MIDDLE_EXIT
             && frame.result != NATIVE_GROUP_GRID_MIDDLE_EXIT
#endif
#ifdef NATIVE_GROUP_TRACE
             && frame.result != NATIVE_GROUP_TRACE_EXIT
#endif
             ) ||
            depth >= group_capacity(&frame))
            recomp_cont_invalid();
        publish_group_flags_and_base(&frame, frame.regs.flags, frame.regs.bp);
#ifdef NATIVE_GROUP_DEFER_IMPORTS
        /* Growth resumes the same journal without a following sync. */
        if (pending_imports.count && (!frame.result || frame.result == NATIVE_GROUP_GROW_CALL_LOG_EXIT))
            recomp_cont_current();
#endif
        if (!frame.result && (frame.features & NATIVE_GROUP_FEATURE_SEH_RETURN_BP))
            g_seh_ebp = frame.regs.bp;
        const int publish_fp = (frame.features & NATIVE_GROUP_FEATURE_FP) != 0;
        if (publish_fp && frame.result != NATIVE_GROUP_SERVICE_EXIT
#ifdef NATIVE_GROUP_GRID_MIDDLE_EXIT
            && frame.result != NATIVE_GROUP_GRID_MIDDLE_EXIT
#endif
        )
            publish_completed_group_fp(&frame);
#ifdef NATIVE_GROUP_GROW_CALL_LOG_EXIT
        if (frame.result == NATIVE_GROUP_GROW_CALL_LOG_EXIT) {
            grow_call_log(&stack);
            continue;
        }
#endif
        if (!frame.result) {
            if (depth)
                recomp_cont_invalid();
            break;
        }

        const NativeGroupCall *next = 0;
#ifdef NATIVE_GROUP_DEFER_IMPORTS
        next = flush_imports(&stack, depth);
#endif
        NativeGroupActivation *leaf = sync_group_stack(&stack, &frame, depth, origin, live_bp,
                                                         g_eflags, g_ebp, g_seh_ebp, next);
#ifdef NATIVE_GROUP_TRACE
        if (frame.result == NATIVE_GROUP_TRACE_EXIT) {
            const uint32_t index = frame.stage;
            if (!index || index >= sizeof native_group_trace / sizeof *native_group_trace)
                recomp_cont_invalid();
            const NativeGroupTrace *site = native_group_trace + index;
            if (site->function != leaf->cont.function || site->pc != frame.pc)
                recomp_cont_invalid();
            observe_trace(site);
            frame.trace_resume = index;
            continue;
        }
#endif
        if (frame.result == NATIVE_GROUP_INDIRECT_TAIL_EXIT) {
            const NativeGroupCall *call = find_call(leaf->cont.function, frame.pc, 0);
            if (call->transfer != NATIVE_GROUP_INDIRECT_TAIL_CALL)
                recomp_cont_invalid();
            leaf->locals[call->target_slot] = frame.stage;
            g_seh_ebp = live_bp;
            call_indirect_tail(leaf, call, live_bp);
            if (!finish_external_tail(&frame, &stack, &live_bp, trace_mode))
                break;
        } else if (frame.result == NATIVE_GROUP_X87_EXCEPTION_EXIT) {
            if (!is_x87_delivery(leaf->cont.function, frame.pc))
                recomp_cont_invalid();
            call_x87_exception(&frame, leaf, frame.pc, frame.stage, live_bp);
            live_bp = g_ebp;
        } else if (frame.result == NATIVE_GROUP_DIVIDE_EXIT) {
            const NativeGroupCall *call = find_call(leaf->cont.function, frame.pc, 0);
            if (!call->fault_slot)
                recomp_cont_invalid();
            call_divide_exception(&frame, leaf, call, 0);
            live_bp = g_ebp;
#ifdef NATIVE_GROUP_CRT_JUMP_EXIT
        } else if (frame.result == NATIVE_GROUP_CRT_JUMP_EXIT) {
            call_crt_jump(&frame, leaf);
#endif
        } else if (frame.result == NATIVE_GROUP_SERVICE_EXIT) {
            fp_ready = dispatch_live_service(&frame, leaf, &live_bp, publish_fp, 0, frame.pc);
#ifdef NATIVE_GROUP_FRAME_WAIT_EXIT
        } else if (frame.result == NATIVE_GROUP_FRAME_WAIT_EXIT) {
            if (frame.pc != NATIVE_GROUP_FRAME_WAIT_PC)
                recomp_cont_invalid();
            call_frame_wait(&leaf->cont);
#endif
#ifdef NATIVE_GROUP_GRID_MIDDLE_EXIT
        } else if (frame.result == NATIVE_GROUP_GRID_MIDDLE_EXIT) {
            if (frame.pc != NATIVE_GROUP_GRID_MIDDLE || leaf->cont.function != NATIVE_GROUP_GRID_OWNER ||
                !publish_fp)
                recomp_cont_invalid();
            GridFpTransfer grid_fp = {
                .image = frame.fx, .metadata = completed_group_fp(&frame),
                .publish_entry = publish_completed_group_fp, .entry_context = &frame
            };
            smt9_grid_run_middle(0, &leaf->cont, leaf->locals, &grid_fp);
            if (grid_fp.result_ready) {
                frame.mmx_tags = 0;
                reuse_group_fp_image(&frame, grid_fp.metadata);
                fp_ready = 1;
            }
            frame.pc = NATIVE_GROUP_GRID_DRAW;
            live_bp = leaf->locals[NATIVE_GROUP_EBP_SLOT];
#endif
        } else {
#ifdef NATIVE_GROUP_SCAN_ARGUMENT_AT
            if (frame.pc == 0x1be209u)
                scan_operands(leaf, g_ecx, frame.scan_argument, g_eflags);
#endif
            recomp_cont_site(&leaf->cont, poll_site(leaf->cont.function, frame.pc));
            smt9_scan_service(frame.stage, frame.observed);
        }
    }

    while (stack.active)
        recomp_cont_leave(&group_activation(&stack, --stack.active)->cont);
}

