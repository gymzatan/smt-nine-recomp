"""Verify the sound scan, original yields, archives, faults and native status."""
from pathlib import Path
from types import SimpleNamespace
import importlib.util,json,os,re,shutil,struct,subprocess,sys
import pytest
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
import sound_lookup

@pytest.fixture(scope='module')
def original():
    image=Path(os.environ.get('NINE_TEST_GAME_IMAGE',str(ROOT/'runtime/native_game.xbe')))
    if not image.is_file():pytest.skip('requires local original runtime/native_game.xbe or NINE_TEST_GAME_IMAGE')
    spec=importlib.util.spec_from_file_location('sound_project_generator',ROOT/'tools/generate.py')
    generator=importlib.util.module_from_spec(spec);spec.loader.exec_module(generator)
    recipe=json.loads((ROOT/'config/codegen.json').read_text());row=next(r for r in recipe['functions'] if r['name']==sound_lookup.FUNCTION)
    metadata=ROOT/'config';generator.config.configure_from_xbe(str(image))
    batch=generator.BatchTranslator(str(image),str(metadata/'functions.json'),str(metadata/'labels.json'),str(metadata/'identified_functions.json'),str(metadata/'abi_functions.json'),continuations=True,trace_functions={int(a,16) for a in recipe['trace_functions']},protected_function_starts=set(recipe['manual_protected']))
    raw=batch.translate_single(row['address']);definition=re.search(r'^void \w+\(void\)\n\{',raw,re.M);assert definition
    renamed=re.sub(r'^void \w+\(void\)','void '+row['name']+'(void)',raw[definition.start():].strip(),count=1)
    before=generator.lower_exception_continuation(generator.apply_project_edits(generator.normalize(renamed),row))
    before=generator.lower_movie_mmx(before,row['name']);before=generator.lower_street_grid(before,row['name'])
    return generator,row,raw,before,image


def test_non_target_and_changed_input_keep_original_guard():
    assert sound_lookup.lower('untouched','sub_other')=='untouched'
    with pytest.raises(ValueError,match='verified input'):sound_lookup.lower('changed',sound_lookup.FUNCTION)


def test_original_archive_fields_and_entries_are_retained(original):
    _,row,_,before,_=original;after=sound_lookup.lower(before,row['name'])
    for name in ['_flags','_fa','_fb','_fas','_fbs','_cf']:
        assert f'{{"{name}", offsetof(TitleFlagFrame, v{name}), ' in after
    assert 'recomp_cont_enter_relative(&_cont_state.frame, 0x001BE1FCu, title_flag_fields, 6)' in after
    assert 'case 0x2001BE209ULL: goto loc_001BE209;' in after
    assert 'case 0xA001BE209ULL: guest_cpu_yield(); goto loc_001BE209;' in after
    assert 'ecx = MEM32(0x529428);\n    eax = 0x529428;' in after
    assert before.count('guest_cpu_yield();') == 2
    assert after.count('guest_cpu_yield();') == 1  # APC resume yields before entering the scan.
    assert after.count('smt9_sound_lookup_scan(&g_gpr, &_cont_state.v_flags, &g_xbox_mem_offset, &_cont_state.frame,') == 2
    assert 'smt9_sound_lookup_row' not in after
    assert 'row_status' not in after
    assert after.count('recomp_cont_leave(&_cont_state.frame)')==before.count('recomp_cont_leave(&_cont_frame)')
    assert 'smt9_cmp32_flags' not in after and '#define _fa' not in after
    with pytest.raises(ValueError,match='verified input'):sound_lookup.lower(before.replace('eax = eax + 0x14','eax = eax + 0x18'),row['name'])


def test_normal_generation_entry_uses_the_original_recipe(original,tmp_path,monkeypatch):
    generator,row,raw,before,image=original
    (tmp_path/'config').mkdir();recipe={'trace_functions':[],'manual_protected':[],'unresolved_stops':[],'dispatch':[],'functions':[row]}
    (tmp_path/'config/codegen.json').write_text(json.dumps(recipe));header=(ROOT/'config/recomp_types.h').read_bytes();(tmp_path/'config/recomp_types.h').write_bytes(header)
    class Batch:
        def __init__(self,*args,**kwargs):
            self.translator = SimpleNamespace()
        def translate_single(self,address):assert address==row['address'];return raw
        def _write_dispatch_table(self,rows,path,header):Path(path).write_text('/* dispatch */')
    monkeypatch.setattr(generator,'ROOT',tmp_path);monkeypatch.setattr(generator,'BatchTranslator',Batch);monkeypatch.setattr(generator.config,'configure_from_xbe',lambda path:None)
    receipt=generator.generate(image,tmp_path/'generated');result=(tmp_path/'generated'/row['file']).read_text()
    assert sound_lookup.lower(before,row['name']) in result
    assert (tmp_path/'generated/recomp_types.h').read_bytes()==header and receipt['functions']==1


