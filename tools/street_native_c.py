"""Lower freshly generated street/CRT bodies, retaining original continuations.

This module consumes only the current function body. It never reads previously
generated C, objects, captured state, or an experiment directory.
"""

from hashlib import sha256
import json
import re
from struct import pack

GRID_ENTRY = "sub_000F5140"
GRID_OWNER = 0xF5140
GRID_MIDDLE = 0xF5182
GRID_DRAW = 0xF5416
GRID_POLL_TARGETS = (0xF51B0, 0xF51C0, 0xF52A1, 0xF52B0)
GRID_CRT_RETURNS = {0xF52F4: 0xF52F9, 0xF5350: 0xF5355}
# The frozen C shell carries AF through these TEST and OR instructions.
GRID_AUXILIARY_FLAG_SITES = (0xF514C, 0xF5162, 0xF543F, 0xF548D, 0xF54ED, 0xF551D, 0xF5545, 0xF5564)
GRID_ORIGINAL_SHA256 = "b73f29f5eea72906cf5c578404822b9f0de81146b990dc6a40b736a0fac00220"
GRID_EDITS_SHA256 = "bbf3e598ecfe79b91c002e801511eda2a8b5858125968751b37498257425624d"
FUNCTIONS = frozenset((GRID_ENTRY, "sub_0023AC50", "sub_0023AC59",
                       "sub_0023E435", "sub_0023E49B"))
NATIVE_ENTRY_ALIASES = {"sub_0023E435": {0x23E447: "grid_classify_tail"}}
# Keep the staged CRT and archived frame entries when binding these ordinary
# title entry points to the shared native group.
NATIVE_ORDINARY_WRAPPERS = {
    "sub_0023AC50": "void sub_0023AC50(void) { grid_impl_AC50(0, 0, 0); }",
    "sub_0023AC59": "void sub_0023AC59(void) { grid_impl_AC59(0,0,NULL); }",
    "sub_0023E49B": "void sub_0023E49B(void) { grid_impl_E49B(0, NULL); }",
}


def replace_once(body, before, after, name):
    if body.count(before) != 1:
        raise ValueError(f"Street source context differs in {name}: {before[:80]}")
    return body.replace(before, after, 1)


def declarations(name, *, native_grid=False):
    if name == GRID_ENTRY:
        return ('#define GRID_GENERATED_CRT 1\n'
                + ('#define GRID_GROUP_OUTER 1\n' if native_grid else '')
                + '#include "bridge.inc"\n#include "crt_consumer.inc"\n')
    if name in ("sub_0023AC50", "sub_0023AC59"):
        return ("#include <assert.h>\nvoid grid_classify_tail(void);\n"
                "void grid_impl_E49B(unsigned, RecompContFrame *);\n"
                "static void grid_impl_AC59(unsigned, uint32_t, RecompContFrame *);\n")
    if name in ("sub_0023E435", "sub_0023E49B"):
        return "#include <assert.h>\nvoid grid_classify_tail(void);\nvoid grid_impl_E49B(unsigned, RecompContFrame *);\n"
    return ""


def lower_grid(body, name):
    suffix = "loc_000F5416: ;"
    original_suffix = body[body.index(suffix):]
    for pc in ("F5182", "F51B0", "F51C0", "F527D", "F52A1", "F52B0", "F52F9", "F5355"):
        label = f"loc_000{pc}: ;"
        body = replace_once(body, label,
            label + f"\n    run_grid_second(0x{pc}, &_cont_frame, &ebp, &_fa, &_fb, &_fas, &_fbs, &_cf);\n"
                    "    goto loc_000F5416;", name)
    if body[body.index(suffix):] != original_suffix or "cont_call_000F541B" not in original_suffix:
        raise ValueError("Original street graphics-return suffix differs")
    return body


def project_grid_source(body):
    """Describe only the original outer instructions to the native group."""
    middle = f"loc_{GRID_MIDDLE:08X}: ;"
    draw = f"loc_{GRID_DRAW:08X}: ;"
    prefix, middle_label, rest = body.partition(middle)
    loop, draw_label, suffix = rest.partition(draw)
    if not middle_label or not draw_label or "cont_call_000F541B" not in suffix:
        raise ValueError("Street grid splice differs from the original labels")
    for call, resume in GRID_CRT_RETURNS.items():
        prefix = replace_once(prefix, f"    case 0x{(1 << 32) | call:X}ULL: goto cont_call_{call:08X};\n",
                              "", GRID_ENTRY)
        if (f"cont_call_{call:08X}: ;\n    RECOMP_ABI_CALL(0x0023AC50u, sub_0023AC50);" not in loop
                or f"loc_{resume:08X}: ;\n    run_grid_second(0x{resume:X}," not in loop):
            raise ValueError("Street grid CRT restore boundary changed")
    for target in GRID_POLL_TARGETS:
        for kind, prefix_code in ((2, ""), (0xA, "guest_cpu_yield(); ")):
            prefix = replace_once(prefix, f"    case 0x{(kind << 32) | target:X}ULL: "
                                  f"{prefix_code}goto loc_{target:08X};\n", "", GRID_ENTRY)
        if f"loc_{target:08X}: ;\n    run_grid_second(0x{target:X}," not in loop:
            raise ValueError("Street grid poll restore boundary changed")
    return prefix + middle + f"\n    goto loc_{GRID_DRAW:08X};\n" + draw + suffix


