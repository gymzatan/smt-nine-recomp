SOUND_SCAN_TEXT SEGMENT ALIGN(64) ALIAS(".text") 'CODE'
INCLUDE native_status.inc
INCLUDE smt9_scan_win64.inc
EXTERN recomp_cont_invalid:PROC
EXTERN smt9_scan_thread_window:PROC
EXTERN smt9_scan_service:PROC
EXTERN smt9_scan_waiter_eligible:PROC
EXTERN smt9_scan_waiter_handoff:PROC
; At a completed CMP, R10D/R11D/R9D own the address, key and argument.
; Only RAX and R8 are clobbered; ECX can own the pending thread.
PUBLISH_SOUND_CMP MACRO
    mov DWORD PTR [rbx],r10d
    mov DWORD PTR [rbx+4],r11d
    mov DWORD PTR [rbp+4],r11d
    mov DWORD PTR [rbp+8],r9d
    mov DWORD PTR [rbp+12],r11d
    mov DWORD PTR [rbp+16],r9d
    cmp r11d,r9d
    SMT9_CAPTURE_STATUS r8b,r8d
    and eax,08D5h
    mov r8d,DWORD PTR [rbx+28]
    and r8d,NOT 08D5h
    or r8d,eax
    mov DWORD PTR [rbx+28],r8d
    and eax,1
    mov DWORD PTR [rbp+20],eax
ENDM
EXTERN GetTickCount64:PROC
EXTERN smt9_scan_waiter_gate:PROC
SOUND_CLOCK_AT EQU 64

SAVE_ROW MACRO
    mov DWORD PTR [rsp+48],r10d
    mov DWORD PTR [rsp+52],r11d
    mov DWORD PTR [rsp+56],r9d
ENDM
RESTORE_ROW MACRO
    mov r10d,DWORD PTR [rsp+48]
    mov r11d,DWORD PTR [rsp+52]
    mov r9d,DWORD PTR [rsp+56]
ENDM
smt9_sound_scan_frame PROC FRAME
    push rbx
    .pushreg rbx
    push rbp
    .pushreg rbp
    push r14
    .pushreg r14
    push r15
    .pushreg r15
    push r12
    .pushreg r12
    sub rsp,96
    .allocstack 96
    mov QWORD PTR [rsp+40],rsi
    .savereg rsi,40
    .endprolog
    mov rbx,rcx
    mov rbp,rdx
    mov r14,r8
    mov r15,r9
    ; Normal entry, row resume (2) or interrupted APC (0Ah).
    cmp QWORD PTR [r15+8],0
    jne scan_resume
    lea rcx,[rsp+SOUND_CLOCK_AT+WAITER_ORIGIN]
    call smt9_scan_thread_window
    mov r12,rax
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK],-1
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],0
    mov r8,QWORD PTR [r14]
    mov r10d,DWORD PTR [rbx]
    mov r11d,DWORD PTR [rbx+4]
    mov DWORD PTR [rbp+4],r11d
    mov esi,DWORD PTR [rbx+12]
    add esi,4
    PUBLIC smt9_sound_first_argument
smt9_sound_first_argument LABEL BYTE
    mov r9d,DWORD PTR [r8+rsi]
first_row_status:
    cmp r11d,r9d
    je scan_match
    test r15,r15
    jz scan_yield
    mov rax,QWORD PTR [rsp+176]    ; address of continuation head
    cmp QWORD PTR [rax],r15
    je scan_site
    call recomp_cont_invalid
scan_site:
    mov rax,2001BE209h
    mov QWORD PTR [r15+8],rax
    xor r15d,r15d
    jmp scan_yield
row_repeat:
    test r11d,r11d
    jns first_row_add
row_sentinel:
    mov r10d,r11d
    mov DWORD PTR [rbp+4],r10d
    mov DWORD PTR [rbp+8],r10d
    mov DWORD PTR [rbp+12],r10d
    mov DWORD PTR [rbp+16],r10d
    mov DWORD PTR [rbp+20],0
    test r10d,r10d
    SMT9_CAPTURE_STATUS r11b, r11d
    and eax,08C5h
    mov r10d,DWORD PTR [rbx+28]
    and r10d,NOT 08C5h
    or r10d,eax
    mov DWORD PTR [rbx+28],r10d
    jmp scan_finished
    ALIGN 16
