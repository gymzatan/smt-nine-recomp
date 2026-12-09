sine_body PROC
; 23AC50 LEA EDX,[ESP+4]; CALL23E435 guest return push.
 lea edx,[r12+4]
 lea r12d,[r12-4]
PUBLIC gsp_crt_AC54
gsp_crt_AC54 LABEL BYTE
 mov DWORD PTR [r15+r12],23AC59h
; 23E435 original finite classifier and original FLD.
PUBLIC gsp_crt_E435
 lea r10d,[rdx+4]
gsp_crt_E435 LABEL BYTE
 mov eax,DWORD PTR [r15+r10]
 and eax,7ff00000h
 cmp eax,7ff00000h
 je gsp_sine_unsupported_nonfinite
 mov [r14+600],edx
PUBLIC gsp_crt_E444
gsp_crt_E444 LABEL BYTE
 fld QWORD PTR [r15+rdx]
; Actual RET reads its32bit guest return. Don't conflate with hostRET.
PUBLIC gsp_crt_E446
gsp_crt_E446 LABEL BYTE
 mov r10d,DWORD PTR [r15+r12]
 lea r12d,[r12+4]
 mov r9d,ecx
 lea ecx,[r10-23ac59h]
 jrcxz classifier_return_ok
 jmp gsp_sine_invalid_guest_return
classifier_return_ok:
 mov ecx,r9d
;23AC59 PUSH EDX and FNSTCW partial store.
 lea r12d,[r12-4]
PUBLIC gsp_crt_AC59
gsp_crt_AC59 LABEL BYTE
 mov DWORD PTR [r15+r12],edx
 fwait
PUBLIC gsp_crt_AC5B
gsp_crt_AC5B LABEL BYTE
 fnstcw WORD PTR [r15+r12]
 je gsp_sine_unsupported_nonfinite
PUBLIC gsp_crt_AC60
gsp_crt_AC60 LABEL BYTE
 movzx r10d,WORD PTR [r15+r12]
 cmp r10w,27fh
 je gsp_sine_native_fsin
PUBLIC gsp_crt_AC68
gsp_crt_AC68 LABEL BYTE
 fldcw WORD PTR [r15+34611ch]
gsp_sine_native_fsin:
 mov r8d,23ac6eh
 fsin
 fwait
 fnstsw ax
 sahf
 jp gsp_reduce
gsp_reduce_policy:
PUBLIC gsp_crt_AC76
gsp_crt_AC76 LABEL BYTE
 mov r9d,DWORD PTR [r15+6dfb6ch]
 mov [r14+604],r9d
 cmp r9d,0
 jne gsp_sine_policy_nonzero
 mov edx,1eh
 mov ecx,5341c4h
;23E49B normal policy tail.
 mov DWORD PTR [r14+616],0
PUBLIC gsp_crt_E49B
gsp_crt_E49B LABEL BYTE
 mov ax,WORD PTR [r15+r12]
 movzx r9d,ax
 mov [r14+608],r9d
 mov [r14+612],r9d
 mov DWORD PTR [r14+616],1
 cmp ax,27fh
 je gsp_sine_return_value
 and ax,20h
 movzx r9d,ax
 mov [r14+612],r9d
 mov DWORD PTR [r14+616],2
 je gsp_sine_restore_cw
 fwait
 fnstsw ax
 and ax,20h
 movzx r9d,ax
 mov [r14+612],r9d
 mov DWORD PTR [r14+616],2
 je gsp_sine_restore_cw
PUBLIC gsp_sine_unsupported_callback
gsp_sine_unsupported_callback::
 mov DWORD PTR [r14+40],23e4b4h
 mov DWORD PTR [r14+44],3
 mov [r14+576],r11d
 mov [r14+580],r13d
 mov [r14+584],r8d
 ret
gsp_sine_restore_cw:
PUBLIC gsp_crt_E4C0
gsp_crt_E4C0 LABEL BYTE
 fldcw WORD PTR [r15+r12]
 jmp gsp_sine_return_value
gsp_sine_policy_nonzero:
;23E48E normal policy bypass path.
 mov DWORD PTR [r14+616],0
PUBLIC gsp_crt_E48E
gsp_crt_E48E LABEL BYTE
 movzx r9d,WORD PTR [r15+r12]
 mov [r14+608],r9d
 mov [r14+612],r9d
 mov DWORD PTR [r14+616],1
 cmp r9w,27fh
 je gsp_sine_return_value
PUBLIC gsp_crt_E496
gsp_crt_E496 LABEL BYTE
 fldcw WORD PTR [r15+r12]
gsp_sine_return_value:
PUBLIC gsp_crt_return_pop
gsp_crt_return_pop LABEL BYTE
 mov edx,DWORD PTR [r15+r12]
 lea r12d,[r12+4]
PUBLIC gsp_crt_return_ret
gsp_crt_return_ret LABEL BYTE
 mov r10d,DWORD PTR [r15+r12]
 lea r12d,[r12+4]
 mov r9d,ecx
 mov ecx,r11d
 not ecx
 lea ecx,[r10+rcx+1]
 jrcxz sine_return_ok
 jmp gsp_sine_invalid_guest_return
sine_return_ok:
 mov ecx,r9d
 ret
PUBLIC gsp_sine_unsupported_nonfinite
gsp_sine_unsupported_nonfinite::
 mov DWORD PTR [r14+40],23e447h
 mov DWORD PTR [r14+44],1
 mov [r14+576],r11d
 mov [r14+580],r13d
 mov [r14+584],r8d
 ret
PUBLIC gsp_sine_unsupported_range
gsp_sine_unsupported_range::
 mov DWORD PTR [r14+40],23ac93h
 mov DWORD PTR [r14+44],2
 ret
PUBLIC gsp_sine_invalid_guest_return
gsp_sine_invalid_guest_return::
 mov ecx,r9d
 mov DWORD PTR [r14+40],r10d
 mov DWORD PTR [r14+44],5
 ret


gsp_reduce:
PUBLIC gsp_crt_AC93
gsp_crt_AC93 LABEL BYTE
 fld TBYTE PTR [r15+34611eh]
 fxch st(1)
gsp_reduce_loop:
 fprem1
 fwait
 fnstsw ax
 sahf
 jp gsp_reduce_loop
 fstp st(1)
 mov r8d,23aca5h
 fsin
 ; Leave after the sole generated finite reduction service boundary.
 mov DWORD PTR [r14+40],23ac76h
 mov DWORD PTR [r14+44],2
 mov [r14+576],r11d
 mov [r14+580],r13d
 mov [r14+584],r8d
 mov [r14+588],r10d
 ret
sine_body ENDP
