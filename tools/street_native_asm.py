"""Emit the maintained Win64 street loops from the supplied normal XBE input."""
from pathlib import Path
from types import SimpleNamespace
import argparse,struct,hashlib,re
from common import write_if_changed
import capstone
from capstone.x86_const import X86_OP_IMM, X86_OP_MEM, X86_REG_ESP, X86_REG_FS

source_dir = Path(__file__).resolve().parent


# Guest GPRs use the corresponding zero-extended host registers. R12 is the
# guest stack pointer, R15 is the mapping bias, and R10 is instruction scratch.
_GUEST_ADDRESS_REGISTERS = {
    "eax": "rax", "ebx": "rbx", "ecx": "rcx", "edx": "rdx",
    "esi": "rsi", "edi": "rdi", "ebp": "rbp", "esp": "r12",
}
_ADDRESS_REGISTER = re.compile(r"\b(?:" + "|".join(_GUEST_ADDRESS_REGISTERS) + r")\b")
_HEX_LITERAL = re.compile(r"0x([0-9a-f]+)")
_HIGH_BYTE_REGISTER = re.compile(r"\b(?:ah|bh|ch|dh)\b")


def lower_flat_operands(instruction, *, high_byte_scratch=None, guest_fs=None, stack_adjust=0,
                        identity_ram=None, fold_displacement=False):
    """Return address setup, MASM operands and whether the instruction reads or writes memory.

    Guest FS accesses use the supplied frame operand. A split byte operation
    can supply the name of its comparison temporary. Address setup preserves
    flags and only the emitted operand accesses guest memory.
    """
    operands = instruction.op_str
    args = instruction.operands
    if instruction.mnemonic == "imul" and len(args) == 3 and args[-1].type == X86_OP_IMM:
        # Capstone can display a negative full-width product factor as an
        # unsigned bit pattern. MASM requires the signed immediate spelling.
        sign_bit = 1 << (8 * args[0].size - 1)
        factor = ((args[-1].imm + sign_bit) % (2 * sign_bit)) - sign_bit
        if factor < 0:
            operands = operands.rsplit(",", 1)[0] + f", {factor}"
    if high_byte_scratch is not None:
        operands = _HIGH_BYTE_REGISTER.sub(high_byte_scratch, operands)
    memory = [arg for arg in args if arg.type == X86_OP_MEM]
    setup = None
    accesses_memory = bool(memory and instruction.mnemonic != "lea")
    if memory:
        if len(memory) != 1 or instruction.addr_size != 4:
            raise ValueError(f"unsupported flat memory operand at {instruction.address:#x}")
        if accesses_memory and _HIGH_BYTE_REGISTER.search(operands):
            raise ValueError(f"high-byte register with biased memory at {instruction.address:#x}")
        mem = memory[0].mem
        bracket = re.search(r"\[([^]]+)\]", operands)
        if not bracket:
            raise ValueError(f"missing explicit memory operand at {instruction.address:#x}")
        address = _ADDRESS_REGISTER.sub(
            lambda reg: _GUEST_ADDRESS_REGISTERS[reg[0]], bracket[1])
        post_stack = stack_adjust if mem.base == X86_REG_ESP else 0
        if post_stack:
            address += f" + {post_stack}"
        start = bracket.start()
        if mem.segment:
            if mem.segment != X86_REG_FS or guest_fs is None or not accesses_memory or operands[start-3:start] != "fs:":
                raise ValueError(f"unsupported segment operand at {instruction.address:#x}")
            start -= 3
            if mem.base and mem.index:
                setup = (f"lea r10d,[{address}]\n mov r13d,DWORD PTR {guest_fs}"
                         "\n lea r10d,[r10+r13]")
            else:
                setup = f"mov r10d,DWORD PTR {guest_fs}"
                if mem.base or mem.index:
                    setup += f"\n lea r10d,[r10+{address}]"
                elif mem.disp:
                    signed = ((mem.disp + 0x80000000) & 0xffffffff) - 0x80000000
                    setup += f"\n lea r10d,[r10{'+' if signed > 0 else '-'}0x{abs(signed):x}]"
            lowered_address = "r15+r10"
        elif not accesses_memory:
            lowered_address = address
        elif (identity_ram and instruction.mnemonic != "fld" and not mem.base and not mem.index
              and memory[0].size and identity_ram[0] <= mem.disp
              and mem.disp + memory[0].size <= identity_ram[1]):
            # ML64 treats a bare numeric FLD operand as an immediate.
            lowered_address = address
        elif (fold_displacement and identity_ram and mem.base and not mem.index and not post_stack
              and memory[0].size and mem.disp
              and -identity_ram[0] <= mem.disp <= identity_ram[0] - memory[0].size):
            # The Win64 RAM layout mirrors its low prefix above 4 GiB and
            # guards its unmapped high end below zero. A single guest
            # register with a small displacement can use one host operand.
            lowered_address = "r15 + " + address
        elif mem.index or (mem.base and (mem.disp or post_stack)):
            # XBOX_PTR_AT wraps the effective address before adding the bias.
            setup = f"lea r10d,[{address}]"
            lowered_address = "r15+r10"
        elif not mem.base and not 0 <= mem.disp <= 0x7fffffff:
            # An x64 disp32 is signed. Use a zero-extending write for MMIO
            # and other absolute guest addresses in the upper half.
            setup = f"mov r10d,0x{mem.disp & 0xffffffff:x}"
            lowered_address = "r15+r10"
        else:
            lowered_address = "r15 + " + address
        operands = operands[:start] + "[" + lowered_address + "]" + operands[bracket.end():]
    if _HIGH_BYTE_REGISTER.search(operands) and re.search(r"\b(?:esp|sp)\b", operands):
        raise ValueError(f"high-byte register with mapped stack register at {instruction.address:#x}")
    operands = re.sub(r"\besp\b", "r12d", operands)
    operands = re.sub(r"\bsp\b", "r12w", operands)
    convert_hex = lambda m: "0" + m[1] + "h"
    if setup is not None:
        setup = _HEX_LITERAL.sub(convert_hex, setup)
    return setup, _HEX_LITERAL.sub(convert_hex, operands), accesses_memory


