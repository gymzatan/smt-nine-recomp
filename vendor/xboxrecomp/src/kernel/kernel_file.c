/*
 * kernel_file.c - Xbox File I/O
 *
 * Implements the Nt*File kernel functions. All Xbox device paths are
 * translated through kernel_path.c before use.
 *
 * The Xbox kernel uses NT-style file I/O with ANSI strings in
 * OBJECT_ATTRIBUTES (unlike Windows NT, which uses Unicode).
 *
 * Two backends:
 *   _WIN32  -> Win32 CreateFileW / ReadFile / FindFirstFileW ...
 *   POSIX   -> open / read / write / stat / opendir ...
 * The Xbox semantics (disposition mapping, IO_STATUS_BLOCK, info classes)
 * are identical on both; only the host syscalls differ.
 */

#define _GNU_SOURCE   /* FNM_CASEFOLD */
#include "kernel.h"
#include "xbox_memory_layout.h"
#include <stddef.h>
#include <string.h>
#include <stdio.h>

#if !defined(_WIN32)
#include <fcntl.h>
#include <unistd.h>
#include <errno.h>
#include <sys/stat.h>
#include <sys/statvfs.h>
#include <dirent.h>
#include <fnmatch.h>
#endif

/* Get the ANSI path from OBJECT_ATTRIBUTES (platform-independent). */
static const char* get_xbox_path(PXBOX_OBJECT_ATTRIBUTES ObjectAttributes)
{
    static XBOX_THREAD_LOCAL char path[UINT16_MAX+1];
    if (!ObjectAttributes || !ObjectAttributes->ObjectName ||
        !ObjectAttributes->ObjectName->Buffer)
        return NULL;
    const XBOX_ANSI_STRING *name=ObjectAttributes->ObjectName;
    memcpy(path,name->Buffer,name->Length);path[name->Length]=0;
    return path;
}

/* Xbox volume geometry.
 *
 * FATX uses 16 KB clusters: 512-byte sectors, 32 sectors per cluster. That is
 * not cosmetic. A title's CRT startup asks for FileFsSizeInformation and
 * multiplies SectorsPerAllocationUnit by BytesPerSector, then *requires* the
 * product to equal the cluster size it was built for. Half-Life 2 checks for
 * 0x4000 and returns STATUS_DEVICE_NOT_READY (0xC000014F) otherwise, which
 * aborts CRT init before main ever runs -- the process then exits cleanly,
 * which reads as a title that did nothing rather than one that failed.
 *
 * Reporting the host's PC-typical 4 KB cluster (512 x 8) fails that check. */
#define XBOX_BYTES_PER_SECTOR       512u
#define XBOX_SECTORS_PER_CLUSTER    32u      /* 512 * 32 = 16384 */

/* ======================================================================== */
/* Shared by both backends. kernel_bridge.c calls xbox_LastFileError()
 * unconditionally, so defining it only under _WIN32 leaves every POSIX link
 * with an undefined symbol -- invisible until something links an executable,
 * because a static archive never resolves its own references.
 *
 * The POSIX backend does not populate this yet, so it reads 0 there; that is a
 * missing detail rather than a missing symbol, and it is visible here. */
uint32_t g_xbox_last_file_error;

uint32_t xbox_LastFileError(void)
{
    return g_xbox_last_file_error;
}

#if defined(_WIN32)
/* ====================  Win32 backend  =================================== */
/* ======================================================================== */
typedef char Win32FileOffsetLayout[
    offsetof(OVERLAPPED, OffsetHigh) == offsetof(OVERLAPPED, Offset) + sizeof(DWORD) &&
    sizeof(LONGLONG) == 2 * sizeof(DWORD) ? 1 : -1];

typedef struct FileOpenPolicy { HANDLE handle;DWORD access,share,flags,options,device; } FileOpenPolicy;
static FileOpenPolicy s_file_open_policy[16384];
/* Live entries are packed under the SRW lock. An append overwrites the entire slot before publishing it. */
static unsigned s_file_policy_end;
static SRWLOCK s_file_policy_lock=SRWLOCK_INIT;
static int file_policy_store(HANDLE handle,DWORD access,DWORD share,DWORD flags,DWORD options,DWORD device) {
    AcquireSRWLockExclusive(&s_file_policy_lock);
    unsigned index=0;
    while (index<s_file_policy_end && s_file_open_policy[index].handle!=handle) ++index;
    int ok=index<sizeof s_file_open_policy / sizeof s_file_open_policy[0];
    if (ok) {
        s_file_open_policy[index]=(FileOpenPolicy){handle,access,share,flags,options,device};
        if (index==s_file_policy_end) ++s_file_policy_end;
    }
    ReleaseSRWLockExclusive(&s_file_policy_lock);return ok;
}
static void file_policy_drop(HANDLE handle) {
    AcquireSRWLockExclusive(&s_file_policy_lock);
    for (unsigned i=0;i<s_file_policy_end;i++) if (s_file_open_policy[i].handle==handle) {
        unsigned last=--s_file_policy_end;
        if (i!=last) s_file_open_policy[i]=s_file_open_policy[last];
        break;
    }
    ReleaseSRWLockExclusive(&s_file_policy_lock);
}
void xbox_FileHandleClosed(HANDLE handle) { file_policy_drop(handle); }
int xbox_QueryFileHandleDevice(HANDLE handle, uint32_t *device)
{
    int found=0;
    uint32_t value=0;
    AcquireSRWLockShared(&s_file_policy_lock);
    for(unsigned i=0;i<s_file_policy_end;i++)if(s_file_open_policy[i].handle==handle) {
        value=s_file_open_policy[i].device;
        found=1;
        break;
    }
    ReleaseSRWLockShared(&s_file_policy_lock);
    if(device)*device=value;
    return found;
}
uint32_t xbox_FileHandleDevice(HANDLE handle)
{
    uint32_t device;
    (void)xbox_QueryFileHandleDevice(handle,&device);
    return device;
}
void xbox_FileHandleDuplicated(HANDLE source,HANDLE target,int close_source) {
    FileOpenPolicy policy={0};AcquireSRWLockShared(&s_file_policy_lock);
    for (unsigned i=0;i<s_file_policy_end;i++) if (s_file_open_policy[i].handle==source) { policy=s_file_open_policy[i];break; }
    ReleaseSRWLockShared(&s_file_policy_lock);
    if (close_source) file_policy_drop(source);
    if (policy.handle) file_policy_store(target,policy.access,policy.share,policy.flags,policy.options,policy.device);
}

static NTSTATUS file_volume_status(HANDLE handle,PXBOX_IO_STATUS_BLOCK ios,unsigned *device_type) {
    NTSTATUS status=xbox_kernel_file_volume_status(handle,device_type);
    if(status<0 && ios){ios->Status=status;ios->Information=0;}
    return status;
}

/* Convert Xbox create disposition to Win32 */
static DWORD xbox_disposition_to_win32(ULONG Disposition)
{
    switch (Disposition) {
        case XBOX_FILE_SUPERSEDE:    return CREATE_ALWAYS;
        case XBOX_FILE_OPEN:         return OPEN_EXISTING;
        case XBOX_FILE_CREATE:       return CREATE_NEW;
        case XBOX_FILE_OPEN_IF:      return OPEN_ALWAYS;
        case XBOX_FILE_OVERWRITE:    return TRUNCATE_EXISTING;
        case XBOX_FILE_OVERWRITE_IF: return CREATE_ALWAYS;
        default:                     return OPEN_EXISTING;
    }
}

/* The accepted Xbox bits have the same values as their Win32 counterparts. */
#if XBOX_GENERIC_READ != GENERIC_READ || XBOX_GENERIC_WRITE != GENERIC_WRITE || \
    XBOX_GENERIC_ALL != GENERIC_ALL || XBOX_FILE_READ_DATA != FILE_READ_DATA || \
    XBOX_FILE_WRITE_DATA != FILE_WRITE_DATA || XBOX_FILE_APPEND_DATA != FILE_APPEND_DATA || \
    XBOX_FILE_READ_ATTRIBUTES != FILE_READ_ATTRIBUTES || \
    XBOX_FILE_WRITE_ATTRIBUTES != FILE_WRITE_ATTRIBUTES || \
    XBOX_DELETE != DELETE || XBOX_SYNCHRONIZE != SYNCHRONIZE
#error Xbox file access bits must match Win32
#endif
static DWORD xbox_access_to_win32(ACCESS_MASK access)
{
    return access & (XBOX_GENERIC_READ | XBOX_GENERIC_WRITE | XBOX_GENERIC_ALL |
                     XBOX_FILE_READ_DATA | XBOX_FILE_WRITE_DATA | XBOX_FILE_APPEND_DATA |
                     XBOX_FILE_READ_ATTRIBUTES | XBOX_FILE_WRITE_ATTRIBUTES |
                     XBOX_DELETE | XBOX_SYNCHRONIZE);
}

#if FILE_SHARE_READ != 1 || FILE_SHARE_WRITE != 2 || FILE_SHARE_DELETE != 4
#error Xbox file share bits must match Win32
#endif
static DWORD xbox_share_to_win32(ULONG share)
{
    return share & (FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE);
}

