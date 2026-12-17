"""Run the verified sound scan with every original yield and memory access."""
import hashlib
from textwrap import indent
import model_continuation

FUNCTION = "sub_001BE1FC"
ADDRESS = int(FUNCTION.removeprefix("sub_"), 16)
INSTRUCTIONS = "8b0d28945200b828945200eb0985c97c0b83c0148b083b4c240475f1c3"
ORIGINAL_SHA256 = "166d117c63676f958b9ac3f48c54d02c5a07dee8ad099ebe8421fa0c95d9e1e1"


def check_archive(body):
    if hashlib.sha256(body.strip().encode()).hexdigest() != ORIGINAL_SHA256:
        raise ValueError("Sound lookup original body differs from the verified input")


def lower(body, name):
    if name != FUNCTION:
        return body
    check_archive(body)
    declaration = "    extern __declspec(noalias) uint32_t smt9_cmp32_flags(uint32_t,uint32_t);\n"
    if body.count(declaration) != 1:
        raise ValueError("Sound lookup original comparison declaration differs")
    body = model_continuation.lower(body, name)
    declarations = indent(model_continuation.declarations(name), "    ")
    declarations += """    typedef char sound_row_layout[
        (offsetof(RecompContFrame, site) == 8 &&
         offsetof(TitleFlagFrame, v_fa) == offsetof(TitleFlagFrame, v_flags) + 4 &&
         offsetof(TitleFlagFrame, v_fb) == offsetof(TitleFlagFrame, v_flags) + 8 &&
         offsetof(TitleFlagFrame, v_fas) == offsetof(TitleFlagFrame, v_flags) + 12 &&
         offsetof(TitleFlagFrame, v_fbs) == offsetof(TitleFlagFrame, v_flags) + 16 &&
         offsetof(TitleFlagFrame, v_cf) == offsetof(TitleFlagFrame, v_flags) + 20 &&
         sizeof(int) == 4 && offsetof(RecompGprState, r_eax) == 0 &&
         offsetof(RecompGprState, r_ecx) == 4 && offsetof(RecompGprState, r_esp) == 12 &&
         offsetof(RecompGprState, r_eflags) == 28) ? 1 : -1];
    extern void smt9_sound_scan_frame(RecompGprState *, void *, const ptrdiff_t *,
                                      RecompContFrame *, RecompContFrame **);
"""
    body = body.replace(declaration, declarations, 1)
    # The scan passes &recomp_cont_head. Reuse its TLS address at return,
    # while checking the live owner again after every possible handoff.
    body = body.replace("recomp_cont_leave(&_cont_state.frame)",
                        "recomp_cont_leave_inline(&_cont_state.frame)")
    # The scan reads the validated site from the frame. Its scheduler
    # entry handles the interrupted APC before reading the resumed row.
    body = body.replace("case 0xA001BE209ULL: guest_cpu_yield(); goto loc_001BE209;",
                        "case 0xA001BE209ULL: goto loc_001BE209;")
    first = body.index("loc_001BE209: ;")
    last = body.index("loc_001BE218: ;", first)
    return body[:first] + """loc_001BE209: ;
loc_001BE212: ;
    smt9_sound_scan_frame(&g_gpr, &_cont_state.v_flags, &g_xbox_mem_offset, &_cont_state.frame,
                           &recomp_cont_head);

""" + body[last:]
