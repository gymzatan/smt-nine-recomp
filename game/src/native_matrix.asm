; Original matrix SSE operand order; RCX/RDX inputs, R8 output address slot,
; R9 points to six private result vectors distinct from both guest inputs.
.code
smt9_matrix_rows PROC
    movups xmm2, XMMWORD PTR [rcx]
    shufps xmm2, xmm2, 0
    movups xmm5, XMMWORD PTR [rdx]
    mulps xmm2, xmm5
    movups xmm1, XMMWORD PTR [rcx]
    shufps xmm1, xmm1, 85
    movups xmm5, XMMWORD PTR [rdx + 16]
    mulps xmm1, xmm5
    movups xmm0, XMMWORD PTR [rcx]
    shufps xmm0, xmm0, 170
    movups xmm5, XMMWORD PTR [rdx + 32]
    mulps xmm0, xmm5
    addps xmm2, xmm1
    movups xmm1, XMMWORD PTR [rcx]
    shufps xmm1, xmm1, 255
    movups xmm5, XMMWORD PTR [rdx + 48]
    mulps xmm1, xmm5
    addps xmm2, xmm0
    movups xmm3, XMMWORD PTR [rcx + 16]
    shufps xmm3, xmm3, 0
    addps xmm2, xmm1
    movups XMMWORD PTR [r9 + 32], xmm2
    movups xmm2, XMMWORD PTR [rdx]
    mulps xmm3, xmm2
    movups xmm1, XMMWORD PTR [rcx + 16]
    shufps xmm1, xmm1, 85
    movups xmm2, XMMWORD PTR [rdx + 16]
    mulps xmm1, xmm2
    movups xmm0, XMMWORD PTR [rcx + 16]
    shufps xmm0, xmm0, 170
    movups xmm2, XMMWORD PTR [rdx + 32]
    mulps xmm0, xmm2
    addps xmm3, xmm1
    movups xmm1, XMMWORD PTR [rcx + 16]
    shufps xmm1, xmm1, 255
    movups xmm2, XMMWORD PTR [rdx + 48]
    mulps xmm1, xmm2
    addps xmm3, xmm0
    movups xmm4, XMMWORD PTR [rcx + 32]
    shufps xmm4, xmm4, 0
    addps xmm3, xmm1
    movups xmm2, XMMWORD PTR [rdx]
    mulps xmm4, xmm2
    movups xmm1, XMMWORD PTR [rcx + 32]
    shufps xmm1, xmm1, 85
    movups xmm2, XMMWORD PTR [rdx + 16]
    mulps xmm1, xmm2
    movups xmm0, XMMWORD PTR [rcx + 32]
    shufps xmm0, xmm0, 170
    movups xmm2, XMMWORD PTR [rdx + 32]
    mulps xmm0, xmm2
    addps xmm4, xmm1
    movups xmm1, XMMWORD PTR [rcx + 32]
    shufps xmm1, xmm1, 255
    movups xmm2, XMMWORD PTR [rdx + 48]
    mulps xmm1, xmm2
    addps xmm4, xmm0
    movups xmm5, XMMWORD PTR [rcx + 48]
    shufps xmm5, xmm5, 0
    addps xmm4, xmm1
    movups xmm2, XMMWORD PTR [rdx]
    mulps xmm5, xmm2
    movups xmm1, XMMWORD PTR [rcx + 48]
    shufps xmm1, xmm1, 85
    movups xmm2, XMMWORD PTR [rdx + 16]
    mulps xmm1, xmm2
    movups xmm0, XMMWORD PTR [rcx + 48]
    shufps xmm0, xmm0, 170
    movups xmm2, XMMWORD PTR [rdx + 32]
    mulps xmm0, xmm2
    addps xmm5, xmm1
    movups xmm1, XMMWORD PTR [rcx + 48]
    shufps xmm1, xmm1, 255
    movups xmm2, XMMWORD PTR [rdx + 48]
    mulps xmm1, xmm2
    mov eax, DWORD PTR [r8]
    addps xmm5, xmm0
    addps xmm5, xmm1
    movups XMMWORD PTR [r9 + 0], xmm0
    movups XMMWORD PTR [r9 + 16], xmm1
    movups XMMWORD PTR [r9 + 48], xmm3
    movups XMMWORD PTR [r9 + 64], xmm4
    movups XMMWORD PTR [r9 + 80], xmm5
    ret
