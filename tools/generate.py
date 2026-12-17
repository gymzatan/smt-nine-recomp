"""Use the pinned lifter and explicit project edits to reproduce accepted code."""
from contextlib import contextmanager
from difflib import SequenceMatcher
from hashlib import sha256
from pathlib import Path
import argparse
import collections
import json
import re
import shutil
import sys
import tempfile
from common import ROOT, digest, write_if_changed
import model_continuation
from matrix_inverse import REGISTER_ARITHMETIC, forward_register_results
from movie_mmx import lower as lower_movie_mmx
from street_grid import lower as lower_street_grid
import sound_lookup
import movie_frame
import street_native_c
import street_native_asm
import native_x64_group
from street_grid import CONSTANT_STACK_PAIR, CONSTANT_STACK_PAIR_INPUTS

sys.path.insert(0, str(ROOT/'vendor/xboxrecomp'))
from tools.recomp import config
from tools.recomp.lifter import Lifter, _fmt_operand_read
from tools.recomp.translator import BatchTranslator
from tools.xbe_parser.xbe_parser import XBEParser


# Keep historical spellings through project edit validation, then emit the
# runtime API and the TOP update on EMMS.
_FP_TAG_SPELLINGS = tuple(
    (f"g_fp_tag_word = 0xffffu; /* {tag} */",
     f"recomp_fp_tags_set_word(0xffffu); /* {tag} */\n    g_fp_top = 0;")
    for tag in ("emms", "femms", "MMX empty")
) + (
    ("g_fp_tag_word = 0xffffu;", "recomp_fp_tags_set_word(0xffffu);"),
    ("(((g_fp_tag_word >> (2*g_fp_top)) & 3u) == 3)",
     "recomp_fp_tag_is_empty((unsigned)g_fp_top)"),
)


def normalize_fp_tag_recipe_spelling(body):
    for original, runtime in _FP_TAG_SPELLINGS:
        body = body.replace(runtime, original)
    return body


def lower_fp_tag_access(body):
    for original, runtime in _FP_TAG_SPELLINGS:
        body = body.replace(original, runtime)
    if re.search(r"\bg_fp_tag_word\b", body):
        raise ValueError("Unconnected generated FP tag access")
    return body


def normalize(body):
    body = normalize_fp_tag_recipe_spelling(body)
    if '    #define fp_stack_top g_fp_top\n' in body:
        body = body.replace('    #define fp_stack_top g_fp_top\n', '')
        body = body.replace('    #undef fp_stack_top\n', '')
        body = body.replace('fp_stack_top', 'g_fp_top')
    return body


def apply_project_edits(body, row):
    previous_end=0
    for offset,removed,inserted,before,after in row['edits']:
        end=offset+len(removed)
        if offset<previous_end or end>len(body) or body[max(0,offset-len(before)):end+len(after)]!=before+removed+after:
            raise ValueError('Project codegen edit context differs at '+row['name'])
        previous_end=end
    for offset,removed,inserted,before,after in reversed(row['edits']):
        body=body[:offset]+inserted+body[offset+len(removed):]
    # Project edits can retain the lifter's block-local stack selector.
    # Its existing helper operands must use that same selector.
    if '    #define fp_stack_top g_fp_top\n' in body:
        body = re.sub(
            r'(?m)^[ \t]*recomp_fp_(?:push_integer|push_raw|push_copy|store_raw)\([^\n]*$',
            lambda statement: re.sub(r'\bg_fp_top\b', 'fp_stack_top', statement.group()),
            body,
        )
    return body


def lower_exception_continuation(body):
    """Resume an original catch without replaying a discarded native callee."""
    prologue, separator, _ = body.partition('\nloc_')
    if '{"ebp", &ebp, sizeof ebp}' not in prologue:
        return body
    if not separator:
        raise ValueError('Missing body label for an EBP frame')
    first_label=len(prologue)
    before='    default: recomp_cont_invalid();\n    }'
    at=body.rfind(before,0,first_label)
    if at<0:
        raise ValueError('Missing continuation dispatch for an EBP frame')
    after=('    default:\n'
           '        if ((_cont_resume >> 32) != 7) recomp_cont_invalid();\n'
           '        RECOMP_ITAIL((uint32_t)_cont_resume);\n'
           '        recomp_cont_leave(&_cont_frame); return;\n'
           '    }')
    return body[:at]+after+body[at+len(before):]


_MEMORY_LOGIC_RESULT = re.compile(
    r"^    (?P<target>MEM(?P<bits>8|16|32)\((?:[\w .+*\-]|LO16\(\w+\))+\)) = "
    r"(?P=target) (?P<operator>[&|^]) (?P<source>[^;\n]+);\n"
    r"    (?P<prefix>_cont_state\.v_|_)fa = \(uint32_t\)\((?P=target)\)"
    r"(?P<snapshot> & 0x[0-9A-F]+u; (?P=prefix)fas = \(int32_t\)\(int(?P=bits)_t\)"
    r"\((?P=prefix)fa\); /\* (?:and|or|xor) result \*/)$",
    re.MULTILINE,
)


def forward_memory_logic_result(body):
    # A logical read-modify-write sets flags from its result. A device can
    # return a different value on readback. Publish only after the store.
    def replace(match):
        target, bits, operator, source, prefix, snapshot = match.groups()
        return (
            f"    {{ uint{bits}_t logic_result = (uint{bits}_t)({target} {operator} {source});\n"
            f"      {target} = logic_result;\n"
            f"      {prefix}fa = (uint32_t)logic_result{snapshot} }}"
        )

    return _MEMORY_LOGIC_RESULT.sub(replace, body)


_REGISTER_ARITHMETIC_SOURCE = re.compile(
    r"^(?P<capture>    (?P<prefix>_cont_state\.v_|_)fb = "
    r"\(uint32_t\)\((?P<source>MEM(?P<bits>8|16|32)\((?:[\w .+*\-]|LO16\(\w+\))+\))\) "
    r"& (?P<mask>0x[0-9A-F]+)u; (?P=prefix)fbs = \(int32_t\)\(int(?P=bits)_t\)\((?P=prefix)fb\); "
    r"/\* (?:add|sub) source, before the write \*/\n)"
    r"(?P<uses>(?:    (?P=prefix)cf = \(int\)\("
    r"(?:\(\(\(uint64_t\)\([\w.()]+\) \+ \(uint64_t\)\((?P=source)\)\) >> (?:8|16|32)\) & 1"
    r"|\(uint32_t\)\([\w.()]+\) < \(uint32_t\)\((?P=source)\))\);\n)?"
    r"    (?:[\w.]+ = [\w.]+|SET_(?:LO8|HI8|LO16)\([\w.]+, (?:LO8|HI8|LO16)\([\w.]+\)) "
    r"[+\-] (?P=source)\)?;)$",
    re.MULTILINE,
)


def _arithmetic_carry(left, operator, right, bits):
    if operator == "+":
        return f"(int)((((uint64_t)({left}) + (uint64_t)({right})) >> {bits}) & 1)"
    return f"(int)((uint32_t)({left}) < (uint32_t)({right}))"


def forward_register_arithmetic_source(body):
    # Keep a single device read. An unsigned result below its left input
    # signals addition carry at that width. Subtraction borrows below its right input.
    def replace(match):
        bits, operand, prefix = match["bits"], match["source"], match["prefix"]
        if int(match["mask"], 16) != (1 << int(bits)) - 1:
            return match[0]
        lines = match["uses"].splitlines()
        write = lines[-1]
        expression = re.search(r"((?:LO8|HI8|LO16)\([\w.]+\)|[\w.]+) ([+-]) " + re.escape(operand), write)
        if expression is None:
            return match[0]
        left, operator = expression.groups()
        if len(lines) == 2 and lines[0] != f"    {prefix}cf = {_arithmetic_carry(left, operator, operand, bits)};":
            return match[0]
        capture = match["capture"].replace(operand, "arithmetic_operand").rstrip()
        emitted = [
            f"    {{ const uint{bits}_t arithmetic_operand = {operand};",
            "  " + capture,
            f"      const uint{bits}_t arithmetic_left = (uint{bits}_t)({left});",
            f"      const uint{bits}_t arithmetic_result = (uint{bits}_t)(arithmetic_left {operator} arithmetic_operand);",
        ]
        if len(lines) == 2:
            carry = "arithmetic_result < arithmetic_left" if operator == "+" else "arithmetic_left < arithmetic_operand"
            emitted.append(f"      {prefix}cf = {carry};")
        emitted.extend(["  " + write.replace(expression[0], "arithmetic_result"), "    }"])
        return "\n".join(emitted)

    return _REGISTER_ARITHMETIC_SOURCE.sub(replace, body)


_MEMORY_ARITHMETIC_RESULT = re.compile(
    r"^(?P<indent> *)(?P<prefix>_cont_state\.v_|_)cf = (?P<carry>[^;\n]+);\n"
    r"(?P=indent)(?P<target>MEM(?P<bits>8|16|32)\((?:[\w .+*\-]|LO16\(\w+\))+\)) = "
    r"(?P=target) (?P<operator>[+-]) (?P<source>0x[0-9A-Fa-f]+[uUlL]*|[+-]?\d+[uUlL]*|"
    r"(?:LO8|LO16|HI8)\([A-Za-z_]\w*\)|[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)?);\n"
    r"(?P=indent)(?P=prefix)fa = \(uint32_t\)\((?P=target)\)"
    r"(?P<snapshot> & 0x[0-9A-F]+u; (?P=prefix)fas = \(int32_t\)\(int(?P=bits)_t\)"
    r"\((?P=prefix)fa\); /\* (?P<kind>add|sub) result \*/)$",
    re.MULTILINE,
)


def forward_memory_arithmetic_result(body):
    # Preserve the original write-fault boundary. Device readback can differ
    # from the ALU result, so flags must consume the local result after the store.
    def replace(match):
        target, bits = match["target"], match["bits"]
        operator, source = match["operator"], match["source"]
        if match["kind"] != ("add" if operator == "+" else "sub"):
            return match[0]
        if match["carry"] != _arithmetic_carry(target, operator, source, bits):
            return match[0]
        carry_source = source
        if re.fullmatch(r"(?:0x[0-9A-Fa-f]+|[+-]?\d+)[uUlL]*", source):
            value = int(source.rstrip("uUlL"), 0)
            if not 0 <= value < (1 << int(bits)):
                if operator != "+":
                    return match[0]
                carry_source = f"(uint{bits}_t)({source})"
        carry = _arithmetic_carry("arithmetic_before", operator, carry_source, bits)
        indent, prefix = match["indent"], match["prefix"]
        return (
            f"{indent}{{ uint{bits}_t arithmetic_before = {target};\n"
            f"{indent}  {prefix}cf = {carry};\n"
            f"{indent}  uint{bits}_t arithmetic_result = (uint{bits}_t)(arithmetic_before {operator} {source});\n"
            f"{indent}  {target} = arithmetic_result;\n"
            f"{indent}  _ReadWriteBarrier();\n"
            f"{indent}  {prefix}fa = (uint32_t)arithmetic_result{match['snapshot']} }}"
        )

    return _MEMORY_ARITHMETIC_RESULT.sub(replace, body)


_MEMORY_UNIT_STEP = re.compile(
    r"^    (?P<target>MEM(?P<bits>8|16|32)\((?:[\w .+*\-]|LO16\(\w+\))+\)) = "
    r"(?P=target) (?P<operator>[+-]) 1;\n"
    r"(?P<result>    (?P<prefix>_cont_state\.v_|_)fa = \(uint32_t\)\((?P=target)\) & (?P<mask>0x[0-9A-F]+)u;\n"
    r"    (?P=prefix)fas = \(int32_t\)\(int(?P=bits)_t\)\((?P=prefix)fa\); "
    r"(?P=prefix)fb = \((?P=prefix)fa == (?P<limit>0x[0-9A-F]+)u\); "
    r"/\* (?P<kind>inc|dec) result/SF/OF; CF unchanged \*/)$", re.MULTILINE,
)


def forward_memory_unit_step(body):
    # INC/DEC preserve carry. A failed store leaves the old result visible;
    # publish the new flags only after the original-width write succeeds.
    def replace(match):
        bits = int(match["bits"])
        operator, target = match["operator"], match["target"]
        if match["kind"] != ("inc" if operator == "+" else "dec"):
            return match[0]
        overflow_result = (1 << (bits - 1)) - (operator == "-")
        if int(match["limit"], 16) != overflow_result or int(match["mask"], 16) != (1 << bits) - 1:
            return match[0]
        result = match["result"].replace(f"({target})", "increment_result", 1)
        return (
            f"    {{ uint{bits}_t increment_result = (uint{bits}_t)({target} {operator} 1u);\n"
            f"      {target} = increment_result;\n"
            f"      _ReadWriteBarrier();\n"
            f"{result} }}"
        )

    return _MEMORY_UNIT_STEP.sub(replace, body)


_FP_PUSH_STORE = re.compile(
    r"^( +g_fp_stack\[(?P<top>g_fp_top|fp_stack_top)\] = _fp_value; )"
    r"recomp_fp_commit\((?P=top)\); \} while \(0\)$", re.MULTILINE
)


def forward_fp_push_value(body):
    # Apply after positional project edits, including the street grid's local TOP.
    return _FP_PUSH_STORE.sub(
        r"\1recomp_fp_commit_value(\g<top>, _fp_value); } while (0)", body
    )


def _ordered_dot_sequence(shuffle, pairs):
    return "\n".join([
        "    xmm1 = XMM_MUL(xmm1, xmm2); /* mulps */",
        "    xmm0 = xmm1; /* movaps */",
    ] + [
        f"    xmm0 = XMM_SHUFFLE(xmm0, xmm0, {shuffle}); /* shufps */",
        "    xmm1 = XMM_ADD(xmm1, xmm0); /* addps */",
    ] * pairs)


_ORDERED_DOTS = (
    (_ordered_dot_sequence("0x93", 3), "smt9_dot4_ordered"),
    (_ordered_dot_sequence("0x32", 2), "smt9_dot3_ordered"),
)


def lower_ordered_dot(body):
    for sequence, routine in _ORDERED_DOTS:
        body = body.replace(
            sequence,
            f"    extern void {routine}(RecompXmm *, RecompXmm *, const RecompXmm *);\n"
            f"    {routine}(&xmm0, &xmm1, &xmm2);",
        )
    return body


def _native_ordered_dot_edits(body, instructions):
    if instructions is None:
        return False
    lifter = Lifter()
    lifter.architectural_flags = True
    by_pc = {ins.address: ins for ins in instructions}
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    for sequence, _ in _ORDERED_DOTS:
        count = body.count(sequence)
        if not count:
            continue
        matches = 0
        for first in instructions:
            if first.mnemonic != "mulps":
                continue
            ins = first
            lines = []
            for _ in sequence.splitlines():
                if not ins or (ins is not first and ins.address in targets):
                    break
                if ins.mnemonic not in ("mulps", "movaps", "shufps", "addps"):
                    break
                if any(arg.type not in ("reg", "imm") for arg in ins.operands):
                    break
                lines.extend("    " + line for line in lifter.lift_instruction(ins))
                ins = by_pc.get(ins.end_address)
            matches += "\n".join(lines) == sequence
        if matches != count:
            return False
    return True


def lower_pose_key_compare(body):
    # FLD rounds its memory input to a widened binary32 value before FCOMP.
    # A generic x87 stack slot may hold a signaling NaN or a binary64 subnormal.
    load = "    fp_push(MEMF(esp + 0x3C)); /* fld float */"
    metadata = ("    g_fp_instruction_pointer = 0x00016936u; g_fp_opcode = 0x5Cu; "
                "g_fp_code_selector = 8; g_fp_data_pointer = esp + 0x40; g_fp_data_selector = 0x10;")
    compare = ("    g_fp_cmp = RECOMP_FCMP(fp_top(), MEMF(esp + 0x40)); "
               "g_fp_cc = RECOMP_FCMP_CC(g_fp_cmp); fp_pop(); /* fcomp dword ptr [esp + 0x40] */")
    sequence = "\n".join((load, metadata, compare))
    if body.count(sequence) != 1:
        raise ValueError("Pose key FLD/FCOMP operand sequence changed")
    entry = "void sub_00016900(void)\n{"
    declaration = "    extern __declspec(noalias) unsigned smt9_pose_f32_compare(double left, double right);"
    native = ("    const unsigned pose_compare = smt9_pose_f32_compare(fp_top(), MEMF(esp + 0x40));\n"
              "    g_fp_cmp = (int8_t)pose_compare;\n"
              "    g_fp_cc = (uint16_t)(pose_compare & 0x4500u);\n"
              "    fp_pop(); /* fcomp dword ptr [esp + 0x40] */")
    return body.replace(entry, entry + "\n" + declaration, 1).replace(sequence, "\n".join((load, metadata, native)))


