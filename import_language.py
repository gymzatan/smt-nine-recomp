"""Import a translated NINE ISO using the existing Xiso reader and recompiler."""
from pathlib import Path, PurePosixPath
import argparse
import bisect
import contextlib
import hashlib
from itertools import pairwise
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import uuid

ROOT = Path(__file__).resolve().parent
ENGLISH_RC3_SOURCE = '9f040606b4af02a9d8a32d3d0175da189f3556b0c2541d953a39c69bca8c2521'
ENGLISH_RC3_PATCH = '61729d907700fbd5d2ee048c3bbc8b6d09daed1fda2c526e92b5c31719b4be7d'
ENGLISH_RC3_IMAGE = 'f30c8dc6eefcf7811afb4a30c792737bb77b2de5418c68419b2eea1e43ec1961'

sys.path.insert(0, str(ROOT / 'vendor/xboxrecomp'))
from tools.xiso.xdvdfs import Xiso
from tools.xbe_parser.xbe_parser import XBEParser
from tools.recomp import config
from tools.recomp.translator import BatchTranslator
from game_patches import _prepare_original_layout, prepare_battle_camera

sys.path.insert(0, str(ROOT / 'tools'))
from japanese_image import verify_japanese_image


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def check_english_patch(source_sha, patch, xdelta=None):
    if digest(patch) != ENGLISH_RC3_PATCH:
        raise ValueError('Select SMT-NINE-English-RC3.xdelta from the translation project release.')
    if source_sha != ENGLISH_RC3_SOURCE:
        raise ValueError('The English patch requires the Japanese XISO whose SHA-256 begins 9f040606. See the RC3 release for the full checksum.')
    executable = xdelta or shutil.which('xdelta3')
    if executable is None:
        raise ValueError('Install xdelta3 and add it to PATH, or import the already patched ISO.')
    return Path(executable).resolve()


def apply_english_patch(source, patch, output, xdelta):
    executable = check_english_patch(digest(source), patch, xdelta)
    print('Applying the English translation to a temporary image.',flush=True)
    subprocess.run([str(executable),'-d','-s',str(source.resolve()),str(patch.resolve()),str(output)],
                   check=True)
    if digest(output) != ENGLISH_RC3_IMAGE:
        raise ValueError('The patched English image differs from the published RC3 checksum.')


def register_imported_helpers(batch, dispatch, additions):
    text = dispatch.read_text(encoding='utf-8')
    entries = [(int(address,16),name,'') for address,name in re.findall(
        r'\{ 0x([0-9A-F]{8})u, \(recomp_func_t\)(\w+) \}',text)]
    existing = {address for address,_,_ in entries}
    if len(existing)!=len(entries) or existing.intersection(additions):
        raise ValueError('Imported helper duplicates an existing dispatch identity.')
    entries.extend((address,f'sub_{address:08X}','') for address in additions)
    # Retain the accepted extra forward declarations; the original writer
    # owns table ordering, cardinality and the full flat-address span.
    anchor = '} recomp_entry_t;'
    declarations = text[text.index(anchor)+len(anchor):text.index('static const recomp_entry_t g_recomp_table[]')]
    batch._write_dispatch_table(sorted(entries),str(dispatch),'recomp_funcs.h')
    emitted = dispatch.read_text(encoding='utf-8')
    emitted = emitted.replace(anchor+'\n\n',anchor+declarations,1)
    dispatch.write_text(emitted,encoding='utf-8')