/* Translate an Xbox OBJECT_ATTRIBUTES path to a Win32 wide path */
BOOL xbox_FileObjectPath(PXBOX_OBJECT_ATTRIBUTES ObjectAttributes,
                               WCHAR* win_path, DWORD buf_size)
{
    const XBOX_ANSI_STRING *name=ObjectAttributes?ObjectAttributes->ObjectName:NULL;
    if (!name || !name->Buffer)
        return FALSE;
    if (ObjectAttributes->RootDirectory && (!name->Length || name->Buffer[0] != '\\') &&
        !(name->Length>=2 && name->Buffer[1] == ':')) {
        /* XDeleteSaveGame opens each child relative to its save directory. */
        DWORD used = GetFinalPathNameByHandleW(ObjectAttributes->RootDirectory,
            win_path, buf_size, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
        if (!used || used >= buf_size) return FALSE;
        /* Return to ordinary Win32 DOS syntax before appending guest names.
         * The XDK save path contains repeated separators, which the extended
         * \\?\ syntax deliberately does not normalize. */
        if (!wcsncmp(win_path,L"\\\\?\\UNC\\",8)) {
            memmove(win_path+2,win_path+8,(used-7)*sizeof *win_path);used-=6;
        } else if (!wcsncmp(win_path,L"\\\\?\\",4)) {
            memmove(win_path,win_path+4,(used-3)*sizeof *win_path);used-=4;
        }
        if (!name->Length) return TRUE;
        if (used + 1 >= buf_size) return FALSE;
        if (win_path[used - 1] != L'\\') win_path[used++] = L'\\';
        int count = MultiByteToWideChar(CP_ACP, 0, name->Buffer, name->Length,
            win_path + used, (int)(buf_size - used - 1));
        if (!count) return FALSE;
        win_path[used+count]=0;
        return TRUE;
    }
    const char *xbox_path=get_xbox_path(ObjectAttributes);
    if(!xbox_path)return FALSE;
    return xbox_translate_path(xbox_path, win_path, buf_size);
}

NTSTATUS __stdcall xbox_NtCreateFile(
    PHANDLE FileHandle, ACCESS_MASK DesiredAccess,
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PLARGE_INTEGER AllocationSize, ULONG FileAttributes, ULONG ShareAccess,
    ULONG CreateDisposition, ULONG CreateOptions)
{
    WCHAR win_path[MAX_PATH];
    HANDLE h;
    DWORD flags_and_attrs = FILE_ATTRIBUTE_NORMAL;
    (void)AllocationSize;

    if (!FileHandle || !ObjectAttributes)
        return STATUS_INVALID_PARAMETER;

    int handled = 0, volume = 0;
    uint32_t device = 0;
    NTSTATUS prepared = xbox_kernel_begin_file_open(
        FileHandle, DesiredAccess, ObjectAttributes, IoStatusBlock,
        AllocationSize, FileAttributes, ShareAccess, CreateDisposition, CreateOptions,
        &handled, win_path, MAX_PATH, &device, &volume);
    if (handled || prepared < 0)
        return prepared;

    const DWORD access = xbox_access_to_win32(DesiredAccess);
    const DWORD share = xbox_share_to_win32(ShareAccess);

    if (volume || (CreateOptions & XBOX_FILE_DIRECTORY_FILE)) {
        BOOL open_directory = TRUE;
        if (!volume && (CreateDisposition == XBOX_FILE_CREATE || CreateDisposition == XBOX_FILE_OPEN_IF)) {
            if (!CreateDirectoryW(win_path, NULL))
                open_directory = CreateDisposition == XBOX_FILE_OPEN_IF && GetLastError() == ERROR_ALREADY_EXISTS;
        }
        h = open_directory ? CreateFileW(win_path, access,
            share, NULL, OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS, NULL) : INVALID_HANDLE_VALUE;
    } else {
        if (CreateOptions & XBOX_FILE_NO_INTERMEDIATE_BUFFERING)
            flags_and_attrs |= FILE_FLAG_NO_BUFFERING;
        if (FileAttributes & XBOX_FILE_ATTRIBUTE_READONLY)
            flags_and_attrs |= FILE_ATTRIBUTE_READONLY;
        h = CreateFileW(win_path, access,
            share, NULL,
            xbox_disposition_to_win32(CreateDisposition), flags_and_attrs, NULL);
    }

    if (h == INVALID_HANDLE_VALUE) {
        DWORD err = GetLastError();
        xbox_kernel_release_file_device(device);
        /* Kept for the caller's trace. An NTSTATUS says "it did not open";
         * only the Win32 error distinguishes a title probing for a file that
         * is genuinely absent from one it cannot open because this runtime
         * already holds it open with a share mode the second open forbids --
         * and those need opposite responses. */
        g_xbox_last_file_error = (uint32_t)err;
        /* A warning, not a compiled-out trace: a failed open is how a title
         * silently decides a volume or asset is missing, and in a Release
         * build that decision was invisible. */
        xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                 "NtCreateFile FAILED: %S (err=%u)", win_path, err);
        if (IoStatusBlock) {
            IoStatusBlock->Status = STATUS_OBJECT_NAME_NOT_FOUND;
            IoStatusBlock->Information = 0;
        }
        switch (err) {
            case ERROR_FILE_NOT_FOUND: return STATUS_OBJECT_NAME_NOT_FOUND;
            case ERROR_PATH_NOT_FOUND: return STATUS_OBJECT_PATH_NOT_FOUND;
            case ERROR_ACCESS_DENIED:  return STATUS_ACCESS_DENIED;
            case ERROR_ALREADY_EXISTS: return STATUS_OBJECT_NAME_COLLISION;
            default:                   return STATUS_UNSUCCESSFUL;
        }
    }

    if(!file_policy_store(h,access,share,
            (volume || (CreateOptions & XBOX_FILE_DIRECTORY_FILE))?FILE_FLAG_BACKUP_SEMANTICS:flags_and_attrs,CreateOptions,device)) {
        CloseHandle(h);xbox_kernel_release_file_device(device);return STATUS_INSUFFICIENT_RESOURCES;
    }
    *FileHandle = h;
    if (IoStatusBlock) {
        IoStatusBlock->Status = STATUS_SUCCESS;
        IoStatusBlock->Information = (CreateDisposition == XBOX_FILE_CREATE) ? 2 : 1;
    }
    XBOX_TRACE(XBOX_LOG_FILE, "NtCreateFile: %S -> handle=%p", win_path, h);
    return STATUS_SUCCESS;
}

NTSTATUS xbox_kernel_read_file(
    HANDLE FileHandle, HANDLE Event, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID Buffer, ULONG Length, PLARGE_INTEGER ByteOffset, int release_guest_cpu)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    DWORD bytes_read = 0;
    BOOL result;
    OVERLAPPED ov;

    if (!IoStatusBlock)
        return STATUS_INVALID_PARAMETER;

    /* The import dispatcher reacquires after publishing the read result.
     * Release before the GPU guard, which can wait for pending output. */
    if (release_guest_cpu)
        xbox_kernel_wait_release_cpu();
    int gpu_write = nv2a_pb_host_write_begin(Buffer, Length);
    xbox_RetireNativeCodeRange(Buffer, Length);
    const LONGLONG offset = ByteOffset ? ByteOffset->QuadPart : -1;
    if (offset >= 0) {
        memset(&ov, 0, sizeof(ov));
        memcpy((unsigned char *)&ov + offsetof(OVERLAPPED, Offset), &offset, sizeof(offset));
        result = ReadFile(FileHandle, Buffer, Length, &bytes_read, &ov);
    } else {
        result = ReadFile(FileHandle, Buffer, Length, &bytes_read, NULL);
    }
    DWORD read_error = result ? ERROR_SUCCESS : GetLastError();
    nv2a_pb_host_write_end(gpu_write);

    if (result || read_error == ERROR_HANDLE_EOF) {
        IoStatusBlock->Information = bytes_read;
        if (bytes_read == 0 && Length > 0) {
            IoStatusBlock->Status = STATUS_END_OF_FILE;
            return STATUS_END_OF_FILE;
        }
        IoStatusBlock->Status = STATUS_SUCCESS;
        if (Event) SetEvent(Event);
        return STATUS_SUCCESS;
    }

    XBOX_TRACE(XBOX_LOG_FILE, "NtReadFile(handle=%p, len=%u) failed err=%u",
               FileHandle, Length, read_error);
    IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
    IoStatusBlock->Information = 0;
    return STATUS_UNSUCCESSFUL;
}

NTSTATUS __stdcall xbox_NtReadFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID Buffer, ULONG Length,
    PLARGE_INTEGER ByteOffset)
{
    (void)ApcRoutine; (void)ApcContext;
    return xbox_kernel_read_file(FileHandle, Event, IoStatusBlock, Buffer, Length, ByteOffset, 0);
}

NTSTATUS __stdcall xbox_NtWriteFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID Buffer, ULONG Length,
    PLARGE_INTEGER ByteOffset)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    DWORD bytes_written = 0;
    BOOL result;
    OVERLAPPED ov;
    (void)ApcRoutine; (void)ApcContext;

    if (!IoStatusBlock)
        return STATUS_INVALID_PARAMETER;

    const LONGLONG offset = ByteOffset ? ByteOffset->QuadPart : -1;
    if (offset >= 0) {
        memset(&ov, 0, sizeof(ov));
        memcpy((unsigned char *)&ov + offsetof(OVERLAPPED, Offset), &offset, sizeof(offset));
        result = WriteFile(FileHandle, Buffer, Length, &bytes_written, &ov);
    } else {
        result = WriteFile(FileHandle, Buffer, Length, &bytes_written, NULL);
    }

    if (result) {
        IoStatusBlock->Status = STATUS_SUCCESS;
        IoStatusBlock->Information = bytes_written;
        if (Event) SetEvent(Event);
        return STATUS_SUCCESS;
    }

    XBOX_TRACE(XBOX_LOG_FILE, "NtWriteFile(handle=%p, len=%u) failed err=%u",
               FileHandle, Length, GetLastError());
    IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
    IoStatusBlock->Information = 0;
    return STATUS_UNSUCCESSFUL;
}

extern NTSTATUS NTAPI NtClose(HANDLE Handle);
NTSTATUS __stdcall xbox_NtClose(HANDLE Handle)
{
    XBOX_TRACE(XBOX_LOG_FILE, "NtClose(handle=%p)", Handle);
    return xbox_kernel_close_handle(Handle);
}