smt9_matrix_rows ENDP
; Original data-only matrix transpose; RCX source, RDX final XMM values.
smt9_matrix_transpose_rows PROC
    movups xmm0, XMMWORD PTR [rcx]
    movups xmm2, XMMWORD PTR [rcx + 16]
    movups xmm3, XMMWORD PTR [rcx + 32]
    movups xmm5, XMMWORD PTR [rcx + 48]
    movaps xmm1, xmm0
    movaps xmm4, xmm3
    unpcklps xmm0, xmm2
    unpckhps xmm1, xmm2
    unpcklps xmm3, xmm5
    unpckhps xmm4, xmm5
    movups XMMWORD PTR [rdx + 0], xmm0
    movups XMMWORD PTR [rdx + 16], xmm1
    movups XMMWORD PTR [rdx + 32], xmm2
    movups XMMWORD PTR [rdx + 48], xmm3
    movups XMMWORD PTR [rdx + 64], xmm4
    movups XMMWORD PTR [rdx + 80], xmm5
    ret
smt9_matrix_transpose_rows ENDP

; Exact arithmetic status bits shared by comparisons and the sound-table row.
INCLUDE native_status.inc

SMT9_COMPARE_STATUS MACRO lhsReg, rhsReg
    xor eax, eax
    cmp lhsReg, rhsReg
    IFDIF <rhsReg>, <0>
    SMT9_CAPTURE_STATUS dl, edx
    ELSE
    SMT9_CAPTURE_STATUS
    ENDIF
    ret
ENDM

smt9_cmp32_flags PROC
    SMT9_COMPARE_STATUS ecx, edx
smt9_cmp32_flags ENDP

smt9_cmp8_flags PROC
    SMT9_COMPARE_STATUS cl, dl
smt9_cmp8_flags ENDP

smt9_cmp16_flags PROC
    SMT9_COMPARE_STATUS cx, dx
smt9_cmp16_flags ENDP

smt9_cmp8_zero_flags PROC
    SMT9_COMPARE_STATUS cl, 0
smt9_cmp8_zero_flags ENDP

smt9_cmp32_zero_flags PROC
    SMT9_COMPARE_STATUS ecx, 0
smt9_cmp32_zero_flags ENDP
; Original point SSE order; RCX source, RDX matrix, R8 output slot,
; R9 final XMM1/XMM2/XMM3. The output address loads at its original boundary.
smt9_point_rows PROC
    movss xmm2, DWORD PTR [rcx]
    shufps xmm2, xmm2, 0
    movups xmm0, XMMWORD PTR [rdx]
    mulps xmm2, xmm0
    movss xmm1, DWORD PTR [rcx + 4]
    shufps xmm1, xmm1, 0
    movups xmm0, XMMWORD PTR [rdx + 16]
    mulps xmm1, xmm0
    movss xmm3, DWORD PTR [rcx + 8]
    shufps xmm3, xmm3, 0
    movups xmm0, XMMWORD PTR [rdx + 32]
    mulps xmm3, xmm0
    movups xmm0, XMMWORD PTR [rdx + 48]
    addps xmm2, xmm0
    mov eax, DWORD PTR [r8]
    addps xmm2, xmm1
    addps xmm2, xmm3
    movups XMMWORD PTR [r9], xmm1
    movups XMMWORD PTR [r9 + 16], xmm2
    movups XMMWORD PTR [r9 + 32], xmm3
    ret
smt9_point_rows ENDP
; Original interpolation over authoritative XMM state; RCX XMM1,
; RDX XMM2, R8 weight, R9 output slot, stack argument5 XMM0.
smt9_lerp_rows PROC
    mov r10, QWORD PTR [rsp + 40]
    movups xmm1, XMMWORD PTR [rcx]
    movups xmm2, XMMWORD PTR [rdx]
    subps xmm2, xmm1
    movups XMMWORD PTR [rdx], xmm2
    movss xmm0, DWORD PTR [r8]
    shufps xmm0, xmm0, 0
    movups XMMWORD PTR [r10], xmm0
    mulps xmm0, xmm2
    movups XMMWORD PTR [r10], xmm0
    addps xmm0, xmm1
    movups XMMWORD PTR [r10], xmm0
    mov eax, DWORD PTR [r9]
    ret
