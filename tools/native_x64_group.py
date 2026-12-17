"""Lower a guest execution region to Windows x64.

The caller provides original title function identities and the final generated
C bodies that own the continuation sites. Generated access labels identify the
exact host instruction that can fault. The generated tables and assembly
share their continuation and floating-state identities with the runtime.
"""
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from dataclasses import replace
from functools import partial
from hashlib import sha256
from itertools import accumulate, pairwise
import json
import re

import movie_frame
import sound_lookup
import street_native_c
from struct import iter_unpack, pack, unpack

from capstone.x86_const import X86_OP_IMM, X86_OP_MEM, X86_OP_REG, X86_REG_FS
from common import ROOT, digest, write_if_changed
from model_continuation import native_view
from street_native_asm import _GUEST_ADDRESS_REGISTERS, lower_flat_operands

_GPR_REGISTERS = (("eax", 0), ("ecx", 4), ("edx", 8), ("r12d", 12), ("ebx", 16),
                  ("esi", 20), ("edi", 24))
_X87_MEMORY = frozenset("fadd fcom fcomp fdiv fdivr fiadd fidiv fild fimul fistp fisub fld fmul fst fstp fsub fsubr".split())
_X87_REGISTER = frozenset("""
    f2xm1 fabs fadd faddp fchs fcom fcomp fcompp fcos fdiv fdivp fdivr fdivrp
    fld fld1 fldl2e fldlg2 fldln2 fldpi fldz fmul fmulp fpatan fprem1 fptan frndint fscale fsin fsincos fsqrt fst fstp
    fcomi fcomip fcompi fsub fsubp fsubr fsubrp ftst fucomi fucomip fucompi fxam fxch fyl2x
""".split())
_STACK_FLAGS = {"pushf": (2, "669c"), "pushfd": (4, "9c"), "popf": (2, "669d"), "popfd": (4, "9d")}
_INTEGER = frozenset("""
    adc add and bsf bsr bswap cdq clc cld cli cmc cmp cpuid dec div idiv imul in inc int int3 lea leave mov movsx movzx
    mul neg nop not or out rcl rcr rdtsc rol sahf sar sbb setae setb setbe sete setg setge setl setle
    setne setno setnp setns seto setp sets seta sfence shl shld shr shrd stc std sti sub test wbinvd
    cmpxchg xchg xlatb xor
""".split()) | frozenset(_STACK_FLAGS)
_ATOMIC_COMPARE_EXCHANGE = frozenset(("cmpxchg", "lock cmpxchg"))
_BIT_TEST = frozenset(("bt", "bts", "btr", "btc"))
_CPU_CONTROL_ENCODINGS = {"cli": "fa", "sti": "fb", "wbinvd": "0f09"}
_CPU_CONTROL_CALLS = {
    "cli": "xbox_CpuCli", "sti": "xbox_CpuSti", "release_sti": "xbox_CpuCompleteStiShadow",
    "wbinvd": "xbox_WriteBackInvalidate",
}
_CPU_CONTROL_SOURCE = re.compile(r"\b(" + "|".join(_CPU_CONTROL_CALLS.values()) + r")\(\);")
_REPEAT_STRING = {
    "rep movsb": (1, True), "rep movsw": (2, True), "rep movsd": (4, True),
    "rep stosb": (1, False), "rep stosw": (2, False), "rep stosd": (4, False),
}
_REPEAT_COMPARE = {f"{prefix} {opcode}{suffix}": (width, equal, uses_esi)
                   for prefix, equal in (("repe", True), ("repne", False))
                   for opcode, uses_esi in (("cmps", True), ("scas", False))
                   for suffix, width in (("b", 1), ("w", 2), ("d", 4))}
# The string MOVSD and SSE MOVSD have the same mnemonic.
_SINGLE_STRING_OPCODES = {0xa4: (1, True), 0xa5: (4, True),
                          0xaa: (1, False), 0xab: (4, False)}
# The C lifter treats these memory hints as having no architectural effect.
_PREFETCH_HINTS = frozenset(("prefetchnta", "prefetcht0", "prefetcht1", "prefetcht2"))
_MMX_REGISTERS = frozenset(f"mm{index}" for index in range(8))
_MMX_BINARY = frozenset("""
    packssdw packuswb paddb paddw paddd pand pandn pavgb pcmpeqb pcmpeqw pcmpgtb pcmpgtw pcmpgtd
    pmaddwd pmullw por psubb psubw psubd psubsw punpckhbw punpckhwd punpckhdq punpcklbw punpcklwd punpckldq pxor
""".split())
_MMX_LOW_UNPACK = frozenset(("punpcklbw", "punpcklwd", "punpckldq"))
_MMX_SHIFTS = frozenset("psllw pslld psllq psraw psrad psrlw psrld psrlq".split())
_MMX_OPCODES = _MMX_BINARY | _MMX_SHIFTS | {"movd", "movq", "movntq", "pshufw", "cvtpi2ps", "cvtps2pi"}
_CMOV32 = frozenset("cmova cmovae cmovb cmovbe cmove cmovg cmovge cmovl cmovle cmovne cmovno cmovnp cmovns cmovo cmovp cmovs".split())
_DIRECT = _INTEGER | _CMOV32 | frozenset("""
    addps cvtss2si cvttss2si maxps minps movaps movhlps movhps movlhps movlps movntps movsd movss movups
    mulps shufps sqrtss subps unpckhps unpcklps xorps
""".split()) | frozenset(_REPEAT_STRING) | frozenset(_REPEAT_COMPARE)
_NATIVE_REGISTERS = frozenset("""
    eax ax ah al ebx bx bh bl ecx cx ch cl edx dx dh dl
    esp sp ebp bp esi si edi di
    xmm0 xmm1 xmm2 xmm3 xmm4 xmm5 xmm6 xmm7
""".split())
# Software-owned bytes in the host FXSAVE image hold the deferred x87 source.
_HOST_X87_SOURCE_AT = 464
# Private Windows stack area after the saved host FXSAVE and flags.
_RETRY_ENV_AT = 520
_CONTROL_SCRATCH_AT = _RETRY_ENV_AT + 28
_POSE_STATUS_AT = _CONTROL_SCRATCH_AT + 2
_POSE_HARDWARE_STAGE = 2
_POSE_REUSED_STAGE = 3
_RETRY_PATCH_AT = 552
_RETRY_SCRATCH_AT = 576
_POSE_SLOT_AT = _RETRY_SCRATCH_AT + 4
_POSE_VALID_SLOT = 1 << 63
_HOST_STACK_BYTES = 584
_FAULT_SAVED_FLAGS = 1
_FAULT_DEFERRED_X87 = 2
_FAULT_COMPARE_FLAGS = 4
_FAULT_HOST_SSE = 8
_FAULT_POLL_FLAGS = 16
_FAULT_HARDWARE_POSE = 32
_FAULT_MIX_POLL_STORE = 256
_FAULT_APU_TAIL_FLAGS = 512
_FAULT_RESOURCE_SCAN = 1024
_FAULT_FP_FROM_ADDRESS = 2048
_FAULT_MATRIX_BASES = 4096
_FAULT_MATRIX_RESUME = 8192
_APU_PAIR_WRITES = (0x2A79B6, 0x2A79E4)
_QUEUE_CALLBACK_ENTRY = 0x19874
_QUEUE_CALLBACK_STORE = 0x19878
_APU_PAIR_ENTRY = 0x2A799F
_APU_PAIR_BACKEDGE = 0x2A79F7
_APU_PAIR_BYTES = bytes.fromhex(
    "85c90fb702a3f80282fe8b45fcc705fc0282fe01000000"
    "a3000382fe8b0774050d00004000a3040382fe8b448dd0a3600382fe"
    "8b448ddca3640382fe8b448de8a3680382fec705fc0282fe00000000"
    "0fb646644142423bc872a6")
_APU_LOOP_ENTRY = 0x2A7A4C
_APU_LOOP_COMMIT = 0x2A7A7D
_APU_VOLUME_LOCK = 0x202FC
_APU_VOLUME_PACKET_OFFSETS = {
    _APU_PAIR_WRITES[0]: (0x202F8, _APU_VOLUME_LOCK, 0x20300),
    _APU_PAIR_WRITES[1]: (0x20304, 0x20360, 0x20364, 0x20368, _APU_VOLUME_LOCK),
    _APU_LOOP_COMMIT: (0x202F8, _APU_VOLUME_LOCK, 0x20360, 0x20364, 0x20368, _APU_VOLUME_LOCK),
}
_APU_LOOP_BACKEDGE = 0x2A7A90
# The byte load is the only instruction in either tail that can forward
# the incoming arithmetic flags before CMP replaces all six of them.
_APU_TAIL_FLAGS = {
    _APU_PAIR_WRITES[1]: (0x2A79EE, bytes.fromhex("0fb646644142423bc8")),
    _APU_LOOP_COMMIT: (0x2A7A87, bytes.fromhex("0fb656644041413bc2")),
}
_APU_LOOP_BYTES = bytes.fromhex(
    "0fb7118915f80282fe8b5485d4c705fc0282fe010000008915600382fe"
    "8b5485e08915640382fe8b5485ec8915680382fec705fc0282fe00000000"
    "0fb656644041413bc272ba")
_POLL_FULL_FLAGS_BIT = 63
_MIX_POLL_CMP, _MIX_POLL_STORE = 0x2A6ABE, 0x2A6AC1
_MIX_POLL_BRANCH, _MIX_POLL_TARGET = 0x2A6AC4, 0x2A6A11
_RESOURCE_SCAN_EDGE = (0x2F6E19, 0x2F6E00)
_STRING_SCAN_EDGE = (0x239D13, 0x239D0E)
_WORD_TEST_EDGE = (0x15F8E2, 0x15F8B5)
_TABLE_SCAN_EDGE = (0xE8E71, 0xE8E65)
_SOUND_SCAN_EDGE = (0x1BE216, 0x1BE209)
_SOUND_ARGUMENT_AT = 628  # Alignment space between fp_producer and fp_address
# Verified read-only bodies and the loads that can invalidate an empty APC observation.
_READ_ONLY_SCANS = {
    _SOUND_SCAN_EDGE: (sound_lookup.INSTRUCTIONS[26:-2], (0x1BE210, 0x1BE212)),
    _RESOURCE_SCAN_EDGE: ("8d04498b7485043b3277030372443b74241072134123cb3bcf75e5",
                          (0x2F6E03, 0x2F6E07, 0x2F6E0B, 0x2F6E0E)),
    _STRING_SCAN_EDGE: ("8a104084d275f9", (0x239D0E,)),
    _TABLE_SCAN_EDGE: ("3bca740a83c0508b0883f9ff75f2", (0xE8E6C,)),
}
_GPU_COMPLETION_EDGE = (0x2F6F3B, 0x2F6F33)
_GPU_INLINE_POST_POLL_EDGES = {
    _RESOURCE_SCAN_EDGE, _GPU_COMPLETION_EDGE,
    (0x1857A, 0x18557),
    _STRING_SCAN_EDGE,
    (0x241606, 0x240ADA),
    (0x2F0FD6, 0x2F0F60),
    (0x2FFD4F, 0x2FFD40),
}
_PACK_ARITHMETIC = (" seto al", " lahf")
_UNPACK_ARITHMETIC = (" add al,07Fh", " sahf")
# Operand fields match Smt9NativeRegisters for fault-time reconstruction.
_FP_POLL_DECREMENTS = {
    (0x2F073F, 0x2F06F0): "ecx",
    (0x1B8405, 0x1B83B2): "edx",
}
_POLL_DECREMENTS = {
    **_FP_POLL_DECREMENTS,
    (0x2EAF3E, 0x2EAF38): "edx",
    (0x2F0D3A, 0x2F0D30): "esi",
    (0x2FFD4F, 0x2FFD40): "eax",
}
_POSE_POLL_EDGES = {(0x16975, 0x16920), (0x16AB5, 0x16A60)}
_DIVIDE_POLL_EDGE = (0xE91F7, 0xE91B0)
_DEFERRED_POLL_COMPARES = {
    _DIVIDE_POLL_EDGE: ("bp", "cx"),
    **{edge: ("cx", "si") for edge in sorted(_POSE_POLL_EDGES)},
    _RESOURCE_SCAN_EDGE: ("cx", "di"),
    _GPU_COMPLETION_EDGE: ("ax", "di"),
    (0x2FCBAC, 0x2FCB80): ("dx", 0x10),
    (0x2FCC06, 0x2FCBC0): ("di", 0x41760),
    (0x2FB236, 0x2FB1D0): ("si", 0x30BD20),
}
_FS_BASE_AT = 32
_FEATURES_AT = 52
_FEATURE_FP = 1
_FEATURE_POLL = 2
_FEATURE_FS = 4
_FEATURE_INHERITED_BP = 8
_FEATURE_SEH_RETURN_BP = 16
_FEATURE_DIRECTION = 32
_FEATURE_BP_STATE = 64
_FEATURE_TRACE = 128
_FEATURE_ARCHIVE_SEH_BP = 512
_RAW_CONTROL_AT = 620
_MMX_TAGS_AT = _RAW_CONTROL_AT + 2
_FP_IMAGE_AT = 64
_FP_ENV_AT = 576
_FP_ENTRY_META_AT = 604
# The guest uses XMM0 through XMM7. The unused upper FXSAVE area can
# stage one legacy image without adding storage to every native frame.
_FP_LEGACY_IMAGE_AT = _FP_IMAGE_AT + 288
_RESULT_FP_PRODUCER_AT = 624
_RESULT_FP_ADDRESS_AT = 632
_POLL_WINDOW_AT = 640
_POLL_OBSERVED_AT = 648
_CALL_DEPTH_AT = 656
_CALL_RETURNS_AT = 660
_LOG_BEGIN_AT = 656
_LOG_CURSOR_AT = 664
_LOG_LIMIT_BIAS_AT = 672
_LOG_DIRECTION_AT = 680
_LOG_RECORD_BYTES = 16
_SERVICE_EXIT = 4
_RESIDENT_SERVICE_EXIT = 14
_FEATURE_RESIDENT_FP = 1024
# XMM8 through XMM10 are lowering scratch registers. The upper host registers
# are never used by the guest body.
_HOST_XMM_FIRST = 11
_UI_QUAD_ARGUMENT_TARGETS = frozenset((0x002F03E0, 0x002F00D0))
_DIVIDE_EXIT = 5
_TRACE_EXIT = 6
_X87_EXCEPTION_EXIT = 7
_CRT_JUMP_EXIT = 13
_INDIRECT_TAIL_EXIT = 8
_FRAME_WAIT_EXIT = 9
_GROW_CALL_LOG_EXIT = 10
_GRID_MIDDLE_EXIT = 15
_DIVIDE_OPS = frozenset(("div", "idiv"))
_STACK_BANK_OPS = {"pushal": "60", "popal": "61"}
_STACK_BANK_REGS = ("eax", "ecx", "edx", "ebx", "r12d", "ebp", "esi", "edi")
_TAIL_RETURN = 0x80000000
_FRAME_EBP_SLOT = 6
_FRAME_FROM_GPR = 1
_FRAME_FROM_SEH = 2
_FRAME_PUBLISH_LIVE_SEH = 4
_COUNTER_BRANCHES = frozenset("jcxz jecxz loop loope loopne".split())
_ADJACENT_SEQUENTIAL = (_DIRECT | _X87_MEMORY | _X87_REGISTER | {
    "push", "pop", "wait", "fldcw", "fnstcw", "fnstsw", "fnclex", "fninit", "fnsave", "frstor",
}) - _DIVIDE_OPS - {
    "cld", "cli", "in", "int", "int3", "leave", "out", "std", "sti", "wbinvd",
}
_INLINE_CONTINUATION_SITE = re.compile(
    r"\brecomp_cont_site_inline(?=\(&(?:_cont_frame|_cont_state\.frame), (?:0|0x[0-9A-F]+ULL)\);)"
)
_PUBLISH_SITE = re.compile(r"recomp_cont_site(?:_inline)?\(&(?:_cont_frame|_cont_state\.frame), (0x2([0-9A-F]{8}))ULL\);\s+guest_cpu_yield\(\);")
_FRAME_LOCAL = re.compile(r'\{"([^"]+)", &(\w+), sizeof (\w+)\}')
_LEGACY_INACTIVE_LOCAL = re.compile(r"_cont_(?:target|esp)_([0-9A-F]{8})")
_PFB_WBC_DISPLACEMENT = 0x100410
_USER_DMA_GET_DISPLACEMENT = 0x44
_USER_DMA_PUT_DISPLACEMENT = 0x40
_NV2A_READ = re.compile(r"nv2a_guest_read(8|32)\(")
_NV2A_WRITE = re.compile(r"nv2a_guest_write(8|32)\(([^(),]+), (.+)\);")
_APU_BASE = 0xFE800000
_APU_GPRS = frozenset(("eax", "ebx", "ecx", "edx", "esi", "edi"))
_APU_NUMBER = r"(?:-?\d+|0x[0-9a-fA-F]+u)"
_APU_LOAD = r"(?:ZX16\(MEM16\([^()]+\)\)|MEM32\([^()]+\))"
_APU_ASSIGN = re.compile(rf"(const uint32_t )?(\w+) = ({_APU_LOAD}|\w+);")
_APU_STORE = re.compile(rf"MEM32\(({_APU_NUMBER})\) = ([a-z]{{3}}|[01]);")
_APU_VP_FIFO_FREE = 0x20010
_APU_READ = re.compile(r"(\w+) = \(uint32_t\)apu_read_adapter\(g_apu_state, (0x[0-9a-fA-F]+u), 4\);")
_APU_DECLARE = "extern void apu_write_vp_sequence(void *, const uint32_t (*)[2], unsigned);"
_APU_SEQUENCE = re.compile(r"\{\s*(.*?)\s*const uint32_t writes\[\]\[2\] = \{(.*?)\};"
                           r"\s*apu_write_vp_sequence\(g_apu_state, writes, (\d+)\);\s*\}", re.S)
_APU_PAIR = re.compile(r"\s*\{(0x[0-9a-fA-F]+u), (\w+)\}\s*(,|$)")
_SOURCE_BLOCK = re.compile(r"(?m)^loc_([0-9A-F]{8}): ;$")
_WINDOWS_CACHE = 0x219920
_WINDOWS_CACHE_END = 0x219A25
_WINDOWS_CACHE_MARKER = "/* The PC cache is already a directory; no disk selection or formatting. */"
_WINDOWS_CACHE_REWRITE = (
    (0x21992C, 0x21995A, "c745fc05000000eb25"),
    (0x2199AA, 0x2199BF, "eb13"),
    (0x2199CB, 0x2199F3, "85db0f8831000000eb1e"),
)
_WINDOWS_CACHE_BRANCH = 0x2199CD
_WINDOWS_CACHE_TEST = 0x2199CB
_WINDOWS_CACHE_DEC = 0x2199A6
_FRAME_WAIT_PC = 0x16117F
_FRAME_INTERVAL_PC = 0x1612CF
FRAME_MOTION_ENTRY = 0x1CFFF0
_FRAME_MOTION_SITES = {0x1D00A4: "fadd", 0x1D00BA: "fsub", 0x1D00D0: "fadd", 0x1D00E6: "fsub"}
BATTLE_CAMERA_ENTRY = 0x1B5C6A
_BATTLE_CAMERA_LOADS = {
    0x1B5CE0: (0x31B6E4, 0), 0x1B5CEE: (0x33E2B0, 1),
    0x1B5D7C: (0x33E2AC, 2), 0x1B5D82: (0x346B7C, 3),
}
_BATTLE_CAMERA_DECLARATION = "    extern float smt9_battle_camera_constant(float,unsigned);\n"
MATRIX_REUSE_ENTRY = 0x1B63E6
_MATRIX_REUSE_START = 0x1B6476
_MATRIX_REUSE_END = 0x1B6494
_MATRIX_REUSE_SOURCE = ("    MEM32(esp - 0x14) = 0x001B6494u; /* preserve the original second call return slot */\n"
                        "    goto loc_001B6494; /* reuse the completed original zero matrix */\n")
_MATRIX_REUSE_FIRST = bytes.fromhex("d9ee83ec0cd95c2408d9ee8d44241cd95c2404d9eed91c2450e80cae0600")
_MATRIX_REUSE_SECOND = _MATRIX_REUSE_FIRST[:-4] + bytes.fromhex("eead0600")
# Keep the first comparison and prioritize observed return PCs within each callee.
_FREQUENT_RETURNS = {
    0x239CF5: (0x1A7165, 0x1A71C1),
    0x23D189: (0x23AAC6, 0x23AB57),
    0x220A9D: (0x1830F, 0x18441),
    0x240A74: (0x241520, 0x2415A5),
    0x2A51B2: (0x2A795B, 0x2A7A1C),
    0x2A51E5: (0x2A7A02, 0x2A7A9A),
    0x2F5530: (0x2FB445,),
    0x2FF4C0: (0x2FFA03, 0x2FFC90),
}
# Both authored pose loops perform one compare and reuse it for two more
# reads and pops. This table binds the same lowering to each retail layout.
_POSE_KEYS = {
    0x16900: (
        "8ca5e05db58d7329ec5aa67fdf3569eeebdf18af0157303978d155c4f3129683",
        "d95fe03eb4dacf1f02c901d4f88cd8fb427958544450806c4ae59d64fa0cccaa",
        (0x16911, 0x16913, 0x16915),
        (0x16932, 0x16936, 0x1694C, 0x16950, 0x1695F, 0x16963),
    ),
    0x16A40: (
        "0e1fc15f999edcb578ba9e68653b3b02af953980e9bcaa7fc6bcfbe7c922891c",
        "b6792a17470efbdd4a71000de63e933a36801a6e6c12fb3adba39becde674c83",
        (0x16A50, 0x16A52, 0x16A54),
        (0x16A72, 0x16A76, 0x16A8C, 0x16A90, 0x16A9F, 0x16AA3),
    ),
}
_FRAME_MOTION_SPEED = "MEMF(ebp + -4)"
_FRAME_MOTION_DELTA = "(float)(MEMF(ebp + -4) * (MEMF(0x005571F8u) * 30.0f))"
_STRLEN_ENTRY = 0x238B50
_CONDITION_CODES = "jo jno jb jae je jne jbe ja js jns jp jnp jl jge jle jg".split()
_C_CONDITIONAL = re.compile(r"    if \((.+)\) (.+) /\* (j[a-z]+): ([^\n]+) \*/")


def windows_cache_project_edits(row):
    if row["address"] != _WINDOWS_CACHE:
        return False
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(recipe).hexdigest() == "b1c8b08c6116260855143586e9f887f9203c51faff118dd01ca438e377cf4d92"


def frame_pacing_project_edits(row):
    if row["address"] != _FRAME_WAIT_PC:
        return False
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(recipe).hexdigest() == "46ecb24076b7061f1d700819224ddad4854ae3a92e4ed8df83b3799f96bbc7ce"


def strlen_scan_project_edits(row):
    if row["address"] != _STRLEN_ENTRY:
        return False
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(recipe).hexdigest() == "57b02608e38bb0e571f838ed20a7bb35ac278eba38829bbc29bfbdbaeb72a1a2"


def string_word_windows(instructions):
    """Find the original word read, detector and reload without an interior entry."""
    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    scan = ("8b01", "bafffefe7e", "03d0", "83f0ff", "33c2",
            "83c104", "a900010181", None, "8b41fc")
    copy = ("bafffefe7e", "8b01", "03d0", "83f0ff", "33c2",
            "8b11", "83c104", "a900010181")
    for mode, pattern in (("scan", scan), ("copy", copy)):
        for start in range(len(instructions) - len(pattern) + 1):
            window = instructions[start:start + len(pattern)]
            if any(a.end_address != b.address or b.address in targets for a, b in pairwise(window)):
                continue
            if any(code is not None and ins.bytes_hex != code for code, ins in zip(pattern, window)):
                continue
            if mode == "scan" and (window[-2].mnemonic != "je" or window[-2].jump_target != window[0].address):
                continue
            yield mode, window


def _word_scan_reuses(batch, bodies, rows, scopes, shared):
    reuses = {}
    for function, body in bodies.items():
        if "scanned_word" not in body and "copied_word" not in body:
            continue
        if function == _STRLEN_ENTRY:
            end = batch.func_db[function]["end"]
            raw = batch.translator._read_func_bytes(function, end)
            if (sha256(raw).hexdigest() != "5044fc769fb26ae1772d18e3e1ef5ffc16757c910207278cab8d90af3557a7f0"
                    or "if ((eax & 0x81010100u) == 0) {" not in body):
                raise ValueError("Native string scan reuse changed")
        code = [rows[pc][0] for pc in sorted(scopes[function])]
        found = []
        for mode, window in string_word_windows(code):
            if any(ins.address in shared for ins in window):
                continue
            if mode == "scan":
                load, reuse = window[0], window[-1]
                capture = (f"loc_{load.address:08X}: ;\n"
                           "    uint32_t scanned_word = MEM32(ecx);\n    eax = scanned_word;")
                restore = f"loc_{reuse.address:08X}: ;\n    eax = scanned_word;"
                if body.count("scanned_word") == 3 and capture in body and restore in body:
                    found.append((reuse.address, load.address))
            else:
                load, reuse = window[1], window[5]
                capture = (f"loc_{window[0].address:08X}: ;\n    edx = 0x7EFEFEFF;\n"
                           "    const uint32_t copied_word = MEM32(ecx);\n"
                           "    eax = ~(copied_word ^ (edx + copied_word));\n"
                           "    edx = copied_word;")
                if body.count("copied_word") == 4 and capture in body:
                    found.append((reuse.address, load.address))
        if len(found) != 1:
            raise ValueError(f"Native string read reuse changed at {function:#x}")
        reuses.update(found)
    return reuses


def typed_memory_result(operand, bits, expression, setup=()):
    # Spell the existing C recipe with its exact access width and result.
    return "\n".join((
        "    {",
        f"        volatile uint{bits}_t *const _operand = &{operand};",
        *("        " + line for line in setup),
        f"        const uint{bits}_t _result = {expression};",
        "        *_operand = _result;",
        "        _fa = _result;",
        "    }",
    ))


def frame_increment_windows(instructions):
    """Find a private stack increment followed by a read of the written word."""
    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    for inc, reload in pairwise(instructions):
        if (inc.mnemonic != "inc" or inc.end_address != reload.address or reload.mnemonic != "mov"
                or reload.address in targets or len(inc.operands) != 1 or len(reload.operands) != 2):
            continue
        memory, = inc.operands
        target, source = reload.operands
        if (memory == source and memory.type == "mem" and memory.mem_base == "ebp"
                and memory.mem_size == 4 and not (memory.mem_index or memory.mem_seg)
                and target.type == "reg" and target.reg in ("eax", "ecx", "edx", "ebx", "esi", "edi")):
            yield inc, reload


def _frame_increment_reuses(bodies, rows, scopes, shared, standard_frames, entries):
    from tools.recomp.lifter import Lifter, _fmt_operand_read

    lifter = Lifter()
    lifter.architectural_flags = True
    reuses = {}
    for fn, body in bodies.items():
        if " = _fa;" not in body or "inc result/SF/OF; CF unchanged" not in body:
            continue
        scope = scopes[fn]
        instructions = [rows[pc][0] for pc in sorted(scope)]
        for inc, reload in frame_increment_windows(instructions):
            operand = _fmt_operand_read(inc.operands[0])
            _, _, status, publish = lifter.lift_instruction(inc)
            replacements = (typed_memory_result(operand, 32, "*_operand + 1u"),
                            f"    _fa = {operand} + 1u;\n    {operand} = _fa;")
            forwarded = f"    {reload.operands[0].reg} = _fa;\n"
            prefixes = (f"\nloc_{inc.address:08X}: ;\n{text}\n    {status}\n" for text in replacements)
            if not any(
                found and suffix.removeprefix(f"    {publish}\n").startswith(forwarded)
                for _, found, suffix in (body.partition(prefix) for prefix in prefixes)
            ):
                continue
            if fn not in standard_frames or inc.address in shared or reload.address in entries:
                raise ValueError(f"Native stack increment has an observable interior at {inc.address:#x}")
            reuses[reload.address] = inc.address
    return reuses


def _condition_edits(edits):
    if not edits:
        return ()
    from tools.recomp.lifter import _make_condition

    result = []
    for _, removed, inserted, _, _ in edits:
        before, after = map(_C_CONDITIONAL.fullmatch, (removed, inserted))
        if not before or not after or before[2] != after[2] or before[3] == after[3]:
            return ()
        if any(form[3] not in _CONDITION_CODES or (form[1], form[4]) != _make_condition(form[3], "__eflags", ())
               for form in (before, after)):
            return ()
        result.append((before[2], before[3], after[3]))
    return result


def _condition_replacements(edits, instructions):
    addresses = {ins.address for ins in instructions}
    replacements = {}
    for transfer, before, after in edits:
        def unchanged_edge(ins):
            if ins.jump_target not in addresses or not ins.is_cond_jump or ins.mnemonic != before:
                return False
            target = f"{ins.jump_target:08X}"
            if ins.jump_target > ins.address:
                return transfer == f"goto loc_{target};"
            return transfer == (f"{{ recomp_cont_site(&_cont_frame, 0x2{target}ULL); "
                                f"guest_cpu_yield(); goto loc_{target}; }}")

        found = [ins for ins in instructions if unchanged_edge(ins)]
        if len(found) != 1 or found[0].address in replacements:
            return {}
        ins, = found
        code = _CONDITION_CODES.index(after)
        old = _CONDITION_CODES.index(before)
        raw = bytes.fromhex(ins.bytes_hex)
        if len(raw) == 2 and raw[0] == 0x70 + old:
            encoded = bytes((0x70 + code, raw[1]))
        elif len(raw) == 6 and raw[:2] == bytes((0x0f, 0x80 + old)):
            encoded = bytes((0x0f, 0x80 + code)) + raw[2:]
        else:
            return {}
        replacements[ins.address] = replace(ins, mnemonic=after, bytes_hex=encoded.hex())
    return replacements


def native_condition_project_edits(batch, row):
    edits = _condition_edits(row["edits"])
    return bool(edits and _condition_replacements(edits, _decode_function(batch, row["address"])))


def native_retry_exit_edits(row, instructions):
    """Keep the repair for an exhausted retry list on the original branch."""
    result = {}
    for index, (_, old, new, _, after) in enumerate(row["edits"]):
        if not new.startswith("    /* A retry can exhaust the list while the completion event is pending. */\n"):
            continue
        match = re.fullmatch(
            r"    if \(\(\(g_eflags & 0x40u\) != 0\)\) goto loc_([0-9A-F]{8}); "
            r"/\* je: equal / zero \*/\n", old)
        if not match:
            continue
        target = int(match[1], 16)
        replacement = ("    /* A retry can exhaust the list while the completion event is pending. */\n"
                       f"    if (((g_eflags & 0x40u) != 0) || ecx == eax) goto loc_{target:08X};\n")
        if new != replacement:
            continue
        branches = [ins for prior, ins in pairwise(instructions)
                    if prior.bytes_hex == "85c0" and prior.end_address == ins.address and
                    ins.mnemonic == "je" and ins.jump_target == target and target > ins.end_address and
                    after.startswith(f"\nloc_{ins.end_address:08X}: ;\n")]
        if len(branches) == 1:
            result[index] = branches[0].address
    return result


def native_window_transition_edits(row, instructions):
    if row["address"] != 0x10D6C8 or len(row["edits"]) != 2:
        return ()
    declaration, insertion = row["edits"]
    if (declaration[1] or declaration[2] != "    extern void smt9_prepare_window_transition(uint32_t);\n" or
            not declaration[3].endswith("void sub_0010D6C8(void)\n{\n") or
            insertion[1] or insertion[2] != "    smt9_prepare_window_transition(esi);\n" or
            not insertion[3].endswith("recomp_cont_site(&_cont_frame, 0);\n\nloc_0010D6E9: ;\n")):
        return ()
    copy = {ins.address: ins.bytes_hex for ins in instructions}
    if (copy.get(0x10D6CE) == "8bf1" and copy.get(0x10D6D6) == "8d4634" and
            copy.get(0x10D6E4) == "e817ad1200" and copy.get(0x10D6E9) == "83c40c"):
        return (0, 1)
    return ()


DISC_ANCHOR_ENTRY = 0x368F3
_DISC_ANCHOR_CALL = 0x36950
_DISC_ANCHOR_EDIT = (
    "    /* Keep the authored disc anchors on the stretched backdrop; model scale stays proportional. */\n"
    "    { extern float smt9_disc_anchor_x(float);\n"
    "      MEMF(ecx + 0xB0) = smt9_disc_anchor_x(MEMF(ecx + 0xB0));\n"
    "      MEM32(ebp + -44) = ecx + 0xB0; }\n"
)
_DISC_ANCHOR_ACCESSES = ("native_disc_anchor_read", "native_disc_anchor_write", "native_disc_anchor_local")


def _disc_anchor_copy(instructions):
    return "".join(ins.bytes_hex for ins in instructions if 0x36936 <= ins.address < 0x36955) == (
        "8d34408d34b5402838008975d48db9b0000000a5a550ff7314a5e824f2ffff")


def native_disc_anchor_edits(row, instructions):
    if row["address"] != DISC_ANCHOR_ENTRY or len(row["edits"]) != 1:
        return ()
    _, old, new, before, after = row["edits"][0]
    if (not old and new == _DISC_ANCHOR_EDIT and before.endswith("/* movsd */\n")
            and after.startswith("    g_ebp = ebp; /* frame stays current across calls */\n")
            and _disc_anchor_copy(instructions)):
        return (0,)
    return ()


def _verify_disc_anchor(bodies, decoded, owner, shared):
    body = bodies.get(DISC_ANCHOR_ENTRY, "")
    if "smt9_disc_anchor_x" not in body:
        return False
    if (body.count(_DISC_ANCHOR_EDIT) != 1 or body.count("smt9_disc_anchor_x") != 2
            or not _disc_anchor_copy(decoded[DISC_ANCHOR_ENTRY])
            or owner.get(_DISC_ANCHOR_CALL) != DISC_ANCHOR_ENTRY or _DISC_ANCHOR_CALL in shared):
        raise ValueError("Native disc anchor has a different call boundary")
    return True


def _disc_anchor_lines():
    read, write, local = _DISC_ANCHOR_ACCESSES
    return [
        " lea r13d,[rcx+0B0h]",
        f"PUBLIC {read}", f"{read} LABEL BYTE", " mov r10d,DWORD PTR [r15+r13]",
        " pushfq", " pop r11", " call native_disc_anchor_x", " push r11", " popfq",
        " lea r13d,[rcx+0B0h]",
        f"PUBLIC {write}", f"{write} LABEL BYTE", " mov DWORD PTR [r15+r13],r10d",
        " lea r10d,[rbp-44]",
        f"PUBLIC {local}", f"{local} LABEL BYTE", " mov DWORD PTR [r15+r10],r13d",
    ]


_FONT_CLASS_PUSH = "    PUSH32(esp, 0);"
_FONT_CLASS_PUSH_REPLACEMENT = "    PUSH32(esp, 0xA0);"
_FONT_CLASS_ARGUMENT = "    PUSH32(esp, eax);\n"
_FONT_CLASS_RECEIVER = 0x2ECB40
_FONT_CLASS_PREFIX = re.compile(
    r"\nloc_([0-9A-F]{8}): ;\n    eax = MEM32\((esi|ebx) \+ 0x68\);\n\Z")


def _font_class_edits(edits):
    for index, (_, old, new, before, after) in enumerate(edits):
        tail = "\n" + _FONT_CLASS_ARGUMENT
        if old == _FONT_CLASS_PUSH + tail and new == _FONT_CLASS_PUSH_REPLACEMENT + tail:
            after = tail + after
            old, new = _FONT_CLASS_PUSH, _FONT_CLASS_PUSH_REPLACEMENT
        if old == _FONT_CLASS_PUSH and new == _FONT_CLASS_PUSH_REPLACEMENT:
            match = _FONT_CLASS_PREFIX.search(before)
            if match and after.startswith(tail):
                yield index, int(match[1], 16), match[2], after[len(tail):]


def _font_class_replacements(edits, instructions):
    rows = {ins.address: ins for ins in instructions}
    replacements = {}
    for index, block, register, after in edits:
        load = rows.get(block)
        arg = rows.get(load.end_address) if load else None
        pointer = rows.get(arg.end_address) if arg else None
        call = rows.get(pointer.end_address) if pointer else None
        if (not call or call.call_target != _FONT_CLASS_RECEIVER or load.bytes_hex !=
                ("8b4668" if register == "esi" else "8b4368") or arg.bytes_hex != "6a00" or pointer.bytes_hex != "50"):
            return {}
        # The native emitter uses the decoded immediate but the original
        # guest PC and instruction length for continuation and fault maps.
        resume = f"    PUSH32(esp, 0x{call.end_address:08X}u);\n"
        if not after.startswith(resume):
            return {}
        operand, = arg.operands
        if operand.type != "imm" or operand.imm:
            return {}
        replacements[index] = replace(arg, bytes_hex="68a0000000", op_str="0xa0",
                                      operands=[replace(operand, imm=0xa0)], imm_values=[0xa0])
    return replacements


def native_font_class_edits(batch, row):
    edits = tuple(_font_class_edits(row["edits"]))
    if not edits:
        return {}
    return _font_class_replacements(edits, _decode_function(batch, row["address"]))


_C_STACK_RELOAD = re.compile(r"    (e[a-z]{2}) = MEM32\(ebp \+ -4\);\n")


def native_stack_read_edits(batch, row, instructions=None):
    """Carry an approved first-local reload into the native region."""
    edits = [(index, old, new, before)
             for index, (_, old, new, before, _) in enumerate(row["edits"])
             if _C_STACK_RELOAD.fullmatch(old)]
    if not edits:
        return {}
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    if len(instructions) < 6:
        return {}
    save, frame, push, store, probe, load = instructions[:6]
    if (save.bytes_hex != "55" or frame.bytes_hex not in ("8bec", "89e5")
            or tuple(ins.mnemonic for ins in (push, store, probe, load)) != ("push", "mov", "movzx", "mov")
            or any(a.end_address != b.address for a, b in pairwise(instructions[:6]))
            or any(ins.is_branch and (ins.jump_target is None or save.address < ins.jump_target <= load.address)
                   for ins in instructions)):
        return {}

    from tools.recomp.disasm import Operand
    from tools.recomp.lifter import Lifter

    stack_slot = Operand("mem", mem_base="ebp", mem_disp=-4, mem_size=4)
    irql_byte = Operand("mem", mem_disp=0x24, mem_size=1, mem_seg="fs")
    store_slot, source = store.operands
    probe_dst, probe_src = probe.operands
    destination, load_slot = load.operands
    encodings = ("eax", "ecx", "edx", "ebx", "esp", "ebp", "esi", "edi")
    working = set(encodings) - {"esp", "ebp"}
    if (store_slot != stack_slot or load_slot != stack_slot or push.operands != [source]
            or probe_src != irql_byte or any(op.type != "reg" or op.reg not in working
                                            for op in (source, destination, probe_dst))
            or probe_dst == source or len([ins for ins in instructions
                                           if ins.mnemonic == "mov" and ins.operands == load.operands]) != 1):
        return {}

    lifter = Lifter()
    prior = "".join(f"    {lifter.lift_instruction(ins)[0]}\n" for ins in (store, probe))
    original, = lifter.lift_instruction(load)
    revised = f"{destination.reg} = {source.reg};"
    matches = [index for index, old, new, before in edits
               if old == f"    {original}\n" and new == f"    {revised}\n" and before.endswith(prior)]
    if len(matches) != 1:
        return {}

    # Keep the original PC and length. The earlier stack store and PCR
    # read still use their existing fault and retry labels.
    modrm = 0xC0 | (encodings.index(destination.reg) << 3) | encodings.index(source.reg)
    return {matches[0]: replace(load, bytes_hex=bytes((0x8B, modrm)).hex(),
                                op_str=f"{destination.reg}, {source.reg}",
                                operands=[destination, source], memory_refs=[])}


def native_object_output_edits(batch, row, instructions=None):
    """Retain the validation of the new object fields from the callback's output."""
    if row["address"] != 0x86D7C:
        return {}
    from tools.recomp.disasm import Operand
    from tools.recomp.lifter import Lifter

    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    original = {ins.address: ins for ins in instructions}
    raw = batch.translator._read_func_bytes(0x86E57, 0x86E80)
    if raw != bytes.fromhex("397b34 0f84f6030000 397b38 0f84ed030000 8b842494000000 "
                            "397d14 894334 8b842498000000 894338"):
        return {}
    lifter = Lifter()
    lifter.architectural_flags = True
    result = {}
    comment = "    /* Validate the completed callback output, before assigning the new object. */\n"
    for pc, object_offset, output_offset in ((0x86E57, 0x34, 0x94), (0x86E60, 0x38, 0x98)):
        source = original.get(pc)
        if source is None or source.bytes_hex != f"397b{object_offset:02x}":
            continue
        lines = lifter.lift_instruction(source)
        old = "".join(f"    {line}\n" for line in lines[:2]) + "    _cf = (int)(_fa < _fb);\n"
        new = old.replace(f"MEM32(ebx + 0x{object_offset:X})", f"MEM32(esp + 0x{output_offset:X})", 1)
        if pc == 0x86E57:
            new = comment + new
        matches = [index for index, (_, previous, revised, prefix, suffix) in enumerate(row["edits"])
                   if previous == old and revised == new and prefix.endswith(f"loc_{pc:08X}: ;\n")
                   and suffix and ("    " + lines[2] + "\n").startswith(suffix)]
        if len(matches) == 1:
            result[matches[0]] = replace(source, bytes_hex=f"39bc24{output_offset:02x}000000",
                op_str=f"dword ptr [esp + 0x{output_offset:x}], edi",
                operands=[Operand("mem", mem_base="esp", mem_disp=output_offset, mem_size=4), source.operands[1]])
    return result



_FORWARD_REGS = ("eax", "ecx", "edx", "ebx", "esp", "ebp", "esi", "edi")


def _singly_forwarded_read(window):
    from tools.recomp.disasm import Operand

    alias, compare, capture, branch, adjacent, reuse = window
    if (tuple(ins.mnemonic for ins in window[:3]) != ("mov", "cmp", "mov")
            or branch.mnemonic not in _CONDITION_CODES or branch.jump_target is None
            or branch.jump_target < reuse.end_address
            or tuple(ins.mnemonic for ins in window[-2:]) != ("mov", "mov")):
        return None
    pointer, source = alias.operands
    if (pointer.type != "reg" or source.type != "reg" or pointer == source
            or any(op.reg not in _FORWARD_REGS or op.reg in ("ebp", "esp") for op in (pointer, source))
            or not all(op.type == "reg" for op in compare.operands)
            or capture.operands != [source, Operand("mem", mem_base=source.reg, mem_size=4)]):
        return None
    other, neighbor = adjacent.operands
    destination, wanted = reuse.operands
    if (other.type != "reg" or other in (pointer, source) or other.reg in ("ebp", "esp")
            or neighbor != Operand("mem", mem_base=pointer.reg, mem_disp=4, mem_size=4)
            or destination.type != "reg" or destination.reg not in _FORWARD_REGS
            or destination.reg in ("ebp", "esp")
            or wanted != Operand("mem", mem_base=pointer.reg, mem_size=4)):
        return None
    encoding = 0xc0 | (_FORWARD_REGS.index(destination.reg) << 3) | _FORWARD_REGS.index(source.reg)
    replacement = replace(reuse, bytes_hex=bytes((0x8b, encoding)).hex(), memory_refs=[],
                          op_str=f"{destination.reg}, {source.reg}", operands=[destination, source])
    return (reuse,), f"{destination.reg} = {source.reg};", (replacement,)


def _forwarded_frame_address_pair(window):
    from tools.recomp.disasm import Operand
    from tools.recomp.lifter import Lifter

    first, _, save_first, second, save_second, write, reload_second, reload_first = window
    if tuple(ins.mnemonic for ins in window) != ("lea", "fmul", "mov", "lea", "mov", "fstp", "mov", "mov"):
        return None
    eax, edx = Operand("reg", reg="eax"), Operand("reg", reg="edx")
    first_reg, first_address = first.operands
    second_reg, second_address = second.operands
    stack_mem = lambda op: op == Operand("mem", mem_base="ebp", mem_disp=op.mem_disp, mem_size=4)
    if (first_reg != eax or second_reg != eax or not stack_mem(first_address)
            or not stack_mem(second_address) or not -128 <= first_address.mem_disp <= 127
            or len(write.operands) != 1 or not stack_mem(write.operands[0])):
        return None
    first_slot, first_value = save_first.operands
    second_slot, second_value = save_second.operands
    if (not stack_mem(first_slot) or not stack_mem(second_slot) or first_value != eax or second_value != eax
            or first_slot.mem_disp > -4 or second_slot.mem_disp > -4
            or any(abs(left.mem_disp - right.mem_disp) < 4 for left, right in
                   ((first_slot, second_slot), (first_slot, write.operands[0]), (second_slot, write.operands[0])))
            or reload_second.operands != [eax, second_slot] or reload_first.operands != [edx, first_slot]):
        return None
    no_reload = replace(reload_second, mnemonic="nop", bytes_hex="90", operands=[],
                        op_str="", memory_refs=[], regs_written=[])
    use_address = replace(reload_first, mnemonic="lea", bytes_hex=bytes((0x8d, 0x55, first_address.mem_disp & 0xff)).hex(),
                          op_str=first.op_str.replace("eax,", "edx,", 1), operands=[edx, first_address], memory_refs=[])
    line, = Lifter().lift_instruction(use_address)
    return (reload_second, reload_first), line, (no_reload, use_address)


def native_forwarded_read_edits(batch, row, instructions=None):
    """Match a shortened recipe read to an equivalent register or frame operand."""
    from tools.recomp.lifter import Lifter

    edits = {index: (old.strip(), new.strip(), before, after)
             for index, (_, old, new, before, after) in enumerate(row["edits"])
             if " = MEM32(" in old and re.fullmatch(r"e[a-z]{2} = e[a-z]{2}(?: \+ (?:-?\d+|0x[0-9A-F]+))?;", new.strip())}
    if not edits:
        return {}
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return {}
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    lifter = Lifter()
    candidates = defaultdict(list)
    for size, matcher in ((6, _singly_forwarded_read), (8, _forwarded_frame_address_pair)):
        for start in range(len(instructions) - size + 1):
            window = instructions[start:start + size]
            matched = matcher(window)
            if not matched or any(a.end_address != b.address or b.address in targets for a, b in pairwise(window)):
                continue
            removed, revised, replacements = matched
            original = "\n".join("    " + line for ins in removed for line in lifter.lift_instruction(ins)).strip()
            if size == 6:
                neighbor = window[-2]
                line, = lifter.lift_instruction(neighbor)
                left = f"loc_{neighbor.address:08X}: ;\n    {line}\n"
                right = ""
            else:
                left = ""
                right = f"\n    g_fp_instruction_pointer = 0x{window[-1].end_address:08X}u;"
            for index, (old, new, before, after) in edits.items():
                if (old, new) == (original, revised) and before.endswith(left) and after.startswith(right):
                    candidates[index].append(replacements)
    return {index: group[0] for index, group in candidates.items() if len(group) == 1}

_FONT_UPLOAD_ENTRY = 0x150EB9
_FONT_UPLOAD_CAPTURE = 0x150EC6
_FONT_UPLOAD_PUSH = 0x150ED8
_FONT_UPLOAD_DROP = 0x150EDA
_FONT_UPLOAD_DRAW = 0x150EDD
_FONT_UPLOAD_TARGET = 0x2F00D0
_FONT_UPLOAD_LOCAL = "_font_up_data"


def font_upload_project_edits(row):
    if row["address"] != _FONT_UPLOAD_ENTRY:
        return False
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    return sha256(recipe).hexdigest() == "4bd9c60c04ce1121a3b0c2bea58bfa5d294dc9e2c03b52ad40c8436ce0b94e48"


def _font_upload_replacements(instructions):
    # The captured data survives the state-setting call. The approved draw
    # target consumes four words and returns to the same original guest PC.
    original = "".join(ins.bytes_hex for ins in instructions)
    if original != ("8b4424045633f639748128742bc1e0048b4408080344240c5056e868d51900"
                    "6a04566a06e8fef419005656e857d51900566a01e84fd519005ec20800"):
        raise ValueError("Native font upload instructions changed")
    rows = {ins.address: ins for ins in instructions}
    drop, draw = rows[_FONT_UPLOAD_DROP], rows[_FONT_UPLOAD_DRAW]
    relative = (_FONT_UPLOAD_TARGET - draw.end_address).to_bytes(4, "little", signed=True)
    operand, = draw.operands
    return {
        drop.address: replace(drop, mnemonic="nop", bytes_hex="90", op_str="", operands=[], regs_written=[]),
        draw.address: replace(draw, bytes_hex="e8" + relative.hex(), op_str=hex(_FONT_UPLOAD_TARGET),
                              call_target=_FONT_UPLOAD_TARGET,
                              operands=[replace(operand, imm=_FONT_UPLOAD_TARGET)], imm_values=[_FONT_UPLOAD_TARGET]),
    }


def _verify_font_upload(bodies, rows, owner, shared):
    if _FONT_UPLOAD_ENTRY not in bodies:
        return False
    body = bodies[_FONT_UPLOAD_ENTRY]
    expected = (
        'uint32_t _font_up_data = 0;',
        '{"_font_up_data", &_font_up_data, sizeof _font_up_data},',
        "loc_00150EC6: ;\n    _font_up_data = MEM32(ecx + 0x6C);",
        "loc_00150ED8: ;\n    PUSH32(esp, 0x1C);\n    PUSH32(esp, _font_up_data);\n"
        "    PUSH32(esp, 4);\n    PUSH32(esp, 6);\n    PUSH32(esp, 0x00150EE2u);",
        "cont_call_00150EDD: ;\n    RECOMP_ABI_CALL(0x002F00D0u, sub_002F00D0);",
    )
    sites = (_FONT_UPLOAD_CAPTURE, _FONT_UPLOAD_PUSH, _FONT_UPLOAD_DROP, _FONT_UPLOAD_DRAW)
    if (not all(text in body for text in expected)
            or any(owner.get(site) != _FONT_UPLOAD_ENTRY or site in shared for site in sites)
            or rows[_FONT_UPLOAD_DRAW][0].call_target != _FONT_UPLOAD_TARGET
            or rows[_FONT_UPLOAD_DROP][0].mnemonic != "nop"):
        raise ValueError("Native font upload capture or continuation changed")
    return True


def _verify_frame_pacing(batch, bodies, rows):
    body = bodies.get(_FRAME_WAIT_PC, "")
    if not re.search(r"\bsmt9_game_frame_(?:begin|interval)\b", body):
        return False
    end = batch.func_db[_FRAME_WAIT_PC]["end"]
    original = batch.translator._read_func_bytes(_FRAME_WAIT_PC, end)
    if sha256(original).hexdigest() != "e67175c599c394c7ec623e45e2e9914d05db5b9c83751bc9f8cdf4673a3868b8":
        raise ValueError("Native frame pacing instructions changed")
    anchor = f"{_FRAME_WAIT_PC:08X}"
    expected = (
        f"    case 0x2{anchor}ULL: goto cont_frame_wait_{anchor};",
        f"    recomp_cont_site(&_cont_frame,0x2{anchor}ULL);\n"
        f"cont_frame_wait_{anchor}: ;\n"
        "    smt9_game_frame_begin();\n"
        f"    recomp_cont_site(&_cont_frame,0);\nloc_{anchor}: ;",
        f"loc_{_FRAME_INTERVAL_PC:08X}: ;\n"
        f"    g_fp_instruction_pointer = 0x{_FRAME_INTERVAL_PC:08X}u; g_fp_opcode = 0x105u;"
        " g_fp_code_selector = 8; g_fp_data_pointer = 0x31A75C; g_fp_data_selector = 0x10;\n"
        "    fp_push(smt9_game_frame_interval());",
    )
    if (any(body.count(fragment) != 1 for fragment in expected)
            or body.count("smt9_game_frame_begin();") != 1
            or body.count("smt9_game_frame_interval()") != 1
            or bytes(rows[_FRAME_WAIT_PC][1].bytes) != b"\x55"
            or bytes(rows[_FRAME_INTERVAL_PC][1].bytes) != bytes.fromhex("d9055ca73100")):
        raise ValueError("Native frame pacing boundary changed")
    return True


def frame_motion_source(body, instructions):
    """Match the authored frame interval correction to the four x87 operands."""
    by_pc = {ins.address: ins for ins in instructions if ins.address in _FRAME_MOTION_SITES}
    if by_pc.keys() != _FRAME_MOTION_SITES.keys():
        return None
    for pc, mnemonic in _FRAME_MOTION_SITES.items():
        encoding, operator, opcode = ("d845fc", "+", "45") if mnemonic == "fadd" else ("d865fc", "-", "65")
        if by_pc[pc].bytes_hex != encoding:
            return None
        original = (f"    g_fp_instruction_pointer = 0x{pc:08X}u; g_fp_opcode = 0x{opcode}u; "
                    "g_fp_code_selector = 8; g_fp_data_pointer = ebp + -4; g_fp_data_selector = 0x10;\n"
                    f"    fp_top() = RECOMP_FP_PC(fp_top() {operator} {_FRAME_MOTION_SPEED}); "
                    "recomp_fp_commit((unsigned)(&(fp_top()) - g_fp_stack)); "
                    f"/* {mnemonic} dword ptr [ebp - 4] */\n")
        if body.count(original) != 1:
            return None
        body = body.replace(original, original.replace(_FRAME_MOTION_SPEED, _FRAME_MOTION_DELTA), 1)
    return body


def _verify_frame_motion(bodies, rows):
    body = bodies.get(FRAME_MOTION_ENTRY, "")
    if _FRAME_MOTION_DELTA not in body:
        return {}
    baseline = body.replace(_FRAME_MOTION_DELTA, _FRAME_MOTION_SPEED)
    code = [rows[pc][0] for pc in _FRAME_MOTION_SITES if pc in rows]
    if frame_motion_source(baseline, code) != body:
        raise ValueError("Native movement frame interval operands changed")
    return _FRAME_MOTION_SITES


def _frame_motion_interval_label(pc):
    return f"native_motion_interval_{pc:08X}"


def _frame_motion_fp_label(pc):
    return f"native_motion_fp_{pc:08X}"


def _battle_camera_fp_label(pc):
    return f"native_battle_camera_fp_{pc:08X}"


def _battle_camera_loads(instructions):
    encoded = {ins.address: ins.bytes_hex for ins in instructions}
    if all(encoded.get(pc) == "d905" + pack("<I", address).hex()
           for pc, (address, _) in _BATTLE_CAMERA_LOADS.items()):
        return _BATTLE_CAMERA_LOADS
    return {}


def _original_battle_camera_source(text):
    text = text.replace(_BATTLE_CAMERA_DECLARATION, "")
    for address, role in _BATTLE_CAMERA_LOADS.values():
        operand = f"MEMF(0x{address:X})"
        text = text.replace(f"smt9_battle_camera_constant({operand},{role})", operand)
    return text


def battle_camera_cache_edits(row, instructions):
    if not _battle_camera_loads(instructions):
        return None
    inserted = "".join(edit[2] for edit in row["edits"])
    if (inserted.count(_BATTLE_CAMERA_DECLARATION) != 1
            or inserted.count("smt9_battle_camera_constant(") != 1 + len(_BATTLE_CAMERA_LOADS)
            or "smt9_battle_camera_constant" in _original_battle_camera_source(inserted)):
        return None
    edits = []
    for offset, old, new, before, after in row["edits"]:
        new = _original_battle_camera_source(new)
        if old != new:
            edits.append([offset, old, new, before, after])
    return {**row, "edits": edits}


def _verify_battle_camera(bodies, decoded, shared):
    body = bodies.get(BATTLE_CAMERA_ENTRY, "")
    if "smt9_battle_camera_constant" not in body:
        return {}
    loads = _battle_camera_loads(decoded[BATTLE_CAMERA_ENTRY])
    if (not loads or loads.keys() & shared.keys()
            or body.count(_BATTLE_CAMERA_DECLARATION) != 1
            or body.count("smt9_battle_camera_constant(") != 1 + len(loads)
            or any(body.count(
                f"g_fp_instruction_pointer = 0x{pc:08X}u; g_fp_opcode = 0x105u; g_fp_code_selector = 8;"
                f" g_fp_data_pointer = 0x{address:X}; g_fp_data_selector = 0x10;\n"
                f"    fp_push(smt9_battle_camera_constant(MEMF(0x{address:X}),{role}));"
            ) != 1 for pc, (address, role) in loads.items())):
        raise ValueError("Native battle camera constant operands changed")
    return loads


def _matrix_reuse_instructions(instructions):
    by_pc = {ins.address: ins for ins in instructions}
    start = _MATRIX_REUSE_START - len(_MATRIX_REUSE_FIRST)
    end = _MATRIX_REUSE_END
    span = [ins for pc, ins in sorted(by_pc.items()) if start <= pc < end]
    return (start in by_pc and _MATRIX_REUSE_START in by_pc and end in by_pc
            and span[-1].end_address == end
            and all(left.end_address == right.address for left, right in pairwise(span))
            and b"".join(bytes.fromhex(ins.bytes_hex) for ins in span) == _MATRIX_REUSE_FIRST + _MATRIX_REUSE_SECOND)


def matrix_reuse_edit_indexes(row, instructions):
    if row["address"] != MATRIX_REUSE_ENTRY or not _matrix_reuse_instructions(instructions):
        return set()
    return {i for i, (_, old, new, before, _) in enumerate(row["edits"])
            if new == _MATRIX_REUSE_SOURCE + old
            and old.startswith("    g_fp_instruction_pointer = 0x001B6476u;")
            and before.endswith("\nloc_001B6476: ;\n")}


def _lower_matrix_reuse(batch, bodies, decoded, rows, shared):
    body = bodies.get(MATRIX_REUSE_ENTRY, "")
    if _MATRIX_REUSE_SOURCE not in body:
        return {}
    if (body.count("loc_001B6476: ;\n" + _MATRIX_REUSE_SOURCE) != 1
            or _MATRIX_REUSE_START in shared
            or not _matrix_reuse_instructions(decoded[MATRIX_REUSE_ENTRY])):
        raise ValueError("Native matrix reuse span changed")
    # Leave the historical second call and its return site available to a
    # restored activation. Fresh execution only writes its old return word.
    pc = _MATRIX_REUSE_START
    raw = b"\xc7\x44\x24\xec" + pack("<I", _MATRIX_REUSE_END)
    decoded_store, = batch.translator.disasm._cs.disasm(raw, pc)
    old, _ = rows[pc]
    store = replace(batch.translator.disasm._decode_instruction(decoded_store), size=old.size)
    rows[pc] = store, decoded_store
    return {pc: _MATRIX_REUSE_END}


def _frame_motion_lines(pc, operation, speed):
    interval = _frame_motion_interval_label(pc)
    fp = _frame_motion_fp_label(pc)
    # The C multiplication uses the Windows SSE environment, not the
    # title's MXCSR. Leave it untouched while either guest read can fault.
    return [f"PUBLIC {interval}", f"{interval} LABEL BYTE",
            " movss xmm8,DWORD PTR [r15+05571F8h]",
            *mark(pc), f" movss xmm9,{speed}",
            f" stmxcsr [rsp+{_CONTROL_SCRATCH_AT}]", " ldmxcsr [rsp+24]",
            " mov r13d,041F00000h", " movd xmm10,r13d",
            " mulss xmm8,xmm10", " mulss xmm8,xmm9",
            f" ldmxcsr [rsp+{_CONTROL_SCRATCH_AT}]",
            f" movss DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}],xmm8",
            f"PUBLIC {fp}", f"{fp} LABEL BYTE",
            f" {operation} DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}]"]


_SCALED_STORE_ENTRY = 0x31389
_SCALED_STORE_PC = 0x31425
_SCALED_STORE_METADATA = (
    "    g_fp_instruction_pointer = 0x0003142Bu; g_fp_opcode = 0x105u; g_fp_code_selector = 8;"
    " g_fp_data_pointer = 0x31B588; g_fp_data_selector = 0x10;\n"
)
_SCALED_STORE_SOURCE = (
    "    MEMF(0x380390) = (float)fp_top()*0.75f; fp_pop(); /* native independent axes preserve original scalar */\n"
)


def _scaled_store_instruction(instructions):
    return any(ins.address == _SCALED_STORE_PC and ins.bytes_hex == "d91d90033800" for ins in instructions)


def scaled_store_edit_indexes(row, instructions):
    if row["address"] != _SCALED_STORE_ENTRY or not _scaled_store_instruction(instructions):
        return set()
    original = "    MEMF(0x380390) = (float)fp_top(); fp_pop(); /* fstp */\n"
    return {i for i, (_, old, new, _, _) in enumerate(row["edits"])
            if old == original + _SCALED_STORE_METADATA and new == _SCALED_STORE_SOURCE + _SCALED_STORE_METADATA}


def _verify_scaled_store(bodies, decoded, owner, shared):
    body = bodies.get(_SCALED_STORE_ENTRY, "")
    if "native independent axes preserve original scalar" not in body:
        return False
    if (body.count(_SCALED_STORE_SOURCE + _SCALED_STORE_METADATA) != 1
            or not _scaled_store_instruction(decoded[_SCALED_STORE_ENTRY])
            or owner.get(_SCALED_STORE_PC) != _SCALED_STORE_ENTRY or _SCALED_STORE_PC in shared):
        raise ValueError("Native scaled x87 store changed its destination or source expression")
    return True


_ROTATION_MATRIX = 0x2211A0
_ROTATION_INPUT = 0x2211A6
_ROTATION_OUTPUT = 0x2211FF
_ROTATION_CODE = "500318f85f3a13dbe0c4571da1955aab563a7358328d5bb78cc962a8ec7ba1fe"


def _pose_code_digest(instructions):
    return sha256("".join(f"{ins.address:08x}:{ins.bytes_hex};" for ins in instructions).encode()).hexdigest()


def _rotation_matrix_body(decoded, entries, shared, successors):
    # Between the two pointer loads and LEAVE, only x87 operations
    # interleave with the MOVs. EBP and EAX stay in guest address space.
    code = decoded.get(_ROTATION_MATRIX)
    if not code:
        return set()
    if _pose_code_digest(code) != _ROTATION_CODE:
        raise ValueError("Rotation matrix instruction sequence changed")
    body = {row.address for row in code[3:-2]}
    middle = body - {_ROTATION_INPUT}
    if (body & (shared.keys() | entries) or
            any(target in middle for pc, targets in successors.items() if pc not in body
                for target in targets) or
            any(tuple(successors[row.address]) != (row.end_address,) for row in code[3:-2])):
        raise ValueError("Rotation matrix control flow changed")
    return body


def _matrix_operand_history(body, rows, memory):
    # A register-only x87 op changes FIP but carries FDP forward. Keep the
    # initial load, the last address before EAX changes, and the exit store
    # explicit. Between them both guest bases are stable until a fault.
    loads = body & memory
    deferred = {pc for pc in loads if pc != min(loads) and
                rows[pc][0].end_address in body and rows[pc][0].end_address != _ROTATION_OUTPUT}
    operands = {}
    source = None
    for pc in sorted(body):
        if source is not None:
            if pc - source > 255:
                raise ValueError("Rotation matrix operand history exceeds one byte")
            operands[pc] = (pc - source, displacement, use_bp)
        if pc in loads:
            source = None
        if pc in deferred:
            _, row = rows[pc]
            mem, = [arg.mem for arg in row.operands if arg.type == X86_OP_MEM]
            base = row.reg_name(mem.base)
            if (mem.index or mem.segment or base not in ("eax", "ebp") or not -128 <= mem.disp <= 127):
                raise ValueError(f"Rotation matrix operand changed at {pc:#x}")
            source, displacement, use_bp = pc, mem.disp, int(base == "ebp")
    return deferred, operands


def pose_key_project_edits(batch, row, instructions=None):
    spec = _POSE_KEYS.get(row["address"])
    if not spec:
        return False
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    if sha256(recipe).hexdigest() != spec[0]:
        return False
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    return _pose_code_digest(instructions) == spec[1]


def _verify_pose_keys(bodies, decoded, shared):
    fp, integer = {}, {}
    for start, (_, expected, fold, sites) in _POSE_KEYS.items():
        body = bodies.get(start, "")
        if not body:
            continue
        if (_pose_code_digest(decoded[start]) != expected or body.count("g_fp_cmp = ((void)MEMF(") != 2
                or body.count("The preceding TEST left CF clear and the nonzero path left ZF clear.") != 1
                or shared.keys() & {*fold, *sites}):
            raise ValueError(f"Native pose compare contract changed at {start:#x}")
        fp.update(zip(sites, (0, 1, 0, 2, 0, 2)))
        integer.update(zip(fold, (" mov ecx,0", "", "")))
    return fp, integer


def _pose_fp_anchor(pc):
    return f"native_pose_fp_{pc:08X}"


def _pose_materialize_load_tag(pc):
    state = _RETRY_ENV_AT + 4
    return [
        " shr r10d,10", " or r10d,32",
        " btr r13,r10", " inc r10d", " btr r13,r10",
        f" mov QWORD PTR [rsp+{state}],r13",
        f" mov r13,QWORD PTR [rsp+{_RETRY_PATCH_AT}]", " shl r13,1",
        f" jz native_pose_zero_tag_{pc:08X}", " shr r13,53", " cmp r13,07FFh",
        f" jne native_pose_load_done_{pc:08X}",
        f" jmp native_pose_set_tag_{pc:08X}",
        f"native_pose_zero_tag_{pc:08X}:", " dec r10d",
        f"native_pose_set_tag_{pc:08X}:", f" bts QWORD PTR [rsp+{state}],r10",
        f"native_pose_load_done_{pc:08X}:",
    ]


def _pose_load_commit(pc, *, paired=False):
    env = _RETRY_ENV_AT
    state = env + 4
    keep_state = 0xc7ff - 0x10000
    # Status and tag are adjacent dwords in the saved x87 environment.
    load_and_top = [
        " ffree st(7)",
        f" fld QWORD PTR [rsp+{_RETRY_PATCH_AT}]",
        f" mov r13,QWORD PTR [rsp+{state}]", " lea r10d,[r13-0800h]",
        " and r10d,03800h", f" and r13,{keep_state}", " or r13,r10",
    ]
    if paired:
        # A successful pair empties this slot. Fault observers see the live
        # hardware tag, and a failed compare classifies the slot before exit.
        return [*load_and_top, f" mov QWORD PTR [rsp+{state}],r13"]
    return [*load_and_top, *_pose_materialize_load_tag(pc), f" fldenv [rsp+{env}]"]


def _pose_pop_commit(compare, *, preserve_conditions=False):
    env = _RETRY_ENV_AT
    state = env + 4
    compare_bits = f"WORD PTR [rsp+{_RETRY_PATCH_AT}]"
    keep = 0x80ff if compare else 0xc7ff & ~(0 if preserve_conditions else 0x0200)
    keep_state = keep - 0x10000
    return [
        *([f" mov {compare_bits},r10w"] if compare else ()),
        f" mov r13,QWORD PTR [rsp+{state}]", " mov r10d,r13d",
        " shr r10d,10", " and r10d,0Eh", " or r10d,32",
        " bts r13,r10", " inc r10d", " bts r13,r10",
        " lea r10d,[r13+0800h]", " and r10d,03800h",
        f" and r13,{keep_state}",
        " or r13,r10", *([f" or r13w,{compare_bits}"] if compare else ()),
        f" mov QWORD PTR [rsp+{state}],r13", f" fldenv [rsp+{env}]",
    ]


def _pose_sse_sites(pc):
    return (f"native_pose_sse_convert_{pc:08X}", f"native_pose_sse_compare_{pc:08X}",
            f"native_pose_sse_restore_{pc:08X}")


def _pose_classify_f32(exact, special):
    return [" mov r10d,r13d", " and r10d,7FFFFFFFh", f" jz {exact}",
            " sub r10d,00800000h", " cmp r10d,7F000000h", f" jae {special}", f"{exact}:"]


def _pose_fp_lines(pc, operation, operand, shared_environment=False, *, ax_overwritten=False,
                   hardware_pair=False, slot_sources=(), remember_slot=None,
                   reuse_slot=False, status_test=False):
    # The read is at the original instruction. Until it succeeds the
    # complete guest state, including the previous FP address, stays live.
    read = [*mark(pc), f" mov r13d,{operand}", " mov r9d,r10d"]
    if not shared_environment or operation == 0:
        read += [" pushfq", " pop r11"]
    save_env = f" fnstenv [rsp+{_RETRY_ENV_AT}]"
    restore_env = f" fldenv [rsp+{_RETRY_ENV_AT}]"
    # Paired pose execution leaves the host control flags live; guest DF
    # resides in the group frame. Restore only the six guest arithmetic flags.
    if ax_overwritten or status_test:
        restore_flags = _restore_arithmetic_flags("r11w", ax_overwritten=True, overflow_overwritten=status_test)
    else:
        restore_flags = (_restore_arithmetic_flags("r11d", "r10") if shared_environment
                         else [" push r11", " popfq"])
    mode = f"BYTE PTR [rsp+{_CONTROL_SCRATCH_AT}]"
    prior_value = f"DWORD PTR [rsp+{_POSE_SLOT_AT}]"
    slot_ready = ([f" mov r8,{imm(_POSE_VALID_SLOT | remember_slot)}"]
                  if remember_slot is not None else [])
    slot_unavailable = ([f" mov r8d,{imm(remember_slot)}"] if remember_slot is not None else [])
    done = f"native_pose_finished_{pc:08X}"
    staged = f"native_pose_staged_{pc:08X}"
    if operation == 2:
        save = () if shared_environment else (save_env,)
        pop = [*save, *_pose_pop_commit(False)]
        if not reuse_slot:
            return [*read, *pop, *restore_flags]
        # The preceding load found the same value in the empty physical slot.
        # Its comparison would keep the prior result and clear an already-clear C1.
        # Both verified key scans keep the previous FNSTSW result in AX
        # through the tests and the repeated operand reads. An independent
        # entry or fault retry cannot retain the slot-reuse stage.
        status = [" mov r13w,ax"] if ax_overwritten else []
        return [*read, f" cmp {mode},{_POSE_REUSED_STAGE}", f" jne {staged}",
                *status, *slot_ready, f" jmp {done}",
                f"{staged}:", *pop, *slot_unavailable, f"{done}:", *restore_flags]
    ready = f"native_pose_ready_{pc:08X}"
    load = operation == 0
    thunk = "native_guest_pose_load" if load else "native_guest_pose_fp"
    success = "jz" if load else "jns"
    commit = _pose_load_commit(pc, paired=shared_environment) if load else _pose_pop_commit(True)
    call = [save_env, f" call {thunk}"]
    tail = []
    pc_out = f" mov DWORD PTR [r14+40],{imm(pc)}"
    exception_out = " mov DWORD PTR [r14+48],r10d"
    failure = [restore_env, pc_out, exception_out]
    if shared_environment and not load:
        tag_ready = f"native_pose_exception_tag_ready_{pc:08X}"
        failure = [exception_out, f" cmp BYTE PTR [rsp+{_CONTROL_SCRATCH_AT}],0",
                   f" je {tag_ready}", f" mov r13,QWORD PTR [rsp+{_RETRY_ENV_AT + 4}]",
                   " mov r10d,r13d", " and r10d,03800h", *_pose_materialize_load_tag(pc),
                   f"{tag_ready}:", restore_env, pc_out]
        saved = f"native_pose_compare_saved_{pc:08X}"
        result = f"native_pose_compare_result_{pc:08X}"
        convert, compare, restore = _pose_sse_sites(pc)
        # XMM8 and XMM9 are emitter scratch. The group already preserves
        # the Windows image and the guest only owns XMM0 through XMM7.
        # Use the same Windows MXCSR and discard its transient status as
        # the original helper did. Both SSE fault sites share the restore.
        controlled = f"native_pose_compare_controlled_{pc:08X}"
        load_right = [" movd xmm9,r13d"]
        widen_right = " cvtss2sd xmm9,xmm9"
        load_left = f" movsd xmm8,QWORD PTR [rsp+{_RETRY_PATCH_AT}]"
        compare_values = " ucomisd xmm8,xmm9"
        condition = [" mov r13,rax", " lahf", " and eax,4500h", " mov r10d,eax", " mov rax,r13"]
        # A normal binary32 widens exactly. The staged left operand was
        # widened from binary32 too: binary64 cannot be subnormal, and
        # the conversion already handled signaling NaNs. This comparison
        # neither depends on MXCSR nor changes its status bits.
        call = [f" cmp BYTE PTR [rsp+{_CONTROL_SCRATCH_AT}],0", f" je {saved}",
                " lea r10d,[r13-00800000h]", " and r10d,7FFFFFFFh", " cmp r10d,7F000000h",
                f" jae {controlled}",
                *load_right, widen_right, load_left, compare_values, *condition, f" jmp {ready}",
                f"{controlled}:",
                f" stmxcsr [rsp+{_RETRY_SCRATCH_AT}]", " ldmxcsr [rsp+24]",
                *load_right,
                f"PUBLIC {convert}", f"{convert} LABEL BYTE", widen_right, load_left,
                f"PUBLIC {compare}", f"{compare} LABEL BYTE", compare_values, *condition,
                f"PUBLIC {restore}", f"{restore} LABEL BYTE",
                f" ldmxcsr [rsp+{_RETRY_SCRATCH_AT}]", f" jmp {result}",
                f"{saved}:", f" call {thunk}", f"{result}:"]
    if hardware_pair:
        hardware = f"native_pose_hardware_{pc:08X}"
        operand_slot = f"DWORD PTR [rsp+{_RETRY_PATCH_AT}]"
        status = f"WORD PTR [rsp+{_POSE_STATUS_AT}]"
        if load:
            # A normal binary32 or signed zero widens exactly. Keep its
            # bits through the next read so a fault can publish the FLD.
            call = [*_pose_classify_f32(hardware, staged), f" mov {prior_value},r13d",
                    f" mov {mode},{_POSE_HARDWARE_STAGE}", f" jmp {done}",
                    f"{staged}:", save_env, " call native_guest_pose_expand"]
            tail = [f" mov {mode},1"]
        else:
            # Only a special right operand needs the pre-load status.
            push_left = [" ffree st(7)", f" fld {prior_value}"]
            special = f"native_pose_special_operand_{pc:08X}"
            staged_status = f"WORD PTR [rsp+{_RETRY_ENV_AT + 4}]"
            call = [f" cmp {mode},{_POSE_HARDWARE_STAGE}", f" jne {staged}",
                    *_pose_classify_f32(hardware, special), f" mov {operand_slot},r13d",
                    *push_left, f" fcomp {operand_slot}", *slot_ready, *restore_flags, f" jmp {done}",
                    f"{special}:", f" fnstsw {status}", *push_left, save_env,
                    f" mov r10w,{status}", " and r10w,0C7FFh",
                    f" and {staged_status},03800h", f" or {staged_status},r10w",
                    f" mov {mode},0", f" jmp {saved}", f"{staged}:", *call]
            tail = slot_unavailable
        tail.append(f"{done}:")
    elif slot_sources:
        eligible = f"native_pose_prior_slot_{pc:08X}"
        # The high bit is private. The low dword must still identify an actual
        # compare at one of this load's original predecessors.
        source_checks = [line for source in slot_sources[:-1]
                         for line in (f" cmp r8d,{imm(source)}", f" je {eligible}")]
        call = [" test r8,r8", f" jns {staged}", *source_checks,
                f" cmp r8d,{imm(slot_sources[-1])}", f" jne {staged}",
                f"{eligible}:", f" cmp {prior_value},r13d", f" jne {staged}",
                f" mov {mode},{_POSE_REUSED_STAGE}", f" jmp {done}",
                f"{staged}:", f" mov {mode},0", *call]
        tail = [f"{done}:"]
    return [*read, *call,
            " test r10d,r10d", f" {success} {ready}", *failure,
            f" mov DWORD PTR [r14+44],{_X87_EXCEPTION_EXIT}",
            f" jmp native_pose_exception_{pc:08X}", f"{ready}:",
            *commit, *([] if shared_environment and load else restore_flags), *tail]


def _pose_environment_pairs(pose_fp, rows, owner, successors, trace_points):
    right = {pc for pc, operation in pose_fp.items() if operation in (1, 2)}
    if not right:
        return {}
    left = {rows[pc][0].end_address: pc for pc, operation in pose_fp.items() if operation == 0}
    incoming = defaultdict(set)
    for pc, targets in successors.items():
        for target in targets:
            if target in right:
                incoming[target].add(pc)
    _, before_trace, after_trace, _ = trace_points
    for pc in right:
        load = left.get(pc)
        if (load is None or incoming[pc] != {load} or owner[pc] != owner[load] or
                load in after_trace or pc in before_trace or pc in after_trace):
            raise ValueError(f"Native paired pose compare must follow its load at {pc:#x}")
    return {pc: left[pc] for pc in right}


def _windows_cache_code(raw):
    """Decode the accepted Windows directory path before finding callees."""
    if sha256(raw).hexdigest() != "6afaa0879856e08c2aa148ec7c3db0212e626cc7132f0b28fccb687920a36152":
        raise ValueError("Native Windows cache instructions changed")
    result = bytearray(raw)
    for start, stop, prefix in _WINDOWS_CACHE_REWRITE:
        replacement = bytes.fromhex(prefix)
        # No reachable continuation enters an instruction that the PC
        # directory implementation removed.
        result[start - _WINDOWS_CACHE:stop - _WINDOWS_CACHE] = (
            replacement + b"\xcc" * (stop - start - len(replacement)))
    return bytes(result)


def _verify_windows_cache_flow(bodies, rows):
    cache = bodies.get(_WINDOWS_CACHE, "")
    if _WINDOWS_CACHE_MARKER not in cache:
        branch = rows.get(_WINDOWS_CACHE_BRANCH)
        if cache and branch and bytes(branch[1].bytes) == bytes.fromhex("0f8831000000"):
            raise ValueError("Native Windows cache source is missing its directory path")
        return False
    for first, _, replacement in _WINDOWS_CACHE_REWRITE:
        cursor, remaining = first, bytes.fromhex(replacement)
        while remaining:
            entry = rows.get(cursor)
            encoding = bytes(entry[1].bytes) if entry else b""
            if not encoding or not remaining.startswith(encoding):
                raise ValueError(f"Native Windows cache flow changed at {cursor:#x}")
            remaining = remaining[len(encoding):]
            cursor += len(encoding)
    expected = (
        "MEM32(ebp + -4) = 5;", "if ((int32_t)ebx < 0) goto loc_00219A04;",
    )
    source_calls = {int(pc, 16) for pc in re.findall(
        r"(?m)^    case 0x1([0-9A-F]{8})ULL: goto cont_call_\1;$", cache)}
    native_calls = {pc for pc, (ins, _) in rows.items() if _WINDOWS_CACHE <= pc < _WINDOWS_CACHE_END and ins.is_call}
    if any(cache.count(line) != 1 for line in expected) or source_calls != native_calls:
        raise ValueError("Native Windows cache source changed")
    return True


def _nv2a_original(statement):
    """Undo only a direct device accessor in the accepted generated source."""
    if write := _NV2A_WRITE.fullmatch(statement):
        return f"MEM{write[1]}({write[2]}) = {write[3]};"
    if len(_NV2A_READ.findall(statement)) == 1:
        return _NV2A_READ.sub(r"MEM\1(", statement, count=1)
    return None


def nv2a_project_edits(edits):
    return bool(edits) and all(_nv2a_original(new.strip()) == old.strip()
                               for _, old, new, _, _ in edits)


_PACKET_WORD = re.compile(
    r"    MEM32\((e[a-z]{2})\) = \((e[a-z]{2}) << ([0-9]+)\) \| (0x[0-9A-F]+)u;\n")
_INDEX_PACKET_WORD = re.compile(r"    MEM32\(ebx\) = \((e(?:ax|cx)) & 0x1FFC0000u\) \| 0x60000007u;\n")
_INDEX_PACKET_WORD_SOURCES = {0xA4: "ecx", 0x11A: "eax", 0x265: "ecx"}
_INDEX_PACKET_CODE = "78f26414e195b842502a9226c17b42bb757ec88f7612294a894e9577c9244bbf"
_SINGLE_CONSTANT_PACKET_CODE = "ce3ca0dd21424b3097236eea36bdd0ef84ff4cf85c8cc20aa931cbd224938a98"
_SINGLE_CONSTANT_PACKET_WORDS = ((-28, 0x60000003), (-20, 4))
_SINGLE_CONSTANT_PACKET_SOURCE = ("    MEM32(eax + -28) = 0x60000003u; /* native constant range */\n"
                                  "    MEM32(eax + -20) = 4;\n")


def _packet_instruction_digest(start, instructions):
    return sha256(b"".join(pack("<IB", ins.address - start, ins.size) + bytes.fromhex(ins.bytes_hex)
                           for ins in instructions)).hexdigest()


def native_queue_packet_edits(batch, row, instructions=None):
    """Verify the accepted packet recipes against their original active code."""
    edits = row["edits"]
    if not any(_INDEX_PACKET_WORD.fullmatch(new) or new == _SINGLE_CONSTANT_PACKET_SOURCE
               for _, _, new, _, _ in edits):
        return False
    recipe = json.dumps(edits, ensure_ascii=False, separators=(",", ":")).encode()
    signature = {
        "f1e78c3eb7823b1df6dbd3606e113f4256fe1ff569f5da10b598c6977379d969": _INDEX_PACKET_CODE,
        "56a9f2c4c54378ea04d304e6ebd25be0df919af6956ff0bc387ca67a6c732e96": _SINGLE_CONSTANT_PACKET_CODE,
    }.get(sha256(recipe).hexdigest())
    if signature is None:
        return False
    start = row["address"]
    if instructions is None:
        instructions = _decode_function(batch, start)
    return _packet_instruction_digest(start, instructions) == signature


def _packet_word_operands(write, ins):
    from tools.recomp.disasm import Operand

    address, source, shift, mask = write.groups()
    shift, mask = int(shift), int(mask, 16)
    address_operand = Operand("mem", mem_base=address, mem_size=4)
    if (not ins or ins.mnemonic != "mov" or len(ins.operands) != 2
            or address not in _FORWARD_REGS or source not in _FORWARD_REGS
            or address in ("esp", "ebp") or not 0 < shift < 32 or mask > 0xffffffff
            or ins.operands[0] != address_operand or ins.operands[1].type != "imm"
            or bytes.fromhex(ins.bytes_hex)[0] != 0xc7):
        return None
    return address, source, shift, mask


def native_packet_word_edits(batch, row, instructions=None):
    from tools.recomp.lifter import Lifter

    edits = [(index, old, write, re.search(r"(?m)^loc_([0-9A-F]{8}): ;\n\Z", before))
             for index, (_, old, new, before, _) in enumerate(row["edits"])
             if (write := _PACKET_WORD.fullmatch(new))]
    if not edits:
        return {}
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    by_pc = {ins.address: ins for ins in instructions}
    lifter = Lifter()
    result = {}
    for index, old, write, block in edits:
        if not block:
            continue
        pc = int(block[1], 16)
        ins = by_pc.get(pc)
        if _packet_word_operands(write, ins) is not None:
            original, = lifter.lift_instruction(ins)
            if old == f"    {original}\n":
                result[index] = pc
    return result


def _packet_word_sites(bodies, rows, scopes):
    sites = {}
    for function, body in bodies.items():
        index_words = _INDEX_PACKET_WORD.findall(body)
        if index_words:
            instructions = [rows[pc][0] for pc in sorted(scopes[function])]
            if (index_words != list(_INDEX_PACKET_WORD_SOURCES.values())
                    or _packet_instruction_digest(function, instructions) != _INDEX_PACKET_CODE):
                raise ValueError(f"Native index packet changed at {function:#x}")
            sites.update({function + offset: ("ebx", source, None, 0x60000007)
                          for offset, source in _INDEX_PACKET_WORD_SOURCES.items()})
        for write in _PACKET_WORD.finditer(body):
            before = body[:write.start()].splitlines()
            block = _SOURCE_BLOCK.fullmatch(before[-1]) if before else None
            pc = int(block[1], 16) if block else 0
            if pc not in scopes[function] or pc in sites:
                raise ValueError(f"Native packet write lacks a unique original site in {function:#x}")
            spec = _packet_word_operands(write, rows[pc][0])
            if spec is None:
                raise ValueError(f"Native packet word changed its destination at {pc:#x}")
            sites[pc] = spec
    return sites


def _packet_word_lines(pc, spec):
    address, source, shift, mask = spec
    source = "r12d" if source == "esp" else source
    prepare = f" and r13d,{imm(0x1FFC0000)}" if shift is None else f" shl r13d,{shift}"
    # Read the source before LAHF changes AH. Restore the guest flags and
    # the entire address register before the original faultable store.
    return [f" mov r13d,{source}", " mov r10,rax", " lahf", " seto al", prepare,
            f" or r13d,{imm(mask)}", " add al,07fh", " sahf", " mov rax,r10", *mark(pc),
            f" mov DWORD PTR [r15+r{address[1:]}],r13d"]


def _packet_trailer_sites(bodies, rows, scopes, shared):
    sites = set()
    for function, body in bodies.items():
        if not re.search(r"(?m)^    MEM32\(eax \+ -28\) = .* /\* native constant range \*/$", body):
            continue
        pc = function + 0x52
        source = _SINGLE_CONSTANT_PACKET_SOURCE + "    POP32(esp, ebx);"
        instructions = [rows[site][0] for site in sorted(scopes[function])]
        if (body.count(source) != 1 or _packet_instruction_digest(function, instructions)
                != _SINGLE_CONSTANT_PACKET_CODE or pc in shared):
            raise ValueError(f"Native single-row constant trailer changed at {function:#x}")
        sites.add(pc)
    return sites


def _packet_trailer_label(pc, slot):
    return f"native_packet_trailer_{pc:08X}_{slot}"


_CONSTANT_PACKET_WORDS = {
    0x38: ("c740b4a41e0400", "c740b403000060"),
    0x4B: ("c740bc800b4000", "c740bc10000000"),
}


def native_constant_packet_words(batch, row, instructions=None):
    """Bind the reviewed four-row producer to the existing native FIFO packet."""
    edits = row["edits"]
    if not any("/* native constant range */" in new for _, _, new, _, _ in edits):
        return {}
    recipe = json.dumps(edits, ensure_ascii=False, separators=(",", ":")).encode()
    if sha256(recipe).hexdigest() != "ea873aa6b0046e707cd178b5a5bc105faad008984eb8c44a95cc4cd904cf0ab5":
        return {}
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    start = row["address"]
    if (not instructions or instructions[0].address != start
            or any(left.end_address != right.address for left, right in pairwise(instructions))):
        return {}
    raw, words = [], {}
    for ins in instructions:
        change = _CONSTANT_PACKET_WORDS.get(ins.address - start)
        if change:
            before, after = change
            if ins.bytes_hex not in change:
                return {}
            raw.append(before)
            words[ins.address] = after
        else:
            raw.append(ins.bytes_hex)
    if (len(words) != len(_CONSTANT_PACKET_WORDS)
            or sha256(bytes.fromhex("".join(raw))).hexdigest()
            != "00cdb0ccfa1b175a44606f46ddd2463a425337e4312071bb0f1c91410939aed9"):
        return {}
    # MMX loads, payload/shadow stores, EMMS and the refill route stay in
    # their original positions. Only these two existing dwords get new values.
    from tools.recomp.disasm import Disassembler
    decoder = Disassembler()
    return {pc: decoder.disassemble_function(bytes.fromhex(word), pc, pc + len(word) // 2)[0]
            for pc, word in words.items()}


# The verified point helper changes only how the four packed matrix rows
# are read. Keep the original SSE destination, order and store boundaries.
_POINT_ROWS_OPS = tuple((
    "8b450c 8b4d10 f30f1010 0fc6d200 0f5911 f30f104804 0fc6c900 0f594910 "
    "f30f105808 0fc6db00 0f595920 0f585130 8b4508 0f58d1 0f58d3 0f1310 "
    "0fc6d2fe f30f115008 0fc6d2ff f30f1155fc").split())
_POINT_ROWS_LEAF_OPS = tuple((
    "8b442408 8b4c240c f30f1010 0fc6d200 0f5911 f30f104804 0fc6c900 0f594910 "
    "f30f105808 0fc6db00 0f595920 0f585130 8b442404 0f58d1 0f58d3 0f1110 c20c00").split())
POINT_ROWS_LEAF_REPLACEMENT = (
    "    extern uint32_t smt9_point_rows(const void *, const void *, const volatile uint32_t *, RecompXmm *);\n"
    "    RecompXmm _native_rows[3];\n"
    "    eax = smt9_point_rows((const void *)XBOX_PTR(eax),\n"
    "        (const void *)XBOX_PTR(ecx), &MEM32(esp + 4), _native_rows);\n"
    + "".join(f"    xmm{lane + 1} = _native_rows[{lane}];\n" for lane in range(3))
)
MATRIX_TRANSPOSE_REPLACEMENT = (
    "    extern void smt9_matrix_transpose_rows(const void *, RecompXmm *);\n"
    "    RecompXmm _native_rows[6];\n"
    "    smt9_matrix_transpose_rows((const void *)XBOX_PTR(ecx), _native_rows);\n"
    + "".join(f"    xmm{lane} = _native_rows[{lane}];\n" for lane in range(6))
)
_MATRIX_TRANSPOSE_OPS = tuple((
    "0f2801 0f285110 0f285920 0f286930 0f28c8 0f28e3 0f14c2 0f15ca 0f14dd 0f15e5"
).split())
_POINT_ROWS_BODY = re.compile(r"(?ms)^    \{ uint32_t _point_eax, _point_ecx;\n.*?"
                              r"^    xmm1 = _point_xmm1; xmm2 = _point_xmm2; xmm3 = _point_xmm3; \}\n")
_POINT_ROWS_REPLACEMENT = "0c832d069d67257c0eb138fead4a555cfc5ffa67f6bd845d7681640a71c2937b"


def _ordered_sse_load_sites(instructions, opcodes, load_indices):
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    if None in targets:
        return ()
    windows = []
    for i, ins in enumerate(instructions):
        if ins.bytes_hex != opcodes[0]:
            continue
        span = instructions[i:i + len(opcodes)]
        if (tuple(item.bytes_hex for item in span) == opcodes
                and all(left.end_address == right.address and right.address not in targets
                        for left, right in pairwise(span))):
            windows.append(tuple(span[i].address for i in load_indices))
    return windows[0] if len(windows) == 1 else ()


def _point_row_loads(instructions, opcodes=_POINT_ROWS_OPS):
    return _ordered_sse_load_sites(instructions, opcodes, (4, 7, 10, 11))


def native_point_rows_edits(batch, row, instructions=None):
    edits = [i for i, (_, old, new, before, after) in enumerate(row["edits"])
             if _POINT_ROWS_BODY.fullmatch(new) and before.endswith("    PUSH32(esp, ecx);\n")
             and after.startswith("    g_fp_instruction_pointer = ")
             and sha256(new.encode()).hexdigest() == _POINT_ROWS_REPLACEMENT
             and sha256(old.encode()).hexdigest() == "8e8edf1de5404e667735d3c5cc3b9af5bc8b026075b752f9c9c04b24821b0c27"]
    if len(edits) != 1:
        return set()
    if instructions is None:
        instructions = _decode_function(batch, row["address"])
    return set(edits) if _point_row_loads(instructions) else set()


def _point_matrix_loads(bodies, rows, scopes, shared):
    loads = set()
    for function, body in bodies.items():
        if "smt9_point_rows(" not in body:
            continue
        leaf = body.count(POINT_ROWS_LEAF_REPLACEMENT) == 1
        match = _POINT_ROWS_BODY.search(body)
        valid_block = match and sha256(match[0].encode()).hexdigest() == _POINT_ROWS_REPLACEMENT
        instructions = [rows[pc][0] for pc in sorted(scopes[function])]
        sites = _point_row_loads(instructions, _POINT_ROWS_LEAF_OPS if leaf else _POINT_ROWS_OPS)
        if (not (leaf or valid_block) or not sites or any(pc in shared for pc in sites)):
            raise ValueError(f"Native point transform changed at {function:#x}")
        loads.update(sites)
    return loads


def _matrix_transpose_loads(bodies, rows, scopes, shared):
    loads = set()
    for function, body in bodies.items():
        if "smt9_matrix_transpose_rows(" not in body:
            continue
        instructions = [rows[pc][0] for pc in sorted(scopes[function])]
        sites = _ordered_sse_load_sites(instructions, _MATRIX_TRANSPOSE_OPS, (0, 1, 2, 3))
        if body.count(MATRIX_TRANSPOSE_REPLACEMENT) != 1 or not sites or any(pc in shared for pc in sites):
            raise ValueError(f"Native matrix transpose changed at {function:#x}")
        loads.update(sites)
    return loads


def _nv2a_accesses(bodies, rows, scopes):
    from tools.recomp.lifter import Lifter

    accesses = set()
    lifter = Lifter()
    lifter.architectural_flags = True
    for function, body in bodies.items():
        if "nv2a_guest_" not in body:
            continue
        # C blocks retain their original entry addresses through project edits.
        # Repeated source spellings in other blocks cannot select this access.
        blocks = [(label.start(), int(label[1], 16)) for label in _SOURCE_BLOCK.finditer(body)]
        blocks.append((len(body), 1 << 32))
        spellings = defaultdict(set)
        for pc in scopes[function]:
            ins, _ = rows[pc]
            if ins.mnemonic in ("mov", "test"):
                for statement in lifter.lift_instruction(ins):
                    if "MEM32(" in statement or "MEM8(" in statement:
                        spellings[statement].add(pc)
        found = 0
        for (start, first), (end, stop) in pairwise(blocks):
            for line in body[start:end].splitlines():
                if "nv2a_guest_" not in line:
                    continue
                original = _nv2a_original(line.strip())
                matches = {pc for pc in spellings.get(original, ()) if first <= pc < stop}
                if len(matches) != 1 or matches & accesses:
                    raise ValueError(f"Ambiguous native NV2A access in {function:#x} at block {first:#x}")
                accesses.update(matches)
                found += 1
        if found != body.count("nv2a_guest_"):
            raise ValueError(f"Unmapped native NV2A access in {function:#x}")
    return accesses


def _nv2a_lines(row, mark, base, size):
    """Read or write the existing device, with a faultable native RAM access."""
    left, right = row.operands
    store = row.mnemonic == "mov" and left.type == X86_OP_MEM
    memory, other = (left, right) if store or row.mnemonic == "test" else (right, left)
    register = row.reg_name(memory.mem.base) if memory.type == X86_OP_MEM else None
    gpr = {"eax", "ecx", "edx", "ebx", "esp", "ebp", "esi", "edi"}
    width = memory.size * 8
    if (not register or register not in gpr or memory.mem.index or memory.mem.segment or
            width not in (8, 32) or (width == 8 and row.mnemonic != "mov") or
            row.addr_size != 4 or any(row.prefix)):
        raise ValueError(f"Unsupported native NV2A address at {row.address:#x}")
    allowed = {"al", "cl", "dl", "bl"} if width == 8 else gpr
    if other.type == X86_OP_REG and row.reg_name(other.reg) in allowed:
        argument = row.reg_name(other.reg).replace("esp", "r12d")
    elif other.type == X86_OP_IMM and (store or row.mnemonic == "test"):
        argument = imm(other.imm & ((1 << width) - 1))
    else:
        raise ValueError(f"Unsupported native NV2A operand at {row.address:#x}")
    address = "r12" if register == "esp" else "r" + register[1:]
    address = f"{address}{memory.mem.disp:+d}" if memory.mem.disp else address
    chip = f"nv2a_device_{row.address:08X}"
    done = f"nv2a_done_{row.address:08X}"
    operand_size, result = ("BYTE", "r10b") if width == 8 else ("DWORD", "r10d")
    ram = f"{operand_size} PTR [r15+r10]"
    # R13 holds the offset only until the address check or device call.
    # R10 must still carry the RAM address or the device response.
    restore = _restore_arithmetic_flags("r11d", "r13")
    if store:
        ordinary = f" mov {ram},{argument}"
        load_value = "movzx" if width == 8 and other.type == X86_OP_REG else "mov"
        device = [f" {load_value} r13d,{argument}", f" call native_nv2a_write{width}"]
        if width == 32 and memory.mem.disp == _PFB_WBC_DISPLACEMENT:
            wbc = f"nv2a_wbc_{row.address:08X}"
            written = f"nv2a_written_{row.address:08X}"
            device = [" cmp r13d,DWORD PTR [nv2a_pfb_wbc_read]", f" je {wbc}",
                      *device, f" jmp {written}", f"{wbc}:", f" mov r13d,{argument}",
                      " call native_nv2a_pfb_wbc_write", f"{written}:"]
        elif width == 32 and memory.mem.disp == _USER_DMA_PUT_DISPLACEMENT:
            register_write = f"nv2a_register_write_{row.address:08X}"
            written = f"nv2a_written_{row.address:08X}"
            device = [" cmp r13d,DWORD PTR [nv2a_user_dma_put]", f" jne {register_write}",
                      f" mov r13d,{argument}", " call native_nv2a_user_put",
                      " test r10d,r10d", f" jnz {written}", f" lea r10d,[{address}]",
                      f"{register_write}:", *device, f"{written}:"]
        device.extend(restore)
    else:
        device = [f" call native_nv2a_read{width}"]
        if width == 32 and memory.mem.disp == _PFB_WBC_DISPLACEMENT:
            # The title's WBC reads can also address RAM or a different MMIO
            # register. Only use the PFB response for the exact resolved offset.
            wbc = f"nv2a_wbc_{row.address:08X}"
            loaded = f"nv2a_loaded_{row.address:08X}"
            device = [" cmp r13d,DWORD PTR [nv2a_pfb_wbc_read]", f" je {wbc}",
                      *device, f" jmp {loaded}", f"{wbc}:",
                      " mov r10d,DWORD PTR [nv2a_pfb_wbc_read+4]", f"{loaded}:"]
        elif width == 32 and memory.mem.disp == _USER_DMA_GET_DISPLACEMENT:
            # USER GET in channel zero has only the original integer read.
            # All other effective addresses use the general MMIO path.
            user_get = f"nv2a_user_get_{row.address:08X}"
            loaded = f"nv2a_loaded_{row.address:08X}"
            device = [" cmp r13d,DWORD PTR [nv2a_user_dma_get]", f" je {user_get}",
                      *device, f" jmp {loaded}", f"{user_get}:",
                      " call native_nv2a_user_get", f"{loaded}:"]
        if row.mnemonic == "test":
            ordinary = f" test {ram},{argument}"
            device.append(f" test r10d,{argument}")
        else:
            ordinary = f" mov {argument},{ram}"
            device.extend(restore)
            device.append(f" mov {argument},{result}")
    return [
        f" lea r10d,[{address}]", " pushfq", " pop r11",
        f" lea r13d,[r10+{imm(-base & 0xffffffff)}]", f" cmp r13d,{imm(size)}", f" jb {chip}",
        *restore, *mark(row.address), ordinary, f" jmp {done}",
        f"{chip}:", *device, f"{done}:",
    ]


def _device_thunk(name, target, arguments, *, return_register=None, stack_argument_bytes=0,
                  guest_sse_only=False, capture_x87_top=False, fp_optional=False,
                  preserve_x87_env=False, switch_fp=True, deferred_host_fp=False,
                  integer_selector=None, integer_fp_call=False, parked_import=None,
                  keep_parked_sse=False):
    """Call a synchronous Win64 helper without changing live guest CPU state.

    The optional integer selector leaves floating state live. A nonzero value
    is passed to the helper through r10. Zero bypasses the helper.
    """
    save_start = 32 + stack_argument_bytes
    fp_start = save_start + 48
    legacy_env = fp_start + 512
    frame_size = fp_start + (104 if guest_sse_only and not capture_x87_top else 520)
    saved = dict(zip(("rax", "rcx", "rdx", "r8", "r9", "r11"), range(save_start, fp_start, 8)))
    # Shadow space, optional stack arguments, volatile registers, FXSAVE, pad.
    image_args = []
    save_fp = [f" fxsave [rsp+{fp_start}]", " mov rax,[r14+56]"]
    if integer_fp_call:
        # FNSAVE preserves the guest x87 state and initializes an empty
        # Windows stack. The integer call has no incoming SIMD arguments.
        xmm_start = fp_start + 112
        mxcsr = xmm_start + 96
        frame_size = mxcsr + 8
        xmm_slots = tuple((f"xmm{n}", xmm_start + 16 * n) for n in range(6))
        save_fp = [f" fnsave [rsp+{fp_start}]",
                   *(f" movdqa XMMWORD PTR [rsp+{at}],{reg}" for reg, at in xmm_slots),
                   f" stmxcsr DWORD PTR [rsp+{mxcsr}]"]
        save_fp.append(" mov rax,[r14+56]")
        save_fp.extend((" fldcw WORD PTR [rax]", " ldmxcsr DWORD PTR [rax+24]"))
    elif deferred_host_fp and switch_fp and not guest_sse_only:
        ready = f"{name}_host_fp_ready"
        save_fp += [f" mov rdx,[rax+{_HOST_X87_SOURCE_AT}]", " test rdx,rdx", f" jz {ready}",
                    " call native_fill_host_x87", f" mov rcx,[rsp+{saved['rcx']}]",
                    f" mov rdx,[rsp+{saved['rdx']}]", f"{ready}:"]
    if not integer_fp_call:
        save_fp.append(" fxrstor [rax]")
    restore_fp = [f" fxrstor [rsp+{fp_start}]"]
    if integer_fp_call:
        # FRSTOR waits for existing x87 exceptions. Clear the Windows
        # status before restoring the guest, which may itself have a pending exception.
        restore_fp = [f" ldmxcsr DWORD PTR [rsp+{mxcsr}]",
                      *(f" movdqa {reg},XMMWORD PTR [rsp+{at}]" for reg, at in xmm_slots),
                      " fnclex", f" frstor [rsp+{fp_start}]"]
    if preserve_x87_env:
        # FXSAVE's one-bit tags do not preserve every value loaded by FLDENV.
        frame_size += 32
        # As on group entry, keep pending exceptions masked until FLDENV.
        save_fp[1:1] = [f" fnstenv [rsp+{legacy_env}]", f" or WORD PTR [rsp+{fp_start}],3Fh"]
        restore_fp.append(f" fldenv [rsp+{legacy_env}]")
    fp_test = f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}"
    check_fp = not guest_sse_only or fp_optional
    if keep_parked_sse and (not guest_sse_only or capture_x87_top or not switch_fp):
        raise ValueError("Only integer helpers preserving x87 may keep guest SSE parked")
    if guest_sse_only:
        xmm_start = fp_start + (160 if capture_x87_top else 0)
        xmm_slots = tuple((f"xmm{n}", xmm_start + 16 * n) for n in range(6))
        mxcsr = fp_start + (24 if capture_x87_top else 96)
        if capture_x87_top:
            save_fp = [f" fxsave [rsp+{fp_start}]"]
            image_args = [f" lea rcx,[rsp+{fp_start + 32}]"]
        else:
            save_fp = [f" movdqa XMMWORD PTR [rsp+{at}],{reg}" for reg, at in xmm_slots]
            save_mxcsr = f" stmxcsr [rsp+{mxcsr}]"
            if parked_import and keep_parked_sse:
                # Windows MXCSR is already live. Preserve its volatile sticky
                # flags without reading the scratch header or moving guest lanes.
                save_fp[:0] = [save_mxcsr, f" cmp DWORD PTR {parked_import},0", f" jne {name}_call"]
            else:
                save_fp.append(save_mxcsr)
        save_fp += [" mov rax,[r14+56]", " ldmxcsr [rax+24]"]
        restore_fp = [
            f" ldmxcsr [rsp+{mxcsr}]",
            *([f" cmp DWORD PTR {parked_import},0", f" jne {name}_restore"]
              if parked_import and keep_parked_sse else ()),
            *(f" movdqa {reg},XMMWORD PTR [rsp+{at}]" for reg, at in xmm_slots),
        ]
    if not switch_fp:
        frame_size = fp_start + 8
        check_fp = False
        save_fp = restore_fp = []
    selection = []
    if integer_selector:
        selector, selector_arguments = integer_selector
        selection = [*selector_arguments, f" call {selector}", " mov r10,rax",
                     " test r10,r10", f" jz {name}_restore"]
    return [
        f"{name} PROC FRAME", f" sub rsp,{frame_size}", f" .allocstack {frame_size}", " .endprolog",
        *(f" mov [rsp+{at}],{reg}" for reg, at in saved.items()),
        *selection,
        *([fp_test, f" jz {name}_call"] if check_fp else ()),
        # Out-of-line helpers can run before the next guest FP instruction.
        # A Win64 call may have used the host image header as home space.
        # Reload before saving guest lanes or reading the Windows image.
        *([f" cmp DWORD PTR {parked_import},0", f" je {name}_sse_live",
           " call load_import_sse", f" mov rcx,[rsp+{saved['rcx']}]",
           f"{name}_sse_live:"] if parked_import and switch_fp and not keep_parked_sse else ()),
        *save_fp,
        f"{name}_call:", *image_args, *arguments, f" call {target}",
        *({"eax": [" mov r10d,eax"], "rax": [" mov r10,rax"],
           "xmm0": [" movd r10d,xmm0"], None: []}[return_register]),
        *([fp_test, f" jz {name}_restore"] if check_fp else ()),
        *restore_fp,
        f"{name}_restore:",
        *(f" mov {reg},[rsp+{at}]" for reg, at in saved.items()),
        f" add rsp,{frame_size}", " ret", f"{name} ENDP",
    ]


def _pose_load_thunks(device_thunk=_device_thunk):
    # Normal binary32 and signed zero widen exactly in every Windows
    # MXCSR mode. Special encodings use the authored conversion, including
    # its exception and DAZ behavior. R13 contains the input to that call.
    # XMM8 is group scratch, outside the guest's eight XMM registers.
    return [
        "native_guest_pose_load PROC",
        *_pose_classify_f32("pose_load_exact_widen", "native_guest_pose_expand"),
        " movd xmm8,r13d", " cvtss2sd xmm8,xmm8", " mov r10,[r14+56]",
        f" movq QWORD PTR [r10+{_RETRY_PATCH_AT}],xmm8", " xor r10d,r10d", " ret",
        "native_guest_pose_load ENDP",
        *device_thunk("native_guest_pose_expand", "smt9_native_pose_extend",
                       [f" lea rcx,[rax+{_RETRY_PATCH_AT}]", " mov edx,r13d"],
                       return_register="eax", guest_sse_only=True),
    ]


def _waiter_quantum(clock, live):
    return [
        "SMT9_WAITER_CLOCK_POLICY MACRO milliseconds",
        f" smt9_waiter_compare_quantum {clock},r10,r13,milliseconds,{live}",
        "ENDM", " include smt9_waiter_policy.inc", "PURGE SMT9_WAITER_CLOCK_POLICY",
    ]


def _cached_waiter_probe(clock, refresh, live):
    return [f" smt9_waiter_clock_identity {clock},r10,r13d,{refresh}",
            *_waiter_quantum(clock, live)]


def _expand_poll_flags(label):
    # Only complete snapshots and SETO/LAHF pairs reach these boundaries.
    # A complete snapshot already has bit 1 set. Keep R10 and R13 live.
    return [" test r11b,2", f" jnz {label}", " push rax", " mov eax,r11d",
            *_UNPACK_ARITHMETIC, " pop rax", " pushfq", " pop r11", f"{label}:"]


def _waiter_thunk(clock_at, poll_thunk=_device_thunk):
    # R10 and R13 are private to the group. Only the Windows clock and
    # final kernel gate need the full host-call boundary.
    clock = f"r14+{clock_at}"
    # Both slow paths must request full flag restoration on return.
    host_boundary = f" bts r11,{_POLL_FULL_FLAGS_BIT}"
    return [
        "native_scan_expand_flags PROC", *_expand_poll_flags("native_scan_flags_ready"),
        " ret", "native_scan_expand_flags ENDP",
        "native_scan_waiter_eligible PROC",
        f" smt9_waiter_clock_identity {clock},r10,r13d,native_scan_waiter_refresh",
        "native_scan_waiter_check::",
        *_waiter_quantum(clock, "native_scan_waiter_live"),
        " jne native_scan_waiter_live", " xor r10d,r10d", " ret",
        "native_scan_waiter_live::", *_expand_poll_flags("native_scan_waiter_live_ready"),
        host_boundary, " jmp native_scan_waiter_live_gate",
        "native_scan_waiter_eligible ENDP",
        "native_scan_waiter_refresh PROC FRAME", " sub rsp,40", " .allocstack 40", " .endprolog",
        f" mov QWORD PTR [{clock}+WAITER_TICK],r10", f" mov DWORD PTR [{clock}+WAITER_MULTIPLIER],r13d",
        *_expand_poll_flags("native_scan_waiter_refresh_ready"),
        host_boundary, " call native_scan_waiter_read_clock",
        f" mov QWORD PTR [{clock}+WAITER_MILLISECONDS],r10",
        " call native_scan_waiter_check", " add rsp,40", " ret", "native_scan_waiter_refresh ENDP",
        *poll_thunk("native_scan_waiter_read_clock", "GetTickCount64", [],
                       return_register="rax", guest_sse_only=True, fp_optional=True),
        *poll_thunk("native_scan_waiter_live_gate", "smt9_scan_waiter_gate", [],
                       return_register="eax", guest_sse_only=True, fp_optional=True),
    ]


def _cpu_control_sites(lifter, bodies, rows, scopes, shared):
    operations = {pc: ins.mnemonic for pc, (ins, _) in rows.items() if ins.mnemonic in _CPU_CONTROL_ENCODINGS}
    if not operations:
        return operations, frozenset()
    releases = defaultdict(set)
    for function, scope in scopes.items():
        active = scope.intersection(operations)
        if not active:
            continue
        insns = [rows[pc][0] for pc in sorted(scope)]
        shadows = {first.address: following.end_address
                   for first, following in lifter.interrupt_shadow_boundaries(insns)}
        for pc in active:
            op = operations[pc]
            if rows[pc][0].bytes_hex != _CPU_CONTROL_ENCODINGS[op]:
                raise ValueError(f"Unsupported native CPU control encoding at {pc:#x}")
            if op == "sti" and shadows.get(pc) not in scope:
                raise ValueError(f"Native STI needs a following-instruction boundary at {pc:#x}")
        for end in shadows.values():
            releases[end].add(function)
        expected = [(pc, 1, _CPU_CONTROL_CALLS[operations[pc]]) for pc in active]
        expected.extend((pc, 0, _CPU_CONTROL_CALLS["release_sti"]) for pc in shadows.values())
        if _CPU_CONTROL_SOURCE.findall(bodies[function]) != [symbol for _, _, symbol in sorted(expected)]:
            raise ValueError(f"Native CPU control operations changed in {function:#x}")
    if any(pc in shared and functions != shared[pc] for pc, functions in releases.items()):
        raise ValueError("Native STI release needs the same boundary in every shared entry")
    return operations, frozenset(releases)


def _cpu_control_lines(operation):
    return [" pushfq", " pop r11", f" call native_cpu_control_{operation}", " push r11", " popfq"]


def _stack_flags_lines(pc, mnemonic):
    width, _ = _STACK_FLAGS[mnemonic]
    operand, register = ("WORD", "r10w") if width == 2 else ("DWORD", "r10d")
    if mnemonic.startswith("push"):
        return [" pushfq", " pop r11", " call native_read_eflags", " push r11", " popfq",
                f" lea r13d,[r12-{width}]", *mark(pc), f" mov {operand} PTR [r15+r13],{register}",
                " mov r12d,r13d"]
    load = "movzx" if width == 2 else "mov"
    return [*mark(pc), f" {load} r10d,{operand} PTR [r15+r12]", f" lea r12d,[r12+{width}]",
            f" mov r13d,{width * 8}", " call native_write_eflags", " push r10", " popfq"]


def _cpuid_lines():
    # Reuse the temporary x87 environment storage. CPUID has no guest
    # operand access and finishes before another instruction can use it.
    return [" pushfq", " pop r11", f" lea r10,[rsp+{_RETRY_ENV_AT}]", " call native_query_cpuid",
            *(f" mov {reg},DWORD PTR [rsp+{_RETRY_ENV_AT + 4 * word}]"
              for word, reg in enumerate(("eax", "ebx", "ecx", "edx"))),
            " push r11", " popfq"]


_PORT_ACCUMULATORS = {1: ("al", "r10b"), 2: ("ax", "r10w"), 4: ("eax", "r10d")}


def _port_operand(row):
    read = row.mnemonic == "in"
    value, port = row.operands if read else reversed(row.operands)
    if (value.type != X86_OP_REG or value.size not in _PORT_ACCUMULATORS or
            row.reg_name(value.reg) != _PORT_ACCUMULATORS[value.size][0] or
            row.prefix[0] or row.prefix[1] or row.prefix[3]):
        raise ValueError(f"Unsupported native port form at {row.address:#x}")
    if port.type == X86_OP_REG and row.reg_name(port.reg) == "dx":
        register = " movzx r10d,dx"
    elif port.type == X86_OP_IMM and 0 <= port.imm <= 255:
        register = f" mov r10d,{imm(port.imm)}"
    else:
        raise ValueError(f"Unsupported native port operand at {row.address:#x}")
    return value.size, register


def _port_lines(row, width, port):
    accumulator, result = _PORT_ACCUMULATORS[width]
    return [" pushfq", " pop r11", port, f" mov r13d,{imm(row.address)}",
            f" call native_port_{row.mnemonic}{width}", " push r11", " popfq",
            *([f" mov {accumulator},{result}"] if row.mnemonic == "in" else [])]


def _port_thunk(operation, width, device_thunk=_device_thunk):
    name = f"native_port_{operation}{width}"
    if operation == "in":
        return device_thunk(name, "xbox_PortRead",
                             [" mov ecx,r10d", f" mov edx,{width}", " mov r8d,r13d"],
                             return_register="eax")
    # Use the spilled accumulator. Restoring the host FP state can use RAX.
    value = {1: " movzx edx,BYTE PTR [rsp+32]", 2: " movzx edx,WORD PTR [rsp+32]",
             4: " mov edx,DWORD PTR [rsp+32]"}[width]
    return device_thunk(name, "xbox_PortWrite",
                         [" mov ecx,r10d", value, f" mov r8d,{width}", " mov r9d,r13d"])


def _apu_voice_offset(address):
    offset = address - _APU_BASE
    return offset if 0x20000 <= offset < 0x30000 and offset % 4 == 0 else None


def _apu_number(token):
    return int(token.rstrip("u"), 0) & 0xffffffff


def _apu_uses_changed_address(source, registers):
    return any(reg in _APU_GPRS and registers[reg] != reg for reg in re.findall(r"\b\w+\b", source))


def _apu_write_edit(old, new):
    batch = _APU_SEQUENCE.fullmatch(new)
    if not batch:
        return None
    initial = {reg: reg for reg in _APU_GPRS}
    registers = initial.copy()
    operations, reads, writes = [], [], []
    for statement in old.splitlines():
        if load := _APU_ASSIGN.fullmatch(statement.strip()):
            const, reg, source = load.groups()
            if (const or reg not in registers or not re.fullmatch(_APU_LOAD, source)
                    or _apu_uses_changed_address(source, registers)):
                return None
            registers[reg] = len(reads)
            operations.append(("load", (reg, len(reads))))
            reads.append(source)
        elif store := _APU_STORE.fullmatch(statement.strip()):
            method = _apu_voice_offset(_apu_number(store[1]))
            if method is None or (store[2] not in registers and store[2] not in ("0", "1")):
                return None
            item = method, registers.get(store[2], store[2])
            operations.append(("write", item))
            writes.append(item)
        else:
            return None
    values = {**initial, "0": "0", "1": "1"}
    rewritten_reads = []
    assigned = set()
    for statement in batch[1].strip().splitlines():
        if not (load := _APU_ASSIGN.fullmatch(statement.strip())):
            return None
        const, name, source = load.groups()
        if (const and name in values) or (not const and name not in registers):
            return None
        memory = re.fullmatch(_APU_LOAD, source)
        if not const:
            if name in assigned or not memory:
                return None
            assigned.add(name)
        if memory:
            if _apu_uses_changed_address(source, values):
                return None
            values[name] = len(rewritten_reads)
            rewritten_reads.append(source)
        elif source in values:
            values[name] = values[source]
        else:
            return None
    rewritten_writes = []
    pairs = batch[2].strip()
    while pairs:
        if not (pair := _APU_PAIR.match(pairs)) or pair[2] not in values:
            return None
        rewritten_writes.append((_apu_number(pair[1]), values[pair[2]]))
        pairs = pairs[pair.end():].lstrip()
    if (reads != rewritten_reads or writes != rewritten_writes or not writes
            or len(writes) != int(batch[3]) or any(values[reg] != value for reg, value in registers.items())):
        return None
    return operations


def _apu_edit(old, new):
    if read := _APU_READ.fullmatch(new):
        reg, index = read.groups()
        offset = _apu_number(index)
        source = re.fullmatch(rf"{reg} = MEM32\(({_APU_NUMBER})\);", old)
        if reg in _APU_GPRS and source and _apu_voice_offset(_apu_number(source[1])) == offset:
            return "read", (reg, offset)
    if writes := _apu_write_edit(old, new):
        return "sequence", writes
    return None


def apu_project_edits(edits):
    declarations = [old for _, old, new, _, _ in edits if new.strip() == _APU_DECLARE]
    if declarations != [""]:
        return False
    applied = [(old.strip(), new.strip()) for _, old, new, _, _ in edits if new.strip() != _APU_DECLARE]
    return bool(applied) and all(_apu_edit(old, new) for old, new in applied)


def _apu_voice_operations(bodies, rows, scopes, shared, computed, edits):
    from tools.recomp.lifter import Lifter

    detected = {fn for fn, body in bodies.items() if _APU_DECLARE in body}
    if detected != edits.keys():
        raise ValueError("Missing recipe for native APU device operations")
    operations, max_pairs, volume_regions = {}, 0, {}
    if not detected:
        return operations, max_pairs, volume_regions
    lifter = Lifter()
    lifter.architectural_flags = True
    entries = bodies.keys() | shared.keys() | {ins.jump_target for ins, _ in rows.values() if ins.is_branch}
    entries.update(target for targets in computed.values() for target in targets)
    for function, recipe in edits.items():
        scope = scopes[function]
        if (not apu_project_edits(recipe) or scope.intersection(computed)
                or any(_x87_form(rows[pc][1]) or _mmx_form(rows[pc][1]) is not None for pc in scope)):
            raise ValueError(f"Unsupported native APU device scope at {function:#x}")
        statements = defaultdict(set)
        for pc in scope:
            ins, row = rows[pc]
            if row.mnemonic in ("mov", "movzx"):
                emitted = lifter.lift_instruction(ins)
                if len(emitted) == 1:
                    statements[emitted[0].strip()].add(pc)
        body = bodies[function]
        labels = [(match.start(), int(match[1], 16)) for match in _SOURCE_BLOCK.finditer(body)]
        labels.append((len(body), 1 << 32))
        for _, old, new, _, _ in recipe:
            old, new = old.strip(), new.strip()
            if body.count(new) != 1:
                raise ValueError(f"Native APU rewrite changed at {function:#x}")
            if new == _APU_DECLARE:
                continue
            pos = body.index(new)
            containing = [(first, end) for (start, first), (stop, end) in pairwise(labels) if start <= pos < stop]
            if len(containing) != 1:
                raise ValueError(f"Native APU rewrite has no source block at {function:#x}")
            (first, end), = containing
            original = [line.strip() for line in old.splitlines()]
            matches = []
            for pc in statements[original[0]]:
                if not first <= pc < end:
                    continue
                sites, cursor = [], pc
                for statement in original:
                    if cursor not in statements[statement] or cursor >= end:
                        break
                    sites.append(cursor)
                    cursor = rows[cursor][0].end_address
                else:
                    matches.append(sites)
            if (len(matches) != 1 or set(matches[0][1:]) & entries
                    or set(matches[0]) & (operations.keys() | shared.keys())):
                raise ValueError(f"Ambiguous native APU device region at {first:#x}")
            sites, = matches
            kind, operation = _apu_edit(old, new)
            if kind == "read":
                operations[sites[0]] = ("read", operation)
                continue
            if operation[-1][0] != "write":
                raise ValueError(f"Native APU sequence must end at the device write at {sites[-1]:#x}")
            # The accepted batch leaves intermediate register values private
            # until its last load, including on a guest read fault.
            last_load = {data[0]: data[1] for op, data in operation if op == "load"}
            writes = [data for op, data in operation if op == "write"]
            expected = _APU_VOLUME_PACKET_OFFSETS.get(sites[-1])
            if expected is not None:
                if tuple(offset for offset, _ in writes) != expected:
                    raise ValueError(f"Native APU volume packet offsets changed at {sites[-1]:#x}")
                if any(operand != ("1" if index == 1 else "0")
                       for index, (offset, operand) in enumerate(writes) if offset == _APU_VOLUME_LOCK):
                    raise ValueError(f"Native APU volume packet lock value changed at {sites[-1]:#x}")
                volume_regions[sites[-1]] = tuple(sites)
            slots = defaultdict(list)
            for index, (_, operand) in enumerate(writes):
                if isinstance(operand, int):
                    slots[operand].append(index)
            index = 0
            for pc, (op, data) in zip(sites, operation, strict=True):
                if op == "load":
                    reg, ordinal = data
                    address = rows[pc][1].operands[1]
                    if address.type != X86_OP_MEM or not address.mem.base or address.mem.segment:
                        raise ValueError(f"Unsupported native APU argument read at {pc:#x}")
                    destination = reg if last_load[reg] == ordinal else "r13d"
                    operations[pc] = ("load", (destination, slots[ordinal]))
                else:
                    operations[pc] = ("write", (index, *data, len(writes) if pc == sites[-1] else 0))
                    index += 1
            max_pairs = max(max_pairs, len(writes))
    return operations, max_pairs, volume_regions


def _apu_pair_available(rows, operations, entries):
    first, last = _APU_PAIR_WRITES
    if first not in operations:
        return False
    if (operations[first][0] != "write" or operations[first][1][-1] != 3
            or last not in operations or operations[last][0] != "write" or operations[last][1][-1] != 5):
        raise ValueError("The original two-batch APU submission changed")
    region = {pc for pc in rows if _APU_PAIR_ENTRY <= pc <= _APU_PAIR_BACKEDGE}
    inside = region - {_APU_PAIR_ENTRY}
    branch_sources = {pc for pc, (ins, _) in rows.items()
                      if ins.jump_target in inside or ins.call_target in inside}
    image = b"".join(bytes.fromhex(rows[pc][0].bytes_hex) for pc in sorted(region))
    if image != _APU_PAIR_BYTES or inside & entries or branch_sources != {0x2A79BD}:
        raise ValueError("The original two-batch APU loop or its entry points changed")
    return True


def _apu_loop_available(rows, operations, entries):
    if _APU_LOOP_COMMIT not in operations:
        return False
    kind, args = operations[_APU_LOOP_COMMIT]
    inside = {pc for pc in rows if _APU_LOOP_ENTRY < pc <= _APU_LOOP_BACKEDGE}
    image = b"".join(bytes.fromhex(rows[pc][0].bytes_hex)
                     for pc in sorted(inside | {_APU_LOOP_ENTRY}))
    if (kind != "write" or args[-1] != 6 or image != _APU_LOOP_BYTES or inside & entries
            or any(ins.jump_target in inside or ins.call_target in inside for ins, _ in rows.values())):
        raise ValueError("The original six-write APU loop or its entry points changed")
    return True


def _apu_tail_flags(rows, commits, entries, handoffs):
    reads = {}
    incoming = {target for ins, _ in rows.values()
                for target in (ins.jump_target, ins.call_target) if target is not None}
    for commit, (read, body) in _APU_TAIL_FLAGS.items():
        if commit not in commits:
            continue
        end = read + len(body)
        following = {pc for pc in rows if read <= pc < end}
        original = b"".join(bytes.fromhex(rows[pc][0].bytes_hex) for pc in sorted(following))
        if (rows[commit][0].end_address != read or original != body or
                following & (entries | incoming | handoffs)):
            raise ValueError(f"The APU submit tail or its entry points changed at {commit:#x}")
        reads[commit] = read
    return reads


def _apu_volume_thunks(device_thunk, args, loop):
    # These fixed Win64 paths only update integer registers and RAM under
    # the voice mutex. They leave x87 live and never access parked SSE.
    # The general packet dispatcher can run other methods and needs a full save.
    entries = [("record", "routing"), ("reuse", "format")]
    if loop:
        entries.append(("loop", "select"))
    for name, method in entries:
        yield from device_thunk(f"native_apu_{name}_batch", f"apu_write_generated_volume_{method}",
                                args, guest_sse_only=True, fp_optional=True, keep_parked_sse=True)


def _apu_fifo_free_reads(rows):
    """Route absolute dword reads of the voice FIFO to the existing device."""
    reads = {}
    for pc, (instruction, row) in rows.items():
        if instruction.mnemonic != "mov" or len(instruction.operands) != 2:
            continue
        destination, memory = instruction.operands
        if (destination.type == "reg" and destination.reg in _APU_GPRS
                and _absolute_dword_cell(memory) == _APU_BASE + _APU_VP_FIFO_FREE
                and row.addr_size == 4 and not any(row.prefix)):
            reads[pc] = ("read", (destination.reg, _APU_VP_FIFO_FREE))
    return reads


def _apu_volume_argument_slots(commit):
    methods = _APU_VOLUME_PACKET_OFFSETS[commit]
    return {slot: index for index, slot in enumerate(
        slot for slot, method in enumerate(methods) if method != _APU_VOLUME_LOCK
    )}


def _apu_lines(row, mark, operation, pair=False, loop=False, *, packed=None, defer_flags=False):
    kind, data = operation
    if kind == "read":
        register, offset = data
        observed_read = [" pushfq", " pop r11", f" mov r10d,{imm(offset)}",
                         " call native_apu_read", " push r11", " popfq", f" mov {register},r10d"]
        if offset != _APU_VP_FIFO_FREE:
            return observed_read
        trace = f"apu_fifo_read_observed_{row.address:08X}"
        ready = f"apu_fifo_read_ready_{row.address:08X}"
        done = f"apu_fifo_read_done_{row.address:08X}"
        # JRCXZ tests device and trace state without consuming the guest flags.
        return [" mov r11,rcx", " mov rcx,[g_apu_state]", f" jrcxz {trace}",
                " movzx ecx,BYTE PTR [g_dbg]", f" jrcxz {ready}",
                f"{trace}:", " mov rcx,r11", *observed_read, f" jmp {done}",
                f"{ready}:", " mov rcx,r11",
                f" mov {register},DWORD PTR [mcpx_apu_vp_free_bytes]", f"{done}:"]
    slot_stride = 8 if packed is None else 4
    value_offset = 4 if packed is None else 0
    if kind == "load":
        register, slots = data
        setup, operands, _ = _lower_operands(row)
        _, source = operands.split(", ", 1)
        return [*((" " + setup,) if setup else ()), *mark(row.address),
                f" {row.mnemonic} {register}, {source}",
                *(f" mov DWORD PTR [rsp+{_HOST_STACK_BYTES + slot_stride * slot + value_offset}],{register}"
                  for slot in (slots if packed is None else (packed[index] for index in slots)))]
    index, method, operand, count = data
    lines = []
    if packed is None:
        slot = _HOST_STACK_BYTES + slot_stride * index
        lines.append(f" mov DWORD PTR [rsp+{slot}],{imm(method)}")
    elif index in packed:
        slot = _HOST_STACK_BYTES + slot_stride * packed[index]
    else:
        slot = None
    if slot is not None and isinstance(operand, str):
        lines.append(f" mov DWORD PTR [rsp+{slot + value_offset}],{operand}")
    if count:
        entry = "native_apu_write_batch"
        if pair and row.address == _APU_PAIR_WRITES[0]:
            entry = "native_apu_record_batch"
        elif pair and row.address == _APU_PAIR_WRITES[1]:
            entry = "native_apu_reuse_batch"
        elif loop and row.address == _APU_LOOP_COMMIT:
            entry = "native_apu_loop_batch"
        lines.extend((" pushfq", " pop r11", f" lea r10,[rsp+{_HOST_STACK_BYTES}]"))
        if entry == "native_apu_write_batch":
            lines.append(f" mov r13d,{count}")
        lines.append(f" call {entry}")
        if not defer_flags:
            # R10 held the packet address. Preserve EAX even when the next
            # instruction replaces it, since the guest load can fault.
            lines.extend(_restore_arithmetic_flags("r11d", "r10"))
    return lines


def _voice_pack_flag_windows(bodies, rows, scopes, shared, computed):
    """Keep published flags while the pack's arithmetic results stay private."""
    windows = {}
    for function, body in bodies.items():
        if "smt9_voice_pack((uint32_t *)" not in body:
            continue
        block, found, _ = body.partition("voice_pack_call: ;\n")
        entries = re.findall(r"cpu_resume_([0-9A-F]{8}): _pack_entry = (\d+)u; goto voice_pack_call;", block)
        if not found or not entries or [int(index) for _, index in entries] != list(range(len(entries))):
            raise ValueError(f"Native voice pack continuation map changed at {function:#x}")
        sites = [int(pc, 16) for pc, _ in entries]
        scope = scopes[function]
        inside = set(sites)
        targets = {ins.jump_target for ins, _ in rows.values() if ins.is_branch}
        targets.update(target for arms in computed.values() for target in arms)
        if (inside - scope or len(sites) != len(inside) or inside.intersection(shared)
                or inside.intersection(bodies.keys()) or (inside - {sites[0]}).intersection(targets)
                or scope.intersection(computed)
                or any(_x87_form(rows[pc][1]) or _mmx_form(rows[pc][1]) is not None for pc in scope)
                or any(rows[pc][0].end_address != succ for pc, succ in pairwise(sites))
                or any(rows[pc][0].mnemonic not in ("mov", "and", "or", "shl", "shr") for pc in sites)):
            raise ValueError(f"Native voice pack instruction window changed at {function:#x}")
        windows[sites[0]] = tuple(sites)
    return windows


def _native_integer_partial_flags(row, mark):
    """Run the instruction on the host and keep the lifter's undefined bits."""
    setup, operands, memory = _lower_operands(row)
    result = [" " + setup] if setup else []
    result += [" pushfq", " pop r11"]
    if memory:
        result.extend(mark(row.address))
    if row.mnemonic == "mul":
        return result + [f" mul {operands}", " pushfq", " pop r13",
                         " and r13d,0801h", " and r11d,0FFFFF7FEh", " or r11d,r13d",
                         " push r11", " popfq"]
    destination, source = operands.split(", ", 1)
    scratch = "r13w" if row.operands[0].size == 2 else "r13d"
    zero = f"bit_scan_zero_{row.address:08X}"
    done = f"bit_scan_done_{row.address:08X}"
    return result + [
        f" {row.mnemonic} {scratch},{source}", f" jz {zero}",
        f" mov {destination},{scratch}", " and r11d,0FFFFFFBFh", f" jmp {done}",
        f"{zero}:", " or r11d,040h", f"{done}:", " push r11", " popfq",
    ]


def leaf_without_resume(instructions):
    """Recognize straight-line MOV leaves with no suspension or frame write."""
    if not instructions or instructions[-1].bytes_hex != "c3":
        return False
    registers = {"eax", "ebx", "ecx", "edx", "esi", "edi"}
    for ins, following in pairwise(instructions):
        if ins.end_address != following.address or ins.mnemonic != "mov" or len(ins.operands) != 2:
            return False
        target, source = ins.operands
        if target.type != "reg" or target.reg not in registers:
            return False
        if source.type == "mem":
            if source.mem_base or source.mem_index or source.mem_seg or source.mem_size != 4:
                return False
        elif source.type != "imm" and (source.type != "reg" or source.reg not in registers):
            return False
    return True


def leaf_without_poll(instructions):
    """Identify a closed leaf whose only exits are its original returns."""
    entries = {ins.address for ins in instructions}
    for ins in instructions:
        if (ins.is_call or ins.mnemonic in _DIVIDE_OPS or ins.mnemonic in _CPU_CONTROL_ENCODINGS
                or ins.mnemonic in ("int", "int3", "in", "out", "rdtsc")):
            return False
        if ins.is_ret:
            if ins.bytes_hex[:2] not in ("c3", "c2"):
                return False
            continue
        if ins.is_branch:
            if ins.jump_target not in entries or ins.jump_target <= ins.address:
                return False
            if not ins.is_cond_jump:
                continue
        if ins.end_address not in entries:
            return False
    return bool(entries)


def fp_leaf_without_poll(instructions):
    return (any(ins.mnemonic in _X87_MEMORY or ins.mnemonic in _X87_REGISTER for ins in instructions)
            and leaf_without_poll(instructions))


_RECORD_SHORTCUT_ENTRY = 0xED950
_RECORD_SHORTCUT_SCAN = 0xED967
_RECORD_SHORTCUT_MATCH = 0xED984
_RECORD_SHORTCUT_ACCESSES = ("return", "caller", "saved_edi", "record")
_RECORD_SHORTCUT_SOURCE = (
    "    if (MEM32(esp + 8)==0x000EDC78u && MEM32(esp + 0x30)==0x000EF9D7u) {\n"
    "        uint32_t _record=MEM32(esp),_distance=_record-esi;\n"
    "        if (_record>esi && _distance<0x88u*100u && _distance%0x88u==0 && MEM32(_record)==edi) {\n"
    "            eax=_distance/0x88u;\n"
    "            edx=_record;\n"
    "            ecx=edi;\n"
    "            goto loc_000ED984;\n"
    "        }\n"
    "    }\n"
)

def _record_shortcut_source(body):
    context = ("    edx = esi + 0x88;\n" + _RECORD_SHORTCUT_SOURCE
               + f"\nloc_{_RECORD_SHORTCUT_SCAN:08X}: ;\n")
    return body.count(context) == 1


def _record_shortcut_instructions(instructions):
    return (bool(instructions) and instructions[0].address == _RECORD_SHORTCUT_ENTRY
            and all(a.end_address == b.address for a, b in pairwise(instructions))
            and sha256(bytes.fromhex("".join(ins.bytes_hex for ins in instructions))).hexdigest()
            == "062b6113076eafae94f7e08181583ffd3066e61bd4d545246ca9b3be3f21853b")


def record_shortcut_project_edits(batch, row, instructions):
    if row["address"] != _RECORD_SHORTCUT_ENTRY or len(row["edits"]) != 1:
        return False
    _, old, new, before, after = row["edits"][0]
    if (old or new != _RECORD_SHORTCUT_SOURCE or not before.endswith("    edx = esi + 0x88;\n")
            or not after.startswith(f"\nloc_{_RECORD_SHORTCUT_SCAN:08X}: ;\n")):
        return False
    if instructions is None:
        instructions = _decode_function(batch, _RECORD_SHORTCUT_ENTRY)
    return _record_shortcut_instructions(instructions)


_LZS_ENTRY = 0xEB523
_LZS_CONTROL_SHIFT = 0xEB549
_LZS_CONTROL_TESTS = {0xEB54C: 8, 0xEB56C: 0}
_LZS_CONTROL_RELOAD = 0xEB569
_LZS_CURSOR_WRITES = {0xEB586, 0xEB5E6}
_LZS_DEAD_SIGN_BRANCH = 0xEB5CA
_LZS_POLL_MASKS = {0xEB595: 31, 0xEB5FF: 31, 0xEB601: 31}


def _lzs_instructions(instructions):
    return (bool(instructions) and instructions[0].address == _LZS_ENTRY
            and all(a.end_address == b.address for a, b in pairwise(instructions))
            and sha256(bytes.fromhex("".join(ins.bytes_hex for ins in instructions))).hexdigest()
            == "a5a4ed2e962b811db2042ec3b5102076e8aa7d056c41be3b43d32d78386e0192")


def lzs_project_edits(batch, row, instructions):
    if row["address"] != _LZS_ENTRY:
        return False
    edits = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    if sha256(edits).hexdigest() != "7f936af413c4d9dfade5fe9019347d714389a80b89d6e77c4e55614a38cbcfa0":
        return False
    if instructions is None:
        instructions = _decode_function(batch, _LZS_ENTRY)
    return _lzs_instructions(instructions)


def _lzs_decoded(bodies, decoded):
    if _LZS_ENTRY not in bodies:
        return decoded, {}
    body = bodies[_LZS_ENTRY]
    if ("uint32_t lzs_flags;" not in body or body.count("if ((ecx & 31u) == 0)") != 3
            or not _lzs_instructions(decoded[_LZS_ENTRY])):
        raise ValueError("Native LZS control flow differs from the reviewed decoder")
    end = decoded[_LZS_ENTRY][-1].end_address
    for fn, instructions in decoded.items():
        if fn != _LZS_ENTRY and any(_LZS_ENTRY <= ins.address < end for ins in instructions):
            raise ValueError("Native LZS control flow has a second entry")
    # EAX is in 0..15 before ADD 2. The following stack and frame moves
    # preserve SF, and there is no incoming branch between ADD and JS.
    decoded = {**decoded, _LZS_ENTRY: [
        replace(ins, mnemonic="nop", bytes_hex="90", op_str="", operands=[], imm_values=[], jump_target=None)
        if ins.address == _LZS_DEAD_SIGN_BRANCH else ins for ins in decoded[_LZS_ENTRY]
    ]}
    return decoded, _LZS_POLL_MASKS


_SIGNED_ABS_HELPER = "smt9_abs32_result_flags(input, g_eflags)"


def signed_abs_windows(instructions):
    """Find a register-only signed absolute value with a unique NEG entry."""
    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return
    targets = {ins.jump_target for ins in instructions}
    for test, jump, neg, ret in zip(instructions, instructions[1:], instructions[2:], instructions[3:]):
        if test.mnemonic != "test" or test.op_str != "eax, eax":
            continue
        if (jump.mnemonic == "jge" and neg.mnemonic == "neg" and neg.op_str == "eax"
                and ret.bytes_hex == "c3" and jump.jump_target == ret.address
                and not {jump.address, neg.address} & targets
                and test.end_address == jump.address and jump.end_address == neg.address
                and neg.end_address == ret.address):
            yield test, jump, neg, ret


def constant_memory_logic_result(ins):
    """Return the forced result of an original memory AND or OR."""
    if ins.mnemonic not in ("and", "or") or len(ins.operands) != 2:
        return None
    dest, source = ins.operands
    if (dest.type != "mem" or dest.mem_size not in (1, 2, 4) or dest.mem_seg
            or source.type != "imm"):
        return None
    mask = (1 << (dest.mem_size * 8)) - 1
    if ins.mnemonic == "and" and source.imm == 0:
        return "0"
    if ins.mnemonic == "or" and (source.imm & mask) == mask:
        return f"0x{mask:X}u"
    return None


def constant_memory_logic_forms(operand, store, result_suffix, result, bits):
    snapshot = f"_fa = {result}; {result_suffix}"
    if result != "0":
        return (
            (store, snapshot),
            (f"_fa = (uint32_t)({operand}) | {result};", f"{operand} = _fa;", result_suffix),
        )
    return (
        (store, snapshot),
        (f"_fa = (uint32_t)({operand}) & 0u;", f"{operand} = _fa;", result_suffix),
        (f"_fa = {operand} & 0u;", f"{operand} = _fa;", result_suffix),
        (f"(void){operand};", f"{operand} = 0;", snapshot),
        ("{", f"    volatile uint{bits}_t *const _operand = &{operand};",
         f"    *_operand = (uint{bits}_t)(*_operand & 0);", "}", snapshot),
    )


def _rewritten_logical_af_sites(rows, bodies, scopes):
    from tools.recomp.lifter import Lifter, _fmt_operand_read

    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    for function, body in bodies.items():
        has_abs = _SIGNED_ABS_HELPER in body
        has_constant = (") & 0u;" in body or any(
            f"_fa = {value}; _fas = " in body or f" | {value};" in body
            for value in ("0", "0xFFu", "0xFFFFu", "0xFFFFFFFFu")))
        if not (has_abs or has_constant):
            continue
        instructions = [rows[pc][0] for pc in sorted(scopes[function])]
        if has_abs:
            yield from (test.address for test, _, _, _ in signed_abs_windows(instructions))
        if has_constant:
            for ins in instructions:
                value = constant_memory_logic_result(ins)
                if value is None:
                    continue
                _, store, result, _ = lifter.lift_instruction(ins)
                operand = _fmt_operand_read(ins.operands[0])
                bits = ins.operands[0].mem_size * 8
                result_suffix = result.split("; ", 1)[1]
                forms = constant_memory_logic_forms(operand, store, result_suffix, value, bits)
                for form in forms:
                    rendered = "\n".join("    " + line for line in form)
                    if (rendered in body or
                            (form[-1] == result_suffix and
                             rendered.removesuffix("\n    " + result_suffix) + " " + result_suffix in body)):
                        yield ins.address
                        break


def _frameless_integer_sites(translator, rows, bodies, scopes, shared):
    leaves, save_af, restore_af = set(), set(), set()
    for fn, body in bodies.items():
        if "recomp_cont_" in body or "RECOMP_TRACE_" in body or scopes[fn].intersection(shared):
            continue
        code = [rows[pc][0] for pc in sorted(scopes[fn])]
        if (not translator.integer_leaf_instructions(code, translator._find_used_registers(code))
                or any(current.end_address != following.address for current, following in pairwise(code))):
            continue
        leaves.add(fn)
        # The generated C preserves AF for logical instructions. Only the
        # suffix after the last definite AF writer can affect the return.
        logical = []
        for ins in reversed(code):
            if ins.mnemonic in ("add", "sub", "inc", "dec", "neg", "cmp"):
                break
            if ins.mnemonic in ("and", "or", "xor", "test"):
                logical.append(ins.address)
        if logical:
            save_af.add(logical[-1])
            restore_af.add(logical[0])
    return leaves, save_af, restore_af


def _frameless_sse_sites(translator, rows, bodies, scopes, shared):
    leaves = set()
    for fn, body in bodies.items():
        if "recomp_cont_" in body or "RECOMP_TRACE_" in body or scopes[fn].intersection(shared):
            continue
        code = [rows[pc][0] for pc in sorted(scopes[fn])]
        if (translator.sse_leaf_instructions(code, translator._find_used_registers(code),
                                            translator._find_used_xmm(code))
                and all(not current.is_ret and current.end_address == following.address
                        for current, following in pairwise(code))):
            leaves.add(fn)
    return leaves


def _lower_operands(row, *, high_byte_scratch=None, identity_ram=None, fold_displacement=False):
    if row.mnemonic == "nop":
        # Multi-byte padding encodes a ModRM operand without accessing memory.
        return None, "", False
    setup, operands, memory = lower_flat_operands(
        row, high_byte_scratch=high_byte_scratch, guest_fs=f"[r14+{_FS_BASE_AT}]",
        stack_adjust=4 if row.mnemonic == "pop" else 0, identity_ram=identity_ram,
        fold_displacement=fold_displacement)
    return setup, operands.replace("xword ptr", "tbyte ptr"), memory


def _simple_lea(row):
    """Lower LEA forms that need no address arithmetic."""
    destination, address = row.operands
    mem = address.mem
    if (row.addr_size != 4 or destination.size != 4 or mem.segment or mem.index
            or (mem.base and mem.disp)):
        return None

    dest = row.reg_name(destination.reg)
    if not mem.base:
        return f" mov {'r12d' if dest == 'esp' else dest},{imm(mem.disp & 0xffffffff)}"

    source = row.reg_name(mem.base)
    if dest == source:
        # The guest's 32-bit registers are already zero-extended in the group.
        return ""
    return f" mov {'r12d' if dest == 'esp' else dest},{'r12d' if source == 'esp' else source}"


def _elide_jumps_to_next_label(lines):
    """Keep all entry labels when a direct jump has the same address as its fallthrough."""
    label = re.compile(r"([A-Za-z_]\w*)(?:::?(?:\s*;.*)?| LABEL BYTE)$")
    for i, line in enumerate(lines):
        if not line.startswith((" jmp guest_", " jmp publication_")):
            continue
        target = line.removeprefix(" jmp ")
        for j in range(i + 1, len(lines)):
            following = lines[j]
            if not following or following.startswith(("PUBLIC ", ";")):
                continue
            match = label.fullmatch(following)
            if match is None:
                break
            if match[1] == target:
                lines[i] = ""
                break


def _uses_fs(row):
    return any(arg.type == X86_OP_MEM and arg.mem.segment == X86_REG_FS for arg in row.operands)


def _decode_function(batch, start, terminal_cells=(), *, windows_cache=False):
    translator = batch.translator
    end = batch.func_db[start]["end"]
    start_bytes = translator._read_func_bytes(start, end)
    if windows_cache:
        start_bytes = _windows_cache_code(start_bytes)
    longjmp = getattr(translator.lifter, "LONGJMP_FN", None)
    stop_after = None
    if terminal_cells or longjmp:
        def stop_after(ins):
            return (_absolute_call_cell(ins) in terminal_cells or
                    bool(longjmp and ins.is_call and ins.call_target == longjmp))
    instructions = (translator.disasm.disassemble_cfg(start_bytes, start, end, [start], stop_after=stop_after)
                    if start_bytes else [])
    if not instructions or instructions[0].address != start:
        raise ValueError(f"Missing native entry {start:#x}")
    if not any(ins.mnemonic in _DIVIDE_OPS or (ins.mnemonic == "jmp" and ins.jump_target is None)
               for ins in instructions):
        return instructions

    decoded, blocks = translator.decode_function(start, end)
    local = {block.last_insn.address: set(block.successors) for block in blocks
             if block.last_insn and block.last_insn.mnemonic == "jmp"
             and block.last_insn.jump_target is None}
    # decode_function also exposes the local immediate labels accepted by the
    # C lifter for a register-indirect jump, including spill/reload paths the
    # block-successor proof cannot follow.
    for ins in decoded:
        if ins.mnemonic == "jmp" and ins.jump_target is None and ins.operands and ins.operands[0].type == "reg":
            local.setdefault(ins.address, set()).update(translator.lifter.imm_code_refs)
    entries = {start}
    divide_entries = set()
    while True:
        targets = {target for ins in instructions for target in local.get(ins.address, ())
                   if start <= target < end}
        if not divide_entries and any(ins.mnemonic in _DIVIDE_OPS for ins in instructions):
            # The kernel handler can choose a new EIP in the saved CONTEXT,
            # including a block with no incoming edge in the normal flow.
            divide_entries = translator.divide_resume_addresses(decoded, blocks)
            targets.update(divide_entries - {ins.address for ins in instructions})
        if targets <= entries:
            break
        entries.update(targets)
        instructions = translator.disasm.disassemble_cfg(
            start_bytes, start, end, sorted(entries), stop_after=stop_after)
    return instructions


def _absolute_dword_cell(operand):
    if operand.type == "mem" and operand.mem_size == 4 and not (
            operand.mem_base or operand.mem_index or operand.mem_seg):
        return operand.mem_disp & 0xffffffff
    return 0


def _absolute_call_cell(instruction):
    if instruction.is_call and instruction.call_target is None:
        operand, = instruction.operands
        return _absolute_dword_cell(operand)
    return 0


def _call_targets(instruction, indirect, indirect_cells=None):
    if instruction.call_target is not None:
        return (instruction.call_target,)
    site = instruction.address
    cell = _absolute_call_cell(instruction)
    if cell and indirect_cells and cell in indirect_cells:
        if site in indirect:
            raise ValueError(f"Native call has both site and cell targets at {site:#x}")
        return indirect_cells[cell]
    return indirect.get(site, ())


def _kernel_cell(instruction, imports):
    cell = _absolute_call_cell(instruction)
    return cell if cell in imports else 0


def _terminal_import_cells(kernel_imports):
    # The Windows bridges leave the process or the current guest thread root.
    return {cell for cell, name in kernel_imports.items()
            if name in ("HalReturnToFirmware", "PsTerminateSystemThread")}


def native_call_redirects(row, instructions):
    """Extract project call replacements that keep the same guest return and save site."""
    if not row["edits"]:
        return {}
    calls = {f"{ins.address:08X}": ins for ins in instructions if ins.is_call and ins.call_target is not None}
    result = {}
    for index, (_, old, new, before, after) in enumerate(row["edits"]):
        boundary = re.search(r"recomp_cont_site\(&_cont_frame, 0x1([0-9A-F]{8})ULL\);\n"
                             r"cont_call_\1: ;\n$", before)
        if not boundary or (ins := calls.get(boundary[1])) is None:
            continue
        target = f"{ins.call_target:08X}"
        replacement = re.fullmatch(
            r"    RECOMP_ABI_CALL\(0x([0-9A-F]{8})u, sub_\1\); /\* [^\n]+ \*/\n", new)
        if (old != f"    RECOMP_ABI_CALL(0x{target}u, sub_{target}); /* call 0x{target} */\n"
                or replacement is None or replacement[1] == target
                or not after.startswith("    recomp_cont_site(&_cont_frame, 0);\n")):
            continue
        result[index] = ins.address, int(replacement[1], 16), new
    return result


def _address_taken_at_instruction_boundary(batch, entries, terminal_cells):
    # Old immediate-only detections can name a byte inside an established
    # instruction. Do not treat another use of that number as a callback.
    inferred = {"imm_ref_target", "data_ptr_target"}
    spans = sorted((pc, row["end"]) for pc, row in batch.func_db.items()
                   if row.get("detection_method") not in inferred)
    starts = [pc for pc, _ in spans]
    limits = list(accumulate((end for _, end in spans), max))
    inspected = {}
    accepted = set(entries)
    for entry in entries:
        if batch.func_db[entry].get("detection_method") not in inferred:
            continue
        index = bisect_left(starts, entry) - 1
        while index >= 0 and limits[index] > entry:
            start, end = spans[index]
            index -= 1
            if end <= entry:
                continue
            if start not in inspected:
                inspected[start] = _decode_function(batch, start, terminal_cells)
            if any(ins.address < entry < ins.end_address for ins in inspected[start]):
                accepted.discard(entry)
                break
    return accepted


_DIRECT_DATA_ARGUMENTS = {
    # String comparison, and the byte count for a contiguous allocation.
    0x21921D: (2, "1f80e6856e76920d863fb9a996e9b3428e096d47654141a2828f751af5222a92"),
    0x2ECAF0: (1, "5efc0d11682d79eb9b2b4864010b8cb48462ee1a139cca7cefb98c1b98d8ce2b"),
}
_DSP_REGION_QUERY = 0x2AD9BB
_DSP_REGION_QUERY_DIGEST = "f5c2d3cc09153ad8b421ae4813bf94ccf6a90f0944202ee4e4ed1f3a4c3b16f2"


def _direct_data_argument_pushes(instructions, verified):
    result = set()
    for index, call in enumerate(instructions):
        count = verified.get(call.call_target)
        if count is None or index < count:
            continue
        pushes = instructions[index - count:index]
        if (all(ins.mnemonic == "push" for ins in pushes)
                and all(left.end_address == right.address for left, right in pairwise([*pushes, call]))):
            result.update(ins.address for ins in pushes)
    return result


def _dsp_region_reference_sites(batch, start, instructions):
    if start != _DSP_REGION_QUERY:
        return set()
    raw = batch.translator._read_func_bytes(start, batch.func_db[start]["end"])
    if not raw or sha256(raw).hexdigest() != _DSP_REGION_QUERY_DIGEST:
        return set()
    # These alternatives publish an address and its length to separate
    # output pointers. The address refers to DSP bytes, including when the
    # legacy x86 dispatcher happened to identify a function at that address.
    return {write.address for base, write, extent, length in zip(
                instructions, instructions[1:], instructions[2:], instructions[3:])
            if (base.bytes_hex == "8b450c" and extent.bytes_hex == "8b4510"
                and all(ins.bytes_hex.startswith("c700") for ins in (write, length))
                and all(left.end_address == right.address for left, right in
                        pairwise((base, write, extent, length))))}


def _audio_format_reference_sites(batch, start, instructions):
    if start != 0x2A1E5F:
        return set()
    read = batch.translator._read_func_bytes
    # The voice initializer chooses a default WAVEFORMATEX or the caller's
    # format, then passes its address as the second argument.
    raw = read(start, batch.func_db[start]["end"])
    consumer = read(0x2A18E6, 0x2A19A1)
    if (not raw or sha256(raw).hexdigest() != "4535f8a8f88f7bca81592d87874e159677791719cf8e3b1f4768715cb27a29d8"
            or not consumer or sha256(consumer).hexdigest() !=
            "6338e549b4d29f7cf824bea7ffbb8a35f3cf2b5f7d05c297cdd55dffdea8a26e"):
        return set()
    return {ins.address for ins in instructions
            if ins.bytes_hex == "b9a0dc2a00" and ins.address == 0x2A1E6F}


def _published_method_table(ins, section):
    if section is None or ins.mnemonic != "mov" or len(ins.operands) != 2:
        return None
    destination, source = ins.operands
    if (destination.type == "mem" and destination.mem_size == 4 and destination.mem_base
            and not (destination.mem_index or destination.mem_seg)
            and source.type == "imm" and source.imm % 4 == 0
            and section.va <= source.imm < section.va + min(section.raw_size, section.va_size)):
        return source.imm
    return None


def _published_x86_vftable_rtti(translator, table, section):
    """Validate the original 32-bit MSVC RTTI immediately before a vftable."""
    begin = section.va
    end = begin + min(section.raw_size, section.va_size)
    read = translator._read_func_bytes

    if table < begin + 4:
        return False
    locator_ref = read(table - 4, table)
    if not locator_ref or len(locator_ref) != 4:
        return False
    locator, = unpack("<I", locator_ref)
    if not begin <= locator <= end - 20:
        return False
    raw_locator = read(locator, locator + 20)
    if not raw_locator or len(raw_locator) != 20:
        return False
    signature, _, _, type_info, hierarchy = unpack("<5I", raw_locator)
    if signature or not begin <= hierarchy <= end - 16:
        return False
    raw_hierarchy = read(hierarchy, hierarchy + 16)
    if not raw_hierarchy or len(raw_hierarchy) != 16:
        return False
    signature, _, count, array = unpack("<4I", raw_hierarchy)
    if signature or not count or not begin <= array <= end - count * 4:
        return False
    first_base_ref = read(array, array + 4)
    if not first_base_ref or len(first_base_ref) != 4:
        return False
    first_base, = unpack("<I", first_base_ref)
    if not begin <= first_base <= end - 8:
        return False
    # The first base record describes the complete class itself. Its
    # descriptor and count must agree with the locator and hierarchy.
    return (read(first_base, first_base + 8) == pack("<2I", type_info, count - 1)
            and read(type_info + 8, type_info + 12) in (b".?AV", b".?AU"))


def _registered_pointer_prefix(translator, table, end, starts, entries, *, published_rdata=None):
    # Report consecutive registered pointers in the original image. This
    # identifies possible destinations, not an index bound or immutable data.
    targets = []
    for cell in range(table, end - 3, 4):
        candidate = translator._read_static_callback_table(cell, cell + 4, starts)
        if not candidate or candidate[0] not in entries:
            break
        targets.append(candidate[0])
    if len(targets) > 1 or (targets and published_rdata is not None
                            and _published_x86_vftable_rtti(translator, table, published_rdata)):
        return targets
    return ()


def _indexed_pointer_prefix(translator, ins, sections, starts, entries):
    if ins.mnemonic not in ("call", "jmp") or ins.jump_target is not None or ins.call_target is not None:
        return ()
    operand, = ins.operands
    if (operand.type != "mem" or operand.mem_base or operand.mem_seg or not operand.mem_index
            or operand.mem_scale != 4 or operand.mem_size != 4):
        return ()
    table = operand.mem_disp & 0xffffffff
    for section in sections:
        end = section.va + min(section.raw_size, section.va_size)
        if not section.is_code and section.va <= table < end:
            return _registered_pointer_prefix(translator, table, end, starts, entries)
    return ()


def _bounded_dispatch_targets(translator, table, register, limit, starts, entries, local, remap=None):
    if (table.type != "mem" or table.mem_base or table.mem_seg or table.mem_scale != 4 or
            table.mem_size != 4 or table.mem_index != register or not 0 <= limit < 0x4000):
        return ()
    if remap is not None:
        offset = remap & 0xffffffff
        if offset + limit >= 0x100000000:
            return ()
        indexes = translator._read_func_bytes(offset, offset + limit + 1)
        if not indexes or len(indexes) != limit + 1:
            return ()
    else:
        indexes = range(limit + 1)
    lower = table.mem_disp & 0xffffffff
    count = limit + 1 if remap is None else max(indexes) + 1
    upper = lower + 4 * count
    if (remap is None and lower % 4) or upper > 0x100000000:
        return ()
    targets = translator._read_static_callback_table(lower, upper, starts)
    if targets and len(targets) == count:
        selected = tuple(targets[index] for index in indexes)
        if all(target in entries and target not in local for target in selected):
            return selected
    return ()


def _external_switch_tables(translator, instructions, starts, entries, *,
                            include_remapped=False, require_external=True):
    """Read the explicitly bounded switches whose arms use registered title entries."""
    if not entries:
        return
    local = {ins.address for ins in instructions} if require_external else ()
    branch_targets = {ins.jump_target for ins in instructions if ins.is_branch}
    for index, jump in enumerate(instructions[2:], 2):
        if jump.mnemonic != "jmp" or jump.jump_target is not None:
            continue
        compare, guard = instructions[index - 2:index]
        load = None
        if include_remapped and index >= 3 and guard.mnemonic == "movzx":
            compare, guard, load = instructions[index - 3:index]
        chain = (compare, guard, jump) if load is None else (compare, guard, load, jump)
        if (compare.mnemonic != "cmp" or guard.mnemonic != "ja"
                or any(left.end_address != right.address for left, right in pairwise(chain))
                or any(ins.address in branch_targets for ins in chain[1:])):
            continue
        reg, limit = compare.operands
        table, = jump.operands
        if reg.type != "reg" or limit.type != "imm":
            continue
        remap = None
        if load is not None:
            destination, source = load.operands
            if (destination != reg or source.type != "mem" or source.mem_size != 1 or source.mem_base != reg.reg
                    or source.mem_index or source.mem_seg):
                continue
            remap = source.mem_disp
        if targets := _bounded_dispatch_targets(translator, table, reg.reg, limit.imm, starts, entries, local, remap):
            yield jump.address, targets


def _byte_dispatch_call_tables(translator, instructions, starts, entries):
    if not entries:
        return
    local = {ins.address for ins in instructions}
    branch_targets = {ins.jump_target for ins in instructions if ins.is_branch}
    for index, call in enumerate(instructions[3:], 3):
        if not call.is_call or call.call_target is not None:
            continue
        compare, guard, extend = instructions[index - 3:index]
        setup = None
        if compare.mnemonic == "mov" and index >= 4:
            setup, compare = compare, instructions[index - 4]
        if (compare.mnemonic != "cmp" or guard.mnemonic != "ja" or extend.mnemonic != "movzx" or
                guard.jump_target is None or guard.jump_target < call.end_address):
            continue
        chain = (compare, setup, guard, extend, call) if setup else (compare, guard, extend, call)
        if (any(left.end_address != right.address for left, right in pairwise(chain)) or
                any(ins.address in branch_targets for ins in chain[1:])):
            continue
        key, limit = compare.operands
        index_register, source = extend.operands
        if (key.type != "reg" or key.reg not in ("al", "bl", "cl", "dl") or source != key or
                limit.type != "imm" or not 0 <= limit.imm <= 0xff or
                index_register.type != "reg" or index_register.reg not in _FORWARD_REGS):
            continue
        if setup:
            dest, src = setup.operands
            # Argument setup between the compare and branch leaves both the
            # flags and the byte consumed by MOVZX untouched.
            if (dest.type != "reg" or dest.reg not in _FORWARD_REGS or src.type != "reg" or
                    dest.reg in (f"e{key.reg[0]}x", index_register.reg)):
                continue
        operand, = call.operands
        if targets := _bounded_dispatch_targets(translator, operand, index_register.reg, limit.imm,
                                                starts, entries, local):
            yield call.address, targets


def _state_dispatch_callbacks(translator, instructions, starts, entries):
    """Follow a sentinel-terminated table of state IDs and callback pointers."""
    if not entries:
        return
    from tools.recomp import config

    incoming = defaultdict(set)
    for ins in instructions:
        if ins.is_branch and ins.jump_target is not None:
            incoming[ins.jump_target].add(ins.address)
    for index, call in enumerate(instructions[8:], 8):
        if not call.is_call or call.call_target is not None:
            continue
        operand, = call.operands
        if (operand.type != "mem" or operand.mem_size != 4 or not operand.mem_base or
                operand.mem_index or operand.mem_seg or operand.mem_disp != 4):
            continue
        register = operand.mem_base
        chain = instructions[index - 8:index + 1]
        extend, first, match, check, leave, advance, compare, repeat, _ = chain
        if (tuple(ins.mnemonic for ins in chain[:-1]) !=
                ("movsx", "cmp", "je", "cmp", "jl", "add", "cmp", "jne") or
                any(left.end_address != right.address for left, right in pairwise(chain)) or
                match.jump_target != call.address or leave.jump_target != call.end_address or
                repeat.jump_target != check.address or
                incoming[check.address] != {repeat.address} or incoming[call.address] != {match.address} or
                any(incoming[ins.address] for ins in (match, leave, advance, compare, repeat))):
            continue
        key, key16 = extend.operands
        first_key, first_cell = first.operands
        loop_key, loop_cell = compare.operands
        step, size = advance.operands
        table = _absolute_dword_cell(first_cell)
        if (not table or table % 4 or key.type != "reg" or key16.type != "reg" or
                first_key != key or loop_key != key or check.operands[0] != key16 or
                loop_cell.type != "mem" or loop_cell.mem_size != 4 or loop_cell.mem_base != register or
                loop_cell.mem_index or loop_cell.mem_seg or loop_cell.mem_disp or
                step.type != "reg" or step.reg != register or size.type != "imm" or size.imm != 8):
            continue
        writers = [ins for ins in instructions[:index - 8] if register in ins.regs_written]
        if len(writers) != 1 or writers[0].mnemonic != "mov":
            continue
        dest, literal = writers[0].operands
        if dest.type != "reg" or dest.reg != register or literal.type != "imm" or literal.imm != table:
            continue
        section = next((s for s in config._SECTIONS if not s.is_code and
                        s.va <= table < s.va + min(s.raw_size, s.va_size)), None)
        if section is None:
            continue
        end = min(section.va + min(section.raw_size, section.va_size), table + 0x10000)
        targets = []
        previous_key = -1
        for cell in range(table, end - 7, 8):
            offset = config.va_to_file_offset(cell)
            if offset is None or offset + 8 > len(translator.xbe_data):
                break
            state, pointer = unpack("<II", translator.xbe_data[offset:offset + 8])
            if state == 0xffffffff and not pointer:
                if len(targets) >= 2:
                    yield call.address, tuple(targets)
                break
            if not previous_key < state <= 0x7fff or pointer not in entries:
                break
            if translator._read_static_callback_table(cell + 4, cell + 8, starts) != [pointer]:
                break
            targets.append(pointer)
            previous_key = state


_NATIVE_JOINED_TAILS = {
    0xDC672: (0xDC72F, 0xDC748, "f0b22954e6318621f93e66c5d6f9b5a8a129a49e3be342665a7720e45c21d1df",
              "fa2d1c776f112b5e3b2b85cf4baf5ae30559dd9f688cc0fb541adefaa197a6f7"),
    0xE001A: (0xE01AE, 0xE01E3, "101b7955107682a0b4ed2549337c39f507297e4391a1a5600a0ef6a83ce6106f",
              "da5c3e03f235072b622ba3c372985bace3173d73a768bf44c1d47406ab40b4aa"),
    # These archive owners share the same ordered SEH exit and saved callback.
    0xDFEC4: (0xE01AE, 0xE01E3, "a0b65aaed999183f90f52316e61284e541d99f6435c3ceceba51e4f79644cfe5",
              "b059eaa4267affbb07950c8420e1577a352e9f85b0ce80bbf2ebc9cb72a3241f"),
    0xE0002: (0xE01AE, 0xE01E3, "eabd3cef9ad141412642ca9ec9704a49bbe4c544a28083ddd8e299c9feb5bced",
              "f18ba2b65bffbade814ad7d6c9092f5021ca1f5fd2a10a172fbf8c068cc07e1f"),
    0xE0008: (0xE01AE, 0xE01E3, "752fba7e9ea874390dc4b9660516a33b70e07e43230484f759170eacee4f8ca8",
              "4e1d3034488519d35ff30d700bd716aa4ccea5d07f35e9e817c22dfbc7744583"),
    0xE000E: (0xE01AE, 0xE01E3, "7e3ea361d45fe758f32ce17e221c09eb32d77ae991869bfc306c23f7f57100b1",
              "d904b10d873164e83834011676ceb0c3bdf9f9843b486a6ffda93a3e630cb364"),
    0xE0014: (0xE01AE, 0xE01E3, "19fabe238fba6b4d5f549f75cce3bb7eb60efd741ffa4a6e98aab99046e58c43",
              "a191d901056c9b77a24970a3ee24d6a29b03d654a4d4661bd675f00a5ccd8a78"),
    0xE001E: (0xE01AE, 0xE01E3, "070ff237edd139dca5b7340a3ac044c778d6132aa3046313a5e2508a3e6a3e6d",
              "d43dc22e053b744929ee17f9f8c1c25b0e7d2fb5a1fb16e92d12ed0bef9336fa"),
    0xE002C: (0xE01AE, 0xE01E3, "e96b72c7c9c5fa60485d38982b6f4c73a9501fc3a84614d98d21ca8611f669d1",
              "2797603256b9033ad329aeb125490b6b03f334d4fd16bdf998f2ac50fbc62f5e"),
    0xE00DB: (0xE01AE, 0xE01E3, "25c9a0e6a0ee3e3cc05d8484e3aa0d393330c27f81da192a88ecb814117a43ce",
              "d7c8459e00596f5a44e92f13f1684f5c96f1fcb94c20089ae4fe528e1e593f17"),
}


_NATIVE_JOINED_ARCHIVE_STARTS = {0xDFEC4: 0xE001A}


def native_joined_tail(batch, row, terminal_cells=()):
    """Keep accepted shared code in its original saved frame."""
    entry = row["address"]
    if entry not in _NATIVE_JOINED_TAILS:
        return ()
    tail, finish, recipe_hash, bytes_hash = _NATIVE_JOINED_TAILS[entry]
    recipe = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    if (sha256(recipe).hexdigest() != recipe_hash
            or batch.func_db[entry]["end"] != tail or batch.func_db.get(tail, {}).get("end") != finish):
        return ()
    raw = batch.translator._read_func_bytes(entry, finish)
    if not raw or sha256(raw).hexdigest() != bytes_hash:
        return ()
    suffix = _decode_function(batch, tail, terminal_cells)
    if (archive_start := _NATIVE_JOINED_ARCHIVE_STARTS.get(entry)) is not None:
        if batch.func_db.get(archive_start, {}).get("end") != tail:
            return ()
        # The archived owner also contains the disconnected code before
        # the epilogue. Its ordinary tail enters the independent frame.
        return [*_decode_function(batch, archive_start, terminal_cells), *suffix]
    return suffix


def discover(batch, roots, functions, indirect=None, kernel_imports=None, indirect_cells=None,
             *, runtime_dispatch=False, exception_roots=None, callback_roots=None, direct_services=None,
             address_taken_entries=(), imported_instructions=None):
    """Follow decoded calls and direct tail transfers from all requested recipe entries."""
    imported_instructions = imported_instructions or {}
    if indirect is None:
        indirect = {}
    kernel_imports = kernel_imports or {}
    terminal_cells = _terminal_import_cells(kernel_imports)
    roots = (roots,) if isinstance(roots, int) else sorted(roots)
    direct_services = direct_services or {}
    if direct_services.keys() & set(roots):
        raise ValueError("Existing native title entries already have an execution path")
    pending = deque((root, root) for root in roots)
    decoded = {}
    callback_starts = sorted(batch.func_db) if callback_roots is not None else None
    data_arguments = {}
    object_tables = {}
    sections = ()
    rdata = None
    if address_taken_entries and callback_starts is not None:
        from tools.recomp import config

        sections = config._SECTIONS
        rdata = next((section for section in sections if section.name == ".rdata" and not section.is_code), None)
        address_taken_entries = _address_taken_at_instruction_boundary(
            batch, set(address_taken_entries).intersection(batch.func_db), terminal_cells)
        for pc, (count, digest) in _DIRECT_DATA_ARGUMENTS.items():
            if pc in batch.func_db:
                raw = batch.translator._read_func_bytes(pc, batch.func_db[pc]["end"])
                if raw and sha256(raw).hexdigest() == digest:
                    data_arguments[pc] = count
    called_cells, cell_writes = set(), defaultdict(set)
    while pending:
        site, start = pending.popleft()
        if start in decoded:
            continue
        if start is None or start not in functions or start not in batch.func_db:
            raise ValueError(f"Open native call at {site:#x}")
        if start in imported_instructions:
            instructions = imported_instructions[start]
        elif windows_cache_project_edits(functions[start]):
            instructions = _decode_function(batch, start, terminal_cells, windows_cache=True)
        else:
            instructions = _decode_function(batch, start, terminal_cells)
            if local_tail := native_joined_tail(batch, functions[start], terminal_cells):
                instructions = [*instructions, *local_tail]
            project_edits = functions[start]["edits"]
            if packet := native_constant_packet_words(batch, functions[start], instructions):
                instructions = [packet.get(ins.address, ins) for ins in instructions]
            edits = _condition_edits(project_edits)
            if edits and (replacements := _condition_replacements(edits, instructions)):
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
            font_edits = tuple(_font_class_edits(project_edits))
            if font_edits:
                replacements = {ins.address: ins for ins in _font_class_replacements(font_edits, instructions).values()}
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
            if stack_reads := native_stack_read_edits(batch, functions[start], instructions):
                replacements = {ins.address: ins for ins in stack_reads.values()}
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
            if outputs := native_object_output_edits(batch, functions[start], instructions):
                replacements = {ins.address: ins for ins in outputs.values()}
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
            forwarded = native_forwarded_read_edits(batch, functions[start], instructions)
            if forwarded:
                replacements = {ins.address: ins for group in forwarded.values() for ins in group}
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
            if font_upload_project_edits(functions[start]):
                replacements = _font_upload_replacements(instructions)
                instructions = [replacements.get(ins.address, ins) for ins in instructions]
        if start == street_native_c.GRID_OWNER:
            instructions = street_native_c.project_grid_instructions(batch, functions[start], instructions)
        decoded[start] = instructions
        pending.extend((movie_frame.BACKGROUND_SITE, target)
                       for target in movie_frame.background_targets(functions[start], instructions))
        local = {ins.address for ins in instructions}
        if exception_roots is not None:
            dispatched = set()
            seh_targets = _seh_scope_targets(batch, start, instructions, local, cleanup_targets=dispatched)
            cxx_targets = _cxx_scope_targets(batch, start, instructions, local,
                                            registration_targets=dispatched if runtime_dispatch else None)
            if runtime_dispatch:
                dispatched.update(_cxx_thunk_dispatch_targets(batch, start, instructions))
            targets = (*seh_targets, *cxx_targets, *sorted(dispatched))
            exception_roots.update(targets)
            pending.extend((start, target) for target in targets)
        redirects = {pc: target for pc, target, _ in native_call_redirects(functions[start], instructions).values()}
        if redirects.keys() & indirect.keys():
            raise ValueError(f"Native call replacement cannot select indirect destinations at {start:#x}")
        callbacks = set()
        data_sites = _direct_data_argument_pushes(instructions, data_arguments) if data_arguments else set()
        if callback_starts is not None:
            data_sites.update(_dsp_region_reference_sites(batch, start, instructions))
            data_sites.update(_audio_format_reference_sites(batch, start, instructions))
        if callback_starts is not None:
            translator = batch.translator
            for lower, upper in translator._find_static_indirect_ranges(instructions):
                targets = translator._read_static_callback_table(lower, upper, callback_starts)
                if targets and all(target in functions and target in batch.func_db for target in targets):
                    callbacks.update(targets)
            switches = dict(_external_switch_tables(
                translator, instructions, callback_starts, address_taken_entries,
                include_remapped=True, require_external=False))
            for targets in switches.values():
                callbacks.update(set(targets) - local)
            for _, targets in _byte_dispatch_call_tables(translator, instructions, callback_starts, address_taken_entries):
                callbacks.update(targets)
            for _, targets in _state_dispatch_callbacks(translator, instructions, callback_starts, address_taken_entries):
                callbacks.update(targets)
        for ins in instructions:
            if callback_starts is not None:
                if ins.mnemonic == "jmp" and ins.jump_target is None and ins.address not in switches:
                    targets = _indexed_pointer_prefix(translator, ins, sections, callback_starts, address_taken_entries)
                    callbacks.update(set(targets) - local)
                # A callback can be passed as a constructor argument or
                # written into an object. Follow references to exact entries
                # already recognized by the existing title dispatcher.
                if ins.mnemonic in ("push", "mov") and ins.imm_values and ins.address not in data_sites:
                    callbacks.update(address for address in ins.imm_values if address in address_taken_entries)
                cell = _absolute_call_cell(ins)
                if cell and cell not in kernel_imports and cell not in called_cells:
                    called_cells.add(cell)
                    callbacks.update(cell_writes.get(cell, ()))
                    targets = translator._read_static_callback_table(cell, cell + 4, callback_starts)
                    if targets:
                        callbacks.update(targets)
                elif ins.mnemonic == "mov" and len(ins.operands) == 2:
                    destination, source = ins.operands
                    cell = _absolute_dword_cell(destination)
                    if cell and source.type == "imm" and source.imm in functions:
                        cell_writes[cell].add(source.imm)
                        if cell in called_cells:
                            callbacks.add(source.imm)
                    if (table := _published_method_table(ins, rdata)) is not None:
                        if table not in object_tables:
                            end = rdata.va + min(rdata.raw_size, rdata.va_size)
                            object_tables[table] = _registered_pointer_prefix(
                                translator, table, end, callback_starts, address_taken_entries, published_rdata=rdata)
                        callbacks.update(object_tables[table])
            if ins.is_call:
                if ins.address in redirects:
                    pending.append((ins.address, redirects[ins.address]))
                    continue
                if ins.call_target in direct_services or _crt_jump_kind(batch.translator.lifter, ins) == 1:
                    continue
                targets = _call_targets(ins, indirect, indirect_cells)
                if not targets and not (_kernel_cell(ins, kernel_imports) or runtime_dispatch):
                    raise ValueError(f"Open native call at {ins.address:#x}")
                pending.extend((ins.address, target) for target in targets)
            elif ins.is_branch and ins.jump_target is not None and ins.jump_target not in local:
                if ins.jump_target not in functions or ins.jump_target not in batch.func_db:
                    raise ValueError(f"Open native tail transfer at {ins.address:#x}")
                pending.append((ins.address, ins.jump_target))
        if callbacks:
            # A mutable cell can have targets beyond the values found here.
            # Register the proven entry addresses without narrowing its dispatch.
            native_targets = (callbacks & functions.keys() & batch.func_db.keys()) - direct_services.keys()
            pending.extend((start, target) for target in sorted(native_targets - callback_roots))
            callback_roots.update(native_targets)
        # A sequential instruction, an untaken condition, or a returning
        # direct call can reach the separately catalogued next entry.
        last = instructions[-1]
        if last.is_call:
            adjacent = last.call_target is not None and _crt_jump_kind(batch.translator.lifter, last) != 1
        else:
            adjacent = last.mnemonic in _ADJACENT_SEQUENTIAL or (last.is_branch and last.is_cond_jump)
        if adjacent and last.end_address == batch.func_db[start]["end"]:
            after = last.end_address
            if after in functions and after in batch.func_db:
                pending.append((last.address, after))
    return decoded


def exception_tail_edits(row, instructions):
    """Bind the CRT's nonreturning exception transfer to its original tail site."""
    if not row["edits"]:
        return set()
    sites = {f"{ins.address:08X}" for ins in instructions
             if ins.mnemonic == "jmp" and ins.jump_target is None
             and ins.operands[0].type == "reg"}
    result = set()
    for index, (_, old, new, before, after) in enumerate(row["edits"]):
        match = re.search(r"recomp_cont_site\(&_cont_frame, 0x3([0-9A-F]{8})ULL\);\n"
                          r"cont_tail_\1: ;\n$", before)
        if not match or match[1] not in sites:
            continue
        tag = match[1]
        original = f"RECOMP_ITAIL(_cont_target_{tag}); recomp_cont_leave(&_cont_frame); return;"
        if (old == f"    {original} /* indirect tail jmp */\n"
                and new == f"    {_exception_tail_statement(tag)} /* indirect tail jmp */\n"
                and after.startswith("\n    recomp_cont_leave(&_cont_frame);")):
            result.add(index)
    return result


def _exception_tail_statement(tag):
    return f"xbox_ExceptionContinue(_cont_target_{tag}, ebp); recomp_cont_invalid();"


def _computed_jump_arms(instruction, body, *, table_entries=None):
    from tools.recomp.lifter import _fmt_operand_read

    tag = f"{instruction.address:08X}"
    source = _fmt_operand_read(instruction.operands[0])
    site = f"0x3{tag}ULL"
    ordinary = f"RECOMP_ITAIL(_cont_target_{tag}); recomp_cont_leave(&_cont_frame); return;"
    exception = _exception_tail_statement(tag)
    mark = re.search(
        rf"g_seh_ebp = ebp; _cont_target_{tag} = ([^;]+); recomp_cont_site\(&_cont_frame, {site}\);\n"
        rf"cont_tail_{tag}: ;\n    ({re.escape(ordinary)}|{re.escape(exception)})", body)
    if not mark or f"case {site}: goto cont_tail_{tag};" not in body:
        raise ValueError(f"Native computed tail continuation changed at {instruction.address:#x}")
    if mark[1] == source:
        return ()
    if mark[2] == exception:
        raise ValueError(f"Native exception transfer cannot select local targets at {instruction.address:#x}")
    begin = body.rfind("{ uint32_t _jt = ", 0, mark.start())
    if begin < 0 or mark[1] != "_jt":
        raise ValueError(f"Native computed target source changed at {instruction.address:#x}")
    lines = body[begin:mark.start()].strip().splitlines()
    header = re.fullmatch(
        rf"\{{ uint32_t _jt = {re.escape(source)}; /\* "
        r"(?:switch: (\d+) entries, (\d+) targets|intra-function indirect jmp: (\d+) targets) \*/", lines[0])
    targets = []
    for line in lines[1:]:
        arm = re.fullmatch(
            r"if \(_jt == 0x([0-9A-F]{8})u\) (?:(goto loc_\1;)|"
            r"(\{ recomp_cont_site\(&_cont_frame, 0x2\1ULL\); guest_cpu_yield\(\); goto loc_\1; \}))",
            line.strip())
        if not arm:
            raise ValueError(f"Native computed target arm changed at {instruction.address:#x}")
        target = int(arm[1], 16)
        if bool(arm[3]) != (target <= instruction.address):
            raise ValueError(f"Native computed target scheduler edge changed at {instruction.address:#x}")
        targets.append(target)
    if (not header or not targets or targets != sorted(set(targets))
            or int(header[2] or header[3]) != len(targets)
            or (header[1] and int(header[1]) < len(targets))):
        raise ValueError(f"Native computed target domain changed at {instruction.address:#x}")
    if table_entries is not None and header[1]:
        table_entries[instruction.address] = int(header[1])
    return tuple(targets)


_ARCHIVED_FORWARD_POLL = re.compile(
    r"(?m)^    case 0x2(?P<pc>[0-9A-F]{8})ULL: goto loc_(?P=pc);\n"
    r"    case 0xA(?P=pc)ULL: guest_cpu_yield\(\); goto loc_(?P=pc);\n"
)


def archived_forward_polls(original, edited, reachable, instructions):
    """Match retained archive cases for a reachable label whose back edge was removed."""
    original_sites = {int(pc, 16) for _, pc in _PUBLISH_SITE.findall(original)}
    if not original_sites:
        return None
    local = {ins.address for ins in instructions}
    forward = {ins.jump_target for ins in instructions
               if ins.jump_target in local and ins.address < ins.jump_target}
    active = {int(pc, 16) for _, pc in _PUBLISH_SITE.findall(edited)}
    candidates = (forward & original_sites) - active
    if not candidates:
        return None
    extra = set()

    def without_archive_only_case(match):
        target = int(match["pc"], 16)
        if target not in candidates or target in extra or match[0] in reachable:
            return match[0]
        extra.add(target)
        return ""

    if _ARCHIVED_FORWARD_POLL.sub(without_archive_only_case, edited) == reachable and extra:
        return tuple(sorted(extra))
    return None


def _project_legacy_aliases(batch, bodies, decoded, source_alias, runtime_entries=(), *,
                            external_resumes=None, archived_polls=None):
    """Use the reachable lift for a linear alias, keeping its serialized layout."""
    if source_alias is None or decoded is None:
        return {}
    translator = batch.translator
    dispatch_starts = sorted(batch.func_db) if runtime_entries else ()
    archived = {}
    alias_issues = []
    detached_entries = set()
    filter_entries = set()
    handler_parents = defaultdict(set)
    reachable_switches = {
        ins.address: ins for code in decoded.values() for ins in code
        if ins.mnemonic == "jmp" and ins.jump_target is None
    }
    reachable_divides = {
        ins.address: ins for code in decoded.values() for ins in code if ins.mnemonic in _DIVIDE_OPS
    }
    reachable_calls = {
        ins.address: ins for code in decoded.values() for ins in code if ins.is_call
    }
    for parent, code in decoded.items():
        normal = {ins.address for ins in code}
        seh = _seh_scope_targets(batch, parent, code, normal)
        cxx = _cxx_scope_targets(batch, parent, code, normal)
        filter_entries.update((*seh[:1], *cxx))
        if seh:
            handler_parents[seh[1]].add(parent)
        detached = (*seh, *cxx)
        if detached:
            detached_entries.update((parent, *detached))
    for start, body in bodies.items():
        info = batch.func_db[start]
        instructions = decoded[start]
        terminal_jump = any(_crt_jump_kind(translator.lifter, ins) == 1 for ins in instructions)
        last = instructions[-1]
        external_arms = ()
        if last.mnemonic == "jmp" and last.jump_target is None:
            external_arms = next((arms for site, arms in _external_switch_tables(
                translator, instructions, dispatch_starts, runtime_entries)
                if site == last.address and set(arms) <= decoded.keys()), ())
        # A register-only exception filter returns before any suspension or
        # exceptional transfer. The linear lift can list code from its
        # enclosing function after RET, including that function's calls.
        closed_filter = (
            start in filter_entries and "RECOMP_TRACE_" not in body
            and all(first.end_address == second.address for first, second in pairwise(instructions))
            and not any({"sp", "esp", "bp", "ebp"}.intersection(ins.regs_written) for ins in instructions[:-1])
            and translator.integer_leaf_instructions(instructions, translator._find_used_registers(instructions))
        )
        if start in translator._recovered_cfg:
            continue
        legacy_alias = (info.get("detection_method") in ("tail_jump_alias", "tail_jump_target", "seed_vtable_thunk")
                        or terminal_jump or closed_filter or bool(external_arms))
        if not legacy_alias and "cont_tail_" not in body and "cont_call_" not in body:
            continue
        local = {ins.address for ins in instructions}
        tail_sites = {int(tag, 16) for tag in _SAVED_TAIL_SITE.findall(body)}
        call_sites = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(body)}
        repeated_skipped_calls = set()
        if not legacy_alias:
            unvisited_tails = tail_sites - local
            if unvisited_tails:
                # The linear listing can include a tail after a back edge.
                back_edge_ends = {ins.end_address for ins in instructions if ins.mnemonic == "jmp"
                                  and ins.jump_target in local and ins.jump_target < ins.address}
                if not unvisited_tails <= back_edge_ends:
                    continue
            else:
                # A forward jump can also skip a second hardware-operation
                # entry that the old linear lift listed under this caller.
                repeated_skipped_calls = call_sites - local
                forward_edges = {ins.end_address for ins in instructions if ins.mnemonic == "jmp"
                                 and ins.jump_target in local and ins.jump_target > ins.end_address}
                if (not repeated_skipped_calls or start in detached_entries
                        or not repeated_skipped_calls <= forward_edges):
                    continue
        published = Counter(int(address, 16) for _, address in _PUBLISH_SITE.findall(body))
        ordinary = Counter(ins.jump_target for ins in instructions
                           if ins.jump_target in local and ins.jump_target <= ins.address)
        end = info["end"]
        live_end = any(ins.end_address == end and (
            ins.mnemonic in _ADJACENT_SEQUENTIAL or ins.is_cond_jump or (ins.is_call and ins.call_target is not None)
        ) for ins in instructions)
        # Detached CRT functions can resume through the original SEH family.
        # Their archived calls and tails keep that separate ownership.
        dormant_tails = set() if start in detached_entries else tail_sites - local - ({end} if live_end else set())
        dormant_calls = set()
        parents = handler_parents.get(start, ())
        handler_parent = next(iter(parents)) if len(parents) == 1 else None
        # A linear prefix can call a direct callee before it returns.
        # Switches after that RET still need an independently reachable owner.
        returning_alias = (instructions[-1].is_ret
                           and not any(ins.is_branch or (ins.is_call and ins.call_target is None)
                                       for ins in instructions[:-1])
                           and all(left.end_address == right.address for left, right in pairwise(instructions)))
        original = blocks = None
        separate_cpp_frame = False
        suffix_start = instructions[-1].end_address
        if (not returning_alias and legacy_alias and instructions[-1].is_ret
                and tail_sites <= local
                and call_sites - local and suffix_start <= min(call_sites - local) < end
                and not any(ins.is_branch and ins.jump_target is None for ins in instructions)):
            # The old linear lift may continue into an independently registered
            # C++ frame after a reachable return, even if the preceding frame
            # contains branches or indirect calls.
            original, blocks = translator.decode_function(start, end)
            suffix = [ins for ins in original if ins.address >= suffix_start]
            if suffix and suffix[0].address == suffix_start:
                registrations = set()
                _cxx_scope_targets(batch, start, suffix, local, registration_targets=registrations)
                separate_cpp_frame = bool(registrations)
        if returning_alias and closed_filter:
            dormant_tails.update(tail_sites - local - ({end} if live_end else set()))
        jump_skips = [(ins.end_address, ins.jump_target) for ins in instructions
                      if ins.mnemonic == "jmp" and ins.jump_target in local and ins.jump_target > ins.end_address]
        skipped_intervals = list(jump_skips)
        if returning_alias or separate_cpp_frame:
            skipped_intervals.append((instructions[-1].end_address, end))
        # A shared tail can jump over the enclosing routine's dispatch
        # switch. Keep its inactive target field only when the physical
        # dispatch is reachable in an owning scope.
        archived_switches = {
            pc: reachable_switches[pc] for pc in (tail_sites - local) & reachable_switches.keys()
            if any(first <= pc < last for first, last in skipped_intervals)
        }
        skipped_calls = call_sites - local if skipped_intervals else set()
        skipped_divide = any(f"uint32_t _cont_fault_code_{pc:08X} = 0;" in body
                             and any(first <= pc < last for first, last in jump_skips)
                             for pc in skipped_calls)
        valid_skipped_calls = {pc: reachable_calls[pc] for pc in skipped_calls if pc in reachable_calls}
        if (returning_alias or separate_cpp_frame) and skipped_calls - valid_skipped_calls.keys():
            if original is None:
                original, blocks = translator.decode_function(start, end)
            # A leaf RET can precede a separate linear veneer that lacks a
            # dispatch identity. Keep inactive fields only when the saved
            # CALL matches the original post-RET instruction.
            valid_skipped_calls.update((ins.address, ins) for ins in original
                                       if ins.address in skipped_calls and ins.is_call
                                       and instructions[-1].end_address <= ins.address)
        if repeated_skipped_calls:
            original, blocks = translator.decode_function(start, end)
            live_targets = {ins.call_target for ins in instructions if ins.is_call and ins.call_target is not None}
            valid_skipped_calls.update((ins.address, ins) for ins in original
                                       if ins.address in repeated_skipped_calls and ins.is_call
                                       and ins.call_target in live_targets
                                       and any(first == ins.address and ins.end_address <= last
                                               for first, last in jump_skips))
        if any(pc not in valid_skipped_calls or not _saved_call_body(body, valid_skipped_calls[pc])
               or not any(first <= pc < last for first, last in skipped_intervals) for pc in skipped_calls):
            skipped_calls = set()
        if repeated_skipped_calls and not repeated_skipped_calls <= skipped_calls:
            continue
        if external_arms:
            arm_sites = {ins.address for arm in set(external_arms) for ins in decoded[arm]}
            external_calls = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(body)} - local
            if (not dormant_tails - arm_sites - {end} and external_calls <= arm_sites
                    and all(pc in reachable_calls and _saved_call_body(body, reachable_calls[pc])
                            for pc in external_calls)):
                skipped_calls.update(external_calls)
                valid_skipped_calls.update((pc, reachable_calls[pc]) for pc in external_calls)
        filter_calls = closed_filter and not tail_sites and _SAVED_CALL_SITE.search(body)
        if published == ordinary and not (dormant_tails or filter_calls or archived_switches or skipped_calls
                                          or skipped_divide):
            # A closed tail enters a separate archived frame. The linear
            # lift can list the target's calls again after the tail returns.
            if not instructions or (start in detached_entries and handler_parent is None):
                continue
            last = instructions[-1]
            target = last.jump_target
            if last.mnemonic != "jmp" or target is None or target >= start or target not in bodies or target in local:
                continue
            tag = f"{last.address:08X}"
            tail = (f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{tag}ULL);\n"
                    f"cont_tail_{tag}: ;\n"
                    f"    sub_{target:08X}(); recomp_cont_leave(&_cont_frame); return; /* tail jmp 0x{target:08X} */")
            if last.address not in tail_sites or tail not in body:
                continue
            dormant_calls = call_sites - local
            if not dormant_calls or min(dormant_calls) <= last.address:
                continue
            # An alias can leave through several earlier entry points. Each
            # exit publishes its own saved tail before entering that frame.
            tail_contracts = {last.address: (target, tail)}
            if handler_parent is None:
                for ins in instructions[:-1]:
                    dest = ins.jump_target
                    if (ins.address not in tail_sites or not ins.is_branch or dest is None
                            or dest >= start or dest not in bodies or dest in local):
                        continue
                    edge = f"{ins.address:08X}"
                    contract = (f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{edge}ULL);\n"
                                f"cont_tail_{edge}: ;\n"
                                f"    sub_{dest:08X}(); recomp_cont_leave(&_cont_frame); return;")
                    if contract in body:
                        tail_contracts[ins.address] = dest, contract
            if handler_parent is not None:
                dormant_tails = tail_sites - local - ({end} if live_end else set())
        live_switches = [reachable_switches[pc] for pc in sorted(local & reachable_switches.keys())]
        if "recomp_cont_jump_" in body and not terminal_jump:
            continue
        if live_switches and (not dormant_tails or any(_computed_jump_arms(ins, body) for ins in live_switches)):
            continue
        closed_return_suffix = (not dormant_calls and dormant_tails and instructions[-1].is_ret
                                and min(dormant_tails) >= instructions[-1].end_address)
        if (dormant_tails or dormant_calls) and any(
                ins.mnemonic in _DIVIDE_OPS or (not closed_return_suffix and ins.is_call
                                               and ins.call_target in translator.lifter.SEH_HELPERS)
                for ins in instructions):
            continue

        if original is None:
            original, blocks = translator.decode_function(start, end)
        by_pc = {ins.address: ins for ins in original}
        if any(by_pc.get(ins.address) != ins for ins in instructions):
            continue
        if dormant_calls:
            tail_targets = {dest for dest, _ in tail_contracts.values()}
            call_scopes = [(dest, decoded[dest]) for dest in sorted(tail_targets)]
            if handler_parent is not None:
                call_owner = handler_parent
                # A handler can tail into its parent's earlier code, which
                # owns the linear suffix that the old handler also lists.
                parent_end = batch.func_db[call_owner]["end"]
                parent_raw = translator._read_func_bytes(call_owner, parent_end)
                parent_code = {ins.address: ins for ins in decoded[call_owner]}
                if not parent_raw or target not in parent_code:
                    continue
                call_code = translator.disasm.disassemble_cfg(parent_raw, call_owner, parent_end, [target])
                if any(parent_code.get(ins.address) != ins for ins in call_code):
                    continue
                call_scopes = [(call_owner, call_code)]
            # Simple post-call RET aliases stay in the shared-call verifier.
            # An SEH epilogue can belong to the tail target when both C
            # frames record the same explicit EBP restore and return.
            epilogue = translator.lifter.SEH_EPILOG
            proven_calls = set()
            for call_owner, call_code in call_scopes:
                pair = body, bodies[call_owner]
                for ins in call_code:
                    if ins.address not in dormant_calls or not ins.is_call or by_pc.get(ins.address) != ins:
                        continue
                    after = by_pc.get(ins.end_address)
                    if not after:
                        continue
                    if after.is_ret:
                        proven = (epilogue and ins.call_target == epilogue
                                  and all(_saved_call_returns(text, ins, after, epilogue) for text in pair))
                    else:
                        proven = all(_saved_call_body(text, ins) for text in pair)
                    if proven:
                        proven_calls.add(ins.address)
            if proven_calls != dormant_calls:
                continue
        old_edges = [(block.last_insn.address, target) for block in blocks
                     if block.last_insn and block.last_insn.is_branch
                     for target in block.successors if target <= block.last_insn.address]
        if (Counter(target for _, target in old_edges) != published
                or Counter(target for pc, target in old_edges if pc in local) != ordinary):
            continue

        if terminal_jump and dormant_tails == {end} and published == ordinary:
            # The original C names a fallthrough after a call that cannot
            # return. Keep the caller's exact archive locals, including EBP.
            tag = f"{end:08X}"
            case = f"    case 0x3{tag}ULL: goto cont_tail_{tag};\n"
            tail = (f"    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{tag}ULL);\n"
                    f"cont_tail_{tag}: ;\n"
                    f"    sub_{tag}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{tag} */")
            if body.count(case) != 1 or body.count(tail) != 1:
                raise ValueError(f"Native CRT jump fallthrough changed at {start:#x}")
            projected = body.replace(case, "").replace(tail, "")
        else:
            projected = source_alias(start, instructions)
            if projected is None:
                continue
            projected = continuation_site_spelling(native_view(projected, f"sub_{start:08X}"))
        live_tail_sites = {int(tag, 16) for tag in _SAVED_TAIL_SITE.findall(projected)}
        if live_switches:
            # External switch arms remain indirect tails. Only actual local
            # calls retain resume sites in this alias's reachable body.
            old_calls = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(body)}
            projected_calls = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(projected)}
            if (any(_computed_jump_arms(ins, projected) for ins in live_switches)
                    or projected_calls != old_calls & local
                    or _has_external_resume(projected) != _has_external_resume(body)):
                raise ValueError(f"Native alias switch ownership changed at {start:#x}")
        for pc, ins in archived_switches.items():
            if by_pc.get(pc) != ins or pc in live_tail_sites:
                raise ValueError(f"Native alias retains an unreachable switch at {pc:#x} in {start:#x}")
            _computed_jump_arms(ins, body)
        if skipped_calls:
            live_calls = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(projected)}
            if separate_cpp_frame and (live_calls != call_sites & local
                    or live_tail_sites != tail_sites
                    or _has_external_resume(projected) != _has_external_resume(body)):
                raise ValueError(f"Native adjacent C++ frame changed the active call scope at {start:#x}")
            if live_calls & skipped_calls or any(by_pc.get(pc) != valid_skipped_calls[pc] for pc in skipped_calls):
                raise ValueError(f"Native skipped call has no original owner at {start:#x}")
            if repeated_skipped_calls and (live_calls != call_sites - skipped_calls or live_tail_sites != tail_sites
                                           or (_has_external_resume(projected) and not _has_external_resume(body))):
                raise ValueError(f"Native retained call or tail changed at {start:#x}")
        if filter_calls and _SAVED_CALL_SITE.search(projected):
            raise ValueError(f"Native exception filter retains a call at {start:#x}")
        if dormant_calls:
            live_calls = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(projected)}
            if (live_calls != call_sites - dormant_calls or live_tail_sites != tail_sites - dormant_tails
                    or any(contract not in projected for _, contract in tail_contracts.values())
                    or _has_external_resume(projected) != _has_external_resume(body)):
                raise ValueError(f"Native legacy alias call ownership changed at {start:#x}")
        if dormant_tails:
            if live_tail_sites != tail_sites - dormant_tails:
                raise ValueError(f"Native legacy alias tail changed at {start:#x}")
            missing_edges = []
            for pc in dormant_tails - archived_switches.keys():
                ins = by_pc.get(pc)
                tag = f"{pc:08X}"
                if pc == end:
                    # The linear lift can name the next entry after a RET
                    # even when the intervening bytes end in an incomplete
                    # instruction. The reachable alias has already returned.
                    dead_return_boundary = (
                        returning_alias and not live_end and instructions[-1].end_address <= end
                        and end in batch.func_db
                        and body.count(f"sub_{tag}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{tag} */") == 1
                    )
                    target = end if (dead_return_boundary or any(candidate.end_address == end for candidate in original)) else None
                else:
                    target = ins.jump_target if ins and ins.is_branch else None
                if (target is None or
                        f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{tag}ULL);\n"
                        f"cont_tail_{tag}: ;\n    sub_{target:08X}();" not in body):
                    missing_edges.append(f"Native legacy alias tail has no original edge at {pc:#x} in {start:#x}")
            if missing_edges:
                alias_issues.extend(missing_edges)
                continue
        original_locals = _FRAME_LOCAL.findall(body)
        live_locals = _FRAME_LOCAL.findall(projected)
        original_names = tuple(name for name, _, _ in original_locals)
        live_names = {name for name, _, _ in live_locals}
        if (not original_names or any(name != ref or name != size for name, ref, size in original_locals)
                or len(set(original_names)) != len(original_names)
                or [row for row in original_locals if row[0] in live_names] != live_locals
                or f"_cont_locals, {len(original_names)});" not in body):
            raise ValueError(f"Native legacy alias frame changed at {start:#x}")
        dormant_divides = set()
        for pc, ins in by_pc.items():
            if pc in local or ins.mnemonic not in _DIVIDE_OPS:
                continue
            tag = f"{pc:08X}"
            site = f"case 0x1{tag}ULL: goto cont_call_{tag};"
            if closed_filter:
                dormant_divides.update(_divide_archive_fields(pc))
                continue
            if site not in body or site in projected:
                continue
            if reachable_divides.get(pc) == ins:
                dormant_divides.update(_divide_archive_fields(pc))
            elif any(first <= pc and ins.end_address <= last for first, last in jump_skips):
                # The linear lift archived a divide on the skipped side
                # of a proven transfer. Check its old recovery table.
                selected = _divide_recovery_entries(body, pc)
                if not set(selected) <= by_pc.keys():
                    raise ValueError(f"Native skipped divide recovery range changed at {pc:#x}")
                dormant_divides.update(_divide_archive_fields(pc))
        unknown = []
        for name in sorted(set(original_names) - live_names - {"_flags", "_fa", "_fb", "_fas", "_fbs", "_cf"}):
            if name == "ebp" and body.count("ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */") == 1:
                # The linear lift may introduce EBP solely to publish an unreachable tail.
                dead_publication = ((returning_alias or dormant_tails or dormant_divides or repeated_skipped_calls)
                                    and not re.search(r"\bebp\b", projected)
                                    and "ebp" not in translator._find_used_registers(instructions)
                                    and not any({"bp", "ebp"}.intersection(ins.regs_written) for ins in instructions))
                if closed_filter or dead_publication:
                    continue
            if name in dormant_divides and f"uint32_t {name} = 0;" in body:
                continue
            match = _LEGACY_INACTIVE_LOCAL.fullmatch(name)
            pc = int(match[1], 16) if match else 0
            if pc in archived_switches and name == f"_cont_target_{pc:08X}" and f"uint32_t {name} = 0;" in body:
                continue
            if (pc in local or pc not in by_pc or not by_pc[pc].is_call or by_pc[pc].call_target is not None
                    or f"uint32_t {name} = 0;" not in body):
                unknown.append(name)
        if unknown:
            alias_issues.append(f"Native legacy alias local remains active at {start:#x}: {', '.join(unknown)}")
            continue
        if repeated_skipped_calls and external_resumes is not None and _has_external_resume(body):
            # The C bridge derives this archive permission from its EBP
            # field. The field can be inactive in the reachable Win64 code.
            external_resumes.add(start)
        if archived_polls is not None and start in runtime_entries:
            # A linear alias can name a poll from a later block that branches
            # back into the real alias. Keep the old resume target without
            # polling anywhere on the alias's normal path.
            old_targets = {target for pc, target in old_edges if pc not in local and target in local}
            for target in old_targets - ordinary.keys():
                label = f"{target:08X}"
                before = f"    case 0x2{label}ULL: goto loc_{label};"
                after = f"    case 0xA{label}ULL: guest_cpu_yield(); goto loc_{label};"
                if before in body and after in body:
                    archived_polls.add((target, start))
        archived[start] = original_names
        bodies[start] = projected
    if alias_issues:
        raise ValueError("\n".join(alias_issues))
    return archived


def _shared_aligned_seh_return(rows, shared, pc, entries):
    # An aligned x86 frame restores ESP from EBX, unlinks FS:[0],
    # restores EBX from the caller stack, and returns from that stack.
    for encoding in ("8be3", "64890d00000000", "5b"):
        if shared.get(pc) != entries or rows[pc][0].bytes_hex != encoding:
            return False
        pc = rows[pc][0].end_address
    return shared.get(pc) == entries and rows[pc][0].mnemonic == "ret"


def _shared_stack_cleanup_return(rows, shared, pc, entries):
    if shared.get(pc) != entries:
        return False
    adjustment = rows[pc][0]
    if adjustment.mnemonic != "add" or len(adjustment.operands) != 2:
        return False
    destination, amount = adjustment.operands
    if not (destination.type == "reg" and destination.reg == "esp" and amount.type == "imm"
            and amount.imm > 0 and amount.imm % 4 == 0):
        return False
    following = adjustment.end_address
    return shared.get(following) == entries and rows[following][0].mnemonic == "ret"


def _detached_scope_polls(batch, start, instructions, normal, bodies, decoded, excess):
    """Recognize old parent annotations on reachable exception-scope loops."""
    body = bodies[start]
    if not excess or not _has_external_resume(body):
        return Counter()
    edges = set()
    filters = _seh_scope_targets(batch, start, instructions, normal)
    for handler in (*filters, *_cxx_scope_targets(batch, start, instructions, normal)):
        if handler not in bodies:
            continue
        code = decoded[handler] if decoded is not None else _decode_function(batch, handler)
        handler_body = bodies[handler]
        handler_polls = Counter(int(address, 16) for _, address in _PUBLISH_SITE.findall(handler_body))
        reachable = {ins.address for ins in code}
        for ins in code:
            target = ins.jump_target
            if (target not in excess or target in normal or ins.address in normal
                    or target > ins.address or target not in reachable or not handler_polls[target]):
                continue
            tag = f"{target:08X}"
            saved = f"case 0x2{tag}ULL: goto loc_{tag};"
            interrupted = f"case 0xA{tag}ULL: guest_cpu_yield(); goto loc_{tag};"
            if all(saved in text and interrupted in text for text in (body, handler_body)):
                edges.add((ins.address, target))
    return Counter(target for _, target in edges)


def _share_forwarded_frame_reads(translator, instructions, rows, owner, shared, conflicts):
    """Share an already-approved frame reload only across equivalent entries."""
    variants = {pc: {**dict.fromkeys(shared.get(pc, (owner[pc],)), rows[pc][0]), **alternatives}
                for pc, alternatives in conflicts.items()}
    entries = set().union(*(versions.keys() for versions in variants.values()))
    positions = {entry: {ins.address: i for i, ins in enumerate(instructions[entry])} for entry in entries}
    branch_targets = {entry: {ins.jump_target for ins in instructions[entry] if ins.is_branch}
                      for entry in entries}
    for entry in sorted(entries):
        code = instructions[entry]
        for i in range(len(code) - 7):
            window = code[i:i + 8]
            matched = _forwarded_frame_address_pair(window)
            if matched is None:
                continue
            original, _, replacements = matched
            pcs = {ins.address for ins in original}
            if not pcs <= conflicts.keys() or any(
                    lowered not in variants[old.address].values()
                    or any(ins not in (old, lowered) for ins in variants[old.address].values())
                    for old, lowered in zip(original, replacements)):
                continue
            owners = set().union(*(variants[pc].keys() for pc in pcs))
            interior = {ins.address for ins in window[1:]}
            if any(first.end_address != second.address for first, second in pairwise(window)) or any(
                    None in branch_targets[fn] or interior & branch_targets[fn] for fn in owners):
                continue
            expected = [(ins,) for ins in window[:-2]]
            expected.extend(zip(original, replacements))
            first_pc = window[0].address
            for fn in owners:
                start = positions[fn].get(first_pc)
                if start is None:
                    break
                other = instructions[fn][start:start + len(window)]
                if len(other) != len(window) or any(ins not in forms for ins, forms in zip(other, expected)):
                    break
            else:
                for lowered in replacements:
                    pc = lowered.address
                    row, = translator.disasm._cs.disasm(bytes.fromhex(lowered.bytes_hex), pc)
                    rows[pc] = lowered, row
                    shared[pc] = set(variants[pc])
                    del conflicts[pc]


def _decode(batch, bodies, decoded, terminal_cells):
    translator = batch.translator
    rows, owner, polls, scopes, computed = {}, {}, {}, {}, {}
    shared = {}
    control_flow_issues = []
    conflicting_entries = defaultdict(dict)
    instructions_by_entry = {}
    for start, body in bodies.items():
        instructions = decoded[start] if decoded is not None else _decode_function(batch, start, terminal_cells)
        instructions_by_entry[start] = instructions
        for instruction in instructions:
            pc = instruction.address
            if pc in rows:
                if instruction != rows[pc][0]:
                    conflicting_entries[pc][start] = instruction
                else:
                    shared.setdefault(pc, {owner[pc]}).add(start)
                continue
            row, = translator.disasm._cs.disasm(bytes.fromhex(instruction.bytes_hex), pc)
            rows[pc] = instruction, row
            owner[pc] = start

        published = Counter(int(address, 16) for _, address in _PUBLISH_SITE.findall(body))
        local = {i.address for i in instructions}
        scopes[start] = local
        back_edges = {(i.address, i.jump_target): f"{i.address:08X}" for i in instructions
                      if i.jump_target in local and i.jump_target <= i.address}
        for instruction in instructions:
            if instruction.mnemonic != "jmp" or instruction.jump_target is not None:
                continue
            pc = instruction.address
            targets = _computed_jump_arms(instruction, body)
            if missing_arms := set(targets) - local:
                addresses = ", ".join(hex(target) for target in sorted(missing_arms))
                control_flow_issues.append(f"Native computed arm missing from decoded scope at {pc:#x}: {addresses}")
            if computed.setdefault(pc, targets) != targets:
                control_flow_issues.append(f"Shared native jump targets differ at {pc:#x} in {start:#x}")
            back_edges.update({(pc, target): f"{pc:08X}_{target:08X}"
                               for target in targets if target <= pc})
        native_polls = Counter(target for _, target in back_edges)
        if published != native_polls:
            detached = _detached_scope_polls(batch, start, instructions, local, bodies, decoded, published - native_polls)
            published -= detached
        if published != native_polls:
            extra = ", ".join(f"{pc:#x} ({count})" for pc, count in (published - native_polls).items())
            missing = ", ".join(f"{pc:#x} ({count})" for pc, count in (native_polls - published).items())
            control_flow_issues.append(f"Native scheduler edges changed in {start:#x}: "
                                       f"extra source sites [{extra}], missing source sites [{missing}]")
        polls.update(back_edges)
    if conflicting_entries:
        _share_forwarded_frame_reads(translator, instructions_by_entry, rows, owner, shared, conflicting_entries)
    if conflicting_entries:
        reports = []
        for pc, alternatives in sorted(conflicting_entries.items()):
            original = f"{rows[pc][0].bytes_hex} in {list(map(hex, sorted(shared.get(pc, {owner[pc]}))))}"
            changed = ", ".join(f"{ins.bytes_hex} in {entry:#x}" for entry, ins in alternatives.items())
            reports.append(f"Conflicting native entries at {pc:#x}: {original}; {changed}")
        raise ValueError("\n".join(reports))
    if control_flow_issues:
        raise ValueError("\n".join(control_flow_issues))
    # Every physical instruction is emitted once. Logical frames can use
    # that instruction when they agree about its control transfer.
    if shared:
        boundary_issues = []
        for pc, after in pairwise(sorted(rows)):
            if rows[pc][0].end_address > after:
                left = sorted(shared.get(pc, (owner[pc],)))
                right = sorted(shared.get(after, (owner[after],)))
                a, b = rows[pc][0], rows[after][0]
                boundary_issues.append(f"Conflicting native instruction boundaries at {after:#x}: "
                                       f"{pc:#x} {a.bytes_hex} in {list(map(hex, left))} overlaps "
                                       f"{after:#x} {b.bytes_hex} in {list(map(hex, right))}")
        if boundary_issues:
            raise ValueError("\n".join(boundary_issues))
    epilogue = translator.lifter.SEH_EPILOG
    shared_epilogues = {
        pc: rows[pc][0].end_address for pc, entries in shared.items()
        if epilogue and rows[pc][0].is_call and rows[pc][0].call_target == epilogue
        and shared.get(rows[pc][0].end_address) == entries
        and rows[rows[pc][0].end_address][0].is_ret
        and all("RECOMP_TRACE_" not in bodies[fn] for fn in entries)
    }
    shared_issues = []
    for pc, entries in shared.items():
        ins, row = rows[pc]
        if pc in shared_epilogues or pc in shared_epilogues.values():
            continue
        if _absolute_call_cell(ins) in terminal_cells:
            continue
        next_entries = shared.get(ins.end_address, set())
        fallthrough = entries <= next_entries
        ordinary = ins.mnemonic in (_INTEGER | {"push", "pop"}) - _DIVIDE_OPS - {"leave", "cld", "std"}
        writes_bp = bool({"ebp", "bp"}.intersection(ins.regs_written))
        if ordinary and not writes_bp and pc not in bodies and next_entries == entries:
            continue
        if any("RECOMP_TRACE_" in bodies[fn] for fn in entries):
            raise ValueError(f"Native shared instruction needs an entry-specific trace at {pc:#x}")
        if ins.is_ret or (ins.is_call and (fallthrough or
                                         ins.call_target is not None and ins.end_address in bodies)):
            continue
        if ins.bytes_hex == "cc" and not next_entries:
            # The frame-exit audit must prove this last byte for every owner.
            continue
        # A computed transfer with no local arms still uses each owner's
        # validated tail record through the common indirect-exit dispatcher.
        if pc in computed and all(set(computed[pc]) <= scopes[fn] for fn in entries):
            continue
        adjacent_branch = ins.is_cond_jump and ins.end_address in bodies
        if ins.is_branch and ins.jump_target is not None and (ins.is_jump or fallthrough or adjacent_branch):
            if ins.jump_target in bodies or all(ins.jump_target in scopes[fn] for fn in entries):
                continue
            raise ValueError(f"Native shared branch needs its logical entry at {pc:#x}")
        if (next_entries == entries and ins.mnemonic in _CMOV32 and pc not in bodies
                and not {"esp", "ebp"}.intersection(ins.regs_written)):
            # A register-only conditional move uses the flags of whichever
            # frame reached it and falls through in exactly the same scopes.
            _validate_ordinary_instruction(ins, row)
            continue
        if next_entries == entries and (ins.mnemonic, ins.bytes_hex) in (("pushal", "60"), ("popal", "61")):
            # Both frames take the same physical stack accesses. Each owner
            # still supplies its own EBP and continuation metadata below.
            continue
        if fallthrough:
            # EBP uses the same hardware register on every path. Frame
            # publication and archived EBP are validated after decoding.
            following = rows[ins.end_address][0]
            rebases_stack = (writes_bp and ins.mnemonic == "pop" and following.mnemonic == "mov"
                             and {"esp", "sp"}.intersection(following.regs_written))
            if (ordinary and not rebases_stack or ins.mnemonic in _PREFETCH_HINTS
                    or ins.mnemonic in _DIVIDE_OPS or ins.mnemonic in ("cld", "std")
                    or ins.mnemonic in _REPEAT_STRING or ins.mnemonic in _REPEAT_COMPARE):
                continue
            try:
                if _single_string(row) or _x87_form(row) or _mmx_form(row) is not None:
                    continue
            except ValueError as error:
                shared_issues.append(f"{error}: owners {list(map(hex, sorted(entries)))}")
                continue
        if (ins.mnemonic in _ADJACENT_SEQUENTIAL and ins.end_address in bodies
                and not {"ebp", "bp"}.intersection(ins.regs_written)):
            continue
        restores_bp = ((ins.mnemonic, ins.op_str) == ("pop", "ebp") or ins.bytes_hex == "c9")
        if restores_bp and fallthrough:
            if rows[ins.end_address][0].is_ret:
                continue
            if next_entries == entries and (
                    _shared_aligned_seh_return(rows, shared, ins.end_address, entries)
                    or _shared_stack_cleanup_return(rows, shared, ins.end_address, entries)):
                continue
        shared_issues.append(f"Overlapping native entries at {pc:#x}: {ins.bytes_hex} {ins.mnemonic} {ins.op_str}"
                             f" in {list(map(hex, sorted(entries)))}, following owners {list(map(hex, sorted(next_entries)))}")
    if shared_issues:
        raise ValueError("\n".join(shared_issues))
    return rows, owner, polls, scopes, shared, computed


def _tail_edges(rows, owner, scopes, bodies, shared):
    tails, tail_sources = {}, defaultdict(set)
    for pc, (ins, _) in rows.items():
        if not ins.is_branch or ins.jump_target is None:
            continue
        origins = shared.get(pc, (owner[pc],))
        outside = {fn for fn in origins if ins.jump_target not in scopes[fn]}
        if outside:
            tails[pc] = ins.jump_target
            tail_sources[pc] = outside
    adjacent_tails = {}
    for function, scope in scopes.items():
        pc = max(scope)
        ins, _ = rows[pc]
        after = ins.end_address
        direct_call = ins.is_call and ins.call_target is not None
        alternate_edge = direct_call or ins.is_cond_jump
        if ((ins.mnemonic not in _ADJACENT_SEQUENTIAL and not alternate_edge) or after not in bodies
                or after in scope):
            continue
        address = f"{after:08X}"
        site = f"0x3{address}ULL"
        body = bodies[function]
        tail = (f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, {site});\n"
                f"cont_tail_{address}: ;\n"
                f"    sub_{address}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{address} */")
        if f"case {site}: goto cont_tail_{address};" not in body or tail not in body:
            continue
        if direct_call:
            tag = f"{pc:08X}"
            returned = (f"cont_call_{tag}: ;\n"
                        f"    RECOMP_ABI_CALL(0x{ins.call_target:08X}u, sub_{ins.call_target:08X});"
                        f" /* call 0x{ins.call_target:08X} */\n"
                        f"    recomp_cont_site(&_cont_frame, 0);\n\n    {tail}")
            if f"case 0x1{tag}ULL: goto cont_call_{tag};" not in body or returned not in body:
                continue
        if alternate_edge:
            if after in adjacent_tails and adjacent_tails[after] != function:
                raise ValueError(f"Native adjacent tail needs a distinct caller at {after:#x}")
            adjacent_tails[after] = function
        else:
            tails[pc] = after
            tail_sources[pc].add(function)
    for pc, entries in shared.items():
        ins, _ = rows[pc]
        alternate_edge = ins.is_cond_jump or (ins.is_call and ins.call_target is not None)
        if ins.mnemonic not in _ADJACENT_SEQUENTIAL and not alternate_edge:
            continue
        outside = {fn for fn in entries if ins.end_address not in scopes[fn]}
        if outside:
            bound = ({adjacent_tails.get(ins.end_address)} if alternate_edge else tail_sources.get(pc))
            if bound != outside:
                raise ValueError(f"Native shared fallthrough has no matching C tail at {pc:#x}")
    return tails, adjacent_tails, tail_sources


def _trace_points(batch, bodies, rows, scopes, tails):
    """Keep the lifter's entry, stack and exit diagnostics at their original edges."""
    pattern = re.compile(r'RECOMP_TRACE_(ENTER|EXIT|ESP)\("(\w+)", (0x[0-9A-F]{8}|"[^"\n]+")\);')
    entries, before, after, events = {}, {}, {}, []
    for function, body in sorted(bodies.items()):
        if "RECOMP_TRACE_" not in body:
            continue
        traces = pattern.findall(body)
        if not traces or len(traces) != body.count("RECOMP_TRACE_"):
            raise ValueError(f"Native trace syntax changed at {function:#x}")
        kind, name, code = traces[0]
        if kind != "ENTER" or code != f"0x{function:08X}" or any(t[1] != name for t in traces):
            raise ValueError(f"Native trace entry changed at {function:#x}")
        expected = [(kind, name, code)]

        def add(points, pc, category, label=None):
            if pc in points:
                raise ValueError(f"Overlapping native trace points at {pc:#x}")
            events.append((function, pc, category, name, label))
            points[pc] = len(events)
            expected.append((category, name, code if label is None else f'"{label}"'))

        events.append((function, function, "ENTER", name, None))
        entries[function] = len(events)
        translator = batch.translator
        end = batch.func_db[function]["end"]
        raw = translator._read_func_bytes(function, end)
        # The C lifter annotates returns in its linear sweep as well. A RET
        # outside the decoded CFG has no native execution edge to instrument.
        dead_returns = {ins.address for ins in translator.disasm.disassemble_function(raw, function, end)
                        if ins.is_ret} - scopes[function]
        for pc in sorted(scopes[function] | dead_returns):
            if pc in dead_returns:
                expected.append(("EXIT", name, code))
                continue
            ins, _ = rows[pc]
            if ins.is_ret:
                add(before, pc, "EXIT")
            elif ins.mnemonic == "pop" and ins.operands[0].type == "reg":
                add(before, pc, "ESP", f"pop {ins.operands[0].reg}")
            elif pc in tails and ins.is_jump:
                add(before, pc, "ESP", f"tail 0x{tails[pc]:08X}")
            elif ins.is_call and ins.call_target is not None:
                add(after, ins.end_address, "ESP", f"after call 0x{ins.call_target:08X}")
        if traces != expected:
            raise ValueError(f"Native trace points changed at {function:#x}")
    return entries, before, after, events


def _debug_services(batch, bodies, rows, scopes, computed):
    """Keep the diagnostic service and skip only its proven slide byte."""
    calls, slides = set(), set()
    call_slides = defaultdict(set)
    entries = set(bodies) | {target for targets in computed.values() for target in targets}
    targets = entries | {ins.jump_target for ins, _ in rows.values()} | {ins.call_target for ins, _ in rows.values()}
    skipped = re.compile(r"(?m)^loc_([0-9A-F]{8}): ;\n(?:    cpu_resume_\1: ;\n)?"
                         r"    /\* int3: debug-trap slide byte, stepped over \*/$")
    for function, body in bodies.items():
        if "recomp_debug_service(" not in body and "/* int3:" not in body:
            continue
        instructions = [rows[pc][0] for pc in sorted(scopes[function])]
        proved = batch.translator._debug_slide_int3s(instructions, extra_entry_targets=entries)
        pairs = {ins.address: ins.end_address for ins in instructions if ins.end_address in proved}
        if len(pairs) != body.count("recomp_debug_service(eax, ecx); /* int 0x2d */"):
            raise ValueError(f"Native debug service changed at {function:#x}")
        calls.update(pairs)
        slides.update(pairs.values())
        ignored = {int(label, 16) for label in skipped.findall(body)} - targets
        # Reuse the release lifter's no-op only for a conditional assertion
        # that steps over this single byte. Preserve separate trap entries.
        for guard, trap in pairwise(instructions):
            if trap.address not in ignored or trap.bytes_hex != "cc" or guard.end_address != trap.address:
                continue
            if (guard.mnemonic in _CONDITION_CODES and guard.jump_target in scopes[function]
                    and guard.jump_target >= trap.end_address):
                slides.add(trap.address)
            # The old lifter also steps over certain post-call trap bytes in
            # CRT handlers. Require the same saved call and following code.
            if guard.is_call and trap.end_address in scopes[function] and _saved_call_body(body, guard):
                call_slides[trap.address].add(function)
        # A diagnostic can clean up its own arguments before the original
        # breakpoint byte. The C lifetime then continues in the same frame.
        marker = "/* int3: debug-trap slide byte, stepped over */"
        if body.count(marker) == sum(ins.mnemonic == "int3" for ins in instructions) == 1:
            for call, cleanup, trap in zip(instructions, instructions[1:], instructions[2:]):
                if (trap.bytes_hex != "cc" or trap.address in targets or trap.end_address not in scopes[function]
                        or not call.is_call or call.end_address != cleanup.address
                        or cleanup.end_address != trap.address or cleanup.mnemonic != "add"):
                    continue
                target, count = cleanup.operands
                if (target.type == "reg" and target.reg == "esp" and count.type == "imm" and count.imm > 0
                        and (boundary := _saved_call_body(body, call))):
                    prefix = f"\n    recomp_cont_site(&_cont_frame, 0);\n\nloc_{cleanup.address:08X}: ;\n"
                    if body.startswith(prefix, boundary.end()) and marker in body[
                            boundary.end() + len(prefix):].split("\nloc_", 1)[0]:
                        call_slides[trap.address].add(function)
    slides.update(pc for pc, entries in call_slides.items()
                  if all(fn in entries for fn, scope in scopes.items() if pc in scope))
    return calls, slides


def _implicit_debug_returns(bodies, rows, scopes, shared, computed):
    """Find an original C frame exit after a final, unaddressed breakpoint byte."""
    from tools.recomp.translator import FP_STACK_UNDEFS

    targets = set(bodies) | {i.jump_target for i, _ in rows.values()} | {i.call_target for i, _ in rows.values()} | {
        target for arms in computed.values() for target in arms}
    endings = defaultdict(set)
    for function, scope in scopes.items():
        trap = rows[max(scope)][0]
        if (trap.bytes_hex != "cc" or trap.address in targets
                or "RECOMP_TRACE_" in bodies[function]):
            continue
        call = rows[max(scope - {trap.address}, default=trap.address)][0]
        if not call.is_call or call.call_target is None or call.end_address != trap.address:
            continue
        body = bodies[function]
        boundary = _saved_call_body(body, call)
        tag = f"{trap.address:08X}"
        labels = ["    (void)0;"]
        if f"case 0x{tag}u: recomp_cont_site(&_cont_frame, 0); goto cpu_resume_{tag};" in body:
            labels.append(f"    cpu_resume_{tag}: ;")
        epilogue = (f"\n    recomp_cont_site(&_cont_frame, 0);\n\nloc_{tag}: ;\n"
                    "{label}\n    /* int3: debug-trap slide byte, stepped over */\n\n"
                    "    recomp_cont_leave(&_cont_frame);\n}")
        if boundary:
            tail = "\n".join(line for line in body[boundary.end():].splitlines() if line not in FP_STACK_UNDEFS)
            if any(tail.rstrip() == epilogue.replace("{label}", label) for label in labels):
                endings[trap.address].add(function)
    return {pc for pc, owners in endings.items() if owners == shared.get(pc, owners)}


def _shared_seh_return(start, parent, handler, rows, scopes, shared, epilogue):
    """Follow a detached return through the parent's original CRT cleanup."""
    pc = start
    while pc in scopes[handler]:
        ins, _ = rows[pc]
        if ins.is_call and ins.call_target == epilogue:
            ret = ins.end_address
            if (shared.get(pc) == shared.get(ret) == {parent, handler}
                    and rows[ret][0].is_ret):
                return rows[ret][0]
            return None
        if (ins.mnemonic not in ("mov", "xor", "or", "and", "add", "sub", "cmp", "test", "nop")
                or {"esp", "ebp", "sp", "bp"}.intersection(ins.regs_written)
                or any(arg.mem_seg for arg in ins.operands if arg.type == "mem")):
            return None
        pc = ins.end_address
    return None


_SAVED_CALL_SITE = re.compile(r"(?m)^    case 0x1([0-9A-F]{8})ULL: goto cont_call_\1;$")
_SAVED_TAIL_SITE = re.compile(r"(?m)^    case 0x3([0-9A-F]{8})ULL: goto cont_tail_\1;$")


def _crt_jump_kind(lifter, ins):
    if not ins.is_call or not ins.call_target:
        return 0
    if ins.call_target == getattr(lifter, "SETJMP_FN", None):
        return 4
    if ins.call_target == getattr(lifter, "LONGJMP_FN", None):
        return 1
    return 0


def _crt_jump_boundary(ins, kind):
    tag = f"{ins.address:08X}"
    buf = f"_cont_{'jump' if kind == 4 else 'longjmp'}_buffer_{tag}"
    if kind == 4:
        label = f"cont_jump_after_{tag}"
        statement = (f"    {buf} = MEM32(esp);\n"
                     f"    recomp_cont_jump_bind(&_cont_frame, {buf}, 0x4{tag}ULL);\n"
                     f"    {{ int _sjv = setjmp(*recomp_setjmp_slot({buf}));"
                     " if (_sjv) { recomp_cont_jump_return(&_cont_frame); ebp = g_seh_ebp; eax = (uint32_t)_sjv; }"
                     f" else {{ PUSH32(esp, 0x{ins.end_address:08X}u); sub_{ins.call_target:08X}(); }} }}"
                     f" /* setjmp 0x{ins.call_target:08X} */\n{label}: ;")
        return (buf,), statement
    value = f"_cont_longjmp_value_{tag}"
    label = f"cont_longjmp_{tag}"
    statement = (f"    {buf} = MEM32(esp); {value} = MEM32(esp + 4);\n"
                 f"    recomp_cont_site(&_cont_frame, 0x1{tag}ULL);\n{label}: ;\n"
                 f"    if (!recomp_guest_longjmp({buf}, {value})) recomp_cont_invalid();")
    return (buf, value), statement


def _saved_call_body(body, instruction):
    """Match the original archived CALL and the PC pushed before suspension."""
    pc = instruction.address
    after = instruction.end_address
    tag = f"{pc:08X}"
    pushed = f"PUSH32(esp, 0x{after:08X}u);"
    boundary = (f"\n    recomp_cont_site(&_cont_frame, 0x1{tag}ULL);\n"
                f"cont_call_{tag}: ;\n")
    if instruction.call_target is not None:
        target = instruction.call_target
        call = rf"RECOMP_ABI_CALL\(0x{target:08X}u, \w+\); /\* call 0x{target:08X} \*/"
    else:
        from tools.recomp.lifter import _fmt_operand_read
        operand, = instruction.operands
        pushed = f"{{ _cont_target_{tag} = {_fmt_operand_read(operand)}; {pushed}"
        call = rf"RECOMP_ICALL_SAFE_AT(?:_CC)?\(_cont_target_{tag}, _cont_esp_{tag}, 0x{tag}u\);"
    return re.search(re.escape(f"    {pushed}" + boundary + "    ") + call, body)


def _saved_call_returns(body, instruction, exit_ins, epilogue):
    saved_call = _saved_call_body(body, instruction)
    if not saved_call:
        return False
    tail = "\n    recomp_cont_site(&_cont_frame, 0);\n"
    if instruction.call_target == epilogue:
        tail += "    ebp = g_seh_ebp; /* read back frame from SEH helper */\n"
    tail += f"\nloc_{instruction.end_address:08X}: ;"
    pop_size = 4 + (exit_ins.operands[0].imm if exit_ins.operands else 0)
    exact_return = (f"loc_{exit_ins.address:08X}: ;\n"
                    f"    esp += {pop_size}; recomp_cont_leave(&_cont_frame); return;")
    return body.startswith(tail, saved_call.end()) and exact_return in body


def _extend_seh_resume_scopes(batch, roots, bodies, decoded, terminal_cells):
    """Compile post-call paths of legacy SEH frames from the same physical code."""
    expanded = decoded.copy()
    archived_argument_owners = {}
    translator = batch.translator
    for parent, original in decoded.items():
        normal = {ins.address for ins in original}
        peers = _seh_scope_targets(batch, parent, original, normal)
        if not peers or not roots.issuperset(peers):
            continue
        filter_entry, handler = peers
        family = (parent, filter_entry, handler)
        for function in (parent, filter_entry):
            code = {ins.address: ins for ins in expanded[function]}
            saved = {int(site, 16) for site in _SAVED_CALL_SITE.findall(bodies[function])}
            missing = saved - code.keys()
            if not missing:
                continue
            related = {ins.address: (ins, other) for other in family if other != function
                       for ins in decoded[other]}
            seeds = set()
            for pc in sorted(missing & related.keys()):
                instruction, other = related[pc]
                if not instruction.is_call:
                    continue
                if not (_saved_call_body(bodies[function], instruction)
                        and _saved_call_body(bodies[other], instruction)):
                    raise ValueError(f"Saved native SEH call changed at {pc:#x} in {function:#x}")
                seeds.add(pc)
                if instruction.call_target is None:
                    # A saved call can resume a frameless filter whose normal
                    # entry never executes these pushes. The handler's CFG
                    # has the original predecessor instructions.
                    archived_argument_owners[function, pc] = other
            if not seeds:
                continue
            end = batch.func_db[function]["end"]
            raw = translator._read_func_bytes(function, end)
            if not raw or any(not function < pc < end for pc in seeds):
                raise ValueError(f"Saved native SEH call outside {function:#x}")
            suffix = translator.disasm.disassemble_cfg(
                raw, function, end, sorted(seeds), stop_addresses=code.keys(),
                stop_after=lambda ins: (_absolute_call_cell(ins) in terminal_cells or
                                        _crt_jump_kind(translator.lifter, ins) == 1))
            for instruction in suffix:
                pc = instruction.address
                if pc not in related or instruction != related[pc][0]:
                    raise ValueError(f"Saved native SEH code disagrees at {pc:#x} in {function:#x}")
                code[pc] = instruction
            if seeds - code.keys():
                raise ValueError(f"Saved native SEH call has no continuation in {function:#x}")
            expanded[function] = [code[pc] for pc in sorted(code)]
    return expanded, archived_argument_owners


def _saved_call_aliases(batch, host_entries, bodies, rows, owner, scopes, shared, detached_indirect=None):
    # The linear C translation can list the handler under both the original
    # parent and its filter. Keep those identities when restoring a call.
    aliases = defaultdict(set)
    detached_indirect = detached_indirect or {}
    shared_entries = set().union(*shared.values())
    epilogue = batch.translator.lifter.SEH_EPILOG
    detached = {}
    for parent in shared_entries:
        normal = scopes[parent]
        code = [rows[pc][0] for pc in sorted(normal)]
        targets = _seh_scope_targets(batch, parent, code, normal)
        if not targets or targets[1] not in host_entries:
            continue
        filter_entry, handler = targets
        for entry in {parent, filter_entry} & bodies.keys():
            if entry in detached:
                raise ValueError(f"Native detached scope owner is ambiguous at {entry:#x}")
            detached[entry] = parent, handler

    entries = host_entries | shared_entries | detached.keys()
    for function in sorted(entries):
        sites = {int(suffix, 16) for suffix in _SAVED_CALL_SITE.findall(bodies[function])} - scopes[function]
        for pc in sorted(sites):
            if pc not in rows:
                continue
            ins, _ = rows[pc]
            if ins.call_target is None:
                continue
            after = ins.end_address
            handler = owner.get(pc)
            if function in detached:
                parent, handler = detached[function]
                if pc not in scopes[handler] or after not in scopes[handler]:
                    continue
                next_pc = pc if ins.call_target == epilogue else after
                exit_ins = _shared_seh_return(next_pc, parent, handler, rows, scopes, shared, epilogue)
            else:
                if function not in host_entries or handler not in host_entries or owner.get(after) != handler:
                    continue
                exit_ins = rows[after][0]
                if not exit_ins.is_ret:
                    continue
            if not exit_ins or not function < pc < exit_ins.end_address <= batch.func_db[function]["end"]:
                continue

            sequence = bytearray()
            cursor = pc
            while cursor <= exit_ins.address:
                decoded = rows[cursor][0]
                sequence.extend(bytes.fromhex(decoded.bytes_hex))
                cursor = decoded.end_address
            if batch.translator._read_func_bytes(pc, exit_ins.end_address) != sequence:
                continue

            if all(_saved_call_returns(bodies[entry], ins, exit_ins, epilogue) for entry in (function, handler)):
                aliases[function].add(pc)
    for function in shared_entries | detached.keys():
        saved_sites = {int(suffix, 16) for suffix in _SAVED_CALL_SITE.findall(bodies[function])}
        missing = saved_sites - scopes[function] - aliases.get(function, set())
        missing -= detached_indirect.get(function, {}).keys()
        if missing:
            code = [rows[pc][0] for pc in sorted(scopes[function])]
            missing -= _detached_call_sites(batch, function, code, bodies[function], cxx_only=True)
        if missing:
            raise ValueError(f"Shared native entry lost saved call at {min(missing):#x} in {function:#x}")
    return aliases


def _single_string(row):
    form = _SINGLE_STRING_OPCODES.get(row.opcode[0])
    if form is not None and row.mnemonic not in _REPEAT_STRING:
        width, copies = form
        return (2 if width == 4 and row.prefix[2] == 0x66 else width), copies
    return None


def _mmx_form(row):
    opcode = row.mnemonic
    if opcode == "emms":
        return 0 if bytes(row.bytes) == b"\x0f\x77" else None
    if opcode not in _MMX_OPCODES:
        return None
    operands = row.operands
    count = 3 if opcode == "pshufw" else 2
    if len(operands) != count:
        return None
    dst, src = operands[:2]
    is_mm = lambda arg: arg.type == X86_OP_REG and row.reg_name(arg.reg) in _MMX_REGISTERS
    is_quad = lambda arg: arg.type == X86_OP_MEM and arg.size == 8
    is_xmm = lambda arg: arg.type == X86_OP_REG and arg.size == 16 and row.reg_name(arg.reg).startswith("xmm")
    if opcode == "cvtpi2ps":
        return 1 if is_xmm(dst) and is_mm(src) else None
    if opcode == "cvtps2pi":
        return 1 if is_mm(dst) and is_xmm(src) else None
    if opcode == "movd":
        is_word = lambda arg: arg.size == 4 and (arg.type == X86_OP_MEM or (
            arg.type == X86_OP_REG and row.reg_name(arg.reg) in _NATIVE_REGISTERS))
        return 1 if (is_mm(dst) and is_word(src) or is_mm(src) and is_word(dst)) else None
    if opcode in _MMX_SHIFTS and src.type == X86_OP_IMM:
        return 1 if is_mm(dst) else None
    if opcode == "pshufw" and operands[2].type != X86_OP_IMM:
        return None
    if opcode == "movntq":
        return 1 if is_quad(dst) and is_mm(src) else None
    if opcode == "movq" and is_quad(dst):
        return 1 if is_mm(src) else None
    memory = (src.type == X86_OP_MEM and src.size == (4 if opcode in _MMX_LOW_UNPACK else 8))
    return 1 if is_mm(dst) and (is_mm(src) or memory) else None


def _x87_form(row):
    if bytes(row.bytes) == b"\x9b":
        return "wait"
    if not 0xd8 <= row.opcode[0] <= 0xdf:
        return None
    # Some zero-operand instructions (for example FPATAN) expose their
    # second byte as part of the opcode in Capstone.
    modrm = row.bytes[1] if len(row.bytes) == 2 else row.modrm
    if modrm < 0xc0:
        if row.mnemonic in _X87_MEMORY:
            return "memory"
        if row.mnemonic == "fldcw":
            return "load_control"
        if row.mnemonic in ("fnstcw", "fnstsw"):
            return "control"
        if row.mnemonic in ("fnsave", "frstor") and row.addr_size == 4:
            return "legacy_save" if row.mnemonic == "fnsave" else "legacy_restore"
    elif len(row.bytes) == 2:
        if row.mnemonic in _X87_REGISTER:
            return "register"
        if bytes(row.bytes) == b"\xdb\xe3":
            return "reset"
        if bytes(row.bytes) in (b"\xdb\xe2", b"\xdf\xe0"):  # FNCLEX, FNSTSW AX
            return "control"
    raise ValueError(f"Unsupported native x87 form at {row.address:#x}: {row.mnemonic} {row.op_str}")


def _fp_resume_offset(depth, trace, recursive=False):
    end = _LOG_DIRECTION_AT if recursive else _CALL_RETURNS_AT + 16 * depth
    end += 28 if trace else 16
    return (end + 7) & ~7


def _fp_wait_label(pc):
    return f"native_fp_{pc:08X}"


def _legacy_fp_chunks(narrow):
    offset = 0
    for width, size, register in ((8, "QWORD", "r11"), (4, "DWORD", "r11d"), (2, "WORD", "r11w")):
        while offset + width <= (94 if narrow else 108):
            yield offset, size, register
            offset += width


def _legacy_fp_access(pc, offset):
    return f"native_x87_image_{pc:08X}_{offset}" if offset else f"native_access_{pc:08X}"


def _x87_reset_lines():
    return [" fninit", f" fnstenv [r14+{_FP_ENV_AT}]",
            f" mov WORD PTR [r14+{_RAW_CONTROL_AT}],037Fh",
            f" mov WORD PTR [r14+{_MMX_TAGS_AT}],0",
            f" mov QWORD PTR [r14+{_FP_ENTRY_META_AT}],0",
            f" mov QWORD PTR [r14+{_FP_ENTRY_META_AT + 8}],0", " mov r9,0100000000h",
            " mov r8d,0", f" mov DWORD PTR [r14+{_RESULT_FP_PRODUCER_AT}],0"]


def _legacy_fp_lines(pc, restoring, narrow, setup, operand, identity, *, host_xmm_live=False):
    op = int(narrow) | (2 if restoring else 0)
    lines = [f" fxsave [r14+{_FP_IMAGE_AT}]"]
    if not restoring:
        # FNSAVE is non-waiting. Capture the full tag word without leaving
        # the live x87 masked or resetting it before the guest store succeeds.
        lines += [f" fnstenv [r14+{_FP_LEGACY_IMAGE_AT}]",
                  f" fldenv [r14+{_FP_LEGACY_IMAGE_AT}]"]
    call = [" pushfq", " pop r11", f" mov r13d,{identity}", f" mov r10d,{op}",
            " call native_copy_x87_image", " push r11", " popfq"]
    if not restoring:
        lines.extend(call)
    if setup:
        lines.append(" " + setup)
    lines.append(f" lea r10,{operand[operand.index('['):]}")
    for offset, size, register in _legacy_fp_chunks(narrow):
        host = f"{size} PTR [r14+{_FP_LEGACY_IMAGE_AT + offset}]"
        guest = f"{size} PTR [r10+{offset}]"
        label = _legacy_fp_access(pc, offset)
        access = [f"PUBLIC {label}", f"{label} LABEL BYTE"] if offset else mark(pc)
        if restoring:
            lines += access + [f" mov {register},{guest}", f" mov {host},{register}"]
        else:
            lines += [f" mov {register},{host}"] + access + [f" mov {guest},{register}"]
    if not restoring:
        return lines + _x87_reset_lines()
    lines.extend(call)
    if host_xmm_live:
        lines.extend(_transfer_native_sse("rsp", "st", 16, first=_HOST_XMM_FIRST))
    lines += [f" fxrstor [r14+{_FP_IMAGE_AT}]"]
    if host_xmm_live:
        lines.extend(_transfer_native_sse("rsp", "ld", 16, first=_HOST_XMM_FIRST))
    lines += [f" fldenv [r14+{_FP_ENV_AT}]", f" mov r9,[r14+{_RESULT_FP_ADDRESS_AT}]"]
    return lines + [" mov r8d,0", f" mov DWORD PTR [r14+{_RESULT_FP_PRODUCER_AT}],0"]


def _fp_resume_label(pc):
    return f"native_fp_resume_{pc:08X}"


def _validate_ordinary_instruction(instruction, row):
    if instruction.mnemonic in _PREFETCH_HINTS or _x87_form(row) is not None or _mmx_form(row) is not None:
        return
    if _single_string(row) is not None:
        if row.addr_size != 4 or bytes(row.bytes[:-1]) not in (b"", b"\x66"):
            raise ValueError(f"Unsupported native string addressing at {row.address:#x}")
        return
    if encoding := _STACK_BANK_OPS.get(instruction.mnemonic):
        if instruction.bytes_hex != encoding:
            raise ValueError(f"Unsupported native register stack width at {row.address:#x}")
        return
    if instruction.mnemonic in _ATOMIC_COMPARE_EXCHANGE:
        destination, source = row.operands
        if (destination.type != X86_OP_MEM or destination.size != 4
                or source.type != X86_OP_REG or row.reg_name(source.reg) not in _NATIVE_REGISTERS
                or row.addr_size != 4 or destination.mem.segment):
            raise ValueError(f"Unsupported native compare-exchange at {row.address:#x}: {row.op_str}")
        return
    if instruction.mnemonic in _BIT_TEST:
        destination, source = row.operands
        if (destination.type not in (X86_OP_MEM, X86_OP_REG) or destination.size != 4 or
                row.addr_size != 4 or any(row.prefix) or
                not (source.type == X86_OP_REG and source.size == 4 and
                     row.reg_name(source.reg) in _FORWARD_REGS or
                     source.type == X86_OP_IMM and 0 <= source.imm < 32)):
            raise ValueError(f"Unsupported native bit test at {row.address:#x}: {row.op_str}")
        return
    if instruction.mnemonic not in _DIRECT and instruction.mnemonic not in ("push", "pop"):
        raise ValueError(f"Unsupported native instruction at {row.address:#x}: {instruction.mnemonic}")
    if instruction.mnemonic in _CMOV32 and (any(row.prefix) or len(row.bytes)!=3 or
            any(arg.type!=X86_OP_REG or arg.size!=4 for arg in row.operands)):
        raise ValueError(f"Unsupported native conditional move at {row.address:#x}: {row.op_str}")
    if flags := _STACK_FLAGS.get(instruction.mnemonic):
        if instruction.bytes_hex != flags[1]:
            raise ValueError(f"Unsupported native flag stack encoding at {row.address:#x}")
    if instruction.mnemonic == "cpuid" and instruction.bytes_hex != "0fa2":
        raise ValueError(f"Unsupported native CPUID encoding at {row.address:#x}")
    if instruction.mnemonic in ("int", "int3"):
        raise ValueError(f"Unpaired native debug instruction at {row.address:#x}")
    if instruction.mnemonic in ("rcl", "rcr", "rol"):
        count = row.operands[1]
        if count.type != X86_OP_IMM or count.imm != 1:
            raise ValueError(f"Unsupported native rotate count at {row.address:#x}")
    if instruction.mnemonic == "xlatb" and instruction.bytes_hex != "d7":
        raise ValueError(f"Unsupported native XLAT address at {row.address:#x}")
    if instruction.mnemonic in ("shld", "shrd"):
        if (len(row.operands) != 3 or any(arg.type != X86_OP_REG or arg.size != 4 for arg in row.operands[:2])
                or not (row.operands[2].type == X86_OP_IMM and 0 < row.operands[2].imm < 32
                        or row.operands[2].type == X86_OP_REG and row.reg_name(row.operands[2].reg) == "cl")):
            raise ValueError(f"Unsupported native double shift at {row.address:#x}")
    if instruction.mnemonic in _REPEAT_STRING and (row.addr_size != 4 or row.prefix[1] or row.prefix[0] != 0xf3):
        raise ValueError(f"Unsupported native repeat addressing at {row.address:#x}")
    if instruction.mnemonic in _REPEAT_COMPARE:
        width, equal, uses_esi = _REPEAT_COMPARE[instruction.mnemonic]
        prefix = bytes((0xf3 if equal else 0xf2,))
        narrow, wide = (0xa6, 0xa7) if uses_esi else (0xae, 0xaf)
        opcode = bytes((narrow,)) if width == 1 else bytes((wide,))
        if width == 2:
            opcode = b"\x66" + opcode
        encodings = {prefix + opcode}
        if width == 2:
            encodings.add(opcode[:1] + prefix + opcode[1:])
        if row.addr_size != 4 or bytes(row.bytes) not in encodings:
            raise ValueError(f"Unsupported native repeat compare addressing at {row.address:#x}")
    if any(row.reg_name(arg.reg) not in _NATIVE_REGISTERS
           for arg in row.operands if arg.type == X86_OP_REG):
        raise ValueError(f"Unsupported native register at {row.address:#x}: {row.op_str}")
    if instruction.mnemonic in ("push", "pop"):
        operand, = row.operands
        supported = (X86_OP_REG, X86_OP_MEM, X86_OP_IMM) if instruction.mnemonic == "push" else (X86_OP_REG, X86_OP_MEM)
        if row.prefix[2] or operand.size != 4 or operand.type not in supported:
            raise ValueError(f"Unsupported native stack operand at {row.address:#x}: {row.op_str}")
    # The CRT exchanges the saved return word with EAX. Emit the original
    # implicitly locked host operation on the mapped stack word.
    if instruction.mnemonic == "xchg" and instruction.bytes_hex != "870424":
        if any(arg.type != X86_OP_REG for arg in row.operands) or row.prefix[0]:
            raise ValueError(f"Unsupported native XCHG at {row.address:#x}: {row.op_str}")
    if instruction.mnemonic == "leave" and bytes(row.bytes) != b"\xc9":
        raise ValueError(f"Unsupported native stack width at {row.address:#x}")
    if instruction.mnemonic == "rdtsc" and bytes(row.bytes) != b"\x0f\x31":
        raise ValueError(f"Unsupported native time-stamp operation at {row.address:#x}")


def _method_slot(instruction):
    operand, = instruction.operands
    if (operand.type == "mem" and operand.mem_size == 4 and operand.mem_base
            and not (operand.mem_index or operand.mem_seg) and operand.mem_disp >= 0
            and operand.mem_disp % 4 == 0):
        return operand.mem_disp // 4
    return None


def _published_method_prefixes(batch, rows):
    from tools.recomp import config

    rdata = next((section for section in config._SECTIONS if section.name == ".rdata" and not section.is_code), None)
    if rdata is None:
        return {}
    tables = {table for ins, _ in rows.values()
              if (table := _published_method_table(ins, rdata)) is not None}
    end = rdata.va + min(rdata.raw_size, rdata.va_size)
    starts = sorted(batch.func_db)
    return {table: prefix for table in sorted(tables)
            if (prefix := _registered_pointer_prefix(batch.translator, table, end, starts, batch.func_db.keys()))}


def _published_methods_by_slot(prefixes, indexes, entries):
    methods = defaultdict(set)
    for targets in prefixes:
        for index in indexes:
            if index < len(targets) and targets[index] in entries:
                methods[index].add(targets[index])
    return methods


def _uses_member_receiver(call, previous):
    # VC6 thiscall loads a child pointer into ECX and the first word of
    # that object into the base register of the subsequent CALL operand.
    method = call.operands[0]
    table = previous.get(call.address)
    if not table or table.mnemonic != "mov" or len(table.operands) != 2:
        return False
    base, obj = table.operands
    if (base.type != "reg" or base.reg != method.mem_base or base.reg in ("ecx", "esp")
            or obj.type != "mem" or obj.mem_base != "ecx" or obj.mem_size != 4
            or obj.mem_index or obj.mem_disp or obj.mem_seg):
        return False
    receiver = previous.get(table.address)
    if not receiver or receiver.mnemonic != "mov" or len(receiver.operands) != 2:
        return False
    dest, member = receiver.operands
    return (dest.type == "reg" and dest.reg == "ecx" and member.type == "mem" and member.mem_size == 4
            and member.mem_base and member.mem_base not in ("ecx", "esp") and member.mem_disp > 0
            and not (member.mem_index or member.mem_seg))


def _linked_receiver_methods(rows, owner, shared, sites, inherited, prefixes, instructions):
    sites_by_owner = defaultdict(list)
    for pc in sites:
        if (slot := _method_slot(rows[pc][0])) is not None:
            for caller in shared.get(pc, (owner[pc],)):
                sites_by_owner[caller].append((pc, slot))
    targets = defaultdict(set)
    member_sites = {}
    for caller, calls in sites_by_owner.items():
        previous = {ins.end_address: ins for ins in instructions[caller]}
        for pc, slot in calls:
            if _uses_member_receiver(rows[pc][0], previous):
                member_sites[pc] = slot
    tables = tuple(prefixes)
    families = []
    for table, following in pairwise((*tables, 0)):
        # A recognized following object table bounds the current family's prefix.
        prefix = prefixes[table]
        family = prefix[:(following - table) // 4] if following else prefix
        families.append(family)
        for caller in set(family) & sites_by_owner.keys():
            for pc, slot in sites_by_owner[caller]:
                if slot < len(family) and family[slot] in inherited:
                    targets[pc].add(family[slot])
    # The enclosing method does not belong to its member's table. The same
    # published slot and the live target select the original method here.
    member_methods = _published_methods_by_slot(families, set(member_sites.values()), inherited)
    for pc, slot in member_sites.items():
        if methods := member_methods.get(slot):
            targets[pc].update(methods)
    return {pc: tuple(sorted(domain)) for pc, domain in sorted(targets.items())}


_CRT_BINARY_CLASS_DISPATCH = 0x23E2C1


def _crt_binary_class_targets(translator, pc, starts, entries):
    if pc != _CRT_BINARY_CLASS_DISPATCH:
        return None

    # The two atan2 entries put the same descriptor in EDX. The shared
    # classifier combines two bounded XLAT indices, then jumps via EDX+16.
    read = translator._read_func_bytes
    classifier = read(0x23E237, pc + 2)
    if (not classifier or
            sha256(classifier).hexdigest() != "312775cf0a32ec11dbf2948830570fc4a6a8bc7d324281e2f413cd95b58b9f5c"):
        return None
    if (read(0x2398CC, 0x2398E0) != bytes.fromhex("ba78485300e939660000ba78485300e9b4650000")
            or read(0x53446C, 0x53447C) != bytes.fromhex("080408080804080800040c0800040c08")
            or read(0x534878, 0x534888) != bytes.fromhex("056174616e3200000000000000021000")):
        return None
    table = _registered_pointer_prefix(translator, 0x534888, 0x5348C8, starts, entries)
    return table if len(table) == 16 else None


def _linked_computed_tails(batch, roots, runtime_entries, decoded, rows, owner, bodies, shared, computed,
                           frame_bases, plain_leaves, prefixes):
    from tools.recomp import config

    # The ordinary dispatch table must select the same native entry.
    registered = roots & set(runtime_entries)
    tail_entries = registered & (frame_bases.keys() | plain_leaves)
    sites = {pc for pc in computed if pc not in shared and owner[pc] in frame_bases
             and _exception_tail_statement(f"{pc:08X}") not in bodies[owner[pc]]}
    if not tail_entries or not sites:
        return {}

    translator = batch.translator
    starts = sorted(batch.func_db)
    entries = batch.func_db.keys()
    sections = config._SECTIONS
    offsets = {pc: slot for pc in sites if (slot := _method_slot(rows[pc][0])) is not None}
    methods = _published_methods_by_slot(prefixes.values(), set(offsets.values()), tail_entries)

    switches = {}
    for fn in {owner[pc] for pc in sites}:
        # The existing continuation arms distinguish local jumps from
        # dispatch, even when a registered target overlaps decoded code.
        switches.update(_external_switch_tables(translator, decoded[fn], starts, entries,
                                                include_remapped=True, require_external=False))
    linked = {}
    for pc in sorted(sites):
        crt_targets = _crt_binary_class_targets(translator, pc, starts, entries)
        if crt_targets is not None:
            candidates = tail_entries.intersection(crt_targets)
        else:
            targets = switches.get(pc)
            if targets is None:
                targets = _indexed_pointer_prefix(translator, rows[pc][0], sections, starts, entries)
            candidates = methods.get(offsets.get(pc), set()) | (tail_entries & set(targets))
        # Local jump arms keep their original owner. An external hit is
        # always guarded by the pointer that the original instruction read.
        if targets := candidates - set(computed[pc]) - {owner[pc]}:
            linked[pc] = tuple(sorted(targets))
    return linked


def _closed_edges(rows, owner, scopes, indirect, external_calls, terminal_calls, tails, roots, linked_sites,
                  computed, debug_sites=(), overlapping_rets=None, adjacent_tails=None, tail_sources=None,
                  implicit_returns=(), post_instruction_branches=None, movie_decode=False, computed_tails=None,
                  indexed_call_targets=None):
    """Track which hardware RET consumes each original CALL's stack word."""
    indexed_call_targets = indexed_call_targets or {}
    return_edges = defaultdict(set)
    shared_returns = {rows[pc][0].end_address for pc in linked_sites}
    shared_targets = set(indirect[min(linked_sites)]) if linked_sites else set()
    overlapping_rets = overlapping_rets or {}
    adjacent_tails = adjacent_tails or {}
    tail_sources = tail_sources or {}
    computed_tails = computed_tails or {}
    post_instruction_branches = post_instruction_branches or {}
    entries = {fn for fn, scope in scopes.items() if fn in scope}
    if (len(shared_returns) != len(linked_sites) or
            any(ins.is_call and pc not in linked_sites and ins.end_address in shared_returns
                for pc, (ins, _) in rows.items())):
        raise ValueError("Runtime calls need distinct native return addresses")
    if not shared_targets <= roots or not shared_targets <= entries:
        raise ValueError("Runtime calls need registered native entries")
    for pc, (inst, _) in rows.items():
        if inst.is_call and pc not in external_calls:
            targets = _call_targets(inst, indirect)
            if not targets or not all(target in entries for target in targets):
                raise ValueError(f"Open native call at {pc:#x}")
            for target in targets:
                return_edges[target].add(inst.end_address)
    for pc, targets in indexed_call_targets.items():
        for target in targets:
            return_edges[target].add(rows[pc][0].end_address)

    tail_graph = defaultdict(set)
    for pc, target in tails.items():
        if pc & _TAIL_RETURN or target not in entries:
            raise ValueError(f"Unsupported native tail destination at {pc:#x}")
        for source in tail_sources.get(pc, (owner[pc],)):
            tail_graph[source].add(target)
    for target, caller in adjacent_tails.items():
        tail_graph[caller].add(target)
    for pc, targets in computed_tails.items():
        if pc & _TAIL_RETURN or not set(targets) <= entries:
            raise ValueError(f"Unsupported computed tail destination at {pc:#x}")
        tail_graph[owner[pc]].update(targets)

    # A tail RET consumes the original CALL's stack word. Propagate that
    # return edge for instruction dataflow, while retaining each frame's
    # immediate caller for reconstruction of the existing archive.
    physical_returns = {fn: set(sites) for fn, sites in return_edges.items()}
    shared_return_leaves = set(shared_targets)
    exit_functions = set(roots)
    pending = deque(set(physical_returns) | exit_functions)
    while pending:
        source = pending.popleft()
        sites = physical_returns.get(source, ())
        for target in tail_graph[source]:
            target_sites = physical_returns.setdefault(target, set())
            reaches_host = source in exit_functions and target not in exit_functions
            reaches_shared = source in shared_return_leaves and target not in shared_return_leaves
            if reaches_host or reaches_shared or any(pc not in target_sites for pc in sites):
                if reaches_host:
                    exit_functions.add(target)
                if reaches_shared:
                    shared_return_leaves.add(target)
                target_sites.update(sites)
                pending.append(target)

    successors = {}
    edge_issues = []
    # The dataflow uses two shared nodes. Every registered runtime call can
    # reach the same target bank, and its return can continue at any call site.
    dispatch_call, dispatch_return = -1, -2
    if shared_returns:
        successors[dispatch_call] = tuple(sorted(shared_targets))
    for pc, (inst, row) in rows.items():
        function = owner[pc]
        fallthrough = inst.end_address
        adjacent = (inst.is_call or inst.is_cond_jump) and adjacent_tails.get(fallthrough) == function
        if (not inst.is_ret and not inst.is_jump and pc not in terminal_calls and pc not in implicit_returns and
                fallthrough not in scopes[function] and not adjacent and not (pc in tails and not inst.is_branch)):
            edge_issues.append(f"Native instruction falls through region at {pc:#x}")
            continue
        if pc in terminal_calls:
            edges = ()
        elif pc in linked_sites:
            edges = (dispatch_call, fallthrough, *indexed_call_targets.get(pc, ()))
        elif movie_decode and pc == movie_frame.DECODE_CALL:
            # The original call edge remains available to archived activations.
            # New frames can continue from either result of the Windows decode.
            edges = (*_call_targets(inst, indirect), fallthrough, movie_frame.DECODE_ERROR)
        elif inst.is_call:
            edges = (fallthrough,) if pc in external_calls else _call_targets(inst, indirect)
        elif pc in computed:
            edges = computed[pc] + computed_tails.get(pc, ())
        elif inst.is_branch:
            supported_counter = len(row.bytes)==2 and (
                (inst.mnemonic,row.bytes[0])==("jecxz",0xe3)
                or (inst.mnemonic,row.bytes[0])==("loop",0xe2)
                and pc not in tails and fallthrough in scopes[function])
            unsupported_counter = inst.mnemonic in _COUNTER_BRANCHES and not supported_counter
            if unsupported_counter or (pc not in tails and inst.jump_target not in scopes[function]):
                edge_issues.append(f"Unsupported native branch at {pc:#x}")
                continue
            edges = (inst.jump_target,) if inst.is_jump else (fallthrough, inst.jump_target)
        elif inst.is_ret or pc in implicit_returns:
            if inst.is_ret and (inst.mnemonic != "ret" or row.bytes[0] not in (0xc2, 0xc3)):
                edge_issues.append(f"Unsupported native return at {pc:#x}")
                continue
            aliases = overlapping_rets.get(pc, {function})
            edges = tuple(sorted({target for fn in aliases for target in physical_returns.get(fn, ())}))
            if aliases & shared_return_leaves:
                if dispatch_return not in successors:
                    successors[dispatch_return] = tuple(sorted(shared_returns))
                edges += (dispatch_return,)
        else:
            if pc not in debug_sites:
                try:
                    _validate_ordinary_instruction(inst, row)
                except ValueError as exc:
                    edge_issues.append(str(exc))
            edges = (post_instruction_branches.get(pc, tails.get(pc, fallthrough)),)
        if (inst.is_call or inst.is_branch) and row.prefix[2]:
            edge_issues.append(f"Unsupported native branch width at {pc:#x}")
            continue
        successors[pc] = edges
    if edge_issues:
        raise ValueError("\n".join(edge_issues))
    return return_edges, successors, exit_functions, physical_returns, shared_returns, shared_return_leaves


def _dormant_return_sites(rows, scopes, returns, nonlocal_transfers, implicit_returns):
    looping = {fn for fn in returns.keys() - nonlocal_transfers
               if not any(rows[pc][0].is_ret or pc in implicit_returns for pc in scopes[fn])}
    return {ins.end_address for ins, _ in rows.values()
            if ins.is_call and ins.call_target in looping and ins.end_address in rows
            and rows[ins.end_address][0].is_ret}


def _reaching_fp_state(entries, successors, writes, initial, dormant_returns=()):
    # Conditional scheduler edges can be taken without leaving the native
    # region. The state loaded after a host handoff is a separate input.
    identities = tuple(dict.fromkeys((initial, *writes.values())))
    bits = {identity: 1 << i for i, identity in enumerate(identities)}
    overwrite = {pc: bits[identity] for pc, identity in writes.items()}
    before = dict.fromkeys(successors, 0)
    entries = set(entries)
    pending = deque(entries)
    queued = set(entries)
    for pc in entries:
        before[pc] = bits[initial]
    while pending:
        pc = pending.popleft()
        queued.remove(pc)
        state = overwrite.get(pc, before[pc])
        for successor in successors[pc]:
            previous = before[successor]
            merged = previous | state
            if merged != previous:
                before[successor] = merged
                if successor not in queued:
                    queued.add(successor)
                    pending.append(successor)
    if unreachable := [pc for pc, incoming in before.items() if not incoming and pc not in dormant_returns]:
        addresses = ", ".join(hex(pc) for pc in sorted(unreachable)[:32])
        raise ValueError(f"Unreachable instructions in native region ({len(unreachable)}): {addresses}")
    # Keep the original return label in the journal even when its callee
    # loops forever. These dormant RETs neither propagate nor publish FP state.
    for pc in dormant_returns:
        if not before[pc]:
            before[pc] = bits[initial]

    # Recover each distinct history once. Straight-line regions and the
    # shared dispatch return have many instructions with the same history.
    histories = {}
    for mask in set(before.values()):
        remaining = mask
        reached = []
        while remaining:
            bit = remaining & -remaining
            reached.append(identities[bit.bit_length() - 1])
            remaining ^= bit
        histories[mask] = frozenset(reached)
    return {pc: histories[mask] for pc, mask in before.items()}


def loc(pc):
    return f"guest_{pc:08X}"

def imm(n):
    return f"0{n:X}h"

def mark(pc):
    name=f"native_access_{pc:08X}"
    return [f"guest_memory_{pc:08X}:", f"PUBLIC {name}", f"{name} LABEL BYTE"]


def _signed_divide_by_three_sites(rows, owner, successors, divides):
    sites = {}
    for pc in divides:
        instruction, divide = rows[pc]
        operand = divide.operands[0]
        if divide.mnemonic != "idiv" or operand.type != X86_OP_REG or operand.size != 4:
            continue
        register = divide.reg_name(operand.reg)
        if register in ("eax", "edx", "esp"):
            continue
        sign, load = pc - 6, pc - 5
        if sign not in rows or load not in rows or owner[sign] != owner[load] or owner[load] != owner[pc]:
            continue
        _, extend = rows[sign]
        _, move = rows[load]
        if extend.bytes != b"\x99" or move.mnemonic != "mov" or len(move.bytes) != 5:
            continue
        target, value = move.operands
        if (target.type != X86_OP_REG or target.reg != operand.reg or
                value.type != X86_OP_IMM or value.imm != 3):
            continue
        if (successors.get(sign) != (load,) or successors.get(load) != (pc,) or
                successors.get(pc) != (instruction.end_address,)):
            continue
        sites[pc] = sign, load
    return sites


def _signed_divide_by_three_lines():
    # For a sign-extended dword, the high half of n * ceil(2**32 / 3)
    # minus its sign mask gives the quotient rounded toward zero.
    # Hold the guest flags in AH and AL throughout. R10 keeps the
    # signed dividend until the remainder is ready and R11 holds the quotient.
    return [
        " movsxd r10,eax", " lahf", " seto al",
        " imul r11,r10,055555556h", " sar r11,32", " sub r11d,edx",
        " lea edx,[r11+r11*2]", " sub r10d,edx", " mov edx,r10d",
        " add al,07fh", " sahf", " mov eax,r11d",
    ]


def _stack_bank_accesses(pc, push):
    registers = tuple(reversed(_STACK_BANK_REGS)) if not push else _STACK_BANK_REGS
    offsets = ((-4 * (index + 1) if push else 4 * index, register)
               for index, register in enumerate(registers) if push or register != "r12d")
    return [(f"native_access_{pc:08X}" if index == 0 else f"native_stack_bank_{pc:08X}_{index}",
             offset, register) for index, (offset, register) in enumerate(offsets)]


def _stack_bank_lines(pc, push):
    lines = []
    for label, offset, register in _stack_bank_accesses(pc, push):
        # Compute each guest offset in 32 bits and retain the original ESP
        # until all accesses complete. POPAD never reads the saved ESP.
        memory = "DWORD PTR [r15+r10]"
        operands = f"{memory},{register}" if push else f"{register},{memory}"
        access = mark(pc) if not lines else (f"PUBLIC {label}", f"{label} LABEL BYTE")
        lines.extend((f" lea r10d,[r12{offset:+d}]", *access, f" mov {operands}"))
    lines.append(f" lea r12d,[r12{-32 if push else 32:+d}]")
    return lines


def _string_element(pc, width, copies, *, repeat):
    # Explicit accesses preserve guest offsets until the store has completed
    # and let the existing device handlers decode each read and write.
    size, acc, temporary = {1: ("BYTE", "al", "r13b"), 2: ("WORD", "ax", "r13w"),
                            4: ("DWORD", "eax", "r13d")}[width]
    result = []
    if copies:
        if repeat:
            label = f"native_repeat_read_{pc:08X}"
            result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
        else:
            result.extend(mark(pc))
        result.append(f" mov {temporary},{size} PTR [r15+rsi]")
    if repeat or copies:
        prefix = "native_repeat_store" if repeat else "native_string_store"
        label = f"{prefix}_{pc:08X}"
        result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
    else:
        result.extend(mark(pc))
    result.append(f" mov {size} PTR [r15+rdi],{temporary if copies else acc}")
    if copies:
        result.append(" lea esi,[rsi+r10]")
    result.append(" lea edi,[rdi+r10]")
    return result


def _record_shortcut_lines():
    miss = "record_shortcut_miss"

    def access(name):
        label = "native_record_shortcut_" + name
        return [f"PUBLIC {label}", f"{label} LABEL BYTE"]

    # A saved EDI identifies the record at this one pair of return addresses.
    # After clearing the factor of eight, the inverse of 17 modulo 2^32
    # gives the index exactly when the original distance is a multiple of 136.
    return [
        " pushfq", " pop r11", " lea r10d,[r12+8]", *access("return"),
        " cmp DWORD PTR [r15+r10],0EDC78h", f" jne {miss}",
        " lea r10d,[r12+030h]", *access("caller"),
        " cmp DWORD PTR [r15+r10],0EF9D7h", f" jne {miss}",
        *access("saved_edi"), " mov r13d,DWORD PTR [r15+r12]",
        " cmp r13d,esi", f" jbe {miss}",
        " mov r10d,r13d", " sub r10d,esi", " cmp r10d,03520h", f" jae {miss}",
        " test r10d,7", f" jnz {miss}", " shr r10d,3", " imul r10d,r10d,-252645135",
        " cmp r10d,99", f" ja {miss}", *access("record"),
        " cmp DWORD PTR [r15+r13],edi", f" jne {miss}",
        " mov eax,r10d", " mov edx,r13d", " mov ecx,edi", " push r11", " popfq",
        f" jmp {loc(_RECORD_SHORTCUT_MATCH)}", f"{miss}:", " push r11", " popfq",
    ]


def _single_string_lines(pc, width, copies, direction_at):
    advance = f"string_advance_{pc:08X}"
    # JRCXZ leaves the guest flags intact. Restore RCX before either access can fault.
    return [" mov r11,rcx", f" mov ecx,DWORD PTR [r14+{direction_at}]",
            f" mov r10d,{width}", f" jrcxz {advance}", f" mov r10d,-{width}",
            f"{advance}:", " mov rcx,r11", *_string_element(pc, width, copies, repeat=False)]


ZERO_MATRIX_TAIL = "    /* The byte remainder of a 64-byte matrix span is zero. */"


def zero_matrix_tail(ins, by_end, entries):
    # SHL establishes a multiple of 64 bytes in EDX. REP MOVSD changes
    # only ECX, ESI and EDI, so the final AND ECX,3 always produces zero.
    setup = ("c1e106", "8bd1", "c1e902", "8bfd", "f3a5", "8bca", "83e103")
    pc = ins.address
    for expected in reversed(setup):
        previous = by_end.get(pc)
        if pc in entries or not previous or previous.bytes_hex != expected:
            return False
        pc = previous.address
    return True


def _repeat_lines(pc, mnemonic, direction_at, mmio_base):
    width, copies = _REPEAT_STRING[mnemonic]
    shift = width.bit_length() - 1
    registers = ("edi", "esi") if copies else ("edi",)
    suffix = f"{pc:08X}"
    chunk = f"repeat_chunk_{suffix}"
    backward = f"repeat_backward_{suffix}"
    scalar = f"repeat_scalar_{suffix}"
    host = f"repeat_host_{suffix}"
    split = f"repeat_split_{suffix}"
    clear = f"repeat_clear_{suffix}"
    adjust = f"repeat_adjust_{suffix}"
    restore = f"repeat_restore_{suffix}"
    advance = f"repeat_scalar_advance_{suffix}"
    last_ram_element = imm(mmio_base - width)
    result = [" pushfq", " pop r11", " test ecx,ecx", f" jz {restore}",
              f"{chunk}:", " xor r13d,r13d", f" cmp DWORD PTR [r14+{direction_at}],0",
              f" jne {backward}"]
    # Forward copies are limited by the higher address. Below it, both
    # operands can use the same hardware chunk up to the device boundary.
    if copies:
        result += [" mov r10d,edi", " cmp edi,esi", " cmovb r10d,esi",
                   f" cmp r10d,{last_ram_element}", f" ja {scalar}",
                   " neg r10d", f" add r10d,{imm(mmio_base)}"]
    else:
        result += [f" cmp edi,{last_ram_element}", f" ja {scalar}",
                   f" mov r10d,{imm(mmio_base)}", " sub r10d,edi"]
    if shift:
        result.append(f" shr r10d,{shift}")
    # Keep the original count live through REP when the whole range fits.
    # A fault reports the unfinished chunk in RCX and the untouched tail in R13D.
    result += [" cmp ecx,r10d", f" ja {split}", f"{host}:", " lea rdi,[r15+rdi]"]
    if copies:
        result.append(" lea rsi,[r15+rsi]")
    # Only the reverse path sets host DF. The frame direction stays
    # unchanged on a partial REP and its Windows fault retry.
    result += [*mark(pc), f" {mnemonic}", f" cmp DWORD PTR [r14+{direction_at}],0",
               f" jne {clear}", f"{adjust}:", " sub edi,r15d"]
    if copies:
        result += [" sub esi,r15d"]
    result += [" mov ecx,r13d", " test ecx,ecx", f" jnz {chunk}", f" jmp {restore}",
               f"{clear}:", " cld", f" jmp {adjust}", f"{backward}:"]
    for register in registers:
        result += [f" cmp {register},{last_ram_element}", f" ja {scalar}"]
    # After both operands are in RAM, the lower address is the first to wrap.
    result.append(" mov r10d,edi")
    if copies:
        result += [" cmp edi,esi", " cmova r10d,esi"]
    if shift:
        result.append(f" shr r10d,{shift}")
    result += [" inc r10d", " std"]
    result += [" cmp ecx,r10d", f" jbe {host}", f"{split}:",
               " mov r13d,ecx", " sub r13d,r10d", " mov ecx,r10d", f" jmp {host}",
               f"{scalar}:", " mov r13d,ecx", f" mov r10d,{width}",
               f" cmp DWORD PTR [r14+{direction_at}],0", f" je {advance}", " neg r10d",
               f"{advance}:"]
    # The scalar path also handles an access near a mapping boundary before
    # ESI or EDI wraps back into the guest address space.
    result.extend(_string_element(pc, width, copies, repeat=True))
    result += [" dec ecx", f" jnz {chunk}", f"{restore}:", *_restore_arithmetic_flags("r11d", "r10")]
    return result

def _repeat_compare_lines(pc, mnemonic, direction_at):
    width, equal, uses_esi = _REPEAT_COMPARE[mnemonic]
    size, first, second, accumulator = {
        1: ("BYTE", "r13b", "r11b", "al"), 2: ("WORD", "r13w", "r11w", "ax"),
        4: ("DWORD", "r13d", "r11d", "eax"),
    }[width]
    tag = f"{pc:08X}"
    loop, done = f"compare_element_{tag}", f"compare_done_{tag}"
    begin, zero = f"compare_begin_{tag}", f"compare_zero_{tag}"
    right = f"native_compare_right_{tag}"
    # PUSHFQ supplies a zero high half. Byte-swap the flags into the high
    # half of R10; the 32-bit LEAs use only the step in its low half.
    result = [" pushfq", " pop r11", f" jecxz {zero}", f" push {width}", " pop r10",
              f" cmp DWORD PTR [r14+{direction_at}],0", f" je {begin}", " neg r10d",
              f"{begin}:", " bswap r11", " or r10,r11", f"{loop}:", *mark(pc)]
    if uses_esi:
        result += [f" mov {first},{size} PTR [r15+rsi]", f"PUBLIC {right}", f"{right} LABEL BYTE"]
    result += [f" mov {second},{size} PTR [r15+rdi]", f" cmp {first if uses_esi else accumulator},{second}"]
    if uses_esi:
        result.append(" lea esi,[rsi+r10]")
    result += [" lea edi,[rdi+r10]", " lea ecx,[rcx-1]",
               f" {'jne' if equal else 'je'} {done}", f" jrcxz {done}", f" jmp {loop}",
               f"{zero}:", " push r11", " popfq", f"{done}:"]
    return result


def _scan_abi():
    header = ROOT / "vendor/xboxrecomp/src/kernel/smt9_scan_stage.h"
    source = header.read_text(encoding="utf-8")
    stages = dict(re.findall(r"SMT9_SCAN_([A-Z_]+)\s*=\s*(\d+)", source))
    offsets = {name: int(value, 16) for name, value in
               re.findall(r"#define SMT9_KTHREAD_(APC_\w+_OFFSET) (0x[0-9a-f]+)", source)}
    return stages, offsets


def _gpu_progress_probe(sync, outcome):
    header = ROOT / "vendor/xboxrecomp/src/kernel/nv2a_progress.h"
    source = header.read_text(encoding="utf-8")
    abi = {name: int(value, 16) for name, value in
           re.findall(r"#define SMT9_NV2A_FIFO_(\w+) (0x[0-9a-f]+)", source)}
    return [
        " mov r10,[g_nv2a]", " test r10,r10", f" jz {sync}",
        f" cmp QWORD PTR [r10+{imm(abi['THREAD_OFFSET'])}],0", f" je {sync}",
        f" test BYTE PTR [r10+{imm(abi['KICK_OFFSET'])}],{imm(abi['PROGRESS_BIT'])}",
        outcome,
    ]


def _gpu_post_thunk():
    return [
        "native_scan_gpu_post PROC",
        *_gpu_progress_probe("native_scan_gpu_sync", " jz native_scan_gpu_post_publish"),
        " mov r10d,1", " ret",
        "native_scan_gpu_sync:", " xor r10d,r10d", " ret",
        # Merely observing an already queued request leaves guest state live.
        "native_scan_gpu_post_publish:", *_expand_poll_flags("native_scan_gpu_post_ready"),
        f" bts r11,{_POLL_FULL_FLAGS_BIT}",
        " jmp native_scan_gpu_publish", "native_scan_gpu_post ENDP",
        *_device_thunk("native_scan_gpu_publish", "nv2a_pb_publish_progress_worker",
                       [" mov rcx,r10"], return_register="eax", switch_fp=False),
    ]


# A service exit consumes this marker before the C dispatcher sees the result.
_SOUND_SSE_IN_FRAME = 16


def _needs_native_fp(ins, row, string):
    if ins.is_call or ins.is_branch or ins.is_ret or string or ins.mnemonic in ("push", "pop"):
        return False
    return ins.mnemonic not in _INTEGER or any(
        row.reg_name(arg.reg).startswith("xmm") for arg in row.operands if arg.type == X86_OP_REG)


def _import_sse_boundaries(rows, successors, kernel_returns, special):
    """Find the first operations needing live guest SSE after a resident import."""
    seen, stops = set(), set()
    pending = [rows[pc][0].end_address for pc in kernel_returns]
    while pending:
        pc = pending.pop()
        if pc in seen:
            continue
        seen.add(pc)
        if pc in rows:
            ins, row = rows[pc]
            # Integer operations and native edges keep the guest lanes in
            # the frame. Stop at special lowerings requiring live FP state.
            if pc in special or _needs_native_fp(ins, row, False):
                stops.add(pc)
                continue
        pending.extend(successors[pc])
    return stops


def _sound_integer_returns(rows, origins, resident_calls, trace_events):
    """Only the original contiguous chain of CMP, POP, Jcc, PUSH and CALL."""
    calls = (0x1B33EE, 0x1B3403, 0x1B3418, 0x1B343C, 0x1B345D, 0x1B347E)
    if any(calls[0] <= pc <= calls[-1] for _, pc, *_ in trace_events):
        return {}
    if not set(calls) <= resident_calls:
        return {}
    if any(origins.get(end) != start + 5 for start, end in pairwise(calls)):
        return {}
    # Bind the comparisons, side exits and the argument stack operations.
    data = bytes.fromhex("".join(rows[pc][0].bytes_hex for pc in range(calls[0], calls[-1] + 5) if pc in rows))
    if sha256(data).hexdigest() != "6dbc504a44f17fedb63c0635f2f7953f2045989d637abf9e11ddd5cd6ecd3a1d":
        return {}
    return {end: origins[end] for end in calls[1:]}


def _direct_service_origins(rows, owner, direct_calls, successors, excluded):
    """A preceding direct service ends the native run. No intervening edge
    may enter this path from a different call journal, even at equal depth.
    """
    if len(direct_calls) < 2:
        return {}
    functions = {owner[pc] for pc in direct_calls}
    incoming = defaultdict(list)
    for source, targets in successors.items():
        for target in targets:
            if owner.get(target) in functions:
                incoming[target].append(source)
    origins = {}
    for end in direct_calls:
        pc = end
        while pc not in excluded and len(incoming[pc]) == 1:
            source, = incoming[pc]
            if source not in rows or source >= pc or source in excluded or owner[source] != owner[end]:
                break
            ins = rows[source][0]
            if source in direct_calls:
                if ins.end_address == pc:
                    origins[end] = pc
                break
            if ins.is_call or ins.is_ret or not (ins.end_address == pc or
                                                (ins.is_cond_jump and ins.jump_target == pc)):
                break
            pc = source
    return origins


def _poll_flag_sources(rows, polls, entries, successors, *, cold_entries=()):
    """Find conditional back edges with a single proven flag producer."""
    branches = {origin for origin, _ in polls if origin not in entries and rows[origin][0].is_cond_jump}
    if (_MIX_POLL_BRANCH in cold_entries and (_MIX_POLL_BRANCH, _MIX_POLL_TARGET) in polls
            and rows[_MIX_POLL_BRANCH][0].is_cond_jump):
        branches.add(_MIX_POLL_BRANCH)
    tracked = branches | ({_MIX_POLL_STORE} if _MIX_POLL_BRANCH in branches else set())
    predecessors = defaultdict(list)
    for pc, targets in successors.items():
        for target in targets:
            if target in tracked:
                predecessors[target].append(pc)
    sources = {}
    for branch in branches:
        incoming = predecessors[branch]
        if len(incoming) != 1:
            continue
        source, = incoming
        if source not in rows:
            continue
        ins, native = rows[source]
        if branch == _MIX_POLL_BRANCH:
            # A faulting MOV must be the only instruction between CMP and JB.
            # Only external exception entries have a separate marked route.
            if (source == _MIX_POLL_STORE and (source not in entries or source in cold_entries)
                    and predecessors[source] == [_MIX_POLL_CMP] and _MIX_POLL_CMP in rows
                    and rows[_MIX_POLL_CMP][0].end_address == source
                    and rows[_MIX_POLL_CMP][0].bytes_hex == "83fe08"
                    and ins.end_address == branch and ins.bytes_hex == "8975fc"
                    and rows[branch][0].jump_target == _MIX_POLL_TARGET):
                sources[_MIX_POLL_CMP] = branch
            continue
        if ins.end_address != branch:
            continue
        edge = (branch, rows[branch][0].jump_target)
        if edge == _WORD_TEST_EDGE and ins.bytes_hex == "6685c0":
            sources[source] = branch
            continue
        if edge == _STRING_SCAN_EDGE and ins.bytes_hex == "84d2":
            # The scan keeps DL live through the taken branch.
            sources[source] = branch
            continue
        if native.mnemonic == "dec" and native.op_str == _POLL_DECREMENTS.get(edge):
            sources[source] = branch
            continue
        if native.mnemonic != "cmp":
            continue
        left, right = native.operands
        expected = _DEFERRED_POLL_COMPARES.get(edge)
        approved_immediate = (right.type == X86_OP_IMM and
                              ((expected is not None and right.imm == expected[1]) or
                               (expected is None and left.type == X86_OP_REG
                                and native.reg_name(left.reg) != "esp")))
        if (left.type == X86_OP_REG and left.size == 4 and right.size == 4
                and (right.type == X86_OP_REG or approved_immediate)):
            sources[source] = branch
    return sources


def _resource_scan_reads(rows, polls, entries, successors, *, cold_entries=frozenset()):
    """Keep a negative R13 only during uninterrupted read-only iterations."""
    scans = {}
    for edge, (body, reads) in _READ_ONLY_SCANS.items():
        if edge not in polls:
            continue
        end, start = edge
        pcs = {pc for pc in rows if start <= pc <= end}
        if "".join(rows[pc][0].bytes_hex for pc in sorted(pcs)) != body:
            continue
        # The first table item enters at the sentinel test. All other side
        # entries there are exception resumes with their own window load.
        table = edge == _TABLE_SCAN_EDGE
        side = entries & (pcs - {start})
        if side and not (table and side <= cold_entries):
            continue
        if table and (0xE8E63 not in rows or rows[0xE8E63][0].bytes_hex != "eb09"):
            continue
        if any(start < target <= end and not (table and pc == 0xE8E63 and target == 0xE8E6E)
               and not (edge == _SOUND_SCAN_EDGE and pc == 0x1BE207 and target == 0x1BE212)
               for pc, targets in successors.items() if pc not in pcs for target in targets):
            continue
        scans[edge] = reads
    return scans


def _sound_scan_branch(label, matched):
    # Only an uninterrupted walk can retain an empty APC observation.
    # The two guest loads remain in order. Do not reread the argument
    # after a scheduler observation or discard a transient request.
    return [f" je {matched}", "IFNDEF SMT9_CHECKPOINT_TEST_HOOK",
            " test r13,r13", f" jns poll_{label}",
            f" smt9_scan_prefix sound_request,r10,checkpoint_{label},hook_{label},gpu_{label}",
            " smt9_scan_waiters sound_waiter", "sound_checked:", " test ecx,ecx", f" jns {loc(0x1BE20D)}",
            " cmp ecx,r11d", " pushfq", " pop r11", " test ecx,ecx", " jmp sound_negative",
            "ELSE", f" jmp poll_{label}", "ENDIF"]


def _poll_lines(origin, target, label, publish_identity, stage, offsets, mask=None, *,
                flags_dead=False, flags_compare=None, mix_poll_store=False,
                resource_scan=False, waiter_clock=None, resume_after=None, counter_reg=None,
                register_compares=None, compare_source=None):
    """Read the existing Win64 producers in the kernel service's order."""
    # Host calls and fault retries can change flags outside the six
    # arithmetic flags that the native scan itself modifies.
    gate = []
    apc_pending = offsets["APC_PENDING_OFFSET"]
    apc_enabled = offsets["APC_ENABLE_OFFSET"]
    if mask is not None:
        # Check the low byte without touching the guest's flags. The usual
        # back edge keeps the full cursor and avoids entering the scheduler.
        gate = [" mov r10d,ecx", " movzx ecx,cl", f" lea r13,native_poll_mask_{mask}",
                " movzx ecx,BYTE PTR [r13+rcx]", f" jecxz poll_boundary_{label}",
                " mov ecx,r10d", f" jmp {loc(target)}",
                f"poll_boundary_{label}:", " mov ecx,r10d"]
    # A scheduler fault or service can still observe arithmetic flags even
    # when the guest overwrites them immediately after a quiet back edge.
    packed = (flags_compare is None and counter_reg is None
              and not (resource_scan or mix_poll_store))
    # With no service or fault, neither guest comparison operand has changed.
    if flags_dead:
        restore = []
    elif flags_compare is not None:
        restore = [flags_compare]
    elif counter_reg is not None:
        # DEC kept the incoming carry. Recreate its other five flags using
        # the counter result, without writing back to the guest register.
        restore = [f" lea r13d,[{counter_reg}+1]", " bt r11d,0", " dec r13d"]
    elif packed:
        restore = [" mov r13,rax", " mov eax,r11d", *_UNPACK_ARITHMETIC, " mov rax,r13"]
    else:
        restore = _restore_arithmetic_flags("r11d", "r13")
    full_resume = f"resume_poll_full_{label}"
    resume_pc = loc(target)
    # Flag-killing targets keep their compact snapshot until an observer.
    # Use the shared queued-progress and cached-clock probes on both edges.
    direct_repeat = packed and flags_dead
    inline_gpu_post = (origin, target) in _GPU_INLINE_POST_POLL_EDGES or direct_repeat
    operands = _DEFERRED_POLL_COMPARES.get((origin, target))
    # TEST leaves DL intact. A quiet repeated read needs no flags image.
    # Scheduler faults recover TEST from the live signed byte.
    byte_test = (resource_scan and (origin, target) == _STRING_SCAN_EDGE
                 and flags_compare == " test dl, dl" and not flags_dead)
    # A proven DEC preserves CF. R11 holds only 0 or 1 until a caller
    # needs PUSHFQ (which always has bit 1 set) or a fault supplies flags.
    carry_only = counter_reg is not None
    # The next MOVSX/CMP kills the flags. Keep AX live for scheduler faults.
    word_test = ((origin, target) == _WORD_TEST_EDGE and flags_dead
                 and flags_compare == " test ax, ax")
    deferred = mix_poll_store or byte_test or word_test or carry_only
    if operands is not None and flags_compare is not None and not flags_dead:
        left, right = operands
        right_operand = f"e{right}" if isinstance(right, str) else imm(right).lower()
        deferred = flags_compare.replace(" ", "").lower() == f"cmpe{left},{right_operand}"

    elif (operands is None and compare_source is not None and register_compares is not None
          and flags_compare and mask is None and not (resource_scan or mix_poll_store)):
        # The sole incoming CMP reached this poll unchanged. Use the decoder's
        # operands for faults, including sign extension of byte immediates.
        left, right = compare_source.operands
        lhs = compare_source.reg_name(left.reg)
        rhs = compare_source.reg_name(right.reg) if right.type == X86_OP_REG else right.imm & 0xffffffff
        if lhs != "esp" and rhs != "esp":
            register_compares[origin, target] = (lhs[1:], rhs[1:] if isinstance(rhs, str) else rhs)
            deferred = True
            # The same operands can reconstruct flags for an observer even
            # when the next iteration overwrites them on the quiet path.
            direct_repeat = flags_dead

    # A cached check preserves the live operands or the saved flag image.
    # A fault, APC, wake, clock refresh or host gate sets bit 63.
    inline_waiter = (resource_scan or carry_only or word_test or (packed and inline_gpu_post)
                     or (deferred and (origin, target) != _RESOURCE_SCAN_EDGE))
    # The shared clock check uses only R10 and R13 on a cache hit. Its
    # callers with saved flags can use the same marked return as a quiet poll.
    waiter_resume = (full_resume if deferred and not inline_waiter
                     else f"resume_poll_{label}")

    def secure_flags(edge):
        if packed:
            # The shared waiter and GPU thunks unpack on the actual call.
            # The wake path is reachable only after publication.
            return [" call native_scan_expand_flags"] if edge in ("apc", "service", "publish") else []
        if not deferred:
            return []
        saved = f"poll_flags_saved_{edge}_{label}"
        if carry_only:
            return [" cmp r11,1", f" ja {saved}", " bt r11d,0",
                    f" lea r11d,[{counter_reg}+1]", " dec r11d", " pushfq", " pop r11", f"{saved}:"]
        return [" test r11,r11", f" jnz {saved}", flags_compare, " pushfq", " pop r11", f"{saved}:"]

    bind = [f" mov r13,[r14+{_POLL_WINDOW_AT}]"]
    if inline_waiter:
        # The cached check only uses R10 and R13.
        if waiter_clock is None:
            raise ValueError("Deferred waiter check requires the group waiter clock")
        clock = f"r14+{waiter_clock}"
        # The clock probe borrows R13. On an uninterrupted cache hit the
        # read-only walk still owns its thread window (or its empty APC
        # observation). No instruction retry is active during a poll.
        window = f"[rsp+{_RETRY_ENV_AT}]"
        waiter = [
            *([f" mov {window},r13"] if resource_scan else []),
            *_cached_waiter_probe(clock, f"refresh_{label}", f"live_{label}"),
            # MOV preserves the DPC count comparison. A refresh needs the
            # multiplier in R13 and branches before this restore.
            *([f" mov r13,{window}"] if resource_scan else []), f" je {waiter_resume}",
            f"live_{label}:", *secure_flags("waiter"), " call native_scan_waiter_live",
            f" jmp waiter_result_{label}",
            f"refresh_{label}:", *secure_flags("refresh"), " call native_scan_waiter_refresh",
            f"waiter_result_{label}:",
        ]
    else:
        waiter = [*secure_flags("waiter"), " call native_scan_waiter_eligible"]

    pending = [
        f" smt9_scan_pending r13,{imm(apc_pending)},blockers_{label},pending_{label},"
        f"native_sched_thread_{label},native_sched_pending_{label}",
    ]
    # A Win64 user pointer is nonnegative. Only a completed zero pending-byte
    # read can install the negative marker. A missing PCR or thread bypasses it.
    if resource_scan and (mask is not None or (origin, target) not in _READ_ONLY_SCANS
                          or ((origin, target) == _RESOURCE_SCAN_EDGE and not deferred)):
        raise ValueError("Resource scan comparison or poll entry changed")
    if inline_gpu_post or deferred or resource_scan:
        # A queued request has no host effects. The thread scan overwrites R10.
        gpu_post = [
            *_gpu_progress_probe(f"gpu_sync_{label}", f" jnz thread_scan_{label}"),
            *(secure_flags("publish") if packed else []),
            # Publication only updates the worker request and preserves guest operands.
            *([f" bts r11,{_POLL_FULL_FLAGS_BIT}"] if not deferred else []),
            " call native_scan_gpu_publish", *(bind if resource_scan else []),
        ]
    else:
        gpu_post = [" call native_scan_gpu_post"]
    if mix_poll_store:
        # The ordinary comparison clears R11. Retry and direct entries
        # already carry the full flags from the interrupted instruction.
        capture = []
    elif packed:
        capture = [" mov r10,rax", *_PACK_ARITHMETIC, " movzx r11d,ax", " mov rax,r10"]
    elif carry_only:
        capture = [" mov r11d,0", " setc r11b"]
    else:
        capture = [" xor r11d,r11d"] if deferred else [" pushfq", " pop r11"]
    resume = []
    if resume_after is not None:
        # A direct exception resume at the branch can bypass the flag producer.
        # Test its supplied flags and retain them through a taken poll.
        if not deferred or mask is not None:
            raise ValueError("Loop comparison no longer reaches its poll directly")
        if (origin, target) == _DIVIDE_POLL_EDGE:
            entry, inverse = f"divide_poll_resume_{origin:08X}", "jle"
        elif word_test:
            entry, inverse = _fp_resume_label(origin), "jl"
        elif (origin, target) in _POSE_POLL_EDGES:
            entry, inverse = _fp_resume_label(origin), "jae"
        elif carry_only and (origin, target) in _FP_POLL_DECREMENTS:
            entry, inverse = _fp_resume_label(origin), "je"
        else:
            raise ValueError("Unknown poll resume condition")
        resume = [f"PUBLIC {entry}", f"{entry} LABEL BYTE", f" {inverse} {loc(resume_after)}",
                  " pushfq", " pop r11", f" bts r11,{_POLL_FULL_FLAGS_BIT}", f" jmp poll_bound_{label}"]
        capture.append(f"poll_bound_{label}:")
    if (origin, target) == _SOUND_SCAN_EDGE:
        # R11D contains the actual memory operand, even when an interrupt
        # or fault would change the value at ESP+4. Only publish it here.
        snapshot = [f" mov DWORD PTR [r14+{_SOUND_ARGUMENT_AT}],r11d", " cmp ecx,r11d",
                    " pushfq", " pop r11"]
        resume = ["IFNDEF SMT9_CHECKPOINT_TEST_HOOK", "sound_request:", " sets r10b",
                  *snapshot, " test r10b,r10b", f" jne checkpoint_{label}", f" jmp gpu_{label}",
                  # The direct walk has already established an empty APC.
                  # A cached clock hit needs neither a flags snapshot nor
                  # another guest load. Preserve the argument in R11D.
                  "sound_waiter:", *_cached_waiter_probe(clock, "sound_refresh", "sound_live"),
                  " mov r13,-1", " je sound_checked",
                  "sound_live:", *snapshot, f" jmp live_{label}",
                  "sound_refresh:", *snapshot, f" jmp refresh_{label}", "ENDIF"]
        capture = snapshot
        restore = []  # TEST consumes ECX and the negative exit reads AF from R11.
    # A quiet back edge can branch straight to a flag-killing target.
    # Keep the full image on the fault, observer and explicit resume paths.
    repeat = f"repeat_{label}" if resource_scan else resume_pc
    ordinary = ([f" jns {repeat}"] if direct_repeat else
                [f" js {full_resume}", *restore, f" jmp {repeat}"])
    return [
        *resume, f"poll_{label}:", *gate, *capture,
        *([] if resource_scan else bind), " test r13,r13", f" jz entry_{label}",
        f" smt9_scan_prefix requests_{label},r10,checkpoint_{label},hook_{label},gpu_{label}",
        # The request check and Win64 GPU helpers preserve the current window in r13.
        f"thread_scan_{label}:",
        *([" test r13,r13", f" jns observe_{label}"] if resource_scan else pending),
        f"blockers_{label}:",
        f" smt9_scan_waiters waiters_{label}",
        f"resume_poll_{label}:", " test r11,r11", *ordinary,
        f"{full_resume}:", f" btr r11,{_POLL_FULL_FLAGS_BIT}",
        " push r11", " popfq", f" jmp {resume_pc}",
        *([f"observe_{label}:", *pending, " mov r13,-1", f" jmp blockers_{label}"] if resource_scan else []),
        f"pending_{label}:", f" lea r10d,[r10+{imm(apc_enabled - apc_pending)}]",
        f"PUBLIC native_sched_apc_enable_{label}", f"native_sched_apc_enable_{label} LABEL BYTE",
        " cmp BYTE PTR [r15+r10],0", f" je blockers_{label}",
        f" lea r13d,[r10-{imm(apc_enabled)}]", *secure_flags("apc"),
        f" bts r11,{_POLL_FULL_FLAGS_BIT}",
        " call native_scan_apc_eligible",
        " test r10d,r10d", f" jz blockers_{label}", " mov r10d,r13d",
        f" mov r13d,{stage['APC_READY']}", f" jmp service_{label}",
        "IFDEF SMT9_CHECKPOINT_TEST_HOOK",
        f"hook_{label}:", f" mov r13d,{stage['HOOK']}", f" jmp service_{label}",
        "ENDIF",
        "IFNDEF SMT9_CHECKPOINT_TEST_HOOK", f"requests_{label}:",
        # On entry the prefix CMP still owns the sign flag.
        f" js checkpoint_{label}", "ENDIF",
        f"gpu_{label}:",
        # Positive means queued. Only a synchronous result or a wake
        # needs the second dispatch branch.
        *gpu_post, " test r10d,r10d",
        f" jg thread_scan_{label}", f" jz gpu_sync_{label}",
        *secure_flags("gpu_wake"),
        *([f" bts r11,{_POLL_FULL_FLAGS_BIT}"] if deferred else []),
        " call native_scan_gpu_wake", f" jmp thread_scan_{label}",
        f"gpu_sync_{label}:", f" mov r13d,{stage['GPU_SYNCHRONOUS']}", f" jmp no_observation_{label}",
        f"checkpoint_{label}:", f" mov r13d,{stage['CHECKPOINT']}", f" jmp no_observation_{label}",
        f"waiters_{label}:", *waiter, " test r10d,r10d",
        # A clock refresh or a live gate crossed a host call. Discard
        # the previous observation and rebind the actual thread window.
        *(bind if resource_scan else []),
        f" jz {waiter_resume}", f" mov r13d,{stage['HANDOFF_READY']}", f" jmp no_observation_{label}",
        f"entry_{label}:", f" mov r13d,{stage['ENTRY']}",
        f"no_observation_{label}:", " mov r10d,0",
        f"service_{label}:", *secure_flags("service"),
        " mov [r14+48],r13d", f" mov [r14+{_POLL_OBSERVED_AT}],r10",
        f" mov DWORD PTR [r14+40],{imm(target)}", publish_identity(origin),
        " jmp publish_poll_exit",
    ]


_HIGH_BYTE_PARENT = {"ah": "eax", "bh": "ebx", "ch": "ecx", "dh": "edx"}


def _high_byte_memory_operand(row):
    if row.mnemonic not in ("cmp", "mov", "test"):
        return None
    for position, argument in enumerate(row.operands):
        if argument.type != X86_OP_REG:
            continue
        parent = _HIGH_BYTE_PARENT.get(row.reg_name(argument.reg))
        if parent and row.operands[1 - position].type == X86_OP_MEM:
            return row.reg_name(argument.reg), parent, position
    return None


def _high_byte_move_lines(row, high, position):
    setup, operands, _ = _lower_operands(row, high_byte_scratch="r13b")
    memory = operands.split(", ")[1 - position]
    # Use a legacy low register distinct from the guest high-byte parent.
    # The exchange restores that register and leaves flags untouched.
    scratch, low = ("ecx", "cl") if high == "ah" else ("eax", "al")
    swap = f" xchg {scratch},r13d"
    result = [" " + setup] if setup else []
    if position == 0:
        return [*result, *mark(row.address), f" movzx r13d,{memory}", swap, f" mov {high},{low}", swap]
    return [*result, swap, f" mov {low},{high}", swap, *mark(row.address), f" mov {memory},r13b"]


def _emit_address_lookup(entries, operand, greater, hit, miss):
    """Compare an unchanged operand against sorted guest addresses."""
    if not entries:
        return [f" jmp {miss}"]
    mid = len(entries) // 2
    pc = entries[mid]
    result = [f" cmp {operand},{imm(pc)}", f" je {hit(pc)}"]
    if mid:
        higher = f"{greater}_{pc:08X}" if mid + 1 < len(entries) else miss
        result += [f" ja {higher}", *_emit_address_lookup(entries[:mid], operand, greater, hit, miss)]
        if higher != miss:
            result += [f"{higher}:", *_emit_address_lookup(entries[mid + 1:], operand, greater, hit, miss)]
    else:
        result.append(f" jmp {miss}")
    return result


def _emit_native_pc_lookup(routes, name, pc_register, host_register, miss, *,
                           ready=None, saved_at=None, priority_pcs=(), profiled=False):
    """Index exact guest PCs and hold relative Win64 entry addresses in one table."""
    multiplier = -0x61C8864F
    bits = (2 * len(routes) - 1).bit_length()
    slots = [None] * (1 << bits)
    mask = len(slots) - 1
    ordered = sorted(routes)
    if priority_pcs:
        # Reserve short probe chains for service returns without another runtime lookup.
        ordered.sort(key=priority_pcs.__contains__, reverse=True)
    # These factors separate the recorded service callers after direct edges
    # are removed. Only omit probing if the complete current key set fits.
    single_probe = False
    if profiled:
        for factor in (-0x47B8DF5D, -0x5EACA6D7):
            indices = {((pc * factor) & 0xFFFFFFFF) >> (32 - bits) for pc in ordered}
            if len(indices) == len(ordered):
                multiplier = factor
                single_probe = True
                break
    for pc in ordered:
        entry = routes[pc]
        if not 0 < pc <= 0xFFFFFFFF:
            raise ValueError(f"Invalid guest PC for native dispatch at {pc:#x}")
        index = ((pc * multiplier) & 0xFFFFFFFF) >> (32 - bits)
        while slots[index] is not None:
            index = (index + 1) & mask
        slots[index] = (pc, entry)

    table = f"{name}_table"
    probe = f"{name}_probe"
    hit = f"{name}_hit"
    absent = f"{name}_absent"
    registers = ("r8", "r9")
    spill = [] if saved_at is None else [
        f" mov [rsp+{saved_at + 8 * index}],{reg}" for index, reg in enumerate(registers)]
    restore = [] if saved_at is None else [
        f" mov {reg},[rsp+{saved_at + 8 * index}]" for index, reg in enumerate(registers)]
    check = [f" jne {absent}"] if single_probe else [
        f" je {hit}",
        " cmp DWORD PTR [r9+r8*8],0", f" je {absent}",
        " inc r8d", f" and r8d,{mask}", f" jmp {probe}",
    ]
    lookup = [
        f" test {pc_register},{pc_register}", f" jz {miss}",
        *spill, f" imul r8d,{pc_register},-{imm(-multiplier)}", f" shr r8d,{32 - bits}",
        f" lea r9,{table}", f"{probe}:",
        f" cmp DWORD PTR [r9+r8*8],{pc_register}", *check,
        f"{hit}:", f" movsxd {host_register},DWORD PTR [r9+r8*8+4]",
        f" add {host_register},r9", *restore, f" jmp {ready or host_register}",
        f"{absent}:", *restore, f" jmp {miss}",
    ]
    data = [" ALIGN 8", f"{table} LABEL BYTE"]
    empty = 0
    for slot in slots:
        if slot is None:
            empty += 1
            continue
        if empty:
            data.append(f" DQ {empty} DUP(0)")
            empty = 0
        pc, entry = slot
        data.append(f" DD {imm(pc)},{entry}-{table}")
    if empty:
        data.append(f" DQ {empty} DUP(0)")
    return lookup, data


def _restore_arithmetic_flags(saved, scratch=None, *, ax_overwritten=False, overflow_overwritten=False):
    # SAHF restores the low arithmetic flags. Adding 0 or 8 to 0x78
    # restores OF separately without changing the host control flags.
    overflow = [] if overflow_overwritten else [" and al,8", " add al,078h"]
    from_ax = [" ror ax,8", *overflow, " sahf"]
    if ax_overwritten:
        # The next guest instruction replaces AX before anything can observe it.
        return [f" mov ax,{saved}", *from_ax]
    preserve = f" mov {scratch},rax" if scratch else " push rax"
    restore = f" mov rax,{scratch}" if scratch else " pop rax"
    return [preserve, f" mov eax,{saved}", *from_ax, restore]


# Merge the preserved AF in AL into the logical result in AH. OR leaves
# overflow clear, as required by AND, OR, XOR and TEST.
_MERGE_LOGICAL_AF = (" and ah,0EFh", " or ah,al", " sahf")


def _logical_with_auxiliary_flag(operation, setup=()):
    # Logical operations clear OF and leave AF undefined. LAHF/SAHF retain
    # the project's current AF without a POPFQ in each loop iteration.
    return [" mov r11d,eax", " lahf", " mov al,ah", " and al,010h", *setup, operation,
            " lahf", *_MERGE_LOGICAL_AF, " mov eax,r11d"]


def _retry_exit_lines(pc, target, after):
    more = f"retry_list_not_empty_{pc:08X}"
    return [f" je {target}", " pushfq", " cmp ecx,eax", f" jne {more}",
            " popfq", f" jmp {target}", f"{more}:", " popfq", f" jmp {after}"]


def _bit_test_lines(row, mark):
    setup, operands, memory = _lower_operands(row)
    result = [" pushfq", " pop r11"]
    if setup:
        result.append(" " + setup)
    if memory and row.operands[1].type == X86_OP_REG:
        address = re.search(r"\[r15\s*\+\s*([^\]]+)\]", operands)[1]
        source = operands.rsplit(", ", 1)[1]
        if address != "r10":
            result.append(f" lea r10d,[{address}]")
        # The signed index selects a dword of the bit string. Wrap the
        # guest address before adding the host bias, as for ordinary memory.
        result += [f" mov r13d,{source}", " sar r13d,5", " lea r10d,[r10+r13*4]",
                   f" mov r13d,{source}", " and r13d,31", " push r11", " popfq"]
        operands = "DWORD PTR [r15+r10],r13d"
    if memory:
        result.extend(mark(row.address))
    # Only CF is defined after BT/BTS/BTR/BTC. Keep the flags the original
    # C publisher preserved, including across a fault at the bit string.
    result += [f" {row.mnemonic} {operands}", " setc r10b", " movzx r10d,r10b",
               " and r11d,0FFFFFFFEh", " or r11d,r10d", " push r11", " popfq"]
    return result


def _resident_direct_service(symbol):
    # The Win64 scan uses integer instructions. Its scheduler observes
    # deferred floating state through the same kernel interface as imports.
    return symbol == sound_lookup.FUNCTION


def _direct_service_entries(direct_services):
    services = sorted(set(direct_services.values()))
    result = ["#define NATIVE_GROUP_DIRECT_SERVICES 1\n"]
    result.extend(f"extern void {symbol}(void);\n" for _, symbol in services)
    result.append("static recomp_func_t native_group_direct_entry(uint32_t target, int *preserves_fp) {\n"
                  "  switch (target) {\n")
    for target, symbol in services:
        result.append(f"  case 0x{target:x}u:\n")
        if _resident_direct_service(symbol):
            result.append("    if (preserves_fp) *preserves_fp = 1;\n")
        result.append(f"    return {symbol};\n")
    result.append("  default: return NULL;\n  }\n}\n")
    return result


def _resident_import_calls(kernel, kernel_imports, terminal_calls):
    if not kernel:
        return set()
    bridge = ROOT / "vendor/xboxrecomp/src/kernel/kernel_bridge.c"
    definition = re.search(r"g_slot_preserves_fp\[slot\] = (bridge == bridge_[^;]+);",
                           bridge.read_text(encoding="utf-8"))
    if not definition:
        raise ValueError("Missing native FP service list in the kernel bridge")
    names = set()
    for comparison in re.split(r"\s*\|\|\s*", definition[1]):
        identity = re.fullmatch(r"bridge == bridge_(\w+)", comparison)
        if not identity:
            raise ValueError(f"Unexpected native FP service classification: {comparison}")
        names.add(identity[1])
    # Emit a resident exit only for imports accepted by the real resolver.
    return {pc for pc, cell in kernel.items() if pc not in terminal_calls and kernel_imports[cell] in names}


def _copy_x87_image(destination, source, scratch="rax"):
    # Copy the x87 environment and register slots without touching SSE state.
    lines = [f" mov {scratch},[{source}+16]", f" mov [{destination}+16],{scratch}"]
    for offset in (0, *range(32, 160, 16)):
        lines.extend((f" movdqa xmm0,XMMWORD PTR [{source}+{offset}]",
                      f" movdqa XMMWORD PTR [{destination}+{offset}],xmm0"))
    return lines


def _fx_xmm_offset(slot):
    return 160 + 16 * slot


def _transfer_native_sse(image, direction, count=8, *, first=0, skip=None):
    lines = [] if first else [f" {direction}mxcsr [{image}+24]"]
    for slot in range(first, count):
        if slot == skip:
            continue
        register = f"xmm{slot}"
        memory = f"XMMWORD PTR [{image}+{_fx_xmm_offset(slot)}]"
        dest, source = (register, memory) if direction == "ld" else (memory, register)
        lines.append(f" movdqa {dest}, {source}")
    return lines


_ENTER_FP_IDENTITY = (f" mov r9,[r14+{_RESULT_FP_ADDRESS_AT}]", " mov r8d,0")


def _restore_group_host_flags(ready, scratch="r11", *, published=False):
    # The epilogue overwrites the arithmetic flags. The Windows callback
    # also requires the original non-arithmetic bits before using home space.
    # A resident import already has the hardware flags in R10. The path
    # from the guest PUSHFQ to the callback only changes arithmetic flags.
    capture = [] if published else [" pushfq", f" pop {scratch}"]
    return [" mov r13,[rsp+512]", *capture, f" xor {scratch},r13",
            f" test {scratch},NOT 08D5h", f" jz {ready}", " push r13", " popfq", f"{ready}:"]


def _resident_control_words(reg, word="ax", offset=0, base="rsp"):
    control = f"{base}+{offset}" if offset else base
    return [f" mov {word},WORD PTR [{reg}]", f" mov WORD PTR [{control}],{word}",
            f" stmxcsr [{base}+{offset + 24}]"]


def _resident_fp_parts(pointer_at, *, saved_xmm8=False, kernel_returns=False):
    pointer = f"[r14+{pointer_at}]"
    floating = f"test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}"
    allowed = f"test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_RESIDENT_FP}"
    parked = f"[r14+{pointer_at - 36}]"  # after logical_root
    active = 160
    host_nonvolatile = 6
    # The unwind prologue and epilogue handle this lane when polling uses XMM8.
    saved_lane = 8 if saved_xmm8 else None

    def resident_header(reg, inactive="save_host_fp", *, parked=False):
        # The outer image owns x87. Only the control word and MXCSR in
        # the first 32 bytes of the scratch image are needed on reentry.
        check = [f" cmp DWORD PTR [{reg}+{active}],0", f" je {inactive}"]
        return check if parked else check + _resident_control_words(reg)

    cold_entry = [
        f" {floating}", " jz clear_host_x87_source",
        f" {allowed}", " jz save_host_fp", f" mov r13,{pointer}",
        *resident_header("r13"),
        *([] if kernel_returns else
          _transfer_native_sse("rsp", "st", _HOST_XMM_FIRST, first=host_nonvolatile, skip=saved_lane)),
        f" mov [rsp+{_HOST_X87_SOURCE_AT}],r13",
        " jmp lookup_entry", "save_host_fp:", " fxsave [rsp]", "clear_host_x87_source:",
        f" mov QWORD PTR [rsp+{_HOST_X87_SOURCE_AT}],0",
    ]
    # Host SSE is current at every entry. The x87 image stays in the enclosing
    # scope until a full restore needs it, while the guest x87 remains live.
    enter = [
        # Address lookup leaves the host source set by cold_entry intact.
        "enter_guest:", f" cmp QWORD PTR [rsp+{_HOST_X87_SOURCE_AT}],0", " je enter_saved_fp",
        *_transfer_native_sse(f"r14+{_FP_IMAGE_AT}", "ld"),
        " jmp enter_fp_identity", "enter_saved_fp:", f" {floating}", " jz enter_registers",
        f" fxrstor [r14+{_FP_IMAGE_AT}]",
        *_transfer_native_sse("rsp", "ld", 16, first=_HOST_XMM_FIRST),
        f" fldenv [r14+{_FP_ENV_AT}]",
        "enter_fp_identity:", *_ENTER_FP_IDENTITY,
    ]
    publish = [
        # Use a separate marker internally so the public exit ABI stays 4.
        f" cmp DWORD PTR [r14+44],{_RESIDENT_SERVICE_EXIT}", " jne publish_full_fp",
        f" mov DWORD PTR [r14+44],{_SERVICE_EXIT}",
        # An uninterrupted integer run cannot change x87 masks or R9.
        # A guest fault, FP instruction or observer clears the parked state.
        *([f" cmp DWORD PTR {parked},0", " jne import_sse_saved"] if kernel_returns else []),
        f" {floating}", " jz leave_host",
        f" {allowed}", " jz publish_full_fp", f" mov r13,{pointer}",
        # Only masked guest exceptions may remain in the hardware while C runs.
        f" fnstcw WORD PTR [rsp+{_CONTROL_SCRATCH_AT}]",
        f" movzx eax,WORD PTR [rsp+{_CONTROL_SCRATCH_AT}]", " and eax,3Fh",
        " cmp eax,3Fh", " jne publish_full_fp",
        f" mov [r14+{_RESULT_FP_ADDRESS_AT}],r9",
        *_transfer_native_sse(f"r14+{_FP_IMAGE_AT}", "st"),
        f" cmp DWORD PTR [r13+{active}],0", " jne restore_host_sse",
        *_copy_x87_image("r13", "rsp"),
        f" mov DWORD PTR [r13+{active}],1",
        "restore_host_sse:", " ldmxcsr [rsp+24]",
        *(["import_sse_saved:", " test r11,r11", " jnz continue_import"] if kernel_returns else []),
        *_transfer_native_sse("rsp", "ld", _HOST_XMM_FIRST, first=host_nonvolatile, skip=saved_lane),
        " jmp leave_host",
        "publish_full_fp:", f" {floating}", " jz leave_host",
        *([f" cmp DWORD PTR {parked},0", " je publish_sse_live",
           " call load_import_sse", "publish_sse_live:"] if kernel_returns else []),
        f" mov [r14+{_RESULT_FP_ADDRESS_AT}],r9", f" fxsave [r14+{_FP_IMAGE_AT}]",
        "restore_host:", f" {floating}", " jz leave_host",
        f" mov rdx,[rsp+{_HOST_X87_SOURCE_AT}]", " test rdx,rdx", " jz restore_host_image",
        " mov rax,rsp", " call native_fill_host_x87", "restore_host_image:",
        " fxrstor [rsp]", f" {allowed}", " jz leave_host", f" mov r13,{pointer}",
        f" mov DWORD PTR [r13+{active}],0",
    ]
    # A real observer needs the x87 part of the deferred guest snapshot.
    # Preserve the guest SSE captured at the service exit and the current
    # Windows SSE state. The latter can have changed while the service ran.
    flush = [
        "PUBLIC native_flush_resident_fp", "native_flush_resident_fp PROC FRAME",
        " sub rsp,520", " .allocstack 520", " .endprolog",
        " fxsave [rsp]", f" lea r9,[rcx+{_FP_IMAGE_AT}]",
        *_copy_x87_image("r9", "rsp"), *_copy_x87_image("rsp", "rdx"),
        " fxrstor [rsp]", f" mov DWORD PTR [rdx+{active}],0",
        " add rsp,520", " ret", "native_flush_resident_fp ENDP",
    ]
    materialize = [
        "native_fill_host_x87 PROC",
        # Complete the image only when FXRSTOR is needed. Its volatile XMM
        # lanes can retain the current bits; MXCSR already holds the host value.
        *_transfer_native_sse("rax", "st", host_nonvolatile)[1:],
        *_copy_x87_image("rax", "rdx", scratch="rcx"),
        # A full host restore also needs the upper host registers that stayed live.
        *_transfer_native_sse("rax", "st", 16, first=_HOST_XMM_FIRST),
        f" mov QWORD PTR [rax+{_HOST_X87_SOURCE_AT}],0",
        " ret", "native_fill_host_x87 ENDP",
    ]
    return cold_entry, enter, publish, flush + materialize, resident_header


def emit_lines(roots, rows, owner, polls, returns, retry_labels, fp_identity, fp_addresses,
               producers, exit_history, indirect, domains, external_calls, argument_deltas, max_depth, tails,
               divides, repeats, single_strings, post_service, exception_entries, frame_bases,
               frame_setups, frame_calls, call_frame_bases,
               seh_returns, runtime_calls, runtime_fp_targets, shared_returns, trace_points, fp_resumes,
               computed, nv2a, ports, windows_cache, debug_calls, debug_slides, implicit_returns, overlapping_rets,
               argument_targets, frame_pacing, recursive, growth_sites, word_reuses, increment_reuses, leaf_save_af, leaf_restore_af,
               font_upload, mmx_instructions, mmx_tags, apu_operations, apu_pairs, apu_volume_regions,
               private_flag_windows, entry_aliases,
               adjacent_tails, adjacent_returns, branch_fallthroughs, packet_words, packet_trailers, direct_services,
               unaligned_sse_loads, movie_close, frame_motion, pose,
               shared, tail_sources, mixed_tails, frame_publication_variants, cpu_control, legacy_fp, crt_jumps,
               record_shortcut, poll_masks, post_instruction_branches, battle_camera, patched_calls, movie_decode,
               retry_exits=(), window_transition=False, disc_anchor=False, pose_environment_pairs=None,
               scaled_store=False, computed_tails=None, indexed_call_targets=None, resident_calls=(), kernel_returns=(),
               pose_status_reads=(), pose_status_tests=(), argument_delta_variants=None, grid_middle=False,
               pose_slot_sources=None, poll_resumes=(),
               argument_return_sites=None, poll_flag_sources=None, identity_ram=None,
               signed_divide_by_three=None, *, service_call_indices, scans=(), sound_returns=None,
               matrix_body=frozenset(), matrix_observers=frozenset(), import_sse_stops=()):
    callback_notification = _QUEUE_CALLBACK_ENTRY in roots
    if callback_notification and (
        _QUEUE_CALLBACK_STORE not in rows
        or bytes(rows[_QUEUE_CALLBACK_STORE][1].bytes) != bytes.fromhex("c60001")
    ):
        raise ValueError("The original title queue callback store changed")
    signed_divide_by_three = signed_divide_by_three or {}
    poll_flag_sources = poll_flag_sources or {}
    poll_compare_flags = {}
    compare_sources = {}
    register_compares = {}
    poll_counters = {}
    mix_poll_start = None
    computed_tails = computed_tails or {}
    indexed_call_targets = indexed_call_targets or {}
    argument_delta_variants = argument_delta_variants or {}
    entries = sorted({*roots, *(target for _, target in polls), *exception_entries, *entry_aliases,
                      *growth_sites, *post_service,
                      *({_FRAME_WAIT_PC} if frame_pacing else ()),
                      *((street_native_c.GRID_DRAW,) if grid_middle else ())})
    all_tails = tails | {pc: pc for pc in adjacent_tails}
    all_pair_entries = (set(entries) | set(shared) | set(all_tails.values())
                        | {pc for _, pc in fp_resumes}
                        | {pc for values in returns.values() for pc in values}
                        | {pc for table in (computed, computed_tails, indirect, indexed_call_targets)
                           for targets in table.values() for pc in targets})
    apu_pair = _apu_pair_available(rows, apu_operations, all_pair_entries)
    apu_loop = apu_pair and _apu_loop_available(rows, apu_operations, all_pair_entries)
    apu_edges = {(_APU_PAIR_BACKEDGE, _APU_PAIR_ENTRY)} if apu_pair else set()
    if apu_loop:
        apu_edges.add((_APU_LOOP_BACKEDGE, _APU_LOOP_ENTRY))
    if apu_edges:
        poll_sources = {pc for pc, _ in polls}
        other_handoffs = (set(runtime_calls) | set(patched_calls) | set(debug_calls)
                          | set(trace_points[0]) | set(trace_points[1]) | set(trace_points[2]))
        altered_branches = set(poll_masks) | set(branch_fallthroughs) | set(tails)
        for backedge, head in apu_edges:
            other_polls = {pc for pc, target in polls if (pc, target) != (backedge, head)}
            if ((backedge, head) not in polls or backedge in altered_branches
                    or any(head <= pc <= backedge for pc in other_handoffs | other_polls)):
                raise ValueError(f"The APU loop's scheduler boundary changed at {backedge:#x}")
    packed_volume_commits = _APU_PAIR_WRITES if apu_pair else ()
    if apu_loop:
        packed_volume_commits += (_APU_LOOP_COMMIT,)
    apu_tail_flags = (_apu_tail_flags(rows, packed_volume_commits, all_pair_entries,
                                     other_handoffs | poll_sources | set(all_tails) | set(post_instruction_branches))
                      if apu_pair else {})
    packed_volume_slots = {commit: _apu_volume_argument_slots(commit) for commit in packed_volume_commits}
    packed_volume_sites = {pc: slots for commit, slots in packed_volume_slots.items()
                           for pc in apu_volume_regions[commit]}
    tail_owners = {pc: frozenset(tail_sources[pc]) for pc in tails}
    tail_owners.update((pc, frozenset((fn,))) for pc, fn in adjacent_tails.items())
    rebound_tails = {pc for pc, target in all_tails.items()
                     if frame_bases.get(target) == _FRAME_FROM_GPR and tail_owners[pc] & frame_bases.keys()}
    computed_rebinds = {pc: tuple(target for target in targets if frame_bases.get(target) != _FRAME_FROM_SEH)
                        for pc, targets in computed_tails.items()}
    incoming_tails = defaultdict(list)
    for pc, target in all_tails.items():
        incoming_tails[target].append(pc)
    for pc, targets in computed_tails.items():
        tail_owners[pc] = frozenset((owner[pc],))
        for target in targets:
            incoming_tails[target].append(pc)
    targets_at = _CALL_RETURNS_AT + 4 * max_depth
    arguments_at = targets_at + 4 * max_depth
    direction_at = arguments_at + 4 * max_depth
    call_bases_at = direction_at + 4
    restore_bp_at = {rows[pc][0].end_address for pc in call_frame_bases}
    published_bp_at = call_bases_at + 4 * max_depth
    if recursive:
        direction_at = _LOG_DIRECTION_AT
        published_bp_at = direction_at + 4
    published_seh_at = published_bp_at + 4
    runtime_link_at = published_seh_at + 4
    trace_entries_at = runtime_link_at + 4
    trace_details_at = trace_entries_at + 4
    trace_resume_at = trace_details_at + 4
    entry_trace, before_trace, after_trace, trace_events = trace_points
    control_sites, sti_releases = cpu_control
    pose_fp, pose_integer = pose
    pose_environment_pairs = pose_environment_pairs or {}
    pose_environment_compares = pose_environment_pairs.keys()
    pose_value_compares = {pc for pc in pose_environment_compares if pose_fp[pc] == 1}
    pose_environment_sites = set(pose_environment_pairs.values()) | pose_environment_compares
    pose_hardware_sites = pose_value_compares | {pose_environment_pairs[pc] for pc in pose_value_compares}
    pose_slot_sources = pose_slot_sources or {}
    reuse_compares = {pc for pc, load in pose_environment_pairs.items() if load in pose_slot_sources}
    remember_compares = {pc for sources in pose_slot_sources.values() for pc in sources}
    control_operations = set(control_sites.values())
    if sti_releases:
        control_operations.add("release_sti")
    private_flag_ends = {sites[-1] for sites in private_flag_windows.values()}
    private_flag_resumes = set(entries) & {pc for sites in private_flag_windows.values() for pc in sites[1:]}
    fp_resume_at = _fp_resume_offset(max_depth, trace_events, recursive)
    parked = f"[r14+{fp_resume_at + 12}]"
    waiter_clock = fp_resume_at + 16
    resident = _resident_fp_parts(fp_resume_at + 48, saved_xmm8=bool(poll_masks),
                                  kernel_returns=bool(kernel_returns))
    fp_resume_pcs = {pc for _, pc in fp_resumes}
    matrix_resumes = (matrix_body & fp_resume_pcs) - {_ROTATION_INPUT}
    first_matrix_observer = min(matrix_observers, default=None)
    if not pose_environment_compares <= fp_resume_pcs:
        raise ValueError("Native shared pose environment needs the original FP resume entry")
    word_captures = set(word_reuses.values())
    increment_writes = set(increment_reuses.values())
    cursor = f"[r14+{_LOG_CURSOR_AT}]" if recursive else f"[r14+{_CALL_DEPTH_AT}]"
    cursor_reg = "r13" if recursive else "r13d"
    advance = f" lea r13,[r13+{_LOG_RECORD_BYTES}]" if recursive else " lea r13d,[r13+1]"
    retreat = f" lea r13,[r13-{_LOG_RECORD_BYTES}]" if recursive else " lea r13d,[r13-1]"
    empty = f" cmp r13,[r14+{_LOG_BEGIN_AT}]" if recursive else " test r13d,r13d"
    return_slot, target_slot, argument_slot, base_slot = (
        ("[r13]", "[r13+4]", "[r13+8]", "[r13+12]") if recursive else
        tuple(f"[r14+r13*4+{at}]" for at in (_CALL_RETURNS_AT, targets_at, arguments_at, call_bases_at))
    )

    def body_entry(pc):
        return "frame_wait_entry" if frame_pacing and pc == _FRAME_WAIT_PC else loc(pc)

    def native_entry(pc):
        return f"trace_entry_{pc:08X}" if pc in entry_trace else body_entry(pc)

    argument_return_sites = argument_return_sites or {}

    def call_entry(pc, stack_return=None):
        only_return = argument_return_sites.get(pc)
        if pc in argument_targets and (only_return is None or stack_return in (None, only_return)):
            return f"argument_call_{pc:08X}"
        return native_entry(pc)

    linked_sites = runtime_calls & indirect.keys()
    shared_targets = set(indirect[min(linked_sites)]) if linked_sites else set()
    rebind_targets = {target for call_targets in (indirect, indexed_call_targets)
                      for pc, targets in call_targets.items() for target in targets
                      if call_frame_bases.get(pc, 0) & frame_bases.get(target, 0)}
    fixed_handlers = set(returns) | set(incoming_tails) | set().union(*tail_owners.values())
    shared_only = shared_targets - fixed_handlers
    return_handlers = fixed_handlers | shared_targets
    patched_returns = {rows[pc][0].end_address: stack for pc, (stack, _) in patched_calls.items()}
    # The original RET has already read the guest stack. A single internal
    # continuation needs only the live journal and its known return address.
    # The other callers of the generic router already saved their flags.
    alternate_returns = {owner[pc] for pc in implicit_returns} | set().union(*tail_owners.values())
    quiet_returns = {}
    if recursive:
        for function in fixed_handlers - shared_targets - alternate_returns:
            destinations = returns.get(function, ())
            if not incoming_tails[function] and 1 <= len(destinations) <= 2:
                if not patched_returns.keys() & destinations:
                    quiet_returns[function] = tuple(sorted(destinations))
    quiet_destinations = {pc for destinations in quiet_returns.values() for pc in destinations}
    # The return router uses R10 for the guest return word and R13 for
    # the journal. Its comparisons do not touch AX, R11 or control flags.
    # AL holds OF and AH holds SF/ZF/AF/PF/CF until the selected return.
    save_return_flags = [" mov r11,rax", *_PACK_ARITHMETIC]
    restore_return_flags = [*_UNPACK_ARITHMETIC, " mov rax,r11"]
    minimum_indexed_returns = 64

    def normal_return_targets(functions):
        return {pc for fn in functions for pc in returns.get(fn, ()) if pc not in patched_returns}

    wide_returns = any(
        len(normal_return_targets(functions)) >= minimum_indexed_returns
        for handlers in (({fn} for fn in fixed_handlers), overlapping_rets.values(), tail_owners.values())
        for functions in handlers
    )
    publish_seh = f" mov [r14+{published_seh_at}],ebp"
    publish_base = [f" mov [r14+{published_bp_at}],ebp", publish_seh]
    if repeats:
        layout = ROOT/"vendor/xboxrecomp/src/kernel/xbox_memory_layout.h"
        mmio_base = int(re.search(r"(?m)^#define XBOX_NV2A_BASE (0x[0-9A-Fa-f]+)u\b",
                                  layout.read_text(encoding="utf-8"))[1], 16)
    if nv2a:
        hook = ROOT/"vendor/xboxrecomp/src/nv2a/nv2a_mmio_hook.c"
        source = hook.read_text(encoding="utf-8")
        nv2a_base, nv2a_size = (
            int(re.search(rf"(?m)^#define NV2A_MMIO_{key}\s+(0x[0-9A-Fa-f]+)u\b",
                          source)[1], 16) for key in ("BASE", "SIZE")
        )
    result = [
        ".code", "PUBLIC native_group_code_begin,native_group_code_end",
        "native_group_code_begin LABEL BYTE", "PUBLIC native_run_group", "native_run_group PROC FRAME",
    ]
    if polls:
        result[:0] = ["include smt9_scan_win64.inc",
                      "EXTERN GetTickCount64:PROC", "EXTERN smt9_scan_waiter_gate:PROC",
                      "EXTERN smt9_scan_apc_eligible:PROC", "EXTERN g_nv2a:QWORD",
                      "EXTERN nv2a_pb_publish_progress_worker:PROC", "EXTERN nv2a_fifo_wake_worker:PROC"]
    if poll_masks:
        tables = [".const"]
        for mask in sorted(set(poll_masks.values())):
            tables.append(f"native_poll_mask_{mask} LABEL BYTE")
            for start in range(0, 256, 32):
                tables.append(" BYTE " + ",".join(str(value & mask) for value in range(start, start + 32)))
        result[:0] = tables
    if nv2a:
        nv2a_widths = sorted({op.size * 8 for pc in nv2a for op in rows[pc][1].operands if op.type == X86_OP_MEM})
        result[:0] = [f"EXTERN nv2a_guest_{access}{width}:PROC"
                      for width in nv2a_widths for access in ("read", "write")]
        if 32 in nv2a_widths:
            result[:0] = ["EXTERN nv2a_pfb_wbc_read:DWORD", "EXTERN nv2a_user_dma_get:DWORD",
                          "EXTERN nv2a_user_dma_put:DWORD", "EXTERN nv2a_user_put_worker:PROC",
                          "EXTERN user_read:PROC", "EXTERN pfb_write:PROC"]
            if not polls:
                result.insert(0, "EXTERN g_nv2a:QWORD")
    apu_reads = {data[1] for kind, data in apu_operations.values() if kind == "read"}
    if apu_operations:
        result.insert(0, "EXTERN g_apu_state:QWORD")
    if callback_notification:
        result.insert(0, "EXTERN smt9_queue_callback_complete:PROC")
    if apu_reads:
        result.insert(0, "EXTERN apu_read_adapter:PROC")
    if _APU_VP_FIFO_FREE in apu_reads:
        result[:0] = ["EXTERN g_dbg:BYTE", "EXTERN mcpx_apu_vp_free_bytes:DWORD"]
    if apu_pairs:
        result.insert(0, "EXTERN apu_write_generated_vp_sequence:PROC")
        if apu_pair:
            result[:0] = ["EXTERN apu_write_generated_volume_routing:PROC",
                          "EXTERN apu_write_generated_volume_format:PROC"]
        if apu_loop:
            result.insert(0, "EXTERN apu_write_generated_volume_select:PROC")
    if debug_calls:
        result.insert(0, "EXTERN recomp_debug_service:PROC")
    if legacy_fp:
        result.insert(0, "EXTERN smt9_native_x87_image:PROC")
    stack_flags = {ins.mnemonic for ins, _ in rows.values() if ins.mnemonic in _STACK_FLAGS}
    queries_cpuid = any(ins.mnemonic == "cpuid" for ins, _ in rows.values())
    if stack_flags:
        result[:0] = ["EXTERN smt9_native_read_eflags:PROC", "EXTERN smt9_native_write_eflags:PROC"]
    if queries_cpuid:
        result.insert(0, "EXTERN smt9_native_cpuid:PROC")
    for operation in sorted(control_operations):
        result.insert(0, f"EXTERN {_CPU_CONTROL_CALLS[operation]}:PROC")
    ui_quad_targets = argument_targets & _UI_QUAD_ARGUMENT_TARGETS
    if ui_quad_targets:
        result[:0] = ["EXTERN smt9_select_original_ui_quad:PROC",
                      "EXTERN smt9_apply_original_ui_quad:PROC"]
    if argument_targets - ui_quad_targets:
        result.insert(0, "EXTERN smt9_apply_call_arguments:PROC")
    if frame_pacing:
        result.insert(0, "EXTERN smt9_game_frame_interval:PROC")
    if battle_camera:
        result.insert(0, "EXTERN smt9_battle_camera_constant:PROC")
    if scaled_store:
        result.insert(0, "EXTERN smt9_native_scaled_store:PROC")
    if movie_close:
        result.insert(0, "EXTERN smt9_movie_close:PROC")
    if window_transition:
        result.insert(0, "EXTERN smt9_prepare_window_transition:PROC")
    if disc_anchor:
        result.insert(0, "EXTERN smt9_disc_anchor_x:PROC")
    if movie_decode:
        result.insert(0, "EXTERN smt9_movie_decode_frame:PROC")
    if pose_fp:
        result[:0] = ["EXTERN smt9_native_pose_extend:PROC", "EXTERN smt9_native_pose_compare:PROC"]
    if linked_sites and runtime_fp_targets:
        result.insert(0, "EXTERN smt9_native_stage_group_fp:PROC")
    reads_clock = any(ins.mnemonic == "rdtsc" for ins, _ in rows.values())
    if reads_clock:
        result.insert(0, "EXTERN xbox_ReadTimeStampCounter:PROC")
    port_forms = {(rows[pc][1].mnemonic, width) for pc, (width, _) in ports.items()}
    for operation, service in (("in", "xbox_PortRead"), ("out", "xbox_PortWrite")):
        if any(op == operation for op, _ in port_forms):
            result.insert(0, f"EXTERN {service}:PROC")
    if indirect or external_calls:
        header = (ROOT/"config/recomp_types.h").read_text(encoding="utf-8")
        mask = int(re.search(r"(?m)^#define ICALL_TRACE_SIZE (\d+)$", header)[1]) - 1
        if mask < 0 or mask & (mask + 1):
            raise ValueError("Native indirect trace needs a power-of-two ring")
        result[:0] = ["EXTERN g_icall_trace:DWORD", "EXTERN g_icall_count:QWORD"]
    host_saved=("r15","r14","r13","r12","rbx","rsi","rdi","rbp")
    for reg in host_saved:
        result.extend((f" push {reg}",f" .pushreg {reg}"))
    frame_bytes = _HOST_STACK_BYTES + ((8 * apu_pairs + 15) & ~15)
    dispatch_scratch = frame_bytes
    if linked_sites or wide_returns or argument_delta_variants:
        frame_bytes += 16
    # A resident import calls Windows with the group's working lanes.
    # Keep the caller's lanes in their original FX slots, visible to unwind.
    xmm_save = []
    xmm8_restore = ()
    for lane in (range(6, _HOST_XMM_FIRST) if kernel_returns else ([8] if poll_masks else [])):
        at = _fx_xmm_offset(lane)
        xmm_save += [f" movdqa XMMWORD PTR [rsp+{at}],xmm{lane}", f" .savexmm128 xmm{lane},{at}"]
    if poll_masks:
        xmm8_restore = (f" movdqa xmm8,XMMWORD PTR [rsp+{_fx_xmm_offset(8)}]",)
    result += [
        f" sub rsp,{frame_bytes}", f" .allocstack {frame_bytes}", *xmm_save, " .endprolog",
        " pushfq", " pop r13", " mov [rsp+512],r13",
        " mov r14,rcx", " mov r15,rdx", " mov [r14+56],rsp", " mov DWORD PTR [r14+44],0",
        *([f" mov DWORD PTR {parked},0"] if kernel_returns else []),
        *(resident[0] if resident_calls else
          [f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}", " jz lookup_entry", " fxsave [rsp]"]),
        "lookup_entry:",
    ]
    if trace_events:
        result += [f" mov eax,[r14+{trace_resume_at}]", " test eax,eax", " jz lookup_guest_pc",
                   f" mov DWORD PTR [r14+{trace_resume_at}],0"]
        result.extend(_emit_address_lookup(range(1, len(trace_events) + 1), "eax", "trace_resume_greater",
                                           lambda site: f"enter_trace_{site}", "invalid_entry"))
        for site in range(1, len(trace_events) + 1):
            result += [f"enter_trace_{site}:", f" lea r13,trace_resume_{site}", " jmp enter_guest"]
        result.append("lookup_guest_pc:")
    if fp_resumes or adjacent_returns or 4 in crt_jumps.values():
        result += [f" mov r13,[r14+{fp_resume_at}]", " test r13,r13", " jnz enter_guest"]
    result.append(" mov eax,[r14+40]")
    # The PC table validates EAX before enter_pc. Other entries,
    # including explicit exception and trace continuations, use enter_guest.
    sound_returns = sound_returns or {}
    sound_branches = {pc + 4 for pc in sound_returns.values()}
    sound_escapes = set()
    if sound_returns:
        result.insert(0, "EXTERN smt9_native_continue_sound:PROC")
        if polls:
            result.insert(0, "EXTERN smt9_scan_rebind_thread_window:PROC")
        starts = set(sound_returns.values())
        lo, hi = min(starts), max(starts)
        side_entries = [pc for pc in entries if lo <= pc <= hi and pc not in starts]
        if not starts <= set(entries):
            raise ValueError("Missing sound service return in the native entry table")
    entry_labels = {
        pc: (f"divide_poll_resume_{pc:08X}" if pc in poll_resumes and pc == _DIVIDE_POLL_EDGE[0] else
             _fp_resume_label(pc) if pc in pose_environment_compares or (
                 pc == _WORD_TEST_EDGE[0] and pc in poll_resumes) else
             f"enter_private_flags_{pc:08X}" if pc in private_flag_resumes else loc(pc))
        for pc in entries
    }
    scan_entries = {}
    if _TABLE_SCAN_EDGE in scans:
        # A divide handler can resume anywhere inside the table walk.
        end, start = _TABLE_SCAN_EDGE
        scan_entries = {pc: f"scan_entry_{pc:08X}" for pc in entries if start < pc <= end}
        entry_labels.update(scan_entries)
    entry_lookup, entry_data = _emit_native_pc_lookup(
        entry_labels,
        "guest_entry", "eax", "r13", "invalid_entry", ready="enter_pc" if sound_returns else "enter_guest",
        priority_pcs=post_service)
    result.extend(entry_lookup)
    if sound_returns:
        result += ["enter_pc:", f" lea edx,[rax-{imm(lo)}]", f" cmp edx,{imm(hi - lo)}", " ja enter_guest"]
        for pc in side_entries:
            result += [f" cmp eax,{imm(pc)}", " je enter_guest"]
        # Each verified return begins with CMP [EAX], imm. Only a fault
        # can observe the entry flags before CMP replaces all six bits.
        result += [f" cmp QWORD PTR [rsp+{_HOST_X87_SOURCE_AT}],0", " je enter_saved_fp",
                   "enter_sound_cmp:", f" mov DWORD PTR [r14+44],{_SOUND_SSE_IN_FRAME}",
                   *_ENTER_FP_IDENTITY, " jmp enter_gprs"]
    result += ["invalid_entry:", " mov DWORD PTR [r14+44],3", " jmp restore_host"]
    enter_fp = [f" fxrstor [r14+{_FP_IMAGE_AT}]",
                *(_transfer_native_sse("rsp", "ld", 16, first=_HOST_XMM_FIRST) if resident_calls else ()),
                f" fldenv [r14+{_FP_ENV_AT}]",
                *_ENTER_FP_IDENTITY]
    result += (resident[1] if resident_calls else
               ["enter_guest:", f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}", " jz enter_registers", *enter_fp])
    # The frame supplies six arithmetic flags. Guest DF lives separately.
    # The entry, its private reload or the first instruction replaces EAX.
    def enter_registers(*, import_return=False):
        return [*_restore_arithmetic_flags("WORD PTR [r14+28]", ax_overwritten=True),
                *(["enter_gprs:"] if sound_returns and not import_return else []),
                " mov r10,[r14]",
                *(f" mov {reg},[r10+{offset}]" for reg, offset in _GPR_REGISTERS
                  if not import_return or reg != "eax"),
                " mov ebp,[r14+36]", " jmp r13"]

    result += ["enter_registers:", *enter_registers()]
    import_landings = {}
    import_targets = {rows[pc][0].end_address for pc in kernel_returns}
    import_heads = {}

    def publish_identity(pc):
        reached = exit_history[pc]
        # Floating segments already start with the supplied environment.
        if reached == {0}:
            return ""
        source = imm(producers[next(iter(reached))]) if len(reached) == 1 else "r8d"
        return f" mov DWORD PTR [r14+{_RESULT_FP_PRODUCER_AT}],{source}"

    def trace_event(site):
        _, pc, kind, _, _ = trace_events[site - 1]
        enabled = trace_entries_at if kind == "ENTER" else trace_details_at
        return [" mov r10d,ecx", f" mov ecx,[r14+{enabled}]", f" jrcxz trace_skip_{site}",
                " mov ecx,r10d", f" mov DWORD PTR [r14+40],{imm(pc)}",
                f" mov DWORD PTR [r14+48],{site}", publish_identity(pc),
                f" mov DWORD PTR [r14+44],{_TRACE_EXIT}", " jmp publish",
                f"trace_skip_{site}:", " mov ecx,r10d", f"trace_resume_{site}:"]

    def trace_indirect():
        return [" mov r13,QWORD PTR [g_icall_count]", f" and r13d,{imm(mask)}",
                " lea r10,g_icall_trace", " mov DWORD PTR [r10+r13*4],r11d",
                " inc QWORD PTR [g_icall_count]"]

    domain_counts = Counter(targets for pc, targets in indirect.items() if pc not in linked_sites)

    def publish_service(pc, *, flags_on_stack=False):
        operands = []
        if pc not in direct_services:
            operands.append(" mov [r14+48],r11d")
            if pc not in argument_delta_variants:
                operands.append(f" lea r13d,[r12+{argument_deltas[pc]}]")
            elif pc in linked_sites:
                # The service branch removed the pending journal record.
                # Read its argument pointer from the same slot.
                operands.extend((f" mov {cursor_reg},{cursor}", f" mov r13d,{argument_slot}"))
            if pc not in argument_delta_variants or pc in linked_sites:
                operands.append(f" mov QWORD PTR [r14+{_POLL_OBSERVED_AT}],r13")
        service_exit = _RESIDENT_SERVICE_EXIT if pc in resident_calls else _SERVICE_EXIT
        publication = "publish_stacked_flags" if flags_on_stack else "publish"
        # The service exit reports the first descriptor for this call PC.
        # Other exits continue to report a guest address in the same field.
        first_call = service_call_indices[pc]
        if pc in sound_returns:
            if service_exit != _RESIDENT_SERVICE_EXIT or flags_on_stack:
                raise ValueError(f"Unexpected sound service exit at {pc:#x}")
            # Verified direct CALL. R13 survives the Win64 service and is
            # otherwise scratch once the guest registers have been published.
            # Publish the producer before reusing R8D for the Win64 argument.
            result = [*operands, publish_identity(pc), f" mov r8d,{imm(first_call)}",
                      f" lea r13,{entry_labels[pc + 5]}", " pushfq",
                      f" cmp DWORD PTR [r14+44],{_SOUND_SSE_IN_FRAME}", " je publish_integer_sound",
                      " mov [r14+40],r8d"]
            publication = "publish_stacked_flags"
        else:
            result = [*operands, f" mov DWORD PTR [r14+40],{imm(first_call)}", publish_identity(pc)]
        if kernel_returns and service_exit == _RESIDENT_SERVICE_EXIT:
            # R11 no longer holds the guest target. Use the same label as
            # PC lookup, including any resume-specific instruction prefixes.
            if pc in kernel_returns:
                result.append(f" lea r11,{entry_labels[rows[pc][0].end_address]}")
            else:
                result.append(" mov r11d,0")
        return [*result, f" mov DWORD PTR [r14+44],{service_exit}", f" jmp {publication}"]

    edge_owners = {fn for choices in frame_publication_variants.values() for fn in choices}
    edge_owners.update(fn for choices in mixed_tails.values() for fn in choices)
    edge_owners.update(fn for choices in argument_delta_variants.values() for fn in choices)

    def tail_transfer(pc, target=None):
        callers = tail_owners[pc]
        dynamic = target is not None
        if not dynamic:
            target = all_tails[pc]
        tracked = bool(callers & frame_bases.keys())
        # An untracked tail has only the existing published SEH value.
        # Its physical EBP can still belong to an enclosing private caller.
        lines = [publish_seh] if tracked else []
        lines += [f" mov {cursor_reg},{cursor}", f" mov DWORD PTR {return_slot},{imm(pc | _TAIL_RETURN)}"]
        if dynamic or target in edge_owners:
            lines.append(f" mov DWORD PTR {target_slot},{imm(target)}")
        if tracked:
            lines.append(f" mov {base_slot},ebp")
        target_base = frame_bases.get(target)
        if target_base == _FRAME_FROM_GPR:
            entry = rows[target][0]
            # As for a direct call from a frameless routine, the conventional
            # prologue saves the live caller's EBP on the original stack.
            # A frameless tail may otherwise replace it with a stale
            # publication from a completed callee and has no local to restore.
            if tracked or entry.end_address not in frame_setups or (
                    entry.mnemonic, entry.op_str) != ("push", "ebp"):
                lines.append(f" mov ebp,[r14+{published_bp_at}]")
        elif dynamic and target_base is None:
            lines.append(f" mov ebp,[r14+{published_bp_at}]")
        elif target_base == _FRAME_FROM_SEH and not tracked:
            lines.append(f" mov ebp,[r14+{published_seh_at}]")
        return [*lines, advance, f" mov {cursor},{cursor_reg}", f" jmp {native_entry(target)}"]

    def transfer_lines(pc):
        if pc not in mixed_tails:
            return tail_transfer(pc)
        return [f" jmp native_choose_tail_{pc:08X}"]

    def owner_lookup(prefix, routes):
        # Read the existing call journal without changing guest RFLAGS.
        # RCX is available for JRCXZ while its guest value lives in R11D.
        root, select = f"{prefix}_root", f"{prefix}_select"
        lines = [" mov r11d,ecx", f" mov {cursor_reg},{cursor}"]
        if recursive:
            lines.extend((f" mov rcx,[r14+{_LOG_BEGIN_AT}]", " not rcx", " lea rcx,[rcx+r13+1]"))
        else:
            lines.append(" mov ecx,r13d")
        lines.extend((f" jrcxz {root}", retreat, f" mov r10d,{target_slot}", f" jmp {select}",
                      f"{root}:", f" mov r10d,[r14+{fp_resume_at + 8}]", f"{select}:"))
        for fn, route in sorted(routes.items()):
            match, skip = f"{prefix}_{fn:08X}", f"{prefix}_next_{fn:08X}"
            lines += [f" lea ecx,[r10-{imm(fn)}]", f" jrcxz {match}", f" jmp {skip}",
                      f"{match}:", " mov ecx,r11d", f" jmp {route}", f"{skip}:"]
        lines += [" mov ecx,r11d", " jmp invalid_logical_owner"]
        return lines

    def shared_publication(pc, variants):
        prefix = f"publication_{pc:08X}"
        done = f"{prefix}_done"
        actions = {True: publish_base, False: (publish_seh,), None: ()}
        destinations = {choice: f"{prefix}_mode_{index}" for index, choice in enumerate(actions)}
        lines = owner_lookup(prefix, {fn: destinations[choice] for fn, choice in variants.items()})
        for choice in sorted(set(variants.values()), key=lambda value: (value is not None, bool(value))):
            lines += [f"{destinations[choice]}:", *actions[choice], f" jmp {done}"]
        return [*lines, f"{done}:"]

    def push_guest_dword(labels, value):
        if identity_ram:
            # The Win64 mapping guards the wrapped high page. Preserve the
            # original ESP until the displacement store actually succeeds.
            return [*labels, f" mov DWORD PTR [r15+r12-4],{value}",
                    " lea r12d,[r12-4]"]
        return [" lea r10d,[r12-4]", *labels,
                f" mov DWORD PTR [r15+r10],{value}", " mov r12d,r10d"]

    def select_argument_address(pc, register):
        # Shared Xbox call instructions can have different argument prefixes.
        # Select the existing archive's stack boundary using its journal owner.
        prefix = f"argument_boundary_{pc:08X}"
        variants = argument_delta_variants[pc]
        destinations = {delta: f"{prefix}_delta_{delta}" for delta in set(variants.values())}
        lines = [f" mov DWORD PTR [rsp+{dispatch_scratch}],r11d"]
        lines.extend(owner_lookup(prefix, {fn: destinations[delta] for fn, delta in variants.items()}))
        for delta in sorted(destinations):
            lines.extend((f"{destinations[delta]}:", f" lea {register},[r12+{delta}]", f" jmp {prefix}_done"))
        lines.extend((f"{prefix}_done:", f" mov r11d,DWORD PTR [rsp+{dispatch_scratch}]"))
        return lines

    def indirect_lookup(targets, label, hit, miss):
        if len(targets) <= 3:
            # Small lists need only their original equality comparisons.
            instructions = [line for target in targets
                            for line in (f" cmp r11d,{imm(target)}", f" je {hit(target)}")]
            instructions.append(f" jmp {miss}")
        else:
            instructions = _emit_address_lookup(targets, "r11d", f"{label}_greater", hit, miss)
        return [f"{label}:", *instructions]

    flag_writes = {"add", "sub", "cmp", "neg"}
    # Register INC/DEC leave CF unchanged. IMUL and logical instructions can
    # leave flags undefined. Only cross them on the way to a full overwrite.
    flag_independent_ops = {"mov", "movsx", "movzx", "lea", "xchg", "not", "nop", "cdq",
                            "inc", "dec", "imul", "and", "or", "xor", "test"}
    dead_arithmetic_flags = set()
    plain_fallthroughs = {}
    register_divides = {}
    divide_save = [" pushfq", " pop r11"]
    divide_restore = _restore_arithmetic_flags("r11d", "r10")
    scan_starts = {edge[1]: polls[edge] for edge in scans}
    scan_ends = {edge[0] for edge in scans}
    bind_window = f" mov r13,[r14+{_POLL_WINDOW_AT}]"
    ordered_rows = sorted(rows.items())
    local_returns = {}
    dispatch_sites = {}
    pending_return = None
    for a, (i, row) in ordered_rows:
        if pending_return is not None:
            # The previous direct CALL ended in a jump. Only its validated
            # return may enter here. FP retries and ordinary entries keep
            # their own labels on the far side of the return instructions.
            if pending_return == (a, len(result)):
                local_returns[a] = len(result)
                result.append("")
            pending_return = None
        plain_fallthrough = False
        hardware_divide = None
        after=a+i.size
        if record_shortcut and a == _RECORD_SHORTCUT_SCAN:
            result.extend(_record_shortcut_lines())
        if (a in fp_resume_pcs and a not in increment_reuses and a not in pose_environment_compares
                and a not in pose_status_reads and a not in matrix_resumes and a not in poll_resumes):
            label = _fp_resume_label(a)
            result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
        if a in import_targets and entry_labels[a] == loc(a):
            import_heads[a] = len(result) + 1
        result.append(f"{loc(a)}: ; {row.mnemonic} {row.op_str}")
        if a in import_sse_stops:
            # Preserve guest flags, including entry CF, without a POPFQ.
            result += [" push rcx", f" mov ecx,DWORD PTR {parked}", f" jrcxz sse_live_{a:08X}",
                       " push rax", " call load_import_sse", " pop rax", f"sse_live_{a:08X}:", " pop rcx"]
        if a == 0xE8E63 and _TABLE_SCAN_EDGE in scans:
            result.append(bind_window)
        if a == _SOUND_SCAN_EDGE[1] and _SOUND_SCAN_EDGE in scans:
            # A serviced or restored TEST owns the incoming AF, just as
            # an uninterrupted iteration owns the saved CMP result.
            result += [" pushfq", " pop r11"]
        if a in scan_starts:
            # All external entries and serviced iterations bind the real window.
            result += [bind_window, f"repeat_{scan_starts[a]}:"]
            resource_body = len(result)
        if grid_middle and a == street_native_c.GRID_MIDDLE:
            result += [f" mov DWORD PTR [r14+40],{imm(a)}", publish_identity(a),
                       f" mov DWORD PTR [r14+44],{_GRID_MIDDLE_EXIT}", " jmp publish"]
            continue
        first_guest_instruction = len(result)
        if a in sti_releases:
            result.extend(_cpu_control_lines("release_sti"))
        call_guard_skip = None
        if a in growth_sites:
            guard_start = len(result)
            # A full cursor plus the stored bias is zero. LEA preserves guest flags.
            # JRCXZ can only reach the local branch to the existing growth exit.
            full, ready = f"log_full_{a:08X}", f"log_ready_{a:08X}"
            result += [" mov r10,rcx", f" mov r13,{cursor}", f" mov rcx,[r14+{_LOG_LIMIT_BIAS_AT}]",
                       " lea rcx,[rcx+r13]", f" jrcxz {full}", " mov rcx,r10",
                       f" jmp {ready}", f"{full}:", f" jmp grow_log_{a:08X}", f"{ready}:"]
            call_guard_skip = len(result) - 4
        if font_upload and a == _FONT_UPLOAD_CAPTURE:
            # Claim the next call's existing data slot before the capture.
            # Direct calls leave this word intact until their caller returns.
            result += [f" mov {cursor_reg},{cursor}", " lea r10d,[ecx+06Ch]",
                       "PUBLIC native_font_upload_read", "native_font_upload_read LABEL BYTE",
                       " mov r11d,DWORD PTR [r15+r10]", f" mov DWORD PTR {argument_slot},r11d"]
        if font_upload and a == _FONT_UPLOAD_PUSH:
            result += [f" mov {cursor_reg},{cursor}", f" mov r11d,DWORD PTR {argument_slot}"]
            for label, value in (("native_font_upload_pitch", "01Ch"), ("native_font_upload_data", "r11d")):
                result.extend(push_guest_dword((f"PUBLIC {label}", f"{label} LABEL BYTE"), value))
        if movie_close and a == movie_frame.CLOSE_ENTRY:
            result += [" lea r10d,[r12+4]", "PUBLIC native_movie_close_read",
                       "native_movie_close_read LABEL BYTE", " mov r10d,DWORD PTR [r15+r10]",
                       " pushfq", " pop r11", " call native_movie_close", " push r11", " popfq"]
        if window_transition and a == 0x10D6E9:
            result += [" pushfq", " pop r11", " call native_window_transition", " push r11", " popfq"]
        if disc_anchor and a == _DISC_ANCHOR_CALL:
            result.extend(_disc_anchor_lines())
        if a in before_trace:
            result.extend(trace_event(before_trace[a]))
        if a in private_flag_windows:
            result += [" pushfq", " pop r11"]
        if a in leaf_save_af:
            # Preserve all incoming flags until a faulting operand succeeds.
            result += [" pushfq", " pop r13"]
        if i.is_stack_jump:
            result += [*mark(a), " mov r10d,[r15+r12]", " lea r12d,[r12+4]"]
        if _SOUND_SCAN_EDGE in scans and a == 0x1BE207:
            # The first argument load has no preceding ADD to publish.
            result += [bind_window, " lea r10d,[r12+4]", "PUBLIC native_sound_initial_argument",
                       "native_sound_initial_argument LABEL BYTE", " mov r11d,[r15+r10]",
                       " jmp sound_compare"]
        elif _SOUND_SCAN_EDGE in scans and a == 0x1BE20B:
            # The edited TEST preserves CMP's AF on the negative exit.
            result += [f" jns {loc(after)}", "sound_negative:", " pushfq", " pop r10",
                       " and r11d,010h", " and r10d,NOT 010h", " or r10d,r11d",
                       " push r10", " popfq", f" jmp {loc(i.jump_target)}", " ALIGN 16"]
        elif _SOUND_SCAN_EDGE in scans and a == 0x1BE212:
            result += [" lea r10d,[r12+4]", *mark(a), " mov r11d,[r15+r10]",
                       "sound_compare:", " cmp ecx,r11d"]
        elif _SOUND_SCAN_EDGE in scans and a == _SOUND_SCAN_EDGE[0]:
            result.extend(_sound_scan_branch(polls[_SOUND_SCAN_EDGE], loc(after)))
        elif a in pose_integer:
            if pose_integer[a]:
                result.append(pose_integer[a])
        elif i.is_call:
            call_body = len(result)
            plain_direct_guard = (i.call_target is not None and call_guard_skip is not None
                                  and call_body == call_guard_skip + 4
                                  and a not in frame_publication_variants
                                  and a not in argument_delta_variants and a not in crt_jumps)
            if a in frame_publication_variants:
                result.extend(shared_publication(a, frame_publication_variants[a]))
            elif a in frame_calls:
                result.extend(publish_base if all(frame_calls[a].values()) else (publish_seh,))
            if kind := crt_jumps.get(a):
                buf = f"native_jump_buffer_{a:08X}"
                result += [f"PUBLIC {buf}", f"{buf} LABEL BYTE", " mov r11d,DWORD PTR [r15+r12]"]
                if kind == 1:
                    value = f"native_jump_value_{a:08X}"
                    result += [" lea r10d,[r12+4]", f"PUBLIC {value}", f"{value} LABEL BYTE",
                               " mov r10d,DWORD PTR [r15+r10]",
                               f" mov QWORD PTR [r14+{_POLL_OBSERVED_AT}],r10"]
                result += [" mov DWORD PTR [r14+48],r11d", f" mov DWORD PTR [r14+40],{imm(a)}",
                           publish_identity(a), f" mov DWORD PTR [r14+44],{_CRT_JUMP_EXIT}", " jmp publish"]
                if kind == 1:
                    continue
                resume = f"native_setjmp_call_{a:08X}"
                result += [f"PUBLIC {resume}", f"{resume} LABEL BYTE"]
            if i.call_target is None:
                setup, operand, reads = _lower_operands(row, identity_ram=identity_ram, fold_displacement=True)
                if setup:
                    result.append(" " + setup)
                if reads:
                    label = f"native_call_target_{a:08X}"
                    result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
                result.append(f" mov r11d,{operand}")
            stack_return = patched_calls[a][0] if a in patched_calls else after
            result.extend(push_guest_dword(mark(a), imm(stack_return)))
            if movie_decode and a == movie_frame.DECODE_CALL:
                result += [" pushfq", " pop r11", " call native_movie_decode", " lea r12d,[r12+8]",
                           " test r10d,r10d", " js movie_decode_failed", " push r11", " popfq",
                           f" jmp {loc(after)}", "movie_decode_failed:", " mov eax,r10d",
                           " push r11", " popfq", f" jmp {loc(movie_frame.DECODE_ERROR)}"]
                continue
            if a in external_calls and a not in linked_sites:
                if a in argument_delta_variants:
                    result.extend(select_argument_address(a, "r13d"))
                    result.append(f" mov QWORD PTR [r14+{_POLL_OBSERVED_AT}],r13")
                traced = a not in direct_services
                if traced:
                    result += [" pushfq", *trace_indirect()]
                service = publish_service(a, flags_on_stack=traced)
                if a in kernel_returns:
                    # Reserve a private reload just after the unconditional
                    # exit. Guest entries and fault retries skip this prefix.
                    address = service.index(f" lea r11,{entry_labels[after]}")
                    import_landings[after] = len(result) + address, len(result) + len(service)
                    service += ["", "", ""]
                result.extend(service)
                continue
            if a in argument_delta_variants:
                result.extend(select_argument_address(a, "r10d"))
            cursor_reload = len(result)
            result += [f" mov {cursor_reg},{cursor}", f" mov DWORD PTR {return_slot},{imm(after)}"]
            if a in call_frame_bases or any(fn in frame_bases for fn in shared.get(a, (owner[a],))):
                result.append(f" mov {base_slot},ebp")
            if i.call_target is None:
                result.append(f" mov {target_slot},r11d")
                if a not in argument_delta_variants:
                    result.append(f" lea r10d,[r12+{argument_deltas[a]}]")
                result.append(f" mov {argument_slot},r10d")
            elif i.call_target in edge_owners:
                result.append(f" mov DWORD PTR {target_slot},{imm(i.call_target)}")
            result += [advance, f" mov {cursor},{cursor_reg}"]
            if i.call_target is not None:
                if base := call_frame_bases.get(a):
                    if base == _FRAME_PUBLISH_LIVE_SEH:
                        result.append(f" mov [r14+{published_seh_at}],ebp")
                    else:
                        published_at = published_seh_at if base == _FRAME_FROM_SEH else published_bp_at
                        result.append(f" mov ebp,[r14+{published_at}]")
                # This is the same return address the guest stack now contains.
                result.append(f" jmp {call_entry(i.call_target, stack_return)}")
                if plain_direct_guard:
                    # The guard holds the cursor in R13. The plain call body
                    # leaves R13 intact until it starts writing the record.
                    # Its MOV/LEA/JMP encodings are at most 11 bytes each. Up
                    # to 11, plus MOV RCX,R10, fit the 127-byte JRCXZ range.
                    instructions = [line for line in result[call_body:] if line.startswith(" ")]
                    if len(instructions) <= 11 and all(
                            line.startswith((" mov ", " lea ", " jmp ")) for line in instructions):
                        del result[cursor_reload]
                        if a in local_returns and not any(
                                line.startswith(" ") for line in result[local_returns[a]:guard_start]):
                            # This return just popped one record into R13. Land after
                            # the capacity check and before the original guest push.
                            # Independent entries still take the guard and jump over
                            # the restore to log_ready, including after log growth.
                            local_returns[a] = call_body - 1
                            result.insert(call_body - 1, "")
                        else:
                            del result[call_guard_skip:call_body]
                            result += [f"log_full_{a:08X}:", f" jmp grow_log_{a:08X}"]
                if (recursive and a not in patched_calls and after in returns.get(i.call_target, ())
                        and after not in quiet_destinations and after not in adjacent_returns
                        and after not in after_trace and not (record_shortcut and after == _RECORD_SHORTCUT_SCAN)):
                    pending_return = after, len(result)
            else:
                # The guest target and return write are complete. Only the
                # native selection needs comparisons, so preserve guest flags.
                result += [" pushfq", *trace_indirect(), " pop r10"]
                targets = indirect[a]
                if a in indexed_call_targets or rebind_targets.intersection(targets):
                    result.append(f" mov r13d,{call_frame_bases.get(a, 0)}")
                if a in indexed_call_targets:
                    indexed = indexed_call_targets[a]
                    result += [f" cmp DWORD PTR [r14+{runtime_link_at}],0", " je dispatch_runtime_service",
                               f" jmp runtime_frame_domain_{domains[indexed]:08X}"]
                elif a in linked_sites:
                    result.append(" jmp dispatch_runtime_call")
                elif domain_counts[targets] > 1:
                    result.append(f" jmp icall_domain_{domains[targets]:08X}")
                else:
                    result.extend(indirect_lookup(targets, f"icall_domain_{domains[targets]:08X}",
                                                  lambda target: f"icall_to_{target:08X}", "invalid_group_icall"))
        elif a in branch_fallthroughs:
            taken = f"taken_adjacent_branch_{a:08X}"
            result += [f" {row.mnemonic} {taken}", f" jmp native_fallthrough_{after:08X}", f"{taken}:"]
            if a in tails:
                result.extend(transfer_lines(a))
            else:
                poll = polls.get((a, i.jump_target))
                result.append(f" jmp {f'poll_{poll}' if poll else loc(i.jump_target)}")
        elif a in tails and i.is_branch:
            if i.is_cond_jump:
                taken = f"taken_tail_{a:08X}"
                result += [f" {row.mnemonic} {taken}", f" jmp {loc(after)}", f"{taken}:"]
            result.extend(transfer_lines(a))
        elif a in computed:
            setup, operand, memory = _lower_operands(row)
            if setup:
                result.append(" " + setup)
            if memory:
                result.extend(mark(a))
            result.append(f" mov r11d,{operand}")
            targets = computed[a]
            native_tails = computed_tails.get(a, ())
            if targets or native_tails:
                # R11D holds the guest target. Only comparisons follow until
                # the chosen edge restores AX and the six arithmetic flags.
                result += [" mov r10,rax", *_PACK_ARITHMETIC]
                restore_computed = [*_UNPACK_ARITHMETIC, " mov rax,r10"]
                miss = f"computed_tail_{a:08X}"
                hit = lambda pc: f"computed_{a:08X}_{pc:08X}"
                result.extend(_emit_address_lookup(sorted((*targets, *native_tails)), "r11d",
                                                   f"computed_ge_{a:08X}", hit, miss))
                for pc in targets:
                    poll = polls.get((a, pc))
                    result += [f"{hit(pc)}:", *restore_computed,
                               f" jmp {f'poll_{poll}' if poll else loc(pc)}"]
                for pc in native_tails:
                    result += [f"{hit(pc)}:", f" cmp DWORD PTR [r14+{runtime_link_at}],0",
                               f" je {miss}", *restore_computed, *tail_transfer(a, pc)]
                result += [f"{miss}:", *restore_computed]
            result += [" mov [r14+48],r11d", f" mov DWORD PTR [r14+40],{imm(a)}",
                       publish_identity(a), f" mov DWORD PTR [r14+44],{_INDIRECT_TAIL_EXIT}", " jmp publish"]
        elif i.is_branch:
            poll = polls.get((a, i.jump_target))
            target = f"poll_{poll}" if poll else loc(i.jump_target)
            if a in sound_branches:
                # Each unmatched row continues to the next call. Rejoin
                # ordinary execution with all guest lanes on any other edge.
                if poll or row.mnemonic not in ("je", "jne"):
                    raise ValueError(f"Unexpected sound comparison at {a:#x}")
                if row.mnemonic == "je":
                    sound_escapes.add(i.jump_target)
                    result.append(f" je sound_escape_{i.jump_target:08X}")
                else:
                    sound_escapes.add(after)
                    result += [f" jne {target}", f" jmp sound_escape_{after:08X}"]
            elif windows_cache and a == _WINDOWS_CACHE_BRANCH:
                # The Windows C condition selects a path without publishing
                # new guest flags. Restore them before either original edge.
                result += [" js cache_mount_failed", " push r11", " popfq",
                           f" jmp {loc(after)}", "cache_mount_failed:",
                           " push r11", " popfq", f" jmp {target}"]
            elif a in retry_exits:
                result.extend(_retry_exit_lines(a, target, loc(after)))
            elif i.mnemonic == "loop":
                # The unprefixed Xbox form decrements ECX without changing EFLAGS.
                done = f"counter_done_{a:08X}"
                result += [" lea ecx,[rcx-1]", f" jecxz {done}", f" jmp {target}",
                           f"{done}:", f" jmp {loc(after)}"]
            elif i.mnemonic == "jecxz":
                # The native target may be outside the count branch's rel8 range.
                taken = f"counter_zero_{a:08X}"
                result += [f" jecxz {taken}", f" jmp {loc(after)}", f"{taken}:", f" jmp {target}"]
            else:
                result += [f" {i.mnemonic if i.is_stack_jump else row.mnemonic} {target}"]
        elif i.is_ret or a in implicit_returns:
            function = owner[a]
            if i.is_ret:
                pop_size = 4
                if row.operands:
                    arg, = row.operands
                    assert arg.type == X86_OP_IMM and 0<=arg.imm<=65535
                    pop_size += arg.imm
                result += [*mark(a), " mov r10d,[r15+r12]", f" lea r12d,[r12+{pop_size}]"]
            else:
                # The C body leaves the frame without executing a guest RET.
                # Peek past any tail frames for the physical continuation.
                result += [" mov r10d,0"]
                if function in return_handlers or a in overlapping_rets:
                    scan, done = f"implicit_return_{a:08X}", f"implicit_return_ready_{a:08X}"
                    result += [*save_return_flags, f" mov {cursor_reg},{cursor}",
                               f"{scan}:", empty, f" jz {done}", retreat,
                               f" test DWORD PTR {return_slot},{imm(_TAIL_RETURN)}", f" jnz {scan}",
                               f" mov r10d,{return_slot}", f"{done}:"]
            if a in seh_returns:
                result.append(publish_seh)
            if a in exit_history:
                result.append(publish_identity(a))
            if a in overlapping_rets:
                if i.is_ret:
                    result.extend(save_return_flags)
                result.append(f" jmp return_from_shared_{a:08X}")
            elif function in return_handlers:
                handler = "return_from_runtime_root" if function in shared_only else f"return_from_{function:08X}"
                if i.is_ret:
                    if function not in quiet_returns:
                        result.extend(save_return_flags)
                    if recursive and function not in shared_targets and function not in alternate_returns:
                        dispatch_sites[function] = len(result)
                result.append(f" jmp {handler}")
            else:
                assert function in roots
                result.append(" jmp return_to_host")
        elif a in repeats:
            # A byte tail after AND ECX,3 is empty when ZF is set. Only
            # branch from the AND. Independent entries have their own flags.
            byte_tail = (row.mnemonic == "rep movsb" and a - 3 in rows
                         and rows[a - 3][0].bytes_hex == "83e103"
                         and result[-2] == " and ecx, 3" and result[-1].startswith(f"{loc(a)}: ;"))
            if byte_tail:
                result.insert(-1, f" jz repeat_done_{a:08X}")
            result.extend(_repeat_lines(a, row.mnemonic, direction_at, mmio_base))
            if byte_tail:
                result.append(f"repeat_done_{a:08X}:")
        elif row.mnemonic in _REPEAT_COMPARE:
            result.extend(_repeat_compare_lines(a, row.mnemonic, direction_at))
        elif a in single_strings:
            result.extend(_single_string_lines(a, *single_strings[a], direction_at))
        elif a in nv2a:
            result.extend(_nv2a_lines(row, mark, nv2a_base, nv2a_size))
        elif a in packet_words:
            result.extend(_packet_word_lines(a, packet_words[a]))
        elif a in unaligned_sse_loads:
            setup, operands, _ = _lower_operands(row, identity_ram=identity_ram, fold_displacement=True)
            dest, mem = operands.split(", ", 1)
            if setup:
                result.append(" " + setup)
            if row.mnemonic == "movaps":
                result += [*mark(a), f" movups {dest},{mem}"]
            else:
                result += [*mark(a), f" movups xmm8,{mem}", f" {row.mnemonic} {dest},xmm8"]
        elif callback_notification and a == _QUEUE_CALLBACK_STORE:
            result += [*mark(a), " mov BYTE PTR [r15+rax],1",
                       " pushfq", " pop r11", " mov r10d,eax",
                       " call native_queue_callback_complete", " push r11", " popfq"]
        elif a in apu_operations:
            result.extend(_apu_lines(row, mark, apu_operations[a], apu_pair, apu_loop,
                                     packed=packed_volume_sites.get(a), defer_flags=a in apu_tail_flags))
        elif a in ports:
            result.extend(_port_lines(row, *ports[a]))
        elif a in control_sites:
            result.extend(_cpu_control_lines(control_sites[a]))
        elif row.mnemonic in _STACK_FLAGS:
            result.extend(_stack_flags_lines(a, row.mnemonic))
        elif row.mnemonic == "cpuid":
            result.extend(_cpuid_lines())
        elif a in debug_calls:
            result += [" pushfq", " pop r11", " call native_debug_service", " push r11", " popfq"]
        elif a in debug_slides:
            # The existing release path steps over this diagnostic byte.
            continue
        elif row.mnemonic == "rdtsc":
            # The game divides this clock by the Xbox frequency. Reuse the
            # Windows clock with the same units, including across a restore.
            result += [" pushfq", " pop r11", " call native_read_clock",
                       " mov eax,r10d", " shr r10,32", " mov edx,r10d", " push r11", " popfq"]
        elif poll_masks and a == _LZS_DEAD_SIGN_BRANCH:
            pass
        elif poll_masks and a == _LZS_CONTROL_SHIFT:
            setup, operands, _ = _lower_operands(row)
            memory = operands.partition(",")[0]
            write = f"native_lzs_control_write_{a:08X}"
            # A packed shift keeps the previous EFLAGS at either access
            # and leaves the shifted control word available to both tests.
            result += [" " + setup, *mark(a), f" movd xmm8,{memory}", " psrld xmm8,1", " movd r13d,xmm8",
                       f"PUBLIC {write}", f"{write} LABEL BYTE", f" mov {memory},r13d"]
        elif poll_masks and a in _LZS_CONTROL_TESTS:
            # TEST operates on a byte; the isolated mask must contribute to PF.
            if _LZS_CONTROL_TESTS[a]:
                result.extend(_logical_with_auxiliary_flag(" test r10b,1", (" mov r10d,r13d", " shr r10d,8")))
            else:
                result.extend(_logical_with_auxiliary_flag(" test r13b,1"))
        elif poll_masks and a in (0xEB563, 0xEB593):
            _, operands, _ = _lower_operands(row)
            result.extend(_logical_with_auxiliary_flag(f" {row.mnemonic} {operands}"))
        elif poll_masks and a == _LZS_CONTROL_RELOAD:
            setup, operands, _ = _lower_operands(row)
            result += [" " + setup, *mark(a), f" mov {operands}", " mov r13d,edi"]
        elif poll_masks and a in _LZS_CURSOR_WRITES:
            setup, operand, _ = _lower_operands(row)
            # EBX already holds this frame slot. Keep the guest register and
            # commit the flags after the store, including on a write retry.
            result += [" " + setup, " lea r13d,[ebx+1]", *mark(a), f" mov {operand},r13d",
                       " mov r13d,ebx", " inc r13d"]
        elif a in increment_writes:
            setup, operand, _ = _lower_operands(row)
            if setup:
                result.append(" " + setup)
            # Delay the flag write until the guest store succeeds.
            write = f"native_frame_increment_write_{a:08X}"
            result += [*mark(a), f" mov r13d,{operand}", " lea r11d,[r13+1]",
                       f"PUBLIC {write}", f"{write} LABEL BYTE", f" mov {operand},r11d", " inc r13d"]
        elif a in word_reuses or a in increment_reuses:
            target = row.reg_name(row.operands[0].reg)
            result.append(f" mov {target},r13d")
            if a in increment_reuses and a in fp_resume_pcs:
                result.append(f"after_frame_reload_{a:08X}:")
        elif a in pose_status_reads:
            # The adjacent FCOMP committed the full status from this register.
            result += [" mov ax,r13w", f"after_pose_status_{a:08X}:"]
        elif row.mnemonic in ("mul", "bsf", "bsr"):
            result.extend(_native_integer_partial_flags(row, mark))
        elif windows_cache and a == _WINDOWS_CACHE_TEST:
            result += [" pushfq", " pop r11", " test ebx,ebx"]
        elif windows_cache and a == _WINDOWS_CACHE_DEC:
            setup, operand, _ = _lower_operands(row)
            if setup:
                result.append(" " + setup)
            # The accepted generated C adjusts only the ANSI length. Its
            # unused DEC flags do not replace the flags at the mount call.
            result += [" pushfq", " pop r11", *mark(a), f" dec {operand}", " push r11", " popfq"]
        elif row.mnemonic in ("cld", "std"):
            result.append(f" mov DWORD PTR [r14+{direction_at}],{int(row.mnemonic == 'std')}")
        elif a in divides:
            setup, operand, _ = _lower_operands(row)
            if setup:
                result.append(" " + setup)
            # DIV leaves arithmetic flags undefined. Preserve the project's
            # existing flags, including at the fault before any result write.
            hardware_divide = [*divide_save, *mark(a), f" {row.mnemonic} {operand}", *divide_restore]
            result.extend(hardware_divide)
        elif high_byte := _high_byte_memory_operand(row):
            high, parent, position = high_byte
            if row.mnemonic == "mov":
                result.extend(_high_byte_move_lines(row, high, position))
            else:
                setup, operands, _ = _lower_operands(row, high_byte_scratch="r10b")
                memory = operands.split(", ")[1 - position]
                if setup:
                    result.append(" " + setup)
                # REX can address the guest mapping but cannot name AH/BH/CH/DH.
                # Fault before altering flags, then use the two actual bytes.
                result += [*mark(a), f" mov r13b,{memory}", f" mov r10d,{parent}"]
                if row.mnemonic == "test":
                    result.extend(_logical_with_auxiliary_flag(" test r10b,r13b", (" shr r10d,8",)))
                else:
                    result += [" shr r10d,8", " cmp r10b,r13b" if position == 0 else " cmp r13b,r10b"]
        elif row.mnemonic in _PREFETCH_HINTS:
            continue
        elif row.mnemonic == "xlatb":
            result += [" movzx r10d,al", " lea r10d,[rbx+r10]", *mark(a),
                       " mov al,BYTE PTR [r15+r10]"]
        elif row.mnemonic == "leave":
            # Read before committing either pointer, just as for POP.
            result += [*mark(a), " mov r11d,DWORD PTR [r15+rbp]",
                       " lea r12d,[rbp+4]", " mov ebp,r11d"]
        elif row.mnemonic in _STACK_BANK_OPS:
            result.extend(_stack_bank_lines(a, row.mnemonic == "pushal"))
        elif row.mnemonic == "push":
            assert after in rows
            arg,=row.operands
            setup, op, reads = _lower_operands(row, identity_ram=identity_ram, fold_displacement=True)
            assert arg.size == 4
            if reads:
                assert arg.type == X86_OP_MEM
                if setup:
                    result.append(" "+setup)
                read_label=f"native_stack_input_{a:08X}"
                result += [f"PUBLIC {read_label}",f"{read_label} LABEL BYTE",f" mov r11d,{op}"]
                op = "r11d"
            else:
                assert arg.type in (X86_OP_REG, X86_OP_IMM)
            result.extend(push_guest_dword(mark(a), op))
        elif row.mnemonic == "pop":
            assert after in rows
            setup, op, reads = _lower_operands(row)
            if reads:
                # Keep ESP unchanged until the destination store succeeds.
                # An ESP-relative destination uses the post-pop address.
                result += [*mark(a), " mov r11d,DWORD PTR [r15+r12]"]
                if setup:
                    result.append(" " + setup)
                write = f"native_pop_store_{a:08X}"
                result += [f"PUBLIC {write}", f"{write} LABEL BYTE", f" mov {op},r11d",
                           " lea r12d,[r12+4]"]
                continue
            if a in packet_trailers:
                # Write the tag after the payload and shadow, including when
                # the producer's input overlaps the command buffer.
                for slot, (offset, value) in enumerate(_SINGLE_CONSTANT_PACKET_WORDS):
                    label = _packet_trailer_label(a, slot)
                    result += [f" lea r10d,[eax{offset:+d}]", f"PUBLIC {label}", f"{label} LABEL BYTE",
                               f" mov DWORD PTR [r15+r10],{imm(value)}"]
            result += [*mark(a),f" mov {op},DWORD PTR [r15+r12]"]
            if op != "r12d":
                result += [" lea r12d,[r12+4]"]
        elif a in legacy_fp:
            restoring, narrow = legacy_fp[a]
            setup, operand, _ = _lower_operands(row)
            if restoring:
                label = _fp_wait_label(a)
                result += [f"PUBLIC {label}", f"{label} LABEL BYTE", " fwait"]
            previous = exit_history[a]
            identity = "r8d" if len(previous) > 1 else imm(producers[next(iter(previous))])
            result.extend(_legacy_fp_lines(a, restoring, narrow, setup, operand, identity,
                                           host_xmm_live=bool(resident_calls)))
        elif row.mnemonic in _BIT_TEST:
            result.extend(_bit_test_lines(row, mark))
        else:
            # The hardware memory instruction can use the existing wrap view.
            # Publish its 32-bit x87 address only after the access succeeds.
            fold_displacement = (a not in pose_fp and
                                 (a not in fp_addresses or
                                  (a not in frame_motion and a not in battle_camera and a != _SCALED_STORE_PC)))
            setup, op, reads = _lower_operands(
                row, identity_ram=identity_ram, fold_displacement=fold_displacement)
            form = _x87_form(row)
            if a in matrix_body:
                if setup:
                    raise ValueError(f"Rotation matrix address setup changed at {a:#x}")
                if a == _ROTATION_INPUT:
                    result.append(" lea r10,[r15+rbp]")
                op = op.replace("[r15 + rbp", "[r10").replace("[r15 + rax", "[r11")
            if frame_pacing and a == _FRAME_INTERVAL_PC:
                # The helper returns a float in XMM0. Keep the original guest
                # metadata and use x87 for the stack write and its exceptions.
                result += [" pushfq", " pop r11", " call native_frame_interval", " push r11", " popfq",
                           f" mov DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}],r10d"]
                op = f"DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}]"
            scale_this_store = scaled_store and a == _SCALED_STORE_PC
            explicit_wait = (a in frame_motion or a in battle_camera or scale_this_store
                             or (a in pose_fp and a not in pose_environment_compares))
            if form in ("register", "wait", "load_control") or explicit_wait:
                label = _fp_wait_label(a)
                result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
            if explicit_wait:
                result.append(" fwait")
            if form == "load_control":
                # FLDCW delivers an earlier pending exception before reading
                # its operand. Capture the guest word exactly once.
                result.append(" fwait")
            if a in pose_value_compares:
                result += [f"native_pose_operand_{a:08X}:"]
            if setup:
                result.append(" "+setup)
            if (reads or a in mmx_instructions) and a not in frame_motion and a not in pose_fp and not scale_this_store:
                result.extend(mark(a))
            if a in pose_fp:
                if not setup:
                    raise ValueError(f"Native pose needs an original stack address at {a:#x}")
                result.extend(_pose_fp_lines(a, pose_fp[a], op, a in pose_environment_sites,
                                             ax_overwritten=pose_fp[a] == 2 and after in pose_status_reads,
                                             status_test=a in pose_status_tests,
                                             hardware_pair=a in pose_hardware_sites,
                                             slot_sources=tuple(producers[pc] for pc in pose_slot_sources.get(a, ())),
                                             reuse_slot=a in reuse_compares,
                                             remember_slot=producers[a] if a in remember_compares else None))
            elif a in frame_motion:
                result.extend(_frame_motion_lines(a, frame_motion[a], op))
            elif scale_this_store:
                if setup or not reads:
                    raise ValueError("Native scaled x87 store requires an absolute destination")
                # Convert to binary32 and scale with the Windows SSE environment.
                # Keep the top and its tag live until the guest store succeeds.
                result += [
                    " pushfq", " pop r11", " call native_scaled_store",
                    " mov r13,r10", " shr r13,32", " jz native_scaled_store_ready",
                    f" mov DWORD PTR [r14+40],{imm(a)}", " mov DWORD PTR [r14+48],r13d",
                    f" mov DWORD PTR [r14+44],{_X87_EXCEPTION_EXIT}", publish_identity(a),
                    " push r11", " popfq", " jmp publish",
                    "native_scaled_store_ready:", " push r11", " popfq",
                    *mark(a), f" mov {op},r10d",
                    f" fnstenv [rsp+{_RETRY_ENV_AT}]", *_pose_pop_commit(False, preserve_conditions=True),
                    " push r11", " popfq",
                ]
            elif a in battle_camera:
                fp = _battle_camera_fp_label(a)
                # Read the original operand under its guest fault label.
                # The helper uses the saved Windows floating-point environment.
                result += [f" mov r10d,{op}", f" mov r13d,{battle_camera[a][1]}",
                           " pushfq", " pop r11", " call native_battle_camera_constant", " push r11", " popfq",
                           f" mov DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}],r10d",
                           f"PUBLIC {fp}", f"{fp} LABEL BYTE", f" fld DWORD PTR [rsp+{_CONTROL_SCRATCH_AT}]"]
            elif form == "register":
                # Preserve the original operand order, pop bit and FOP.
                result.append(" db " + ",".join(imm(byte) for byte in row.bytes))
            elif form == "wait":
                result.append(" fwait")
            elif form == "reset":
                result.extend(_x87_reset_lines())
            elif form == "load_control":
                # The earlier FWAIT has handled pending exceptions before this
                # guest read. The private raw word can feed the hardware load.
                result += [f" mov r13w,{op}", f" mov WORD PTR [r14+{_RAW_CONTROL_AT}],r13w",
                           f" fldcw WORD PTR [r14+{_RAW_CONTROL_AT}]"]
            elif row.mnemonic in ("rcl", "rcr", "rol"):
                # Capstone can omit the implicit 1 from the printed operand.
                result.append(f" {row.mnemonic} {op.partition(',')[0]},1")
            elif row.mnemonic in _ATOMIC_COMPARE_EXCHANGE:
                # Keep the title lifter's InterlockedCompareExchange contract
                # between Windows threads and use the host comparison flags.
                result.append(f" lock cmpxchg {op}")
            elif row.mnemonic in ("movntps", "movntq"):
                # The existing C store is coherent and supports unaligned destinations.
                store = "movups" if row.mnemonic == "movntps" else "movq"
                result.append(f" {store} {op}")
            else:
                if len(result) == first_guest_instruction and not reads:
                    if row.mnemonic in flag_writes:
                        dead_arithmetic_flags.add(a)
                    plain_fallthrough = row.mnemonic in flag_independent_ops
                simple_lea = _simple_lea(row) if row.mnemonic == "lea" else None
                result.append(f" {row.mnemonic} {op}".rstrip() if simple_lea is None else simple_lea)
            if a in matrix_body and a in (_ROTATION_INPUT, _ROTATION_OUTPUT):
                result.append(" lea r11,[r15+rax]")
            if a in word_captures:
                # The only way to the candidate word is through this read.
                # A scheduler back edge reenters at the read itself.
                result.append(" mov r13d,eax")
            if a in leaf_restore_af:
                # The faultable operation has committed. Preserve its entire
                # result even when it wrote only AL or a memory operand.
                result += [" mov r11,rax", " lahf", " mov al,r13b", " and al,010h",
                           *_MERGE_LOGICAL_AF, " mov rax,r11"]
            if a in frame_setups:
                result.extend(publish_base)
            if a in mmx_tags:
                result.append(f" mov WORD PTR [r14+{_MMX_TAGS_AT}],{mmx_tags[a]}")
            # Only publish a completed x87 instruction. A fault in the memory
            # operand still observes the producer from the preceding prefix.
            if a in fp_identity and a not in remember_compares:
                result.append(f" mov r8d,{imm(producers[a])}")
            elif a in matrix_body and i.end_address == first_matrix_observer:
                # The first deferred producer discards the caller's identity.
                result.append(" mov r8d,0")
            if a in fp_addresses and a not in pose_fp:
                argument = next(o for o in row.operands if o.type == X86_OP_MEM)
                if setup:
                    result.append(" mov r9d,r10d")
                else:
                    register = row.reg_name(argument.mem.base)
                    if argument.mem.index:
                        raise ValueError(f"Missing wrapped x87 address at {a:#x}")
                    displacement = argument.mem.disp
                    if register and displacement:
                        base = _GUEST_ADDRESS_REGISTERS[register]
                        sign = "+" if displacement > 0 else "-"
                        result.append(f" lea r9d,[{base}{sign}{imm(abs(displacement))}]")
                    else:
                        address = ("r12d" if register == "esp" else register) if register else imm(displacement & 0xffffffff)
                        result.append(" mov r9d," + address)
        if a in private_flag_ends:
            # The pack changes only arithmetic flags. R11 still holds the
            # full entry flags through the last faultable guest store.
            result += _restore_arithmetic_flags("r11d", "r10")
        if a in tails and not i.is_branch:
            result.extend(transfer_lines(a))
        if a in post_instruction_branches:
            result.append(f" jmp {loc(post_instruction_branches[a])}")
        emitted = result[first_guest_instruction:] if a in poll_flag_sources else []
        if len(emitted) == 1:
            branch = poll_flag_sources[a]
            if emitted[0].startswith(" cmp ") or emitted[0] in (" test dl, dl", " test ax, ax"):
                poll_compare_flags[branch] = emitted[0]
                if row.mnemonic == "cmp" and emitted[0] == " cmp " + _lower_operands(row)[1]:
                    compare_sources[branch] = row
                if branch == _MIX_POLL_BRANCH:
                    mix_poll_start = first_guest_instruction
            elif row.mnemonic == "dec" and emitted[0] == f" dec {row.op_str}":
                poll_counters[branch] = "r" + row.op_str[1:]
        if a in scan_ends and a != _SOUND_SCAN_EDGE[0]:
            if any("r13" in line or line.startswith(" call ") for line in result[resource_body:]):
                raise ValueError("Resource scan no longer preserves its window")
        if a in poll_compare_flags or a in poll_counters:
            # An altered branch may add other flag producers before polling.
            label = polls.get((a, i.jump_target))
            if result[first_guest_instruction:] != [f" {row.mnemonic} poll_{label}"]:
                poll_compare_flags.pop(a, None)
                poll_counters.pop(a, None)
        if plain_fallthrough and len(result) == first_guest_instruction + 1:
            plain_fallthroughs[a] = after
        if a == 0x2FCBE9 and 0x2FCBE2 not in all_pair_entries:
            # The graphics table address uses only ESI and leaves flags intact.
            # Keep the load before both operations and TEST next to JE. An
            # independent entry at LEA must still use the incoming flags.
            table_test = " test eax, eax"
            table_address = [f"{loc(0x2FCBE2)}: ; lea esi, [esi*4 + 0x30c2d8]", " lea esi, [rsi*4 + 030c2d8h]"]
            table_branch = [f"{loc(a)}: ; je 0x2fcbfc", f" je {loc(0x2FCBFC)}"]
            if (result[-6:] == [f"{loc(0x2FCBE0)}: ; test eax, eax", table_test, *table_address, *table_branch]
                    and 0x2FCBE2 not in post_instruction_branches.values()
                    and not any(ins.jump_target == 0x2FCBE2 or ins.call_target == 0x2FCBE2
                                for ins, _ in rows.values())):
                result[-5:-2] = [*table_address, table_test]
        if hardware_divide and a in signed_divide_by_three:
            sign, load = signed_divide_by_three[a]
            _, move = rows[load]
            _, move_operands, _ = _lower_operands(move)
            move_line = f" mov {move_operands}"
            original = [f"{loc(sign)}: ; cdq ", " cdq",
                        f"{loc(load)}: ; mov {move.op_str}", move_line,
                        f"{loc(a)}: ; {row.mnemonic} {row.op_str}", *hardware_divide]
            # Only group plain fallthrough. The MOV and DIV keep their
            # original labels, including for exception and archive entries.
            if result[-len(original):] == original:
                join = f"native_divide_done_{a:08X}"
                insert_at = len(result) - len(original) + 2
                result[insert_at:insert_at] = [
                    move_line, *_signed_divide_by_three_lines(), f" jmp {join}"]
                result.append(f"{join}:")

        if (hardware_divide and row.operands[0].type == X86_OP_REG
                and result[first_guest_instruction:] == hardware_divide
                and not any(a in sites for sites in private_flag_windows.values())):
            register_divides[a] = first_guest_instruction, len(result)

    mix_target_overwrites = _MIX_POLL_TARGET in dead_arithmetic_flags
    divides_with_live_context_flags = set()
    # A plain register-only prefix cannot observe the incoming arithmetic flags.
    # Follow actual assembly fallthrough, stopping before any extra emitted code.
    next_pc = None
    for pc, _ in reversed(ordered_rows):
        if (next_pc in dead_arithmetic_flags and plain_fallthroughs.get(pc) == next_pc
                and not (record_shortcut and next_pc == _RECORD_SHORTCUT_SCAN)):
            dead_arithmetic_flags.add(pc)
        next_pc = pc

    def return_target(pc):
        return f"native_after_call_{pc:08X}" if pc in adjacent_returns else loc(pc)

    def return_base(pc):
        return [f" mov ebp,{base_slot}"] if pc in restore_bp_at else []

    def return_lines(pc):
        lines = [f"return_{pc:08X}:", f" mov {cursor},{cursor_reg}"]
        if pc not in dead_arithmetic_flags or pc in after_trace or pc in adjacent_returns:
            lines.extend(restore_return_flags)
        else:
            lines.append(" mov rax,r11")
        if pc in quiet_destinations and pc in after_trace:
            lines.append(f"return_flags_ready_{pc:08X}:")
        lines.extend(return_base(pc))
        if pc in after_trace:
            lines.extend(trace_event(after_trace[pc]))
        return lines

    # The liveness pass decides which continuations need flags. Keep one
    # slot per local return so the pending divide and poll edits stay valid.
    for pc, offset in local_returns.items():
        result[offset] = "\n".join(return_lines(pc))

    # Only the general routers consume saved-flag return blocks. A shared
    # destination can be reached from both kinds of return.
    routed_returns = set(shared_returns)
    direct_return_data = []

    def return_dispatch(label, functions):
        slot = f"DWORD PTR {return_slot}"
        done = "return_to_host_with_flags" if roots & functions else "invalid_group_return"
        dispatch = [f"{label}:", f" mov {cursor_reg},{cursor}", empty, f" jz {done}", retreat]
        incoming = {pc for fn in functions for pc in incoming_tails[fn]}
        for pc in sorted(incoming):
            dispatch += [f" cmp {slot},{imm(pc | _TAIL_RETURN)}", f" je unwind_tail_{pc:08X}"]
        continuations = {pc for fn in functions for pc in returns.get(fn, ())}
        routed_returns.update(continuations)
        patched = continuations & patched_returns.keys()
        shared_runtime = bool(functions & shared_targets)
        target = "dispatch_runtime_return" if shared_runtime else "invalid_group_return"
        if continuations or shared_runtime:
            mismatch = f"{label}_patched" if patched else "invalid_group_return"
            dispatch += [f" cmp r10d,{slot}", f" jne {mismatch}"]
        ordered = sorted(normal_return_targets(functions))
        hot = _FREQUENT_RETURNS.get(next(iter(functions)), ()) if len(functions) == 1 else ()
        if hot:
            ordered[1:] = sorted(ordered[1:], key=lambda pc: pc not in hot)
        if len(ordered) >= minimum_indexed_returns:
            # Keep the first and profiled direct edges ahead of the exact index.
            direct = 1 + sum(pc in hot for pc in ordered[1:])
            for pc in ordered[:direct]:
                dispatch += [f" cmp r10d,{imm(pc)}", f" je return_{pc:08X}"]
            indexed = ordered[direct:]
            lookup, data = _emit_native_pc_lookup({pc: f"return_{pc:08X}" for pc in indexed},
                                                 f"{label}_index", "r10d", "r10", target,
                                                 saved_at=dispatch_scratch, profiled=direct > 1)
            dispatch.extend(lookup)
            direct_return_data.extend(data)
        else:
            for pc in ordered:
                dispatch += [f" cmp r10d,{imm(pc)}", f" je return_{pc:08X}"]
            dispatch.append(f" jmp {target}")
        if patched:
            dispatch.append(f"{label}_patched:")
            for pc in sorted(patched):
                next_check = f"{label}_next_{pc:08X}"
                dispatch += [f" cmp {slot},{imm(pc)}", f" jne {next_check}",
                             f" cmp r10d,{imm(patched_returns[pc])}", f" je return_{pc:08X}",
                             f"{next_check}:"]
            dispatch.append(" jmp invalid_group_return")
        return dispatch

    def fixed_return_dispatch(function):
        label = f"return_from_{function:08X}"
        if function not in quiet_returns:
            return return_dispatch(label, {function})
        slot = f"DWORD PTR {return_slot}"
        lines = []
        destinations = quiet_returns[function]
        invalid = f"{label}_invalid"
        host = f"{label}_host" if function in roots else invalid
        suffixes = [f"_{pc:08X}" for pc in destinations] if len(destinations) == 2 else [""]
        # The record immediately before the first live slot has a zero
        # PC. It cannot select a continuation, even for an empty journal.
        if 0 in destinations:
            raise ValueError("A direct return cannot target the empty call record")
        lines += [f"{label}:", " mov r11,rcx", f" mov r13,{cursor}", retreat, f" mov ecx,{slot}"]
        previous = 0
        for destination, suffix in zip(destinations, suffixes):
            # ECX contains the journal address less the preceding candidate.
            # The count branches and LEA leave the guest's arithmetic flags intact.
            lines += [f" lea ecx,[rcx-{imm(destination - previous)}]", f" jecxz {label}_journal{suffix}"]
            previous = destination
        if function in roots:
            # A mismatching nonempty record must still fault. Only a root
            # returning with the cursor at the beginning can leave the group.
            lines += [f" mov rcx,[r14+{_LOG_BEGIN_AT}]", " not rcx",
                      f" lea rcx,[r13+rcx+{_LOG_RECORD_BYTES + 1}]", f" jrcxz {host}"]
        lines.append(f" jmp {invalid}")
        for destination, suffix in zip(destinations, suffixes):
            journal_match, guest_match = f"{label}_journal{suffix}", f"{label}_guest{suffix}"
            lines += [f"{journal_match}:", f" lea ecx,[r10-{imm(destination)}]",
                       f" jecxz {guest_match}", f" jmp {invalid}", f"{guest_match}:", " mov rcx,r11",
                       f" mov {cursor},r13"]
            # Trace sites have a single shared entry. Plain returns can link
            # straight to the continuation with the arithmetic flags still live.
            if destination in after_trace:
                lines.append(f" jmp return_flags_ready_{destination:08X}")
            else:
                lines.extend(return_base(destination))
                lines.append(f" jmp {return_target(destination)}")
        lines += [f"{invalid}:", " mov rcx,r11", *save_return_flags, " jmp invalid_group_return"]
        if function in roots:
            lines += [f"{host}:", " mov rcx,r11", " jmp return_to_host"]
        return lines

    # The last ordinary RET falls through to the shared checks. Earlier RETs
    # keep their jumps to the same label. Replace only the jump slot so
    # divide and poll edits retain their original indices.
    local_dispatches = set()
    for fn, index in dispatch_sites.items():
        sites = returns.get(fn, ())
        if (sites and len(sites) < minimum_indexed_returns
                and not incoming_tails[fn] and not patched_returns.keys() & sites):
            label = f"return_from_{fn:08X}"
            assert result[index] == f" jmp {label}"
            result[index] = "\n".join(fixed_return_dispatch(fn))
            local_dispatches.add(fn)

    # Register DIV/IDIV can fault only before writing their results.
    # If the next straight-line code replaces every arithmetic flag, the
    # Windows trap context is the only observer of the pre-divide flags.
    for pc, (start, end) in register_divides.items():
        after = rows[pc][0].end_address
        if (after not in dead_arithmetic_flags or end >= len(result)
                or not result[end].startswith(f"{loc(after)}: ;")):
            continue
        # Keep indices stable for the poll-store rewrite below.
        result[start:start + len(divide_save)] = [""] * len(divide_save)
        result[end - len(divide_restore):end] = [""] * len(divide_restore)
        divides_with_live_context_flags.add(pc)

    # Resolve the recorded line indices before the mix poll inserts lines.
    # Only the ordinary Win64 import return can leave EAX unrestored.
    # Check the first actual instruction at the selected label. A memory
    # access, poll or hook may expose even an immediately overwritten EAX.
    dead_import_eax = set()
    for pc, start in import_heads.items():
        if pc not in plain_fallthroughs:
            continue
        row = rows[pc][1]
        if result[start] == " xor eax, eax":
            dead_import_eax.add(pc)
        elif (row.mnemonic == "mov" and result[start].startswith(" mov eax,")
              and (row.operands[1].type == X86_OP_IMM
                   or row.operands[1].type == X86_OP_REG and row.operands[1].reg != row.operands[0].reg)):
            dead_import_eax.add(pc)
    if dead_import_eax:
        if import_targets != import_landings.keys() or len(import_landings) != len(kernel_returns):
            raise ValueError("Missing resident import return")
        for pc, (offset, landing) in import_landings.items():
            if pc in dead_import_eax:
                continue
            entry = entry_labels[pc]
            if result[offset] != f" lea r11,{entry}":
                raise ValueError(f"Unexpected import target at {pc:#x}")
            # All other entries use the original label and full register loads.
            name = f"import_eax_{pc:08X}"
            result[offset] = f" lea r11,{name}"
            result[landing:landing+3] = [f"{name}:", " mov eax,[r10]", f" jmp {entry}"]

    mix_poll_store = False
    mix_poll_edge = (_MIX_POLL_BRANCH, _MIX_POLL_TARGET)
    if (mix_poll_start is not None and _MIX_POLL_BRANCH in poll_compare_flags
            and _MIX_POLL_BRANCH not in poll_masks and not mix_target_overwrites):
        store, branch = (rows[pc][1] for pc in (_MIX_POLL_STORE, _MIX_POLL_BRANCH))
        entry = "native_mix_poll_branch"
        original = [
            " cmp esi, 8", f"{loc(_MIX_POLL_STORE)}: ; {store.mnemonic} {store.op_str}",
            *mark(_MIX_POLL_STORE), " mov dword ptr [r15 + rbp - 4], esi",
            f"{loc(_MIX_POLL_BRANCH)}: ; {branch.mnemonic} {branch.op_str}",
            f" jb poll_{polls[mix_poll_edge]}",
        ]
        if result[mix_poll_start:mix_poll_start + len(original)] == original:
            result[mix_poll_start:mix_poll_start + len(original)] = [
                " xor r11d,r11d", *original[:-1], f"PUBLIC {entry}", f"{entry} LABEL BYTE", original[-1],
            ]
            # MOV and JB preserve flags. Record them on these independent
            # entries before either instruction runs, including each retry.
            for pc in (_MIX_POLL_STORE, _MIX_POLL_BRANCH):
                cold = f"mix_poll_entry_{pc:08X}"
                if pc in entries:
                    key = f" DD {imm(pc)},"
                    slot = entry_data.index(f"{key}{loc(pc)}-guest_entry_table")
                    entry_data[slot] = f"{key}{cold}-guest_entry_table"
                result += [f"PUBLIC {cold}", f"{cold} LABEL BYTE", " pushfq",
                           " mov BYTE PTR [rsp+7],80h", " pop r11", f" jmp {loc(pc)}"]
            mix_poll_store = True
    if not mix_poll_store:
        poll_compare_flags.pop(_MIX_POLL_BRANCH, None)

    for pc, label in scan_entries.items():
        result += [f"{label}:", bind_window, f" jmp {loc(pc)}"]

    # A direct x87 continuation bypasses both pointer loads. Build the
    # host addresses only on that cold entry, then use the same guest PC.
    for pc in sorted(matrix_resumes):
        label = _fp_resume_label(pc)
        result += [f"PUBLIC {label}", f"{label} LABEL BYTE", " lea r10,[r15+rbp]",
                   " lea r11,[r15+rax]"]
        if pc in matrix_observers:
            result.append(f" mov r8d,{imm(pc)}")
        result.append(f" jmp {loc(pc)}")
    for pc in sorted(fp_resume_pcs & increment_reuses.keys()):
        # An x87 handler can resume directly at the MOV. That entry reads
        # the guest frame because it has not executed the adjacent INC.
        _, row = rows[pc]
        label = _fp_resume_label(pc)
        setup, operands, _ = _lower_operands(row)
        result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
        if setup:
            result.append(" " + setup)
        result += [*mark(pc), f" mov {operands}", f" jmp after_frame_reload_{pc:08X}"]
    for pc in sorted(pose_status_reads):
        label = _fp_resume_label(pc)
        result += [f"PUBLIC {label}", f"{label} LABEL BYTE", " fnstsw ax",
                   f" jmp after_pose_status_{pc:08X}"]
    for pc in sorted(pose_environment_compares):
        resume, wait = _fp_resume_label(pc), _fp_wait_label(pc)
        # The preceding load has already delivered any x87 exception on
        # ordinary flow. An independent entry must stage its own state.
        result += [f"PUBLIC {resume}", f"{resume} LABEL BYTE", f"PUBLIC {wait}", f"{wait} LABEL BYTE",
                   " fwait", f" fnstenv [rsp+{_RETRY_ENV_AT}]", " pushfq", " pop r11"]
        if pc in pose_value_compares:
            result += [f" mov BYTE PTR [rsp+{_CONTROL_SCRATCH_AT}],0", f" jmp native_pose_operand_{pc:08X}"]
        else:
            if pc in reuse_compares:
                result.append(f" mov BYTE PTR [rsp+{_CONTROL_SCRATCH_AT}],0")
            result.append(f" jmp {loc(pc)}")
    for pc, owners in sorted(mixed_tails.items()):
        target = all_tails[pc]
        prefix = f"native_choose_tail_{pc:08X}"
        within, across = f"native_local_tail_{pc:08X}", f"native_frame_tail_{pc:08X}"
        local = f"poll_{polls[pc, target]}" if (pc, target) in polls else loc(target)
        routes = {fn: across if fn in tail_owners[pc] else within for fn in owners}
        result += [f"{prefix}:", *owner_lookup(prefix, routes),
                   f"{within}:", f" jmp {local}", f"{across}:", *tail_transfer(pc)]
    if edge_owners:
        result += ["invalid_logical_owner:", " mov DWORD PTR [r14+44],3", " jmp publish"]
    for pc in sorted(private_flag_resumes):
        result += [f"enter_private_flags_{pc:08X}:", " pushfq", " pop r11", f" jmp {loc(pc)}"]
    for targets in domains:
        if domain_counts[targets] > 1:
            result.extend(indirect_lookup(targets, f"icall_domain_{domains[targets]:08X}",
                                          lambda target: f"icall_to_{target:08X}", "invalid_group_icall"))
    runtime_data = []
    runtime_service_data = []
    if linked_sites:
        def runtime_entry(target):
            prefix = "runtime_fp" if target in runtime_fp_targets else "icall_to"
            return f"{prefix}_{target:08X}"

        for indexed in sorted(set(indexed_call_targets.values())):
            result.extend(indirect_lookup(indexed, f"runtime_frame_domain_{domains[indexed]:08X}",
                                          runtime_entry, "dispatch_runtime_target"))
        targets = indirect[min(linked_sites)]
        result += ["dispatch_runtime_call:", f" cmp DWORD PTR [r14+{runtime_link_at}],0",
                   " je dispatch_runtime_service"]
        if indexed_call_targets:
            result.append("dispatch_runtime_target:")
        runtime_lookup, runtime_data = _emit_native_pc_lookup(
            {pc: runtime_entry(pc) for pc in targets},
            "runtime_target", "r11d", "r11", "dispatch_runtime_service", saved_at=dispatch_scratch)
        result.extend(runtime_lookup)
        for pc in sorted(runtime_fp_targets):
            result += [f"runtime_fp_{pc:08X}:", f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}",
                       f" jnz icall_to_{pc:08X}", f" lea r11,icall_to_{pc:08X}", " jmp activate_runtime_fp"]
        if runtime_fp_targets:
            # The first floating target still owns the same guest CALL and journal slot.
            # The lookup has finished, so its scratch can hold the saved guest flags.
            flags_at = dispatch_scratch + 8
            result += ["activate_runtime_fp:", f" mov [rsp+{flags_at}],r10", " fxsave [rsp]",
                       " call native_stage_runtime_fp", f" mov r10,[rsp+{flags_at}]",
                       f" or DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}", *enter_fp, " jmp r11"]
        # Service calls retain their original guest return word but have no
        # active native callee. Consume only the temporary journal entry.
        result += ["dispatch_runtime_service:", f" mov {cursor_reg},{cursor}",
                   retreat, f" mov {cursor},{cursor_reg}", f" mov r13d,{return_slot}"]
        call_by_return = {rows[pc][0].end_address: pc for pc in linked_sites}
        service_lookup, runtime_service_data = _emit_native_pc_lookup(
            {ret: f"runtime_service_{pc:08X}" for ret, pc in call_by_return.items()},
            "runtime_service", "r13d", "r13", "invalid_group_icall", saved_at=dispatch_scratch)
        result.extend(service_lookup)
        for pc in sorted(linked_sites):
            result += [f"runtime_service_{pc:08X}:", " push r10", *publish_service(pc, flags_on_stack=True)]
    if domains:
        result += ["invalid_group_icall:", " push r10", " popfq", " mov [r14+40],r11d",
                   " mov DWORD PTR [r14+44],2", " jmp publish"]
        for target in sorted({target for targets in domains for target in targets}):
            result.append(f"icall_to_{target:08X}:")
            if target in rebind_targets:
                base = frame_bases[target]
                published_at = published_seh_at if base == _FRAME_FROM_SEH else published_bp_at
                ready = f"icall_frame_ready_{target:08X}"
                # Both fixed and runtime dispatch retain the caller frame
                # in the journal. The service branch has not changed EBP.
                result += [f" test r13d,{base}", f" jz {ready}",
                           f" mov ebp,[r14+{published_at}]", f"{ready}:"]
            if target in runtime_fp_targets:
                # This entry can also be reached after the first FP host call.
                result += [" push r10", " popfq"]
            elif target not in dead_arithmetic_flags or call_entry(target) != loc(target):
                result += _restore_arithmetic_flags("r10d")
            result.append(f" jmp {call_entry(target)}")
    for target in sorted(argument_targets):
        # A new CALL has pushed its guest return address. Resume and tail
        # entries still go directly to the callee, since they do not push it.
        result.append(f"argument_call_{target:08X}:")
        if target in ui_quad_targets:
            bridge = "native_apply_ui_quad"
        else:
            bridge = "native_apply_call_arguments"
            result.append(f" mov r13d,{imm(target)}")
        result += [" pushfq", " pop r11", f" call {bridge}",
                   " push r11", " popfq", f" jmp {native_entry(target)}"]
    for function, site in entry_trace.items():
        result += [f"trace_entry_{function:08X}:", *trace_event(site), f" jmp {body_entry(function)}"]
    if frame_pacing:
        result += ["frame_wait_entry:", f" mov DWORD PTR [r14+40],{imm(_FRAME_WAIT_PC)}",
                   publish_identity(_FRAME_WAIT_PC), f" mov DWORD PTR [r14+44],{_FRAME_WAIT_EXIT}", " jmp publish"]
    for pc in sorted(growth_sites):
        result += [f"grow_log_{pc:08X}:", " mov rcx,r10",
                   f" mov DWORD PTR [r14+40],{imm(pc)}", publish_identity(pc),
                   f" mov DWORD PTR [r14+44],{_GROW_CALL_LOG_EXIT}", " jmp publish"]
    stage, scan_offsets = _scan_abi()
    for (origin, target), label in sorted(polls.items()):
        result.extend(_poll_lines(origin, target, label, publish_identity, stage, scan_offsets,
                                  poll_masks.get(origin), resource_scan=(origin, target) in scans,
                                  waiter_clock=waiter_clock, flags_dead=target in dead_arithmetic_flags,
                                  register_compares=register_compares, compare_source=compare_sources.get(origin),
                                  flags_compare=poll_compare_flags.get(origin), counter_reg=poll_counters.get(origin),
                                  resume_after=rows[origin][0].end_address if origin in poll_resumes else None,
                                  mix_poll_store=mix_poll_store and (origin, target) == mix_poll_edge))
    for pc in sorted(divides):
        label = f"native_divide_exit_{pc:08X}"
        result += [f"PUBLIC {label}", f"{label} LABEL BYTE"]
        if pc not in divides_with_live_context_flags:
            result += [" push r11", " popfq"]
        result += [f" mov DWORD PTR [r14+40],{imm(pc)}", publish_identity(pc),
                   f" mov DWORD PTR [r14+44],{_DIVIDE_EXIT}", " jmp publish"]
    for a, name in retry_labels.items():
        result += [f"PUBLIC {name}", f"{name} LABEL BYTE",
                   " fldenv [r14+576]", f" jmp guest_memory_{a:08X}"]
    # Windows may clear the two x87 pointers in the exception context.
    # Preserve the hardware tag, status and value registers, patch only the
    # environment addresses, and retry the same faulting native instruction.
    result += [
        "PUBLIC native_retry_after_x87", "native_retry_after_x87 LABEL BYTE",
        f" mov [rsp+{_RETRY_SCRATCH_AT}],r13",
        f" fnstenv [rsp+{_RETRY_ENV_AT}]",
        f" mov r13d,[rsp+{_RETRY_PATCH_AT}]", f" mov [rsp+{_RETRY_ENV_AT + 12}],r13d",
        f" mov r13w,[rsp+{_RETRY_PATCH_AT + 4}]", f" mov [rsp+{_RETRY_ENV_AT + 18}],r13w",
        f" mov r13d,[rsp+{_RETRY_PATCH_AT + 8}]", f" mov [rsp+{_RETRY_ENV_AT + 20}],r13d",
        f" fldenv [rsp+{_RETRY_ENV_AT}]",
        f" mov r13,[rsp+{_RETRY_SCRATCH_AT}]",
        f" jmp QWORD PTR [rsp+{_RETRY_PATCH_AT + 16}]",
    ]
    # A host exit reports the guest return address. An internal return must
    # match both the live journal and a continuation owned by its callee.
    result += ["return_to_host:", " mov [r14+40],r10d", " jmp publish"]
    if roots & return_handlers or any(roots & group for group in overlapping_rets.values()):
        result += ["return_to_host_with_flags:", *restore_return_flags, " jmp return_to_host"]
    slot = f"DWORD PTR {return_slot}"
    for function in sorted(fixed_handlers - local_dispatches):
        result.extend(fixed_return_dispatch(function))
    for pc, functions in sorted(overlapping_rets.items()):
        result.extend(return_dispatch(f"return_from_shared_{pc:08X}", functions))
    if shared_only:
        result += ["return_from_runtime_root:", f" mov {cursor_reg},{cursor}",
                   empty, " jz return_to_host_with_flags", retreat,
                   f" cmp r10d,{slot}", " jne invalid_group_return"]
    runtime_return_data = []
    if shared_returns:
        return_lookup, runtime_return_data = _emit_native_pc_lookup(
            {pc: f"return_{pc:08X}" for pc in shared_returns},
            "runtime_return", "r10d", "r10", "invalid_group_return", saved_at=dispatch_scratch)
        result += ["dispatch_runtime_return:", *return_lookup]
    if return_handlers or overlapping_rets:
        result += ["invalid_group_return:", " mov [r14+40],r10d", " mov DWORD PTR [r14+44],2",
                   *restore_return_flags, " jmp publish"]
    for pc, callers in sorted(tail_owners.items()):
        result += [f"unwind_tail_{pc:08X}:", f" mov {cursor},{cursor_reg}"]
        rebinds = computed_rebinds.get(pc, ())
        if pc in rebound_tails or (rebinds and rebinds == computed_tails[pc]):
            result.append(f" mov ebp,{base_slot}")
        elif rebinds:
            restore = f"restore_tail_base_{pc:08X}"
            skip = f"restored_tail_base_{pc:08X}"
            result.extend(_emit_address_lookup(rebinds, f"DWORD PTR {target_slot}",
                                               f"tail_base_ge_{pc:08X}", lambda _: restore, skip))
            result += [f"{restore}:", f" mov ebp,{base_slot}", f"{skip}:"]
        if len(callers) == 1:
            result.append(f" jmp return_from_{next(iter(callers)):08X}")
        else:
            result.extend(return_dispatch(f"return_from_tail_{pc:08X}", callers))
    for pc in sorted(routed_returns | (quiet_destinations & after_trace.keys())):
        if pc in local_returns:
            continue
        result.extend(return_lines(pc))
        result.append(f" jmp {return_target(pc)}")
    for pc in sorted(adjacent_returns):
        label = f"native_after_call_{pc:08X}"
        # RET just freed a journal slot. The adjacent tail reuses it without
        # pushing a second guest return address.
        result += [f"PUBLIC {label}", f"{label}::", *transfer_lines(pc)]
    for pc in sorted(branch_fallthroughs.values()):
        result += [f"native_fallthrough_{pc:08X}:", *transfer_lines(pc)]
    for pc in sorted(pose_fp):
        anchor = _pose_fp_anchor(pc)
        result += [f"native_pose_exception_{pc:08X}:", " push r11", " popfq",
                   f" mov DWORD PTR [r14+{_RESULT_FP_PRODUCER_AT}],{imm(producers[pc])}", " jmp publish",
                   f"PUBLIC {anchor}", f"{anchor} LABEL BYTE",
                   " db " + ",".join(imm(byte) for byte in rows[pc][1].bytes)]
    if scaled_store:
        result += ["PUBLIC native_scaled_store_fp", "native_scaled_store_fp LABEL BYTE",
                   " db " + ",".join(imm(byte) for byte in rows[_SCALED_STORE_PC][1].bytes)]
    _elide_jumps_to_next_label(result)
    if polls:
        # Only the low 32 bits are published, discarding the poll marker in bit 63.
        result += ["publish_poll_exit:", " mov DWORD PTR [r14+44],1",
                   " push r11", " jmp publish_stacked_flags"]
    def publish_registers(*, integer_sound=False):
        # On the fingerprinted CMP/POP/Jcc/PUSH/CALL path only POP ECX and
        # the stack operations change GPRs. A fault clears the parked state
        # before retry, so handler edits go through full publication.
        stores = [" mov r10,[r14]"]
        for reg, offset in _GPR_REGISTERS:
            if not integer_sound or reg in ("ecx", "r12d"):
                stores.append(f" mov [r10+{offset}],{reg}")
        if integer_sound:
            # RDX carries the arithmetic flags directly to the existing service.
            return [*stores, " pop rdx"]
        if kernel_returns:
            return [*stores, " mov [r14+36],ebp", " pop r10", " mov [r14+28],r10d"]
        return [*stores, " mov [r14+36],ebp", " pop rax", " mov [r14+28],eax"]

    if sound_returns:
        # Only the uncommon branch out of the integer region needs the
        # saved guest lanes. Preserve the guest comparison across the test.
        for escape in sorted(sound_escapes):
            result += [f"sound_escape_{escape:08X}:", f" lea r13,{loc(escape)}", " jmp sound_load_sse"]
        result += ["sound_load_sse:", " pushfq", f" cmp DWORD PTR [r14+44],{_SOUND_SSE_IN_FRAME}",
                   " jne sound_live_sse",
                   # Restore the two words overlaid by Win64 home space only
                   # as we leave the integer chain. PUSHFQ is still on the stack.
                   f" mov r10,[rsp+{_HOST_X87_SOURCE_AT + 8}]",
                   *_resident_control_words("r10", "r10w", 8),
                   # The host SSE environment is still live here. R11 saves
                   # the comparison across the call with RSP aligned.
                   *([" pop r11", " call native_sound_rebind", f" mov [r14+{_POLL_WINDOW_AT}],r10",
                      " push r11"] if polls else []),
                   " mov DWORD PTR [r14+44],0",
                   *_transfer_native_sse(f"r14+{_FP_IMAGE_AT}", "ld"),
                   "sound_live_sse:", " popfq", " jmp r13"]
        # Only the last continuation or an observed service needs a new
        # window here. Rebind before touching the Win64 home space again.
        final_return = rows[max(sound_returns)][0].end_address
        # The resident x87 and the parked guest SSE image are both unchanged.
        result += ["publish_integer_sound:", f" mov DWORD PTR [r14+44],{_SERVICE_EXIT}",
                   *publish_registers(integer_sound=True), f" cmp DWORD PTR [r14+{fp_resume_at + 56}],0",
                   " je sound_service_exit",
                   " mov QWORD PTR [r14+56],0", " mov rcx,r14", " call smt9_native_continue_sound",
                   " mov r15,rax", " mov [r14+56],rsp", " mov DWORD PTR [r14+44],0",
                   # The integer path left nonvolatile host lanes in place.
                   # A parked continuation uses neither control word. The
                   # side exit or fault handler captures them before installing
                   # guest SSE. An observer flush still needs a fresh image.
                   f" cmp DWORD PTR [r14+40],{imm(final_return)}", " je sound_bind",
                   f" mov r10,[rsp+{_HOST_X87_SOURCE_AT}]", *resident[4]("r10", "sound_bind", parked=True),
                   " jmp enter_sound_cmp",
                   "sound_bind:",
                   *([" call smt9_scan_rebind_thread_window", f" mov [r14+{_POLL_WINDOW_AT}],rax"]
                     if polls else []),
                   f" mov r10,[rsp+{_HOST_X87_SOURCE_AT}]", *resident[4]("r10"), " jmp enter_guest",
                   # Only a full dispatcher exit needs the saved service descriptor and flags.
                   "sound_service_exit:", " mov [r14+40],r8d", " mov [r14+28],edx", " jmp leave_host"]
    if kernel_returns:
        result.insert(0, "EXTERN smt9_native_continue_import:PROC")
        # This path is reached only after the resident exit accepted the
        # masked x87 state. R13 keeps the static return across Win64. The
        # original stack remains in place, with no active guest during C.
        # Windows preserves XMM6 and above. Restore them on group exit.
        result += ["continue_import:", " mov QWORD PTR [r14+56],0",
                   *_restore_group_host_flags("import_host_ready", "r10", published=True),
                   " mov r13,r11", " mov rcx,r14", " call smt9_native_continue_import",
                   " mov r15,rax", " mov [r14+56],rsp", " mov DWORD PTR [r14+44],0",
                   f" mov r10,[r14+{fp_resume_at + 48}]",
                   # The integer run retains Windows MXCSR. Rebuild the two
                   # words overlaid by Win64 home space at the next SSE load.
                   *resident[4]("r10", "import_reset_host", parked=True), f" mov [rsp+{_HOST_X87_SOURCE_AT}],r10",
                   # The Win64 call preserves XMM6 and XMM7. Keep the volatile
                   # lanes and MXCSR in the frame across native integer runs.
                   f" mov DWORD PTR {parked},1",
                   *([*_ENTER_FP_IDENTITY, *enter_registers(import_return=True)] if dead_import_eax
                     else [" jmp enter_fp_identity"]),
                   # Use the group stack even when a poll helper calls us.
                   # RAX and RCX have already been saved by the caller.
                   "load_import_sse::", " mov rax,[r14+56]",
                   f" mov rcx,[rax+{_HOST_X87_SOURCE_AT}]",
                   *_resident_control_words("rcx", "cx", base="rax"),
                   f" mov DWORD PTR {parked},0",
                   *_transfer_native_sse(f"r14+{_FP_IMAGE_AT}", "ld", 6), " ret",
                   # A full save after observation must capture the original
                   # nonvolatile host lanes, not the import's working values.
                   "import_reset_host:", f" mov DWORD PTR {parked},0", *_transfer_native_sse("rsp", "ld", _HOST_XMM_FIRST, first=6),
                   " jmp save_host_fp"]
    result += ["PUBLIC native_x87_exception_exit", "native_x87_exception_exit LABEL BYTE",
               # Register publication uses no stack operands. Exits that
               # already saved the flags can carry them directly to the pop.
               "publish:", " pushfq",
               "publish_stacked_flags:", *publish_registers(),
               *(resident[2] if resident_calls else [
                   f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}", " jz leave_host",
                   f" mov [r14+{_RESULT_FP_ADDRESS_AT}],r9", " fxsave [r14+64]",
                   "restore_host:", f" test DWORD PTR [r14+{_FEATURES_AT}],{_FEATURE_FP}", " jz leave_host",
                   " fxrstor [rsp]"]),
               "leave_host:", " mov QWORD PTR [r14+56],0",
               *_restore_group_host_flags("restore_host_stack"),
               *xmm8_restore, f" add rsp,{frame_bytes}", *(f" pop {r}" for r in reversed(host_saved)),
               " ret", "native_group_code_end LABEL BYTE", *entry_data, *runtime_data,
               *runtime_service_data, *runtime_return_data, *direct_return_data, "native_run_group ENDP"]
    if resident_calls:
        result.extend(resident[3])
    device_thunk = partial(_device_thunk, deferred_host_fp=bool(resident_calls),
                           parked_import=parked if kernel_returns else None)
    if callback_notification:
        result.extend(device_thunk("native_queue_callback_complete", "smt9_queue_callback_complete",
                                    [" mov ecx,r10d"], integer_fp_call=True))
    if polls:
        if sound_returns:
            result.extend(device_thunk("native_sound_rebind", "smt9_scan_rebind_thread_window", [],
                                        return_register="rax", switch_fp=False))
        result.extend(_waiter_thunk(waiter_clock, device_thunk))
        result.extend(device_thunk("native_scan_apc_eligible", "smt9_scan_apc_eligible",
                                    [" mov ecx,r13d"], return_register="eax",
                                    guest_sse_only=True, fp_optional=True))
        result.extend(_gpu_post_thunk())
        result.extend(device_thunk("native_scan_gpu_wake", "nv2a_fifo_wake_worker", [],
                                    preserve_x87_env=True))
    if nv2a:
        for width in nv2a_widths:
            result.extend(device_thunk(f"native_nv2a_read{width}", f"nv2a_guest_read{width}",
                                        [" mov ecx,r10d"], return_register="eax"))
            result.extend(device_thunk(f"native_nv2a_write{width}", f"nv2a_guest_write{width}",
                                        [" mov ecx,r10d", " mov edx,r13d"]))
        if 32 in nv2a_widths:
            # The original PFB store is integer-only and does not alter x87.
            result.extend(device_thunk("native_nv2a_pfb_wbc_write", "pfb_write",
                                        [" mov rcx,[g_nv2a]", " mov edx,DWORD PTR [nv2a_pfb_wbc_read+8]",
                                         " mov r8d,r13d", " mov r9d,4"],
                                        guest_sse_only=True, fp_optional=True))
            result.extend(device_thunk("native_nv2a_user_put", "nv2a_user_put_worker",
                                        [" mov ecx,r13d"], return_register="eax",
                                        guest_sse_only=True, fp_optional=True))
            result.extend(device_thunk("native_nv2a_user_get", "user_read",
                                        [" mov rcx,[g_nv2a]", " mov edx,DWORD PTR [nv2a_user_dma_get+4]",
                                         " mov r8d,4"], return_register="eax",
                                        guest_sse_only=True, fp_optional=True))
    if apu_reads:
        result.extend(device_thunk("native_apu_read", "apu_read_adapter",
                                    [" mov rcx,[g_apu_state]", " mov edx,r10d", " mov r8d,4"],
                                    return_register="eax", preserve_x87_env=True))
    if apu_pairs:
        apu_arguments = [" mov rcx,[g_apu_state]", " mov rdx,r10"]
        result.extend(device_thunk("native_apu_write_batch", "apu_write_generated_vp_sequence",
                                    [*apu_arguments, " mov r8d,r13d"], integer_fp_call=True))
        if apu_pair:
            result.extend(_apu_volume_thunks(device_thunk, apu_arguments, apu_loop))
    if movie_close:
        result.extend(device_thunk("native_movie_close", "smt9_movie_close", [" mov ecx,r10d"]))
    if window_transition:
        result.extend(device_thunk("native_window_transition", "smt9_prepare_window_transition", [" mov ecx,esi"]))
    if disc_anchor:
        result.extend(device_thunk("native_disc_anchor_x", "smt9_disc_anchor_x", [" movd xmm0,r10d"],
                                    return_register="xmm0", guest_sse_only=True))
    if movie_decode:
        result.extend(device_thunk("native_movie_decode", "smt9_movie_decode_frame",
                                    [" mov rcx,r15", " mov edx,esi"], return_register="eax"))
    for operation, width in sorted(port_forms):
        result.extend(_port_thunk(operation, width, device_thunk))
    if debug_calls:
        result.extend(device_thunk("native_debug_service", "recomp_debug_service",
                                    [" mov edx,ecx", " mov ecx,DWORD PTR [rsp+32]"]))
    if legacy_fp:
        result.extend(device_thunk("native_copy_x87_image", "smt9_native_x87_image",
                                    [" mov rcx,r14", " mov edx,r13d", " mov r8,r9", " mov r9d,r10d"]))
    if stack_flags:
        result.extend(device_thunk("native_read_eflags", "smt9_native_read_eflags",
                                    [" mov rcx,r14", " mov edx,r11d"], return_register="eax"))
        result.extend(device_thunk("native_write_eflags", "smt9_native_write_eflags",
                                    [" mov rcx,r14", " mov edx,r10d", " mov r8d,r13d"], return_register="eax"))
    if queries_cpuid:
        result.extend(device_thunk("native_query_cpuid", "smt9_native_cpuid",
                                    [" mov ecx,DWORD PTR [rsp+32]", " mov rdx,r10"]))
    for operation in sorted(control_operations):
        result.extend(device_thunk(f"native_cpu_control_{operation}", _CPU_CONTROL_CALLS[operation], []))
    if argument_targets:
        argument_registers = [" mov edx,r12d", " mov r8d,ebx", " mov r9d,esi",
                              " mov DWORD PTR [rsp+32],edi", f" mov eax,[r14+{published_bp_at}]",
                              " mov DWORD PTR [rsp+40],eax"]
        if argument_targets - ui_quad_targets:
            result.extend(device_thunk(
                "native_apply_call_arguments", "smt9_apply_call_arguments",
                [" mov ecx,r13d", *argument_registers], stack_argument_bytes=16))
        if ui_quad_targets:
            # Select from the actual stack return address before switching FP.
            result.extend(device_thunk(
                "native_apply_ui_quad", "smt9_apply_original_ui_quad",
                [" mov rcx,r10", *argument_registers], stack_argument_bytes=16,
                integer_selector=("smt9_select_original_ui_quad", [" mov ecx,r12d"])))
    if pose_fp:
        result.extend(_pose_load_thunks(device_thunk))
        result.extend(device_thunk("native_guest_pose_fp", "smt9_native_pose_compare",
                                    [" mov edx,r13d"], return_register="eax",
                                    guest_sse_only=True, capture_x87_top=True))
    if frame_pacing:
        result.extend(device_thunk("native_frame_interval", "smt9_game_frame_interval", [],
                                    return_register="xmm0"))
    if battle_camera:
        result.extend(device_thunk("native_battle_camera_constant", "smt9_battle_camera_constant",
                                    [" movd xmm0,r10d", " mov edx,r13d"], return_register="xmm0"))
    if scaled_store:
        result.extend(device_thunk("native_scaled_store", "smt9_native_scaled_store", [],
                                    return_register="rax", guest_sse_only=True, capture_x87_top=True))
    if reads_clock:
        result.extend(device_thunk("native_read_clock", "xbox_ReadTimeStampCounter", [],
                                    return_register="rax"))
    if linked_sites and runtime_fp_targets:
        result.extend(device_thunk("native_stage_runtime_fp", "smt9_native_stage_group_fp",
                                    [" mov rcx,r14"], switch_fp=False))
    result += ["END", ""]
    return result, divides_with_live_context_flags, mix_poll_store, set(apu_tail_flags.values()), register_compares

def _fault_table(accesses, past, fp_sites, producers, max_depth, divides, repeats,
                 fp_deliveries, fp_resumes, trace, recursive=False, private_flags=(), patched_instructions=None,
                 deferred_environments=(), compare_flags=(), host_sse=None, hardware_pose=(),
                 divides_with_live_context_flags=(), *, mix_poll_store=False,
                 apu_tail_flags=(), resource_reads=(), deferred_mmx=(), address_identities=frozenset(),
                 matrix_body=(), matrix_observers=(), matrix_operands=None, register_compares=()):
    host_sse = host_sse or {}
    # Index zero means the frame's FP state at entry or after rescheduling.
    rows, histories, owners = [], [], []
    history_offsets, owner_offsets = {}, {}
    for label, pc in accesses.items():
        history = frozenset(past[pc])
        if history not in history_offsets:
            history_offsets[history] = len(histories)
            histories.extend(sorted(producers[previous] for previous in history))
        divide_exit = f"native_divide_exit_{pc:08X}" if pc in divides else "0"
        saved_flags = pc in divides and pc not in divides_with_live_context_flags
        state_flags = _FAULT_SAVED_FLAGS if (saved_flags or pc in repeats or pc in private_flags
                                            or label.startswith("native_record_shortcut_")) else 0
        if pc in resource_reads and label == f"native_access_{pc:08X}":
            state_flags |= _FAULT_RESOURCE_SCAN
        if label.startswith("native_sched_"):
            state_flags |= _FAULT_SAVED_FLAGS | _FAULT_POLL_FLAGS
        compares = pc in compare_flags and label in (f"native_access_{pc:08X}", f"native_compare_right_{pc:08X}")
        if compares:
            state_flags = _FAULT_COMPARE_FLAGS
        if pc in deferred_environments and label == f"native_access_{pc:08X}":
            state_flags |= _FAULT_DEFERRED_X87 | _FAULT_SAVED_FLAGS
            if pc in hardware_pose:
                state_flags |= _FAULT_HARDWARE_POSE
        copies = repeats[pc][1] if pc in repeats else False
        repeat_kind = (2 if copies else 1) if pc in repeats and label.startswith("native_access_") else 0
        retry = "0"
        if label in host_sse:
            state_flags = _FAULT_HOST_SSE
            retry = host_sse[label]
        elif copies and label.startswith("native_repeat_store_"):
            retry = f"native_repeat_read_{pc:08X}"
        elif compares and label.startswith("native_compare_right_"):
            retry = f"native_access_{pc:08X}"
        elif label.startswith(("native_string_store_", "native_frame_increment_write_",
                               "native_lzs_control_write_", "native_pop_store_")):
            retry = f"native_access_{pc:08X}"
        if pc in apu_tail_flags and label == f"native_access_{pc:08X}":
            state_flags |= _FAULT_SAVED_FLAGS | _FAULT_APU_TAIL_FLAGS
        if mix_poll_store and label == f"native_access_{_MIX_POLL_STORE:08X}":
            state_flags |= _FAULT_MIX_POLL_STORE
            retry = f"mix_poll_entry_{pc:08X}"
        if pc in matrix_body and label.startswith("native_access_"):
            state_flags |= _FAULT_MATRIX_BASES
        if pc in matrix_observers:
            state_flags |= _FAULT_MATRIX_RESUME
        if len(history) == 2 and 0 in history and not history.isdisjoint(address_identities):
            state_flags |= _FAULT_FP_FROM_ADDRESS
        delivery = tuple(sorted(fp_deliveries.get(label, ())))
        first_owner = 0
        if delivery:
            if delivery not in owner_offsets:
                owner_offsets[delivery] = len(owners)
                owners.extend(delivery)
            first_owner = owner_offsets[delivery]
        guest_pc = patched_instructions.get(pc, pc) if patched_instructions else pc
        rows.append(f"  {{{label}, {divide_exit}, {retry}, 0x{guest_pc:x}u, {history_offsets[history]}, "
                    f"{len(history)}, {state_flags}, {repeat_kind}, {len(delivery)}, {first_owner}}},\n")
    labels = dict.fromkeys((*accesses, *(fp_sites[pc][0] for pc in producers if pc),
                            *(f"native_divide_exit_{pc:08X}" for pc in sorted(divides)),
                            *host_sse.values()))
    declarations = "".join(f"extern unsigned char {label}[];\n" for label in labels)
    resume_labels = dict.fromkeys(_fp_resume_label(pc) for _, pc in fp_resumes)
    resume_rows = "".join(f"  {{0x{fn:x}u, 0x{pc:x}u, {_fp_resume_label(pc)}}},\n" for fn, pc in fp_resumes)
    direction_at = _LOG_DIRECTION_AT if recursive else _CALL_RETURNS_AT + 12 * max_depth
    bp_at = direction_at + 4 if recursive else _CALL_RETURNS_AT + 16 * max_depth + 4
    poll_compares = dict(_DEFERRED_POLL_COMPARES)
    poll_compares.update(register_compares)
    if mix_poll_store:
        poll_compares[_MIX_POLL_BRANCH, _MIX_POLL_TARGET] = ("si", 8)
        declarations += "extern unsigned char native_mix_poll_branch[];\n"
        for pc in (_MIX_POLL_STORE, _MIX_POLL_BRANCH):
            declarations += f"extern unsigned char mix_poll_entry_{pc:08X}[];\n"
    poll_compare_cases = "".join(
        f" \\\n  entry(0x{origin:x}u, {left}, "
        f"{'regs.' + right if isinstance(right, str) else f'0x{right:x}u'})"
        for (origin, _), (left, right) in poll_compares.items()
    )
    poll_decrement_cases = "".join(
        f" \\\n  entry(0x{origin:x}u, {reg[1:]})"
        for (origin, _), reg in _POLL_DECREMENTS.items()
    )
    operand_table = ""
    if matrix_operands:
        first = min(matrix_observers)
        operand_table = (
            f"#define NATIVE_GROUP_MATRIX_FIRST_OBSERVER 0x{first:x}u\n"
            "static const struct { uint8_t distance; int8_t displacement; uint8_t use_bp; } "
            f"native_matrix_operands[{max(matrix_observers) - first + 1}] = {{\n" +
            "".join(f"  [{pc - first}] = {{{distance}, {disp}, {bp}}},\n"
                    for pc, (distance, disp, bp) in matrix_operands.items()) +
            "};\n"
        )
    return (
        operand_table + declarations +
        "".join(f"extern unsigned char {label}[];\n" for label in resume_labels) +
        f"#define NATIVE_GROUP_DEFERRED_POLL_COMPARE_CASES(entry){poll_compare_cases}\n"
        f"#define NATIVE_GROUP_DEFERRED_POLL_DECREMENT_CASES(entry){poll_decrement_cases}\n"
        f"#define NATIVE_GROUP_MIX_POLL_STORE_NEXT {'native_mix_poll_branch' if mix_poll_store else '0'}\n"
        f"#define NATIVE_GROUP_MIX_POLL_BRANCH_ENTRY {f'mix_poll_entry_{_MIX_POLL_BRANCH:08X}' if mix_poll_store else '0'}\n"
        f"enum {{ NATIVE_GROUP_FAULT_PATCH_AT = {_RETRY_PATCH_AT},\n"
        f"       NATIVE_GROUP_FAULT_ENV_AT = {_RETRY_ENV_AT},\n"
        f"       NATIVE_GROUP_POSE_STAGE_AT = {_CONTROL_SCRATCH_AT},\n"
        f"       NATIVE_GROUP_POSE_SLOT_AT = {_POSE_SLOT_AT},\n"
        f"       NATIVE_GROUP_POSE_HARDWARE_STAGE = {_POSE_HARDWARE_STAGE},\n"
        f"       NATIVE_GROUP_POSE_REUSED_STAGE = {_POSE_REUSED_STAGE},\n"
        f"       NATIVE_GROUP_FAULT_HARDWARE_POSE = {_FAULT_HARDWARE_POSE},\n"
        f"       NATIVE_GROUP_FAULT_MATRIX_BASES = {_FAULT_MATRIX_BASES},\n"
        f"       NATIVE_GROUP_FAULT_MATRIX_RESUME = {_FAULT_MATRIX_RESUME},\n"
        f"       NATIVE_GROUP_FAULT_FP_FROM_ADDRESS = {_FAULT_FP_FROM_ADDRESS},\n"
        f"       NATIVE_GROUP_FAULT_SAVED_FLAGS = {_FAULT_SAVED_FLAGS},\n"
        f"       NATIVE_GROUP_FAULT_DEFERRED_X87 = {_FAULT_DEFERRED_X87},\n"
        f"       NATIVE_GROUP_FAULT_HOST_SSE = {_FAULT_HOST_SSE},\n"
        f"       NATIVE_GROUP_FAULT_RESOURCE_SCAN = {_FAULT_RESOURCE_SCAN},\n"
        f"       NATIVE_GROUP_FAULT_POLL_FLAGS = {_FAULT_POLL_FLAGS},\n"
        f"       NATIVE_GROUP_FAULT_MIX_POLL_STORE = {_FAULT_MIX_POLL_STORE},\n"
        f"       NATIVE_GROUP_FAULT_APU_TAIL_FLAGS = {_FAULT_APU_TAIL_FLAGS},\n"
        f"       NATIVE_GROUP_POLL_FULL_FLAGS_BIT = {_POLL_FULL_FLAGS_BIT},\n"
        f"       NATIVE_GROUP_BYTE_TEST_PC = 0x{_STRING_SCAN_EDGE[0]:x}u,\n"
        f"       NATIVE_GROUP_WORD_TEST_PC = 0x{_WORD_TEST_EDGE[0]:x}u,\n"
        f"       NATIVE_GROUP_FAULT_COMPARE_FLAGS = {_FAULT_COMPARE_FLAGS},\n"
        f"       NATIVE_GROUP_FS_BASE_AT = {_FS_BASE_AT},\n"
        f"       NATIVE_GROUP_FEATURES_AT = {_FEATURES_AT},\n"
        f"       NATIVE_GROUP_RAW_CONTROL_AT = {_RAW_CONTROL_AT},\n"
        f"       NATIVE_GROUP_FP_RESUME_AT = {_fp_resume_offset(max_depth, trace, recursive)},\n"
        f"       NATIVE_GROUP_FP_PRODUCER_AT = {_RESULT_FP_PRODUCER_AT},\n"
        f"       NATIVE_GROUP_FP_ADDRESS_AT = {_RESULT_FP_ADDRESS_AT},\n"
        f"       NATIVE_GROUP_POLL_WINDOW_AT = {_POLL_WINDOW_AT},\n"
        f"       NATIVE_GROUP_POLL_OBSERVED_AT = {_POLL_OBSERVED_AT},\n"
        f"       NATIVE_GROUP_CALL_DEPTH_AT = {_CALL_DEPTH_AT},\n"
        f"       NATIVE_GROUP_CALL_RETURNS_AT = {_CALL_RETURNS_AT},\n"
        f"       NATIVE_GROUP_CALL_TARGETS_AT = {_CALL_RETURNS_AT + 4 * max_depth},\n"
        f"       NATIVE_GROUP_CALL_ARGUMENTS_AT = {_CALL_RETURNS_AT + 8 * max_depth},\n"
        f"       NATIVE_GROUP_LOG_BEGIN_AT = {_LOG_BEGIN_AT},\n"
        f"       NATIVE_GROUP_LOG_CURSOR_AT = {_LOG_CURSOR_AT},\n"
        f"       NATIVE_GROUP_LOG_LIMIT_BIAS_AT = {_LOG_LIMIT_BIAS_AT},\n"
        f"       NATIVE_GROUP_DIRECTION_AT = {direction_at},\n"
        f"       NATIVE_GROUP_CALL_BASES_AT = {_CALL_RETURNS_AT + 12 * max_depth + 4},\n"
        f"       NATIVE_GROUP_PUBLISHED_BP_AT = {bp_at},\n"
        f"       NATIVE_GROUP_PUBLISHED_SEH_AT = {bp_at + 4},\n"
        f"       NATIVE_GROUP_LINK_RUNTIME_AT = {bp_at + 8},\n"
        f"       NATIVE_GROUP_SERVICE_EXIT = {_SERVICE_EXIT},\n"
        f"       NATIVE_GROUP_DIVIDE_EXIT = {_DIVIDE_EXIT},\n"
        f"       NATIVE_GROUP_X87_EXCEPTION_EXIT = {_X87_EXCEPTION_EXIT},\n"
        f"       NATIVE_GROUP_INDIRECT_TAIL_EXIT = {_INDIRECT_TAIL_EXIT} }};\n"
        "extern unsigned char native_retry_after_x87[], native_x87_exception_exit[];\n" +
        "static const NativeGroupFpResume native_group_fp_resumes[] = {\n" +
        resume_rows + "  {0},\n};\n" +
        "static const NativeGroupFpProducer native_group_fp_producers[] = {\n"
        "  {0, 0, 0},\n" +
        "".join(
            f"  {{{fp_sites[pc][0]}, 0x{pc:x}u, 0x{fp_sites[pc][1]:x}u, {int(pc in deferred_mmx)}}},\n"
            for pc in producers if pc) +
        "};\nstatic const uint32_t native_group_fault_history[] = {\n  " +
        ", ".join(str(index) for index in histories) +
        "\n};\nstatic const uint32_t native_group_fp_owners[] = {\n  " +
        ", ".join(f"0x{fn:x}u" for fn in owners or (0,)) +
        "\n};\nstatic const NativeGroupFaultSite native_group_fault_sites[] = {\n" +
        "".join(rows) + "};\n"
    )


def _argument_sp_delta(body, rows, scope, pc, return_pc):
    suffix = f"{pc:08X}"
    # Match the pushes and aligned reservations between the saved argument
    # boundary and CALL against the original straight-line x86 prefix.
    arg_run = re.search(
        rf"(?ms)^    \{{ _cont_esp_{suffix} = g_esp;\n"
        rf"(.*?)^    \{{ _cont_target_{suffix} = [^;\n]+; PUSH32\(esp, 0x{return_pc:08X}u\);",
        body)
    if not arg_run:
        raise ValueError(f"Native indirect-call argument boundary changed at {pc:#x}")
    count = 0
    shift_guard = re.compile(r"    (?:\{ uint32_t _v=[^;\n]+; if\(_c\) \{|"
                             r"if\(_c==1\)g_eflags=[^;\n]+;)")
    number = r"(?:0x[0-9A-Fa-f]+|\d+)"
    stack_address = rf"(?:g_)?esp(?: [+-] {number})?"
    register = r"(?:eax|ebx|ecx|edx|esi|edi|ebp)"
    stack_reference = re.compile(
        rf"    (?:{register} = (?:{stack_address}|MEM32\({stack_address}\))"
        rf"|MEM(?:8|16|32)\({stack_address}\) = (?:{register}|{number}u?)"
        rf"|MEM32\(ebp(?: \+ -?{number})?\) = (?:g_)?esp);"
    )
    from tools.recomp.lifter import Lifter

    def stack_reservation(ins):
        if (ins.mnemonic == "sub" and len(ins.operands) == 2
                and ins.operands[0].type == "reg" and ins.operands[0].reg == "esp"
                and ins.operands[1].type == "imm"):
            size = ins.operands[1].imm
            if 0 < size < 0x80000000 and size % 4 == 0:
                return size
        return 0

    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    reservation_patterns = None
    reservations = Counter()
    fp_stack_reference = re.compile(rf"    g_fp_instruction_pointer = 0x([0-9A-F]{{8}})u; "
                                    rf".* g_fp_data_pointer = {stack_address}; .*")
    fp_stack_sites = set()
    exception_head_store = "MEM32(XBOX_FS_BASE) = esp;"
    exception_head_writes = 0
    arg_source = arg_run[1].splitlines()
    arg_lines = iter(enumerate(arg_source))
    for index, line in arg_lines:
        if re.fullmatch(r"    PUSH32\(esp, [^;\n]+\);", line):
            count += 1
        elif line.startswith("    _cf = (int)((uint32_t)(esp) < "):
            if reservation_patterns is None:
                reservation_patterns = {}
                for address in scope:
                    ins = rows[address][0]
                    if size := stack_reservation(ins):
                        source, carry, *rest = lifter.lift_instruction(ins)
                        reservation_patterns[carry] = size, source, rest
            reservation = reservation_patterns.get(line.strip())
            if reservation is None:
                raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}")
            size, source, rest = reservation
            if (index == 0 or arg_source[index - 1].strip() != source
                    or [next(arg_lines, (-1, ""))[1].strip() for _ in rest] != rest):
                raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}")
            reservations[size] += 1
        elif fp := fp_stack_reference.fullmatch(line):
            # Match both generated statements to the original x87
            # load/store. Neither operation moves the integer stack.
            address = int(fp[1], 16)
            if address not in scope or address in fp_stack_sites:
                raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}")
            ins = rows[address][0]
            if (ins.mnemonic not in ("fld", "fstp") or len(ins.operands) != 1
                    or ins.operands[0].type != "mem" or ins.operands[0].mem_base != "esp"):
                raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}")
            if lifter.lift_instruction(ins) != [line.strip(), next(arg_lines, (-1, ""))[1].strip()]:
                raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}")
            fp_stack_sites.add(address)
        elif line == "    " + exception_head_store:
            exception_head_writes += 1
        elif stack_reference.fullmatch(line):
            # The x86 walk below still checks every write to ESP.
            continue
        # A lifted shift uses local C conditions to preserve its flags when
        # the count is zero. The underlying x86 stack path remains linear.
        elif (line and not line.startswith("    ") or
              re.search(r"\b(?:esp|g_esp|sp|goto|return|RECOMP_\w*CALL|recomp_cont_site)\b", line)
              or re.search(r"\bif\b", line) and not shift_guard.fullmatch(line)):
            raise ValueError(f"Native indirect-call argument setup changed at {pc:#x}: {line.strip()}")
    previous = {rows[at][0].end_address: at for at in scope}
    taken_targets = {rows[at][0].jump_target for at in scope if rows[at][0].is_branch}
    cur = pc
    remaining = count + reservations.total()
    delta = 4 * (count + 1)
    while remaining:
        if cur in taken_targets:
            raise ValueError(f"Native indirect-call argument setup is branched at {pc:#x}")
        cur = previous.get(cur)
        if cur is None:
            raise ValueError(f"Native indirect-call argument pushes changed at {pc:#x}")
        fp_stack_sites.discard(cur)
        ins = rows[cur][0]
        if ins.mnemonic == "push":
            remaining -= 1
        elif (size := stack_reservation(ins)) and reservations[size]:
            reservations[size] -= 1
            remaining -= 1
            delta += size
        elif ins.is_call or ins.is_branch or ins.is_ret or {"esp", "sp"} & set(ins.regs_written):
            raise ValueError(f"Native indirect-call argument changes ESP at {pc:#x}")
        elif (ins.mnemonic == "mov" and ins.operands[0].type == "mem"
              and ins.operands[0].mem_seg == "fs"
              and Lifter().lift_instruction(ins) == [exception_head_store]):
            exception_head_writes -= 1
    if fp_stack_sites:
        raise ValueError(f"Native indirect-call argument setup leaves the stack prefix at {pc:#x}")
    if exception_head_writes:
        raise ValueError(f"Native indirect-call exception registration changed at {pc:#x}")
    return delta


def _divide_archive_fields(pc):
    return tuple(f"_cont_fault_{field}_{pc:08X}" for field in ("code", "address", "ebp", "result"))


def _divide_recovery_entries(body, pc):
    tag = f"{pc:08X}"
    code, address, ebp, result = _divide_archive_fields(pc)
    site = f"0x{(0x100000000 | pc):X}ULL"
    call = (f"{code}=0xC0000094u; {address}=0x{tag}u; {ebp}=ebp;\n"
            f"    recomp_cont_site(&_cont_frame, {site});\ncont_call_{tag}: ;\n"
            f"    {result}=xbox_CpuException({code},{address},{ebp});\n"
            f"    ebp=g_ebp; switch({result}) {{\n")
    _, start, block = body.partition(call)
    arms, end, _ = block.partition(f"    default: xbox_ExceptionContinue({result},ebp); break; }}")
    if not start or not end or f"case {site}: goto cont_call_{tag};" not in body:
        raise ValueError(f"Native divide continuation changed at {pc:#x}")
    selected = tuple(int(match[1], 16) for line in arms.splitlines()
                     if (match := re.fullmatch(
                         r"    case 0x([0-9A-F]{8})u: recomp_cont_site\(&_cont_frame, 0\); goto cpu_resume_\1;",
                         line)))
    if pc not in selected or len(selected) != len(arms.splitlines()):
        raise ValueError(f"Native divide recovery range changed at {pc:#x}")
    return selected


def _divide_recovery(bodies, owner, divides, scopes, shared):
    slots = defaultdict(dict)
    targets = {}
    # The instruction faults once. The active caller's archive determines
    # which saved fields and which recovery addresses that fault may use.
    frames = ((pc, fn) for pc in divides for fn in shared.get(pc, (owner[pc],)))
    for pc, function in sorted(frames):
        fields = _divide_archive_fields(pc)
        selected = _divide_recovery_entries(bodies[function], pc)
        if not set(selected) <= scopes[function]:
            raise ValueError(f"Native divide recovery range changed at {pc:#x}")
        if function in targets and selected != targets[function]:
            raise ValueError(f"Native divides disagree on recovery entries in {function:#x}")
        targets[function] = selected
        slots[function][pc] = fields
    return slots, targets


def _switch_remap_bytes(translator, jump, table_end, function_end, count, predecessors):
    load = predecessors.get(jump.address)
    guard = predecessors.get(load.address) if load is not None else None
    compare = predecessors.get(guard.address) if guard is not None else None
    if not compare or (compare.mnemonic, guard.mnemonic, load.mnemonic) != ("cmp", "ja", "movzx"):
        return table_end
    index = jump.operands[0].mem_index
    destination, source = load.operands
    register, limit = compare.operands
    if (destination.type != "reg" or destination.reg != index or register != destination
            or source.type != "mem" or source.mem_size != 1 or source.mem_base != index
            or source.mem_index or source.mem_seg or source.mem_disp != table_end
            or limit.type != "imm" or not 0 <= limit.imm < function_end - table_end):
        return table_end
    end = table_end + limit.imm + 1
    raw = translator._read_func_bytes(table_end, end)
    return end if raw and len(raw) == end - table_end and all(value < count for value in raw) else table_end


def _table_data_publications(translator, body, code, computed, function_end):
    """Count old linear-lift tail annotations on proven inline table data."""
    saved = {int(tag, 16) for tag in _SAVED_TAIL_SITE.findall(body)}
    if not saved:
        return 0
    addresses = set()
    table_entries = {}
    predecessors = {ins.end_address: ins for ins in code}
    for ins in code:
        targets = computed.get(ins.address)
        if not targets:
            continue
        operand, = ins.operands
        if (operand.type != "mem" or operand.mem_base or operand.mem_seg
                or not operand.mem_index or operand.mem_scale != 4 or operand.mem_size != 4):
            continue
        base = operand.mem_disp & 0xffffffff
        if not base:
            continue
        if _computed_jump_arms(ins, body, table_entries=table_entries) != targets:
            raise ValueError(f"Native table publication domain changed at {ins.address:#x}")
        count = table_entries.get(ins.address, len(targets))
        # The SIB base can be adjusted for an index that starts at one.
        # Require the whole pointer run to match the existing C arm domain.
        for start in (base, base + 4):
            end = start + 4 * count
            raw = translator._read_func_bytes(start, end)
            if (not raw or len(raw) != end - start or set(unpack(f"<{count}I", raw)) != set(targets)
                    or any(inst.address < end and start < inst.end_address for inst in code)):
                continue
            closed_end = end == function_end
            if end < function_end and not any(inst.address < function_end and end < inst.end_address for inst in code):
                remapped_end = _switch_remap_bytes(translator, ins, end, function_end, count, predecessors)
                padding = translator._read_func_bytes(remapped_end, function_end)
                closed_end = remapped_end == function_end or padding == b"\x90" * (function_end - remapped_end)
                if not closed_end and (ins.address, end, function_end) == (0x10175D, 0x1018B4, 0x101960):
                    # The stored address at 136B3C enters the separate
                    # routine at 1018C0, behind the ten original switch arms.
                    closed_end = bool(padding) and sha256(padding).hexdigest() == (
                        "ab452bd2543348d2867eda1dac85124728f89e0a2273790d54b64ef2baf84118")
            for pc in saved:
                tag = f"{pc:08X}"
                fallthrough = (pc == function_end and closed_end and
                               f"sub_{tag}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{tag} */" in body)
                if not (start <= pc < end or fallthrough):
                    continue
                mark = f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{tag}ULL);"
                if body.count(mark) == 1 and not re.search(rf"\bgoto loc_{tag}\b", body):
                    addresses.add(pc)
    return len(addresses)


def _seh_scope_targets(batch, function, instructions, normal, *, cleanup_targets=None):
    """Find the detached filter and handler named by the CRT scope table."""
    if len(instructions) < 3:
        return ()
    first, table, prolog = instructions[:3]
    lifter = batch.translator.lifter
    if (first.mnemonic != "push" or not first.operands or first.operands[0].type != "imm"
            or table.mnemonic != "push" or
            not table.operands or table.operands[0].type != "imm" or
            prolog.call_target not in lifter.SEH_PROLOGS or
            first.end_address != table.address or table.end_address != prolog.address):
        return ()
    address = table.operands[0].imm & 0xffffffff
    scope = batch.translator._read_func_bytes(address, address + 12)
    if scope is None or len(scope) != 12:
        return ()
    enclosing, filter_address, handler = unpack("<iII", scope)
    if enclosing != -1:
        return ()
    if not filter_address:
        # The registered frame can have an outer finally and a nested
        # exception pair. Read the next record only if this function
        # actually writes that try level and the record names its parent.
        if handler not in normal and handler in batch.func_db and cleanup_targets is not None:
            cleanup_targets.add(handler)
        from tools.recomp.disasm import Operand

        level = Operand("mem", mem_base="ebp", mem_disp=-4, mem_size=4)
        if not any(ins.mnemonic == "mov" and ins.operands == [level, Operand("imm", imm=1)]
                   for ins in instructions):
            return ()
        nested = batch.translator._read_func_bytes(address + 12, address + 24)
        if nested is None or len(nested) != 12:
            return ()
        enclosing, filter_address, handler = unpack("<iII", nested)
        if enclosing != 0:
            return ()
    end = batch.func_db[function]["end"]
    if (not function < filter_address < handler < end
            or any(pc in normal or pc not in batch.func_db for pc in (filter_address, handler))):
        return ()
    return filter_address, handler


def _cxx_scope_targets(batch, function, instructions, normal, *, registration_targets=None):
    """Resolve the registration thunk and local funclets from a C++ prolog."""
    if len(instructions) < 2:
        return ()
    load, prolog = instructions[:2]
    if (load.mnemonic == "mov" and len(load.operands) == 2 and load.operands[0].reg == "eax"
            and load.operands[1].type == "imm" and load.end_address == prolog.address
            and prolog.is_call and prolog.call_target in batch.translator.lifter.SEH_PROLOGS):
        thunk = load.operands[1].imm & 0xffffffff
    else:
        # The inlined prolog pushes state -1, the handler and the old
        # FS:[0], then publishes the new registration record in FS:[0].
        registration = instructions[:7]
        if (len(registration) != 7
                or tuple(ins.bytes_hex for ins in registration[:3]) != ("55", "8bec", "6aff")
                or tuple(ins.bytes_hex for ins in registration[4:]) != ("64a100000000", "50", "64892500000000")
                or any(left.end_address != right.address for left, right in zip(registration, registration[1:]))):
            return ()
        push_thunk = registration[3]
        if not push_thunk.bytes_hex.startswith("68") or len(push_thunk.bytes_hex) != 10:
            return ()
        thunk = push_thunk.operands[0].imm & 0xffffffff
    targets = _read_cxx_registration_targets(batch, thunk)
    if targets is None:
        return ()
    if registration_targets is not None:
        registration_targets.add(thunk)
    end = batch.func_db[function]["end"]
    return tuple(sorted(pc for pc in targets if function < pc < end and pc not in normal and pc in batch.func_db))


def native_cpp_catch_return(instructions):
    # This leaf returns the next instruction to the exception dispatcher as
    # a continuation address. The current catch frame returns first.
    if instructions is None or len(instructions) != 3:
        return False
    restore, resume, ret = instructions
    return (restore.bytes_hex.startswith("8b5d") and restore.size == 3
            and resume.bytes_hex.startswith("b8") and resume.size == 5
            and ret.bytes_hex == "c3"
            and restore.end_address == resume.address and resume.end_address == ret.address
            and resume.imm_values == [ret.end_address])


def _cxx_thunk_dispatch_targets(batch, start, instructions):
    # The original runtime invokes the descriptor's actions via function
    # pointers. Their code can be outside the declaring function's body.
    if (len(instructions) != 2 or instructions[0].address != start
            or instructions[0].size != 5 or not instructions[0].bytes_hex.startswith("b8")
            or instructions[1].address != start + 5 or not instructions[1].is_jump):
        return ()
    targets = _read_cxx_registration_targets(batch, start)
    if targets is None:
        return ()
    return targets & batch.func_db.keys()


def _read_cxx_registration_targets(batch, thunk):
    """Read the original unwind and catch function pointers for a registration thunk."""
    read = batch.translator._read_func_bytes
    if thunk not in batch.func_db:
        return None
    code = read(thunk, thunk + 10)
    if not code or len(code) != 10 or code[0] != 0xb8 or code[5] != 0xe9:
        return None
    info, _, rel = unpack("<IBi", code[1:])
    if ((thunk + 10 + rel) & 0xffffffff) not in batch.func_db:
        return None
    descriptor = read(info, info + 28)
    if not descriptor or len(descriptor) != 28:
        return None
    magic, states, unwind, blocks, tries, ip_count, ip_map = unpack("<7I", descriptor)
    if magic != 0x19930520 or not states or ip_count or ip_map:
        return None
    unwind_map = read(unwind, unwind + states * 8)
    if unwind_map is None or len(unwind_map) != states * 8:
        return None
    targets = set()
    for state, (previous, action) in enumerate(iter_unpack("<iI", unwind_map)):
        if not -1 <= previous < state:
            return None
        if action:
            targets.add(action)
    if blocks:
        try_map = read(tries, tries + blocks * 20)
        if try_map is None or len(try_map) != blocks * 20:
            return None
        for begin, end, catch_end, count, handlers in iter_unpack("<iiiII", try_map):
            if not 0 <= begin <= end <= catch_end < states or not count:
                return None
            handler_map = read(handlers, handlers + count * 16)
            if handler_map is None or len(handler_map) != count * 16:
                return None
            targets.update(address for _, _, _, address in iter_unpack("<4I", handler_map))
    return targets


def _has_external_resume(body):
    return ("if ((_cont_resume >> 32) != 7) recomp_cont_invalid();" in body
            and "RECOMP_ITAIL((uint32_t)_cont_resume);" in body)


def _detached_call_sites(batch, function, instructions, body, *, cxx_only=False):
    """Account for a compiler-listed catch that keeps its own saved frame."""
    if not _has_external_resume(body):
        return set()
    normal = {ins.address for ins in instructions}
    handlers = _cxx_scope_targets(batch, function, instructions, normal)
    if not cxx_only:
        handlers += _seh_scope_targets(batch, function, instructions, normal)[1:]
    lifter = batch.translator.lifter
    end = batch.func_db[function]["end"]
    sites = set()
    # Exception transfer stores kind 7 in the parent and invokes the handler
    # as its own function. Linear C output can also list those calls under the
    # parent even though its normal CFG never enters them.
    for ins in (ins for handler in handlers for ins in _decode_function(batch, handler)):
        if (ins.address in normal or ins.address >= end or not ins.is_call or ins.call_target is None
                or ins.call_target in lifter.SEH_HELPERS):
            continue
        tag = f"{ins.address:08X}"
        site = f"0x1{tag}ULL"
        publication = (
            "    g_ebp = ebp; /* frame stays current across calls */\n    g_seh_ebp = ebp;\n"
            f"    PUSH32(esp, 0x{ins.end_address:08X}u);\n"
            f"    recomp_cont_site(&_cont_frame, {site});\ncont_call_{tag}: ;\n"
            f"    RECOMP_ABI_CALL(0x{ins.call_target:08X}u, "
        )
        if f"case {site}: goto cont_call_{tag};" in body and publication in body:
            sites.add(ins.address)
    return sites


def _indirect_archive_fields(pc):
    tag = f"{pc:08X}"
    return f"_cont_target_{tag}", f"_cont_esp_{tag}"


def _detached_indirect_sites(batch, roots, bodies, rows, owner, scopes, shared):
    """Keep old parent fields when the C++ handler owns the actual call."""
    result = {}
    for function, body in bodies.items():
        if not _has_external_resume(body) or "_cont_target_" not in body:
            continue
        normal = scopes[function]
        archived = {int(tag, 16) for tag in _SAVED_CALL_SITE.findall(body)}
        candidates = archived - normal
        candidates = {pc for pc in candidates if pc in rows and rows[pc][0].is_call
                      and rows[pc][0].call_target is None}
        if not candidates:
            continue
        instructions = [rows[pc][0] for pc in sorted(normal)]
        handlers = set(_cxx_scope_targets(batch, function, instructions, normal)) & roots
        for pc in sorted(candidates):
            ins = rows[pc][0]
            owners = shared.get(pc, {owner[pc]})
            if (not owners <= handlers or ins.end_address > batch.func_db[function]["end"]
                    or not _saved_call_body(body, ins)):
                continue
            if not all(ins.end_address in scopes[handler] and _saved_call_body(bodies[handler], ins)
                       for handler in owners):
                continue
            if not all(f"    uint32_t {field} = 0;" in body for field in _indirect_archive_fields(pc)):
                continue
            result.setdefault(function, {})[pc] = owners
    return result


_FRAME_SETUP_SOURCE = ("    ebp = esp;\n"
                       "    g_ebp = ebp; /* publish frame for frameless callees */\n"
                       "    g_seh_ebp = ebp;")


def _frame_counter_write(ins):
    return (ins.mnemonic == "dec" and ins.op_str == "ebp"
            or ins.mnemonic == "mov" and len(ins.operands) == 2
            and ins.operands[0].reg == "ebp" and ins.operands[1].type == "imm")


def _borrowed_pushed_frame(code, writes, save):
    by_pc = {ins.address: ins for ins in code}
    if not all(_frame_counter_write(ins) for ins in writes):
        return False
    pending = [save.end_address]
    borrowed, restored = set(), set()
    while pending:
        pc = pending.pop()
        if pc in borrowed or pc in restored:
            continue
        ins = by_pc.get(pc)
        if not ins:
            return False
        if ins.bytes_hex == "5d":
            restored.add(pc)
            continue
        if (ins.is_ret or {"esp", "sp"}.intersection(ins.regs_written)
                or any(arg.type == "mem" and "ebp" in (arg.mem_base, arg.mem_index)
                       for arg in ins.operands)):
            return False
        borrowed.add(pc)
        if ins.is_branch:
            pending.append(ins.jump_target)
        if not ins.is_jump:
            pending.append(ins.end_address)
    if not restored or not all(ins.address in borrowed for ins in writes):
        return False
    return not any(ins.jump_target in borrowed or (not ins.is_jump and not ins.is_ret
                                                    and ins.end_address in borrowed)
                   for ins in code if ins.address not in borrowed and ins.address != save.address)


def _borrowed_frame_register(code, writes):
    """Recognize a leaf borrowing EBP while the published base stays in its stack slot."""
    if any(ins.is_call for ins in code):
        return False
    first, last = writes[0].address, writes[-1].address
    save = next((ins for ins in code if ins.end_address == first), None)
    if save and save.bytes_hex == "55":
        return _borrowed_pushed_frame(code, writes, save)
    if not save or save.mnemonic != "mov" or len(save.operands) != 2:
        return False
    slot, source = save.operands
    if (slot.type != "mem" or slot.mem_base != "esp" or slot.mem_index or slot.mem_seg
            or slot.mem_size != 4 or source.type != "reg" or source.reg != "ebp"):
        return False
    for ins in writes:
        if _frame_counter_write(ins):
            continue
        if (ins.mnemonic != "mov" or len(ins.operands) != 2 or ins.operands[0].reg != "ebp"
                or ins.operands[1] != slot):
            return False
    if writes[-1].mnemonic != "mov" or writes[-1].operands[1] != slot:
        return False
    for ins in code:
        inside = first <= ins.address <= last
        if inside and (ins.is_ret or {"esp", "sp"}.intersection(ins.regs_written)
                       or any(arg.type == "mem" and "ebp" in (arg.mem_base, arg.mem_index)
                              for arg in ins.operands)):
            return False
        if ins.is_branch and (inside or (ins.jump_target is not None and first <= ins.jump_target <= last)):
            if not inside or ins.jump_target is None or not first <= ins.jump_target <= last:
                return False
    return True


def _restored_frame_transfer(code, writes, computed):
    """Recognize a CRT tail that restores EBP just before its indirect jump."""
    by_pc = {ins.address: ins for ins in code}
    return all(ins.mnemonic == "mov" and ins.operands[0].reg == "ebp"
               and ins.operands[1].type == "mem" and ins.operands[1].mem_size == 4
               and ins.end_address in computed and not computed[ins.end_address]
               and by_pc[ins.end_address].mnemonic == "jmp" for ins in writes)


_BORROWED_CALL_FRAMES = {
    # These aligned frames keep the base in a second stack slot while EBP
    # carries the object pointer across the original calls.
    0xEA590: "81c479b87a523c6b4433f6a1da389852924a4304dd99f364076041bae956b78c",
    0x214850: "d22e1f65c320df9528f0e35ff62e5165db52098acab114fc2771dc102839fdbd",
    # CRT invocation and cleanup code explicitly borrow their establisher's
    # frame across calls, then pop the saved local before normal return.
    0x23E040: "05a0649caae0a78b0aad1824e29dc8a91e2e0658a140504448ca55264378d961",
    0x242064: "ddebc1c59139260d7b2c745a6d6f497b5d9da7454271fa221ea67705fccc869f",
}


def _borrowed_call_frame(batch, function, body, writes):
    identity = _BORROWED_CALL_FRAMES.get(function)
    if not identity:
        return False
    raw = batch.translator._read_func_bytes(function, batch.func_db[function]["end"])
    if not raw or sha256(raw).hexdigest() != identity:
        return False
    from tools.recomp.lifter import Lifter

    lifter = Lifter()
    return all(f"    {line}\n" in body for ins in writes for line in lifter.lift_instruction(ins))


def _frame_sites(batch, rows, owner, bodies, indirect, scopes, shared, saved_calls, computed, tails, adjacent_tails,
                 tail_sources, roots, runtime_entries, decoded, indexed_call_candidates=None, runtime_call_sites=()):
    translator = batch.translator
    helpers = translator.lifter.SEH_HELPERS
    instructions = {fn: [rows[pc][0] for pc in sorted(scope | saved_calls.get(fn, set()))]
                    for fn, scope in scopes.items()}
    callees = {pc: _call_targets(ins, indirect) for pc, (ins, _) in rows.items() if ins.is_call}
    # Frameless exception entries keep an inherited local EBP across calls.
    # A native callee that can replace hardware EBP needs separate handling.
    callers = defaultdict(set)
    # Every open call has the same registered target bank. A shared graph node
    # preserves reverse reachability without repeating all caller/target pairs.
    runtime_dispatch_node = -1
    runtime_targets = set(indirect[min(runtime_call_sites)]) if runtime_call_sites else set()
    for target in runtime_targets:
        callers[target].add(runtime_dispatch_node)
    for target, caller in adjacent_tails.items():
        callers[target].add(caller)
    changes_bp = set(helpers & bodies.keys())
    local_bp_writes, local_bp_reads = set(), set()
    for function, code in instructions.items():
        for ins in code:
            row = rows[ins.address][1]
            if any(row.reg_name(reg) in ("bp", "ebp") for reg in row.regs_access()[0]):
                local_bp_reads.add(function)
            if {"ebp", "bp"}.intersection(ins.regs_written):
                local_bp_writes.add(function)
            if ins.address in runtime_call_sites:
                callers[runtime_dispatch_node].add(function)
            elif ins.is_call:
                for target in callees[ins.address]:
                    callers[target].add(function)
            elif function in tail_sources.get(ins.address, ()):
                callers[tails[ins.address]].add(function)
    changes_bp.update(local_bp_writes)
    pending = list(changes_bp)
    while pending:
        function = pending.pop()
        new_callers = callers[function] - changes_bp
        changes_bp.update(new_callers)
        pending.extend(new_callers)

    bases, setups, calls, helper_returns = {}, defaultdict(set), defaultdict(dict), set()
    shared_setups = {pc: entries for pc, entries in shared.items()
                     if (rows[pc][0].mnemonic, rows[pc][0].op_str) == ("mov", "ebp, esp")}
    frame_issues = []
    private_frames, private_writers = set(), set()
    computed_count = Counter(function for pc in computed for function in shared.get(pc, (owner[pc],)))
    tail_count = Counter(fn for origins in tail_sources.values() for fn in origins)
    tail_count.update(adjacent_tails.values())
    adjacent_successors = {caller: target for target, caller in adjacent_tails.items()}
    for function, body in bodies.items():
        code = instructions[function]
        base = {ins.address for ins in code if (ins.mnemonic, ins.op_str) == ("mov", "ebp, esp")}
        verified_base = body.count(_FRAME_SETUP_SOURCE) == len(base)
        if base & shared_setups.keys() and not verified_base:
            frame_issues.append(f"Native shared frame setup publication changed at {function:#x}")
            continue
        if function in helpers:
            returns = {ins.address for ins in code if ins.is_ret}
            publications = re.findall(r"g_seh_ebp = ebp; esp \+= \d+; recomp_cont_leave\(&_cont_frame\); "
                                      r"return; /\* ret(?: \d+)? \*/", body)
            if (not returns or any(ins.is_call for ins in code) or not verified_base
                    or body.count("g_ebp = ") != len(base)
                    or body.count("g_seh_ebp = ") != len(returns) + len(base) or len(publications) != len(returns)
                    or "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" not in body):
                raise ValueError(f"Native CRT helper frame changed at {function:#x}")
            bases[function] = _FRAME_FROM_SEH
            for pc in base:
                setups[pc].add(function)
            helper_returns.update(returns)
            continue
        helper_calls = {ins.address for ins in code if ins.is_call and ins.call_target in helpers}
        standard = translator._func_has_prologue(code)
        if not standard and not helper_calls:
            inherits = "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" in body
            from_gpr = "ebp = g_ebp;  /* frameless: caller's frame */" in body
            seh_writes = body.count("g_seh_ebp = ")
            expected_seh = len(base) + computed_count[function] + tail_count[function]
            if seh_writes > expected_seh and computed_count[function]:
                seh_writes -= _table_data_publications(translator, body, code, computed,
                                                        batch.func_db[function]["end"])
            private = ((inherits or from_gpr) and '{"ebp", &ebp, sizeof ebp}' in body
                       and verified_base and body.count("g_ebp = ") == len(base)
                       and seh_writes == expected_seh)
            if computed_count[function] and not private:
                frame_issues.append(f"Native computed tail needs a published frame at {function:#x}: "
                                    f"SEH writes {seh_writes}, expected {expected_seh}")
                continue
            fp_boundary = inherits and any(_x87_form(rows[ins.address][1]) in (
                "memory", "register", "wait", "load_control", "legacy_restore"
            ) for ins in code)
            jump_frame = inherits and (
                function == getattr(translator.lifter, "SETJMP_FN", None)
                or any(_crt_jump_kind(translator.lifter, ins) == 1 for ins in code)
            )
            if private and (computed_count[function] or function in local_bp_writes or function in adjacent_successors
                            or fp_boundary or jump_frame or function in local_bp_reads
                            or (from_gpr and not inherits and tail_count[function])
                            or tail_count[function] and (
                                _PUBLISH_SITE.search(body) or any(ins.is_call for ins in code))):
                # The C caller keeps its local independent. Bind the same
                # archived local for this frame even when it uses EBP as a
                # scratch register, then restore the caller's value on return.
                bases[function] = _FRAME_FROM_SEH if inherits else _FRAME_FROM_GPR
                private_frames.add(function)
                for pc in base:
                    setups[pc].add(function)
                if function in local_bp_writes:
                    private_writers.add(function)
            elif (function not in changes_bp and any(ins.is_call for ins in code)
                    and inherits and "g_ebp = " not in body and not seh_writes):
                bases[function] = _FRAME_FROM_SEH
            continue
        if not standard and "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" not in body:
            raise ValueError(f"Native CRT frame does not inherit EBP at {function:#x}")
        owns_frame = translator._func_owns_a_frame(code)
        frame_writes = [ins for ins in code if {"ebp", "bp"}.intersection(ins.regs_written)]
        private_writes = [
            ins for ins in frame_writes
            if (ins.mnemonic, ins.op_str) not in (("mov", "ebp, esp"), ("leave", ""), ("pop", "ebp"))
            # The existing bank restore loads EBP from its guest stack slot,
            # as POP EBP does. The call publication checks still apply.
            and (ins.mnemonic,ins.bytes_hex) != ("popal","61")
        ]
        if standard and private_writes:
            if _borrowed_call_frame(batch, function, body, private_writes):
                private_frames.add(function)
            elif (not _restored_frame_transfer(code, private_writes, computed)
                  and not _borrowed_frame_register(code, private_writes)):
                frame_issues.append(f"Unsupported native standard frame write at {function:#x}")
        direct = {ins.address for ins in code if ins.is_call and ins.call_target is not None}
        published = direct if owns_frame else helper_calls
        for pc in published:
            end = rows[pc][0].end_address
            prefix = "    g_seh_ebp = ebp; /* publish frame to SEH helper */\n" if pc in helper_calls else ""
            if owns_frame:
                prefix += "    g_ebp = ebp; /* frame stays current across calls */\n    g_seh_ebp = ebp;\n"
            if kind := _crt_jump_kind(translator.lifter, rows[pc][0]):
                boundary = _crt_jump_boundary(rows[pc][0], kind)[1]
            else:
                boundary = (f"    PUSH32(esp, 0x{end:08X}u);\n"
                            f"    recomp_cont_site(&_cont_frame, 0x{(0x100000000 | pc):X}ULL);")
            if prefix + boundary not in body:
                raise ValueError(f"Native caller base publication changed at {pc:#x}")
            # An archive resumes a suspended callee without executing its
            # caller's CALL again. Only a shared cleanup remains reachable
            # under both identities after that callee returns.
            if pc in scopes[function] or (pc in shared and pc in saved_calls.get(function, ())):
                calls[pc][function] = owns_frame
        expected = len(base) + (len(direct) if owns_frame else 0)
        expected_seh = expected + len(helper_calls) + computed_count[function] + tail_count[function]
        published_seh = body.count("g_seh_ebp = ")
        if published_seh > expected_seh and computed_count[function]:
            published_seh -= _table_data_publications(translator, body, code, computed, batch.func_db[function]["end"])
        if owns_frame and published_seh > expected_seh:
            detached = len(_detached_call_sites(batch, function, code, body))
            expected += detached
            expected_seh += detached
        if (body.count("g_ebp = ebp; /* publish frame for frameless callees */") != len(base)
                or body.count("g_ebp = ") != expected
                or published_seh != expected_seh
                or body.count("ebp = g_seh_ebp; /* read back frame from SEH helper */") != len(helper_calls)):
            frame_issues.append(f"Native frame publication changed at {function:#x}: "
                                f"SEH writes {published_seh}, expected {expected_seh}")
        bases[function] = _FRAME_FROM_GPR if standard else _FRAME_FROM_SEH
        for pc in base:
            setups[pc].add(function)
    for pc, entries in shared_setups.items():
        if setups.get(pc) != entries:
            frame_issues.append(f"Native shared frame setup has inconsistent owners at {pc:#x}: "
                                f"unverified {list(map(hex, sorted(entries - setups.get(pc, set()))))}")
    if frame_issues:
        raise ValueError("\n".join(frame_issues))
    inherited = {function for function, base in bases.items() if base == _FRAME_FROM_SEH}
    # A frameless source must load the inherited SEH pointer before it can
    # publish that pointer to a target that uses it.
    tail_parents = defaultdict(set)
    for pc, target in tails.items():
        tail_parents[target].update(tail_sources[pc])
    for target, caller in adjacent_tails.items():
        tail_parents[target].add(caller)
    pending = list(inherited)
    while pending:
        for function in tail_parents[pending.pop()] - bases.keys():
            body = bodies[function]
            code = instructions[function]
            if (any(ins.is_call or {"ebp", "bp"}.intersection(ins.regs_written) for ins in code)
                    or "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" not in body
                    or "g_ebp = " in body or body.count("g_seh_ebp = ") != tail_count[function]):
                raise ValueError(f"Native tail needs a published frame at {function:#x}")
            bases[function] = _FRAME_FROM_SEH
            inherited.add(function)
            pending.append(function)
    indexed_call_targets = {
        pc: linked for pc, targets in (indexed_call_candidates or {}).items()
        if (linked := tuple(target for target in targets if target in inherited))
    }
    eligible_methods = roots & set(runtime_entries) & inherited
    prefixes = _published_method_prefixes(batch, rows) if runtime_entries and (computed or eligible_methods) else {}
    object_call_targets = (_linked_receiver_methods(rows, owner, shared, runtime_call_sites, eligible_methods,
                                                    prefixes, instructions)
                           if eligible_methods and prefixes else {})
    # Each admitted entry reloads the published SEH value and restores the
    # caller's original EBP. Its writes cannot escape across the new edge.
    for pc, targets in (indexed_call_targets | object_call_targets).items():
        callees[pc] += targets
    plain_leaves = {
        function for function in (roots & set(runtime_entries)) - bases.keys() - local_bp_reads - local_bp_writes
        if "fpo_leaf: inherit caller's frame" not in bodies[function] and leaf_without_poll(instructions[function])
    }
    computed_tails = _linked_computed_tails(batch, roots, runtime_entries, decoded, rows, owner, bodies,
                                           shared, computed, bases, plain_leaves, prefixes)
    for pc, targets in computed_tails.items():
        for target in targets:
            callers[target].add(owner[pc])
    # An unframed routine can carry an ancestor's private EBP through to a
    # later call. Rebind only at the edge that consumes the published value.
    gpr_calls, walked = set(), set()
    shared_frames = set().union(*shared.values())
    shared_inherited = {fn for fn in inherited & shared_frames
                        if not translator._func_owns_a_frame(instructions[fn])}
    pending = deque(private_frames | shared_inherited)
    while pending:
        function = pending.popleft()
        if function in walked:
            continue
        walked.add(function)
        if (target := adjacent_successors.get(function)) is not None and target not in bases:
            pending.append(target)
        for ins in instructions[function]:
            if function in tail_sources.get(ins.address, ()):
                target = tails[ins.address]
                if target in instructions and target not in bases:
                    pending.append(target)
                continue
            for target in callees.get(ins.address, ()):
                if target not in instructions:
                    continue
                if target not in bases:
                    pending.append(target)
                elif bases[target] == _FRAME_FROM_GPR and not calls.get(ins.address, {}).get(function):
                    if target not in private_frames:
                        if "ebp = g_ebp;  /* prologue saves caller's frame */" not in bodies[target]:
                            raise ValueError(f"Native published EBP initializer changed at {target:#x}")
                        if function not in bases:
                            # A standard callee already saves the hardware EBP on the guest stack.
                            # A frameless caller has no separate EBP local in its continuation.
                            continue
                    gpr_calls.add(ins.address)

    call_frame_bases, untracked_callers = {}, set()
    archived_call_owners = defaultdict(set)
    for function, sites in saved_calls.items():
        for pc in sites:
            archived_call_owners[pc].add(function)

    def bind_call(pc, base):
        ins = rows[pc][0]
        # Check the original call and its saved boundary before giving
        # this edge a separate native EBP slot.
        name = f"{pc:08X}"
        pushed = f"    PUSH32(esp, 0x{ins.end_address:08X}u);"
        if ins.call_target is not None:
            prefix = re.escape(pushed)
            invocation = rf"RECOMP_ABI_CALL\(0x{ins.call_target:08X}u, \w+\);"
        else:
            from tools.recomp.lifter import _fmt_operand_read
            operand = _fmt_operand_read(ins.operands[0])
            prefix = re.escape(f"    {{ _cont_target_{name} = {operand};" + pushed[3:])
            invocation = rf"RECOMP_ICALL_SAFE_AT(?:_CC)?\(_cont_target_{name}, _cont_esp_{name}, 0x{name}u\);"
        source = re.compile(
            rf"{prefix}\n"
            rf"    recomp_cont_site\(&(_cont_frame|_cont_state\.frame), 0x1{name}ULL\);\n"
            rf"cont_call_{name}: ;\n"
            rf"    {invocation}"
        )
        origins = set(shared.get(pc, (owner[pc],))) | archived_call_owners[pc]
        if _crt_jump_kind(translator.lifter, ins) == 4:
            boundary = _crt_jump_boundary(ins, 4)[1]
            valid = all(boundary in bodies[fn] for fn in origins)
        else:
            valid = all(f"case 0x1{name}ULL: goto cont_call_{name};" in bodies[fn] and
                        source.search(bodies[fn]) for fn in origins)
        if not valid:
            raise ValueError(f"Native inherited frame call source changed at {pc:#x}")
        call_frame_bases[pc] = base
        untracked_callers.update(origins - bases.keys())

    for pc, (ins, _) in rows.items():
        targets = callees.get(pc, ())
        bind_gpr = pc in gpr_calls
        bind_seh = pc in indexed_call_targets or pc in object_call_targets or (
            inherited.intersection(targets) and (pc not in calls or private_writers.intersection(targets)))
        if bind_gpr or bind_seh:
            base = (_FRAME_FROM_GPR if bind_gpr else 0) | (_FRAME_FROM_SEH if bind_seh else 0)
            if (base == _FRAME_FROM_SEH and ins.call_target in inherited
                    and translator._recovered_cfg.get(ins.call_target, {}).get("imported_helper")):
                # These raw guest helpers read their caller's current EBP.
                # A nonstandard prologue may never have published that value.
                base = _FRAME_PUBLISH_LIVE_SEH
            bind_call(pc,base)
        if ins.is_branch and pc not in tails and ins.jump_target in inherited:
            origins = shared.get(pc, (owner[pc],))
            if any(ins.jump_target not in scopes[fn] for fn in origins):
                raise ValueError(f"Native inherited frame requires a call at {pc:#x}")
        if pc in tails and tails[pc] in inherited and tail_sources[pc] - bases.keys():
            raise ValueError(f"Native inherited frame needs a published tail at {pc:#x}")
    for target, caller in adjacent_tails.items():
        if target in inherited and caller not in bases:
            raise ValueError(f"Native adjacent tail needs an inherited frame at {target:#x}")
    # A private C local survives the call even when an opaque descendant
    # replaces hardware EBP. Cut propagation at those calls, then emit a
    # return restore only where a remaining path can actually clobber EBP.
    private_calls = {
        ins.address: set(callees[ins.address]) - helpers
        for function in private_frames for ins in instructions[function]
        if ins.is_call and ins.address not in call_frame_bases
    }
    exposed_writers = set(local_bp_writes)
    parents = defaultdict(set)
    for target in runtime_targets - helpers:
        parents[target].add(runtime_dispatch_node)
    for target, caller in adjacent_tails.items():
        parents[target].add(caller)
    for pc, targets in computed_tails.items():
        for target in targets:
            parents[target].add(owner[pc])
    for function, code in instructions.items():
        for ins in code:
            pc = ins.address
            if ins.is_call and pc not in call_frame_bases and pc not in private_calls:
                if pc in runtime_call_sites:
                    parents[runtime_dispatch_node].add(function)
                else:
                    for target in callees[pc]:
                        if target not in helpers:
                            parents[target].add(function)
            elif function in tail_sources.get(pc, ()):
                parents[tails[pc]].add(function)
    pending = deque(exposed_writers)
    while pending:
        fn = pending.popleft()
        new_parents = parents[fn] - exposed_writers
        exposed_writers.update(new_parents)
        pending.extend(new_parents)
    for pc, targets in private_calls.items():
        if exposed_writers.intersection(targets):
            bind_call(pc, 0)
    # An older snapshot records EBP only for frames that own a C local.
    # Check that any intervening frameless callers treat it as opaque.
    pending = deque(untracked_callers)
    checked = set(bases)
    while pending:
        fn = pending.popleft()
        if fn in checked:
            continue
        checked.add(fn)
        if fn != runtime_dispatch_node:
            for ins in instructions[fn]:
                row = rows[ins.address][1]
                if any(row.reg_name(reg) in ("bp", "ebp") for access in row.regs_access() for reg in access):
                    raise ValueError(f"Native untracked caller uses EBP at {ins.address:#x}")
        pending.extend(callers[fn] - checked)
    return (bases, set(setups), calls, helper_returns, call_frame_bases, computed_tails,
            indexed_call_targets, object_call_targets)


def _resume_table(roots, bodies, rows, owner, scopes, shared, saved_calls, polls, indirect, domains,
                  kernel, kernel_returns, runtime_calls, terminal_calls, tails, divide_slots, divide_returns,
                  external_functions, frame_bases, trace_points, computed, call_frame_bases, frameless_leaves,
                  font_upload, fp_leaves, adjacent_tails, adjacent_returns, direct_services, legacy_locals,
                  tail_sources, crt_jumps, detached_indirect, patched_calls, archived_argument_owners,
                  computed_tails, indexed_call_targets=None, archived_polls=(), legacy_archived_polls=(),
                  grid_middle=False):
    indexed_call_targets = indexed_call_targets or {}
    # Use the deepest path for an acyclic journal, and grow it on demand
    # when a direct or runtime-selected call can reenter an active function.
    graph = {fn: set() for fn in bodies}
    linked_sites = runtime_calls & indirect.keys()
    runtime_callers = {fn for pc in linked_sites for fn in shared.get(pc, (owner[pc],))}
    runtime_targets = indirect[min(linked_sites)] if linked_sites else ()
    indexed_children = defaultdict(set)
    for pc, targets in indexed_call_targets.items():
        for caller in shared.get(pc, (owner[pc],)):
            indexed_children[caller].update(targets)
    calls, jump_sites = [], []
    for pc, (ins, _) in sorted(rows.items()):
        if ins.is_call:
            callers = shared.get(pc, (owner[pc],))
            if kind := crt_jumps.get(pc):
                fields, boundary = _crt_jump_boundary(ins, kind)
                for fn in sorted(callers):
                    site = f"0x{(kind << 32) | pc:X}ULL"
                    if boundary not in bodies[fn] or f"case {site}: goto cont_" not in bodies[fn]:
                        raise ValueError(f"Native CRT jump continuation changed at {pc:#x}")
                    jump_sites.append((fn, pc, kind, fields))
                if kind == 1:
                    continue
            if pc not in kernel and pc not in runtime_calls and pc not in direct_services:
                targets = _call_targets(ins, indirect)
                for fn in callers:
                    graph[fn].update(targets)
            calls.extend((fn, ins.call_target, pc, ins.end_address) for fn in callers)
        elif pc in tails:
            for fn in tail_sources[pc]:
                graph[fn].add(tails[pc])
                calls.append((fn, tails[pc], pc, pc | _TAIL_RETURN))
    for target, caller in adjacent_tails.items():
        graph[caller].add(target)
        calls.append((caller, target, target, target | _TAIL_RETURN))
    for pc, targets in computed_tails.items():
        graph[owner[pc]].update(targets)
    for fn, sites in saved_calls.items():
        for pc in sites:
            ins, _ = rows[pc]
            if pc not in direct_services:
                graph[fn].add(ins.call_target)
            calls.append((fn, ins.call_target, pc, ins.end_address))
    entry_trace, _, after_trace, events = trace_points
    poll_origins = {origin for origin, _ in polls}
    features = {fn: ((_FEATURE_BP_STATE if fn in frame_bases else 0) |
                     (_FEATURE_TRACE if fn in entry_trace else 0)) for fn in bodies}
    for fn, scope in scopes.items():
        for pc in scope:
            ins, row = rows[pc]
            if ins.mnemonic in _PREFETCH_HINTS:
                continue
            if _uses_fs(row):
                features[fn] |= _FEATURE_FS
            string = ins.mnemonic in _REPEAT_STRING or ins.mnemonic in _REPEAT_COMPARE or _single_string(row) is not None
            if string or ins.mnemonic in ("cld", "std") or ins.mnemonic in _STACK_FLAGS:
                features[fn] |= _FEATURE_DIRECTION
            if pc in poll_origins:
                features[fn] |= _FEATURE_POLL
            if _needs_native_fp(ins, row, string):
                features[fn] |= _FEATURE_FP
    if grid_middle:
        features[street_native_c.GRID_OWNER] |= _FEATURE_FP
    # One shared dispatcher node keeps the graph linear in the number of
    # callers and targets. This node does not push a guest or journal frame.
    dispatcher = -1
    children = graph.copy()
    if runtime_callers:
        children[dispatcher] = set(runtime_targets)
        children.update((fn, graph[fn] | indexed_children.get(fn, set()) | {dispatcher})
                        for fn in runtime_callers)
        features[dispatcher] = 0
    reachable = set(roots)
    pending = deque(roots)
    while pending:
        unseen = children[pending.popleft()] - reachable
        reachable.update(unseen)
        pending.extend(unseen)
    if reachable - {dispatcher} != bodies.keys():
        raise ValueError("Unreachable native function")
    parents = defaultdict(set)
    for fn, targets in children.items():
        for target in targets:
            parents[target].add(fn)
    # Propagate requirements through recursive edges as well as the DAG.
    pending.extend(fn for fn in children if features[fn])
    while pending:
        target = pending.popleft()
        for fn in parents[target]:
            # Indirect dispatch can activate FP when it selects the target.
            flags = features[target]
            if target == dispatcher or (fn in indexed_children and target not in graph[fn]):
                flags &= ~_FEATURE_FP
            if flags & ~features[fn]:
                features[fn] |= flags
                pending.append(fn)
    # This bit identifies a host invocation, so it must not propagate to
    # ordinary callers through the instruction requirements above.
    features.pop(dispatcher, None)
    depth = {fn: int(fn != dispatcher) for fn in children}
    remaining = {fn: len(targets) for fn, targets in children.items()}
    pending.extend(fn for fn, count in remaining.items() if count == 0)
    while pending:
        target = pending.popleft()
        for fn in parents[target]:
            depth[fn] = max(depth[fn], depth[target] + (fn != dispatcher))
            remaining[fn] -= 1
            if remaining[fn] == 0:
                pending.append(fn)
    recursive = any(remaining.values())
    max_depth = max(depth[fn] for fn in roots) if not recursive else 16

    standard_names = ("_flags", "_fa", "_fb", "_fas", "_fbs", "_cf")
    pair_names = defaultdict(set)
    for function, callee, pc, _ in calls:
        if callee is None:
            pair_names[function].update(_indirect_archive_fields(pc))
    for pc in computed:
        for function in shared.get(pc, (owner[pc],)):
            pair_names[function].add(f"_cont_target_{pc:08X}")
    for function, _, _, fields in jump_sites:
        pair_names[function].update(fields)
    functions, locations, slots, fault_targets = [], [], {}, []
    inline_local_words = 8  # Six flag slots, EBP, and one extra word in the initial 32-byte clear.
    local_words = inline_local_words
    tail_functions = set().union(*tail_sources.values()) | set(adjacent_tails.values())
    observers = ({fn for pc in poll_origins for fn in shared.get(pc, (owner[pc],))
                  if fn not in tail_sources.get(pc, ())}
                 | {fn for fn, _, _, ret in calls if not ret & _TAIL_RETURN})
    frame_writers = {owner[pc] for pc, (ins, _) in rows.items()
                     if {"ebp", "bp"}.intersection(ins.regs_written)}
    tail_targets = set(tails.values()) | adjacent_tails.keys()
    internal_entries = (set(runtime_targets) | {target for callees in graph.values() for target in callees}
                        | {target for targets in indexed_call_targets.values() for target in targets})
    return_counts = Counter(owner[pc] for pc, (ins, _) in rows.items() if ins.is_ret)
    layout_issues = []
    for function, body in sorted(bodies.items()):
        divide_fields = divide_slots.get(function, {})
        fpo = function in tail_functions or bool(divide_fields)
        base = frame_bases.get(function, 0)
        if "title_flag_fields, 6)" in body and "recomp_cont_enter_relative(&_cont_state.frame" in body:
            local_names = standard_names
        else:
            declared = tuple(_FRAME_LOCAL.findall(body))
            entered = re.search(r'recomp_cont_enter\(&_cont_frame, 0x[0-9A-F]+u, _cont_locals, (\d+)\)', body)
            empty_fp = function in fp_leaves
            if empty_fp and not entered:
                entered = re.search(r'recomp_cont_enter\(&_cont_frame, 0x[0-9A-F]+u, NULL, (0)\)', body)
            allowed = set(standard_names) | pair_names[function]
            allowed.update(name for pc in detached_indirect.get(function, ())
                           for name in _indirect_archive_fields(pc))
            if font_upload and function == _FONT_UPLOAD_ENTRY:
                allowed.add(_FONT_UPLOAD_LOCAL)
            if fpo:
                # The archived frame pointer is the inherited SEH value.
                # Original EBP changes need separate frame reconstruction.
                if not base and (
                    (function in tail_functions and function in observers) or function in frame_writers
                    or "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" not in body
                ):
                    layout_issues.append(f"Native frame needs EBP tracking at {function:#x}")
                    continue
                allowed.add("ebp")
                allowed.update(field for fields in divide_fields.values() for field in fields)
            elif base:
                allowed.add("ebp")
            elif ("ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" in body
                    and function in roots and function not in internal_entries and function not in observers
                    and "g_ebp = " not in body):
                # At an isolated entry the original C body takes its private
                # EBP from the inherited SEH frame. Its result can separately
                # publish EBP back to that frame (the CRT SEH helpers do).
                seh_writes = body.count("g_seh_ebp = ")
                seh_returns = re.findall(r"g_seh_ebp = ebp; esp \+= \d+; recomp_cont_leave\(&_cont_frame\); "
                                         r"return; /\* ret(?: \d+)? \*/", body)
                if seh_writes and not (seh_writes == len(seh_returns) == return_counts[function]):
                    layout_issues.append(f"Native SEH frame publication changed at {function:#x}: "
                                         f"{seh_writes} writes, {len(seh_returns)} on returns")
                    continue
                features[function] |= _FEATURE_INHERITED_BP
                if seh_writes:
                    features[function] |= _FEATURE_SEH_RETURN_BP
                fpo = True
                allowed.add("ebp")
            if not entered:
                frameless_tail = function in tail_targets and function not in roots
                closed_leaf = ("recomp_cont_" not in body and "RECOMP_TRACE_" not in body and
                               leaf_without_poll([rows[pc][0] for pc in sorted(scopes[function])]))
                if declared or function in observers or not (
                        frameless_tail or closed_leaf or function in frameless_leaves or empty_fp):
                    layout_issues.append(f"Native continuation frame missing at {function:#x}")
                    continue
            else:
                unexpected = [name for name, ref, size in declared
                              if name not in allowed or name != ref or name != size]
                if len(declared) != int(entered[1]) or unexpected:
                    layout_issues.append(f"Native continuation locals changed at {function:#x}: "
                                         f"{len(declared)} declarations for {entered[1]} fields, "
                                         f"unexpected {', '.join(unexpected) or 'none'}")
                    continue
            local_names = tuple(name for name, _, _ in declared)
            if empty_fp and base and not entered:
                # The host may deliver an x87 exception within this leaf.
                # An archived handler needs its live frame pointer.
                local_names += ("ebp",)
        layout = {name: i for i, name in enumerate(standard_names)}
        archive_bp = "ebp" in legacy_locals.get(function, ()) and "ebp" not in local_names
        if archive_bp:
            features[function] |= _FEATURE_ARCHIVE_SEH_BP
        if fpo or base or archive_bp:
            layout["ebp"] = _FRAME_EBP_SLOT
        variable_fields = (*sorted(pair_names[function]),
                           *(field for fields in divide_fields.values() for field in fields))
        if font_upload and function == _FONT_UPLOAD_ENTRY:
            variable_fields += (_FONT_UPLOAD_LOCAL,)
        layout.update({name: i for i, name in enumerate(variable_fields, len(layout))})
        missing = set(variable_fields + (("ebp",) if fpo or base else ())) - set(local_names)
        if missing:
            layout_issues.append(f"Missing native continuation locals at {function:#x}: {', '.join(sorted(missing))}")
            continue
        used_words = len(layout)
        local_names = legacy_locals.get(function, local_names)
        if (grid_middle and function == street_native_c.GRID_OWNER
                and (local_names != ("ebp", *standard_names) or not base)):
            raise ValueError("Native street archive locals have different offsets")
        dormant = set(local_names) - layout.keys()
        if dormant:
            # These initialized fields have no live writer in this frame.
            # Keep their archive names and order at one zero-initialized word.
            layout.update(dict.fromkeys(dormant, used_words))
            used_words += 1
        slots[function] = layout
        local_words = max(local_words, used_words)
        selected = divide_returns.get(function, ())
        external = function in external_functions
        functions.append((function, len(locations), len(local_names), len(fault_targets), len(selected),
                          int(external), base, used_words))
        fault_targets.extend(selected)
        locations.extend((name, layout[name]) for name in local_names)
    if layout_issues:
        raise ValueError("\n".join(layout_issues))
    for function, callee, pc, ret in calls:
        body = bodies[function]
        if ret & _TAIL_RETURN:
            # A C fallthrough records the next entry, while a branch records
            # its source PC. The native journal always identifies its edge.
            identity = rows[pc][0].end_address if pc in tails and not rows[pc][0].is_branch else pc
            site = f"0x{(0x300000000 | identity):X}ULL"
            if (f"case {site}: goto cont_tail_{identity:08X};" not in body or
                    f"g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, {site});\n"
                    f"cont_tail_{identity:08X}: ;\n"
                    f"    sub_{callee:08X}(); recomp_cont_leave(&_cont_frame); return;" not in body):
                raise ValueError(f"Native tail continuation changed at {identity:#x}")
        elif pc not in crt_jumps and f"case 0x{(0x100000000 | pc):X}ULL:" not in body:
            raise ValueError(f"Native caller continuation changed at {pc:#x}")
        elif pc in direct_services:
            target, symbol = direct_services[pc]
            original = (f"cont_call_{pc:08X}: ;\n"
                        f"    RECOMP_ABI_CALL(0x{target:08X}u, {symbol}); /* call 0x{target:08X} */")
            if callee != target or original not in body:
                raise ValueError(f"Existing native call boundary changed at {pc:#x}")
    poll_functions = {(target, fn) for pc, target in polls for fn in shared.get(pc, (owner[pc],))
                      if fn not in tail_sources.get(pc, ())}
    for target, function in (*archived_polls, *legacy_archived_polls):
        if target not in scopes[function]:
            raise ValueError(f"Archived recovery entry is outside its original scope at {target:#x}")
    poll_functions.update(archived_polls)
    for target, function in sorted(poll_functions):
        if any(f"case 0x{(kind | target):X}ULL:" not in bodies[function]
               for kind in (0x200000000, 0xa00000000)):
            raise ValueError(f"Native recovery entry changed at {target:#x}")
    poll_functions.update(legacy_archived_polls)

    result = [f"#define NATIVE_GROUP_MAX_DEPTH {max_depth}\n"
              f"#define NATIVE_GROUP_FEATURE_FP {_FEATURE_FP}u\n"
              f"#define NATIVE_GROUP_FEATURE_POLL {_FEATURE_POLL}u\n"
              f"#define NATIVE_GROUP_FEATURE_FS {_FEATURE_FS}u\n"
              f"#define NATIVE_GROUP_FEATURE_INHERITED_BP {_FEATURE_INHERITED_BP}u\n"
              f"#define NATIVE_GROUP_FEATURE_SEH_RETURN_BP {_FEATURE_SEH_RETURN_BP}u\n"
              f"#define NATIVE_GROUP_FEATURE_DIRECTION {_FEATURE_DIRECTION}u\n"
              f"#define NATIVE_GROUP_FEATURE_BP_STATE {_FEATURE_BP_STATE}u\n"
              f"#define NATIVE_GROUP_FEATURE_ARCHIVE_SEH_BP {_FEATURE_ARCHIVE_SEH_BP}u\n"
              f"#define NATIVE_GROUP_TAIL_RETURN 0x{_TAIL_RETURN:x}u\n"
              f"#define NATIVE_GROUP_EBP_SLOT {_FRAME_EBP_SLOT}\n"
              f"#define NATIVE_GROUP_INLINE_LOCAL_WORDS {inline_local_words}\n"
              f"#define NATIVE_GROUP_EBP_FROM_SEH {_FRAME_FROM_SEH}\n",
              "typedef struct NativeGroupActivation {\n"
              "  RecompContFrame cont;\n  int tracks_ebp;\n  uint32_t active_target;\n"
              "  union {\n"
              "    uint64_t active_binding;\n"
              "    struct {\n"
              "      uint32_t active_return;\n"
              "      uint16_t active_target_slot, active_argument_slot;\n"
              "    };\n"
              "  };\n"
              f"  uint64_t active_site;\n  uint32_t locals[{local_words}];\n"
              "} NativeGroupActivation;\n",
              "static const RecompContLocalOffset native_group_locals[] = {\n"]
    if recursive:
        result.insert(0, f"#define NATIVE_GROUP_GROW_CALL_LOG_EXIT {_GROW_CALL_LOG_EXIT}u\n")
    for name, i in locations:
        result.append(f'  {{"{name}", offsetof(NativeGroupActivation, locals[{i}]), sizeof(uint32_t)}},\n')
    if not locations:
        result.append("  {0},\n")
    result.append("};\nstatic const NativeGroupFunction native_group_functions[] = {\n")
    for function, first, count, fault_first, fault_count, external, base, used_words in functions:
        result.append(f"  {{0x{function:x}u, {first}, {count}, {features[function]}, "
                      f"{fault_first}, {fault_count}, {external}, {base}, {used_words}}},\n")
    result.append("};\n")
    # A small immutable directory bounds the binary search of the same sorted table.
    function_addresses = [function[0] for function in functions]
    function_indices = {pc: index for index, pc in enumerate(function_addresses)}
    bucket_shift = 10
    first_bucket = function_addresses[0] >> bucket_shift
    last_bucket = function_addresses[-1] >> bucket_shift
    boundaries = [bisect_left(function_addresses, bucket << bucket_shift)
                  for bucket in range(first_bucket, last_bucket + 2)]
    result.append(f"#define NATIVE_GROUP_FUNCTION_BUCKET_SHIFT {bucket_shift}\n"
                  f"#define NATIVE_GROUP_FUNCTION_FIRST_BUCKET {first_bucket}u\n"
                  "static const uint32_t native_group_function_bounds[] = {\n")
    for start in range(0, len(boundaries), 16):
        result.append("  " + ", ".join(map(str, boundaries[start:start + 16])) + ",\n")
    result.append("};\nstatic const uint32_t native_group_fault_returns[] = {\n  ")
    result.append(", ".join(f"0x{target:x}u" for target in fault_targets or (0,)) + "\n};\n")
    argument_by_owner = defaultdict(dict)
    argument_issues = []
    service_rows, call_rows = [], []
    for fn, callee, pc, address in calls:
        tail = bool(address & _TAIL_RETURN)
        # The fixed flag locals precede all variable fields. Slot zero
        # denotes a direct target or an absent argument on the live stack.
        target_index, target_count, target_slot, argument_slot = 0, 0, 0, 0
        if callee is None:
            selected = indirect.get(pc, ())
            suffix = f"{pc:08X}"
            target_index, target_count = domains.get(selected, 0), len(selected)
            target_slot = slots[fn][f"_cont_target_{suffix}"]
            argument_slot = slots[fn][f"_cont_esp_{suffix}"]
            body = bodies[fn]
            try:
                argument_owner = archived_argument_owners.get((fn, pc), fn)
                delta = _argument_sp_delta(body, rows, scopes[argument_owner], pc, address)
            except ValueError as error:
                argument_issues.append(f"{error} in {fn:#x}")
                continue
            if fn in argument_by_owner[pc] and argument_by_owner[pc][fn] != delta:
                raise ValueError(f"Native call argument boundary is ambiguous in {fn:#x} at {pc:#x}")
            argument_by_owner[pc][fn] = delta
        elif font_upload and fn == _FONT_UPLOAD_ENTRY:
            if tail:
                raise ValueError("Native font upload unexpectedly tail-calls")
            argument_slot = slots[fn][_FONT_UPLOAD_LOCAL]
        continuation = 0 if not tail and pc in terminal_calls else address
        runtime = "NATIVE_GROUP_DIRECT_SERVICE" if not tail and pc in direct_services else str(
            int(not tail and pc in runtime_calls))
        attributes = f", {runtime}, NATIVE_GROUP_INHERITED_EBP_CALL" if not tail and pc in call_frame_bases else (
            f", {runtime}" if runtime != "0" else "")
        if indexed := indexed_call_targets.get(pc):
            attributes += f", {domains[indexed]}, {len(indexed)}"
        if callee and runtime != "NATIVE_GROUP_DIRECT_SERVICE":
            target_index = function_indices[callee] + 1
        identity = rows[pc][0].end_address if tail and pc in tails and not rows[pc][0].is_branch else pc
        import_cell = 0 if tail else kernel.get(pc, 0)
        table = service_rows if import_cell or runtime != "0" else call_rows
        table.append((fn, identity, f"  {{0x{fn:x}u, 0x{(callee or 0):x}u, 0x{identity:x}u, 0x{continuation:x}u, "
                                    f"{target_index}, {target_count}, {target_slot}, {argument_slot}, "
                                    f"0x{import_cell:x}u, 0{attributes}}},\n"))
    if argument_issues:
        raise ValueError("\n".join(argument_issues))
    for function, faults in sorted(divide_slots.items()):
        for pc, fields in sorted(faults.items()):
            call_rows.append((function, pc, f"  {{0x{function:x}u, 0, 0x{pc:x}u, 0, 0, 0, 0, 0, 0, "
                                            f"{slots[function][fields[0]]}}},\n"))
    for pc in sorted(computed):
        tag = f"{pc:08X}"
        exception = f"cont_tail_{tag}: ;\n    {_exception_tail_statement(tag)}"
        targets = computed_tails.get(pc, ())
        for function in shared.get(pc, (owner[pc],)):
            target_slot = slots[function][f"_cont_target_{tag}"]
            runtime = "NATIVE_GROUP_EXCEPTION_TAIL" if exception in bodies[function] else "0"
            call_rows.append((function, pc, f"  {{0x{function:x}u, 0, 0x{pc:x}u, 0x{pc | _TAIL_RETURN:x}u, "
                                             f"{domains.get(targets, 0)}, {len(targets)}, {target_slot}, 0, 0, 0, "
                                             f"{runtime}, 1}},\n"))
    # Live services with the same call PC occupy one consecutive range.
    # The archive indices continue to use the original function and PC.
    service_rows.sort(key=lambda row: (row[1], row[0]))
    service_call_indices = {}
    shared_imports = []
    for index, (_, pc, _) in enumerate(service_rows):
        first = service_call_indices.setdefault(pc, index)
        if index == first + 1 and pc in kernel_returns:
            shared_imports.append(f"(index) == {first}u")
    if kernel_returns:
        # The resident exit stores the first row for its PC. Only a second
        # owner of that PC requires synchronizing the guest's caller chain.
        predicate = " || ".join(shared_imports) or "0"
        result.append(f"#define NATIVE_GROUP_SHARED_IMPORT(index) ({predicate})\n")
    result.append(f"#define NATIVE_GROUP_SERVICE_CALL_COUNT {len(service_rows)}u\n"
                  "static const NativeGroupCall native_group_calls[] = {\n")
    result.extend(text for _, _, text in service_rows)
    result.extend(text for _, _, text in sorted(call_rows))
    result.append("  {0},\n};\n")
    if patched_calls:
        result.append("#define NATIVE_GROUP_PATCHED_CALLS 1\n"
                      "static const NativeGroupPatchedCall native_group_patched_calls[] = {\n")
        for pc, (_, archive) in sorted(patched_calls.items()):
            result.append(f"  {{0x{owner[pc]:x}u, 0x{pc:x}u, 0x{archive:x}ull}},\n")
        result.append("};\n")
    result.append("static const uint32_t native_group_call_targets[] = {\n")
    targets = tuple(target for domain in domains for target in domain)
    result.append("  " + ", ".join(f"0x{target:x}u" for target in targets or (0,)) + "\n};\n")
    result.append("static const NativeGroupPoll native_group_polls[] = {\n")
    for target, fn in sorted(poll_functions):
        result.append(f"  {{0x{target:x}u, 0x{fn:x}u}},\n")
    result.append("  {0, 0},\n};\n")
    if jump_sites:
        result.append(f"#define NATIVE_GROUP_CRT_JUMP_EXIT {_CRT_JUMP_EXIT}u\n")
        for pc, kind in sorted(crt_jumps.items()):
            if kind == 4:
                result.append(f"extern unsigned char native_setjmp_call_{pc:08X}[];\n")
        result.append("static const NativeGroupJump native_group_jumps[] = {\n")
        for function, pc, kind, fields in sorted(jump_sites):
            fields = [slots[function][field] for field in fields]
            next_pc = rows[pc][0].end_address if kind == 4 else 0
            label = f"native_setjmp_call_{pc:08X}" if kind == 4 else "NULL"
            result.append(f"  {{0x{function:x}u, 0x{pc:x}u, 0x{next_pc:x}u, "
                          f"{fields[0]}, {fields[1] if kind == 1 else 0}, {label}}},\n")
        result.append("};\n")
    if direct_services:
        result.extend(_direct_service_entries(direct_services))
    if runtime_calls:
        result.append("#define NATIVE_GROUP_RUNTIME_DISPATCH 1\n")
        result.append("static const uint32_t native_group_runtime_entries[] = {\n  ")
        result.append(", ".join(f"0x{root:x}u" for root in sorted(roots)) + "\n};\n")
    if runtime_calls & indirect.keys() or computed_tails:
        result.append("#define NATIVE_GROUP_RUNTIME_LINKS 1\n")
    if adjacent_returns:
        result.append("#define NATIVE_GROUP_ADJACENT_RETURNS 1\n")
        result.extend(f"extern unsigned char native_after_call_{pc:08X}[];\n" for pc in sorted(adjacent_returns))
        result.append("static const struct { uint32_t pc; const unsigned char *host; } native_group_adjacent_returns[] = {\n")
        result.extend(f"  {{0x{pc:x}u, native_after_call_{pc:08X}}},\n" for pc in sorted(adjacent_returns))
        result.append("};\n")
    if events:
        kinds = {"ENTER": "NATIVE_TRACE_ENTRY", "EXIT": "NATIVE_TRACE_RETURN", "ESP": "NATIVE_TRACE_STACK"}
        return_sites = set(after_trace.values())
        result += [
            "#define NATIVE_GROUP_TRACE 1\n",
            f"#define NATIVE_GROUP_TRACE_EXIT {_TRACE_EXIT}u\n",
            f"#define NATIVE_GROUP_FEATURE_TRACE {_FEATURE_TRACE}u\n",
            "static const NativeGroupTrace native_group_trace[] = {\n  {0},\n",
        ]
        result.extend(
            f'  {{0x{fn:x}u, 0x{pc:x}u, {"NATIVE_TRACE_AFTER_CALL" if site in return_sites else kinds[kind]}, "{name}", '
            + (f'"{label}"' if label is not None else "0") + "},\n"
            for site, (fn, pc, kind, name, label) in enumerate(events, 1))
        result.append("};\n")
    # Registered wrappers share the index of the descriptor emitted above.
    entry_indices = {hex(pc): function_indices[pc] for pc in sorted(roots)}
    variants = {pc: by_owner for pc, by_owner in argument_by_owner.items() if len(set(by_owner.values())) > 1}
    argument_deltas = {pc: next(iter(by_owner.values())) for pc, by_owner in argument_by_owner.items()
                       if pc not in variants}
    return ("".join(result), argument_deltas, variants, max_depth, features,
            recursive, entry_indices, service_call_indices)


def continuation_site_spelling(source):
    # The public function delegates directly to the inline implementation.
    # Use one spelling when checking the saved frame and site at each edge.
    return _INLINE_CONTINUATION_SITE.sub("recomp_cont_site", source)


def _redirect_call_sites(batch, bodies, decoded, replacements):
    if not replacements:
        return decoded
    by_site = {pc: (target, statement) for calls in replacements.values() for pc, target, statement in calls}
    disassembler = batch.translator.disasm
    decoded = decoded.copy()
    for function, code in decoded.items():
        if all(ins.address not in by_site for ins in code):
            continue
        updated = []
        for ins in code:
            if ins.address in by_site:
                target, statement = by_site[ins.address]
                tag = f"{ins.address:08X}"
                label = f"cont_call_{tag}: ;\n"
                boundary = label + statement
                if ins.bytes_hex[:2] != "e8" or ins.size != 5 or target not in bodies:
                    raise ValueError(f"Native redirected call has no local target at {ins.address:#x}")
                if bodies[function].count(boundary) != 1:
                    raise ValueError(f"Native redirected call disagrees with archived source at {ins.address:#x}")
                bodies[function] = bodies[function].replace(
                    boundary, label + f"    RECOMP_ABI_CALL(0x{target:08X}u, sub_{target:08X});"
                    f" /* call 0x{target:08X} */\n", 1)
                encoded = b"\xe8" + pack("<i", target - ins.end_address)
                raw, = disassembler._cs.disasm(encoded, ins.address)
                ins = disassembler._decode_instruction(raw)
            updated.append(ins)
        decoded[function] = updated
    return decoded


def _native_identity_range():
    layout = ROOT/"vendor/xboxrecomp/src/kernel/xbox_memory_layout.h"
    text = layout.read_text(encoding="utf-8")
    low = int(re.search(r"(?m)^#define XBOX_BASE_ADDRESS\s+(0x[0-9A-Fa-f]+)\b", text)[1], 16)
    ram_size = re.search(r"(?m)^#define XBOX_TOTAL_RAM\s+\((\d+(?:\s*\*\s*\d+)+)\)", text)[1]
    size = 1
    for factor in ram_size.split("*"):
        size *= int(factor)
    return low, size


def generate(batch, destination, roots, bodies, *, decoded=None, indirect=None, kernel_imports=None,
             indirect_cells=None, runtime_dispatch=False, runtime_entries=(), argument_hooks=(), apu_edits=None,
             entry_aliases=None, direct_services=None, source_alias=None, call_redirects=None,
             retry_exits=(), window_transition=False, archived_polls=(), identity_ram=False):
    roots = frozenset((roots,) if isinstance(roots, int) else roots)
    if not roots or not roots <= bodies.keys():
        raise ValueError("Native region needs an entry for each requested root")
    if sound_lookup.ADDRESS in bodies:
        sound_lookup.check_archive(bodies[sound_lookup.ADDRESS])
    grid_middle = street_native_c.GRID_OWNER in bodies
    if grid_middle:
        bodies = dict(bodies)
        bodies[street_native_c.GRID_OWNER] = street_native_c.project_grid_source(
            bodies[street_native_c.GRID_OWNER])
    bodies = {address: continuation_site_spelling(native_view(body, f"sub_{address:08X}"))
              for address, body in bodies.items()}
    kernel_imports = kernel_imports or {}
    terminal_cells = _terminal_import_cells(kernel_imports)
    legacy_external_resumes = set()
    legacy_archived_polls = set()
    legacy_locals = _project_legacy_aliases(
        batch, bodies, decoded, source_alias, runtime_entries,
        external_resumes=legacy_external_resumes, archived_polls=legacy_archived_polls)
    if decoded is None:
        decoded = {start: _decode_function(batch, start, terminal_cells) for start in bodies}
    decoded, archived_argument_owners = _extend_seh_resume_scopes(batch, roots, bodies, decoded, terminal_cells)
    decoded = _redirect_call_sites(batch, bodies, decoded, call_redirects)
    decoded, poll_masks = _lzs_decoded(bodies, decoded)
    rows, owner, polls, scopes, shared, computed = _decode(batch, bodies, decoded, terminal_cells)
    if grid_middle:
        middle, draw, grid = (street_native_c.GRID_MIDDLE, street_native_c.GRID_DRAW,
                              street_native_c.GRID_OWNER)
        if (not {middle, draw} <= scopes[grid] or {middle, draw} & shared.keys()
                or rows[middle][0].jump_target != draw
                or any(middle < pc < draw for pc in scopes[grid])):
            raise ValueError("Native street splice has different instruction ownership")
    disc_anchor = _verify_disc_anchor(bodies, decoded, owner, shared)
    scaled_store = _verify_scaled_store(bodies, decoded, owner, shared)
    if any(pc in shared or not rows[pc][0].is_cond_jump or
           not {rows[pc][0].jump_target, rows[pc][0].end_address} <= scopes[owner[pc]]
           for pc in retry_exits):
        raise ValueError("Native retry list exit changed control-flow ownership")
    if window_transition and (owner.get(0x10D6E9) != 0x10D6C8 or 0x10D6E9 in shared):
        raise ValueError("Native window transition changed control-flow ownership")
    post_instruction_branches = {}
    patched_calls, patched_instructions = {}, {}
    movie_owner = movie_frame.BACKGROUND_OWNER
    if movie_owner in bodies and (prepared := movie_frame.native_background(bodies[movie_owner], decoded[movie_owner])):
        body, start, code, patched_calls = prepared
        movie_site = movie_frame.BACKGROUND_SITE
        disassembler = batch.translator.disasm
        if movie_site in shared or any(start <= pc < start + len(code) for pc in rows):
            raise ValueError("Native movie background overlaps another execution path")
        original_pc = rows[movie_site][0].end_address
        for ins in disassembler._cs.disasm(code, start):
            pc = ins.address
            rows[pc] = disassembler._decode_instruction(ins), ins
            scopes[movie_owner].add(pc)
            owner[pc] = movie_owner
            patched_instructions[pc] = original_pc
        bodies[movie_owner] = body
        post_instruction_branches[movie_site] = start
    if movie_frame.native_eof_source(bodies.get(movie_frame.EOF_OWNER, "")):
        retire = movie_frame.eof_branch(decoded[movie_frame.EOF_OWNER])
        if not retire or retire.keys() & shared.keys():
            raise ValueError("Native movie retirement edge differs from the generated scene update")
        post_instruction_branches.update(retire)
    post_instruction_branches.update(_lower_matrix_reuse(batch, bodies, decoded, rows, shared))
    battle_camera = _verify_battle_camera(bodies, decoded, shared)
    movie_decode = movie_frame.DECODE_OWNER in bodies
    if movie_decode:
        body = bodies[movie_frame.DECODE_OWNER]
        if (movie_frame.DECODE_CALL in shared
                or not movie_frame.native_decode_source(body, decoded[movie_frame.DECODE_OWNER])):
            raise ValueError("Native movie decode boundary changed")
        bodies[movie_frame.DECODE_OWNER] = movie_frame.native_decode_metadata(body)
    cpu_control = _cpu_control_sites(batch.translator.lifter, bodies, rows, scopes, shared)
    omitted_repeats = set()
    for fn, body in bodies.items():
        if ZERO_MATRIX_TAIL not in body:
            continue
        scope = scopes[fn]
        # Computed branches and floating-point exception resumes can enter
        # at a label without executing the count setup first.
        if (scope.intersection(computed) or
                any(_x87_form(rows[pc][1]) or _mmx_form(rows[pc][1]) for pc in scope)):
            continue
        code = [rows[pc][0] for pc in scope]
        entries = scope.intersection(shared) | {ins.jump_target for ins in code if ins.is_branch}
        by_end = {ins.end_address: ins for ins in code}
        for ins in code:
            if ins.bytes_hex != "f3a4" or not zero_matrix_tail(ins, by_end, entries):
                continue
            nop = replace(ins, mnemonic="nop", bytes_hex="90", op_str="", operands=[], memory_refs=[],
                          regs_written=[])
            decoded_nop, = batch.translator.disasm._cs.disasm(bytes((0x90,)), ins.address)
            rows[ins.address] = nop, decoded_nop
            omitted_repeats.add(ins.address)
    record_shortcut = _record_shortcut_source(bodies.get(_RECORD_SHORTCUT_ENTRY, ""))
    if record_shortcut:
        scope = scopes[_RECORD_SHORTCUT_ENTRY]
        if scope.intersection(shared) or not _record_shortcut_instructions([rows[pc][0] for pc in sorted(scope)]):
            raise ValueError("Native record shortcut needs its original execution scope")
    windows_cache = _verify_windows_cache_flow(bodies, rows)
    frame_pacing = _verify_frame_pacing(batch, bodies, rows)
    frame_motion = _verify_frame_motion(bodies, rows)
    pose = _verify_pose_keys(bodies, decoded, shared)
    pose_fp = pose[0]
    word_reuses = _word_scan_reuses(batch, bodies, rows, scopes, shared)
    font_upload = _verify_font_upload(bodies, rows, owner, shared)
    movie_close = movie_frame.CLOSE_ENTRY in bodies
    if movie_close and (movie_frame.CLOSE_ENTRY in shared
            or rows[movie_frame.CLOSE_ENTRY][0].bytes_hex != "55"
            or not movie_frame.native_close_source(bodies[movie_frame.CLOSE_ENTRY])):
        raise ValueError("Native movie close entry or service changed")
    nv2a = _nv2a_accesses(bodies, rows, scopes)
    packet_words = _packet_word_sites(bodies, rows, scopes)
    packet_trailers = _packet_trailer_sites(bodies, rows, scopes, shared)
    point_loads = _point_matrix_loads(bodies, rows, scopes, shared)
    transpose_loads = _matrix_transpose_loads(bodies, rows, scopes, shared)
    if packet_words.keys() & nv2a:
        raise ValueError("Native packet writes must retain the original RAM access")
    apu_operations, apu_pairs, apu_volume_regions = _apu_voice_operations(bodies, rows, scopes, shared, computed, apu_edits or {})
    for pc, operation in _apu_fifo_free_reads(rows).items():
        if apu_operations.setdefault(pc, operation) != operation:
            raise ValueError(f"Conflicting native APU FIFO access at {pc:#x}")
    private_flag_windows = _voice_pack_flag_windows(bodies, rows, scopes, shared, computed)
    ports = {pc: _port_operand(row) for pc, (ins, row) in rows.items() if ins.mnemonic in ("in", "out")}
    indirect = indirect or {}
    indirect_cells = indirect_cells or {}
    indirect_sites = {pc: ins for pc, (ins, _) in rows.items() if ins.is_call and ins.call_target is None}
    if indirect.keys() - indirect_sites.keys():
        raise ValueError(f"Selected native indirect call was not decoded at {min(indirect.keys() - indirect_sites.keys()):#x}")
    cells = {pc: _absolute_call_cell(ins) for pc, ins in indirect_sites.items()}
    if unused_cells := indirect_cells.keys() - {cell for cell in cells.values() if cell}:
        raise ValueError(f"Selected native indirect cell was not decoded at {min(unused_cells):#x}")
    kernel = {pc: cell for pc, cell in cells.items() if cell and cell in kernel_imports}
    terminal_calls = {pc for pc, cell in kernel.items() if cell in terminal_cells}
    if kernel.keys() & indirect.keys() or indirect_cells.keys() & set(kernel.values()):
        raise ValueError("Native kernel imports cannot also select title targets")
    indirect = {pc: tuple(sorted(_call_targets(ins, indirect, indirect_cells)))
                for pc, ins in indirect_sites.items() if pc not in kernel}
    runtime_calls = {pc for pc, targets in indirect.items() if not targets} if runtime_dispatch else set()
    for pc in runtime_calls:
        del indirect[pc]
    direct_services = direct_services or {}
    if direct_services.keys() & bodies.keys():
        raise ValueError("An existing native title entry cannot also be emitted in the group")
    direct_calls = {pc: (ins.call_target, direct_services[ins.call_target])
                    for pc, (ins, _) in rows.items() if ins.is_call and ins.call_target in direct_services}
    crt_jumps = {pc: kind for pc, (ins, _) in rows.items()
                 if (kind := _crt_jump_kind(batch.translator.lifter, ins))}
    terminal_calls.update(pc for pc, kind in crt_jumps.items() if kind == 1)
    external_calls = kernel.keys() | runtime_calls | direct_calls.keys() | terminal_calls
    tails, adjacent_tails, tail_sources = _tail_edges(rows, owner, scopes, bodies, shared)
    branch_fallthroughs = {}
    for target, caller in adjacent_tails.items():
        source = max(scopes[caller])
        if rows[source][0].is_cond_jump:
            branch_fallthroughs[source] = target
    adjacent_returns = adjacent_tails.keys() - branch_fallthroughs.values()
    mixed_tails = {pc: shared[pc] for pc in tails if pc in shared and tail_sources[pc] != shared[pc]}
    # Return and branch fallthrough edges have a distinct journal address.
    # Select the tail using the same caller identity as a shared taken edge.
    mixed_tails.update({target: shared[source] for target, caller in adjacent_tails.items()
                        if (source := max(scopes[caller])) in shared})
    if any(rows[pc][0].end_address in adjacent_returns for pc in direct_calls):
        raise ValueError("Existing native service returns into an adjacent tail")
    if adjacent_tails.keys() & tails.keys() or any(pc & _TAIL_RETURN for pc in adjacent_tails):
        raise ValueError("An adjacent native tail needs a distinct journal site")
    trace_points = _trace_points(batch, bodies, rows, scopes, tails)
    debug_calls, debug_slides = _debug_services(batch, bodies, rows, scopes, computed)
    implicit_returns = _implicit_debug_returns(bodies, rows, scopes, shared, computed)
    overlapping_rets = {pc: functions for pc, functions in shared.items() if rows[pc][0].is_ret or pc in implicit_returns}
    trace_pcs = {pc for _, pc, _, _, _ in trace_points[3]}
    runtime_targets = ()
    indexed_call_candidates = {}
    if runtime_calls and runtime_entries:
        # Recursive paths use the same growable journal as direct recursion.
        registered = roots.intersection(runtime_entries)
        inherited = {target for target in registered if "fpo_leaf: inherit caller's frame" in bodies[target]}
        runtime_targets = tuple(sorted(registered - inherited))
        if runtime_targets:
            indirect.update(dict.fromkeys(runtime_calls, runtime_targets))
            if inherited:
                from tools.recomp import config
                starts = sorted(batch.func_db)
                for pc in sorted(runtime_calls):
                    candidates = _indexed_pointer_prefix(batch.translator, rows[pc][0], config._SECTIONS,
                                                         starts, registered)
                    if targets := tuple(sorted(inherited.intersection(candidates))):
                        indexed_call_candidates[pc] = targets
    for pc, targets in indirect.items():
        if not targets or len(set(targets)) != len(targets):
            raise ValueError(f"Invalid native indirect-call target domain at {pc:#x}")
    poll_origins = {origin for origin, _ in polls}
    if (tails.keys() - mixed_tails.keys()) & poll_origins:
        raise ValueError("Native tail transfer has its own scheduler site")
    divides = {pc for pc, (ins, _) in rows.items() if ins.mnemonic in _DIVIDE_OPS}
    repeats = {pc: _REPEAT_STRING[ins.mnemonic] for pc, (ins, _) in rows.items() if ins.mnemonic in _REPEAT_STRING}
    compare_flags = {pc for pc, (ins, _) in rows.items() if ins.mnemonic in _REPEAT_COMPARE}
    single_strings = {pc: form for pc, (_, row) in rows.items() if (form := _single_string(row)) is not None}
    divide_slots, divide_returns = _divide_recovery(bodies, owner, divides, scopes, shared)
    external_functions = legacy_external_resumes | {fn for fn, body in bodies.items() if _has_external_resume(body)}
    linked_sites = runtime_calls & indirect.keys()
    call_targets = {target for ins, _ in rows.values() if ins.is_call for target in _call_targets(ins, indirect)}
    host_entries = roots - call_targets - set(tails.values()) - adjacent_tails.keys() - set(runtime_targets)
    detached_indirect = _detached_indirect_sites(batch, roots, bodies, rows, owner, scopes, shared)
    saved_calls = _saved_call_aliases(batch, host_entries, bodies, rows, owner, scopes, shared, detached_indirect)
    (frame_bases, frame_setups, frame_calls, seh_returns, call_frame_bases, computed_tails,
     indexed_frame_targets, object_frame_targets) = _frame_sites(
        batch, rows, owner, bodies, indirect, scopes, shared, saved_calls, computed, tails, adjacent_tails, tail_sources,
        roots, runtime_entries if runtime_dispatch else (), decoded, indexed_call_candidates, linked_sites)
    indexed_call_targets = indexed_frame_targets | object_frame_targets
    domains = {}
    first = 0
    for targets in sorted(set(indirect.values()) | set(computed_tails.values()) | set(indexed_call_targets.values())):
        domains[targets] = first
        first += len(targets)
    returns, successors, exit_functions, physical_returns, shared_returns, shared_return_leaves = _closed_edges(
        rows, owner, scopes, indirect, external_calls, terminal_calls, tails, roots, linked_sites, computed,
        debug_calls | debug_slides, overlapping_rets, adjacent_tails, tail_sources, implicit_returns,
        post_instruction_branches, movie_decode, computed_tails, indexed_call_targets)
    pose_environment_pairs = _pose_environment_pairs(pose_fp, rows, owner, successors, trace_points)
    exception_entries = {pc for targets in divide_returns.values() for pc in targets}
    exception_entries.update(rows[pc][0].end_address for pc, kind in crt_jumps.items() if kind == 4)
    # A handler's external continuation can return through the original
    # caller, including when one or more frameless tail transfers intervene.
    external_return_sources = external_functions | {function for pc in computed
                                                     for function in shared.get(pc, (owner[pc],))}
    nonlocal_transfers = external_return_sources | set(adjacent_tails.values())
    nonlocal_transfers.update(fn for functions in tail_sources.values() for fn in functions)
    dormant_returns = _dormant_return_sites(rows, scopes, returns, nonlocal_transfers, implicit_returns)
    exception_entries.update(pc for fn in external_return_sources for pc in physical_returns.get(fn, ()))
    if external_return_sources & shared_return_leaves:
        exception_entries.update(shared_returns)
    frame_publication_variants = {}
    for pc, publications in frame_calls.items():
        archived = {fn for fn, sites in saved_calls.items() if pc in sites}
        origins = shared.get(pc, set()) | archived | publications.keys()
        variants = {fn: publications.get(fn) for fn in origins}
        if len(set(variants.values())) > 1:
            frame_publication_variants[pc] = variants
    standard_frames = {owner[pc] for pc in frame_setups if frame_bases[owner[pc]] == _FRAME_FROM_GPR}
    seh_helpers = {owner[pc] for pc in seh_returns}
    crt_callers = {fn for publications in frame_calls.values() for fn in publications} - standard_frames
    integer_leaves, leaf_save_af, leaf_restore_af = _frameless_integer_sites(batch.translator, rows, bodies, scopes, shared)
    rewritten_logical = set(_rewritten_logical_af_sites(rows, bodies, scopes))
    if grid_middle:
        for pc in street_native_c.GRID_AUXILIARY_FLAG_SITES:
            if (owner.get(pc) != street_native_c.GRID_OWNER or pc in shared
                    or rows[pc][1].mnemonic not in ("test", "or")):
                raise ValueError("Native street flag publication changed")
        rewritten_logical.update(street_native_c.GRID_AUXILIARY_FLAG_SITES)
    leaf_save_af.update(rewritten_logical)
    leaf_restore_af.update(rewritten_logical)
    sse_leaves = _frameless_sse_sites(batch.translator, rows, bodies, scopes, shared)
    fp_leaves = {
        fn for fn, body in bodies.items()
        if not scopes[fn].intersection(shared) and (
            "recomp_cont_" not in body or
            f"recomp_cont_enter(&_cont_frame, 0x{fn:08X}u, NULL, 0)" in body
        ) and fp_leaf_without_poll([rows[pc][0] for pc in scopes[fn]])
    }
    if entry_aliases and any(
            fn not in roots or fn not in fp_leaves or not aliases.keys() <= scopes[fn]
            or any(not any(rows[pc][0].jump_target == target for pc in scopes[fn]) for target in aliases)
            for fn, aliases in entry_aliases.items()
    ):
        raise ValueError("Native secondary entry is not a branch target in its original leaf")
    alias_inputs = {pc for records in (entry_aliases or {}).values() for pc in records}
    alias_inputs.update(target for target, _ in (*archived_polls, *legacy_archived_polls))
    for fn in fp_leaves:
        if "g_eflags & ~0x8C5u" not in bodies[fn]:
            continue
        code = {rows[pc][0].end_address: rows[pc][0] for pc in scopes[fn]}
        for pc in scopes[fn]:
            if not rows[pc][0].is_ret:
                continue
            prior = code.get(pc)
            while prior and prior.mnemonic == "mov":
                prior = code.get(prior.address)
            if prior and prior.mnemonic == "test" and all(arg.type != "mem" for arg in prior.operands):
                leaf_save_af.add(prior.address)
                leaf_restore_af.add(prior.address)
    kernel_returns = _resident_import_calls(kernel, kernel_imports, terminal_calls)
    (resume_table, argument_deltas, argument_delta_variants, max_depth,
     features, recursive, entry_indices, service_call_indices) = _resume_table(
        roots, bodies, rows, owner, scopes, shared, saved_calls, polls, indirect, domains, kernel, kernel_returns, runtime_calls, terminal_calls,
        tails, divide_slots, divide_returns, external_functions, frame_bases, trace_points, computed, call_frame_bases,
        integer_leaves | sse_leaves, font_upload, fp_leaves, adjacent_tails, adjacent_returns,
        direct_calls, legacy_locals,
        tail_sources, crt_jumps, detached_indirect, patched_calls, archived_argument_owners, computed_tails,
        indexed_call_targets, archived_polls, legacy_archived_polls, grid_middle=grid_middle)
    origins = _direct_service_origins(
        rows, owner, direct_calls, successors,
        shared.keys() | implicit_returns | tails.keys() | adjacent_tails.keys() | computed.keys()
        | branch_fallthroughs.keys() | terminal_calls)
    if origins:
        resume_table += ("#define NATIVE_GROUP_SERVICE_ORIGINS 1\n"
                         "static const uint32_t native_group_service_origins[NATIVE_GROUP_SERVICE_CALL_COUNT] = {\n")
        for pc, origin in sorted(origins.items()):
            resume_table += f"  [{service_call_indices[pc]}] = 0x{origin:x}u,\n"
        resume_table += "};\n"
    if frame_publication_variants or mixed_tails or argument_delta_variants:
        logical_root_at = _fp_resume_offset(max_depth, trace_points[3], recursive) + 8
        resume_table += f"#define NATIVE_GROUP_LOGICAL_ROOT_AT {logical_root_at}u\n"
    if any(ins.mnemonic in _STACK_FLAGS for ins, _ in rows.values()):
        resume_table += "#define NATIVE_GROUP_FLAGS_STACK 1\n"
    if any(ins.mnemonic == "cpuid" for ins, _ in rows.values()):
        resume_table += "#define NATIVE_GROUP_CPUID 1\n"
    growth_sites = (tails.keys() | computed_tails.keys() | branch_fallthroughs.keys() |
                    {pc for pc, (ins, _) in rows.items() if ins.is_call
                     and (pc not in external_calls or pc in linked_sites)}) if recursive else set()
    if font_upload and recursive:
        growth_sites.add(_FONT_UPLOAD_CAPTURE)
    argument_targets = set(argument_hooks) & (
        {ins.call_target for ins, _ in rows.values() if ins.is_call}
        | {target for targets in indirect.values() for target in targets}
    )
    if argument_targets:
        resume_table += "#define NATIVE_GROUP_ARGUMENT_HOOKS 1\n"
    wait_entries = {_FRAME_WAIT_PC} if frame_pacing else set()
    if frame_pacing:
        resume_table += (f"#define NATIVE_GROUP_FRAME_WAIT_PC 0x{_FRAME_WAIT_PC:x}u\n"
                         f"#define NATIVE_GROUP_FRAME_WAIT_EXIT {_FRAME_WAIT_EXIT}u\n")
    if grid_middle:
        resume_table += (f"#define NATIVE_GROUP_GRID_MIDDLE_EXIT {_GRID_MIDDLE_EXIT}u\n"
                         f"#define NATIVE_GROUP_GRID_OWNER 0x{street_native_c.GRID_OWNER:x}u\n"
                         f"#define NATIVE_GROUP_GRID_MIDDLE 0x{street_native_c.GRID_MIDDLE:x}u\n"
                         f"#define NATIVE_GROUP_GRID_DRAW 0x{street_native_c.GRID_DRAW:x}u\n")

    increment_reuses = _frame_increment_reuses(
        bodies, rows, scopes, shared, standard_frames,
        (set(shared) | set(roots) | call_targets | set(tails.values()) | set(adjacent_tails)
         | exception_entries | alias_inputs | {target for _, target in polls} | poll_origins
         | set(trace_points[0]) | set(trace_points[1]) | set(trace_points[2]) | trace_pcs | growth_sites
         | cpu_control[1] | {pc for sites in private_flag_windows.values() for pc in sites}))
    increment_writes = set(increment_reuses.values())
    fp_sites, fp_memory, accesses, fp_deliveries = {}, set(), {}, {}
    if record_shortcut:
        accesses.update({f"native_record_shortcut_{name}": _RECORD_SHORTCUT_SCAN for name in _RECORD_SHORTCUT_ACCESSES})
    if movie_close:
        accesses["native_movie_close_read"] = movie_frame.CLOSE_ENTRY
    if disc_anchor:
        accesses.update(dict.fromkeys(_DISC_ANCHOR_ACCESSES, _DISC_ANCHOR_CALL))
    mmx_instructions, legacy_fp, operand_issues = {}, {}, []
    fp_resets = set()
    if font_upload:
        accesses.update(native_font_upload_read=_FONT_UPLOAD_CAPTURE, native_font_upload_pitch=_FONT_UPLOAD_PUSH,
                        native_font_upload_data=_FONT_UPLOAD_PUSH)
    for pc, (instruction, row) in sorted(rows.items()):
        if kind := crt_jumps.get(pc):
            accesses[f"native_jump_buffer_{pc:08X}"] = pc
            if kind == 1:
                accesses[f"native_jump_value_{pc:08X}"] = pc
                continue
        if instruction.mnemonic in _PREFETCH_HINTS or pc in word_reuses or pc in increment_reuses:
            continue
        if instruction.mnemonic in _STACK_BANK_OPS:
            accesses.update((label, pc) for label, _, _ in _stack_bank_accesses(pc, instruction.mnemonic == "pushal"))
            continue
        if poll_masks:
            if pc in _LZS_CONTROL_TESTS:
                continue
            if pc == _LZS_CONTROL_SHIFT:
                accesses[f"native_lzs_control_write_{pc:08X}"] = pc
        if pc in increment_writes:
            accesses[f"native_frame_increment_write_{pc:08X}"] = pc
        if pc in apu_operations and apu_operations[pc][0] != "load":
            continue
        if pc in single_strings:
            accesses[f"native_access_{pc:08X}"] = pc
            if single_strings[pc][1]:
                accesses[f"native_string_store_{pc:08X}"] = pc
            continue
        if instruction.mnemonic in _REPEAT_COMPARE:
            accesses[f"native_access_{pc:08X}"] = pc
            if _REPEAT_COMPARE[instruction.mnemonic][2]:
                accesses[f"native_compare_right_{pc:08X}"] = pc
            continue
        if pc in repeats:
            accesses[f"native_access_{pc:08X}"] = pc
            if repeats[pc][1]:
                accesses[f"native_repeat_read_{pc:08X}"] = pc
            accesses[f"native_repeat_store_{pc:08X}"] = pc
            continue
        scratch = "r10b" if _high_byte_memory_operand(row) else None
        if instruction.mnemonic == "xlatb":
            memory = True
        else:
            try:
                _, _, memory = (_lower_operands(row, high_byte_scratch=scratch)
                                if not instruction.is_branch or pc in computed else (None, None, False))
            except ValueError as error:
                operand_issues.append(f"{error}: {row.mnemonic} {row.op_str}")
                continue
        name = f"native_access_{pc:08X}"
        if pc in computed:
            arg, = row.operands
            if arg.size != 4 or arg.type not in (X86_OP_MEM, X86_OP_REG) or (
                    arg.type == X86_OP_REG and row.reg_name(arg.reg) not in _NATIVE_REGISTERS):
                raise ValueError(f"Unsupported native computed target at {pc:#x}")
        if instruction.is_call and instruction.call_target is None:
            arg, = row.operands
            if arg.size != 4 or arg.type not in (X86_OP_MEM, X86_OP_REG) or (
                    arg.type == X86_OP_REG and row.reg_name(arg.reg) not in _NATIVE_REGISTERS):
                raise ValueError(f"Unsupported native indirect operand at {pc:#x}")
            if memory:
                accesses[f"native_call_target_{pc:08X}"] = pc
        form = _x87_form(row)
        if form:
            fp_origins = shared.get(pc, (owner[pc],))
        if form == "reset":
            fp_resets.add(pc)
        if form in ("legacy_save", "legacy_restore"):
            restoring, narrow = form == "legacy_restore", bool(row.prefix[2])
            legacy_fp[pc] = restoring, narrow
            for offset, _, _ in _legacy_fp_chunks(narrow):
                accesses[_legacy_fp_access(pc, offset)] = pc
            if restoring:
                fp_deliveries[_fp_wait_label(pc)] = fp_origins
                accesses[_fp_wait_label(pc)] = pc
        if pc in pose_fp:
            extra = _fp_wait_label(pc)
            fp_deliveries[extra] = fp_origins
            accesses[extra] = pc
        if pc in frame_motion:
            for extra in (_fp_wait_label(pc), _frame_motion_fp_label(pc)):
                fp_deliveries[extra] = fp_origins
                accesses[extra] = pc
            accesses[_frame_motion_interval_label(pc)] = pc
        if pc in battle_camera:
            for extra in (_fp_wait_label(pc), _battle_camera_fp_label(pc)):
                fp_deliveries[extra] = fp_origins
                accesses[extra] = pc
        if scaled_store and pc == _SCALED_STORE_PC:
            wait = _fp_wait_label(pc)
            fp_deliveries[wait] = fp_origins
            accesses[wait] = pc
        if (mmx := _mmx_form(row)) is not None:
            mmx_instructions[pc] = mmx
            fp_deliveries[name] = shared.get(pc, (owner[pc],))
            accesses[name] = pc
        if form in ("memory", "register"):
            if memory != (form == "memory"):
                raise ValueError(f"Unsupported x87 operand at {pc:#x}")
            if memory:
                fp_memory.add(pc)
            else:
                name = _fp_wait_label(pc)
            modrm = row.bytes[1] if form == "register" else row.modrm
            identity = _pose_fp_anchor(pc) if pc in pose_fp else (
                _frame_motion_fp_label(pc) if pc in frame_motion else (
                    _battle_camera_fp_label(pc) if pc in battle_camera else name))
            if scaled_store and pc == _SCALED_STORE_PC:
                identity = "native_scaled_store_fp"
            fp_sites[pc] = (identity, ((row.opcode[0] & 7) << 8) | modrm)
        if form in ("memory", "register", "wait", "load_control") and pc not in battle_camera:
            label = name if form == "memory" else _fp_wait_label(pc)
            fp_deliveries[label] = fp_origins
            accesses[label] = pc
        if memory and row.mnemonic == "push":
            accesses[f"native_stack_input_{pc:08X}"] = pc
        if memory and row.mnemonic == "pop":
            accesses[f"native_pop_store_{pc:08X}"] = pc
        if pc in packet_trailers:
            for slot in range(len(_SINGLE_CONSTANT_PACKET_WORDS)):
                accesses[_packet_trailer_label(pc, slot)] = pc
        if (memory or pc in divides or instruction.is_call or instruction.is_ret or instruction.is_stack_jump
                or row.mnemonic in ("push", "pop", "leave") or row.mnemonic in _STACK_FLAGS):
            accesses[name] = pc

    host_sse = {}
    for pc in pose_environment_pairs:
        if pose_fp[pc] == 1:
            convert, compare, restore = _pose_sse_sites(pc)
            accesses.update({convert: pc, compare: pc})
            host_sse.update({convert: restore, compare: restore})

    if operand_issues:
        raise ValueError("\n".join(operand_issues))
    for (origin, _), label in polls.items():
        accesses[f"native_sched_thread_{label}"] = origin
        accesses[f"native_sched_pending_{label}"] = origin
        accesses[f"native_sched_apc_enable_{label}"] = origin

    post_service = {rows[pc][0].end_address for pc in external_calls - terminal_calls}
    fault_owners = set().union(*fp_deliveries.values())
    fp_resumes = [(fn, pc) for fn in sorted(fault_owners) for pc in sorted(scopes[fn])]
    for pc in sorted({pc for _, pc in fp_resumes} & increment_reuses.keys()):
        accesses[f"native_access_{pc:08X}"] = pc
    entries = {*roots, *alias_inputs, *(target for _, target in polls), *post_service, *trace_pcs,
               *wait_entries, *growth_sites}
    if grid_middle:
        entries.add(street_native_c.GRID_DRAW)
    fp_resume_entries = {pc for _, pc in fp_resumes}
    word_resume = _WORD_TEST_EDGE[0] in fp_resume_entries and _WORD_TEST_EDGE[0] not in entries
    cold_only = exception_entries - (entries | fp_resume_entries)
    entries.update(exception_entries)
    pose_status_reads = set()
    pose_status_tests = set()
    if pose_environment_pairs:
        # The load checks pending x87 exceptions before staging the environment.
        # The compare that reuses the last result changes TOP, the tag and C1
        # while preserving the exception summary. The committed status stays in R13.
        trace_or_transfer = (set(trace_points[1]) | set(trace_points[2]) | post_instruction_branches.keys()
                             | tails.keys() | adjacent_tails.keys() | set(frame_setups) | cpu_control[1]
                             | leaf_save_af | leaf_restore_af | growth_sites
                             | {pc for sites in private_flag_windows.values() for pc in sites})
        status_producers = {
            target: compare for compare in pose_environment_pairs
            if (target := rows[compare][0].end_address) in fp_resume_entries
            and rows[target][0].bytes_hex == "dfe0"
            and owner[compare] == owner[target]
            and not {compare, target} & (trace_or_transfer | shared.keys())
            and target not in entries
        }
        if status_producers:
            adjacent = status_producers.keys() - {
                target for source, targets in successors.items() for target in targets
                if target in status_producers and source != status_producers[target]
            }
            pose_status_reads = {pc for pc in adjacent if pose_fp[status_producers[pc]] == 2}
            # FNSTSW replaces AX, then TEST AH,imm8 clears OF. TEST leaves
            # AF undefined, so the low flags still need the original SAHF.
            for pc in adjacent:
                test = rows[pc][0].end_address
                if (test in rows and rows[test][0].bytes_hex.startswith("f6c4")
                        and owner[test] == owner[pc] and test not in trace_or_transfer
                        and test not in shared):
                    pose_status_tests.add(status_producers[pc])
    matrix_body = (_rotation_matrix_body(decoded, entries, shared, successors) if identity_ram else set())
    # The two animation scans compare the live cursor and count. Only
    # separate x87 entries may bypass that comparison at the branch.
    poll_resumes = {
        branch for branch, target in _POSE_POLL_EDGES.intersection(polls)
        if branch in fp_resume_entries and branch not in entries and branch not in shared
        and branch not in poll_masks and rows[branch][1].mnemonic == "jb"
        and rows[branch][0].end_address in rows
    }
    # Only split the x87 entry at JNE when the adjacent DEC can supply
    # the ordinary edge. The predecessor check below still applies.
    for (branch, target), reg in _FP_POLL_DECREMENTS.items():
        if ((branch, target) in polls and branch in fp_resume_entries
                and branch not in entries and branch not in shared and branch not in poll_masks
                and rows[branch][1].mnemonic == "jne" and rows[branch][0].end_address in rows
                and branch - 1 in rows and rows[branch - 1][1].mnemonic == "dec"
                and rows[branch - 1][1].op_str == reg):
            poll_resumes.add(branch)
    # The two IDIV instructions make a direct recovery at JG possible.
    # Give only that recovery its own entry. Ordinary control flow must
    # still have a single adjacent producer for the flags.
    branch, _ = _DIVIDE_POLL_EDGE
    if (_DIVIDE_POLL_EDGE in polls and branch in cold_only and branch not in shared
            and branch not in poll_masks and rows[branch][0].bytes_hex == "7fb7"
            and rows[branch][0].end_address in rows and branch - 2 in rows
            and rows[branch - 2][0].bytes_hex == "3be9"):
        poll_resumes.add(branch)
    # The word search permits both integer and x87 exception resumes at
    # JGE. Both enter the same check of the supplied flags, never TEST AX.
    branch, _ = _WORD_TEST_EDGE
    if (_WORD_TEST_EDGE in polls and word_resume
            and branch not in shared and branch not in poll_masks
            and rows[branch][0].bytes_hex == "7dd1" and rows[branch][0].end_address in rows):
        poll_resumes.add(branch)
    entries.update(fp_resume_entries)
    poll_flag_sources = _poll_flag_sources(
        rows, polls, entries - poll_resumes, successors, cold_entries=cold_only)
    poll_resumes.intersection_update(poll_flag_sources.values())
    scans = _resource_scan_reads(rows, polls, entries, successors,
                                 cold_entries=cold_only.difference(shared))
    if sound_lookup.ADDRESS in bodies:
        code = "".join(i.bytes_hex for i in decoded[sound_lookup.ADDRESS])
        if (code != sound_lookup.INSTRUCTIONS or _SOUND_SCAN_EDGE not in scans
                or set(decoded_pc for decoded_pc in shared if 0x1BE1FC <= decoded_pc <= 0x1BE218)):
            raise ValueError("Native sound scan body or entry points changed")
        accesses["native_sound_initial_argument"] = 0x1BE212
    fp_boundaries = fp_resets | ({street_native_c.GRID_MIDDLE} if grid_middle else set())
    past = _reaching_fp_state(entries, successors,
                              {pc: pc for pc in fp_sites} | dict.fromkeys(legacy_fp.keys() | fp_boundaries, 0),
                              0, dormant_returns)
    mmx_tags, may_have_changed_mmx = {}, set()
    if mmx_instructions or legacy_fp or fp_resets:
        resume_table += "#define NATIVE_GROUP_MMX 1\n"
        writes = dict.fromkeys(fp_sites.keys() | fp_boundaries, 0) | mmx_instructions | dict.fromkeys(legacy_fp, 2)
        before = _reaching_fp_state(entries, successors, writes, None, dormant_returns)
        mmx_tags = {pc: tag for pc, tag in writes.items() if pc not in legacy_fp and pc not in fp_boundaries
                    and before[pc] != {tag}}
        may_have_changed_mmx = {pc for pc, tags in before.items() if tags != {None}}
    if legacy_fp:
        resume_table += (f"#define NATIVE_GROUP_LEGACY_X87_IMAGE_AT {_FP_LEGACY_IMAGE_AT}\n"
                         f"#define NATIVE_GROUP_ENTRY_FP_AT {_FP_ENTRY_META_AT}\n")
    # Reloading the entry environment is valid only before native code
    # changes the x87 tags or TOP, including when it does so through MMX.
    retry = {pc: f"native_retry_{pc:08X}" for label, pc in accesses.items()
             if label.startswith("native_access_") and past[pc] == {0} and pc not in may_have_changed_mmx}
    exits = {*external_calls, *crt_jumps, *poll_origins, *divides, *trace_pcs, *computed, *wait_entries, *growth_sites,
             *(pc for pc, (ins, _) in rows.items()
               if (ins.is_ret or pc in implicit_returns)
               and overlapping_rets.get(pc, {owner[pc]}) & exit_functions)}
    if grid_middle:
        exits.add(street_native_c.GRID_MIDDLE)
    if scaled_store:
        exits.add(_SCALED_STORE_PC)
    histories = {past[pc] for pc in exits | set(accesses.values())}
    # Windows can clear the physical x87 pointers across both exceptions and
    # long uninterrupted execution. Derive the same identity at either exit.
    fp_identity = {previous for history in histories if len(history) > 1 for previous in history} - {0}
    from_native = {previous for history in histories for previous in history} - {0}
    # Register-only x87 instructions replace FIP/FOP while retaining the last
    # architectural FDP. R9 holds that independent address through such an op.
    fp_addresses = fp_memory
    producers = {pc: index for index, pc in enumerate((0, *sorted(from_native | pose_fp.keys())))}
    pose_slot_sources = {}
    for _, _, _, (_, first_compare, load, compare, last_load, last_compare) in _POSE_KEYS.values():
        if last_compare not in pose_environment_pairs:
            continue
        # These digest-checked loops read the same binary32 stack operand
        # three times. Check the surviving native predecessors before
        # allowing a repeat to use the slot left empty by an exact compare.
        for read, expected in ((load, {first_compare}), (last_load, {first_compare, compare})):
            if past[read] - {0} != expected or not expected <= fp_identity:
                raise ValueError(f"Native pose slot predecessors changed at {read:#x}")
            pose_slot_sources[read] = tuple(sorted(expected))
    if pose_fp:
        resume_table += "#define NATIVE_GROUP_POSE_FP 1\n"
    exit_history = {pc: past[pc] for pc in exits | legacy_fp.keys()}
    # A successful x87 operation clears the legacy MMX tag override. If its
    # producer can only be observed on a fault before the next tag write,
    # the existing producer lookup can apply that clear on the fault path.
    # Keep the store when another instruction could replace just the
    # producer, or MMX could change the tags while retaining the producer.
    deferred_mmx = fp_identity & mmx_tags.keys() & fp_sites.keys()
    if deferred_mmx:
        for history in exit_history.values():
            deferred_mmx.difference_update(history)
        # Pose helpers can publish an exception directly from assembly.
        barriers = mmx_instructions.keys() | (fp_sites.keys() - mmx_tags.keys()) | pose_fp.keys()
        for pc in barriers:
            deferred_mmx.difference_update(past[pc])
        for pc in deferred_mmx:
            del mmx_tags[pc]
    # A memory x87 instruction commits its address in R9D. At a fault
    # with exactly that producer and the entry image as alternatives, the
    # existing entry marker in R9 already tells us which one completed.
    # Keep R8D if any other decision needs the explicit identity.
    address_identities = (fp_identity & fp_memory) - pose_fp.keys()
    for history in histories:
        if len(history) > 1 and (len(history) != 2 or 0 not in history):
            address_identities.difference_update(history)
    for history in exit_history.values():
        address_identities.difference_update(history)
    for pc in pose_fp:
        address_identities.difference_update(past[pc])
    fp_identity.difference_update(address_identities)
    # A direct continuation can skip the immediately preceding producer.
    # For every other entry the verified matrix executes in order.
    matrix_observers, matrix_operands = set(), {}
    if matrix_body:
        registers = (matrix_body & fp_sites.keys()) - fp_memory
        deferred, matrix_operands = _matrix_operand_history(matrix_body, rows, fp_memory)
        skipped = registers | deferred
        matrix_observers = {rows[pc][0].end_address for pc in skipped}
        if (not registers <= fp_identity or not deferred <= address_identities or
                not matrix_operands.keys() <= matrix_observers or
                not matrix_observers.isdisjoint(patched_instructions) or
                not matrix_observers <= (matrix_body & fp_resume_entries) or
                any(past[rows[pc][0].end_address] != {0, pc} for pc in skipped) or
                any(not skipped.isdisjoint(hist) for hist in exit_history.values()) or
                any(not skipped.isdisjoint(past[pc]) for pc in set(accesses.values()) - matrix_observers)):
            raise ValueError("Rotation matrix floating-point observers changed")
        fp_identity.difference_update(registers)
        address_identities.difference_update(deferred)
        fp_addresses = fp_memory - deferred
    assembly = destination/"group.asm"
    resident_calls = kernel_returns.union(pc for pc, (_, symbol) in direct_calls.items()
                                          if pc not in terminal_calls and _resident_direct_service(symbol))
    runtime_fp_targets = (set(runtime_targets) | {target for targets in indexed_call_targets.values() for target in targets})
    sound_returns = _sound_integer_returns(rows, origins, resident_calls, trace_points[3])
    # APU operands and FIFO polling are integer-only. Any call requiring
    # live guest state reloads it in the device thunk, including traced reads.
    import_sse_stops = _import_sse_boundaries(
        rows, successors, kernel_returns,
        (set(external_calls) - kernel_returns) | set(runtime_calls)
        | set(nv2a) | set(ports) | set(debug_calls) | set(patched_calls) | set(legacy_fp)
        | set(frame_motion) | set(battle_camera) | set(matrix_body) | set(poll_masks))
    lines, divides_with_live_context_flags, mix_poll_store, apu_tail_flags, register_compares = emit_lines(
                       roots, rows, owner, polls, returns, retry, fp_identity, fp_addresses,
                       producers, exit_history, indirect, domains, external_calls, argument_deltas, max_depth, tails,
                       divides, repeats, single_strings, post_service, exception_entries, frame_bases,
                       frame_setups, frame_calls, call_frame_bases, seh_returns, runtime_calls,
                       {target for target in runtime_fp_targets if features[target] & _FEATURE_FP}, shared_returns,
                       trace_points, fp_resumes, computed, nv2a, ports, windows_cache, debug_calls, debug_slides,
                       implicit_returns, overlapping_rets, argument_targets, frame_pacing, recursive, growth_sites, word_reuses,
                       increment_reuses, leaf_save_af, leaf_restore_af, font_upload, mmx_instructions, mmx_tags,
                       apu_operations, apu_pairs, apu_volume_regions, private_flag_windows, alias_inputs, adjacent_tails, adjacent_returns,
                       branch_fallthroughs, packet_words, packet_trailers,
                       direct_calls, point_loads | transpose_loads, movie_close, frame_motion, pose,
                       shared, tail_sources, mixed_tails,
                       frame_publication_variants, cpu_control, legacy_fp, crt_jumps, record_shortcut, poll_masks,
                       post_instruction_branches, battle_camera, patched_calls, movie_decode,
                       retry_exits, window_transition, disc_anchor, pose_environment_pairs, scaled_store, computed_tails,
                        indexed_call_targets, resident_calls=resident_calls, kernel_returns=kernel_returns,
                        pose_status_reads=pose_status_reads,
                        pose_status_tests=pose_status_tests,
                        argument_delta_variants=argument_delta_variants, grid_middle=grid_middle,
                        pose_slot_sources=pose_slot_sources,
                        argument_return_sites=argument_hooks if isinstance(argument_hooks, dict) else None,
                        poll_flag_sources=poll_flag_sources, poll_resumes=poll_resumes,
                        identity_ram=_native_identity_range() if identity_ram else None,
                        signed_divide_by_three=_signed_divide_by_three_sites(rows, owner, successors, divides),
                        service_call_indices=service_call_indices, scans=scans,
                        sound_returns=sound_returns, matrix_body=matrix_body, matrix_observers=matrix_observers,
                        import_sse_stops=import_sse_stops)
    write_if_changed(assembly, "\n".join(lines))
    resident_abi = (
        f"#define NATIVE_GROUP_FEATURE_RESIDENT_FP {_FEATURE_RESIDENT_FP}u\n"
        f"#define NATIVE_GROUP_RESIDENT_FP_AT {_fp_resume_offset(max_depth, trace_points[3], recursive) + 48}\n"
        if resident_calls else "")
    if kernel_returns:
        resident_abi += "#define NATIVE_GROUP_RESIDENT_IMPORTS 1\n"
        resident_abi += "#define NATIVE_GROUP_IMPORT_SSE_AT (NATIVE_GROUP_FP_RESUME_AT + 12)\n"
    if _SOUND_SCAN_EDGE in scans:
        if not (kernel_returns and recursive):
            raise ValueError("Native sound scans require the resident import journal")
        resident_abi += f"#define NATIVE_GROUP_SCAN_ARGUMENT_AT {_SOUND_ARGUMENT_AT}u\n"
    if sound_returns:
        # All five integer continuations call the same verified resident service.
        target, = {direct_calls[pc][0] for pc in sound_returns}
        resident_abi += f"#define NATIVE_GROUP_SOUND_TARGET 0x{target:x}u\n"
        resident_abi += f"#define NATIVE_GROUP_SOUND_SSE_IN_FRAME {_SOUND_SSE_IN_FRAME}u\n"
    write_if_changed(destination/"resume_sites.inc", resident_abi + resume_table)
    write_if_changed(destination/"fault_sites.inc",
        _fault_table(accesses, past, fp_sites, producers, max_depth, divides, repeats,
                     fp_deliveries, fp_resumes, trace_points[3], recursive,
                     {pc for sites in private_flag_windows.values() for pc in sites}, patched_instructions,
                     pose_environment_pairs, compare_flags, host_sse,
                     {pc for pc, load in pose_environment_pairs.items() if pose_fp[pc] == 1
                      or load in pose_slot_sources},
                     divides_with_live_context_flags,
                     mix_poll_store=mix_poll_store, apu_tail_flags=apu_tail_flags,
                     register_compares=register_compares,
                     resource_reads={pc for reads in scans.values() for pc in reads},
                     deferred_mmx=deferred_mmx, address_identities=address_identities,
                     matrix_body=matrix_body, matrix_observers=matrix_observers,
                     matrix_operands=matrix_operands))
    write_if_changed(destination/"fp_sites.inc",
        "".join(f"extern unsigned char {label}[];\n" for label, _ in fp_sites.values()) +
        "static const NativeFpSite observed_fp_sites[]={\n" +
        ("".join(f"  {{{label},0x{pc:x},0x{op:x}}},\n" for pc, (label, op) in fp_sites.items())
         or "  {0},\n") +
        "};\n")
    report_histories, report_history_indices = [], {}

    def report_x87_history(pc):
        history = past[pc]
        if history not in report_history_indices:
            report_history_indices[history] = len(report_histories)
            report_histories.append([hex(site) if site else "entry" for site in sorted(history)])
        return report_history_indices[history]

    def argument_boundary(pc):
        if pc in argument_delta_variants:
            return {"argument_sp_delta_by_entry": {hex(fn): delta for fn, delta in sorted(argument_delta_variants[pc].items())}}
        return {"argument_sp_delta": argument_deltas[pc]}

    receipt = {
        "entry_descriptor_indices": entry_indices,
        "asm_sha256": digest(assembly),
        "roots": [hex(root) for root in sorted(roots)],
        "functions": {hex(fn): len(scope) for fn, scope in scopes.items()},
        "nv2a_accesses": [hex(pc) for pc in sorted(nv2a)],
        "port_accesses": {hex(pc): [rows[pc][0].mnemonic, width] for pc, (width, _) in sorted(ports.items())},
        "implicit_debug_returns": [hex(pc) for pc in sorted(implicit_returns)],
        "legacy_x87_images": {hex(pc): [rows[pc][0].mnemonic, 94 if narrow else 108]
                              for pc, (_, narrow) in sorted(legacy_fp.items())},
        "cpu_control_operations": {hex(pc): op for pc, op in sorted(cpu_control[0].items())},
        "sti_shadow_releases": [hex(pc) for pc in sorted(cpu_control[1])],
        "argument_hook_targets": [hex(target) for target in sorted(argument_targets)],
        "font_upload_data": font_upload,
        "frame_pacing_sites": [hex(_FRAME_WAIT_PC), hex(_FRAME_INTERVAL_PC)] if frame_pacing else [],
        "frame_motion_sites": [hex(pc) for pc in sorted(frame_motion)],
        "pose_fp_sites": {hex(pc): operation for pc, operation in sorted(pose_fp.items())},
        "recursive_call_log": recursive,
        "string_scan_reuse": [hex(pc) for reuse, read in sorted(word_reuses.items()) for pc in (read, reuse)],
        "frame_increment_reuse": {hex(write): hex(reload) for reload, write in sorted(increment_reuses.items())},
        "shared_instructions": {hex(pc): [hex(fn) for fn in sorted(entries)] for pc, entries in sorted(shared.items())},
        "logical_tails": {hex(pc): ([hex(adjacent_tails[pc])] if pc in adjacent_tails
                                    else [hex(fn) for fn in sorted(tail_sources[pc])])
                          for pc in sorted(mixed_tails)},
        "shared_call_frame_publications": {
            hex(pc): {hex(fn): variants[fn] for fn in sorted(variants)}
            for pc, variants in sorted(frame_publication_variants.items())
        },
        "crt_nonlocal_jumps": {hex(pc): "setjmp" if kind == 4 else "longjmp"
                              for pc, kind in sorted(crt_jumps.items())},
        "saved_call_aliases": {hex(fn): [hex(pc) for pc in sorted(sites)] for fn, sites in sorted(saved_calls.items())},
        "trace_sites": [{"function": hex(fn), "pc": hex(pc), "kind": kind, "tag": label}
                        for fn, pc, kind, _, label in trace_points[3]],
        "root_state": {hex(root): {"floating_point": bool(features[root] & _FEATURE_FP),
                                   "polls": bool(features[root] & _FEATURE_POLL)} for root in sorted(roots)},
        "guest_fs_roots": [hex(root) for root in sorted(roots) if features[root] & _FEATURE_FS],
        "guest_fs_sites": [hex(pc) for pc, (_, row) in sorted(rows.items()) if _uses_fs(row)],
        "repeat_string_sites": {hex(pc): rows[pc][0].mnemonic for pc in sorted(repeats)},
        "repeat_compare_sites": {hex(pc): ins.mnemonic for pc, (ins, _) in sorted(rows.items())
                                 if ins.mnemonic in _REPEAT_COMPARE},
        "point_matrix_loads": [hex(pc) for pc in sorted(point_loads)],
        "matrix_transpose_loads": [hex(pc) for pc in sorted(transpose_loads)],
        "zero_count_repeat_sites": [hex(pc) for pc in sorted(omitted_repeats)],
        "inherited_frame_roots": [hex(root) for root in sorted(roots) if features[root] & _FEATURE_INHERITED_BP
                                  or frame_bases.get(root) == _FRAME_FROM_SEH],
        "seh_frame_return_roots": [hex(root) for root in sorted(roots)
                                   if features[root] & _FEATURE_SEH_RETURN_BP or root in seh_helpers],
        "standard_frames": [hex(fn) for fn in sorted(standard_frames)],
        "standard_frame_publications": [hex(pc) for pc in sorted(frame_setups | frame_calls.keys())
                                        if owner[pc] in standard_frames],
        "inherited_frame_calls": [hex(pc) for pc, base in sorted(call_frame_bases.items()) if base & _FRAME_FROM_SEH],
        "published_frame_calls": [hex(pc) for pc, base in sorted(call_frame_bases.items()) if base & _FRAME_FROM_GPR],
        "live_imported_frame_calls": [hex(pc) for pc, base in sorted(call_frame_bases.items())
                                      if base == _FRAME_PUBLISH_LIVE_SEH],
        "preserved_frame_calls": [hex(pc) for pc, base in sorted(call_frame_bases.items()) if not base],
        "frameless_integer_functions": [hex(fn) for fn in sorted(integer_leaves)],
        "frameless_sse_functions": [hex(fn) for fn in sorted(sse_leaves)],
        "crt_frame_callers": [hex(fn) for fn in sorted(crt_callers)],
        "tracked_inherited_frames": [hex(fn) for fn in sorted(frame_bases.keys() - seh_helpers - crt_callers)
                                     if frame_bases[fn] == _FRAME_FROM_SEH],
        "crt_frame_helpers": [hex(fn) for fn in sorted(seh_helpers)],
        "crt_frame_publications": [hex(pc) for pc in sorted(frame_setups | frame_calls.keys() | seh_returns)
                                   if owner[pc] not in standard_frames],
        "indirect_calls": {hex(pc): {"targets": [hex(target) for target in targets], **argument_boundary(pc)}
                           for pc, targets in sorted(indirect.items()) if pc not in linked_sites},
        "indirect_domains": {hex(first): [hex(t) for t in targets] for targets, first in domains.items()},
        "indirect_cells": {hex(pc): hex(cell) for pc, cell in cells.items() if cell in indirect_cells},
        "kernel_calls": {hex(pc): {"import_cell": hex(cell), **argument_boundary(pc)}
                         for pc, cell in sorted(kernel.items())},
        "terminal_kernel_calls": {hex(pc): {"name": kernel_imports[kernel[pc]],
                                            "guest_return_word": hex(rows[pc][0].end_address)}
                                  for pc in sorted(terminal_calls & kernel.keys())},
        "existing_native_calls": {hex(pc): {"target": hex(target), "entry": symbol}
                                  for pc, (target, symbol) in sorted(direct_calls.items())},
        "runtime_calls": {hex(pc): {"return_pc": hex(rows[pc][0].end_address), **argument_boundary(pc)}
                          for pc in sorted(runtime_calls)},
        "runtime_native_targets": [hex(target) for target in runtime_targets],
        "runtime_indexed_frame_targets": {hex(pc): list(map(hex, targets)) for pc, targets in indexed_frame_targets.items()},
        "runtime_object_frame_targets": {hex(pc): list(map(hex, targets)) for pc, targets in object_frame_targets.items()},
        "internal_returns": {hex(fn): [hex(pc) for pc in sorted(sites)] for fn, sites in sorted(returns.items())},
        "runtime_shared_returns": [hex(pc) for pc in sorted(shared_returns)],
        "tail_transfers": {hex(pc): hex(target) for pc, target in sorted(tails.items())},
        "computed_tail_links": {hex(pc): [hex(target) for target in targets] for pc, targets in computed_tails.items()},
        "integer_divides": {hex(pc): {"function": hex(owner[pc]),
                                     "resume": [hex(target) for target in divide_returns[owner[pc]]]}
                            for pc in sorted(divides)},
        "polls": {hex(source): hex(target) for source, target in sorted(polls) if source not in computed},
        "x87_producers": len(fp_sites),
        "x87_histories": report_histories,
        "x87_normal_exit_histories": {hex(pc): report_x87_history(pc) for pc in sorted(exits)},
        "x87_identity_writes": len(fp_identity),
        "x87_operand_address_writes": len(fp_addresses),
        "fault_sites": {label: {"pc": hex(pc),
                               "prior_x87_history": report_x87_history(pc),
                               "retry": retry.get(pc) if label.startswith("native_access_") else None}
                        for label, pc in accesses.items()},
    }
    if computed:
        receipt["computed_jumps"] = {hex(pc): [hex(target) for target in arms]
                                     for pc, arms in sorted(computed.items())}
        receipt["computed_polls"] = [[hex(source), hex(target)] for source, target in sorted(polls)
                                      if source in computed]
    if fp_deliveries:
        receipt["x87_exception_delivery_sites"] = {
            hex(accesses[label]): [hex(fn) for fn in sorted(origins)] for label, origins in fp_deliveries.items()
        }
    if single_strings:
        receipt["single_string_sites"] = {hex(pc): rows[pc][0].mnemonic for pc in sorted(single_strings)}
    if apu_operations:
        receipt["apu_operations"] = {hex(pc): kind for pc, (kind, _) in sorted(apu_operations.items())}
    if detached_indirect:
        receipt["detached_indirect_archive_sites"] = {
            hex(fn): {hex(pc): sorted(map(hex, handlers)) for pc, handlers in sites.items()}
            for fn, sites in sorted(detached_indirect.items())
        }
    if legacy_locals:
        receipt["legacy_alias_frames"] = {hex(fn): names for fn, names in sorted(legacy_locals.items())}
    if movie_close:
        receipt["movie_close"] = hex(movie_frame.CLOSE_ENTRY)
    if post_instruction_branches:
        receipt["post_instruction_branches"] = {hex(pc): hex(target) for pc, target in post_instruction_branches.items()}
    if battle_camera:
        receipt["battle_camera_loads"] = {hex(pc): {"operand": hex(address), "role": role}
                                          for pc, (address, role) in battle_camera.items()}
    if patched_calls:
        receipt["patched_calls"] = {hex(pc): {"stack_return": hex(stack), "archive_site": hex(archive)}
                                    for pc, (stack, archive) in patched_calls.items()}
    if movie_decode:
        receipt["movie_decode_call"] = hex(movie_frame.DECODE_CALL)
    if dormant_returns:
        receipt["dormant_returns"] = [hex(pc) for pc in sorted(dormant_returns)]
    if record_shortcut:
        receipt["record_shortcut"] = hex(_RECORD_SHORTCUT_ENTRY)
    if private_flag_windows:
        receipt["private_flag_windows"] = {hex(pc): list(map(hex, sites))
                                           for pc, sites in private_flag_windows.items()}
    if entry_aliases:
        receipt["entry_aliases"] = {hex(fn): {hex(pc): name for pc, name in aliases.items()}
                                    for fn, aliases in entry_aliases.items()}
    if adjacent_returns:
        receipt["adjacent_returns"] = {hex(pc): hex(adjacent_tails[pc]) for pc in sorted(adjacent_returns)}
    if branch_fallthroughs:
        receipt["conditional_fallthroughs"] = {hex(pc): hex(target) for pc, target in sorted(branch_fallthroughs.items())}
    write_if_changed(destination/"scope.json", json.dumps(receipt, separators=(",", ":"))+"\n")
    return receipt
