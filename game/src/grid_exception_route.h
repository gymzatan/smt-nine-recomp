#pragma once
#include <windows.h>
typedef LONG (*Smt9GridExceptionConsumer)(EXCEPTION_POINTERS *);
int grid_crt_try_exception(EXCEPTION_POINTERS *,Smt9GridExceptionConsumer,LONG *);
int grid_fault_materialize(EXCEPTION_POINTERS *);
LONG smt9_grid_route_exception(EXCEPTION_POINTERS *,Smt9GridExceptionConsumer);