def generate(image_path, destination, helper=None, *, both_passes=True, crt_continuations=True,
             identity_ram=None):
    """Generate the complete supported grid by default; no game/runtime option."""
    args = SimpleNamespace(output=Path(destination),
                           helper=Path(helper) if helper is not None else source_dir/'sine_body.inc',
                           both_passes=both_passes, crt_continuations=crt_continuations)
    D = args.output
    D.mkdir(parents=True, exist_ok=True)
    X=Path(image_path);image=X.read_bytes();base=struct.unpack_from('<I',image,0x104)[0];count,table=struct.unpack_from('<II',image,0x11c)
    sections=[struct.unpack_from('<5I',image,table-base+i*56)for i in range(count)]
    def read(a,n):
     for _,v,vs,p,rs in sections:
      if v<=a and a+n<=v+rs:return image[p+a-v:p+a-v+n]
     raise ValueError(hex(a))
    cs=capstone.Cs(capstone.CS_ARCH_X86,capstone.CS_MODE_32);cs.detail=True
    begin = 0xf5182 if args.both_passes else 0xf527d
    instructions=list(cs.disasm(read(begin,0xf5416-begin),begin));assert instructions[-1].address==0xf5410
    # The intervening stores leave flags and the comparison operands intact.
    # R13 survives grid_poll and is available in its Windows unwind context.
    # Both exits repeat the original CMP. A fault uses the same saved operands.
    backedges = {
        0xf5402: (0xf52b0, 0xf53fc, "81ffa0000000", "edi,0A0h"),
        0xf5410: (0xf52a1, 0xf5409, "83f93c894c2414", "ecx,03Ch"),
    }
    if args.both_passes:
     backedges.update({
         0xf5265: (0xf51c0, 0xf525c, "81ffa0000000d959f0", "edi,0A0h"),
         0xf5277: (0xf51b0, 0xf5270, "83f83c89442410", "eax,03Ch"),
     })
    poll_targets = tuple(target for target, _, _, _ in backedges.values())
    head='''.code
PUBLIC grid_native_code_begin,grid_native_code_end
grid_native_code_begin LABEL BYTE
EXTERN grid_poll:PROC
EXTERN grid_crt_identity_complete:PROC
; GridFrame offsets: GPR0..36 PC40 error44 poll_context48 FXSAVE64.
; Caller guarantees grid_poll does not touch x87; see ABI.md.
grid_second_pass PROC FRAME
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
 sub rsp,1384
 .allocstack 1384
 .endprolog
 mov r14,rcx
 mov r15,rdx
 mov [r14+56],rsp
 fxsave [rsp+32]
 mov DWORD PTR [r14+44],0
 mov eax,[r14+88]
 mov [rsp+832],eax
 mov eax,[r14+92]
 mov [rsp+836],eax
 ; Private prefix record; original canonical descriptor seeds every reentry.
 mov eax,[r14+72]
 mov [rsp+840],eax
 mov eax,[r14+80]
 mov [rsp+844],eax
 movzx eax,WORD PTR [r14+70]
 mov [rsp+848],eax
 mov DWORD PTR [rsp+852],0
'''
    head += ' mov eax,[r14+40]\n'
    entries = {begin, 0xf527d, *poll_targets}
    if args.crt_continuations:
     entries.update((0xf52f9, 0xf5355))
    for pc in sorted(entries):
     head += f' lea r13,gsp_{pc:X}\n cmp eax,0{pc:X}h\n je selected_entry\n'
    head+=''' mov DWORD PTR [r14+44],4
 jmp restore_host
selected_entry:
 fxrstor [r14+64]
 mov eax,[r14+28]
 push rax
 popfq
 mov eax,[r14]
 mov ecx,[r14+4]
 mov edx,[r14+8]
 mov r12d,[r14+12]
 mov ebx,[r14+16]
 mov esi,[r14+20]
 mov edi,[r14+24]
 mov ebp,[r14+36]
 jmp r13
'''
    lines=[head]
    def emit(s):lines.append(s+'\n')
    def label(pc):
     name=f'gsp_mem_{pc:08X}';emit(f'PUBLIC {name}\n{name} LABEL BYTE')
    for ins in instructions:
     a=ins.address;emit(f'gsp_{a:X}: ; original {ins.bytes.hex()} {ins.mnemonic} {ins.op_str}')
     if a==0xF526B:
      # Only the inner-loop exit needs the last successful F5262 descriptor.
      # Preserve its actual effective address before this instruction borrows R10.
      emit(' mov DWORD PTR [rsp+840],0F5262h\n mov DWORD PTR [rsp+844],r10d\n mov DWORD PTR [rsp+848],0159h')
     if ins.mnemonic=='call':
      assert ins.op_str=='0x23ac50';ret=a+5
      emit(' lea r12d,[r12-4]');label(a)
      emit(f' mov DWORD PTR [r15+r12],0{ret:X}h\n mov r11d,0{ret:X}h')
      if args.crt_continuations:
       # Both the exception frame and the CRT continuation consume only CF.
       emit(' setc r13b')
       # Only ECX is borrowed. JRCXZ, MOV and JMP leave the guest flags intact.
       emit(f'PUBLIC grid_crt_begin_{a:X}\ngrid_crt_begin_{a:X} LABEL BYTE\n call sine_body\nPUBLIC grid_crt_end_{a:X}\ngrid_crt_end_{a:X} LABEL BYTE\n mov DWORD PTR [rsp+840],r8d\n mov DWORD PTR [rsp+844],r12d\n mov DWORD PTR [rsp+848],1FEh\n mov r9d,ecx\n mov ecx,[r14+44]\n jrcxz sine_return_{a:X}\n mov ecx,r9d\n jmp publish\nsine_return_{a:X}:\n mov ecx,r9d')
      else:
       emit(' call sine_body\n pushfq\n pop r11\n cmp DWORD PTR [r14+44],0\n jne sine_failed\n push r11\n popfq')
      continue
     if a in backedges:
      target, compare_pc, compare_code, compare_operands = backedges[a]
      if (ins.mnemonic != "jl" or ins.operands[0].imm != target
          or read(compare_pc, a - compare_pc).hex() != compare_code):
       raise ValueError(f"Street poll comparison changed at {a:#x}")
      normal_flags = f' cmp {compare_operands}'
      emit(f' jge gsp_{a+ins.size:X}\n mov [rsp+544],eax\n mov [rsp+548],ecx\n mov r13d,edx\n mov DWORD PTR [rsp+568],0{target:X}h\n mov rcx,r14\n mov edx,0{target:X}h\n call grid_poll\nPUBLIC gsp_poll_return_{a:X}\ngsp_poll_return_{a:X} LABEL BYTE\n test eax,eax\n jne poll_stop_{target:X}\n mov eax,[rsp+544]\n mov ecx,[rsp+548]\n mov edx,r13d\n{normal_flags}\n jmp gsp_{target:X}')
      continue
     op=ins.op_str
     if ins.mnemonic.startswith('j'):
      emit(f' {ins.mnemonic} gsp_{int(op,16):X}');continue
     # R10 still holds these original operand addresses when the frame records them.
     records_address = a in (0xf51aa, 0xf51d8, 0xf5262, 0xf539e)
     based_memory = any(operand.type == X86_OP_MEM and operand.mem.base for operand in ins.operands)
     wrap_range = identity_ram if based_memory and not records_address else None
     setup,op,accesses_memory=lower_flat_operands(
         ins, identity_ram=wrap_range, fold_displacement=wrap_range is not None)
     if setup:emit(' '+setup)
     if accesses_memory:label(a)
     if ins.mnemonic=='faddp':op='st(1), st(0)'
     emit(' '+ins.mnemonic+' '+op)
     if a in (0xF52B3,0xF52D5):
      emit(f' mov DWORD PTR [rsp+840],0{a:X}h')
     if a==0xF539E:
      emit(' mov DWORD PTR [rsp+844],r10d')
     if a==0xF53C8:
      emit(' mov DWORD PTR [rsp+844],edx')

     if a==0xF51AA:
      # Commit only after the original x87 instruction completed successfully.
      opcode=0x15C
      emit(f' mov DWORD PTR [rsp+840],0{a:X}h\n mov DWORD PTR [rsp+844],r10d\n mov DWORD PTR [rsp+848],0{opcode:X}h')
     if a==0xF51D8:
      emit(' mov DWORD PTR [rsp+852],r10d')

    emit('''gsp_F5416:
 mov DWORD PTR [r14+40],0f5416h
 jmp publish''')
    if not args.crt_continuations:
     emit('''sine_failed:
 push r11
 popfq
 jmp publish''')
    for target, _, _, compare_operands in backedges.values():
     emit(f'''poll_stop_{target:X}:
 mov DWORD PTR [r14+40],0{target:X}h
 mov eax,[rsp+544]
 mov ecx,[rsp+548]
 mov edx,r13d
 cmp {compare_operands}
 jmp publish''')
    emit('''publish:
 mov [r14],eax
 mov [r14+4],ecx
 mov [r14+8],edx
 mov [r14+12],r12d
 mov [r14+16],ebx
 mov [r14+20],esi
 mov [r14+24],edi
 mov [r14+36],ebp
 pushfq
 pop rax
 mov [r14+28],eax
 ; Guest direction stays in Frame.direction; host DF belongs to Win64 ABI.
 ; Save the hardware registers privately. Only the header and x87
 ; slots are outputs of this grid. Guest XMM stays in the entry image.
 fxsave [rsp+864]
 lea rsi,[rsp+864]
 lea rdi,[r14+64]
 mov ecx,20
 cld
 rep movsq
 mov eax,[rsp+832]
 mov [r14+88],eax
 mov eax,[rsp+836]
 mov [r14+92],eax
restore_host:
 mov QWORD PTR [r14+56],0
 fxrstor [rsp+32]
 add rsp,1384
 pop r15
 pop r14
 pop r13
 pop r12
 pop rdi
 pop rsi
 pop rbp
 pop rbx
 ret
grid_second_pass ENDP
''')
    helper = args.helper.read_text()
    emit(helper);emit('grid_native_code_end LABEL BYTE');emit('END')
    output=''.join(lines)
    for pc in ('F52F4','F5350'):
        anchor=f'grid_crt_end_{pc} LABEL BYTE\n'
        # The common return leaves arithmetic flags live. Only a pending
        # CRT identity needs to cross the Windows call boundary.
        cleanup=f''' mov r9,rcx
 mov rcx,[r14+592]
 mov rcx,[rcx]
 jrcxz crt_identity_closed_{pc}
 mov rcx,r9
 pushfq
 pop r9
 mov [rsp+560],r9
 mov [rsp+544],eax
 mov [rsp+548],ecx
 mov [rsp+552],edx
 mov [rsp+568],r8d
 fxsave [rsp+864]
 mov rcx,r14
 call grid_crt_identity_complete
 fxrstor [rsp+864]
 mov eax,[rsp+544]
 mov ecx,[rsp+548]
 mov edx,[rsp+552]
 mov r8d,[rsp+568]
 push QWORD PTR [rsp+560]
 popfq
 jmp crt_identity_ready_{pc}
crt_identity_closed_{pc}:
 mov rcx,r9
crt_identity_ready_{pc}:
'''
        assert output.count(anchor)==1
        output=output.replace(anchor,anchor+cleanup)
    write_if_changed(D / 'second_pass.asm', output)

    return {"image_sha256": hashlib.sha256(image).hexdigest(),
            "asm_sha256": hashlib.sha256((D/'second_pass.asm').read_bytes()).hexdigest(),
            "helper_sha256": hashlib.sha256(args.helper.read_bytes()).hexdigest(),
            "both_passes": both_passes, "crt_continuations": crt_continuations}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--helper', type=Path)
    # Retain the existing generation callers; both are now the complete default.
    parser.add_argument('--both-passes', action='store_true', default=True)
    parser.add_argument('--crt-continuations', action='store_true', default=True)
    args = parser.parse_args()
    generate(args.image, args.destination, args.helper,
             both_passes=args.both_passes, crt_continuations=args.crt_continuations)
