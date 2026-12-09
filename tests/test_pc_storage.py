"""Exercise the production PC path and file APIs without disk-image backing."""
from pathlib import Path
import shutil
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('chinese', [False, True])
def test_directory_storage_and_save_roundtrip(tmp_path, chinese):
    compiler = shutil.which('cl')
    assert compiler, 'requires the existing MSVC environment'
    header=(ROOT/'game/src/game_paths.h.in').read_text(encoding='utf-8')
    header=header.replace('#cmakedefine01 SMT9_WITH_CHINESE',
                          '#define SMT9_WITH_CHINESE '+str(int(chinese)))
    for key,value in {'SMT9_ROOT_FROM_EXE':'.','SMT9_IMAGE_RELATIVE':'runtime/native_game.xbe',
                      'SMT9_CHECKPOINT_RELATIVE':'runtime/instant.state','SMT9_IMPORTED_LANGUAGE_ID':''}.items():
        header=header.replace('@'+key+'@',value)
    (tmp_path/'game_paths.h').write_text(header,encoding='utf-8')
    for name,body in {'data/japanese/Media/language.fixture':b'Japanese',
                      'runtime/languages/packages/English-test/Media/language.fixture':b'English',
                      'runtime/languages/packages/English-test/native_game.xbe':b'fixture',
                      'runtime/languages/packages/English-test/bin/smt9_recomp.exe':b'fixture'}.items():
        p=tmp_path/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(body)
    (tmp_path/'runtime/languages/English.ini').write_text(
        '[Language]\nState=Ready\nPackage=English-test\nName=English\nFontPages=9\n',encoding='utf-16')
    main=(ROOT/'game/src/main.c').read_text(encoding='utf-8')
    start=main.index('    /* Step 4: Set game directory for file I/O path translation */')
    end=main.index('    /* Step 5: Initialize kernel bridge',start)
    startup=main[start:end]
    source = tmp_path/'probe.c'
    source.write_text(r'''
#include "kernel.h"
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <shlobj.h>
#include "game_paths.h"
#include "language.h"
#define YOUR_GAME_DIR SMT9_GAME_DIR
static NineLanguage s_language;
static int smt9_is_japanese(void) { return !wcscmp(s_language.id,L"Japanese"); }
void xbox_log(int level, const char *category, const char *format, ...) {}
void xbox_path_set_language_media(const char *, const char *);
const char *xbox_LookupSymbolicLink(const char *name) { return NULL; }
int xbox_SymbolicLinkPath(const char *name,const char *rest,wchar_t *path,DWORD capacity) { return 0; }
/* Object ownership is exercised by the integrated kernel fixture. */
extern NTSTATUS NTAPI NtClose(HANDLE);
NTSTATUS xbox_kernel_close_handle(HANDLE handle) { return NtClose(handle); }
NTSTATUS xbox_kernel_prepare_file_open(PXBOX_OBJECT_ATTRIBUTES oa,WCHAR *path,DWORD size,uint32_t *device,int *volume,const XboxFileOpenLookup *lookup) {
    *device=0;*volume=0;return xbox_FileObjectPath(oa,path,size)?0:STATUS_OBJECT_PATH_NOT_FOUND;
}
void xbox_kernel_release_file_device(uint32_t device) { assert(!device); }
NTSTATUS xbox_kernel_begin_file_open(PHANDLE a,ACCESS_MASK b,PXBOX_OBJECT_ATTRIBUTES c,
    PXBOX_IO_STATUS_BLOCK d,PLARGE_INTEGER e,ULONG f,ULONG g,ULONG h,ULONG i,
    int *handled,WCHAR *path,DWORD size,uint32_t *device,int *volume) {
    *handled=0;return xbox_kernel_prepare_file_open(c,path,size,device,volume,NULL);
}
static HANDLE optical_fixture_handle;
NTSTATUS xbox_kernel_file_volume_status(HANDLE handle,unsigned *device_type) {
    if(device_type)*device_type=handle==optical_fixture_handle?2:0;
    return 0;
}
NTSTATUS xbox_kernel_dismount_file_volume(HANDLE handle) { return STATUS_INVALID_DEVICE_REQUEST; }
int xbox_kernel_wait_release_cpu(void) { abort(); }


/* This isolated filesystem fixture observes the renderer write boundary;
 * real GPU ownership and invalidation are checked by the renderer suite. */
static void *expected_write;static size_t expected_bytes;static unsigned write_open,write_calls;
static int code_range_retired;
int nv2a_pb_host_write_begin(void *address,size_t bytes) {
    assert(address==expected_write && bytes==expected_bytes && !write_open);
    code_range_retired=0;write_open=1;++write_calls;return 0;
}
void xbox_RetireNativeCodeRange(const void *address,size_t bytes) {
    assert(write_open && !code_range_retired && address==expected_write && bytes==expected_bytes);
    code_range_retired=1;
}
void nv2a_pb_host_write_end(int held) { assert(!held && write_open && code_range_retired);write_open=0; }

static int initialize_selected_paths(void) {
@GAME_PATH_SETUP@
    return 0;
}
static void check_selected_paths(const char *root,const char *body) {
    const char *names[]={"\\Device\\CdRom0","D:\\"};
    XBOX_ANSI_STRING name={0};XBOX_OBJECT_ATTRIBUTES oa={0};oa.ObjectName=&name;
    HANDLE handle;XBOX_IO_STATUS_BLOCK ios;WCHAR actual[MAX_PATH],expected[MAX_PATH],joined[MAX_PATH];
    for(unsigned i=0;i<2;i++) {
        name.Buffer=(PCHAR)names[i];name.Length=(USHORT)strlen(names[i]);name.MaximumLength=name.Length+1;
        assert(NT_SUCCESS(xbox_NtCreateFile(&handle,XBOX_GENERIC_READ,&oa,&ios,NULL,0,3,XBOX_FILE_OPEN,XBOX_FILE_DIRECTORY_FILE)));
        xbox_FileHandleClosed(handle);CloseHandle(handle);
        assert(xbox_translate_path(names[i],joined,MAX_PATH));
        assert(GetFullPathNameW(joined,MAX_PATH,actual,NULL));
        assert(MultiByteToWideChar(CP_UTF8,0,root,-1,joined,MAX_PATH));
        assert(GetFullPathNameW(joined,MAX_PATH,expected,NULL));assert(!_wcsicmp(actual,expected));
    }
    const char *file="D:\\Media\\language.fixture";
    name.Buffer=(PCHAR)file;name.Length=(USHORT)strlen(file);name.MaximumLength=name.Length+1;
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,XBOX_GENERIC_READ,&oa,&ios,NULL,0,3,XBOX_FILE_OPEN,0)));
    char contents[16]={0};LARGE_INTEGER offset={0};expected_write=contents;expected_bytes=strlen(body);
    assert(NT_SUCCESS(xbox_NtReadFile(handle,NULL,NULL,NULL,&ios,contents,(ULONG)expected_bytes,&offset)));
    assert(ios.Information==strlen(body)&&!memcmp(contents,body,strlen(body)));
    xbox_FileHandleClosed(handle);CloseHandle(handle);
}


static void close_fixture_file(HANDLE handle) { xbox_FileHandleClosed(handle);assert(CloseHandle(handle)); }
static HANDLE open_fixture_file(const char *path,ACCESS_MASK access,ULONG disposition) {
    XBOX_ANSI_STRING name={(USHORT)strlen(path),(USHORT)(strlen(path)+1),(PCHAR)path};
    XBOX_OBJECT_ATTRIBUTES oa={0};oa.ObjectName=&name;XBOX_IO_STATUS_BLOCK ios={0};HANDLE handle;
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,access,&oa,&ios,NULL,0,7,disposition,0)));
    return handle;
}
static void check_cache_basic_roundtrip(void) {
    const struct { const char *source,*target;DWORD bytes; } rows[]={
    {"D:\\media\\models\\human\\m000.bin","Z:\\media\\models\\human\\m000.bin",554160u},
    {"D:\\media\\models\\akuma\\a028b.bin","Z:\\media\\models\\akuma\\a028b.bin",690320u},
    {"D:\\media\\models\\tex\\a028.tex","Z:\\media\\models\\tex\\a028.tex",219264u},
    {"D:\\media\\models\\akuma\\a000b.bin","Z:\\media\\models\\akuma\\a000b.bin",687040u},
    {"D:\\media\\models\\tex\\a000.tex","Z:\\media\\models\\tex\\a000.tex",135296u},
    {"D:\\media\\models\\akuma\\a274b.bin","Z:\\media\\models\\akuma\\a274b.bin",589808u},
    {"D:\\media\\models\\tex\\a274.tex","Z:\\media\\models\\tex\\a274.tex",219264u},
    {"D:\\media\\models\\akuma\\a269b.bin","Z:\\media\\models\\akuma\\a269b.bin",754880u},
    {"D:\\media\\models\\tex\\a269.tex","Z:\\media\\models\\tex\\a269.tex",219264u},
    };
    unsigned cold_copies=0,warm_skips=0;unsigned long long transferred=0;
    unsigned char *buffer=malloc(65536);assert(buffer);
    for(unsigned row=0;row<sizeof(rows)/sizeof(rows[0]);++row) {
        WCHAR path[MAX_PATH],parent[MAX_PATH];assert(xbox_translate_path(rows[row].source,path,MAX_PATH));
        wcscpy_s(parent,MAX_PATH,path);wchar_t *slash=wcsrchr(parent,L'\\');assert(slash);*slash=0;
        int made=SHCreateDirectoryExW(NULL,parent,NULL);assert(made==ERROR_SUCCESS||made==ERROR_ALREADY_EXISTS);
        HANDLE seed=CreateFileW(path,GENERIC_WRITE,7,NULL,CREATE_ALWAYS,FILE_ATTRIBUTE_NORMAL,NULL);assert(seed!=INVALID_HANDLE_VALUE);
        for(unsigned i=0;i<65536;++i)buffer[i]=(unsigned char)(i*13u+row);
        for(DWORD offset=0;offset<rows[row].bytes;) {
            DWORD amount=rows[row].bytes-offset;if(amount>65536)amount=65536;DWORD written=0;
            assert(WriteFile(seed,buffer,amount,&written,NULL)&&written==amount);offset+=amount;
        }
        assert(CloseHandle(seed));
        assert(xbox_translate_path(rows[row].target,path,MAX_PATH));wcscpy_s(parent,MAX_PATH,path);slash=wcsrchr(parent,L'\\');assert(slash);*slash=0;
        made=SHCreateDirectoryExW(NULL,parent,NULL);assert(made==ERROR_SUCCESS||made==ERROR_ALREADY_EXISTS);
        HANDLE source=open_fixture_file(rows[row].source,XBOX_GENERIC_READ,XBOX_FILE_OPEN);optical_fixture_handle=source;
        HANDLE target=open_fixture_file(rows[row].target,XBOX_GENERIC_READ|XBOX_GENERIC_WRITE,XBOX_FILE_CREATE);
        XBOX_IO_STATUS_BLOCK ios={0};XBOX_FILE_NETWORK_OPEN_INFORMATION network={0};
        assert(NT_SUCCESS(xbox_NtQueryInformationFile(source,&ios,&network,sizeof(network),XboxFileNetworkOpenInformation)));
        assert(network.EndOfFile.QuadPart==rows[row].bytes && network.FileAttributes==XBOX_FILE_ATTRIBUTE_READONLY);
        for(DWORD offset=0;offset<rows[row].bytes;) {
            DWORD amount=rows[row].bytes-offset;if(amount>65536)amount=65536;LARGE_INTEGER position={.QuadPart=offset};
            expected_write=buffer;expected_bytes=amount;
            assert(NT_SUCCESS(xbox_NtReadFile(source,NULL,NULL,NULL,&ios,buffer,amount,&position))&&ios.Information==amount);
            for(DWORD i=0;i<amount;++i)assert(buffer[i]==(unsigned char)(i*13u+row));
            assert(NT_SUCCESS(xbox_NtWriteFile(target,NULL,NULL,NULL,&ios,buffer,amount,&position))&&ios.Information==amount);
            offset+=amount;transferred+=amount;
        }
        XBOX_FILE_POSITION_INFORMATION position={.CurrentByteOffset.QuadPart=37},observed={0};
        assert(NT_SUCCESS(xbox_NtSetInformationFile(target,&ios,&position,sizeof(position),XboxFilePositionInformation)));
        XBOX_FILE_BASIC_INFORMATION basic={network.CreationTime,network.LastAccessTime,network.LastWriteTime,network.ChangeTime,network.FileAttributes};
        ios.Information=(ULONG_PTR)-1;
        assert(NT_SUCCESS(xbox_NtSetInformationFile(target,&ios,&basic,sizeof(basic),XboxFileBasicInformation)));
        FILE_BASIC_INFO actual={0};assert(GetFileInformationByHandleEx(target,FileBasicInfo,&actual,sizeof(actual)));
        assert((actual.FileAttributes&FILE_ATTRIBUTE_READONLY)!=0);
        assert(ios.Status==STATUS_SUCCESS && ios.Information==0);
        assert(actual.CreationTime.QuadPart==basic.CreationTime.QuadPart && actual.LastWriteTime.QuadPart==basic.LastWriteTime.QuadPart);
        assert(NT_SUCCESS(xbox_NtQueryInformationFile(target,&ios,&observed,sizeof(observed),XboxFilePositionInformation))&&observed.CurrentByteOffset.QuadPart==37);
        XBOX_FILE_BASIC_INFORMATION zero={0};FILE_BASIC_INFO prior=actual;
        assert(NT_SUCCESS(xbox_NtSetInformationFile(target,&ios,&zero,sizeof(zero),XboxFileBasicInformation)));
        assert(GetFileInformationByHandleEx(target,FileBasicInfo,&actual,sizeof(actual)));
        assert(actual.FileAttributes==prior.FileAttributes && actual.CreationTime.QuadPart==prior.CreationTime.QuadPart && actual.LastWriteTime.QuadPart==prior.LastWriteTime.QuadPart);
        if(!row) {
            XBOX_FILE_BASIC_INFORMATION suppress={0};suppress.LastAccessTime.QuadPart=-1;suppress.LastWriteTime.QuadPart=-1;suppress.ChangeTime.QuadPart=-1;
            assert(NT_SUCCESS(xbox_NtSetInformationFile(target,&ios,&suppress,sizeof(suppress),XboxFileBasicInformation)));
            LARGE_INTEGER start={0};unsigned char first=(unsigned char)row;
            assert(NT_SUCCESS(xbox_NtWriteFile(target,NULL,NULL,NULL,&ios,&first,1,&start)));
            assert(GetFileInformationByHandleEx(target,FileBasicInfo,&actual,sizeof(actual)));
            assert(actual.LastWriteTime.QuadPart==prior.LastWriteTime.QuadPart && actual.LastAccessTime.QuadPart==prior.LastAccessTime.QuadPart);
        }
        ++cold_copies;optical_fixture_handle=NULL;close_fixture_file(source);close_fixture_file(target);
        /* The original 1B2823 predicate: only a clear readonly bit requests deletion/copy. */
        XBOX_ANSI_STRING name={(USHORT)strlen(rows[row].target),(USHORT)(strlen(rows[row].target)+1),(PCHAR)rows[row].target};XBOX_OBJECT_ATTRIBUTES oa={0};oa.ObjectName=&name;
        XBOX_FILE_NETWORK_OPEN_INFORMATION cached={0};assert(NT_SUCCESS(xbox_NtQueryFullAttributesFile(&oa,&cached)));
        assert(cached.EndOfFile.QuadPart==rows[row].bytes);assert(cached.FileAttributes&1u);++warm_skips;
        HANDLE readonly=open_fixture_file(rows[row].target,XBOX_GENERIC_READ,XBOX_FILE_OPEN);
        XBOX_FILE_BASIC_INFORMATION change={0};change.FileAttributes=FILE_ATTRIBUTE_NORMAL;ios.Status=0;ios.Information=(ULONG_PTR)-1;
        NTSTATUS failure=xbox_NtSetInformationFile(readonly,&ios,&change,sizeof(change),XboxFileBasicInformation);
        assert(!NT_SUCCESS(failure)&&ios.Status==failure&&ios.Information==0);
        assert(GetFileInformationByHandleEx(readonly,FileBasicInfo,&actual,sizeof(actual))&&(actual.FileAttributes&FILE_ATTRIBUTE_READONLY));
        close_fixture_file(readonly);
        ios.Status=0;ios.Information=(ULONG_PTR)-1;failure=xbox_NtSetInformationFile(INVALID_HANDLE_VALUE,&ios,&change,sizeof(change),XboxFileBasicInformation);
        assert(!NT_SUCCESS(failure)&&ios.Status==failure&&ios.Information==0);
        HANDLE attributes=open_fixture_file(rows[row].target,XBOX_FILE_WRITE_ATTRIBUTES,XBOX_FILE_OPEN);
        ios.Status=0;ios.Information=(ULONG_PTR)-1;failure=xbox_NtSetInformationFile(attributes,&ios,&change,sizeof(change)-1,XboxFileBasicInformation);
        assert(failure==STATUS_INVALID_PARAMETER&&ios.Status==failure&&ios.Information==0);
        assert(NT_SUCCESS(xbox_NtSetInformationFile(attributes,&ios,&change,sizeof(change),XboxFileBasicInformation)));
        close_fixture_file(attributes);assert(!(GetFileAttributesW(path)&FILE_ATTRIBUTE_READONLY));
    }
    assert(cold_copies==9&&warm_skips==9&&transferred==4069296ull);
    free(buffer);printf("CACHE_BASIC cold_copies=%u warm_skips=%u resource_bytes=%llu position_and_failures=PASS zero_and_minus_one_times=PASS\n",cold_copies,warm_skips,transferred);
}


static FILE_BASIC_INFO fixture_file_basic(HANDLE handle) {
    FILE_BASIC_INFO info={0};assert(GetFileInformationByHandleEx(handle,FileBasicInfo,&info,sizeof(info)));return info;
}
static void assert_fixture_basic_equal(FILE_BASIC_INFO a,FILE_BASIC_INFO b) {
    assert(a.CreationTime.QuadPart==b.CreationTime.QuadPart && a.LastAccessTime.QuadPart==b.LastAccessTime.QuadPart &&
        a.LastWriteTime.QuadPart==b.LastWriteTime.QuadPart && a.ChangeTime.QuadPart==b.ChangeTime.QuadPart && a.FileAttributes==b.FileAttributes);
}
static void fixture_readonly(HANDLE handle,int readonly) {
    XBOX_FILE_BASIC_INFORMATION basic={0};basic.FileAttributes=readonly?FILE_ATTRIBUTE_READONLY:FILE_ATTRIBUTE_NORMAL;
    XBOX_IO_STATUS_BLOCK ios={0};assert(NT_SUCCESS(xbox_NtSetInformationFile(handle,&ios,&basic,sizeof(basic),XboxFileBasicInformation)));
}
static void fixture_position(HANDLE handle,int64_t offset) {
    XBOX_FILE_POSITION_INFORMATION position={.CurrentByteOffset.QuadPart=offset};XBOX_IO_STATUS_BLOCK ios={0};
    assert(NT_SUCCESS(xbox_NtSetInformationFile(handle,&ios,&position,sizeof(position),XboxFilePositionInformation)));
}
static void assert_fixture_position(HANDLE handle,int64_t offset) {
    XBOX_FILE_POSITION_INFORMATION position={0};XBOX_IO_STATUS_BLOCK ios={0};
    assert(NT_SUCCESS(xbox_NtQueryInformationFile(handle,&ios,&position,sizeof(position),XboxFilePositionInformation))&&position.CurrentByteOffset.QuadPart==offset);
}
static void close_prepared_cache(XboxCheckpointCacheFile *prepared) {
    if(prepared->metadata)assert(CloseHandle(prepared->metadata));
}
static void check_checkpoint_cache_writer(void) {
    const char *path="Z:\\checkpoint-writer.bin";XBOX_IO_STATUS_BLOCK ios={0};
    HANDLE writer=open_fixture_file(path,XBOX_GENERIC_READ|XBOX_GENERIC_WRITE,XBOX_FILE_CREATE);
    char payload[]="original-writer";LARGE_INTEGER start={0};
    assert(NT_SUCCESS(xbox_NtWriteFile(writer,NULL,NULL,NULL,&ios,payload,sizeof(payload),&start)));
    fixture_position(writer,2);
    XboxFileOpenState writing,published;
    assert(xbox_CaptureFileOpenState(writer,&writing)&&writing.cache_mark==1&&writing.position==2);
    assert(xbox_CheckpointIsCachePath(writing.path));
    fixture_readonly(writer,1);assert(xbox_CaptureFileOpenState(writer,&published)&&published.cache_mark==2);
    close_fixture_file(writer);

    /* Abort restores the live file's exact RO/times, even after reopening writer access. */
    XboxCheckpointCacheFile prepared;assert(xbox_PrepareCheckpointCacheFile(&writing,&prepared));
    FILE_BASIC_INFO original=prepared.original;
    HANDLE restored=xbox_RestoreFileOpenState(&writing,&prepared);assert(restored);assert_fixture_position(restored,2);
    assert_fixture_basic_equal(fixture_file_basic(restored),original);
    close_fixture_file(restored);assert(xbox_UndoCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);

    /* A pre-publication saved writer must resume writable when the live file is now RO. */
    assert(xbox_PrepareCheckpointCacheFile(&writing,&prepared));
    restored=xbox_RestoreFileOpenState(&writing,&prepared);assert(restored);
    assert(xbox_CommitCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);
    assert(!(fixture_file_basic(restored).FileAttributes&FILE_ATTRIBUTE_READONLY));assert_fixture_position(restored,2);
    char replacement='X';assert(NT_SUCCESS(xbox_NtWriteFile(restored,NULL,NULL,NULL,&ios,&replacement,1,NULL))&&ios.Information==1);
    close_fixture_file(restored);

    /* A post-publication capture reopens the same granted writer, keeping the file RO. */
    assert(xbox_PrepareCheckpointCacheFile(&published,&prepared));
    restored=xbox_RestoreFileOpenState(&published,&prepared);assert(restored);
    assert(xbox_CommitCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);
    assert(fixture_file_basic(restored).FileAttributes&FILE_ATTRIBUTE_READONLY);assert_fixture_position(restored,2);
    XboxFileOpenState captured_again;assert(xbox_CaptureFileOpenState(restored,&captured_again)&&captured_again.cache_mark==2);
    close_fixture_file(restored);

    /* The legacy zero field consumes the original creation flags, not today's RO bit. */
    XboxFileOpenState legacy=writing;legacy.cache_mark=0;
    assert(xbox_PrepareCheckpointCacheFile(&legacy,&prepared));restored=xbox_RestoreFileOpenState(&legacy,&prepared);assert(restored);
    assert(xbox_CommitCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);
    assert(!(fixture_file_basic(restored).FileAttributes&FILE_ATTRIBUTE_READONLY));close_fixture_file(restored);

    const char *old_path="Z:\\legacy-readonly-writer.bin";
    XBOX_ANSI_STRING old_name={(USHORT)strlen(old_path),(USHORT)(strlen(old_path)+1),(PCHAR)old_path};
    XBOX_OBJECT_ATTRIBUTES oa={0};oa.ObjectName=&old_name;
    assert(NT_SUCCESS(xbox_NtCreateFile(&writer,XBOX_GENERIC_READ|XBOX_GENERIC_WRITE,&oa,&ios,NULL,FILE_ATTRIBUTE_READONLY,7,XBOX_FILE_CREATE,0)));
    assert(xbox_CaptureFileOpenState(writer,&legacy)&&legacy.cache_mark==2&&(legacy.flags&FILE_ATTRIBUTE_READONLY));
    legacy.cache_mark=0;close_fixture_file(writer);
    assert(xbox_PrepareCheckpointCacheFile(&legacy,&prepared));restored=xbox_RestoreFileOpenState(&legacy,&prepared);assert(restored);
    assert(xbox_CommitCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);
    assert(fixture_file_basic(restored).FileAttributes&FILE_ATTRIBUTE_READONLY);fixture_readonly(restored,0);close_fixture_file(restored);

    /* Non-cache files use the same original open/position path, with no cache mutation. */
    writer=open_fixture_file("\\Device\\Harddisk0\\partition1\\UDATA\\new-slot\\ordinary-writer.bin",XBOX_GENERIC_READ|XBOX_GENERIC_WRITE,XBOX_FILE_CREATE);
    assert(NT_SUCCESS(xbox_NtWriteFile(writer,NULL,NULL,NULL,&ios,payload,sizeof(payload),&start)));fixture_position(writer,3);
    XboxFileOpenState ordinary;assert(xbox_CaptureFileOpenState(writer,&ordinary)&&ordinary.cache_mark==0&&!xbox_CheckpointIsCachePath(ordinary.path));
    FILE_BASIC_INFO ordinary_before=fixture_file_basic(writer);close_fixture_file(writer);
    assert(xbox_PrepareCheckpointCacheFile(&ordinary,&prepared)&&!prepared.metadata);
    restored=xbox_RestoreFileOpenState(&ordinary,&prepared);assert(restored);assert_fixture_position(restored,3);
    assert(xbox_CommitCheckpointCacheFile(&prepared)&&xbox_UndoCheckpointCacheFile(&prepared));close_prepared_cache(&prepared);
    assert_fixture_basic_equal(fixture_file_basic(restored),ordinary_before);close_fixture_file(restored);
    ordinary.cache_mark=1;assert(!xbox_PrepareCheckpointCacheFile(&ordinary,&prepared)&&!prepared.metadata);

    /* A simultaneous reader can deny write sharing. RO/times must survive the failed reopen. */
    HANDLE attributes=open_fixture_file(path,XBOX_FILE_READ_ATTRIBUTES|XBOX_FILE_WRITE_ATTRIBUTES,XBOX_FILE_OPEN);
    fixture_readonly(attributes,1);close_fixture_file(attributes);
    assert(xbox_PrepareCheckpointCacheFile(&writing,&prepared));original=prepared.original;
    HANDLE reader=CreateFileW(writing.path,GENERIC_READ,FILE_SHARE_READ,NULL,OPEN_EXISTING,0,NULL);assert(reader!=INVALID_HANDLE_VALUE);
    restored=xbox_RestoreFileOpenState(&writing,&prepared);assert(!restored);
    assert(xbox_UndoCheckpointCacheFile(&prepared));assert_fixture_basic_equal(fixture_file_basic(reader),original);
    close_prepared_cache(&prepared);assert(CloseHandle(reader));
    attributes=open_fixture_file(path,XBOX_FILE_WRITE_ATTRIBUTES,XBOX_FILE_OPEN);fixture_readonly(attributes,0);close_fixture_file(attributes);
    printf("CHECKPOINT_CACHE writer_resume=PASS published_RO=PASS legacy_zero=PASS noncache=PASS shared_failure_rollback=PASS\n");
}

int main(void) {
    _set_error_mode(_OUT_TO_STDERR);_set_abort_behavior(0,_WRITE_ABORT_MSG|_CALL_REPORTFAULT);
    char root[MAX_PATH],game[MAX_PATH],save[MAX_PATH],user[MAX_PATH];
    GetCurrentDirectoryA(MAX_PATH,root);
    sprintf_s(game,MAX_PATH,"%s\\game",root);
    sprintf_s(save,MAX_PATH,"%s\\runtime\\save",root);
    CreateDirectoryA(game,NULL);
    xbox_path_init(game,save);
    sprintf_s(user,MAX_PATH,"%s\\save",root);CreateDirectoryA(user,NULL);
    assert(xbox_path_set_user_directory(user));
    WCHAR pattern[MAX_PATH];swprintf_s(pattern,MAX_PATH,L"%hs\\Partition*.img",save);
    WIN32_FIND_DATAW found;HANDLE scan=FindFirstFileW(pattern,&found);
    if(scan!=INVALID_HANDLE_VALUE){FindClose(scan);fprintf(stderr,"unexpected partition image\n");return 2;}
    WCHAR target[MAX_PATH],expected[MAX_PATH];
    assert(xbox_translate_path("\\Device\\Harddisk0\\partition1\\",target,MAX_PATH));
    swprintf_s(expected,MAX_PATH,L"%hs",user);assert(!_wcsicmp(target,expected));
    assert(xbox_translate_path("\\Device\\Harddisk0\\Partition5\\",target,MAX_PATH));
    swprintf_s(expected,MAX_PATH,L"%hs\\Cache",save);assert(!_wcsicmp(target,expected));
    assert(RemoveDirectoryW(expected));
    assert(xbox_translate_path("\\Device\\Harddisk0\\Partition5\\",target,MAX_PATH));
    assert(!_wcsicmp(target,expected));
    DWORD cache_attributes=GetFileAttributesW(expected);
    assert(cache_attributes!=INVALID_FILE_ATTRIBUTES && (cache_attributes&FILE_ATTRIBUTE_DIRECTORY));
    XBOX_ANSI_STRING name={0};XBOX_OBJECT_ATTRIBUTES oa={0};
    const char *directory="\\Device\\Harddisk0\\partition1\\UDATA";
    name.Buffer=(PCHAR)directory;name.Length=(USHORT)strlen(directory);name.MaximumLength=name.Length+1;oa.ObjectName=&name;
    HANDLE handle;XBOX_IO_STATUS_BLOCK ios;
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,XBOX_GENERIC_READ,&oa,&ios,NULL,0,3,XBOX_FILE_OPEN_IF,XBOX_FILE_DIRECTORY_FILE)));
    XBOX_FILE_FS_SIZE_INFORMATION volume;
    assert(NT_SUCCESS(xbox_NtQueryVolumeInformationFile(handle,&ios,&volume,sizeof(volume),XboxFileFsSizeInformation)));
    assert(volume.BytesPerSector*volume.SectorsPerAllocationUnit==0x4000);
    xbox_FileHandleClosed(handle);CloseHandle(handle);
    const char *file="\\Device\\Harddisk0\\partition1\\UDATA\\roundtrip.sav";
    name.Buffer=(PCHAR)file;name.Length=(USHORT)strlen(file);name.MaximumLength=name.Length+1;
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,XBOX_GENERIC_READ|XBOX_GENERIC_WRITE,&oa,&ios,NULL,0,3,XBOX_FILE_CREATE,0)));
    LARGE_INTEGER offset={0};const char payload[]="existing-save-path";char actual[sizeof(payload)]={0};
    assert(NT_SUCCESS(xbox_NtWriteFile(handle,NULL,NULL,NULL,&ios,(PVOID)payload,sizeof(payload),&offset)));
    xbox_FileHandleClosed(handle);CloseHandle(handle);
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,XBOX_GENERIC_READ,&oa,&ios,NULL,0,3,XBOX_FILE_OPEN,0)));
    expected_write=actual;expected_bytes=sizeof(actual);
    assert(NT_SUCCESS(xbox_NtReadFile(handle,NULL,NULL,NULL,&ios,actual,sizeof(actual),&offset)));
    assert(write_calls==1 && !write_open);
    assert(ios.Information==sizeof(payload)&&!memcmp(actual,payload,sizeof(payload)));
    xbox_FileHandleClosed(handle);CloseHandle(handle);
    /* Original XCreateSaveGame first uses CreateDirectory(FILE_CREATE), then
     * writes SaveMeta.xbx. A collision must reach its existing-name check. */
    const char *container="\\Device\\Harddisk0\\partition1\\UDATA\\new-slot";
    name.Buffer=(PCHAR)container;name.Length=(USHORT)strlen(container);name.MaximumLength=name.Length+1;
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,0x00100001,&oa,&ios,NULL,0x80,3,XBOX_FILE_CREATE,0x4021)));
    xbox_FileHandleClosed(handle);CloseHandle(handle);
    assert(xbox_NtCreateFile(&handle,0x00100001,&oa,&ios,NULL,0x80,3,XBOX_FILE_CREATE,0x4021)==STATUS_OBJECT_NAME_COLLISION);
    const char *metadata="\\Device\\Harddisk0\\partition1\\UDATA\\new-slot\\SaveMeta.xbx";
    name.Buffer=(PCHAR)metadata;name.Length=(USHORT)strlen(metadata);name.MaximumLength=name.Length+1;
    LARGE_INTEGER allocation={.QuadPart=1},metadata_offset={0};
    assert(NT_SUCCESS(xbox_NtCreateFile(&handle,0xC0100000,&oa,&ios,&allocation,4,0,XBOX_FILE_OPEN_IF,0x22)));
    const wchar_t description[]=L"\xFEFFName=PLAY DATA 16\r\n";
    assert(NT_SUCCESS(xbox_NtWriteFile(handle,NULL,NULL,NULL,&ios,(PVOID)description,sizeof description,&metadata_offset)));
    assert(ios.Information==sizeof description);
    xbox_FileHandleClosed(handle);CloseHandle(handle);
    assert(xbox_translate_path("U:\\user.sav",target,MAX_PATH));
    swprintf_s(expected,MAX_PATH,L"%hs\\UserData\\user.sav",user);assert(!_wcsicmp(target,expected));
    xbox_path_set_language_media("English","external/MediaRoot");
    assert(xbox_translate_path("\\Device\\Harddisk0\\partition1\\UDATA",target,MAX_PATH));
    swprintf_s(expected,MAX_PATH,L"%hs\\UDATA",user);assert(!_wcsicmp(target,expected));
    assert(xbox_translate_path("\\Device\\Harddisk0\\Partition5\\cache.tmp",target,MAX_PATH));
    WCHAR normalized[MAX_PATH];assert(GetFullPathNameW(target,MAX_PATH,normalized,NULL));
    swprintf_s(expected,MAX_PATH,L"%hs\\CacheEnglish\\cache.tmp",save);assert(!_wcsicmp(normalized,expected));
    assert(nine_paths_init());wchar_t error[256],chinese_dir[MAX_PATH];
    swprintf_s(chinese_dir,MAX_PATH,L"%s/data/chinese",nine_paths.root_w);
    assert(GetFileAttributesW(chinese_dir)==INVALID_FILE_ATTRIBUTES);
    assert(nine_language_resolve(L"Japanese",&s_language,error,256));
    assert(!initialize_selected_paths());check_selected_paths(SMT9_JP_GAME_DIR,"Japanese");
    assert(GetFileAttributesW(chinese_dir)==INVALID_FILE_ATTRIBUTES);
    assert(nine_language_resolve(L"English",&s_language,error,256));
    char imported[MAX_PATH*4];assert(WideCharToMultiByte(CP_UTF8,0,s_language.directory,-1,imported,sizeof imported,NULL,NULL));
    assert(!initialize_selected_paths());check_selected_paths(imported,"English");
    assert(GetFileAttributesW(chinese_dir)==INVALID_FILE_ATTRIBUTES);
    if(SMT9_WITH_CHINESE) {
        wchar_t media[MAX_PATH],file[MAX_PATH];swprintf_s(media,MAX_PATH,L"%s/Media",chinese_dir);
        assert(GetFullPathNameW(media,MAX_PATH,normalized,NULL));
        assert(SHCreateDirectoryExW(NULL,normalized,NULL)==ERROR_SUCCESS);
        swprintf_s(file,MAX_PATH,L"%s/language.fixture",media);FILE *f=_wfopen(file,L"wb");assert(f);
        assert(fwrite("Chinese",1,7,f)==7);assert(!fclose(f));
        assert(nine_language_resolve(L"Chinese",&s_language,error,256));
        assert(!initialize_selected_paths());check_selected_paths(SMT9_GAME_DIR,"Chinese");
        assert(nine_language_resolve(L"Japanese",&s_language,error,256));
        assert(!initialize_selected_paths());check_selected_paths(SMT9_JP_GAME_DIR,"Japanese");
    } else assert(!nine_language_resolve(L"Chinese",&s_language,error,256));
    check_cache_basic_roundtrip();
    check_checkpoint_cache_writer();
    return 0;
}
'''.replace('@GAME_PATH_SETUP@',startup), encoding='utf-8')
    kernel = ROOT/'vendor/xboxrecomp/src/kernel'
    built = subprocess.run([compiler,'/nologo','/O2','/MD','/Gy','/utf-8',
        '/I'+str(kernel),'/I'+str(ROOT/'vendor/xboxrecomp/src'),'/I'+str(ROOT/'vendor/xboxrecomp/include'),
        '/I'+str(tmp_path),'/I'+str(ROOT/'game/src'),str(source),
        str(kernel/'kernel_path.c'),str(kernel/'kernel_file.c'),
        str(ROOT/'game/src/game_paths.c'),str(ROOT/'game/src/language.c'),'/Fe:'+str(tmp_path/'probe.exe'),
        '/link','/OPT:REF','shell32.lib','ntdll.lib'],cwd=tmp_path,capture_output=True,text=True)
    assert built.returncode == 0, built.stdout+built.stderr
    checked = subprocess.run([str(tmp_path/'probe.exe')],cwd=tmp_path,capture_output=True,text=True)
    assert checked.returncode == 0, checked.stdout+checked.stderr
