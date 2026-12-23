"""Check optional resource dependencies and the production language consumers."""
from pathlib import Path
import importlib.util
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace
import pytest

ROOT=Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('chinese',[False,True])
@pytest.mark.parametrize('directory',[False,True])
def test_build_language_dependencies_and_resume(tmp_path,monkeypatch,chinese,directory):
    sys.path.insert(0,str(ROOT/'tools'))
    spec=importlib.util.spec_from_file_location('nine_build',ROOT/'tools/build.py')
    build=importlib.util.module_from_spec(spec);spec.loader.exec_module(build)
    monkeypatch.setattr(build,'ROOT',tmp_path)
    calls=[]
    def write(relative):
        path=tmp_path/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(b'fixture')
        return path
    iso=tmp_path/'original folder' if directory else write('disc.iso')
    if directory: iso.mkdir()
    source_record={'source_directory':str(iso.resolve())} if directory else {'iso_sha256':build.digest(iso)}
    patch=write('English patch.xdelta') if not chinese and not directory else None
    english_attempts=[]
    def tool(name):
        calls.append(name)
        assert chinese or name not in ('ffmpeg','ffprobe')
        return name
    monkeypatch.setattr(build,'required_program',tool)
    monkeypatch.setattr(build,'visual_studio',lambda:('cmake','ninja',{}))
    def run(command,**kwargs):
        text=' '.join(map(str,command));calls.append(text)
        if command[:2]==[sys.executable,tmp_path/'import_language.py']:
            assert command[2:]==['--iso',iso,'--english-patch',patch,'--xdelta','xdelta3','--id','English']
            assert kwargs=={'cwd':tmp_path}
            assert (tmp_path/'build/completion.json').is_file()
            assert (tmp_path/'smt9_recomp.exe').is_file()
            english_attempts.append(command)
            if len(english_attempts)==1:
                raise subprocess.CalledProcessError(1,command)
        elif 'build_native_fonts.py' in text:
            assert chinese;write('runtime/fonts/atlas.bin')
        elif 'build_subtitles.py' in text:
            assert chinese
            for n in (27,28,33,35,60):write(f'data/chinese/Media/Videos/video_{n}.xmv')
        elif command[0]=='rustup':write('build_dsp_jit/x86_64-pc-windows-msvc/release/dsp56300_emu_ffi.lib')
        elif '--build' in command:
            write('smt9_recomp.exe');write('Config.exe');write('Updater.exe')
            if 'English-test' in text:
                assert calls[-3]=='import-generation'
                assert '-DSMT9_IMPORTED_LANGUAGE_ID=English' in calls[-2]
                write('runtime/languages/packages/English-test/bin/smt9_recomp.exe')
    monkeypatch.setattr(build,'run',run)
    def extract(*args):
        calls.append('retail');write('data/japanese/default.xbe')
    def fonts():
        assert chinese;calls.append('fonts');write('data/chinese/Media/SysFont/font.xpr')
    def scripts(*args,only=None):
        assert chinese
        if only is not None:
            assert only=={'RL.mgp'}
            calls.append('real-world-scripts')
        for directory in ('Script','Scriptf'):
            media='data/chinese/Media/'+directory+'/'
            if only is None:
                write(media+'script.mgp')
                write(media+'RL.mgp')
            else:
                (tmp_path/media/'RL.mgp').write_bytes(b'corrected timed transitions')
    def images(with_chinese):
        assert with_chinese==chinese;calls.append('images')
        write('runtime/native_game_jp.xbe')
        write('runtime/native_game.xbe' if chinese else 'build/localization/native_codegen.xbe')
    def generate(image,destination,*,emit_native_group):
        assert image.is_file() and destination==tmp_path/'build/generated'
        assert emit_native_group
        calls.append('generation')
        outputs=('shared.c','native_group/group.asm','native_group/resume_sites.inc')
        files={name:build.digest(write('build/generated/'+name)) for name in outputs}
        write('build/generated/receipt.json').write_text(json.dumps({'files':files}),encoding='utf-8')
    modules={
        'extract_iso':SimpleNamespace(extract=extract,verify_existing=lambda destination:{'iso_sha256':'reference-container-with-identical-game-files'},
            input_record=lambda path:source_record if path==iso else {'iso_sha256':'different-input'}),
        'prepare_fonts':SimpleNamespace(prepare=fonts),
        'prepare_resources':SimpleNamespace(scripts=scripts,
            rts=lambda *args:write('data/chinese/Media/RTS/Scripts/RTSScript.bin'),
            staff=lambda *args:write('data/chinese/Media/staff/staff-list.txt')),
        'prepare_images':SimpleNamespace(prepare=images),
        'prepare_title':SimpleNamespace(prepare=lambda:(write('runtime/title_layers.bin'),write('game/src/app_icon.ico'))),
        'generate':SimpleNamespace(generate=generate),
        'dependencies':SimpleNamespace(prepare=lambda:write('runtime/backends/backend.dll')),
    }
    for name,module in modules.items():monkeypatch.setitem(sys.modules,name,module)
    if patch:
        def check_patch(source_sha, candidate):
            assert source_sha==source_record['iso_sha256']
            if candidate!=patch:
                raise ValueError('Wrong English patch')
            return 'xdelta3'
        monkeypatch.setitem(sys.modules,'import_language',SimpleNamespace(check_english_patch=check_patch))
        with pytest.raises(ValueError,match='Wrong English patch'):
            build.build(iso,2,english_patch=tmp_path/'other.xdelta')
        assert not calls
        with pytest.raises(subprocess.CalledProcessError):
            build.build(iso,2,english_patch=patch)
        build.build(iso,2,resume=True,english_patch=patch)
        assert len(english_attempts)==2
        assert calls.count('generation')==1
        with pytest.raises(ValueError,match='--update does not use --english-patch'):
            build.build(None,2,update=True,english_patch=patch)
    else:
        build.build(iso,2,with_chinese=chinese)
    assert (tmp_path/'data/chinese').exists()==chinese
    assert (tmp_path/'runtime/fonts').exists()==chinese
    assert (tmp_path/'runtime/native_game.xbe').exists()==chinese
    assert any('-DSMT9_WITH_CHINESE='+('ON' if chinese else 'OFF') in call for call in calls)
    assert any('-DSMT9_NATIVE_EXECUTION=ON' in call for call in calls)
    receipt=json.loads((tmp_path/'build/completion.json').read_text())
    assert receipt['with_chinese']==chinese
    assert ('ffmpeg' in receipt)==chinese
    progress=json.loads((tmp_path/'build/progress.json').read_text())
    assert set(progress['completed']['generation'])=={
        'build/generated/shared.c','build/generated/receipt.json',
        'build/generated/native_group/group.asm','build/generated/native_group/resume_sites.inc',
    }
    sites=tmp_path/'build/generated/native_group/resume_sites.inc'
    contents=sites.read_bytes()
    sites.write_bytes(b'changed')
    with pytest.raises(ValueError,match='Completed build output changed: .*resume_sites.inc'):
        build.build(iso,2,resume=True,with_chinese=chinese)
    sites.write_bytes(contents)
    build.build(iso,2,resume=True,with_chinese=chinese)
    assert calls.count('retail')==calls.count('generation')==calls.count('images')==1

    progress_path=tmp_path/'build/progress.json'
    progress=json.loads(progress_path.read_text())
    generation=progress['completed']['generation']
    for path in tuple(generation):
        if '/native_group/' in path:
            del generation[path]
    progress_path.write_text(json.dumps(progress))
    build.build(iso,2,resume=True,with_chinese=chinese)
    assert calls.count('retail')==calls.count('images')==1
    assert calls.count('generation')==2

    protected={p:p.read_bytes() for p in (tmp_path/'data').rglob('*') if p.is_file()}
    previous_calls=len(calls)
    package=tmp_path/'runtime/languages/packages/English-test'
    write('runtime/languages/packages/English-test/build/CMakeCache.txt')
    write('runtime/languages/packages/English-test/native_game.xbe')
    (package/'receipt.json').write_text(json.dumps({'name':'English','changed_functions':['old']}))
    (tmp_path/'runtime/languages/English.ini').write_text('[Language]\nState=Ready\nPackage=English-test\n',encoding='utf-16')
    def refresh(imported):
        assert imported==package
        assert calls.count('generation')==3
        calls.append('import-generation')
        return {'changed_functions':['current'],'new_helpers':[]}
    def configure_imported(imported,language,cmake,ninja):
        assert imported==package and language=='English'
        return [cmake,'-B',imported/'build','-DSMT9_IMPORTED_LANGUAGE_ID='+language]
    monkeypatch.setitem(sys.modules,'import_language',SimpleNamespace(
        refresh_generated=refresh,imported_build_configuration=configure_imported))
    build.build(None,2,update=True)
    updated=json.loads((package/'receipt.json').read_text())
    assert updated['changed_functions']==['current'] and updated['name']=='English'
    assert updated['executable_sha256']==build.digest(package/'bin/smt9_recomp.exe')
    assert calls.count('retail')==1
    assert calls.count('images')==(2 if chinese else 1)
    assert calls.count('generation')==3
    assert not {'ffmpeg','ffprobe'} & set(calls[previous_calls:])
    assert calls.count('real-world-scripts')==int(chinese)
    for path,content in protected.items():
        if path.name=='RL.mgp' and path.is_relative_to(tmp_path/'data/chinese'):
            assert path.read_bytes()==b'corrected timed transitions'
        else:
            assert path.read_bytes()==content
    if chinese:
        recorded=json.loads(progress_path.read_text())['completed']['scripts']
        assert len(recorded)==4
        assert all(build.digest(tmp_path/p)==sha for p,sha in recorded.items())
    assert json.loads((tmp_path/'build/completion.json').read_text())['with_chinese']==chinese
    final=json.loads((tmp_path/'build/completion.json').read_text())
    assert all(final[key]==value for key,value in source_record.items())
    other_iso=write('other-container.iso');other_iso.write_bytes(b'different container')
    with pytest.raises(ValueError,match='Resume input differs'):
        build.build(other_iso,2,resume=True,with_chinese=chinese)
    with pytest.raises(ValueError,match='same --with-chinese'):
        build.build(iso,2,resume=True,with_chinese=not chinese)
    progress_path=tmp_path/'build/progress.json'
    progress=json.loads(progress_path.read_text());del progress['with_chinese']
    progress_path.write_text(json.dumps(progress))
    with pytest.raises(ValueError,match='did not record its language selection'):
        build.build(iso,2,resume=True,with_chinese=chinese)




