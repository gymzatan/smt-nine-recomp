#include "grid_exception_route.h"
#ifdef SMT9_NATIVE_EXECUTION
#include "native_group_runtime.h"
#endif

LONG smt9_grid_route_exception(EXCEPTION_POINTERS *exception,Smt9GridExceptionConsumer consume)
{
    LONG result;
#ifdef SMT9_NATIVE_EXECUTION
    int native = smt9_native_group_try_exception(exception, consume, &result);
    if (native == 1) return result;
    if (native < 0) return EXCEPTION_CONTINUE_SEARCH;
#endif
    int publication=grid_crt_try_exception(exception,consume,&result);
    if(publication==1)return result;
    if(publication<0)return EXCEPTION_CONTINUE_SEARCH;
    publication=grid_fault_materialize(exception);
    if(publication<0)return EXCEPTION_CONTINUE_SEARCH;
    return consume(exception);
}