smt9_lerp_rows ENDP
; Publish each architectural destination before the next arithmetic fault.
SMT9_ORDERED_DOT MACRO routine, shuffle, pairs
routine PROC
    movups xmm1, XMMWORD PTR [rdx]
    movups xmm2, XMMWORD PTR [r8]
    mulps xmm1, xmm2
    movups XMMWORD PTR [rdx], xmm1
    movaps xmm0, xmm1
    movups XMMWORD PTR [rcx], xmm0
    REPEAT pairs
        shufps xmm0, xmm0, shuffle
        movups XMMWORD PTR [rcx], xmm0
        addps xmm1, xmm0
        movups XMMWORD PTR [rdx], xmm1
    ENDM
    ret
routine ENDP
ENDM
SMT9_ORDERED_DOT smt9_dot4_ordered, 093h, 3
; Original 46-instruction voice pack. R10D/R11D/R8D/R9D hold guest EAX/ECX/EDX/ESI.
; Publish only at original guest accesses; all entry indices share this same instruction stream.
PACK_FIELDS MACRO
    mov rax, QWORD PTR [r13]
    mov DWORD PTR [rax], ebp
    mov rax, QWORD PTR [r13 + 8]
    mov DWORD PTR [rax], edi
    mov rax, QWORD PTR [r13 + 16]
    mov DWORD PTR [rax], esi
ENDM
PACK_RESULT MACRO value, shift_carry
    IF shift_carry
        setc sil
        movzx esi, sil
    ELSE
        xor esi, esi
    ENDIF
    mov ebp, value
    mov edi, ebp
ENDM
.code
ALIGN 16
smt9_voice_pack PROC FRAME
    push rbx
    .pushreg rbx
    push rbp
    .pushreg rbp
    push rsi
    .pushreg rsi
    push rdi
    .pushreg rdi
    push r12
    .pushreg r12
    push r13
    .pushreg r13
    push r14
    .pushreg r14
    push r15
    .pushreg r15
    .endprolog
    mov rbx, rcx
    mov r12, rdx
    mov r14d, r8d
    mov r13, r9
    mov edx, DWORD PTR [rsp + 104]
    mov r10d, DWORD PTR [rbx + 0]
    mov r11d, DWORD PTR [rbx + 4]
    mov r8d, DWORD PTR [rbx + 8]
    mov r9d, DWORD PTR [rbx + 20]
    mov r15d, DWORD PTR [rbx + 16]
    mov rax, QWORD PTR [r13]
    mov ebp, DWORD PTR [rax]
    mov rax, QWORD PTR [r13 + 8]
    mov edi, DWORD PTR [rax]
    mov rax, QWORD PTR [r13 + 16]
    mov esi, DWORD PTR [rax]
    test edx, edx
    je pack_2A6ACA
    cmp edx, 45
    ja pack_invalid
    lea rax, pack_entries
    movsxd rcx, DWORD PTR [rax + rdx*4]
    add rax, rcx
    jmp rax
pack_invalid:
    int 3
    ALIGN 4
pack_entries LABEL DWORD
    DD pack_2A6ACA - pack_entries
    DD pack_2A6ACD - pack_entries
    DD pack_2A6AD0 - pack_entries
    DD pack_2A6AD2 - pack_entries
    DD pack_2A6AD5 - pack_entries
    DD pack_2A6AD8 - pack_entries
    DD pack_2A6ADA - pack_entries
    DD pack_2A6ADD - pack_entries
    DD pack_2A6AE0 - pack_entries
    DD pack_2A6AE6 - pack_entries
    DD pack_2A6AE8 - pack_entries
    DD pack_2A6AEB - pack_entries
    DD pack_2A6AEE - pack_entries
    DD pack_2A6AF0 - pack_entries
    DD pack_2A6AF3 - pack_entries
    DD pack_2A6AF5 - pack_entries
    DD pack_2A6AF8 - pack_entries
    DD pack_2A6AFB - pack_entries
    DD pack_2A6AFE - pack_entries
    DD pack_2A6B00 - pack_entries
    DD pack_2A6B06 - pack_entries
    DD pack_2A6B09 - pack_entries
    DD pack_2A6B0B - pack_entries
    DD pack_2A6B0E - pack_entries
    DD pack_2A6B11 - pack_entries
    DD pack_2A6B17 - pack_entries
    DD pack_2A6B19 - pack_entries
    DD pack_2A6B1C - pack_entries
    DD pack_2A6B1E - pack_entries
    DD pack_2A6B21 - pack_entries
    DD pack_2A6B24 - pack_entries
    DD pack_2A6B26 - pack_entries
    DD pack_2A6B29 - pack_entries
    DD pack_2A6B2D - pack_entries
    DD pack_2A6B30 - pack_entries
    DD pack_2A6B35 - pack_entries
    DD pack_2A6B38 - pack_entries
    DD pack_2A6B3A - pack_entries
    DD pack_2A6B3D - pack_entries
    DD pack_2A6B40 - pack_entries
    DD pack_2A6B46 - pack_entries
    DD pack_2A6B48 - pack_entries
    DD pack_2A6B4B - pack_entries
    DD pack_2A6B4E - pack_entries
    DD pack_2A6B51 - pack_entries
    DD pack_2A6B53 - pack_entries