def lower_upload_decrement_flags(body):
    start = body.index('\n    cpu_resume_002F0218: ;')
    end = body.index('\n    cpu_resume_002F021C: ;', start)
    window = body[start:end]
    expression = r'^    g_eflags = \(g_eflags & ~0x8D4u\) \| .*;$'
    matches = list(re.finditer(expression, window, re.M))
    if len(matches) != 2 or 'eax--;' not in window or 'edx--;' not in window:
        raise ValueError('The original DrawVerticesUP decrement sites changed')
    # CMP of the pre-decrement value against 1 supplies DEC's status bits.
    # Retain the existing carry and original continuation-local updates.
    for match, reg in reversed(list(zip(matches, ('eax', 'edx')))):
        new = ('    g_eflags = (g_eflags & ~0x8D4u) | '
               f'(smt9_cmp32_flags({reg} + 1u, 1u) & 0x8D4u);')
        window = window[:match.start()] + new + window[match.end():]
    return body[:start] + window + body[end:]


_NATIVE_MEMORY_SCOPE = ("    const ptrdiff_t _recomp_memory_offset = g_xbox_mem_offset;\n"
                        "#define g_xbox_mem_offset _recomp_memory_offset\n")
_NATIVE_FP_METADATA_SCOPE = (
    "    RecompFpMetadata *const _recomp_fp_metadata = &g_fp_metadata;\n"
    "#define g_fp_metadata (*_recomp_fp_metadata)\n"
)
_NATIVE_C_BINDINGS = {
    "g_xbox_mem_offset": _NATIVE_MEMORY_SCOPE,
    "g_fp_metadata": _NATIVE_FP_METADATA_SCOPE,
}
_NATIVE_C_SCOPE_END = re.compile(
    r"\n?#undef (?:g_xbox_mem_offset|g_fp_metadata)(?:\n#undef (?:g_xbox_mem_offset|g_fp_metadata))*\n?\Z")
_NATIVE_CMP_DECLARATION = re.compile(
    r"    extern __declspec\(noalias\) uint32_t smt9_cmp(8|16|32)_flags\(uint32_t, uint32_t\);\n")
_NATIVE_CMP_HELPER = re.compile(r"\bsmt9_cmp(8|16|32)_flags\(_fa, _fb\)")
_NATIVE_MOV_SUB_HELPER = re.compile(r"\bsmt9_cmp32_flags\((e(?:ax|bx|cx|dx|si|di|bp|sp)), _fb\)")
_NATIVE_ZERO_CMP_DECLARATION = re.compile(
    r"    extern __declspec\(noalias\) uint32_t smt9_cmp(8|32)_zero_flags\(uint32_t\);\n")
_NATIVE_ZERO_CMP_HELPER = re.compile(r"\bsmt9_cmp(8|32)_zero_flags\(_fa\)")
_NATIVE_CMP_AFTER_EBP = re.compile(
    r"\n    uint32_t ebp = 0;\n    ebp = g_ebp;  /\* "
    r"(?:frameless: caller's frame|prologue saves caller's frame) \*/\n\Z")
_NATIVE_SUB32_PUBLICATION = (
    "    g_eflags = (g_eflags & ~0x8D5u) | "
    "(smt9_cmp32_flags((uint32_t)(_fa + _fb), _fb) & 0x8D4u) | ((_cf) ? 0x1u : 0u);"
)


def _native_cmp_replacement(width, carries, inserted):
    helper = f"smt9_cmp{width}_flags(_fa, _fb)"
    if not carries:
        return inserted == f"    g_eflags = (g_eflags & ~0x8D5u) | ({helper} & 0x8D5u);"
    return inserted in (
        f"    _cf = (int){helper};\n    g_eflags = (g_eflags & ~0x8D5u) | ((uint32_t)_cf & 0x8D5u);\n    _cf &= 1;",
        f"    {{\n        const uint32_t status = {helper} & 0x8D5u;\n"
        "        _cf = (int)(status & 1u);\n        g_eflags = (g_eflags & ~0x8D5u) | status;\n    }",
    )


def _native_repeat_equivalences(ins, lifter, by_end, branch_targets, computed_branch):
    """Recognize C rewrites already expressed by the native REP instruction."""
    opcode = ins.bytes_hex
    if opcode not in ("f3a4", "f3a5", "f3ab"):
        return
    original = lifter.lift_instruction(ins)

    def indent(lines):
        return "\n".join("    " + line for line in lines)

    if opcode == "f3ab":
        replacement = (
            "    {\n"
            "        const uint32_t words = ecx;\n"
            "        const uint32_t fill = eax;\n"
            "        const int32_t stride = RECOMP_DF_STEP(4);\n"
            "        const ptrdiff_t memory_offset = g_xbox_mem_offset;\n"
            "        uint32_t address = edi;\n"
            "        for (uint32_t i = 0; i < words; ++i) {\n"
            "            MEM32_AT(address, memory_offset) = fill;\n"
            "            address += (uint32_t)stride;\n"
            "        }\n"
            "        edi = address;\n"
            "    }\n")
        store = indent(original[:1])
        finish = indent(original[1:])
        yield store + "\n", replacement, "", finish
        previous = by_end.get(ins.address)
        if (computed_branch or not previous or ins.address in branch_targets
                or len(previous.operands) != 2 or previous.operands[0].reg != "edi"):
            return
        setup = indent(lifter.lift_instruction(previous))
        if previous.mnemonic == "lea":
            # The 32-bit cursor wraps at exactly the original guest boundary.
            cursor = re.sub(r"\baddress\b", "cursor", replacement.rstrip("\n"))
            yield setup + "\n" + store, setup + "\n" + cursor, "", "\n" + finish
            yield setup + "\n" + store, setup + "\n" + cursor + "\n" + finish, "", "\n" + finish
            return

        count = by_end.get(previous.address)
        if (previous.mnemonic != "mov" or previous.operands[1].type != "imm"
                or not count or count.mnemonic != "mov" or len(count.operands) != 2
                or count.operands[0].reg != "ecx" or count.operands[1].type != "imm"
                or previous.address in branch_targets):
            return
        cursor = previous.operands[1].imm & 0xFFFFFFFF
        distance = (count.operands[1].imm & 0xFFFFFFFF) * 4
        if not distance <= cursor <= 0xFFFFFFFF - distance:
            return
        # The original fixed start and count cannot wrap for either DF.
        linear = (
            "    {\n"
            "        const uint32_t words = ecx;\n"
            "        const uint32_t fill = eax;\n"
            "        const int32_t stride = RECOMP_DF_STEP(4);\n"
            "        uintptr_t cursor = XBOX_PTR(edi);\n"
            "        for (uint32_t i = 0; i < words; ++i) {\n"
            "            *(volatile uint32_t *)cursor = fill;\n"
            "            cursor += (intptr_t)stride;\n"
            "        }\n"
            "        edi += words * stride;\n"
            "    }")
        prefix = indent(lifter.lift_instruction(count)) + "\n" + setup + "\n"
        yield store, linear, prefix, "\n" + finish
        return

    if opcode == "f3a4":
        begin = indent(original[:1])
        yield begin, "    if (ecx != 0) " + original[0], "", "\n    " + original[1]
        if not computed_branch and native_x64_group.zero_matrix_tail(ins, by_end, branch_targets):
            mask = by_end[ins.address]
            published = "    " + lifter.lift_instruction(mask)[-1] + "\n"
            yield indent(original), native_x64_group.ZERO_MATRIX_TAIL, published, "\n"
        return

    prev = by_end.get(ins.address)
    earlier = by_end.get(prev.address) if prev else None
    if (computed_branch or not earlier or ins.address in branch_targets or prev.address in branch_targets
            or prev.mnemonic not in ("lea", "mov") or earlier.mnemonic not in ("lea", "mov")):
        return
    setup = lifter.lift_instruction(earlier) + lifter.lift_instruction(prev)
    prefix = indent(setup) + "\n"
    split = next(i for i, statement in enumerate(original) if statement.startswith("else {"))
    other_directions = indent(original[split:])
    if setup == ["esi = edi + -64;", "ecx = 0x10;"]:
        # The destination bounds in the edit keep both adjacent 64-byte
        # spans in RAM and prevent a wrap at either end.
        replacement = (
            "    { if (!g_df && edi >= 64u && edi <= 0xFD000000u - 64u) {\n"
            "      /* Source and destination are consecutive matrix stack entries. */\n"
            "      memcpy((void *)XBOX_PTR(edi), (const void *)XBOX_PTR(esi), 64u);\n"
            "      esi += 64u; edi += 64u; }\n" + other_directions)
        yield indent(original), replacement, prefix, "\n"
        return
    if len(setup) != 2 or "ecx = 0x10;" not in setup or not any(line.startswith("esi = ") for line in setup):
        return
    # Constant ECX reaches the REP on every edge. The optimized C setup
    # retains the original DF, overlap and pre-wrap checks.
    replacement = (
        "    {\n"
        "        /* The immediately preceding original instruction sets ECX to 16 dwords. */\n"
        "        const uint32_t bytes = 16u * 4u;\n"
        "        if (!g_df && esi <= 0xFD000000u - bytes && edi <= 0xFD000000u - bytes) {\n"
        "            uint8_t *_d = (uint8_t*)XBOX_PTR(edi), *_s = (uint8_t*)XBOX_PTR(esi);\n"
        "            if (edi + bytes <= esi || esi + bytes <= edi) memcpy(_d, _s, bytes);\n"
        "            else {\n"
        "                for (uint32_t i = 0; i < 16; i++)\n"
        "                    MEM32(edi + i * 4u) = MEM32(esi + i * 4u);\n"
        "            }\n"
        "            esi += bytes;\n"
        "            edi += bytes;\n"
        "        }\n")
    yield indent(original[:split]) + "\n", replacement, prefix, other_directions


def _native_cmp_after_register_clear(compare, prior):
    if not prior or prior.mnemonic != "xor" or compare.mnemonic != "cmp":
        return False
    source = compare.operands[1]
    return (prior.end_address == compare.address and source.type == "reg" and source.reg.startswith("e")
            and prior.operands == [source, source])


