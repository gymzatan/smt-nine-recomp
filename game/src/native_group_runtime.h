#pragma once
#include "grid_exception_route.h"
#include <stdint.h>

int smt9_native_group_prepare(void);

/* The generated guest wrapper provides the descriptor index and entry address. */
void smt9_native_group_entry_from(uint32_t index, uint32_t pc);

struct RecompContFrame;
void smt9_native_group_capture_apc_ebp(const struct RecompContFrame *caller, uint32_t *ebp);

/* Recognize the exact native region and materialize the faulting guest prefix.
 * Returns 1 when the consumer was called, 0 for other code, and -1 for an
 * inconsistent native frame. */
int smt9_native_group_try_exception(EXCEPTION_POINTERS *, Smt9GridExceptionConsumer, LONG *);
