"""Exercise the same floating compare helper used by generated game code."""
from pathlib import Path
import shutil,subprocess

ROOT=Path(__file__).resolve().parents[1]

def test_native_fcmp_operands_and_status(tmp_path):
    compiler=shutil.which('cl')
    assert compiler,'requires the existing x64 MSVC environment'
    exe=tmp_path/'native_fcmp_test.exe'
    subprocess.run([compiler,'/nologo','/O2','/D_CRT_SECURE_NO_WARNINGS',
                   '/I'+str(ROOT/'config'),'/I'+str(ROOT/'vendor/xboxrecomp/src'),
                   str(ROOT/'game/tests/native_fcmp_test.c'),'/Fe:'+str(exe)],
                   cwd=tmp_path,check=True,capture_output=True)
    subprocess.run([str(exe)],cwd=tmp_path,check=True,capture_output=True)


def test_pose_key_compare_widened_memory_operands(tmp_path):
    assembler = shutil.which("ml64")
    compiler = shutil.which("cl")
    assert assembler and compiler, "requires the existing x64 MSVC environment"
    source = ROOT / "game" / "src"
    obj = tmp_path / "native_matrix.obj"
    exe = tmp_path / "pose_key_compare.exe"
    subprocess.run([assembler, "/nologo", "/c", "/I" + str(source),
                    "/Fo" + str(obj), str(source / "native_matrix.asm")],
                   cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([compiler, "/nologo", "/O2", "/fp:strict",
                    "/I" + str(ROOT / "config"), "/I" + str(ROOT / "vendor/xboxrecomp/src"),
                    str(ROOT / "game/tests/pose_key_compare.c"), str(obj), "/Fe:" + str(exe)],
                   cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([str(exe)], cwd=tmp_path, check=True, capture_output=True)
