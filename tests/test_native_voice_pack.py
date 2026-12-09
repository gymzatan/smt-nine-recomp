"""Compare the original voice pack with its shared native entry at real access boundaries."""
from pathlib import Path
import json
import re
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def pack_edit():
    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(q for q in recipe["functions"] if q["name"] == "sub_002A695C")
    return row, next(e for e in row["edits"] if e[1].startswith("loc_002A6ACA:") and "smt9_voice_pack" in e[2])


def test_native_pack_uses_one_call_and_preserves_resume_labels():
    _, edit = pack_edit()
    original, native = edit[1:3]
    labels = re.findall(r"cpu_resume_([0-9A-F]+):", original)
    assert len(labels) == 46
    assert re.findall(r"cpu_resume_([0-9A-F]+):", native) == labels
    assert native.count("smt9_voice_pack(") == 1
    entries = re.findall(r"cpu_resume_([0-9A-F]+): _pack_entry = (\d+)u; goto voice_pack_call;", native)
    assert entries == [(label, str(index)) for index, label in enumerate(labels)]
    assert native.count("voice_pack_call: ;") == 1
    assert "MEM32(" not in native


def test_native_pack_original_aliases_resume_faults_and_actual_mmio_decoder(tmp_path):
    compiler, assembler = shutil.which("cl"), shutil.which("ml64")
    assert compiler and assembler, "requires the existing x64 MSVC environment"
    _, edit = pack_edit()
    original = edit[1]
    entries = re.findall(r"cpu_resume_([0-9A-F]+):", original)
    template = (ROOT / "game/tests/native_voice_pack.c.inc").read_text(encoding="utf-8")
    text = template.replace("/* ORIGINAL_VOICE_PACK */", original)
    text = text.replace("/* NATIVE_VOICE_PACK */", edit[2])
    text = text.replace("/* RESTORE_ENTRIES */", ",".join("0x" + q + "u" for q in entries))
    cases = [f"case 0x{entry}u: goto cpu_resume_{entry};" for entry in entries]
    dispatch = "\n".join(["switch (resume_entry) {", "case 0: break;", *cases, "default: abort();", "}"])
    text = text.replace("/* RESTORE_SWITCH */", dispatch)
    source = tmp_path / "native_voice_pack.c"
    source.write_text(text, encoding="utf-8")
    # Consume the production decoder itself, including its original helpers;
    # no test decoder or opcode table is maintained in parallel.
    decoder = (ROOT / "vendor/xboxrecomp/src/nv2a/nv2a_mmio_hook.c").read_text(encoding="utf-8")
    start = decoder.index("static uint64_t *ctx_reg64")
    end = decoder.index("\n/* ============================================================\n * Public API", start)
    (tmp_path / "actual_mmio_decoder.c.inc").write_text("static int g_mmio_read_count,g_mmio_write_count,g_mmio_decode_fail;\n" + decoder[start:end], encoding="utf-8")
    obj, exe = tmp_path / "native_matrix.obj", tmp_path / "native_voice_pack.exe"
    subprocess.run([assembler, "/nologo", "/c", "/Fo" + str(obj), str(ROOT / "game/src/native_matrix.asm")], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([compiler, "/nologo", "/O2", "/Ob2", "/MD", "/I" + str(ROOT / "config"), "/I" + str(ROOT / "vendor/xboxrecomp/src"), str(source), str(obj), str(ROOT / "vendor/xboxrecomp/src/kernel/recomp_continuation.c"), "/Fe:" + str(exe)], cwd=tmp_path, check=True, capture_output=True)
    result = subprocess.run([str(exe)], cwd=tmp_path, check=True, capture_output=True, text=True)
    assert "checks=686" in result.stdout
    assert "all46resume entries" in result.stdout
    assert "actualNOACCESS-MMIO decoder13MOV passes" in result.stdout


def lane_tail_edit():
    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(q for q in recipe["functions"] if q["name"] == "sub_002A695C")
    return next(e for e in row["edits"]
                if e[1].startswith("loc_002A6ABD:") and "smt9_voice_lane_tail" in e[2])


def test_native_lane_tail_preserves_original_restore_entries_and_store_branch():
    edit = lane_tail_edit()
    original, native = edit[1:3]
    labels = re.findall(r"cpu_resume_([0-9A-F]+):", original)
    assert labels == ["002A6ABD", "002A6ABE", "002A6AC1", "002A6AC4"]
    assert re.findall(r"cpu_resume_([0-9A-F]+):", native) == labels
    assert native.count("smt9_voice_lane_tail(") == 1
    assert native.count("guest_cpu_yield();") == original.count("guest_cpu_yield();") == 1
    # Direct restore into the store or JB must retain the original C edges.
    assert "cpu_resume_002A6AC1: ;\n    MEM32(ebp + -4) = esi;" in native
    assert "cpu_resume_002A6AC4:" in native


def test_native_lane_tail_actual_windows_faults_mutable_flags_and_saved_fields(tmp_path):
    import sys
    sys.path.insert(0, str(ROOT / "tools"))
    import model_continuation as mc

    compiler, assembler = shutil.which("cl"), shutil.which("ml64")
    assert compiler and assembler, "requires the existing x64 MSVC environment"
    original, native = lane_tail_edit()[1:3]
    name = "sub_002A695C"
    fields = mc._fields(name)
    assert len(fields) == 15

    def lower_tail(tail):
        # Use the normal continuation lowering and its real 15-field layout.
        extra_initializers = "\n".join(
            f"    uint32_t {key} = 0;" for key in mc.EXTRA_FIELDS[name]
        )
        enter = (
            "    uint64_t _cont_resume = recomp_cont_enter("
            "&_cont_frame, 0x002A695Cu, _cont_locals, 15);\n"
        )
        envelope = (
            "    uint32_t ebp = 0;\n    ebp = g_ebp;\n"
            f"{mc._ORIGINAL_FLAGS}\n{extra_initializers}\n"
            f"{mc._table(fields)}{enter}/* TAIL_BEGIN */\n{tail}"
        )
        lowered = mc.lower(envelope, name).split("/* TAIL_BEGIN */\n", 1)[1]
        lowered = lowered.replace(
            "recomp_cont_site(&_cont_state.frame, 0x2002A6A11ULL);",
            "_cont_state.frame.site = 0x2002A6A11ULL;",
        )
        lowered = lowered.replace("goto loc_002A6A11;", "return 1;")
        lowered = lowered.replace("goto loc_002A6ACA;", "return 0;")
        return lowered + "return 0;\n"

    function_parts = []
    for label, tail in [("baseline", original), ("candidate", native)]:
        function_parts.append(
            f"__declspec(noinline) static int {label}(unsigned entry)\n"
            "{\n"
            "    switch (entry) {\n"
            "    case 1: goto cpu_resume_002A6ABE;\n"
            "    case 2: goto cpu_resume_002A6AC1;\n"
            "    case 3: goto cpu_resume_002A6AC4;\n"
            "    }\n"
            f"{lower_tail(tail)}}}\n"
        )
    functions = "\n".join(function_parts)
    template = (ROOT / "game/tests/native_voice_lane_tail.c.inc").read_text(encoding="utf-8")
    source = tmp_path / "native_voice_lane_tail.c"
    source.write_text(
        template.replace("/* FRAME */", mc.declarations(name))
        .replace("/* FUNCTIONS */", functions),
        encoding="utf-8",
    )
    obj = tmp_path / "native_matrix.obj"
    exe = tmp_path / "native_voice_lane_tail.exe"
    assemble_command = [
        assembler, "/nologo", "/c", "/I" + str(ROOT / "game/src"),
        "/Fo" + str(obj), str(ROOT / "game/src/native_matrix.asm"),
    ]
    compile_command = [
        compiler, "/nologo", "/O2", "/MD", "/I" + str(ROOT / "config"),
        "/I" + str(ROOT / "vendor/xboxrecomp/src"), str(source), str(obj),
        "/Fe:" + str(exe), "/link", "/OPT:NOICF",
    ]
    subprocess.run(assemble_command, cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(compile_command, cwd=tmp_path, check=True, capture_output=True)
    result = subprocess.run(
        [str(exe)], cwd=tmp_path, check=True, capture_output=True, text=True
    )
    assert "PASS 10240 paired tails, 6144 protected-store pairs" in result.stdout
    assert "four restore entries, repeated AV and mutable flags/locals" in result.stdout