NTSTATUS __stdcall xbox_NtDeleteFile(PXBOX_OBJECT_ATTRIBUTES ObjectAttributes)
{
    WCHAR win_path[MAX_PATH];uint32_t device=0;int volume=0;
    NTSTATUS status=xbox_kernel_prepare_file_open(ObjectAttributes,win_path,MAX_PATH,&device,&volume,NULL);
    if(status<0)return status;
    XBOX_TRACE(XBOX_LOG_FILE, "NtDeleteFile: %S", win_path);
    status=(DeleteFileW(win_path) || RemoveDirectoryW(win_path))?STATUS_SUCCESS:STATUS_OBJECT_NAME_NOT_FOUND;
    xbox_kernel_release_file_device(device);return status;
}

/* Native FileAllInformation starts with two fixed records. The Xbox caller
 * only uses fields in this prefix; the trailing Windows name may truncate. */
typedef struct Win32FileAllInfo {
    FILE_BASIC_INFO basic;
    FILE_STANDARD_INFO standard;
    LARGE_INTEGER index_number;
    ULONG ea_size;
    ACCESS_MASK access;
    LARGE_INTEGER position;
    ULONG mode, alignment, name_length;
    WCHAR name[14];
} Win32FileAllInfo;
typedef char Win32FileAllInfoLayout[
               offsetof(Win32FileAllInfo, standard) == 40 &&
               offsetof(Win32FileAllInfo, name) == 100 &&
               sizeof(Win32FileAllInfo) == 128 ? 1 : -1];
typedef char Win32IoStatusLayout[
               offsetof(XBOX_IO_STATUS_BLOCK, Information) == sizeof(ULONG_PTR) &&
               sizeof(XBOX_IO_STATUS_BLOCK) == 2 * sizeof(ULONG_PTR) ? 1 : -1];
extern NTSTATUS NTAPI NtQueryInformationFile(HANDLE, PXBOX_IO_STATUS_BLOCK, PVOID, ULONG, ULONG);