def _native_arithmetic_equivalences(instructions, lifter):
    """Bind source-only arithmetic rewrites to their original instructions."""
    equivalents = collections.defaultdict(set)
    by_end = {ins.end_address: ins for ins in instructions}
    by_start = {ins.address: ins for ins in instructions}
    branch_targets = {ins.jump_target for ins in instructions}
    has_computed_branch = any(ins.is_branch and ins.jump_target is None for ins in instructions)
    signed_abs = {test.address: (jump, neg, ret)
                  for test, jump, neg, ret in native_x64_group.signed_abs_windows(instructions)}
    increment_reloads = {inc.address: reload for inc, reload in native_x64_group.frame_increment_windows(instructions)}
    indent = lambda lines: "\n".join("    " + line for line in lines)
    lifter.needs_cf = True
    for ins in instructions:
        if ins.mnemonic in ("rep movsb", "rep movsd", "rep stosd"):
            for old, new, prefix, suffix in _native_repeat_equivalences(
                    ins, lifter, by_end, branch_targets, has_computed_branch):
                equivalents[old, new].add((prefix, suffix))
            continue
        mnemonic = ins.mnemonic
        if mnemonic in ("inc", "dec") and len(ins.operands) == 1:
            dst = ins.operands[0]
            if dst.type != "mem" or dst.mem_size not in (1, 2, 4) or dst.mem_seg:
                continue
            store, snapshot, status, publish = lifter.lift_instruction(ins)
            operand = _fmt_operand_read(dst)
            operator = "+" if mnemonic == "inc" else "-"
            mask = f"0x{(1 << (dst.mem_size * 8)) - 1:X}u"
            results = [f"(uint32_t)({operand} {operator} 1u) & {mask}"]
            if dst.mem_size < 4:
                results.append(f"({operand} {operator} 1u) & {mask}")
            if dst.mem_size == 4:
                results.append(f"{operand} {operator} 1u")
                results.append(f"({operand} {operator} 1u)")
                results.append(f"(uint32_t)({operand}) {operator} 1u")
            old = indent((store, snapshot))
            replacements = [indent((f"_fa = {result};", f"{operand} = _fa;")) for result in results]
            bits = dst.mem_size * 8
            step = f"*_operand {operator} 1u"
            replacements.append(native_x64_group.typed_memory_result(operand, bits, f"(uint{bits}_t)({step})"))
            if bits < 32:
                replacements.append(indent((f"_fa = (uint{bits}_t)({operand} {operator} 1u);",
                                            f"{operand} = (uint{bits}_t)_fa;")))
            if bits == 32:
                replacements.append(native_x64_group.typed_memory_result(operand, bits, step))
                address = operand.removeprefix("MEM32(").removesuffix(")")
                replacements.append(indent((
                    "{",
                    f"    const uint32_t counter_address = {address};",
                    f"    const uint32_t next_count = MEM32(counter_address) {operator} 1u;",
                    "    MEM32(counter_address) = next_count;",
                    "    _fa = next_count;",
                    "}",
                )))
            for new in replacements:
                equivalents[old, new].add(("", "\n" + indent((status,))))
                equivalents[old + "\n", new + "\n"].add(("", indent((status,))))
                # A recipe can carry the unchanged flag inputs inside the
                # edit instead of leaving them in its trailing context.
                suffix = "\n" + indent((status,))
                equivalents[old + suffix, new + suffix].add(("", "\n"))
            if reload := increment_reloads.get(ins.address):
                load, = lifter.lift_instruction(reload)
                forwarded = f"    {reload.operands[0].reg} = _fa;"
                contexts = (status + "\n", indent((status, publish)) + "\n")
                equivalents["    " + load, forwarded].update((before, "\n") for before in contexts)
                for changed in replacements:
                    ending = "\n" + indent((status, load))
                    new_ending = "\n" + indent((status,)) + "\n" + forwarded
                    label = f"loc_{ins.address:08X}: ;\n"
                    equivalents[old + ending, changed + new_ending].add((label, "\n"))
                    equivalents[old + ending + "\n", changed + new_ending + "\n"].add((label, ""))
            continue
        if mnemonic not in ("adc", "add", "and", "cmp", "or", "sub", "test") or len(ins.operands) != 2:
            continue
        dst, src = ins.operands
        code = lifter.lift_instruction(ins)
        if mnemonic in ("and", "or"):
            if (dst.type != "mem" or dst.mem_size not in (1, 2, 4) or dst.mem_seg
                    or src.type not in ("imm", "reg")):
                continue
            clear, store, result, publish = code
            operand = _fmt_operand_read(dst)
            source = _fmt_operand_read(src)
            result_prefix, result_suffix = result.split("; ", 1)
            operator = "&" if mnemonic == "and" else "|"
            constant = native_x64_group.constant_memory_logic_result(ins)
            if constant is not None:
                # These edits remove the second read. The host instruction
                # still performs the original read-modify-write at its width.
                bits = dst.mem_size * 8
                forms = native_x64_group.constant_memory_logic_forms(operand, store, result_suffix, constant, bits)
                constant_snapshot = forms[0][-1]
                prior = indent((clear, store)) + "\n"
                equivalents["    " + result, "    " + constant_snapshot].add((prior, "\n"))
                equivalents["    " + result + "\n", "    " + constant_snapshot + "\n"].add((prior, ""))
                equivalents[result_prefix.removeprefix("_fa = "), constant].add(
                    (prior + "    _fa = ", "; " + result_suffix))
                for form in forms:
                    equivalents[indent((store, result)), indent(form)].add((clear + "\n", "\n"))
                    if form[-1] == result_suffix:
                        equivalents[indent((store, result_prefix + ";")), indent(form[:-1])].add(
                            (clear + "\n", " " + result_suffix))
                    elif len(form) > 2:
                        equivalents["    " + store, indent(form[:-1])].add((clear + "\n", "\n    " + result))
                mask = (1 << bits) - 1
                typed = indent(("{", f"    volatile uint{bits}_t *const _operand = &{operand};",
                                f"    _fa = ((uint32_t)*_operand {operator} {source}) & 0x{mask:X}u;",
                                f"    *_operand = (uint{bits}_t)_fa;", "}"))
                equivalents[indent((store, result_prefix + ";")), typed + "\n   "].add(
                    (clear + "\n", " " + result_suffix))
            if dst.mem_size != 4:
                continue
            new = indent((f"_fa = ((uint32_t){operand} {operator} {source}) & 0xFFFFFFFFu;",
                          f"{operand} = _fa;"))
            equivalents[indent((store, result_prefix + ";")), new].add((clear + "\n", " " + result_suffix))
            new = indent((f"_fa = {operand} {operator} {source};", f"{operand} = _fa;"))
            equivalents[indent((store, result_prefix + ";")), new].add((clear + "\n", " " + result_suffix))
            if mnemonic == "and":
                typed = native_x64_group.typed_memory_result(operand, 32, f"*_operand & {source}")
                equivalents[indent((store, result_prefix + "; ")), typed + "\n    "].add(
                    (clear + "\n", result_suffix))
            new = indent((f"_fa = (uint32_t)({operand} {operator} {source});",
                          f"{operand} = _fa;", result_suffix))
            equivalents[indent((store, result)), new].add((clear + "\n", "\n"))
            if src.type == "reg":
                new = indent((f"_fa = (uint32_t)({operand}) {operator} (uint32_t){source};",
                              f"{operand} = _fa; {result_suffix}"))
                equivalents[indent((store, result)), new].add((clear + "\n", "\n"))
                continue
            suffix = "    " + publish
            if constant == "0":
                # The original AND supplies the memory RMW and zero flags.
                prior = indent((clear, store)) + "\n"
                equivalents["    " + result + "\n", "    " + constant_snapshot + "\n"].add((prior, suffix))
                equivalents[indent((store, result_prefix + ";")), indent((store, "_fa = 0;"))].add(
                    (clear + "\n", " " + result_suffix))
            if mnemonic == "or" and (src.imm & 0xFFFFFFFF) == 0xFFFFFFFF:
                new = indent((
                    f"_fa = (uint32_t)({operand} | {_fmt_operand_read(src)});",
                    f"{operand} = _fa;",
                    "_fas = (int32_t)_fa; /* or result */",
                ))
                equivalents[indent((store, result)), new].add((clear + "\n", "\n" + suffix))
            continue
        if mnemonic == "test":
            if ins.address in signed_abs:
                from tools.recomp.lifter import _emit_cond_goto, _make_condition

                jump, neg, ret = signed_abs[ins.address]
                condition, description = _make_condition("jge", "__eflags", ())
                branch = _emit_cond_goto(condition, "jge", description, ret.address, None, jump.address)
                original = (indent(code + [branch]) + f"\n\nloc_{neg.address:08X}: ;\n"
                            + indent(lifter.lift_instruction(neg)) + "\n")
                replacement = (
                    "    { extern uint64_t smt9_abs32_result_flags(uint32_t,uint32_t);\n"
                    "      const uint32_t input = eax;\n"
                    f"      const uint64_t packed = {native_x64_group._SIGNED_ABS_HELPER};\n"
                    "      eax = (uint32_t)(packed >> 32);\n"
                    "      _fa = eax; _fb = input; _fas = (int32_t)eax; _fbs = (int32_t)input;\n"
                    "      _cf = (int)(input >> 31); g_eflags = (uint32_t)packed;\n"
                    "    }\n")
                equivalents[original, replacement].add(("\n", f"\nloc_{ret.address:08X}: ;\n"))
            if src.type == "imm" and 0 < src.imm < 0x80:
                # All selected bits are in the low byte, below the sign bit.
                # A one-bit result has even parity only when zero. For two
                # bits, parity is even when neither or both bits are set.
                mask_bits = src.imm.bit_count()
                replacement = {
                    1: ("    g_eflags = (g_eflags & ~0x8C5u) | ((_fa & _fb) ? 0u : 0x44u);"
                        " /* TEST of one non-sign bit */"),
                    2: ("    {\n"
                        "        const uint32_t tested = _fa & _fb;\n"
                        "        g_eflags = (g_eflags & ~0x8C5u)\n"
                        "                 | ((tested == 0) * 0x44u) | ((tested == _fb) * 0x04u);\n"
                        "    }"),
                }.get(mask_bits)
                if replacement:
                    equivalents["    " + code[-1], replacement].add((indent(code[:-1]) + "\n", "\n"))
            if dst.type != "mem" or dst.mem_size != 2 or src.type != "imm" or src.imm != 0x8000:
                continue
            # Only bit 15 can survive. PF is always set and exactly one of
            # SF and ZF is set by the original TEST.
            new = (
                "    {\n"
                "        /* Bit 15 selects the sign or zero result. The low byte is always zero, so PF is set. */\n"
                "        const uint32_t pending_flags = (_fa & 0x8000u) ? 0x84u : 0x44u;\n"
                "        g_eflags = (g_eflags & ~0x8C5u) | pending_flags;\n"
                "    }")
            equivalents["    " + code[-1], new].add((indent(code[:-1]) + "\n", "\n"))
            continue
        if mnemonic == "adc":
            if dst.type != "mem" or dst.mem_size != 4 or src.type != "reg":
                continue
            _, capture, write, result, _ = code
            new = (
                "    {\n"
                f"        const uint64_t sum = (uint64_t)_fb + {src.reg} + (uint64_t)_cf;\n"
                "        _cf = (int)(sum >> 32);\n"
                "        _fa = (uint32_t)sum;\n"
                f"        {_fmt_operand_read(dst)} = _fa;\n"
                "        _fas = (int32_t)_fa;\n"
                "    } /* adc */\n")
            equivalents[indent((write, result)) + "\n", new].add((capture + "\n", ""))
            continue
        if mnemonic in ("add", "sub") and len(code) == 5:
            capture, carry, write, result, publish = code
            if (mnemonic == "add" and dst.type == "reg" and dst.reg in native_x64_group._FORWARD_REGS
                    and src.type == "imm" and src.imm == 1):
                source = (
                    "    {\n"
                    f"        const uint32_t incremented = {dst.reg} + 1u;\n"
                    f"        {dst.reg} = incremented;\n"
                    "        _fa = incremented;\n"
                    "        _fas = (int32_t)incremented;\n"
                    "        _fb = 1;\n"
                    "        _fbs = 1;\n"
                    "        _cf = incremented == 0;\n"
                    "        g_eflags = (g_eflags & ~0x8D5u) | (_cf ? 0x41u : 0u) |\n"
                    "                   (RECOMP_PARITY8(incremented) ? 0x04u : 0u) |\n"
                    "                   (!(incremented & 15u) ? 0x10u : 0u) |\n"
                    "                   ((incremented >> 24) & 0x80u) |\n"
                    "                   (incremented == 0x80000000u ? 0x800u : 0u);\n"
                    "    }\n"
                )
                equivalents[indent(code) + "\n", source].add(
                    (f"cpu_resume_{ins.address:08X}: ;\n", f"    cpu_resume_{ins.end_address:08X}: ;"))
                equivalents[indent(code) + "\n    ", source].add(
                    (f"cpu_resume_{ins.address:08X}: ;\n", f"cpu_resume_{ins.end_address:08X}: ;"))
            if (mnemonic == "add" and dst.type == "reg" and dst.reg in native_x64_group._FORWARD_REGS
                    and src.type in ("reg", "imm") and not has_computed_branch
                    and sum(other.mnemonic == "add" and other.operands == ins.operands
                            for other in instructions) == 1):
                # Moves and address generation leave the local flag inputs
                # unused until the following CMP overwrites all of them.
                following = by_start.get(ins.end_address)
                while (following and following.address not in branch_targets
                       and following.mnemonic in ("mov", "lea")):
                    following = by_start.get(following.end_address)
                if following and following.address not in branch_targets and following.mnemonic == "cmp":
                    old = indent((capture, carry, write, result)) + "\n"
                    equivalents[old, indent((write,)) + "\n"].add(("", ""))
            if dst.type == "reg" and src.type == "mem" and src.mem_size == 4:
                operand = _fmt_operand_read(src)
                old = indent((carry, write))
                new = old.replace(operand, "_fb")
                if old != new and operand in capture and old.count(operand) == 2:
                    equivalents[old, new].add((capture + "\n", "\n" + indent((result,))))
                    equivalents[old + "\n", new + "\n"].add((capture + "\n", indent((result,))))
                    for flags in ((), (lifter._publish_arithmetic_flags(mnemonic, ins.operands, 0x10),)):
                        suffix = "\n" + indent((result, *flags)) + "\n"
                        equivalents[old + suffix, new + suffix].add((capture + "\n", ""))
                        equivalents[indent((capture,)) + "\n" + old + suffix,
                                    indent((capture,)) + "\n" + new + suffix].add(("", ""))
                    if mnemonic == "add":
                        operator, use_capture = "+", carry.replace(f"({operand})", "_fb")
                    else:
                        operator, use_capture = "-", carry.replace(f"(uint32_t)({operand})", "_fb")
                    compound = indent((capture, use_capture, f"{dst.reg} {operator}= _fb;"))
                    equivalents[indent((capture, carry, write)), compound].add(("", "\n" + indent((result,))))
                if mnemonic == "add" and old != new and operand in capture and old.count(operand) == 2:
                    unparenthesized = new.replace("(uint64_t)(_fb)", "(uint64_t)_fb")
                    equivalents[old, unparenthesized].add((capture + "\n", "\n" + indent((result,))))
                    in_place = indent((f"_cf = (int)((((uint64_t){dst.reg} + (uint64_t)_fb) >> 32) & 1);",
                                       f"{dst.reg} += _fb;"))
                    equivalents[old, in_place].add((capture + "\n", "\n" + indent((result,))))
                    # A 32-bit sum can have at most one carry bit.
                    wide = (
                        "    {\n"
                        f"        const uint64_t sum = (uint64_t){dst.reg} + _fb;\n"
                        "        _cf = (int)(sum >> 32);\n"
                        f"        {dst.reg} = (uint32_t)sum;\n"
                        "    }\n")
                    equivalents[old + "\n", wide].add((capture + "\n", indent((result,))))
                    old = indent((capture, carry, write)) + "\n"
                    compact = indent((capture, f"_cf = (int)((((uint64_t){dst.reg} + _fb) >> 32) & 1);",
                                      f"{dst.reg} += _fb;")) + "\n"
                    equivalents[old, compact].add(("", indent((result,))))
            if mnemonic == "sub":
                if dst.type == "mem" and dst.mem_size == 4 and not dst.mem_seg and src.type == "reg":
                    target = _fmt_operand_read(dst)
                    source = _fmt_operand_read(src)
                    snapshot = f"_fa = (uint32_t)({target}) & 0xFFFFFFFFu; "
                    if result.startswith(snapshot):
                        new = indent((
                            f"_fa = {target};",
                            f"_cf = (int)(_fa < (uint32_t){source});",
                            f"_fa -= {source};",
                            f"{target} = _fa;",
                            result[len(snapshot):],
                        ))
                        old = indent((carry, write, result))
                        equivalents[old, new].add((capture + "\n", "\n"))
                        equivalents[old + "\n", new + "\n"].add((capture + "\n", ""))
                        if old.endswith(" /* sub result */"):
                            comment = " /* sub result */"
                            equivalents[old.removesuffix(comment), new.removesuffix(comment)].add(
                                (capture + "\n", comment + "\n"))
                continue
            if dst.type == "mem" and dst.mem_size == 4 and not dst.mem_seg and src.type in ("reg", "imm"):
                target = _fmt_operand_read(dst)
                source = _fmt_operand_read(src)
                snapshot = f"_fa = (uint32_t)({target}) & 0xFFFFFFFFu; "
                if result.startswith(snapshot) and f"({target})" in carry:
                    captured = indent((
                        f"_fa = {target};",
                        "_cf = (int)(((uint64_t)_fa + _fb) >> 32);",
                        "_fa += _fb;",
                        f"{target} = _fa;",
                    ))
                    equivalents[indent((carry, write, snapshot.rstrip())), captured].add(
                        (capture + "\n", result[len(snapshot) - 1:]))
                    read = "const uint32_t _before = *_operand;"
                    carried = carry.replace(f"({target})", "_before", 1)
                    typed = native_x64_group.typed_memory_result(target, 32, f"_before + {source}", (read, carried))
                    equivalents[indent((carry, write, snapshot)), typed + "\n    "].add(
                        (capture + "\n", result[len(snapshot):]))
                    if src.type == "reg":
                        # Publish the carry and result of the same 32-bit memory ADD.
                        folded = indent((f"_fa = {target};",
                                         f"_cf = {_arithmetic_carry('_fa', '+', source, 32)};",
                                         f"_fa += {source};",
                                         f"{target} = _fa;"))
                        equivalents[indent((carry, write, snapshot.rstrip())), folded].add(
                            (capture + "\n", result[len(snapshot) - 1:]))
                        # The widened sum records the same single carry bit
                        # and ordered 32-bit memory write as the host ADD.
                        wide = indent((
                            f"{{ uint64_t sum = (uint64_t){target} + _fb;",
                            "  _cf = (int)(sum >> 32);",
                            f"  _fa = (uint32_t)sum; {target} = _fa; }}",
                            result[len(snapshot):],
                        ))
                        equivalents[indent((carry, write, result)) + "\n", wide + "\n"].add(
                            (capture + "\n", ""))
            if (dst.type == "mem" and dst.mem_size == 4 and not dst.mem_seg
                    and src.type == "imm" and 0 <= src.imm < 0x80000000):
                target = _fmt_operand_read(dst)
                source = _fmt_operand_read(src)
                snapshot = f"_fa = (uint32_t)({target}) & 0xFFFFFFFFu; "
                if result.startswith(snapshot):
                    old = indent((carry, write, result))
                    carry_forms = (_arithmetic_carry("_fa", "+", source, 32),
                                   f"(int)((((uint64_t)_fa + {source}u) >> 32) & 1)")
                    for carry_expression in carry_forms:
                        common = (
                            f"_fa = {target};",
                            f"_cf = {carry_expression};",
                            f"_fa += {source}u;",
                            f"{target} = _fa;",
                        )
                        new = indent((
                            *common,
                            result[len(snapshot):],
                        ))
                        equivalents[old, new].add((capture + "\n", "\n"))
                        equivalents[old + "\n", new + "\n"].add((capture + "\n", ""))
                        comment = " /* add result */"
                        if old.endswith(comment):
                            equivalents[old.removesuffix(comment), new.removesuffix(comment)].add(
                                (capture + "\n", comment + "\n"))
                        equivalents[indent((carry, write, snapshot.rstrip())), indent(common)].add(
                            (capture + "\n", result[len(snapshot) - 1:]))
                        unsuffixed = common[:2] + (f"_fa += {source};", common[3])
                        equivalents[indent((carry, write, snapshot.rstrip())), indent(unsuffixed)].add(
                            (capture + "\n", result[len(snapshot) - 1:]))
                    # Adding two uint32_t inputs yields at most one carry bit.
                    wide = indent((
                        "{",
                        f"    const uint64_t sum = (uint64_t){target} + {source}u;",
                        "    _cf = (int)(sum >> 32);",
                        "    _fa = (uint32_t)sum;",
                        f"    {target} = _fa;",
                        "}",
                        result[len(snapshot):],
                    ))
                    equivalents[old, wide].add((capture + "\n", "\n"))
            if (dst.type == "mem" and dst.mem_size == 4 and dst.mem_base == "esp"
                    and not dst.mem_index and not dst.mem_seg and dst.mem_disp > 0 and src.type == "reg"):
                new = (
                    "    {\n"
                    "        /* One original stack read and one write, with flags from that operation. */\n"
                    f"        const uint32_t address = esp + 0x{dst.mem_disp:X}u;\n"
                    "        const uint32_t cursor = MEM32(address);\n"
                    "        const uint32_t result = cursor + _fb;\n"
                    "        _cf = result < cursor;\n"
                    "        MEM32(address) = result;\n"
                    "        _fa = result;\n"
                    "        _fas = (int32_t)_fa;\n"
                    "    }\n")
                equivalents[indent((carry, write, result)) + "\n", new].add(
                    (capture + "\n", indent((publish,))))
            following = by_start.get(ins.end_address)
            if (dst.type == "reg" and src.type == "imm" and following and following.mnemonic == "add"
                    and tuple(operand.type for operand in following.operands) == ("reg", "imm")):
                # The register-only successor cannot fault or read the old
                # flags. Both edges at the join overwrite the full status.
                next_capture = lifter.lift_instruction(following)[0]
                if "0xFFFFFFFFu" in next_capture:
                    next_label = f"\nloc_{following.address:08X}: ;\n"
                    equivalents[indent((publish,)) + "\n", ""].add(
                        (result + "\n", next_label + indent((next_capture,))))
            continue
        prior = by_end.get(ins.address)
        if not prior or has_computed_branch or ins.address in branch_targets or len(code) != 4:
            continue
        if (_native_cmp_after_register_clear(ins, prior) and code[1].endswith("(32-bit) */")
                and sum(other.mnemonic == "cmp" and other.operands == ins.operands for other in instructions) == 1):
            new = ("    g_eflags = (g_eflags & ~0x8D5u) | (smt9_cmp32_zero_flags(_fa) & 0x8D5u);\n"
                   "    _cf = 0;")
            equivalents[indent(code[-2:]), new].add((code[1] + "\n", "\n"))
            new = ("    _cf = (int)smt9_cmp32_zero_flags(_fa);\n"
                   "    g_eflags = (g_eflags & ~0x8D5u) | ((uint32_t)_cf & 0x8D5u);\n"
                   "    _cf &= 1;")
            equivalents[indent(code[-2:]), new].add((code[1] + "\n", "\n"))
        if (prior.mnemonic != "and" or prior.operands != ins.operands or dst.type != "reg"
                or src.type != "imm" or not code[1].endswith("(16-bit) */")):
            continue
        if src.imm == 0x8001 and sum(
            other.mnemonic == "cmp" and other.operands == ins.operands for other in instructions
        ) == 1:
            # The masked input can be 0, 1, 0x8000 or 0x8001. CMP
            # supplies the exact same status for all four values.
            new = (
                "    /* AND left only bits 15 and 0. Packed CMP flags, low to high: 0000h, 0001h, 8000h, 8001h. */\n"
                "    _cf = (int)((0x0044009508850015ull >> (((_fa >> 14) | (_fa & 1u)) * 16)) & 0x8D5u);\n"
                "    g_eflags = (g_eflags & ~0x8D5u) | (uint32_t)_cf;\n"
                "    _cf &= 1;")
            equivalents[indent(code[-2:]), new].add((code[1] + "\n", "\n"))
        elif src.imm == 0x7FF0 and dst.reg == "ax":
            # All results are nonnegative multiples of 16 no larger than
            # 0x7ff0, so subtracting that constant leaves AF and OF clear.
            lifter.publish_flags = False
            unobserved_and = lifter.lift_instruction(prior)
            lifter.publish_flags = True
            new = (
                "    {\n"
                "        const uint32_t exponent = LO16(eax) & 0x7FF0u;\n"
                "        SET_LO16(eax, exponent);\n"
                "        _fa = exponent;\n"
                "        _fas = (int32_t)exponent;\n"
                "        _fb = 0x7FF0u;\n"
                "        _fbs = 0x7FF0;\n"
                "        /* All exponents are nonnegative multiples of 16 through 0x7FF0.\n"
                "         * A smaller exponent sets CF and SF. AF and OF are always clear. */\n"
                "        _cf = exponent != 0x7FF0u;\n"
                "        g_eflags = (g_eflags & ~0x8D5u) | (_cf ? 0x81u : 0x40u) |\n"
                "                   (RECOMP_PARITY8(exponent - 0x7FF0u) ? 0x04u : 0u);\n"
                "    }\n")
            equivalents[indent(unobserved_and + code) + "\n", new].add(("\n", ""))
    return equivalents


