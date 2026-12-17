"""Street grid lowering retains architectural publication boundaries."""
from pathlib import Path
from types import SimpleNamespace
import hashlib
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import street_grid


def test_other_functions_keep_the_original_body():
    assert street_grid.lower('unchanged', 'sub_other') == 'unchanged'


def test_street_scope_rejects_an_unverified_region():
    body = ('loc_000F51C0:\nchanged\n'
            '    if ((((g_eflags & 0x80u) != 0) != ((g_eflags & 0x800u) != 0))) { recomp_cont_site')
    with pytest.raises(ValueError, match='verified input'):
        street_grid.lower(body, 'sub_000F5140')


def test_original_tls_publications_remain_at_each_boundary(monkeypatch):
    region = 'loc_000F51C0: ;\n'
    for label in ('000F51C0', '000F520A', '000F5250'):
        region += (f'    uint32_t _block_{label}_eax = eax;\n'
                   f'    eax = _block_{label}_eax; ecx = _block_{label}_ecx;\n'
                   f'loc_{label}_boundary: ;\n')
    monkeypatch.setattr(street_grid, 'REGION_SHA256', hashlib.sha256(region.encode()).hexdigest())
    ending = '    if ((((g_eflags & 0x80u) != 0) != ((g_eflags & 0x800u) != 0))) { recomp_cont_site'
    result = street_grid._lower_first_pass(region + ending)
    assert result.startswith('loc_000F51C0: ;\n    uint32_t _loop_eax=eax,')
    assert result.index('int _loop_g_fp_top=g_fp_top;') < result.index('eax=_loop_eax;')
    assert 'eax=_loop_eax;ecx=_loop_ecx;edx=_loop_edx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\nloc_000F51C0_boundary' in result
    assert 'eax=_loop_eax;edx=_loop_edx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\nloc_000F520A_boundary' in result
    assert 'ecx=_loop_ecx;esp=_loop_esp;g_fp_top=_loop_g_fp_top;\nloc_000F5250_boundary' in result
    assert '_block_' not in result
    assert result.endswith(ending)


def precision_body(monkeypatch):
    parts = []
    identities = []
    for name, start, end, _ in street_grid.PRECISION_REGIONS:
        region = "    value = RECOMP_FP_PC(value + source);\n" * 8
        identities.append((name, start, end, hashlib.sha256(region.encode()).hexdigest()))
        parts.append(start + region + end + "\n")
    monkeypatch.setattr(street_grid, "PRECISION_REGIONS", tuple(identities))
    return "".join(parts)


def test_precision_modes_initialize_after_both_original_labels(monkeypatch):
    body = precision_body(monkeypatch)
    result = street_grid._cache_precision(body)
    for name, start, end, _ in street_grid.PRECISION_REGIONS:
        mode = "_fp_pc_mode_" + name
        region = result.split(start, 1)[1].split(end, 1)[0]
        assert region.startswith("    const unsigned " + mode + "=g_fp_control_word&0x300u;\n")
        assert region.count("RECOMP_FP_PC_MODE(" + mode + ", ") == 8
        assert region.count("g_fp_control_word") == 1
    assert "RECOMP_FP_PC(" not in result
    assert "recomp_fp_round24" not in result


def test_precision_rejects_changed_or_missing_original_region(monkeypatch):
    body = precision_body(monkeypatch)
    with pytest.raises(ValueError, match="precision region differs"):
        street_grid._cache_precision(body.replace("value + source", "value - source", 1))
    with pytest.raises(ValueError):
        street_grid._cache_precision(body.replace("loc_000F5355", "loc_changed", 1))


def test_forwarded_value_is_published_before_each_following_access():
    def multiply(pc):
        return (f'    g_fp_instruction_pointer = 0x000{pc}u; g_fp_opcode = 0x4Cu;\n'
                '    fp_top() = RECOMP_FP_PC_MODE(_fp_pc_mode_F52F9, fp_top() * MEMF(eax));'
                ' recomp_fp_commit((unsigned)(&(fp_top()) - g_fp_stack)); /* fmul */\n')

    store = '    MEM32(esp + 0x30) = eax;\n'
    source = multiply('F530F') + store + multiply('F5316') + multiply('F5321')
    result = street_grid.STACK_ARITHMETIC.sub(street_grid._forward_stack_result, source)
    publish = '*grid_slot_F530F = grid_value_F530F; recomp_fp_commit((unsigned)(grid_slot_F530F - g_fp_stack));'
    assert result.count('double *const grid_slot_F530F = &fp_top();') == 1
    assert result.count('grid_value_F530F * MEMF(eax)') == 2
    assert result.count(publish) == 3
    assert result.index(publish) < result.index(store) < result.index('0x000F5316u')
    other = multiply('F5342')
    assert street_grid.STACK_ARITHMETIC.sub(street_grid._forward_stack_result, other) == other