pack_2A6ACA:
    lea eax, [r14d - 02ch]
PUBLIC pack_access_2A6ACA
pack_access_2A6ACA::
    mov r10d, DWORD PTR [r12 + rax]
pack_2A6ACD:
    mov DWORD PTR [rbx + 0], r10d
    lea eax, [r14d - 044h]
PUBLIC pack_access_2A6ACD
pack_access_2A6ACD::
    mov r11d, DWORD PTR [r12 + rax]
pack_2A6AD0:
    mov r8d, r10d
pack_2A6AD2:
    and r8d, 0fh
pack_2A6AD5:
    shl r11d, 4
pack_2A6AD8:
    or r8d, r11d
    PACK_RESULT r8d, 0
pack_2A6ADA:
    mov DWORD PTR [rbx + 4], r11d
    mov DWORD PTR [rbx + 8], r8d
    PACK_FIELDS
    lea eax, [r14d - 048h]
PUBLIC pack_access_2A6ADA
pack_access_2A6ADA::
    mov r11d, DWORD PTR [r12 + rax]
pack_2A6ADD:
    shl r8d, 0ch
pack_2A6AE0:
    and r11d, 0fffh
pack_2A6AE6:
    or r8d, r11d
    PACK_RESULT r8d, 0
pack_2A6AE8:
    mov DWORD PTR [rbx + 4], r11d
    mov DWORD PTR [rbx + 8], r8d
    PACK_FIELDS
    lea eax, [r14d - 030h]
PUBLIC pack_access_2A6AE8
pack_access_2A6AE8::
    mov r11d, DWORD PTR [r12 + rax]
pack_2A6AEB:
    shl r8d, 4
pack_2A6AEE:
    mov r9d, r11d
pack_2A6AF0:
    and r9d, 0fh
pack_2A6AF3:
    or r8d, r9d
    PACK_RESULT r8d, 0
pack_2A6AF5:
    mov DWORD PTR [rbx + 4], r11d
    mov DWORD PTR [rbx + 8], r8d
    mov DWORD PTR [rbx + 20], r9d
    PACK_FIELDS
    lea eax, [r14d + 8]
PUBLIC pack_access_2A6AF5
pack_access_2A6AF5::
    mov r9d, DWORD PTR [r12 + rax]
pack_2A6AF8:
    mov DWORD PTR [rbx + 20], r9d
    lea eax, [r9d + r15d*4]
PUBLIC pack_access_2A6AF8
pack_access_2A6AF8::
    mov DWORD PTR [r12 + rax], r8d
pack_2A6AFB:
    lea eax, [r14d - 03ch]
PUBLIC pack_access_2A6AFB
pack_access_2A6AFB::
    mov r8d, DWORD PTR [r12 + rax]
pack_2A6AFE:
    mov r9d, r10d
pack_2A6B00:
    and r9d, 0f0h
pack_2A6B06:
    shl r8d, 8
pack_2A6B09:
    or r9d, r8d
    PACK_RESULT r9d, 0
pack_2A6B0B:
    mov DWORD PTR [rbx + 8], r8d
    mov DWORD PTR [rbx + 20], r9d
    PACK_FIELDS
    lea eax, [r14d - 040h]
PUBLIC pack_access_2A6B0B
pack_access_2A6B0B::
    mov r8d, DWORD PTR [r12 + rax]
pack_2A6B0E:
    shl r9d, 8
pack_2A6B11:
    and r8d, 0fffh
pack_2A6B17:
    or r9d, r8d
pack_2A6B19:
    shl r9d, 4
pack_2A6B1C:
    mov r8d, r11d
pack_2A6B1E:
    shr r8d, 4
pack_2A6B21:
    and r8d, 0fh
pack_2A6B24:
    or r9d, r8d
    PACK_RESULT r9d, 0
pack_2A6B26:
    mov DWORD PTR [rbx + 8], r8d
    mov DWORD PTR [rbx + 20], r9d
    PACK_FIELDS
    lea eax, [r14d + 8]
