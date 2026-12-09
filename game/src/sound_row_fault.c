#include "sound_row_fault.h"
#include "kernel/recomp_gpr_state.h"
#include <string.h>

extern const unsigned char smt9_sound_row_table_access[];
extern const unsigned char smt9_sound_row_argument_access[];
extern const unsigned char smt9_sound_first_row_table_access[], smt9_sound_first_row_argument_access[];

extern const unsigned char smt9_sound_poll_thread[], smt9_sound_poll_pending[], smt9_sound_first_argument[];
extern uint32_t smt9_cmp32_flags(uint32_t, uint32_t);

int smt9_sound_lookup_materialize_fault(CONTEXT *context) {
    const int at_table = (context->Rip == (uintptr_t)smt9_sound_row_table_access ||
                          context->Rip == (uintptr_t)smt9_sound_first_row_table_access);
    const int at_argument = (context->Rip == (uintptr_t)smt9_sound_row_argument_access ||
                             context->Rip == (uintptr_t)smt9_sound_first_row_argument_access);
    if (context->Rip == (uintptr_t)smt9_sound_first_argument) {
        context->R12 = 0;
        return 0; /* The initial partial comparison is already visible. */
    }
    if (context->Rip == (uintptr_t)smt9_sound_poll_thread ||
        context->Rip == (uintptr_t)smt9_sound_poll_pending) {
        /* An earlier read in this same poll may already have exposed state
         * to an exception or device handler. Preserve its edits on retry. */
        if (!context->R12) return 1;
        context->R12 = 0;
        RecompGprState *registers = (RecompGprState *)(uintptr_t)context->Rbx;
        uint32_t row = (uint32_t)context->R11, argument = (uint32_t)context->R9;
        uint32_t flags = smt9_cmp32_flags(row, argument);
        registers->r_eax = (uint32_t)context->R10;
        registers->r_ecx = row;
        registers->r_eflags = (registers->r_eflags & ~0x8d5u) | (flags & 0x8d5u);
        uint32_t values[] = {row, argument, row, argument, flags & 1u};
        memcpy((unsigned char *)(uintptr_t)context->Rbp + sizeof(uint32_t), values, sizeof(values));
        return 1;
    }
    if (!at_table && !at_argument)
        return 0;

    RecompGprState *registers = (RecompGprState *)(uintptr_t)context->Rbx;
    const uint32_t address = (uint32_t)context->R10;
    const uint32_t add_status = context->EFlags & 0x8d5u;
    registers->r_eax = address;
    registers->r_eflags = (registers->r_eflags & ~0x8d5u) | add_status;
    const uint32_t row_value = (uint32_t)context->R11;
    if (at_argument || context->R12)
        registers->r_ecx = at_argument ? row_value : (uint32_t)context->Rdx;
    context->R12 = 0;

    /* _flags stays unchanged. The five remaining 32-bit fields have the
     * layout asserted by the generated caller; only _fa sees the row read. */
    const uint32_t prefix[] = {at_argument ? row_value : address, 0x14u,
                               address, 0x14u, add_status & 1u};
    memcpy((unsigned char *)(uintptr_t)context->Rbp + sizeof(uint32_t),
           prefix, sizeof(prefix));
    return 1;
}
