"""Run the actual download/verify/install workflow against local release fixtures."""
from pathlib import Path
import hashlib, json, shutil, subprocess, zipfile
import pytest

ROOT=Path(__file__).resolve().parents[1]
def sha(data): return hashlib.sha256(data).hexdigest()
def quoted(path): return "'"+str(path).replace("'","''")+"'"

@pytest.mark.parametrize('language,encoding', [
    ('Chinese','utf-16'), ('Japanese','utf-16'), ('English','utf-16'),
    ('Japanese','ascii'), ('"English"','ascii'),
])
def test_interface_language_matches_config(tmp_path, language, encoding):
    (tmp_path/'runtime').mkdir()
    (tmp_path/'smt9_recomp.exe').write_bytes(b'game')
    (tmp_path/'runtime/native_game_jp.xbe').write_bytes(b'Japanese')
    ini=tmp_path/'runtime/NINE.ini'
    content=f'[Interface]\nLanguage={language}\n\n[Display]\nLanguage=Chinese\n'
    ini.write_text(content,encoding=encoding)
    before=ini.read_bytes()
    script=f'''
. {quoted(ROOT/'tools/updater.ps1')} -Installer {quoted(ROOT/'Apply-Update.ps1')} -LibraryOnly
[Threading.Thread]::CurrentThread.CurrentUICulture = [Globalization.CultureInfo]::GetCultureInfo('de-DE')
$script:interfaceLanguage=Get-InterfaceLanguage {quoted(tmp_path)}
$value=Text 'english-text' 'chinese-text' 'japanese-text'
Write-Output ($script:interfaceLanguage+'|'+$value)
'''
    result=subprocess.run([shutil.which('powershell.exe'),'-NoProfile','-ExecutionPolicy','Bypass','-Command',script],capture_output=True)
    expected=language.strip('"')
    assert result.returncode==0,result.stderr
    assert result.stdout.decode().strip()==expected+'|'+expected.lower()+'-text'
    assert ini.read_bytes()==before

@pytest.mark.parametrize('variant,expected', [('japanese','English'),('japanese-chinese','Chinese')])
def test_interface_language_uses_config_build_default(tmp_path,variant,expected):
    (tmp_path/'runtime').mkdir()
    (tmp_path/'smt9_recomp.exe').write_bytes(b'game')
    (tmp_path/'runtime/native_game_jp.xbe').write_bytes(b'Japanese')
    if variant=='japanese-chinese':(tmp_path/'runtime/native_game.xbe').write_bytes(b'Chinese')
    script=f'''
. {quoted(ROOT/'tools/updater.ps1')} -Installer {quoted(ROOT/'Apply-Update.ps1')} -LibraryOnly
[Threading.Thread]::CurrentThread.CurrentUICulture = [Globalization.CultureInfo]::GetCultureInfo('ja-JP')
Get-InterfaceLanguage {quoted(tmp_path)}
'''
    result=subprocess.run([shutil.which('powershell.exe'),'-NoProfile','-ExecutionPolicy','Bypass','-Command',script],capture_output=True)
    assert result.returncode==0,result.stderr
    assert result.stdout.decode().strip()==expected
    assert not (tmp_path/'runtime/NINE.ini').exists()

