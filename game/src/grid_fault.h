#pragma once
#include <windows.h>
#include "grid_frame.h"
int grid_region_fault_snapshot(const CONTEXT*,GridFrame*);
int grid_fault_materialize(EXCEPTION_POINTERS*);
void grid_fault_publish_native(GridFrame*,unsigned poll);

/* External CRT owner may associate its existing begin/end contract here. */
extern const unsigned char grid_crt_begin_F52F4[];
extern const unsigned char grid_crt_end_F52F4[];
extern const unsigned char grid_crt_begin_F5350[];
extern const unsigned char grid_crt_end_F5350[];
