"""Pure integer leaves retain the original lifted body without a resume frame."""
from pathlib import Path
import sys
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools.recomp import config
from tools.recomp.translator import FunctionTranslator


ADDRESS = 0x11000


def translator(monkeypatch, raw, *, continuations=True, enabled=False):
    monkeypatch.setattr(config, "_SECTIONS", [
        config.Section(".text", ADDRESS, 0x6000, 0, 0x6000, True)])
    info = {"start": hex(ADDRESS), "end": ADDRESS + len(raw),
            "size": len(raw), "name": "sub_00011000"}
    engine = FunctionTranslator(raw, {ADDRESS: info}, seh_prolog=0,
                                seh_epilog=0, continuations=continuations)
    engine.integer_leaf_frame_elision = enabled
    return engine, info


@pytest.mark.parametrize("raw", [
    "c3", "90c3", "b801000000c3", "89c1c3", "83c001c3",
    "f7d883c005c3", "80c40166f7d8c3", "83e801c20c00",
])
def test_pure_leaf_body_is_original_lift(monkeypatch, raw):
    raw = bytes.fromhex(raw)
    plain, info = translator(monkeypatch, raw, continuations=False)
    enabled, _ = translator(monkeypatch, raw, enabled=True)
    baseline, _ = translator(monkeypatch, raw)
    expected = plain.translate_function(ADDRESS, info)
    result = enabled.translate_function(ADDRESS, info)
    assert result == expected
    assert "recomp_cont_enter" not in result
    assert "_integer_leaf_" not in result
    assert "recomp_cont_enter" in baseline.translate_function(ADDRESS, info)


@pytest.mark.parametrize("raw", [
    "0301c3",          # guest read
    "8901c3",          # guest write
    "50c3",            # implicit stack write
    "58c3",            # implicit stack read
    "e800000000c3",    # guest call
    "740190c3",        # guest branch
    "f7f1c3",          # synchronous divide exception
    "83c501c3",        # EBP / SEH frame identity
    "11c8c3",          # ADC outside the exact class
    "d3e0c3",          # shift outside the exact class
    "0f31c3",          # implicit service
    "d9e8c3",          # x87
])
def test_nonclass_output_is_unchanged(monkeypatch, raw):
    raw = bytes.fromhex(raw)
    baseline, info = translator(monkeypatch, raw)
    enabled, _ = translator(monkeypatch, raw, enabled=True)
    assert enabled.translate_function(ADDRESS, info) == baseline.translate_function(ADDRESS, info)


@pytest.mark.parametrize("guard", ["project_edit", "trace", "force", "entry_hook"])
def test_existing_entry_contracts_remain_registered(monkeypatch, guard):
    engine, info = translator(monkeypatch, bytes.fromhex("83c001c3"), enabled=True)
    if guard == "project_edit":
        engine.integer_leaf_exclusions = {ADDRESS}
    elif guard == "trace":
        engine.trace_functions.add(ADDRESS)
    elif guard == "force":
        engine.force_returns[ADDRESS] = 1
    else:
        from tools.recomp import translator as module
        monkeypatch.setattr(module, "ENTRY_HOOKS", module.ENTRY_HOOKS | {ADDRESS})
    # Hook/force continuation entries are already rejected by the original
    # emitter; eligibility must not bypass that original policy.
    instructions, blocks = engine.decode_function(ADDRESS, info["end"])
    used = engine._find_used_registers(instructions)
    assert not engine.integer_leaf_eligible(instructions, blocks, "fpo_leaf", used, ADDRESS)


def test_nonleaf_and_fault_resume_are_excluded(monkeypatch):
    engine, info = translator(monkeypatch, bytes.fromhex("83c001c3"), enabled=True)
    instructions, blocks = engine.decode_function(ADDRESS, info["end"])
    used = engine._find_used_registers(instructions)
    assert not engine.integer_leaf_eligible(instructions, blocks, "ebp_frame", used, ADDRESS)
    engine.lifter.fault_resume_addresses = {ADDRESS}
    assert not engine.integer_leaf_eligible(instructions, blocks, "fpo_leaf", used, ADDRESS)
