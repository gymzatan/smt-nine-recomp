.code
EXTERN g_xbox_mem_offset:QWORD
PUBLIC grid_poll_code_begin,grid_poll_code_end
PUBLIC grid_poll_pending_thread
PUBLIC grid_poll_thread_fault,grid_poll_pending_fault

IFDEF GRID_FAULT_TEST
EXTERN grid_fault_test_before_read:PROC
GRID_POLL_OBSERVE MACRO kind
    mov [rsp+40],r11
IF kind EQ 2
    mov [rsp+48],r10d
ENDIF
    mov rcx,[rsp+32]
    mov edx,kind
    mov r8,r11
    call grid_fault_test_before_read
    mov r11,[rsp+40]
IF kind EQ 2
    mov r10d,[rsp+48]
ENDIF
ENDM
ENDIF

grid_poll_code_begin LABEL BYTE
IFDEF GRID_FAULT_TEST
grid_poll_pending_thread PROC FRAME
    sub rsp,56
    .allocstack 56
    .endprolog
    mov [rsp+32],rdx
ELSE
grid_poll_pending_thread PROC
ENDIF
    test ecx,ecx
    jz no_pending
    lea r11d,[rcx+28h]
    add r11,QWORD PTR [g_xbox_mem_offset]
IFDEF GRID_FAULT_TEST
    GRID_POLL_OBSERVE 1
ENDIF
grid_poll_thread_fault LABEL BYTE
    mov r10d,DWORD PTR [r11]
    test r10d,r10d
    jz no_pending
    lea r11d,[r10+49h]
    ; A retried PCR read can run an observer before reaching this access.
    add r11,QWORD PTR [g_xbox_mem_offset]
IFDEF GRID_FAULT_TEST
    GRID_POLL_OBSERVE 2
ENDIF
grid_poll_pending_fault LABEL BYTE
    movzx edx,BYTE PTR [r11]
    xor eax,eax
    test edx,edx
    cmovne eax,r10d
IFDEF GRID_FAULT_TEST
    add rsp,56
ENDIF
    ret
no_pending:
    xor eax,eax
IFDEF GRID_FAULT_TEST
    add rsp,56
ENDIF
    ret
grid_poll_pending_thread ENDP

grid_poll_code_end LABEL BYTE

EXTERN nv2a_fifo_wake_worker:PROC
PUBLIC grid_poll_wake_gpu
grid_poll_wake_gpu PROC FRAME
    sub rsp,584
    .allocstack 584
    .endprolog
    ; GridFrame.poll_spills points to the native grid frame, whose
    ; Windows floating-point image starts after the shadow space.
    fxsave [rsp+32]
    fnstenv [rsp+544]
    or WORD PTR [rsp+32],3Fh
    fxrstor [rcx+32]
    call nv2a_fifo_wake_worker
    fxrstor [rsp+32]
    fldenv [rsp+544]
    add rsp,584
    ret
grid_poll_wake_gpu ENDP
END
