from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from matrix_inverse import forward_register_results


def test_result_is_published_before_popping_the_original_stack():
    body = (
        "    fp_st1() = RECOMP_FP_PC(fp_st1() - fp_top());"
        " recomp_fp_commit((unsigned)(&(fp_st1()) - g_fp_stack)); fp_pop();"
    )
    result = forward_register_results(body)
    assert "double *const _fp_slot = &fp_st1();" in result
    assert "double _fp_value = RECOMP_FP_PC(*_fp_slot - fp_top());" in result
    assert result.index("*_fp_slot = _fp_value;") < result.index("recomp_fp_commit_value(")
    assert result.index("recomp_fp_commit_value(") < result.index("fp_pop();")


@pytest.mark.parametrize("operand, committed_slot", [
    ("MEMF(eax)", "fp_top()"),
    ("fp_st1()", "fp_st1()"),
])
def test_memory_operand_and_mismatched_destination_keep_the_original_operation(operand, committed_slot):
    body = (
        f"    fp_top() = RECOMP_FP_PC(fp_top() * {operand});"
        f" recomp_fp_commit((unsigned)(&({committed_slot}) - g_fp_stack));"
    )
    assert forward_register_results(body) == body
