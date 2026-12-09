"""The Windows audio worker clips before scaling and honors its rounding mode."""
from pathlib import Path
import subprocess


def test_mix_samples_clip_and_round(tmp_path):
    include = Path(__file__).resolve().parents[2] / "src/apu"
    source = tmp_path / "pcm.c"
    source.write_text(r'''
#include "fpconv.h"
#include <assert.h>
#include <fenv.h>
#include <float.h>

int main(void)
{
    float samples[] = { FLT_MAX, -FLT_MAX, 0x1p-24f, -0x1p-24f };
    const int modes[] = { FE_TONEAREST, FE_DOWNWARD, FE_UPWARD, FE_TOWARDZERO };
    for (unsigned i = 0; i < sizeof(modes) / sizeof(modes[0]); ++i) {
        uint32_t output[4];
        assert(fesetround(modes[i]) == 0);
        assert(feclearexcept(FE_ALL_EXCEPT) == 0);
        float_quad_to_24b(output, samples);
        assert(!fetestexcept(FE_OVERFLOW));
        assert(output[0] == 0x7fffff && output[1] == 0x800000);
        assert(output[2] == (modes[i] == FE_UPWARD ? 1u : 0u));
        assert(output[3] == (modes[i] == FE_DOWNWARD ? 0xffffffu : 0u));
    }
    return 0;
}
''', encoding="utf-8")
    exe = tmp_path / "pcm.exe"
    subprocess.run(["cl", "/nologo", "/O2", "/fp:strict", "/std:c11", "/MD",
                    f"/I{include}", str(source), f"/Fe:{exe}"], cwd=tmp_path, check=True)
    subprocess.run([str(exe)], cwd=tmp_path, check=True)