PUBLIC pack_access_2A6B26
pack_access_2A6B26::
    mov r8d, DWORD PTR [r12 + rax]
pack_2A6B29:
    mov DWORD PTR [rbx + 8], r8d
    lea eax, [r8d + r15d*4 + 0ch]
PUBLIC pack_access_2A6B29
pack_access_2A6B29::
    mov DWORD PTR [r12 + rax], r9d
pack_2A6B2D:
    lea eax, [r14d - 034h]
PUBLIC pack_access_2A6B2D
pack_access_2A6B2D::
    mov r9d, DWORD PTR [r12 + rax]
pack_2A6B30:
    and r10d, 0f00h
pack_2A6B35:
    shl r9d, 0ch
pack_2A6B38:
    or r10d, r9d
    PACK_RESULT r10d, 0
pack_2A6B3A:
    mov DWORD PTR [rbx + 0], r10d
    mov DWORD PTR [rbx + 20], r9d
    PACK_FIELDS
    lea eax, [r14d - 038h]
PUBLIC pack_access_2A6B3A
pack_access_2A6B3A::
    mov r9d, DWORD PTR [r12 + rax]
pack_2A6B3D:
    shl r10d, 4
pack_2A6B40:
    and r9d, 0fffh
pack_2A6B46:
    or r10d, r9d
pack_2A6B48:
    shr r11d, 8
pack_2A6B4B:
    shl r10d, 4
pack_2A6B4E:
    and r11d, 0fh
pack_2A6B51:
    or r10d, r11d
    PACK_RESULT r10d, 0
pack_2A6B53:
    mov DWORD PTR [rbx + 0], r10d
    mov DWORD PTR [rbx + 4], r11d
    mov DWORD PTR [rbx + 20], r9d
    PACK_FIELDS
    lea eax, [r8d + r15d*4 + 018h]
PUBLIC pack_access_2A6B53
pack_access_2A6B53::
    mov DWORD PTR [r12 + rax], r10d
    pop r15
    pop r14
    pop r13
    pop r12
    pop rdi
    pop rsi
    pop rbp
    pop rbx
    ret
smt9_voice_pack ENDP
smt9_abs32_result_flags PROC
 mov r8d, ecx
 mov r9d, edx
 test ecx, ecx
 jns abs_nonnegative
 neg r8d
 SMT9_CAPTURE_STATUS dl, edx
 and eax, 08D5h
 and r9d, NOT 08D5h
 jmp abs_merge
abs_nonnegative:
 SMT9_CAPTURE_STATUS
 and eax, 08C5h
 and r9d, NOT 08C5h
abs_merge:
 or eax, r9d
 shl r8, 32
 or rax, r8
 ret
smt9_abs32_result_flags ENDP

SMT9_ORDERED_DOT smt9_dot3_ordered, 032h, 2
; RCX = lane index, RDX = game EFLAGS, R8 = contiguous comparison locals,
; R9 = mapped DWORD destination for the original MOV [EBP-4], ESI.
smt9_voice_lane_tail PROC
    mov eax, ecx
    bts rax, 35                   ; low DWORD = index; high DWORD = 8
    mov QWORD PTR [r8], rax       ; _fa, _fb
    mov QWORD PTR [r8+8], rax     ; _fas, _fbs
    cmp ecx, 8
    SMT9_CAPTURE_STATUS r10b, r10d
    and eax, 08D5h
    mov r11d, DWORD PTR [rdx]
    and r11d, NOT 08D5h
    or r11d, eax
    mov DWORD PTR [rdx], r11d
    and eax, 1
    mov DWORD PTR [r8+16], eax
    PUBLIC smt9_voice_lane_write
smt9_voice_lane_write LABEL BYTE
    mov DWORD PTR [r9], ecx
    ; A guest store fault can change the carry used by the original JB.
    mov eax, DWORD PTR [rdx]
    and eax, 1
    ret
smt9_voice_lane_tail ENDP

; Windows x64 comparison of two double values widened from binary32.
; AH carries x87 C3/C2/C0; AL carries recomp_fcmp's signed result.
PUBLIC smt9_pose_f32_compare
smt9_pose_f32_compare PROC
    ucomisd xmm0, xmm1
    jp pose_f32_unordered
    lahf
    seta al
    sbb al, 0
    and eax, 45FFh
    ret
pose_f32_unordered:
    mov eax, 4502h
    ret
smt9_pose_f32_compare ENDP

END
