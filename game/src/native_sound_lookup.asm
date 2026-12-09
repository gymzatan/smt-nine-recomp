.code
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
smt9_sound_lookup_scan PROC FRAME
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
    .endprolog
    mov rbx,rcx
    mov rbp,rdx
    mov r14,r8
    mov r15,r9
    mov rax,QWORD PTR [rsp+184]
    mov QWORD PTR [rsp+32],rax
    lea rcx,[rsp+SOUND_CLOCK_AT+WAITER_ORIGIN]
    call smt9_scan_thread_window
    mov r12,rax
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK],-1
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],0
    mov r9d,DWORD PTR [rsp+176]
    mov r8,QWORD PTR [r14]
    mov r10d,DWORD PTR [rbx]
    mov edx,DWORD PTR [rbx+4]
    test r9d,r9d
    jz row_compare
    test edx,edx
    jns first_row_add
    jmp row_repeat
row_repeat:
    test edx,edx
    jns row_add
    mov r10d,edx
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
row_add:
    add r10d,14h
    PUBLIC smt9_sound_row_table_access
smt9_sound_row_table_access LABEL BYTE
    mov r11d,DWORD PTR [r8+r10]
    mov r9d,DWORD PTR [rbx+12]
    lea r9d,[r9+4]
    PUBLIC smt9_sound_row_argument_access
smt9_sound_row_argument_access LABEL BYTE
    mov r9d,DWORD PTR [r8+r9]
    jmp row_status
first_row_add:
    add r10d,14h
    PUBLIC smt9_sound_first_row_table_access
smt9_sound_first_row_table_access LABEL BYTE
    mov r11d,DWORD PTR [r8+r10]
    mov r9d,DWORD PTR [rbx+12]
    lea r9d,[r9+4]
    PUBLIC smt9_sound_first_row_argument_access
smt9_sound_first_row_argument_access LABEL BYTE
    mov r9d,DWORD PTR [r8+r9]
    jmp first_row_status
row_compare:
    mov r11d,edx
    mov DWORD PTR [rbp+4],r11d
    mov r9d,DWORD PTR [rbx+12]
    add r9d,4
    PUBLIC smt9_sound_first_argument
smt9_sound_first_argument LABEL BYTE
    mov r9d,DWORD PTR [r8+r9]
first_row_status:
    cmp r11d,r9d
    je scan_match
    test r15,r15
    jz scan_yield
    mov rax,QWORD PTR [rsp+32]
    cmp QWORD PTR [rax],r15
    je scan_site
    call recomp_cont_invalid
scan_site:
    mov rax,2001BE209h
    mov QWORD PTR [r15+8],rax
    xor r15d,r15d
    jmp scan_yield
row_status:
    cmp r11d,r9d
    je scan_match
scan_yield:
    test r12,r12
    jz scan_normal_service
    smt9_scan_prefix scan_requests,rdx,scan_checkpoint,scan_hook,scan_gpu
    mov ecx,DWORD PTR [r12]
    test ecx,ecx
    jz scan_waiters
    add ecx,28h
    PUBLIC smt9_sound_poll_thread
smt9_sound_poll_thread LABEL BYTE
    mov ecx,DWORD PTR [r8+rcx]
    test ecx,ecx
    jz scan_waiters
    mov r8,QWORD PTR [r14]
    lea eax,[rcx+49h]
    PUBLIC smt9_sound_poll_pending
smt9_sound_poll_pending LABEL BYTE
    movzx eax,BYTE PTR [r8+rax]
    test eax,eax
    jne scan_pending_thread
scan_waiters:
    smt9_scan_waiters scan_waiting
    test r12,r12
    jz scan_rebind
scan_next:
    mov edx,r11d
    test edx,edx
    jns row_add
    PUBLISH_SOUND_CMP
    jmp row_repeat
scan_waiting:
    test r12,r12
    jz waiter_fresh
    ; Keep the scan's guest-memory base live on an ordinary blocked row.
    smt9_waiter_clock_identity rsp+SOUND_CLOCK_AT,rdx,edx,ecx,waiter_read_clock
waiter_check_clock:
SMT9_WAITER_CLOCK_POLICY MACRO milliseconds
    smt9_waiter_compare_quantum rsp+SOUND_CLOCK_AT,rax,r15,milliseconds,waiter_check_live,resident
    je scan_next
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
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],ecx
    SAVE_ROW
    call GetTickCount64
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MILLISECONDS],rax
    RESTORE_ROW
    mov r8,QWORD PTR [r14]
    jmp waiter_check_clock
waiter_fresh:
    call smt9_scan_waiter_eligible
    test eax,eax
    jnz waiter_handoff
    jmp scan_rebind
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
    call smt9_scan_service
scan_rebind:
    lea rcx,[rsp+SOUND_CLOCK_AT+WAITER_ORIGIN]
    call smt9_scan_thread_window
    mov r12,rax
    mov QWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_TICK],-1
    mov DWORD PTR [rsp+SOUND_CLOCK_AT+WAITER_MULTIPLIER],0
    mov r8,QWORD PTR [r14]
    mov r10d,DWORD PTR [rbx]
    mov edx,DWORD PTR [rbx+4]
    jmp row_repeat
scan_match:
    PUBLISH_SOUND_CMP
scan_finished:
    add rsp,96
    pop r12
    pop r15
    pop r14
    pop rbp
    pop rbx
    ret
smt9_sound_lookup_scan ENDP
END