@pytest.mark.parametrize('fail',[False,True])
def test_import_refresh_uses_generator_and_preserves_failed_sources(tmp_path,monkeypatch,fail):
    sys.path.insert(0,str(ROOT))
    spec=importlib.util.spec_from_file_location('nine_import_refresh',ROOT/'import_language.py')
    importer=importlib.util.module_from_spec(spec);spec.loader.exec_module(importer)
    package=tmp_path/'English-test';generated=package/'generated';generated.mkdir(parents=True)
    for name in ('recomp_0087.c','recomp_imported_helpers.c','notes.txt'):
        (generated/name).write_text('previous '+name)
    before={path.name:path.read_bytes() for path in generated.iterdir()}
    def generate(original,destination):
        assert original==package and destination.parent.parent==package
        destination.mkdir()
        (destination/'recomp_0087.c').write_text('current native producer')
        (destination/'recomp_funcs.h').write_text('current declarations')
        (destination/'native_group').mkdir()
        (destination/'native_group/group.asm').write_text('current native code')
        if fail: raise ValueError('unsupported imported code')
        return {'changed_functions':['original identity'],'new_helpers':[]}
    monkeypatch.setattr(importer,'generate',generate)
    if fail:
        with pytest.raises(ValueError,match='unsupported imported code'):
            importer.refresh_generated(package)
        assert {path.name:path.read_bytes() for path in generated.iterdir()}==before
    else:
        assert importer.refresh_generated(package)['changed_functions']==['original identity']
        assert (generated/'recomp_0087.c').read_text()=='current native producer'
        assert (generated/'recomp_funcs.h').read_text()=='current declarations'
        assert (generated/'native_group/group.asm').read_text()=='current native code'
        assert not (generated/'recomp_imported_helpers.c').exists()
        assert (generated/'notes.txt').read_bytes()==before['notes.txt']
    assert list(package.glob('source-update-*'))==[]


