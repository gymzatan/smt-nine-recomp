"""Forward native floating-point results in the game's matrix inverse."""
import re


# A guest memory operand or another expression can have side effects. Only
# match the lifter's two-register form, including its matching commit slot.
STACK_OPERAND = r"(?:fp_top\(\)|fp_st1\(\)|g_fp_stack\[\(g_fp_top \+ [2-6]\) & 7\])"
REGISTER_ARITHMETIC = re.compile(
    r"^    (?P<target>fp_top\(\)|fp_st1\(\)) = RECOMP_FP_PC\("
    rf"(?P=target) (?P<operator>[+*/-]) (?P<operand>{STACK_OPERAND})\);"
    r" recomp_fp_commit\(\(unsigned\)\(&\((?P=target)\) - g_fp_stack\)\);",
    re.MULTILINE,
)


def _forward_result(match):
    target, operator, operand = match.groups()
    return (
        f"    {{ double *const _fp_slot = &{target};\n"
        f"      double _fp_value = RECOMP_FP_PC(*_fp_slot {operator} {operand});\n"
        "      *_fp_slot = _fp_value;\n"
        "      recomp_fp_commit_value((unsigned)(_fp_slot - g_fp_stack), _fp_value); }"
    )


def forward_register_results(body):
    return REGISTER_ARITHMETIC.sub(_forward_result, body)