def test_generation_applies_precision_lowering_at_the_existing_entry(tmp_path, monkeypatch):
    import importlib.util
    import json
    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location("grid_project_generator", root / "tools/generate.py")
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    entries = "".join(f"loc_000{pc}: ;\n" for pc in ("F5182", "F51B0", "F51C0", "F527D", "F52A1", "F52B0"))
    body = ("void sub_000F5140(void)\n{\n" + entries + precision_body(monkeypatch)
            + "loc_000F5416: ;\ncont_call_000F541B: ;\n}")
    calls = []
    def first_pass(original):
        calls.append(original)
        return original
    monkeypatch.setattr(street_grid, "_lower_first_pass", first_pass)
    (tmp_path / "config").mkdir()
    recipe = {"trace_functions": [], "manual_protected": [], "unresolved_stops": [], "dispatch": [],
              "functions": [{"address": 0xF5140, "name": "sub_000F5140", "file": "grid.c", "edits": []}]}
    (tmp_path / "config/codegen.json").write_text(json.dumps(recipe))
    (tmp_path / "config/recomp_types.h").write_text("/* fixture */")
    image = tmp_path / "game.xbe"
    image.write_bytes(b"fixture")
    class Batch:
        def __init__(self, *args, **kwargs):
            self.translator = SimpleNamespace()
        def translate_single(self, address):
            assert address == 0xF5140
            return body
        def _write_dispatch_table(self, rows, path, header):
            Path(path).write_text("/* dispatch */")
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    monkeypatch.setattr(generator, "BatchTranslator", Batch)
    monkeypatch.setattr(generator.config, "configure_from_xbe", lambda path: None)
    def emit_stub(source, destination, *, identity_ram=None):
        assert source == image
        assert identity_ram is None
        assembly = b"; fixture"
        (destination / "second_pass.asm").write_bytes(assembly)
        return {"asm_sha256": hashlib.sha256(assembly).hexdigest()}
    monkeypatch.setattr(generator.street_native_asm, "generate", emit_stub)
    receipt = generator.generate(image, tmp_path / "generated")
    assert receipt["native_street"]["asm_sha256"] == receipt["files"]["second_pass.asm"]
    result = (tmp_path / "generated/grid.c").read_text()
    assert result.count("run_grid_second(") == 8
    assert len(calls) == 1
    assert result.count("RECOMP_FP_PC_MODE(") == 16
    assert result.count("const unsigned _fp_pc_mode_") == 2


def test_sdk_encoding_matches_the_complete_parent_tested_regions():
    import json
    fixture = Path(__file__).parent / "fixtures/sdk_encoding_regions.json"
    rows = json.loads(fixture.read_text(encoding="utf-8"))["regions"]
    source = "".join(row["entry"] + row["before"] + row["exit"] + "\n" for row in rows)
    expected = "".join(row["entry"] + row["after"] + row["exit"] + "\n" for row in rows)
    result = street_grid.lower(source, "sub_002FB320")
    assert result == expected
    assert street_grid.lower(source, "sub_other") == source
    # A memory access inserted in a run is no longer the reviewed straight path.
    with pytest.raises(ValueError, match="SDK encoding arithmetic region differs"):
        street_grid.lower(source.replace("    _cf = 0;", "    eax = MEM32(esi);\n    _cf = 0;", 1), "sub_002FB320")
    with pytest.raises(ValueError):
        street_grid.lower(source.replace(rows[0]["exit"], "changed exit", 1), "sub_002FB320")


def constant_stack_fixture(name):
    import json
    fixture = Path(__file__).parent / "fixtures/model_constant_stack_pairs.json"
    return [row for row in json.loads(fixture.read_text(encoding="utf-8"))["pairs"]
            if row["function"] == name]


@pytest.mark.parametrize("name,count", [("sub_002211A0", 8), ("sub_00220ED1", 9)])
def test_constant_stack_pairs_match_the_real_full_tree_candidate(name, count):
    rows = constant_stack_fixture(name)
    source = "\n".join(row["before"] for row in rows)
    expected = "\n".join(row["after"] for row in rows)
    assert len(rows) == count
    result = street_grid.lower(source, name)
    assert result == expected
    assert street_grid.lower(source, "sub_other") == source
    assert result.count("recomp_fp_commit_value(g_fp_top,") == count
    assert result.count("g_fp_instruction_pointer =") == count
    assert result.count("MEMF(") == count


@pytest.mark.parametrize("boundary", [
    "    eax = MEM32(esi);", "    guest_cpu_yield();", "loc_12345678: ;",
    "    RECOMP_ABI_CALL(0x1234u, sub_other);",
    "    recomp_cont_site(&frame, 123);",
])
def test_constant_stack_pairs_reject_an_intervening_observer(boundary):
    name = "sub_002211A0"
    source = "\n".join(row["before"] for row in constant_stack_fixture(name))
    changed = source.replace("\n    g_fp_instruction_pointer", "\n" + boundary + "\n    g_fp_instruction_pointer", 1)
    with pytest.raises(ValueError, match="Original constant stack pairs changed"):
        street_grid.lower(changed, name)


