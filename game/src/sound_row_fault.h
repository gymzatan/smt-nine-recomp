#pragma once
#include <windows.h>

/* Materialize the original guest prefix before an owned fault observer. */
int smt9_sound_lookup_materialize_fault(CONTEXT *context);
