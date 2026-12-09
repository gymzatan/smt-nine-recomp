from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from movie_mmx import lower


def instruction(slot, expression):
    return (f'    recomp_mmx_enter();\n'
            f'    mm{slot} = {expression}; /* test */\n'
            f'    recomp_mmx_commit({slot});\n')


@pytest.mark.parametrize('function', ['sub_002C3F3E', 'sub_002C7AFF', 'sub_002C7787'])
def test_memory_conversion_and_resume_boundaries_keep_complete_state(function):
    run = instruction(0, 'MMX_PADDW(mm0, mm7)') + instruction(0, 'MMX_PSRAD(mm0, 15u)')
    barriers = [instruction(1, 'MMX_MEM(esi)'),
                instruction(1, 'MMX_FROM_PS(xmm0.f[0], xmm0.f[1], 0)'),
                'loc_002C414A: ;\n',
                '    guest_cpu_yield();\n',
                '    MMX_STORE(edi, mm0);\n',
                '    xmm0 = XMM_ADD(xmm0, xmm1);\n',
                'loc_002C7B2C: ;\n',
                '    recomp_cont_site(&_cont_frame, 0x2002C7B2CULL);\n']
    optimized = lower(run, function)
    assert optimized.count('recomp_mmx_publish(0)') == 1
    assert 'RecompMmx movie_mm7 = mm7;' in optimized
    for barrier in barriers:
        assert lower(run + barrier + run, function) == optimized + barrier + optimized


def test_all_written_aliases_commit_before_leaving_run():
    run = instruction(3, 'mm0') + instruction(3, 'MMX_PSRLQ(mm3, mm7.q)') + instruction(1, 'MMX_POR(mm1, mm3)')
    optimized = lower(run, 'sub_002C4C27')
    assert optimized.count('recomp_mmx_publish(1)') == 1
    assert optimized.count('recomp_mmx_publish(3)') == 1
    assert 'mm0 = movie_mm0;' not in optimized
    assert lower(run, 'sub_002C4BBE') == run


@pytest.mark.parametrize('function', ['sub_002C5DB7', 'sub_002C6224'])
def test_multi_destination_region_ends_before_each_observer(function):
    # Nonconsecutive slots, with the higher destination written twice.
    run = (instruction(6, 'mm1') + instruction(2, 'MMX_POR(mm6, mm2)') +
           instruction(6, 'MMX_PADDD(mm6, mm2)'))
    optimized = lower(run, function)
    assert optimized.count('recomp_mmx_publish_raw(') == 1
    assert optimized.count('recomp_fp80_special(') == 1
    for slot in (2, 6):
        assert optimized.count(f'mm{slot} = movie_mm{slot};') == 1
    for barrier in ('    guest_cpu_yield();\n', '    eax = MEM32(esi);\n',
                    '    MMX_STORE(edi, mm6);\n', 'loc_resume: ;\n',
                    '    recomp_cont_site(&frame, 1);\n', '    callback();\n'):
        assert lower(run + barrier + run, function) == optimized + barrier + optimized
    assert 'recomp_mmx_publish_raw(' not in lower(run, 'sub_002C4C27')


@pytest.fixture(scope='module')
def original_bitstream_leaf():
    """Translate only the user's local media; no generated game source is shipped."""
    import os,json,re
    root=Path(__file__).resolve().parents[1]
    image=Path(os.environ.get('NINE_TEST_GAME_IMAGE',str(root/'runtime/native_game.xbe')))
    if not image.is_file():
        pytest.skip('requires local runtime/native_game.xbe or NINE_TEST_GAME_IMAGE')
    import generate
    recipe=json.loads((root/'config/codegen.json').read_text())
    row=next(row for row in recipe['functions'] if row['name']=='sub_002C6EAB')
    metadata=root/'config'
    generate.config.configure_from_xbe(str(image))
    batch=generate.BatchTranslator(str(image),str(metadata/'functions.json'),str(metadata/'labels.json'),
        str(metadata/'identified_functions.json'),str(metadata/'abi_functions.json'),continuations=True,
        trace_functions={int(a,16) for a in recipe['trace_functions']},
        protected_function_starts=set(recipe['manual_protected']))
    generated=batch.translate_single(row['address'])
    assert generated,'original lifter did not emit the local bitstream leaf'
    definition=re.search(r'^void \w+\(void\)\n\{',generated,re.M)
    assert definition is not None
    body=generated[definition.start():].strip()
    body=re.sub(r'^void \w+\(void\)','void '+row['name']+'(void)',body,count=1)
    return generate.lower_exception_continuation(generate.apply_project_edits(generate.normalize(body),row))


@pytest.mark.parametrize('barrier',[
    '    eax = MEM32(esi);\n',
    '    guest_cpu_yield();\n',
    '    recomp_cont_site(&frame, 1);\n',
    '    callback();\n',
    'loc_synthetic: ;\n',
])
def test_bitstream_synthetic_unreviewed_boundaries_are_rejected(barrier):
    # Handwritten boundaries exercise the guard without carrying original game code.
    body='loc_002C6EED: ;\n'+barrier+'    eax = ZX16(MEM16(esi));\n'
    with pytest.raises(ValueError):lower(body,'sub_002C6EAB')
    assert lower(body,'sub_002C6EAA')==body


def test_movie_test_fixtures_exclude_generated_game_functions():
    fixtures=Path(__file__).resolve().parent/'fixtures'
    assert not (fixtures/'movie_bitstream_leaf.c.inc').exists()
    for path in fixtures.glob('movie_bitstream*.inc'):
        assert 'void sub_002C6EAB(void)' not in path.read_text()


