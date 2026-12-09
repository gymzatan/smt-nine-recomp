#include "native_block.h"
#include <windows.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

enum {
    /* A short count branch can skip as many as 127 bytes of a repeat. */
    NATIVE_BLOCK_CAPACITY = SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS * (3 + INT8_MAX) + 24,
    NATIVE_BLOCK_SLAB_BYTES = 64 * 1024,
    NATIVE_BLOCK_BUCKETS = 4096,
    NATIVE_TRANSFER_BRANCH = 1,
    NATIVE_TRANSFER_CALL = 2
};

typedef struct {
    uint32_t begin, end;
} NativeOriginalCodeSpan;

static const NativeOriginalCodeSpan original_code[] = {
#include "native_block_layout.inc"
};

typedef struct NativeBlockSlab {
    uint8_t *write;
    uint8_t *execute;
    size_t used;
} NativeBlockSlab;

struct Smt9NativeBlock {
    struct Smt9NativeBlock *next;
    const uint8_t *entry;
    uint32_t pc;
    volatile LONG transfer;
    uint16_t guest_bytes;
    uint8_t fault_count;
    const volatile long *code_seal;
    uintptr_t guest_bias;
    Smt9NativeBlockFault faults[];
};

static SRWLOCK block_lock = SRWLOCK_INIT;
PVOID volatile smt9_native_block_buckets[NATIVE_BLOCK_BUCKETS];
static NativeBlockSlab block_slab;
static const volatile long *(*native_code_seal)(uintptr_t, uint32_t, size_t);
extern const uint8_t smt9_native_block_ret_gate[];
extern const uint8_t smt9_native_block_jump_gate[];
extern const uint8_t smt9_native_block_call_gate[];
extern int smt9_native_block_bytes_equal(const Smt9NativeBlock *block, const uint8_t *guest);

_Static_assert(offsetof(Smt9NativeBlock, entry) == 8 &&
               offsetof(Smt9NativeBlock, pc) == 16 &&
               offsetof(Smt9NativeBlock, transfer) == 20 &&
               offsetof(Smt9NativeBlock, guest_bytes) == 24 &&
               offsetof(Smt9NativeBlock, fault_count) == 26 &&
               offsetof(Smt9NativeBlock, code_seal) == 32 &&
               offsetof(Smt9NativeBlock, guest_bias) == 40 &&
               offsetof(Smt9NativeBlock, faults) == 48 &&
               sizeof(Smt9NativeBlockFault) == 8, "dynamic Win64 block ABI");
_Static_assert(NATIVE_BLOCK_BUCKETS == (1u << 12) && NATIVE_TRANSFER_BRANCH == 1 &&
               NATIVE_TRANSFER_CALL == 2, "dynamic Win64 cache ABI");

_Static_assert(offsetof(Smt9NativeBlockRun, regs.gpr) == 0 &&
               offsetof(Smt9NativeBlockRun, regs.flags) == 28 &&
               offsetof(Smt9NativeBlockRun, regs.fs_base) == 32 &&
               offsetof(Smt9NativeBlockRun, regs.bp) == 36 &&
               offsetof(Smt9NativeBlockRun, host_stack) == 40 &&
               offsetof(Smt9NativeBlockRun, next_pc) == 48 &&
               offsetof(Smt9NativeBlockRun, exit) == 52 &&
               offsetof(Smt9NativeBlockRun, return_stack_address) == 56 &&
               offsetof(Smt9NativeBlockRun, call_return_pc) == 60 &&
               offsetof(Smt9NativeBlockRun, call_instruction) == 64 &&
               offsetof(Smt9NativeBlockRun, block_pc) == 68 &&
               offsetof(Smt9NativeBlockRun, forward_budget) == 72 &&
               offsetof(Smt9NativeBlockRun, block) == 80 &&
               offsetof(Smt9NativeBlockRun, entry_sp) == 88 &&
               offsetof(Smt9NativeBlockRun, scan_stage) == 92 &&
               offsetof(Smt9NativeBlockRun, scan_observed) == 96 &&
               offsetof(Smt9NativeBlockRun, thread_window) == 104, "dynamic Win64 register ABI");