@pytest.mark.parametrize("replacement", ["MEMF(eax)", "2.0"])
def test_constant_stack_pairs_never_fold_a_faulting_or_other_push(replacement):
    name = "sub_00220ED1"
    source = "\n".join(row["before"] for row in constant_stack_fixture(name))
    with pytest.raises(ValueError, match="Original constant stack pairs changed"):
        street_grid.lower(source.replace("fp_push(0.0)", "fp_push(" + replacement + ")", 1), name)


def test_real_generation_keeps_all_seventeen_constant_stack_pairs(tmp_path, monkeypatch):
    import importlib.util
    import json
    import os
    import shutil
    root = Path(__file__).resolve().parents[1]
    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(root / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip("requires original runtime/native_game.xbe")
    spec = importlib.util.spec_from_file_location("model_stack_project_generator", root / "tools/generate.py")
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    metadata = tmp_path / "config"
    metadata.mkdir()
    recipe = json.loads((root / "config/codegen.json").read_text())
    selected = set(street_grid.CONSTANT_STACK_PAIR_INPUTS)
    recipe["functions"] = [row for row in recipe["functions"] if row["name"] in selected]
    assert len(recipe["functions"]) == 2
    recipe["dispatch"] = []
    recipe["unresolved_stops"] = []
    (metadata / "codegen.json").write_text(json.dumps(recipe))
    for filename in ("functions.json", "labels.json", "identified_functions.json", "abi_functions.json", "recomp_types.h"):
        shutil.copyfile(root / "config" / filename, metadata / filename)
    monkeypatch.setattr(generator, "ROOT", tmp_path)
    generator.generate(image, tmp_path / "generated")
    for row in recipe["functions"]:
        result = (tmp_path / "generated" / row["file"]).read_text(encoding="utf-8")
        for pair in constant_stack_fixture(row["name"]):
            assert pair["after"] in result
            assert pair["before"] not in result


def test_sine_fault_operands_survive_until_both_guest_return_reads(tmp_path):
    import os
    import street_native_asm

    root = Path(__file__).resolve().parents[1]
    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(root / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip("requires the local game image")
    street_native_asm.generate(image, tmp_path)
    assembly = (tmp_path / "second_pass.asm").read_text()
    for site in ("F52F4", "F5350"):
        call = assembly.split(f"gsp_mem_000{site} LABEL BYTE\n")[1].split(" call sine_body")[0]
        assert call.endswith(f" setc r13b\nPUBLIC grid_crt_begin_{site}\ngrid_crt_begin_{site} LABEL BYTE\n")
    # R9D must still describe the last completed operation at the restore,
    # POP and RET memory sites, including the alternate control-word path.
    tail = assembly.split("gsp_crt_E49B LABEL BYTE\n")[1].split(" mov r10d,DWORD PTR [r15+r12]")[0]
    assert [op.strip() for op in tail.splitlines() if "r9" in op] == [
        "movzx r9d,ax", "movzx r9d,ax", "movzx r9d,ax",
        "mov [r14+608],r9d", "movzx r9d,WORD PTR [r15+r12]", "cmp r9w,27fh",
    ]
    assert "gsp_sine_unsupported_callback::\n mov [r14+608],r9d" in tail
    assert "gsp_crt_return_pop LABEL BYTE" in tail and "gsp_crt_return_ret LABEL BYTE" in tail


def test_grid_poll_keeps_the_original_comparison_on_both_exits(tmp_path):
    import os
    import street_native_asm

    root = Path(__file__).resolve().parents[1]
    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", str(root / "runtime/native_game.xbe")))
    if not image.is_file():
        pytest.skip("requires the local game image")
    street_native_asm.generate(image, tmp_path)
    assembly = (tmp_path / "second_pass.asm").read_text()
    for site, target, comparison in (
        ("F5265", "F51C0", "edi,0A0h"), ("F5277", "F51B0", "eax,03Ch"),
        ("F5402", "F52B0", "edi,0A0h"), ("F5410", "F52A1", "ecx,03Ch"),
    ):
        poll = assembly.split(f"gsp_{site}:", 1)[1].split(f" jmp gsp_{target}\n", 1)[0]
        before, after = poll.split(" call grid_poll\n")
        assert f" mov r13d,edx\n mov DWORD PTR [rsp+568],0{target}h" in before
        assert f"gsp_poll_return_{site} LABEL BYTE\n test eax,eax\n jne poll_stop_{target}" in after
        stop = assembly.split(f"poll_stop_{target}:\n", 1)[1].split(" jmp publish\n", 1)[0]
        for exit_path in (after, stop):
            assert exit_path.endswith(f" mov eax,[rsp+544]\n mov ecx,[rsp+548]\n mov edx,r13d\n cmp {comparison}\n")
        assert "pushfq" not in poll and "[rsp+560]" not in poll + stop