def _recover_imported_cfg(batch, virtual, address, end, limit, executable, appended, *, helper=False):
    """Follow imported caves and proven PUSH imm32/RET transfers in the original frame."""
    entries = {address}
    stack_jumps = {}
    stops = set(batch.func_db) - {address} if helper else set()
    translator = batch.translator
    while True:
        lower = min(entries)
        instructions = translator.disasm.disassemble_cfg(
            bytes(virtual[lower:limit]),lower,limit,entries,stop_addresses=stops,
            stop_mnemonics=('int3','ud2','hlt','iret','iretd'),stack_jumps=stack_jumps)
        if not instructions:
            raise ValueError(f'Imported entry is not decoded at {address:X}.')
        decoded = {ins.address for ins in instructions}
        _, computed = translator._indirect_code_refs(instructions,lower,limit,
            proof_mode=True,return_jump_edges=True)
        local_jumps = {pc:sorted(targets) for pc,targets in computed.items()
                       if all(address<=target<end or target in decoded for target in targets)}
        branches = {target for ins in instructions for target in (ins.jump_target,ins.call_target)
                    if target is not None}
        incoming = entries | branches | {target for targets in computed.values() for target in targets}
        discovered = {}
        for push,ret in pairwise(instructions):
            if (not push.bytes_hex.startswith('68') or push.size!=5 or push.mnemonic!='push'
                or push.end_address!=ret.address or ret.bytes_hex!='c3'
                or not any(lo<=ret.address<hi for lo,hi in appended)):
                continue
            target = push.operands[0].imm
            if not any(lo<=target<hi for lo,hi in executable):
                continue
            if ret.address in incoming or ret.address in batch.func_db:
                raise ValueError(f'Imported stack branch at {ret.address:X} has an independent entry.')
            discovered[ret.address] = target

        new_branches = discovered.keys() - stack_jumps.keys()
        local_stack_targets = {target for target in discovered.values()
                              if target not in batch.func_db or target==address}
        missing = ({target for targets in local_jumps.values() for target in targets}
                   | local_stack_targets) - decoded
        if not new_branches and not missing:
            return {'end':max(ins.end_address for ins in instructions),'instructions':instructions,
                    'jump_tables':{},'register_jump_targets':local_jumps,
                    'imported_stack_jumps':stack_jumps,'imported_helper':helper}
        if not new_branches and missing<=entries:
            raise ValueError(f'Imported return at {min(missing):X} has no decoded instruction.')
        stack_jumps.update(discovered)
        if new_branches:
            # A stack transfer to a registered entry uses the existing tail
            # path. All other proven targets share the current activation.
            stops.update(target for target in discovered.values()
                         if target in batch.func_db and target!=address)
            limit = len(virtual)
        entries.update(missing)


def _imported_transfer_targets(translator, instructions, limit, appended):
    """Collect extension entries without narrowing register dispatch."""
    local = {ins.address for ins in instructions}
    preceding = {ins.end_address:ins for ins in instructions}
    indirect = False
    for instruction in instructions:
        target = instruction.call_target
        if instruction.is_call and target is None:
            indirect = True
        if instruction.is_branch and instruction.jump_target not in local:
            target = instruction.jump_target
        if (target is None and (instruction.is_call or instruction.mnemonic=='jmp')
            and instruction.operands and instruction.operands[0].type=='reg'):
            # Register the reachable immediate entry without restricting
            # the existing register-indirect call or jump dispatch.
            previous = preceding.get(instruction.address)
            if (previous and previous.mnemonic=='mov' and len(previous.operands)==2
                and previous.operands[0].type=='reg'
                and previous.operands[0].reg==instruction.operands[0].reg
                and previous.operands[1].type=='imm'):
                candidate = previous.operands[1].imm
                if any(lo<=candidate<hi for lo,hi in appended):
                    target = candidate
        if target is not None:
            yield target
    if indirect and appended:
        # The translator also proves calls through a saved pointer that is
        # reloaded before the caller prepares its arguments.
        _, calls = translator._indirect_code_refs(
            instructions, min(local), limit, proof_mode=True, return_call_refs=True)
        for target in sorted(calls):
            if any(lo<=target<hi for lo,hi in appended):
                yield target


