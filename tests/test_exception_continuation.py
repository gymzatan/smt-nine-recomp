"""Guest catch transfer retains callers and supports their existing checkpoints."""
from pathlib import Path
import shutil,subprocess
ROOT=Path(__file__).resolve().parents[1]

def test_exception_transfer_preserves_callers_and_checkpoint(tmp_path):
    compiler=shutil.which('cl');assert compiler
    exe=tmp_path/'exception_continuation.exe'
    result=subprocess.run([compiler,'/nologo','/O2',
        '/I'+str(ROOT/'vendor/xboxrecomp/src'),
        str(ROOT/'game/tests/data/exception_continuation.c'),
        str(ROOT/'vendor/xboxrecomp/src/kernel/recomp_continuation.c'),
        '/Fe:'+str(exe)],cwd=tmp_path,capture_output=True,text=True)
    assert result.returncode==0,result.stdout+result.stderr
    assert subprocess.run([str(exe)],cwd=tmp_path).returncode==0
    assert subprocess.run([str(exe),'missing-owner'],cwd=tmp_path).returncode==5


def test_native_group_index_colliding_continuation_keys(tmp_path):
    source = tmp_path / "index.c"
    source.write_text(r"""
#include <assert.h>
#include "native_group_index.h"

int main(void) {
    NativeGroupIndex index;
    for (size_t n = 10; n <= 640; n *= 2) {
        assert(native_group_index_allocate(&index, n));
        /* Vary the owner of the same return address. Start at the last slot
         * so the collision chain wraps around the table. */
        uint64_t key = 0x29d860;
        while (native_group_index_slot(&index, key) != &index.slots[index.mask])
            key += UINT64_C(1) << 32;
        const uint64_t stride = (uint64_t)(index.mask + 1) << 32;
        for (size_t i = 0; i < n; ++i)
            native_group_index_add(&index, key + i * stride, i + 1);
        assert(!native_group_index_find(&index, key + n * stride));
        assert(!native_group_index_find(&index, 0));
        for (size_t i = 0; i < n; ++i) {
            native_group_index_add(&index, key + i * stride, n + 1);
            assert(native_group_index_find(&index, key + i * stride) == i + 1);
        }
        free(index.slots);
    }
    return 0;
}
""", encoding="ascii")
    exe = tmp_path / "index.exe"
    subprocess.run(["cl", "/nologo", "/O2", "/std:c11", "/I" + str(ROOT / "game/src"),
                    str(source), "/Fe:" + str(exe)], cwd=tmp_path, check=True)
    subprocess.run([str(exe)], cwd=tmp_path, check=True, timeout=10)
