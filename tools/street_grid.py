"""Lower street geometry calculations between their original observation points."""
import hashlib
import re


REGION_SHA256 = "2a8cec37946ee14c4fb4b5328426c95b31012d319d2a7794730d6d56898e0238"


def _lower_first_pass(body):
    start = body.index('loc_000F51C0:')
    end = body.index('    if ((((g_eflags & 0x80u) != 0) != ((g_eflags & 0x800u) != 0))) { recomp_cont_site', start)
    region = body[start:end]
    if hashlib.sha256(region.encode()).hexdigest() != REGION_SHA256:
        raise ValueError('F5140 inner-region source differs from the verified input')
    # Keep every original publication before the following branch. Guest RAM
    # faults must observe exactly the original TLS registers and FPU stack top.
    publications = {
        '000F51C0': '    eax=_loop_eax;ecx=_loop_ecx;edx=_loop_edx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\n',
        '000F520A': '    eax=_loop_eax;edx=_loop_edx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\n',
        '000F5250': '    ecx=_loop_ecx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\n',
    }
    for label, published in publications.items():
        pattern = r'^    (?:eax|ecx) = _block_' + label + r'_[^\n]+\n'
        region, count = re.subn(pattern, lambda match: published, region, flags=re.M)
        if count != 1:
            raise ValueError('F5140 original publication boundary differs: ' + label)
    region = re.sub(r'^    (?:uint32_t|int) _block_\w+ = \w+;\n', '', region, flags=re.M)
    region = re.sub(r'^    #(?:un)?def(?:ine)? fp_stack_top.*\n', '', region, flags=re.M)
    region = re.sub(r'_block_[0-9A-F]+_(eax|ecx|edx|esp|g_fp_top)', r'_loop_\1', region)
    for register in ('eax', 'ecx', 'edx', 'esp', 'g_fp_top'):
        # Original publication destinations stay in TLS; all other references
        # use the exact values that have just been published there.
        region = re.sub(r'\b' + register + r'\b(?!\s*=)', '_loop_' + register, region)
    prefix = ('    uint32_t _loop_eax=eax,_loop_ecx=ecx,_loop_edx=edx,_loop_esp=esp;\n'
              '    int _loop_g_fp_top=g_fp_top;\n'
              '    #undef fp_stack_top\n    #define fp_stack_top _loop_g_fp_top\n')
    suffix = '    #undef fp_stack_top\n    #define fp_stack_top g_fp_top\n'
    # The inner back edge and a restored continuation both enter at this label.
    # Reload the architectural registers after either kind of transfer.
    entry, inner = region.split('\n', 1)
    return body[:start] + entry + '\n' + prefix + inner + suffix + body[end:]


PRECISION_REGIONS = (
    ('F52F9', 'loc_000F52F9: ;\n', '    recomp_cont_site(&_cont_frame, 0x1000F5350ULL);', 'ad841802ece1901779d6afd63339d3567ba2d9494fca929567ececfc0f361017'),
    ('F5355', 'loc_000F5355: ;\n', 'loc_000F53A7: ;\n', '6bd2c8f977f02359167396ed0076337099b5b87272daa03b72dd9c1690c37ff2'),
)


STACK_CHAINS = (
    ('F530F', 'F5316', 'F5321'),
    ('F5339', 'F533B'),
    ('F5380', 'F5384'),
    ('F538C', 'F538F', 'F5393'),
    ('F539B', 'F539E'),
)
CHAIN_START = {address: chain[0] for chain in STACK_CHAINS for address in chain}
STACK_ARITHMETIC = re.compile(
    r'^(    g_fp_instruction_pointer = 0x000([0-9A-F]+)u;[^\n]*\n)'
    r'    fp_top\(\) = (RECOMP_FP_PC_MODE\([^,\n]+, )fp_top\(\)( [*+/] MEMF\([^\n]+?\)\));'
    r' recomp_fp_commit\(\(unsigned\)\(&\(fp_top\(\)\) - g_fp_stack\)\);',
    re.M,
)


def _forward_stack_result(match):
    metadata, address, precision, operation = match.groups()
    first = CHAIN_START.get(address)
    if first is None:
        return match.group()

    # These chains have no intervening push, pop, guest call or resume point.
    # Keep the original write and tag update before the next guest memory access.
    slot = 'grid_slot_' + first
    value = 'grid_value_' + first
    if address == first:
        metadata += f'    double *const {slot} = &fp_top();\n'
        assignment = f'    double {value} = {precision}*{slot}{operation};\n'
    else:
        assignment = f'    {value} = {precision}{value}{operation};\n'
    return metadata + assignment + f'    *{slot} = {value}; recomp_fp_commit((unsigned)({slot} - g_fp_stack));'