def _native_string_equivalences(instructions):
    """Bind the accepted CRT source folds to their reads, writes and flags."""
    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True

    def block(window):
        lines = []
        for index, ins in enumerate(window):
            lifter.publish_flags = index >= len(window) - 2
            lifter.arithmetic_flag_mask = 0x8D5 if index == len(window) - 1 else 0x10
            lines.extend(f"    {line}\n" for line in lifter.lift_instruction(ins))
        return "".join(lines)

    def label(ins):
        return f"loc_{ins.address:08X}: ;\n"

    for mode, window in native_x64_group.string_word_windows(instructions):
        if mode == "scan":
            load, reuse = map(label, (window[0], window[-1]))
            yield (load + "    eax = MEM32(ecx);",
                   load + "    uint32_t scanned_word = MEM32(ecx);\n    eax = scanned_word;", "", "\n")
            yield reuse + "    eax = MEM32(ecx + -4);", reuse + "    eax = scanned_word;", "", "\n"
            continue
        replacement = (
            "    edx = 0x7EFEFEFF;\n"
            "    const uint32_t copied_word = MEM32(ecx);\n"
            "    eax = ~(copied_word ^ (edx + copied_word));\n"
            "    edx = copied_word;\n"
            "    ecx += 4;\n"
            "    _fa = eax; _fb = 0x81010100u; _fas = (int32_t)_fa; _fbs = (int32_t)_fb;\n"
            "    _cf = 0;\n"
            "    const uint32_t tested_bits = _fa & _fb;\n"
            "    /* The TEST mask clears the low byte, giving even parity. */\n"
            "    g_eflags = (g_eflags & ~0x8D5u) | ((ecx & 15u) < 4u ? 0x10u : 0u) |\n"
            "               4u | (tested_bits == 0 ? 0x40u : 0u) | ((tested_bits >> 24) & 0x80u);\n")
        yield block(window), replacement, label(window[0]), "    if ("

    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return
    previous = {ins.end_address: ins for ins in instructions}
    targets = {ins.jump_target for ins in instructions if ins.is_branch}
    for test in instructions:
        step = previous.get(test.address)
        access = previous.get(step.address) if step else None
        if (test.mnemonic != "test" or not access or access.mnemonic != "mov"
                or step.mnemonic not in ("add", "inc") or {step.address, test.address} & targets):
            continue
        dst, src = access.operands
        left, right = test.operands
        counter, *amount = step.operands
        pointer = counter.reg
        if (counter.type != "reg" or pointer not in ("eax", "ebx", "ecx", "edx", "edi", "esi")
                or amount and (amount[0].type != "imm" or amount[0].imm != 1)):
            continue
        # ADD/INC by one supplies AF. TEST supplies the defined condition
        # flags from either the loaded byte or the two-bit alignment mask.
        ptr_flags = f"g_eflags = (g_eflags & ~0x8D5u) | (({pointer} & 15u) == 0 ? 0x10u : 0u) |"
        if (dst.type == "reg" and dst.reg in ("al", "bl", "cl", "dl") and left == right == dst
                and f"e{dst.reg[0]}x" != pointer and src.type == "mem" and src.mem_size == 1
                and src.mem_base == pointer and not (src.mem_seg or src.mem_index or src.mem_disp)):
            parity = "0x4u" if step.mnemonic == "inc" else "4u"
            replacement = (
                f"    _fa = {_fmt_operand_read(src)};\n"
                f"    SET_LO8(e{dst.reg[0]}x, _fa);\n"
                f"    {pointer}++;\n"
                "    _fb = _fa; _fas = (int32_t)(int8_t)_fa; _fbs = _fas;\n"
                "    _cf = 0;\n"
                f"    {ptr_flags}\n"
                f"               (RECOMP_PARITY8(_fa) ? {parity} : 0u) | (_fa == 0 ? 0x40u : 0u) | (_fa & 0x80u);\n")
        elif (dst.type == "mem" and dst.mem_size == 1 and dst.mem_base == pointer
                and not (dst.mem_seg or dst.mem_index or dst.mem_disp)
                and left.type == "reg" and left.reg != pointer and right.type == "imm" and right.imm == 3):
            replacement = (
                f"    {_fmt_operand_read(dst)} = {_fmt_operand_read(src)};\n"
                f"    {pointer}++;\n"
                f"    _fa = {left.reg}; _fb = 3; _fas = (int32_t)_fa; _fbs = 3;\n"
                "    _cf = 0;\n"
                f"    const uint32_t low_bits = {left.reg} & 3u;\n"
                f"    {ptr_flags}\n"
                "               (RECOMP_PARITY8(low_bits) ? 4u : 0u) | (low_bits == 0 ? 0x40u : 0u);\n")
        else:
            continue
        yield block((access, step, test)), replacement, label(access), "    if ("


def _native_cmp_and_mapping_edits(batch, row, instructions):
    """Match flag-only helpers and scoped bindings to architectural state."""
    edits = row["edits"]
    if not edits:
        return False
    first = 0
    prefix = ""
    header = f"void {row['name']}(void)\n{{\n"
    for offset, removed, inserted, before, after in edits:
        if offset == 0 and removed == header and before == "" and inserted.startswith(header):
            prefix += inserted[len(header):]
            first += 1
            continue
        # A binding at the opening brace can use the existing newline.
        if (offset == len(header) - 1 and before == header[:-1] and not removed
                and inserted.startswith("\n") and not inserted.endswith("\n") and after.startswith("\n")):
            prefix += inserted[1:] + "\n"
            first += 1
            continue
        if offset != len(header) or before != header:
            break
        if removed:
            trace = f'    RECOMP_TRACE_ENTER("{row["name"]}", 0x{row["address"]:08X});\n'
            if (removed not in (trace, "    uint32_t ebp = 0;\n", "    int _flags = 0; /* fallback flag var */\n")
                    or not inserted.endswith(removed)):
                break
            inserted = inserted[:-len(removed)]
        prefix += inserted
        first += 1
    bindings = {name for name, declaration in _NATIVE_C_BINDINGS.items() if declaration in prefix}
    for name in bindings:
        prefix = prefix.replace(_NATIVE_C_BINDINGS[name], "", 1)
    declarations = set(_NATIVE_CMP_DECLARATION.findall(prefix))
    prefix = _NATIVE_CMP_DECLARATION.sub("", prefix)
    zero_declarations = set(_NATIVE_ZERO_CMP_DECLARATION.findall(prefix))
    if _NATIVE_ZERO_CMP_DECLARATION.sub("", prefix):
        return False
    end = len(edits)
    if bindings:
        # Memory bias is resident and the floating-point boundary already
        # addresses the current thread's canonical metadata.
        endings = []
        while end > first:
            _, removed, inserted, before, after = edits[end - 1]
            close = (removed == "" and before.endswith("\n}") or removed == "}" and before.endswith("\n"))
            if not close or after or not inserted.startswith(removed):
                break
            ending = inserted[len(removed):]
            if not _NATIVE_C_SCOPE_END.fullmatch(ending):
                break
            endings.append(ending)
            end -= 1
        suffix = "".join(reversed(endings))
        undefs = suffix.splitlines()[1:]
        if (not suffix.startswith("\n")
                or len(undefs) != len(bindings)
                or set(undefs) != {f"#undef {name}" for name in bindings}):
            return False
    operations = []
    for edit in edits[first:end]:
        _, old, new, before, _ = edit
        if not old and _NATIVE_CMP_AFTER_EBP.search(before):
            ordinary = set(_NATIVE_CMP_DECLARATION.findall(new))
            zero = set(_NATIVE_ZERO_CMP_DECLARATION.findall(new))
            remainder = _NATIVE_ZERO_CMP_DECLARATION.sub("", _NATIVE_CMP_DECLARATION.sub("", new))
            if not remainder and (ordinary or zero):
                declarations.update(ordinary)
                zero_declarations.update(zero)
                continue
        operations.append(edit)
    if not operations:
        return bool(bindings) and not (declarations or zero_declarations)
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, row["address"])
    lifter = Lifter()
    lifter.architectural_flags = True
    has_equivalences = any(
        before.endswith(("/* add source, before the write */\n", "/* sub source, before the write */\n",
                         "/* add result */\n", "/* adc inputs */\n"))
        or "/* and result */" in new or "/* or result */" in new
        or (" & 0;" in old and "_fa = 0;" in new)
        or (new in ("0", "0xFFu", "0xFFFFu", "0xFFFFFFFFu") and before.endswith("    _fa = "))
        or "*const _operand = &MEM" in new or "const uint32_t counter_address = " in new
        or (new.startswith("    _fa = ") and "_fa;" in new and "MEM" in old)
        or (" = _fa;" in new and "inc result/SF/OF; CF unchanged" in before)
        or new.startswith("    if (ecx != 0) { uint64_t _n = ")
        or "const uint32_t pending_flags = " in new or native_x64_group._SIGNED_ABS_HELPER in new
        or "/* TEST of one non-sign bit */" in new or "const uint32_t tested = _fa & _fb;" in new
        or "Packed CMP flags, low to high:" in new or "const uint32_t exponent = " in new
        or "const uint32_t bytes = 16u * 4u;" in new
        or _NATIVE_ZERO_CMP_HELPER.search(new)
        or any(f"/* {op} source, before the write */\n" in old for op in ("add", "sub"))
        or "/* rep movs" in old or "/* rep stosd */" in after
        for _, old, new, before, after in operations)
    equivalents = _native_arithmetic_equivalences(instructions, lifter) if has_equivalences else {}
    if any(any(marker in new for marker in ("scanned_word", "copied_word", "const uint32_t low_bits",
                                            "_fbs = _fas;")) for _, _, new, _, _ in operations):
        for old, new, prefix, suffix in _native_string_equivalences(instructions):
            equivalents.setdefault((old, new), set()).add((prefix, suffix))
    publications = collections.defaultdict(set)
    moved_sub = set()
    has_moved_sub = any(_NATIVE_MOV_SUB_HELPER.search(e[2]) for e in operations)
    predecessors = {ins.end_address: ins for ins in instructions} if has_moved_sub else {}
    targets = {ins.jump_target for ins in instructions} if has_moved_sub else set()
    has_sub = has_moved_sub or any(e[2].removesuffix("\n") == _NATIVE_SUB32_PUBLICATION for e in operations)
    for ins in instructions:
        if has_sub and ins.mnemonic == "sub":
            lifter.needs_cf = True
            block = lifter.lift_instruction(ins)
            *_, result, publish = block
            if result.endswith("/* sub result */") and " & 0xFFFFFFFFu;" in result:
                publications[("sub", "32", True, "    " + publish)].add(result + "\n")
                move = predecessors.get(ins.address)
                if (move and move.mnemonic == "mov" and ins.address not in targets
                        and move.operands[0].type == move.operands[1].type == ins.operands[0].type == "reg"
                        and move.operands[0].reg == ins.operands[0].reg
                        and move.operands[1].reg != ins.operands[0].reg and len(block) == 5):
                    source = move.operands[1].reg
                    if not re.fullmatch(r"e(?:ax|bx|cx|dx|si|di|bp|sp)", source):
                        continue
                    # The CMP sees exactly the pre-SUB value copied by MOV.
                    copy = lifter.lift_instruction(move)
                    indent = lambda lines: "\n".join("    " + line for line in lines)
                    revised = indent(copy + [block[0], block[2], result]) + "\n" + (
                        f"    _cf = (int)smt9_cmp32_flags({source}, _fb);\n"
                        "    g_eflags = (g_eflags & ~0x8D5u) | ((uint32_t)_cf & 0x8D5u);\n"
                        "    _cf &= 1;")
                    moved_sub.add((indent(copy + block), revised))
            continue
        if ins.mnemonic != "cmp":
            continue
        for carries in (False, True):
            lifter.needs_cf = carries
            _, operands, *publish = lifter.lift_instruction(ins)
            width = re.search(r"\((8|16|32)-bit\) \*/$", operands)[1]
            publication = "\n".join("    " + line for line in publish)
            publications[("cmp", width, carries, publication)].add(operands + "\n")
            if carries and len(publish) == 2:
                # A flags-only replacement may leave the lifter's separate
                # carry assignment in place.
                snapshot = operands + "\n    " + publish[0] + "\n"
                status = "    " + publish[1]
                publications[("cmp", width, False, status)].add(snapshot)
                if (width in ("8", "32") and ins.operands[1].type == "imm"
                        and ins.operands[1].imm == 0 and publish[0] == "_cf = 0; /* nothing borrows from zero */"):
                    publications[("cmpzero", width, True, status)].add(snapshot)
    used, used_zero = set(), set()
    for _, removed, inserted, before, after in operations:
        if any(
            (not prefix or (before and (before.endswith(prefix) or prefix.endswith(before))))
            and (not suffix or (after and (after.startswith(suffix) or suffix.startswith(after))))
            for prefix, suffix in equivalents.get((removed, inserted), ())
        ):
            zero_helper = _NATIVE_ZERO_CMP_HELPER.search(inserted)
            if zero_helper:
                used_zero.add(zero_helper[1])
            continue
        if _NATIVE_CMP_HELPER.search(inserted):
            # A recipe can include the original label and operand load in
            # the same edit. Keep that unchanged prefix in the CMP context.
            prefix = []
            for old_line, new_line in zip(removed.splitlines(keepends=True), inserted.splitlines(keepends=True)):
                if old_line != new_line or not old_line.endswith("\n"):
                    break
                prefix.append(old_line)
            common = "".join(prefix)
            before += common
            removed = removed[len(common):]
            inserted = inserted[len(common):]
        if removed.endswith("\n") != inserted.endswith("\n"):
            return False
        replacement = inserted.removesuffix("\n")
        if _NATIVE_MOV_SUB_HELPER.search(replacement):
            if (removed.removesuffix("\n"), replacement) not in moved_sub:
                return False
            used.add("32")
            continue
        if "\n" not in replacement and replacement.lstrip(" ").startswith("g_eflags = "):
            if before.endswith("\n    "):
                before = before[:-4]
            removed = "    " + removed.lstrip(" ")
            replacement = "    " + replacement.lstrip(" ")
        helper = _NATIVE_CMP_HELPER.search(replacement)
        zero_helper = _NATIVE_ZERO_CMP_HELPER.search(replacement)
        if zero_helper:
            mnemonic, width, carries = "cmpzero", zero_helper[1], True
            expected = (f"    g_eflags = (g_eflags & ~0x8D5u) | "
                        f"(smt9_cmp{width}_zero_flags(_fa) & 0x8D5u);")
            if replacement != expected:
                return False
            used_zero.add(width)
        elif helper:
            mnemonic = "cmp"
            width = helper[1]
            carries = replacement.startswith(("    _cf = ", "    {\n"))
            if not _native_cmp_replacement(width, carries, replacement):
                return False
        elif replacement == _NATIVE_SUB32_PUBLICATION:
            # Restore the pre-SUB input from its result and subtrahend modulo
            # 2^32. The helper publishes the same flags and retains local CF.
            mnemonic, width, carries = "sub", "32", True
        else:
            return False
        snapshots = publications.get((mnemonic, width, carries, removed.removesuffix("\n")), ())
        if not before or not any(snapshot.endswith(before) or before.endswith(snapshot) for snapshot in snapshots):
            return False
        if not zero_helper:
            used.add(width)
    return used <= declarations and used_zero <= zero_declarations


