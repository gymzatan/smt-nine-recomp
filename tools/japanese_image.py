"""Check the installed Japanese reference used for language imports."""
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from common import ROOT, digest


def verify_japanese_image(root, *, repair=False):
    record = root/'build/localization/images.json'
    if not record.is_file():
        raise ValueError('Missing build/localization/images.json. Use the original completed source build folder.')
    expected = json.loads(record.read_text(encoding='utf-8'))['japanese_sha256']
    target = root/'runtime/native_game_jp.xbe'
    actual = digest(target) if target.is_file() else 'missing'
    print(f'runtime/native_game_jp.xbe SHA-256 {actual}', flush=True)
    if actual == expected:
        return
    print(f'Build expected {expected}', flush=True)
    if not repair:
        raise ValueError('The installed runtime/native_game_jp.xbe does not match this build. '
                         'Close the game and Config, run Repair-English-Import.cmd, then retry the import.')

    from game_patches import _prepare_original_layout
    retail = json.loads((root/'config/retail.json').read_text(encoding='utf-8'))
    original = next((row for row in retail['files'] if row['path'] == 'default.xbe'), None)
    source = root/'data/japanese/default.xbe'
    if not original or not source.is_file() or digest(source) != original['sha256']:
        raise ValueError('Restore data/japanese/default.xbe from the original Japanese disc first.')
    with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
        candidate = _prepare_original_layout(source, Path(tmp)/target.name)
        if digest(candidate) != expected:
            raise ValueError('The rebuilt Japanese file does not match build/localization/images.json. '
                             'Check that the source files and build belong together.')
        if target.exists():
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name+'.',
                                             suffix='.bak', delete=False) as backup:
                with target.open('rb') as old:
                    shutil.copyfileobj(old, backup)
            print('Backup saved in runtime/', Path(backup.name).name, sep='')
        os.replace(candidate, target)
    print('Restored runtime/native_game_jp.xbe from verified Japanese data.')


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))
    import import_language
    print('import_language.py SHA-256', digest(ROOT/'import_language.py'))
    if not hasattr(import_language, 'ENGLISH_RC3_IMAGE'):
        sys.exit('This importer does not support the requested English patch. Update the source checkout and run update.cmd.')
    for folder in (ROOT/'runtime/languages/packages').glob('English-*'):
        if not (folder/'receipt.json').exists():
            for name in ('default.xbe', 'native_game.xbe'):
                if (folder/name).is_file():
                    print(f'{folder.name}/{name} SHA-256', digest(folder/name))
    try:
        verify_japanese_image(ROOT, repair=True)
    except (OSError, ValueError, KeyError) as exc:
        sys.exit(str(exc))
    print('Japanese reference verified. Retry the English import in Config.')