; The table MOV retains the previous key in R11D until it succeeds.
; Keep this true on initial entry, repeat, waiter and resume paths.
first_row_add:
    add r10d,14h
    PUBLIC smt9_sound_first_row_table_access
smt9_sound_first_row_table_access LABEL BYTE
    mov r11d,DWORD PTR [r8+r10]
    mov esi,DWORD PTR [rbx+12]
    lea esi,[rsi+4]
    PUBLIC smt9_sound_first_row_argument_access
smt9_sound_first_row_argument_access LABEL BYTE
    mov r9d,DWORD PTR [r8+rsi]
    jmp first_row_status

; Only a completed empty APC observation enters this loop. Read faults
; retry at the first-row loads and take the full poll on a miss.
; No guest stack writes between polls. Reuse only ESP+4. Read the
; argument every time, including after any table read fault or handoff.
; Keep the repeat path at a fixed cache-line offset across links.
SOUND_READ_ROW MACRO table_pc, argument_pc
    add r10d,14h
    PUBLIC table_pc
table_pc LABEL BYTE
    mov r11d,DWORD PTR [r8+r10]
    PUBLIC argument_pc
argument_pc LABEL BYTE
    mov r9d,DWORD PTR [r8+rsi]
    cmp r11d,r9d
    je scan_match
ENDM
    ALIGN 64
row_add:
    SOUND_READ_ROW smt9_sound_row_table_access, smt9_sound_row_argument_access
IFDEF SMT9_CHECKPOINT_TEST_HOOK
    smt9_scan_prefix scan_requests,rdx,scan_checkpoint,scan_hook,scan_gpu
    smt9_scan_waiters scan_waiting
ELSE
    ; Keep the request snapshot for service selection on the taken edge.
    mov rdx,QWORD PTR [g_smt9_scan_requests]
    mov rax,QWORD PTR [g_smt9_scan_waiters]
    or rax,rdx
    jne scan_busy
ENDIF
scan_next:
    test r11d,r11d
    jns row_add
scan_negative:
    PUBLISH_SOUND_CMP
    jmp row_sentinel
IFNDEF SMT9_CHECKPOINT_TEST_HOOK
scan_busy:
    test rdx,rdx
    jne scan_requests
    jmp scan_waiting
ENDIF
scan_waiters:
    smt9_scan_waiters scan_waiting
    jmp scan_next
scan_waiting:
    ; The waiter loop keeps the saved tick in RCX until it exits or calls out.
    mov rcx,QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK]
    jmp scan_waiting_live
    ; A waiter was present on the last observation. Recheck both words
    ; after every miss and go straight to the clock while it stays present.
    ALIGN 16
scan_next_waiting:
    test r11d,r11d
    js scan_negative
    SOUND_READ_ROW smt9_sound_wait_table_access, smt9_sound_wait_argument_access
    smt9_scan_prefix scan_requests,rdx,scan_checkpoint,scan_hook,scan_gpu
    cmp QWORD PTR [g_smt9_scan_waiters],0
    je scan_next
PURGE SOUND_READ_ROW
scan_waiting_live:
    ; Each miss still reads both current shared clock values.
    smt9_waiter_clock_identity rsp+SOUND_CLOCK_AT,rdx,eax,waiter_read_clock,rcx
waiter_check_clock:
SMT9_WAITER_CLOCK_POLICY MACRO milliseconds
    smt9_waiter_compare_quantum rsp+SOUND_CLOCK_AT,rax,r15,milliseconds,waiter_check_live,resident
    je scan_next_waiting
ENDM
    INCLUDE smt9_waiter_policy.inc
PURGE SMT9_WAITER_CLOCK_POLICY
waiter_check_live:
    SAVE_ROW
    call smt9_scan_waiter_gate
    RESTORE_ROW
    test eax,eax
    jz waiter_clock_resume
    PUBLISH_SOUND_CMP
waiter_handoff:
    call smt9_scan_waiter_handoff
    jmp scan_rebind
