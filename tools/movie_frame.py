"""Keep the original movie player, packet reader, audio, packer and archive dispatch."""

from hashlib import sha256
import json
from struct import pack


CLOSE_ENTRY = 0x002C2DBB
CLOSE_FUNCTION = f"sub_{CLOSE_ENTRY:08X}"
DECODE_OWNER = 0x002C3305
DECODE_CALL = 0x002C3768
DECODE_ERROR = 0x002C392F
_DECODE_SITE = "    recomp_cont_site(&_cont_frame, 0x1002C3768ULL);\ncont_call_002C3768: ;"
_DECODE_DISPATCH = """    {
        extern int32_t smt9_movie_decode_frame(unsigned char *,uint32_t);
        int32_t result = smt9_movie_decode_frame((unsigned char *)g_xbox_mem_offset, esi);
        esp += 8; /* Original decoder RET 4. */
        if (result < 0) { eax = (uint32_t)result; goto loc_002C392F; }
        goto loc_002C376D;
    }
cont_call_002C3768: ;"""
EOF_OWNER = 0x001529F5
_EOF_CLEAR = 0x00152BA3
_EOF_NEXT = 0x00152BAA
_EOF_JOIN = 0x00152C03
_EOF_SOURCE = ("    /* EOF retires the movie after this frame's scene pass. Let the next\n"
               "     * frame draw the scene before advancing its dialogue contexts. */\n"
               f"    goto loc_{_EOF_JOIN:08X};\n")
_EOF_LABEL = f"\nloc_{_EOF_NEXT:08X}: ;\n"
BACKGROUND_OWNER = 0x0015D698
BACKGROUND_SITE = 0x0015D730
_BACKGROUND_CALLS = (
    (0x00147F74, 0x40015D72F, "setup_", ()),
    (0x001480BE, 0x40015D730, "", (0, 0, 0, 0xFF000000, 480, 640, 0, 0)),
)
_BACKGROUND_NEXT = 0x0015D733
# Only the Win64 call journal uses this range. The emulated CALL word
# and the previous C archive identities remain the published values.
_BACKGROUND_NATIVE_START = 0x4015D698
_BACKGROUND_CONTEXT = 0x005537B0
_BACKGROUND_MARKER = "    /* Movie background uses original 1480BE full-screen fill. */\n"
_BACKGROUND_ANCHORS = {
    0x0015D72B: "e8d0ac0d00",
    BACKGROUND_SITE: "83c40c",
    _BACKGROUND_NEXT: "8bce",
    0x0015D735: "e8e1fdffff",
}
_CLOSE_LABEL = f"loc_{CLOSE_ENTRY:08X}: ;"
_CLOSE_SITE = _CLOSE_LABEL + "\n    PUSH32(esp, ebp);"
_CLOSE_DISPATCH = (_CLOSE_LABEL + "\n"
    "    { extern void smt9_movie_close(uint32_t); smt9_movie_close(MEM32(esp + 4)); }\n"
    "    PUSH32(esp, ebp);")


def native_close_source(body):
    return body.count(_CLOSE_DISPATCH) == 1


def native_decode_source(body, instructions):
    encodings = {ins.address: ins.bytes_hex for ins in instructions}
    return (body.count(_DECODE_DISPATCH) == 1
            and encodings.get(DECODE_CALL) == "e8df250000"
            and encodings.get(0x002C376D) == "ff750c"
            and encodings.get(DECODE_ERROR) == "5f")


def native_decode_metadata(body):
    return body.replace(_DECODE_DISPATCH, _DECODE_SITE, 1)


def eof_branch(instructions):
    by_address = {ins.address: ins for ins in instructions}
    clear = by_address.get(_EOF_CLEAR)
    if (clear and clear.bytes_hex == "8325b048550000" and clear.end_address == _EOF_NEXT
            and _EOF_NEXT in by_address and _EOF_JOIN in by_address):
        return {_EOF_CLEAR: _EOF_JOIN}
    return {}


def eof_edit_indexes(row, instructions):
    if row["address"] != EOF_OWNER or not eof_branch(instructions):
        return set()
    return {i for i, (_, removed, inserted, _, after) in enumerate(row["edits"])
            if not removed and inserted == _EOF_SOURCE and after.startswith(_EOF_LABEL)}