def prepare_imported_code(image, original):
    """Resolve translated functions and reachable code caves with the existing CFG."""
    source, baseline = image.read_bytes(), original.read_bytes()
    parsed, retail = XBEParser(str(image)).parse(), XBEParser(str(original)).parse()
    original_count = len(retail.sections)
    original_sections = parsed.sections[:original_count]

    def layout(section):
        return (section.name, section.virtual_addr, section.raw_addr, section.raw_size)

    for i, expected in enumerate(retail.sections):
        actual = original_sections[i] if i < len(original_sections) else None
        if actual is None or layout(actual) != layout(expected):
            print(f'{image.name} SHA-256 {hashlib.sha256(source).hexdigest()}')
            print(f'{original.name} SHA-256 {hashlib.sha256(baseline).hexdigest()}')
            raise ValueError(f'Imported executable section {i+1} differs from the supported NINE build. '
                             f'Expected {layout(expected)}, found {layout(actual) if actual is not None else "missing"} '
                             '(name, virtual address, file offset, size).')

    # New sections carry translation tables and code reached from original
    # functions. The existing function addresses and file offsets must hold.
    append_file = max(s.raw_addr + s.raw_size for s in original_sections)
    append_guest = max(s.virtual_addr + s.virtual_size for s in original_sections)
    for section in parsed.sections[original_count:]:
        end_file = section.raw_addr + section.raw_size
        end_guest = section.virtual_addr + section.virtual_size
        if (section.raw_addr < append_file or end_file > len(source)
            or section.virtual_addr < append_guest or end_guest > 64 * 1024 * 1024
            or not 0 < section.raw_size <= section.virtual_size):
            raise ValueError(f'Imported section {section.name!r} does not extend the original image safely.')
        append_file, append_guest = end_file, end_guest
    functions = json.loads((ROOT / 'config/functions.json').read_text(encoding='utf-8'))
    changed = set()
    changed_addresses = []
    for section in original_sections:
        if not section.flags & 4 or section.name in ('.data', '.rdata', '.data1'):
            continue
        offsets = [i for i in range(section.raw_size)
                   if source[section.raw_addr+i] != baseline[section.raw_addr+i]]
        if not offsets:
            continue
        for f in functions:
            start, end = int(f['start'], 16), int(f['end'], 16)
            lo = bisect.bisect_left(offsets, start-section.virtual_addr)
            if lo < len(offsets) and section.virtual_addr+offsets[lo] < end:
                changed.add(start)
        changed_addresses.extend(section.virtual_addr+offset for offset in offsets)
    metadata = ROOT / 'config'
    config.configure_from_xbe(str(image))
    batch = BatchTranslator(str(image), str(metadata / 'functions.json'),
        str(metadata / 'labels.json'), str(metadata / 'identified_functions.json'),
        str(metadata / 'abi_functions.json'), continuations=True)
    # Boundary repair belongs to BatchTranslator; consume its final identities.
    uncovered=[]
    for va in changed_addresses:
        owners=[start for start,info in batch.func_db.items() if start<=va<info['end']]
        if not owners: uncovered.append(va)
        changed.update(owners)
    # Bytes with no existing compiled consumer remain in the loaded ISO image.
    # They do not justify inventing new function boundaries or a second engine.
    changed.difference_update(batch.translator.owned_function_starts)
    # The canonical CFG decoder follows the translation patch's direct branch
    # caves. Keep those instructions in their owner so flags/frame survive.
    virtual_end = max(s.virtual_addr+s.raw_size for s in parsed.sections)
    virtual = bytearray(virtual_end)
    for section in parsed.sections:
        virtual[section.virtual_addr:section.virtual_addr+section.raw_size] = source[section.raw_addr:section.raw_addr+section.raw_size]
    additions = {}
    pending = sorted(changed)
    executable = [(s.virtual_addr,s.virtual_addr+min(s.raw_size,s.virtual_size))
                  for s in parsed.sections if s.flags & 4]
    appended = [(s.virtual_addr,s.virtual_addr+s.raw_size)
                for s in parsed.sections[original_count:] if s.flags & 4]
    for address in pending:
        end = batch.func_db[address]['end']
        if address in additions:
            instructions = batch.translator._recovered_cfg[address]['instructions']
        else:
            instructions, _ = batch.translator.decode_function(address, end)
            external = [i.jump_target for i in instructions if i.is_jump and i.jump_target is not None
                        and not address <= i.jump_target < end and i.jump_target not in batch.func_db]
            if external:
                graph = _recover_imported_cfg(batch,virtual,address,end,virtual_end,executable,appended)
                for instruction in graph['instructions']:
                    target = instruction.jump_target
                    if (target is not None and not (address<=target<end) and target in batch.func_db
                        and not instruction.is_stack_jump):
                        raise ValueError(f'Noncontiguous patch branches into another function at {target:X}; explicit integration required.')
                batch.translator._recovered_cfg[address] = graph
                instructions = graph['instructions']

        for target in _imported_transfer_targets(batch.translator, instructions, virtual_end, appended):
            if target in batch.func_db:
                continue
            limit = next((hi for lo,hi in executable if lo<=target<hi),None)
            if limit is None:
                raise ValueError(f'Imported transfer target is not file backed: {target:X}')
            graph = _recover_imported_cfg(batch,virtual,target,limit,limit,executable,appended,helper=True)
            body = graph['instructions']
            if not body or not (body[-1].is_ret or body[-1].is_jump):
                raise ValueError(f'New imported helper has no bounded return or tail: {target:X}')
            helper_end = graph['end']
            additions[target] = {'start':f'0x{target:08X}', 'end':helper_end,
                'name':f'sub_{target:08X}', 'size':helper_end-target}
            batch.func_db[target] = additions[target]
            batch.translator._recovered_cfg[target] = graph
            pending.append(target)
    return batch, changed, additions, uncovered


