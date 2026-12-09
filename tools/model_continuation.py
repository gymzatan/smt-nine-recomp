"""Use static save-state field descriptions for measured native functions."""
import re


FRAME_POINTER_FUNCTIONS = frozenset({
    "sub_001BE219", "sub_001B354E", "sub_001B3264",
    "sub_002FF890", "sub_002FF4C0", "sub_002A51B2", "sub_002A695C",
    "sub_002A6881", "sub_002A7946", "sub_002A7A07", "sub_0023AC59",
    "sub_0029F538", "sub_0029F556",
})
# Only measured callees use a static local table. Keep the generated field order.
EXTRA_FIELDS = {
    "sub_002FF890": ("_cont_target_002FF947",),
    "sub_002FF4C0": ("_cont_target_002FF4C6",),
    "sub_0029D846": ("_cont_target_0029D85A", "_cont_esp_0029D85A"),
    "sub_0029EEF6": ("_cont_target_0029EF11", "_cont_esp_0029EF11",
                     "_cont_target_0029EF3B", "_cont_esp_0029EF3B"),
    "sub_0029F090": ("_cont_target_0029F0AB", "_cont_esp_0029F0AB",
                     "_cont_target_0029F0D5", "_cont_esp_0029F0D5"),
    "sub_002A51B2": ("_cont_target_002A51D8", "_cont_esp_002A51D8"),
    "sub_002A51E5": ("_cont_target_002A51F0", "_cont_esp_002A51F0"),
    "sub_002A695C": tuple(f"_cont_fault_{field}_{site}"
                          for site in ("002A69F2", "002A6AAB")
                          for field in ("code", "address", "ebp", "result")),
}
FIELDS = (("_flags", "int"), ("_fa", "uint32_t"), ("_fb", "uint32_t"),
          ("_fas", "int32_t"), ("_fbs", "int32_t"), ("_cf", "int"))
FRAME_POINTER_FIELDS = (("ebp", "uint32_t"),) + FIELDS
CARRY_FIELDS = (("_cf", "int"),)
PARTIAL_FLAGS = {
    "sub_0029F538": CARRY_FIELDS, "sub_0029F556": CARRY_FIELDS,
    "sub_0029E074": FIELDS[1:], "sub_0029E0EC": CARRY_FIELDS,
}
FUNCTIONS = FRAME_POINTER_FUNCTIONS | EXTRA_FIELDS.keys() | PARTIAL_FLAGS.keys() | {
    "sub_0029DF59",
    "sub_00016750", "sub_00016900", "sub_00016A40", "sub_00017A70",
    "sub_00017B30", "sub_002175D5", "sub_0023B0B7", "sub_0023B0DE",
    "sub_0023BCAF", "sub_0023E124", "sub_00243A0D", "sub_0023E49B",
}


def _declarations(type_name, table_name, fields):
    return ("typedef struct {\n    RecompContFrame frame;\n"
            + "".join(f"    {kind} v{name};\n" for name, kind in fields)
            + f"}} {type_name};\nstatic const RecompContLocalOffset {table_name}[] = {{\n"
            + "".join(f'    {{"{name}", offsetof({type_name}, v{name}), sizeof({kind})}},\n'
                      for name, kind in fields)
            + "};\n")


_LAYOUT_NAMES = {
    FIELDS: ("TitleFlagFrame", "title_flag_fields"),
    FRAME_POINTER_FIELDS: ("TitleEbpFlagFrame", "title_ebp_flag_fields"),
    CARRY_FIELDS: ("TitleCarryFrame", "title_carry_fields"),
    (("ebp", "uint32_t"),) + CARRY_FIELDS: ("TitleEbpCarryFrame", "title_ebp_carry_fields"),
    FIELDS[1:]: ("TitleCompareFrame", "title_compare_fields"),
}
DECLARATIONS = _declarations(*_LAYOUT_NAMES[FIELDS], FIELDS)
FRAME_POINTER_DECLARATIONS = _declarations(*_LAYOUT_NAMES[FRAME_POINTER_FIELDS], FRAME_POINTER_FIELDS)


def _fields(name):
    base = PARTIAL_FLAGS.get(name, FIELDS)
    if name in FRAME_POINTER_FUNCTIONS:
        base = (("ebp", "uint32_t"),) + base
    return base + tuple((field, "uint32_t") for field in EXTRA_FIELDS.get(name, ()))


def _layout(name, fields):
    if name in EXTRA_FIELDS:
        return "Frame_" + name, "fields_" + name
    return _LAYOUT_NAMES[fields]


def declarations(name):
    fields = _fields(name)
    return _declarations(*_layout(name, fields), fields)


_COMPARE_DECL = """    uint32_t _fa = 0, _fb = 0;
    int32_t _fas = 0, _fbs = 0;
    (void)_fa; (void)_fb; (void)_fas; (void)_fbs;"""