@pytest.mark.parametrize('variant,case,english', [
    (variant, case, False) for variant in ('japanese','japanese-chinese')
    for case in ('valid','checksum','traversal','missing','tampered')
] + [('japanese-chinese','valid',True)] + [
    ('japanese',case,True) for case in ('valid','english_only','wrong_image','wrong_commit',
        'missing_english','english_digest','english_tamper','registration','unsafe_package','wrong_path','locked')
])
def test_online_update(tmp_path,variant,case,english):
    target=tmp_path/'installed';target.mkdir();(target/'runtime').mkdir()
    (target/'smt9_recomp.exe').write_bytes(b'old game')
    (target/'Config.exe').write_bytes(b'old config')
    (target/'runtime/native_game_jp.xbe').write_bytes(b'Japanese')
    (target/'runtime/NINE.ini').write_bytes(b'keep settings')
    (target/'runtime/instant.slot1.state').write_bytes(b'keep checkpoint')
    (target/'data').mkdir();(target/'data/save.bin').write_bytes(b'keep save')
    (target/'save/states/Japanese').mkdir(parents=True)
    (target/'save/ordinary.sav').write_bytes(b'keep shared save')
    (target/'save/states/Japanese/instant.slot1.state').write_bytes(b'keep new checkpoint')
    identities=[{'path':'runtime/native_game_jp.xbe','sha256':sha(b'Japanese')}]
    if variant=='japanese-chinese':
        (target/'runtime/native_game.xbe').write_bytes(b'Chinese')
        (target/'runtime/fonts').mkdir()
        (target/'runtime/fonts/font2.bin').write_bytes(b'Chinese font')
    payload={'smt9_recomp.exe':b'new game','Config.exe':b'new config','Updater.exe':b'new updater'}
    payload.update({'LICENSES/WINED3D_COPYING.LIB':b'WineD3D license',
                    'LICENSES/DXC_LICENSE_LLVM':b'LLVM license',
                    'LICENSES/DXC_LICENSE_MS':b'Microsoft license'})
    if variant=='japanese-chinese':payload['runtime/native_game.xbe']=b'Updated Chinese text'
    payload['backends/vulkan/dxcompiler.dll']=b'compiler'
    payload['backends/opengl/wined3d.dll']=b'wine'
    rows=[{'path':n,'sha256':sha(data)} for n,data in payload.items()]
    manifest={'format':'smt-nine-program-update','source_commit':'a'*40,'required_files':identities,'files':rows,
              'language_resources':'JapaneseChinese' if variant=='japanese-chinese' else 'Japanese'}
    name='SMT-NINE-recomp-v8.7.6-update-'+variant+'.zip'
    archive=tmp_path/name
    with zipfile.ZipFile(archive,'w') as z:
        for row in rows:z.writestr('payload/'+row['path'],payload[row['path']])
        z.writestr('UPDATE_MANIFEST.json',json.dumps(manifest))
        if case=='traversal':z.writestr('../outside.txt',b'unsafe')
    sums=tmp_path/'SHA256SUMS.txt';sums.write_text(sha(archive.read_bytes())+'  '+name+'\n')
    def asset(path):return {'name':path.name,'size':path.stat().st_size,'digest':'sha256:'+sha(path.read_bytes()),'browser_download_url':'https://github.com/gymzatan/smt-nine-recomp/releases/download/v8.7.6/'+path.name}
    release={'tag_name':'v8.7.6','draft':False,'prerelease':False,'assets':[asset(archive),asset(sums)]}
    protected={}
    pending=len(rows)
    if english:
        languages=target/'runtime/languages'
        pkg=languages/'packages/English-a012345b'
        exe=pkg/'bin/smt9_recomp.exe'
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b'old English')
        package='../outside' if case=='unsafe_package' else pkg.name
        registration=languages/'English.ini'
        registration.write_text(f'[Language]\nState=Ready\nPackage={package}\nDefaultEnglish=1\n', encoding='utf-16')
        if case=='locked':(languages/'English.lock').touch()
        compiler=pkg/'bin/backends/vulkan/dxcompiler.dll'
        wine=pkg/'bin/backends/opengl/wined3d.dll'
        wine.parent.mkdir(parents=True)
        wine.write_bytes(b'old wine')
        if case=='english_only':
            compiler.parent.mkdir(parents=True)
            compiler.write_bytes(b'compiler')
            wine.write_bytes(b'wine')
            protected[compiler]=(compiler.read_bytes(),compiler.stat().st_mtime_ns)
            protected[wine]=(wine.read_bytes(),wine.stat().st_mtime_ns)
            for name,data in payload.items():
                path=target/name
                path.parent.mkdir(exist_ok=True,parents=True)
                path.write_bytes(data)
            pending=0
        pending+=1 if case=='english_only' else 3
        for name,content in [('native_game.xbe',b'RC3'),('receipt.json',b'original import'),
                             ('Media/audio.bin',b'original sound'),('generated/example.c',b'generated')]:
            path=pkg/name
            path.parent.mkdir(exist_ok=True,parents=True)
            path.write_bytes(content)
            protected[path]=(content,path.stat().st_mtime_ns)
        stale=languages/'packages/English-abcabc12/bin/smt9_recomp.exe'
        stale.parent.mkdir(parents=True)
        stale.write_bytes(b'prior import')
        protected[stale]=(stale.read_bytes(),stale.stat().st_mtime_ns)
        if case!='registration':protected[registration]=(registration.read_bytes(),registration.stat().st_mtime_ns)
        extra=tmp_path/'SMT-NINE-recomp-v8.7.6-update-english.zip'
        rel='bin/other.exe' if case=='wrong_path' else 'bin/smt9_recomp.exe'
        addition={'format':manifest['format'],'language_resources':'English',
                  'source_commit':'b'*40 if case=='wrong_commit' else manifest['source_commit'],
                  'required_files':[{'path':'native_game.xbe','sha256':sha(b'wrong' if case=='wrong_image' else b'RC3')}],
                  'files':[{'path':rel,'sha256':sha(b'new English')}]}
        with zipfile.ZipFile(extra,'w') as z:
            z.writestr('payload/'+rel,b'new English')
            z.writestr('UPDATE_MANIFEST.json',json.dumps(addition))
        with sums.open('a') as stream:stream.write(sha(extra.read_bytes())+'  '+extra.name+'\n')
        release['assets'][1]=asset(sums)
        if case!='missing_english':release['assets'].append(asset(extra))
        if case=='english_digest':extra.write_bytes(extra.read_bytes()+b'bad')
    if case=='missing':release['assets'].pop(0)
    if case=='checksum':archive.write_bytes(archive.read_bytes()+b'corruption')
    (tmp_path/'release.json').write_text(json.dumps(release))
    work=tmp_path/'work';work.mkdir()
    before_game=(target/'smt9_recomp.exe').read_text()
    script=tmp_path/'check.ps1'
    script.write_text(f'''
$ErrorActionPreference='Stop'
. {quoted(ROOT/'tools/updater.ps1')} -Target {quoted(target)} -Installer {quoted(ROOT/'Apply-Update.ps1')} -LibraryOnly
function Get-ReleaseMetadata {{ Get-Content -Raw -LiteralPath {quoted(tmp_path/'release.json')} | ConvertFrom-Json }}
function Invoke-WebRequest {{ param($Uri,$Headers,[switch]$UseBasicParsing,$OutFile,$TimeoutSec)
    Copy-Item -LiteralPath (Join-Path {quoted(tmp_path)} ([Uri]$Uri).Segments[-1]) -Destination $OutFile
}}
$plan=Get-UpdatePlan {quoted(target)} {quoted(work)} {quoted(ROOT/'Apply-Update.ps1')}
if ($plan.ChangedFiles -ne {pending}) {{ throw 'Wrong pending count' }}
if (([IO.File]::ReadAllText({quoted(target/'smt9_recomp.exe')})) -ne '{before_game}') {{ throw 'Check wrote installed files' }}
{("[IO.File]::WriteAllText("+quoted(work/'bundle/payload/Config.exe')+",'tampered')") if case=='tampered' else ''}
{("[IO.File]::WriteAllText("+quoted(work/'english/payload/bin/smt9_recomp.exe')+",'tampered')") if case=='english_tamper' else ''}
{("[IO.File]::WriteAllText("+quoted(registration)+",[IO.File]::ReadAllText("+quoted(registration)+").Replace('a012345b','abcabc12'),[Text.Encoding]::Unicode)") if case=='registration' else ''}
Install-UpdatePlan {quoted(target)} {quoted(work)} {quoted(ROOT/'Apply-Update.ps1')} | ConvertTo-Json
[void][IO.Directory]::CreateDirectory({quoted(work/'repeat')})
$again=Get-UpdatePlan {quoted(target)} {quoted(work/'repeat')} {quoted(ROOT/'Apply-Update.ps1')}
if ($again.ChangedFiles -ne 0) {{ throw 'Not current after update' }}
''',encoding='utf-8-sig')
    result=subprocess.run([shutil.which('powershell.exe'),'-NoProfile','-ExecutionPolicy','Bypass','-File',str(script)],capture_output=True)
    valid=case in ('valid','english_only')
    assert (result.returncode==0)==valid,result.stdout+result.stderr
    if english:
        assert exe.read_bytes()==(b'new English' if valid else b'old English')
        assert wine.read_bytes()==(b'wine' if valid else b'old wine')
        assert compiler.exists()==valid
        if valid:assert compiler.read_bytes()==b'compiler'
        for path,snapshot in protected.items():assert (path.read_bytes(),path.stat().st_mtime_ns)==snapshot
    if not valid:
        expected={'checksum':b'checksum differs','traversal':b'Unsafe update path','missing':b'unique update','tampered':b'payload is missing or damaged',
            'wrong_image':b'installed English game image','wrong_commit':b'does not match the base release',
            'missing_english':b'unique update for english','english_digest':b'checksum differs',
            'english_tamper':b'payload is missing or damaged','registration':b'installation changed',
            'unsafe_package':b'completed RC3 import','wrong_path':b'does not match the base release',
            'locked':b'Finish the English import'}[case]
        assert expected in result.stderr,result.stderr
    assert (target/'smt9_recomp.exe').read_bytes()==(b'new game' if valid else b'old game')
    assert (target/'runtime/NINE.ini').read_bytes()==b'keep settings'
    assert (target/'runtime/instant.slot1.state').read_bytes()==b'keep checkpoint'
    assert (target/'data/save.bin').read_bytes()==b'keep save'
    assert (target/'save/ordinary.sav').read_bytes()==b'keep shared save'
    assert (target/'save/states/Japanese/instant.slot1.state').read_bytes()==b'keep new checkpoint'
    for name in ('LICENSES/WINED3D_COPYING.LIB', 'LICENSES/DXC_LICENSE_LLVM', 'LICENSES/DXC_LICENSE_MS'):
        if valid:assert (target/name).read_bytes()==payload[name]
        else:assert not (target/name).exists()
    if variant=='japanese-chinese':
        assert (target/'runtime/native_game.xbe').read_bytes()==(b'Updated Chinese text' if valid else b'Chinese')
        assert (target/'runtime/fonts/font2.bin').read_bytes()==b'Chinese font'
    else:assert not (target/'runtime/native_game.xbe').exists()
    assert not (tmp_path/'outside.txt').exists()
