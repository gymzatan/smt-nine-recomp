"""Validate targeted project edits without locking the entire generated body."""
from pathlib import Path
from types import SimpleNamespace
import importlib.util,json,sys
import pytest

ROOT=Path(__file__).resolve().parents[1]


def test_native_group_exit_codes_are_distinct(generator):
    exit_codes = {
        name: value for name, value in vars(generator.native_x64_group).items()
        if name.endswith("_EXIT") and isinstance(value, int)
    }
    assert len(exit_codes) == len(set(exit_codes.values())), exit_codes
    assert generator.native_x64_group._SOUND_SSE_IN_FRAME not in exit_codes.values()


def test_model_flags_resume_at_full_site_and_keep_archived_names(generator):
    model = generator.model_continuation
    name = "sub_00016900"
    # A successful relative restore returns a boolean. The dispatcher needs
    # the full saved site, including the high bits identifying the operation.
    enter = "    uint64_t _cont_resume = recomp_cont_enter(&_cont_frame, 0x00016900u, _cont_locals, 6);"
    body = (model._ORIGINAL_FLAGS + "\n" + model._table(model.FIELDS) + enter
            + '\n    _fa = 1; /* _fa */\n    log_name("_fa");')
    result = model.lower(body, name)
    assert "? _cont_state.frame.site : 0;" in result
    assert '_cont_state.v_fa = 1; /* _fa */\n    log_name("_fa");' in result
    with pytest.raises(ValueError, match="layout changed"):
        model.lower(body.replace("sizeof _cf", "sizeof _fa"), name)

def test_native_view_reuses_the_relative_continuation_schema(generator):
    model = generator.model_continuation
    name = "sub_002FF4C0"
    fields = model._fields(name)
    table = model._table(fields)
    enter = "    uint64_t _cont_resume = recomp_cont_enter(&_cont_frame, 0x002FF4C0u, _cont_locals, 8);"
    before = ("    uint32_t ebp = 0;\n    ebp = g_ebp;\n" + model._ORIGINAL_FLAGS
              + "\n    uint32_t _cont_target_002FF4C6 = 0;\n" + table + enter
              + "\n    g_seh_ebp = ebp; _cont_target_002FF4C6 = eax;\n"
              + '    trace_name("_cont_state.vebp");')
    relative = model.lower(before, name)
    view = model.native_view(relative, name)
    assert table + enter in view
    assert "g_seh_ebp = ebp; _cont_target_002FF4C6 = eax;" in view
    assert 'trace_name("_cont_state.vebp");' in view
    with pytest.raises(ValueError, match="Native relative continuation layout changed"):
        model.native_view(relative.replace("fields_sub_002FF4C0, 8", "fields_sub_002FF4C0, 7"), name)


@pytest.mark.parametrize("name", ["sub_001BE219", "sub_001B354E", "sub_001B3264"])
def test_gain_frames_keep_guest_ebp_and_all_resume_sites(generator, name):
    model = generator.model_continuation
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(r for r in recipe["functions"] if r["name"] == name)
    body = generator.apply_project_edits(local_function_source(generator, row), row)
    result = model.lower(body, name)

    def resume_cases(source):
        return [line for line in source.splitlines() if line.strip().startswith("case ")]

    assert resume_cases(result) == resume_cases(body)
    assert "_cont_state.vebp = g_ebp;" in result
    assert "title_ebp_flag_fields, 7) ? _cont_state.frame.site : 0;" in result
    assert '    {"ebp", offsetof(TitleEbpFlagFrame, vebp), sizeof(uint32_t)},' in model.FRAME_POINTER_DECLARATIONS
    assert "const RecompContLocal _cont_locals[]" not in result
    with pytest.raises(ValueError, match="layout changed"):
        model.lower(body.replace('{"ebp", &ebp, sizeof ebp}', '{"ebp", &_fa, sizeof ebp}'), name)


@pytest.fixture
def generator():
    sys.path.insert(0,str(ROOT/'tools'))
    spec=importlib.util.spec_from_file_location('project_generator',ROOT/'tools/generate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

def test_edits_allow_unrelated_generated_changes(generator):
    row={'name':'sub_test','edits':[[4,'old','new','0123',' end']]}
    assert generator.apply_project_edits('0123old end changed elsewhere',row)=='0123new end changed elsewhere'
    with pytest.raises(ValueError,match='context differs'):
        generator.apply_project_edits('0123BAD end changed elsewhere',row)


def test_native_plan_reports_project_requirements_across_the_region(generator, monkeypatch):
    decoded = {0x1000: [], 0x1100: []}
    recipe = {
        "manual_protected": [0x1100],
        "functions": [{"address": 0x1000, "edits": ["edited"]}, {"address": 0x1100, "edits": []}],
    }
    monkeypatch.setattr(generator.native_x64_group, "discover", lambda *args, **kwargs: decoded)
    monkeypatch.setattr(generator, "_reviewed_native_edits", lambda *args: False)

    with pytest.raises(ValueError) as error:
        generator._native_plan(None, recipe, 0x1000)
    assert str(error.value).splitlines() == [
        "Native region needs project edit review at 0x1000",
        "Native region needs project edit review at 0x1100",
    ]

    recipe["manual_protected"].clear()
    monkeypatch.setattr(generator, "_reviewed_native_edits", lambda *args: True)
    assert generator._native_plan(None, recipe, 0x1000) == (decoded, False)


def test_native_plan_decodes_shared_callees_once(generator, monkeypatch):
    g = generator.native_x64_group
    roots = (0x1000, 0x1100)
    callee = 0x1200
    instructions = {
        address: [SimpleNamespace(address=address, end_address=address + 5, mnemonic="call",
                                  is_call=True, call_target=callee)]
        for address in roots
    }
    instructions[callee] = [SimpleNamespace(address=callee, mnemonic="ret", is_call=False, is_branch=False)]
    batch = SimpleNamespace(
        func_db={address: {"end": address + 5} for address in instructions},
        translator=SimpleNamespace(lifter=SimpleNamespace(SETJMP_FN=None, LONGJMP_FN=None)),
    )
    recipe = {
        "manual_protected": [],
        "functions": [{"address": address, "edits": []} for address in instructions],
    }
    decoded = []

    def decode(batch, address, terminal_cells):
        decoded.append(address)
        return instructions[address]

    monkeypatch.setattr(g, "_decode_function", decode)
    region, reviewed = generator._native_plan(batch, recipe, roots)
    assert region == instructions
    assert not reviewed
    assert decoded == [*roots, callee]


def test_imported_helper_keeps_the_shared_dispatch_table_sorted(generator, monkeypatch):
    changed, helper, last = 0x1000, 0x1200, 0x1400
    instructions = [object()]
    recipe = {"functions": [{"address": changed, "edits": ["replaced"]}],
              "dispatch": [("00001000", "sub_00001000"), ("00001400", "sub_00001400")]}
    imported = SimpleNamespace(func_db={changed: {}, helper: {}},
        translator=SimpleNamespace(_recovered_cfg={helper: {"instructions": instructions}}))
    shared = SimpleNamespace(func_db={}, translator=SimpleNamespace(_recovered_cfg={}))
    monkeypatch.setattr(generator.native_x64_group, "_decode_function",
                        lambda batch, entry, terminals: [entry])

    _, decoded = generator._bind_imported_code(recipe, shared, (imported, {changed}, {helper: {}}, []), {})
    assert decoded == {changed: [changed], helper: instructions}
    assert [int(address, 16) for address, _ in recipe["dispatch"]] == [changed, helper, last]
    assert recipe["functions"][0]["edits"] == []
    assert shared.translator._recovered_cfg[helper]["instructions"] is instructions
    with pytest.raises(ValueError, match="duplicates an existing dispatch identity"):
        generator._bind_imported_code(recipe, shared, (imported, set(), {helper: {}}, []), {})


def test_imported_body_has_no_continuation_for_a_skipped_neighbor(generator,monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start,call,target = 0x1000,0x1002,0x1008
    raw = bytes.fromhex("eb05 e801000000 c3 c3")
    rows = {start:{"start":f"{start:#x}","end":target},
            target:{"start":f"{target:#x}","end":target+1}}
    monkeypatch.setattr(generator.config,"_SECTIONS",
                        [generator.config.Section(".text",start,len(raw),0,len(raw),True)])
    translator = FunctionTranslator(raw,rows,seh_prolog=0,seh_epilog=0,continuations=True)
    batch = SimpleNamespace(translator=translator,func_db=rows,
                            translate_single=lambda pc:translator.translate_function(pc,rows[pc]))
    assert f"cont_call_{call:08X}" in batch.translate_single(start)
    reachable = generator.native_x64_group._decode_function(batch,start)
    assert [ins.address for ins in reachable]==[start,0x1007]
    body = generator._lift_imported_body(batch,start,reachable)
    assert f"cont_call_{call:08X}" not in body
    assert "loc_00001007" in body and not translator._recovered_cfg


def test_native_plan_uses_imported_cave_and_discovers_its_callee(generator, monkeypatch):
    from struct import pack
    from tools.recomp.disasm import Disassembler

    entry, cave, helper = 0x1000, 0x1100, 0x1200
    patched = bytearray(cave - entry + 6)
    patched[:5] = b"\xe9" + pack("<i", cave - (entry + 5))
    patched[cave - entry:] = b"\xe8" + pack("<i", helper - (cave + 5)) + b"\xc3"
    decoder = Disassembler()
    recovered = decoder.disassemble_cfg(bytes(patched), entry, entry + len(patched), [entry])
    leaf = decoder.disassemble_cfg(b"\xc3", helper, helper + 1, [helper])
    batch = SimpleNamespace(
        func_db={entry: {"end": entry + 5}, helper: {"end": helper + 1}},
        translator=SimpleNamespace(lifter=SimpleNamespace(SETJMP_FN=None, LONGJMP_FN=None)),
    )
    recipe = {"manual_protected": [], "functions": [
        {"address": address, "edits": []} for address in batch.func_db
    ]}

    def decode_unmodified(batch, address, terminal_cells):
        assert address == helper
        return leaf

    monkeypatch.setattr(generator.native_x64_group, "_decode_function", decode_unmodified)
    region, _ = generator._native_plan(batch, recipe, {entry},
                                       imported_instructions={entry: recovered})
    assert [instruction.address for instruction in region[entry]] == [entry, cave, cave + 5]
    assert region[helper] == leaf


def test_native_crt_jump_uses_the_original_continuations(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    start, setjmp, longjmp = 0x1000, 0x1100, 0x1200
    save_site, jump_site = 0x1008, 0x101B

    def call(pc, target):
        return b"\xe8" + pack("<i", target - pc - 5)

    caller = (bytes.fromhex("55 8bec 6800601000") + call(save_site, setjmp)
              + bytes.fromhex("83c404 85c0 750c 6a00 6800601000") + call(jump_site, longjmp)
              + bytes.fromhex("5d c3"))
    helper = bytes.fromhex("31c0 c3")
    program = caller.ljust(setjmp - start, b"\x90") + helper
    rows = {pc: {"address": pc, "start": hex(pc), "end": pc + len(code), "edits": []}
            for pc, code in ((start, caller), (setjmp, helper))}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True,
                                    setjmp_fn=setjmp, longjmp_fn=longjmp)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, start, rows)
    assert decoded.keys() == {start, setjmp}
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    receipt = native.generate(batch, tmp_path, start, bodies, decoded=decoded)
    assert receipt["crt_nonlocal_jumps"] == {"0x1008": "setjmp", "0x101b": "longjmp"}

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "native_setjmp_call_00001008 LABEL BYTE" in assembly
    assert " DD 0100Dh,guest_0000100D-guest_entry_table" in assembly
    assert "native_jump_value_0000101B LABEL BYTE" in assembly
    assert "native_access_0000101B LABEL BYTE" not in assembly
    metadata = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert '"_cont_jump_buffer_00001008"' in metadata
    assert '"_cont_longjmp_value_0000101B"' in metadata


def test_native_private_ebp_survives_gpr_tail_and_deferred_frame(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    start, tail, scratch, leaf, deferred = 0x1000, 0x1100, 0x1200, 0x1300, 0x1400

    def branch(op, pc, target):
        return bytes((op,)) + pack("<i", target - pc - 5)

    machine = {
        start: (bytes.fromhex("55 bd44512102") + branch(0xe8, 0x1006, tail)
                + bytes.fromhex("892d00610000 5d c3")),
        tail: branch(0xe9, tail, scratch),
        scratch: bytes.fromhex("892d04610000 45") + branch(0xe9, 0x1207, leaf),
        leaf: bytes.fromhex("b902000000 4975fd c3"),
        deferred: (bytes.fromhex("8bc5 55 8bec") + branch(0xe8, 0x1405, leaf)
                   + bytes.fromhex("892d08610000 5d c3")),
    }
    program = bytearray(b"\x90" * 0x500)
    functions = {}
    for pc, code in machine.items():
        program[pc - start:pc - start + len(code)] = code
        functions[pc] = {"address": pc, "name": f"sub_{pc:08X}", "end": pc + len(code), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(program), 0, len(program), True)])
    translator = FunctionTranslator(bytes(program), functions, seh_prolog=0, seh_epilog=0, continuations=True,
                                    abi_db={scratch: {"frame_type": "standard_frame"}})
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    roots = {start, deferred}
    decoded = native.discover(batch, roots, functions)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in functions.items()}
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded)

    assert scope["preserved_frame_calls"] == ["0x1006"]
    assert "0x1403" in scope["crt_frame_publications"]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    call = assembly.split("guest_00001006:", 1)[1].split("guest_0000100B:", 1)[0]
    ret = assembly.split("\nreturn_0000100B:", 1)[1].split("jmp guest_0000100B", 1)[0]
    tail_path = assembly.split("guest_00001100:", 1)[1].split("guest_00001200:", 1)[0]
    assert "mov ebp," not in call
    assert "mov ebp," in ret
    assert " add al,07Fh\n sahf\n mov rax,r11\n" in ret
    assert " push rax" not in ret
    assert "popfq" not in ret
    assert "mov ebp," in tail_path


def test_native_imported_helper_reads_the_live_caller_frame(generator,monkeypatch,tmp_path):
    import re
    from tools.recomp.translator import FunctionTranslator

    caller,helper = 0x1000,0x1010
    machine = bytes.fromhex("55 bd78563412 e805000000 5d c3 909090 d94508 ddd8 c3")
    end = caller+len(machine)
    rows = {pc:{"address":pc,"start":hex(pc),"end":stop,"edits":[]}
            for pc,stop in ((caller,0x100d),(helper,end))}
    monkeypatch.setattr(generator.config,"_SECTIONS",
                        [generator.config.Section(".text",caller,len(machine),0,len(machine),True)])
    translator = FunctionTranslator(machine,rows,seh_prolog=0,seh_epilog=0,continuations=True)
    helper_instructions = translator.disasm.disassemble_function(machine[helper-caller:],helper,end)
    translator._recovered_cfg[helper] = {"instructions":helper_instructions,"end":end,"jump_tables":{},
                                         "imported_helper":True}
    batch = SimpleNamespace(func_db=rows,translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch,{caller},rows,imported_instructions={helper:helper_instructions})
    bodies = {pc:translator.translate_function(pc,row) for pc,row in rows.items()}
    scope = native.generate(batch,tmp_path,{caller},bodies,decoded=decoded)
    assert scope["live_imported_frame_calls"]==["0x1006"]
    asm = (tmp_path/"group.asm").read_text(encoding="utf-8")
    call = asm.split("guest_00001006:",1)[1].split("guest_0000100B:",1)[0]
    assert re.search(r" mov \[r14\+\d+\],ebp\n jmp guest_00001010",call)
    assert " mov ebp,[r14+" not in call


def test_native_frameless_standard_call_preserves_the_guest_stack_frame(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    root, frameless, callee = 0x1000, 0x1100, 0x1200

    def call(pc, target):
        return b"\xe8" + pack("<i", target - pc - 5)

    code = {
        root: (bytes.fromhex("55 bd44512102") + call(0x1006, frameless)
               + call(0x100b, callee) + bytes.fromhex("5d c3")),
        frameless: call(frameless, callee) + b"\xc3",
        callee: bytes.fromhex("55 8bec 8b4500 c9 c3"),
    }
    program = bytearray(b"\x90" * 0x300)
    functions = {}
    for pc, instructions in code.items():
        program[pc - root:pc - root + len(instructions)] = instructions
        functions[pc] = {"address": pc, "name": f"sub_{pc:08X}",
                         "end": pc + len(instructions), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", root, len(program), 0, len(program), True),
    ])
    translator = FunctionTranslator(bytes(program), functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    bodies = {pc: translator.translate_function(pc, row) for pc, row in functions.items()}
    scope = native.generate(batch, tmp_path, {root}, bodies)

    assert "0x100b" in scope["published_frame_calls"]
    assert "0x1100" not in scope["published_frame_calls"]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    bound = assembly.split("guest_0000100B:", 1)[1].split("guest_00001010:", 1)[0]
    ordinary = assembly.split("guest_00001100:", 1)[1].split("guest_00001105:", 1)[0]
    assert "mov ebp," in bound
    assert "mov ebp," not in ordinary


@pytest.mark.parametrize("framed", (False, True))
def test_native_tail_preserves_the_physical_caller_frame(generator, monkeypatch, tmp_path, framed):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    root, forwarder, callee = 0x1000, 0x1100, 0x1200
    call = bytes.fromhex("55 8bec e8") + pack("<i", forwarder - root - 8)
    prologue = bytes.fromhex("55 8bec 5d") if framed else b""
    jump = forwarder + len(prologue)
    entries = {
        root: call + bytes.fromhex("8bc5 c9 c3"),
        forwarder: prologue + b"\xe9" + pack("<i", callee - jump - 5),
        callee: bytes.fromhex("55 8bec 8bc5 c9 c3"),
    }
    machine = bytearray(b"\x90" * 0x300)
    functions = {}
    for pc, code in entries.items():
        machine[pc - root:pc - root + len(code)] = code
        functions[pc] = {"address": pc, "end": pc + len(code), "name": f"sub_{pc:08X}", "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", root, len(machine), 0, len(machine), True)])
    translator = FunctionTranslator(bytes(machine), functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, {root}, functions)
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in decoded}
    native.generate(batch, tmp_path, {root}, bodies, decoded=decoded)

    asm = (tmp_path / "group.asm").read_text()
    tail_block = asm.split(f"guest_{jump:08X}: ; jmp", 1)[1].split("jmp guest_00001200", 1)[0]
    unwind = asm.split(f"unwind_tail_{jump:08X}:\n", 1)[1].split("jmp return_from_00001100", 1)[0]
    assert ("mov ebp,[r14+" in tail_block) == framed
    if framed:
        saved_base = next(line.strip().removeprefix("mov ebp,")
                          for line in unwind.splitlines() if line.startswith(" mov ebp,"))
        assert f"mov {saved_base},ebp" in tail_block
    else:
        assert "mov ebp," not in unwind


@pytest.mark.parametrize("divide", [False, True])
def test_native_final_debug_byte_uses_the_c_frame_exit(generator, monkeypatch, tmp_path, divide):
    from tools.recomp.translator import FunctionTranslator

    start, callee = 0x1000, 0x1100
    prefix = bytes.fromhex("31d2 f7f1") if divide else b""
    trap = start + len(prefix) + 5
    caller = prefix + b"\xe8" + (callee - trap).to_bytes(4, "little") + b"\xcc"
    leaf = bytes.fromhex("40 c3")
    program = caller.ljust(callee - start, b"\x90") + leaf
    rows = {pc: {"address": pc, "start": hex(pc), "end": pc + len(code), "edits": []}
            for pc, code in ((start, caller), (callee, leaf))}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    scope = native.generate(batch, tmp_path, start, bodies)
    assert scope["implicit_debug_returns"] == [hex(trap)]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert f"guest_{trap:08X}: ; int3" in assembly
    assert f"native_access_{trap:08X}" not in assembly
    bodies[start] = bodies[start].replace("/* int3: debug-trap slide byte, stepped over */",
                                         "xbox_CpuCli();")
    with pytest.raises(ValueError, match=f"falls through region at {trap:#x}"):
        native.generate(batch, tmp_path, start, bodies)


def test_native_shared_final_debug_byte_requires_each_c_frame_exit(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start, alias, trap, callee = 0x1000, 0x1001, 0x1006, 0x1100
    caller = b"\x90\xe8" + (callee - trap).to_bytes(4, "little") + b"\xcc"
    leaf = bytes.fromhex("40 c3")
    program = caller.ljust(callee - start, b"\x90") + leaf
    functions = {pc: {"address": pc, "start": hex(pc), "end": end, "edits": []}
                 for pc, end in ((start, trap + 1), (alias, trap + 1), (callee, callee + len(leaf)))}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    bodies = {pc: translator.translate_function(pc, row) for pc, row in functions.items()}

    scope = native.generate(batch, tmp_path, {start, alias}, bodies)
    assert scope["implicit_debug_returns"] == [hex(trap)]
    assert scope["shared_instructions"][hex(trap)] == [hex(start), hex(alias)]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    before_return = assembly.split(f"guest_{trap:08X}: ; int3", 1)[1].split(
        f" jmp return_from_shared_{trap:08X}", 1)[0]
    assert before_return.count(" mov r11,rax\n seto al\n lahf\n") == 1
    assert "pushfq" not in before_return
    assert "lea r12d" not in before_return
    assert f"return_from_shared_{trap:08X}:" in assembly

    changed = bodies[alias].replace("/* int3: debug-trap slide byte, stepped over */",
                                    "xbox_CpuCli();")
    assert changed != bodies[alias]
    with pytest.raises(ValueError, match=f"falls through region at {trap:#x}"):
        native.generate(batch, tmp_path, {start, alias}, {**bodies, alias: changed})


@pytest.mark.parametrize("opcode", ["dbf1", "dff1", "dbe9", "dfe9"])
def test_native_x87_eflags_compare_keeps_opcode_and_branch(generator, monkeypatch, tmp_path, opcode):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex(f"d9e8 d9ee {opcode} 7301 90 c3")
    row = {"address": start, "start": hex(start), "end": start + len(raw), "edits": []}
    functions = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    scope = native.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)})

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    body = assembly.split("guest_00001004:", 1)[1].split("guest_00001008:", 1)[0]
    instruction = " db " + ",".join(native.imm(byte) for byte in bytes.fromhex(opcode))
    assert f"{instruction}\n mov r8d," in body
    assert " jae guest_00001009" in body
    assert scope["fault_sites"]["native_fp_00001004"]["pc"] == hex(start + 4)


def test_native_fldcw_uses_the_private_raw_control_word(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("d96d0c c3")  # FLDCW [EBP + 12]; RET
    row = {"address": start, "start": hex(start), "end": start + len(raw), "edits": []}
    functions = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    scope = native.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)})

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    body = assembly.split("guest_00001000:", 1)[1].split("guest_00001003:", 1)[0]
    commands = body.splitlines()
    wait = commands.index("native_fp_00001000 LABEL BYTE")
    read = commands.index("native_access_00001000 LABEL BYTE")
    control = f"WORD PTR [r14+{native._RAW_CONTROL_AT}]"
    assert wait < read and commands[wait + 1] == " fwait"
    assert commands[read + 1].startswith(" mov r13w,")
    assert commands[read + 2:read + 4] == [f" mov {control},r13w", f" fldcw {control}"]
    assert f"[rsp+{native._CONTROL_SCRATCH_AT}]" not in body
    for name in ("native_fp_00001000", "native_access_00001000"):
        assert scope["fault_sites"][name]["pc"] == hex(start)


def test_native_x87_reset_replaces_the_entry_state_before_later_memory_faults(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("d9e8 dbe3 a100400000 c3")  # FLD1; FNINIT; MOV EAX,[4000h]; RET
    row = {"address": start, "start": hex(start), "end": start + len(raw), "edits": []}
    functions = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    source = translator.translate_function(start, row)
    assert "recomp_fp_reset(); /* x87 initialize */" in source
    scope = native.generate(batch, tmp_path, start, {start: source})

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    reset = assembly.split("guest_00001002: ; fninit", 1)[1].split("guest_00001004:", 1)[0]
    for line in native._x87_reset_lines():
        assert line in reset
    assert "native_access_00001004 LABEL BYTE" in assembly
    assert "native_retry_00001004" not in assembly
    assert "native_fp_00001002 LABEL BYTE" not in assembly
    reset_history = scope["fault_sites"]["native_access_00001004"]["prior_x87_history"]
    assert scope["x87_histories"][reset_history] == ["entry"]
    assert scope["x87_normal_exit_histories"]["0x1009"] == reset_history
    assert scope["x87_histories"].count(["entry"]) == 1


def test_native_cpu_control_preserves_sti_boundary_with_windows_helpers(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    program = bytes.fromhex("fa 0f09 fb 50 58 c3")  # cli; wbinvd; sti; push eax; pop eax; ret
    row = {"address": entry, "start": hex(entry), "end": entry + len(program), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", entry, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)

    native = generator.native_x64_group
    body = translator.translate_function(entry, row)
    scope = native.generate(batch, tmp_path, entry, {entry: body})
    assert scope["cpu_control_operations"] == {"0x1000": "cli", "0x1001": "wbinvd", "0x1003": "sti"}
    assert scope["sti_shadow_releases"] == ["0x1005"]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    ordered = ("call native_cpu_control_cli", "call native_cpu_control_wbinvd", "call native_cpu_control_sti",
               "guest_00001004:", "guest_00001005:", "call native_cpu_control_release_sti")
    positions = [assembly.index(line) for line in ordered]
    assert positions == sorted(positions)
    assert " call xbox_WriteBackInvalidate" in assembly
    changed = body.replace("xbox_CpuCompleteStiShadow();", "")
    assert changed != body
    with pytest.raises(ValueError, match="Native CPU control operations changed"):
        native.generate(batch, tmp_path, entry, {entry: changed})


def test_native_divide_includes_the_same_exception_only_entries_as_c(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    # jmp divide; mov eax, 0x12345678; call helper; ret; divide: div ecx; ret
    program = bytes.fromhex("eb0b b878563412 e8f4000000 c3 f7f1 c3")
    helper = bytes.fromhex("40 c3")
    rows = {address: {"address": address, "start": hex(address), "end": address + len(code),
                      "name": f"sub_{address:08X}", "edits": []}
            for address, code in ((entry, program), (0x1100, helper))}
    image = program.ljust(0x100, b"\x90") + helper
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", entry, len(image), 0, len(image), True)])
    translator = FunctionTranslator(image, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, rows[address]))

    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    bodies = {address: batch.translate_single(address) for address in decoded}
    scope = native.generate(batch, tmp_path, entry, bodies, decoded=decoded)

    assert decoded.keys() == rows.keys()
    assert scope["integer_divides"]["0x100d"]["resume"] == [
        "0x1000", "0x1002", "0x1007", "0x100c", "0x100d", "0x100f"]
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "guest_00001002:" in asm and "guest_00001100:" in asm


@pytest.mark.parametrize("divisor,opcode,folded", [(3, "b9 f7f9", True),
                                                   (4, "b9 f7f9", False),
                                                   (3, "ba f7fa", False)])
def test_native_signed_divide_by_three_keeps_mid_instruction_group_entries(
        generator, monkeypatch, tmp_path, divisor, opcode, folded):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    move, divide = opcode.split()
    # JNZ can enter at MOV with any high half in EDX. That path, and a
    # restored PC at the IDIV itself, must retain full hardware semantics.
    program = bytes.fromhex("7501 99 " + move) + divisor.to_bytes(4, "little") + bytes.fromhex(divide + " c3")
    row = {"address": entry, "start": hex(entry), "end": entry + len(program), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", entry, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    scope = native.generate(batch, tmp_path, entry, {entry: translator.translate_function(entry, row)})

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    ordinary = assembly.partition("guest_00001002:")[2].partition("guest_00001003:")[0]
    if folded:
        assert " movsxd r10,eax\n lahf\n seto al\n imul r11,r10,055555556h\n" in ordinary
        assert " add al,07fh\n sahf\n mov eax,r11d\n" in ordinary
        assert " jmp native_divide_done_00001008\n" in ordinary
        assert " sahf\n mov rax,r10\nnative_divide_done_00001008:\nguest_0000100A:" in assembly
    else:
        assert "native_divide_done_" not in assembly
    assert " jne guest_00001003" in assembly
    register = "ecx" if move == "b9" else "edx"
    assert f"native_access_00001008 LABEL BYTE\n idiv {register}\n" in assembly
    assert {"0x1002", "0x1003", "0x1008", "0x100a"} <= set(scope["integer_divides"]["0x1008"]["resume"])


@pytest.mark.parametrize("division,following,trap_flags", [
    ("f7f1", "3bc3", True),                  # DIV, CMP
    ("f7f9", "8bcb 83f821", True),           # IDIV, MOV, CMP
    ("f7f1", "b9ff0f0000 3bc1", True),       # voice mix
    ("f7f1", "83d001", False),               # ADC reads carry
    ("f7f1", "33c9 83f801", True),          # XOR then CMP, register operands only
    ("f7f9", "23c6 8b08 3bc3", False),      # possible fault between AND and CMP
    ("f7f9", "85c0", False),                 # TEST leaves AF undefined
    ("f7f9", "8906 83f803", False),          # intervening faultable store
    ("f7f1", "8b06 83f803", False),          # intervening faultable load
    ("f739", "3bc3", False),                 # faultable divisor
    ("f7f9", "", False),                     # return observes the flags
])
def test_native_divide_flags_follow_the_actual_continuation(
        generator, monkeypatch, tmp_path, division, following, trap_flags):
    from tools.recomp.translator import FunctionTranslator

    start = 0x2A6AAB if following.startswith("b9") else 0x1000
    code = bytes.fromhex(division + following + " c3")
    row = {"address": start, "start": hex(start), "end": start + len(code), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, {start: row}, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db={start: row}, translator=translator)
    generator.native_x64_group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)})
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    key = f"{start:08X}"
    normal = asm.split(f"guest_{key}:", 1)[1].split(f"guest_{start+2:08X}:", 1)[0]
    assert f"native_access_{key} LABEL BYTE" in normal
    assert (" pushfq\n pop r11" in normal) == (not trap_flags)
    assert (" sahf\n mov rax,r10" in normal) == (not trap_flags)
    assert " popfq" not in normal
    fault = asm.split(f"native_divide_exit_{key} LABEL BYTE\n", 1)[1].split(" jmp publish", 1)[0]
    assert (" push r11\n popfq" in fault) == (not trap_flags)
    table = (tmp_path / "fault_sites.inc").read_text(encoding="utf-8")
    assert (f"{{native_access_{key}, native_divide_exit_{key}, 0, {start:#x}u, 0, 1, "
            f"{int(not trap_flags)},") in table


def test_native_shared_divide_keeps_each_frames_original_exception_range(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    first, second = 0x1000, 0x1008
    program = bytes.fromhex("b820000000 eb09 90 b830000000 eb01 90 f7f1 c3")
    rows = {pc: {"address": pc, "start": hex(pc), "end": first + len(program), "edits": []}
            for pc in (first, second)}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", first, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, set(rows), rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    scope = native.generate(batch, tmp_path, set(rows), bodies, decoded=decoded)

    assert scope["shared_instructions"]["0x1010"] == ["0x1000", "0x1008"]
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert asm.count("native_access_00001010 LABEL BYTE") == 1
    resume = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert resume.count('{"_cont_fault_code_00001010",') == 2
    assert "{0x1000u, 0, 0x1010u," in resume
    assert "{0x1008u, 0, 0x1010u," in resume

    original = "case 0x00001008u: recomp_cont_site(&_cont_frame, 0); goto cpu_resume_00001008;"
    assert original in bodies[second]
    bodies[second] = bodies[second].replace(original, original.replace("1008", "1000"), 1)
    with pytest.raises(ValueError, match="divide recovery range changed at 0x1010"):
        native.generate(batch, tmp_path, set(rows), bodies, decoded=decoded)


@pytest.mark.parametrize("recursive", [False, True])
@pytest.mark.parametrize("floating", [False, True])
@pytest.mark.parametrize("overwrites_flags", [False, True])
def test_native_runtime_dispatch_selects_registered_callers(
        generator, monkeypatch, tmp_path, recursive, floating, overwrites_flags):
    from tools.recomp.translator import FunctionTranslator

    root, leaf = 0x1000, 0x2000
    program = {
        root: bytes.fromhex("5589e5 85c9 740d ff1510500000 ff1510500000 40 c9 c3" if floating else
                            "5589e585c9740a49ff151050000040eb0ab9030000004975fd31c0c9c3"),
        leaf: bytes.fromhex(
            ("89c0 83f800 " if overwrites_flags else "")
            + ("d80500610000 0f57c1 40c3" if floating else "40c3")
        ),
    }
    text = bytearray(0x2000)
    rows = {}
    for address, code in program.items():
        offset = address - root
        text[offset:offset + len(code)] = code
        rows[address] = {"address": address, "start": hex(address), "end": address + len(code),
                         "name": f"sub_{address:08X}", "edits": []}
    section = generator.config.Section(".text", root, len(text), 0, len(text), True)
    monkeypatch.setattr(generator.config, "_SECTIONS", [section])
    translator = FunctionTranslator(bytes(text), rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    bodies = {
        address: generator.lower_exception_continuation(
            generator._recipe_body(translator.translate_function(address, row), row))
        for address, row in rows.items()
    }

    g = generator.native_x64_group
    decoded = g.discover(batch, rows.keys(), rows, runtime_dispatch=True)
    targets = {root, leaf} if recursive else {leaf}
    summary = g.generate(batch, tmp_path, rows.keys(), bodies, decoded=decoded, runtime_dispatch=True,
                         runtime_entries=targets)
    assert summary["runtime_native_targets"] == list(map(hex, sorted(targets)))
    returns = ["0x100d", "0x1013"] if floating else ["0x100e"]
    assert summary["runtime_shared_returns"] == returns
    assert summary["recursive_call_log"] == recursive
    assembly = (tmp_path / "group.asm").read_text()
    assert assembly.count("dispatch_runtime_call:") == 1
    assert "guest_entry_table LABEL BYTE" in assembly
    assert "runtime_target_table LABEL BYTE" in assembly
    assert "runtime_return_table LABEL BYTE" in assembly
    assert "runtime_service_table LABEL BYTE" in assembly
    if recursive:
        assert "NATIVE_GROUP_LOG_LIMIT_BIAS_AT = 672," in (tmp_path / "fault_sites.inc").read_text()
    for address in returns:
        ret = int(address, 16)
        assert f" DD 0{ret:X}h,return_{ret:08X}-runtime_return_table" in assembly
        call = ret - 6
        assert f" DD 0{ret:X}h,runtime_service_{call:08X}-runtime_service_table" in assembly
        if recursive:
            key = f"{call:08X}"
            assert (f" mov r10,rcx\n mov r13,[r14+664]\n mov rcx,[r14+672]\n"
                    f" lea rcx,[rcx+r13]\n jrcxz log_full_{key}\n mov rcx,r10\n"
                    f" jmp log_ready_{key}\nlog_full_{key}:\n jmp grow_log_{key}\n"
                    f"log_ready_{key}:\n") in assembly
            assert f"grow_log_{key}:\n mov rcx,r10\n mov DWORD PTR [r14+40],0{call:X}h\n" in assembly
    assert " jne invalid_group_return\ndispatch_runtime_return:" in assembly
    restore = " add al,07Fh\n sahf\n mov rax,r11\n"
    assert f"return_to_host_with_flags:\n{restore} jmp return_to_host\n" in assembly
    assert ("invalid_group_return:\n mov [r14+40],r10d\n mov DWORD PTR [r14+44],2\n"
            f"{restore} jmp publish\n") in assembly
    for pc in sorted(targets):
        route = "runtime_fp_" if pc == leaf and floating else "icall_to_"
        assert f" DD 0{pc:X}h,{route}{pc:08X}-runtime_target_table" in assembly
        entry = assembly.split(f"icall_to_{pc:08X}:\n", 1)[1].split(" jmp ", 1)[0]
        if pc == leaf and floating:
            assert entry.endswith(" push r10\n popfq\n")
        elif pc == leaf and overwrites_flags:
            assert " sahf" not in entry
        else:
            assert entry.endswith(" push rax\n mov eax,r10d\n ror ax,8\n and al,8\n"
                                  " add al,078h\n sahf\n pop rax\n")
    assert summary["root_state"][hex(root)]["floating_point"] is False
    assert ("activate_runtime_fp:" in assembly) is floating
    if floating:
        assert (" jnz icall_to_00002000\n lea r11,icall_to_00002000\n jmp activate_runtime_fp" in assembly)
        activation = assembly.split("activate_runtime_fp:\n", 1)[1].split("dispatch_runtime_service:", 1)[0]
        assert " fxsave [rsp]\n call native_stage_runtime_fp" in activation
        assert " or DWORD PTR [r14+52],1\n fxrstor [r14+64]\n fldenv [r14+576]" in activation
        assert activation.endswith(" mov r9,[r14+632]\n mov r8d,0\n jmp r11\n")
        thunk = assembly.split("native_stage_runtime_fp PROC FRAME", 1)[1].split("native_stage_runtime_fp ENDP", 1)[0]
        assert " call smt9_native_stage_group_fp" in thunk
        assert not any(instruction in thunk for instruction in ("fxsave", "fxrstor", "stmxcsr", "ldmxcsr"))
    expected_depth = 16 if recursive else 2
    assert f"#define NATIVE_GROUP_MAX_DEPTH {expected_depth}\n" in (tmp_path / "resume_sites.inc").read_text()


def test_native_pc_lookup_places_service_returns_first(generator):
    # These PCs collide in the final slot. The two service returns take
    # slots 7 and 0 in PC order, followed by the displaced ordinary entry.
    emit = generator.native_x64_group._emit_native_pc_lookup
    routes = {29: "late", 8: "ordinary", 21: "early"}
    args = ("guest_entry", "eax", "r13", "invalid_entry")
    code, ordinary = emit(routes, *args)
    preferred, data = emit(routes, *args, priority_pcs={29, 21})
    assert preferred == code
    assert ordinary[-1] == " DD 08h,ordinary-guest_entry_table"
    assert data[2:] == [" DD 01Dh,late-guest_entry_table", " DD 08h,ordinary-guest_entry_table",
                       " DQ 5 DUP(0)", " DD 015h,early-guest_entry_table"]
    assert emit(dict(reversed(routes.items())), *args, priority_pcs={21, 29}) == (preferred, data)


def test_native_pc_lookup_elides_probes_only_for_distinct_profiled_slots(generator):
    emit = generator.native_x64_group._emit_native_pc_lookup
    args = ("ret", "r10d", "r10", "invalid")
    code, _ = emit({1: "first", 2: "second"}, *args, saved_at=32, profiled=True)
    check = code.index(" cmp DWORD PTR [r9+r8*8],r10d")
    assert code.index(" jz invalid") < check
    assert code[check + 1] == " jne ret_absent" and " jmp ret_probe" not in code
    assert code[code.index("ret_absent:") + 1:] == [" mov r8,[rsp+32]", " mov r9,[rsp+40]", " jmp invalid"]
    # Both profiled multipliers place these two keys in the same slot.
    routes = {1: "first", 12: "second"}
    colliding = emit(routes, *args, profiled=True)
    assert colliding == emit(routes, *args)
    assert " jmp ret_probe" in colliding[0]


def test_native_pc_lookup_preserves_runtime_operands(generator, tmp_path):
    import shutil
    import subprocess

    assembler, compiler = shutil.which("ml64"), shutil.which("cl")
    if not assembler or not compiler:
        pytest.skip("Requires MSVC x64 tools")

    native = generator.native_x64_group
    # All three PCs start in slot 7 of the 8-entry table. Their probes
    # cross the end of the table and the missing PC follows the same chain.
    routes = {pc: f"hit_{index}" for index, pc in enumerate((8, 21, 29), 1)}
    lookup, data = native._emit_native_pc_lookup(
        routes, "target", "r11d", "r11", "miss", saved_at=0)
    asm = tmp_path / "dispatch.asm"
    asm.write_text("\n".join([
        ".code", "PUBLIC lookup_pc, lookup_code_end", "lookup_pc PROC FRAME",
        " push r13", " .pushreg r13", " sub rsp,16", " .allocstack 16", " .endprolog",
        " mov r11d,ecx", " mov r8,01111222233334444h", " mov r9,05555666677778888h",
        " mov r10d,0AD7h", " mov r13d,012345678h", *lookup,
        "miss:", " xor eax,eax", " cmp r11d,ecx", " je check_state", " jmp invalid",
        *(line for value, label in enumerate(routes.values(), 1)
          for line in (f"{label}:", f" mov eax,{value}", " jmp check_state")),
        "check_state:", " mov rdx,01111222233334444h", " cmp r8,rdx", " jne invalid",
        " mov rdx,05555666677778888h", " cmp r9,rdx", " jne invalid",
        " cmp r10d,0AD7h", " jne invalid", " cmp r13d,012345678h", " je done",
        "invalid:", " mov eax,-1", "done:", " add rsp,16", " pop r13", " ret",
        "lookup_code_end LABEL BYTE", *data, "lookup_pc ENDP", "END", "",
    ]), encoding="ascii")
    driver = tmp_path / "check.c"
    driver.write_text("""
int lookup_pc(unsigned pc);
int main(void)
{
    return !(lookup_pc(8) == 1 && lookup_pc(21) == 2 && lookup_pc(29) == 3 &&
             lookup_pc(42) == 0 && lookup_pc(0) == 0 && lookup_pc(0xffffffffu) == 0);
}
""", encoding="ascii")
    subprocess.run([assembler, "/nologo", "/c", "/Fodispatch.obj", asm.name],
                   check=True, cwd=tmp_path)
    subprocess.run([compiler, "/nologo", "/Fecheck.exe", driver.name, "dispatch.obj"],
                   check=True, cwd=tmp_path)
    subprocess.run([str(tmp_path / "check.exe")], check=True, cwd=tmp_path)


def test_native_block_layout_excludes_authored_and_unbacked_bytes(generator, monkeypatch, tmp_path):
    section = generator.config.Section
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        section(".text", 0x1000, 32, 0, 28, True),
        section(".data", 0x2000, 16, 28, 16, False),
        section("D3D", 0x3000, 16, 44, 16, True),
    ])
    recipe = {
        "manual_protected": [0x1004],
        "functions": [
            {"address": 0x1008, "name": "changed", "edits": [1]},
            {"address": 0x1010, "name": "original", "edits": []},
        ],
    }
    batch = SimpleNamespace(
        xbe_data=bytes(50), func_db={0x1004: {"end": 0x100A}, 0x1008: {"end": 0x100C}},
    )
    generator.write_native_block_layout(tmp_path, batch, recipe)
    assert (tmp_path / "native_block_layout.inc").read_text().splitlines() == [
        "    {0x1000u, 0x1004u},",
        "    {0x100cu, 0x101cu},",
        "    {0x3000u, 0x3006u},",
    ]
    del batch.func_db[0x1004]
    with pytest.raises(ValueError, match="no original extent at 0x1004"):
        generator.write_native_block_layout(tmp_path, batch, recipe)


@pytest.mark.parametrize("initial", [0, None])
def test_native_fp_state_keeps_overwrites_and_reuses_joined_histories(generator, initial):
    transfer = generator.native_x64_group._reaching_fp_state
    successors = {10: (-1, 11), -1: (20, 30), 11: (-1,), 20: (40,), 30: (40,), 40: (-2,), -2: (11,)}
    writes = {20: 7, 30: 9, 40: 2}

    histories = transfer([10, 40], successors, writes, initial)

    assert histories == {10: {initial}, -1: {initial, 2}, 11: {initial, 2},
                         20: {initial, 2}, 30: {initial, 2}, 40: {initial, 7, 9}, -2: {2}}
    assert histories[-1] is histories[11] is histories[20] is histories[30]
    with pytest.raises(ValueError, match="Unreachable instructions in native region"):
        transfer([10, 40], {**successors, 50: ()}, writes, initial)


def test_native_movie_retirement_branches_only_after_the_original_clear(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    owner, clear, follow, join = 0x1529F5, 0x152BA3, 0x152BAA, 0x152C03
    raw = bytearray(b"\x90" * (join + 1 - owner))
    start = b"\x85\xc0\x0f\x84" + pack("<i", follow - owner - 8)
    start += b"\xe9" + pack("<i", clear - owner - 13)
    raw[:len(start)] = start
    raw[clear-owner:follow-owner] = bytes.fromhex("8325b048550000")
    raw[follow-owner:follow-owner+5] = bytes.fromhex("be1ce76700")
    raw[follow-owner+5:follow-owner+10] = b"\xe9" + pack("<i", join - follow - 10)
    raw[join-owner] = 0xC3
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", owner, len(raw), 0, len(raw), True)])
    row = {"address": owner, "name": f"sub_{owner:08X}", "start": hex(owner), "end": join+1, "edits": []}
    rows = {owner: row}
    translator = FunctionTranslator(bytes(raw), rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    decoded = group.discover(batch, owner, rows)
    original = translator.translate_function(owner, row)
    movie = generator.movie_frame
    body = original.replace(movie._EOF_LABEL, "\n" + movie._EOF_SOURCE + movie._EOF_LABEL, 1)

    scope = group.generate(batch, tmp_path, owner, {owner: body}, decoded=decoded)

    assert scope["post_instruction_branches"] == {hex(clear): hex(join)}
    asm = (tmp_path / "group.asm").read_text()
    assert "and dword ptr [r15 + 05548b0h], 0\n jmp guest_00152C03\nguest_00152BAA:" in asm
    raw[clear-owner+2] ^= 4
    translator.xbe_data = bytes(raw)
    changed = group.discover(batch, owner, rows)
    with pytest.raises(ValueError, match="Native movie retirement edge differs"):
        group.generate(batch, tmp_path, owner, {owner: body}, decoded=changed)


def test_native_movie_background_dependencies_require_the_authored_calls(generator):
    import json
    from tools.recomp.disasm import Disassembler

    movie = generator.movie_frame
    recipe = json.loads((generator.ROOT / "config" / "codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == movie.BACKGROUND_OWNER)
    original = bytes.fromhex("e8d0ac0d00 83c40c 8bce e8e1fdffff")
    start = 0x15D72B
    disasm = Disassembler()
    instructions = disasm.disassemble_function(original, start, start + len(original))
    assert movie.background_targets(row, instructions) == (0x147F74, 0x1480BE)
    assert movie.background_targets({**row, "edits": row["edits"][:1]}, instructions) == ()

    changed = original[:7] + b"\x10" + original[8:]
    instructions = disasm.disassemble_function(changed, start, start + len(changed))
    assert movie.background_targets(row, instructions) == ()


def test_native_movie_background_keeps_distinct_archive_sites(generator, tmp_path, monkeypatch):
    import json
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    movie = generator.movie_frame
    group = generator.native_x64_group
    owner, before, anchor, after = movie.BACKGROUND_OWNER, 0x15D725, 0x15D72B, 0x15D73A
    caller = bytearray(b"\x90" * (after + 2 - owner))
    caller[:8] = bytes.fromhex("558bec e9") + pack("<i", before - owner - 8)
    caller[before-owner:anchor-owner] = bytes.fromhex("6a006a006a00")
    caller[anchor-owner:] = bytes.fromhex("e8d0ac0d00 83c40c 8bce e8e1fdffff c9c3")
    segments = {
        owner: caller,
        0x238400: b"\xc3",
        0x15D51B: b"\xc3",
        0x147F74: bytes.fromhex("8b0424 a300500000 ff0510500000 ba02000000 4a75fd c3"),
        0x1480BE: bytes.fromhex("8b0424 a304500000 ff0514500000 ba02000000 4a75fd c22000"),
    }
    sections, raw, rows = [], bytearray(), {}
    for pc, code in segments.items():
        sections.append(generator.config.Section(".text", pc, len(code), len(raw), len(code), True))
        rows[pc] = {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": pc + len(code), "edits": []}
        raw.extend(code)
    monkeypatch.setattr(generator.config, "_SECTIONS", sections)
    translator = FunctionTranslator(bytes(raw), rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    recipe = json.loads((generator.ROOT / "config" / "codegen.json").read_bytes())
    edits = next(row["edits"] for row in recipe["functions"] if row["address"] == owner)
    rows[owner]["edits"] = edits
    decoded = group.discover(batch, owner, rows)
    bodies = {pc: translator.translate_function(pc, rows[pc]) for pc in decoded}
    source = bodies[owner]
    declarations_at = "    case 0x10015D735ULL:"
    background_at = "    ecx = esi;\n"
    assert source.count(declarations_at) == source.count(background_at) == 1
    source = source.replace(declarations_at, edits[0][2] + declarations_at)
    bodies[owner] = source.replace(background_at, edits[1][2] + background_at)

    includes = tmp_path / "native_group"
    includes.mkdir()
    scope = group.generate(batch, includes, owner, bodies, decoded=decoded)
    prototypes = "".join(f"void sub_{pc:08X}(void);\n" for pc in decoded)
    (tmp_path / "stock.inc").write_text(prototypes + "\n".join(bodies.values()), encoding="utf-8")

    assert len(scope["patched_calls"]) == 2
    assert {call["archive_site"] for call in scope["patched_calls"].values()} == {"0x40015d72f", "0x40015d730"}
    assert {call["stack_return"] for call in scope["patched_calls"].values()} == {"0x15d730"}
    asm = (includes / "group.asm").read_text()
    archive = (includes / "resume_sites.inc").read_text()
    faults = (includes / "fault_sites.inc").read_text()
    assert asm.count(" mov DWORD PTR [r15+r10],015D730h") == 3  # Including the retail memcpy call.
    assert "jmp guest_4015D698\nguest_0015D733:" in asm
    for pc, call in scope["patched_calls"].items():
        address = int(pc, 16)
        assert f"{{0x15d698u, {pc}u, {call['archive_site']}ull}}" in archive
        assert f"{{native_access_{address:08X}, 0, 0, 0x15d733u," in faults


def test_native_movie_decode_keeps_windows_decoder_and_original_resume(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    movie = generator.movie_frame
    group = generator.native_x64_group
    owner, call, error = movie.DECODE_OWNER, movie.DECODE_CALL, movie.DECODE_ERROR
    helper = 0x2C5D4C
    caller = bytearray(b"\x90" * (error + 5 - owner))
    # Enter with a standard frame and a saved EDI. The call has one argument.
    caller[:9] = bytes.fromhex("558bec57e9") + pack("<i", call - owner - 10)
    caller[call-owner-1] = 0x56
    normal = bytes.fromhex("e8df250000 ff750c 83c404 e9") + pack("<i", error - call - 16)
    caller[call-owner:call-owner+len(normal)] = normal
    caller[error-owner:] = bytes.fromhex("5fc9c21000")
    helper_code = bytes.fromhex("c20400")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": pc + size, "edits": []}
            for pc, size in ((owner, len(caller)), (helper, len(helper_code)))}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", owner, len(caller), 0, len(caller), True),
        generator.config.Section(".helper", helper, len(helper_code), len(caller), len(helper_code), True),
    ])
    translator = FunctionTranslator(bytes(caller) + helper_code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    decoded = group.discover(batch, owner, rows)
    bodies = {pc: movie.lower(translator.translate_function(pc, row), row["name"]) for pc, row in rows.items()}
    scope = group.generate(batch, tmp_path, owner, bodies, decoded=decoded)

    assert scope["movie_decode_call"] == "0x2c3768"
    asm = (tmp_path / "group.asm").read_text()
    active = asm.split("native_access_002C3768 LABEL BYTE\n", 1)[1].split("guest_002C376D:", 1)[0]
    assert "call native_movie_decode" in active and " lea r12d,[r12+8]" in active
    assert "movie_decode_failed:\n mov eax,r10d\n push r11\n popfq\n jmp guest_002C392F" in active
    assert "return_002C376D:" in asm
    assert "{0x2c3305u, 0x2c5d4cu, 0x2c3768u, 0x2c376du," in (tmp_path / "resume_sites.inc").read_text()


def test_native_matrix_reuse_keeps_archived_second_call(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    owner, helper = group.MATRIX_REUSE_ENTRY, 0x221282
    first, second, following = 0x1B6458, 0x1B6476, 0x1B6494
    raw = bytearray(b"\x90" * (following + 1 - owner))
    raw[:5] = b"\xe9" + pack("<i", first - owner - 5)
    raw[first-owner:following-owner] = bytes.fromhex(
        "d9ee83ec0cd95c2408d9ee8d44241cd95c2404d9eed91c2450e80cae0600"
        "d9ee83ec0cd95c2408d9ee8d44241cd95c2404d9eed91c2450e8eead0600"
    )
    raw[-1] = 0xC3
    helper_code = bytes.fromhex("c21000")
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", owner, len(raw), 0, len(raw), True),
        generator.config.Section(".callee", helper, len(helper_code), len(raw), len(helper_code), True),
    ])
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((owner, following + 1), (helper, helper + len(helper_code)))}
    translator = FunctionTranslator(bytes(raw) + helper_code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    decoded = group.discover(batch, owner, rows)
    bodies = {pc: translator.translate_function(pc, rows[pc]) for pc in rows}
    label = "loc_001B6476: ;\n"
    assert label in bodies[owner]
    bodies[owner] = bodies[owner].replace(label, label + group._MATRIX_REUSE_SOURCE, 1)

    scope = group.generate(batch, tmp_path, owner, bodies, decoded=decoded)

    assert scope["post_instruction_branches"] == {hex(second): hex(following)}
    asm = (tmp_path / "group.asm").read_text()
    store = asm.split("native_access_001B6476 LABEL BYTE\n", 1)[1].split("guest_001B6478:", 1)[0]
    assert "mov dword ptr" in store and "01b6494h" in store.lower()
    assert "jmp guest_001B6494" in store and "fldz" not in store
    assert "return_001B6494:" in asm
    assert "{0x1b63e6u, 0x221282u, 0x1b648fu, 0x1b6494u," in (tmp_path / "resume_sites.inc").read_text()


def test_native_battle_camera_load_uses_guest_fault_address(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    owner = group.BATTLE_CAMERA_ENTRY
    constants = ((0x1B5CE0, 0x31B6E4), (0x1B5CEE, 0x33E2B0), (0x1B5D7C, 0x33E2AC),
                 (0x1B5D82, 0x346B7C))
    end = constants[-1][0] + 7
    raw = bytearray(b"\x90" * (end - owner))
    raw[:5] = b"\xe9" + pack("<i", constants[0][0] - owner - 5)
    for pc, address in constants:
        raw[pc-owner:pc-owner+6] = b"\xd9\x05" + pack("<I", address)
    raw[-1] = 0xC3
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", owner, len(raw), 0, len(raw), True)])
    row = {"address": owner, "name": f"sub_{owner:08X}", "start": hex(owner), "end": end, "edits": []}
    rows = {owner: row}
    translator = FunctionTranslator(bytes(raw), rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    decoded = group.discover(batch, owner, rows)
    body = translator.translate_function(owner, row)
    marker = f"void {row['name']}(void)\n{{\n"
    assert marker in body
    body = body.replace(marker, marker + group._BATTLE_CAMERA_DECLARATION, 1)
    for role, (_, address) in enumerate(constants):
        operand = f"MEMF(0x{address:X})"
        body = body.replace(f"fp_push({operand})", f"fp_push(smt9_battle_camera_constant({operand},{role}))", 1)

    scope = group.generate(batch, tmp_path, owner, {owner: body}, decoded=decoded)

    assert scope["battle_camera_loads"] == {hex(pc): {"operand": hex(address), "role": role}
                                             for role, (pc, address) in enumerate(constants)}
    asm = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    for pc, address in constants:
        access = f"native_access_{pc:08X}"
        operation = f"native_battle_camera_fp_{pc:08X}"
        load = asm.split(f"{access} LABEL BYTE\n", 1)[1].split(f"{operation} LABEL BYTE\n", 1)[0]
        assert f"mov r10d,dword ptr [r15 + 0{address:x}h]" in load
        assert "call native_battle_camera_constant" in load
        assert f"{{{access}, 0, 0, 0x{pc:x}u," in faults
        assert f"{{{operation}, 0, 0, 0x{pc:x}u," in faults


def test_native_decode_includes_register_jump_label_after_spill_reload(generator, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start, target = 0x1000, 0x1030
    raw = bytes.fromhex("bb30100000 895c24fc 8b5c24fc ffe3").ljust(target - start, b"\x90") + b"\xc3"
    row = {"address": start, "name": "sub_00001000", "start": hex(start), "end": target + 1, "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)

    code = generator.native_x64_group._decode_function(batch, start)

    assert [(ins.address, ins.mnemonic) for ins in code] == [
        (0x1000, "mov"), (0x1005, "mov"), (0x1009, "mov"), (0x100D, "jmp"), (target, "ret"),
    ]


def test_native_nonreturning_worker_keeps_only_the_original_return_word(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, worker = 0x1000, 0x1010
    raw = bytes.fromhex("e80b000000c3").ljust(worker - entry, b"\x90") + bytes.fromhex("ebfe")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((entry, entry + 6), (worker, worker + 2))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    code = group.discover(batch, entry, rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    scope = group.generate(batch, tmp_path, entry, bodies, decoded=code)
    asm = (tmp_path / "group.asm").read_text()
    assert scope["dormant_returns"] == ["0x1005"]
    assert " mov DWORD PTR [r15+r10],01005h" in asm
    assert "return_00001005:" in asm
    assert " DD 01005h,guest_00001005-guest_entry_table" not in asm


def test_native_double_shift_keeps_original_variable_count(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("0fadd0 0fa5c8 c3")
    row = {"address": start, "name": "sub_00001000", "start": hex(start), "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    code = group.discover(batch, start, rows)
    group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, decoded=code)
    asm = (tmp_path / "group.asm").read_text()
    assert "\n shrd eax, edx, cl\n" in asm
    assert "\n shld eax, ecx, cl\n" in asm


def test_native_x87_clear_reuses_completed_producer_only_until_next_tag_write(
        generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    # A fault on the second FLD can see either the first FLD or the entry
    # image. The second clear must survive the conditional path to RET.
    start = 0x1000
    raw = bytes.fromhex("0fefc0 d900 d901 7402 0f77 c3")
    row = {"address": start, "name": "sub_00001000", "start": hex(start), "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    code = group.discover(batch, start, rows)
    group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, decoded=code)
    asm = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    clear = f"mov WORD PTR [r14+{group._MMX_TAGS_AT}],0"
    before, second = asm.split("native_fp_resume_00001005 LABEL BYTE")
    assert clear not in before.split("native_access_00001003 LABEL BYTE")[1]
    assert clear in second.split("native_fp_resume_00001007 LABEL BYTE")[0]
    assert "{native_access_00001003, 0x1003u, 0x100u, 1}" in faults
    assert "{native_access_00001005, 0x1005u, 0x101u, 0}" in faults
    assert "native_fp_resume_00001005" in faults


@pytest.mark.parametrize("prefix,from_address", [
    ("d900 90909090", True),   # FLD [eax] or direct entry.
    ("d9ee 90909090", False),  # FLDZ leaves the data pointer unchanged.
    ("d900 7402 d901", False), # Either FLD can reach the next read.
])
def test_native_x87_address_identifies_only_one_completed_memory_op(
        generator, monkeypatch, tmp_path, prefix, from_address):
    raw = bytes.fromhex(prefix + " d902 c3")
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, {0x1000}, {0x1000: raw})
    first, last = asm.split("native_fp_resume_00001006 LABEL BYTE")
    first = first.split("guest_00001000:")[1]
    if prefix.startswith("d900"):
        assert " mov r9d,eax" in first
    assert (" mov r8d," not in first) == from_address
    assert " mov r8d," in last.split("guest_00001008:")[0]  # RET publishes the last producer.
    table = (tmp_path / "fault_sites.inc").read_text()
    site = next(line for line in table.splitlines() if line.startswith("  {native_access_00001006, 0, 0,"))
    flags = int(site.split(", ")[6])
    assert bool(flags & generator.native_x64_group._FAULT_FP_FROM_ADDRESS) == from_address


def test_native_packed_arithmetic_and_conversions_keep_mmx_state(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("0f6ec0 0f2ac8 0f57db 0f2dcb 0ffec8 0f72e101 0f7e4c2408 0fe709 0f77 c3")
    row = {"address": start, "name": "sub_00001000", "start": hex(start), "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    code = group.discover(batch, start, rows)
    scope = group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, decoded=code)
    asm = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    assert scope["root_state"][hex(start)]["floating_point"]
    for op in ("movd mm0, eax", "cvtpi2ps xmm1, mm0", "xorps xmm3, xmm3", "cvtps2pi mm1, xmm3",
               "paddd mm1, mm0", "psrad mm1, 1", "emms"):
        assert f"\n {op}\n" in asm
    assert "native_access_0000100F" in faults  # The last packed register shift.
    assert "native_access_00001013" in faults  # The store through the original guest stack.
    assert "native_access_00001018 LABEL BYTE\n movq qword ptr [r15 + rcx], mm1" in asm
    assert "\n movntq " not in asm


@pytest.mark.parametrize(("machine_code", "restore", "invalid"), [
    ("558bec 83ec08 896c2404 bd08000000 4d75fd 8b6c2404 c9c3", "8b6c2404", "8b6c240c"),
    ("558bec 55 bd08000000 4d75fd 5d c9c3", "5dc9c3", "5bc9c3"),
])
def test_native_leaf_counter_can_borrow_a_saved_frame_register(generator, tmp_path, monkeypatch,
                                                              machine_code, restore, invalid):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex(machine_code)
    row = {"address": start, "name": "sub_00001000", "start": hex(start), "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    decoded = group.discover(batch, start, rows)
    group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, decoded=decoded)
    asm = (tmp_path / "group.asm").read_text()
    assert "\n mov ebp, 8\n" in asm and "\n dec ebp\n" in asm

    translator.xbe_data = raw.replace(bytes.fromhex(restore), bytes.fromhex(invalid), 1)
    changed = group.discover(batch, start, rows)
    with pytest.raises(ValueError, match="Unsupported native standard frame write"):
        group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, decoded=changed)


def test_native_discovery_includes_callbacks_passed_as_immediates(generator, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    caller, first, interior, second, unregistered = 0x1000, 0x1030, 0x1031, 0x1040, 0x1050
    setup = bytes.fromhex("6830100000 b940100000 6850100000 6831100000 c3")
    raw = bytearray(unregistered + 1 - caller)
    raw[:len(setup)] = setup
    ranges = {caller: len(setup), first: 6, interior: 5, second: 1, unregistered: 1}
    raw[first - caller:first - caller + 6] = bytes.fromhex("b801000000 c3")
    for entry in (second, unregistered):
        raw[entry - caller] = 0xc3
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    rows = {pc: {"address": pc, "start": hex(pc), "end": pc + length, "edits": []}
            for pc, length in ranges.items()}
    rows[interior]["detection_method"] = "imm_ref_target"
    translator = FunctionTranslator(bytes(raw), rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    callbacks = set()
    native = generator.native_x64_group.discover(
        batch, caller, rows, runtime_dispatch=True, callback_roots=callbacks,
        address_taken_entries={first, interior, second},
    )
    assert callbacks == {first, second}
    assert native.keys() == {caller, first, second}


def test_native_retargeted_call_keeps_saved_pc_and_register_stack(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    caller, original, replacement = 0x1000, 0x1006, 0x1007
    raw = bytes.fromhex("e801000000 c3 c3 60 61 c3")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((caller, original), (original, replacement), (replacement, caller + len(raw)))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    old = "    RECOMP_ABI_CALL(0x00001006u, sub_00001006); /* call 0x00001006 */\n"
    new = "    RECOMP_ABI_CALL(0x00001007u, sub_00001007); /* redraw popup */\n"
    boundary = "    recomp_cont_site(&_cont_frame, 0x100001000ULL);\ncont_call_00001000: ;\n"
    after = "    recomp_cont_site(&_cont_frame, 0);\n"
    rows[caller]["edits"] = [[bodies[caller].index(old), old, new, boundary, after]]
    decoded = group.discover(batch, caller, rows)
    assert decoded.keys() == {caller, replacement}
    bodies = {caller: bodies[caller].replace(old, new, 1), replacement: bodies[replacement]}
    redirects = group.native_call_redirects(rows[caller], decoded[caller])
    group.generate(batch, tmp_path, caller, bodies, decoded=decoded, call_redirects={caller: redirects.values()})
    asm = (tmp_path / "group.asm").read_text()
    assert " mov DWORD PTR [r15+r10],01005h" in asm
    assert " jmp guest_00001007" in asm
    assert " lea r10d,[r12-20]" in asm and " mov DWORD PTR [r15+r10],r12d" in asm
    assert " lea r10d,[r12+12]" not in asm
    for pc, push in ((replacement, True), (replacement + 1, False)):
        for label, _, _ in group._stack_bank_accesses(pc, push):
            assert label in asm and label in (tmp_path / "fault_sites.inc").read_text()


@pytest.mark.parametrize("prefix,middle,reuse", [
    ("9090", "833800 59 7502 90 c3", True),
    ("740d", "833800 59 7502 90 c3", False),  # A second edge enters at the second service.
    ("9090", "e809000000 909090", False),     # A nested call returns to the same depth.
])
def test_native_direct_service_chain_requires_unique_origin(
        generator, tmp_path, monkeypatch, prefix, middle, reuse):
    from tools.recomp.translator import FunctionTranslator

    caller, helper, target = 0x1000, 0x1015, 0x1020
    raw = bytes.fromhex(f"{prefix} e819000000 {middle} e80c000000 c3 c3").ljust(32, b"\x90") + b"\xc3"
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((caller, helper), (helper, helper + 1), (target, target + 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    services = {target: rows[target]["name"]}
    decoded = group.discover(batch, caller, rows, direct_services=services)
    bodies = {pc: translator.translate_function(pc, rows[pc]) for pc in decoded}
    group.generate(batch, tmp_path, caller, bodies, decoded=decoded, direct_services=services)
    resume = (tmp_path / "resume_sites.inc").read_text()
    assert "NATIVE_GROUP_SERVICE_CALL_COUNT 2u" in resume
    assert ("[1] = 0x1007u," in resume) == reuse
    assert ("NATIVE_GROUP_SERVICE_ORIGINS" in resume) == reuse


def test_native_argument_hook_after_resident_import_restores_host_image(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    caller, target = 0x1000, 0x1010
    raw = bytes.fromhex("d9e8 ddd8 ff1500300000 e801000000 c3 c3")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((caller, target), (target, caller + len(raw)))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    imports = {0x3000: "KeQuerySystemTime"}
    decoded = group.discover(batch, caller, rows, kernel_imports=imports)
    bodies = {pc: generator.lower_exception_continuation(
        generator._recipe_body(translator.translate_function(pc, row), row)) for pc, row in rows.items()}
    group.generate(batch, tmp_path, [caller], bodies, decoded=decoded,
                   kernel_imports=imports, argument_hooks={target})
    asm = (tmp_path / "group.asm").read_text()
    assert "lea r11,guest_0000100A" in asm
    assert "jmp argument_call_00001010" in asm.split("guest_0000100A:", 1)[1]
    thunk = asm.split("native_apply_call_arguments PROC FRAME", 1)[1].split(
        "native_apply_call_arguments ENDP", 1)[0]
    assert "call load_import_sse" in thunk
    assert thunk.index("mov [rsp+56],rcx") < thunk.index("call load_import_sse")
    assert thunk.index("call load_import_sse") < thunk.index("fxsave [rsp+96]") < thunk.index("fxrstor [rax]")
    assert "je native_apply_call_arguments_sse_live" in thunk


def test_native_argument_hook_uses_pushed_return_for_known_direct_calls(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    caller, target = 0x1000, 0x100d
    raw = bytes.fromhex("e808000000 e803000000 ffd0 c3 c3")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((caller, target), (target, caller + len(raw)))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    indirect = {0x100a: (target,)}
    decoded = group.discover(batch, caller, rows, indirect=indirect)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    unrestricted = tmp_path / "unrestricted"
    restricted = tmp_path / "restricted"
    unrestricted.mkdir()
    restricted.mkdir()
    group.generate(batch, unrestricted, caller, bodies, decoded=decoded, indirect=indirect,
                   argument_hooks={target})
    group.generate(batch, restricted, caller, bodies, decoded=decoded, indirect=indirect,
                   argument_hooks={target: 0x100a})
    asm = (restricted / "group.asm").read_text()
    original = (unrestricted / "group.asm").read_text()
    assert original.count(" jmp argument_call_0000100D\n") == 3
    assert asm.count(" jmp argument_call_0000100D\n") == 2
    assert " jmp guest_0000100D" in asm.split("guest_00001000:", 1)[1].split("guest_00001005:", 1)[0]
    assert " jmp argument_call_0000100D" in asm.split("icall_to_0000100D:", 1)[1]
    assert (restricted / "resume_sites.inc").read_bytes() == (unrestricted / "resume_sites.inc").read_bytes()


def test_native_exception_tail_preserves_the_crt_transfer_kind(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("558bec ffe0")
    row = {"address": start, "name": f"sub_{start:08X}", "start": hex(start),
           "end": start + len(raw), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    rows = {start: row}
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    decoded = group.discover(batch, start, rows)
    body = translator.translate_function(start, row)
    old = "    RECOMP_ITAIL(_cont_target_00001003); recomp_cont_leave(&_cont_frame); return; /* indirect tail jmp */\n"
    new = "    xbox_ExceptionContinue(_cont_target_00001003, ebp); recomp_cont_invalid(); /* indirect tail jmp */\n"
    assert old in body
    group.generate(batch, tmp_path, start, {start: body.replace(old, new, 1)}, decoded=decoded)
    assert "NATIVE_GROUP_EXCEPTION_TAIL" in (tmp_path / "resume_sites.inc").read_text()


def test_native_computed_tails_keep_the_original_target_and_return_word(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    caller, tail, switch, constructor, method = 0x1000, 0x1100, 0x1200, 0x1300, 0x1400
    selector, first, second = 0x3000, 0x1500, 0x1600
    programs = {
        caller: b"\xe8" + pack("<i", tail - caller - 5) + bytes.fromhex("83c001 c3"),
        tail: bytes.fromhex("8b4d04 ff6004"),
        switch: bytes.fromhex("8b4d04 83f801 770e 0fb68010300000 ff248500300000 c3"),
        constructor: bytes.fromhex("c70108300000 c3"),
        method: bytes.fromhex("8b4508 d9450c c3"),
        first: bytes.fromhex("8b4508 c3"),
        second: bytes.fromhex("8b450c c3"),
    }
    code = bytearray(b"\x90" * 0x700)
    rows = {}
    for pc, instructions in programs.items():
        code[pc-caller:pc-caller + len(instructions)] = instructions
        rows[pc] = {"address": pc, "start": hex(pc), "end": pc + len(instructions),
                    "name": f"sub_{pc:08X}", "edits": []}
    tables = pack("<4I", first, second, first, method) + bytes((1, 0))
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(code), 0, len(code), True),
        generator.config.Section(".rdata", selector, len(tables), len(code), len(tables), False),
    ])
    translator = FunctionTranslator(bytes(code) + tables, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, rows.keys(), rows, runtime_dispatch=True)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    scope = native.generate(batch, tmp_path, rows.keys(), bodies, decoded=decoded,
                            runtime_dispatch=True, runtime_entries=rows.keys())
    assert scope["computed_tail_links"] == {"0x1103": ["0x1400"], "0x120f": ["0x1500", "0x1600"]}
    assert scope["root_state"]["0x1000"]["floating_point"]
    assert scope["root_state"]["0x1100"]["floating_point"]

    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    hit = asm.split("computed_00001103_00001400:\n", 1)[1].split("computed_tail_00001103:", 1)[0]
    assert "je computed_tail_00001103" in hit
    assert "mov r12" not in hit and "lea r12" not in hit
    assert "80001103h" in hit and "jmp guest_00001400" in hit
    assert "je unwind_tail_00001103" in asm
    assert "jmp return_from_00001100" in asm.split("unwind_tail_00001103:", 1)[1]
    assert "je return_00001005" in asm.split("return_from_00001100:", 1)[1]
    assert "native_access_00001103 LABEL BYTE" in asm
    metadata = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert '{"_cont_target_00001103",' in metadata
    assert "0x1100u, 0, 0x1103u, 0x80001103u, 0, 1, " in metadata




def test_native_pointer_tails_read_the_live_target_and_rebind_the_standard_frame(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    caller, tail, method_tail, constructor = 0x1000, 0x1100, 0x1200, 0x1300
    hardware_entries = {0x2000, 0x2100, 0x2200}
    programs = {
        caller: b"\xe8" + pack("<i", tail - caller - 5) + bytes.fromhex("40 c3"),
        tail: bytes.fromhex("8b4d04 ff248500500000"),
        method_tail: bytes.fromhex("8b4d04 ff6004"),
        constructor: bytes.fromhex("c70100600000 c741040c600000 c7410818600000 c3"),
        0x2000: bytes.fromhex("8b4508 d8450c c3"),
        0x2100: bytes.fromhex("55 8bec b834000000 c9 c3"),
        0x2200: bytes.fromhex("b831000000 c3"),
    }
    code = bytearray(0x1300)
    rows = {}
    for pc, instructions in programs.items():
        code[pc-caller:pc-caller + len(instructions)] = instructions
        rows[pc] = {"address": pc, "start": hex(pc), "end": pc + len(instructions),
                    "name": f"sub_{pc:08X}", "edits": []}
    table = pack("<4I", 0x2000, 0x2100, 0x2200, 0)
    vtables = b"".join(pack("<3I", 0x2000, target, 0) for target in sorted(hardware_entries))
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(code), 0, len(code), True),
        generator.config.Section(".data", 0x5000, len(table), len(code), len(table), False),
        generator.config.Section(".rdata", 0x6000, len(vtables), len(code) + len(table), len(vtables), False),
    ])
    translator = FunctionTranslator(bytes(code) + table + vtables, rows, seh_prolog=0, seh_epilog=0,
                                    continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    callbacks = set()
    decoded = native.discover(batch, (caller, method_tail, constructor), rows, runtime_dispatch=True,
                              callback_roots=callbacks,
                              address_taken_entries=rows.keys())
    assert callbacks == hardware_entries
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    scope = native.generate(batch, tmp_path, rows.keys(), bodies, decoded=decoded,
                            runtime_dispatch=True, runtime_entries=hardware_entries)
    targets = ["0x2000", "0x2100", "0x2200"]
    assert scope["computed_tail_links"] == {"0x1103": targets, "0x1203": targets}
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    for entry in (tail, method_tail):
        site = f"{entry + 3:08X}"
        owner = asm.split(f"guest_{site}:", 1)[1].split("\nALIGN", 1)[0]
        assert (f"native_access_{site} LABEL BYTE\n mov r11d,dword ptr [r15+r10]\n"
                " mov r10,rax\n seto al\n lahf\n") in owner
        assert f"computed_tail_{site}:\n add al,07Fh\n sahf\n mov rax,r10\n mov [r14+48],r11d" in owner
        standard = owner.split(f"computed_{site}_00002100:", 1)[1].split(f"computed_{site}_00002200:", 1)[0]
        assert f" je computed_tail_{site}\n add al,07Fh\n sahf\n mov rax,r10\n" in standard
        assert "mov ebp,[r14+" in standard
        unwind = asm.split(f"unwind_tail_{site}:", 1)[1].split(f"jmp return_from_{entry:08X}", 1)[0]
        assert f"02100h\n je restore_tail_base_{site}" in unwind
        assert f"02200h\n je restore_tail_base_{site}" in unwind
        assert "02000h" not in unwind


@pytest.mark.parametrize("tracing", (False, True))
def test_native_return_restores_arithmetic_flags_until_guest_code_overwrites_them(
        generator, monkeypatch, tmp_path, tracing):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    start, callee = 0x1000, 0x1100
    continuations = (
        ("83c401", False),  # ADD ESP,1
        ("6683e801", False),  # SUB AX,1
        ("83f800", False),  # CMP EAX,0
        ("f6d8", False),  # NEG AL
        ("83d001", True),  # ADC EAX,1 reads CF
        ("40", True),  # INC EAX keeps CF
        ("46 3bf7", False),  # INC ESI / CMP ESI,EDI in the volume loop
        ("4f 89c1 83c204", False),  # DEC and MOV before ADD
        ("6bc907 83f908", False),  # IMUL and CMP
        ("40 83d001 83f800", True),  # ADC observes CF preserved by INC
        ("ff00 83f800", True),  # INC [EAX] can fault
        ("40 8b08 83f800", True),  # An intervening read can fault with CF live
        ("0faf08 83f800", True),  # IMUL ECX,[EAX] can fault
        ("33c9 83f801", False),  # XOR ECX,ECX then CMP EAX,1
        ("23c6 3bce", False),  # AND EAX,ESI then CMP ECX,ESI
        ("0bc7 83f804", False),  # OR EAX,EDI then CMP EAX,4
        ("85c0 83f807", False),  # TEST then CMP
        ("33c9 8b08 83f801", True),  # A read can fault before CMP
        ("2306 3bce", True),  # AND EAX,[ESI] can fault
        ("48 85c0", True),  # TEST does not define AF
        ("85c0", True),  # TEST EAX,EAX leaves AF undefined
        ("833800", True),  # CMP [EAX],0 can fault before flag updates
        ("89c9 8d5204 83f800", False),  # MOV and LEA can precede the overwrite
        ("8b08 83f800", True),  # MOV [EAX] can fault before the overwrite
        ("89c9 83d001 83f800", True),  # ADC uses the incoming carry
    )
    caller = bytearray()
    targets = []
    for opcode, restore in continuations:
        target = start + len(caller) + 5
        caller += b"\xe8" + pack("<i", callee - target) + bytes.fromhex(opcode)
        targets.append((target, restore))
    caller += b"\xc3"
    code = bytes(caller).ljust(callee - start, b"\x00") + b"\xc3"
    rows = {pc: {"address": pc, "start": hex(pc), "end": pc + size,
                 "name": f"sub_{pc:08X}", "edits": []}
            for pc, size in ((start, len(caller)), (callee, 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(code), 0, len(code), True),
    ])
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True,
                                    trace_functions={start} if tracing else None)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, start, rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    native.generate(batch, tmp_path, start, bodies, decoded=decoded)
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    # The frame can contain arbitrary guest control bits. Only OF and the
    # five SAHF bits may reach the host before the guest EAX load.
    entry = assembly.split("enter_registers:\n", 1)[1].split(" jmp r13", 1)[0]
    assert entry.startswith(" mov ax,WORD PTR [r14+28]\n ror ax,8\n and al,8\n"
                            " add al,078h\n sahf\n mov r10,[r14]\n mov eax,[r10+0]\n")
    assert "popfq" not in entry
    # ADD overwrites CF, PF, AF, ZF, SF and OF. All other host bits must match.
    tail = assembly.split("leave_host:\n", 1)[1].split(" ret\n", 1)[0]
    assert (" mov r13,[rsp+512]\n pushfq\n pop r11\n xor r11,r13\n"
            " test r11,NOT 08D5h\n jz restore_host_stack\n push r13\n popfq\n"
            "restore_host_stack:\n add rsp,") in tail
    for target, restore in targets:
        prefix = f"return_{target:08X}:\n"
        continuation = assembly.split(prefix, 1)[1].split(f" jmp guest_{target:08X}", 1)[0]
        assert (" sahf" in continuation) == (restore or tracing), prefix
        assert continuation.startswith(" mov [r14+")


def _direct_return_assembly(generator, monkeypatch, tmp_path, roots, programs, *, trace_functions=None):
    from tools.recomp.translator import FunctionTranslator

    start = min(roots)
    code = bytearray(max(pc + len(data) for pc, data in programs.items()) - start)
    rows = {}
    for pc, instructions in programs.items():
        code[pc-start:pc-start + len(instructions)] = instructions
        rows[pc] = {"address": pc, "start": hex(pc), "end": pc + len(instructions),
                    "name": f"sub_{pc:08X}", "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(code), 0, len(code), True),
    ])
    translator = FunctionTranslator(bytes(code), rows, seh_prolog=0, seh_epilog=0, continuations=True,
                                    trace_functions=trace_functions)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, roots, rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    native.generate(batch, tmp_path, roots, bodies, decoded=decoded)
    return (tmp_path / "group.asm").read_text(encoding="utf-8")


@pytest.mark.parametrize("callee,frequent", [
    (0x239CF5, (0x1A7165, 0x1A71C1)),
    (0x23D189, (0x23AAC6, 0x23AB57)),
    (0x220A9D, (0x1830F, 0x18441)),
    (0x240A74, (0x241520, 0x2415A5)),
    (0x2A51B2, (0x2A795B, 0x2A7A1C)),
    (0x2A51E5, (0x2A7A02, 0x2A7A9A)),
    (0x2F5530, (0x2FB445,)),
    (0x2FF4C0, (0x2FFA03, 0x2FFC90)),
])
def test_native_frequent_returns_keep_first_and_validate_stack(generator, monkeypatch, tmp_path, callee, frequent):
    from struct import pack

    first = frequent[0] - 16
    others = tuple(pc - 8 for pc in frequent)
    destinations = (first, *others, *frequent)
    programs = {pc - 5: b"\xe8" + pack("<i", callee - pc) + b"\xc3" for pc in destinations}
    roots = set(programs)
    programs[callee] = b"\xc3"
    if callee < min(roots):
        roots.add(callee)
    native = generator.native_x64_group
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, roots, programs)
    path = asm.split(f"return_from_{callee:08X}:\n", 1)[1].split(" jmp invalid_group_return", 1)[0]
    checks = [path.index(" cmp r10d,DWORD PTR "), path.index(" jne invalid_group_return")]
    for pc in (first, *frequent, *others):
        checks.append(path.index(f" cmp r10d,{native.imm(pc)}\n je return_{pc:08X}"))
    assert checks == sorted(checks) and path.count(" je return_") == len(destinations)


def test_native_direct_return_preserves_independent_entry_and_live_flags(generator, monkeypatch, tmp_path):
    from struct import pack

    # JECXZ also reaches the recursive call's continuation without a return.
    programs = {0x1000: bytes.fromhex("8d49ff e305 e8f6ffffff c3")}
    for caller, tail in ((0x1100, "39c8 c3"), (0x1200, "c3")):
        programs[caller] = b"\xe8" + pack("<i", 0x1000 - caller - 5) + bytes.fromhex(tail)
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, set(programs), programs)
    dispatch = asm.split("return_from_00001000:\n", 1)[1].split(" jmp invalid_group_return", 1)[0]
    for pc in (0x100A, 0x1105, 0x1205):
        label = f"return_{pc:08X}"
        assert asm.count(label + ":") == 1
        assert dispatch.index(" jne invalid_group_return") < dispatch.index(" je " + label)
        block = asm.split(label + ":\n", 1)[1].split(f"guest_{pc:08X}:", 1)[0]
        assert block.startswith(" mov [r14+") and " jmp " not in block
        assert (" sahf\n" in block) == (pc != 0x1105)
        assert block.endswith(" mov rax,r11\n") and " push rax" not in block
        assert (" add al,07Fh\n" in block) == (pc != 0x1105)
    assert " mov r11,rax\n seto al\n lahf\nreturn_from_00001000:\n" in asm
    assert " jmp return_from_00001000" not in asm
    assert "guest_0000100A: ; ret" in asm


@pytest.mark.parametrize("second_caller", [False, True])
def test_native_flag_neutral_return_checks_follow_the_only_ret(generator, monkeypatch, tmp_path, second_caller):
    programs = {0x1000: bytes.fromhex("8d49ff e305 e8f6ffffff c3")}
    if second_caller:
        programs[0x1100] = bytes.fromhex("e8fbfeffff c3")
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, set(programs), programs)
    label = "return_from_00001000"
    assert f" jmp {label}\n" not in asm
    ret, checks = asm.split("guest_0000100A: ; ret", 1)[1].split(label + ":\n", 1)
    assert " lea r12d,[r12+4]" in ret and " lahf" not in ret and " jmp " not in ret
    checks = checks.split(label + "_invalid:\n", 1)[0]
    native = generator.native_x64_group
    # The empty record never matches. Only a failed journal lookup may
    # test for a host exit, and only at the true start of the journal.
    probe = checks.index(f" lea r13,[r13-{native._LOG_RECORD_BYTES}]\n mov ecx,DWORD PTR [r13]")
    outer = checks.index(f" mov rcx,[r14+{native._LOG_BEGIN_AT}]")
    assert probe < checks.rindex(f" jecxz {label}_journal") < outer
    assert f" lea rcx,[r13+rcx+{native._LOG_RECORD_BYTES + 1}]\n jrcxz {label}_host\n jmp {label}_invalid" in checks
    for pc in ([0x100A, 0x1105] if second_caller else [0x100A]):
        match = checks.index(f" lea ecx,[r10-{generator.native_x64_group.imm(pc)}]")
        assert outer < match < checks.index(f" jmp guest_{pc:08X}\n")
        assert f"return_flags_ready_{pc:08X}" not in asm
        assert f"return_{pc:08X}:" not in asm
    assert " lahf" not in checks and " cmp " not in checks


def test_native_traced_return_keeps_the_stack_observer(generator, monkeypatch, tmp_path):
    programs = {0x1000: bytes.fromhex("8d49ff e305 e8f6ffffff c3")}
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, set(programs), programs,
                                  trace_functions={0x1000})
    checks = asm.split("return_from_00001000_guest:\n", 1)[1].split("return_from_00001000_invalid:", 1)[0]
    assert " jmp return_flags_ready_0000100A\n" in checks and " jmp guest_0000100A" not in checks
    observer = asm.split("return_flags_ready_0000100A:\n", 1)[1].split(" jmp guest_0000100A", 1)[0]
    assert " jrcxz trace_skip_" in observer and " jmp publish" in observer


def test_native_inner_return_cannot_exit_to_host(generator, monkeypatch, tmp_path):
    # Recursion selects the growable journal. The leaf has no external entry.
    programs = {0x1000: bytes.fromhex("8d49ff e305 e8f6ffffff e8f10f0000 c3"),
                0x2000: bytes.fromhex("c3")}
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, {0x1000}, programs)
    label = "return_from_00002000"
    checks = asm.split(label + ":\n", 1)[1].split(label + "_invalid:\n", 1)[0]
    assert f" jecxz {label}_journal\n jmp {label}_invalid" in checks
    assert f" jecxz {label}_guest\n jmp {label}_invalid" in checks
    assert "return_to_host" not in checks and f"{label}_host" not in checks


@pytest.mark.parametrize("callers", [0, 1, 2])
def test_native_multiple_returns_share_checks_at_last_return(generator, monkeypatch, tmp_path, callers):
    # The conditional branch and the recursive call end at distinct RETs.
    programs = {0x1000: bytes.fromhex("8d49ff e306 e8f6ffffff c3 c3")}
    if callers >= 1:
        programs[0x1100] = bytes.fromhex("e8fbfeffff c3")
    if callers >= 2:
        programs[0x1200] = bytes.fromhex("e8fbfdffff c3")
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, set(programs), programs)
    jump = " jmp return_from_00001000\n"
    label = "return_from_00001000:\n"
    assert asm.count(jump) == asm.count(label) == 1
    first, last = asm.split("guest_0000100A: ; ret", 1)[1].split("guest_0000100B: ; ret", 1)
    assert jump in first
    prefix, checks = last.split(label, 1)
    assert " lea r12d,[r12+4]" in prefix and " jmp " not in prefix
    assert (" lahf" in prefix) == (" lahf" in first) == (callers == 2)
    assert " mov r13,[r14+" in checks


def test_native_return_to_direct_call_reuses_slot_only_after_pop(generator, monkeypatch, tmp_path):
    # JECXZ also reaches the second call without first freeing a slot.
    programs = {0x1000: bytes.fromhex("8d49ff e305 e8f6ffffff e8f10f0000 c3"),
                0x1100: bytes.fromhex("e8fbfeffff c3"), 0x1200: bytes.fromhex("e8fbfdffff c3"),
                0x2000: b"\xc3"}
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, set(programs), programs)
    ordinary = asm.split("guest_0000100A: ; call", 1)[1].split("return_0000100A:\n", 1)[0]
    assert " jrcxz log_full_0000100A\n mov rcx,r10\n jmp log_ready_0000100A\n" in ordinary
    assert "log_full_0000100A:\n jmp grow_log_0000100A\n" in ordinary
    freed = asm.split("return_0000100A:\n", 1)[1].split("guest_memory_0000100A:", 1)[0]
    assert freed.startswith(" mov [r14+664],r13\n add al,07Fh\n sahf\n mov rax,r11\nlog_ready_0000100A:\n")
    assert "jrcxz" not in freed and "mov r13," not in freed


@pytest.mark.parametrize("width", (64, 100))
def test_native_wide_direct_return_indexes_only_after_checking_the_guest_word(generator, monkeypatch, tmp_path, width):
    from struct import pack

    start, narrow, wide = 0x1000, 0x2000, 0x2100
    caller = bytearray()
    for target in (*([wide] * width), narrow, narrow):
        after = start + len(caller) + 5
        caller += b"\xe8" + pack("<i", target - after)
    caller += b"\xc3"
    programs = {start: caller, narrow: b"\x40\xc3", wide: b"\x40\xc3"}
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, {start}, programs)
    narrow_path = asm.split("return_from_00002000:\n", 1)[1].split("return_from_00002100:", 1)[0]
    first_narrow = start + 5 * (width + 1)
    word = generator.native_x64_group.imm(first_narrow)
    assert f" cmp r10d,{word}\n je return_{first_narrow:08X}" in narrow_path
    assert "_index_" not in narrow_path
    wide_path = asm.split("return_from_00002100:\n", 1)[1].split("return_00001005:\n", 1)[0]
    guard = wide_path.index(" cmp r10d,DWORD PTR ")
    fast_case = wide_path.index(" je return_00001005")
    lookup = wide_path.index(" lea r9,return_from_00002100_index_table")
    assert guard < fast_case < lookup
    prologue = asm.split("native_run_group PROC FRAME\n", 1)[1].split(" .endprolog", 1)[0]
    allocated = int(prologue.split(" .allocstack ", 1)[1].splitlines()[0])
    assert f" mov [rsp+{allocated - 16}],r8" in wide_path
    assert f" mov [rsp+{allocated - 8}],r9" in wide_path
    assert "return_from_00002100_index_table LABEL BYTE" in asm


@pytest.mark.parametrize("width", (63, 64))
def test_native_index_preserves_direct_profiled_returns(generator, monkeypatch, tmp_path, width):
    from struct import pack

    native = generator.native_x64_group
    callee = 0x2100
    destinations = [0x1005 + 8 * i for i in range(width)]
    hot = (destinations[23], destinations[25])
    monkeypatch.setitem(native._FREQUENT_RETURNS, callee, hot)
    programs = {pc - 5: b"\xe8" + pack("<i", callee - pc) + b"\xc3" for pc in destinations}
    roots = set(programs)
    programs[callee] = b"\xc3"
    asm = _direct_return_assembly(generator, monkeypatch, tmp_path, roots, programs)
    path = asm.split("return_from_00002100:\n", 1)[1]
    first = path.index(" jne invalid_group_return\n")
    for pc in (destinations[0], *hot):
        first = path.index(f" cmp r10d,{native.imm(pc)}\n je return_{pc:08X}\n", first)
    lookup = " lea r9,return_from_00002100_index_table"
    if width == 63:
        assert lookup not in path and f" je return_{destinations[-1]:08X}\n" in path
    else:
        assert path.index(lookup) > first
        table = path.split("return_from_00002100_index_table LABEL BYTE\n", 1)[1]
        for pc in destinations:
            assert (f",return_{pc:08X}-return_from_00002100_index_table" in table) == (
                pc != destinations[0] and pc not in hot)


def test_native_compare_exchange_keeps_the_atomic_write_and_retry(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    code = bytes.fromhex("8b01 31d2 0fb111 75fb c3")
    row = {"address": entry, "name": "sub_00001000", "start": hex(entry),
           "end": entry + len(code), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    native.generate(batch, tmp_path, entry, {entry: translator.translate_function(entry, row)}, decoded=decoded)

    asm = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    assert ("native_access_00001004 LABEL BYTE\n lock cmpxchg dword ptr [r15 + rcx], edx\n"
            "guest_00001007: ; jne 0x1004\n jne poll_00001007") in asm
    assert "native_access_00001004" in faults


def test_native_title_queue_callback_signals_after_the_original_store(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x19874
    code = bytes.fromhex("8b442404 c60001 31c0 c3")
    row = {"address": entry, "name": "sub_00019874", "start": hex(entry),
           "end": entry + len(code), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    scope = native.generate(batch, tmp_path, entry, {entry: translator.translate_function(entry, row)})

    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    store = assembly.split("guest_00019878:", 1)[1].split("guest_0001987B:", 1)[0]
    assert store.index(" mov BYTE PTR [r15+rax],1") < store.index(" call native_queue_callback_complete")
    assert assembly.count(" call native_queue_callback_complete") == 1
    assert " mov ecx,r10d\n call smt9_queue_callback_complete" in assembly
    assert scope["fault_sites"]["native_access_00019878"]["pc"] == "0x19878"


def test_native_absolute_fld_keeps_an_explicit_masm_memory_base(generator):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32

    native = generator.native_x64_group
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    layout = native._native_identity_range()
    load, = decoder.disasm(bytes.fromhex("d9052c773100"), 0x11000)
    store, = decoder.disasm(bytes.fromhex("d91d2c773100"), 0x11000)
    assert native._lower_operands(load, identity_ram=layout) == (
        None, "dword ptr [r15 + 031772ch]", True)
    assert native._lower_operands(store, identity_ram=layout) == (
        None, "dword ptr [031772ch]", True)


@pytest.mark.parametrize(("encoding", "folded_address"), [
    ("8b442410", "r12 + 010h"),
    ("8b45fc", "rbp - 4"),
    ("8b80fcff0000", "rax + 0fffch"),
    ("8b80fdff0000", None),
    ("8b800000ffff", "rax - 010000h"),
    ("8b80fffffeff", None),
    ("8b0488", None),
    ("648b4010", None),
    ("8f442410", None),
])
def test_folded_displacement_stays_inside_the_win64_wrap_views(generator, encoding, folded_address):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32

    native = generator.native_x64_group
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    row, = decoder.disasm(bytes.fromhex(encoding), 0x11000)
    layout = native._native_identity_range()
    reference = native._lower_operands(row, identity_ram=layout)
    folded = native._lower_operands(row, identity_ram=layout, fold_displacement=True)
    assert native._lower_operands(row, fold_displacement=True) == native._lower_operands(row)
    if folded_address is None:
        assert folded == reference
    else:
        assert reference[0].startswith("lea r10d,")
        assert folded[0] is None and folded[2]
        assert f"[r15 + {folded_address}]" in folded[1]


@pytest.mark.parametrize("register_ops", ["", "d8c8 d8c8"])
def test_native_rotation_bases_are_rebuilt_at_each_resume(generator, monkeypatch, tmp_path, register_ops):
    from tools.recomp.translator import FunctionTranslator

    native = generator.native_x64_group
    entry = native._ROTATION_MATRIX
    # Shortened matrix with one temporary on the stack and both pointer loads.
    raw = bytes.fromhex(f"55 8bec 83ec10 8b450c d900 {register_ops} d95dfc 8b4508 d945fc {register_ops} d918 c9 c20800")
    row = {"address": entry, "name": f"sub_{entry:08X}", "start": hex(entry),
           "end": entry + len(raw), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, {entry: row}, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db={entry: row}, translator=translator)
    decoded = native.discover(batch, entry, batch.func_db)
    bodies = {entry: translator.translate_function(entry, row)}
    with pytest.raises(ValueError, match="Rotation matrix instruction sequence"):
        native.generate(batch, tmp_path, entry, bodies, decoded=decoded, identity_ram=True)
    code = decoded[entry]
    monkeypatch.setattr(native, "_ROTATION_CODE", native._pose_code_digest(code))
    reload = -6 if register_ops else -4
    monkeypatch.setattr(native, "_ROTATION_OUTPUT", code[reload - 1].address)
    edges = {ins.address: (ins.end_address,) for ins in code}
    with pytest.raises(ValueError, match="Rotation matrix control flow"):
        native._rotation_matrix_body(decoded, set(), {}, {**edges, 1: (code[4].address,)})
    native.generate(batch, tmp_path, entry, bodies, decoded=decoded, identity_ram=True)
    asm = (tmp_path / "group.asm").read_text()
    hot = asm.split(f"guest_{code[3].address:08X}:")[1].split(f"guest_{code[-2].address:08X}:")[0]
    assert hot.count(" lea r10,[r15+rbp]") == 1
    assert hot.count(" lea r11,[r15+rax]") == 2
    assert " fld dword ptr [r11]" in hot and " fstp dword ptr [r11]" in hot
    assert " fstp dword ptr [r10 - 4]" in hot and " fld dword ptr [r10 - 4]" in hot
    # Two consecutive FMULs. Direct resumption on the second FMUL or its
    # following store must preserve the entry image until that op succeeds.
    observers = {code[6].address, code[7].address} if register_ops else set()
    # Only the reload after the base change defers its address here.
    observers.update(ins.address for ins in code[reload + 1:-2])
    assert hot.count(" mov r8d,0\n") == 1
    assert hot.count(" lea r9d,[rbp-04h]") == 1
    assert hot.count(" mov r9d,eax") == 2
    for ins in code[4:-2]:
        marker = f" mov r8d,{native.imm(ins.address)}\n" if ins.address in observers else ""
        assert (f"native_fp_resume_{ins.address:08X} LABEL BYTE\n"
                f" lea r10,[r15+rbp]\n lea r11,[r15+rax]\n{marker} jmp guest_{ins.address:08X}") in asm
    table = (tmp_path / "fault_sites.inc").read_text().splitlines()
    marked = {int(line.split(", ")[3][:-1], 16) for line in table
              if line.startswith("  {native_access_") and line.count(",") >= 9
              and int(line.split(", ")[6]) & native._FAULT_MATRIX_BASES}
    assert marked == {ins.address for ins in code[3:-2] if ins.mnemonic != "fmul"}
    marked_resumes = {int(line.split(", ")[3][:-1], 16) for line in table
                      if line.startswith(("  {native_access_", "  {native_fp_")) and line.count(",") >= 9
                      and int(line.split(", ")[6]) & native._FAULT_MATRIX_RESUME}
    assert marked_resumes == observers
    # Both register operations must retain the reload's data pointer.
    for ins in code[reload + 1:-2]:
        at = ins.address - min(observers)
        distance = ins.address - code[reload].address
        assert f"  [{at}] = {{{distance}, -4, 1}}," in table


def test_native_identity_push_commits_esp_only_after_guest_store(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, callee = 0x11000, 0x11010
    # PUSH ESP, PUSH DWORD PTR [ESP+4], CALL, ADD ESP,8, RET.
    raw = bytes.fromhex("54 ff742404 e806000000 83c408 c3 9090 c3")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                 "end": end, "edits": []}
            for pc, end in ((entry, entry + 14), (callee, callee + 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    ordinary, direct = tmp_path / "ordinary", tmp_path / "direct"
    ordinary.mkdir()
    direct.mkdir()
    native.generate(batch, ordinary, entry, bodies, decoded=decoded)
    native.generate(batch, direct, entry, bodies, decoded=decoded, identity_ram=True)

    asm = (direct / "group.asm").read_text()
    for pc, value in ((0x11000, "r12d"), (0x11001, "r11d"), (0x11005, "01100Ah")):
        assert (f"native_access_{pc:08X} LABEL BYTE\n"
                f" mov DWORD PTR [r15+r12-4],{value}\n lea r12d,[r12-4]") in asm
    read = asm.index("native_stack_input_00011001 LABEL BYTE")
    write = asm.index("native_access_00011001 LABEL BYTE")
    assert read < write
    assert " mov r11d,dword ptr [r15 + r12 + 4]" in asm[read:write]
    for name in ("resume_sites.inc", "fault_sites.inc", "fp_sites.inc"):
        assert (ordinary / name).read_bytes() == (direct / name).read_bytes()
    assert " mov DWORD PTR [r15+r10],r12d\n mov r12d,r10d" in (ordinary / "group.asm").read_text()


def test_native_stack_inputs_and_indirect_targets_use_the_mapped_operand(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    root, leaf = 0x11000, 0x11040
    # PUSH [EBP+8], PUSH [abs], CALL [EAX+4], CALL [abs], ADD ESP,8, RET.
    raw = bytes.fromhex("ff7508 ff35f0895400 ff5004 ff15c80d3800 83c408 c3")
    image = raw.ljust(leaf - root, b"\x90") + b"\xc3"
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((root, root + len(raw)), (leaf, leaf + 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", root, len(image), 0, len(image), True)])
    translator = FunctionTranslator(image, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, rows.keys(), rows, runtime_dispatch=True)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}
    ordinary, direct = tmp_path / "ordinary", tmp_path / "direct"
    for directory in (ordinary, direct):
        directory.mkdir()
        native.generate(batch, directory, rows.keys(), bodies, decoded=decoded, runtime_dispatch=True,
                        runtime_entries={leaf}, identity_ram=directory == direct)
    asm = (direct / "group.asm").read_text()
    for pc, source, address in ((root, "stack_input", "r15 + rbp + 8"),
                                (root + 3, "stack_input", "05489f0h"),
                                (root + 9, "call_target", "r15 + rax + 4"),
                                (root + 12, "call_target", "0380dc8h")):
        read = asm.index(f"native_{source}_{pc:08X} LABEL BYTE\n mov r11d,dword ptr [{address}]")
        write = asm.index(f"native_access_{pc:08X} LABEL BYTE")
        assert read < write
    for name in ("resume_sites.inc", "fault_sites.inc", "fp_sites.inc"):
        assert (ordinary / name).read_bytes() == (direct / name).read_bytes()


def test_native_x87_folds_displacement_before_publishing_fdp(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x11000
    # FLD [ESP+16], FADD [EBP-4], FMUL [EAX+ECX*4+8], FSTP [EDI+65533], RET.
    raw = bytes.fromhex("d9442410 d845fc d84c8808 d99ffdff0000 c3")
    row = {"address": entry, "name": f"sub_{entry:08X}", "start": hex(entry),
           "end": entry + len(raw), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    bodies = {entry: translator.translate_function(entry, row)}
    baseline, direct = tmp_path / "baseline", tmp_path / "direct"
    baseline.mkdir()
    direct.mkdir()
    native.generate(batch, baseline, entry, bodies, decoded=decoded)
    native.generate(batch, direct, entry, bodies, decoded=decoded, identity_ram=True)

    def guest_span(directory, pc, next_pc):
        text = (directory / "group.asm").read_text()
        return text[text.index(f"guest_{pc:08X}:"):text.index(f"guest_{next_pc:08X}:")]

    for pc, end, memory, fdp in (
        (0x11000, 0x11004, "fld dword ptr [r15 + r12 + 010h]", "lea r9d,[r12+010h]"),
        (0x11004, 0x11007, "fadd dword ptr [r15 + rbp - 4]", "lea r9d,[rbp-04h]"),
    ):
        span = guest_span(direct, pc, end)
        marker = f"native_access_{pc:08X} LABEL BYTE"
        assert span.index(marker) < span.index(memory) < span.index(fdp)
        assert "lea r10d" not in span
        assert "mov r9d,r10d" in guest_span(baseline, pc, end)

    for pc, end in ((0x11007, 0x1100B), (0x1100B, 0x11011)):
        assert guest_span(baseline, pc, end) == guest_span(direct, pc, end)
    for file in ("resume_sites.inc", "fault_sites.inc", "fp_sites.inc"):
        assert (baseline / file).read_bytes() == (direct / file).read_bytes()


def test_native_pop_to_memory_preserves_the_post_pop_address(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    code = bytes.fromhex("50 8f442404 51 648f0500000000 c3")
    row = {"address": entry, "name": "sub_00001000", "start": hex(entry),
           "end": entry + len(code), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    native.generate(batch, tmp_path, entry, {entry: translator.translate_function(entry, row)}, decoded=decoded)

    asm = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    assert " lea r10d,[r12 + 4 + 4]" in asm
    assert " mov r10d,DWORD PTR [r14+32]" in asm
    for pc in ("00001001", "00001006"):
        assert f"native_pop_store_{pc} LABEL BYTE\n mov dword ptr [r15+r10],r11d\n lea r12d,[r12+4]" in asm
        assert f"{{native_pop_store_{pc}, 0, native_access_{pc}," in faults


def test_native_bit_string_uses_wrapped_guest_address_and_original_flags(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    code = bytes.fromhex("b825000000 0fab0424 0fa30424 c3")
    row = {"address": entry, "name": "sub_00001000", "start": hex(entry),
           "end": entry + len(code), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    native.generate(batch, tmp_path, entry, {entry: translator.translate_function(entry, row)}, decoded=decoded)

    assembly = (tmp_path / "group.asm").read_text()
    faults = (tmp_path / "fault_sites.inc").read_text()
    for pc, mnemonic in ((0x1005, "bts"), (0x1009, "bt")):
        assert (f"native_access_{pc:08X} LABEL BYTE\n {mnemonic} DWORD PTR [r15+r10],r13d\n"
                " setc r10b") in assembly
        assert f"native_access_{pc:08X}" in faults
    assert " sar r13d,5\n lea r10d,[r10+r13*4]\n mov r13d,eax\n and r13d,31\n push r11\n popfq" in assembly
    assert " and r11d,0FFFFFFFEh\n or r11d,r10d\n push r11\n popfq" in assembly


@pytest.mark.parametrize(("machine_code", "expected"), [
    ("69f646d7ffff", "esi, esi, -10426"),
    ("6669c00080", "ax, ax, -32768"),
    ("69050102030000000080", "eax, dword ptr [r15 + 030201h], -2147483648"),
    ("6bc0ff", "eax, eax, -1"),
    ("69db12170000", "ebx, ebx, 01712h"),
])
def test_native_imul_formats_signed_masm_immediates(generator, machine_code, expected):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32

    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    instruction = next(decoder.disasm(bytes.fromhex(machine_code), 0x1000))
    _, operands, _ = generator.native_x64_group._lower_operands(instruction)
    assert operands == expected


def test_native_compact_lea_and_jump_keep_exception_sites(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("8d2424 8d4d00 8d35efcdab00 8d5810 eb01 90 0f90c2 8b3f c3")
    function = {"address": start, "name": "sub_00001000", "start": hex(start),
                "end": start + len(raw), "edits": []}
    functions = {start: function}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, start, functions)
    native.generate(batch, tmp_path, start, {start: translator.translate_function(start, function)},
                    decoded=decoded)
    assembly = (tmp_path / "group.asm").read_text()
    assert "guest_00001000: ; lea esp, [esp]\n\nguest_00001003:" in assembly
    assert "\n mov ecx,ebp\n" in assembly
    assert "\n mov esi,0ABCDEFh\n" in assembly
    assert "\n lea ebx, [rax + 010h]\n" in assembly
    assert "guest_0000100F: ; jmp 0x1012\n\nguest_00001012:" in assembly
    assert "native_access_00001015 LABEL BYTE\n mov edi, dword ptr [r15 + rdi]" in assembly
    assert "{native_access_00001015, 0, 0, 0x1015u," in (tmp_path / "fault_sites.inc").read_text()


@pytest.mark.parametrize("barrier", [" ALIGN 16", " db 090h", " nop", " region ENDP"])
def test_native_jump_keeps_displacement_across_emitted_bytes(generator, barrier):
    jump = " jmp publication_00001012"
    lines = [jump, "PUBLIC paired_entry", "paired_entry LABEL BYTE", barrier, "publication_00001012::"]
    generator.native_x64_group._elide_jumps_to_next_label(lines)
    assert lines[0] == jump


def test_native_discovery_follows_published_virtual_method_tables(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    root = 0x1000
    methods = (0x1030, 0x1040, 0x1050)
    data_like_entry, single_method = 0x1060, 0x1070
    constructor = bytes.fromhex("c70100300000 c7410414300000 c7410824300000 8b01 ff5008 c3")
    text = bytearray(0x71)
    text[:len(constructor)] = constructor
    for address in (*methods, data_like_entry, single_method):
        text[address - root] = 0xC3
    table = bytearray(0x90)
    table[:28] = pack("<7I", *methods, 42, data_like_entry, data_like_entry, 42)
    table[0x20:0x28] = pack("<2I", 0x3030, single_method)
    table[0x30:0x44] = pack("<5I", 0, 8, 0, 0x3070, 0x3050)
    table[0x50:0x60] = pack("<4I", 0, 0, 1, 0x3060)
    table[0x60:0x6c] = pack("<3I", 0x3064, 0x3070, 0)
    type_name = b".?AVSingleMethod@@\0"
    table[0x78:0x78 + len(type_name)] = type_name
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", root, len(text), 0, len(text), True),
        generator.config.Section(".rdata", 0x3000, len(table), len(text), len(table), False),
    ])
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": end, "edits": []}
            for pc, end in ((root, root + len(constructor)), *((target, target + 1)
                                                             for target in (*methods, data_like_entry, single_method)))}
    for signature, expected in ((0, {*methods, single_method}), (1, set(methods))):
        table[0x30:0x34] = pack("<I", signature)
        translator = FunctionTranslator(bytes(text) + table, rows, seh_prolog=0, seh_epilog=0, continuations=True)
        callbacks = set()
        batch = SimpleNamespace(func_db=rows, translator=translator)
        decoded = generator.native_x64_group.discover(batch, root, rows, runtime_dispatch=True,
                                                     callback_roots=callbacks, address_taken_entries=rows.keys())
        assert callbacks == expected
        assert decoded.keys() == {root, *expected}


def test_native_external_switch_registers_all_dispatch_entries(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    root = 0x1000
    arms = (0x1030, 0x1040, 0x1050)
    switch = bytes.fromhex("83f802 7707 ff248500300000 c3")
    text = bytearray(0x51)
    text[:len(switch)] = switch
    for address in arms:
        text[address - root] = 0xC3
    pointers = pack("<3I", *arms)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", root, len(text), 0, len(text), True),
        generator.config.Section(".rdata", 0x3000, len(pointers), len(text), len(pointers), False),
    ])
    lengths = {root: len(switch), **dict.fromkeys(arms, 1)}
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc), "end": pc + size, "edits": []}
            for pc, size in lengths.items()}
    translator = FunctionTranslator(bytes(text) + pointers, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    callbacks = set()
    batch = SimpleNamespace(func_db=rows, translator=translator)
    decoded = generator.native_x64_group.discover(batch, root, rows, runtime_dispatch=True,
                                                 callback_roots=callbacks, address_taken_entries=rows.keys())
    assert callbacks == set(arms)
    assert decoded.keys() == {root, *arms}


def test_native_discovery_registers_a_bounded_byte_opcode_table(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    root, first, second = 0x1000, 0x1030, 0x1040
    code = bytes.fromhex("3c01 8bce 770a 0fb6c0 ff148500300000 c3")
    text = bytearray(0x41)
    text[:len(code)] = code
    text[first - root] = text[second - root] = 0xC3
    table = pack("<2I", first, second)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", root, len(text), 0, len(text), True),
        generator.config.Section(".data", 0x3000, len(table), len(text), len(table), False),
    ])
    sizes = {root: len(code), first: 1, second: 1}
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                 "end": pc + size, "section": ".text", "edits": []} for pc, size in sizes.items()}
    native = generator.native_x64_group

    def discover(code, data):
        translator = FunctionTranslator(bytes(code) + data, rows, seh_prolog=0, seh_epilog=0,
                                        continuations=True)
        batch = SimpleNamespace(func_db=rows, translator=translator)
        callbacks = set()
        decoded = native.discover(batch, root, rows, runtime_dispatch=True, callback_roots=callbacks,
                                  address_taken_entries=rows.keys())
        return callbacks, set(decoded)

    assert discover(text, table) == ({first, second}, {root, first, second})
    assert discover(text.replace(bytes.fromhex("8bce"), bytes.fromhex("8bc6")), table) == (set(), {root})
    assert discover(text.replace(bytes.fromhex("3c01"), bytes.fromhex("3c02")), table) == (set(), {root})
    assert discover(text, pack("<2I", first, second + 1)) == (set(), {root})


def test_native_discovery_follows_state_dispatch_records(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    caller, first, second, table_address = 0x1000, 0x1030, 0x1040, 0x3000
    lookup = bytes.fromhex(
        "bf00300000 0fbfc1 3b0500300000 740c 663bcb 7c0a 83c708 3b07 75f4 ff5704 c3")
    text = bytearray(0x41)
    text[:len(lookup)] = lookup
    text[first - caller] = text[second - caller] = 0xC3
    records = (0, first, 16, second, 0xffffffff, 0)
    table = pack("<6I", *records)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(text), 0, len(text), True),
        generator.config.Section(".data", table_address, len(table), len(text), len(table), False),
    ])
    sizes = {caller: len(lookup), first: 1, second: 1}
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                 "end": pc + size, "section": ".text", "edits": []} for pc, size in sizes.items()}
    native = generator.native_x64_group

    def discover(code, data):
        translator = FunctionTranslator(bytes(code) + data, rows, seh_prolog=0, seh_epilog=0,
                                        continuations=True)
        batch = SimpleNamespace(func_db=rows, translator=translator)
        callbacks = set()
        decoded = native.discover(batch, caller, rows, runtime_dispatch=True, callback_roots=callbacks,
                                  address_taken_entries=rows.keys())
        return callbacks, set(decoded)

    assert discover(text, table) == ({first, second}, {caller, first, second})
    assert discover(text, pack("<6I", *records[:4], 32, 0)) == (set(), {caller})
    assert discover(text, pack("<6I", 0, first, 16, second + 1, *records[4:])) == (set(), {caller})
    stray_stride = text.replace(bytes.fromhex("83c708"), bytes.fromhex("83c704"))
    assert discover(stray_stride, table) == (set(), {caller})


def test_native_discovery_includes_whole_static_callback_table(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    caller, first, second = 0x1000, 0x1030, 0x1040
    loop = bytes.fromhex("b800300000 bf10300000 39f8 89c6 730f 8b06 85c0 7402 ffd0 83c604 39fe 72f1 c3")
    text = bytearray(0x41)
    text[:len(loop)] = loop
    text[first - caller] = text[second - caller] = 0xC3
    table = pack("<4I", 0, first, 0xFFFFFFFF, second)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(text), 0, len(text), True),
        generator.config.Section(".rdata", 0x3000, len(table), len(text), len(table), False),
    ])
    rows = {pc: {"_addr": pc, "address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                 "end": end, "section": ".text", "edits": []}
            for pc, end in ((caller, caller + len(loop)), (first, first + 1), (second, second + 1))}
    recipe = {"functions": list(rows.values()), "manual_protected": [],
              "dispatch": [(hex(entry), row["name"]) for entry, row in rows.items()]}
    translator = FunctionTranslator(bytes(text) + table, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    callbacks = set()
    region, _ = generator._native_plan(batch, recipe, caller, runtime_dispatch=True, callback_roots=callbacks)

    assert callbacks == {first, second}
    assert region.keys() == {caller, first, second}

    translator.xbe_data = bytes(text) + pack("<4I", 0, first, 0xFFFFFFFF, first + 1)
    callbacks.clear()
    region, _ = generator._native_plan(batch, recipe, caller, runtime_dispatch=True, callback_roots=callbacks)
    assert not callbacks
    assert region.keys() == {caller}


def test_native_retry_list_exit_uses_original_flags_and_end_of_list(generator):
    from tools.recomp.disasm import Disassembler

    functions = json.loads((ROOT / "config/codegen.json").read_bytes())["functions"]
    row = next(item for item in functions if item["address"] == 0x16959F)
    native = generator.native_x64_group
    decoder = Disassembler()
    start = 0x1695D4
    code = bytes.fromhex("85c0 0f847d040000")
    decoded = decoder.disassemble_function(code, start, start + len(code))
    assert native.native_retry_exit_edits(row, decoded) == {0: 0x1695D6}
    different_test = bytes.fromhex("85c9") + code[2:]
    assert not native.native_retry_exit_edits(
        row, decoder.disassemble_function(different_test, start, start + len(code)))
    instructions = native._retry_exit_lines(0x1695D6, "retry_done", "retry_original")
    assert instructions == [
        " je retry_done", " pushfq", " cmp ecx,eax", " jne retry_list_not_empty_001695D6",
        " popfq", " jmp retry_done", "retry_list_not_empty_001695D6:", " popfq", " jmp retry_original",
    ]


def test_native_window_transition_uses_copied_window_rectangle(generator):
    from tools.recomp.disasm import Disassembler

    functions = json.loads((ROOT / "config/codegen.json").read_bytes())["functions"]
    row = next(item for item in functions if item["address"] == 0x10D6C8)
    native = generator.native_x64_group
    decoder = Disassembler()
    start = 0x10D6CE
    code = bytes.fromhex("8bf1 6a3c ff742410 8d4634 50 c7460402000000 897e08 e817ad1200 83c40c")
    decoded = decoder.disassemble_function(code, start, start + len(code))
    assert native.native_window_transition_edits(row, decoded) == (0, 1)
    changed = code.replace(bytes.fromhex("e817ad1200"), bytes.fromhex("e818ad1200"))
    assert not native.native_window_transition_edits(
        row, decoder.disassemble_function(changed, start, start + len(changed)))


def test_native_disc_anchor_keeps_the_original_call_boundary(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    functions = json.loads((ROOT / "config/codegen.json").read_bytes())["functions"]
    row = next(item for item in functions if item["address"] == native.DISC_ANCHOR_ENTRY)
    start, site = 0x36936, 0x36950
    code = bytes.fromhex("8d3440 8d34b540283800 8975d4 8db9b0000000 a5 a5 50 ff7314 a5 e824f2ffff")
    decoder = Disassembler()
    decoded = decoder.disassemble_function(code, start, start + len(code))
    assert native.native_disc_anchor_edits(row, decoded) == (0,)
    changed = code[:-4] + bytes.fromhex("25f2ffff")
    assert not native.native_disc_anchor_edits(
        row, decoder.disassemble_function(changed, start, start + len(changed)))
    bodies = {native.DISC_ANCHOR_ENTRY: row["edits"][0][2]}
    instructions = {native.DISC_ANCHOR_ENTRY: decoded}
    owner = {site: native.DISC_ANCHOR_ENTRY}
    assert native._verify_disc_anchor(bodies, instructions, owner, set())
    with pytest.raises(ValueError, match="different call boundary"):
        native._verify_disc_anchor(bodies, instructions, owner, {site})


def test_native_discovery_follows_constant_writes_to_called_cells(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    caller, writer, initial, replacement, uncalled = 0x1000, 0x1020, 0x1040, 0x1048, 0x1050
    programs = {
        caller: bytes.fromhex("e81b000000 ff1500300000 c3"),
        writer: bytes.fromhex("c7050030000048100000 c7050430000050100000 c3"),
        initial: bytes.fromhex("c3"),
        replacement: bytes.fromhex("c3"),
        uncalled: bytes.fromhex("c3"),
    }
    text = bytearray(0x51)
    for start, code in programs.items():
        offset = start - caller
        text[offset:offset + len(code)] = code
    table = pack("<2I", initial, uncalled)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(text), 0, len(text), True),
        generator.config.Section(".data", 0x3000, len(table), len(text), len(table), False),
    ])
    rows = {pc: {"_addr": pc, "address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                 "end": pc + len(code), "section": ".text", "edits": []}
            for pc, code in programs.items()}
    translator = FunctionTranslator(bytes(text) + table, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    callbacks = set()
    region = native.discover(batch, caller, rows, runtime_dispatch=True, callback_roots=callbacks)

    assert callbacks == {initial, replacement}
    assert region.keys() == {caller, writer, initial, replacement}

    callbacks.clear()
    region = native.discover(batch, caller, rows, kernel_imports={0x3000: "NtClose"},
                             runtime_dispatch=True, callback_roots=callbacks)
    assert not callbacks
    assert region.keys() == {caller, writer}


@pytest.mark.parametrize("enclosing, filter_entry", [(-1, 0x1030), (0, 0x1030), (-1, 0x1080)])
def test_native_plan_follows_the_outer_crt_scope(generator, monkeypatch, enclosing, filter_entry):
    from struct import pack

    parent, prolog, handler, scope = 0x1000, 0x2000, 0x1040, 0x3000

    def push(pc, value):
        return SimpleNamespace(address=pc, end_address=pc + 2, mnemonic="push",
                               operands=[SimpleNamespace(type="imm", imm=value)],
                               is_call=False, is_branch=False)

    code = {
        parent: [push(parent, 0x18), push(parent + 2, scope),
                 SimpleNamespace(address=parent + 4, end_address=parent + 9, mnemonic="call",
                                 is_call=True, call_target=prolog)],
        **{address: [SimpleNamespace(address=address, mnemonic="ret", is_call=False, is_branch=False)]
           for address in (prolog, 0x1030, handler)},
    }
    bounds = {address: {"end": address + (0x80 if address == parent else 8)} for address in code}

    def read_scope(start, end):
        assert (start, end) == (scope, scope + 12)
        return pack("<iII", enclosing, filter_entry, handler)

    translator = SimpleNamespace(lifter=SimpleNamespace(SEH_PROLOGS={prolog}), _read_func_bytes=read_scope)
    batch = SimpleNamespace(func_db=bounds, translator=translator)
    recipe = {
        "manual_protected": [],
        "functions": [{"address": address, "edits": []} for address in code],
    }
    monkeypatch.setattr(generator.native_x64_group, "_decode_function",
                        lambda batch, address, terminal_cells: code[address])
    exceptions = set()
    region, reviewed = generator._native_plan(batch, recipe, parent, exception_roots=exceptions)
    expected = {0x1030, handler} if enclosing == -1 and filter_entry < handler else set()
    assert exceptions == expected
    assert region.keys() == {parent, prolog} | expected
    assert not reviewed


def test_native_plan_follows_cpp_scope_funclets_on_their_own_entries(generator, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    parent, cleanup, first_catch, second_catch = 0x1000, 0x1020, 0x1040, 0x1050
    prolog, thunk, personality = 0x1080, 0x1090, 0x10a0
    distant_cleanup, distant_catch = 0x10b0, 0x10c0
    info, unwind, tries, first_handlers, second_handlers = range(0x1200, 0x1340, 0x40)
    image = bytearray(0x400)

    def put(address, data):
        start = address - parent
        image[start:start + len(data)] = data

    def jump(opcode, address, target):
        return bytes((opcode,)) + pack("<i", target - address - 5)

    put(parent, b"\xb8" + pack("<I", thunk) + jump(0xe8, parent + 5, prolog) + b"\xc3")
    put(thunk, b"\xb8" + pack("<I", info) + jump(0xe9, thunk + 5, personality))
    callable_addresses = (cleanup, first_catch, second_catch, prolog, personality, distant_cleanup, distant_catch)
    for address in callable_addresses:
        put(address, b"\xc3")
    put(info, pack("<7I", 0x19930520, 4, unwind, 2, tries, 0, 0))
    put(unwind, pack("<8I", 0xffffffff, cleanup, 0xffffffff, distant_cleanup, 0xffffffff, 0, 0xffffffff, 0))
    put(tries, pack("<10I", 0, 0, 1, 1, first_handlers, 2, 2, 3, 2, second_handlers))
    put(first_handlers, pack("<4I", 0, 0, 0, first_catch))
    put(second_handlers, pack("<8I", 0, 0, 0, second_catch, 0, 0, 0, distant_catch))
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(image), 0, len(image), True)])
    ends = {parent: 0x1060, thunk: thunk + 10}
    ends.update((address, address + 1) for address in callable_addresses)
    functions = {address: {"address": address, "end": end, "edits": []} for address, end in ends.items()}
    native = generator.native_x64_group
    local_handlers = {cleanup, first_catch, second_catch}
    cases = (
        (0x19930520, False, local_handlers, set()),
        (0x19930520, True, local_handlers | {thunk, distant_cleanup, distant_catch}, {personality}),
        (0, True, set(), set()),
    )
    for magic, runtime_dispatch, handlers, callees in cases:
        put(info, pack("<I", magic))
        translator = FunctionTranslator(bytes(image), functions, seh_prolog=prolog, seh_epilog=0, continuations=True)
        batch = SimpleNamespace(func_db=functions, translator=translator)
        exceptions = set()
        decoded = native.discover(batch, parent, functions, runtime_dispatch=runtime_dispatch,
                                  exception_roots=exceptions)
        assert exceptions == handlers
        assert decoded.keys() == {parent, prolog} | handlers | callees
        assert {i.address for i in decoded[parent]}.isdisjoint(handlers)


def test_native_fault_histories_share_sorted_producer_ranges(generator):
    native = generator.native_x64_group
    table = native._fault_table(
        {"probe_a": 0x100, "probe_b": 0x200, "probe_c": 0x300,
         "native_sched_thread_test": 0x100, "native_sched_pending_test": 0x100,
         "native_sched_apc_enable_test": 0x100},
        {0x100: {0, 0x120, 0x140}, 0x200: {0x140}, 0x300: {0x140, 0x120, 0}},
        {0x120: ("producer_a", 0), 0x140: ("producer_b", 0)},
        {0: 0, 0x120: 2, 0x140: 1},
        1, set(), {}, {}, {}, [],
    )
    assert "native_group_fault_history[] = {\n  0, 1, 2, 1\n};" in table
    assert "{probe_a, 0, 0, 0x100u, 0, 3," in table
    assert "{probe_b, 0, 0, 0x200u, 3, 1," in table
    assert "{probe_c, 0, 0, 0x300u, 0, 3, 0," in table
    fault_flags = native._FAULT_SAVED_FLAGS | native._FAULT_POLL_FLAGS
    for site in ("thread", "pending", "apc_enable"):
        assert f"{{native_sched_{site}_test, 0, 0, 0x100u, 0, 3, {fault_flags}," in table


def test_indirect_argument_capture_accepts_stack_references_without_writing_esp(generator):
    from tools.recomp.disasm import Disassembler

    pc = 0x1010
    raw = bytes.fromhex("50 89542418 8d4c2410 6a01 c644242701 ffd0")
    source = (
        "    { _cont_esp_00001010 = g_esp;\n"
        "    PUSH32(esp, eax);\n"
        "    MEM32(esp + 0x18) = edx;\n"
        "    ecx = esp + 0x10;\n"
        "    PUSH32(esp, 1);\n"
        "    MEM8(esp + 0x27) = 1;\n"
        "    { _cont_target_00001010 = eax; PUSH32(esp, 0x00001012u);\n"
    )
    disasm = Disassembler()

    def delta(code, body):
        instructions = disasm.disassemble_function(code, 0x1000, 0x1000 + len(code))
        rows = {ins.address: (ins, None) for ins in instructions}
        return generator.native_x64_group._argument_sp_delta(body, rows, rows.keys(), pc, pc + 2)

    assert delta(raw, source) == 12
    with pytest.raises(ValueError, match="argument setup changed"):
        delta(raw, source.replace("ecx = esp +", "esp = esp +"))
    with pytest.raises(ValueError, match="argument changes ESP"):
        delta(raw.replace(bytes.fromhex("8d4c2410"), bytes.fromhex("8d642410")), source)


def test_indirect_argument_capture_preserves_x87_stack_arguments(generator):
    from tools.recomp.disasm import Disassembler

    raw = bytes.fromhex("51 d9442404 d91c24 ffd0")
    instructions = Disassembler().disassemble_function(raw, 0x1000, 0x1000 + len(raw))
    rows = {ins.address: (ins, None) for ins in instructions}
    source = (
        "    { _cont_esp_00001008 = g_esp;\n"
        "    PUSH32(esp, ecx);\n"
        "    g_fp_instruction_pointer = 0x00001001u; g_fp_opcode = 0x144u; g_fp_code_selector = 8;"
        " g_fp_data_pointer = esp + 4; g_fp_data_selector = 0x10;\n"
        "    fp_push(MEMF(esp + 4)); /* fld float */\n"
        "    g_fp_instruction_pointer = 0x00001005u; g_fp_opcode = 0x11Cu; g_fp_code_selector = 8;"
        " g_fp_data_pointer = esp; g_fp_data_selector = 0x10;\n"
        "    MEMF(esp) = (float)fp_top(); fp_pop(); /* fstp */\n"
        "    { _cont_target_00001008 = eax; PUSH32(esp, 0x0000100Au);\n"
    )
    delta = generator.native_x64_group._argument_sp_delta
    assert delta(source, rows, rows.keys(), 0x1008, 0x100A) == 8
    with pytest.raises(ValueError, match="argument setup changed"):
        delta(source.replace("MEMF(esp + 4)", "MEMF(esp + 8)"), rows, rows.keys(), 0x1008, 0x100A)
    with pytest.raises(ValueError, match="argument setup leaves the stack prefix"):
        delta(source.replace("    PUSH32(esp, ecx);\n", ""), rows, rows.keys(), 0x1008, 0x100A)


def test_indirect_argument_capture_counts_the_reserved_float_slots(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    code = bytes.fromhex(
        "50 ff7520 ff751c 83ec10 db4518 d95c240c db4514 d95c2408 "
        "db4510 d95c2404 db45f4 d91c24 89d9 b88b111500 ffd0 c3"
    )
    end = start + len(code)
    rows = {start: {"start": hex(start), "end": end, "name": "sub_00001000"}}
    translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    instructions = Disassembler().disassemble_function(code, start, end)
    by_pc = {ins.address: (ins, None) for ins in instructions}
    call = instructions[-2]
    translator._recovered_cfg[start] = {"instructions": instructions, "end": end, "jump_tables": {}}
    body = translator.translate_function(start, rows[start])
    delta = generator.native_x64_group._argument_sp_delta
    assert delta(body, by_pc, by_pc.keys(), call.address, call.end_address) == 32
    with pytest.raises(ValueError, match="argument setup changed"):
        delta(body.replace("esp = esp - 0x10;", "esp = esp - 0x14;"),
              by_pc, by_pc.keys(), call.address, call.end_address)


def test_indirect_argument_capture_keeps_exception_head_and_unsigned_store(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import Lifter

    raw = bytes.fromhex("6aff 64a100000000 50 64892500000000 51 c744241cffffffff ff5210")
    pc = 0x1000 + len(raw) - 3
    lifter = Lifter()
    lifter.architectural_flags = True

    def delta(code, changed_registration=None):
        instructions = Disassembler().disassemble_function(code, 0x1000, pc + 3)
        rows = {ins.address: (ins, None) for ins in instructions}
        lines = lifted_prefix if changed_registration is None else [
            changed_registration if line == "MEM32(XBOX_FS_BASE) = esp;" else line
            for line in lifted_prefix
        ]
        body = f"    {{ _cont_esp_{pc:08X} = g_esp;\n"
        body += "".join(f"    {line}\n" for line in lines)
        body += f"    {{ _cont_target_{pc:08X} = MEM32(edx + 0x10); PUSH32(esp, 0x{pc + 3:08X}u);\n"
        return generator.native_x64_group._argument_sp_delta(body, rows, rows.keys(), pc, pc + 3)

    original = Disassembler().disassemble_function(raw, 0x1000, pc + 3)
    lifted_prefix = [line for ins in original[:-1] for line in lifter.lift_instruction(ins)]
    assert "MEM32(esp + 0x1C) = 0xFFFFFFFFu;" in lifted_prefix
    assert delta(raw) == 16
    with pytest.raises(ValueError, match="argument setup changed"):
        delta(raw, "MEM32(XBOX_FS_BASE + 4) = esp;")
    with pytest.raises(ValueError, match="exception registration changed"):
        delta(raw.replace(bytes.fromhex("64892500000000"), bytes.fromhex("64892504000000")))


def test_cpp_detached_indirect_call_preserves_legacy_parent_fields(generator, monkeypatch, tmp_path):
    import re
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    parent, handler, exit_pc = 0x1000, 0x1010, 0x1028
    prolog, thunk, personality, target = 0x1100, 0x1108, 0x1118, 0x1140
    info, unwind, tries, handlers, cell = 0x1200, 0x1240, 0x1280, 0x12c0, 0x1300
    image = bytearray(b"\x90" * 0x400)

    def put(pc, value):
        image[pc - parent:pc - parent + len(value)] = value

    def jump(opcode, pc, target):
        return bytes((opcode,)) + pack("<i", target - pc - 5)

    put(parent, b"\xb8" + pack("<I", thunk) + jump(0xe8, parent + 5, prolog)
        + jump(0xe9, parent + 10, exit_pc))
    put(handler, b"\xff\x15" + pack("<I", cell) + b"\x83\xc0\x07\xc3")
    put(exit_pc, jump(0xe8, exit_pc, target) + bytes.fromhex("31c0c3"))
    put(prolog, bytes.fromhex("8be9c3"))
    put(thunk, b"\xb8" + pack("<I", info) + jump(0xe9, thunk + 5, personality))
    put(personality, b"\xc3")
    put(target, bytes.fromhex("b902000000 4975fd 83c003 c3"))
    put(info, pack("<7I", 0x19930520, 2, unwind, 1, tries, 0, 0))
    put(unwind, pack("<4I", 0xffffffff, 0, 0xffffffff, 0))
    put(tries, pack("<5I", 0, 0, 1, 1, handlers))
    put(handlers, pack("<4I", 0, 0, 0, handler))
    ends = {parent: exit_pc + 8, handler: handler + 10, prolog: prolog + 3,
            thunk: thunk + 10, personality: personality + 1, target: target + 12}
    functions = {pc: {"address": pc, "name": f"sub_{pc:08X}", "end": end, "edits": []}
                 for pc, end in ends.items()}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(image), 0, len(image), True)])
    translator = FunctionTranslator(bytes(image), functions, seh_prolog=prolog, seh_epilog=0,
                                    continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    exception_roots = set()
    indirect_cells = {cell: (target,)}
    decoded = native.discover(batch, parent, functions, exception_roots=exception_roots,
                              indirect_cells=indirect_cells)
    assert exception_roots == {handler}
    roots = {parent} | exception_roots
    bodies = {pc: generator.lower_exception_continuation(
        translator.translate_function(pc, functions[pc])) for pc in decoded}
    receipt = native.generate(batch, tmp_path, roots, bodies, decoded=decoded, indirect_cells=indirect_cells)
    assert receipt["detached_indirect_archive_sites"] == {"0x1000": {"0x1010": ["0x1010"]}}
    assert receipt["saved_call_aliases"].get("0x1000", []) == []
    metadata = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    target_slots = re.findall(r'"_cont_target_00001010", offsetof\(NativeGroupActivation, locals\[(\d+)\]\)',
                              metadata)
    address_slots = re.findall(r'"_cont_esp_00001010", offsetof\(NativeGroupActivation, locals\[(\d+)\]\)',
                               metadata)
    assert len(target_slots) == len(address_slots) == 2
    # The live binding reserves zero for an absent slot, including on shared entries.
    assert all(0 < int(slot) <= 0xffff for slot in (*target_slots, *address_slots))
    assert target_slots[0] == address_slots[0]
    assert target_slots[1] != address_slots[1]
    assert "{0x1000u, 0x0u, 0x1010u," not in metadata
    assert "{0x1010u, 0x0u, 0x1010u," in metadata

    changed = bodies.copy()
    changed[parent] = changed[parent].replace("uint32_t _cont_target_00001010 = 0;",
                                               "uint32_t _cont_target_00001010 = 1;")
    with pytest.raises(ValueError, match="Native continuation locals changed at 0x1000"):
        native.generate(batch, tmp_path, roots, changed, decoded=decoded, indirect_cells=indirect_cells)


def test_saved_detached_call_requires_original_crt_scope_and_return(generator):
    from struct import pack
    from tools.recomp.disasm import Disassembler

    group = generator.native_x64_group
    parent, filter_entry, handler, scope_table, epilogue = 0x1000, 0x1030, 0x1040, 0x3000, 0x2200
    parent_bytes = bytes.fromhex("6a106800300000e8f40f0000eb39")
    handler_bytes = bytes.fromhex("e8bb10000033c0834dfcffe8b0110000c3")
    disasm = Disassembler()
    normal = disasm.disassemble_function(parent_bytes, parent, parent + len(parent_bytes))
    catch = disasm.disassemble_function(handler_bytes, handler, handler + len(handler_bytes))
    shared = {ins.address: {parent, handler} for ins in catch[2:]}
    scopes = {parent: {ins.address for ins in normal} | shared.keys(),
              handler: {ins.address for ins in catch}}
    disassembled_filter = disasm.disassemble_function(bytes((0xc3,)), filter_entry, filter_entry + 1)
    scopes[filter_entry] = {filter_entry}
    rows = {ins.address: (ins, None) for ins in (*normal, *catch, *disassembled_filter)}
    owner = dict.fromkeys(scopes[parent], parent)
    owner.update(dict.fromkeys(scopes[handler] - shared.keys(), handler))
    owner[filter_entry] = filter_entry
    bounds = {entry: {"end": 0x1051} for entry in scopes}

    body = (
        "    case 0x100001040ULL: goto cont_call_00001040;\n"
        "    PUSH32(esp, 0x00001045u);\n"
        "    recomp_cont_site(&_cont_frame, 0x100001040ULL);\n"
        "cont_call_00001040: ;\n"
        "    RECOMP_ABI_CALL(0x00002100u, sub_00002100); /* call 0x00002100 */\n"
        "    recomp_cont_site(&_cont_frame, 0);\n\n"
        "loc_00001045: ;\n"
        "    case 0x10000104BULL: goto cont_call_0000104B;\n"
        "    PUSH32(esp, 0x00001050u);\n"
        "    recomp_cont_site(&_cont_frame, 0x10000104BULL);\n"
        "cont_call_0000104B: ;\n"
        "    RECOMP_ABI_CALL(0x00002200u, sub_00002200); /* call 0x00002200 */\n"
        "    recomp_cont_site(&_cont_frame, 0);\n"
        "    ebp = g_seh_ebp; /* read back frame from SEH helper */\n\n"
        "loc_00001050: ;\n"
        "    esp += 4; recomp_cont_leave(&_cont_frame); return; /* ret */"
    )
    bodies = dict.fromkeys(scopes, body)

    def check(catch_pc=handler, physical=handler_bytes, overlap=shared, sources=bodies):
        def read(start, end):
            if start == scope_table and end == scope_table + 12:
                return pack("<iII", -1, filter_entry, catch_pc)
            assert start in (handler, 0x104b) and end == 0x1051
            return physical[start - handler:]

        lifter = SimpleNamespace(SEH_PROLOGS={0x2000}, SEH_EPILOG=epilogue)
        batch = SimpleNamespace(func_db=bounds, translator=SimpleNamespace(lifter=lifter, _read_func_bytes=read))
        return group._saved_call_aliases(batch, {filter_entry, handler}, sources, rows, owner, scopes, overlap)

    assert check() == {parent: {handler}, filter_entry: {handler, 0x104b}}
    for change in (
        {"catch_pc": 0x1041},
        {"physical": handler_bytes.replace(bytes.fromhex("33c0"), bytes.fromhex("33db"))},
        {"overlap": {pc: entries for pc, entries in shared.items() if pc != 0x1050}},
        {"sources": {**bodies, parent: body.replace("esp, 0x00001045u", "esp, 0x00001046u")}},
    ):
        with pytest.raises(ValueError, match="Shared native entry lost saved call at 0x1040 in 0x10(00|30)"):
            check(**change)


def test_native_saved_seh_calls_share_original_code_and_keep_indirect_slots(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    parent, filter_entry, handler = 0x1000, 0x1011, 0x1016
    prolog, callee, target, table, cell = 0x1100, 0x1120, 0x1140, 0x1300, 0x1350
    program = {
        parent: ("6a08 6800130000 e8f4000000 e919000000", 0x1030),
        filter_entry: ("e911000000", 0x102A),
        handler: ("e805010000 cc 42 ff1550130000 83c007 c3", 0x1027),
        0x1027: ("31c0c3", 0),
        0x102A: ("83c40831c0c3", 0),
        prolog: ("8be9c3", 0x1103),
        callee: ("b902000000 49 75fd b801000000 c3", 0x112E),
        target: ("b902000000 49 75fd 83c003 c3", 0x114C),
    }
    image = bytearray([0x90] * 0x400)
    rows = {}
    for address, (encoded, end) in program.items():
        data = bytes.fromhex(encoded)
        image[address - parent:address - parent + len(data)] = data
        if end:
            rows[address] = {"address": address, "start": hex(address), "end": end, "edits": []}
    image[table - parent:table - parent + 12] = pack("<iII", -1, filter_entry, handler)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(image), 0, len(image), True)])
    translator = FunctionTranslator(bytes(image), rows, seh_prolog=prolog, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    roots, exception_roots, indirect_cells = {parent, target}, set(), {cell: (target,)}
    decoded = native.discover(batch, roots, rows, exception_roots=exception_roots, indirect_cells=indirect_cells)
    assert exception_roots == {filter_entry, handler}
    roots.update(exception_roots)
    bodies = {address: translator.translate_function(address, rows[address]) for address in decoded}
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded, indirect_cells=indirect_cells)
    for address in ("0x1016", "0x101b", "0x101d", "0x1026"):
        assert scope["shared_instructions"][address] == ["0x1000", "0x1011", "0x1016"]
    resume = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert resume.count('{"_cont_target_0000101D",') == 3
    assert resume.count('{"_cont_esp_0000101D",') == 3
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert asm.split("guest_0000101B:", 1)[1].splitlines()[1].startswith("guest_0000101C:")
    bodies[filter_entry] = bodies[filter_entry].replace("MEM32(0x1350); PUSH32", "MEM32(0x1354); PUSH32")
    with pytest.raises(ValueError, match="Saved native SEH call changed at 0x101d in 0x1011"):
        native.generate(batch, tmp_path, roots, bodies, decoded=decoded, indirect_cells=indirect_cells)


@pytest.mark.parametrize("link_offset", [0, 4])
def test_native_shared_aligned_seh_return_keeps_both_frame_owners(generator, tmp_path, monkeypatch, link_offset):
    from tools.recomp.translator import FunctionTranslator

    first, second = 0x1000, 0x1008
    program = bytes.fromhex(f"b811111111 eb09 90 b822222222 eb01 90 "
                            f"8be5 5d 8be3 64890d{link_offset:02x}000000 5b c21400")
    rows = {pc: {"address": pc, "start": hex(pc), "end": first + len(program), "edits": []}
            for pc in (first, second)}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", first, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, set(rows), rows)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in rows.items()}

    if link_offset:
        with pytest.raises(ValueError, match="Overlapping native entries at 0x1012"):
            native.generate(batch, tmp_path, set(rows), bodies, decoded=decoded)
        return

    scope = native.generate(batch, tmp_path, set(rows), bodies, decoded=decoded)
    for pc in ("0x1012", "0x1013", "0x1015", "0x101c", "0x101d"):
        assert scope["shared_instructions"][pc] == ["0x1000", "0x1008"]
    assert scope["inherited_frame_roots"] == ["0x1000", "0x1008"]
    assert scope["guest_fs_sites"] == ["0x1015"]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert assembly.count("native_access_00001015 LABEL BYTE") == 1
    assert "return_from_shared_0000101D:" in assembly


@pytest.mark.parametrize("encoding", ["8d79fc", "806508fe", "5e", "ddd9"])
def test_native_fallthrough_tail_requires_the_original_next_entry(generator, encoding):
    from tools.recomp.disasm import Disassembler

    group = generator.native_x64_group
    start = 0x1000
    raw = bytes.fromhex(encoding + "c3")
    after = start + len(raw) - 1
    decoder = Disassembler()
    first, second = decoder.disassemble_function(raw, start, start + len(raw))
    rows = {start: (first, None), after: (second, None)}
    owners = {start: start, after: after}
    scopes = {start: {start}, after: {after}}
    body = (
        f"    case 0x3{after:08X}ULL: goto cont_tail_{after:08X};\n"
        f"    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x3{after:08X}ULL);\n"
        f"cont_tail_{after:08X}: ;\n"
        f"    sub_{after:08X}(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x{after:08X} */"
    )
    assert group._tail_edges(rows, owners, scopes, {start: body, after: ""}, {}) == ({start: after}, {}, {start: {start}})
    changed = body.replace(f"case 0x3{after:08X}ULL:", f"case 0x3{after + 1:08X}ULL:")
    assert group._tail_edges(rows, owners, scopes, {start: changed, after: ""}, {}) == ({}, {}, {})
    other = start - 0x10
    shared = {start: {start, other}, after: {after, other}}
    scopes[other] = {start, after}
    bodies = {start: body, after: "", other: ""}
    assert group._tail_edges(rows, owners, scopes, bodies, shared) == ({start: after}, {}, {start: {start}})
    with pytest.raises(ValueError, match="shared fallthrough has no matching C tail"):
        group._tail_edges(rows, owners, scopes, {**bodies, start: changed}, shared)


def test_native_condition_selects_two_archive_tails(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start, next_entry, target = 0x1000, 0x1004, 0x1020
    raw = bytes.fromhex("85c0 741c c3") + b"\x90" * 27 + b"\xc3"
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    functions = {
        pc: {"address": pc, "end": end, "name": f"sub_{pc:08X}", "edits": []}
        for pc, end in ((start, next_entry), (next_entry, next_entry + 1), (target, target + 1))
    }
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    roots = {start}
    decoded = native.discover(batch, roots, functions)
    assert decoded.keys() == functions.keys()
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in decoded}
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded)
    assert scope["conditional_fallthroughs"] == {"0x1002": "0x1004"}
    assert "adjacent_returns" not in scope
    asm = (tmp_path / "group.asm").read_text()
    assert "je taken_adjacent_branch_00001002" in asm
    assert "jmp native_fallthrough_00001004" in asm
    resume = (tmp_path / "resume_sites.inc").read_text()
    assert "{0x1000u, 0x1004u, 0x1004u, 0x80001004u," in resume
    assert "{0x1000u, 0x1020u, 0x1002u, 0x80001002u," in resume



def test_native_shared_condition_routes_both_edges_by_archive_owner(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    parent, short, next_entry, target = 0x1000, 0x1002, 0x1004, 0x1020
    raw = bytes.fromhex("85c0 741c c3") + b"\x90" * 27 + b"\xc3"
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(raw), 0, len(raw), True)])
    functions = {
        pc: {"address": pc, "end": end, "name": f"sub_{pc:08X}", "edits": []}
        for pc, end in ((parent, target + 1), (short, next_entry), (next_entry, next_entry + 1), (target, target + 1))
    }
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    roots = {parent, short}
    decoded = native.discover(batch, roots, functions)
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in decoded}
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded)

    assert scope["conditional_fallthroughs"] == {"0x1002": "0x1004"}
    assert scope["logical_tails"] == {"0x1002": ["0x1002"], "0x1004": ["0x1002"]}
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "native_local_tail_00001002:\n jmp guest_00001020" in asm
    assert "native_local_tail_00001004:\n jmp guest_00001004" in asm
    resume = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert "{0x1002u, 0x1004u, 0x1004u, 0x80001004u," in resume
    assert "{0x1002u, 0x1020u, 0x1002u, 0x80001002u," in resume
    assert "{0x1000u, 0x1004u, 0x1004u," not in resume


@pytest.mark.parametrize("runtime_dispatch", [False, True])
def test_shared_indirect_call_retains_each_owners_argument_boundary(generator, monkeypatch, tmp_path, runtime_dispatch):
    from tools.recomp.translator import FunctionTranslator

    first, second, call, ret, target = 0x1000, 0x1004, 0x100A, 0x100F, 0x1020
    code = bytes.fromhex("ff742408 8bc1 8b4c2408 ff10 c20800")
    code += b"\x90" * (target - first - len(code)) + b"\xc3"
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", first, len(code), 0, len(code), True)])
    functions = {
        pc: {"address": pc, "end": end, "name": f"sub_{pc:08X}", "edits": []}
        for pc, end in ((first, ret), (second, ret), (call, ret), (target, target + 1))
    }
    translator = FunctionTranslator(code, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    roots = functions.keys()
    indirect = {} if runtime_dispatch else {call: (target,)}
    decoded = native.discover(batch, roots, functions, indirect=indirect, runtime_dispatch=runtime_dispatch)
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in decoded}
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded, indirect=indirect,
                            runtime_dispatch=runtime_dispatch, runtime_entries=roots if runtime_dispatch else ())

    calls = scope["runtime_calls" if runtime_dispatch else "indirect_calls"]
    assert calls[hex(call)]["argument_sp_delta_by_entry"] == {
        hex(first): 8, hex(second): 4, hex(call): 4,
    }
    resume = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert resume.count('{"_cont_esp_0000100A",') == 3
    assert "#define NATIVE_GROUP_LOGICAL_ROOT_AT " in resume
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "argument_boundary_0000100A_delta_4:\n lea r10d,[r12+4]" in asm
    assert "argument_boundary_0000100A_delta_8:\n lea r10d,[r12+8]" in asm
    assert asm.count(" mov r13,QWORD PTR [g_icall_count]") == 1
    assert asm.count(" inc QWORD PTR [g_icall_count]") == 1
    assert " inc DWORD PTR [g_icall_" not in asm


def test_native_inline_table_requires_all_pointer_slots_for_saved_tail_proof(generator):
    from struct import pack
    from tools.recomp.disasm import Disassembler

    (jump,) = Disassembler().disassemble_function(bytes.fromhex("ff248540100000"), 0x1000, 0x1007)
    targets = (0x1020, 0x1030)
    body = (
        "    { uint32_t _jt = MEM32(eax * 4 + 0x1040); /* switch: 4 entries, 2 targets */\n"
        "    if (_jt == 0x00001020u) goto loc_00001020;\n"
        "    if (_jt == 0x00001030u) goto loc_00001030;\n"
        "    g_seh_ebp = ebp; _cont_target_00001000 = _jt; recomp_cont_site(&_cont_frame, 0x300001000ULL);\n"
        "cont_tail_00001000: ;\n"
        "    RECOMP_ITAIL(_cont_target_00001000); recomp_cont_leave(&_cont_frame); return; }\n"
        "    case 0x300001000ULL: goto cont_tail_00001000;\n"
        "    case 0x300001045ULL: goto cont_tail_00001045;\n"
        "    case 0x300001050ULL: goto cont_tail_00001050;\n"
        "    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x300001045ULL);\n"
        "    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x300001050ULL);\n"
        "    sub_00001050(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x00001050 */"
    )
    raw = pack("<4I", 0x1020, 0x1020, 0x1020, 0x1030)
    translator = SimpleNamespace(_read_func_bytes=lambda start, end: raw[start - 0x1040:end - 0x1040])
    proof = generator.native_x64_group._table_data_publications
    assert proof(translator, body, [jump], {0x1000: targets}, 0x1050) == 2
    assert proof(translator, body + "\n    goto loc_00001045;", [jump], {0x1000: targets}, 0x1050) == 1
    assert proof(translator, body.replace("4 entries", "2 entries"), [jump], {0x1000: targets}, 0x1050) == 0

    padded_body = body.replace("1050", "1058")
    raw += b"\x90" * 8
    assert proof(translator, padded_body, [jump], {0x1000: targets}, 0x1058) == 2
    raw = raw[:-1] + b"\xc3"
    assert proof(translator, padded_body, [jump], {0x1000: targets}, 0x1058) == 1


def test_native_return_into_adjacent_entry_retains_two_saved_edges(generator):
    from tools.recomp.disasm import Disassembler

    group = generator.native_x64_group
    start, after = 0x1000, 0x1005
    first, second = Disassembler().disassemble_function(bytes.fromhex("e80b000000c3"), start, after + 1)
    rows = {start: (first, None), after: (second, None)}
    owners = {start: start, after: after}
    scopes = {start: {start}, after: {after}}
    body = (
        "    case 0x100001000ULL: goto cont_call_00001000;\n"
        "    case 0x300001005ULL: goto cont_tail_00001005;\n"
        "cont_call_00001000: ;\n"
        "    RECOMP_ABI_CALL(0x00001010u, sub_00001010); /* call 0x00001010 */\n"
        "    recomp_cont_site(&_cont_frame, 0);\n\n"
        "    g_seh_ebp = ebp; recomp_cont_site(&_cont_frame, 0x300001005ULL);\n"
        "cont_tail_00001005: ;\n"
        "    sub_00001005(); recomp_cont_leave(&_cont_frame); return; /* fallthrough 0x00001005 */"
    )
    assert group._tail_edges(rows, owners, scopes, {start: body, after: ""}, {}) == ({}, {after: start}, {})
    for altered in (
        body.replace("0x100001000ULL", "0x100001001ULL"),
        body.replace("sub_00001010", "sub_00001011"),
        body.replace("recomp_cont_site(&_cont_frame, 0);", "recomp_cont_site(&_cont_frame, 1);"),
        body.replace("g_seh_ebp = ebp;", "g_ebp = ebp;"),
    ):
        assert group._tail_edges(rows, owners, scopes, {start: altered, after: ""}, {}) == ({}, {}, {})


def test_native_inline_site_keeps_the_exact_saved_frame_and_site(generator):
    old = "recomp_cont_site(&_cont_frame, 0x1001BE29BULL);"
    inline = old.replace("recomp_cont_site(", "recomp_cont_site_inline(")
    row = {"address": 0x1BE284, "name": "sub_001BE284", "edits": [[0, old, inline, "", ""]]}
    assert generator._reviewed_native_edits(None, row, [])
    assert generator.apply_project_edits(old, row) == inline
    assert generator.native_x64_group.continuation_site_spelling(inline) == old

    for changed in (inline.replace("1BE29B", "1BE29C"),
                    inline.replace("&_cont_frame", "&_cont_state.frame"),
                    inline + " guest_cpu_yield();"):
        row["edits"][0][2] = changed
        assert not generator._reviewed_native_edits(None, row, [])

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    scan = next(entry for entry in recipe["functions"] if entry["address"] == 0x238B50)
    assert generator._reviewed_native_edits(None, scan, [])


@pytest.mark.parametrize("replace_brace", [False, True])
def test_native_scoped_bindings_require_the_original_state_and_all_closures(generator, replace_brace):
    header = "void sub_test(void)\n{\n"
    code = header + "    return;\n}"
    row = {"address": 0x1000, "name": "sub_test", "edits": [
        [len(header), "", generator._NATIVE_MEMORY_SCOPE, header, "    return;"],
        [len(header), "", generator._NATIVE_FP_METADATA_SCOPE, header, "    return;"],
        [len(code) - int(replace_brace), "}" if replace_brace else "",
         ("}" if replace_brace else "") + "\n#undef g_xbox_mem_offset\n",
         "\n" if replace_brace else "\n}", ""],
        [len(code), "", "#undef g_fp_metadata\n", "\n}", ""],
    ]}
    proves = generator._native_cmp_and_mapping_edits
    assert proves(None, row, ())
    recipe = row["edits"]
    recipe[1][2] = recipe[1][2].replace("&g_fp_metadata", "&other_state")
    assert not proves(None, row, ())
    recipe[1][2] = generator._NATIVE_FP_METADATA_SCOPE
    recipe[3][2] = "#undef g_xbox_mem_offset\n"
    assert not proves(None, row, ())
    recipe[3][2] = "#undef g_fp_metadata\n    guest_cpu_yield();\n"
    assert not proves(None, row, ())


def test_native_scaled_x87_store_preserves_rounding_order_and_fault_site(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    native = generator.native_x64_group
    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == native._SCALED_STORE_ENTRY)
    entry, store = row["address"], native._SCALED_STORE_PC
    data = b"\x90" * (store - entry) + bytes.fromhex("d91d90033800 d90588b53100 ddd8 c3")
    functions = {entry: {**row, "start": hex(entry), "end": entry + len(data)}}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(data), 0, len(data), True)])
    translator = FunctionTranslator(data, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    instructions = native._decode_function(batch, entry)
    assert generator._reviewed_native_edits(batch, row, instructions)
    assert not generator._reviewed_native_edits(batch, row, [ins for ins in instructions if ins.address != store])
    _, old, new, _, _ = row["edits"][0]
    source = translator.translate_function(entry, functions[entry])
    assert old in source
    edited = source.replace(old, new, 1)

    def generate(body):
        native.generate(batch, tmp_path, entry, {entry: body}, decoded={entry: instructions})

    with pytest.raises(ValueError, match="Native scaled x87 store changed"):
        generate(edited.replace("*0.75f", "*0.5f"))
    generate(edited)
    assembly = (tmp_path / "group.asm").read_text()
    calculate = assembly.index(" call native_scaled_store")
    access = assembly.index("native_access_00031425 LABEL BYTE", calculate)
    pop = assembly.index(f" and r13,{0xc7ff - 0x10000}", access)
    assert assembly[access:pop].splitlines()[1].endswith(",r10d")
    assert " fnstenv [rsp+520]" in assembly[access:pop]
    faults = (tmp_path / "fault_sites.inc").read_text()
    assert "native_access_00031425" in faults and "native_fp_00031425" in faults
    assert "{native_scaled_store_fp,0x31425,0x11d}" in (tmp_path / "fp_sites.inc").read_text()


def test_native_pose_reads_memory_before_staging_the_windows_comparison(generator):
    native = generator.native_x64_group
    pc = 0x16950
    reuse = native._pose_fp_lines(pc, 2, "DWORD PTR [r15+r10]")
    assert not any("call" in line or "fxsave" in line for line in reuse)
    assert f" and r13,{0xc5ff - 0x10000}" in reuse
    assert reuse[-4:] == [" mov QWORD PTR [rsp+524],r13", " fldenv [rsp+520]", " push r11", " popfq"]
    lines = native._pose_fp_lines(pc, 1, "DWORD PTR [r15+r10]")
    access = lines.index("native_access_00016950 LABEL BYTE")
    call = lines.index(" call native_guest_pose_fp")
    assert lines[access + 1:call] == [
        " mov r13d,DWORD PTR [r15+r10]", " mov r9d,r10d",
        " pushfq", " pop r11", " fnstenv [rsp+520]",
    ]
    assert " jmp native_pose_exception_00016950" in lines[call:]
    assert lines[-2:] == [" push r11", " popfq"]
    thunk = native._device_thunk("probe", "smt9_native_pose_compare", [], return_register="eax",
                                 guest_sse_only=True, capture_x87_top=True)
    assert thunk.index(" fxsave [rsp+80]") < thunk.index(" lea rcx,[rsp+112]")
    assert thunk.index(" ldmxcsr [rax+24]") < thunk.index(" call smt9_native_pose_compare")
    assert thunk.index(" call smt9_native_pose_compare") < thunk.index(" ldmxcsr [rsp+104]")
    assert not any("fxrstor" in line for line in thunk)
    load = native._pose_fp_lines(pc, 0, "DWORD PTR [r15+r10]")
    assert load.index(" call native_guest_pose_load") < load.index("native_pose_ready_00016950:")
    ready = load.index("native_pose_ready_00016950:")
    assert load[ready + 1:ready + 3] == [" ffree st(7)", " fld QWORD PTR [rsp+552]"]
    assert load[-3:] == [" fldenv [rsp+520]", " push r11", " popfq"]
    thunk = native._pose_load_thunks()
    direct_end = thunk.index("native_guest_pose_load ENDP")
    direct, convert = thunk[:direct_end], thunk[direct_end + 1:]
    assert direct[1:7] == [
        " mov r10d,r13d", " and r10d,7FFFFFFFh", " jz pose_load_exact_widen",
        " sub r10d,00800000h", " cmp r10d,7F000000h", " jae native_guest_pose_expand",
    ]
    assert direct[7:12] == [
        "pose_load_exact_widen:", " movd xmm8,r13d", " cvtss2sd xmm8,xmm8",
        " mov r10,[r14+56]", " movq QWORD PTR [r10+552],xmm8",
    ]
    assert all("call" not in line and "mxcsr" not in line for line in direct)
    assert " fxsave [rsp+80]" not in convert
    assert convert.index(" ldmxcsr [rax+24]") < convert.index(" call smt9_native_pose_extend")
    assert convert.index(" call smt9_native_pose_extend") < convert.index(" ldmxcsr [rsp+176]")


@pytest.mark.parametrize("operation,adjacent_status,following", [
    (1, True, ""), (2, True, ""), (2, False, ""),
    (1, True, "f6c444"), (2, True, "f6c405"), (2, False, "f6c405"),
    (1, True, "0f92c1 f6c444"), (2, True, "f6c301"),
])
def test_native_pose_environment_sharing_preserves_an_independent_resume(
        generator, monkeypatch, tmp_path, operation, adjacent_status, following):
    from tools.recomp.translator import FunctionTranslator

    start, comparison = 0x1000, 0x1004
    gap = "" if adjacent_status else "90 "
    raw = bytes.fromhex("d9442408 d85c240c " + gap + "dfe0 " + following + " c3")
    status_pc = "00001008" if adjacent_status else "00001009"
    metadata = {start: {"address": start, "end": start + len(raw), "edits": []}}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, metadata, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=metadata, translator=translator)
    native = generator.native_x64_group
    pose = {start: 0, comparison: operation}
    monkeypatch.setattr(native, "_verify_pose_keys", lambda *args: (pose, {}))
    native.generate(batch, tmp_path, start, {start: translator.translate_function(start, metadata[start])})

    code = (tmp_path / "group.asm").read_text(encoding="utf-8")
    common = code.split("guest_00001000:", 1)[1].split(f"guest_{status_pc}:", 1)[0]
    left, right = common.split("guest_00001004:", 1)
    assert common.count(" fnstenv [rsp+520]") == (2 if operation == 1 else 1)
    assert "native_pose_zero_tag_00001000:" not in common
    assert ("native_pose_zero_tag_00001004:" in right) == (operation == 1)
    assert " fldenv [rsp+520]" in right
    assert (" fnstenv" in right) == (operation == 1)
    assert " fwait" not in right
    assert common.count(" pushfq\n pop r11\n") == 1
    assert " push r11\n popfq\n" not in common
    reuses_status = operation == 2 and adjacent_status
    restore = native._restore_arithmetic_flags("r11w", ax_overwritten=True) if reuses_status else (
        native._restore_arithmetic_flags("r11d", "r10"))
    if adjacent_status and following.startswith("f6c4"):
        low_flags = " mov ax,r11w\n ror ax,8\n sahf"
        assert right.count(low_flags) == (2 if operation == 1 else 1)
        assert " add al,078h" not in right
        assert " test ah," in code.split(f"guest_{status_pc}:", 1)[1]
    else:
        assert right.count("\n".join(restore)) == (2 if operation == 1 else 1)
        assert " fldenv [rsp+520]\n" + "\n".join(restore) in right
    assert " pushfq\n" not in right
    resume = ("native_fp_resume_00001004 LABEL BYTE\n"
              "PUBLIC native_fp_00001004\nnative_fp_00001004 LABEL BYTE\n"
              " fwait\n fnstenv [rsp+520]\n pushfq\n pop r11\n")
    if operation == 1:
        assert resume + " mov BYTE PTR [rsp+548],0\n jmp native_pose_operand_00001004" in code
        assert left.index("native_access_00001000 LABEL BYTE") < left.index(" mov DWORD PTR [rsp+580],r13d")
        assert " mov DWORD PTR [rsp+580],r13d\n mov BYTE PTR [rsp+548],2" in left
        assert " fnstsw " not in left and " fld DWORD PTR " not in left
        assert " mov BYTE PTR [rsp+548],1\nnative_pose_finished_00001000:" in left
        hardware = right.split("native_pose_hardware_00001004:", 1)[1].split(
            "native_pose_special_operand_00001004:", 1)[0]
        push_left = " ffree st(7)\n fld DWORD PTR [rsp+580]\n"
        assert " mov DWORD PTR [rsp+552],r13d\n" + push_left + " fcomp DWORD PTR [rsp+552]" in hardware
        assert all(op not in hardware for op in ("call", "fnstsw", "fnstenv", "fldenv"))
        special = right.split("native_pose_special_operand_00001004:", 1)[1]
        assert special.startswith("\n fnstsw WORD PTR [rsp+550]\n" + push_left + " fnstenv [rsp+520]")
        assert right.index("native_access_00001004 LABEL BYTE") < right.index(" cmp BYTE PTR [rsp+548],2")
        staged = right.split("\nnative_pose_staged_00001004:", 1)[1]
        controlled = staged.index("\nnative_pose_compare_controlled_00001004:")
        ordinary = staged[:controlled]
        assert " jae native_pose_compare_controlled_00001004" in ordinary
        assert " cvtss2sd xmm9,xmm9" in ordinary and " ucomisd xmm8,xmm9" in ordinary
        assert " jmp native_pose_ready_00001004" in ordinary and "mxcsr" not in ordinary
        resumed = staged.index("\nnative_pose_compare_saved_00001004:") + 1
        sensitive = staged[controlled:resumed]
        addresses = (" stmxcsr [rsp+576]", " ldmxcsr [rsp+24]",
                     "native_pose_sse_convert_00001004 LABEL BYTE", " cvtss2sd xmm9,xmm9",
                     "native_pose_sse_compare_00001004 LABEL BYTE", " ucomisd xmm8,xmm9",
                     "native_pose_sse_restore_00001004 LABEL BYTE", " ldmxcsr [rsp+576]")
        assert [sensitive.index(text) for text in addresses] == sorted(sensitive.index(text) for text in addresses)
        assert " call " not in staged[:resumed]
        assert staged[resumed:].startswith("native_pose_compare_saved_00001004:\n call native_guest_pose_fp\n")
        failure = staged[resumed:].split("native_pose_ready_00001004:", 1)[0]
        assert failure.index(" mov DWORD PTR [r14+48],r10d") < failure.index(
            " je native_pose_exception_tag_ready_00001004")
        assert failure.index(" je native_pose_exception_tag_ready_00001004") < failure.index(
            "native_pose_zero_tag_00001004:")
        assert failure.index("native_pose_exception_tag_ready_00001004:") < failure.index(
            " fldenv [rsp+520]")
    else:
        assert resume + " jmp guest_00001004" in code
    status = f"guest_{status_pc}: ; fnstsw ax\n"
    status_resume = f"native_fp_resume_{status_pc} LABEL BYTE\n"
    if reuses_status:
        assert status + f" mov ax,r13w\nafter_pose_status_{status_pc}:\n" in code
        assert status_resume + f" fnstsw ax\n jmp after_pose_status_{status_pc}" in code
    else:
        assert status_resume + status + " fnstsw ax\n" in code
    faults = (tmp_path / "fault_sites.inc").read_text(encoding="utf-8")
    for label, expected in (("native_access_00001004", "35" if operation == 1 else "3"),
                            ("native_fp_00001004", "0")):
        fields = next(line for line in faults.splitlines() if line.startswith(f"  {{{label},")).split(", ")
        assert fields[6] == expected
    for label in ("native_pose_sse_convert_00001004", "native_pose_sse_compare_00001004"):
        rows = [line.split(", ") for line in faults.splitlines() if line.startswith(f"  {{{label},")]
        if operation == 1:
            assert len(rows) == 1 and rows[0][2] == "native_pose_sse_restore_00001004"
            assert rows[0][6] == "8"
        else:
            assert not rows


def test_native_pose_slot_reuse_preserves_load_and_compare_fault_sites(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    # After the first compare, a branch can bypass the first discard pair.
    raw = bytes.fromhex("d9442408 d85c240c dfe0 f6c444 750b "
                        "d9442408 d85c240c dfe0 90 "
                        "d9442408 d85c240c dfe0 c3")
    sites = (0x1000, 0x1004, 0x100f, 0x1013, 0x101a, 0x101e)
    metadata = {start: {"address": start, "end": start + len(raw), "edits": []}}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, metadata, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=metadata, translator=translator)
    native = generator.native_x64_group
    pose = dict(zip(sites, (0, 1, 0, 2, 0, 2)))
    monkeypatch.setattr(native, "_POSE_KEYS", {start: (None, None, (), sites)})
    monkeypatch.setattr(native, "_verify_pose_keys", lambda *args: (pose, {}))
    native.generate(batch, tmp_path, start, {start: translator.translate_function(start, metadata[start])})

    code = (tmp_path / "group.asm").read_text(encoding="utf-8")
    faults = (tmp_path / "fault_sites.inc").read_text(encoding="utf-8")
    hardware_load = code.split(f"native_pose_hardware_{sites[0]:08X}:", 1)[1].split(
        f"native_pose_staged_{sites[0]:08X}:", 1)[0]
    assert "NATIVE_GROUP_POSE_SLOT_AT = 580," in faults
    assert " mov DWORD PTR [rsp+580],r13d\n mov BYTE PTR [rsp+548],2" in hardware_load
    assert all(op not in hardware_load for op in ("[rsp+552]", "fnstsw", "ffree", "fld "))
    for left, right in zip(sites[2::2], sites[3::2]):
        load = code.split(f"guest_{left:08X}:", 1)[1].split(f"guest_{right:08X}:", 1)[0]
        assert load.index(f"native_access_{left:08X} LABEL BYTE") < load.index(" cmp DWORD PTR [rsp+580],r13d")
        assert load.count(" cmp r8d,") == (1 if left == sites[2] else 2)
        assert " mov BYTE PTR [rsp+548],3" in load
        compare = code.split(f"guest_{right:08X}:", 1)[1].split(f"guest_{right+4:08X}:", 1)[0]
        assert compare.index(f"native_access_{right:08X} LABEL BYTE") < compare.index(" cmp BYTE PTR [rsp+548],3")
        hot, staged = compare.split(f"native_pose_staged_{right:08X}:")
        assert " mov r13w,ax\n" in hot and " fnstsw ax" not in hot and " fldenv " not in hot
        status = right + 4
        assert f"guest_{status:08X}: ; fnstsw ax\n mov ax,r13w\n" in code
        assert (f"native_fp_resume_{status:08X} LABEL BYTE\n fnstsw ax\n"
                f" jmp after_pose_status_{status:08X}\n") in code
        assert " fldenv [rsp+520]" in staged
        resume = code.split(f"native_fp_resume_{right:08X} LABEL BYTE", 1)[1].split(f" jmp guest_{right:08X}", 1)[0]
        assert " fnstenv [rsp+520]" in resume and " mov BYTE PTR [rsp+548],0" in resume
        row = next(line for line in faults.splitlines() if line.startswith(f"  {{native_access_{right:08X},"))
        assert row.split(", ")[6] == "35"


_POLL_CAPTURE = " mov r10,rax\n seto al\n lahf\n movzx r11d,ax\n mov rax,r10"


def test_native_waiter_poll_publishes_only_an_eligible_handoff(generator):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()
    poll = native._poll_lines(0x1692A, 0x16920, "probe", lambda pc: "", stages, offsets)
    assert poll[1:6] == _POLL_CAPTURE.splitlines()
    start = poll.index("waiters_probe:")
    assert poll[start + 1:start + 6] == [
        " call native_scan_waiter_eligible", " test r10d,r10d", " jz resume_poll_probe",
        f" mov r13d,{stages['HANDOFF_READY']}", " jmp no_observation_probe",
    ]
    resume = poll.index("resume_poll_probe:")
    full = poll.index("resume_poll_full_probe:")
    assert poll[resume + 1:full] == [
        " test r11,r11", " js resume_poll_full_probe", " mov r13,rax", " mov eax,r11d",
        " add al,07Fh", " sahf", " mov rax,r13", " jmp guest_00016920",
    ]
    assert poll[full + 1:full + 5] == [
        f" btr r11,{native._POLL_FULL_FLAGS_BIT}", " push r11", " popfq", " jmp guest_00016920",
    ]
    quiet = native._poll_lines(0x1692A, 0x16920, "probe", lambda pc: "", stages, offsets,
                               flags_dead=True, waiter_clock=656)
    quiet_full = quiet.index("resume_poll_full_probe:")
    quiet_resume = quiet.index("resume_poll_probe:")
    assert quiet[:quiet_resume + 2] == poll[:resume + 2]
    assert quiet[quiet_resume + 2:quiet_full] == [" jns guest_00016920"]
    assert quiet[quiet_full:quiet_full + 5] == poll[full:full + 5]
    assert quiet[quiet.index("service_probe:"):] == poll[poll.index("service_probe:"):]
    assert " call native_scan_gpu_post" not in quiet
    assert " call native_scan_waiter_eligible" not in quiet
    post = quiet.index(" jnz thread_scan_probe")
    assert quiet[post + 1:post + 4] == [
        " call native_scan_expand_flags", f" bts r11,{native._POLL_FULL_FLAGS_BIT}", " call native_scan_gpu_publish",
    ]
    clock = quiet.index("waiters_probe:")
    assert quiet[clock + 1] == " smt9_waiter_clock_identity r14+656,r10,r13d,refresh_probe"
    assert quiet[quiet.index("live_probe:") - 1] == " je resume_poll_probe"
    assert " call native_scan_waiter_live" in quiet and " call native_scan_waiter_refresh" in quiet
    assert poll[poll.index("service_probe:") + 1] == " call native_scan_expand_flags"
    marker = f" bts r11,{native._POLL_FULL_FLAGS_BIT}"
    marked = native._waiter_thunk(656)
    assert marked[:6] == ["native_scan_expand_flags PROC", " test r11b,2", " jnz native_scan_flags_ready",
                          " push rax", " mov eax,r11d", " add al,07Fh"]
    assert marked[6:13] == [" sahf", " pop rax", " pushfq", " pop r11", "native_scan_flags_ready:",
                            " ret", "native_scan_expand_flags ENDP"]
    assert marker not in marked[:marked.index("native_scan_waiter_live::")]
    assert marked.count(marker) == 2
    for edge in (" jmp native_scan_waiter_live_gate", " call native_scan_waiter_read_clock"):
        assert marked[marked.index(edge) - 1] == marker
    thunk = native._device_thunk(
        "probe", "smt9_scan_waiter_eligible", [], return_register="eax",
        guest_sse_only=True, fp_optional=True,
    )
    assert not any("fxsave" in line or "fxrstor" in line for line in thunk)
    assert thunk.index(" jz probe_call") < thunk.index(" ldmxcsr [rax+24]")
    assert thunk.index(" jz probe_restore") < thunk.index(" ldmxcsr [rsp+176]")


def test_native_gpu_poll_keeps_worker_requests_in_the_common_scan(generator):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()
    poll = native._poll_lines(0x1692A, 0x16920, "probe", lambda pc: "", stages, offsets)
    requests = poll.index("requests_probe:")
    assert poll[requests - 1:requests + 4] == [
        "IFNDEF SMT9_CHECKPOINT_TEST_HOOK", "requests_probe:", " js checkpoint_probe", "ENDIF", "gpu_probe:",
    ]
    checkpoint = poll.index("checkpoint_probe:")
    assert poll[checkpoint + 1:checkpoint + 3] == [
        f" mov r13d,{stages['CHECKPOINT']}", " jmp no_observation_probe",
    ]
    start = poll.index("gpu_probe:")
    assert poll[start + 1:start + 10] == [
        " call native_scan_gpu_post", " test r10d,r10d", " jg thread_scan_probe", " jz gpu_sync_probe",
        " call native_scan_gpu_wake", " jmp thread_scan_probe", "gpu_sync_probe:",
        f" mov r13d,{stages['GPU_SYNCHRONOUS']}", " jmp no_observation_probe",
    ]
    pending = (f" smt9_scan_pending r13,{native.imm(offsets['APC_PENDING_OFFSET'])},"
               "blockers_probe,pending_probe,native_sched_thread_probe,native_sched_pending_probe")
    assert poll.index("thread_scan_probe:") < poll.index(pending) < poll.index("blockers_probe:")
    assert poll.count(f" mov r13,[r14+{native._POLL_WINDOW_AT}]") == 1
    post = native._gpu_post_thunk()
    leaf = post[:post.index("native_scan_gpu_post ENDP")]
    assert leaf[:9] == [
        "native_scan_gpu_post PROC", " mov r10,[g_nv2a]", " test r10,r10",
        " jz native_scan_gpu_sync", f" cmp QWORD PTR [r10+{native.imm(0x8510)}],0", " je native_scan_gpu_sync",
        f" test BYTE PTR [r10+{native.imm(0x8528)}],{native.imm(4)}", " jz native_scan_gpu_post_publish", " mov r10d,1",
    ]
    assert leaf[9:] == [
        " ret", "native_scan_gpu_sync:", " xor r10d,r10d", " ret",
        "native_scan_gpu_post_publish:", *native._expand_poll_flags("native_scan_gpu_post_ready"),
        f" bts r11,{native._POLL_FULL_FLAGS_BIT}", " jmp native_scan_gpu_publish",
    ]
    assert not any("rsp" in line or "call " in line for line in leaf)
    assert not any(line.lstrip().startswith(
        ("fxsave", "fxrstor", "fldenv", "fnstenv", "ldmxcsr", "stmxcsr", "movdqa")
    ) for line in post)
    call = post.index(" call nv2a_pb_publish_progress_worker")
    assert post[call - 1:call + 2] == [
        " mov rcx,r10", " call nv2a_pb_publish_progress_worker", " mov r10d,eax",
    ]
    thunk = native._device_thunk(
        "probe", "nv2a_fifo_wake_worker", [], preserve_x87_env=True,
    )
    steps = [
        " fxsave [rsp+80]", " fnstenv [rsp+592]", " or WORD PTR [rsp+80],3Fh", " fxrstor [rax]",
        " call nv2a_fifo_wake_worker", " fxrstor [rsp+80]", " fldenv [rsp+592]",
    ]
    assert [line for line in thunk if line in steps] == steps


@pytest.mark.parametrize(("origin", "target"), (
    (0x2F6E19, 0x2F6E00), (0x2F6F3B, 0x2F6F33),
    (0x1857A, 0x18557), (0x239D13, 0x239D0E), (0x241606, 0x240ADA),
    (0x2F0FD6, 0x2F0F60), (0x2FFD4F, 0x2FFD40),
))
def test_native_gpu_poll_enters_thread_scan_when_progress_is_queued(generator, origin, target):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()
    poll = native._poll_lines(origin, target, "ring", lambda pc: "", stages, offsets, waiter_clock=656)
    assert " call native_scan_gpu_post" not in poll
    start = poll.index("gpu_ring:")
    assert poll[start + 1:start + 14] == [
        " mov r10,[g_nv2a]", " test r10,r10", " jz gpu_sync_ring",
        f" cmp QWORD PTR [r10+{native.imm(0x8510)}],0", " je gpu_sync_ring",
        f" test BYTE PTR [r10+{native.imm(0x8528)}],{native.imm(4)}", " jnz thread_scan_ring",
        " call native_scan_expand_flags", f" bts r11,{native._POLL_FULL_FLAGS_BIT}", " call native_scan_gpu_publish",
        " test r10d,r10d", " jg thread_scan_ring", " jz gpu_sync_ring",
    ]
    thread = poll.index("thread_scan_ring:")
    assert poll[thread + 1].startswith(" smt9_scan_pending r13,")
    assert " call native_scan_gpu_wake" in poll


@pytest.mark.parametrize(("origin", "target", "compare"), (
    (0x2F6E19, 0x2F6E00, " cmp ecx, edi"),
    (0x2F6F3B, 0x2F6F33, " cmp eax, edi"),
))
def test_native_gpu_ring_poll_can_restore_original_compare(generator, origin, target, compare):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()

    observed = native._poll_lines(origin, target, "ring", lambda pc: "", stages, offsets,
                                  flags_compare=compare, waiter_clock=656)
    assert observed[1] == " xor r11d,r11d"
    assert observed[observed.index("resume_poll_ring:") + 3] == compare
    for edge in ("gpu_wake", "apc", "waiter", "service"):
        saved = f"poll_flags_saved_{edge}_ring"
        point = observed.index(saved + ":")
        assert observed[point - 5:point] == [
            " test r11,r11", f" jnz {saved}", compare, " pushfq", " pop r11",
        ]
    other = native._poll_lines(origin, target, "ring", lambda pc: "", stages, offsets, flags_compare=" cmp edx, edi")
    assert other[1:3] == [" pushfq", " pop r11"]
    assert other[other.index(" call native_scan_waiter_eligible") + 2] == " jz resume_poll_ring"


@pytest.mark.parametrize(("origin", "target", "compare"), (
    (0x2F6E19, 0x2F6E00, " cmp ecx, edi"),
    (0x2F6F3B, 0x2F6F33, " cmp eax, edi"),
    (0x2FCBAC, 0x2FCB80, " cmp edx, 010h"),
    (0x2FCC06, 0x2FCBC0, " cmp edi, 041760h"),
    (0x2FB236, 0x2FB1D0, " cmp esi, 030bd20h"),
))
def test_native_gpu_plain_publication_keeps_the_deferred_comparison(generator, origin, target, compare):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()
    poll = native._poll_lines(origin, target, "probe", lambda pc: "", stages, offsets,
                              flags_compare=compare, waiter_clock=656)
    resume = "resume_poll_full_probe" if origin == 0x2F6E19 else "resume_poll_probe"
    # The resource loop has not been verified as read-only in this fixture.
    if origin == 0x2F6E19:
        assert poll[poll.index(" call native_scan_waiter_eligible") + 2] == f" jz {resume}"
    else:
        assert " smt9_waiter_clock_identity r14+656,r10,r13d,refresh_probe" in poll
        assert " call native_scan_waiter_eligible" not in poll
        assert f" je {resume}" in poll
    publish = poll.index(" call native_scan_gpu_publish")
    assert poll[publish - 1:publish + 4] == [
        " jnz thread_scan_probe", " call native_scan_gpu_publish",
        " test r10d,r10d", " jg thread_scan_probe", " jz gpu_sync_probe",
    ]
    wake = poll.index(" call native_scan_gpu_wake")
    assert poll[wake - 4:wake + 1] == [
        " pushfq", " pop r11", "poll_flags_saved_gpu_wake_probe:",
        f" bts r11,{native._POLL_FULL_FLAGS_BIT}", " call native_scan_gpu_wake",
    ]



def test_native_sound_scan_keeps_the_argument_until_an_observer(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    lookup = generator.sound_lookup
    target = lookup.ADDRESS
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    roots = {int(pc, 16) for pc in recipe["native_entry_roots"]}
    assert target in roots and target not in generator._native_direct_services(recipe, roots)

    # Keep a recursive caller and a resident import, as in the title plan.
    caller = target - 64
    blob = bytes.fromhex("85e4 7505 e8f7ffffff d9e8 ddd8 ff1500300000 6a10")
    blob += b"\xe8" + pack("<i", target - caller - len(blob) - 5) + b"\x59\xc3"
    rows = {caller: {"address": caller, "start": hex(caller), "end": caller + len(blob),
                     "edits": [], "name": f"sub_{caller:08X}"},
            target: next(row for row in recipe["functions"] if row["address"] == target)}
    raw = blob.ljust(target - caller, b"\x90") + bytes.fromhex(lookup.INSTRUCTIONS)
    rows[target] = dict(rows[target], start=hex(target), end=caller + len(raw))
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    imports = {0x3000: "KfLowerIrql"}
    decoded = group.discover(batch, rows.keys(), rows, kernel_imports=imports)
    bodies = {}
    for pc in decoded:
        lifted = generator._recipe_body(translator.translate_function(pc, rows[pc]), rows[pc])
        bodies[pc] = generator.lower_exception_continuation(generator.apply_project_edits(lifted, rows[pc]))
    group.generate(batch, tmp_path, rows.keys(), bodies, decoded=decoded, kernel_imports=imports)
    asm = (tmp_path / "group.asm").read_text()
    assert "publish_integer_sound" not in asm
    scan = asm.split("native_access_001BE210 LABEL BYTE")[1].split("guest_001BE218:")[0]
    assert scan.index("mov ecx,") < scan.index("mov r11d,[r15+r10]") < scan.index("cmp ecx,r11d")
    repeat = scan.split(" jns guest_001BE20D")[0]
    assert repeat.index("smt9_scan_prefix") < repeat.index("smt9_scan_waiters")
    assert "pushfq" not in repeat and "call " not in repeat
    assert " test r13,r13\n jns poll_001BE216\n" in scan
    assert " smt9_scan_waiters sound_waiter\nsound_checked:\n test ecx,ecx\n" in scan
    cached = asm.split("sound_waiter:\n", 1)[1].split("sound_live:", 1)[0]
    clock = asm.split("native_scan_waiter_eligible PROC\n smt9_waiter_clock_identity ", 1)[1].split(",", 1)[0]
    assert f" smt9_waiter_clock_identity {clock},r10,r13d,sound_refresh\n" in cached
    assert f" smt9_waiter_compare_quantum {clock},r10,r13,milliseconds,sound_live\n" in cached
    assert cached.endswith(" mov r13,-1\n je sound_checked\n")
    assert "r11" not in cached and "pushfq" not in cached and " call " not in cached
    for edge in ("live", "refresh"):
        assert (f"sound_{edge}:\n mov DWORD PTR [r14+{group._SOUND_ARGUMENT_AT}],r11d\n"
                f" cmp ecx,r11d\n pushfq\n pop r11\n jmp {edge}_001BE216\n") in asm
    assert (f"waiter_result_001BE216:\n test r10d,r10d\n mov r13,[r14+{group._POLL_WINDOW_AT}]\n"
            " jz resume_poll_001BE216\n") in asm
    assert "and r11d,010h" in asm.split("sound_negative:")[1].split("guest_001BE20D:")[0]
    table = (tmp_path / "fault_sites.inc").read_text()
    assert "{native_sound_initial_argument, 0, 0, 0x1be212u," in table
    for pc in (0x1BE210, 0x1BE212):
        record = table.split(f"{{native_access_{pc:08X},")[1].split("}")[0]
        assert int(record.split(",")[5]) & group._FAULT_RESOURCE_SCAN
    with pytest.raises(ValueError, match="original body differs"):
        group.generate(batch, tmp_path, rows.keys(), {**bodies, target: bodies[target] + "!"}, decoded=decoded,
                       kernel_imports=imports)


def test_native_sound_integer_resumes_preserve_side_exits(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    caller, target = 0x1B33EA, 0x1BE1FC
    # The caller starts with FLD1. Each lookup compares the returned row
    # before the next call, with four different destinations on early exit.
    raw = bytes.fromhex(
        "d9e8 6a33 e809ae0000 833800 59 0f840c010000 ffb3b0000000 "
        "e8f4ad0000 8338ff 59 0f84f7000000 ffb3b0000000 "
        "e8dfad0000 833810 59 7513 81fed4feffff 7e6b 8d86d4feffff 894570 eb60 ffb3b0000000 "
        "e8bbad0000 833841 59 7510 81fe0cfeffff 7e47 8d860cfeffff ebda ffb3b0000000 "
        "e89aad0000 833807 59 7510 81fe38ffffff 7e26 8d8638ffffff ebb9 ffb3b0000000 "
        "e879ad0000 59 c3")
    for pc in (0x1B3496, 0x1B3509):
        raw = raw.ljust(pc - caller, b"\x90") + b"\xc3"
    rows = {pc: {"address": pc, "start": hex(pc), "end": end, "edits": [], "name": f"sub_{pc:08X}"}
            for pc, end in ((caller, caller + len(raw)), (target, target + 1))}
    raw = raw.ljust(target - caller, b"\x90") + b"\xc3"
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", caller, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group = generator.native_x64_group
    services = {target: rows[target]["name"]}
    decoded = group.discover(batch, caller, rows, direct_services=services)
    bodies = {pc: translator.translate_function(pc, rows[pc]) for pc in decoded}
    group.generate(batch, tmp_path, caller, bodies, decoded=decoded, direct_services=services)
    asm = (tmp_path / "group.asm").read_text()
    assert asm.count(" je publish_integer_sound\n") == 5
    header = (tmp_path / "resume_sites.inc").read_text()
    assert f"#define NATIVE_GROUP_SOUND_TARGET {target:#x}u" in header
    assert asm.count(" je sound_escape_001B3509\n") == 2
    for pc in (0x1B3423, 0x1B3447, 0x1B3468):
        assert f" jmp sound_escape_{pc:08X}\n" in asm
    escape = asm.split("sound_load_sse:\n")[1].split("sound_live_sse:\n")[0]
    assert "ldmxcsr" in escape and escape.count(" movdqa xmm") == 8
    publish, resume = asm.split("publish_integer_sound:\n")[1].split("PUBLIC native_x87_exception_exit")[0].split(
        " call smt9_native_continue_sound\n")
    assert "mxcsr" not in publish and "xmm" not in publish
    writes = [line for line in publish.splitlines() if line.startswith(" mov [r10+")]
    assert writes == [" mov [r10+4],ecx", " mov [r10+12],r12d"]
    assert " mov [r14+36],ebp" not in publish and "[r14+28]" not in publish
    assert publish.index(" pop rdx") < publish.index(" je sound_service_exit")
    assert "sound_service_exit:\n mov [r14+40],r8d\n mov [r14+28],edx\n jmp leave_host" in resume
    full = asm.split("publish_stacked_flags:\n", 1)[1].split(" pop rax", 1)[0]
    assert full.count(" mov [r10+") == 7 and " mov [r14+36],ebp" in full
    assert " je sound_service_exit\n mov QWORD PTR [r14+56],0" in publish
    assert " je save_host_fp" in resume and " stmxcsr [rsp+24]" in resume
    assert " mov r15,rax\n mov [r14+56],rsp" in resume
    short, final = resume.split("sound_bind:\n")
    assert f" cmp DWORD PTR [r14+40],{group.imm(0x1B3483)}\n je sound_bind" in short
    assert " cmp DWORD PTR [r10+160],0\n je sound_bind" in short
    assert short.endswith(" jmp enter_sound_cmp\n")
    assert "stmxcsr" not in short and "WORD PTR [rsp]" not in short
    # The escape keeps PUSHFQ on the stack until the host header is complete.
    header_save = (f" mov r10,[rsp+{group._HOST_X87_SOURCE_AT + 8}]\n"
                   " mov r10w,WORD PTR [r10]\n mov WORD PTR [rsp+8],r10w\n stmxcsr [rsp+32]\n")
    assert escape.index(" jne sound_live_sse") < escape.index(header_save) < escape.index(" pop r11")
    parked = asm.split("enter_sound_cmp:\n", 1)[1].split("invalid_entry:", 1)[0]
    assert parked.startswith(f" mov DWORD PTR [r14+44],{group._SOUND_SSE_IN_FRAME}\n")
    assert "\n".join(group._ENTER_FP_IDENTITY) in parked
    assert parked.endswith(" jmp enter_gprs\n") and "sahf" not in parked
    ordinary = asm.split("enter_registers:\n", 1)[1].split("enter_gprs:\n", 1)[0]
    assert "sahf" in ordinary
    assert " call " not in short
    assert final.startswith(f" call smt9_scan_rebind_thread_window\n mov [r14+{group._POLL_WINDOW_AT}],rax\n")
    assert final.index(" je save_host_fp") < final.index(" stmxcsr") < final.index(" jmp enter_guest")
    assert (f" pop r11\n call native_sound_rebind\n mov [r14+{group._POLL_WINDOW_AT}],r10\n"
            " push r11\n") in escape
    assert escape.index(" jne sound_live_sse") < escape.index(" call native_sound_rebind") < escape.index(" ldmxcsr")
    assert "ldmxcsr" not in resume and "xmm" not in resume
    assert f" mov DWORD PTR [r14+44],{group._SERVICE_EXIT}" in publish
    calls = [0x1B33EE, 0x1B3403, 0x1B3418, 0x1B343C, 0x1B345D, 0x1B347E]
    origins = {b: a + 5 for a, b in zip(calls, calls[1:])}
    for index, call in enumerate(calls[1:], 1):
        site, full_exit = asm.split(f"guest_{call:08X}:")[1].split(" je publish_integer_sound\n", 1)
        assert f" mov r8d,{group.imm(index)}\n lea r13,guest_{call + 5:08X}\n pushfq" in site
        assert full_exit.startswith(" mov [r14+40],r8d\n")
    native = {i.address: (i,) for i in decoded[caller]}
    assert group._sound_integer_returns(native, origins, set(calls), []) == origins
    for pc in origins.values():
        assert asm.split(f"native_access_{pc:08X} LABEL BYTE\n", 1)[1].startswith(" cmp dword ptr [r15 + rax],")
    assert not group._sound_integer_returns(native, origins, set(calls), [(caller, 0x1B3408, "ESP", "", "")])
    assert not group._sound_integer_returns(native, {}, set(calls), [])
    native[0x1B3408] = (SimpleNamespace(bytes_hex="8338fe"),)
    assert not group._sound_integer_returns(native, origins, set(calls), [])


def _assert_cached_waiter(asm, label, comparison, rebind="", scratch=None):
    # Use the same clock as the shared scheduler, including groups with a
    # different frame size. Both actual host exits need the original flags.
    clock = asm.split("native_scan_waiter_eligible PROC\n smt9_waiter_clock_identity ", 1)[1].split(",", 1)[0]
    waiter = asm.split(f"\nwaiters_{label}:\n", 1)[1].split(f"\nentry_{label}:", 1)[0]
    cached, slow = waiter.split(f"\nlive_{label}:\n", 1)
    save = f" mov [rsp+{scratch}],r13\n" if rebind else ""
    restore = f" mov r13,[rsp+{scratch}]\n" if rebind else ""
    assert cached.startswith(f"{save} smt9_waiter_clock_identity {clock},r10,r13d,refresh_{label}\n")
    assert f" smt9_waiter_compare_quantum {clock},r10,r13,milliseconds,live_{label}\n" in cached
    assert cached.endswith(f"\n{restore} je resume_poll_{label}")
    assert "pushfq" not in cached and " call " not in cached
    for edge, call in (("waiter", "live"), ("refresh", "refresh")):
        saved = f"poll_flags_saved_{edge}_{label}"
        assert (f" test r11,r11\n jnz {saved}\n {comparison}\n pushfq\n pop r11\n"
                f"{saved}:\n call native_scan_waiter_{call}\n") in slow
    assert f"waiter_result_{label}:\n test r10d,r10d\n{rebind} jz resume_poll_{label}\n" in slow


def _render_poll_loop(generator, tmp_path, monkeypatch, start, body):
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    row = {"address": start, "name": f"sub_{start:08X}", "start": hex(start),
           "end": start + len(body), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(body), 0, len(body), True)])
    rows = {start: row}
    translator = FunctionTranslator(body, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, identity_ram=True)
    return (tmp_path / "group.asm").read_text()


@pytest.mark.parametrize(("prefix", "direct"), (("01c1", True), ("11c1", False)))
def test_native_poll_only_repeats_directly_when_incoming_flags_are_dead(generator, tmp_path, monkeypatch, prefix, direct):
    # ADD overwrites the flags. ADC consumes the incoming carry.
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, 0x10000, bytes.fromhex(prefix + "4a75fbc3"))
    resume = asm.split("resume_poll_00010003:\n", 1)[1].split("resume_poll_full_00010003:", 1)[0]
    assert (" jns guest_00010000\n" in resume) == direct
    assert (" sahf\n" in resume) != direct
    assert "resume_poll_full_00010003:\n btr r11,63\n push r11\n popfq\n jmp guest_00010000\n" in asm


@pytest.mark.parametrize(("skip", "address", "paired"), (
    ("7429", "8d34b5d8c23000", True),
    ("740f", "8d34b5d8c23000", False),  # JE directly to LEA, preserving ZF
    ("7429", "8d04b5d8c23000", False),  # LEA writes the tested register
))
def test_graphics_table_test_order(generator, tmp_path, monkeypatch, skip, address, paired):
    loop = bytes.fromhex(
        "0fb6042b8b542410c1e00403d0837a1c02" + skip + "8b42148d34408b04b5e0c2300085c0" + address +
        "74118b4004034218034604893989410483c10883c7044381ff6017040072b8c3")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, 0x2FCBC0, loop)
    region = asm.split("native_access_002FCBD9 LABEL BYTE\n", 1)[1].split("guest_002FCBEB:", 1)[0]
    ops = [line for line in region.splitlines() if line.startswith(" ")]
    assert len(ops) == 4 and ops[0] == " mov eax, dword ptr [r15+r10]" and ops[-1] == " je guest_002FCBFC"
    assert ops[1 if paired else 2].startswith(" lea ")
    assert ops[2 if paired else 1] == " test eax, eax"
    assert " jb poll_002FCC06\n" in asm


@pytest.mark.parametrize(("loop", "retest"), (
    ("8a104084d275f9", True),
    ("8a104084c075f9", False),  # TEST AL,AL instead of DL
    ("74034084d275f9", False),  # Jump directly to the branch
))
def test_native_poll_string_byte_flags(generator, tmp_path, monkeypatch, loop, retest):
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, 0x239D0E, bytes.fromhex(loop + "c3"))
    resume = asm.split("resume_poll_00239D13:\n", 1)[1].split("resume_poll_full_00239D13:", 1)[0]
    capture = " xor r11d,r11d" if retest else _POLL_CAPTURE
    assert f"poll_00239D13:\n{capture}\n" in asm
    assert " js resume_poll_full_00239D13\n" in resume
    assert (" test dl, dl\n jmp repeat_00239D13" in resume) == retest
    assert ("observe_00239D13:" in asm) == retest
    group = generator.native_x64_group
    sites = (tmp_path / "fault_sites.inc").read_text().splitlines()
    marked = [line for line in sites if f", {group._FAULT_RESOURCE_SCAN}, " in line]
    if retest:
        assert len(marked) == 1 and "native_access_00239D0E," in marked[0]
        assert any("NATIVE_GROUP_BYTE_TEST_PC = 0x239d13u," in line for line in sites)
        flags = group._FAULT_SAVED_FLAGS | group._FAULT_POLL_FLAGS
        for read in ("thread", "pending", "apc_enable"):
            assert any(f"native_sched_{read}_00239D13," in line and "0x239d13u," in line
                       and f", {flags}, " in line for line in sites)
        for edge in ("apc", "gpu_wake", "waiter", "refresh", "service"):
            saved = f"poll_flags_saved_{edge}_00239D13"
            assert f" test r11,r11\n jnz {saved}\n test dl, dl\n pushfq\n pop r11\n{saved}:" in asm
        assert " popfq\n jmp guest_00239D0E" in asm
    else:
        assert not marked
    assert (" sahf" in resume) != retest


@pytest.mark.parametrize(("initial", "test", "defer"), (
    ("eb2a", "6685c0", True),
    ("eb2d", "6685c0", False),  # Also jumps directly to JGE
    ("eb2a", "6685d2", False),  # TEST DX,DX
))
def test_native_poll_word_search_flags(generator, tmp_path, monkeypatch, initial, test, defer):
    # IDIV and the x87 compare both allow independent recovery at the branch.
    body = bytes.fromhex("f7fb" + initial + "0fbfc03bc6751d668b8704010000663b41027510"
                         "d987a0000000d85904dfe0f6c401740d83c110668b01" + test + "7dd1c390c3")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, 0x15F8B1, body)
    assert ("poll_0015F8E2:\n xor r11d,r11d\npoll_bound_0015F8E2:" in asm) == defer
    assert (f"poll_0015F8E2:\n{_POLL_CAPTURE}" in asm) != defer
    if not defer:
        assert "service_0015F8E2:\n call native_scan_expand_flags" in asm
    if defer:
        assert "015F8E2h,native_fp_resume_0015F8E2-guest_entry_table" in asm
        assert ("native_fp_resume_0015F8E2 LABEL BYTE\n jl guest_0015F8E4\n pushfq\n pop r11\n"
                " bts r11,63\n jmp poll_bound_0015F8E2") in asm
        for edge in ("apc", "gpu_wake", "refresh", "waiter", "service"):
            saved = f"poll_flags_saved_{edge}_0015F8E2"
            assert f" test r11,r11\n jnz {saved}\n test ax, ax\n pushfq\n pop r11\n{saved}:" in asm
        sites = (tmp_path / "fault_sites.inc").read_text()
        assert "NATIVE_GROUP_WORD_TEST_PC = 0x15f8e2u," in sites
        assert "0x15f8e2u, native_fp_resume_0015F8E2}" in sites


@pytest.mark.parametrize(("start", "loop", "reg"), (
    (0x2EAF38, "890883c0044a75f8", "rdx"),
    (0x2F0D30, "c7020200000083c2104e75f4", "rsi"),
    (0x2FFD40, "892f896f24896f48896f6c83c7044875ef", "rax"),
    # Another predecessor, a different register or an independent x87 entry
    # can break the link between DEC and the flags at the branch.
    (0x2EAF38, "740483c0044a75f8", None),
    (0x2EAF38, "890883c0044875f8", None),
    (0x2EAF38, "db00ddd8904a75f8", None),
))
def test_native_poll_counter_flags(generator, tmp_path, monkeypatch, start, loop, reg):
    body = bytes.fromhex(loop + "c3")
    label = f"{start + len(body) - 3:08X}"
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    resume = asm.split(f"resume_poll_{label}:\n", 1)[1].split(f"resume_poll_full_{label}:", 1)[0]
    capture = " mov r11d,0\n setc r11b" if reg else _POLL_CAPTURE
    assert f"poll_{label}:\n{capture}\n" in asm
    assert (" call native_scan_waiter_eligible\n" in asm) == (reg is None)
    bit = generator.native_x64_group._POLL_FULL_FLAGS_BIT
    assert f"resume_poll_full_{label}:\n btr r11,{bit}\n push r11\n popfq" in asm
    if reg is None:
        assert " bt r11d,0" not in resume and " sahf" in resume
    else:
        assert resume == (f" test r11,r11\n js resume_poll_full_{label}\n"
                          f" lea r13d,[{reg}+1]\n bt r11d,0\n dec r13d\n jmp guest_{start:08X}\n")
        sites = (tmp_path / "fault_sites.inc").read_text().splitlines()
        assert any(f"entry(0x{int(label, 16):x}u, {reg[1:]})" in line for line in sites)
        flags = generator.native_x64_group._FAULT_SAVED_FLAGS | generator.native_x64_group._FAULT_POLL_FLAGS
        for read in ("thread", "pending", "apc_enable"):
            assert any(f"native_sched_{read}_{label}," in line and f", {flags}, " in line for line in sites)
        for edge in ("apc", "gpu_wake", "waiter", "refresh", "service"):
            saved = f"poll_flags_saved_{edge}_{label}"
            assert (f" cmp r11,1\n ja {saved}\n bt r11d,0\n lea r11d,[{reg}+1]\n"
                    f" dec r11d\n pushfq\n pop r11\n{saved}:") in asm


@pytest.mark.parametrize(("prefix", "compare", "comparison", "pair"), (
    ("", "3bf0", "cmp esi, eax", "si, regs.ax"),
    ("", "3bce", "cmp ecx, esi", "cx, regs.si"),
    ("", "83f808", "cmp eax, 8", "ax, 0x8u"),
    ("", "83f812", "cmp eax, 012h", "ax, 0x12u"),
    ("", "83f8ff", "cmp eax, -1", "ax, 0xffffffffu"),
    ("", "3d78563412", "cmp eax, 012345678h", "ax, 0x12345678u"),
    ("7405", "3bf0", None, None),    # JE can enter JB without the comparison
    ("7406", "83f808", None, None),
    ("", "3b33", None, None),        # CMP ESI,[EBX] cannot repeat the read
))
def test_register_poll_uses_same_operands_for_resume_and_fault(
        generator, tmp_path, monkeypatch, prefix, compare, comparison, pair):
    start = 0x18000
    head = bytes.fromhex(prefix + "8b0346" + compare)
    branch = start + len(head)
    body = head + bytes([0x72, 256 - len(head) - 2, 0xC3])
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    key = f"{branch:08X}"
    faults = (tmp_path / "fault_sites.inc").read_text()
    if pair is None:
        assert f"entry(0x{branch:x}u," not in faults
        assert f"poll_{key}:\n mov r10,rax\n seto al\n lahf" in asm
        return
    assert f"poll_{key}:\n xor r11d,r11d\n" in asm
    assert f" js resume_poll_full_{key}\n {comparison}\n jmp guest_{start:08X}" in asm
    _assert_cached_waiter(asm, key, comparison)
    assert f"entry(0x{branch:x}u, {pair})" in faults


@pytest.mark.parametrize(("compare", "instruction", "pair"), (
    ("3bc1", "cmp eax, ecx", "ax, regs.cx"),
    ("83f8ff", "cmp eax, -1", "ax, 0xffffffffu"),
))
@pytest.mark.parametrize(("step", "dead"), (("83c004", True), ("83d004", False)))
def test_poll_comparison_observers_keep_flags_across_direct_repeat(
        generator, tmp_path, monkeypatch, compare, instruction, pair, step, dead):
    # ADD overwrites all arithmetic flags. ADC needs the previous carry.
    start = 0x21AF5
    head = bytes.fromhex(step + compare)
    branch = start + len(head)
    body = head + bytes([0x75, 256 - len(head) - 2, 0xC3])
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    key = f"{branch:08X}"
    assert f"poll_{key}:\n xor r11d,r11d\n" in asm
    quiet = asm.split(f"resume_poll_{key}:\n", 1)[1].split(f"resume_poll_full_{key}:", 1)[0]
    jump = f"jmp guest_{start:08X}\n"
    if dead:
        assert quiet == f" test r11,r11\n jns guest_{start:08X}\n"
    else:
        assert quiet == f" test r11,r11\n js resume_poll_full_{key}\n {instruction}\n {jump}"
    assert f"resume_poll_full_{key}:\n btr r11,63\n push r11\n popfq\n {jump}" in asm
    _assert_cached_waiter(asm, key, instruction)
    assert f"entry(0x{branch:x}u, {pair})" in (tmp_path / "fault_sites.inc").read_text()


@pytest.mark.parametrize(("start", "branch", "load", "tail", "comparison"), (
    (0x2F6F33, 0x2F6F3B, "8b0a", "8bfe2bf93bc772f6c3", "cmp eax, edi"),
    (0x2FCB80, 0x2FCBAC, "0fb6042a", "4283fa1072d2c3", "cmp edx, 010h"),
    (0x2FCBC0, 0x2FCC06, "0fb6042b", "4381ff6017040072b8c3", "cmp edi, 041760h"),
    (0x2FB1D0, 0x2FB236, "8b07", "83ef0481fe20bd30007d98c3", "cmp esi, 030bd20h"),
))
def test_native_poll_checks_host_marker_before_reusing_compare(
        generator, tmp_path, monkeypatch, start, branch, load, tail, comparison):
    group = generator.native_x64_group
    # Retain the real faultable first read. A NOP-only prefix followed
    # by INC and CMP would make the incoming arithmetic flags dead.
    head = bytes.fromhex(load)
    body = head + bytes.fromhex(tail).rjust(branch - start + 3 - len(head), b"\x90")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    _assert_cached_waiter(asm, f"{branch:08X}", comparison)
    assert (f"resume_poll_{branch:08X}:\n test r11,r11\n js resume_poll_full_{branch:08X}\n"
            f" {comparison}\n jmp guest_{start:08X}\n") in asm
    for call in (" jmp native_scan_waiter_live_gate", " call native_scan_waiter_read_clock"):
        assert f" bts r11,{group._POLL_FULL_FLAGS_BIT}\n{call}\n" in asm


@pytest.mark.parametrize(("start", "branch", "counter", "opcode"), (
    (0x2F06F0, 0x2F073F, "rcx", 0x49),
    (0x1B83B2, 0x1B8405, "rdx", 0x4A),
))
@pytest.mark.parametrize("variant", ("ordinary", "different_jump", "different_counter", "side_entry"))
def test_counter_poll_keeps_independent_resume_flags(generator, tmp_path, monkeypatch, start, branch,
                                                     counter, opcode, variant):
    # A faultable x87 access lets the handler resume directly at the JNE.
    group = generator.native_x64_group
    prefix = bytes.fromhex("8b07 db07 ddd8")
    before = b"\x74\x01" if variant == "side_entry" else b"\x90\x90"
    dec = 0x48 if variant == "different_counter" else opcode
    condition = 0x74 if variant == "different_jump" else 0x75
    tail = before + bytes((dec, condition, (start - branch - 2) & 255, 0xC3))
    body = prefix.ljust(branch - start - 3, b"\x90") + tail
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    key = f"{branch:08X}"
    entry = f"native_fp_resume_{key} LABEL BYTE"
    assert asm.count(entry) == 1
    if variant != "ordinary":
        assert f"{entry}\nguest_{key}:" in asm
        assert f"poll_{key}:\n{_POLL_CAPTURE}\n" in asm
        assert f" js resume_poll_full_{key}\n mov r13,rax\n mov eax,r11d\n add al,07Fh\n sahf" in asm
        return
    assert (f"{entry}\n je guest_{branch+2:08X}\n pushfq\n pop r11\n"
            f" bts r11,{group._POLL_FULL_FLAGS_BIT}\n jmp poll_bound_{key}\n"
            f"poll_{key}:\n mov r11d,0\n setc r11b\npoll_bound_{key}:") in asm
    assert f" js resume_poll_full_{key}\n lea r13d,[{counter}+1]\n bt r11d,0\n dec r13d" in asm
    assert f"entry(0x{branch:x}u, {counter[1:]})" in (tmp_path / "fault_sites.inc").read_text()


@pytest.mark.parametrize(("start", "branch"), ((0x16920, 0x16975), (0x16A60, 0x16AB5)))
def test_pose_poll_resumes_with_independent_flags(generator, tmp_path, monkeypatch, start, branch):
    group = generator.native_x64_group
    # A faultable key read and x87 work make both the live flags and
    # the independent entry at JB observable.
    prefix = bytes.fromhex("8b07 db07 ddd8")
    body = prefix.ljust(branch - start - 2, b"\x90") + bytes.fromhex("3bce 72a9 c3")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    key = f"{branch:08X}"
    _assert_cached_waiter(asm, key, "cmp ecx, esi")
    assert (f"native_fp_resume_{key} LABEL BYTE\n jae guest_{branch+2:08X}\n pushfq\n pop r11\n"
            f" bts r11,{group._POLL_FULL_FLAGS_BIT}\n jmp poll_bound_{key}\n"
            f"poll_{key}:\n xor r11d,r11d\npoll_bound_{key}:") in asm
    assert f" js resume_poll_full_{key}\n cmp ecx, esi\n jmp guest_{start:08X}" in asm
    assert f"entry(0x{branch:x}u, cx, regs.si)" in (tmp_path / "fault_sites.inc").read_text()


@pytest.mark.parametrize(("extra", "condition", "split"), (
    ("", "3be9 7fb7", True),
    ("7440", "3be9 7fb7", False),  # another predecessor goes straight to JG
    ("", "3be8 7fb7", False),      # compare with EAX
    ("", "3be9 77b7", False),      # unsigned JA
))
def test_divide_poll_resumes_with_independent_flags(generator, tmp_path, monkeypatch, extra, condition, split):
    # IDIV enables a direct recovery at JG. A faultable loop head can
    # observe the flags immediately after the scheduler check.
    start, branch = 0xE91B0, 0xE91F7
    prefix = bytes.fromhex("8b07 99 f7fd " + extra)
    body = prefix.ljust(branch - start - 2, b"\x90") + bytes.fromhex(condition + " c3")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, start, body)
    key = f"{branch:08X}"
    if not split:
        assert f"divide_poll_resume_{key}" not in asm
        assert f"poll_{key}:\n{_POLL_CAPTURE}\n" in asm
        assert f" js resume_poll_full_{key}\n mov r13,rax\n mov eax,r11d\n add al,07Fh\n sahf" in asm
        return
    _assert_cached_waiter(asm, key, "cmp ebp, ecx")
    bit = generator.native_x64_group._POLL_FULL_FLAGS_BIT
    assert f" DD 0E91F7h,divide_poll_resume_{key}-guest_entry_table" in asm
    assert (f"divide_poll_resume_{key} LABEL BYTE\n jle guest_{branch+2:08X}\n pushfq\n pop r11\n"
            f" bts r11,{bit}\n jmp poll_bound_{key}\npoll_{key}:\n xor r11d,r11d\npoll_bound_{key}:") in asm
    assert f" js resume_poll_full_{key}\n cmp ebp, ecx\n jmp guest_{start:08X}" in asm
    assert f"entry(0x{branch:x}u, bp, regs.cx)" in (tmp_path / "fault_sites.inc").read_text()


def test_native_resource_walk_observes_thread_again_after_fault_or_service(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    end, start = group._RESOURCE_SCAN_EDGE
    original = bytes.fromhex("8d04498b7485043b3277030372443b74241072134123cb3bcf75e5")
    body = original + b"\xc3" + b"\x90" * 11 + b"\xc3"
    row = {"address": start, "name": f"sub_{start:08X}", "start": hex(start),
           "end": start + len(body), "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", start, len(body), 0, len(body), True)])
    rows = {start: row}
    translator = FunctionTranslator(body, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    group.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)}, identity_ram=True)
    asm = (tmp_path / "group.asm").read_text()
    sites = (tmp_path / "fault_sites.inc").read_text().splitlines()
    label = f"{end:08X}"
    bind = f" mov r13,[r14+{group._POLL_WINDOW_AT}]"
    assert f"{bind}\nrepeat_{label}:\n lea eax," in asm
    assert f" call native_scan_gpu_publish\n{bind}\n" in asm
    _assert_cached_waiter(asm, label, "cmp ecx, edi", bind + "\n", group._RETRY_ENV_AT)
    assert (f"resume_poll_{label}:\n test r11,r11\n js resume_poll_full_{label}\n"
            f" cmp ecx, edi\n jmp repeat_{label}\n") in asm
    for call in (" jmp native_scan_waiter_live_gate", " call native_scan_waiter_read_clock"):
        assert f" bts r11,{group._POLL_FULL_FLAGS_BIT}\n{call}\n" in asm
    assert f" popfq\n jmp {group.loc(start)}" in asm
    assert f"native_sched_pending_{label}\n mov r13,-1\n jmp blockers_{label}" in asm
    marked = [line for line in sites if f", {group._FAULT_RESOURCE_SCAN}, " in line]
    assert len(marked) == 4
    for offset in (3, 7, 11, 14):
        assert any(f"native_access_{start+offset:08X}," in line for line in marked)


@pytest.mark.parametrize("first_jump", ("eb09", "eb07"))
def test_native_poll_table_scan_entries(generator, tmp_path, monkeypatch, first_jump):
    group = generator.native_x64_group
    # The first item enters at CMP ECX,-1. The divide also permits a
    # handler to return straight to any later instruction in the walk.
    body = bytes.fromhex("8b542404b9e80300003bd17c0b8bc256998bf1f7fe5e03d18b0d68b93a00b868b93a00"
                         + first_jump + "3bca740a83c0508b0883f9ff75f2c3")
    asm = _render_poll_loop(generator, tmp_path, monkeypatch, 0xE8E40, body)
    sites = (tmp_path / "fault_sites.inc").read_text().splitlines()
    marked = [line for line in sites if f", {group._FAULT_RESOURCE_SCAN}, " in line]
    if first_jump != "eb09":
        assert not marked and "repeat_000E8E71:" not in asm
        assert "scan_entry_" not in asm
        return
    assert len(marked) == 1 and "native_access_000E8E6C," in marked[0]
    bind = f" mov r13,[r14+{group._POLL_WINDOW_AT}]"
    assert f"{bind}\n jmp guest_000E8E6E" in asm
    assert f"{bind}\nrepeat_000E8E71:\n cmp ecx, edx" in asm
    assert f" call native_scan_gpu_publish\n{bind}\n" in asm
    assert f"waiters_000E8E71:\n mov [rsp+{group._RETRY_ENV_AT}],r13\n" in asm
    assert f" mov r13,[rsp+{group._RETRY_ENV_AT}]\n je resume_poll_000E8E71" in asm
    assert f"waiter_result_000E8E71:\n test r10d,r10d\n{bind}\n jz resume_poll_000E8E71" in asm
    assert " popfq\n jmp guest_000E8E65" in asm
    for pc in (0xE8E67, 0xE8E69, 0xE8E6C, 0xE8E6E, 0xE8E71):
        label = f"scan_entry_{pc:08X}"
        assert f"{label}-guest_entry_table" in asm
        assert f"{label}:\n{bind}\n jmp {group.loc(pc)}" in asm


def test_native_resource_walk_requires_exclusive_entry_and_read_only_loop(generator):
    group = generator.native_x64_group
    end, start = group._RESOURCE_SCAN_EDGE
    ins = SimpleNamespace(bytes_hex="8d04498b748504")
    rows = {start: (ins, None), start+7: (SimpleNamespace(bytes_hex="3b3277030372443b74241072134123cb3bcf75e5"), None)}
    edges = {group._RESOURCE_SCAN_EDGE}
    assert group._resource_scan_reads(rows, edges, {start}, {})
    assert not group._resource_scan_reads(rows, edges, {start+7}, {})
    assert not group._resource_scan_reads(rows, edges, {start}, {start-1: [start+7]})
    ins.bytes_hex = "8d044989748504"
    assert not group._resource_scan_reads(rows, edges, {start}, {})


def test_native_mix_poll_keeps_store_fault_state(generator, tmp_path, monkeypatch):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    start, compare, branch = 0x2A6A11, 0x2A6ABE, 0x2A6AC4
    prefix = bytes.fromhex("8b45d8e9") + pack("<i", compare - start - 8)
    loop = bytes.fromhex("83fe088975fc0f82") + pack("<i", start - branch - 6) + b"\xc3"
    code = prefix.ljust(compare - start, b"\x90") + loop
    row = {"address": start, "name": f"sub_{start:08X}", "start": hex(start),
           "end": start + len(code), "edits": []}

    def generate(code, dest, imports=None):
        monkeypatch.setattr(generator.config, "_SECTIONS",
                            [generator.config.Section(".text", start, len(code), 0, len(code), True)])
        rows = {start: dict(row, end=start + len(code))}
        translator = FunctionTranslator(code, rows, seh_prolog=0, seh_epilog=0, continuations=True)
        batch = SimpleNamespace(func_db=rows, translator=translator)
        dest.mkdir()
        body = translator.translate_function(start, rows[start])
        group.generate(batch, dest, start, {start: body}, identity_ram=True, kernel_imports=imports)
        return (dest / "group.asm").read_text(), (dest / "fault_sites.inc").read_text()

    asm, faults = generate(code, tmp_path / "matched")
    assert "guest_002A6ABE: ; cmp esi, 8\n xor r11d,r11d\n cmp esi, 8" in asm
    assert "native_mix_poll_branch LABEL BYTE\n jb poll_002A6AC4" in asm
    assert "poll_store_flags_002A6AC4" not in asm
    for pc in ("002A6AC1", "002A6AC4"):
        assert (f"mix_poll_entry_{pc} LABEL BYTE\n pushfq\n mov BYTE PTR [rsp+7],80h\n"
                f" pop r11\n jmp guest_{pc}") in asm
    assert "NATIVE_GROUP_MIX_POLL_BRANCH_ENTRY mix_poll_entry_002A6AC4" in faults
    assert any("mix_poll_entry_002A6AC1," in line and "{native_access_002A6AC1," in line
               for line in faults.splitlines())
    assert " je resume_poll_002A6AC4\nlive_002A6AC4:\n" in asm
    assert "refresh_002A6AC4:" in asm
    assert "entry(0x2a6ac4u, si, 0x8u)" in faults
    assert "publish_poll_exit:\n mov DWORD PTR [r14+44],1\n push r11\n jmp publish_stacked_flags\n" in asm
    assert "native_x87_exception_exit LABEL BYTE\npublish:\n pushfq\npublish_stacked_flags:" in asm
    assert " pop rax\n mov [r14+28],eax\n" in asm
    assert any("{native_access_002A6AC1," in line and ", 256, 0," in line
               for line in faults.splitlines())

    different_store = code.replace(bytes.fromhex("8975fc"), bytes.fromhex("8975f8"))
    ordinary_asm, ordinary_faults = generate(different_store, tmp_path / "different")
    assert f"poll_002A6AC4:\n{_POLL_CAPTURE}" in ordinary_asm
    assert "native_mix_poll_branch" not in ordinary_faults

    # The poll expands between imports. A partial AX write still
    # needs EAX restored, while the following zero idiom overwrites it.
    calls = bytes.fromhex("ff1500300000 668b4612 ff1500300000 33c0 c3")
    early = bytes.fromhex("8b45d8 ff1500300000 33c0 e9") + pack("<i", compare - start - 16)
    combined = early.ljust(compare - start, b"\x90") + loop[:-1]
    combined = combined.ljust(0x2A6F39 - start, b"\x90") + calls
    linked, _ = generate(combined, tmp_path / "combined", {0x3000: "KeQuerySystemTime"})
    assert "native_mix_poll_branch LABEL BYTE" in linked
    assert " lea r11,import_eax_002A6F3F\n" in linked
    assert "import_eax_002A6F3F:\n mov eax,[r10]\n" in linked
    assert " lea r11,guest_002A6F49\n" in linked


def test_native_ui_quad_selection_skips_fp_on_ordinary_draws(generator):
    thunk = generator.native_x64_group._device_thunk(
        "quad", "smt9_apply_original_ui_quad", [" mov rcx,r10"], stack_argument_bytes=16,
        deferred_host_fp=True,
        integer_selector=("smt9_select_original_ui_quad", [" mov ecx,r12d"]),
    )
    selection = thunk.index(" call smt9_select_original_ui_quad")
    assert thunk[selection - 1:selection + 4] == [
        " mov ecx,r12d", " call smt9_select_original_ui_quad", " mov r10,rax",
        " test r10,r10", " jz quad_restore",
    ]
    assert selection < thunk.index(" fxsave [rsp+96]")
    assert thunk.index(" call native_fill_host_x87") < thunk.index(" mov rcx,r10")
    assert thunk.index(" call smt9_apply_original_ui_quad") < thunk.index("quad_restore:")


def test_native_apc_poll_checks_the_selected_thread_before_publishing(generator):
    native = generator.native_x64_group
    stages, offsets = native._scan_abi()
    poll = native._poll_lines(0x1692A, 0x16920, "probe", lambda pc: "", stages, offsets)
    start = poll.index("native_sched_apc_enable_probe LABEL BYTE")
    enabled = native.imm(offsets["APC_ENABLE_OFFSET"])
    assert poll[start + 1:start + 11] == [
        " cmp BYTE PTR [r15+r10],0", " je blockers_probe",
        f" lea r13d,[r10-{enabled}]", " call native_scan_expand_flags",
        f" bts r11,{native._POLL_FULL_FLAGS_BIT}", " call native_scan_apc_eligible",
        " test r10d,r10d", " jz blockers_probe", " mov r10d,r13d",
        f" mov r13d,{stages['APC_READY']}",
    ]


@pytest.mark.parametrize("encoding,mnemonic", [
    ("d9fe", "fsin"),
    ("d9ff", "fcos"),
    ("d9f2", "fptan"),
    ("d9f5", "fprem1"),
])
def test_native_trig_and_range_reduction_use_original_register_instructions(generator, encoding, mnemonic):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32

    disasm = Cs(CS_ARCH_X86, CS_MODE_32)
    disasm.detail = True
    row, = disasm.disasm(bytes.fromhex(encoding), 0x222443)
    assert row.mnemonic == mnemonic
    assert generator.native_x64_group._x87_form(row) == "register"


def test_native_motion_uses_the_published_interval_at_its_original_x87_sites(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    sites = [(0x1D00A4, "45", "+", "fadd"), (0x1D00BA, "65", "-", "fsub"),
             (0x1D00D0, "45", "+", "fadd"), (0x1D00E6, "65", "-", "fsub")]
    lines, ins = [], []
    for pc, opcode, op, mnemonic in sites:
        data = bytes.fromhex("d8" + opcode + "fc")
        ins.extend(decoder.disassemble_function(data, pc, pc + len(data)))
        lines.append(
            f"    g_fp_instruction_pointer = 0x{pc:08X}u; g_fp_opcode = 0x{opcode}u; "
            "g_fp_code_selector = 8; g_fp_data_pointer = ebp + -4; g_fp_data_selector = 0x10;\n"
            f"    fp_top() = RECOMP_FP_PC(fp_top() {op} MEMF(ebp + -4)); "
            "recomp_fp_commit((unsigned)(&(fp_top()) - g_fp_stack)); "
            f"/* {mnemonic} dword ptr [ebp - 4] */\n"
        )
    base = "".join(lines)
    actual = native.frame_motion_source(base, ins)
    assert actual.count("MEMF(0x005571F8u) * 30.0f") == 4
    rows = {i.address: (i, None) for i in ins}
    bodies = {native.FRAME_MOTION_ENTRY: actual}
    assert set(native._verify_frame_motion(bodies, rows)) == rows.keys()
    with pytest.raises(ValueError, match="Native movement frame interval"):
        native._verify_frame_motion({native.FRAME_MOTION_ENTRY: actual.replace("30.0f", "60.0f", 1)}, rows)
    wrong = bytes.fromhex("d845f8")
    ins[0], = decoder.disassemble_function(wrong, sites[0][0], sites[0][0] + len(wrong))
    assert native.frame_motion_source(base, ins) is None

    lines = native._frame_motion_lines(0x1D00A4, "fadd", "dword ptr [r15+r10]")
    interval = lines.index(" movss xmm8,DWORD PTR [r15+05571F8h]")
    save = lines.index(" stmxcsr [rsp+548]")
    restore = lines.index(" ldmxcsr [rsp+548]")
    assert interval < lines.index(" movss xmm9,dword ptr [r15+r10]") < save
    assert lines[save + 1] == " ldmxcsr [rsp+24]"
    assert [line for line in lines[save:restore] if "mulss" in line] == [" mulss xmm8,xmm10", " mulss xmm8,xmm9"]
    assert lines[-2:] == ["native_motion_fp_001D00A4 LABEL BYTE", " fadd DWORD PTR [rsp+548]"]


def test_native_fpu_cache_proof_compares_the_complete_body(generator):
    header = "void sub_test(void)\n{\n"
    cached = ("    uint32_t _block_00001000_eax = eax;\n"
              "    _block_00001000_eax = 4;\n    eax = _block_00001000_eax;\n")
    uncached = "    eax = 4;\n"

    def translate_uncached(address, info, *, uncached_fpu_blocks):
        assert address == 0x1000 and uncached_fpu_blocks == {0x1000}
        return header + uncached + "}"

    batch = SimpleNamespace(
        translate_single=lambda address: header + cached + "}",
        translator=SimpleNamespace(translate_function=translate_uncached),
        func_db={0x1000: {}},
    )
    edits = [[len(header), cached, uncached, header, "}"]]
    row = {"address": 0x1000, "name": "sub_test", "edits": edits}
    assert generator._native_uncached_fpu_edits(batch, row)
    assert generator._native_uncached_fpu_edits(batch, row, cache_only=True)
    edits[0][2] = uncached + "    \n"
    assert generator._native_uncached_fpu_edits(batch, row, cache_only=True)
    edits[0][2] = uncached
    mixed = {**row, "edits": [*edits, [len(header + cached), "}", "}", "", ""]]}
    assert not generator._native_uncached_fpu_edits(batch, mixed, cache_only=True)
    edits[0][2] = "    eax = 5;\n"
    assert not generator._native_uncached_fpu_edits(batch, row, cache_only=True)


def test_native_mapping_scope_at_the_end_of_the_c_body(generator):
    header = "void sub_00001000(void)\n{\n"
    context = "    eax = MEM32(ebx);\n}"
    row = {"address": 0x1000, "name": "sub_00001000", "edits": [
        [len(header), "", generator._NATIVE_MEMORY_SCOPE, header, context],
        [len(header + context), "", "\n#undef g_xbox_mem_offset", context, ""],
    ]}
    assert generator._native_cmp_and_mapping_edits(None, row, ())
    row["edits"][1][2] = "\n#undef g_fp_metadata"
    assert not generator._native_cmp_and_mapping_edits(None, row, ())


def test_native_fpu_projection_checks_memory_edits_bundled_with_cache_removal(generator):
    from tools.recomp.disasm import Disassembler

    address = 0x1000
    decoder = Disassembler()
    instructions = decoder.disassemble_function(bytes.fromhex("66ff4004"), address, address + 4)
    lift = generator.Lifter()
    lift.architectural_flags = lift.needs_cf = True
    store, result, status, publish = lift.lift_instruction(instructions[0])
    header = "void sub_test(void)\n{\n"
    original = "\n".join("    " + line for line in (store, result, status, publish)) + "\n"
    cached = ("    uint32_t _block_00001000_eax = eax;\n"
              + original.replace("eax", "_block_00001000_eax")
              + "    eax = _block_00001000_eax;\n")
    optimized = (generator.native_x64_group.typed_memory_result("MEM16(eax + 4)", 16, "(uint16_t)(*_operand + 1u)")
                 + "\n    " + status + "\n    " + publish + "\n")
    batch = SimpleNamespace(
        translate_single=lambda pc: header + cached + "}",
        translator=SimpleNamespace(translate_function=lambda *args, **kwargs: header + original + "}"),
        func_db={address: {}},
    )
    edit = [len(header), cached, optimized, header, "}"]
    row = {"address": address, "name": "sub_test", "edits": [edit]}
    assert generator._native_uncached_fpu_edits(batch, row, instructions)
    assert not generator._native_uncached_fpu_edits(batch, row, instructions, cache_only=True)
    edit[2] = optimized.replace("MEM16(eax + 4)", "MEM16(eax + 6)")
    assert not generator._native_uncached_fpu_edits(batch, row, instructions)


def test_native_stack_increment_preserves_x87_resume_at_the_original_reload(
    generator, monkeypatch, tmp_path
):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    raw = bytes.fromhex("558bec 83ec04 d9e8 ddd8 c745fc01000000 eb00 ff45fc 8b45fc c9 c3")
    row = {"address": entry, "name": "sub_00001000", "start": hex(entry),
           "end": entry + len(raw), "edits": []}
    rows = {entry: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", entry, len(raw), 0, len(raw), True),
    ])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    original = generator._recipe_body(translator.translate_function(entry, row), row)
    old = ("    MEM32(ebp + -4) = MEM32(ebp + -4) + 1;\n"
           "    _fa = (uint32_t)(MEM32(ebp + -4)) & 0xFFFFFFFFu;")
    new = "    _fa = MEM32(ebp + -4) + 1u;\n    MEM32(ebp + -4) = _fa;"
    edited = original.replace(old, new).replace("    eax = MEM32(ebp + -4);", "    eax = _fa;")
    assert original != edited
    summary = native.generate(batch, tmp_path, entry, {entry: edited}, decoded=decoded)
    assert summary["frame_increment_reuse"] == {"0x1013": "0x1016"}
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    warm = assembly.split(f"{native.loc(0x1016)}:", 1)[1].split(f"{native.loc(0x1019)}:", 1)[0]
    assert " mov eax,r13d\nafter_frame_reload_00001016:" in warm
    cold = assembly.split("native_fp_resume_00001016 LABEL BYTE\n", 1)[1]
    assert "native_access_00001016 LABEL BYTE\n mov eax," in cold
    assert " jmp after_frame_reload_00001016" in cold
    faults = (tmp_path / "fault_sites.inc").read_text(encoding="utf-8")
    assert "{native_access_00001016, 0, 0, 0x1016u," in faults


def test_native_control_flow_edit_requires_the_complete_recovered_source(generator, monkeypatch):
    entry = 0x1000
    prefix = "void sub_00001000(void)\n{\n"
    original = "    eax = 1;\n    return;\n    eax = 2;\n    return;\n"
    recovered = "    eax = 1;\n    return;\n"
    translator = SimpleNamespace(_recovered_cfg={})
    batch = SimpleNamespace(
        translator=translator,
        func_db={entry: {"detection_method": "accepted_native_consumer", "end": 0x1010}},
        translate_single=lambda address: prefix + (
            recovered if address in translator._recovered_cfg else original
        ) + "}",
    )
    instructions = [SimpleNamespace(is_branch=False, jump_target=None)]
    monkeypatch.setattr(generator.native_x64_group, "_decode_function", lambda *args: instructions)
    edit = [len(prefix), original, recovered, prefix, "}"]
    row = {"address": entry, "name": "sub_00001000", "edits": [edit]}

    assert generator._native_recovered_cfg_edits(batch, row)
    assert not translator._recovered_cfg
    edit[2] = recovered.replace("eax = 1", "eax = 3")
    assert not generator._native_recovered_cfg_edits(batch, row)
    edit[2] = recovered
    batch._native_cfg_edit_proofs.clear()
    instructions[0].is_branch = True
    assert not generator._native_recovered_cfg_edits(batch, row)
    assert not translator._recovered_cfg


def test_recovered_cfg_retains_only_proven_forward_archive_polls(generator):
    from types import SimpleNamespace

    poll = "    recomp_cont_site(&_cont_frame, 0x20000101CULL); guest_cpu_yield();\n"
    cases = ("    case 0x20000101CULL: goto loc_0000101C;\n"
             "    case 0xA0000101CULL: guest_cpu_yield(); goto loc_0000101C;\n")
    prefix = "    switch (recomp_cont_resume(&_cont_frame)) {\n"
    body = ("    default: recomp_cont_invalid();\n    }\n"
            "    goto loc_0000101C;\nloc_0000101C: ;\n    return;\n")
    original, edited, reachable = prefix + cases + body + poll, prefix + cases + body, prefix + body
    instructions = [SimpleNamespace(address=0x1000, jump_target=0x101C),
                    SimpleNamespace(address=0x101C, jump_target=None)]
    prove = generator.native_x64_group.archived_forward_polls

    assert prove(original, edited, reachable, instructions) == (0x101C,)
    assert prove(edited, edited, reachable, instructions) is None
    assert prove(original, edited + poll, reachable, instructions) is None
    assert prove(original, edited.replace("guest_cpu_yield(); ", ""), reachable, instructions) is None
    assert prove(original, edited, reachable, instructions[:1]) is None
    assert prove(original, edited.replace("return;", "eax = 5; return;"), reachable, instructions) is None


def test_native_forward_archive_poll_emits_a_resume_without_a_live_poll(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, resume, helper = 0x1000, 0x1008, 0x100E
    raw = bytes.fromhex("e809000000 eb01 90 b801000000 c3 c3")
    rows = {pc: {"address": pc, "name": f"sub_{pc:08X}", "end": end, "edits": []}
            for pc, end in ((entry, helper), (helper, entry + len(raw)))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, rows[address]))
    native = generator.native_x64_group
    code = native.discover(batch, entry, rows)
    reachable = generator._native_alias_source(batch, rows[entry], code[entry], recipe_only=True)
    archive_cases = ("    case 0x200001008ULL: goto loc_00001008;\n"
                     "    case 0xA00001008ULL: guest_cpu_yield(); goto loc_00001008;\n")
    edited = reachable.replace("    default:", archive_cases + "    default:", 1)
    bodies = {entry: edited, helper: batch.translate_single(helper)}
    report = native.generate(batch, tmp_path, entry, bodies, decoded=code, archived_polls={(resume, entry)})
    assert "  {0x1008u, 0x1000u}," in (tmp_path / "resume_sites.inc").read_text()
    assert not report["polls"]
    assembly = (tmp_path / "group.asm").read_text()
    assert "DD 01008h,guest_00001008-guest_entry_table" in assembly


def test_native_point_leaf_keeps_the_four_unaligned_reads(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    start = 0x2A64C5
    raw = bytes.fromhex(
        "8b4424088b4c240cf30f10100fc6d2000f5911f30f1048040fc6c9000f594910"
        "f30f1058080fc6db000f5959200f5851308b4424040f58d10f58d30f1110c20c00"
    )
    decoder = Disassembler()

    def point_loads(code, source):
        instructions = decoder.disassemble_function(code, start, start + len(code))
        rows = {ins.address: (ins, None) for ins in instructions}
        return native._point_matrix_loads({start: source}, rows, {start: rows.keys()}, set())

    source = native.POINT_ROWS_LEAF_REPLACEMENT
    assert point_loads(raw, source) == {0x2A64D5, 0x2A64E1, 0x2A64EE, 0x2A64F2}
    with pytest.raises(ValueError, match="Native point transform changed"):
        point_loads(raw.replace(bytes.fromhex("0f5911"), bytes.fromhex("0f5910")), source)
    with pytest.raises(ValueError, match="Native point transform changed"):
        point_loads(raw, source.replace("&MEM32(esp + 4)", "&MEM32(esp + 8)"))


def test_native_sse_helper_proof_preserves_original_order_and_operands(generator):
    before = "    xmm2 = XMM_SUB(xmm2, xmm1); /* subps */\n"
    ordered = (
        before
        + "    xmm0 = XMM_SCALAR(MEMF(esp + 0x10)); /* movss */\n"
        + "    xmm0 = XMM_SHUFFLE(xmm0, xmm0, 0); /* shufps */\n"
        + "    xmm0 = XMM_MUL(xmm0, xmm2); /* mulps */\n"
        + "    xmm0 = XMM_ADD(xmm0, xmm1); /* addps */\n"
        + "    eax = MEM32(esp + 4);\n"
    )
    tail = "    MEMF(eax) = xmm0.f[0]; /* movss */"
    call = (
        "    extern __declspec(noalias) uint32_t smt9_lerp_rows("
        "const RecompXmm *, RecompXmm *, const float *, const volatile uint32_t *, RecompXmm *);\n"
        "    eax = smt9_lerp_rows(&xmm1, &xmm2, &MEMF(esp + 0x10),\n"
        "        &MEM32(esp + 4), &xmm0);\n"
    )
    matches = generator._native_sse_helper_edit_matches
    assert matches(ordered + tail, call + tail, "")
    assert not matches(ordered.replace("XMM_ADD(xmm0, xmm1)", "XMM_ADD(xmm1, xmm0)") + tail,
                       call + tail, "")
    assert not matches(ordered + tail, call.replace("&MEM32(esp + 4)", "&MEM32(esp + 8)") + tail, "")
    assert not matches(ordered + tail, call + tail.replace("MEMF(eax)", "MEMF(eax + 4)"), "")


def test_native_scalar_sse_conversion_preserves_rounding_opcode(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("f30f2d01 f30f2cd0 c3")
    row = {"address": start, "name": "sub_00001000", "start": hex(start),
           "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True),
    ])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    native.generate(batch, tmp_path, start, {start: translator.translate_function(start, row)})
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "native_access_00001000 LABEL BYTE\n cvtss2si eax," in assembly
    assert "\n cvttss2si edx," in assembly


def test_native_matrix_transpose_emits_unaligned_reads_with_original_fault_sites(
    generator, monkeypatch, tmp_path
):
    from tools.recomp.translator import FunctionTranslator

    start = 0x220A9D
    raw = bytes.fromhex(
        "8b4c2408 8b442404 0f2801 0f285110 0f285920 0f286930 0f28c8 0f28e3"
        " 0f14c2 0f15ca 0f14dd 0f15e5 0f1300 0f135808 0f174010 0f175818"
        " 0f134820 0f136028 0f174830 0f176038 c20800"
    )
    row = {"address": start, "name": "sub_00220A9D", "start": hex(start),
           "end": start + len(raw), "edits": []}
    rows = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True),
    ])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, start, rows)
    original = generator._recipe_body(
        translator.translate_function(start, row, uncached_sse_leaf=True), row)
    first = original.index("    xmm0 = XMM_MEM(ecx); /* movaps */\n")
    end = original.index("    XMM_STORE_LOW(eax, xmm0); /* movlps */")
    edited = original[:first] + native.MATRIX_TRANSPOSE_REPLACEMENT + original[end:]
    assert generator._native_sse_helper_edit_matches(original, edited, "")
    scope = native.generate(batch, tmp_path, start, {start: edited}, decoded=decoded)
    sites = (0x220AA5, 0x220AA8, 0x220AAC, 0x220AB0)
    assert scope["matrix_transpose_loads"] == [hex(pc) for pc in sites]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    for pc, register in zip(sites, ("xmm0", "xmm2", "xmm3", "xmm5")):
        assert f"native_access_{pc:08X} LABEL BYTE\n movups {register}," in assembly
    assert " unpcklps xmm0, xmm2" in assembly
    with pytest.raises(ValueError, match="Native matrix transpose changed"):
        changed = edited.replace("XBOX_PTR(ecx)", "XBOX_PTR(ecx + 4)", 1)
        native.generate(batch, tmp_path, start, {start: changed}, decoded=decoded)


def test_native_constant_packet_keeps_original_payload_and_refill(generator):
    from tools.recomp.disasm import Disassembler

    entry = 0x2F1CC0
    original = bytes.fromhex(
        "a1c0c43000 83c04c 3b05c4c43000 0f8380000000 a3c0c43000"
        " 0f6f02 0f6f4a08 0f6f5210 0f6f5a18 0f6f6220 0f6f6a28 0f6f7230 0f6f7a38"
        " c740b4a41e0400 8948b8 c1e104 8d8918d13000 c740bc800b4000"
        " 0f7f40c0 0f7f01 0f7f48c8 0f7f4908 0f7f50d0 0f7f5110 0f7f58d8 0f7f5918"
        " 0f7f60e0 0f7f6120 0f7f68e8 0f7f6928 0f7f70f0 0f7f7130 0f7f78f8 0f7f7938"
        " 0f77 c3 52 51 e895530000 59 5a e95effffff"
    )
    rows = json.loads((ROOT / "config/codegen.json").read_bytes())["functions"]
    row = next(item for item in rows if item["address"] == entry)
    decoder = Disassembler()
    instructions = decoder.disassemble_function(original, entry, entry + len(original))
    packet = generator.native_x64_group.native_constant_packet_words
    edits = packet(None, row, instructions)
    assert {pc: ins.operands[1].imm for pc, ins in edits.items()} == {0x2F1CF8: 0x60000003, 0x2F1D0B: 16}
    translated = [edits.get(ins.address, ins) for ins in instructions]
    assert packet(None, row, translated) == edits
    for opcode, changed in (("0f6f7a38", "0f6f7a30"), ("e895530000", "e896530000")):
        wrong = original.replace(bytes.fromhex(opcode), bytes.fromhex(changed))
        assert not packet(None, row, decoder.disassemble_function(wrong, entry, entry + len(wrong)))
    revised = {**row, "edits": [edit.copy() for edit in row["edits"]]}
    header = next(edit for edit in revised["edits"] if "0x60000003u" in edit[2])
    header[2] = header[2].replace("0x60000003u", "0x60000007u")
    assert not packet(None, revised, instructions)


def test_single_constant_packet_is_rewritten_only_after_payload_stores(generator):
    from tools.recomp.disasm import Disassembler

    start = 0x2F1C10
    original = bytes.fromhex(
        "53 a1c0c43000 83c01c 3b05c4c43000 7343 a3c0c43000"
        " c740e4a41e0400 8948e8 c740ec800b1000 c1e104 8d8918d13000"
        " 8b1a 8958f0 8919 8b5a04 8958f4 895904 8b5a08 8958f8 895908"
        " 8b5a0c 8958fc 89590c 5b c3 52 51 e885540000 59 5a eba2"
    )
    native = generator.native_x64_group
    instructions = Disassembler().disassemble_function(original, start, start + len(original))
    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == start)
    assert native.native_queue_packet_edits(None, row, instructions)
    rows = {ins.address: (ins, None) for ins in instructions}
    source = native._SINGLE_CONSTANT_PACKET_SOURCE + "    POP32(esp, ebx);"
    assert native._packet_trailer_sites({start: source}, rows, {start: rows.keys()}, {}) == {0x2F1C62}
    with pytest.raises(ValueError, match="Native single-row constant trailer changed"):
        native._packet_trailer_sites({start: source.replace("= 4;", "= 16;")}, rows, {start: rows.keys()}, {})


@pytest.mark.parametrize("register,accepted", [("eax", True), ("ax", False)])
def test_native_sub_flag_edit_matches_original_width(generator, register, accepted):
    from tools.recomp.disasm import Instruction, Operand
    from tools.recomp.lifter import Lifter

    insn = Instruction(0x1000, 3, "sub", "", "", operands=[
        Operand(type="reg", reg=register), Operand(type="imm", imm=0x20)
    ])
    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    *_, result, publication = lifter.lift_instruction(insn)
    header = "void sub_test(void)\n{\n"
    old = "    " + publication
    before = "    " + result + "\n"
    body = header + before + old + "\n}"
    edits = [
        [len(header), "", generator._NATIVE_MEMORY_SCOPE, header, before],
        [len(header), "", "    extern __declspec(noalias) uint32_t smt9_cmp32_flags(uint32_t, uint32_t);\n",
         header, before],
        [len(header + before), old, generator._NATIVE_SUB32_PUBLICATION, before, "\n}"],
        [len(body), "", "\n#undef g_xbox_mem_offset\n", "\n}", ""],
    ]
    row = {"address": 0x1000, "name": "sub_test", "edits": edits}
    assert generator._reviewed_native_edits(None, row, [insn]) is accepted
    patched = generator.apply_project_edits(body, row)
    assert patched.index("#define g_xbox_mem_offset") < patched.index("smt9_cmp32_flags")
    edits[2][2] = edits[2][2].replace("0x8D4u", "0x8D5u")
    assert not generator._reviewed_native_edits(None, row, [insn])


def test_native_nv2a_access_binds_to_the_edited_block(generator):
    from tools.recomp.disasm import Instruction, Operand

    group = generator.native_x64_group
    original = "    eax = MEM32(esi + 0x44);"
    rewritten = "    eax = nv2a_guest_read32(esi + 0x44);"
    edits = [[0, original, rewritten, "", ""]]
    assert group.nv2a_project_edits(edits)
    assert not group.nv2a_project_edits([[0, original, rewritten.replace("0x44", "0x40"), "", ""]])
    operands = [Operand(type="reg", reg="eax"),
                Operand(type="mem", mem_base="esi", mem_disp=0x44, mem_size=4)]
    rows = {pc: (Instruction(pc, 3, "mov", "", "", operands=operands), None)
            for pc in (0x1000, 0x1010)}
    body = f"loc_00001000: ;\n{original}\nloc_00001010: ;\n{rewritten}"
    assert group._nv2a_accesses({0x1000: body}, rows, {0x1000: set(rows)}) == {0x1010}
    with pytest.raises(ValueError, match="Ambiguous native NV2A access"):
        group._nv2a_accesses({0x1000: body.replace("loc_00001010: ;\n", "")},
                            rows, {0x1000: set(rows)})


def test_native_nv2a_byte_access_matches_the_original_width_and_low_register(generator, monkeypatch, tmp_path):
    from capstone import CS_ARCH_X86, CS_MODE_32, Cs
    from tools.recomp.disasm import Disassembler

    g = generator.native_x64_group
    raw = bytes.fromhex("8a9fd4136000 889fd4136000")
    address = 0x2FA259
    original = ("SET_LO8(ebx, MEM8(edi + 0x6013D4));", "MEM8(edi + 0x6013D4) = LO8(ebx);")
    rewritten = ("SET_LO8(ebx, nv2a_guest_read8(edi + 0x6013D4));",
                 "nv2a_guest_write8(edi + 0x6013D4, LO8(ebx));")
    assert g.nv2a_project_edits([[0, a, b, "", ""] for a, b in zip(original, rewritten)])
    assert not g.nv2a_project_edits([[0, original[0], rewritten[0].replace("read8", "read32"), "", ""]])
    instructions = Disassembler().disassemble_function(raw, address, address + len(raw))
    rows = {ins.address: (ins, None) for ins in instructions}
    body = f"loc_{address:08X}: ;\n" + "\n".join(rewritten)
    assert g._nv2a_accesses({address: body}, rows, {address: set(rows)}) == set(rows)

    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    load, store = decoder.disasm(raw, address)
    mark = lambda pc: [f"fault_{pc:08X} LABEL BYTE"]
    load_lines = g._nv2a_lines(load, mark, 0xFD000000, 0x01000000)
    store_lines = g._nv2a_lines(store, mark, 0xFD000000, 0x01000000)
    assert " mov bl,BYTE PTR [r15+r10]" in load_lines
    restore = g._restore_arithmetic_flags("r11d", "r13")
    assert load_lines[load_lines.index(" call native_nv2a_read8"):-1] == [
        " call native_nv2a_read8", *restore, " mov bl,r10b"]
    assert " mov BYTE PTR [r15+r10],bl" in store_lines
    assert store_lines[store_lines.index(" movzx r13d,bl"):-1] == [
        " movzx r13d,bl", " call native_nv2a_write8", *restore]
    for lines, ins in ((load_lines, load), (store_lines, store)):
        fault = lines.index(mark(ins.address)[0])
        assert lines[fault - len(restore):fault] == restore
        assert " popfq" not in lines
    assert load_lines.index(mark(load.address)[0]) < load_lines.index(" mov bl,BYTE PTR [r15+r10]")
    assert store_lines.index(mark(store.address)[0]) < store_lines.index(" mov BYTE PTR [r15+r10],bl")

    from tools.recomp.translator import FunctionTranslator

    program = raw + b"\xc3"
    function = {"address": address, "start": hex(address), "end": address + len(program), "edits": []}
    functions = {address: function}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", address, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    source = translator.translate_function(address, function)
    for old, new in zip(original, rewritten):
        assert source.count(old) == 1
        source = source.replace(old, new)
    scope = g.generate(batch, tmp_path, address, {address: source})
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "EXTERN nv2a_guest_read8:PROC" in asm and "EXTERN nv2a_guest_write8:PROC" in asm
    assert "EXTERN nv2a_guest_read32:PROC" not in asm
    assert scope["fault_sites"][f"native_access_{load.address:08X}"]["pc"] == hex(load.address)
    assert scope["fault_sites"][f"native_access_{store.address:08X}"]["pc"] == hex(store.address)



def test_native_wbc_accesses_check_the_resolved_device_offset(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    address = 0x2F7177
    program = bytes.fromhex("8b8810041000 898810041000 f7801004100000000100 c3")
    function = {"address": address, "start": hex(address), "end": address + len(program), "edits": []}
    functions = {address: function}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", address, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    source = translator.translate_function(address, function)
    source = source.replace("ecx = MEM32(eax + 0x100410);", "ecx = nv2a_guest_read32(eax + 0x100410);")
    source = source.replace("MEM32(eax + 0x100410) = ecx;", "nv2a_guest_write32(eax + 0x100410, ecx);")
    source = source.replace("(uint32_t)(MEM32(eax + 0x100410))",
                            "(uint32_t)(nv2a_guest_read32(eax + 0x100410))")
    scope = generator.native_x64_group.generate(SimpleNamespace(func_db=functions, translator=translator),
                                                tmp_path, address, {address: source})
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "EXTERN nv2a_pfb_wbc_read:DWORD" in asm
    restore = "\n".join(generator.native_x64_group._restore_arithmetic_flags("r11d", "r13"))
    assert f"nv2a_loaded_{address:08X}:\n{restore}\n mov ecx,r10d" in asm
    assert f"nv2a_loaded_{address + 12:08X}:\n test r10d," in asm
    assert f"nv2a_written_{address + 6:08X}:\n{restore}\n" in asm
    for pc in (address, address + 12):
        assert f" cmp r13d,DWORD PTR [nv2a_pfb_wbc_read]\n je nv2a_wbc_{pc:08X}" in asm
        assert f"nv2a_wbc_{pc:08X}:\n mov r10d,DWORD PTR [nv2a_pfb_wbc_read+4]" in asm
    store = address + 6
    assert f"cmp r13d,DWORD PTR [nv2a_pfb_wbc_read]\n je nv2a_wbc_{store:08X}" in asm
    assert f"nv2a_wbc_{store:08X}:\n mov r13d,ecx\n call native_nv2a_pfb_wbc_write" in asm
    assert "mov DWORD PTR [r15+r10],ecx" in asm and " call native_nv2a_write32" in asm
    write = asm.split("native_nv2a_pfb_wbc_write PROC FRAME", 1)[1].split("native_nv2a_pfb_wbc_write ENDP", 1)[0]
    assert "mov edx,DWORD PTR [nv2a_pfb_wbc_read+8]" in write and "call pfb_write" in write
    assert "stmxcsr" in write and "ldmxcsr" in write and "fxsave" not in write
    for pc in (address, store, address + 12):
        assert scope["fault_sites"][f"native_access_{pc:08X}"]["pc"] == hex(pc)


def test_native_user_dma_keeps_ram_and_other_device_accesses(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    address = 0x2F6CC6
    program = bytes.fromhex("8b4044 897140 894140 c3")
    function = {"address": address, "start": hex(address), "end": address + len(program), "edits": []}
    functions = {address: function}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", address, len(program), 0, len(program), True)])
    translator = FunctionTranslator(program, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    source = translator.translate_function(address, function)
    original = "eax = MEM32(eax + 0x44);"
    assert source.count(original) == 1
    source = source.replace(original, "eax = nv2a_guest_read32(eax + 0x44);")
    for value in ("esi", "eax"):
        original = f"MEM32(ecx + 0x40) = {value};"
        assert source.count(original) == 1
        source = source.replace(original, f"nv2a_guest_write32(ecx + 0x40, {value});")
    scope = generator.native_x64_group.generate(SimpleNamespace(func_db=functions, translator=translator),
                                                tmp_path, address, {address: source})
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "EXTERN g_nv2a:QWORD" in asm
    assert "EXTERN nv2a_user_dma_get:DWORD" in asm
    assert "cmp r13d,DWORD PTR [nv2a_user_dma_get]\n je nv2a_user_get_002F6CC6" in asm
    assert "mov eax,DWORD PTR [r15+r10]" in asm
    assert "call native_nv2a_read32" in asm
    assert scope["fault_sites"]["native_access_002F6CC6"]["pc"] == hex(address)
    user = asm.split("native_nv2a_user_get PROC FRAME", 1)[1].split("native_nv2a_user_get ENDP", 1)[0]
    assert "call user_read" in user
    assert "stmxcsr" in user and "ldmxcsr" in user and "fxsave" not in user
    assert "EXTERN nv2a_user_dma_put:DWORD" in asm
    for pc, value in ((address + 3, "esi"), (address + 6, "eax")):
        assert scope["fault_sites"][f"native_access_{pc:08X}"]["pc"] == hex(pc)
        assert f"mov DWORD PTR [r15+r10],{value}" in asm
        assert f"cmp r13d,DWORD PTR [nv2a_user_dma_put]\n jne nv2a_register_write_{pc:08X}" in asm
        assert f"call native_nv2a_user_put\n test r10d,r10d\n jnz nv2a_written_{pc:08X}" in asm
        assert f"lea r10d,[rcx+64]\nnv2a_register_write_{pc:08X}:\n mov r13d,{value}" in asm
    put = asm.split("native_nv2a_user_put PROC FRAME", 1)[1].split("native_nv2a_user_put ENDP", 1)[0]
    assert "call nv2a_user_put_worker" in put and "fxsave" not in put


@pytest.mark.parametrize("deferred_host_fp", [False, True])
def test_native_apu_batch_restores_guest_x87_and_volatile_simd(generator, deferred_host_fp):
    native = generator.native_x64_group
    thunk = native._device_thunk("probe", "apu_write_vp_sequence", [],
                                 deferred_host_fp=deferred_host_fp, integer_fp_call=True)
    assert thunk[:3] == ["probe PROC FRAME", " sub rsp,296", " .allocstack 296"]
    steps = [" jz probe_call", " fnsave [rsp+80]", " fldcw WORD PTR [rax]",
             " ldmxcsr DWORD PTR [rax+24]", " call apu_write_vp_sequence", " jz probe_restore",
             " ldmxcsr DWORD PTR [rsp+288]", " fnclex", " frstor [rsp+80]"]
    assert [line for line in thunk if line in steps] == steps
    saved = [f" movdqa XMMWORD PTR [rsp+{192 + 16 * n}],xmm{n}" for n in range(6)]
    loaded = [f" movdqa xmm{n},XMMWORD PTR [rsp+{192 + 16 * n}]" for n in range(6)]
    assert [line for line in thunk if "movdqa" in line] == saved + loaded
    assert " cmovz rdx,rax" not in thunk
    assert not any("fxsave" in line or "fxrstor" in line or "native_fill_host_x87" in line for line in thunk)

    if deferred_host_fp:
        cold_entry, _, _, _, _ = native._resident_fp_parts(64)
        load = cold_entry.index(" mov ax,WORD PTR [r13]")
        assert cold_entry[load - 1:load + 3] == [
            " je save_host_fp", " mov ax,WORD PTR [r13]",
            " mov WORD PTR [rsp],ax", " stmxcsr [rsp+24]",
        ]
        assert cold_entry[cold_entry.index("save_host_fp:") + 1] == " fxsave [rsp]"


def test_native_resident_import_uses_first_shared_service_index(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    # One ordinary service precedes the import shared by all three entries.
    start = 0x1000
    raw = bytes.fromhex("ff1504300000 90 ff1500300000 c3")
    functions = {pc: {"address": pc, "name": f"sub_{pc:08X}", "start": hex(pc),
                      "end": start + len(raw), "edits": []} for pc in (start, start + 6, start + 7)}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    imports = {0x3000: "KfLowerIrql", 0x3004: "NtClose"}
    decoded = native.discover(batch, functions.keys(), functions, kernel_imports=imports)
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in decoded}
    native.generate(batch, tmp_path, functions.keys(), bodies, decoded=decoded, kernel_imports=imports)
    table = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert "#define NATIVE_GROUP_SERVICE_CALL_COUNT 4u" in table
    assert "#define NATIVE_GROUP_SHARED_IMPORT(index) ((index) == 1u)" in table


def test_native_import_reloads_only_live_eax_after_kernel_call(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    call = bytes.fromhex("ff1500300000")
    # Register, zero idiom, immediate, faultable load, partial write, identity,
    # flag consumer and an arithmetic use of the returned register.
    samples = ("8bc7", "33c0 40", "b805400080", "8b00", "66b83800", "8bc0", "7201 90", "83c001")
    raw = bytearray.fromhex("d9e8 ddd8")
    targets = []
    for sample in samples:
        raw.extend(call)
        targets.append(start + len(raw))
        raw.extend(bytes.fromhex(sample))
    raw = bytes(raw) + b"\xc3"
    row = {"address": start, "start": hex(start), "end": start + len(raw),
           "name": "sub_00001000", "edits": []}
    functions = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    imports = {0x3000: "KeQuerySystemTime"}
    decoded = native.discover(batch, start, functions, kernel_imports=imports)
    body = generator.lower_exception_continuation(
        generator._recipe_body(translator.translate_function(start, row), row))
    native.generate(batch, tmp_path, [start], {start: body}, decoded=decoded, kernel_imports=imports)
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    resume = asm.split("\ncontinue_import:\n", 1)[1].split("\nload_import_sse::\n", 1)[0]
    assert "mov eax,[r10+0]" not in resume
    entry = asm.split("\nenter_registers:\n", 1)[1].split("jmp r13", 1)[0]
    assert "mov eax,[r10+0]" in entry
    for index, target in enumerate(targets):
        label = f"guest_{target:08X}"
        prefix = asm.split(label + ":", 1)[0].rsplit(" lea r11,", 1)[1]
        if index < 3:
            assert prefix.startswith(label + "\n")
        else:
            assert prefix.startswith(f"import_eax_{target:08X}\n")
            assert f"import_eax_{target:08X}:\n mov eax,[r10]\n" in prefix


@pytest.mark.parametrize("service", [
    "KfRaiseIrql", "KfLowerIrql", "RtlEnterCriticalSection",
    "RtlLeaveCriticalSection", "KeQuerySystemTime",
])
def test_native_import_uses_the_exact_resident_return(generator, monkeypatch, tmp_path, service):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("d9e8 ddd8 ff1500300000 7208 ff1504300000 eb03 0f57c0 75fb c3")
    row = {"address": start, "start": hex(start), "end": start + len(raw),
           "name": "sub_00001000", "edits": []}
    functions = {start: row}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    imports = {0x3000: service, 0x3004: "NtClose"}
    decoded = native.discover(batch, start, functions, kernel_imports=imports)
    body = generator.lower_exception_continuation(
        generator._recipe_body(translator.translate_function(start, row), row))
    native.generate(batch, tmp_path, [start], {start: body}, decoded=decoded, kernel_imports=imports)
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    table = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert "#define NATIVE_GROUP_RESIDENT_IMPORTS 1" in table
    assert "#define NATIVE_GROUP_SHARED_IMPORT(index) (0)" in table
    resident, ordinary = asm.split("guest_00001004:", 1)[1].split("guest_0000100A:", 1)
    assert "mov [r14+48],r11d" in resident
    assert "lea r11,guest_0000100A" in resident
    assert "lea r11,guest_00001012" not in ordinary.split("guest_00001012:", 1)[0]
    # JB consumes the guest carry. The two outgoing edges first need the
    # parked image at the ordinary service and at XORPS respectively.
    assert "#define NATIVE_GROUP_IMPORT_SSE_AT " in table
    assert "call load_import_sse" not in ordinary.split("guest_0000100C:", 1)[0]
    for pc in ("0000100C", "00001014"):
        edge = ordinary.split(f"guest_{pc}:", 1)[1].split("guest_", 1)[0]
        assert f"jrcxz sse_live_{pc}\n push rax\n call load_import_sse\n pop rax\nsse_live_{pc}:\n pop rcx" in edge
    assert "sse_live_00001017:" not in asm
    assert "test r11,r11\n jnz continue_import" in asm
    prologue = asm.split("native_run_group PROC FRAME", 1)[1].split(" .endprolog", 1)[0]
    callback, reset = asm.split("\ncontinue_import:\n", 1)[1].split("\nimport_reset_host:\n", 1)
    reset = reset.split(" jmp save_host_fp", 1)[0]
    # No instruction may overwrite the saved flags before the host check.
    publication = asm.split("\npublish_stacked_flags:\n", 1)[1].split(" jnz continue_import", 1)[0]
    resident_tail = publication.split(" pop r10\n mov [r14+28],r10d\n", 1)[1]
    assert "r10" not in resident_tail and " call " not in resident_tail
    assert "pushfq" not in callback
    assert (" mov r13,[rsp+512]\n xor r10,r13\n test r10,NOT 08D5h\n"
            " jz import_host_ready\n push r13\n popfq\nimport_host_ready:\n") in callback
    assert callback.index("mov QWORD PTR [r14+56],0") < callback.index("call smt9_native_continue_import")
    assert "mov r13,r11\n mov rcx,r14\n call smt9_native_continue_import" in callback
    assert "mov r15,rax\n mov [r14+56],rsp" in callback
    assert "je import_reset_host" in callback
    resume, reload = callback.split("\nload_import_sse::\n", 1)
    assert "stmxcsr" not in resume
    assert (" mov rax,[r14+56]\n mov rcx,[rax+464]\n mov cx,WORD PTR [rcx]\n"
            " mov WORD PTR [rax],cx\n stmxcsr [rax+24]\n") in reload
    assert reload.index("stmxcsr") < reload.index("ldmxcsr")
    # A slow poll can need the Windows image before the next guest FP operation.
    for name in ("native_scan_waiter_read_clock", "native_scan_waiter_live_gate",
                 "native_scan_apc_eligible", "native_scan_gpu_wake"):
        thunk = asm.split(f"{name} PROC FRAME", 1)[1].split(f"{name} ENDP", 1)[0]
        assert thunk.index("mov [rsp+40],rcx") < thunk.index("call load_import_sse")
        assert thunk.index("call load_import_sse") < thunk.index("mov rax,[r14+56]")
        assert f"je {name}_sse_live" in thunk
    assert "jmp enter_fp_identity" in resume and "movdqa xmm" not in resume
    assert "ldmxcsr" in reload
    assert "jne import_sse_saved" in resident_tail
    assert "call load_import_sse" in asm.split("\npublish_full_fp:\n", 1)[1].split(" fxsave ", 1)[0]
    restore = asm.split("\nrestore_host_sse:\n", 1)[1].split(" jmp leave_host", 1)[0]
    assert restore.index("ldmxcsr") < restore.index("jnz continue_import") < restore.index("movdqa")
    for lane in range(6, 11):
        offset = 160 + lane * 16
        assert f" movdqa XMMWORD PTR [rsp+{offset}],xmm{lane}" in prologue
        assert f" .savexmm128 xmm{lane},{offset}" in prologue
        assert f" movdqa xmm{lane}, XMMWORD PTR [rsp+{offset}]" in reset
        assert f" movdqa xmm{lane}," not in callback
    for lane in range(6):
        assert f" movdqa xmm{lane}, XMMWORD PTR [r14+64+{160 + lane * 16}]" in reload


@pytest.mark.parametrize("saved_xmm8", [False, True])
def test_native_resident_entry_shares_the_host_save(generator, saved_xmm8):
    native = generator.native_x64_group
    save, enter, publish, _, header = native._resident_fp_parts(64, saved_xmm8=saved_xmm8)
    resume = header("r10")
    assert header("r10", "sound_bind") == [resume[0], " je sound_bind", *resume[2:]]
    assert resume == [
        " cmp DWORD PTR [r10+160],0", " je save_host_fp", " mov ax,WORD PTR [r10]",
        " mov WORD PTR [rsp],ax", " stmxcsr [rsp+24]",
    ]
    for lane in range(6, 11):
        slot = f"XMMWORD PTR [rsp+{160 + 16 * lane}]"
        needs_copy = lane != 8 or not saved_xmm8
        assert save.count(f" movdqa {slot}, xmm{lane}") == int(needs_copy)
        assert publish.count(f" movdqa xmm{lane}, {slot}") == int(needs_copy)
    source = f"[rsp+{native._HOST_X87_SOURCE_AT}]"
    assert f" mov {source},r13" in save and f" mov QWORD PTR {source},0" in save
    assert enter[:3] == ["enter_guest:", f" cmp QWORD PTR {source},0", " je enter_saved_fp"]
    assert enter.index("enter_saved_fp:") < enter.index(" jz enter_registers") < enter.index(" fxrstor [r14+64]")


def test_native_apu_pair_keeps_packet_widths_and_fault_flags(generator):
    from tools.recomp.disasm import Disassembler

    group = generator.native_x64_group
    first, last = group._APU_PAIR_WRITES
    head = group._APU_PAIR_ENTRY
    instructions = Disassembler().disassemble_function(group._APU_PAIR_BYTES, head, group._APU_PAIR_BACKEDGE + 2)
    rows = {ins.address: (ins, None) for ins in instructions}
    operations = {first: ("write", (2, 0x20300, "eax", 3)),
                  last: ("write", (4, 0x202FC, "0", 5))}
    assert group._apu_pair_available(rows, operations, {head})
    for read in rows.keys() - {head}:
        with pytest.raises(ValueError, match="entry points changed"):
            group._apu_pair_available(rows, operations, {read})
    other = operations.copy()
    other[last] = ("write", (4, 0x202FC, "0", 4))
    with pytest.raises(ValueError, match="two-batch APU submission changed"):
        group._apu_pair_available(rows, other, set())
    first_submit = group._apu_lines(rows[first][0], None, operations[first], True)
    second_submit = group._apu_lines(rows[last][0], None, operations[last], True)
    assert " call native_apu_record_batch" in first_submit and " mov r13d,3" not in first_submit
    assert " call native_apu_reuse_batch" in second_submit and " mov r13d,5" not in second_submit
    restore = group._restore_arithmetic_flags("r11d", "r10")
    assert first_submit[first_submit.index(" call native_apu_record_batch") + 1:] == restore
    assert restore[0] == " mov r10,rax" and restore[-1] == " mov rax,r10"
    deferred = group._apu_lines(rows[last][0], None, operations[last], True, defer_flags=True)
    assert deferred[-1] == " call native_apu_reuse_batch"
    assert second_submit == deferred + restore


def test_native_apu_select_keeps_the_original_six_writes(generator):
    from tools.recomp.disasm import Disassembler

    group = generator.native_x64_group
    head, end = group._APU_LOOP_ENTRY, group._APU_LOOP_BACKEDGE + 2
    rows = {ins.address: (ins, None) for ins in
            Disassembler().disassemble_function(group._APU_LOOP_BYTES, head, end)}
    commit = group._APU_LOOP_COMMIT
    operations = {commit: ("write", (5, 0x202FC, "0", 6))}
    assert group._apu_loop_available(rows, operations, {head})
    packed = group._apu_volume_argument_slots(commit)
    assert packed == {0: 0, 2: 1, 3: 2, 4: 3}
    commit_lines = group._apu_lines(rows[commit][0], None, operations[commit], loop=True, packed=packed)
    assert " call native_apu_loop_batch" in commit_lines
    assert " mov r13d,6" not in commit_lines
    assert not any(line.startswith(" mov DWORD PTR [rsp") for line in commit_lines)
    for site in rows.keys() - {head}:
        with pytest.raises(ValueError, match="entry points changed"):
            group._apu_loop_available(rows, operations, {site})


@pytest.mark.parametrize("loop", [False, True])
def test_native_fixed_volume_calls_keep_x87_live_and_restore_volatile_lanes(generator, loop):
    group = generator.native_x64_group
    args = [" mov rcx,[g_apu_state]", " mov rdx,r10"]
    lines = list(group._apu_volume_thunks(group._device_thunk, args, loop))
    methods = ["routing", "format"] + (["select"] if loop else [])
    assert [line for line in lines if line.startswith(" call ")] == [
        f" call apu_write_generated_volume_{method}" for method in methods]
    assert not any(line.startswith(" f") for line in lines)
    for name, method in zip(("record", "reuse", "loop"), methods):
        label = f"native_apu_{name}_batch"
        start = lines.index(f"{label} PROC FRAME")
        call = lines.index(f" call apu_write_generated_volume_{method}")
        end = lines.index(f"{label} ENDP")
        before, after = lines[start:call], lines[call + 1:end]
        assert before[-2:] == args
        assert f" jz {label}_call" in before and f" jz {label}_restore" in after
        assert " stmxcsr [rsp+176]" in before and " ldmxcsr [rsp+176]" in after
        for i in range(6):
            slot = f"XMMWORD PTR [rsp+{80 + 16*i}]"
            assert f" movdqa {slot},xmm{i}" in before
            assert f" movdqa xmm{i},{slot}" in after
        for reg, slot in (("r8", 56), ("r9", 64), ("r11", 72)):
            assert f" mov [rsp+{slot}],{reg}" in before
            assert f" mov {reg},[rsp+{slot}]" in after


@pytest.mark.parametrize("function", [0x2A7946, 0x2A7A07])
def test_native_apu_batch_preserves_accepted_reads_registers_and_writes(generator, function):
    group = generator.native_x64_group
    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(item for item in recipe["functions"] if item["address"] == function)
    assert group.apu_project_edits(row["edits"])
    assert generator._reviewed_native_edits(None, row)
    read = next(edit for edit in row["edits"] if "apu_read_adapter" in edit[2])
    original = read[2]
    read[2] = original.replace("0x20010u", "0x20014u")
    assert not group.apu_project_edits(row["edits"])
    read[2] = original
    sequence = next(edit for edit in row["edits"] if "volume_a" in edit[2])
    original = sequence[2]
    sequence[2] = original.replace("{0x20360u, volume_a}", "{0x20360u, volume_b}")
    assert not group.apu_project_edits(row["edits"])
    sequence[2] = original.replace(" * 4 + -", " * 4 + -1", 1)
    assert not group.apu_project_edits(row["edits"])
    sequence[2] = original.replace("{0x202FCu, 0}", "{0x202FCu, 1}")
    assert not group.apu_project_edits(row["edits"])
    reg = "eax" if function == 0x2A7946 else "edx"
    sequence[2] = original.replace("const uint32_t volume_a = ", f"{reg} = ").replace(
        "const uint32_t volume_b = ", f"const uint32_t volume_a = {reg};\n        const uint32_t volume_b = ")
    assert not group.apu_project_edits(row["edits"])


def test_native_resident_import_crosses_integer_fifo_until_guest_sse(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    raw = bytes.fromhex("d9e8 ddd8 ff1500300000 8b15100082fe 0f57c0 c3")
    row = {"address": start, "start": hex(start), "end": start + len(raw),
           "name": "sub_00001000", "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, {start: row}, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db={start: row}, translator=translator)
    group = generator.native_x64_group
    imports = {0x3000: "KfRaiseIrql"}
    decoded = group.discover(batch, start, batch.func_db, kernel_imports=imports)
    body = generator.lower_exception_continuation(
        generator._recipe_body(translator.translate_function(start, row), row))
    group.generate(batch, tmp_path, [start], {start: body}, decoded=decoded, kernel_imports=imports)
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    fifo, vector = asm.split("guest_0000100A:", 1)[1].split("guest_00001010:", 1)
    assert "mcpx_apu_vp_free_bytes" in fifo and "call native_apu_read" in fifo
    assert "call load_import_sse" not in fifo
    assert vector.index("call load_import_sse") < vector.index("\n xorps xmm0, xmm0")
    observed = asm.split("native_apu_read PROC FRAME", 1)[1].split("native_apu_read ENDP", 1)[0]
    assert observed.index("call load_import_sse") < observed.index("fxsave") < observed.index("call apu_read_adapter")


def test_native_volume_calls_leave_parked_lanes_in_the_frame(generator):
    from functools import partial

    group = generator.native_x64_group
    args = [" mov rcx,[g_apu_state]", " mov rdx,r10"]
    parked = "[r14+NATIVE_GROUP_IMPORT_SSE_AT]"
    device = partial(group._device_thunk, parked_import=parked, deferred_host_fp=True)
    asm = "\n".join(group._apu_volume_thunks(device, args, True))
    for name, method in (("record", "routing"), ("reuse", "format"), ("loop", "select")):
        label = f"native_apu_{name}_batch"
        body = asm.split(f"{label} PROC FRAME", 1)[1].split(f"{label} ENDP", 1)[0]
        before, after = body.split(f" call apu_write_generated_volume_{method}")
        assert "load_import_sse" not in body
        assert before.index("stmxcsr") < before.index(f"cmp DWORD PTR {parked},0") < before.index(
            f"jne {label}_call") < before.index("movdqa") < before.index("ldmxcsr [rax+24]")
        assert after.index("ldmxcsr") < after.index(f"cmp DWORD PTR {parked},0") < after.index(
            f"jne {label}_restore") < after.index("movdqa")
    general = "\n".join(device("native_apu_write_batch", "apu_write_generated_vp_sequence",
                               [*args, " mov r8d,r13d"], integer_fp_call=True))
    assert general.index("call load_import_sse") < general.index("fnsave") < general.index("fldcw")


def test_native_apu_fifo_reads_route_the_original_dword_moves(generator):
    import os
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32
    from tools.recomp.disasm import Disassembler

    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(ROOT / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip("requires local runtime/native_game.xbe or NINE_TEST_GAME_IMAGE")
    generator.config.configure_from_xbe(str(image))
    sites = (
        0x2A589D, 0x2A58D7, 0x2A5AA0, 0x2A67B1, 0x2A6EDC, 0x2A7017,
        0x2A70BD, 0x2A7230, 0x2A73B2, 0x2A752B, 0x2A7601, 0x2A76C1,
        0x2A7851, 0x2A7989, 0x2A7A36, 0x2A7AF0, 0x2A7C80, 0x2A7EAB,
        0x2A7F93, 0x2A8016, 0x2A80C8, 0x2A828E, 0x2A8361, 0x2A8444,
        0x2A8C58, 0x2A9226, 0x2A92D9, 0x2A96E0, 0x2AACA2, 0x2AC1DC,
        0x2AC309, 0x2AC338, 0x2ACC57, 0x2ACCBB,
    )
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    disassembler = Disassembler()
    rows = {}
    with image.open("rb") as stream:
        for pc in sites:
            stream.seek(generator.config.va_to_file_offset(pc))
            instruction = next(decoder.disasm(stream.read(15), pc, count=1))
            lifted, = disassembler.disassemble_function(bytes(instruction.bytes), pc, pc + instruction.size)
            rows[pc] = lifted, instruction
    group = generator.native_x64_group
    lowered = group._apu_fifo_free_reads(rows)
    assert lowered.keys() == rows.keys()
    for pc, (_, instruction) in rows.items():
        register = instruction.reg_name(instruction.operands[0].reg)
        assert lowered[pc] == ("read", (register, 0x20010))
        code = group._apu_lines(instruction, None, lowered[pc])
        observed = f"apu_fifo_read_observed_{pc:08X}"
        ready = f"apu_fifo_read_ready_{pc:08X}"
        assert code[:5] == [
            " mov r11,rcx", " mov rcx,[g_apu_state]", f" jrcxz {observed}",
            " movzx ecx,BYTE PTR [g_dbg]", f" jrcxz {ready}",
        ]
        assert " call native_apu_read" in code[code.index(f"{observed}:"):code.index(f"{ready}:")]
        assert code[code.index(f"{ready}:") + 1:] == [
            " mov rcx,r11", f" mov {register},DWORD PTR [mcpx_apu_vp_free_bytes]",
            f"apu_fifo_read_done_{pc:08X}:",
        ]


@pytest.mark.parametrize("encoding", [
    "a0100082fe",        # Byte-width read
    "a3100082fe",        # Store
    "648b05100082fe",    # Guest FS-relative address
    "8b80100082fe",      # Indexed from a live register
    "a1140082fe",        # Another voice register
])
def test_native_apu_fifo_reads_leave_other_mmio_operations_to_their_existing_routes(generator, encoding):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32
    from tools.recomp.disasm import Disassembler

    code = bytes.fromhex(encoding)
    pc = 0x1000
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    row, = decoder.disasm(code, pc)
    instruction, = Disassembler().disassemble_function(code, pc, pc + len(code))
    assert not generator.native_x64_group._apu_fifo_free_reads({pc: (instruction, row)})


def test_native_input_sge_keeps_each_register_access_separate(generator):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32
    from tools.recomp.disasm import Disassembler
    import os

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    start = 0x2AAC68
    row = next(item for item in recipe["functions"] if item["address"] == start)
    original = local_function_source(generator, row)
    edited = generator.apply_project_edits(original, row)
    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(ROOT / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip('requires local runtime/native_game.xbe or NINE_TEST_GAME_IMAGE')
    pc_offset = generator.config.va_to_file_offset(start)
    end = 0x2AACD5
    with image.open("rb") as game:
        game.seek(pc_offset)
        game_bytes = game.read(end - start)
    lifted = Disassembler().disassemble_function(game_bytes, start, end)
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    physical = {ins.address: ins for ins in decoder.disasm(game_bytes, start)}
    rows = {ins.address: (ins, physical[ins.address]) for ins in lifted}
    group = generator.native_x64_group
    lowered, slots, volume_regions = group._apu_voice_operations(
        {start: edited}, rows, {start: set(rows)}, {}, {}, {start: row["edits"]},
    )
    assert lowered == {
        0x2AACA2: ("read", ("eax", 0x20010)),
        0x2AACAF: ("write", (0, 0x20804, "edi", 1)),
        0x2AACB8: ("write", (0, 0x20808, "esi", 1)),
    }
    assert slots == 1 and not volume_regions
    assert generator._reviewed_native_edits(None, row)
    assert lowered.keys().isdisjoint([0x2AACB5, 0x2AACBE, 0x2AACC3, 0x2AACCC])
    for pc, instruction in lowered.items():
        code = group._apu_lines(rows[pc][1], None, instruction)
        assert code.count(" pushfq") == code.count(" pop r11") == 1
        if instruction[0] == "write":
            assert " mov r13d,1" in code and " call native_apu_write_batch" in code
            assert code[code.index(" call native_apu_write_batch") + 1:] == group._restore_arithmetic_flags(
                "r11d", "r10")
        else:
            assert code.count(" push r11") == code.count(" popfq") == 1
            assert " call native_apu_read" in code
            assert " mov eax,DWORD PTR [mcpx_apu_vp_free_bytes]" in code



def test_native_leaf_erases_only_an_empty_continuation(generator):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(row for row in recipe["functions"] if row["address"] == 0x2190DB)
    decoder = Disassembler()

    def decoded(code):
        return decoder.disassemble_function(bytes.fromhex(code), 0x2190DB, 0x2190E1)

    assert generator._native_empty_frame_edits(None, row, decoded("a1c8fe6d00c3"))
    assert not generator._native_empty_frame_edits(None, row, decoded("e800000000c3"))
    row["edits"][0][1] = row["edits"][0][1].replace("case 0:", "case 1:")
    assert not generator._native_empty_frame_edits(None, row, decoded("a1c8fe6d00c3"))


def test_native_windows_cache_requires_the_accepted_project_edit(generator):
    group = generator.native_x64_group
    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(row for row in recipe["functions"] if row["address"] == 0x219920)
    assert group.windows_cache_project_edits(row)
    change = next(edit for edit in row["edits"] if "MEM32(ebp + -4) = 5;" in edit[2])
    change[2] = change[2].replace("= 5;", "= 6;")
    assert not group.windows_cache_project_edits(row)
    with pytest.raises(ValueError, match="Windows cache instructions changed"):
        group._windows_cache_code(bytes(261))


def test_native_debug_service_cannot_consume_a_separate_breakpoint_entry(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.translator import FunctionTranslator

    group = generator.native_x64_group
    decoder = Disassembler()
    batch = SimpleNamespace(translator=FunctionTranslator)
    body = {0x1000: "recomp_debug_service(eax, ecx); /* int 0x2d */"}

    def lookup(code):
        data = bytes.fromhex(code)
        decoded = decoder.disassemble_function(data, 0x1000, 0x1000 + len(data))
        return {ins.address: (ins, None) for ins in decoded}

    rows = lookup("cd2dcc90c3")
    assert group._debug_services(batch, body, rows, {0x1000: set(rows)}, {}) == ({0x1000}, {0x1002})
    rows = lookup("eb02cd2dcc90c3")
    with pytest.raises(ValueError, match="Native debug service changed"):
        group._debug_services(batch, body, rows, {0x1000: set(rows)}, {})



def test_native_release_guard_skips_only_the_proved_assertion_byte(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.translator import FunctionTranslator

    raw = bytes.fromhex("7401ccc3")
    instructions = Disassembler().disassemble_function(raw, 0x1000, 0x1000 + len(raw))
    rows = {ins.address: (ins, None) for ins in instructions}
    scopes = {0x1000: set(rows)}
    body = "loc_00001002: ;\n    /* int3: debug-trap slide byte, stepped over */"
    batch = SimpleNamespace(translator=FunctionTranslator)
    g = generator.native_x64_group
    assert g._debug_services(batch, {0x1000: body}, rows, scopes, {}) == (set(), {0x1002})
    assert g._debug_services(batch, {0x1000: body}, rows, scopes, {0x1200: (0x1002,)}) == (set(), set())
    assert g._debug_services(batch, {0x1000: "removed"}, rows, scopes, {}) == (set(), set())


def test_native_high_byte_moves_restore_the_scratch_before_a_faultable_write(generator):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32

    cs = Cs(CS_ARCH_X86, CS_MODE_32)
    cs.detail = True
    g = generator.native_x64_group
    load, store = cs.disasm(bytes.fromhex("8a7901886105"), 0x2A70ED)
    for ins, high, pos, low, tmp in [(load, "bh", 0, "al", "eax"), (store, "ah", 1, "cl", "ecx")]:
        assert g._high_byte_memory_operand(ins) == (high, {"ah": "eax", "bh": "ebx"}[high], pos)
        lines = g._high_byte_move_lines(ins, high, pos)
        label = f"native_access_{ins.address:08X} LABEL BYTE"
        transfer = f" mov {high},{low}" if pos == 0 else f" mov {low},{high}"
        exchange = f" xchg {tmp},r13d"
        assert lines.count(exchange) == 2 and transfer in lines
        assert lines.index(label) < lines.index(exchange) if pos == 0 else lines.index(transfer) < lines.index(label)



def test_native_compare_zero_requires_the_original_zero_operand(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import Lifter

    decoder = Disassembler()
    zero, = decoder.disassemble_function(bytes.fromhex("803800"), 0x1000, 0x1003)
    nonzero, = decoder.disassemble_function(bytes.fromhex("803807"), 0x1000, 0x1003)
    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    setup, operands, carry, publication = lifter.lift_instruction(zero)
    header = "void sub_test(void)\n{\n"
    prior = "\n".join("    " + statement for statement in (setup, operands, carry)) + "\n    "
    after = "\n}"
    declaration = "    extern __declspec(noalias) uint32_t smt9_cmp8_zero_flags(uint32_t);\n"
    replacement = "g_eflags = (g_eflags & ~0x8D5u) | (smt9_cmp8_zero_flags(_fa) & 0x8D5u);"
    edits = [[len(header), "", declaration, header, prior],
             [len(header + prior), publication, replacement, prior, after]]
    row = {"address": 0x1000, "name": "sub_test", "edits": edits}
    assert generator._reviewed_native_edits(None, row, [zero])
    assert not generator._reviewed_native_edits(None, row, [nonzero])
    assert replacement in generator.apply_project_edits(header + prior + publication + after, row)


def test_native_memory_scope_can_wrap_an_existing_entry_trace(generator):
    name, address = "sub_test", 0x1000
    header = f"void {name}(void)\n{{\n"
    trace = f'    RECOMP_TRACE_ENTER("{name}", 0x{address:08X});\n'
    original = header + trace + "    return;\n}"
    edits = [
        [len(header), trace, generator._NATIVE_MEMORY_SCOPE + trace, header, "    return;"],
        [len(original) - 1, "}", "}\n#undef g_xbox_mem_offset\n", "    return;\n", ""],
    ]
    row = {"address": address, "name": name, "edits": edits}
    assert generator._reviewed_native_edits(None, row, [])
    assert generator.apply_project_edits(original, row).endswith(edits[1][2])
    edits[0][2] = edits[0][2].replace(trace, trace.replace("00001000", "00002000"))
    assert not generator._reviewed_native_edits(None, row, [])


@pytest.mark.parametrize("address,edit_no,start,raw,changed", [
    (0x17B90, 3, 0x17C1A, "c1e1068bd1c1e9028bfdf3a58bca83e103f3a4",
     "c1e1018bd1c1e9028bfdf3a58bca83e103f3a4"),
    (0x17B90, 3, 0x17C1A, "c1e1068bd1c1e9028bfdf3a58bca83e103f3a4",
     "c1e1068bd1c1e9028bfdf3a58bca83e103f3a4ebfc"),
    (0x17B90, 4, 0x17C4E, "8d77c0b910000000f3a5", "8d77c4b910000000f3a5"),
    (0x17CC0, 0, 0x17CF2, "b9100000008d742410f3a5", "b90f0000008d742410f3a5"),
    (0x12335, 1, 0x12335, "014114", "015114"),
    (0x12335, 2, 0x1240C, "ff45fc", "ff4dfc"),
    (0x12335, 3, 0x1240C, "ff45fc8b45fc", "ff45fc8b45f8"),
    (0x12335, 3, 0x1240C, "ff45fc8b45fc", "ff45fc8b45fcebfb"),
    (0x12335, 9, 0x12472, "ff45f88b4df8", "ff4df88b4df8"),
    (0x12335, 12, 0x124EC, "83674400", "83674401"),
    (0x12335, 5, 0x1244C, "037d0c", "037d10"),
    (0x12C1B, 1, 0x12CB0, "ff4d0c", "66ff4d0c"),
    (0x14E3C7, 47, 0x14E71B, "2108", "2110"),
    (0x240AB4, 23, 0x240BEB, "fe45b5", "66ff45b5"),
    (0x12A16, 0, 0x12A55, "0306", "0307"),
    (0x1485F0, 0, 0x1485F5, "03442404", "03442408"),
    (0x1488C7, 0, 0x148918, "ff4d08", "ff4508"),
    (0x14BA01, 0, 0x14BA21, "8365fc00", "8365fc01"),
    (0x14BA01, 1, 0x14BA31, "834dfcff", "834dfcfe"),
    (0x14B672, 2, 0x14B695, "83656c00", "83656c01"),
    (0xEE5E0, 2, 0xEE60A, "830df0da540001", "830df0da540002"),
    (0x14E3C7, 28, 0x14E5F5, "832000", "832001"),
    (0x14B672, 12, 0x14B899, "09456c", "095d6c"),
    (0x14C632, 0, 0x14C6A8, "838c06601c0000ff", "838c06601c0000fe"),
    (0x14C632, 1, 0x14C6B6, "80a406441a000000", "80a406451a000000"),
    (0x14E162, 1, 0x14E175, "05080100008b388d4f0189088a073c73", "050801000013388d4f0189088a073c73"),
    (0x14E162, 12, 0x14E27B, "03c139986c200000", "03c11b986c200000"),
    (0x1668F9, 0, 0x166906, "66832000", "832000"),
    (0x185B5C, 3, 0x185BD6, "ff83101d0000", "ff8b101d0000"),
    (0x185B5C, 27, 0x185DFB, "2975f0", "297df0"),
    (0x1866FB, 1, 0x1867D7, "81450890000000", "81450891000000"),
    (0x1866FB, 2, 0x186815, "66832000", "66832001"),
    (0x1B9070, 1, 0x1B909E, "834dfcff", "834dfcfe"),
    (0xF69D0, 0, 0xF69F7, "8305e41f550006", "8305e41f550007"),
    (0xFBD00, 1, 0xFBDF3, "8386f000000003", "838ef000000003"),
    (0x1487F1, 4, 0x1488B4, "83a00814000000", "83a00814000001"),
    (0x185B5C, 1, 0x185B66, "83a3101d000000", "83a3101d000001"),
    (0x187E58, 0, 0x187EF3, "8364241000", "8364241400"),
    (0x1B7AF2, 0, 0x1B7B0B, "8365fc00", "668365fc00"),
    (0x14BA4E, 0, 0x14BA52, "0905ac485500", "090dac485500"),
    (0x16505B, 0, 0x165088, "ff0500e75600", "ff0d00e75600"),
    (0x197370, 0, 0x1974BE, "66ff0500745800", "ff0500745800"),
    (0x1F0FE5, 0, 0x1F1092, "0301", "0302"),
    (0x17750, 3, 0x1785A, "8bf0b910000000f3a5", "8bf0b90f000000f3a5"),
    (0x1DF261, 11, 0x1DF603, "8145e8b4080000", "8145e8b5080000"),
    (0x200926, 0, 0x200934, "2b0590766a00", "2b0594766a00"),
    (0x2A67F9, 0, 0x2A682B, "033d48262c00", "033d4c262c00"),
    (0xEB60B, 1, 0xEB791, "b9fb030000bf90ca5400f3ab", "b9fa030000bf90ca5400f3ab"),
    (0xEB60B, 1, 0xEB791, "b9fb030000bf90ca5400f3ab", "b9fb030000bf90ca5400f3abebf7"),
    (0x15033A, 0, 0x150356, "8dbdfafefffff3ab", "8dbdf6fdfffff3ab"),
    (0x15033A, 1, 0x15036C, "8dbdf6fdfffff3ab", "8dbdf6fdfffff3aa"),
    (0x243A85, 5, 0x243AC0, "ff0e", "ff06"),
    (0x243A85, 7, 0x243ADC, "ff4604", "ff4608"),
    (0x239FDB, 0, 0x239FDF, "85c07d02f7d8c3", "85c07c02f7d8c3"),
    (0x237E50, 0, 0x237E70, "8b01bafffefe7e03d083f0ff33c283c104a90001018174e88b41fc",
     "8b01bafffefe7e03d083f0ff33c283c104a90001018174ea8b41fc"),
    (0x237E50, 1, 0x237E70, "8b01bafffefe7e03d083f0ff33c283c104a90001018174e88b41fc",
     "8b01bafffefe7e03d083f0ff33c283c104a90001018174e88b41f8"),
    (0x237EB5, 0, 0x237EC1, "8a1183c10184d2", "8a1183c10284d2"),
    (0x237EB5, 1, 0x237ECA, "881783c701f7c103000000", "881783c701f7c107000000"),
    (0x237EB5, 2, 0x237EDE, "bafffefe7e8b0103d083f0ff33c28b1183c104a900010181",
     "bafffefe7e8b0103d083f0ff33c28b1683c104a900010181"),
    (0x2399E1, 0, 0x2399F3, "8a084084c9", "8a084084c0"),
    (0x2A67F9, 1, 0x2A6836, "f3ab", "f3aa"),
    (0x18E50, 0, 0x18EAB, "f3a4", "f3a5"),
    (0x1B2497, 0, 0x1B24A7, "830eff", "830efe"),
    (0x216C9B, 0, 0x216E6F, "034568", "034558"),
    (0x216C9B, 1, 0x216E72, "117d5c", "017d5c"),
    (0x2A57F7, 0, 0x2A57FD, "8365f400", "8365f401"),
    (0x2A7B31, 2, 0x2A7B43, "66f746120080", "66f746120040"),
    (0x14E3C7, 10, 0x14E472, "f6470804", "f6470880"),
    (0x150647, 6, 0x1506A2, "f6c441", "f6c445"),
    (0x2A916A, 0, 0x2A919A, "0145f4", "014df4"),
    (0x2A916A, 4, 0x2A929B, "01470c", "014710"),
    (0x23AAAF, 2, 0x23AACB, "6625f07f663df07f", "6625f07f663df07febfa"),
    (0x2A6F2D, 3, 0x2A6F43, "66250180663d0180", "66250080663d0180"),
    (0x2F0F40, 3, 0x2F0FAE, "015c2410", "015c2414"),
    (0x2FCAF0, 6, 0x2FCBEE, "034218", "03421c"),
    (0x2FCAF0, 8, 0x2FCBF9, "83c10883c104", "83c10883d104"),
    (0x148C8C, 0, 0x148C94, "802100", "802101"),
    (0x148EB6, 0, 0x148ED7, "83800801000002", "83800801000003"),
    (0x1493EA, 0, 0x14941C, "03900c010000", "039008010000"),
    (0x14A1ED, 0, 0x14A21A, "83a0f06f000000", "83a0f46f000000"),
    (0x185F84, 1, 0x185FB4, "66838c3058020000ff", "66838c3058020000fe"),
    (0x1DE0EA, 0, 0x1DE120, "830c85e89a6a00ff", "830c85ec9a6a00ff"),
    (0x148EB6, 3, 0x148F40, "019008010000", "018808010000"),
    (0x1493EA, 1, 0x149424, "2b11", "2b10"),
    (0x14A87C, 1, 0x14A8DB, "2b32", "2b31"),
    (0x16C234, 5, 0x16C3D9, "ff45f48b45f4", "ff45f48b45f0"),
    (0x14E32F, (0, 3), 0x14E35B, "8a063cff", "8a063cfe"),
])
def test_native_arithmetic_equivalences_require_the_original_operands_and_flow(
    generator, address, edit_no, start, raw, changed
):
    from tools.recomp.disasm import Disassembler

    decoder = Disassembler()
    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(r for r in recipe["functions"] if r["address"] == address)
    edits = edit_no if isinstance(edit_no, tuple) else (edit_no,)
    candidate = {**row, "edits": [row["edits"][index] for index in edits]}

    for encoding, expected in ((raw, True), (changed, False)):
        code = bytes.fromhex(encoding)
        insns = decoder.disassemble_function(code, start, start + len(code))
        assert generator._reviewed_native_edits(None, candidate, insns) is expected


@pytest.mark.parametrize("address, edit_numbers, add_line_tail, raw, changed", [
    (0x148C8C, (0, 1), False, "802100", "802101"),
    (0x14A1ED, (0,), True, "83a0f06f000000", "83a0f46f000000"),
    (0x185F84, (1,), False, "66838c3058020000ff", "66838c3058020000fe"),
])
def test_native_rewritten_memory_logic_keeps_the_previous_auxiliary_flag(
    generator, address, edit_numbers, add_line_tail, raw, changed
):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(r for r in recipe["functions"] if r["address"] == address)
    edits = [row["edits"][i] for i in edit_numbers]
    body = "\n".join(edit[2] for edit in edits)
    if add_line_tail:
        body += edits[-1][4].splitlines()[0]
    decoder = Disassembler()
    for encoding, expected in ((raw, [address]), (changed, [])):
        code = bytes.fromhex(encoding)
        instruction, = decoder.disassemble_function(code, address, address + len(code))
        assert list(generator.native_x64_group._rewritten_logical_af_sites(
            {address: (instruction, None)}, {address: body}, {address: {address}}
        )) == expected


def test_native_record_shortcut_requires_the_authored_guard_and_original_scan(generator):
    from tools.recomp.disasm import Disassembler

    entry = 0xED950
    raw = bytes.fromhex(
        "568bb1b4000000578b7c240cb8010000008d96880000008b0a85c9"
        "74103bcf74134081c28800000083f8647cea5f33c05ec2040069c0"
        "880000005f03c65ec20400"
    )
    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == entry)
    decoder = Disassembler()

    def decode(code):
        return decoder.disassemble_function(code, entry, entry + len(code))

    assert generator._reviewed_native_edits(None, row, decode(raw))
    changed_branch = raw.replace(bytes.fromhex("83f8647cea"), bytes.fromhex("83f8637cea"))
    assert changed_branch != raw
    assert not generator._reviewed_native_edits(None, row, decode(changed_branch))
    edit = row["edits"][0]
    altered = [*edit[:2], edit[2].replace("0x000EF9D7u", "0x000EF9D8u"), *edit[3:]]
    assert not generator._reviewed_native_edits(None, {**row,"edits":[altered]}, decode(raw))



def test_native_block_register_projection_checks_the_scope_and_preserves_real_moves(generator):
    label = "loc_00240E2A: ;\n"
    declaration = "    uint32_t _block_00240E2A_eax = eax;\n"
    move = "    ebx = _block_00240E2A_eax;\n"
    copy = "    eax = _block_00240E2A_eax;\n"
    body = label + declaration + move + copy

    assert generator._native_block_registers(body)
    assert generator._remove_native_block_aliases(body) == label + "    ebx = eax;\n"
    assert not generator._native_block_registers(body.replace(copy, move))
    assert not generator._native_block_registers(body.replace(move, "    guest_cpu_yield();\n" + move))
    assert not generator._native_block_registers(body.replace(move, "loc_00240E2C: ;\n" + move))


def test_native_adjacent_compare_accepts_only_the_same_original_zero_producer(generator):
    from tools.recomp.disasm import Disassembler

    entry = 0x240B09
    raw = bytes.fromhex("33f63bc67442")
    decoder = Disassembler()

    def decode(code):
        return decoder.disassemble_function(code, entry, entry + len(code))

    zero, compare, _ = decode(raw)
    lifter = generator.Lifter()
    lifter.needs_cf = lifter.architectural_flags = True
    setup = lifter.lift_instruction(zero)[:-1] + lifter.lift_instruction(compare)[:2]
    indent = lambda lines: "\n".join("    " + line for line in lines)
    prefix = "loc_00240B09: ;\n" + indent(setup) + "\n"
    old = indent(lifter.lift_instruction(compare)[2:])
    new = "    g_eflags = (g_eflags & ~0x8D5u) | (smt9_cmp32_zero_flags(_fa) & 0x8D5u);"
    original = prefix + old + "\n"
    edits = [[len(prefix), old, new, "", ""]]

    assert generator._native_adjacent_status_edits(original, edits, decode(raw)) == {0}
    captures = indent(lifter.lift_instruction(compare)[:2]) + "\n"
    replaced_input = [[len(prefix) - len(captures), captures + old, new, "", ""]]
    assert not generator._native_adjacent_status_edits(original, replaced_input, decode(raw))
    changed_register = bytes.fromhex("33f33bc67442")
    enters_after_clear = raw + bytes.fromhex("ebfa")
    for wrong in (changed_register, enters_after_clear):
        assert not generator._native_adjacent_status_edits(original, edits, decode(wrong))


@pytest.mark.parametrize("address,start,edit_index,raw,wrong_register", [
    (0x2FCAF0, 0x2FCBAE, 4, "33db3bfb", "33c03bfb"),
    (0x182E0, 0x18454, 3, "33ff3bc7", "33f63bc7"),
])
def test_native_zero_comparison_requires_the_unconditional_register_clear(
    generator, address, start, edit_index, raw, wrong_register
):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(r for r in recipe["functions"] if r["address"] == address)
    edits = row["edits"]
    candidate = {**row, "edits": [edits[0], edits[edit_index], edits[-1]]}
    decoder = Disassembler()
    for encoding, expected in ((raw, True), (wrong_register, False),
                               (raw + "ebfc", False), (raw + "ffe0", False)):
        code = bytes.fromhex(encoding)
        insns = decoder.disassemble_function(code, start, start + len(code))
        assert generator._reviewed_native_edits(None, candidate, insns) is expected


@pytest.mark.parametrize("raw,af_start,af_finish", [
    ("33c0c3", 0, 0),           # The original zero-return leaf preserves AF.
    ("03c333d20bc9c3", 2, 4),   # Carry the ADD's AF through XOR and OR once.
    ("33c003d3c3", None, None), # The following ADD overwrites AF.
])
def test_native_frameless_leaf_preserves_only_live_auxiliary_carry(
        generator, raw, af_start, af_finish, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    start = 0x1000
    code = bytes.fromhex(raw)
    translator = FunctionTranslator(bytes(0x2000), {}, seh_prolog=0, seh_epilog=0)
    instructions = translator.disasm.disassemble_function(code, start, start + len(code))
    rows = {ins.address: (ins, None) for ins in instructions}
    bodies = {start: "void sub_test(void) { }"}
    scopes = {start: set(rows)}
    analyze = generator.native_x64_group._frameless_integer_sites

    expected = lambda offset: set() if offset is None else {start + offset}
    assert analyze(translator, rows, bodies, scopes, {}) == (
        {start}, expected(af_start), expected(af_finish))
    assert analyze(translator, rows, bodies, scopes, {start: {start, 0x2000}}) == (set(), set(), set())

    functions = {start: {"address": start, "start": hex(start), "end": start + len(code),
                         "name": "sub_00001000", "edits": []}}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", start, len(code), 0, len(code), True)])
    translator = FunctionTranslator(code, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    native.generate(batch, tmp_path, start, bodies, decoded=native.discover(batch, start, functions))
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    merge = (" mov r11,rax\n lahf\n mov al,r13b\n and al,010h\n"
             " and ah,0EFh\n or ah,al\n sahf\n mov rax,r11\n")
    assert assembly.count(merge) == int(af_finish is not None)
    if af_finish is not None:
        begin = assembly.index(f"guest_{start + af_start:08X}:")
        end = assembly.index(f"guest_{start + af_finish:08X}:")
        assert begin < assembly.index(" pushfq\n pop r13\n", begin) < assembly.index(merge, end)


@pytest.mark.parametrize("raw,changed,checker", [
    ("d8c1", "d8e1", "_native_x87_register_forwarding"),
    ("d95804d9ee", "d95808d9ee", "_native_x87_constant_stack_pairs"),
    ("d95804d9ee", "d95804d9e8", "_native_x87_constant_stack_pairs"),
])
def test_native_x87_source_rewrites_match_the_actual_opcodes(generator, raw, changed, checker):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import Lifter

    decoder = Disassembler()
    start = 0x1000

    def decode(value):
        code = bytes.fromhex(value)
        return decoder.disassemble_function(code, start, start + len(code))

    instructions = decode(raw)
    lifter = Lifter()
    lifter.architectural_flags = True
    body = "\n".join("    " + line for ins in instructions for line in lifter.lift_instruction(ins))
    verify = getattr(generator, checker)
    assert verify(body, instructions)
    assert not verify(body, decode(changed))


def test_native_sub_flags_can_reuse_an_unmodified_mov_source(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import Lifter

    decoder = Disassembler()
    move, subtract = instructions = decoder.disassemble_function(bytes.fromhex("89f029e8"), 0x1000, 0x1004)
    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    copy = lifter.lift_instruction(move)
    operation = lifter.lift_instruction(subtract)
    old = "\n".join("    " + line for line in copy + operation)
    replacement = "\n".join("    " + line for line in copy + [operation[0], operation[2], operation[3]]) + (
        "\n    _cf = (int)smt9_cmp32_flags(esi, _fb);"
        "\n    g_eflags = (g_eflags & ~0x8D5u) | ((uint32_t)_cf & 0x8D5u);"
        "\n    _cf &= 1;"
    )
    header = "void sub_test(void)\n{\n"
    declaration = "    extern __declspec(noalias) uint32_t smt9_cmp32_flags(uint32_t, uint32_t);\n"
    edits = [[len(header), "", declaration, header, old], [len(header), old, replacement, header, "\n}"]]
    row = {"address": 0x1000, "name": "sub_test", "edits": edits}
    assert generator._reviewed_native_edits(None, row, instructions)
    with_other_entry = decoder.disassemble_function(bytes.fromhex("89f029e8ebfc"), 0x1000, 0x1006)
    assert not generator._reviewed_native_edits(None, row, with_other_entry)
    edits[1][2] = replacement.replace("(esi, _fb)", "(eax, _fb)")
    assert not generator._reviewed_native_edits(None, row, instructions)


@pytest.mark.parametrize("block,register,raw,after,span", [
    (0x150D17, "esi", "8b46686a0050e81ebe1900c3", 0x150D22, False),
    (0x151838, "ebx", "8b43686a0050e8fdb21900c3", 0x151843, True),
])
def test_native_font_class_push_uses_approved_value_at_the_original_site(generator, block, register, raw, after, span):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    before = f"\nloc_{block:08X}: ;\n    eax = MEM32({register} + 0x68);\n"
    tail = "\n    PUSH32(esp, eax);\n"
    resume = f"    PUSH32(esp, 0x{after:08X}u);\n"
    row = [[0, "    PUSH32(esp, 0);", "    PUSH32(esp, 0xA0);", before, tail + resume]]
    if span:
        row[0][1] += tail
        row[0][2] += tail
        row[0][4] = resume

    def replacements(source):
        code = bytes.fromhex(source)
        original = decoder.disassemble_function(code, block, block + len(code))
        return native._font_class_replacements(tuple(native._font_class_edits(row)), original)

    replacement = replacements(raw)[0]
    assert replacement.address == block + 3 and replacement.end_address == block + 5
    assert replacement.operands[0].imm == 0xA0 and replacement.bytes_hex == "68a0000000"
    assert not replacements(raw.replace("6a00", "6a01"))
    row[0][4] = row[0][4].replace(f"{after:08X}", f"{after + 1:08X}")
    assert not replacements(raw)


def test_native_stack_reload_preserves_the_saved_source_and_probe(generator):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == 0x2A51B2)
    probe = "640fb60524000000"
    load = "8b55fc"
    entry = "558bec51894dfc"
    code = entry + probe + load + "b102c9c3"
    decoder = Disassembler()

    def rewrite(hex_code):
        raw = bytes.fromhex(hex_code)
        start = row["address"]
        instructions = decoder.disassemble_function(raw, start, start + len(raw))
        return generator.native_x64_group.native_stack_read_edits(None, row, instructions)

    forwarded, = rewrite(code).values()
    assert (forwarded.address, forwarded.end_address, forwarded.bytes_hex, forwarded.memory_refs) == (
        0x2A51C1, 0x2A51C4, "8bd1", [])
    # Store a different register, overwrite the live source in MOVZX, or
    # enter at the reload before executing either of its predecessors.
    assert not rewrite(code.replace("894dfc", "8945fc"))
    assert not rewrite(code.replace(probe, "640fb60d24000000"))
    assert not rewrite(code.replace(probe, "640fb60528000000"))
    assert not rewrite(code.replace(load, "8b55f8"))
    assert not rewrite(code[:-2] + "ebf8")



@pytest.mark.parametrize("address, start, raw, altered, replacements", [
    (0xF9AA0, 0xF9AB4, "8bc63bc18b3674078b48048b108911c3", "8bc63bc18b3674038b48048b108911c3", [(11, "8bd6")]),
    (0x2218D0, 0x2218D9, "8d450cd80d0c6b34008945f48d45fc8945f0d95df88b45f08b55f4c3",
     "8d450cd80d0c6b34008945f48d45fc8945f0d95df08b45f08b55f4c3", [(21, "90"), (24, "8d550c")]),
    (0x222075, 0x22207E, "8d45fcd80d0c6b34008945e48d45148945e0d95de88b45e08b55e4c3",
     "8d45fcd80d0c6b34008945e48d45148945e0d95de08b45e08b55e4c3", [(21, "90"), (24, "8d55fc")]),
])
def test_native_forwarded_reads_require_the_original_value_on_every_edge(
        generator, address, start, raw, altered, replacements):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == address)
    decoder = Disassembler()

    def find(encoded, pc=start):
        code = bytes.fromhex(encoded)
        instructions = decoder.disassemble_function(code, pc, pc + len(code))
        return generator.native_x64_group.native_forwarded_read_edits(None, row, instructions)

    actual = [[(ins.address - start, ins.bytes_hex) for ins in group] for group in find(raw).values()]
    assert actual == [replacements]
    assert not find(altered)
    assert not find(raw, start + 1)


def test_native_shared_frame_reload_requires_the_complete_proven_window(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    primary, alias = 0x222075, 0x22207e
    recipe = json.loads((ROOT / "config/codegen.json").read_bytes())
    row = next(row for row in recipe["functions"] if row["address"] == primary)
    raw = bytes.fromhex("8d45fcd80d0c6b34008945e48d45148945e0d95de88b45e08b55e4c3")
    decoder = Disassembler()
    original = decoder.disassemble_function(raw, alias, alias + len(raw))
    edits = native.native_forwarded_read_edits(None, row, original)
    replacements = {ins.address: ins for pair in edits.values() for ins in pair}
    assert len(replacements) == 2
    prefix = decoder.disassemble_function(b"\x90" * (alias - primary), primary, alias)
    changed = prefix + [replacements.get(ins.address, ins) for ins in original]
    instructions = {primary: changed, alias: original}
    batch = SimpleNamespace(translator=SimpleNamespace(disasm=decoder, lifter=SimpleNamespace(SEH_EPILOG=0)))
    # The scope merger can keep the same verified lowering for both owners.
    rows, _, _, _, shared, _ = native._decode(batch, dict.fromkeys(instructions, ""), instructions, ())
    for pc, lowered in replacements.items():
        assert rows[pc][0] == lowered and shared[pc] == {primary, alias}

    # An entry at the reload itself would bypass the original stores.
    first_reload = min(replacements)
    short_entry = {primary: changed, first_reload: [ins for ins in original if ins.address >= first_reload]}
    with pytest.raises(ValueError, match="Conflicting native entries at 0x222093"):
        native._decode(batch, dict.fromkeys(short_entry, ""), short_entry, ())


def test_native_shared_switch_preserves_each_owners_resume_record(generator, monkeypatch, tmp_path):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    parent, alias, jump, first, second = 0x1000, 0x1001, 0x1006, 0x100E, 0x1011
    raw = bytes.fromhex("90 83f901 7707 ff248d00300000 c3 31c0 c3 c3")
    table = pack("<2I", first, second)
    functions = {
        pc: {"address": pc, "start": hex(pc), "end": parent + len(raw),
             "name": f"sub_{pc:08X}", "edits": []}
        for pc in (parent, alias)
    }
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(raw), 0, len(raw), True),
        generator.config.Section(".rdata", 0x3000, len(table), len(raw), len(table), False),
    ])
    translator = FunctionTranslator(raw + table, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    for pc in functions:
        translator._recovered_cfg[pc] = {"end": parent + len(raw),
            "instructions": translator.disasm.disassemble_function(raw[pc-parent:], pc, parent + len(raw)),
            "jump_tables": {0x3000: [first, second]}}
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    decoded = {pc: translator.decode_function(pc, row["end"])[0] for pc, row in functions.items()}
    bodies = {pc: translator.translate_function(pc, row) for pc, row in functions.items()}

    scope = native.generate(batch, tmp_path, functions.keys(), bodies, decoded=decoded)
    assert scope["shared_instructions"][hex(jump)] == [hex(parent), hex(alias)]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert assembly.count("native_access_00001006 LABEL BYTE") == 1
    for target in (first, second):
        assert (f"computed_{jump:08X}_{target:08X}:\n add al,07Fh\n sahf\n"
                f" mov rax,r10\n jmp {native.loc(target)}") in assembly
    resumes = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    for pc in functions:
        assert f"{{{pc:#x}u, 0, {jump:#x}u, {0x80000000 | jump:#x}u," in resumes
    different = bodies[alias].replace("2 entries, 2 targets", "2 entries, 1 targets")
    different = different.replace(f"    if (_jt == 0x{second:08X}u) goto loc_{second:08X};\n", "")
    with pytest.raises(ValueError, match="Shared native jump targets differ at 0x1006"):
        native._decode(batch, {**bodies, alias: different}, decoded, ())



def test_native_shared_dynamic_tail_keeps_each_logical_owner(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    entry, alias, jump = 0x1000, 0x1001, 0x1002
    raw = bytes.fromhex("90 40 ff6008")
    functions = {pc: {"address": pc, "end": entry + len(raw), "name": f"sub_{pc:08X}", "edits": []}
                 for pc in (entry, alias)}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    decoded = native.discover(batch, functions.keys(), functions)
    bodies = {pc: translator.translate_function(pc, row) for pc, row in functions.items()}

    scope = native.generate(batch, tmp_path, functions.keys(), bodies, decoded=decoded)
    assert scope["shared_instructions"][hex(jump)] == [hex(entry), hex(alias)]
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert assembly.count("native_access_00001002 LABEL BYTE") == 1
    resumes = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    for pc in functions:
        assert f"{{{pc:#x}u, 0, {jump:#x}u, {0x80000000 | jump:#x}u," in resumes
    changed_target = bodies[alias].replace("MEM32(eax + 8)", "MEM32(eax + 12)")
    with pytest.raises(ValueError, match="Native computed target source changed at 0x1002"):
        native._decode(batch, {**bodies, alias: changed_target}, decoded, ())


@pytest.mark.parametrize("restore", ["c9", "5d"])
def test_native_shared_frame_restore_can_precede_an_independent_return_entry(generator, restore):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    first, second, ret = 0x1000, 0x1001, 0x1002
    original = decoder.disassemble_function(bytes.fromhex(f"90 {restore} c3"), first, ret + 1)
    instructions = {first: original, second: original[1:], ret: original[2:]}
    batch = SimpleNamespace(translator=SimpleNamespace(disasm=decoder, lifter=SimpleNamespace(SEH_EPILOG=0)))
    _, _, _, _, shared, _ = native._decode(batch, dict.fromkeys(instructions, ""), instructions, ())
    assert shared == {second: {first, second}, ret: {first, second, ret}}


def test_native_shared_register_bank_keeps_both_frame_owners(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    first, second, ret = 0x1000, 0x1001, 0x1003
    original = decoder.disassemble_function(bytes.fromhex("90 60 61 c3"), first, ret + 1)
    instructions = {first: original, second: original[1:]}
    batch = SimpleNamespace(translator=SimpleNamespace(disasm=decoder, lifter=SimpleNamespace(SEH_EPILOG=0)))
    rows, _, _, _, shared, _ = native._decode(batch, dict.fromkeys(instructions, ""), instructions, ())
    assert all(shared[pc] == {first, second} for pc in range(second, ret+1))
    assert list(rows[second][1].bytes) == [0x60]
    assert list(rows[second+1][1].bytes) == [0x61]


def test_native_shared_conditional_moves_preserve_both_entries(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    native = generator.native_x64_group
    first, second, shared_start = 0x1000, 0x1004, 0x1008
    raw = bytes.fromhex("39d0 eb04 39cb eb00 0f45d7 0f47c2 0f45c1 c3")
    end = first + len(raw)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", first, len(raw), 0, len(raw), True)])
    functions = {
        pc: {"address": pc, "end": end, "name": f"sub_{pc:08X}", "edits": []}
        for pc in (first, second)
    }
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    roots = set(functions)
    decoded = native.discover(batch, roots, functions)
    bodies = {pc: translator.translate_function(pc, functions[pc]) for pc in roots}
    _, _, _, _, shared, _ = native._decode(batch, bodies, decoded, ())
    assert all(shared[pc] == roots for pc in (shared_start, shared_start + 3, shared_start + 6))

    native.generate(batch, tmp_path, roots, bodies, decoded=decoded)
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    for mnemonic in ("cmovne edx, edi", "cmova eax, edx", "cmovne eax, ecx"):
        assert asm.splitlines().count(f" {mnemonic}") == 1


@pytest.mark.parametrize("argument_bytes",[8,1])
def test_native_shared_integer_x87_and_stack_cleanup(generator,argument_bytes):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    first, second = 0x1000, 0x1001
    raw = bytes.fromhex(f"90 da75f0 da65f0 c9 83c4{argument_bytes:02x} c3")
    original = decoder.disassemble_function(raw,first,first+len(raw))
    instructions = {first:original,second:original[1:]}
    batch = SimpleNamespace(translator=SimpleNamespace(disasm=decoder,lifter=SimpleNamespace(SEH_EPILOG=0)))
    if argument_bytes==1:
        with pytest.raises(ValueError,match="Overlapping native entries at 0x1007"):
            native._decode(batch,dict.fromkeys(instructions,""),instructions,())
        return
    rows, _, _, _, shared, _ = native._decode(batch,dict.fromkeys(instructions,""),instructions,())
    assert all(shared[pc]=={first,second} for pc in (0x1001,0x1004,0x1007,0x1008,0x100b))
    assert [(rows[pc][1].mnemonic,native._x87_form(rows[pc][1])) for pc in (0x1001,0x1004)] == [
        ("fidiv","memory"),("fisub","memory"),
    ]


@pytest.mark.parametrize("start",[0x1000,0x1010])
def test_imported_stack_jump_returns_to_an_interior_block(generator,tmp_path,monkeypatch,start):
    from import_language import _recover_imported_cfg
    from tools.recomp.translator import FunctionTranslator

    section = 0x1000
    code = bytes.fromhex("e90b000000 cc b82a000000 c3 cccccccc 6806100000 c3")
    end = section + len(code)
    original_end = 0x100c if start == section else end
    rows = {start: {"address": start, "start": hex(start), "end": original_end, "edits": []}}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text",section,len(code),0,len(code),True)])
    translator = FunctionTranslator(code,rows,seh_prolog=0,seh_epilog=0,continuations=True)
    batch = SimpleNamespace(func_db=rows,translator=translator)
    graph = _recover_imported_cfg(batch,bytes(section)+code,start,original_end,end,
                                  [(section,end)],[(0x1010,end)])
    assert graph["imported_stack_jumps"] == {0x1015: 0x1006}
    translator._recovered_cfg[start] = graph
    body = translator.translate_function(start,rows[start])
    assert "esp += 4; /* pop the proven branch target */" in body
    assert "goto loc_00001006;" in body
    assert "loc_00001006: ;" in body
    if start != section:
        assert "goto loc_00001010; /* recovered entry */" in body
        return
    native = generator.native_x64_group
    decoded = native.discover(batch,{start},rows,imported_instructions={start:graph["instructions"]})
    native.generate(batch,tmp_path,{start},{start:body},decoded=decoded)
    asm = (tmp_path/"group.asm").read_text(encoding="utf-8")
    assert "guest_00001015: ; ret" in asm
    assert "native_access_00001015 LABEL BYTE" in asm
    assert "lea r12d,[r12+4]" in asm
    assert "jmp guest_00001006" in asm


def test_native_loop_and_cmov_preserve_the_existing_flags(generator,tmp_path,monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    native = generator.native_x64_group
    start = 0x1000
    program = bytes.fromhex("b902000000 31c0 ba01000000 0f45c2 e2fb 6666662e0f1f840000000000 c3")
    rows = {start:{"address":start,"start":hex(start),"end":start+len(program),"edits":[]}}
    monkeypatch.setattr(generator.config,"_SECTIONS",
                        [generator.config.Section(".text",start,len(program),0,len(program),True)])
    translator = FunctionTranslator(program,rows,seh_prolog=0,seh_epilog=0,continuations=True)
    batch = SimpleNamespace(func_db=rows,translator=translator)
    decoded = native.discover(batch,{start},rows)
    bodies = {start:translator.translate_function(start,rows[start])}
    native.generate(batch,tmp_path,{start},bodies,decoded=decoded)
    asm = (tmp_path/"group.asm").read_text(encoding="utf-8")
    assert " cmovne eax, edx" in asm
    assert "guest_00001011: ; nop word ptr cs:[eax + eax]" in asm
    assert "native_access_00001011" not in asm
    assert (" lea ecx,[rcx-1]\n jecxz counter_done_0000100F\n"
            " jmp poll_0000100F" in asm)


def test_native_mmx_can_share_the_verified_fallthrough(generator):
    from tools.recomp.disasm import Disassembler

    native = generator.native_x64_group
    decoder = Disassembler()
    parent, alias, emms, ret = 0x1000, 0x1001, 0x1005, 0x1007
    original = decoder.disassemble_function(bytes.fromhex("90 0f72e208 0f77 c3"), parent, ret + 1)
    instructions = {parent: original, alias: original[1:]}
    batch = SimpleNamespace(translator=SimpleNamespace(disasm=decoder, lifter=SimpleNamespace(SEH_EPILOG=0)))
    rows, _, _, _, shared, _ = native._decode(batch, dict.fromkeys(instructions, ""), instructions, ())
    assert shared == {pc: {parent, alias} for pc in (alias, emms, ret)}
    assert native._mmx_form(rows[alias][1]) == 1
    assert native._mmx_form(rows[emms][1]) == 0


def test_native_shared_frame_setup_requires_publication_for_each_owner(generator, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    parent, alias = 0x1000, 0x1001
    raw = bytes.fromhex("55 8bec 8be5 5d 5e c3")
    functions = {
        pc: {"address": pc, "end": parent + len(raw), "name": f"sub_{pc:08X}", "edits": []}
        for pc in (parent, alias)
    }
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, functions, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator)
    native = generator.native_x64_group
    original = translator.disasm.disassemble_function(raw, parent, parent + len(raw))
    decoded = {parent: original, alias: original[1:]}
    bodies = {pc: translator.translate_function(pc, metadata) for pc, metadata in functions.items()}
    rows, owner, _, scopes, shared, computed = native._decode(batch, bodies, decoded, ())

    def frame_sites(sources):
        return native._frame_sites(batch, rows, owner, sources, {}, scopes, shared, {},
                                   computed, {}, {}, {}, frozenset(sources), (), decoded)

    assert shared[alias] == {parent, alias}
    assert frame_sites(bodies)[1] == {alias}
    broken = bodies[alias].replace("    g_seh_ebp = ebp;\n", "", 1)
    assert broken != bodies[alias]
    with pytest.raises(ValueError, match="Native shared frame setup publication changed at 0x1001"):
        frame_sites({**bodies, alias: broken})


@pytest.mark.parametrize("mask,skip", [("83e103", True), ("83e003", False), ("83e107", False)])
def test_native_byte_remainder_only_skips_from_the_count_mask(generator, monkeypatch, tmp_path, mask, skip):
    from tools.recomp.translator import FunctionTranslator

    raw = bytes.fromhex(f"7403 {mask} f3a4 c3")
    funcs = {0x1000: {"address": 0x1000, "end": 0x1000 + len(raw), "edits": []}}
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", 0x1000, len(raw), 0, len(raw), True)])
    tr = FunctionTranslator(raw, funcs, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=funcs, translator=tr)
    generator.native_x64_group.generate(batch, tmp_path, 0x1000, {0x1000: tr.translate_function(0x1000, funcs[0x1000])})
    asm = (tmp_path / "group.asm").read_text(encoding="utf-8")
    head, body = asm.split("guest_00001005: ; rep movsb", 1)
    assert head.endswith(" and ecx, 3\n jz repeat_done_00001005\n") == skip
    assert " pushfq\n pop r11\n test ecx,ecx" in body and " rep movsb\n cmp DWORD PTR [r14+" in body
    assert ("repeat_done_00001005:\nguest_00001007:" in body) == skip


@pytest.mark.parametrize("operation", [
    "rep movsb", "rep movsw", "rep movsd", "rep stosb", "rep stosw", "rep stosd",
])
def test_native_repeated_copy_and_fill_restore_only_arithmetic_flags(generator, operation):
    group = generator.native_x64_group
    lines = group._repeat_lines(0x1000, operation, 680, 0xfd000000)
    assert lines[:2] == [" pushfq", " pop r11"]
    assert " jz repeat_restore_00001000" in lines
    chunk = lines.index("repeat_chunk_00001000:")
    host = lines.index("repeat_host_00001000:")
    split = lines.index("repeat_split_00001000:")
    assert lines[chunk + 1] == " xor r13d,r13d"
    assert lines[host - 2:host] == [" cmp ecx,r10d", " ja repeat_split_00001000"]
    assert lines[split - 3:split] == [" std", " cmp ecx,r10d", " jbe repeat_host_00001000"]
    assert lines[split + 1:split + 5] == [
        " mov r13d,ecx", " sub r13d,r10d", " mov ecx,r10d", " jmp repeat_host_00001000"]
    assert " cmova ecx,r10d" not in lines
    after = lines.index(f" {operation}") + 1
    assert lines[after:after + 4] == [
        " cmp DWORD PTR [r14+680],0", " jne repeat_clear_00001000",
        "repeat_adjust_00001000:", " sub edi,r15d"]
    clear = lines.index("repeat_clear_00001000:")
    assert lines[clear + 1:clear + 3] == [" cld", " jmp repeat_adjust_00001000"]
    assert lines.count(" std") == lines.count(" cld") == 1
    restore = lines.index("repeat_restore_00001000:")
    assert lines[restore + 1:] == group._restore_arithmetic_flags("r11d", "r10")
    assert " popfq" not in lines


@pytest.mark.parametrize("encoded, stop, register", [
    ("f3a6", "jne", "r13b"),
    ("66f2a7", "je", "r13w"),
    ("f3a7", "jne", "r13d"),
])
def test_native_repeated_compare_keeps_flags_on_both_fault_paths(generator, encoded, stop, register):
    from capstone import Cs, CS_ARCH_X86, CS_MODE_32
    from tools.recomp.disasm import Disassembler

    raw = bytes.fromhex(encoded)
    instruction, = Disassembler().disassemble_function(raw, 0x1000, 0x1000 + len(raw))
    decoder = Cs(CS_ARCH_X86, CS_MODE_32)
    decoder.detail = True
    row, = decoder.disasm(raw, 0x1000)
    g = generator.native_x64_group
    g._validate_ordinary_instruction(instruction, row)
    lines = g._repeat_compare_lines(0x1000, instruction.mnemonic, 700)
    assert lines.count(" popfq") == 1
    left = lines.index("native_access_00001000 LABEL BYTE")
    right = lines.index("native_compare_right_00001000 LABEL BYTE")
    begin = lines.index("compare_begin_00001000:")
    assert lines[begin + 1:begin + 3] == [" bswap r11", " or r10,r11"]
    assert " jecxz compare_zero_00001000" in lines
    faults = g._fault_table(
        {"native_access_00001000": 0x1000, "native_compare_right_00001000": 0x1000},
        {0x1000: []}, {}, {}, 1, {}, {}, {}, {}, False, compare_flags={0x1000},
    )
    left_row = next(line.strip() for line in faults.splitlines() if line.startswith("  {native_access_00001000,"))
    right_row = next(line.strip() for line in faults.splitlines() if line.startswith("  {native_compare_right_00001000,"))
    assert left_row.split(", ")[2] == "0"
    assert right_row.split(", ")[2] == "native_access_00001000"
    assert left_row.split(", ")[6] == right_row.split(", ")[6] == str(g._FAULT_COMPARE_FLAGS)
    assert lines[left + 1].startswith(f" mov {register},")
    assert lines[right + 1].startswith(" mov r11")
    assert lines[right + 2].startswith(f" cmp {register},")
    assert lines[right + 3:right + 7] == [
        " lea esi,[rsi+r10]", " lea edi,[rdi+r10]", " lea ecx,[rcx-1]", f" {stop} compare_done_00001000",
    ]
    shifted, = decoder.disasm(b"\x67" + raw, 0x1000)
    with pytest.raises(ValueError, match="addressing"):
        g._validate_ordinary_instruction(instruction, shifted)


@pytest.mark.parametrize("encoded, accumulator, stop", [
    ("f2ae", "al,r11b", "je"),
    ("66f2af", "ax,r11w", "je"),
    ("f3af", "eax,r11d", "jne"),
])
def test_native_repeated_scan_keeps_the_accumulator_and_esi(generator, encoded, accumulator, stop):
    from tools.recomp.disasm import Disassembler

    raw = bytes.fromhex(encoded)
    decoder = Disassembler()
    instruction, = decoder.disassemble_function(raw, 0x1000, 0x1000 + len(raw))
    row, = decoder._cs.disasm(raw, 0x1000)
    native = generator.native_x64_group
    native._validate_ordinary_instruction(instruction, row)
    lines = native._repeat_compare_lines(0x1000, instruction.mnemonic, 700)
    assert "native_compare_right_00001000 LABEL BYTE" not in lines
    assert not any("rsi" in line or "esi" in line for line in lines)
    load = lines.index("native_access_00001000 LABEL BYTE") + 1
    assert lines[load].endswith("PTR [r15+rdi]")
    assert lines[load + 1:load + 5] == [
        f" cmp {accumulator}", " lea edi,[rdi+r10]", " lea ecx,[rcx-1]", f" {stop} compare_done_00001000",
    ]


def test_native_point_rows_match_the_original_order_and_memory_operands(generator):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(item for item in recipe["functions"] if item["address"] == 0x2201A1)
    g = generator.native_x64_group
    decoder = Disassembler()
    address = 0x2201A5
    raw = bytes.fromhex("8b450c8b4d10f30f10100fc6d2000f5911f30f1048040fc6c9000f594910"
                        "f30f1058080fc6db000f5959200f5851308b45080f58d10f58d30f1310"
                        "0fc6d2fef30f1150080fc6d2fff30f1155fc")
    code = decoder.disassemble_function(raw, address, address + len(raw))
    assert g.native_point_rows_edits(None, row, code) == {1}
    assert g._point_row_loads(code) == (0x2201B3, 0x2201BF, 0x2201CC, 0x2201D0)
    changed = raw.replace(bytes.fromhex("0f594910"), bytes.fromhex("0f594914"))
    altered = decoder.disassemble_function(changed, address, address + len(raw))
    assert not g.native_point_rows_edits(None, row, altered)


def test_native_packet_word_reuses_the_original_write_boundary(generator):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(row for row in recipe["functions"] if row["address"] == 0x2F10A0)
    g = generator.native_x64_group
    pc = 0x2F10F9
    decoder = Disassembler()
    code = bytes.fromhex("c7009c1e0400")
    original, = decoder.disassemble_function(code, pc, pc + len(code))
    assert g.native_packet_word_edits(None, row, [original]) == {4: pc}

    altered, = decoder.disassemble_function(bytes.fromhex("c7019c1e0400"), pc, pc + len(code))
    assert not g.native_packet_word_edits(None, row, [altered])
    assert not g.native_packet_word_edits(None, row, [])
    block = f"loc_{pc:08X}: ;\n" + row["edits"][4][2]
    words = g._packet_word_sites({row["address"]: block}, {pc: (original, None)}, {row["address"]: {pc}})
    lines = g._packet_word_lines(pc, words[pc])
    assert lines[:9] == [" mov r13d,ebx", " mov r10,rax", " lahf", " seto al", " shl r13d,18",
                         " or r13d,06000000Bh", " add al,07fh", " sahf", " mov rax,r10"]
    indexed = g._packet_word_lines(pc, ("ebx", "eax", None, 0x60000007))
    assert indexed[:5] == [" mov r13d,eax", " mov r10,rax", " lahf", " seto al", " and r13d,01FFC0000h"]
    assert indexed[6:9] == lines[6:9]
    assert lines[-2:] == ["native_access_002F10F9 LABEL BYTE", " mov DWORD PTR [r15+rax],r13d"]
    with pytest.raises(ValueError, match="unique original site"):
        g._packet_word_sites({row["address"]: "loc_002F10F8: ;\n" + row["edits"][4][2]},
                             {pc: (original, None)}, {row["address"]: {pc}})


def test_native_discarded_tail_requires_no_real_fallthrough(generator):
    from tools.recomp.disasm import Disassembler

    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    pc = 0x2258A
    row = next(row for row in recipe["functions"] if row["address"] == pc)
    batch = SimpleNamespace(func_db={pc: {"end": 0x2268C}})
    decoder = Disassembler()
    code = bytes.fromhex("e95affffff")
    last, = decoder.disassemble_function(code, 0x22667, 0x22667 + len(code))
    target = SimpleNamespace(address=0x225C6, end_address=0x225C7, mnemonic="mov")
    assert generator._native_discarded_tail_edits(batch, row, [target, last])

    assert not generator._native_discarded_tail_edits(batch, row, [last])
    assert not generator._native_discarded_tail_edits(batch, row, [target, last, target])
    changed = {**row, "edits": [row["edits"][0], list(row["edits"][1])]}
    changed["edits"][1][2] = "unexpected: ;\n" + changed["edits"][1][2]
    assert not generator._native_discarded_tail_edits(batch, changed, [target, last])


def test_native_fixed_matrix_copy_requires_unconditional_count_setup(generator):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import Lifter

    decoder = Disassembler()
    lifter = Lifter()
    lifter.architectural_flags = True

    def copies(raw):
        code = bytes.fromhex(raw)
        instructions = decoder.disassemble_function(code, 0x1000, 0x1000 + len(code))
        verified = generator._native_arithmetic_equivalences(instructions, lifter)
        return [new for _, new in verified if "const uint32_t bytes = 16u * 4u;" in new]

    assert len(copies("b91000000089d6f3a5c3")) == 1
    assert not copies("b90f00000089d6f3a5c3")
    # An edge to MOV ESI or REP bypasses the ECX definition.
    assert not copies("b91000000089d6f3a5ebfa")
    assert not copies("b91000000089d6f3a5ebfc")


@pytest.mark.parametrize("raw,replacement", [("7cfd", "7efd"), ("0f8cf9ffffff", "0f8ef9ffffff")])
def test_native_condition_rewrite_keeps_the_back_edge_and_resume_site(generator, raw, replacement):
    from tools.recomp.disasm import Disassembler
    from tools.recomp.lifter import _make_condition

    group = generator.native_x64_group
    address = 0x1000
    data = bytes.fromhex("90" + raw + "c3")
    instructions = Disassembler().disassemble_function(data, address, address + len(data))
    transfer = ("{ recomp_cont_site(&_cont_frame, 0x200001000ULL); "
                "guest_cpu_yield(); goto loc_00001000; }")
    old_cond, old_desc = _make_condition("jl", "__eflags", ())
    new_cond, new_desc = _make_condition("jle", "__eflags", ())
    prior = f"    if ({old_cond}) {transfer} /* jl: {old_desc} */"
    revised = f"    if ({new_cond}) {transfer} /* jle: {new_desc} */"
    edits = [[0, prior, revised, "", ""]]
    change = group._condition_replacements(group._condition_edits(edits), instructions)[0x1001]
    assert (change.mnemonic, change.bytes_hex, change.jump_target) == ("jle", replacement, address)
    edits[0][2] = revised.replace("loc_00001000", "loc_00001001")
    assert not group._condition_edits(edits)
    edits[0][2] = revised.replace("0x40u", "0x80u")
    assert not group._condition_edits(edits)

@pytest.mark.parametrize("top", ["g_fp_top", "fp_stack_top"])
def test_fp_push_reuses_its_input_after_advancing_top(generator, top):
    from tools.recomp.translator import FP_STACK_MACROS
    body = "\n".join(FP_STACK_MACROS).replace("fp_stack_top", top)
    body += f"\n    recomp_fp_commit({top});\n    fp_push(MEMF(eax));"
    store = f"g_fp_stack[{top}] = _fp_value; recomp_fp_commit({top});"
    expected = f"g_fp_stack[{top}] = _fp_value; recomp_fp_commit_value({top}, _fp_value);"
    assert body.count(store) == 1
    assert generator.forward_fp_push_value(body) == body.replace(store, expected)


def test_faulting_fp_push_keeps_stack_until_input_is_read(generator):
    import shutil
    if sys.platform != "win32" or not shutil.which("cl"):
        pytest.skip("requires Windows structured exception handling with MSVC")
    from tools.recomp.test_lifter_fpu_environment import PRELUDE
    from tools.recomp.test_lifter_pushal import _build_and_run
    from tools.recomp.translator import FP_STACK_MACROS

    macros = generator.forward_fp_push_value("\n".join(FP_STACK_MACROS))
    result = _build_and_run("#include <windows.h>\n" + PRELUDE + macros + r"""
__declspec(noinline) static void push_input(volatile double *input) {
    fp_push(*input);
}
int main(void) {
    double *page = VirtualAlloc(0, 4096, MEM_RESERVE | MEM_COMMIT, PAGE_NOACCESS);
    if (!page) return 1;
    g_fp_top = 3; g_fp_stack[2] = 91; recomp_fp_tags_set_word(0xa5a5); g_fp_alias_dirty = 0x10;
    __try { push_input(page); return 2; }
    __except (GetExceptionCode() == EXCEPTION_ACCESS_VIOLATION ?
              EXCEPTION_EXECUTE_HANDLER : EXCEPTION_CONTINUE_SEARCH) {}
    if (g_fp_top != 3 || g_fp_stack[2] != 91 ||
        recomp_fp_tags_get_word() != 0xa5a5 || g_fp_alias_dirty != 0x10) return 3;
    DWORD old_protection;
    if (!VirtualProtect(page, 4096, PAGE_READWRITE, &old_protection)) return 4;
    *page = 2.5;
    push_input(page);
    VirtualFree(page, 0, MEM_RELEASE);
    return !(g_fp_top == 2 && g_fp_stack[2] == 2.5 &&
             recomp_fp_tags_get_word() == (0xa5a5 & ~(3u << 4)) && g_fp_alias_dirty == 0x14);
}
""")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(("shuffle", "pairs", "routine"), [
    ("0x93", 3, "smt9_dot4_ordered"), ("0x32", 2, "smt9_dot3_ordered"),
])
def test_dot_product_keeps_order_and_respects_intervening_access(generator, shuffle, pairs, routine):
    from tools.recomp.disasm import Disassembler

    source = generator._ordered_dot_sequence(shuffle, pairs)
    prefix = "    xmm2 = XMM_MEM(ecx);\n"
    suffix = "\n    xmm1.f[0] = sqrtf(xmm1.f[0]);\n    MEMF(esp) = xmm1.f[0];"
    result = generator.lower_ordered_dot(prefix + source + suffix)
    assert result.startswith(prefix)
    assert result.count(f"{routine}(&xmm0, &xmm1, &xmm2);") == 1
    assert result.endswith(suffix)
    for changed in (source.replace(shuffle, "0x39", 1),
                    source.replace("    xmm0 = xmm1;", "    MEMF(esp) = xmm1.f[0];\n    xmm0 = xmm1;")):
        assert generator.lower_ordered_dot(changed) == changed
    decoder = Disassembler()
    raw = bytes.fromhex("0f59ca0f28c1" + ("0fc6c0" + shuffle[2:] + "0f58c8") * pairs)
    decoded = decoder.disassemble_function(raw, 0x1000, 0x1000 + len(raw))
    assert generator._native_ordered_dot_edits(prefix + source + suffix, decoded)
    altered = raw[:9] + b"\x39" + raw[10:]
    decoded = decoder.disassemble_function(altered, 0x1000, 0x1000 + len(altered))
    assert not generator._native_ordered_dot_edits(prefix + source + suffix, decoded)


@pytest.mark.parametrize("width,register", [(1, "al"), (1, "ah"), (2, "ax"), (4, "eax")])
@pytest.mark.parametrize("op", ["add", "sub"])
@pytest.mark.parametrize("memory_destination", [False, True])
def test_arithmetic_uses_one_memory_operand(generator, width, register, op, memory_destination):
    from tools.recomp.disasm import Instruction, Operand
    from tools.recomp.lifter import Lifter

    operands = [Operand(type="reg", reg=register), Operand(type="mem", mem_base="ecx", mem_size=width)]
    if memory_destination:
        operands.reverse()
    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    insn = Instruction(0x1000, 3, op, "", "", operands=operands)
    source = "\n".join("    " + line for line in lifter.lift_instruction(insn))
    lower = generator.forward_memory_arithmetic_result if memory_destination else generator.forward_register_arithmetic_source
    target = f"MEM{width * 8}(ecx)"
    result = lower(source)
    assert result.count(target) == 1 + memory_destination
    assert lower(result) == result
    if memory_destination:
        assert result.index(f"{target} = arithmetic_result;") < result.index("_ReadWriteBarrier();") < result.index("_fa = (uint32_t)arithmetic_result")
    assert result.split("g_eflags =", 1)[1] == source.split("g_eflags =", 1)[1]
    # A separate service between the read and write introduces an observation boundary.
    start = source.index(target)
    boundary = source.index("\n", start)
    interrupted = source[:boundary] + "\n    guest_cpu_yield();" + source[boundary:]
    assert lower(interrupted) == interrupted


@pytest.mark.parametrize("width", [1, 2, 4])
@pytest.mark.parametrize("op", ["inc", "dec"])
def test_memory_step_uses_written_result_and_preserves_carry(generator, width, op):
    from tools.recomp.disasm import Instruction, Operand
    from tools.recomp.lifter import Lifter

    lifter = Lifter()
    lifter.architectural_flags = lifter.needs_cf = True
    insn = Instruction(0x1000, 3, op, "", "", operands=[Operand(type="mem", mem_base="ecx", mem_size=width)])
    source = "\n".join("    " + line for line in lifter.lift_instruction(insn))
    result = generator.forward_memory_unit_step(source)
    target = f"MEM{width * 8}(ecx)"
    assert source.count(target) == 3 and result.count(target) == 2
    assert result.index(f"{target} = increment_result;") < result.index("_ReadWriteBarrier();") < result.index("_fa = (uint32_t)increment_result")
    assert result.split("g_eflags =", 1)[1] == source.split("g_eflags =", 1)[1]
    interrupted = source.replace("    _fa =", "    guest_cpu_yield();\n    _fa =", 1)
    assert generator.forward_memory_unit_step(interrupted) == interrupted


def test_memory_logic_uses_the_written_value_for_flags(generator, tmp_path):
    import shutil
    import subprocess
    from tools.recomp.disasm import Instruction, Operand
    from tools.recomp.lifter import Lifter

    cases = []
    for width in (1, 2, 4):
        for op, symbol in (("and", "&"), ("or", "|"), ("xor", "^")):
            insn = Instruction(0, 3, op, "", "", operands=[
                Operand(type="mem", mem_base="eax", mem_size=width), Operand(type="imm", imm=0x81)])
            source = "\n".join("    " + line for line in Lifter().lift_instruction(insn))
            emitted = generator.forward_memory_logic_result(source)
            bits = 8 * width
            assert emitted.count(f"MEM{bits}(eax)") == 2
            # Different readback location is a separate guest access.
            different = source.replace(f"(uint32_t)(MEM{bits}(eax))", f"(uint32_t)(MEM{bits}(ebx))")
            assert generator.forward_memory_logic_result(different) == different
            # Compile the emitted operation in its real width. Any third access
            # observes a different device value, unlike ordinary guest RAM.
            cases.append(f"""
    accesses = 0;
    word = 0x81818183u;
{emitted}
    if (accesses != 2 || _fa != (uint{bits}_t)(0x81818183u {symbol} 0x81u) ||
        (uint{bits}_t)word != _fa || _fas != (int32_t)(int{bits}_t)_fa) return 1;
""")
    compiler = shutil.which("cl")
    if not compiler:
        pytest.skip("native device-readback check requires MSVC")
    path = tmp_path / "readback.c"
    path.write_text("""
#include <stdint.h>
static unsigned accesses;
static volatile uint32_t word, readback;
static void *address(void) {
    return (void *)(++accesses <= 2 ? &word : &readback);
}
#define MEM8(a)  (*(volatile uint8_t *)address())
#define MEM16(a) (*(volatile uint16_t *)address())
#define MEM32(a) (*(volatile uint32_t *)address())
int main(void) {
    uint32_t _fa;
    int32_t _fas;
    int _cf;
""" + "".join(cases) + "return 0; }\n", encoding="utf8")
    exe = path.with_suffix(".exe")
    subprocess.run([compiler, "/nologo", "/O2", str(path), "/Fe:" + str(exe)],
                   cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([str(exe)], cwd=tmp_path, check=True)


@pytest.mark.parametrize('name', ['sub_test', 'sub_00240AB4', 'sub_002F00D0'])
def test_generation_uses_current_lifter_body_without_fixed_hash(name,generator,tmp_path,monkeypatch):
    (tmp_path/'config').mkdir()
    recipe={'trace_functions':[],'manual_protected':[],'unresolved_stops':[],'dispatch':[],
            'functions':[{'address':int(name[4:],16) if name != 'sub_test' else 4096,
                          'name':name,'file':'recomp.c','edits':[]}]}
    (tmp_path/'config/codegen.json').write_text(json.dumps(recipe))
    (tmp_path/'config/recomp_types.h').write_text('/* fixture */')
    image=tmp_path/'game.xbe';image.write_bytes(b'fixture')
    body='void lifted(void)\n{\n    new_lifter_output();\n}'
    if name == 'sub_002F00D0':
        body = body[:-1] + """    cpu_resume_002F0218: ;
    eax--;
    g_eflags = (g_eflags & ~0x8D4u) | original_eax_flags();
    cpu_resume_002F021B: ;
    edx--;
    g_eflags = (g_eflags & ~0x8D4u) | original_edx_flags();
    cpu_resume_002F021C: ;
}"""
    class Batch:
        def __init__(self,*args,**kwargs):
            self.translator = SimpleNamespace()
        def translate_single(self,address):return body
        def _write_dispatch_table(self,rows,path,header):Path(path).write_text('/* dispatch */')
    monkeypatch.setattr(generator,'ROOT',tmp_path)
    monkeypatch.setattr(generator,'BatchTranslator',Batch)
    monkeypatch.setattr(generator.config,'configure_from_xbe',lambda path:None)
    receipt=generator.generate(image,tmp_path/'generated')
    assert receipt['functions']==1
    assert 'new_lifter_output();' in (tmp_path/'generated/recomp.c').read_text()
    result = (tmp_path/'generated/recomp.c').read_text()
    assert ('RecompGprState *const _recomp_gpr_state = &g_gpr;' in result) == (name != 'sub_test')
    if name != 'sub_test':
        assert '#define g_gpr (*_recomp_gpr_state)' in result
        assert result.index('#define g_gpr') < result.index('new_lifter_output();') < result.index('#undef g_gpr')
    if name == 'sub_002F00D0':
        for reg in ('eax', 'edx'):
            assert f'{reg}--;' in result
            assert f'smt9_cmp32_flags({reg} + 1u, 1u) & 0x8D4u' in result
        assert 'original_eax_flags' not in result and 'original_edx_flags' not in result



@pytest.mark.parametrize('suffix', ['', '\nloc_00001000:\n    return;'])
def test_exception_lowering_rejects_incomplete_ebp_frame(generator, suffix):
    body='void sub_test(void)\n{\n    {"ebp", &ebp, sizeof ebp};'+suffix+'\n}'
    with pytest.raises(ValueError, match='Missing .* for an EBP frame'):
        generator.lower_exception_continuation(body)


@pytest.mark.parametrize('helper', [
    'recomp_fp_push_integer(&fp_stack_top, SMEM32(esp + 0x20));',
    'recomp_fp_push_raw(&fp_stack_top, (void *)XBOX_PTR(esi), 8);',
    'recomp_fp_push_copy(&fp_stack_top, (fp_stack_top + 1) & 7u);',
    'recomp_fp_store_raw((void *)XBOX_PTR(edi), 8, fp_stack_top);',
])
def test_project_cached_top_keeps_original_helper_selector(generator, helper):
    # Model the existing pipeline: normalize the lifter output, then let the
    # project edit introduce its cached TOP and publish it at the block exit.
    raw = ('void sub_test(void)\n{\n'
           '    #define fp_stack_top g_fp_top\n'
           '    '+helper+'\n'
           '    #undef fp_stack_top\n}\n')
    normalized = generator.normalize(raw)
    at = normalized.index('    recomp_fp_')
    removed = normalized[at:normalized.index('\n', at)]
    replacement = ('    #define fp_stack_top g_fp_top\n'
                   '    {\n'
                   '        int _block_g_fp_top = g_fp_top;\n'
                   '        #undef fp_stack_top\n'
                   '        #define fp_stack_top _block_g_fp_top\n'
                   '    '+removed+'\n'
                   '        g_fp_top = _block_g_fp_top;\n'
                   '        #undef fp_stack_top\n'
                   '        #define fp_stack_top g_fp_top\n'
                   '    }\n'
                   '    #undef fp_stack_top')
    row = {'name':'sub_test', 'edits':[[at, removed, replacement,
           normalized[:at], normalized[at+len(removed):]]]}
    result = generator.apply_project_edits(normalized, row)
    expected = normalized[:at]+replacement.replace('    '+removed, '        '+helper)+normalized[at+len(removed):]
    assert result == expected
    assert generator.apply_project_edits(normalized, {'name':'sub_test','edits':[]}) == normalized


@pytest.fixture(scope='module')
def floating_classifier_recipe():
    recipe=json.loads((ROOT/'config/codegen.json').read_text())
    return next(row for row in recipe['functions'] if row['name']=='sub_0023E435')


def test_floating_classifier_omits_only_recovery_descriptors(floating_classifier_recipe):
    row=floating_classifier_recipe
    assert row['address']==0x0023E435 and row['file']=='recomp_0059.c'
    assert len(row['edits'])==2
    table,arguments=row['edits']
    assert table[1].startswith('    const RecompContLocal _cont_locals[] = {\n')
    assert table[2]==''
    names=['_flags','_fa','_fb','_fas','_fbs','_cf']
    expected=('    const RecompContLocal _cont_locals[] = {\n'
              + ''.join(f'        {{"{name}", &{name}, sizeof {name}}},\n' for name in names)
              + '    };\n')
    assert table[1]==expected
    assert arguments[1:3]==['_cont_locals, 6','NULL, 0']
    assert 'RecompContFrame _cont_frame;' in table[3]
    assert 'recomp_cont_enter(&_cont_frame, 0x0023E435u, ' in arguments[3]
    assert 'switch (_cont_resume)' in arguments[4]


def local_function_source(generator,row,batch=None):
    import os,re
    image=Path(os.environ.get('NINE_TEST_GAME_IMAGE',str(ROOT/'runtime/native_game.xbe')))
    if not image.is_file():
        pytest.skip('requires local runtime/native_game.xbe or NINE_TEST_GAME_IMAGE')
    if batch is None:
        recipe=json.loads((ROOT/'config/codegen.json').read_text())
        metadata=ROOT/'config'
        generator.config.configure_from_xbe(str(image))
        batch=generator.BatchTranslator(str(image),str(metadata/'functions.json'),str(metadata/'labels.json'),
            str(metadata/'identified_functions.json'),str(metadata/'abi_functions.json'),continuations=True,
            trace_functions={int(address,16) for address in recipe['trace_functions']},
            protected_function_starts=set(recipe['manual_protected']))
    generated=batch.translate_single(row['address'])
    definition=re.search(r'^void \w+\(void\)\n\{',generated,re.M)
    assert definition is not None
    return generator.normalize(re.sub(r'^void \w+\(void\)','void '+row['name']+'(void)',
                                      generated[definition.start():].strip(),count=1))


def test_font_lookup_preserves_original_scan_after_a_binary_miss(generator):
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(row for row in recipe["functions"] if row["address"] == 0x151032)
    original = local_function_source(generator, row)
    edited = generator.apply_project_edits(original, row)
    miss_label = "loc_00151073: ;"
    return_label = "loc_0015108A: ;"
    # Older instant states can restore out-of-order glyph records.
    def miss_path(source):
        return source.split(miss_label, 1)[1].split(return_label, 1)[0]

    assert miss_path(edited) == miss_path(original)


def test_local_media_floating_classifier_retains_entire_body(generator,floating_classifier_recipe):
    row=floating_classifier_recipe
    original=local_function_source(generator,row)
    result=generator.apply_project_edits(original,row)
    table,arguments=row['edits']
    assert result==original.replace(table[1],'',1).replace(arguments[1],arguments[2],1)
    assert 'RecompContFrame _cont_frame;' in result
    assert 'recomp_cont_enter(&_cont_frame, 0x0023E435u, NULL, 0)' in result
    assert result.count('recomp_cont_leave(&_cont_frame)')==original.count('recomp_cont_leave(&_cont_frame)')
    assert result.count('guest_cpu_yield(')==original.count('guest_cpu_yield(')==0
    assert result.count('recomp_cont_site(')==original.count('recomp_cont_site(')==0
    assert 'recomp_cont_invalid();' in result


def test_sound_lookup_resume_publishes_the_state_of_the_next_observable_instruction(generator):
    recipe=json.loads((ROOT/'config/codegen.json').read_text())
    row=next(row for row in recipe['functions'] if row['address']==0x001BE1FC)
    original=local_function_source(generator,row)
    result=generator.apply_project_edits(original,row)

    def block(text,first,last):
        return text.split(first+': ;\n',1)[1].split('\n\n'+last+': ;',1)[0]

    test_flags=block(original,'loc_001BE209','loc_001BE20D').split('\n    if (',1)[0]
    expected=('    if ((int32_t)ecx < 0) {\n'
              + '\n'.join('    '+line for line in test_flags.splitlines())
              + '\n        goto loc_001BE218;\n    }')
    assert block(result,'loc_001BE209','loc_001BE20D')==expected
    assert block(result,'loc_001BE20D','loc_001BE212')==block(original,'loc_001BE20D','loc_001BE212')
    assert result.count('guest_cpu_yield();')==original.count('guest_cpu_yield();')==2
    assert 'case 0x2001BE209ULL: goto loc_001BE209;' in result
    assert 'case 0xA001BE209ULL: guest_cpu_yield(); goto loc_001BE209;' in result


def test_combiner_encoder_keeps_pure_tail_local_and_publishes_before_pop(generator):
    import re
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(r for r in recipe["functions"] if r["name"] == "sub_002FF4C0")
    original = local_function_source(generator, row)
    result = generator.apply_project_edits(original, row)
    assert len(row["edits"]) == 1
    at, removed, inserted, left, right = row["edits"][0]
    assert original[at:at + len(removed)] == removed
    assert result[:at] + removed + result[at + len(inserted):] == original
    assert original[at - len(left):at] == left
    assert original[at + len(removed):at + len(removed) + len(right)] == right
    assert "loc_002FF518: ;" in original[:at]
    assert original[at + len(removed):].startswith("    POP32(esp, esi);")
    assert not re.search(r"\b(?:MEM\w*|PUSH32|POP32|RECOMP_ABI_CALL|guest_cpu_yield)\s*\(", removed)
    assert "loc_" not in removed and "goto " not in removed
    for name in ("eax", "ecx", "edx"):
        assert f"{name}=_native_{name};" in inserted
    assert "g_eflags=_native_eflags;" in inserted
    assert result.count("recomp_cont_enter(") == original.count("recomp_cont_enter(")
    assert result.count("cont_tail_002FF4C6") == original.count("cont_tail_002FF4C6")
    assert result.count("RECOMP_ITAIL(") == original.count("RECOMP_ITAIL(")
    assert result.count("POP32(esp, esi);") == original.count("POP32(esp, esi);") == 1
    lowered = generator.lower_exception_continuation(result)
    assert "if ((_cont_resume >> 32) != 7) recomp_cont_invalid();" in lowered
    assert "RECOMP_ITAIL((uint32_t)_cont_resume);" in lowered


def test_static_metadata_actual_entries_and_cross_archives(generator, tmp_path):
    import os, re, shutil, subprocess
    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(ROOT / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip("requires original runtime/native_game.xbe")
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    metadata = ROOT / "config"
    generator.config.configure_from_xbe(str(image))
    batch = generator.BatchTranslator(str(image), str(metadata / "functions.json"),
        str(metadata / "labels.json"), str(metadata / "identified_functions.json"),
        str(metadata / "abi_functions.json"), continuations=True,
        trace_functions={int(a, 16) for a in recipe["trace_functions"]},
        protected_function_starts=set(recipe["manual_protected"]))
    batch.translator.integer_leaf_exclusions = {r["address"] for r in recipe["functions"] if r["edits"]}
    batch.translator.integer_leaf_frame_elision = True
    model = generator.model_continuation
    entries = []
    declarations = []
    cases = []
    arrays = []
    site_count = 0
    for name in sorted(set(model.EXTRA_FIELDS) | set(model.PARTIAL_FLAGS) | {
        "sub_0029DF59", "sub_002A6881", "sub_002A7946", "sub_002A7A07",
        "sub_0023AC59", "sub_0023E49B",
    }):
        row = next(r for r in recipe["functions"] if r["name"] == name)
        original = generator.lower_exception_continuation(
            generator.apply_project_edits(local_function_source(generator, row, batch), row))
        result = model.lower(original, name)
        if name == "sub_002A695C":
            # The grouped pack and all its resume entries must retain the
            # incoming flags until the final guest memory access succeeds.
            native = generator.native_x64_group
            pc = row["address"]
            code = native.discover(batch, pc, {pc: row})
            body, _ = generator._generate_body(batch, row, verify_native=True, native_instructions=code[pc])
            dest = tmp_path / "voice"
            dest.mkdir()
            native.generate(batch, dest, pc, {pc: body}, decoded=code, identity_ram=True)
            assembly = (dest / "group.asm").read_text()
            pack = assembly.split("guest_002A6ACA:", 1)[1].split("guest_002A6B57:", 1)[0]
            assert pack.count(" pushfq\n pop r11") == 1
            assert assembly.count("\nenter_private_flags_") == 45
            assert pack.endswith("\n".join(native._restore_arithmetic_flags("r11d", "r10")) + "\n")
            assert " popfq" not in pack
        assert "recomp_cont_enter_relative(" in result
        assert "? _cont_state.frame.site : 0;" in result
        fields = re.findall(r'^        \{"(\w+)", &\1, sizeof \1\},$', original, re.M)
        assert fields == re.findall(r'\{"(\w+)", offsetof', model.declarations(name))
        restored_names = result.replace("_cont_state.frame", "_cont_frame")
        for field in sorted(fields, key=len, reverse=True):
            restored_names = restored_names.replace("_cont_state.v" + field, field)
        first_label = "loc_" + name[4:] + ": ;"
        assert restored_names.split(first_label, 1)[1] == original.split(first_label, 1)[1]
        assert [x.strip() for x in restored_names.splitlines() if x.strip().startswith("case ")] == [
            x.strip() for x in original.splitlines() if x.strip().startswith("case ")]
        for field in model.EXTRA_FIELDS.get(name, ()):
            init = "uint32_t " + field + " = 0;"
            assert original.count(init) == 1
            with pytest.raises(ValueError, match="Continuation local initialization layout changed"):
                model.lower(original.replace(init, init.replace("= 0", "= 1")), name)
        all_sites = [int(x, 16) for x in re.findall(r"case (0x[0-9A-Fa-f]+)ULL:", original)]
        sites = [site for site in all_sites if site >> 32 in (1, 3)]
        if not sites:
            sites = [site for site in all_sites if site >> 32 == 2]
        assert sites
        addr = name[4:]
        members = ", ".join(json.dumps(field) for field in fields)
        site_values = ", ".join(hex(site) + "ULL" for site in sites)
        arrays.append(f"static const char *const fields_{addr}[] = {{{members}}};\n"
                      f"static const uint64_t sites_{addr}[] = {{{site_values}}};\n")
        cases.append(f"    {{0x{addr}u, old_{addr}, new_{addr}, {len(fields)}, "
                     f"fields_{addr}, {len(sites)}, sites_{addr}}}")
        site_count += len(sites)
        if name == "sub_002FF4C0":
            # The accepted arithmetic region is independent of the entry layout.
            assert "_native_eax" in original and "_native_eax" in result
            assert result.count("POP32(esp, esi);") == original.count("POP32(esp, esi);") == 1
        declarations.append(model.declarations(name))
        for side, body in (("old", original), ("new", result)):
            prefix = body[:body.index("    switch (_cont_resume)")]
            prefix = prefix.replace("void " + name + "(void)", "static void " + side + "_" + name[4:] + "(void)", 1)
            frame = "_cont_frame" if side == "old" else "_cont_state.frame"
            # The fixture cuts off the function before its normal preprocessor cleanup.
            prefix_macros = set(re.findall(r"^#define[ \t]+(\w+)", prefix, re.M))
            cleanup = [macro for macro in re.findall(r"^#undef[ \t]+(\w+)", body, re.M)
                       if macro in prefix_macros]
            assert set(cleanup) == prefix_macros
            entries.append(prefix + f"    inspect_metadata(&{frame}, _cont_resume);\n"
                           + f"    recomp_cont_leave(&{frame});\n}}\n"
                           + "".join(f"#undef {macro}\n" for macro in cleanup))
    compiler = shutil.which("cl")
    if not compiler:
        pytest.skip("source checks passed; native archive fixture requires MSVC")
    source = ('#define RECOMP_GENERATED_CODE\n#include "recomp_types.h"\n'
              '#include "kernel/recomp_continuation.h"\n#include <assert.h>\n#include <string.h>\n'
              "RECOMP_TLS RecompGprState g_gpr;\nRECOMP_TLS uint32_t g_ebp,g_seh_ebp;\n"
              "ptrdiff_t g_xbox_mem_offset;\nstatic void inspect_metadata(RecompContFrame*,uint64_t);\n"
              + "\n".join(dict.fromkeys(declarations)) + "\n".join(entries)
              + "typedef struct {uint32_t id; void (*old_entry)(void); void (*new_entry)(void); "
                "unsigned fields; const char *const *names; unsigned site_count; const uint64_t*sites;} ArchiveCase;\n"
              + "".join(arrays) + "static const ArchiveCase cases[] = {\n" + ",\n".join(cases) + "\n};\n"
              + (ROOT / "tests/native_title_metadata.c.inc").read_text())
    path = tmp_path / "entries.c"
    path.write_text(source, encoding="utf-8")
    native = ROOT / "vendor/xboxrecomp/src"
    exe = tmp_path / "entries.exe"
    built = subprocess.run([compiler, "/nologo", "/O2", "/GL", "/MD",
        "/I" + str(ROOT / "config"), "/I" + str(native), str(path),
        str(native / "kernel/recomp_continuation.c"), "/Fe:" + str(exe),
        "/link", "/LTCG", "/OPT:NOICF"], cwd=tmp_path, capture_output=True)
    assert built.returncode == 0, (built.stdout + built.stderr).decode(errors="replace")
    checked = subprocess.run([str(exe)], cwd=tmp_path, capture_output=True)
    assert checked.returncode == 0, (checked.stdout + checked.stderr).decode(errors="replace")
    assert f"PASS {site_count * 4} actual entry constructor restore checks".encode() in checked.stdout


def test_pose_compare_requires_consecutive_binary32_load(generator):
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(row for row in recipe["functions"] if row["name"] == "sub_00016900")
    body = generator.apply_project_edits(local_function_source(generator, row), row)
    result = generator.lower_pose_key_compare(body)
    assert result.count("smt9_pose_f32_compare(") == 2  # declaration and call
    assert result.count("fp_pop();") == body.count("fp_pop();")
    assert result.count("g_fp_instruction_pointer =") == body.count("g_fp_instruction_pointer =")
    assert result.count("RECOMP_FCMP(") + 1 == body.count("RECOMP_FCMP(")
    load = "    fp_push(MEMF(esp + 0x3C)); /* fld float */"
    for modified in (load.replace("MEMF", "MEMD"), load + "\nloc_new_resume: ;"):
        with pytest.raises(ValueError, match="FLD/FCOMP"):
            generator.lower_pose_key_compare(body.replace(load, modified, 1))


def test_submit_loop_omits_only_overwritten_flags(generator):
    recipe = json.loads((ROOT / "config/codegen.json").read_text())
    row = next(item for item in recipe["functions"] if item["name"] == "sub_002FCAF0")
    removals = [edit for edit in row["edits"]
                if edit[1].startswith("    g_eflags =") and edit[2] == ""
                and edit[4].startswith("\nloc_002FCBFC:")]
    assert len(removals) == 1
    removal = removals[0]
    assert removal[1].endswith("\n") and removal[1].count("g_eflags =") == 1

    original = local_function_source(generator, row)
    previous_row = {**row, "edits": [edit for edit in row["edits"] if edit != removal]}
    previous = generator.apply_project_edits(original, previous_row)
    result = generator.apply_project_edits(original, row)
    expected = previous.replace(removal[1] + "\nloc_002FCBFC:", "\nloc_002FCBFC:", 1)
    assert result == expected
    assert result != previous

    # The previous flags publication has no guest observer before a complete
    # CMP overwrite. Keep original integer locals and all service boundaries.
    suffix = result.split("loc_002FCBFC: ;", 1)[1].split("    if (", 1)[0]
    assert "MEM" not in suffix and "PUSH" not in suffix and "POP" not in suffix
    assert "recomp_cont_" not in suffix and "guest_cpu_yield" not in suffix
    assert "smt9_cmp32_flags(_fa, _fb)" in suffix
    assert "g_eflags = (g_eflags & ~0x8D5u)" in suffix
    for token in ("MEM", "recomp_cont_site(", "guest_cpu_yield(", "case "):
        assert result.count(token) == previous.count(token)

    changed = original[:removal[0]] + "    MEM32(ecx) = eax;\n" + original[removal[0]:]
    with pytest.raises(ValueError, match="edit context differs"):
        generator.apply_project_edits(changed, row)


@pytest.mark.parametrize("detection", ["tail_jump_alias", "tail_jump_target", "seed_vtable_thunk"])
def test_legacy_native_alias_keeps_archive_fields_and_only_reachable_polls(generator, tmp_path, monkeypatch, detection):
    from tools.recomp.translator import FunctionTranslator

    # The old linear lift includes the skipped indirect call and its back
    # edge. The initial jump reaches a separate loop that can really save.
    entry = 0x1000
    raw = bytes.fromhex("eb0c ffd0 ebfa 9090909090909090 b903000000 49 75fd b8decaf100 c3")
    row = {"address": entry, "start": hex(entry), "end": entry + len(raw), "size": len(raw),
           "name": "sub_00001000", "detection_method": detection, "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    database = {entry: row}
    translator = FunctionTranslator(raw, database, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=database, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, row))
    native = generator.native_x64_group
    code = native.discover(batch, entry, database)
    body, _ = generator._generate_body(batch, row, verify_native=True, native_instructions=code[entry])

    def lift(address, instructions):
        return generator._native_alias_source(batch, database[address], instructions)

    scope = native.generate(batch, tmp_path, entry, {entry: body}, decoded=code, source_alias=lift)
    fields = scope["legacy_alias_frames"][hex(entry)]
    assert fields[-2:] == ("_cont_target_00001002", "_cont_esp_00001002")
    assert "guest_00001002:" not in (tmp_path / "group.asm").read_text()
    resumes = (tmp_path / "resume_sites.inc").read_text()
    assert "{0x1013u, 0x1000u}" in resumes
    assert "{0x1000u, 0x1000u}" not in resumes
    changed = body.replace("0x200001000ULL); guest_cpu_yield();", "0x200001001ULL); guest_cpu_yield();")
    assert changed != body
    with pytest.raises(ValueError, match="Native scheduler edges changed in 0x1000"):
        native.generate(batch, tmp_path, entry, {entry: changed}, decoded=code, source_alias=lift)


@pytest.mark.parametrize("last_byte", [b"\x90", b"\x0f"])
def test_unreachable_frameless_fallthrough_keeps_archived_ebp(generator, monkeypatch, last_byte):
    from tools.recomp.translator import FunctionTranslator

    entry, following = 0x1000, 0x1010
    raw = bytes.fromhex("31c0 c3").ljust(following - entry - 1, b"\x90") + last_byte + b"\xc3"
    rows = {pc: {"address": pc, "start": hex(pc), "end": end, "name": f"sub_{pc:08X}", "edits": []}
            for pc, end in ((entry, following), (following, entry + len(raw)))}
    rows[entry]["detection_method"] = "tail_jump_alias"
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda pc: translator.translate_function(pc, rows[pc]))
    native = generator.native_x64_group
    decoded = native.discover(batch, {entry, following}, rows)
    bodies = {pc: batch.translate_single(pc) for pc in decoded}
    assert "ebp = g_seh_ebp; /* fpo_leaf: inherit caller's frame */" in bodies[entry]
    assert "cont_tail_00001010:" in bodies[entry]

    def lift(pc, instructions):
        return generator._native_alias_source(batch, rows[pc], instructions)

    original, _ = translator.decode_function(entry, following)
    assert (original[-1].end_address == following) == (last_byte == b"\x90")
    if last_byte == b"\x0f":
        changed = {**bodies, entry: bodies[entry].replace(" /* fallthrough 0x00001010 */", "")}
        with pytest.raises(ValueError, match="legacy alias tail has no original edge"):
            native._project_legacy_aliases(batch, changed, decoded, lift)
    archives = native._project_legacy_aliases(batch, bodies, decoded, lift)
    assert "ebp" in archives[entry]
    assert "cont_tail_00001010:" not in bodies[entry]
    assert "ebp" not in {name for name, _, _ in native._FRAME_LOCAL.findall(bodies[entry])}


def test_legacy_tail_after_back_edge_keeps_the_live_frame(generator, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, unreachable, reachable = 0x1000, 0x1100, 0x1200
    prefix = bytes.fromhex("8b4500 85c9 7407 ebf7 e9f2000000 e9ed010000")
    raw = prefix.ljust(0x100, b"\x90") + b"\xc3" + b"\x90" * 0xff + b"\xc3"
    rows = {pc: {"address": pc, "start": hex(pc), "name": f"sub_{pc:08X}", "end": end,
                 "edits": [], "detection_method": "call_target"}
            for pc, end in ((entry, entry + len(prefix)), (unreachable, unreachable + 1),
                            (reachable, reachable + 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda pc: translator.translate_function(pc, rows[pc]))
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    bodies = {pc: batch.translate_single(pc) for pc in decoded}
    assert decoded.keys() == {entry, reachable}
    assert "cont_tail_00001009:" in bodies[entry]

    def lift(pc, instructions):
        return generator._native_alias_source(batch, rows[pc], instructions)

    changed = {**bodies, entry: bodies[entry].replace("sub_00001100();", "sub_00001200();")}
    with pytest.raises(ValueError, match="legacy alias tail has no original edge"):
        native._project_legacy_aliases(batch, changed, decoded, lift)
    archived = native._project_legacy_aliases(batch, bodies, decoded, lift)
    assert archived[entry][0] == "ebp"
    assert "cont_tail_00001009:" not in bodies[entry]
    assert "cont_tail_0000100E:" in bodies[entry]
    assert '{"ebp", &ebp, sizeof ebp}' in bodies[entry]


def test_forward_jump_over_repeated_direct_call_keeps_the_old_frame(generator, monkeypatch, tmp_path):
    from tools.recomp.translator import FunctionTranslator

    entry, sibling, callee = 0x1000, 0x100C, 0x1100
    prefix = bytes.fromhex("e8fb000000 eb0b e8f4000000 c645f8fe eb00 c3")
    raw = prefix.ljust(callee - entry, b"\x90") + b"\xc3"
    rows = {pc: {"address": pc, "start": hex(pc), "name": f"sub_{pc:08X}",
                 "end": end, "edits": [], "detection_method": "cc_boundary"}
            for pc, end in ((entry, entry + len(prefix)), (sibling, entry + len(prefix)), (callee, callee + 1))}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda pc: translator.translate_function(pc, rows[pc]))
    native = generator.native_x64_group
    decoded = {pc: native._decode_function(batch, pc) for pc in rows}
    bodies = {pc: generator.lower_exception_continuation(translator.translate_function(pc, rows[pc]))
              for pc in rows}
    assert "cont_call_00001007:" in bodies[entry]
    assert '{"ebp", &ebp, sizeof ebp}' in bodies[entry]
    assert native._has_external_resume(bodies[entry])

    def lift(pc, code):
        return generator._native_alias_source(batch, rows[pc], code)

    wrong = bodies[entry].replace("sub_00001100); /* call 0x00001100 */",
                                  "sub_0000100C); /* call 0x0000100C */", 2)
    assert wrong != bodies[entry]
    assert entry not in native._project_legacy_aliases(batch, {**bodies, entry: wrong}, decoded, lift)
    projected = dict(bodies)
    external_resumes = set()
    archived = native._project_legacy_aliases(batch, projected, decoded, lift, external_resumes=external_resumes)
    assert "cont_call_00001000:" in projected[entry]
    assert "cont_call_00001007:" not in projected[entry]
    assert not native._has_external_resume(projected[entry])
    assert external_resumes == {entry}
    assert archived[entry] == tuple(name for name, _, _ in native._FRAME_LOCAL.findall(bodies[entry]))
    result = native.generate(batch, tmp_path, {entry, sibling}, bodies, decoded=decoded, source_alias=lift)
    assert result["legacy_alias_frames"][hex(entry)] == archived[entry]
    assert "guest_00001007:" not in (tmp_path / "group.asm").read_text()
    resume = next(line for line in (tmp_path / "resume_sites.inc").read_text().splitlines()
                  if line.startswith("  {0x1000u, "))
    assert resume.split(", ")[6] == "1"


@pytest.mark.parametrize("prefix_has_direct_call", [False, True])
def test_legacy_alias_keeps_a_skipped_switch_owned_by_the_parent(generator, monkeypatch, prefix_has_direct_call):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    parent, alias = 0x1000, 0x1002
    text = bytearray(b"\x90" * 0x21)
    spans = {parent: "eb0e", alias: "eb1c", 0x1010: "83f801 77ed ff248500300000",
             0x101c: "31c0 c3", 0x1020: "c3"}
    if prefix_has_direct_call:
        spans[alias] = "e81a000000 c3"
        text += b"\xc3"
    for address, encoded in spans.items():
        data = bytes.fromhex(encoded)
        text[address - parent:address - parent + len(data)] = data
    table = pack("<2I", 0x101c, 0x1020)
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", parent, len(text), 0, len(text), True),
        generator.config.Section(".rdata", 0x3000, len(table), len(text), len(table), False),
    ])
    rows = {pc: {"address": pc, "start": hex(pc), "name": f"sub_{pc:08X}",
                 "end": 0x1021, "edits": [], "detection_method": method}
            for pc, method in ((parent, "call_target"), (alias, "tail_jump_alias"))}
    if prefix_has_direct_call:
        rows[0x1021] = {"address": 0x1021, "start": "0x1021", "name": "sub_00001021",
                        "end": 0x1022, "edits": [], "detection_method": "call_target"}
    translator = FunctionTranslator(bytes(text) + table, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda pc: translator.translate_function(pc, rows[pc]))
    native = generator.native_x64_group
    decoded = {pc: native._decode_function(batch, pc) for pc in rows}
    bodies = {pc: batch.translate_single(pc) for pc in decoded}

    def lift(pc, instructions):
        return generator._native_alias_source(batch, rows[pc], instructions)

    with pytest.raises(ValueError, match="legacy alias tail has no original edge"):
        native._project_legacy_aliases(batch, {alias: bodies[alias]}, {alias: decoded[alias]}, lift)
    result = native._project_legacy_aliases(batch, bodies, decoded, lift)
    assert result[alias][-1] == "_cont_target_00001015"
    assert "cont_tail_00001015:" not in bodies[alias]
    assert "cont_tail_00001015:" in bodies[parent]
    if prefix_has_direct_call:
        assert "cont_call_00001002:" in bodies[alias]


def test_legacy_native_return_preserves_an_inactive_indirect_call_layout(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry = 0x1000
    raw = bytes.fromhex("c3 8a4105 c3 8b4108 c3 a1f0895400 c3 85c9 7407 8b01 6a01 ff5010 c3")
    row = {"address": entry, "start": hex(entry), "end": entry + len(raw), "name": "sub_00001000",
           "detection_method": "tail_jump_alias", "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    rows = {entry: row}
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, row))
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    body = batch.translate_single(entry)
    scope = native.generate(batch, tmp_path, entry, {entry: body}, decoded=decoded,
                            source_alias=lambda address, code: generator._native_alias_source(batch, row, code))
    assert scope["legacy_alias_frames"][hex(entry)][-2:] == ("_cont_target_00001017", "_cont_esp_00001017")
    assert "guest_00001017:" not in (tmp_path / "group.asm").read_text()



@pytest.mark.parametrize("has_cpp_registration", [True, False])
def test_adjacent_cpp_frame_preserves_active_call_and_old_archive_fields(
        generator, monkeypatch, has_cpp_registration):
    from struct import pack
    from tools.recomp.translator import FunctionTranslator

    entry, prolog, thunk, personality, target = 0x1000, 0x1100, 0x1108, 0x1118, 0x1140
    info, unwind = 0x1200, 0x1240
    image = bytearray(b"\x90" * 0x260)

    def put(pc, value):
        image[pc - entry:pc - entry + len(value)] = value

    def relative(opcode, pc, destination):
        return bytes((opcode,)) + pack("<i", destination - pc - 5)

    active_call, adjacent, inactive_call = entry + 5, entry + 11, entry + 21
    put(entry, bytes.fromhex("8545fc 7405") + relative(0xe8, active_call, target) + b"\xc3")
    put(adjacent, b"\xb8" + pack("<I", thunk) + relative(0xe8, adjacent + 5, prolog)
        + bytes.fromhex("ff5010 c3"))
    put(prolog, bytes.fromhex("8be9 c3"))
    put(thunk, b"\xb8" + pack("<I", info) + relative(0xe9, thunk + 5, personality))
    put(personality, b"\xc3")
    put(target, b"\xc3")
    put(info, pack("<7I", 0x19930520 if has_cpp_registration else 0, 1, unwind, 0, 0, 0, 0))
    put(unwind, pack("<iI", -1, 0))

    ends = {entry: inactive_call + 4, prolog: prolog + 3, thunk: thunk + 10,
            personality: personality + 1, target: target + 1}
    functions = {pc: {"address": pc, "name": f"sub_{pc:08X}", "end": end, "edits": []}
                 for pc, end in ends.items()}
    functions[entry]["detection_method"] = "tail_jump_alias"
    monkeypatch.setattr(generator.config, "_SECTIONS", [
        generator.config.Section(".text", entry, len(image), 0, len(image), True)])
    translator = FunctionTranslator(bytes(image), functions, seh_prolog=prolog, seh_epilog=0,
                                    continuations=True)
    batch = SimpleNamespace(func_db=functions, translator=translator,
                            translate_single=lambda pc: translator.translate_function(pc, functions[pc]))
    native = generator.native_x64_group
    decoded = {entry: native._decode_function(batch, entry)}
    original = generator.lower_exception_continuation(batch.translate_single(entry))
    bodies = {entry: original}
    active_label = f"cont_call_{active_call:08X}:"
    inactive_label = f"cont_call_{inactive_call:08X}:"
    assert active_label in original and inactive_label in original

    def lift(pc, instructions):
        return generator._native_alias_source(batch, functions[pc], instructions)

    archived = native._project_legacy_aliases(batch, bodies, decoded, lift)
    if has_cpp_registration:
        assert archived[entry] == tuple(name for name, _, _ in native._FRAME_LOCAL.findall(original))
        assert active_label in bodies[entry] and inactive_label not in bodies[entry]
        assert archived[entry][-2:] == (f"_cont_target_{inactive_call:08X}", f"_cont_esp_{inactive_call:08X}")
        assert native._has_external_resume(original) == native._has_external_resume(bodies[entry])
    else:
        assert not archived and bodies[entry] == original


def test_legacy_alias_keeps_archived_fields_for_a_divide_skipped_by_a_jump(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, divide = 0x1000, 0x1003
    raw = bytes.fromhex("eb04 90 f7f0 90 c3")
    row = {"address": entry, "start": hex(entry), "end": entry + len(raw), "size": len(raw),
           "name": "sub_00001000", "detection_method": "tail_jump_alias", "edits": []}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    rows = {entry: row}
    translator = FunctionTranslator(raw, rows, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=rows, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, row))
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, rows)
    body = batch.translate_single(entry)
    assert "cont_call_00001003:" in body and all(ins.address != divide for ins in decoded[entry])
    scope = native.generate(batch, tmp_path, entry, {entry: body}, decoded=decoded,
                            source_alias=lambda address, code: generator._native_alias_source(batch, row, code))
    assert scope["legacy_alias_frames"][hex(entry)] == tuple(name for name, _, _ in native._FRAME_LOCAL.findall(body))
    assert set(native._divide_archive_fields(divide)) <= set(scope["legacy_alias_frames"][hex(entry)])
    assert "guest_00001003:" not in (tmp_path / "group.asm").read_text()


@pytest.mark.parametrize("scenario", ("direct", "alternate", "seh_epilogue"))
def test_legacy_tail_alias_keeps_calls_in_the_target_frame(generator, tmp_path, monkeypatch, scenario):
    from tools.recomp.translator import FunctionTranslator

    target, entry, call, helper = 0x1000, 0x1010, 0x101E, 0x1040
    alternate = scenario == "alternate"
    seh_epilogue = helper if scenario == "seh_epilogue" else 0
    raw = bytes.fromhex("eb1c c3" if alternate else "eb1c").ljust(entry - target, b"\x90")
    raw += bytes.fromhex("8b4500 85c0 74e9 ebe9" if alternate else "8b4500 e9e8ffffff")
    raw = raw.ljust(call - target, b"\x90") + bytes.fromhex("e81d000000")
    raw += bytes.fromhex("c3" if seh_epilogue else "40 c3")
    end = target + len(raw)
    raw = raw.ljust(helper - target, b"\x90") + bytes.fromhex("b801000000 c3")
    database = {
        address: {"address": address, "start": hex(address), "end": stop, "size": stop - address,
                  "name": f"sub_{address:08X}", "edits": []}
        for address, stop in ((target, end), (entry, end), (helper, target + len(raw)))
    }
    if alternate:
        database[target + 2] = {"address": target + 2, "start": hex(target + 2), "end": target + 3,
                                "size": 1, "name": "sub_00001002", "edits": []}
    database[entry]["detection_method"] = "tail_jump_alias"
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", target, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, database, seh_prolog=0, seh_epilog=seh_epilogue, continuations=True)
    batch = SimpleNamespace(func_db=database, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, database[address]))
    native = generator.native_x64_group
    decoded = native.discover(batch, entry, database)

    def lift(address, instructions):
        return generator._native_alias_source(batch, database[address], instructions)

    original, _ = generator._generate_body(batch, database[entry], verify_native=True, native_instructions=decoded[entry])
    assert "case 0x10000101EULL: goto cont_call_0000101E;" in original
    bodies = {entry: original, target: lift(target, decoded[target]), helper: batch.translate_single(helper)}
    if alternate:
        bodies[target + 2] = lift(target + 2, decoded[target + 2])
    if seh_epilogue:
        projected = dict(bodies)
        archived = native._project_legacy_aliases(batch, projected, decoded, lift)
        assert archived[entry] == tuple(row[0] for row in native._FRAME_LOCAL.findall(original))
        resume_case = "case 0x10000101EULL: goto cont_call_0000101E;"
        assert resume_case not in projected[entry] and resume_case in projected[target]
        missing_restore = {**bodies, target: bodies[target].replace(
            "    ebp = g_seh_ebp; /* read back frame from SEH helper */\n", "")}
        assert missing_restore[target] != bodies[target]
        assert native._project_legacy_aliases(batch, missing_restore, decoded, lift) == {}
        return
    scope = native.generate(batch, tmp_path, entry, bodies, decoded=decoded, source_alias=lift)
    assert scope["legacy_alias_frames"][hex(entry)] == tuple(row[0] for row in native._FRAME_LOCAL.findall(original))
    resumes = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    if alternate:
        assert "{0x1010u, 0x1000u, 0x1015u, 0x80001015u," in resumes
        assert "{0x1010u, 0x1002u, 0x1017u, 0x80001017u," in resumes
    else:
        assert "{0x1010u, 0x1000u, 0x1013u, 0x80001013u," in resumes
    helper_descriptor = 4 if alternate else 3
    assert [line.strip() for line in resumes.splitlines() if "0x101eu," in line] == [
        f"{{0x1000u, 0x1040u, 0x101eu, 0x1023u, {helper_descriptor}, 0, 0, 0, 0x0u, 0}},"]

    missing_owner = {**bodies, target: bodies[target].replace("PUSH32(esp, 0x00001023u);", "PUSH32(esp, 0);")}
    assert missing_owner[target] != bodies[target]
    assert native._project_legacy_aliases(batch, missing_owner, decoded, lift) == {}
    assert missing_owner[entry] == original


def test_native_discovery_reads_cxx_descriptor_from_inline_fs_registration(generator, monkeypatch):
    from struct import pack_into
    from tools.recomp.translator import FunctionTranslator

    parent, handler, thunk, dispatch = 0x1000, 0x1020, 0x1040, 0x1050
    info, unwind, tries, catches = 0x1060, 0x1080, 0x1090, 0x10B0
    registration = bytes.fromhex("558bec 6aff 6840100000 64a100000000 50 64892500000000 c3")
    raw = bytearray(0xC0)
    raw[:len(registration)] = registration
    raw[handler - parent] = raw[dispatch - parent] = 0xC3
    pack_into("<BIBi", raw, thunk - parent, 0xB8, info, 0xE9, dispatch - thunk - 10)
    pack_into("<7I", raw, info - parent, 0x19930520, 2, unwind, 1, tries, 0, 0)
    pack_into("<iIiI", raw, unwind - parent, -1, 0, -1, 0)
    pack_into("<iiiII", raw, tries - parent, 0, 0, 1, 1, catches)
    pack_into("<4I", raw, catches - parent, 0, 0, 0, handler)
    database = {
        address: {"address": address, "start": hex(address), "end": stop, "size": stop - address,
                  "name": f"sub_{address:08X}", "edits": []}
        for address, stop in ((parent, 0x1030), (handler, handler + 1), (thunk, thunk + 10), (dispatch, dispatch + 1))
    }
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", parent, len(raw), 0, len(raw), True)])
    native = generator.native_x64_group

    def discover(data, runtime_dispatch=False):
        translator = FunctionTranslator(bytes(data), database, seh_prolog=0, seh_epilog=0)
        batch = SimpleNamespace(func_db=database, translator=translator)
        roots = set()
        region = native.discover(batch, parent, database, runtime_dispatch=runtime_dispatch,
                                 exception_roots=roots)
        return region.keys(), roots

    assert discover(raw) == ({parent, handler}, {handler})
    assert discover(raw, runtime_dispatch=True) == ({parent, handler, thunk, dispatch}, {handler, thunk})
    broken_info = bytearray(raw)
    pack_into("<I", broken_info, info - parent, 0)
    assert discover(broken_info, runtime_dispatch=True) == ({parent}, set())
    raw[20] = 4  # The store now writes FS:[4], leaving the exception chain untouched.
    assert discover(raw, runtime_dispatch=True) == ({parent}, set())


def test_return_only_cxx_filter_projects_archived_indirect_call_without_a_loop(generator, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, parent = 0x1000, 0x1010
    code = bytes.fromhex("b808100000 c3 eb00 ff5340 c3")
    raw = code.ljust(parent - entry, b"\x90") + b"\xc3"
    database = {
        fn: {"address": fn, "start": hex(fn), "end": end, "size": end - fn,
             "name": f"sub_{fn:08X}", "edits": []}
        for fn, end in ((entry, entry + len(code)), (parent, parent + 1))
    }
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, database, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=database, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, database[address]))
    native = generator.native_x64_group
    decoded = native.discover(batch, {entry, parent}, database)
    bodies = {address: batch.translate_single(address) for address in decoded}
    original = bodies[entry]
    assert "case 0x100001008ULL: goto cont_call_00001008;" in original

    def lift(address, instructions):
        return generator._native_alias_source(batch, database[address], instructions)

    assert native._project_legacy_aliases(batch, bodies, decoded, lift) == {}
    monkeypatch.setattr(native, "_cxx_scope_targets", lambda batch, function, code, normal:
                        (entry,) if function == parent else ())
    layouts = native._project_legacy_aliases(batch, bodies, decoded, lift)
    assert layouts[entry][-2:] == ("_cont_target_00001008", "_cont_esp_00001008")
    assert "cont_call_00001008" not in bodies[entry]
    assert "eax = 0x1008;" in bodies[entry]


def test_return_only_cxx_filter_keeps_its_inherited_archive_field(generator, tmp_path, monkeypatch):
    from tools.recomp.translator import FunctionTranslator

    entry, parent = 0x1000, 0x1010
    code = bytes.fromhex("b8decaf100 c3 8b45fc f7f1 75f9 c3")
    raw = code.ljust(parent - entry, b'\x90') + b'\xc3'
    row = {"address": entry, "start": hex(entry), "end": entry + len(code), "size": len(code),
           "name": "sub_00001000", "detection_method": "tail_jump_alias", "edits": []}
    root = {"address": parent, "start": hex(parent), "end": parent + 1, "size": 1,
            "name": "sub_00001010", "edits": []}
    database = {entry: row, parent: root}
    monkeypatch.setattr(generator.config, "_SECTIONS",
                        [generator.config.Section(".text", entry, len(raw), 0, len(raw), True)])
    translator = FunctionTranslator(raw, database, seh_prolog=0, seh_epilog=0, continuations=True)
    batch = SimpleNamespace(func_db=database, translator=translator,
                            translate_single=lambda address: translator.translate_function(address, database[address]))
    native = generator.native_x64_group
    roots = {entry, parent}
    decoded = native.discover(batch, roots, database)
    bodies = {address: batch.translate_single(address) for address in roots}

    def lift(address, instructions):
        return generator._native_alias_source(batch, database[address], instructions)

    with pytest.raises(ValueError, match="legacy alias local remains active"):
        native.generate(batch, tmp_path, roots, bodies, decoded=decoded, source_alias=lift)
    monkeypatch.setattr(native, "_cxx_scope_targets", lambda batch, function, code, normal:
                        (entry,) if function == parent else ())
    scope = native.generate(batch, tmp_path, roots, bodies, decoded=decoded, source_alias=lift)
    assert scope["legacy_alias_frames"][hex(entry)] == (
        "ebp", "_flags", "_cf", "_cont_fault_code_00001009", "_cont_fault_address_00001009",
        "_cont_fault_ebp_00001009", "_cont_fault_result_00001009",
    )
    assembly = (tmp_path / "group.asm").read_text(encoding="utf-8")
    assert "guest_00001006:" not in assembly and "guest_00001009:" not in assembly
    resumes = (tmp_path / "resume_sites.inc").read_text(encoding="utf-8")
    assert '{"ebp", offsetof(NativeGroupActivation, locals[6]), sizeof(uint32_t)}' in resumes
    assert "0x1000u, 0, 7, 512, 0, 0, 0, 0" in resumes
    changed = dict(bodies)
    changed[entry] = changed[entry].replace("ebp = g_seh_ebp;", "ebp = g_ebp;")
    with pytest.raises(ValueError, match="legacy alias local remains active.*ebp"):
        native.generate(batch, tmp_path, roots, changed, decoded=decoded, source_alias=lift)
