; Both native execution paths observe the same producers in kernel order.
EXTERN g_smt9_scan_requests:QWORD
IFDEF SMT9_CHECKPOINT_TEST_HOOK
EXTERN g_checkpoint_hook:QWORD
ENDIF
EXTERN g_smt9_scan_waiters:QWORD
SMT9_DPC_WAITER_COUNT EQU 4

; The cached API value belongs to the shared tick and multiplier read before
; the API call. Use the caller's scratch registers without moving live state.
SMT9_USER_SHARED_DATA EQU 07ffe0000h
SMT9_WIN_TICK_COUNT EQU SMT9_USER_SHARED_DATA + 0320h
SMT9_WIN_TICK_MULTIPLIER EQU SMT9_USER_SHARED_DATA + 4
WAITER_ORIGIN EQU 0
WAITER_TICK EQU 8
WAITER_MILLISECONDS EQU 16
WAITER_MULTIPLIER EQU 24

smt9_waiter_clock_identity MACRO clock, tick, scale, refresh, resident_tick
    mov tick,QWORD PTR [SMT9_WIN_TICK_COUNT]
    mov scale,DWORD PTR [SMT9_WIN_TICK_MULTIPLIER]
IFB <resident_tick>
    cmp tick,QWORD PTR [clock+WAITER_TICK]
ELSE
    cmp tick,resident_tick
ENDIF
    jne refresh
    cmp scale,DWORD PTR [clock+WAITER_MULTIPLIER]
    jne refresh
ENDM

; A caller with the origin already in a register supplies the last argument.
smt9_waiter_compare_quantum MACRO clock, elapsed, origin, milliseconds, live, origin_resident
    mov elapsed,QWORD PTR [clock+WAITER_MILLISECONDS]
IFB <origin_resident>
    mov origin,QWORD PTR [clock+WAITER_ORIGIN]
ENDIF
    sub elapsed,QWORD PTR [origin]
    cmp elapsed,milliseconds
    jae live
    cmp DWORD PTR [g_smt9_scan_waiters+SMT9_DPC_WAITER_COUNT],0
ENDM

smt9_scan_prefix MACRO requests, observed, checkpoint, hook, gpu
    cmp QWORD PTR [g_smt9_scan_requests],0
IFDEF SMT9_CHECKPOINT_TEST_HOOK
    js checkpoint
    mov observed,QWORD PTR [g_checkpoint_hook]
    test observed,observed
    jnz hook
    mov observed,QWORD PTR [g_smt9_scan_requests]
    btr observed,63
    test observed,observed
    jnz gpu
ELSE
    jne requests
ENDIF
ENDM

; The prefix's CMP still owns flags on the taken edge.
smt9_scan_request_service MACRO checkpoint, gpu
    js checkpoint
    jmp gpu
ENDM

smt9_scan_pending MACRO window, pending_at, quiet, pending, thread_read, pending_read
    mov r10d,DWORD PTR [window]
    test r10d,r10d
    jz quiet
    lea r10d,[r10+28h]
    PUBLIC thread_read
thread_read LABEL BYTE
    mov r10d,DWORD PTR [r15+r10]
    test r10d,r10d
    jz quiet
    lea r10d,[r10+pending_at]
    PUBLIC pending_read
pending_read LABEL BYTE
    cmp BYTE PTR [r15+r10],0
    jne pending
ENDM

smt9_scan_waiters MACRO waiters
    cmp QWORD PTR [g_smt9_scan_waiters],0
    jne waiters
ENDM
