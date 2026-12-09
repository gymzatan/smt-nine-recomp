include smt9_scan_win64.inc

.code

EXTERN smt9_native_block_entry:PROC
EXTERN smt9_native_block_buckets:QWORD
EXTERN smt9_native_block_mmio_base:DWORD
PUBLIC smt9_native_block_repeat
PUBLIC smt9_native_block_repeat_instructions
PUBLIC smt9_native_block_bytes_equal

PUBLIC smt9_run_native_block
PUBLIC smt9_native_block_divide_gate
PUBLIC smt9_native_block_ret_gate
PUBLIC smt9_native_block_ret_access
PUBLIC smt9_native_block_jump_gate
PUBLIC smt9_native_block_call_gate
PUBLIC smt9_native_block_call_access

BLOCK_PC EQU 68
FORWARD_BUDGET EQU 72
ACTIVE_BLOCK EQU 80
ENTRY_SP EQU 88
SCAN_STAGE EQU 92
SCAN_OBSERVED EQU 96
THREAD_WINDOW EQU 104
EXIT_INVALID_TARGET EQU 4
EXIT_POLL EQU 5
EXIT_DIVIDE EQU 6
POLL_BUDGET EQU 32

CACHE_ENTRY EQU 8
CACHE_PC EQU 16
CACHE_ADMISSION EQU 20
CACHE_BYTES EQU 24
CACHE_FAULT_COUNT EQU 26
TRANSFER_BRANCH EQU 1
TRANSFER_CALL EQU 2
CACHE_SEAL EQU 32
CODE_PAGE_SEALED EQU 1
CACHE_BIAS EQU 40
CACHE_FAULTS EQU 48

; R11D is the destination, R9D the admission required and R13 the guest flags.
find_link MACRO no_source, unresolved
    LOCAL lookup, match
    cmp QWORD PTR [r14+ACTIVE_BLOCK],0
    je no_source
    ; Same 32-bit product as 9e3779b1h in the C cache.
    imul r8d,r11d,-61c8864fh
    shr r8d,20
    lea r10,smt9_native_block_buckets
    mov r8,[r10+r8*8]
lookup:
    test r8,r8
    jz unresolved
    cmp r11d,[r8+CACHE_PC]
    je match
    mov r8,[r8]
    jmp lookup
match:
    cmp [r8+CACHE_ADMISSION],r9d
    jb unresolved
ENDM

find_forward_link MACRO boundary, no_source, unresolved
    LOCAL compare_code
    cmp r11d,[r14+BLOCK_PC]
    jbe boundary
    cmp DWORD PTR [r14+FORWARD_BUDGET],1
    jbe boundary
    find_link no_source,unresolved
    mov r10,[r8+CACHE_SEAL]
    test r10,r10
    jz compare_code
    cmp r15,[r8+CACHE_BIAS]
    jne compare_code
    cmp DWORD PTR [r10],CODE_PAGE_SEALED
    je enter_link
compare_code:
    mov [rsp],rax
    mov [rsp+8],rcx
    lea r10,[r15+r11]
    call block_bytes_match
    mov rax,[rsp]
    mov rcx,[rsp+8]
    je enter_link
ENDM

smt9_run_native_block PROC FRAME
    push r15
    .pushreg r15
    push r14
    .pushreg r14
    push r13
    .pushreg r13
    push r12
    .pushreg r12
    push rbx
    .pushreg rbx
    push rsi
    .pushreg rsi
    push rdi
    .pushreg rdi
    push rbp
    .pushreg rbp
    sub rsp,24
    .allocstack 24
    .endprolog
    mov r11,rcx
    mov r14,rdx
    mov r15,r8
    mov [r14+40],rsp
    mov r10d,[r14+28]
    push r10
    popfq
    mov r10,[r14]
    mov eax,[r10+0]
    mov ecx,[r10+4]
    mov edx,[r10+8]
    mov r12d,[r10+12]
    mov ebx,[r10+16]
    mov esi,[r10+20]
    mov edi,[r10+24]
    mov ebp,[r14+36]
    jmp r11

smt9_native_block_ret_gate LABEL BYTE
    mov [r14+56],r12d
