/* Included in the native grid owner TU after bridge.inc. The consumer remains
 * the existing exception handler; publication alone never repairs an access. */
#include "grid_crt_fault.inc"
typedef LONG (*GridExceptionConsumer)(EXCEPTION_POINTERS *);

/* 1 consumed with original handler result, 0 unrelated, -1 invalid ownership.
 * A caller must not treat -1 as successful publication or resume execution. */
int grid_crt_try_exception(EXCEPTION_POINTERS *exception,
                           GridExceptionConsumer consumer, LONG *result)
{
    GridCrtFaultScope scope;
    int publication = grid_crt_fault_begin(exception->ContextRecord, &scope);
    if (publication <= 0)
        return publication;
    *result = consumer(exception);
    grid_crt_fault_end(exception->ContextRecord, &scope,
                       *result == EXCEPTION_CONTINUE_EXECUTION);
    return 1;
}