def test_bitstream_integer_region_keeps_all_observer_and_resume_bytes(original_bitstream_leaf):
    body=original_bitstream_leaf
    result=lower(body,'sub_002C6EAB')
    begin=body.index('loc_002C6EED: ;\n')+len('loc_002C6EED: ;\n')
    end=body.index('    eax = ZX16(MEM16(esi));',begin)
    prefix='    {\n        uint32_t movie_eax=eax, movie_ecx=ecx, movie_esi=esi;\n'
    suffix='        eax=movie_eax; ecx=movie_ecx; esi=movie_esi;\n    }\n'
    assert result[:begin]==body[:begin]
    changed_end=result.index('    eax = ZX16(MEM16(esi));',begin)
    assert result[changed_end:]==body[end:]
    restored=result[begin:changed_end].removeprefix(prefix).removesuffix(suffix)
    for reg in ('eax','ecx','esi'):restored=restored.replace('movie_'+reg,reg)
    assert restored==body[begin:end]
    assert lower(body,'sub_002C6EAA')==body
    with pytest.raises(ValueError):lower(body.replace('ecx, 0x20','ecx, 0x21'),'sub_002C6EAB')


def test_bitstream_full_leaf_state_fault_and_original_recovery(tmp_path,original_bitstream_leaf):
    import shutil,subprocess
    root=Path(__file__).resolve().parents[1]
    fixtures=root/'tests/fixtures'
    original=original_bitstream_leaf
    candidate=lower(original,'sub_002C6EAB')
    source=(fixtures/'movie_bitstream_prelude.c.inc').read_text()
    source+=original.replace('void sub_002C6EAB(void)','void original_leaf(void)',1)+'\n'
    source+=candidate.replace('void sub_002C6EAB(void)','void candidate_leaf(void)',1)+'\n'
    source+=(fixtures/'movie_bitstream_main.c.inc').read_text()
    unit=tmp_path/'leaf.c';unit.write_text(source)
    compiler=shutil.which('cl');assert compiler,'requires existing x64 MSVC environment'
    binary=tmp_path/'leaf.exe'
    subprocess.run([compiler,'/nologo','/O2','/Ob2','/MD','/I'+str(root/'config'),'/I'+str(root/'vendor/xboxrecomp/src'),str(unit),'/Fe:'+str(binary)],cwd=tmp_path,check=True,capture_output=True)
    for mode in ('correctness','fault'):
        subprocess.run([str(binary),'unused',mode],cwd=tmp_path,check=True,capture_output=True)


@pytest.mark.parametrize('function', ['sub_002C5DB7', 'sub_002C6224'])
def test_decoder_register_bridge_preserves_gpr_and_observer_order(function):
    first = instruction(2, 'MMX_PSRAD(mm2, 14u)')
    second = instruction(2, 'MMX_PACKSSDW(mm2, mm2)')
    bridge = '    ebx = ebx + edx * 2;\n'
    result = lower(first + bridge + second, function)
    assert result.count('recomp_mmx_enter();') == 1
    assert result.count('recomp_mmx_publish(2)') == 1
    assert result.index('movie_mm2 = MMX_PSRAD') < result.index(bridge.strip())
    assert result.index(bridge.strip()) < result.index('movie_mm2 = MMX_PACKSSDW')
    assert result.index('movie_mm2 = MMX_PACKSSDW') < result.index('recomp_mmx_publish(2)')
    for boundary in ['    eax = MEM32(esi);\n', '    MMX_STORE(edi, mm2);\n',
                     'loc_boundary: ;\n', '    guest_cpu_yield();\n',
                     '    recomp_cont_site(&frame, 1);\n', '    callback();\n',
                     '    if (eax) goto loc_boundary;\n']:
        separated = lower(first + bridge + boundary + second, function)
        assert separated == first + bridge + boundary + second
    assert lower(first + bridge + second, 'sub_002C7AFF') == first + bridge + second


def test_decoder_readonly_movd_drops_only_redundant_enter():
    run = instruction(0, 'mm2') + instruction(0, 'MMX_PSRAD(mm0, 8u)')
    read = '    eax = mm0.ud[0]; /* movd */\n'
    observer = '    MEM16(edi) = LO16(eax);\n'
    for function in ['sub_002C5DB7', 'sub_002C6224']:
        optimized = lower(run, function)
        assert lower(run + '    recomp_mmx_enter();\n' + read + observer, function) == optimized + read + observer
        # A prior guest access or recovery entry can change the alias state.
        for boundary in [observer, 'loc_resume: ;\n', '    guest_cpu_yield();\n']:
            original = run + boundary + '    recomp_mmx_enter();\n' + read
            assert lower(original, function) == optimized + boundary + '    recomp_mmx_enter();\n' + read
    other = 'sub_002C7AFF'
    assert lower(run + '    recomp_mmx_enter();\n' + read, other) == lower(run, other) + '    recomp_mmx_enter();\n' + read


@pytest.mark.parametrize('function', ['sub_002C5DB7', 'sub_002C6224'])
def test_existing_source_block_does_not_establish_movd_clean_state(function):
    existing = ('    recomp_mmx_enter();\n    {\n'
                '        callback_that_changes_mmx_state();\n'
                '    }\n'
                '    recomp_mmx_enter();\n'
                '    eax = mm0.ud[0]; /* movd */\n')
    assert lower(existing, function) == existing
    run = instruction(0, 'mm1') + instruction(0, 'MMX_PSRAD(mm0, 8u)')
    assert lower(run + existing, function) == lower(run, function) + existing