smt9_native_block_ret_access LABEL BYTE
    mov r10d,[r15+r12]
    lea r12d,[r12+r13]
    mov [r14+48],r10d
    mov DWORD PTR [r14+52],3
    mov r11d,r10d
    pushfq
    pop r13
    mov r8d,[r14+56]
    cmp r8d,[r14+ENTRY_SP]
    je publish_call_return
    mov r9d,TRANSFER_BRANCH
    jmp verify_call_return

smt9_native_block_call_gate LABEL BYTE
    lea r10d,[r12-4]
smt9_native_block_call_access LABEL BYTE
    mov [r15+r10],r13d
    mov r12d,r10d
    mov [r14+48],r11d
    mov DWORD PTR [r14+52],2
    mov [r14+60],r13d
    mov [r14+64],r8d
    pushfq
    pop r13
    mov r9d,TRANSFER_CALL

verify_call_return:
    find_forward_link poll_transfer,publish_call_return,publish_call_return
publish_call_return:
    mov r10,r13
    jmp publish_registers

smt9_native_block_jump_gate LABEL BYTE
    pushfq
    pop r13
    mov r9d,TRANSFER_BRANCH
    find_forward_link poll_jump,publish_jump,resolve_forward

resolve_forward:
    call link_forward
    test r8,r8
    jz invalid_target

enter_link:
    mov [r14+BLOCK_PC],r11d
    mov [r14+ACTIVE_BLOCK],r8
    dec DWORD PTR [r14+FORWARD_BUDGET]
    push r13
    popfq
    jmp QWORD PTR [r8+CACHE_ENTRY]

poll_jump:
    mov DWORD PTR [r14+52],1
    mov [r14+48],r11d
poll_transfer:
    ; The dispatcher has already established the transfer's ownership.
    ; Only a sealed target can stay resident across the service check.
    cmp QWORD PTR [r14+THREAD_WINDOW],0
    je publish_call_return
    find_link publish_call_return,publish_call_return
    cmp r15,[r8+CACHE_BIAS]
    jne publish_call_return
    mov r9,[r8+CACHE_SEAL]
    test r9,r9
    jz publish_call_return
    cmp DWORD PTR [r9],CODE_PAGE_SEALED
    jne publish_call_return

    smt9_scan_prefix poll_requests,r10,poll_checkpoint,poll_hook,poll_gpu
    mov r9,[r14+THREAD_WINDOW]
    smt9_scan_pending r9,49h,poll_waiters,poll_apc,smt9_native_block_thread_access,smt9_native_block_pending_access
poll_waiters:
    smt9_scan_waiters poll_waiter
    mov r9,[r8+CACHE_SEAL]
    cmp DWORD PTR [r9],CODE_PAGE_SEALED
    jne poll_idle
    cmp QWORD PTR [r14+THREAD_WINDOW],0
    je poll_idle
    mov DWORD PTR [r14+FORWARD_BUDGET],POLL_BUDGET+1
    jmp enter_link

IFNDEF SMT9_CHECKPOINT_TEST_HOOK
poll_requests:
    smt9_scan_request_service poll_checkpoint,poll_gpu
ENDIF
poll_checkpoint:
    mov r9d,1
    jmp poll_no_observation
IFDEF SMT9_CHECKPOINT_TEST_HOOK
poll_hook:
    mov r9d,2
    jmp publish_poll
ENDIF
poll_gpu:
    mov r9d,3
    jmp poll_no_observation
poll_apc:
    lea r10d,[r10-49h]
    mov r9d,4
    jmp publish_poll
poll_waiter:
    mov r9d,5
    jmp poll_no_observation
poll_idle:
    mov r9d,-1
poll_no_observation:
    mov r10d,0
publish_poll:
    mov DWORD PTR [r14+52],EXIT_POLL
    mov [r14+SCAN_STAGE],r9d
    mov [r14+SCAN_OBSERVED],r10
    jmp publish_call_return

; The exception filter supplied the guest PC after matching a DIV instruction.
; Leave the generated block before guest SEH can run or save a checkpoint.
smt9_native_block_divide_gate LABEL BYTE
    mov DWORD PTR [r14+52],EXIT_DIVIDE
    mov [r14+48],r11d
    jmp publish_registers

invalid_target:
    mov DWORD PTR [r14+52],EXIT_INVALID_TARGET
    jmp publish_target

publish_jump:
    mov DWORD PTR [r14+52],1
publish_target:
    mov [r14+48],r11d
    mov r10,r13
    jmp publish_registers

