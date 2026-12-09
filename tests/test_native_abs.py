"""Keep the original signed-abs flags, guest read, and caller contract."""

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
FUNCTION = "sub_00239FDB"


def original_and_native_bodies():
    sys.path.insert(0, str(ROOT / "tools"))
    import generate

    image = Path(os.environ.get("NINE_TEST_GAME_IMAGE", ROOT / "runtime/native_game.xbe"))
    if not image.is_file():
        pytest.skip("requires the local original XBE")

    recipe = json.loads((ROOT / "config/codegen.json").read_text(encoding="utf-8"))
    row = next(item for item in recipe["functions"] if item["name"] == FUNCTION)
    metadata = ROOT / "config"
    generate.config.configure_from_xbe(str(image))
    batch = generate.BatchTranslator(
        str(image),
        *(str(metadata / name) for name in (
            "functions.json", "labels.json", "identified_functions.json", "abi_functions.json"
        )),
        continuations=True,
        trace_functions={int(address, 16) for address in recipe["trace_functions"]},
        protected_function_starts=set(recipe["manual_protected"]),
    )
    translated = batch.translate_single(row["address"])
    definition = re.search(r"^void \w+\(void\)\n\{", translated, re.MULTILINE)
    assert definition
    raw = re.sub(
        r"^void \w+\(void\)",
        f"void {FUNCTION}(void)",
        translated[definition.start():].strip(),
        count=1,
    )
    raw = generate.normalize(raw)
    original_row = copy.deepcopy(row)
    original_row["edits"] = []
    before = generate.lower_exception_continuation(
        generate.apply_project_edits(raw, original_row)
    )
    after = generate.lower_exception_continuation(generate.apply_project_edits(raw, row))
    assert "smt9_abs32_result_flags" not in before
    assert "smt9_abs32_result_flags" in after
    return before, after


def checked_run(command, directory, environment):
    result = subprocess.run(
        command,
        cwd=directory,
        env=environment,
        capture_output=True,
        text=True,
        errors="replace",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native flags and VEH fixture")
def test_original_abs_flags_and_read_retry(tmp_path):
    before, after = original_and_native_bodies()
    sys.path.insert(0, str(ROOT / "tools"))
    from common import visual_studio

    _, _, environment = visual_studio()
    compiler = shutil.which("cl", path=environment["PATH"])
    assembler = shutil.which("ml64", path=environment["PATH"])
    assert compiler and assembler, "requires the existing x64 MSVC environment"

    prefix = (
        '#define RECOMP_GENERATED_CODE\n#include "recomp_types.h"\n'
        '#include "kernel/recomp_continuation.h"\n'
    )
    sources = []
    for name, body in (("baseline", before), ("candidate", after)):
        source = tmp_path / f"{name}.c"
        source.write_text(
            prefix + body.replace(f"void {FUNCTION}(void)", f"void {name}(void)", 1),
            encoding="utf-8",
        )
        sources.append(str(source))

    native_object = tmp_path / "native_matrix.obj"
    checked_run(
        [assembler, "/nologo", "/c", "/Fo" + str(native_object),
         str(ROOT / "game/src/native_matrix.asm")],
        tmp_path,
        environment,
    )
    executable = tmp_path / "native_abs.exe"
    checked_run(
        [compiler, "/nologo", "/O2", "/Gy", "/MD", "/utf-8",
         "/I" + str(ROOT / "config"), "/I" + str(ROOT / "vendor/xboxrecomp/src"),
         str(ROOT / "game/tests/native_abs.c"), *sources,
         str(ROOT / "vendor/xboxrecomp/src/kernel/recomp_continuation.c"),
         str(native_object), "/Fe:" + str(executable), "/link", "/OPT:NOICF"],
        tmp_path,
        environment,
    )
    output = checked_run([str(executable)], tmp_path, environment)
    assert "PASS 128694 complete GPR/RAM/MXCSR pairs" in output
    assert "PASS 704 actual read faults and same-instruction retries" in output