def _cache_precision(body):
    for name, start, end, identity in PRECISION_REGIONS:
        first = body.index(start) + len(start)
        last = body.index(end, first)
        region = body[first:last]
        if hashlib.sha256(region.encode()).hexdigest() != identity:
            raise ValueError("F5140 precision region differs: " + name)
        if region.count("RECOMP_FP_PC(") != 8:
            raise ValueError("F5140 precision decision count differs: " + name)
        mode = "_fp_pc_mode_" + name
        initialized = "    const unsigned " + mode + "=g_fp_control_word&0x300u;\n"
        region = region.replace("RECOMP_FP_PC(", "RECOMP_FP_PC_MODE(" + mode + ", ")
        region = STACK_ARITHMETIC.sub(_forward_stack_result, region)
        body = body[:first] + initialized + region + body[last:]
    return body


def _lower_distance_test(body):
    start = body.index("    g_fp_instruction_pointer = 0x000EEC8Du;")
    end = body.index("\nloc_000EEC97: ;", start)
    taken = body.index("loc_000EED03: ;", end)
    next_branch = body.index("\n    if ", taken)
    # The taken path overwrites the flags with CMP ECX,100 before its first
    # yield, memory access, or callback. Check both sides of that assumption.
    if (hashlib.sha256(body[start:end].encode()).hexdigest()
            != "2ee01611d103e753742302a6046f8d52a48cc4e9b4711470a22c7baeb3efb45d"
            or hashlib.sha256(body[taken:next_branch].encode()).hexdigest()
            != "41fff033389c0c50524243d97d3e65b1caf01047bf0bd3b54a35ca7f001cb775"):
        raise ValueError("Street distance test or its flag-overwriting path changed")
    flags = body.index("    g_eflags =", start, end)
    # TEST AH,5 has even parity when bits 0 and 2 match. On the other edge
    # its result is 1 or 4, so CF, PF, ZF, SF and OF are all clear.
    return (body[:flags]
            + "    if (((_fa ^ (_fa >> 2)) & 1u) == 0) goto loc_000EED03;\n"
            + "    g_eflags &= ~0x8C5u;\n" + body[end:])

# Exact original arithmetic spans between adjacent guest accesses. No guest
# memory, calls, labels, yields or restore entries are held inside a span.
SDK_ENCODING_REGIONS = (
    (
        "channel_bits",
        '    ecx = MEM32(esi + -4);\n',
        '    MEM32(esp + 0x24) = eax;',
        "70aa7bd224d65585d6d02eca807292f1de1193ac5dc45e6a21de0a9658997546",
        ('eax', 'ecx', 'edx', 'ebx', 'g_eflags'),
        ('eax', 'g_eflags'),
    ),
    (
        "filter_bits",
        '    edx = MEM32(esp + 0x10);\n',
        '    ebx = MEM32(esp + 0x2C);',
        "fee0250d4f5614ebfb3291d11fedab9614d1c16278f6f33410879b4a6d4869a3",
        ('eax', 'ecx', 'ebx', 'edi'),
        ('eax', 'ecx', 'edi'),
    ),
    (
        "stage_advance",
        'loc_002FB4D0: ;\n'
        '    edx = MEM32(esp + 0x14);\n'
        '    ecx = MEM32(esp + 0x30);\n'
        '    eax = MEM32(esp + 0x1C);\n',
        '    MEM32(esp + 0x18) = edi;',
        "aac0fb4f2df228649148a2bb6e57048127822edb569d468e9f576918f9c465b3",
        ('eax', 'ecx', 'edx', 'edi', 'esi', 'g_eflags'),
        ('eax', 'ecx', 'edx', 'edi', 'esi', 'g_eflags'),
    ),
)


def _lower_sdk_encoding(body):
    for name, entry, exit, identity, registers, written in SDK_ENCODING_REGIONS:
        first = body.index(entry) + len(entry)
        last = body.index(exit, first)
        region = body[first:last]
        if hashlib.sha256(region.encode()).hexdigest() != identity:
            raise ValueError("SDK encoding arithmetic region differs: " + name)
        # Keep the original scratch/flag expressions and publish all changed
        # architectural registers before the following access can fault.
        local = re.sub(r"\b(" + "|".join(registers) + r")\b",
                       lambda match: "_packet_" + match.group(), region)
        prefix = "    {\n" + "".join(
            f"        uint32_t _packet_{register} = {register};\n"
            for register in registers)
        suffix = "".join(f"        {register} = _packet_{register};\n"
                         for register in written) + "    }\n"
        body = body[:first] + prefix + local + suffix + body[last:]
    return body


