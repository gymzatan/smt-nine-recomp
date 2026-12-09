#pragma once

#include <stddef.h>
#include <stdint.h>

enum {
    SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS = 32,
    SMT9_NATIVE_BLOCK_MAX_GUEST_BYTES = SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS * 15
};

typedef struct {
    uintptr_t jump;
    uintptr_t call;
    uintptr_t ret;
} Smt9NativeBlockGates;

enum Smt9NativeBlockFaultKind {
    SMT9_NATIVE_FAULT_MEMORY = 1,
    SMT9_NATIVE_FAULT_DIVIDE = 2
};

typedef struct {
    uint32_t guest_pc;
    uint16_t host_offset;
    uint8_t kinds;
    uint8_t retry_distance;
} Smt9NativeBlockFault;

typedef struct {
    size_t guest_bytes;
    size_t host_bytes;
    unsigned fault_count;
    /* A stack transfer can read one guest location and write another. */
    Smt9NativeBlockFault faults[2 * SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS];
} Smt9NativeBlockSize;

/* The caller supplies the readable bytes at pc, bounded by the loaded code
 * span. On success the block uses the native group's register assignment:
 * guest ESP in r12d, other integer registers and flags in hardware.
 * Gates receive the destination in r11d. CALL also supplies the next guest
 * PC in r13d and the faulting PC in r8d. RET supplies the faulting PC in
 * r11d and stack adjust in r13d.
 * Gates own the architectural stack access and its exception boundary. */
int smt9_compile_native_block(uint32_t pc, const uint8_t *guest, size_t readable,
                             const Smt9NativeBlockGates *gates,
                             uint8_t *output, size_t capacity, Smt9NativeBlockSize *size);

typedef struct {
    uint32_t ax, cx, dx, sp, bx, si, di, flags, fs_base, bp;
} Smt9NativeRegisters;

/* A native entry reads and publishes integer registers in the current
 * thread's register file. Only flags and addressing context cross separately. */
typedef struct {
    struct RecompGprState *gpr;
    uint32_t reserved[5]; /* Assembly frame offsets preceding the flags. */
    uint32_t flags, fs_base, bp;
} Smt9NativeRegisterView;

enum Smt9NativeBlockExit {
    SMT9_NATIVE_BLOCK_JUMP = 1,
    SMT9_NATIVE_BLOCK_CALL,
    SMT9_NATIVE_BLOCK_RETURN,
    SMT9_NATIVE_BLOCK_INVALID_TARGET,
    SMT9_NATIVE_BLOCK_POLL,
    SMT9_NATIVE_BLOCK_DIVIDE
};

#define SMT9_NATIVE_BLOCK_IDLE_POLL UINT32_MAX

typedef struct Smt9NativeBlock Smt9NativeBlock;

typedef struct {
    Smt9NativeRegisterView regs;
    uintptr_t host_stack;
    uint32_t next_pc;
    uint32_t exit;
    uint32_t return_stack_address;
    uint32_t call_return_pc;
    uint32_t call_instruction;
    uint32_t block_pc;
    uint32_t forward_budget;
    /* The dispatcher supplies the first block and the existing poll budget.
     * The Win64 transfer gates update these fields before entering another block. */
    const Smt9NativeBlock *block;
    uint32_t entry_sp;
    uint32_t scan_stage;
    uintptr_t scan_observed;
    const uint32_t *thread_window;
    uint32_t repeat_compare_pc;
    uint32_t repeat_compare_flags;
} Smt9NativeBlockRun;

/* Cache entries contain original code up to the next transfer or poll.
 * A transfer checks the mapping seal or the exact bytes before reusing an
 * entry. The C lookup checks the exact bytes. Published entries stay live. */
const Smt9NativeBlock *smt9_native_block_entry(uint32_t target, uintptr_t guest_bias);
const uint8_t *smt9_native_block_code(const Smt9NativeBlock *block);
/* A resident CALL requires the existing resolver to find no precompiled
 * entry or service for this target. */
void smt9_native_block_admit_call(const Smt9NativeBlock *target);
/* Call with guest execution frozen, before bulk replacement of its RAM. */
void smt9_native_block_reset_transfers(void);
void smt9_native_block_set_code_seal(const volatile long *(*seal)(uintptr_t, uint32_t, size_t));
uint32_t smt9_native_block_memory_fault_pc(const Smt9NativeBlock *block, uintptr_t host_pc);
uintptr_t smt9_native_block_memory_retry(const Smt9NativeBlock *block, uintptr_t host_pc);
uint32_t smt9_native_block_divide_fault_pc(const Smt9NativeBlock *block, uintptr_t host_pc);
void smt9_run_native_block(const uint8_t *entry, Smt9NativeBlockRun *run, uintptr_t guest_bias);

void smt9_native_block_repeat(void);
enum Smt9NativeRepeatForm {
    SMT9_NATIVE_REPEAT_SOURCE = 4,
    SMT9_NATIVE_REPEAT_COMPARE = 8,
    SMT9_NATIVE_REPEAT_NE = 16,
    SMT9_NATIVE_REPEAT_FORMS = 31
};
extern const uintptr_t smt9_native_block_repeat_instructions[SMT9_NATIVE_REPEAT_FORMS];
extern const uint8_t smt9_native_block_divide_gate[];
extern const uint8_t smt9_native_block_ret_access[];
extern const uint8_t smt9_native_block_call_access[];
extern const uint8_t smt9_native_block_thread_access[];
extern const uint8_t smt9_native_block_pending_access[];