def native_eof_source(body):
    return body.count(_EOF_SOURCE + _EOF_LABEL) == 1


def background_targets(row, instructions):
    """Find calls the movie patch inserts immediately after the retail copy."""
    if row["address"] != BACKGROUND_OWNER:
        return ()
    edits = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    if sha256(edits).hexdigest() != "3f3d38adec5d9cdd765d9bc451e2d0ad1dbb4aa00e9db156c1f7af0b611f9dd7":
        return ()
    return tuple(call[0] for call in _BACKGROUND_CALLS) if _background_anchor(instructions) else ()


def _background_anchor(instructions):
    encodings = {ins.address: ins.bytes_hex for ins in instructions}
    return all(encodings.get(pc) == encoding for pc, encoding in _BACKGROUND_ANCHORS.items())


def native_background(body, instructions):
    if _BACKGROUND_MARKER not in body:
        return None
    if not _background_anchor(instructions):
        raise ValueError("Native movie background input instructions changed")
    code = bytearray()
    calls = {}
    old_blocks = []
    new_blocks = []
    for callee, archive, suffix, arguments in _BACKGROUND_CALLS:
        old_label = f"cont_movie_background_{suffix}0015D730"
        before = "".join(f"    PUSH32(esp, {str(v) if v != 0xFF000000 else '0xFF000000u'});\n"
                         for v in arguments)
        before += f"    ecx = 0x{_BACKGROUND_CONTEXT:08X}u;\n"
        publish = "    g_ebp = ebp;\n    g_seh_ebp = ebp;\n"
        invoke = f"    RECOMP_ABI_CALL(0x{callee:08X}u, sub_{callee:08X});\n    recomp_cont_site(&_cont_frame, 0);\n"
        old_blocks.append(before + publish
                          + f"    PUSH32(esp, 0x{BACKGROUND_SITE:08X}u);\n"
                          + f"    recomp_cont_site(&_cont_frame, 0x{archive:X}ULL);\n{old_label}: ;\n" + invoke)

        code.extend(b"".join(b"\x68" + pack("<I", value) for value in arguments))
        code.extend(b"\xb9" + pack("<I", _BACKGROUND_CONTEXT))
        pc = _BACKGROUND_NATIVE_START + len(code)
        continuation = pc + 5
        code.extend(b"\xe8" + pack("<i", callee - continuation))
        calls[pc] = (BACKGROUND_SITE, archive)

        label = f"cont_call_{pc:08X}"
        case = f"    case 0x{archive:X}ULL: goto {old_label};\n"
        if body.count(case) != 1:
            raise ValueError("Native movie background archive identity changed")
        body = body.replace(case, f"    case 0x1{pc:08X}ULL: goto {label};\n", 1)
        new_blocks.append(before + publish.replace("g_ebp = ebp;", "g_ebp = ebp; /* frame stays current across calls */")
                          + f"    PUSH32(esp, 0x{continuation:08X}u);\n"
                          + f"    recomp_cont_site(&_cont_frame, 0x1{pc:08X}ULL);\n{label}: ;\n" + invoke)

    original = _BACKGROUND_MARKER + "\n".join(old_blocks)
    if body.count(original) != 1:
        raise ValueError("Native movie background call sequence changed")
    body = body.replace(original, _BACKGROUND_MARKER + "\n".join(new_blocks), 1)
    end = _BACKGROUND_NATIVE_START + len(code) + 5
    code.extend(b"\xe9" + pack("<i", _BACKGROUND_NEXT - end))
    return body, _BACKGROUND_NATIVE_START, bytes(code), calls


def lower(body, name):
    if name == f"sub_{DECODE_OWNER:08X}":
        # A restored older activation can already be inside the original decode.
        # It must finish its own frame before the native stream takes the next one.
        site, dispatch = _DECODE_SITE, _DECODE_DISPATCH
    elif name == CLOSE_FUNCTION:
        site, dispatch = _CLOSE_SITE, _CLOSE_DISPATCH
    else:
        return body
    if body.count(site) != 1:
        raise ValueError("Original movie call site differs in " + name)
    return body.replace(site, dispatch, 1)
