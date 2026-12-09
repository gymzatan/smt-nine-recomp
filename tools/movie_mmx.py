"""Keep original movie arithmetic local between observable boundaries."""
import re
import hashlib

# These original decoder leaves contain long straight-line packed integer runs.
FUNCTIONS = {'sub_002C3F3E', 'sub_002C4C27', 'sub_002C6224', 'sub_002C5DB7',
             'sub_002C3A62', 'sub_002C7506', 'sub_002C7CFE', 'sub_002C7AFF', 'sub_002C7787'}
PURE = {
    'MMX_PADDW', 'MMX_PADDD', 'MMX_PSUBW', 'MMX_PMADDWD',
    'MMX_PMULLW', 'MMX_PMULHW', 'MMX_PSLLQ', 'MMX_PSRLQ',
    'MMX_PSLLD', 'MMX_PSRLD', 'MMX_PSRAD', 'MMX_PSRAW',
    'MMX_POR', 'MMX_PAND', 'MMX_PXOR', 'MMX_PSHUFW',
    'MMX_PUNPCKLBW', 'MMX_PUNPCKHBW', 'MMX_PUNPCKLWD',
    'MMX_PUNPCKHWD', 'MMX_PACKSSDW', 'MMX_PACKSSWB', 'MMX_PACKUSWB',
    'MMX_PSUBD', 'MMX_PAVGB', 'MMX_PUNPCKLDQ', 'MMX_PUNPCKHDQ',
    'MMX_PSRLW', 'MMX_PCMPEQB', 'MMX_PSLLW',
}
INSTRUCTION = re.compile(
    r'    recomp_mmx_enter\(\);\n'
    r'    mm([0-7]) = ([^;\n]+); /\* [^\n]* \*/\n'
    r'    recomp_mmx_commit\(\1\);\n')
ATOM = r'(?:mm[0-7](?:\.q)?|(?:0x[0-9a-fA-F]+|[0-9]+)[uUlL]*)'
# Grouped publication and register bridges have independently reviewed scopes.
GROUPED_PUBLISH_FUNCTIONS = {'sub_002C5DB7', 'sub_002C6224'}
REGISTER_BRIDGE_FUNCTIONS = {'sub_002C5DB7', 'sub_002C6224'}
# Original LEA: no flags, guest access, callbacks, or recovery entry.
REGISTER_BRIDGE = '    ebx = ebx + edx * 2;\n'
READ_ONLY_MOVD = re.compile(
    r'    recomp_mmx_enter\(\);\n'
    r'(    eax = mm[0-7]\.ud\[0\]; /\* movd \*/\n)')
CALL = re.compile(r'(MMX_\w+)\((' + ATOM + r'(?:, ' + ATOM + r')*)\)')


def pure(expression):
    # No guest memory, floating conversions, callbacks, or host trapping ops.
    if re.fullmatch(r'mm[0-7]', expression):
        return True
    call = CALL.fullmatch(expression)
    return call is not None and call[1] in PURE


def grouped_publication(writes):
    count = len(writes)
    slots = ', '.join(writes)
    values = ', '.join(f'movie_mm{slot}.q' for slot in writes)
    lines = [f'        mm{slot} = movie_mm{slot};' for slot in writes]
    lines += [
        '        {',
        f'            const unsigned slots[{count}] = {{{slots}}};',
        f'            const uint64_t values[{count}] = {{{values}}};',
        f'            for (unsigned i = 0; i < {count}; i++) {{',
        '                recomp_mmx_publish_raw(slots[i], values[i]);',
        '            }',
        f'            for (unsigned i = 0; i < {count}; i++) {{',
        '                g_fp_stack[slots[i]] = recomp_fp80_special(values[i], 0xffffu);',
        '            }',
        '        }',
    ]
    return '\n'.join(lines) + '\n'


def lower(body, name):
    if name == "sub_002C6EAB":
        return lower_bitstream(body)
    if name not in FUNCTIONS:
        return body
    runs = []
    run = []
    for match in INSTRUCTION.finditer(body):
        gap = body[run[-1].end():match.start()] if run else ''
        bridge = name in REGISTER_BRIDGE_FUNCTIONS and gap == REGISTER_BRIDGE
        if not pure(match[2]) or (run and gap and not bridge):
            if len(run) > 1:
                runs.append(run)
            run = []
        if pure(match[2]):
            run.append(match)
    if len(run) > 1:
        runs.append(run)
    for run in reversed(runs):
        reads = sorted(set(re.findall(r'\bmm([0-7])\b', '\n'.join(m[2] for m in run))))
        writes = sorted({m[1] for m in run})
        slots = sorted(set(reads) | set(writes))
        replacement = '    recomp_mmx_enter();\n    {\n'
        replacement += ''.join(f'        RecompMmx movie_mm{s} = mm{s};\n' for s in slots)
        for index, match in enumerate(run):
            if index:
                gap = body[run[index - 1].end():match.start()]
                if gap:
                    replacement += '    ' + gap
            expression = re.sub(r'\bmm([0-7])\b', r'movie_mm\1', match[2])
            replacement += f'        movie_mm{match[1]} = {expression};\n'
        if name in GROUPED_PUBLISH_FUNCTIONS and len(writes) > 1:
            replacement += grouped_publication(writes)
        else:
            replacement += ''.join(f'        mm{s} = movie_mm{s}; recomp_mmx_publish({s});\n' for s in writes)
        replacement += '    }\n'
        end = run[-1].end()
        if name in REGISTER_BRIDGE_FUNCTIONS:
            # Only this newly lowered pure region establishes the clean state.
            # Preserve the adjacent MOVD write; consume only its redundant entry.
            read = READ_ONLY_MOVD.match(body, end)
            if read:
                replacement += read[1]
                end = read.end()
        body = body[:run[0].start()] + replacement + body[end:]
    return body


def lower_bitstream(body):
    """Keep the original nontrapping integer segment resident until its load."""
    start = 'loc_002C6EED: ;\n'
    observer = '    eax = ZX16(MEM16(esi));'
    if body.count(start) != 1:
        raise ValueError('2C6EAB bitstream loop entry differs from the reviewed input')
    begin = body.index(start) + len(start)
    end = body.index(observer, begin)
    segment = body[begin:end]
    # This fingerprint binds the proof to the reviewed original arithmetic.
    if hashlib.sha256(segment.encode()).hexdigest() != '5f2a826f92b3f3ab81a86ed67385894a217a30d6bd65a4352100bd28a2c0261a':
        raise ValueError('2C6EAB bitstream arithmetic differs from the reviewed input')
    resident = re.sub(r'\b(eax|ecx|esi)\b', lambda m: 'movie_' + m[0], segment)
    replacement = ('    {\n'
                   '        uint32_t movie_eax=eax, movie_ecx=ecx, movie_esi=esi;\n'
                   + resident +
                   '        eax=movie_eax; ecx=movie_ecx; esi=movie_esi;\n'
                   '    }\n')
    return body[:begin] + replacement + body[end:]
