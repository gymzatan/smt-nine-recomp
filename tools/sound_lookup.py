"""Run the verified sound scan with every original yield and memory access."""
import hashlib
from textwrap import indent
import model_continuation

FUNCTION = "sub_001BE1FC"
ORIGINAL_SHA256 = "166d117c63676f958b9ac3f48c54d02c5a07dee8ad099ebe8421fa0c95d9e1e1"


def lower(body, name):
    if name != FUNCTION:
        return body
    if hashlib.sha256(body.strip().encode()).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Sound lookup original body differs from the verified input")
    declaration = "    extern __declspec(noalias) uint32_t smt9_cmp32_flags(uint32_t,uint32_t);\n"
    if body.count(declaration) != 1:
        raise ValueError("Sound lookup original comparison declaration differs")
    body = model_continuation.lower(body, name)
    declarations = indent(model_continuation.declarations(name), "    ")
    declarations += """    typedef char sound_row_layout[
        (offsetof(TitleFlagFrame, v_fa) == offsetof(TitleFlagFrame, v_flags) + 4 &&
         offsetof(TitleFlagFrame, v_fb) == offsetof(TitleFlagFrame, v_flags) + 8 &&
         offsetof(TitleFlagFrame, v_fas) == offsetof(TitleFlagFrame, v_flags) + 12 &&
         offsetof(TitleFlagFrame, v_fbs) == offsetof(TitleFlagFrame, v_flags) + 16 &&
         offsetof(TitleFlagFrame, v_cf) == offsetof(TitleFlagFrame, v_flags) + 20 &&
         sizeof(int) == 4 && offsetof(RecompGprState, r_eax) == 0 &&
         offsetof(RecompGprState, r_ecx) == 4 && offsetof(RecompGprState, r_esp) == 12 &&
         offsetof(RecompGprState, r_eflags) == 28) ? 1 : -1];
    extern void smt9_sound_lookup_scan(RecompGprState *, void *, const ptrdiff_t *,
                                      RecompContFrame *, unsigned, RecompContFrame **);
"""
    body = body.replace(declaration, declarations, 1)
    first = body.index("loc_001BE209: ;")
    last = body.index("loc_001BE218: ;", first)
    return body[:first] + """loc_001BE209: ;
    smt9_sound_lookup_scan(&g_gpr, &_cont_state.v_flags, &g_xbox_mem_offset, &_cont_state.frame, 1, &recomp_cont_head);
    goto loc_001BE218;
loc_001BE212: ;
    smt9_sound_lookup_scan(&g_gpr, &_cont_state.v_flags, &g_xbox_mem_offset, &_cont_state.frame, 0, &recomp_cont_head);

""" + body[last:]