_Static_assert(SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS == 32 &&
               SMT9_NATIVE_BLOCK_INVALID_TARGET == 4 && SMT9_NATIVE_BLOCK_POLL == 5 && SMT9_NATIVE_BLOCK_DIVIDE == 6 &&
               SMT9_NATIVE_BLOCK_IDLE_POLL == UINT32_MAX, "dynamic Win64 transfer ABI");

static size_t original_code_bytes(uint32_t pc)
{
    size_t lo = 0, hi = sizeof original_code / sizeof *original_code;
    while (lo < hi) {
        const size_t mid = lo + (hi - lo) / 2;
        if (original_code[mid].end <= pc)
            lo = mid + 1;
        else
            hi = mid;
    }
    if (lo == sizeof original_code / sizeof *original_code || pc < original_code[lo].begin)
        return 0;
    return original_code[lo].end - pc;
}

static int new_slab(void)
{
    HANDLE map = CreateFileMappingW(INVALID_HANDLE_VALUE, NULL, PAGE_EXECUTE_READWRITE,
                                    0, NATIVE_BLOCK_SLAB_BYTES, NULL);
    if (!map)
        return 0;
    uint8_t *write = MapViewOfFile(map, FILE_MAP_WRITE, 0, 0, NATIVE_BLOCK_SLAB_BYTES);
    uint8_t *execute = MapViewOfFile(map, FILE_MAP_READ | FILE_MAP_EXECUTE, 0, 0,
                                    NATIVE_BLOCK_SLAB_BYTES);
    CloseHandle(map);
    if (!write || !execute) {
        if (write)
            UnmapViewOfFile(write);
        if (execute)
            UnmapViewOfFile(execute);
        return 0;
    }
    if (block_slab.write)
        UnmapViewOfFile(block_slab.write);
    /* Older executable views stay live for their published entries. */
    block_slab = (NativeBlockSlab){write, execute, 0};
    return 1;
}

static const uint8_t *publish_block(const uint8_t *bytes, size_t length)
{
    const size_t aligned = (length + 15) & ~(size_t)15;
    if ((!block_slab.write || aligned > NATIVE_BLOCK_SLAB_BYTES - block_slab.used) && !new_slab())
        return NULL;
    const uint8_t *entry = block_slab.execute + block_slab.used;
    memcpy(block_slab.write + block_slab.used, bytes, length);
    if (!FlushInstructionCache(GetCurrentProcess(), entry, length))
        return NULL;
    block_slab.used += aligned;
    return entry;
}

static const Smt9NativeBlock *find_cached_block(Smt9NativeBlock *block, uint32_t pc, const uint8_t *guest)
{
    for (; block; block = block->next) {
        if (block->pc == pc && smt9_native_block_bytes_equal(block, guest)) {
            if (!ReadAcquire(&block->transfer))
                InterlockedCompareExchange(&block->transfer, NATIVE_TRANSFER_BRANCH, 0);
            return block;
        }
    }
    return NULL;
}

static const Smt9NativeBlock *cache_entry(PVOID volatile *bucket, uint32_t pc,
                                         const uint8_t *guest, size_t readable)
{
    Smt9NativeBlock *head = ReadPointerAcquire(bucket);
    const Smt9NativeBlock *cached = find_cached_block(head, pc, guest);
    if (cached)
        return cached;
    uint8_t code[NATIVE_BLOCK_CAPACITY];
    uint8_t source[SMT9_NATIVE_BLOCK_MAX_GUEST_BYTES];
    if (readable > sizeof source)
        readable = sizeof source;
    memcpy(source, guest, readable);
    Smt9NativeBlockSize size;
    const Smt9NativeBlockGates gates = {
        .jump = (uintptr_t)smt9_native_block_jump_gate,
        .call = (uintptr_t)smt9_native_block_call_gate,
        .ret = (uintptr_t)smt9_native_block_ret_gate
    };
    if (!smt9_compile_native_block(pc, source, readable, &gates, code, sizeof code, &size))
        return NULL;
    const size_t fault_bytes = size.fault_count * sizeof *size.faults;
    Smt9NativeBlock *block = malloc(sizeof *block + fault_bytes + size.guest_bytes);
    if (!block)
        return NULL;
    const uint8_t *entry = publish_block(code, size.host_bytes);
    if (!entry) {
        free(block);
        return NULL;
    }
    block->next = head;
    block->entry = entry;
    block->pc = pc;
    block->transfer = NATIVE_TRANSFER_BRANCH;
    block->guest_bytes = (uint16_t)size.guest_bytes;
    block->fault_count = (uint8_t)size.fault_count;
    block->guest_bias = (uintptr_t)guest - pc;
    block->code_seal = native_code_seal ? native_code_seal(block->guest_bias, pc, size.guest_bytes) : NULL;
    memcpy(block->faults, size.faults, fault_bytes);
    memcpy(block->faults + block->fault_count, source, size.guest_bytes);
    WritePointerRelease(bucket, block);
    return block;
}