def generate(package, generated=None):
    """Retain accepted native bodies; lift only changed code and reachable caves."""
    image = package / 'native_game.xbe'
    original = ROOT / 'runtime/native_game_jp.xbe'
    imported_code = prepare_imported_code(image, original)
    batch, changed, additions, uncovered = imported_code
    if generated is None:
        generated = package / 'generated'
    shared = ROOT / 'build/generated'
    receipt = json.loads((shared / 'receipt.json').read_text(encoding='utf-8'))
    if plan := receipt.get('native_plan'):
        images = json.loads((ROOT / 'build/localization/images.json').read_text(encoding='utf-8'))
        shared_image = ROOT / ('runtime/native_game.xbe' if images['with_chinese']
                               else 'build/localization/native_codegen.xbe')
        if digest(shared_image) != receipt['image_sha256']:
            raise ValueError('Imported build uses a different shared code-generation image.')
        sys.path.insert(0, str(ROOT / 'tools'))
        from generate import generate as generate_title
        generate_title(shared_image, generated, emit_native_group=True, native_roots=plan['roots'],
                       native_runtime_dispatch=plan['runtime_dispatch'],
                       native_indirect={int(site): targets for site, targets in plan['indirect'].items()},
                       native_indirect_cells={int(cell): targets for cell, targets in plan['indirect_cells'].items()},
                       imported_code=imported_code)
        return {'changed_functions':[f'{pc:08X}' for pc in sorted(changed)],
                'new_helpers':[f'{pc:08X}' for pc in sorted(additions)],
                'changed_bytes_without_existing_function':[f'{pc:08X}' for pc in uncovered]}
    shutil.copytree(shared, generated)
    texts = {path: path.read_text(encoding='utf-8') for path in generated.glob('recomp_*.c')}
    records = []
    for address in sorted(changed):
        pattern = re.compile(rf'^void sub_{address:08X}(?P<suffix>_gen)?\(void\)\n\{{.*?^\}}', re.M|re.S)
        matches = [(path, match) for path, text in texts.items() for match in pattern.finditer(text)]
        if len(matches) != 1:
            raise ValueError(f'Changed function {address:X} has {len(matches)} native consumers; explicit integration required.')
        path, match = matches[0]
        body = batch.translate_single(address)
        if not body or 'TODO' in body or 'UNSUPPORTED' in body:
            raise ValueError(f'Original translator cannot lift changed function {address:X}.')
        if match['suffix']:
            body = body.replace(f'void sub_{address:08X}(void)',f'void sub_{address:08X}_gen(void)',1)
        definition = body.index('void sub_')
        texts[path] = texts[path][:match.start()] + body[definition:] + texts[path][match.end():]
        records.append(f'{address:08X}')
    for path, text in texts.items():
        path.write_text(text, encoding='utf-8')
    if additions:
        declarations = '\n'.join(f'void sub_{a:08X}(void);' for a in sorted(additions))+'\n'
        header = generated / 'recomp_funcs.h'
        header.write_text(header.read_text(encoding='utf-8')+'\n'+declarations,encoding='utf-8')
        bodies = []
        for address in sorted(additions):
            body = batch.translate_single(address)
            if not body or 'TODO' in body or 'UNSUPPORTED' in body:
                raise ValueError(f'Original translator cannot lift new helper {address:X}.')
            bodies.append(body)
        (generated/'recomp_imported_helpers.c').write_text('#define RECOMP_GENERATED_CODE\n#include "recomp_funcs.h"\n#include "kernel/recomp_continuation.h"\n#include <math.h>\n'+'\n'.join(bodies),encoding='utf-8')
        dispatch = generated/'recomp_dispatch.c'
        register_imported_helpers(batch,dispatch,additions)
    prepare_battle_camera(generated)
    return {'changed_functions':records,'new_helpers':[f'{a:08X}' for a in sorted(additions)],
            'changed_bytes_without_existing_function':[f'{a:08X}' for a in uncovered]}