def _native_empty_frame_edits(batch, row, instructions):
    edits = row["edits"]
    if len(edits) != 3:
        return False
    first, ret, end = edits
    if first[2] or end[1:3] != ["\n\n    recomp_cont_leave(&_cont_frame);", ""] or end[4] != "\n}":
        return False
    if ret[1:3] != ["esp += 4; recomp_cont_leave(&_cont_frame); return;", "esp += 4; return;"]:
        return False
    address = row["address"]
    empty_frame = (
        "    RecompContFrame _cont_frame;\n"
        "    const RecompContLocal _cont_locals[] = {\n"
        '        {"_cf", &_cf, sizeof _cf},\n'
        "    };\n"
        f"    uint64_t _cont_resume = recomp_cont_enter(&_cont_frame, 0x{address:08X}u, _cont_locals, 1);\n"
        "    switch (_cont_resume) {\n"
        "    case 0: break;\n"
        "    default: recomp_cont_invalid();\n"
        "    }\n"
    )
    if first[1] != empty_frame:
        return False
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, address)
    return native_x64_group.leaf_without_resume(instructions)


def _native_empty_poll_free_frame_edits(batch, row, instructions):
    """Verify descriptor-only changes to a leaf with no scheduler edges."""
    edits = row["edits"]
    if (not hasattr(batch, "translate_single")
            or not any("RecompContLocal _cont_locals[]" in old and not new for _, old, new, _, _ in edits)):
        return False
    address = row["address"]
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, address)
    if not native_x64_group.leaf_without_poll(instructions):
        return False
    original = _recipe_body(batch.translate_single(address), row)
    header = (
        r"    RecompContFrame _cont_frame;\n"
        r"(?P<locals>    const RecompContLocal _cont_locals\[\] = \{\n"
        r"(?:        \{\"[a-z_]+\", &[a-z_]+, sizeof [a-z_]+\},\n)+    \};\n)"
        rf"    uint64_t _cont_resume = recomp_cont_enter\(&_cont_frame, 0x{address:08X}u, _cont_locals, (\d+)\);\n"
        r"    switch \(_cont_resume\) \{\n    case 0: break;\n    default: recomp_cont_invalid\(\);\n    \}\n"
    )
    match = re.search(header, original)
    if not match:
        return False
    edited = apply_project_edits(original, row)
    if edited.count(_NATIVE_MEMORY_SCOPE) == 1 and edited.endswith("}\n#undef g_xbox_mem_offset\n"):
        edited = edited.replace(_NATIVE_MEMORY_SCOPE, "", 1).removesuffix("\n#undef g_xbox_mem_offset\n")
    without_frame = original[:match.start()] + original[match.end():]
    without_frame = re.sub(r"(?m)^    recomp_cont_leave\(&_cont_frame\);\n", "", without_frame)
    without_frame = without_frame.replace("recomp_cont_leave(&_cont_frame); return;", "return;")
    empty_frame = original.replace(match["locals"], "", 1).replace(f"_cont_locals, {match[2]}", "NULL, 0", 1)
    significant = lambda text: [line for line in text.splitlines() if line.strip()]
    return significant(edited) in (significant(without_frame), significant(empty_frame))


_FPU_CACHE_LOCAL = re.compile(r"\b_block_([0-9A-F]{8})_")


def _native_uncached_block_changes(original, projected):
    """Recover edits bundled into C-local removal using the re-lifted body."""
    source = [line for line in original.splitlines(keepends=True) if line.strip()]
    target = [line for line in projected.splitlines(keepends=True) if line.strip()]
    if source == target:
        return []
    changes = []
    for tag, first, end, inserted, stop in SequenceMatcher(None, source, target, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        before = "".join(source[max(0, first - 3):first])
        after = "".join(source[end:end + 3])
        changes.append([0, "".join(source[first:end]), "".join(target[inserted:stop]), before, after])
    return changes


def _native_uncached_fpu_edits(batch, row, instructions=None, *, cache_only=False):
    cache_edits, arithmetic_edits = [], []
    blocks = set()
    for edit in row["edits"]:
        matches = _FPU_CACHE_LOCAL.findall(edit[1] + edit[2])
        if matches:
            cache_edits.append(edit)
            blocks.update(int(block, 16) for block in matches)
        else:
            arithmetic_edits.append(edit)
    if not blocks or (cache_only and arithmetic_edits) or not hasattr(batch, "translate_single"):
        return False
    # Re-lift the original with only those blocks uncached. Bind the other
    # edits to that verified text, since a neighboring cached register may
    # have been restored to its architectural spelling.
    if not hasattr(batch, "_native_uncached_fpu_proofs"):
        batch._native_uncached_fpu_proofs = {}
    proofs = batch._native_uncached_fpu_proofs
    address = row["address"]
    key = (address, cache_only, tuple(tuple(edit) for edit in row["edits"]))
    if key not in proofs:
        original = _recipe_body(batch.translate_single(address), row)
        uncached = _recipe_body(batch.translator.translate_function(
            address, batch.func_db[address], uncached_fpu_blocks=blocks), row)
        edited = apply_project_edits(original, {**row, "edits": cache_edits})
        bundled = _native_uncached_block_changes(uncached, edited)
        if bundled and (cache_only or not _native_cmp_and_mapping_edits(batch, {**row, "edits": bundled}, instructions)):
            proofs[key] = False
        else:
            apply_project_edits(original, row)
            reattached = []
            shift = 0
            for edit in row["edits"]:
                offset, old, new, before, after = edit
                if edit in cache_edits:
                    shift += len(new) - len(old)
                    continue
                offset += shift
                end = offset + len(old)
                if edited[offset:end] != old:
                    break
                reattached.append([offset, old, new, edited[max(0, offset - len(before)):offset],
                                   edited[end:end + len(after)]])
            compatible = len(reattached) == len(arithmetic_edits)
            arithmetic = {**row, "edits": reattached}
            if compatible and reattached and address == native_x64_group.FRAME_MOTION_ENTRY:
                native = native_x64_group.frame_motion_source(edited, instructions if instructions is not None
                                                             else native_x64_group._decode_function(batch, address))
                compatible = native == apply_project_edits(edited, arithmetic)
            elif compatible and reattached:
                compatible = _native_cmp_and_mapping_edits(batch, arithmetic, instructions)
            proofs[key] = compatible
    return proofs[key]


def _native_register_scope_edits(batch, row, instructions):
    """Validate a C-only register scope around a straight-line native span."""
    if len(row["edits"]) != 1:
        return False
    _, old, new, before, after = row["edits"][0]
    prefix = "\n    {\n        uint32_t _native_eax=eax, _native_ecx=ecx, _native_edx=edx, _native_eflags=g_eflags;\n"
    if not new.startswith(prefix):
        return False
    locals_by_register = {"eax": "_native_eax", "ecx": "_native_ecx", "edx": "_native_edx", "g_eflags": "_native_eflags"}
    localized = re.sub(r"\b(eax|ecx|edx|g_eflags)\b", lambda token: locals_by_register[token[0]], old)
    publication = "\n        eax=_native_eax; ecx=_native_ecx; edx=_native_edx; g_eflags=_native_eflags;\n    }\n"
    if new != prefix + localized + publication:
        return False
    block = re.search(r"\nloc_([0-9A-F]{8}): ;\Z", before)
    if not block or not after.startswith("    POP32(esp, esi);\n"):
        return False
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, row["address"])
    first = int(block[1], 16)
    by_pc = {ins.address: ins for ins in instructions}
    original = _recipe_body(batch.translate_single(row["address"]), row)
    targets = {ins.jump_target for ins in instructions}
    for ins in instructions:
        if ins.mnemonic == "jmp" and ins.jump_target is None:
            try:
                targets.update(native_x64_group._computed_jump_arms(ins, original))
            except ValueError:
                return False
    span = []
    pc = first
    while (ins := by_pc.get(pc)) and ins.mnemonic in {"mov", "and", "or", "xor", "shl", "shr"}:
        if ((pc != first and pc in targets)
                or any(arg.type not in ("reg", "imm") or
                       (arg.type == "reg" and arg.reg not in native_x64_group._NATIVE_REGISTERS)
                       for arg in ins.operands)):
            return False
        span.append(ins)
        pc = ins.end_address
    if not span or not ins or ins.bytes_hex != "5e":
        return False
    # Validate that the recipe covers precisely this span, including the
    # C lifter's existing decisions about which flag values it publishes.
    apply_project_edits(original, row)
    return original.count(before + old + after) == 1


_NATIVE_BLOCK_REGISTER = r"e(?:ax|cx|dx|bx|si|di|sp|bp)"
_NATIVE_BLOCK_ALIAS = rf"_block_([0-9A-F]{{8}})_({_NATIVE_BLOCK_REGISTER})"
_NATIVE_BLOCK_ALIAS_TOKEN = re.compile(rf"\b{_NATIVE_BLOCK_ALIAS}\b")
_NATIVE_BLOCK_DECLARATION = re.compile(rf"    uint32_t {_NATIVE_BLOCK_ALIAS} = ({_NATIVE_BLOCK_REGISTER});")
_NATIVE_BLOCK_COPY = re.compile(rf"({_NATIVE_BLOCK_REGISTER}) = {_NATIVE_BLOCK_ALIAS};")
_NATIVE_BLOCK_COPIES = re.compile(rf"    (?:{_NATIVE_BLOCK_COPY.pattern} ?)+")
_NATIVE_BLOCK_LABEL = re.compile(r"(?m)^loc_([0-9A-F]{8}): ;\n")
_NATIVE_BLOCK_EXIT = re.compile(r"\b(?:goto|return|recomp_cont_\w+|RECOMP_\w*CALL|guest_cpu_yield)\b")


def _native_block_publications(line):
    if not _NATIVE_BLOCK_COPIES.fullmatch(line):
        return ()
    moves = _NATIVE_BLOCK_COPY.findall(line)
    return moves if all(register == source for register, _, source in moves) else ()


def _native_block_registers(body):
    """Check that each C alias belongs to one entry, with a writeback before exit."""
    labels = list(_NATIVE_BLOCK_LABEL.finditer(body))
    end = len(body)
    seen = set()
    for label in reversed(labels):
        section = body[label.end():end]
        end = label.start()
        references = set(_NATIVE_BLOCK_ALIAS_TOKEN.findall(section))
        if not references:
            continue
        declared, published = {}, {}
        lines = section.splitlines()
        for i, line in enumerate(lines):
            if binding := _NATIVE_BLOCK_DECLARATION.fullmatch(line):
                pc, register, source = binding.groups()
                if pc != label[1] or register != source or register in declared or i != len(declared):
                    return False
                declared[register] = i
            for register, pc, _ in _native_block_publications(line):
                if pc != label[1] or register not in declared or register in published:
                    return False
                published[register] = i
        names = {(label[1], register) for register in declared}
        if references != names or declared.keys() != published.keys() or seen & names:
            return False
        for register, first in declared.items():
            last = published[register]
            contents = "\n".join(lines[first + 1:last])
            canonical = rf"\b{register}\b"
            alias = f"_block_{label[1]}_{register}"
            if (not re.search(rf"\b{alias}\b", contents) or re.search(canonical, contents)
                    or _NATIVE_BLOCK_EXIT.search(contents)
                    or any(alias in line for line in (*lines[:first], *lines[last + 1:]))):
                return False
        seen.update(names)
    return bool(seen) and not _NATIVE_BLOCK_ALIAS_TOKEN.search(body[:end])


def _remove_native_block_aliases(source):
    lines = (line for line in source.splitlines(keepends=True)
             if not _NATIVE_BLOCK_DECLARATION.fullmatch(line.removesuffix("\n"))
             and not _native_block_publications(line.removesuffix("\n")))
    return _NATIVE_BLOCK_ALIAS_TOKEN.sub(r"\2", "".join(lines))


def _native_adjacent_status_edits(original, edits, instructions):
    """Verify register-only flag producers at the actual source and x86 boundary."""
    if any(ins.is_branch and ins.jump_target is None for ins in instructions):
        return set()
    targets = {ins.jump_target for ins in instructions}
    by_pc = {ins.address: ins for ins in instructions}
    predecessor = {ins.end_address: ins for ins in instructions}
    lifter = Lifter()
    lifter.needs_cf = lifter.architectural_flags = True
    accepted = set()
    labels = list(_NATIVE_BLOCK_LABEL.finditer(original))

    def source(ins):
        return "".join("    " + line + "\n" for line in lifter.lift_instruction(ins))

    def zero_cmp(start):
        zero = by_pc.get(start)
        if not zero or zero.mnemonic != "xor":
            return None
        compare = by_pc.get(zero.end_address)
        if (compare and compare.address not in targets and _native_cmp_after_register_clear(compare, zero)
                and compare.operands[0].type == "reg"):
            return zero, compare
        return None

    zero_publication = ("    g_eflags = (g_eflags & ~0x8D5u) | "
                        "(smt9_cmp32_zero_flags(_fa) & 0x8D5u);")
    for index, (offset, old, new, _, _) in enumerate(edits):
        if new == zero_publication:
            label = next((label for label in reversed(labels) if label.end() <= offset), None)
            if label is None or not (pair := zero_cmp(int(label[1], 16))):
                continue
            zero, compare = pair
            zero_source = source(zero)
            # The original lifter may omit XOR's publication before the CMP.
            evaluated = source(compare).removesuffix("\n")
            publication = "\n".join(evaluated.splitlines()[-2:])
            actual = original[label.end():offset + len(old)]
            if old == publication and actual in (
                    zero_source + evaluated, zero_source.rsplit("\n", 2)[0] + "\n" + evaluated):
                accepted.add(index)
            continue
        if not (label := _NATIVE_BLOCK_LABEL.match(original, offset + len(old))):
            continue
        following = by_pc.get(int(label[1], 16))
        if not following or not (prior := predecessor.get(following.address)) or prior.mnemonic != "and":
            continue
        dst, src = prior.operands
        if dst.type != "reg" or src.type != "imm":
            continue
        lines = source(prior).splitlines(keepends=True)
        if len(lines) != 4 or old != "".join(lines) + "\n" or new != lines[1] + "\n":
            continue
        # Register TEST writes the same five arithmetic flags as AND and
        # neither publishes AF in C. XOR followed by CMP also replaces AF.
        if ((following.mnemonic == "test" and all(arg.type == "reg" and arg.reg == dst.reg
                                                   for arg in following.operands))
                or (pair := zero_cmp(following.address)) and pair[1].operands[0].reg == dst.reg):
            accepted.add(index)
    return accepted