def test_native_complete_function_preserves_original_observers(original, tmp_path):
    _, row, _, before, _ = original
    after = sound_lookup.lower(before, row['name'])
    compiler, assembler = shutil.which('cl'), shutil.which('ml64')
    assert compiler and assembler, 'requires the existing x64 MSVC environment'
    prefix = ('#define RECOMP_GENERATED_CODE\n#include "recomp_types.h"\n'
              '#include "kernel/recomp_continuation.h"\n')
    sources = []
    for label, body in [('baseline', before), ('relative', before), ('candidate', after)]:
        path = tmp_path / (label + '.c')
        declaration = '__declspec(noinline) void ' + label + '(void)'
        path.write_text(prefix + body.replace('void ' + row['name'] + '(void)', declaration, 1))
        sources.append(path)

    table = b''.join(struct.pack('<5I', i, 0, 0, 0, 0) for i in range(60))
    (tmp_path / 'table.bin').write_bytes(table + struct.pack('<5I', 0xffffffff, 0, 0, 0, 0))
    fixture = tmp_path / 'native_sound_lookup.c'
    fixture.write_bytes((ROOT / 'game/tests/native_sound_lookup.c').read_bytes())
    (tmp_path / 'sound_scan_poll_checks.inc').write_bytes((ROOT / 'game/tests/sound_scan_poll_checks.inc').read_bytes())
    # Consume the production instruction decoder, not a test opcode implementation.
    decoder = (ROOT / 'vendor/xboxrecomp/src/nv2a/nv2a_mmio_hook.c').read_text(encoding='utf-8')
    start = decoder.index('static uint64_t *ctx_reg64')
    end = decoder.index('\n/* ============================================================\n * Public API', start)
    counters = 'static int g_mmio_read_count,g_mmio_write_count,g_mmio_decode_fail;\n'
    (tmp_path / 'actual_mmio_decoder.c.inc').write_text(counters + decoder[start:end], encoding='utf-8')

    obj, exe = tmp_path / 'native_matrix.obj', tmp_path / 'sound_test.exe'
    subprocess.run([assembler, '/nologo', '/c', '/Fo' + str(obj),
                    str(ROOT / 'game/src/native_matrix.asm')],
                   cwd=tmp_path, check=True, capture_output=True)
    scan_obj = tmp_path / 'sound_scan_asm.obj'
    subprocess.run([assembler, '/nologo', '/c', '/DSMT9_CHECKPOINT_TEST_HOOK',
                    '/I' + str(ROOT / 'vendor/xboxrecomp/src/kernel'), '/Fo' + str(scan_obj),
                    str(ROOT / 'game/src/native_sound_lookup.asm')],
                   cwd=tmp_path, check=True, capture_output=True)
    subprocess.run([
        compiler, '/nologo', '/O2', '/GL', '/MD', '/D_CRT_SECURE_NO_WARNINGS',
        '/I' + str(ROOT / 'config'), '/I' + str(ROOT / 'vendor/xboxrecomp/src'),
        '/I' + str(ROOT / 'game/src'), str(fixture), *map(str, sources),
        str(ROOT / 'game/src/sound_row_fault.c'),
        str(ROOT / 'vendor/xboxrecomp/src/kernel/recomp_continuation.c'), str(obj), str(scan_obj),
        '/Fe' + str(exe), '/link', '/LTCG', '/OPT:NOICF'],
        cwd=tmp_path, check=True, capture_output=True)
    result = subprocess.run([str(exe)], cwd=tmp_path, check=True,
                            capture_output=True, text=True)
    assert 'PASS zero, one and multiple misses' in result.stdout
    assert 'PASS original saved archive cross-read at scan2 and APC-resume10 routes' in result.stdout
    assert 'PASS current mapping reloaded after original yield' in result.stdout
    assert 'PASS second-row ADD-before-table-read actualAV' in result.stdout
    assert 'PASS cross-page/wrapped DWORD table/argument single-instruction retry' in result.stdout
    assert 'PASS repeat argument faults/retry and actual MMIO decoder' in result.stdout
    assert '96 pairs, 192 executions; ordinary/DPC eligibility and r12 invalidation' in result.stdout
    assert 'PASS stage0..5 delegation' in result.stdout


def test_native_scan_peels_first_miss_publication_from_repeated_rows():
    assembly = (ROOT / 'game/src/native_sound_lookup.asm').read_text()
    scan = assembly.split('smt9_sound_lookup_scan PROC FRAME', 1)[1].split(
        'smt9_sound_lookup_scan ENDP', 1)[0]
    assert 'smt9_sound_lookup_row' not in assembly
    assert scan.count('call smt9_scan_service') == 1
    assert scan.count('mov QWORD PTR [r15+8],rax') == 1
    assert 'test r15,r15\n    jz scan_yield' in scan
    assert 'mov QWORD PTR [r15+8],rax\n    xor r15d,r15d' in scan
    assert 'scan_rebind:' in scan and 'mov r8,QWORD PTR [r14]' in scan
    assert 'smt9_sound_poll_thread LABEL BYTE' in scan and 'smt9_sound_poll_pending LABEL BYTE' in scan
    hot_status = scan.split('\nrow_status:\n', 1)[1].split('\nscan_yield:', 1)[0]
    assert hot_status.strip() == 'cmp r11d,r9d\n    je scan_match'
    assert scan.count('test r15,r15') == 1
    for label in ('smt9_sound_row_table_access', 'smt9_sound_row_argument_access',
                  'smt9_sound_first_row_table_access', 'smt9_sound_first_row_argument_access'):
        assert scan.count(label + ' LABEL BYTE') == 1
