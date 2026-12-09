#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#define RECOMP_GENERATED_CODE
#include "recomp_types.h"
#include "kernel/recomp_continuation.h"
#include <assert.h>
#include <stddef.h>
#include <stdio.h>
#include <string.h>

RECOMP_TLS RecompGprState g_gpr;
ptrdiff_t g_xbox_mem_offset;
extern uint32_t smt9_cmp32_flags(uint32_t, uint32_t);
extern uint32_t smt9_voice_lane_tail(uint32_t, uint32_t *, uint32_t *, volatile uint32_t *);
extern unsigned char smt9_voice_lane_write[];
/* FRAME */
static Frame_sub_002A695C _cont_state;

enum {
    GUEST_MEMORY_SIZE = 8192,
    STORE_PAGE_OFFSET = 0x1000,
    STORE_PAGE_SIZE = 4096,
    TRACE_CAPACITY = 4096,
};
/* All 15 saved locals, excluding the continuation header and trailing padding. */
#define SAVED_LOCALS_SIZE \
    (offsetof(Frame_sub_002A695C, v_cont_fault_result_002A6AAB) \
     + sizeof _cont_state.v_cont_fault_result_002A6AAB \
     - offsetof(Frame_sub_002A695C, vebp))

enum FaultMode {
    NO_FAULT,
    RESTORE_PAGE_ON_FAULT,
    MUTATE_STATE_THEN_RETRY,
    FAULT_MODE_COUNT
};

static unsigned char *guest_memory;
static unsigned fault_count;
static unsigned yield_count;
static enum FaultMode fault_mode;
static unsigned candidate_side;
static unsigned restore_entry;
static unsigned char observation_trace[TRACE_CAPACITY];
static size_t observation_size;

static void record_observation(void)
{
    memcpy(observation_trace + observation_size, &g_gpr, sizeof g_gpr);
    observation_size += sizeof g_gpr;
    memcpy(observation_trace + observation_size, &_cont_state.vebp, SAVED_LOCALS_SIZE);
    observation_size += SAVED_LOCALS_SIZE;
}

void guest_cpu_yield(void)
{
    assert(_cont_state.frame.site == 0x2002A6A11ULL);
    ++yield_count;
    record_observation();
}

static LONG CALLBACK handle_store_fault(EXCEPTION_POINTERS *exception)
{
    if (exception->ExceptionRecord->ExceptionCode != EXCEPTION_ACCESS_VIOLATION)
        return EXCEPTION_CONTINUE_SEARCH;

    assert(exception->ExceptionRecord->ExceptionInformation[0] == 1);
    assert(exception->ExceptionRecord->ExceptionInformation[1]
           == (uintptr_t)(guest_memory + STORE_PAGE_OFFSET));
    if (candidate_side && restore_entry < 2)
        assert(exception->ContextRecord->Rip == (uintptr_t)smt9_voice_lane_write);

    ++fault_count;
    record_observation();
    if (fault_mode == MUTATE_STATE_THEN_RETRY && fault_count == 1) {
        g_eflags ^= 1;
        _cont_state.v_flags ^= 0x12345678;
        _cont_state.v_fa = 0x11112222;
        _cont_state.v_fb = 0x33334444;
        _cont_state.v_fas = 0x55556666;
        _cont_state.v_fbs = 0x77778888;
        _cont_state.v_cf = 0x1234;
        _cont_state.v_cont_fault_result_002A6AAB = 0xfedcba98;
        return EXCEPTION_CONTINUE_EXECUTION;
    }

    DWORD old_protection;
    assert(VirtualProtect(guest_memory + STORE_PAGE_OFFSET, STORE_PAGE_SIZE,
                          PAGE_READWRITE, &old_protection));
    return EXCEPTION_CONTINUE_EXECUTION;
}

/* FUNCTIONS */