publish_registers:
    mov [r14+28],r10d
    mov r9,[r14]
    mov [r9+0],eax
    mov [r9+4],ecx
    mov [r9+8],edx
    mov [r9+12],r12d
    mov [r9+16],ebx
    mov [r9+20],esi
    mov [r9+24],edi
    mov [r14+36],ebp
    mov QWORD PTR [r14+40],0
    add rsp,24
    pop rbp
    pop rdi
    pop rsi
    pop rbx
    pop r12
    pop r13
    pop r14
    pop r15
    ret
smt9_run_native_block ENDP

; The cache lookup can grow its arena and call Windows. Save only the
; volatile registers that carry the guest's live integer state and target.
link_forward PROC FRAME
    sub rsp,72
    .allocstack 72
    .endprolog
    mov [rsp+32],rax
    mov [rsp+40],rcx
    mov [rsp+48],rdx
    mov [rsp+56],r11
    mov ecx,r11d
    mov rdx,r15
    call smt9_native_block_entry
    mov r8,rax
    mov rax,[rsp+32]
    mov rcx,[rsp+40]
    mov rdx,[rsp+48]
    mov r11,[rsp+56]
    add rsp,72
    ret
link_forward ENDP

; R8D is the guest PC. R9D is log2(width), bit 2 for a source index,
; bit 3 for a comparison and bit 4 for REPNE.
; The source and destination start as guest offsets. Work only inside flat
; RAM and leave any remainder in ECX for the emitted single-element path.
smt9_native_block_repeat PROC FRAME
    .endprolog
    mov [r14+48],r8d
    pushfq
    pop r11
    mov r13d,ecx
    mov ecx,r9d
    and ecx,3
    mov r8d,1
    shl r8d,cl
    mov r10d,smt9_native_block_mmio_base
    sub r10d,r8d
    cmp edi,r10d
    ja repeat_no_chunk
    test r9d,4
    jz repeat_direction
    cmp esi,r10d
    ja repeat_no_chunk

repeat_direction:
    mov r8,[r14]
    cmp DWORD PTR [r8+32],0
    jne repeat_backward

    ; The highest forward address reaches the aperture first.
    mov r10d,edi
    test r9d,4
    jz repeat_forward_room
    cmp r10d,esi
    cmovb r10d,esi
repeat_forward_room:
    neg r10d
    add r10d,smt9_native_block_mmio_base
    shr r10d,cl
    xor r8d,r8d
    jmp repeat_clip

repeat_backward:
    ; The lowest backward address wraps first.
    mov r10d,edi
    test r9d,4
    jz repeat_backward_room
    cmp r10d,esi
    cmova r10d,esi
repeat_backward_room:
    shr r10d,cl
    inc r10d
    mov r8d,1

repeat_clip:
    cmp r13d,r10d
    cmovb r10d,r13d
    mov ecx,r10d
    sub r13d,ecx
    lea rdi,[r15+rdi]
    test r9d,4
    jz repeat_dispatch
    lea rsi,[r15+rsi]

repeat_dispatch:
    lea r10,smt9_native_block_repeat_instructions
    test r8d,r8d
    jz repeat_instruction
    std
repeat_instruction:
    jmp QWORD PTR [r10+r9*8]

repeat_stosb LABEL BYTE
    rep stosb
    jmp repeat_restore_destination
repeat_stosw LABEL BYTE
    rep stosw
    jmp repeat_restore_destination
repeat_stosd LABEL BYTE
    rep stosd
    jmp repeat_restore_destination
repeat_movsb LABEL BYTE
    rep movsb
    jmp repeat_restore_source
repeat_movsw LABEL BYTE
    rep movsw
    jmp repeat_restore_source
repeat_movsd LABEL BYTE
    rep movsd
repeat_restore_source:
    sub esi,r15d
repeat_restore_destination:
    cld
    sub edi,r15d
repeat_finish:
    mov ecx,r13d
    push r11
    popfq
    ret

repe_scasb LABEL BYTE
    repe scasb
    jmp repeat_compare_destination
repe_scasw LABEL BYTE
    repe scasw
    jmp repeat_compare_destination
repe_scasd LABEL BYTE
    repe scasd
    jmp repeat_compare_destination
repe_cmpsb LABEL BYTE
    repe cmpsb
    jmp repeat_compare_source