def project_grid_instructions(batch, row, instructions):
    """The CFG edge stands for the existing grid operation, with no guest CALL."""
    end = batch.func_db[GRID_OWNER]["end"]
    raw = batch.translator._read_func_bytes(GRID_OWNER, end)
    edits = json.dumps(row["edits"], ensure_ascii=False, separators=(",", ":")).encode()
    if (sha256(raw).hexdigest() != GRID_ORIGINAL_SHA256
            or sha256(edits).hexdigest() != GRID_EDITS_SHA256):
        raise ValueError("Street grid machine code or project edits changed")
    disassembler = batch.translator.disasm
    branch, = disassembler._cs.disasm(b"\xe9" + pack("<i", GRID_DRAW - GRID_MIDDLE - 5), GRID_MIDDLE)
    return [*(ins for ins in instructions if ins.address < GRID_MIDDLE),
            disassembler._decode_instruction(branch),
            *(ins for ins in instructions if ins.address >= GRID_DRAW)]


def lower_classifier(body, name):
    (entry, alias), = NATIVE_ENTRY_ALIASES[name].items()
    body = replace_once(body, f"void {name}(void)",
                        "static void grid_impl_E435(unsigned phase)", name)
    body = replace_once(body, "loc_0023E435: ;",
                        f"    if (phase == 1) goto loc_{entry:08X};\nloc_0023E435: ;", name)
    return body + "\n\nvoid sub_0023E435(void) { grid_impl_E435(0); }\n" \
                  f"void {alias}(void) {{ grid_impl_E435(1); }}"


def lower_policy(body, name):
    body = replace_once(body, f"void {name}(void)",
                        "void grid_impl_E49B(unsigned phase, RecompContFrame *existing)", name)
    body = replace_once(body, "loc_0023E49B: ;", """    if (phase == 3) {
        _cont_state.v_fa = 0x20; _cont_state.v_fb = 0x27f;
        _cont_state.v_fas = 0x20; _cont_state.v_fbs = 0x27f;
        _cont_state.v_cf = 0;
        goto loc_0023E4B4;
    }
loc_0023E49B: ;""", name)
    return bind_existing_policy(body + "\n\n" + NATIVE_ORDINARY_WRAPPERS[name])


def lower_sine(body, name):
    body = replace_once(body, f"void {name}(void)",
                        "static void grid_impl_AC59(unsigned phase, uint32_t ac60_word)", name)
    body = replace_once(body, "loc_0023AC59: ;", """    if (phase == 2) {
        _cont_state.v_fa = (uint16_t)ac60_word;
        _cont_state.v_fb = 0x27f;
        _cont_state.v_fas = (int16_t)ac60_word;
        _cont_state.v_fbs = 0x27f;
        _cont_state.v_cf = (uint16_t)ac60_word < 0x27f;
        recomp_cont_site(&_cont_state.frame, 0x20023AC76ULL);
        guest_cpu_yield();
        goto loc_0023AC76;
    }
    if (phase == 3) {
        _cont_state.v_fa = _cont_state.v_fb = 0;
        _cont_state.v_fas = _cont_state.v_fbs = 0;
        _cont_state.v_cf = 0;
        g_seh_ebp = _cont_state.vebp;
        recomp_cont_site(&_cont_state.frame, 0x30023AC8EULL);
        grid_impl_E49B(3, NULL);
        recomp_cont_leave(&_cont_state.frame);
        return;
    }
loc_0023AC59: ;""", name)
    return bind_existing_ac59(body + "\n\n" + NATIVE_ORDINARY_WRAPPERS[name])


def lower_entry(body, name):
    body = replace_once(body, f"void {name}(void)",
                        "static void grid_impl_AC50(unsigned phase, uint32_t entry_flags, uint32_t ac60_word)", name)
    body = replace_once(body, "int _cf = (int)(g_eflags & 1u);",
                        "int _cf = (int)((phase ? entry_flags : g_eflags) & 1u);", name)
    body = replace_once(body, "loc_0023AC50: ;", """    if (phase == 1) {
        recomp_cont_site(&_cont_frame, 0x10023AC54ULL);
        RECOMP_ABI_CALL(0x0023E435u, grid_classify_tail);
        recomp_cont_site(&_cont_frame, 0);
        goto grid_ac50_tail;
    }
    if (phase == 2 || phase == 3) {
        g_seh_ebp = ebp;
        recomp_cont_site(&_cont_frame, 0x30023AC59ULL);
        grid_impl_AC59(phase, ac60_word, NULL);
        recomp_cont_leave(&_cont_frame);
        return;
    }
loc_0023AC50: ;""", name)
    tail = "    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x30023AC59ULL);"
    body = replace_once(body, tail, "grid_ac50_tail:\n" + tail, name)
    return body + "\n\n" + NATIVE_ORDINARY_WRAPPERS[name] + "\n" \
                  "void grid_crt_generated_finish(unsigned phase, uint32_t flags, uint32_t ac60_word) {\n" \
                  "    grid_impl_AC50(phase, flags, ac60_word);\n}"


