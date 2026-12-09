/* The existing device cache is shared only with the normal-exit snapshot. */
SRWLOCK pipeline_cache_lock=SRWLOCK_INIT;
std::wstring pipeline_cache_path;
bool pipeline_cache_dirty{};
ShaderDigest pipeline_seed_digest{};
bool pipeline_seed_ready{};
constexpr DWORD pipeline_cache_limit=64*1024*1024;
struct PipelineCacheGuard {
    PipelineCacheGuard() {AcquireSRWLockExclusive(&pipeline_cache_lock);}
    ~PipelineCacheGuard() {ReleaseSRWLockExclusive(&pipeline_cache_lock);}
};
std::vector<uint8_t> pipeline_cache_input(ShaderDigest *verified_digest=nullptr) {
    wchar_t root[MAX_PATH];
    DWORD count=GetEnvironmentVariableW(L"LOCALAPPDATA",root,MAX_PATH);
    if(!count || count>=MAX_PATH)return {};
    std::wstring directory(root,count);directory+=L"\\SMT NINE";
    if(directory.size()+96>=MAX_PATH || !cache_directory(directory))return {};
    directory+=L"\\VulkanPipelines";
    if(!cache_directory(directory))return {};
    wchar_t identity[100];
    swprintf_s(identity,L"\\%08x-%08x-%08x-",context.properties.vendorID,
               context.properties.deviceID,context.properties.driverVersion);
    pipeline_cache_path=directory+identity;
    for(uint8_t b:context.properties.pipelineCacheUUID) {
        static constexpr wchar_t hex[]=L"0123456789abcdef";
        pipeline_cache_path+=hex[b>>4];pipeline_cache_path+=hex[b&15];
    }
    pipeline_cache_path+=L".bin";
    CacheFile file{CreateFileW(pipeline_cache_path.c_str(),GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_DELETE,
                               nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
    LARGE_INTEGER size;ShaderDigest saved,actual;
    if(file.handle==INVALID_HANDLE_VALUE || !GetFileSizeEx(file.handle,&size) ||
       size.QuadPart<sizeof(VkPipelineCacheHeaderVersionOne)+saved.size() ||
       size.QuadPart>pipeline_cache_limit)return {};
    std::vector<uint8_t> bytes(static_cast<size_t>(size.QuadPart)-saved.size());DWORD received;
    if(!ReadFile(file.handle,saved.data(),static_cast<DWORD>(saved.size()),&received,nullptr) || received!=saved.size() ||
       !ReadFile(file.handle,bytes.data(),static_cast<DWORD>(bytes.size()),&received,nullptr) || received!=bytes.size() ||
       !shader_digest(bytes.data(),static_cast<DWORD>(bytes.size()),actual) || saved!=actual)return {};
    VkPipelineCacheHeaderVersionOne header;memcpy(&header,bytes.data(),sizeof header);
    if(header.headerSize<sizeof header || header.headerSize>bytes.size() ||
       header.headerVersion!=VK_PIPELINE_CACHE_HEADER_VERSION_ONE ||
       header.vendorID!=context.properties.vendorID || header.deviceID!=context.properties.deviceID ||
       memcmp(header.pipelineCacheUUID,context.properties.pipelineCacheUUID,VK_UUID_SIZE))return {};
    if(verified_digest)*verified_digest=actual;
    return bytes;
}
bool pipeline_seed_matches(const ShaderDigest &cache,const ShaderDigest &seed) {
    const auto path=pipeline_cache_path+L".seed";
    CacheFile file{CreateFileW(path.c_str(),GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_DELETE,
                               nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
    std::array<ShaderDigest,2> stored;
    LARGE_INTEGER size;
    DWORD received;
    return file.handle!=INVALID_HANDLE_VALUE && GetFileSizeEx(file.handle,&size) &&
        size.QuadPart==sizeof stored &&
        ReadFile(file.handle,stored.data(),sizeof stored,&received,nullptr) &&
        received==sizeof stored && stored[0]==cache && stored[1]==seed;
}
// Both files use the same atomic replacement and exact payload digest.
bool replace_pipeline_cache_file(const std::wstring &path,const ShaderDigest &digest,const void *data,DWORD size) {
    std::wstring directory=path.substr(0,path.find_last_of(L'\\'));
    wchar_t temporary[MAX_PATH];
    if(!GetTempFileNameW(directory.c_str(),L"vkp",0,temporary))return false;
    bool written;
    {
        CacheFile file{CreateFileW(temporary,GENERIC_WRITE,0,nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
        DWORD sent;
        written=file.handle!=INVALID_HANDLE_VALUE &&
            WriteFile(file.handle,digest.data(),static_cast<DWORD>(digest.size()),&sent,nullptr) && sent==digest.size() &&
            WriteFile(file.handle,data,size,&sent,nullptr) && sent==size;
    }
    if(written && MoveFileExW(temporary,path.c_str(),MOVEFILE_REPLACE_EXISTING))return true;
    DeleteFileW(temporary);
    return false;
}
void pipeline_cache_save_locked() {
    if(!context.pipeline_cache || !pipeline_cache_dirty || pipeline_cache_path.empty())return;
    size_t size=0;
    if(vkGetPipelineCacheData(context.device,context.pipeline_cache,&size,nullptr)!=VK_SUCCESS ||
       size<sizeof(VkPipelineCacheHeaderVersionOne) || size>pipeline_cache_limit-sizeof(ShaderDigest))return;
    std::vector<uint8_t> bytes(size);
    if(vkGetPipelineCacheData(context.device,context.pipeline_cache,&size,bytes.data())!=VK_SUCCESS || size>bytes.size())return;
    ShaderDigest digest;
    if(!shader_digest(bytes.data(),static_cast<DWORD>(size),digest))return;
    if(!replace_pipeline_cache_file(pipeline_cache_path,digest,bytes.data(),static_cast<DWORD>(size)))return;
    pipeline_cache_dirty=false;
    // A stamp only describes this exact cache payload. Partial writes or simultaneous
    // exits cannot make a stamp claim that a different cache contains the seed.
    if(pipeline_seed_ready)
        replace_pipeline_cache_file(pipeline_cache_path+L".seed",digest,
                                    pipeline_seed_digest.data(),static_cast<DWORD>(pipeline_seed_digest.size()));
}