repe_cmpsw LABEL BYTE
    repe cmpsw
    jmp repeat_compare_source
repe_cmpsd LABEL BYTE
    repe cmpsd
    jmp repeat_compare_source
repne_scasb LABEL BYTE
    repne scasb
    jmp repeat_compare_destination
repne_scasw LABEL BYTE
    repne scasw
    jmp repeat_compare_destination
repne_scasd LABEL BYTE
    repne scasd
    jmp repeat_compare_destination
repne_cmpsb LABEL BYTE
    repne cmpsb
    jmp repeat_compare_source
repne_cmpsw LABEL BYTE
    repne cmpsw
    jmp repeat_compare_source
repne_cmpsd LABEL BYTE
    repne cmpsd
    jmp repeat_compare_source
repeat_compare_source:
    cld
    pushfq
    pop r11
    sub esi,r15d
    jmp repeat_compare_restore
repeat_compare_destination:
    cld
    pushfq
    pop r11
repeat_compare_restore:
    sub edi,r15d
    lea ecx,[rcx+r13]
    push r11
    popfq
    ret

repeat_no_chunk:
    mov ecx,r13d
    test r9d,8
    jz repeat_finish
    ; No comparison ran here. Set the loop condition to reach the scalar
    ; device element. Its comparison replaces these arithmetic flags.
    test r9d,16
    ret
smt9_native_block_repeat ENDP

ALIGN 8
smt9_native_block_repeat_instructions LABEL QWORD
    DQ repeat_stosb,repeat_stosw,repeat_stosd,0
    DQ repeat_movsb,repeat_movsw,repeat_movsd,0
    DQ repe_scasb,repe_scasw,repe_scasd,0
    DQ repe_cmpsb,repe_cmpsw,repe_cmpsd,0
    DQ 8 DUP(0)
    DQ repne_scasb,repne_scasw,repne_scasd,0
    DQ repne_cmpsb,repne_cmpsw,repne_cmpsd

; Both the native jump gate and the C cache use this byte comparison.
; R8 is the block and R10 is the guest address. Clobbers RAX, RCX, R9,
; XMM0 and XMM1. The dynamic integer path owns no live SIMD registers.
; Returns ZF=1 on equality, with no access past the recorded byte span.
block_bytes_match PROC
    movzx ecx,BYTE PTR [r8+CACHE_FAULT_COUNT]
    lea r9,[r8+rcx*8+CACHE_FAULTS]
    movzx ecx,WORD PTR [r8+CACHE_BYTES]
    cmp ecx,16
    jb less_than_16

vector_loop:
    movdqu xmm0,[r10+rcx-16]
    movdqu xmm1,[r9+rcx-16]
    pcmpeqb xmm0,xmm1
    pmovmskb eax,xmm0
    cmp eax,0ffffh
    jne compare_done
    sub ecx,16
    cmp ecx,16
    jae vector_loop
    test ecx,ecx
    jz compare_done
    ; The first vector overlaps the last compared range.
    movdqu xmm0,[r10]
    movdqu xmm1,[r9]
    pcmpeqb xmm0,xmm1
    pmovmskb eax,xmm0
    cmp eax,0ffffh
    ret

less_than_16:
    cmp ecx,8
    jb less_than_8
    mov rax,[r10]
    cmp rax,[r9]
    jne compare_done
    mov rax,[r10+rcx-8]
    cmp rax,[r9+rcx-8]
    ret

less_than_8:
    cmp ecx,4
    jb less_than_4
    mov eax,[r10]
    cmp eax,[r9]
    jne compare_done
    mov eax,[r10+rcx-4]
    cmp eax,[r9+rcx-4]
    ret

less_than_4:
    cmp ecx,2
    jb single_byte
    mov ax,[r10]
    cmp ax,[r9]
    jne compare_done
    mov ax,[r10+rcx-2]
    cmp ax,[r9+rcx-2]
    ret

single_byte:
    test ecx,ecx
    jz compare_done
    mov al,[r10]
    cmp al,[r9]

compare_done:
    ret
block_bytes_match ENDP

smt9_native_block_bytes_equal PROC FRAME
    sub rsp,8
    .allocstack 8
    .endprolog
    mov r8,rcx
    mov r10,rdx
    call block_bytes_match
    sete al
    movzx eax,al
    add rsp,8
    ret
smt9_native_block_bytes_equal ENDP
END
