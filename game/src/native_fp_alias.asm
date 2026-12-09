; Internal masked-slot MMX transport, one authoritative source/destination copy.
; Linker SECTIONREL values identify each existing TLS symbol independently.
EXTERN _tls_index:DWORD
EXTERN g_mm0:QWORD, g_mm1:QWORD, g_mm2:QWORD, g_mm3:QWORD
EXTERN g_mm4:QWORD, g_mm5:QWORD, g_mm6:QWORD, g_mm7:QWORD
.const
ALIGN 4
mmx_tls_offsets DWORD SECTIONREL g_mm0, SECTIONREL g_mm1, SECTIONREL g_mm2, SECTIONREL g_mm3
                DWORD SECTIONREL g_mm4, SECTIONREL g_mm5, SECTIONREL g_mm6, SECTIONREL g_mm7
.code
PUBLIC smt9_mmx_copy_slots
smt9_mmx_copy_slots PROC
    mov r8, QWORD PTR gs:[58h]
    mov eax, DWORD PTR _tls_index
    mov r8, QWORD PTR [r8+rax*8]
    lea r9, mmx_tls_offsets
    mov eax, DWORD PTR [r9+rdx*4]
    mov r10d, DWORD PTR [r9+rcx*4]
    mov rax, QWORD PTR [r8+rax]
    mov QWORD PTR [r8+r10], rax
    ret
smt9_mmx_copy_slots ENDP
END