def _native_block_register_edits(batch, row, instructions):
    if not any(_NATIVE_BLOCK_ALIAS_TOKEN.search(new) for _, _, new, _, _ in row["edits"]):
        return False
    if not hasattr(batch, "translate_single"):
        return False
    original = _recipe_body(batch.translate_single(row["address"]), row)
    edited = apply_project_edits(original, row)
    if _NATIVE_BLOCK_ALIAS_TOKEN.search(original) or not _native_block_registers(edited):
        return False
    normalized = []
    for offset, old, new, before, after in row["edits"]:
        new = _remove_native_block_aliases(new)
        if old != new:
            normalized.append([offset, old, new, before, after])
    if apply_project_edits(original, {**row, "edits": normalized}) != _remove_native_block_aliases(edited):
        return False
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, row["address"])
    status = _native_adjacent_status_edits(original, normalized, instructions)
    edits = [edit for i, edit in enumerate(normalized) if i not in status]
    return not edits or _native_cmp_and_mapping_edits(batch, {**row, "edits": edits}, instructions)


def _native_triangle_register_edits(row):
    # The C scope keeps these values local until the call arguments are ready.
    # The original Win64 instruction span already keeps the same registers live.
    registers = ("eax", "ebx", "ecx", "edx", "esp")
    aliases = {reg: f"_triangle_{reg}" for reg in registers}
    operands = re.compile(r"\b(?:eax|ebx|ecx|edx|esp)\b")
    prefix = "    { uint32_t " + ", ".join(f"{aliases[reg]} = {reg}" for reg in registers) + ";\n"
    suffix = "    " + " ".join(f"{reg} = {aliases[reg]};" for reg in registers) + " }\n"
    return {index for index, (_, old, new, _, _) in enumerate(row["edits"])
            if new.startswith(prefix) and new == prefix + operands.sub(lambda reg: aliases[reg[0]], old) + suffix}


# The C helpers replace these ordered instruction spans. Verify only that
# span against the original lift and compare the rest of the body verbatim.
_NATIVE_SSE_HELPER_EDITS = (
    (
        "    {p}xmm2 = XMM_SUB({p}xmm2, {p}xmm1); /* subps */\n",
        "    MEMF({p}eax) = {p}xmm0.f[0]; /* movss */",
        "0b636676833e857da0b8c4bb65b0d96f021068afe0950c8ca3ad105f9ec6214c",
        "    extern __declspec(noalias) uint32_t smt9_lerp_rows("
        "const RecompXmm *, RecompXmm *, const float *, const volatile uint32_t *, RecompXmm *);\n"
        "    {p}eax = smt9_lerp_rows(&{p}xmm1, &{p}xmm2, &MEMF({p}esp + 0x10),\n"
        "        &MEM32({p}esp + 4), &{p}xmm0);\n",
    ),
    (
        "    {p}xmm2 = XMM_MEM({p}eax); /* movaps */\n",
        "    XMM_STORE({p}ecx, {p}xmm2); /* movaps */",
        "64a8acd6ee8059b0dd057e0a05217c4dec85389fb533d7813e642ff828d5b60b",
        "    extern uint32_t smt9_matrix_rows(const void *, const void *, const volatile uint32_t *, RecompXmm *);\n"
        "    RecompXmm _native_rows[6];\n"
        "    {p}ecx = smt9_matrix_rows((const void *)XBOX_PTR({p}eax),\n"
        "        (const void *)XBOX_PTR({p}ecx), &MEM32({p}esp + 4), _native_rows);\n"
        + "".join(f"    {{p}}xmm{lane} = _native_rows[{lane}];\n" for lane in range(6)),
    ),
    (
        "    {p}xmm2 = XMM_SCALAR(MEMF({p}eax)); /* movss */\n",
        "    XMM_STORE({p}eax, {p}xmm2); /* movups */",
        "6e546d64d3d360cf2e3cccbfecea00fb0f21e52263fe906cd9f289575e3243cd",
        native_x64_group.POINT_ROWS_LEAF_REPLACEMENT,
    ),
    (
        "    {p}xmm0 = XMM_MEM({p}ecx); /* movaps */\n",
        "    XMM_STORE_LOW({p}eax, {p}xmm0); /* movlps */",
        "aca85397d430a7aec06314a6bf1c9a29a1446c0f6070245a2be20ac32175ba91",
        native_x64_group.MATRIX_TRANSPOSE_REPLACEMENT,
    ),
)


def _native_sse_helper_edit_matches(source, edited, prefix):
    for start, end, expected, replacement in _NATIVE_SSE_HELPER_EDITS:
        start, end = start.format(p=prefix), end.format(p=prefix)
        first = source.find(start)
        if first < 0:
            continue
        last = source.find(end, first + len(start))
        if last < 0:
            continue
        span = source[first:last].replace(prefix, "") if prefix else source[first:last]
        if (sha256(span.encode()).hexdigest() == expected
                and edited == source[:first] + replacement.format(p=prefix) + source[last:]):
            return True
    return False


def _native_sse_edits(batch, row):
    if not any("_leaf_" in old for _, old, _, _, _ in row["edits"]) or not hasattr(batch, "translate_single"):
        return False
    # Use the lifter's existing decisions to account for C-local aliases.
    # The native code keeps the same instructions and guest memory operands.
    if not hasattr(batch, "_native_sse_proofs"):
        batch._native_sse_proofs = {}
    proofs = batch._native_sse_proofs
    address = row["address"]
    key = (address, tuple(tuple(edit) for edit in row["edits"]))
    if key not in proofs:
        original = _recipe_body(batch.translate_single(address), row)
        edited = apply_project_edits(original, row)
        header = f"void {row['name']}(void)\n{{\n"
        if edited.startswith(header + _NATIVE_MEMORY_SCOPE) and edited.endswith("}\n#undef g_xbox_mem_offset\n"):
            edited = header + edited[len(header + _NATIVE_MEMORY_SCOPE):-len("\n#undef g_xbox_mem_offset\n")]
        prefix = "_leaf_" if "_leaf_" in edited else ""
        source = original
        if not prefix:
            uncached = batch.translator.translate_function(address, batch.func_db[address], uncached_sse_leaf=True)
            source = _recipe_body(uncached, row)
        proofs[key] = "_leaf_" in original and (
            edited == source or _native_sse_helper_edit_matches(source, edited, prefix)
        )
    return proofs[key]


def _native_discarded_tail_edits(batch, row, instructions):
    edits = row["edits"]
    if len(edits) != 2:
        return False
    _, case, removed, _, _ = edits[0]
    _, tail, replacement, before, after = edits[1]
    end_case = re.fullmatch(r"    case 0x3([0-9A-F]{8})ULL: goto cont_tail_\1;\n", case)
    if removed or not end_case:
        return False
    address = int(end_case[1], 16)
    label = f"{address:08X}"
    ret = "    esp += 4; recomp_cont_leave(&_cont_frame); return; /* ret */\n"
    expected = (f"    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{label}ULL);\n"
                f"cont_tail_{label}: ;\n"
                f"    sub_{label}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{label} */\n")
    unlabelled = re.sub(r"/\*[^*]*\*/", "", replacement[:-len(ret)])
    statements = [line.strip() for line in unlabelled.split(";") if line.strip()]
    if (tail != expected or not before.endswith(ret + "\n")
            or after != "\n    recomp_cont_leave(&_cont_frame);\n}"
            or not replacement.endswith(ret) or not all(
                re.fullmatch(r"(?:(?:_cf|_fa|_fb|_fas|eax) = [^{}#]+|eax--|SET_LO8\([^:{}#]+\))", line)
                for line in statements)):
        return False
    if address != batch.func_db[row["address"]]["end"]:
        return False
    if instructions is None:
        instructions = native_x64_group._decode_function(batch, row["address"])
    if not instructions:
        return False
    last = instructions[-1]
    selected = {ins.address for ins in instructions}
    # The reachable region ends in a backward jump. The gap after it is
    # decoded only by the old linear C lift and cannot create a tail frame.
    return (last.mnemonic == "jmp" and last.jump_target in selected and last.jump_target < last.address
            and last.end_address < address and all(ins.end_address <= last.end_address for ins in instructions))


def _native_recovered_cfg_edits(batch, row):
    """Check that the existing edits are exactly the reachable original lift."""
    start = row["address"]
    info = getattr(batch, "func_db", {}).get(start, {})
    if info.get("detection_method") != "accepted_native_consumer":
        return False
    if start in batch.translator._recovered_cfg or row["name"] in model_continuation.FUNCTIONS:
        return False
    if not hasattr(batch, "_native_cfg_edit_proofs"):
        batch._native_cfg_edit_proofs = {}
    proofs = batch._native_cfg_edit_proofs
    key = (start, tuple(tuple(edit) for edit in row["edits"]))
    if key not in proofs:
        instructions = native_x64_group._decode_function(batch, start)
        proofs[key] = None
        if not any(ins.is_branch and ins.jump_target is None for ins in instructions):
            source = _native_alias_source(batch, {**row, "edits": []}, instructions, recipe_only=True)
            original = _recipe_body(batch.translate_single(start), row)
            edited = apply_project_edits(original, row)
            proofs[key] = (() if source == edited else
                           native_x64_group.archived_forward_polls(original, edited, source, instructions))
    return proofs[key] is not None


def _native_battle_camera_recipe(row, instructions):
    normalized = native_x64_group.battle_camera_cache_edits(row, instructions)
    if normalized is None:
        return None
    lifter = Lifter()
    lifter.architectural_flags = True
    clears = tuple(ins for ins in instructions
                   if native_x64_group.constant_memory_logic_result(ins) == "0" and ins.operands[0].mem_size == 4)
    equivalents = _native_arithmetic_equivalences(clears, lifter)
    # The camera recipe has an AND rewrite inside a larger x87 cache edit.
    # Restore the original C spelling only for proven integer operations.
    edits = []
    for offset, old, new, before, after in normalized["edits"]:
        uncached_old = _NATIVE_BLOCK_ALIAS_TOKEN.sub(r"\2", old)
        for (original, revised), contexts in equivalents.items():
            if ("/* and result */" not in original or uncached_old.count(original) != 1
                    or new.count(revised) != 1):
                continue
            left, right = uncached_old.split(original, 1)
            if any((before + left).endswith(prefix) and (right + after).startswith(suffix)
                   for prefix, suffix in contexts):
                new = new.replace(revised, original, 1)
        if old != new:
            edits.append([offset, old, new, before, after])
    return {**normalized, "edits": edits}


def _native_material_path_edits(row, instructions):
    """Check optional C fast paths against the ordered native material stores."""
    edits = {}
    for index, (_, old, new, before, after) in enumerate(row["edits"]):
        entry = re.search(r"loc_([0-9A-F]{8}): ;\n$", before)
        end = re.search(r"        goto loc_([0-9A-F]{8});\n    }\n$", new)
        if old or not entry or not end or not after.startswith(f"    cpu_resume_{entry[1]}: ;\n"):
            continue
        start, finish = (int(match[1], 16) for match in (entry, end))
        edits[index] = (start, finish, new)
    for index, (start, finish, new) in edits.items():
        # The fast paths replace loads of two frame locals and keep each of
        # the seven individual destination writes. The native stream keeps
        # the precise original fault PCs, including reads of those locals.
        color = new.startswith("    { /* Fresh color path; original instruction resumes remain below. */\n")
        original = []
        for ins in instructions:
            if start <= ins.address < finish:
                original.append(ins)
                if ins.is_branch:
                    break
        if (not original or original[0].address != start or
                (original[-1].jump_target if color else original[-1].end_address) != finish):
            continue
        description = ("Fresh color path; original instruction resumes remain below." if color
                       else "Fresh white path; keep every original ordered volatile write.")
        source = [f"    {{ /* {description} */", "        const uint32_t _material_record = MEM32(ebp + -8);"]
        expected = []
        if color:
            source.append("        const uint32_t _material_palette = MEM32(ebp + -12);")
        for slot in range(7):
            target = 0x14 + slot * 4
            if color:
                palette_offset = 4 * (slot % 4)
                palette = "ecx" if not palette_offset else f"ecx + 0x{palette_offset:x}"
                source.extend((f"        eax = _material_record; ecx = _material_palette; edx = MEM32({palette});",
                               f"        MEM32(eax + 0x{target:x}) = edx;"))
                read = "8b11" if not palette_offset else f"8b51{palette_offset:02x}"
                expected.extend(("8b45f8", "8b4df4", read, f"8950{target:02x}"))
            else:
                reg = slot % 3
                name = ("eax", "ecx", "edx")[reg]
                source.append(f"        {name} = _material_record; MEM32({name} + 0x{target:x}) = 0x3F800000u;")
                expected.extend((f"8b{0x45 + reg * 8:02x}f8", f"c7{0x40 + reg:02x}{target:02x}0000803f"))
        source.extend((f"        goto loc_{finish:08X};", "    }", ""))
        if color:
            branch = original.pop()
            if not original or branch.mnemonic != "jmp" or branch.address != original[-1].end_address:
                continue
        if ([ins.bytes_hex for ins in original] == expected and "\n".join(source) == new
                and all(a.end_address == b.address for a, b in zip(original, original[1:]))):
            yield index


def _native_divide_result_edits(row, instructions):
    divides = {ins.address: ins.operands[0].reg for ins in instructions
               if ins.mnemonic == "idiv" and ins.operands[0].type == "reg"
               and ins.operands[0].reg in native_x64_group._FORWARD_REGS}
    if not divides:
        return set()
    # Native IDIV provides both outputs in one instruction. The C quotient
    # is formed in the same guarded signed division before either remainder
    # spelling, and the overflow check remains at the same boundary.
    accepted = {i for i, (_, old, new, before, after) in enumerate(row["edits"])
                if old == "_remainder=_dividend%_divisor;" and new == "_remainder=_dividend-_quotient*_divisor;"
                and before.endswith("if(!_fault) { _quotient=_dividend/_divisor; ")
                and after.startswith(" _fault=(_quotient<INT32_MIN || _quotient>INT32_MAX); }")}
    guarded = (
        "    int _fault=(!_divisor || (_dividend==INT64_MIN && _divisor==-1));\n"
        "    int64_t _quotient=0,_remainder=0;\n"
        "    if(!_fault) { _quotient=_dividend/_divisor; _remainder=_dividend%_divisor; "
        "_fault=(_quotient<INT32_MIN || _quotient>INT32_MAX); }\n"
    )
    intrinsic = (
        "    uint64_t _dividend_magnitude=(uint64_t)_dividend;\n"
        "    if(_dividend<0) _dividend_magnitude=0-_dividend_magnitude;\n"
        "    uint64_t _divisor_magnitude=(uint64_t)_divisor;\n"
        "    if(_divisor<0) _divisor_magnitude=0-_divisor_magnitude;\n"
        "    uint64_t _quotient_limit=((_dividend<0)!=(_divisor<0))?UINT64_C(0x80000001):UINT64_C(0x80000000);\n"
        "    int _fault=(!_divisor || _dividend_magnitude>=_divisor_magnitude*_quotient_limit);\n"
        "    int64_t _quotient=0,_remainder=0;\n"
        "    if(!_fault) { int _remainder32; _quotient=_div64(_dividend,(int)_divisor,&_remainder32); "
        "_remainder=_remainder32; }\n"
    )
    # A negative quotient can reach -2^31 while a nonnegative quotient can
    # reach only 2^31-1. Both checks lead to the same original #DE handling.
    matched = set()
    for i, (_, old, new, before, after) in enumerate(row["edits"]):
        if old != guarded or new != intrinsic:
            continue
        prefix = re.match(r"    if\(_fault\) \{\n    _cont_fault_code_([0-9A-F]{8})=0xC0000094u;", after)
        if not prefix:
            continue
        register = divides.get(int(prefix[1], 16))
        if register and before.endswith(
                "    { int64_t _dividend=(int64_t)(((uint64_t)edx<<32)|eax);\n"
                f"    int64_t _divisor=(int32_t)({register});\n"):
            matched.add(i)
    if matched:
        declaration = "    extern int __cdecl _div64(__int64, int, int *);\n"
        accepted.update(i for i, (_, old, new, _, _) in enumerate(row["edits"])
                        if not old and new == declaration)
        accepted.update(matched)
    return accepted


def _native_cpp_catch_edits(batch, row, instructions):
    if not native_x64_group.native_cpp_catch_return(instructions):
        return False
    original = _recipe_body(batch.translate_single(row["address"]), row)
    edited = apply_project_edits(original, row)
    entry = f"loc_{row['address']:08X}: ;\n"
    ret = "    esp += 4; recomp_cont_leave(&_cont_frame); return; /* ret */\n"

    def entry_prefix(body):
        setup, entry_marker, catch_body = body.partition(entry)
        active_body, return_marker, _ = catch_body.partition(ret)
        if not entry_marker or not return_marker:
            return None
        # Saved dispatch entries and x87 macros belong to code the old linear
        # lift listed after the leaf return. They cannot alter the catch path.
        setup = re.sub(r"(?m)^    case 0x[0-9A-F]+ULL: .*;\n", "", setup)
        setup = re.sub(
            r"(?m)^    #define fp_(?:push|pop|top|st|st1)\([^\n]*?"
            r"(?:\\\n[^\n]*?)*(?<!\\)\n", "", setup)
        return setup, active_body

    source_prefix = entry_prefix(original)
    return source_prefix is not None and source_prefix == entry_prefix(edited)