def refresh_generated(package):
    """Refresh installed source through the same baseline/translation generator."""
    with tempfile.TemporaryDirectory(prefix='source-update-', dir=package) as temporary:
        incoming = Path(temporary) / 'generated'
        generation = generate(package, incoming)
        destination = package / 'generated'
        destination.mkdir(exist_ok=True)
        # A failed translation leaves the installed sources and program intact.
        # Only generator-owned files are replaced after successful generation.
        files = {path.relative_to(incoming): path for path in incoming.rglob('*') if path.is_file()}
        output_root = destination.resolve()
        for relative, source in files.items():
            target = destination / relative
            target.resolve().relative_to(output_root)
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        for stale in destination.glob('recomp_*.c'):
            if stale.relative_to(destination) not in files:
                stale.unlink()
    return generation


def imported_build_configuration(package, language, cmake, ninja):
    generated = package/'generated'
    receipt = json.loads((generated/'receipt.json').read_text(encoding='utf-8'))
    native = 'ON' if receipt.get('native_plan') else 'OFF'
    return [cmake,'-S',ROOT/'game','-B',package/'build','-G','Ninja','-DCMAKE_MAKE_PROGRAM='+str(ninja),
            '-DCMAKE_BUILD_TYPE=Release','-DSMT9_MACHINE_CHECKPOINT=ON','-DSMT9_NATIVE_EXECUTION='+native,
            '-DSMT9_RECOMP_GEN_DIR='+str(generated),
            '-DSMT9_IMPORTED_LANGUAGE_ROOT='+package.as_posix(),'-DSMT9_IMPORTED_LANGUAGE_ID='+language,
            '-DCMAKE_RUNTIME_OUTPUT_DIRECTORY='+str(package/'bin')]


def build_package(args,package,generation,fonts,image_sha):
    languages=ROOT/'runtime/languages'
    sys.path.insert(0,str(ROOT/'tools'))
    from common import visual_studio,run as build_run
    cmake,ninja,environment=visual_studio()
    build=package/'build'; binary=package/'bin'
    print('Building imported native executable.',flush=True)
    build_run(imported_build_configuration(package,args.id,cmake,ninja),env=environment)
    build_run([cmake,'--build',build,'--target','smt9_recomp','--parallel','4'],env=environment)
    input_sha=ENGLISH_RC3_SOURCE if args.english_patch else image_sha
    receipt={'language':args.id,'name':args.name,'iso':str(args.iso.resolve()),'iso_sha256':input_sha,
        'source_xbe_sha256':digest(package/'default.xbe'),'native_xbe_sha256':digest(package/'native_game.xbe'),
        'executable_sha256':digest(binary/'smt9_recomp.exe'),'font_pages':fonts[0],**generation}
    if args.english_patch:
        receipt.update(patched_iso_sha256=image_sha,external_patch_sha256=ENGLISH_RC3_PATCH)
    (package/'receipt.json').write_text(json.dumps(receipt,indent=2),encoding='utf-8')
    pending=languages/(args.id+'.pending')
    registration = f'[Language]\nState=Ready\nPackage={package.name}\nName={args.name}\nFontPages={fonts[0]}\n'
    if args.id == 'English' and image_sha == ENGLISH_RC3_IMAGE:
        registration += 'DefaultEnglish=1\n'
    pending.write_text(registration, encoding='utf-16')
    os.replace(pending,languages/(args.id+'.ini'))
    print('Language ready:',package,flush=True)


