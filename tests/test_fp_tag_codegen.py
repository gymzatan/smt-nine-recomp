"""Keep standalone lifting and exact project recipes on one tag API."""
from pathlib import Path
import importlib.util,json,os,re,sys
import pytest

ROOT=Path(__file__).resolve().parents[1]

@pytest.fixture
def generator():
    sys.path.insert(0,str(ROOT/'tools'))
    spec=importlib.util.spec_from_file_location('fp_tag_project_generator',ROOT/'tools/generate.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module

@pytest.mark.parametrize('comment',['emms','MMX empty'])
def test_legacy_tag_spelling_round_trip_keeps_recipe_bytes(generator,comment):
    original='    g_fp_tag_word = 0xffffu; /* '+comment+' */'
    emitted=generator.lower_fp_tag_access(original)
    assert emitted=='    recomp_fp_tags_set_word(0xffffu); /* '+comment+' */\n    g_fp_top = 0;'
    assert generator.normalize(emitted)==original
    assert generator.lower_fp_tag_access(emitted)==emitted

def test_fxam_only_tests_empty_without_classifying_pending(generator):
    old='g_fp_cc = (((g_fp_tag_word >> (2*g_fp_top)) & 3u) == 3) ? 0x4100u : recomp_fxam(fp_top()); /* fxam */'
    result=generator.lower_fp_tag_access(old)
    assert result=='g_fp_cc = recomp_fp_tag_is_empty((unsigned)g_fp_top) ? 0x4100u : recomp_fxam(fp_top()); /* fxam */'
    assert generator.normalize(result)==old
    with pytest.raises(ValueError,match='Unconnected'):
        generator.lower_fp_tag_access('g_fp_tag_word = arbitrary;')

@pytest.mark.parametrize('mnemonic',['emms','fxam'])
def test_standalone_lifter_never_requires_removed_global(generator,mnemonic):
    from tools.recomp.disasm import Instruction
    from tools.recomp.lifter import Lifter
    body='\n'.join(Lifter().lift_instruction(Instruction(0x1000,2,mnemonic,'','')))
    assert 'g_fp_tag_word' not in body
    assert ('recomp_fp_tags_set_word' if mnemonic=='emms' else 'recomp_fp_tag_is_empty') in body
    if mnemonic == 'emms':
        assert 'g_fp_top = 0;' in body

@pytest.mark.parametrize('name',['sub_0023E1D0','sub_0023E237','sub_002C4C27','sub_002F1CC0'])
def test_original_xbe_tag_consumers_keep_all_project_recipe_edits(generator,name):
    image=Path(os.environ.get('NINE_TEST_GAME_IMAGE',str(ROOT/'runtime/native_game.xbe')))
    if not image.is_file():pytest.skip('requires original runtime/native_game.xbe')
    recipe=json.loads((ROOT/'config/codegen.json').read_text())
    row=next(r for r in recipe['functions']if r['name']==name)
    metadata=ROOT/'config';generator.config.configure_from_xbe(str(image))
    batch=generator.BatchTranslator(str(image),str(metadata/'functions.json'),str(metadata/'labels.json'),str(metadata/'identified_functions.json'),str(metadata/'abi_functions.json'),continuations=True,trace_functions={int(a,16)for a in recipe['trace_functions']},protected_function_starts=set(recipe['manual_protected']))
    batch.translator.integer_leaf_exclusions={r['address']for r in recipe['functions']if r['edits']}
    batch.translator.integer_leaf_frame_elision=True
    lifted=batch.translate_single(row['address']);definition=re.search(r'^void \w+\(void\)\n\{',lifted,re.M);assert definition
    body=generator.normalize(lifted[definition.start():].strip())
    body=re.sub(r'^void \w+\(void\)','void '+name+'(void)',body,count=1)
    edited=generator.apply_project_edits(body,row)
    output=generator.lower_fp_tag_access(edited)
    assert 'g_fp_tag_word' not in output
    assert generator.normalize_fp_tag_recipe_spelling(output)==edited
    assert 'recomp_fp_tag_is_empty' in output if name.startswith('sub_0023') else 'recomp_fp_tags_set_word' in output

    if name == 'sub_002F1CC0':
        fast = output.split('loc_002F1CD4: ;', 1)[1].split('loc_002F1D54: ;', 1)[0]
        assert fast.count('recomp_mmx_enter();') == 1
        assert fast.index('recomp_mmx_enter();') < fast.index('MMX_MEM(edx)')
        assert fast.count('recomp_mmx_commit(') == 0
        assert fast.count('recomp_mmx_commit_value(') == 8
        for slot in range(8):
            assert f'recomp_mmx_commit_value({slot}, _constant{slot}.q);' in fast
        assert fast.count('MMX_MEM(') == 8
        assert fast.count('MMX_STORE(') == 16
        assert fast.count('MEM32(eax + -76) =') == 1
        assert 'MEM32(eax + -76) = 0x60000003u;' in fast
        assert fast.count('recomp_fp_tags_set_word(0xffffu);') == 1
        # Original restore dispatch enters before synchronization, or the
        # unchanged capacity-service call; never an interior MMX operation.
        dispatch = output.split('loc_002F1CC0: ;', 1)[0]
        assert 'goto loc_002F1CD4' not in dispatch
        assert 'goto cont_call_002F1D56' in dispatch
        slow = output.split('loc_002F1D54: ;', 1)[1]
        raw_slow = body.split('loc_002F1D54: ;', 1)[1]
        assert slow == generator.lower_fp_tag_access(raw_slow)