NTSTATUS __stdcall xbox_NtQueryInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FileInformation, ULONG Length, XBOX_FILE_INFORMATION_CLASS FileInformationClass)
{
    unsigned device_type=0;
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,
        FileInformationClass == XboxFileNetworkOpenInformation ? &device_type : NULL);
    if(volume_status<0)return volume_status;

    (void)Length;
    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;

    switch (FileInformationClass) {
        case XboxFileBasicInformation: {
            PXBOX_FILE_BASIC_INFORMATION info = (PXBOX_FILE_BASIC_INFORMATION)FileInformation;
            BY_HANDLE_FILE_INFORMATION fi;
            if (!GetFileInformationByHandle(FileHandle, &fi))
                return STATUS_UNSUCCESSFUL;
            info->CreationTime.LowPart    = fi.ftCreationTime.dwLowDateTime;
            info->CreationTime.HighPart   = fi.ftCreationTime.dwHighDateTime;
            info->LastAccessTime.LowPart  = fi.ftLastAccessTime.dwLowDateTime;
            info->LastAccessTime.HighPart = fi.ftLastAccessTime.dwHighDateTime;
            info->LastWriteTime.LowPart   = fi.ftLastWriteTime.dwLowDateTime;
            info->LastWriteTime.HighPart  = fi.ftLastWriteTime.dwHighDateTime;
            info->ChangeTime = info->LastWriteTime;
            info->FileAttributes = fi.dwFileAttributes;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_BASIC_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFileStandardInformation: {
            PXBOX_FILE_STANDARD_INFORMATION info = (PXBOX_FILE_STANDARD_INFORMATION)FileInformation;
            BY_HANDLE_FILE_INFORMATION fi;
            if (!GetFileInformationByHandle(FileHandle, &fi))
                return STATUS_UNSUCCESSFUL;
            info->AllocationSize.QuadPart = ((LONGLONG)fi.nFileSizeHigh << 32) | fi.nFileSizeLow;
            info->AllocationSize.QuadPart = (info->AllocationSize.QuadPart + 4095) & ~4095LL;
            info->EndOfFile.QuadPart = ((LONGLONG)fi.nFileSizeHigh << 32) | fi.nFileSizeLow;
            info->NumberOfLinks = fi.nNumberOfLinks;
            info->DeletePending = FALSE;
            info->Directory = (fi.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) ? TRUE : FALSE;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_STANDARD_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFilePositionInformation: {
            PXBOX_FILE_POSITION_INFORMATION info = (PXBOX_FILE_POSITION_INFORMATION)FileInformation;
            LARGE_INTEGER pos, zero;
            zero.QuadPart = 0;
            if (!SetFilePointerEx(FileHandle, zero, &pos, FILE_CURRENT))
                return STATUS_UNSUCCESSFUL;
            info->CurrentByteOffset = pos;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_POSITION_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFileNetworkOpenInformation: {
            PXBOX_FILE_NETWORK_OPEN_INFORMATION info = (PXBOX_FILE_NETWORK_OPEN_INFORMATION)FileInformation;
            Win32FileAllInfo fi;
            XBOX_IO_STATUS_BLOCK native_status = {0};
            const ULONG file_all_information = 18;
            NTSTATUS status = NtQueryInformationFile(
                FileHandle, &native_status, &fi, sizeof fi, file_all_information);
            if (status != STATUS_SUCCESS &&
                (status != STATUS_BUFFER_OVERFLOW ||
                 native_status.Information < offsetof(Win32FileAllInfo, index_number)))
                return STATUS_UNSUCCESSFUL;
            info->CreationTime = fi.basic.CreationTime;
            info->LastAccessTime = fi.basic.LastAccessTime;
            info->LastWriteTime = fi.basic.LastWriteTime;
            info->ChangeTime = fi.basic.LastWriteTime;
            info->EndOfFile = fi.standard.EndOfFile;
            info->AllocationSize.QuadPart = (fi.standard.EndOfFile.QuadPart + 4095) & ~4095LL;
            /* The Xbox optical driver reports readonly files and directories. */
            info->FileAttributes = device_type == 2
                ? XBOX_FILE_ATTRIBUTE_READONLY | (fi.basic.FileAttributes & XBOX_FILE_ATTRIBUTE_DIRECTORY)
                : fi.basic.FileAttributes;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_NETWORK_OPEN_INFORMATION);
            return STATUS_SUCCESS;
        }
        default:
            xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                "NtQueryInformationFile: unhandled class %d", FileInformationClass);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtSetInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FileInformation, ULONG Length, XBOX_FILE_INFORMATION_CLASS FileInformationClass)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    (void)Length;
    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;

    switch (FileInformationClass) {
        case XboxFilePositionInformation: {
            PXBOX_FILE_POSITION_INFORMATION info = (PXBOX_FILE_POSITION_INFORMATION)FileInformation;
            if (!SetFilePointerEx(FileHandle, info->CurrentByteOffset, NULL, FILE_BEGIN)) {
                xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                    "SetFilePosition failed: offset=%lld err=%u",
                    (long long)info->CurrentByteOffset.QuadPart, GetLastError());
                return STATUS_UNSUCCESSFUL;
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileEndOfFileInformation: {
            PXBOX_FILE_END_OF_FILE_INFORMATION info = (PXBOX_FILE_END_OF_FILE_INFORMATION)FileInformation;
            FILE_END_OF_FILE_INFO end = {info->EndOfFile};
            LARGE_INTEGER cur, zero = {0};
            if (!SetFilePointerEx(FileHandle, zero, &cur, FILE_CURRENT) ||
                !SetFileInformationByHandle(FileHandle, FileEndOfFileInfo, &end, sizeof(end))) {
                xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                    "SetEndOfFile failed: size=%lld err=%u",
                    (long long)end.EndOfFile.QuadPart, GetLastError());
                return STATUS_UNSUCCESSFUL;
            }
            /* Preserve the existing cursor clamp on a truncation. */
            if (cur.QuadPart > end.EndOfFile.QuadPart)
                SetFilePointerEx(FileHandle, end.EndOfFile, NULL, FILE_BEGIN);
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileAllocationInformation: {
            /* Reserve space for a file. Halo's save path calls this before
             * writing, and an unimplemented class here returned
             * STATUS_NOT_IMPLEMENTED, which the title turned into DOS error
             * 317 and reported as "couldn't open or create saved game file".
             *
             * Same payload shape as EndOfFile: one LARGE_INTEGER. Windows
             * FileAllocationInfo is the direct equivalent; if the filesystem
             * declines it, fall back to setting the size, since the caller
             * only needs the space to exist. */
            PXBOX_FILE_END_OF_FILE_INFORMATION info =
                (PXBOX_FILE_END_OF_FILE_INFORMATION)FileInformation;
            FILE_ALLOCATION_INFO fai;
            fai.AllocationSize = info->EndOfFile;
            if (!SetFileInformationByHandle(FileHandle, FileAllocationInfo,
                                            &fai, sizeof(fai))) {
                LARGE_INTEGER cur, zero = {0};
                SetFilePointerEx(FileHandle, zero, &cur, FILE_CURRENT);
                SetFilePointerEx(FileHandle, info->EndOfFile, NULL, FILE_BEGIN);
                SetEndOfFile(FileHandle);
                SetFilePointerEx(FileHandle, cur, NULL, FILE_BEGIN);
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileDispositionInformation: {
            PXBOX_FILE_DISPOSITION_INFORMATION info = (PXBOX_FILE_DISPOSITION_INFORMATION)FileInformation;
            FILE_DISPOSITION_INFO fdi;
            fdi.DeleteFile = info->DeleteFile;
            if (!SetFileInformationByHandle(FileHandle, FileDispositionInfo, &fdi, sizeof(fdi)))
                xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                         "SetFileDispositionInfo failed: err=%u", GetLastError());
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileBasicInformation: {
            IoStatusBlock->Information = 0;
            if (Length < sizeof(XBOX_FILE_BASIC_INFORMATION)) {
                IoStatusBlock->Status = STATUS_INVALID_PARAMETER;
                return IoStatusBlock->Status;
            }
            PXBOX_FILE_BASIC_INFORMATION info = (PXBOX_FILE_BASIC_INFORMATION)FileInformation;
            FILE_BASIC_INFO basic = {0};
            basic.CreationTime = info->CreationTime;
            basic.LastAccessTime = info->LastAccessTime;
            basic.LastWriteTime = info->LastWriteTime;
            basic.ChangeTime = info->ChangeTime;
            basic.FileAttributes = info->FileAttributes;
            if (!SetFileInformationByHandle(FileHandle, FileBasicInfo, &basic, sizeof(basic))) {
                IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
                return IoStatusBlock->Status;
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        default:
            /* stderr, not xbox_log: WARN is filtered out by default, and an
             * unimplemented info class is exactly the kind of silent gap that
             * surfaces far away. Halo's save path hits one, gets
             * STATUS_NOT_IMPLEMENTED, converts it to DOS error 317 and asserts
             * "couldn't open or create saved game file". */
            fprintf(stderr, "  [FILE] NtSetInformationFile: unhandled class %d\n",
                    (int)FileInformationClass);
            fflush(stderr);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtQueryVolumeInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FsInformation, ULONG Length, XBOX_FS_INFORMATION_CLASS FsInformationClass)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    (void)FileHandle; (void)Length;
    if (!IoStatusBlock || !FsInformation)
        return STATUS_INVALID_PARAMETER;

    switch (FsInformationClass) {
        case XboxFileFsSizeInformation: {
            PXBOX_FILE_FS_SIZE_INFORMATION info = (PXBOX_FILE_FS_SIZE_INFORMATION)FsInformation;
            ULARGE_INTEGER free_bytes, total_bytes, total_free;
            if (GetDiskFreeSpaceExW(NULL, &free_bytes, &total_bytes, &total_free)) {
                info->BytesPerSector = XBOX_BYTES_PER_SECTOR;
                info->SectorsPerAllocationUnit = XBOX_SECTORS_PER_CLUSTER;
                ULONGLONG cs = (ULONGLONG)info->BytesPerSector * info->SectorsPerAllocationUnit;
                info->TotalAllocationUnits.QuadPart = total_bytes.QuadPart / cs;
                info->AvailableAllocationUnits.QuadPart = free_bytes.QuadPart / cs;
            } else {
                info->BytesPerSector = XBOX_BYTES_PER_SECTOR;
                info->SectorsPerAllocationUnit = XBOX_SECTORS_PER_CLUSTER;
                info->TotalAllocationUnits.QuadPart = 1048576;
                info->AvailableAllocationUnits.QuadPart = 524288;
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_FS_SIZE_INFORMATION);
            return STATUS_SUCCESS;
        }
        default:
            xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                "NtQueryVolumeInformationFile: unhandled class %d", FsInformationClass);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtFlushBuffersFile(HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    BOOL flushed = FlushFileBuffers(FileHandle);
    NTSTATUS status = flushed ? STATUS_SUCCESS : STATUS_UNSUCCESSFUL;
    if (!flushed) g_xbox_last_file_error = GetLastError();
    if (IoStatusBlock) {
        IoStatusBlock->Status = status;
        IoStatusBlock->Information = 0;
    }
    return status;
}

NTSTATUS __stdcall xbox_NtQueryFullAttributesFile(
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes,
    PXBOX_FILE_NETWORK_OPEN_INFORMATION FileInformation)
{
    WCHAR win_path[MAX_PATH];
    WIN32_FILE_ATTRIBUTE_DATA fad;

    if (!FileInformation)
        return STATUS_INVALID_PARAMETER;
    uint32_t device=0;int volume=0;
    NTSTATUS status=xbox_kernel_prepare_file_open(ObjectAttributes,win_path,MAX_PATH,&device,&volume,NULL);
    if(status<0)return status;

    BOOL queried=GetFileAttributesExW(win_path,GetFileExInfoStandard,&fad);
    DWORD err=queried?0:GetLastError();xbox_kernel_release_file_device(device);
    if (!queried) {
        if (err == ERROR_FILE_NOT_FOUND || err == ERROR_PATH_NOT_FOUND)
            return STATUS_OBJECT_NAME_NOT_FOUND;
        return STATUS_UNSUCCESSFUL;
    }

    FileInformation->CreationTime.LowPart    = fad.ftCreationTime.dwLowDateTime;
    FileInformation->CreationTime.HighPart   = fad.ftCreationTime.dwHighDateTime;
    FileInformation->LastAccessTime.LowPart  = fad.ftLastAccessTime.dwLowDateTime;
    FileInformation->LastAccessTime.HighPart = fad.ftLastAccessTime.dwHighDateTime;
    FileInformation->LastWriteTime.LowPart   = fad.ftLastWriteTime.dwLowDateTime;
    FileInformation->LastWriteTime.HighPart  = fad.ftLastWriteTime.dwHighDateTime;
    FileInformation->ChangeTime = FileInformation->LastWriteTime;
    FileInformation->EndOfFile.QuadPart = ((LONGLONG)fad.nFileSizeHigh << 32) | fad.nFileSizeLow;
    FileInformation->AllocationSize.QuadPart = (FileInformation->EndOfFile.QuadPart + 4095) & ~4095LL;
    FileInformation->FileAttributes = fad.dwFileAttributes;
    return STATUS_SUCCESS;
}

#define MAX_DIR_CONTEXTS XBOX_DIRECTORY_CURSOR_CAPACITY
typedef struct {
    HANDLE file_handle;
    HANDLE find_handle;
    BOOL   first_done;
    WIN32_FIND_DATAW find_data;
    WCHAR pattern[MAX_PATH];
} DIR_CONTEXT;

static DIR_CONTEXT s_dir_contexts[MAX_DIR_CONTEXTS];
static CRITICAL_SECTION s_dir_cs;
static BOOL s_dir_cs_init = FALSE;

static int checkpoint_data_writer(const XboxFileOpenState *state) {
    return !(state->flags & FILE_FLAG_BACKUP_SEMANTICS) &&
        (state->access & (GENERIC_WRITE | GENERIC_ALL | FILE_WRITE_DATA | FILE_APPEND_DATA));
}

int xbox_QueryFileObjectState(HANDLE handle,XboxFileOpenState *state) {
    FileOpenPolicy policy={0};AcquireSRWLockShared(&s_file_policy_lock);
    for (unsigned i=0;i<s_file_policy_end;i++) if (s_file_open_policy[i].handle==handle) { policy=s_file_open_policy[i];break; }
    ReleaseSRWLockShared(&s_file_policy_lock);
    if (!policy.handle) return 0;
    state->access=policy.access;state->share=policy.share;state->flags=policy.flags;state->options=policy.options;state->device=policy.device;
    state->position=0;
    if (!(policy.flags & FILE_FLAG_BACKUP_SEMANTICS)) {
        LARGE_INTEGER zero={0},position;
        if (!SetFilePointerEx(handle,zero,&position,FILE_CURRENT)) return 0;
        state->position=position.QuadPart;
    }
    return 1;
}

int xbox_CaptureFileOpenState(HANDLE handle,XboxFileOpenState *state) {
    memset(state,0,sizeof *state);
    if (!xbox_QueryFileObjectState(handle,state)) return 0;
    DWORD count=GetFinalPathNameByHandleW(handle,state->path,MAX_PATH,FILE_NAME_NORMALIZED|VOLUME_NAME_DOS);
    if (!count || count>=MAX_PATH) return 0;
    if (checkpoint_data_writer(state) && xbox_CheckpointIsCachePath(state->path)) {
        FILE_BASIC_INFO basic;
        HANDLE metadata = ReOpenFile(handle, FILE_READ_ATTRIBUTES,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE, 0);
        if (metadata == INVALID_HANDLE_VALUE) return 0;
        BOOL read = GetFileInformationByHandleEx(metadata, FileBasicInfo, &basic, sizeof basic);
        CloseHandle(metadata);
        if (!read) return 0;
        state->cache_mark = basic.FileAttributes & FILE_ATTRIBUTE_READONLY ? 2 : 1;
    }
    return 1;
}
int xbox_ValidateFileOpenState(const XboxFileOpenState *state) {
    return state && state->path[0] && !state->path[MAX_PATH-1] && state->position>=0 && state->share<=7 &&
           state->cache_mark<=2 && (!state->cache_mark || checkpoint_data_writer(state)) &&
           !(state->flags & ~(FILE_FLAG_BACKUP_SEMANTICS|FILE_FLAG_NO_BUFFERING|FILE_ATTRIBUTE_NORMAL|FILE_ATTRIBUTE_READONLY));
}
/* A writer retains its granted access after the title marks a finished copy
 * read-only. Reopening it from a checkpoint needs those same rights. Prepare
 * a metadata handle while the old machine is still intact and use ReOpenFile
 * on that object so path replacement cannot redirect any writes. */
int xbox_PrepareCheckpointCacheFile(const XboxFileOpenState *state, XboxCheckpointCacheFile *file) {
    memset(file, 0, sizeof *file);
    if (!xbox_ValidateFileOpenState(state)) return 0;
    if (!checkpoint_data_writer(state) || !xbox_CheckpointIsCachePath(state->path))
        return state->cache_mark == 0;
    DWORD sharing = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;
    HANDLE observer = CreateFileW(state->path, FILE_READ_ATTRIBUTES, sharing, NULL, OPEN_EXISTING, 0, NULL);
    if (observer == INVALID_HANDLE_VALUE) return 0;
    WCHAR resolved[MAX_PATH];
    DWORD length = GetFinalPathNameByHandleW(observer, resolved, MAX_PATH, FILE_NAME_NORMALIZED | VOLUME_NAME_DOS);
    BOOL valid = length && length < MAX_PATH && !wcscmp(resolved, state->path) &&
        GetFileInformationByHandleEx(observer, FileBasicInfo, &file->original, sizeof file->original) &&
        !(file->original.FileAttributes & FILE_ATTRIBUTE_DIRECTORY);
    if (valid) {
        /* Legacy captures were zero-filled. Their creation flags describe
         * whether the original cache writer created a read-only file. */
        file->saved_mark = state->cache_mark ? state->cache_mark :
            (state->flags & FILE_ATTRIBUTE_READONLY ? 2 : 1);
        if (file->saved_mark == 2 || (file->original.FileAttributes & FILE_ATTRIBUTE_READONLY)) {
            BY_HANDLE_FILE_INFORMATION identity;
            valid = GetFileInformationByHandle(observer, &identity) && identity.nNumberOfLinks == 1;
            if (valid) {
                HANDLE metadata = ReOpenFile(observer, FILE_READ_ATTRIBUTES | FILE_WRITE_ATTRIBUTES, sharing, 0);
                valid = metadata != INVALID_HANDLE_VALUE;
                if (valid) file->metadata = metadata;
            }
        }
    }
    CloseHandle(observer);
    return valid;
}

int xbox_UndoCheckpointCacheFile(XboxCheckpointCacheFile *file) {
    if (!file->changed) return 1;
    if (!SetFileInformationByHandle(file->metadata, FileBasicInfo, &file->original, sizeof file->original)) return 0;
    file->changed = 0;
    return 1;
}

static int checkpoint_set_cache_mark(XboxCheckpointCacheFile *file, int readonly) {
    FILE_BASIC_INFO basic = file->original;
    if (readonly) basic.FileAttributes = (basic.FileAttributes & ~FILE_ATTRIBUTE_NORMAL) | FILE_ATTRIBUTE_READONLY;
    else {
        basic.FileAttributes &= ~FILE_ATTRIBUTE_READONLY;
        if (!basic.FileAttributes) basic.FileAttributes = FILE_ATTRIBUTE_NORMAL;
    }
    if (!SetFileInformationByHandle(file->metadata, FileBasicInfo, &basic, sizeof basic)) return 0;
    file->changed = 1;
    return 1;
}

int xbox_CommitCheckpointCacheFile(XboxCheckpointCacheFile *file) {
    if (!file->metadata || !!(file->original.FileAttributes & FILE_ATTRIBUTE_READONLY) == (file->saved_mark == 2))
        return 1;
    return checkpoint_set_cache_mark(file, file->saved_mark == 2);
}

HANDLE xbox_RestoreFileOpenState(const XboxFileOpenState *state, XboxCheckpointCacheFile *file) {
    if (!xbox_ValidateFileOpenState(state)) return NULL;
    HANDLE handle;
    if (file && file->metadata) {
        if ((file->original.FileAttributes & FILE_ATTRIBUTE_READONLY) && !checkpoint_set_cache_mark(file, 0))
            return NULL;
        handle = ReOpenFile(file->metadata, state->access, state->share, state->flags & FILE_FLAG_NO_BUFFERING);
        if (!xbox_UndoCheckpointCacheFile(file)) {
            if (handle != INVALID_HANDLE_VALUE) CloseHandle(handle);
            return NULL;
        }
    } else
        handle=CreateFileW(state->path,state->access,state->share,NULL,OPEN_EXISTING,state->flags,NULL);
    if (handle==INVALID_HANDLE_VALUE) return NULL;
    LARGE_INTEGER position;position.QuadPart=state->position;
    if ((!(state->flags & FILE_FLAG_BACKUP_SEMANTICS) && !SetFilePointerEx(handle,position,NULL,FILE_BEGIN)) ||
        !file_policy_store(handle,state->access,state->share,state->flags,state->options,state->device)) { CloseHandle(handle);return NULL; }
    return handle;
}

static DIR_CONTEXT* find_or_create_dir_context(HANDLE FileHandle, BOOL create)
{
    if (!s_dir_cs_init) { InitializeCriticalSection(&s_dir_cs); s_dir_cs_init = TRUE; }
    EnterCriticalSection(&s_dir_cs);
    for (int i = 0; i < MAX_DIR_CONTEXTS; i++) {
        if (s_dir_contexts[i].file_handle == FileHandle && s_dir_contexts[i].find_handle != NULL) {
            LeaveCriticalSection(&s_dir_cs);
            return &s_dir_contexts[i];
        }
    }
    if (!create) { LeaveCriticalSection(&s_dir_cs); return NULL; }
    for (int i = 0; i < MAX_DIR_CONTEXTS; i++) {
        if (s_dir_contexts[i].find_handle == NULL) {
            s_dir_contexts[i].file_handle = FileHandle;
            s_dir_contexts[i].first_done = FALSE;
            LeaveCriticalSection(&s_dir_cs);
            return &s_dir_contexts[i];
        }
    }
    LeaveCriticalSection(&s_dir_cs);
    return NULL;
}

static int directory_search_path(const WCHAR *directory, const WCHAR *pattern, WCHAR *search)
{
    if (!wcsncmp(directory, L"\\\\?\\", 4))
        directory+=4;
    return _snwprintf_s(search, MAX_PATH, _TRUNCATE, L"%s\\%s", directory, pattern)>=0;
}

int xbox_CaptureDirectoryCursor(HANDLE handle, XboxDirectoryCursor *cursor)
{
    DIR_CONTEXT *context=s_dir_cs_init?find_or_create_dir_context(handle,FALSE):NULL;
    if (!context) return 0;
    wcscpy_s(cursor->pattern,MAX_PATH,context->pattern);
    wcscpy_s(cursor->last_name,MAX_PATH,context->find_data.cFileName);
    return 1;
}

int xbox_PrepareDirectoryCursor(const XboxFileOpenState *file, const XboxDirectoryCursor *cursor,
                                XboxPreparedDirectoryCursor *prepared)
{
    WCHAR search[MAX_PATH];
    if (!(file->flags & FILE_FLAG_BACKUP_SEMANTICS) || !xbox_ValidateFileOpenState(file) ||
        !cursor->pattern[0] || cursor->pattern[MAX_PATH-1] ||
        !cursor->last_name[0] || cursor->last_name[MAX_PATH-1] ||
        !wcscmp(cursor->last_name,L".") || !wcscmp(cursor->last_name,L"..") ||
        !directory_search_path(file->path,cursor->pattern,search))
        return 0;

    HANDLE handle=FindFirstFileW(search,&prepared->last_entry);
    if (handle==INVALID_HANDLE_VALUE) return 0;
    while (wcscmp(prepared->last_entry.cFileName,cursor->last_name)) {
        if (!FindNextFileW(handle,&prepared->last_entry)) {
            FindClose(handle);
            return 0;
        }
    }
    prepared->search=handle;
    wcscpy_s(prepared->pattern,MAX_PATH,cursor->pattern);
    return 1;
}

int xbox_ApplyDirectoryCursor(HANDLE handle, XboxPreparedDirectoryCursor *prepared)
{
    DIR_CONTEXT *context=find_or_create_dir_context(handle,TRUE);
    if (!context || context->find_handle) return 0;
    context->find_data=prepared->last_entry;
    wcscpy_s(context->pattern,MAX_PATH,prepared->pattern);
    context->first_done=TRUE;
    context->find_handle=prepared->search;
    prepared->search=NULL;
    return 1;
}

/* A closed directory handle takes its enumeration with it. Host handle values
 * are reused, and a search abandoned part-way (a title that stops at the first
 * match) otherwise carried on under the next directory opened at the same
 * value: its first answer was the old search's next entry. */
void xbox_dir_context_drop(HANDLE FileHandle)
{
    if (!s_dir_cs_init)
        return;
    EnterCriticalSection(&s_dir_cs);
    for (int i = 0; i < MAX_DIR_CONTEXTS; i++) {
        if (s_dir_contexts[i].file_handle == FileHandle) {
            if (s_dir_contexts[i].find_handle &&
                s_dir_contexts[i].find_handle != INVALID_HANDLE_VALUE)
                FindClose(s_dir_contexts[i].find_handle);
            s_dir_contexts[i].find_handle = NULL;
            s_dir_contexts[i].file_handle = NULL;
            s_dir_contexts[i].first_done = FALSE;
        }
    }
    LeaveCriticalSection(&s_dir_cs);
}

NTSTATUS __stdcall xbox_NtQueryDirectoryFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID FileInformation, ULONG Length,
    XBOX_FILE_INFORMATION_CLASS FileInformationClass,
    PXBOX_ANSI_STRING FileName, BOOLEAN RestartScan)
{
    NTSTATUS volume_status=file_volume_status(FileHandle,IoStatusBlock,NULL);
    if(volume_status<0)return volume_status;

    DIR_CONTEXT* ctx;
    PXBOX_FILE_DIRECTORY_INFORMATION entry;
    (void)Event; (void)ApcRoutine; (void)ApcContext;

    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;
    IoStatusBlock->Information = 0;
    if (FileInformationClass != XboxFileDirectoryInformation) {
        IoStatusBlock->Status = STATUS_INVALID_INFO_CLASS;
        return STATUS_INVALID_INFO_CLASS;
    }

    ctx = find_or_create_dir_context(FileHandle, TRUE);
    if (!ctx)
        return STATUS_INSUFFICIENT_RESOURCES;

    if (RestartScan || !ctx->first_done) {
        if (ctx->find_handle && ctx->find_handle != INVALID_HANDLE_VALUE) {
            FindClose(ctx->find_handle);
            ctx->find_handle = NULL;
        }
        WCHAR search_path[MAX_PATH];
        WCHAR dir_path[MAX_PATH];
        DWORD path_len = GetFinalPathNameByHandleW(FileHandle, dir_path, MAX_PATH,
                                                   FILE_NAME_NORMALIZED);
        if (path_len == 0 || path_len >= MAX_PATH) {
            IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
            return STATUS_UNSUCCESSFUL;
        }
        WCHAR pattern_wide[MAX_PATH];
        if (FileName && FileName->Buffer) {
            int count=MultiByteToWideChar(CP_ACP,0,FileName->Buffer,FileName->Length,
                                          pattern_wide,MAX_PATH-1);
            pattern_wide[count]=L'\0';
        } else {
            wcscpy_s(pattern_wide,MAX_PATH,L"*");
        }
        if (!directory_search_path(dir_path,pattern_wide,search_path)) {
            IoStatusBlock->Status=STATUS_UNSUCCESSFUL;
            return STATUS_UNSUCCESSFUL;
        }
        ctx->find_handle = FindFirstFileW(search_path, &ctx->find_data);
        if (ctx->find_handle == INVALID_HANDLE_VALUE) {
            ctx->find_handle = NULL;
            IoStatusBlock->Status = STATUS_NO_MORE_FILES;
            return STATUS_NO_MORE_FILES;
        }
        wcscpy_s(ctx->pattern,MAX_PATH,pattern_wide);
        ctx->first_done = TRUE;
    } else {
        if (!FindNextFileW(ctx->find_handle, &ctx->find_data)) {
            FindClose(ctx->find_handle);
            ctx->find_handle = NULL;
            ctx->file_handle = NULL;
            IoStatusBlock->Status = STATUS_NO_MORE_FILES;
            return STATUS_NO_MORE_FILES;
        }
    }

    /* FATX enumeration never exposes the host's dot directories. */
    while (!wcscmp(ctx->find_data.cFileName, L".") ||
           !wcscmp(ctx->find_data.cFileName, L"..")) {
        if (!FindNextFileW(ctx->find_handle, &ctx->find_data)) {
            FindClose(ctx->find_handle);
            ctx->find_handle = NULL;
            ctx->file_handle = NULL;
            IoStatusBlock->Status = STATUS_NO_MORE_FILES;
            return STATUS_NO_MORE_FILES;
        }
    }

    entry = (PXBOX_FILE_DIRECTORY_INFORMATION)FileInformation;
    memset(entry, 0, Length);
    char filename_ansi[MAX_PATH];
    int name_len = WideCharToMultiByte(CP_ACP, 0, ctx->find_data.cFileName, -1,
                                       filename_ansi, MAX_PATH, NULL, NULL);
    if (name_len > 0) name_len--;

    entry->NextEntryOffset = 0;
    entry->FileIndex = 0;
    entry->CreationTime.LowPart   = ctx->find_data.ftCreationTime.dwLowDateTime;
    entry->CreationTime.HighPart  = ctx->find_data.ftCreationTime.dwHighDateTime;
    entry->LastAccessTime.LowPart = ctx->find_data.ftLastAccessTime.dwLowDateTime;
    entry->LastAccessTime.HighPart = ctx->find_data.ftLastAccessTime.dwHighDateTime;
    entry->LastWriteTime.LowPart  = ctx->find_data.ftLastWriteTime.dwLowDateTime;
    entry->LastWriteTime.HighPart = ctx->find_data.ftLastWriteTime.dwHighDateTime;
    entry->ChangeTime = entry->LastWriteTime;
    entry->EndOfFile.QuadPart = ((LONGLONG)ctx->find_data.nFileSizeHigh << 32) | ctx->find_data.nFileSizeLow;
    entry->AllocationSize.QuadPart = (entry->EndOfFile.QuadPart + 4095) & ~4095LL;
    entry->FileAttributes = ctx->find_data.dwFileAttributes;
    entry->FileNameLength = name_len;
    {
        ULONG header_size = (ULONG)((ULONG_PTR)&((PXBOX_FILE_DIRECTORY_INFORMATION)0)->FileName);
        if (name_len > 0 && (header_size + name_len) <= Length)
            memcpy(entry->FileName, filename_ansi, name_len);
        IoStatusBlock->Status = STATUS_SUCCESS;
        IoStatusBlock->Information = header_size + name_len;
    }
    return STATUS_SUCCESS;
}

/* ======================================================================== */
#else /* !_WIN32 */
/* ====================  POSIX backend  =================================== */
/* ======================================================================== */

/* Convert Xbox access mask + disposition to POSIX open() flags. */
static int posix_open_flags(ACCESS_MASK access, ULONG disposition)
{
    int wantWrite = (access & (XBOX_GENERIC_WRITE | XBOX_GENERIC_ALL |
                               XBOX_FILE_WRITE_DATA | XBOX_FILE_APPEND_DATA)) != 0;
    int rw = wantWrite ? O_RDWR : O_RDONLY;
    int extra;

    switch (disposition) {
        case XBOX_FILE_SUPERSEDE:    extra = O_CREAT | O_TRUNC; break;
        case XBOX_FILE_OPEN:         extra = 0;                 break;
        case XBOX_FILE_CREATE:       extra = O_CREAT | O_EXCL;  break;
        case XBOX_FILE_OPEN_IF:      extra = O_CREAT;           break;
        case XBOX_FILE_OVERWRITE:    extra = O_TRUNC;           break;
        case XBOX_FILE_OVERWRITE_IF: extra = O_CREAT | O_TRUNC; break;
        default:                     extra = 0;                 break;
    }
    /* O_TRUNC / O_CREAT imply write intent */
    if ((extra & (O_TRUNC | O_CREAT)) && rw == O_RDONLY)
        rw = O_RDWR;
    if (access & XBOX_FILE_APPEND_DATA)
        extra |= O_APPEND;
    return rw | extra;
}

static void unix_to_filetime(time_t sec, long nsec, LARGE_INTEGER* out)
{
    /* 100-ns ticks since 1601-01-01 */
    ULONGLONG t = 116444736000000000ULL
                + (ULONGLONG)sec * 10000000ULL
                + (ULONGLONG)nsec / 100ULL;
    out->LowPart  = (DWORD)(t & 0xFFFFFFFFULL);
    out->HighPart = (LONG)(t >> 32);
}

static ULONG mode_to_xbox_attrs(mode_t m)
{
    ULONG a = 0;
    if (S_ISDIR(m))      a |= XBOX_FILE_ATTRIBUTE_DIRECTORY;
    if (!(m & S_IWUSR))  a |= XBOX_FILE_ATTRIBUTE_READONLY;
    if (a == 0)          a = XBOX_FILE_ATTRIBUTE_NORMAL;
    return a;
}

static NTSTATUS errno_to_status(int e)
{
    switch (e) {
        case ENOENT:  return STATUS_OBJECT_NAME_NOT_FOUND;
        case ENOTDIR: return STATUS_OBJECT_PATH_NOT_FOUND;
        case EACCES:
        case EPERM:   return STATUS_ACCESS_DENIED;
        case EEXIST:  return STATUS_OBJECT_NAME_COLLISION;
        case ENOMEM:  return STATUS_NO_MEMORY;
        default:      return STATUS_UNSUCCESSFUL;
    }
}

NTSTATUS __stdcall xbox_NtCreateFile(
    PHANDLE FileHandle, ACCESS_MASK DesiredAccess,
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PLARGE_INTEGER AllocationSize, ULONG FileAttributes, ULONG ShareAccess,
    ULONG CreateDisposition, ULONG CreateOptions)
{
    char host_path[MAX_PATH];
    (void)AllocationSize; (void)FileAttributes; (void)ShareAccess;

    if (!FileHandle || !ObjectAttributes)
        return STATUS_INVALID_PARAMETER;

    const char* xbox_path = get_xbox_path(ObjectAttributes);
    if (!xbox_path || !xbox_translate_path(xbox_path, host_path, MAX_PATH)) {
        xbox_log(XBOX_LOG_ERROR, XBOX_LOG_FILE, "NtCreateFile: path translation failed");
        return STATUS_OBJECT_PATH_NOT_FOUND;
    }

    int fd;
    if (CreateOptions & XBOX_FILE_DIRECTORY_FILE) {
        if (CreateDisposition == XBOX_FILE_CREATE || CreateDisposition == XBOX_FILE_OPEN_IF)
            mkdir(host_path, 0755);   /* EEXIST is fine */
        fd = open(host_path, O_RDONLY | O_DIRECTORY);
    } else {
        fd = open(host_path, posix_open_flags(DesiredAccess, CreateDisposition), 0644);
    }

    if (fd < 0) {
        int e = errno;
        XBOX_TRACE(XBOX_LOG_FILE, "NtCreateFile FAILED: %s (errno=%d)", host_path, e);
        if (IoStatusBlock) {
            IoStatusBlock->Status = STATUS_OBJECT_NAME_NOT_FOUND;
            IoStatusBlock->Information = 0;
        }
        return errno_to_status(e);
    }

    *FileHandle = w32_open_handle(fd, host_path);
    if (IoStatusBlock) {
        IoStatusBlock->Status = STATUS_SUCCESS;
        IoStatusBlock->Information = (CreateDisposition == XBOX_FILE_CREATE) ? 2 : 1;
    }
    XBOX_TRACE(XBOX_LOG_FILE, "NtCreateFile: %s -> handle=%p", host_path, *FileHandle);
    return STATUS_SUCCESS;
}

NTSTATUS __stdcall xbox_NtReadFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID Buffer, ULONG Length,
    PLARGE_INTEGER ByteOffset)
{
    (void)ApcRoutine; (void)ApcContext;
    if (!IoStatusBlock)
        return STATUS_INVALID_PARAMETER;

    int fd = w32_handle_fd(FileHandle);
    if (fd < 0) {
        IoStatusBlock->Status = STATUS_INVALID_HANDLE;
        IoStatusBlock->Information = 0;
        return STATUS_INVALID_HANDLE;
    }

    if (ByteOffset && ByteOffset->QuadPart >= 0)
        lseek(fd, (off_t)ByteOffset->QuadPart, SEEK_SET);

    ssize_t n = read(fd, Buffer, Length);
    if (n < 0) {
        XBOX_TRACE(XBOX_LOG_FILE, "NtReadFile(handle=%p) errno=%d", FileHandle, errno);
        IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
        IoStatusBlock->Information = 0;
        return STATUS_UNSUCCESSFUL;
    }

    IoStatusBlock->Information = (ULONG_PTR)n;
    if (n == 0 && Length > 0) {
        IoStatusBlock->Status = STATUS_END_OF_FILE;
        return STATUS_END_OF_FILE;
    }
    IoStatusBlock->Status = STATUS_SUCCESS;
    if (Event) SetEvent(Event);
    return STATUS_SUCCESS;
}

NTSTATUS __stdcall xbox_NtWriteFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID Buffer, ULONG Length,
    PLARGE_INTEGER ByteOffset)
{
    (void)ApcRoutine; (void)ApcContext;
    if (!IoStatusBlock)
        return STATUS_INVALID_PARAMETER;

    int fd = w32_handle_fd(FileHandle);
    if (fd < 0) {
        IoStatusBlock->Status = STATUS_INVALID_HANDLE;
        IoStatusBlock->Information = 0;
        return STATUS_INVALID_HANDLE;
    }

    if (ByteOffset && ByteOffset->QuadPart >= 0)
        lseek(fd, (off_t)ByteOffset->QuadPart, SEEK_SET);

    ssize_t n = write(fd, Buffer, Length);
    if (n < 0) {
        XBOX_TRACE(XBOX_LOG_FILE, "NtWriteFile(handle=%p) errno=%d", FileHandle, errno);
        IoStatusBlock->Status = STATUS_UNSUCCESSFUL;
        IoStatusBlock->Information = 0;
        return STATUS_UNSUCCESSFUL;
    }

    IoStatusBlock->Status = STATUS_SUCCESS;
    IoStatusBlock->Information = (ULONG_PTR)n;
    if (Event) SetEvent(Event);
    return STATUS_SUCCESS;
}

NTSTATUS __stdcall xbox_NtClose(HANDLE Handle)
{
    XBOX_TRACE(XBOX_LOG_FILE, "NtClose(handle=%p)", Handle);
    if (Handle && Handle != INVALID_HANDLE_VALUE) {
        CloseHandle(Handle);
        return STATUS_SUCCESS;
    }
    return STATUS_INVALID_HANDLE;
}

NTSTATUS __stdcall xbox_NtDeleteFile(PXBOX_OBJECT_ATTRIBUTES ObjectAttributes)
{
    char host_path[MAX_PATH];
    const char* xbox_path = get_xbox_path(ObjectAttributes);
    if (!xbox_path || !xbox_translate_path(xbox_path, host_path, MAX_PATH))
        return STATUS_OBJECT_PATH_NOT_FOUND;
    XBOX_TRACE(XBOX_LOG_FILE, "NtDeleteFile: %s", host_path);
    if (unlink(host_path) == 0) return STATUS_SUCCESS;
    if (rmdir(host_path)  == 0) return STATUS_SUCCESS;
    return STATUS_OBJECT_NAME_NOT_FOUND;
}

NTSTATUS __stdcall xbox_NtQueryInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FileInformation, ULONG Length, XBOX_FILE_INFORMATION_CLASS FileInformationClass)
{
    (void)Length;
    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;

    int fd = w32_handle_fd(FileHandle);
    if (fd < 0)
        return STATUS_INVALID_HANDLE;

    struct stat st;
    if (FileInformationClass != XboxFilePositionInformation) {
        if (fstat(fd, &st) != 0)
            return STATUS_UNSUCCESSFUL;
    }

    switch (FileInformationClass) {
        case XboxFileBasicInformation: {
            PXBOX_FILE_BASIC_INFORMATION info = (PXBOX_FILE_BASIC_INFORMATION)FileInformation;
            unix_to_filetime(st.st_ctime, 0, &info->CreationTime);
            unix_to_filetime(st.st_atime, 0, &info->LastAccessTime);
            unix_to_filetime(st.st_mtime, 0, &info->LastWriteTime);
            info->ChangeTime = info->LastWriteTime;
            info->FileAttributes = mode_to_xbox_attrs(st.st_mode);
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_BASIC_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFileStandardInformation: {
            PXBOX_FILE_STANDARD_INFORMATION info = (PXBOX_FILE_STANDARD_INFORMATION)FileInformation;
            info->EndOfFile.QuadPart = st.st_size;
            info->AllocationSize.QuadPart = (st.st_size + 4095) & ~4095LL;
            info->NumberOfLinks = (ULONG)st.st_nlink;
            info->DeletePending = FALSE;
            info->Directory = S_ISDIR(st.st_mode) ? TRUE : FALSE;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_STANDARD_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFilePositionInformation: {
            PXBOX_FILE_POSITION_INFORMATION info = (PXBOX_FILE_POSITION_INFORMATION)FileInformation;
            off_t pos = lseek(fd, 0, SEEK_CUR);
            if (pos < 0) return STATUS_UNSUCCESSFUL;
            info->CurrentByteOffset.QuadPart = pos;
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_POSITION_INFORMATION);
            return STATUS_SUCCESS;
        }
        case XboxFileNetworkOpenInformation: {
            PXBOX_FILE_NETWORK_OPEN_INFORMATION info = (PXBOX_FILE_NETWORK_OPEN_INFORMATION)FileInformation;
            unix_to_filetime(st.st_ctime, 0, &info->CreationTime);
            unix_to_filetime(st.st_atime, 0, &info->LastAccessTime);
            unix_to_filetime(st.st_mtime, 0, &info->LastWriteTime);
            info->ChangeTime = info->LastWriteTime;
            info->EndOfFile.QuadPart = st.st_size;
            info->AllocationSize.QuadPart = (st.st_size + 4095) & ~4095LL;
            info->FileAttributes = mode_to_xbox_attrs(st.st_mode);
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_NETWORK_OPEN_INFORMATION);
            return STATUS_SUCCESS;
        }
        default:
            xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                "NtQueryInformationFile: unhandled class %d", FileInformationClass);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtSetInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FileInformation, ULONG Length, XBOX_FILE_INFORMATION_CLASS FileInformationClass)
{
    (void)Length;
    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;

    int fd = w32_handle_fd(FileHandle);
    if (fd < 0)
        return STATUS_INVALID_HANDLE;

    switch (FileInformationClass) {
        case XboxFilePositionInformation: {
            PXBOX_FILE_POSITION_INFORMATION info = (PXBOX_FILE_POSITION_INFORMATION)FileInformation;
            if (lseek(fd, (off_t)info->CurrentByteOffset.QuadPart, SEEK_SET) < 0)
                return STATUS_UNSUCCESSFUL;
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileEndOfFileInformation: {
            PXBOX_FILE_END_OF_FILE_INFORMATION info = (PXBOX_FILE_END_OF_FILE_INFORMATION)FileInformation;
            if (ftruncate(fd, (off_t)info->EndOfFile.QuadPart) != 0)
                return STATUS_UNSUCCESSFUL;
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileDispositionInformation: {
            PXBOX_FILE_DISPOSITION_INFORMATION info = (PXBOX_FILE_DISPOSITION_INFORMATION)FileInformation;
            /* POSIX: unlinking an open file removes it on last close -- this
             * matches NT "delete on close" semantics exactly. */
            if (info->DeleteFile) {
                const char* p = w32_handle_path(FileHandle);
                if (p) unlink(p);
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        }
        case XboxFileBasicInformation:
            /* Setting file times is non-essential for the game; accept it. */
            IoStatusBlock->Status = STATUS_SUCCESS;
            return STATUS_SUCCESS;
        default:
            /* stderr, not xbox_log: WARN is filtered out by default, and an
             * unimplemented info class is exactly the kind of silent gap that
             * surfaces far away. Halo's save path hits one, gets
             * STATUS_NOT_IMPLEMENTED, converts it to DOS error 317 and asserts
             * "couldn't open or create saved game file". */
            fprintf(stderr, "  [FILE] NtSetInformationFile: unhandled class %d\n",
                    (int)FileInformationClass);
            fflush(stderr);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtQueryVolumeInformationFile(
    HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PVOID FsInformation, ULONG Length, XBOX_FS_INFORMATION_CLASS FsInformationClass)
{
    (void)Length;
    if (!IoStatusBlock || !FsInformation)
        return STATUS_INVALID_PARAMETER;

    switch (FsInformationClass) {
        case XboxFileFsSizeInformation: {
            PXBOX_FILE_FS_SIZE_INFORMATION info = (PXBOX_FILE_FS_SIZE_INFORMATION)FsInformation;
            struct statvfs vfs;
            int fd = w32_handle_fd(FileHandle);
            /* Xbox geometry, not the host's -- see the note on
             * XBOX_SECTORS_PER_CLUSTER above. */
            info->BytesPerSector = XBOX_BYTES_PER_SECTOR;
            info->SectorsPerAllocationUnit = XBOX_SECTORS_PER_CLUSTER;
            if (fd >= 0 && fstatvfs(fd, &vfs) == 0) {
                ULONGLONG cs = (ULONGLONG)info->BytesPerSector * info->SectorsPerAllocationUnit;
                ULONGLONG total = (ULONGLONG)vfs.f_blocks * vfs.f_frsize;
                ULONGLONG avail = (ULONGLONG)vfs.f_bavail * vfs.f_frsize;
                info->TotalAllocationUnits.QuadPart = total / cs;
                info->AvailableAllocationUnits.QuadPart = avail / cs;
            } else {
                info->TotalAllocationUnits.QuadPart = 1048576;
                info->AvailableAllocationUnits.QuadPart = 524288;
            }
            IoStatusBlock->Status = STATUS_SUCCESS;
            IoStatusBlock->Information = sizeof(XBOX_FILE_FS_SIZE_INFORMATION);
            return STATUS_SUCCESS;
        }
        default:
            xbox_log(XBOX_LOG_WARN, XBOX_LOG_FILE,
                "NtQueryVolumeInformationFile: unhandled class %d", FsInformationClass);
            return STATUS_NOT_IMPLEMENTED;
    }
}

NTSTATUS __stdcall xbox_NtFlushBuffersFile(HANDLE FileHandle, PXBOX_IO_STATUS_BLOCK IoStatusBlock)
{
    int fd = w32_handle_fd(FileHandle);
    NTSTATUS status = fd < 0 ? STATUS_INVALID_HANDLE :
        (fsync(fd) == 0 ? STATUS_SUCCESS : errno_to_status(errno));
    if (IoStatusBlock) {
        IoStatusBlock->Status = status;
        IoStatusBlock->Information = 0;
    }
    return status;
}

NTSTATUS __stdcall xbox_NtQueryFullAttributesFile(
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes,
    PXBOX_FILE_NETWORK_OPEN_INFORMATION FileInformation)
{
    char host_path[MAX_PATH];
    struct stat st;

    if (!FileInformation)
        return STATUS_INVALID_PARAMETER;
    const char* xbox_path = get_xbox_path(ObjectAttributes);
    if (!xbox_path || !xbox_translate_path(xbox_path, host_path, MAX_PATH))
        return STATUS_OBJECT_PATH_NOT_FOUND;
    if (stat(host_path, &st) != 0)
        return STATUS_OBJECT_NAME_NOT_FOUND;

    unix_to_filetime(st.st_ctime, 0, &FileInformation->CreationTime);
    unix_to_filetime(st.st_atime, 0, &FileInformation->LastAccessTime);
    unix_to_filetime(st.st_mtime, 0, &FileInformation->LastWriteTime);
    FileInformation->ChangeTime = FileInformation->LastWriteTime;
    FileInformation->EndOfFile.QuadPart = st.st_size;
    FileInformation->AllocationSize.QuadPart = (st.st_size + 4095) & ~4095LL;
    FileInformation->FileAttributes = mode_to_xbox_attrs(st.st_mode);
    return STATUS_SUCCESS;
}

/* Directory enumeration state, keyed by the directory's Nt handle. */
#define MAX_DIR_CONTEXTS 64
typedef struct {
    HANDLE handle;
    DIR*   dir;
    char   pattern[64];
} DIR_CONTEXT;

static DIR_CONTEXT s_dir_contexts[MAX_DIR_CONTEXTS];
static CRITICAL_SECTION s_dir_cs;
static BOOL s_dir_cs_init = FALSE;

NTSTATUS __stdcall xbox_NtQueryDirectoryFile(
    HANDLE FileHandle, HANDLE Event, PIO_APC_ROUTINE ApcRoutine, PVOID ApcContext,
    PXBOX_IO_STATUS_BLOCK IoStatusBlock, PVOID FileInformation, ULONG Length,
    XBOX_FILE_INFORMATION_CLASS FileInformationClass,
    PXBOX_ANSI_STRING FileName, BOOLEAN RestartScan)
{
    (void)Event; (void)ApcRoutine; (void)ApcContext;
    if (!IoStatusBlock || !FileInformation)
        return STATUS_INVALID_PARAMETER;
    IoStatusBlock->Information = 0;
    if (FileInformationClass != XboxFileDirectoryInformation) {
        IoStatusBlock->Status = STATUS_INVALID_INFO_CLASS;
        return STATUS_INVALID_INFO_CLASS;
    }

    if (!s_dir_cs_init) { InitializeCriticalSection(&s_dir_cs); s_dir_cs_init = TRUE; }
    EnterCriticalSection(&s_dir_cs);

    /* Locate or create the per-handle enumeration context. */
    DIR_CONTEXT* ctx = NULL;
    for (int i = 0; i < MAX_DIR_CONTEXTS; i++)
        if (s_dir_contexts[i].handle == FileHandle) { ctx = &s_dir_contexts[i]; break; }
    if (!ctx) {
        for (int i = 0; i < MAX_DIR_CONTEXTS; i++)
            if (s_dir_contexts[i].handle == NULL) { ctx = &s_dir_contexts[i]; break; }
        if (!ctx) { LeaveCriticalSection(&s_dir_cs); return STATUS_INSUFFICIENT_RESOURCES; }
        ctx->handle = FileHandle;
        ctx->dir = NULL;
    }

    if (RestartScan || ctx->dir == NULL) {
        if (ctx->dir) { closedir(ctx->dir); ctx->dir = NULL; }
        const char* dpath = w32_handle_path(FileHandle);
        if (!dpath) { LeaveCriticalSection(&s_dir_cs); return STATUS_UNSUCCESSFUL; }
        ctx->dir = opendir(dpath);
        if (!ctx->dir) {
            LeaveCriticalSection(&s_dir_cs);
            IoStatusBlock->Status = STATUS_NO_MORE_FILES;
            return STATUS_NO_MORE_FILES;
        }
        if (FileName && FileName->Buffer && FileName->Length > 0) {
            USHORT n = FileName->Length;
            if (n >= sizeof(ctx->pattern)) n = sizeof(ctx->pattern) - 1;
            memcpy(ctx->pattern, FileName->Buffer, n);
            ctx->pattern[n] = '\0';
        } else {
            strcpy(ctx->pattern, "*");
        }
    }

    /* Advance to the next entry matching the search pattern. */
    struct dirent* de;
    const char* dpath = w32_handle_path(FileHandle);
    struct stat st;
    for (;;) {
        de = readdir(ctx->dir);
        if (!de) {
            closedir(ctx->dir);
            ctx->dir = NULL;
            ctx->handle = NULL;
            LeaveCriticalSection(&s_dir_cs);
            IoStatusBlock->Status = STATUS_NO_MORE_FILES;
            return STATUS_NO_MORE_FILES;
        }
        if (!strcmp(de->d_name, ".") || !strcmp(de->d_name, ".."))
            continue;
        if (fnmatch(ctx->pattern, de->d_name, FNM_CASEFOLD) == 0)
            break;
    }

    char full[MAX_PATH];
    snprintf(full, sizeof(full), "%s/%s", dpath ? dpath : ".", de->d_name);
    if (stat(full, &st) != 0)
        memset(&st, 0, sizeof(st));
    LeaveCriticalSection(&s_dir_cs);

    PXBOX_FILE_DIRECTORY_INFORMATION entry = (PXBOX_FILE_DIRECTORY_INFORMATION)FileInformation;
    memset(entry, 0, Length);

    int name_len = (int)strlen(de->d_name);
    entry->NextEntryOffset = 0;
    entry->FileIndex = 0;
    unix_to_filetime(st.st_ctime, 0, &entry->CreationTime);
    unix_to_filetime(st.st_atime, 0, &entry->LastAccessTime);
    unix_to_filetime(st.st_mtime, 0, &entry->LastWriteTime);
    entry->ChangeTime = entry->LastWriteTime;
    entry->EndOfFile.QuadPart = st.st_size;
    entry->AllocationSize.QuadPart = (st.st_size + 4095) & ~4095LL;
    entry->FileAttributes = mode_to_xbox_attrs(st.st_mode);
    entry->FileNameLength = name_len;

    ULONG header_size = (ULONG)((ULONG_PTR)&((PXBOX_FILE_DIRECTORY_INFORMATION)0)->FileName);
    if (name_len > 0 && (header_size + (ULONG)name_len) <= Length)
        memcpy(entry->FileName, de->d_name, name_len);
    IoStatusBlock->Status = STATUS_SUCCESS;
    IoStatusBlock->Information = header_size + name_len;
    return STATUS_SUCCESS;
}

#endif /* _WIN32 */

/* ======================================================================== */
/* ====================  Platform-independent  ============================ */
/* ======================================================================== */

NTSTATUS __stdcall xbox_NtOpenFile(
    PHANDLE FileHandle, ACCESS_MASK DesiredAccess,
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    ULONG ShareAccess, ULONG OpenOptions)
{
    /* NtOpenFile is NtCreateFile with FILE_OPEN disposition */
    return xbox_NtCreateFile(FileHandle, DesiredAccess, ObjectAttributes,
        IoStatusBlock, NULL, 0, ShareAccess, XBOX_FILE_OPEN, OpenOptions);
}

NTSTATUS __stdcall xbox_IoCreateFile(
    PHANDLE FileHandle, ACCESS_MASK DesiredAccess,
    PXBOX_OBJECT_ATTRIBUTES ObjectAttributes, PXBOX_IO_STATUS_BLOCK IoStatusBlock,
    PLARGE_INTEGER AllocationSize, ULONG FileAttributes, ULONG ShareAccess,
    ULONG Disposition, ULONG CreateOptions, ULONG Options)
{
    (void)Options;
    return xbox_NtCreateFile(FileHandle, DesiredAccess, ObjectAttributes, IoStatusBlock,
        AllocationSize, FileAttributes, ShareAccess, Disposition, CreateOptions);
}