def _reviewed_native_edits(batch, row, instructions=None):
    """Recognize project edits implemented by the native operand or instruction lowering."""
    if row["name"] == sound_lookup.FUNCTION:
        # The edits move TEST flags to the negative exit. The native
        # scan verifies the complete edited continuation before emission.
        return "".join(i.bytes_hex for i in instructions or ()) == sound_lookup.INSTRUCTIONS
    tail = native_x64_group.native_joined_tail(batch, row)
    if tail and all(ins in (instructions or ()) for ins in tail):
        return True
    if _native_cpp_catch_edits(batch, row, instructions):
        return True
    if row["name"] == "sub_002A695C":
        # The measured C and assembly edits keep the original operation and
        # recovery boundaries. Check both inputs to their existing contract.
        edits = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
        if sha256(edits).hexdigest() != "50cd1f0678717b53579df9fe48cb44e44082e62ed91e49d902f03b0b257b848d":
            return False
        entry = row["address"]
        raw = batch.translator._read_func_bytes(entry, batch.func_db[entry]["end"])
        return sha256(raw).hexdigest() == "d6f2df3a686fb964aa9e4e23a3c9c7b76dfa60bbdf04bbb6e486a2a71d761d5e"
    if (native_x64_group.windows_cache_project_edits(row) or
            native_x64_group.frame_pacing_project_edits(row) or
            native_x64_group.native_constant_packet_words(batch, row, instructions) or
            native_x64_group.native_queue_packet_edits(batch, row, instructions) or
            native_x64_group.pose_key_project_edits(batch, row, instructions) or
            native_x64_group.strlen_scan_project_edits(row) or
            native_x64_group.font_upload_project_edits(row) or
            native_x64_group.record_shortcut_project_edits(batch, row, instructions) or
            native_x64_group.lzs_project_edits(batch, row, instructions)):
        return True
    recipe_edits = row["edits"]
    edits = [edit for edit in recipe_edits
             if edit[1] == edit[2] or edit[1] != native_x64_group.continuation_site_spelling(edit[2])]
    if len(edits) != len(recipe_edits):
        if not edits:
            return True
        row = {**row, "edits": edits}
    address = row["address"]
    if (instructions is None and address in (movie_frame.EOF_OWNER, native_x64_group.MATRIX_REUSE_ENTRY,
                                            native_x64_group.BATTLE_CAMERA_ENTRY, movie_frame.BACKGROUND_OWNER,
                                            native_x64_group.DISC_ANCHOR_ENTRY)):
        instructions = native_x64_group._decode_function(batch, address)
    if address == movie_frame.BACKGROUND_OWNER and movie_frame.background_targets(row, instructions):
        return True
    if address == native_x64_group.BATTLE_CAMERA_ENTRY:
        normalized = _native_battle_camera_recipe(row, instructions)
        if normalized is not None:
            row = normalized
            edits = row["edits"]
            if not edits:
                return True
    replacements = (native_x64_group.native_font_class_edits(batch, row).keys() |
                    native_x64_group.native_call_redirects(row, instructions or ()).keys() |
                    native_x64_group.native_retry_exit_edits(row, instructions or ()).keys() |
                    set(native_x64_group.native_window_transition_edits(row, instructions or ())) |
                    set(native_x64_group.native_disc_anchor_edits(row, instructions or ())) |
                    native_x64_group.scaled_store_edit_indexes(row, instructions or ()) |
                    native_x64_group.native_stack_read_edits(batch, row).keys() |
                    native_x64_group.native_object_output_edits(batch, row).keys() |
                    native_x64_group.native_forwarded_read_edits(batch, row).keys() |
                    native_x64_group.native_packet_word_edits(batch, row).keys() |
                    movie_frame.eof_edit_indexes(row, instructions or ()) |
                    native_x64_group.exception_tail_edits(row, instructions or ()) |
                    _native_divide_result_edits(row, instructions or ()) |
                    _native_triangle_register_edits(row) |
                    set(_native_material_path_edits(row, instructions or ())) |
                    native_x64_group.matrix_reuse_edit_indexes(row, instructions or ()) |
                    native_x64_group.native_point_rows_edits(batch, row))
    if replacements:
        edits = [edit for i, edit in enumerate(edits) if i not in replacements]
        if not edits:
            return True
        row = {**row, "edits": edits}
    if (native_x64_group.native_condition_project_edits(batch, row) or
            native_x64_group.nv2a_project_edits(row["edits"]) or
            native_x64_group.apu_project_edits(row["edits"]) or
            _native_cmp_and_mapping_edits(batch, row, instructions) or
            _native_discarded_tail_edits(batch, row, instructions) or
            _native_empty_frame_edits(batch, row, instructions) or
            _native_empty_poll_free_frame_edits(batch, row, instructions) or
            _native_uncached_fpu_edits(batch, row, instructions) or
            _native_register_scope_edits(batch, row, instructions) or
            _native_block_register_edits(batch, row, instructions) or
            _native_sse_edits(batch, row) or
            _native_recovered_cfg_edits(batch, row)):
        return True

    # The original byte compares and polls implement the accepted strcmp edits.
    if row["address"] != 0x239D30:
        return False
    edits = json.dumps(recipe_edits, ensure_ascii=False, separators=(",", ":")).encode()
    if sha256(edits).hexdigest() != "7ed6946d6361f6379375fe14c9bc3495dc8b8cb0ec792b41dc3c157e57c324a6":
        return False
    start = row["address"]
    raw = batch.translator._read_func_bytes(start, batch.func_db[start]["end"])
    return sha256(raw).hexdigest() == "b88e392a72effabe7a1bc73017ee600186707911d4eda5691e692edb744e0c9c"


def _native_call_argument_hooks():
    hooks = {
        int(target, 16): None for target in re.findall(
            r"\bRECOMP_CALL_ARGUMENT_TARGET\d*=(0x[0-9A-Fa-f]+)u\b",
            (ROOT/'game/CMakeLists.txt').read_text(encoding='utf-8'))
    }
    runtime_source = (ROOT/'game/src/recomp_manual.c').read_text(encoding='utf-8')
    for name, address in re.findall(
            r"^#define SMT9_CALL_ARGUMENT_RETURN_([0-9A-Fa-f]{8}) (0x[0-9A-Fa-f]+)u$",
            runtime_source, re.MULTILINE):
        target = int(name, 16)
        if target not in hooks or hooks[target] is not None:
            raise ValueError(f"Invalid native argument return declaration for {target:#010x}")
        hooks[target] = int(address, 16)
    return hooks


def _native_runtime_entries(recipe, roots):
    protected = set(recipe['manual_protected'])
    selected = roots - protected
    dispatch = {int(address, 16): name for address, name in recipe['dispatch']}
    return {row['address'] for row in recipe['functions'] if row['address'] in selected
            and dispatch.get(row['address']) == row['name']}


# These regions have existing per-site review of their generated edits.
# In particular, the internal calls to 220ED1 do not push EE7A2.
_REVIEWED_NATIVE_REGIONS = {
    0xEEBB0: {0xEEBB0, 0xED950},
    0x16A40: {0x16A40, 0x220ED1},
}


def _native_direct_services(recipe, roots=()):
    # Selected roots have their own native entries in the dispatch table.
    functions = {row["address"]: row.get("name") for row in recipe["functions"]}
    services = {}
    for name in (sound_lookup.FUNCTION, street_native_c.GRID_ENTRY):
        address = int(name.removeprefix("sub_"), 16)
        if address in roots:
            continue
        if functions.get(address) != name:
            continue
        if address not in _native_runtime_entries(recipe, {address}):
            raise ValueError(f"The existing native service {name} is missing its original title entry")
        services[address] = name
    return services


def _native_plan(batch, recipe, roots, indirect=None, kernel_imports=None, indirect_cells=None,
                 *, runtime_dispatch=False, exception_roots=None, callback_roots=None,
                 imported_instructions=None):
    functions = {row['address']: row for row in recipe['functions']}
    selected = (roots,) if isinstance(roots, int) else roots
    decoded = native_x64_group.discover(batch, roots, functions, indirect, kernel_imports, indirect_cells,
                                        runtime_dispatch=runtime_dispatch, exception_roots=exception_roots,
                                        callback_roots=callback_roots, imported_instructions=imported_instructions,
                                        direct_services=_native_direct_services(recipe, selected),
                                        address_taken_entries=_native_runtime_entries(recipe, set(functions))
                                        if callback_roots is not None else ())
    reviewed = _REVIEWED_NATIVE_REGIONS.get(roots) if isinstance(roots, int) else None
    if reviewed is not None:
        if reviewed != decoded.keys():
            raise ValueError(f"Reviewed native region changed at {roots:#x}")
    else:
        protected = set(recipe['manual_protected'])
        issues = []
        for address, instructions in decoded.items():
            entry = functions[address]
            # Discovery checks the exact image and edit script before projecting the street root.
            if address in protected or (entry['edits'] and address != street_native_c.GRID_OWNER
                                        and not _reviewed_native_edits(batch, entry, instructions)):
                issues.append(f"Native region needs project edit review at {address:#x}")
        if issues:
            raise ValueError("\n".join(issues))
    return decoded, reviewed is not None


def _recipe_body(generated, row):
    if not generated:
        raise RuntimeError('The existing lifter did not emit '+row['name'])
    definition = re.search(r'^void \w+\(void\)\n\{',generated,re.M)
    if definition is None:
        raise ValueError('Generated definition not found: '+row['name'])
    body = generated[definition.start():].strip()
    body = re.sub(r'^void \w+\(void\)', 'void '+row['name']+'(void)', body, count=1)
    return normalize(body)


def _x87_source_metadata(body, offset):
    first = body.rfind("\n", 0, offset - 1) + 1
    line = body[first:offset]
    match = re.match(r"    g_fp_instruction_pointer = 0x([0-9A-F]{8})u;", line)
    return (int(match[1], 16), line) if match else (None, "")


def _native_x87_register_forwarding(body, instructions):
    if not instructions:
        return False
    decoded = {ins.address: ins for ins in instructions}
    lifter = Lifter()
    lifter.architectural_flags = True
    for match in REGISTER_ARITHMETIC.finditer(body):
        pc, metadata = _x87_source_metadata(body, match.start())
        ins = decoded.get(pc)
        if not ins or ins.mnemonic not in native_x64_group._X87_REGISTER:
            return False
        source = ["    " + line for line in lifter.lift_instruction(ins)]
        if len(source) != 2 or source[0] + "\n" != metadata or not source[1].startswith(match[0]):
            return False
    return True


def _native_x87_constant_stack_pairs(body, instructions):
    if not instructions:
        return False
    decoded = {ins.address: ins for ins in instructions}
    lifter = Lifter()
    lifter.architectural_flags = True
    for match in CONSTANT_STACK_PAIR.finditer(body):
        pc, metadata = _x87_source_metadata(body, match.start())
        store = decoded.get(pc)
        push = decoded.get(store.end_address) if store else None
        if (not push or store.mnemonic != "fstp" or len(store.operands) != 1
                or store.operands[0].type != "mem" or store.operands[0].mem_size != 4
                or push.bytes_hex != ("d9ee" if match["value"] == "0.0" else "d9e8")):
            return False
        source = "".join("    " + line + "\n" for ins in (store, push) for line in lifter.lift_instruction(ins))
        if source != metadata + match[0] + "\n":
            return False
    return True


def _generate_body(batch, row, *, verify_native=False, native_instructions=None):
    declarations = []
    baseline = body = _recipe_body(batch.translate_single(row['address']), row)
    body=lower_exception_continuation(apply_project_edits(body,row))
    native_grid = verify_native and row["name"] == street_native_c.GRID_ENTRY
    if verify_native:
        baseline = (body if native_grid or _reviewed_native_edits(batch, row, native_instructions)
                    else lower_exception_continuation(baseline))
    review_required = body != baseline
    if row['name'] == 'sub_00016900':
        body = lower_pose_key_compare(body)
        if verify_native:
            review_required |= not native_x64_group.pose_key_project_edits(batch, row, native_instructions)
    if row['name'] == 'sub_00220AE8':
        forwarded = forward_register_results(body)
        if verify_native and forwarded != body:
            review_required |= not _native_x87_register_forwarding(body, native_instructions)
        body = forwarded
    before_title_lowering = body
    body=lower_movie_mmx(body,row['name'])
    # This lowering keeps the lifter's existing MMX/integer operations
    # resident in local variables. Win64 retains those values in registers.
    review_required |= not verify_native and body != before_title_lowering
    grid = lower_street_grid(body,row['name'])
    if verify_native and not native_grid and grid != body:
        # SDK encoding replaces only register names in the already validated
        # arithmetic spans. Win64 keeps those registers live directly.
        review_required |= (row['name'] != 'sub_002FB320'
                            and (row['name'] not in CONSTANT_STACK_PAIR_INPUTS
                                 or not _native_x87_constant_stack_pairs(body, native_instructions)))
    body = grid
    if row['name'] in model_continuation.FUNCTIONS:
        body = model_continuation.lower(body, row['name'])
        table = model_continuation.declarations(row['name'])
        declarations.append(table)
    # The native continuation emitter validates the archive field layout.
    before_title_lowering = body
    if not verify_native:
        body = sound_lookup.lower(body, row['name'])
    review_required |= body != before_title_lowering
    before_movie_frame = body
    body = movie_frame.lower(body, row['name'])
    if body != before_movie_frame:
        review_required |= not (verify_native and (
            row["address"] == movie_frame.CLOSE_ENTRY and movie_frame.native_close_source(body)
            or row["address"] == movie_frame.DECODE_OWNER
            and movie_frame.native_decode_source(body, native_instructions or ())))
    if row['name'] == 'sub_002F00D0':
        body = lower_upload_decrement_flags(body)
        if verify_native:
            # Native DEC sets the same status bits and retains carry.
            by_address = {ins.address: ins for ins in native_instructions or ()}
            review_required |= any(address not in by_address or by_address[address].bytes_hex != opcode
                                   for address, opcode in ((0x2f0218, "48"), (0x2f021b, "4a")))
    if row['name'] in ('sub_00240AB4', 'sub_002F00D0'):
        marker = 'void '+row['name']+'(void)\n{\n'
        assert body.startswith(marker) and '#define g_gpr' not in body
        body = body.replace(marker, marker + '    RecompGprState *const _recomp_gpr_state = &g_gpr;\n#define g_gpr (*_recomp_gpr_state)\n', 1)
        body += '\n#undef g_gpr\n'
    body=forward_fp_push_value(body)
    body=forward_memory_logic_result(body)
    body=forward_register_arithmetic_source(body)
    body=forward_memory_arithmetic_result(body)
    body=forward_memory_unit_step(body)
    ordered = lower_ordered_dot(body)
    review_required |= ordered != body and (
        not verify_native or not _native_ordered_dot_edits(body, native_instructions))
    body = lower_fp_tag_access(ordered)
    result = street_native_c.lower(body, row['name'])
    ordinary_native = verify_native and row["name"] in street_native_c.NATIVE_ORDINARY_WRAPPERS
    if ordinary_native:
        # The street renderer has separate staged entry points. Describe
        # the original machine entry with its unmodified continuation body.
        result = body
    review_required |= (result != body and not native_grid and
                        row["name"] not in street_native_c.NATIVE_ENTRY_ALIASES)
    declaration = street_native_c.declarations(row['name'], native_grid=native_grid)
    if declaration:
        declarations.append(declaration)
    if verify_native and review_required:
        raise ValueError(f"Native region needs generated edit review at {row['address']:#x}")
    return result, declarations


def _native_alias_source(batch, row, instructions, *, recipe_only=False):
    if row["name"] in model_continuation.FUNCTIONS:
        return None
    entry = row["address"]
    if row["edits"]:
        if recipe_only or not (_native_cpp_catch_edits(batch, row, instructions)
                               or _native_uncached_fpu_edits(batch, row, instructions, cache_only=True)):
            return None
        # The reachable original body contains the verified catch or x87
        # operations, and the continuation projector keeps the archive layout.
        row = {**row, "edits": []}
    recovered = batch.translator._recovered_cfg
    if entry in recovered:
        raise ValueError(f"Native legacy alias already has a recovered source at {entry:#x}")
    recovered[entry] = {"end": batch.func_db[entry]["end"], "instructions": instructions, "jump_tables": {}}
    try:
        if recipe_only:
            return _recipe_body(batch.translate_single(entry), row)
        return _generate_body(batch, row, verify_native=True, native_instructions=instructions)[0]
    finally:
        del recovered[entry]