const Smt9NativeBlock *smt9_native_block_entry(uint32_t target, uintptr_t guest_bias)
{
    const size_t index = (target * 0x9e3779b1u) >> 20;
    PVOID volatile *bucket = &smt9_native_block_buckets[index];
    const uint8_t *guest = (const uint8_t *)(guest_bias + target);
    const Smt9NativeBlock *entry = find_cached_block(ReadPointerAcquire(bucket), target, guest);
    if (entry)
        return entry;
    const size_t readable = original_code_bytes(target);
    if (!readable)
        return NULL;
    AcquireSRWLockExclusive(&block_lock);
    __try {
        entry = cache_entry(bucket, target, guest, readable);
    } __finally {
        ReleaseSRWLockExclusive(&block_lock);
    }
    return entry;
}

const uint8_t *smt9_native_block_code(const Smt9NativeBlock *block)
{
    return block->entry;
}

void smt9_native_block_admit_call(const Smt9NativeBlock *target)
{
    Smt9NativeBlock *block = (Smt9NativeBlock *)target;
    if (ReadAcquire(&block->transfer) != NATIVE_TRANSFER_CALL)
        WriteRelease(&block->transfer, NATIVE_TRANSFER_CALL);
}

void smt9_native_block_set_code_seal(const volatile long *(*seal)(uintptr_t, uint32_t, size_t))
{
    native_code_seal = seal;
}

void smt9_native_block_reset_transfers(void)
{
    AcquireSRWLockExclusive(&block_lock);
    for (size_t i = 0; i < NATIVE_BLOCK_BUCKETS; ++i) {
        Smt9NativeBlock *block = ReadPointerAcquire(&smt9_native_block_buckets[i]);
        for (; block; block = block->next)
            WriteRelease(&block->transfer, 0);
    }
    ReleaseSRWLockExclusive(&block_lock);
}

static const Smt9NativeBlockFault *find_fault(const Smt9NativeBlock *block, uintptr_t host_pc)
{
    const uintptr_t offset = host_pc - (uintptr_t)block->entry;
    for (unsigned i = 0; i < block->fault_count && block->faults[i].host_offset <= offset; ++i) {
        if (block->faults[i].host_offset == offset)
            return &block->faults[i];
    }
    return NULL;
}

uint32_t smt9_native_block_memory_fault_pc(const Smt9NativeBlock *block, uintptr_t host_pc)
{
    const Smt9NativeBlockFault *site = find_fault(block, host_pc);
    return site && (site->kinds & SMT9_NATIVE_FAULT_MEMORY) ? site->guest_pc : 0;
}

uintptr_t smt9_native_block_memory_retry(const Smt9NativeBlock *block, uintptr_t host_pc)
{
    const Smt9NativeBlockFault *site = find_fault(block, host_pc);
    return site && site->retry_distance ? host_pc - site->retry_distance : host_pc;
}

uint32_t smt9_native_block_divide_fault_pc(const Smt9NativeBlock *block, uintptr_t host_pc)
{
    const Smt9NativeBlockFault *site = find_fault(block, host_pc);
    return site && (site->kinds & SMT9_NATIVE_FAULT_DIVIDE) ? site->guest_pc : 0;
}