LOWERERS = {
    GRID_ENTRY: lower_grid,
    "sub_0023AC50": lower_entry,
    "sub_0023AC59": lower_sine,
    "sub_0023E435": lower_classifier,
    "sub_0023E49B": lower_policy,
}


def lower(body, name):
    if name not in LOWERERS:
        return body
    return LOWERERS[name](body, name)

SCAFFOLD = '    TitleEbpFlagFrame local_storage;\n    RecompContFrame *active=existing?existing:&local_storage.frame;\n    if(existing)assert(recomp_cont_current()==existing && existing->function==0x23AC59u && existing->local_count==7);\n    uint32_t *bound[7];\n    for(unsigned i=0;i<7;i++){\n        if(existing){\n            bound[i]=existing->relative_locals?(uint32_t*)((char*)existing+existing->locals.relative[i].offset):(uint32_t*)existing->locals.absolute[i].address;\n        }else bound[i]=(uint32_t*)((char*)&local_storage+title_ebp_flag_fields[i].offset);\n    }\n    if(!existing){'

def bind_existing_ac59(body):
    body,count=re.subn(r"static void grid_impl_AC59\(unsigned phase,\s*uint32_t ac60_word\)","static void grid_impl_AC59(unsigned phase,uint32_t ac60_word,RecompContFrame *existing)",body)
    assert count==1
    assert body.count("    TitleEbpFlagFrame _cont_state;")==1
    body=body.replace("    TitleEbpFlagFrame _cont_state;",SCAFFOLD,1)
    original="    uint64_t _cont_resume = recomp_cont_enter_relative(&_cont_state.frame, 0x0023AC59u, title_ebp_flag_fields, 7) ? _cont_state.frame.site : 0;"
    assert body.count(original)==1
    body=body.replace(original,"    }\n    uint64_t _cont_resume=existing?0:(recomp_cont_enter_relative(active,0x0023AC59u,title_ebp_flag_fields,7)?active->site:0);",1)
    fields={"vebp":(0,"uint32_t"),"v_flags":(1,"int"),"v_fa":(2,"uint32_t"),"v_fb":(3,"uint32_t"),"v_fas":(4,"int32_t"),"v_fbs":(5,"int32_t"),"v_cf":(6,"int")}
    def field(match):
        index,kind=fields[match[1]]
        return f"(*(({kind} *)bound[{index}]))"
    body=re.sub(r"_cont_state\.(vebp|v_flags|v_fas|v_fbs|v_fa|v_fb|v_cf)\b",field,body)
    body=body.replace("&_cont_state.frame","active").replace("_cont_state.frame.site","active->site")
    body+="\nvoid grid_crt_generated_resume_ac59(unsigned phase,uint32_t word,RecompContFrame *frame){ assert(phase==2 || phase==3); grid_impl_AC59(phase,word,frame); }\n"
    return body


def bind_existing_policy(body):
    schema = "    TitleFlagFrame _cont_state;"
    replacement = """    TitleFlagFrame local_storage;
    RecompContFrame *active=existing?existing:&local_storage.frame;
    if(existing)assert(recomp_cont_current()==existing && existing->function==0x23E49Bu && existing->local_count==6);
    uint32_t *bound[6];
    for(unsigned i=0;i<6;i++)bound[i]=existing?(existing->relative_locals?(uint32_t*)((char*)existing+existing->locals.relative[i].offset):(uint32_t*)existing->locals.absolute[i].address):(uint32_t*)((char*)&local_storage+title_flag_fields[i].offset);
    if(!existing){"""
    body=replace_once(body,schema,replacement,'policy frame')
    original="    uint64_t _cont_resume = recomp_cont_enter_relative(&_cont_state.frame, 0x0023E49Bu, title_flag_fields, 6) ? _cont_state.frame.site : 0;"
    body=replace_once(body,original,"    }\n    uint64_t _cont_resume=existing?0:(recomp_cont_enter_relative(active,0x23E49Bu,title_flag_fields,6)?active->site:0);",'policy enter')
    body=body.replace('    if (phase == 3) {','    if (phase == 3) {\n        if(!existing){',1).replace('        goto loc_0023E4B4;','        }\n        goto loc_0023E4B4;',1)
    fields={'v_flags':(0,'int'),'v_fa':(1,'uint32_t'),'v_fb':(2,'uint32_t'),'v_fas':(3,'int32_t'),'v_fbs':(4,'int32_t'),'v_cf':(5,'int')}
    def field(match):
        index,kind=fields[match[1]]
        return f"(*(({kind} *)bound[{index}]))"
    body=re.sub(r'_cont_state\.(v_flags|v_fas|v_fbs|v_fa|v_fb|v_cf)\b',field,body)
    body=body.replace('&_cont_state.frame','active')
    return body+"\nvoid grid_crt_generated_resume_tail(RecompContFrame *frame){assert(frame->function==0x23E49Bu && recomp_cont_current()==frame);grid_impl_E49B(3,frame);}\n"