def write_native_block_layout(destination, batch, recipe):
    """Export file-backed code spans and the coverage of existing authored code."""
    authored = set(recipe["manual_protected"])
    authored.update(row["address"] for row in recipe["functions"] if row["edits"])
    authored.update(_native_direct_services(recipe))
    protected = []
    for pc in sorted(authored):
        end = batch.func_db.get(pc, {}).get("end", 0)
        if end <= pc:
            raise ValueError(f"Authored code has no original extent at {pc:#x}")
        protected.append((pc, end))
    spans = []
    for section in config._SECTIONS:
        if not section.is_code:
            continue
        start = section.va
        end = start + min(section.va_size, section.raw_size, len(batch.xbe_data) - section.raw_addr)
        for first, last in protected:
            if first >= end:
                break
            if last <= start:
                continue
            if start < first:
                spans.append((start, first))
            start = min(last, end)
        if start < end:
            spans.append((start, end))
    if not spans:
        raise ValueError("Native block translation has no file-backed original code")
    layout = "".join(f"    {{0x{start:x}u, 0x{end:x}u}},\n" for start, end in spans)
    write_if_changed(Path(destination) / "native_block_layout.inc", layout)


def _bind_imported_code(recipe, batch, imported_code, kernel_imports):
    """Use the importer's exact bodies and code cave ownership in the common plan."""
    imported_batch, changed, additions, _ = imported_code
    addresses = changed | additions.keys()
    rows = {row['address']: row for row in recipe['functions']}
    if missing := changed - rows.keys():
        raise ValueError(f"Imported function is missing from the title recipe at {min(missing):#x}")
    for address in changed:
        rows[address]['edits'] = []
    registered = {int(address, 16) for address, _ in recipe['dispatch']}
    if additions.keys() & registered:
        raise ValueError("Imported helper duplicates an existing dispatch identity.")
    for address in sorted(additions):
        name = f"sub_{address:08X}"
        recipe['functions'].append({'address': address, 'name': name,
                                    'file': 'recomp_imported_helpers.c', 'edits': []})
        recipe['dispatch'].append((f"{address:08X}", name))
    recipe['dispatch'].sort(key=lambda entry: int(entry[0], 16))
    terminal_cells = native_x64_group._terminal_import_cells(kernel_imports)
    instructions = {}
    recovered = imported_batch.translator._recovered_cfg
    for address in sorted(addresses):
        batch.func_db[address] = imported_batch.func_db[address]
        if address in recovered:
            batch.translator._recovered_cfg[address] = recovered[address]
            instructions[address] = recovered[address]['instructions']
        else:
            instructions[address] = native_x64_group._decode_function(imported_batch, address, terminal_cells)
    return imported_batch, instructions


def _lift_imported_body(batch,address,instructions):
    recovered = batch.translator._recovered_cfg
    previous = recovered.get(address)
    if previous is not None and previous["instructions"] == instructions:
        return batch.translate_single(address)
    # The port emits the imported entry from this reachable graph. Use
    # those same blocks for continuation labels, including when an
    # unconditional branch skips a neighboring entry in the original file.
    recovered[address] = {
        **(previous or {"end":batch.func_db[address]["end"],"jump_tables":None}),
        "instructions":instructions,
    }
    try:
        return batch.translate_single(address)
    finally:
        if previous is None:
            del recovered[address]
        else:
            recovered[address] = previous


@contextmanager
def _using_imported_image(imported_image, shared_image):
    config.configure_from_xbe(str(imported_image))
    try:
        yield
    finally:
        config.configure_from_xbe(str(shared_image))


def generate(image, destination, *, emit_native_group=False, native_roots=(), native_indirect=None,
             native_indirect_cells=None, native_runtime_dispatch=False, imported_code=None):
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    recipe = json.loads((ROOT/'config/codegen.json').read_text())
    metadata = ROOT/'config'
    config.configure_from_xbe(str(image))
    batch = BatchTranslator(str(image), str(metadata/'functions.json'), str(metadata/'labels.json'),
        str(metadata/'identified_functions.json'), str(metadata/'abi_functions.json'), continuations=True,
        trace_functions={int(a,16) for a in recipe['trace_functions']},
        protected_function_starts=set(recipe['manual_protected']))
    # Edited functions depend on exact positions in the original lifted body.
    batch.translator.integer_leaf_exclusions = {row['address'] for row in recipe['functions'] if row['edits']}
    batch.translator.integer_leaf_frame_elision = True
    units = collections.defaultdict(list)
    roots = set(native_roots)
    if emit_native_group and not roots:
        roots.update(int(address, 16) for address in recipe['native_entry_roots'])
        if not roots or roots != _native_runtime_entries(recipe, roots):
            raise ValueError("The Win64 title plan requires registered entry points")
        native_runtime_dispatch = True
    if (native_indirect or native_indirect_cells or native_runtime_dispatch) and not roots:
        raise ValueError("Select a native root for indirect calls")
    initial_native_roots = sorted(roots)
    kernel_imports = ({entry.thunk_addr: entry.name for entry in XBEParser(str(image)).parse().kernel_imports}
                      if roots else {})
    imported_instructions = {}
    imported_sources = {}
    imported_batch = None
    if imported_code is not None:
        if not roots:
            raise ValueError("Imported Win64 code needs the shared title roots")
        with _using_imported_image(imported_code[0].xbe_path,image):
            imported_batch, imported_instructions = _bind_imported_code(recipe, batch, imported_code, kernel_imports)
            for address,code in imported_instructions.items():
                source = _lift_imported_body(imported_batch,address,code)
                if not source or 'TODO' in source or 'UNSUPPORTED' in source:
                    raise ValueError(f"Original translator cannot lift changed function {address:#x}.")
                imported_sources[address] = source
            write_native_block_layout(destination,imported_batch,recipe)
        roots.update(imported_instructions)
    if roots and imported_batch is None:
        write_native_block_layout(destination, batch, recipe)

    def prepare_row(row, **options):
        if row['address'] in imported_sources:
            return _recipe_body(imported_sources[row['address']], row), []
        return _generate_body(batch, row, **options)

    def source_alias(address, code):
        if address in imported_instructions:
            with _using_imported_image(imported_batch.xbe_path,image):
                return _recipe_body(_lift_imported_body(imported_batch,address,code),native_rows[address])
        return _native_alias_source(batch, native_rows[address], code)

    native_functions = {}
    review_roots = roots - _REVIEWED_NATIVE_REGIONS.keys()
    exception_roots = set()
    callback_roots = set() if native_runtime_dispatch else None
    require_review = set()
    if review_roots:
        region, _ = _native_plan(batch, recipe, review_roots, native_indirect, kernel_imports, native_indirect_cells,
                                 runtime_dispatch=native_runtime_dispatch, exception_roots=exception_roots,
                                 callback_roots=callback_roots, imported_instructions=imported_instructions)
        native_functions.update(region)
        require_review.update(region)
    reviewed_roots = (roots | native_functions.keys()) & _REVIEWED_NATIVE_REGIONS.keys()
    for root in sorted(reviewed_roots):
        region, _ = _native_plan(batch, recipe, root, native_indirect, kernel_imports, native_indirect_cells,
                                 runtime_dispatch=native_runtime_dispatch, imported_instructions=imported_instructions)
        for entry in region.keys() & native_functions.keys():
            if region[entry] != native_functions[entry]:
                raise ValueError(f"Previously reviewed native region changed at {entry:#x}")
        # A new callback can also reach an explicitly reviewed region. Keep
        # its validated body selection when the instruction sequences agree.
        require_review.difference_update(region)
        native_functions.update(region)
    if missing := exception_roots - _native_runtime_entries(recipe, exception_roots):
        raise ValueError(f"Native exception entry is missing from the title dispatcher at {min(missing):#x}")
    roots.update(exception_roots)
    if callback_roots:
        if missing := callback_roots - _native_runtime_entries(recipe, callback_roots):
            raise ValueError(f"Native static callback is missing from the title dispatcher at {min(missing):#x}")
        roots.update(callback_roots)
    native_aliases = {
        row['address']: street_native_c.NATIVE_ENTRY_ALIASES[row['name']]
        for row in recipe['functions']
        if row['address'] in native_functions and row['name'] in street_native_c.NATIVE_ENTRY_ALIASES
    }
    roots.update(native_aliases)
    native_rows = {row['address']: row for row in recipe['functions'] if row['address'] in native_functions}
    prepared = {}
    body_issues = []
    for address, row in native_rows.items():
        try:
            prepared[address] = prepare_row(row, verify_native=address in require_review,
                                            native_instructions=native_functions[address])
        except ValueError as error:
            body_issues.append(str(error))
    if body_issues:
        raise ValueError("\n".join(body_issues))
    native_destination = destination/'native_group'
    native_identity_ram = emit_native_group and native_runtime_dispatch and sys.platform == "win32"
    if native_functions:
        cfg_proofs = getattr(batch, "_native_cfg_edit_proofs", {})
        archived_polls = {(target, address)
                          for (address, edits), targets in cfg_proofs.items()
                          if targets and address in native_rows and edits == tuple(map(tuple, native_rows[address]["edits"]))
                          for target in targets}
        native_destination.mkdir(exist_ok=True)
        native_group = native_x64_group.generate(
            batch, native_destination, roots, {address: body for address, (body, _) in prepared.items()},
            decoded=native_functions, indirect=native_indirect,
            kernel_imports=kernel_imports, indirect_cells=native_indirect_cells,
            runtime_dispatch=native_runtime_dispatch, archived_polls=archived_polls,
            runtime_entries=_native_runtime_entries(recipe, roots) if native_runtime_dispatch else (),
            argument_hooks=_native_call_argument_hooks(),
            apu_edits={row['address']: row['edits'] for row in recipe['functions']
                       if row['address'] in prepared and native_x64_group.apu_project_edits(row['edits'])},
            entry_aliases=native_aliases, direct_services=_native_direct_services(recipe, roots),
            retry_exits={pc for address, row in native_rows.items()
                         for pc in native_x64_group.native_retry_exit_edits(
                             row, native_functions[address]).values()},
            window_transition=(0x10D6C8 in native_rows and bool(
                native_x64_group.native_window_transition_edits(
                    native_rows[0x10D6C8], native_functions[0x10D6C8]))),
            call_redirects={
                address: redirects.values() for address, row in native_rows.items()
                if (redirects := native_x64_group.native_call_redirects(row, native_functions[address]))
            },
            source_alias=source_alias,
            identity_ram=native_identity_ram)
    frame_tables = collections.defaultdict(set)
    for index, row in enumerate(recipe['functions']):
        if row['address'] in prepared:
            body, declarations = prepared[row['address']]
            if row['address'] in require_review and row['name'] in street_native_c.NATIVE_ORDINARY_WRAPPERS:
                body = street_native_c.lower(body, row['name'])
        else:
            body, declarations = prepare_row(row)
        frame_tables[row['file']].update(declarations)
        if row['address'] in roots:
            address = row['address']
            entry_index = native_group["entry_descriptor_indices"][hex(address)]
            wrapper = ("extern void smt9_native_group_entry_from(uint32_t index, uint32_t pc);\n"
                       f"void {row['name']}(void) {{ "
                       f"smt9_native_group_entry_from({entry_index}u, 0x{address:08X}u); }}")
            if row['name'] in street_native_c.NATIVE_ORDINARY_WRAPPERS:
                body = street_native_c.replace_once(
                    body, street_native_c.NATIVE_ORDINARY_WRAPPERS[row['name']], wrapper, row['name'])
            else:
                body = wrapper
            if address in native_aliases:
                for pc, name in native_aliases[address].items():
                    body += (f"\nvoid {name}(void) {{ "
                             f"smt9_native_group_entry_from({entry_index}u, 0x{pc:08X}u); }}")
        units[row['file']].append(body)
        if index % 1000 == 0:
            print(f'Generated {index+1}/{len(recipe["functions"])} functions', flush=True)
    units['recomp_stubs_unresolved.c'].extend(
        f'void sub_{address}(void) {{ recomp_icall_fail_log(0x{address}u); }}' for address in recipe['unresolved_stops'])
    declarations = {row['name'] for row in recipe['functions']}
    native_street = None
    if street_native_c.GRID_ENTRY in declarations:
        grid_identity_ram = native_x64_group._native_identity_range() if native_identity_ram else None
        native_street = street_native_asm.generate(image, destination, identity_ram=grid_identity_ram)
    declarations.update('sub_'+a for a in recipe['unresolved_stops'])
    declarations.update(name for _,name in recipe['dispatch'])
    header = '#pragma once\n#include "recomp_types.h"\n'+''.join('void '+name+'(void);\n' for name in sorted(declarations))
    write_if_changed(destination/'recomp_funcs.h', header)
    write_if_changed(destination/'recomp_types.h', (ROOT/'config/recomp_types.h').read_bytes())
    prefix = '#define RECOMP_GENERATED_CODE\n#include "recomp_funcs.h"\n#include "kernel/recomp_continuation.h"\n#include <math.h>\n'
    for filename, bodies in units.items():
        model_declarations = ''.join(sorted(frame_tables.get(filename, ())))
        write_if_changed(destination/filename, prefix+model_declarations+'\n\n'.join(bodies)+'\n')
    with tempfile.TemporaryDirectory() as temporary:
        dispatch = Path(temporary)/'recomp_dispatch.c'
        batch._write_dispatch_table([(int(address,16),name,'') for address,name in recipe['dispatch']],
                                   str(dispatch), 'recomp_funcs.h')
        write_if_changed(destination/'recomp_dispatch.c', dispatch.read_bytes())
    receipt = {'image_sha256':digest(image), 'functions':len(recipe['functions']), 'source':'Pinned BatchTranslator plus config/codegen.json project edits',
               'files':{p.name:digest(p) for p in destination.iterdir() if p.suffix in ('.c','.h')}}
    if native_street is not None:
        receipt['native_street'] = native_street
        receipt['files']['second_pass.asm'] = native_street['asm_sha256']
    if native_functions:
        receipt['native_plan'] = {'roots': initial_native_roots, 'runtime_dispatch': native_runtime_dispatch,
                                  'indirect': native_indirect or {}, 'indirect_cells': native_indirect_cells or {}}
        if imported_batch is not None:
            receipt['imported_image_sha256'] = digest(Path(imported_batch.xbe_path))
        receipt['files']['native_block_layout.inc'] = digest(destination/'native_block_layout.inc')
        receipt['files'].update({
            'native_group/'+name: digest(native_destination/name)
            for name in ('group.asm', 'fp_sites.inc', 'fault_sites.inc', 'resume_sites.inc', 'scope.json')
        })
    write_if_changed(destination/'receipt.json', json.dumps(receipt, indent=2)+'\n')
    return receipt


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('image', type=Path)
    parser.add_argument('destination', type=Path)
    parser.add_argument('--emit-native-group', action='store_true',
                        help='generate the Win64 execution layer with the title entry plan')
    parser.add_argument('--native-root', type=lambda address: int(address, 0), action='append', default=[],
                        help='add a guest address to the common native execution region')
    parser.add_argument('--native-call-targets', type=Path,
                        help='JSON map of indirect call sites to verified target addresses, with optional cells map')
    parser.add_argument('--native-runtime-dispatch', action='store_true',
                        help='dispatch open indirect calls to registered native roots at run time')
    args = parser.parse_args()
    indirect, indirect_cells = {}, {}
    if args.native_call_targets is not None:
        sites = json.loads(args.native_call_targets.read_text(encoding='utf-8'))
        if not isinstance(sites, dict):
            raise ValueError("Native indirect targets need a JSON object")
        cells = sites.pop('cells', {})
        if not isinstance(cells, dict):
            raise ValueError("Native indirect cells need a JSON object")
        for records, output in ((sites, indirect), (cells, indirect_cells)):
            for location, targets in records.items():
                address = int(location, 0)
                if not 0 < address <= 0xffffffff or address in output or not isinstance(targets, list) or not targets:
                    raise ValueError(f"Expected native indirect targets at {location}")
                converted = tuple(sorted(int(target, 0) for target in targets))
                if len(set(converted)) != len(converted):
                    raise ValueError(f"Duplicate native indirect target at {location}")
                output[address] = converted
    generate(args.image, args.destination, emit_native_group=args.emit_native_group,
             native_roots=args.native_root, native_indirect=indirect, native_indirect_cells=indirect_cells,
             native_runtime_dispatch=args.native_runtime_dispatch)