def extract_language_iso(image, package):
    with Xiso(str(image)) as iso:
        exe = iso.find('default.xbe')
        if exe is None:
            raise ValueError('ISO contains no default.xbe.')
        (package/'default.xbe').write_bytes(iso.read(exe))
        for directory,entry in iso.walk():
            if '/' in entry.name or '\\' in entry.name or ':' in entry.name:
                raise ValueError('Unsafe ISO entry name.')
            relative = PurePosixPath(directory.replace('\\','/'))/entry.name
            if not relative.parts or relative.parts[0].casefold()!='media':
                continue
            if relative.is_absolute() or any(p in ('..','.') or ':' in p for p in relative.parts):
                raise ValueError('Unsafe ISO path.')
            target = package.joinpath(*relative.parts)
            if entry.is_dir: target.mkdir(parents=True,exist_ok=True)
            else:
                target.parent.mkdir(parents=True,exist_ok=True)
                iso.extract(entry,str(target))


def run(args):
    if args.id.casefold() == 'english':
        args.id = 'English'
    if args.english_patch and args.id != 'English':
        raise ValueError('Import the recommended translation with the English language ID.')
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,30}',args.id) or args.id.casefold() in ('chinese','japanese'):
        raise ValueError('Use a new language ID of at most31 ASCII letters/digits/_/-, starting with a letter.')
    if args.name is None:
        args.name = args.id
    if not args.name or len(args.name)>79 or any(c in args.name for c in '\r\n[]"'):
        raise ValueError('Invalid language display name.')
    verify_japanese_image(ROOT)
    if not args.english_patch:
        image_sha = digest(args.iso)
        if args.id == 'English' and image_sha != ENGLISH_RC3_IMAGE:
            raise ValueError('English requires the verified randomprojectsfactory RC3 ISO or its .xdelta patch. Use a different language ID for another translation.')
    languages = ROOT/'runtime/languages'
    languages.mkdir(parents=True,exist_ok=True)
    lock = languages/(args.id+'.lock')
    lock.open('x').close()
    try:
        package = languages/'packages'/(args.id+'-'+uuid.uuid4().hex[:8])
        with contextlib.ExitStack() as stack:
            image = args.iso
            if args.english_patch:
                scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix='english-image-',dir=languages))
                image = Path(scratch)/'english.iso'
                apply_english_patch(args.iso,args.english_patch,image,args.xdelta)
                image_sha = ENGLISH_RC3_IMAGE
            package.mkdir(parents=True)
            print('Extracting language ISO:',image,flush=True)
            extract_language_iso(image,package)
        sys.path.insert(0,str(ROOT/'font_pipeline'))
        from expand_font import parse_xpr_descriptors,HEADER_SIZE,BC1_PAGE_BYTES
        fonts=[]
        for name in ('sys_f18.xpr','sys_f24.xpr'):
            data=(package/'Media/SysFont'/name).read_bytes()
            pages=len(parse_xpr_descriptors(data[:HEADER_SIZE]))
            if data[:4]!=b'XPR0' or len(data)!=HEADER_SIZE+pages*BC1_PAGE_BYTES or not 0<pages<128:
                raise ValueError('Imported font texture pages are invalid.')
            fonts.append(pages)
        if fonts[0]!=fonts[1]: raise ValueError('Imported font page counts disagree.')
        _prepare_original_layout(package/'default.xbe',package/'native_game.xbe')
        print('Regenerating changed native functions.',flush=True)
        generation=generate(package)
        build_package(args,package,generation,fonts,image_sha)
    finally:
        lock.unlink()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--iso',type=Path,required=True,help='Patched game ISO (verified RC3 for the English ID), or the original Japanese XISO with --english-patch')
    parser.add_argument('--english-patch',type=Path,help='The recommended SMT NINE English patch from randomprojectsfactory')
    parser.add_argument('--xdelta',type=Path,help='Path to xdelta3.exe when it is not on PATH')
    parser.add_argument('--id',default='English')
    parser.add_argument('--name')
    args=parser.parse_args()
    logdir=ROOT/'runtime/languages';logdir.mkdir(parents=True,exist_ok=True)
    safe_id=args.id if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,30}',args.id) else 'Invalid'
    with (logdir/(safe_id+'.import.log')).open('w',encoding='utf-8',buffering=1) as log:
        with contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
            try: run(args)
            except Exception as error:
                traceback.print_exc()
                (logdir/(safe_id+'.error.txt')).write_text('[Import]\nError='+str(error).replace('\n',' ')+'\n',encoding='utf-16')
                sys.exit(1)