def test_imported_dialogue_callback_registration(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT))
    import import_language as importer
    from tools.recomp.translator import FunctionTranslator

    translator = FunctionTranslator(b"", {})
    def targets(code, sections=((0x2000, 0x2100),)):
        raw = bytes.fromhex(code)
        instructions = translator.disasm.disassemble_function(raw, 0x1000, 0x1000 + len(raw))
        return set(importer._imported_transfer_targets(translator, instructions, 0x3000, sections))

    # Save a callback to a local slot, reload EDX, prepare arguments and CALL EDX.
    store = "c7442408 10200000 "
    reload = "8b542408 "
    call = "83ec04 51 ff74242c 50 ffd2 c3"
    assert targets(store + reload + call) == {0x2010}
    assert targets(store + reload + call, ((0x2100, 0x2200),)) == set()
    assert targets(store + "89442408 " + reload + call) == set()
    assert targets(store + reload + "b200 " + call) == set()
    assert targets(store + reload + "ffd1 " + call) == set()
    assert targets("ba10200000 ffe2") == {0x2010}


@pytest.mark.parametrize('chinese',[False,True])
def test_import_generation_uses_shared_native_plan(tmp_path,monkeypatch,chinese):
    sys.path.insert(0,str(ROOT))
    spec=importlib.util.spec_from_file_location('nine_import_native',ROOT/'import_language.py')
    importer=importlib.util.module_from_spec(spec);spec.loader.exec_module(importer)
    monkeypatch.setattr(importer,'ROOT',tmp_path)
    codegen=tmp_path/('runtime/native_game.xbe' if chinese else 'build/localization/native_codegen.xbe')
    codegen.parent.mkdir(parents=True)
    codegen.write_bytes(b'shared codegen image')
    images=tmp_path/'build/localization/images.json'
    images.parent.mkdir(parents=True,exist_ok=True)
    images.write_text(json.dumps({'with_chinese':chinese}))
    shared=tmp_path/'build/generated'
    shared.mkdir()
    plan={'roots':[0x1000],'runtime_dispatch':True,'indirect':{'8192':[0x3000]},'indirect_cells':{}}
    (shared/'receipt.json').write_text(json.dumps({'image_sha256':importer.digest(codegen),'native_plan':plan}))
    package=tmp_path/'English-package'
    prepared=(object(), {0x2000}, {0x3000:{}}, [])
    monkeypatch.setattr(importer,'prepare_imported_code',lambda *args:prepared)
    def generate(image,destination,**options):
        assert image==codegen and destination==package/'generated'
        assert options=={'emit_native_group':True,'native_roots':[0x1000],'native_runtime_dispatch':True,
                         'native_indirect':{0x2000:[0x3000]},'native_indirect_cells':{},'imported_code':prepared}
        destination.mkdir(parents=True)
        (destination/'receipt.json').write_text(json.dumps({'native_plan':plan}))
    monkeypatch.setitem(sys.modules,'generate',SimpleNamespace(generate=generate))
    assert importer.generate(package)=={'changed_functions':['00002000'],'new_helpers':['00003000'],
                                        'changed_bytes_without_existing_function':[]}
    assert '-DSMT9_NATIVE_EXECUTION=ON' in importer.imported_build_configuration(package,'English','cmake','ninja')
    codegen.write_bytes(b'other source')
    with pytest.raises(ValueError,match='different shared code-generation image'):
        importer.generate(package)