_CARRY_DECL = "    int _cf = (int)(g_eflags & 1u); /* carry flag */"
_COMPARE_INIT = "    _fa = 0; _fb = 0;\n    _fas = 0; _fbs = 0;"
_CARRY_INIT = "    _cf = (int)(g_eflags & 1u);"
_ORIGINAL_FLAGS = "\n".join(("    int _flags = 0; /* fallback flag var */", _COMPARE_DECL, _CARRY_DECL))
_INIT_FLAGS = "\n".join(("    _flags = 0;", _COMPARE_INIT, _CARRY_INIT))
_FLAG_INIT_BY_FIELDS = {
    FIELDS: (_ORIGINAL_FLAGS, _INIT_FLAGS),
    FIELDS[1:]: (_COMPARE_DECL + "\n" + _CARRY_DECL, _COMPARE_INIT + "\n" + _CARRY_INIT),
    CARRY_FIELDS: (_CARRY_DECL, _CARRY_INIT),
}


def _table(fields):
    return ("    RecompContFrame _cont_frame;\n    const RecompContLocal _cont_locals[] = {\n"
            + "".join(f'        {{"{name}", &{name}, sizeof {name}}},\n' for name, _ in fields)
            + "    };\n")


_FIELD_NAMES = {field for field, _ in FRAME_POINTER_FIELDS}
_FIELD_NAMES.update(field for group in EXTRA_FIELDS.values() for field in group)
# Archive names in literals and instruction descriptions in comments stay intact.
_TOKENS = re.compile(r'''/\*[\s\S]*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\b(?:'''
                     + "|".join(sorted(_FIELD_NAMES | {"_cont_frame"})) + r")\b")


def _relative_entry(address, table_name, count):
    return (f"    uint64_t _cont_resume = recomp_cont_enter_relative(&_cont_frame, {address}, "
            f"{table_name}, {count}) ? _cont_frame.site : 0;")


def native_view(body, name):
    """Present the existing relative archive layout to native metadata analysis."""
    if name not in FUNCTIONS or "recomp_cont_enter_relative(&_cont_state.frame" not in body:
        return body
    fields = _fields(name)
    _, table_name = _layout(name, fields)
    address = "0x" + name.removeprefix("sub_") + "u"
    relative = _relative_entry(address, table_name, len(fields)).replace("_cont_frame", "_cont_state.frame")
    if body.count(relative) != 1:
        raise ValueError("Native relative continuation layout changed in " + name)
    ordinary = _table(fields) + (
        f"    uint64_t _cont_resume = recomp_cont_enter(&_cont_frame, {address}, _cont_locals, {len(fields)});")
    body = body.replace(relative, ordinary)
    fields_by_member = {"_cont_state.v" + field: field for field, _ in fields}
    fields_by_member["_cont_state.frame"] = "_cont_frame"
    tokens = re.compile(_TOKENS.pattern.split(r"\b(?:", 1)[0] +
                        r"\b(?:" + "|".join(map(re.escape, fields_by_member)) + r")\b")
    return tokens.sub(lambda token: fields_by_member.get(token[0], token[0]), body)


def lower(body, name):
    address = "0x" + name.removeprefix("sub_") + "u"
    fields = _fields(name)
    count = len(fields)
    table = _table(fields)
    has_ebp = name in FRAME_POINTER_FUNCTIONS
    frame_type, table_name = _layout(name, fields)
    members = {field: "_cont_state.v" + field for field, _ in fields}
    members["_cont_frame"] = "_cont_state.frame"
    frame_decl = f"    {frame_type} _cont_state;\n"
    if has_ebp:
        original_ebp = "    uint32_t ebp = 0;\n    ebp = g_ebp;"
        if body.count(original_ebp) != 1:
            raise ValueError("Frame pointer initialization layout changed in " + name)
        body = body.replace(original_ebp, frame_decl + "    ebp = g_ebp;")
    original_flags, init = _FLAG_INIT_BY_FIELDS[PARTIAL_FLAGS.get(name, FIELDS)]
    if not has_ebp:
        init = frame_decl + init
    for field in EXTRA_FIELDS.get(name, ()):
        original = f"    uint32_t {field} = 0;"
        if body.count(original) != 1:
            raise ValueError("Continuation local initialization layout changed in " + name)
        body = body.replace(original, f"    {field} = 0;")
    enter = f"    uint64_t _cont_resume = recomp_cont_enter(&_cont_frame, {address}, _cont_locals, {count});"
    if body.count(original_flags) != 1 or body.count(table + enter) != 1:
        raise ValueError("Continuation layout changed in " + name)
    relative = _relative_entry(address, table_name, count)
    body = body.replace(original_flags, init).replace(table + enter, relative)
    return _TOKENS.sub(lambda token: members.get(token[0], token[0]), body)