static void compare_tail_case(unsigned entry, uint32_t lane, unsigned flag_pattern)
{
    unsigned char expected_trace[TRACE_CAPACITY];
    unsigned char expected_state[sizeof _cont_state];
    RecompGprState expected_registers;
    unsigned expected_faults = 0;
    unsigned expected_yields = 0;
    uint32_t expected_word = 0;
    size_t expected_observation_size = 0;
    int expected_result = 0;
    uint32_t *destination = (uint32_t *)(guest_memory + STORE_PAGE_OFFSET);

    restore_entry = entry;
    for (candidate_side = 0; candidate_side < 2; ++candidate_side) {
        memset(&g_gpr, 0x5a, sizeof g_gpr);
        memset(&_cont_state, 0x36, sizeof _cont_state);
        memset(&_cont_state.frame, 0, sizeof _cont_state.frame);
        _cont_state.vebp = STORE_PAGE_OFFSET + 4;
        esi = lane;
        g_eflags = ((flag_pattern & 1) ? 1 : 0)
                   | ((flag_pattern & 2) ? 4 : 0)
                   | ((flag_pattern & 4) ? 16 : 0)
                   | ((flag_pattern & 8) ? 64 : 0)
                   | ((flag_pattern & 16) ? 128 : 0)
                   | ((flag_pattern & 32) ? 2048 : 0)
                   | ((flag_pattern & 64) ? 0x40000202 : 0);
        fault_count = 0;
        yield_count = 0;
        observation_size = 0;
        *destination = 0x87654321;

        DWORD old_protection;
        if (fault_mode != NO_FAULT)
            assert(VirtualProtect(guest_memory + STORE_PAGE_OFFSET, STORE_PAGE_SIZE,
                                  PAGE_NOACCESS, &old_protection));
        int result = candidate_side ? candidate(entry) : baseline(entry);
        assert(VirtualProtect(guest_memory + STORE_PAGE_OFFSET, STORE_PAGE_SIZE,
                              PAGE_READWRITE, &old_protection));

        if (!candidate_side) {
            memcpy(expected_trace, observation_trace, observation_size);
            expected_observation_size = observation_size;
            expected_registers = g_gpr;
            memcpy(expected_state, &_cont_state, sizeof _cont_state);
            expected_faults = fault_count;
            expected_yields = yield_count;
            expected_word = *destination;
            expected_result = result;
        } else {
            assert(expected_observation_size == observation_size);
            assert(!memcmp(observation_trace, expected_trace, observation_size));
            assert(!memcmp(&g_gpr, &expected_registers, sizeof g_gpr));
            assert(!memcmp(&_cont_state, expected_state, sizeof _cont_state));
            assert(fault_count == expected_faults && yield_count == expected_yields);
            assert(*destination == expected_word && result == expected_result);
        }
    }
}

int main(void)
{
    guest_memory = VirtualAlloc(NULL, GUEST_MEMORY_SIZE, MEM_RESERVE | MEM_COMMIT,
                               PAGE_READWRITE);
    assert(guest_memory);
    g_xbox_mem_offset = (ptrdiff_t)guest_memory;
    assert(AddVectoredExceptionHandler(1, handle_store_fault));

    const uint32_t lanes[] = {
        0, 6, 7, 8, 0x7ffffffe, 0x7fffffff, 0xfffffffe, 0xffffffff
    };
    unsigned paired_cases = 0;
    unsigned protected_store_pairs = 0;
    for (unsigned entry = 0; entry < 4; ++entry) {
        for (unsigned lane_index = 0; lane_index < sizeof lanes / sizeof lanes[0]; ++lane_index) {
            for (unsigned flag_pattern = 0; flag_pattern < 128; ++flag_pattern) {
                for (fault_mode = NO_FAULT; fault_mode < FAULT_MODE_COUNT; ++fault_mode) {
                    /* The direct JB entry has no store to fault on. */
                    if (entry == 3 && fault_mode != NO_FAULT)
                        continue;
                    compare_tail_case(entry, lanes[lane_index], flag_pattern);
                    ++paired_cases;
                    if (fault_mode != NO_FAULT)
                        ++protected_store_pairs;
                }
            }
        }
    }
    printf("PASS %u paired tails, %u protected-store pairs; "
           "four restore entries, repeated AV and mutable flags/locals\n",
           paired_cases, protected_store_pairs);
    return 0;
}