def test_recommended_english_patch_uses_only_the_verified_disc_and_patch(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('nine_english_patch', ROOT/'import_language.py')
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    japanese, patch, english = (tmp_path/name for name in ('retail.iso', 'english.xdelta', 'english.iso'))
    japanese.write_bytes(b'retail')
    patch.write_bytes(b'delta')
    english.write_bytes(b'translated')
    for name, path in (('SOURCE', japanese), ('PATCH', patch), ('IMAGE', english)):
        monkeypatch.setattr(importer, 'ENGLISH_RC3_'+name, importer.digest(path))
    english.unlink()
    commands = []
    tool = tmp_path/'xdelta3.exe'
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(importer.shutil, 'which', lambda name: './'+tool.name)
    assert importer.check_english_patch(importer.digest(japanese), patch) == tool

    def apply(command, *, check):
        assert check
        commands.append(command)
        english.write_bytes(b'translated')

    monkeypatch.setattr(importer.subprocess, 'run', apply)
    importer.apply_english_patch(japanese, patch, english, tool)
    assert commands == [[str(tool), '-d', '-s', str(japanese), str(patch), str(english)]]
    assert japanese.read_bytes() == b'retail'
    assert english.read_bytes() == b'translated'
    japanese.write_bytes(b'different disc')
    with pytest.raises(ValueError, match='requires the Japanese XISO'):
        importer.apply_english_patch(japanese, patch, english, tool)
    patch.write_bytes(b'different patch')
    with pytest.raises(ValueError, match='Select SMT-NINE-English'):
        importer.apply_english_patch(japanese, patch, english, tool)
    assert len(commands) == 1


def write_japanese_record(root, importer):
    image = root/'runtime/native_game_jp.xbe'
    image.parent.mkdir(exist_ok=True)
    image.write_bytes(b'Japanese reference')
    record = root/'build/localization/images.json'
    record.parent.mkdir(parents=True)
    record.write_text(json.dumps({'japanese_sha256': importer.digest(image)}))
    return image


@pytest.mark.parametrize('state', ['valid', 'changed', 'missing', 'bad_source', 'wrong_build'])
def test_import_reference_check_and_explicit_repair(tmp_path, monkeypatch, state):
    monkeypatch.syspath_prepend(str(ROOT))
    import import_language as importer
    import game_patches
    image = write_japanese_record(tmp_path, importer)
    correct = image.read_bytes()
    source = tmp_path/'data/japanese/default.xbe'
    source.parent.mkdir(parents=True)
    source.write_bytes(b'original')
    manifest = tmp_path/'config/retail.json'
    manifest.parent.mkdir()
    manifest.write_text(json.dumps({'files': [{'path': 'default.xbe', 'sha256': importer.digest(source)}]}))
    if state == 'bad_source':
        source.write_bytes(b'other disc')
    if state == 'missing':
        image.unlink()
    elif state != 'valid':
        image.write_bytes(b'wrong reference')
    calls = []
    def prepare(retail, target):
        assert retail == source and target != image
        calls.append(retail)
        target.write_bytes(b'unrelated' if state == 'wrong_build' else correct)
        return target
    monkeypatch.setattr(game_patches, '_prepare_original_layout', prepare)
    monkeypatch.setattr(importer, 'ROOT', tmp_path)
    if state != 'valid':
        args = SimpleNamespace(iso=tmp_path/'unused.iso', id='English', name=None, english_patch=True)
        with pytest.raises(ValueError, match='Repair-English-Import'):
            importer.run(args)
        assert not calls and not (image.parent/'languages').exists()
    if state in ('bad_source', 'wrong_build'):
        with pytest.raises(ValueError, match='default.xbe|does not match build'):
            importer.verify_japanese_image(tmp_path, repair=True)
        assert image.read_bytes() == b'wrong reference'
    else:
        importer.verify_japanese_image(tmp_path, repair=True)
        importer.verify_japanese_image(tmp_path)
        assert image.read_bytes() == correct
    assert len(calls) == (0 if state in ('valid', 'bad_source') else 1)
    backups = [p.read_bytes() for p in image.parent.glob('*.bak')]
    assert backups == ([b'wrong reference'] if state == 'changed' else [])


@pytest.mark.parametrize('missing', [True, False])
def test_import_reports_first_mismatched_original_section(tmp_path, monkeypatch, missing):
    monkeypatch.syspath_prepend(str(ROOT))
    import import_language as importer
    original, image = tmp_path/'japanese.xbe', tmp_path/'english.xbe'
    original.write_bytes(b'jp')
    image.write_bytes(b'en')
    first = SimpleNamespace(name='.text', virtual_addr=10, raw_addr=5, raw_size=1)
    last = SimpleNamespace(name='image', virtual_addr=12, raw_addr=7, raw_size=3)
    wrong = SimpleNamespace(**{**vars(last), 'raw_size': 4})
    tables = {str(original): [first, last], str(image): [first] if missing else [first, wrong]}
    monkeypatch.setattr(importer, 'XBEParser', lambda path: SimpleNamespace(
        parse=lambda: SimpleNamespace(sections=tables[path])))
    with pytest.raises(ValueError, match='section 2 differs') as error:
        importer.prepare_imported_code(image, original)
    assert ('found missing' if missing else "found ('image', 12, 7, 4)") in str(error.value)


def test_default_english_iso_cannot_replace_an_install_with_another_translation(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('nine_english_iso', ROOT/'import_language.py')
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    monkeypatch.setattr(importer, 'ROOT', tmp_path)
    languages = tmp_path/'runtime/languages'
    languages.mkdir(parents=True)
    registration = languages/'English.ini'
    registration.write_bytes(b'previous installation')
    write_japanese_record(tmp_path, importer)
    image = tmp_path/'translated.iso'
    image.write_bytes(b'other translation')
    args = SimpleNamespace(iso=image, id='english', name=None, english_patch=None)
    extracted = []

    class ReachedExtraction(Exception):
        pass

    def extract(iso, package):
        extracted.append((iso, package.name.split('-')[0]))
        raise ReachedExtraction

    monkeypatch.setattr(importer, 'extract_language_iso', extract)
    with pytest.raises(ValueError, match='requires the verified randomprojectsfactory RC3 ISO'):
        importer.run(args)
    assert not extracted
    assert list(languages.iterdir()) == [registration]
    assert registration.read_bytes() == b'previous installation'

    with pytest.raises(ReachedExtraction):
        importer.run(SimpleNamespace(iso=image, id='Alternate', name=None, english_patch=None))
    monkeypatch.setattr(importer, 'ENGLISH_RC3_IMAGE', importer.digest(image))
    with pytest.raises(ReachedExtraction):
        importer.run(args)
    assert extracted == [(image, 'Alternate'), (image, 'English')]
    assert args.name == 'English'
    assert not (languages/'English.lock').exists()
    assert registration.read_bytes() == b'previous installation'


@pytest.mark.parametrize('upgrade',[False,True])
@pytest.mark.parametrize('with_patch',[False,True])
def test_recommended_english_is_registered_only_after_a_successful_build(tmp_path, monkeypatch, upgrade, with_patch):
    spec = importlib.util.spec_from_file_location('nine_english_registration', ROOT/'import_language.py')
    importer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(importer)
    monkeypatch.setattr(importer, 'ROOT', tmp_path)

    languages = tmp_path/'runtime/languages'
    package = languages/'packages/English-rc2'
    (package/'generated').mkdir(parents=True)
    (package/'generated/receipt.json').write_text('{"native_plan":true}', encoding='utf-8')
    (package/'default.xbe').write_bytes(b'rc2 source xbe')
    (package/'native_game.xbe').write_bytes(b'rc2 native image')
    registration = languages/'English.ini'
    old_executable = languages/'packages/English-old/bin/smt9_recomp.exe'
    if upgrade:
        old_executable.parent.mkdir(parents=True)
        old_executable.write_bytes(b'old English executable')
        registration.write_text('[Language]\nState=Ready\nPackage=English-old\nFontPages=9\n', encoding='utf-16')
    previous = registration.read_bytes() if upgrade else None

    def current_registration():
        return registration.read_bytes() if registration.exists() else None

    def build(command, *, env):
        assert current_registration() == previous
        if '--build' in command:
            raise RuntimeError('build interrupted')

    monkeypatch.setitem(sys.modules, 'common', SimpleNamespace(
        visual_studio=lambda: ('cmake', 'ninja', {}), run=build))
    args = SimpleNamespace(id='English', name='English',
                           iso=tmp_path/('Japanese.iso' if with_patch else 'English.iso'),
                           english_patch=tmp_path/'English.xdelta' if with_patch else None)
    with pytest.raises(RuntimeError, match='build interrupted'):
        importer.build_package(args, package, {}, [9, 9], importer.ENGLISH_RC3_IMAGE)
    assert current_registration() == previous

    def successful_build(command, *, env):
        assert current_registration() == previous
        if '--build' in command:
            executable = package/'bin/smt9_recomp.exe'
            executable.parent.mkdir()
            executable.write_bytes(b'rc2 executable')

    monkeypatch.setattr(sys.modules['common'], 'run', successful_build)
    importer.build_package(args, package, {}, [9, 9], importer.ENGLISH_RC3_IMAGE)

    assert registration.read_text(encoding='utf-16').splitlines() == [
        '[Language]', 'State=Ready', 'Package=English-rc2', 'Name=English', 'FontPages=9', 'DefaultEnglish=1']
    receipt = json.loads((package/'receipt.json').read_text(encoding='utf-8'))
    if with_patch:
        assert receipt['iso_sha256'] == importer.ENGLISH_RC3_SOURCE
        assert receipt['external_patch_sha256'] == importer.ENGLISH_RC3_PATCH
        assert receipt['patched_iso_sha256'] == importer.ENGLISH_RC3_IMAGE
    else:
        assert receipt['iso_sha256'] == importer.ENGLISH_RC3_IMAGE
        assert 'external_patch_sha256' not in receipt
    assert not (languages/'English.pending').exists()
    if upgrade:
        assert old_executable.read_bytes() == b'old English executable'


@pytest.mark.parametrize('chinese',[False,True])
def test_native_language_selection_and_defaults(tmp_path,chinese):
    compiler=shutil.which('cl');assert compiler,'requires the existing MSVC environment'
    header=(ROOT/'game/src/game_paths.h.in').read_text(encoding='utf-8')
    header=header.replace('#cmakedefine01 SMT9_WITH_CHINESE','#define SMT9_WITH_CHINESE '+str(int(chinese)))
    for key,value in {'SMT9_ROOT_FROM_EXE':'.','SMT9_IMAGE_RELATIVE':'runtime/native_game.xbe',
                      'SMT9_CHECKPOINT_RELATIVE':'runtime/instant.state','SMT9_IMPORTED_LANGUAGE_ID':''}.items():
        header=header.replace('@'+key+'@',value)
    (tmp_path/'game_paths.h').write_text(header,encoding='utf-8')
    runtime=tmp_path/'runtime';runtime.mkdir()
    package=runtime/'languages/packages/English-test'
    (package/'bin').mkdir(parents=True)
    (package/'bin/smt9_recomp.exe').write_bytes(b'fixture')
    (package/'native_game.xbe').write_bytes(b'fixture')
    (runtime/'languages/English.pending').write_text('[Language]\nState=Ready\nPackage=English-test\nName=English\nFontPages=9\n',encoding='utf-16')
    source=tmp_path/'probe.c'
    source.write_text(r'''
#include "config.h"
#include "game_paths.h"
#include <assert.h>
#include <stdlib.h>
#include <wchar.h>
int main(void) {
    _set_error_mode(_OUT_TO_STDERR);_set_abort_behavior(0,_WRITE_ABORT_MSG|_CALL_REPORTFAULT);
    assert(nine_paths_init());
    NineConfig config;wchar_t error[256];assert(nine_config_read(&config,error,256));
    assert(!wcscmp(config.language,SMT9_WITH_CHINESE?L"Chinese":L"Japanese"));
    wchar_t pending[MAX_PATH],ready[MAX_PATH];
    swprintf_s(pending,MAX_PATH,L"%s/English.pending",SMT9_LANGUAGES_DIR_W);
    swprintf_s(ready,MAX_PATH,L"%s/English.ini",SMT9_LANGUAGES_DIR_W);
    assert(MoveFileW(pending,ready));
    assert(nine_config_read(&config,error,256));
    assert(!wcscmp(config.language,SMT9_WITH_CHINESE?L"Chinese":L"Japanese"));
    NineLanguage legacy;
    assert(nine_language_resolve(L"English",&legacy,error,256) && !legacy.default_english);
    assert(WritePrivateProfileStringW(L"Display",L"Language",L"English",SMT9_CONFIG_PATH_W));
    assert(nine_config_read(&config,error,256) && !wcscmp(config.language,L"English"));
    assert(WritePrivateProfileStringW(L"Display",L"Language",NULL,SMT9_CONFIG_PATH_W));
    assert(WritePrivateProfileStringW(L"Language",L"DefaultEnglish",L"1",ready));
    assert(nine_config_read(&config,error,256));
    assert(!wcscmp(config.language,SMT9_WITH_CHINESE?L"Chinese":L"English"));
    assert(WritePrivateProfileStringW(L"Display",L"Language",L"",SMT9_CONFIG_PATH_W));
    assert(!nine_config_read(&config,error,256));
    assert(WritePrivateProfileStringW(L"Display",L"Language",L"Japanese",SMT9_CONFIG_PATH_W));
    assert(nine_config_read(&config,error,256) && !wcscmp(config.language,L"Japanese"));
    assert(config.multithreaded_graphics==1 && config.vsync==0);
    config.vsync=1;config.refresh_hz=60;assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.vsync==1 && config.refresh_hz==60);
    config.vsync=2;assert(!nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.vsync==1);
    config.vsync=0;config.refresh_hz=30;assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && !config.vsync && config.refresh_hz==30);
    config.multithreaded_graphics=0;assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.multithreaded_graphics==0);
    config.multithreaded_graphics=2;assert(!nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.multithreaded_graphics==0);
    config.multithreaded_graphics=1;assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.multithreaded_graphics==1);
    assert(!wcscmp(config.language,L"Japanese"));
    assert(!wcscmp(config.interface_language,SMT9_WITH_CHINESE?L"Chinese":L"English"));
    NineLanguage item,languages[8];unsigned count=nine_language_list(languages,8);
    assert(count==(SMT9_WITH_CHINESE?3:2));
    assert(nine_language_resolve(L"Chinese",&item,error,256)==SMT9_WITH_CHINESE);
    assert(nine_language_resolve(L"Japanese",&item,error,256)&&item.font_pages==9&&!item.external);
    assert(nine_language_resolve(L"English",&item,error,256)&&item.font_pages==9&&item.external&&item.default_english);
    wcscpy_s(config.language,NINE_LANGUAGE_ID,L"English");
    wcscpy_s(config.interface_language,16,L"Japanese");
    assert(nine_config_write(&config,error,256));assert(nine_config_read(&config,error,256));
    assert(!wcscmp(config.language,L"English")&&!wcscmp(config.interface_language,L"Japanese"));
    wcscpy_s(config.backend,16,L"D3D12");assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256)&&!wcscmp(config.backend,L"D3D12"));
    assert(config.controls.keyboard[8]==VK_OEM_PERIOD && config.controls.gamepad[8]==9);
    config.controls.keyboard[8]='Z';config.controls.gamepad[8]=10;
    config.controls.keyboard[4]=0;config.controls.gamepad[4]=0;
    assert(nine_config_write(&config,error,256));
    memset(&config.controls,0,sizeof config.controls);
    assert(nine_config_read(&config,error,256));
    assert(config.controls.keyboard[8]=='Z' && config.controls.gamepad[8]==10);
    assert(!config.controls.keyboard[4] && !config.controls.gamepad[4]);
    config.controls.keyboard[8]=VK_F8;assert(!nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256) && config.controls.keyboard[8]=='Z');
    wcscpy_s(config.language,NINE_LANGUAGE_ID,L"Chinese");assert(nine_config_write(&config,error,256));
    assert(nine_config_read(&config,error,256)&&!wcscmp(config.language,L"Chinese"));
    assert(nine_language_resolve(config.language,&item,error,256)==SMT9_WITH_CHINESE);
    return 0;
}
''',encoding='utf-8')
    exe=tmp_path/'probe.exe'
    subprocess.run([compiler,'/nologo','/utf-8','/O2','/I'+str(tmp_path),'/I'+str(ROOT/'game/src'),
        str(source),*[str(ROOT/'game/src'/name) for name in ('config.c','language.c','game_paths.c')],
        '/Fe:'+str(exe),'/link','shell32.lib'],cwd=tmp_path,check=True,capture_output=True)
    subprocess.run([str(exe)],cwd=tmp_path,check=True,capture_output=True)