# Unlike an FLD operand read, these literal FLDZ/FLD1 pushes cannot fault
# while TOP denotes the popped stack. Keep both original memory boundaries.
CONSTANT_STACK_PAIR = re.compile(
    r'(?P<store>    MEMF\([^\n]+\) = \(float\)fp_top\(\); )fp_pop\(\);'
    r'(?P<comment> /\* fstp \*/\n)'
    r'(?P<meta>    g_fp_instruction_pointer = [^\n]+;\n)'
    r'    fp_push\((?P<value>[01]\.0)\);(?P<loadcomment> /\* fld[1z] \*/)',
    re.M,
)
CONSTANT_STACK_PAIR_INPUTS = {
    'sub_002211A0': (
        '705b92d29d7b1db2e345ddb3d32958c2c632db39e1f78124378cc2aa619dc8a8',
        'dc3698c33bab76e21a44aa4de15b6ac3cddc451a12223d0b39141beebf47ccaf',
        'f50aee26edf55530b479d8bf6bf77c582a56ea09eeffad8f9c68c7da25d7f430',
        'de0ec6276de9d17945c016cc9d95a0e88268e7cffbed1a08909d176da5545371',
        '0ad01b60b4c18b6b559e917bd3a9de133a42d5619f015f845cb8584a3bdf2bff',
        '838e231c500ee5cccca492bbe4b1346f18958eb9185a55db9328e7a73c60945c',
        '1ae1d0d7d63b1419f4c82005cd8512bfdf8c5fd6a5695410524b052915dcb604',
        '557f27269289c31c3ced0f3ffe659828ed3815147f30dd1c2b0084af4e582e54',
    ),
    'sub_00220ED1': (
        '32276b603afec8bfaacbb4da732c0f804b6dc7ea344c77a6eefc6c54f4c06d1e',
        'dd60ecd8dcea3c96ce3c4e8e78f6e676cab4b79283b693b92cbb4950fc5d074e',
        '5392bc6a9b6f95855f35b27fc551d03b628040b1057a95439bf275e1b68889c9',
        '4aa54048ee76aed22c3b13a460363a7a17d7bd0711f53c7dbf2743c0970f31a2',
        '77062a3989c4664799f48611ab52be83f95eeb647cc9b5abd89af5cbdf260a70',
        '3ab4d3064bff24e27bffb73e6c93edb3a8a3b8b7ed0f3e1a769f5a48b8f42b22',
        '1a9d185d451257590f1d5966818e873b0041cf235778704fbb8a750892a35739',
        'ab627562ad680a8dd184bf2d0c131f043c153b32f9b93b8a3a399c97125069f9',
        'b9879e513bf6c9ad5c7753fa4096aa9ae6d54abf4e57edbebf2f239cd4cb6daf',
    ),
}


def _fold_constant_stack_pairs(body, name):
    matches = list(CONSTANT_STACK_PAIR.finditer(body))
    identities = tuple(hashlib.sha256(match.group().encode()).hexdigest()
                       for match in matches)
    if identities != CONSTANT_STACK_PAIR_INPUTS[name]:
        raise ValueError("Original constant stack pairs changed: " + name)

    def fold(match):
        # The preceding store and its conversion/trap still precede the fold.
        # No access, call, label, yield or restore point separates its pop
        # from the literal push. Keep the original value, commit and metadata
        # before the next guest access; only balancing TOP/empty-tag writes go.
        value = match["value"]
        return (match["store"] + match["comment"] + match["meta"]
                + f"    g_fp_stack[g_fp_top] = {value}; "
                + f"recomp_fp_commit_value(g_fp_top, {value});"
                + match["loadcomment"])

    return CONSTANT_STACK_PAIR.sub(fold, body)


def lower(body, name):
    if name in CONSTANT_STACK_PAIR_INPUTS:
        return _fold_constant_stack_pairs(body, name)
    if name == "sub_002FB320":
        return _lower_sdk_encoding(body)
    if name == "sub_000EEBB0":
        return _lower_distance_test(body)
    if name != "sub_000F5140":
        return body
    return _cache_precision(_lower_first_pass(body))