waiter_clock_resume:
    mov r8,QWORD PTR [r14]
    jmp scan_next
waiter_read_clock:
    mov r15,QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_ORIGIN]
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK],rdx
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],eax
    SAVE_ROW
    call GetTickCount64
    mov rcx,QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK]
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MILLISECONDS],rax
    RESTORE_ROW
    mov r8,QWORD PTR [r14]
    jmp waiter_check_clock
waiter_fresh:
    call smt9_scan_waiter_eligible
    test eax,eax
    jnz waiter_handoff
    jmp scan_rebind
scan_yield:
    test r12,r12
    jz scan_normal_service
    smt9_scan_prefix scan_requests,rdx,scan_checkpoint,scan_hook,scan_gpu
    mov ecx,DWORD PTR [r12]
    test ecx,ecx
    jz scan_observed_waiters
    add ecx,28h
    PUBLIC smt9_sound_poll_thread
smt9_sound_poll_thread LABEL BYTE
    mov ecx,DWORD PTR [r8+rcx]
    test ecx,ecx
    jz scan_observed_waiters
    mov r8,QWORD PTR [r14]
    lea eax,[rcx+49h]
    PUBLIC smt9_sound_poll_pending
smt9_sound_poll_pending LABEL BYTE
    movzx eax,BYTE PTR [r8+rax]
    test eax,eax
    jne scan_pending_thread
    ; Guest APC producers acquire the CPU. This scan only reads guest RAM
    ; between service boundaries. A read fault clears R12 and every service
    ; rebinds it, so only later rows in this uninterrupted scan can reuse it.
    test r12,r12
    jz scan_observed_waiters
    jmp scan_waiters
scan_observed_waiters:
    smt9_scan_waiters scan_observed_waiting
    test r12,r12
    jz scan_rebind
scan_unconfirmed:
    test r11d,r11d
    js scan_negative
    jmp first_row_add
scan_observed_waiting:
    test r12,r12
    jz waiter_fresh
    ; With no thread pointer there is no reusable APC observation.
    ; Use the scheduler's live eligibility check and rebind after it.
    PUBLISH_SOUND_CMP
    jmp waiter_fresh
scan_pending_thread:
    test r12,r12
    jz scan_pending_thread_ready
    PUBLISH_SOUND_CMP
scan_pending_thread_ready:
    mov edx,ecx
    mov ecx,4
    jmp scan_service
IFNDEF SMT9_CHECKPOINT_TEST_HOOK
scan_requests:
    smt9_scan_request_service scan_checkpoint,scan_gpu
ENDIF
scan_checkpoint:
    mov ecx,1
    jmp scan_publish
IFDEF SMT9_CHECKPOINT_TEST_HOOK
scan_hook:
    mov ecx,2
    jmp scan_publish
ENDIF
scan_gpu:
    mov ecx,3
    jmp scan_publish
scan_normal_service:
    xor ecx,ecx
scan_publish:
    PUBLISH_SOUND_CMP
scan_service:
    xor r15d,r15d
scan_enter:
    call smt9_scan_service
    jmp scan_bind
scan_resume:
    ; Both archived entries still own the continuation in R15. A resumed
    ; APC uses the full scheduler entry before binding the thread window.
    cmp DWORD PTR [r15+12],0Ah
    jne scan_bind
    xor ecx,ecx
    xor edx,edx
    jmp scan_enter
scan_rebind:
    xor r15d,r15d
scan_bind:
    lea rcx,[rsp+SOUND_CLOCK_AT+WAITER_ORIGIN]
    call smt9_scan_thread_window
    mov r12,rax
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK],-1
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],0
    mov r8,QWORD PTR [r14]
    mov r10d,DWORD PTR [rbx]
    mov r11d,DWORD PTR [rbx+4]
    jmp row_repeat
scan_match:
    PUBLISH_SOUND_CMP
scan_finished:
    mov rsi,QWORD PTR [rsp+40]
    add rsp,96
    pop r12
    pop r15
    pop r14
    pop rbp
    pop rbx
    ret
smt9_sound_scan_frame ENDP
SOUND_SCAN_TEXT ENDS
END
