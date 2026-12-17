#include "native_block.h"
#include "recomp_gpr_state.h"

#undef NDEBUG
#include <assert.h>
#include <string.h>

/* The native gates share the scheduler's request and waiter words. */
__declspec(align(8)) volatile __int64 g_smt9_scan_requests;
__declspec(align(8)) volatile __int64 g_smt9_scan_waiters;

enum { PC = 0x11000, SP = 0x10000, BP = 0xdeadbeef, FLAGS = 0xad7 };
static uint32_t ram[0x12000 / 4];

static void run_bank(Smt9NativeBlockRun *run, uint8_t opcode, unsigned accesses)
{
    uint8_t *guest = (uint8_t *)ram + PC;
    guest[0] = opcode;
    guest[1] = 0xeb;
    guest[2] = 0xfe;
    run->block = smt9_native_block_entry(PC, (uintptr_t)ram);
    assert(run->block);
    run->block_pc = PC;
    run->forward_budget = 1;
    const uint8_t *entry = smt9_native_block_code(run->block);
    smt9_run_native_block(entry, run, (uintptr_t)ram);
    assert(run->exit == SMT9_NATIVE_BLOCK_JUMP && run->next_pc == PC + 1);
    assert((run->regs.flags & 0x8d5) == (FLAGS & 0x8d5));

    const Smt9NativeBlockGates gates = {1, 2, 3};
    uint8_t code[256];
    Smt9NativeBlockSize size;
    assert(smt9_compile_native_block(PC, guest, 3, &gates, code, sizeof code, &size));
    assert(size.fault_count == accesses);
    for (unsigned i = 0; i < accesses; ++i) {
        assert(size.faults[i].guest_pc == PC && size.faults[i].kinds == SMT9_NATIVE_FAULT_MEMORY);
        assert(smt9_native_block_memory_fault_pc(run->block, (uintptr_t)entry + size.faults[i].host_offset) == PC);
    }
}

int main(void)
{
    RecompGprState regs = {.r_eax=1, .r_ecx=2, .r_edx=3, .r_ebx=4, .r_esp=SP, .r_esi=6, .r_edi=7};
    Smt9NativeBlockRun run = {.regs={.gpr=&regs, .flags=FLAGS, .bp=BP}};
    const uint32_t expected[] = {7, 6, BP, SP, 4, 3, 2, 1};
    run_bank(&run, 0x60, 8);
    assert(regs.r_esp == SP - 32 && !memcmp(&ram[regs.r_esp / 4], expected, sizeof expected));

    /* Deliberately destroy both the live registers and the saved ESP slot. */
    regs = (RecompGprState){.r_esp=SP - 32};
    run.regs.bp = 0;
    ram[regs.r_esp / 4 + 3] = 0x12345678;
    run_bank(&run, 0x61, 7);
    assert(regs.r_eax == 1 && regs.r_ecx == 2 && regs.r_edx == 3 && regs.r_ebx == 4);
    assert(regs.r_esp == SP && run.regs.bp == BP && regs.r_esi == 6 && regs.r_edi == 7);

    uint8_t sequence[SMT9_NATIVE_BLOCK_MAX_INSTRUCTIONS], code[4096];
    memset(sequence, 0x60, sizeof sequence);
    const Smt9NativeBlockGates gates = {1, 2, 3};
    Smt9NativeBlockSize size;
    assert(smt9_compile_native_block(PC, sequence, sizeof sequence, &gates, code, sizeof code, &size));
    assert(size.fault_count == sizeof size.faults / sizeof *size.faults);
    assert(size.guest_bytes * 8 == size.fault_count);
    return 0;
}
