#define VK_NO_PROTOTYPES
#include <windows.h>
#include <objbase.h>
#include <oleauto.h>
#include <bcrypt.h>
#include "nv2a_vulkan.h"
#include "vulkan/vulkan_win32.h"
#include "dxc/dxcapi.h"
#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <emmintrin.h>
#include <cwchar>
#include <list>
#include <map>
#include <unordered_map>
#include <stdexcept>
#include <string>
#include <vector>

#define NVK_INSTANCE_FUNCTIONS(X) \
 X(DestroyInstance) X(EnumeratePhysicalDevices) X(GetPhysicalDeviceProperties) \
 X(GetPhysicalDeviceFeatures2) X(GetPhysicalDeviceQueueFamilyProperties) \
 X(GetPhysicalDeviceMemoryProperties) X(GetPhysicalDeviceFormatProperties) X(EnumerateDeviceExtensionProperties) \
 X(CreateDevice) X(GetDeviceProcAddr) X(CreateWin32SurfaceKHR) X(DestroySurfaceKHR) \
 X(GetPhysicalDeviceSurfaceSupportKHR) X(GetPhysicalDeviceSurfaceCapabilitiesKHR) \
 X(GetPhysicalDeviceSurfaceFormatsKHR) X(GetPhysicalDeviceSurfacePresentModesKHR)
#define NVK_DEVICE_FUNCTIONS(X) \
 X(DestroyDevice) X(GetDeviceQueue) X(CreateCommandPool) X(DestroyCommandPool) \
 X(AllocateCommandBuffers) X(BeginCommandBuffer) X(EndCommandBuffer) \
 X(CreateSemaphore) X(DestroySemaphore) X(GetSemaphoreCounterValue) X(WaitSemaphores) \
 X(QueueSubmit) X(QueueWaitIdle) X(CreateBuffer) X(DestroyBuffer) \
 X(GetBufferMemoryRequirements) X(AllocateMemory) X(FreeMemory) X(BindBufferMemory) \
 X(MapMemory) X(UnmapMemory) X(FlushMappedMemoryRanges) X(InvalidateMappedMemoryRanges) \
 X(CreateImage) X(DestroyImage) X(GetImageMemoryRequirements2) X(BindImageMemory) \
 X(CreateImageView) X(DestroyImageView) X(CmdPipelineBarrier) \
 X(CmdCopyBufferToImage) X(CmdCopyImageToBuffer) X(CmdBlitImage) X(CmdCopyImage) \
 X(CmdClearColorImage) X(CmdClearDepthStencilImage) X(CmdBeginRendering) X(CmdEndRendering) \
 X(CmdClearAttachments) X(CreateShaderModule) X(DestroyShaderModule) \
 X(CreateDescriptorSetLayout) X(DestroyDescriptorSetLayout) \
 X(CreateDescriptorPool) X(DestroyDescriptorPool) X(ResetDescriptorPool) \
 X(AllocateDescriptorSets) X(UpdateDescriptorSets) X(CreatePipelineLayout) X(DestroyPipelineLayout) \
 X(CreateGraphicsPipelines) X(DestroyPipeline) X(CreatePipelineCache) X(DestroyPipelineCache) X(GetPipelineCacheData) \
 X(CreateSampler) X(DestroySampler) X(CmdBindPipeline) X(CmdBindDescriptorSets) X(CmdPushConstants) \
 X(CmdSetViewport) X(CmdSetScissor) X(CmdBindVertexBuffers) X(CmdBindIndexBuffer) \
 X(CmdSetDepthTestEnable) X(CmdSetDepthWriteEnable) X(CmdSetDepthCompareOp) \
 X(CmdDraw) X(CmdDrawIndexed) X(CreateQueryPool) X(DestroyQueryPool) \
 X(CmdResetQueryPool) X(CmdBeginQuery) X(CmdEndQuery) X(GetQueryPoolResults) \
 X(CreateSwapchainKHR) X(DestroySwapchainKHR) X(GetSwapchainImagesKHR) \
 X(AcquireNextImageKHR) X(QueuePresentKHR)
#define DECLARE(name) static PFN_vk##name vk##name;
NVK_INSTANCE_FUNCTIONS(DECLARE)
NVK_DEVICE_FUNCTIONS(DECLARE)
#undef DECLARE

#pragma comment(lib,"bcrypt.lib")

extern "C" { uint64_t g_nvk_timings[8]{},g_nvk_dxt1_uploads[5]{}; }
namespace {
bool timing_enabled;
bool load_timing_enabled;
ULONGLONG load_timing_clock() {
    return load_timing_enabled ? GetTickCount64() : 0;
}
void report_graphics_load(ULONGLONG start, ULONGLONG end, const char *operation,
                          unsigned stage, const char *entry, const wchar_t *record, long status,
                          const char *details="") {
    if(!start || end-start<50)return;
    std::fprintf(stderr,"  [GPU LOAD TIME] t_ms=%llu elapsed_ms=%llu tid=%lu op=%s stage=%u entry=%s shader_record=%ls status=%ld%s\n",
                 static_cast<unsigned long long>(end),static_cast<unsigned long long>(end-start),
                 GetCurrentThreadId(),operation,stage,entry,record,status,details);
}
uint64_t timing_clock() {
    if(!timing_enabled)return 0;
    LARGE_INTEGER value;QueryPerformanceCounter(&value);return value.QuadPart;
}
void timing_finish(uint64_t start,unsigned slot) {
    if(start)g_nvk_timings[slot]+=timing_clock()-start;
}
struct Failure : std::runtime_error { using std::runtime_error::runtime_error; };
std::string error;
void require(bool condition,const char *message) { if(!condition)throw Failure(message); }
void check(VkResult result,const char *operation) {
    if(result!=VK_SUCCESS)throw Failure(std::string(operation)+": "+std::to_string(result));
}
#define CHECK(call) check((call),#call)
struct Buffer { VkBuffer buffer{};VkDeviceMemory memory{};void *mapped{};VkDeviceSize size{};bool coherent{}; };
struct UniformRange {
    std::vector<unsigned char> value;
    uint64_t generation{};
    uint32_t offset{};
};
template<size_t Capacity> struct StateKey {
    // Key comparisons and consumers only observe the appended prefix.
    std::array<unsigned char,Capacity> data;
    size_t size{};

    StateKey()=default;
    StateKey(const StateKey &other):size(other.size) {
        std::memcpy(data.data(),other.data.data(),size);
    }
    StateKey &operator=(const StateKey &)=delete;

    bool operator<(const StateKey &other) const {
        int order=std::memcmp(data.data(),other.data.data(),std::min(size,other.size));
        return order<0 || (!order && size<other.size);
    }
};
using PipelineKey=StateKey<512>;
using SamplerKey=StateKey<64>;
// Vulkan object addresses can share many low bits. Mix before the table
// selects a bucket, then check the entire serialized state for identity.
inline size_t state_bucket(uint64_t value) noexcept {
    value^=value>>32;
    return (value*UINT64_C(0x9e3779b97f4a7c15))>>16;
}
struct PipelineHash {
    size_t operator()(const PipelineKey &key) const noexcept {
        // Include the enabled stencil masks and vertex layout as well as
        // the shader handles. Fold only bytes written by pipeline_key.
        __m128i sum=_mm_setzero_si128();
        size_t i=0;
        for(;i+16<=key.size;i+=16)
            sum=_mm_add_epi64(sum,_mm_loadu_si128(reinterpret_cast<const __m128i *>(key.data.data()+i)));
        if(i<key.size) {
            // Even the smallest pipeline key contains three module handles.
            const auto *last=key.data.data()+key.size-16;
            sum=_mm_add_epi64(sum,_mm_loadu_si128(reinterpret_cast<const __m128i *>(last)));
        }
        const uint64_t a=_mm_cvtsi128_si64(sum),b=_mm_cvtsi128_si64(_mm_srli_si128(sum,8));
        return state_bucket(a+_rotl64(b,21)+key.size);
    }
};
inline bool operator==(const PipelineKey &a,const PipelineKey &b) noexcept {
    return a.size==b.size && !std::memcmp(a.data.data(),b.data.data(),a.size);
}
using PipelineCache=std::unordered_map<PipelineKey,VkPipeline,PipelineHash>;
using DescriptorKey=std::array<uint64_t,16>;
template<typename T,size_t Count>
inline bool same_draw_binding(const std::array<T,Count> &left,const std::array<T,Count> &right) {
    constexpr size_t bytes=Count*sizeof(T);
    static_assert(bytes%16==0);
    const auto *a=reinterpret_cast<const unsigned char *>(left.data());
    const auto *b=reinterpret_cast<const unsigned char *>(right.data());
    constexpr size_t first_block=bytes>32?16:0;
    if constexpr(first_block) {
        const auto first_a=_mm_loadu_si128(reinterpret_cast<const __m128i *>(a));
        const auto first_b=_mm_loadu_si128(reinterpret_cast<const __m128i *>(b));
        if(_mm_movemask_epi8(_mm_cmpeq_epi8(first_a,first_b))!=0xffff)return false;
    }
    __m128i difference=_mm_setzero_si128();
    for(size_t offset=first_block;offset<bytes;offset+=16) {
        const __m128i av=_mm_loadu_si128(reinterpret_cast<const __m128i *>(a+offset));
        const __m128i bv=_mm_loadu_si128(reinterpret_cast<const __m128i *>(b+offset));
        difference=_mm_or_si128(difference,_mm_xor_si128(av,bv));
    }
    return _mm_movemask_epi8(_mm_cmpeq_epi8(difference,_mm_setzero_si128()))==0xffff;
}
struct DescriptorHash {
    size_t operator()(const DescriptorKey &key) const noexcept {
        uint64_t a=0,b=0;
        for(unsigned i=0;i<key.size();i+=2) {
            a=5*a+key[i];
            b=5*b+key[i+1];
        }
        return state_bucket(a+3*b);
    }
};
struct DescriptorEqual {
    bool operator()(const DescriptorKey &a,const DescriptorKey &b) const noexcept {
        return same_draw_binding(a,b);
    }
};
using DescriptorSets=std::unordered_map<DescriptorKey,VkDescriptorSet,DescriptorHash,DescriptorEqual>;
// Keep the two most recently uploaded values for each binding. A hit changes
// neither slot, so drawing and its capacity estimate can use the same history.
template<class Entry> struct UniformHistory {
    std::array<Entry,2> values{};
    unsigned next{};

    template<class Matches>
    const Entry *find(Matches matches) const {
        if(matches(values[next^1u]))return &values[next^1u];
        if(matches(values[next]))return &values[next];
        return nullptr;
    }
    Entry &insert() {
        auto &entry=values[next];
        next^=1u;
        return entry;
    }
};
struct Chunk {
    VkCommandBuffer commands{};
    VkDescriptorPool descriptors{};
    Buffer upload,uniform_upload;
    VkDeviceSize used{},uniform_used{};
    uint64_t serial{},last_read{},generation{},uniform_generation{1};
    unsigned sets{},read_chunks{};
    DescriptorSets descriptor_sets;
    std::array<UniformHistory<UniformRange>,8> uniforms;
};
constexpr unsigned uniform_bindings[]={0,1,2,3,9,10,16,17};
constexpr auto uniform_slots=[] {
    constexpr size_t count=sizeof uniform_bindings/sizeof uniform_bindings[0];
    std::array<uint8_t,uniform_bindings[count-1]+1> slots{};
    for(size_t i=0;i<count;i++)slots[uniform_bindings[i]]=static_cast<uint8_t>(i+1);
    return slots;
}();
unsigned uniform_binding_slot(unsigned binding) {
    return binding<uniform_slots.size()?uniform_slots[binding]:0;
}
unsigned uniform_slot(unsigned binding) {
    const unsigned slot=uniform_binding_slot(binding);
    if(slot)return slot-1;
    throw Failure("Unknown original shader uniform binding");
}
constexpr unsigned chunk_count=4;
constexpr uint32_t depth_test_bit=1u,depth_write_bit=2u,depth_compare_shift=2u;
constexpr VkDeviceSize upload_size=16*1024*1024;
constexpr VkDeviceSize uniform_upload_size=1024*1024;
using ShaderDigest=std::array<uint8_t,32>;
constexpr unsigned window_frame_count=3;
struct WindowFrame {
    VkCommandBuffer commands{};
    VkSemaphore acquired{};
    uint64_t serial{};
};
struct WindowCommands {
    VkCommandPool pool{};
    VkSemaphore timeline{};
    std::array<WindowFrame,window_frame_count> frames{};
    uint64_t submitted{},completed{};
    unsigned next{};
};
struct ImagePage {
    static constexpr unsigned slots=16;
    VkDeviceMemory memory{};
    VkDeviceSize stride{};
    unsigned type{},used{};
};
struct Context {
    std::list<ImagePage> image_pages;
    HMODULE loader{},compiler_module{};
    VkInstance instance{};
    VkPhysicalDevice physical{};
    VkPhysicalDeviceProperties properties{};
    bool packed28_vertex_input{};
    VkPhysicalDeviceMemoryProperties memory{};
    VkBool32 logic_op;
    VkBool32 fill_mode_non_solid{};
    VkBool32 custom_border_colors{};
    VkDevice device{};
    VkQueue queue{};
    unsigned family{};
    VkCommandPool pool{};
    VkSemaphore timeline{};
    VkDescriptorSetLayout descriptor_layout{};
    VkPipelineLayout pipeline_layout{};
    VkPipelineCache pipeline_cache{};
    VkDescriptorSetLayout dxt_descriptors{};
    VkPipelineLayout dxt_layout{};
    std::array<VkPipeline,2> dxt_pipelines{};
    NvkShader *dxt_vertex{},*dxt_pixel{};
    std::array<Chunk,chunk_count> chunks{};
    const NvkVertexSnapshot *vertex_snapshot{};
    Buffer sync_transfer;
    unsigned active{};
    bool recording{};
    // Protected by the recording lock. Only the most recently issued game
    // serial can be awaiting submission while the window owns the queue.
    bool presenting{};
    VkCommandBuffer pending_frame{};
    std::array<VkDeviceSize,chunk_count> geometry_write_start{};
    VkDeviceSize recording_uniform_start{};
    NvkImage *render_color{},*render_depth{};
    const PipelineCache::value_type *bound_pipeline{};
    uint32_t bound_depth_state=UINT32_MAX;
    const DescriptorSets::value_type *bound_descriptors{};
    std::array<uint32_t,8> bound_uniform_offsets{};
    VkBuffer bound_vertex{},bound_index{};
    VkDeviceSize bound_vertex_offset{};
    VkBuffer bound_current_vertex{};
    VkDeviceSize bound_current_offset{};
    unsigned viewport_width{},viewport_height{};
    uint64_t submitted{},completed{},generation{};
    IDxcCompiler3 *compiler{};
    std::wstring shader_cache_directory;
    ShaderDigest shader_compiler_digest{};
    bool shader_compiler_identified{};
    WindowCommands window_commands;
    VkSurfaceKHR surface{};
    VkSwapchainKHR swapchain{};
    HWND window{};
    unsigned window_width{},window_height{};
    VkPresentModeKHR window_mode{};
    VkExtent2D swap_extent{};
    std::vector<VkImage> swap_images;
    std::vector<VkSemaphore> ready;
    std::vector<bool> presented;
} context;
SRWLOCK queue_lock=SRWLOCK_INIT;

/* The process-local shader owners still own VkShaderModule objects. These
 * files hold only the bytecode produced by the same DXC call. */
constexpr DWORD shader_cache_max_bytes=4*1024*1024;
std::map<ShaderDigest,std::vector<uint32_t>> bundled_shaders;
struct CacheFile {
    HANDLE handle;
    ~CacheFile() {if(handle!=INVALID_HANDLE_VALUE)CloseHandle(handle);}
};
bool shader_digest(const void *data,DWORD bytes,ShaderDigest &digest) {
    return BCryptHash(BCRYPT_SHA256_ALG_HANDLE,nullptr,0,
        reinterpret_cast<PUCHAR>(const_cast<void *>(data)),bytes,
        digest.data(),static_cast<ULONG>(digest.size()))==0;
}
bool compiler_digest(HANDLE file,ShaderDigest &digest) {
    LARGE_INTEGER size;
    if(file==INVALID_HANDLE_VALUE || !GetFileSizeEx(file,&size) || size.QuadPart<=0 || size.QuadPart>MAXDWORD)
        return false;
    HANDLE mapping=CreateFileMappingW(file,nullptr,PAGE_READONLY,0,0,nullptr);
    if(!mapping)return false;
    const void *image=MapViewOfFile(mapping,FILE_MAP_READ,0,0,0);
    const bool hashed=image && shader_digest(image,static_cast<DWORD>(size.QuadPart),digest);
    if(image)UnmapViewOfFile(image);
    CloseHandle(mapping);
    return hashed;
}
bool cache_directory(const std::wstring &path) {
    if(CreateDirectoryW(path.c_str(),nullptr))return true;
    const DWORD attributes=GetFileAttributesW(path.c_str());
    return attributes!=INVALID_FILE_ATTRIBUTES && (attributes&FILE_ATTRIBUTE_DIRECTORY);
}
void initialize_shader_cache(HANDLE compiler_file) {
    context.shader_compiler_identified=compiler_digest(compiler_file,context.shader_compiler_digest);
    if(!context.shader_compiler_identified)return;
    wchar_t app_data[MAX_PATH];
    const DWORD length=GetEnvironmentVariableW(L"LOCALAPPDATA",app_data,MAX_PATH);
    std::wstring directory;
    if(!length || length>=MAX_PATH)return;
    directory.assign(app_data,length);
    directory+=L"\\SMT NINE";
    // File names contain a 64-character digest and an extension.
    if(directory.size()+sizeof("\\VulkanShaders\\")+68>=MAX_PATH ||
       !cache_directory(directory))return;
    directory+=L"\\VulkanShaders";
    if(cache_directory(directory))context.shader_cache_directory=std::move(directory);
}
template<typename String>
void append_hex(String &text,const uint8_t *bytes,size_t count) {
    static constexpr char hex[]="0123456789abcdef";
    for(size_t i=0;i<count;++i) {
        text+=static_cast<typename String::value_type>(hex[bytes[i]>>4]);
        text+=static_cast<typename String::value_type>(hex[bytes[i]&15]);
    }
}
void append_shader_digest(std::wstring &path,const ShaderDigest &digest) {
    append_hex(path,digest.data(),digest.size());
}
std::wstring shader_cache_path(const ShaderDigest &key) {
    if(context.shader_cache_directory.empty())return {};
    std::wstring path;
    path.reserve(context.shader_cache_directory.size()+69);
    path=context.shader_cache_directory;
    path+=L'\\';
    append_shader_digest(path,key);
    path+=L".bin";
    return path;
}
template<size_t Capacity>
bool shader_cache_key(const DxcBuffer &source,const LPCWSTR (&args)[Capacity],UINT32 argument_count,ShaderDigest &key) {
    if(!context.shader_compiler_identified)return false;
    static constexpr char domain[]="NINE SPIR-V UTF-8";
    const auto &compiler=context.shader_compiler_digest;
    std::array<size_t,Capacity> lengths;
    // Include the terminators of each wide argument and the final wide NUL.
    constexpr size_t end_bytes=2;
    size_t prefix_bytes=compiler.size()+sizeof domain+end_bytes;
    for(UINT32 i=0;i<argument_count;++i) {
        lengths[i]=(std::wcslen(args[i])+1)*sizeof(wchar_t);
        prefix_bytes+=lengths[i];
    }
    if(prefix_bytes>MAXDWORD || source.Size>MAXDWORD-prefix_bytes)return false;
    std::string identity;
    identity.reserve(prefix_bytes+source.Size);
    identity.append(reinterpret_cast<const char *>(compiler.data()),compiler.size());
    identity.append(domain,sizeof domain);
    for(UINT32 i=0;i<argument_count;++i)
        identity.append(reinterpret_cast<const char *>(args[i]),lengths[i]);
    identity.append(end_bytes,'\0');
    identity.append(static_cast<const char *>(source.Ptr),source.Size);
    return shader_digest(identity.data(),static_cast<DWORD>(identity.size()),key);
}
bool shader_record_digest(const ShaderDigest &key,void *record,DWORD bytes,ShaderDigest &digest) {
    // The saved digest prefix becomes the original key for the same record hash.
    std::memcpy(record,key.data(),key.size());
    return shader_digest(record,bytes,digest);
}
bool shader_record_size(DWORD size) {
    return size>=sizeof(ShaderDigest)+5*sizeof(uint32_t) &&
           size<=shader_cache_max_bytes && (size-sizeof(ShaderDigest))%sizeof(uint32_t)==0;
}
bool unpack_shader_record(const ShaderDigest &key,std::vector<uint32_t> &words,std::vector<uint32_t> &code) {
    constexpr size_t digest_words=sizeof(ShaderDigest)/sizeof(uint32_t);
    if(words[digest_words]!=0x07230203)return false;
    ShaderDigest saved,calculated;
    std::memcpy(saved.data(),words.data(),saved.size());
    const DWORD bytes=static_cast<DWORD>(words.size()*sizeof(uint32_t));
    if(!shader_record_digest(key,words.data(),bytes,calculated) || saved!=calculated)return false;
    std::memmove(words.data(),words.data()+digest_words,bytes-sizeof(ShaderDigest));
    words.resize(words.size()-digest_words);
    code.swap(words);
    return true;
}
bool read_shader_cache(const std::wstring &path,const ShaderDigest &key,std::vector<uint32_t> &code) {
    if(path.empty())return false;
    CacheFile file{CreateFileW(path.c_str(),GENERIC_READ,FILE_SHARE_READ|FILE_SHARE_DELETE,nullptr,
                               OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
    LARGE_INTEGER size;
    if(file.handle==INVALID_HANDLE_VALUE || !GetFileSizeEx(file.handle,&size) ||
       size.QuadPart<0 || size.QuadPart>shader_cache_max_bytes || !shader_record_size(static_cast<DWORD>(size.QuadPart)))return false;
    std::vector<uint32_t> words(static_cast<size_t>(size.QuadPart)/sizeof(uint32_t));
    DWORD received;
    return ReadFile(file.handle,words.data(),static_cast<DWORD>(size.QuadPart),&received,nullptr) &&
           received==size.QuadPart && unpack_shader_record(key,words,code);
}
void write_shader_cache(const std::wstring &path,const ShaderDigest &key,const std::vector<uint32_t> &code) {
    ShaderDigest digest;
    const size_t bytes=code.size()*sizeof(uint32_t);
    if(path.empty() || bytes>shader_cache_max_bytes-digest.size())return;
    std::vector<uint32_t> record(digest.size()/sizeof(uint32_t)+code.size());
    std::memcpy(record.data()+digest.size()/sizeof(uint32_t),code.data(),bytes);
    if(!shader_record_digest(key,record.data(),static_cast<DWORD>(digest.size()+bytes),digest))return;
    wchar_t temporary[MAX_PATH];
    if(!GetTempFileNameW(context.shader_cache_directory.c_str(),L"spv",0,temporary))return;
    bool written;
    {
        CacheFile file{CreateFileW(temporary,GENERIC_WRITE,0,nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
        DWORD sent;
        written=file.handle!=INVALID_HANDLE_VALUE &&
            WriteFile(file.handle,digest.data(),static_cast<DWORD>(digest.size()),&sent,nullptr) && sent==digest.size() &&
            WriteFile(file.handle,code.data(),static_cast<DWORD>(bytes),&sent,nullptr) && sent==bytes;
    }
    // Publish a complete file in one rename. Readers of the previous file
    // may finish using their open handle.
    if(!written || !MoveFileExW(temporary,path.c_str(),MOVEFILE_REPLACE_EXISTING))DeleteFileW(temporary);
}
void load_bundled_shader_records(const uint8_t *data,size_t size) {
    const auto &compiler=context.shader_compiler_digest;
    if(!context.shader_compiler_identified || size<compiler.size() ||
       std::memcmp(data,compiler.data(),compiler.size()))return;
    data+=compiler.size();
    size-=compiler.size();
    while(size>=sizeof(ShaderDigest)+sizeof(uint32_t)) {
        ShaderDigest key;
        uint32_t length;
        std::memcpy(key.data(),data,key.size());
        data+=key.size();
        std::memcpy(&length,data,sizeof(length));
        data+=sizeof(length);
        size-=key.size()+sizeof(length);
        if(length>size)return;
        if(shader_record_size(length)) {
            std::vector<uint32_t> record(length/sizeof(uint32_t)),code;
            std::memcpy(record.data(),data,length);
            if(unpack_shader_record(key,record,code))
                bundled_shaders.try_emplace(key,std::move(code));
        }
        data+=length;
        size-=length;
    }
}
void load_bundled_shaders() {
    const HRSRC resource=FindResourceW(nullptr,L"SMT9_VULKAN_SHADERS",MAKEINTRESOURCEW(10));
    if(!resource)return;
    const HGLOBAL payload=LoadResource(nullptr,resource);
    if(!payload)return;
    const auto *data=static_cast<const uint8_t *>(LockResource(payload));
    if(data)load_bundled_shader_records(data,SizeofResource(nullptr,resource));
}
#include "nv2a_vulkan_pipeline_cache.inc"
void prepare_pipeline_seed(const ShaderDigest *cache_digest);
unsigned memory_type(unsigned bits,VkMemoryPropertyFlags required,VkMemoryPropertyFlags preferred=0) {
    unsigned selected=VK_MAX_MEMORY_TYPES;
    for(unsigned i=0;i<context.memory.memoryTypeCount;i++) {
        VkMemoryPropertyFlags flags=context.memory.memoryTypes[i].propertyFlags;
        if(!(bits&(1u<<i)) || (flags&required)!=required)continue;
        if(selected==VK_MAX_MEMORY_TYPES)selected=i;
        if((flags&preferred)==preferred)return i;
    }
    if(selected!=VK_MAX_MEMORY_TYPES)return selected;
    throw Failure("Vulkan device has no compatible memory type");
}
void destroy(Buffer &buffer) {
    if(buffer.mapped)vkUnmapMemory(context.device,buffer.memory);
    if(buffer.buffer)vkDestroyBuffer(context.device,buffer.buffer,nullptr);
    if(buffer.memory)vkFreeMemory(context.device,buffer.memory,nullptr);
    buffer={};
}
Buffer buffer_create(VkDeviceSize size,VkBufferUsageFlags usage) {
    Buffer b{};b.size=size;
    try {
        VkBufferCreateInfo info{VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO};
        info.size=size;info.usage=usage;info.sharingMode=VK_SHARING_MODE_EXCLUSIVE;
        CHECK(vkCreateBuffer(context.device,&info,nullptr,&b.buffer));
        VkMemoryRequirements req;vkGetBufferMemoryRequirements(context.device,b.buffer,&req);
        unsigned index=memory_type(req.memoryTypeBits,VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT,
            (usage&VK_BUFFER_USAGE_TRANSFER_DST_BIT)?VK_MEMORY_PROPERTY_HOST_CACHED_BIT:
            (usage&(VK_BUFFER_USAGE_VERTEX_BUFFER_BIT|VK_BUFFER_USAGE_INDEX_BUFFER_BIT|VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT))?VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT:0);
        VkMemoryAllocateInfo alloc{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};alloc.allocationSize=req.size;alloc.memoryTypeIndex=index;
        CHECK(vkAllocateMemory(context.device,&alloc,nullptr,&b.memory));
        CHECK(vkBindBufferMemory(context.device,b.buffer,b.memory,0));
        CHECK(vkMapMemory(context.device,b.memory,0,VK_WHOLE_SIZE,0,&b.mapped));
        b.coherent=(context.memory.memoryTypes[index].propertyFlags&VK_MEMORY_PROPERTY_HOST_COHERENT_BIT)!=0;
        return b;
    } catch(...) {destroy(b);throw;}
}
Buffer &sync_transfer_storage(VkDeviceSize bytes) {
    Buffer &staging=context.sync_transfer;
    if(staging.size<bytes) {
        Buffer larger=buffer_create(bytes,VK_BUFFER_USAGE_TRANSFER_SRC_BIT|VK_BUFFER_USAGE_TRANSFER_DST_BIT);
        destroy(staging);staging=larger;
    }
    return staging;
}
void host_memory(Buffer &b,bool read) {
    if(b.coherent)return;
    VkMappedMemoryRange range{VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE};range.memory=b.memory;range.size=VK_WHOLE_SIZE;
    if(read)CHECK(vkInvalidateMappedMemoryRanges(context.device,1,&range));
    else CHECK(vkFlushMappedMemoryRanges(context.device,1,&range));
}
VkDeviceSize align_upload(VkDeviceSize offset,VkDeviceSize alignment) {
    return (offset+alignment-1)&~(alignment-1);
}
void flush_geometry(Buffer &buffer,VkDeviceSize start,VkDeviceSize end) {
    if(buffer.coherent || start>=end)return;
    const auto atom=context.properties.limits.nonCoherentAtomSize;
    const auto aligned_end=align_upload(end,atom);
    VkMappedMemoryRange range{VK_STRUCTURE_TYPE_MAPPED_MEMORY_RANGE};
    range.memory=buffer.memory;range.offset=start;
    range.size=aligned_end<=buffer.size?aligned_end-start:VK_WHOLE_SIZE;
    CHECK(vkFlushMappedMemoryRanges(context.device,1,&range));
}
void wait_timeline(VkSemaphore timeline,uint64_t serial,uint64_t submitted,uint64_t &completed) {
    if(serial<=completed)return;
    require(serial<=submitted,"Cannot wait for unsubmitted Vulkan commands");
    VkSemaphoreWaitInfo info{VK_STRUCTURE_TYPE_SEMAPHORE_WAIT_INFO};
    info.semaphoreCount=1;info.pSemaphores=&timeline;info.pValues=&serial;
    uint64_t started=timing_clock();
    CHECK(vkWaitSemaphores(context.device,&info,UINT64_MAX));
    timing_finish(started,1);if(timing_enabled)++g_nvk_timings[5];
    completed=serial;
}
void flush_frame();
void wait_serial(uint64_t serial) {
    if(serial==context.submitted && context.pending_frame)flush_frame();
    wait_timeline(context.timeline,serial,context.submitted,context.completed);
}
void wait_reusable_serial(uint64_t serial) {
    if(serial<=context.completed)return;
    // The buffer may already be idle even if the host has not observed it.
    const int completed=nvk_completed(serial,0);
    if(completed<0)throw Failure(error);
    if(!completed)wait_serial(serial);
}
// Keep the slot in the generation, so a live upload needs one range check.
uint64_t next_upload_generation(unsigned slot) {
    return ++context.generation*chunk_count+slot;
}
unsigned upload_slot(uint64_t generation,uint32_t offset,size_t bytes) {
    const unsigned slot=static_cast<unsigned>(generation%chunk_count);
    const auto &storage=context.chunks[slot];
    return storage.generation==generation && offset<=storage.used && bytes<=storage.used-offset?slot:chunk_count;
}
Chunk &begin(bool depth_setup=false) {
    Chunk &chunk=context.chunks[context.active];
    // A first depth-only clear uses a fresh command buffer and no window
    // image. Publish the previous flip before recording any further work.
    if(context.pending_frame && (context.recording || !depth_setup))flush_frame();
    if(!context.recording) {
        wait_reusable_serial(chunk.serial);
        context.bound_descriptors=nullptr;
        if(chunk.sets>=2048) {
            CHECK(vkResetDescriptorPool(context.device,chunk.descriptors,0));
            chunk.sets=0;chunk.descriptor_sets.clear();
        }
        chunk.read_chunks=0;
        if(!chunk.generation)chunk.generation=next_upload_generation(context.active);
        context.bound_pipeline={};context.bound_depth_state=UINT32_MAX;
        context.viewport_width=context.viewport_height=0;
        context.bound_vertex=context.bound_index={};
        context.bound_current_vertex={};
        VkCommandBufferBeginInfo info{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
        info.flags=VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
        CHECK(vkBeginCommandBuffer(chunk.commands,&info));
        context.geometry_write_start.fill(VK_WHOLE_SIZE);
        context.recording_uniform_start=chunk.uniform_used;
        context.recording=true;
    }
    return chunk;
}
void end_rendering() {
    if(context.render_color) {
        vkCmdEndRendering(context.chunks[context.active].commands);
        context.render_color=context.render_depth=nullptr;
    }
}
constexpr VkPipelineStageFlags window_acquire_stage=VK_PIPELINE_STAGE_TRANSFER_BIT;
struct QueueGuard {
    QueueGuard() {AcquireSRWLockExclusive(&queue_lock);}
    ~QueueGuard() {ReleaseSRWLockExclusive(&queue_lock);}
    QueueGuard(const QueueGuard &)=delete;
    QueueGuard &operator=(const QueueGuard &)=delete;
    void submit(VkCommandBuffer commands,VkSemaphore completion,uint64_t serial,
                VkSemaphore acquired={},VkSemaphore ready={}) const;
};
void QueueGuard::submit(VkCommandBuffer commands,VkSemaphore completion,uint64_t serial,
                        VkSemaphore acquired,VkSemaphore ready) const {
    const uint64_t wait_value=0;
    VkSemaphore signals[2]={completion,ready};uint64_t values[2]={serial,0};
    VkTimelineSemaphoreSubmitInfo timeline{VK_STRUCTURE_TYPE_TIMELINE_SEMAPHORE_SUBMIT_INFO};
    timeline.waitSemaphoreValueCount=acquired?1:0;timeline.pWaitSemaphoreValues=&wait_value;
    timeline.signalSemaphoreValueCount=ready?2:1;timeline.pSignalSemaphoreValues=values;
    VkSubmitInfo info{VK_STRUCTURE_TYPE_SUBMIT_INFO};info.pNext=&timeline;
    info.waitSemaphoreCount=acquired?1:0;info.pWaitSemaphores=&acquired;info.pWaitDstStageMask=&window_acquire_stage;
    info.commandBufferCount=1;info.pCommandBuffers=&commands;
    info.signalSemaphoreCount=ready?2:1;info.pSignalSemaphores=signals;
    uint64_t started=timing_clock();
    const VkResult result=vkQueueSubmit(context.queue,1,&info,{});
    timing_finish(started,0);
    CHECK(result);
    if(timing_enabled)++g_nvk_timings[4];
}
void flush_frame() {
    if(!context.pending_frame)return;
    QueueGuard{}.submit(context.pending_frame,context.timeline,context.submitted);
    context.pending_frame={};
    // Submitting on this queue proves the previous present has returned.
    context.presenting=false;
}
uint64_t submit(bool frame_end=false) {
    flush_frame();
    if(!context.recording)return context.submitted;
    Chunk &chunk=context.chunks[context.active];
    end_rendering();
    for(unsigned slot=0;slot<chunk_count;slot++) {
        auto &storage=context.chunks[slot];
        flush_geometry(storage.upload,context.geometry_write_start[slot],storage.used);
    }
    if(chunk.uniform_used!=context.recording_uniform_start)host_memory(chunk.uniform_upload,false);
    CHECK(vkEndCommandBuffer(chunk.commands));
    const auto serial=context.submitted+1;
    // A finished flip can release the FIFO before present returns. Never
    // defer partial recordings, readbacks or a second outstanding frame.
    if(frame_end && context.presenting)context.pending_frame=chunk.commands;
    else QueueGuard{}.submit(chunk.commands,context.timeline,serial);
    for(unsigned i=0;i<chunk_count;i++)if(chunk.read_chunks&(1u<<i))context.chunks[i].last_read=serial;
    chunk.serial=context.submitted=serial;context.recording=false;
    context.active=(context.active+1)%chunk_count;
    return serial;
}
void wait_recorded_serial(uint64_t serial) {
    if(serial>context.submitted)submit();
    wait_serial(serial);
}
template<class Write>
VkDeviceSize upload_range(Buffer &buffer,VkDeviceSize &used,size_t bytes,VkDeviceSize alignment,Write write) {
    VkDeviceSize offset=(used+alignment-1)&~(alignment-1);
    require(offset+bytes<=buffer.size,"Vulkan draw exceeded its reserved upload range");
    write(static_cast<char *>(buffer.mapped)+offset);
    if(timing_enabled)g_nvk_timings[7]+=bytes;
    used=offset+bytes;return offset;
}
VkDeviceSize upload(Chunk &chunk,const void *data,size_t bytes,VkDeviceSize alignment=16) {
    return upload_range(chunk.upload,chunk.used,bytes,alignment,[&](char *destination) {
        std::memcpy(destination,data,bytes);
    });
}
struct UniformView {
    const void *data{};
    size_t bytes{};
};
bool uniform_matches(UniformView view,const void *data,size_t bytes) {
    return view.bytes==bytes && (view.data==data || !std::memcmp(view.data,data,bytes));
}
uint32_t upload_uniform(Chunk &chunk,unsigned slot,const void *data,size_t bytes,VkDeviceSize alignment) {
    auto &history=chunk.uniforms[slot];
    const auto *cached=history.find([&](const UniformRange &entry) {
        return entry.generation==chunk.uniform_generation &&
            uniform_matches({entry.value.data(),entry.value.size()},data,bytes);
    });
    if(cached)return cached->offset;
    auto &range=history.insert();
    range.offset=static_cast<uint32_t>(upload_range(chunk.uniform_upload,chunk.uniform_used,bytes,alignment,[&](char *destination) {
        std::memcpy(destination,data,bytes);
    }));
    range.value.assign(static_cast<const unsigned char *>(data),static_cast<const unsigned char *>(data)+bytes);
    range.generation=chunk.uniform_generation;
    return range.offset;
}
// Each prefix has a fixed bound. Keep the first shared range even when
// several descriptors name the same bytes.
template<unsigned i=0>
inline size_t plan_uniforms(const NvkDraw &draw,unsigned (&shared)[8],VkDeviceSize align) {
    if(i==draw.uniform_count)return 0;
    const auto &u=draw.uniforms[i];
    shared[i]=i;
    for(unsigned j=0;j<i;j++) {
        if(draw.uniforms[j].data==u.data && draw.uniforms[j].bytes==u.bytes) {
            shared[i]=j;
            break;
        }
    }
    size_t bytes=shared[i]==i?u.bytes+align:0;
    if constexpr(i+1<8)bytes+=plan_uniforms<i+1>(draw,shared,align);
    return bytes;
}
size_t current_uniform_reservation(const NvkDraw &draw,const Chunk &active,
                                   const unsigned shared_uniform[8],size_t bytes,VkDeviceSize align) {
    if(bytes<=active.uniform_upload.size-active.uniform_used || active.sets>=2048)
        return bytes;

    /* A capacity miss can still fit if existing constant uploads are reused.
     * Replay the uniform history changes using views of the original bytes. */
    std::array<UniformHistory<UniformView>,8> projected{};
    unsigned initialized=0;
    VkDeviceSize end=active.uniform_used;
    for(unsigned i=0;i<draw.uniform_count;i++) {
        const auto &uniform=draw.uniforms[i];
        const unsigned binding=uniform_binding_slot(uniform.binding);
        if(!uniform.data || !uniform.bytes ||
           uniform.bytes>context.properties.limits.maxUniformBufferRange || !binding)
            return bytes;
        if(shared_uniform[i]!=i)continue;

        const unsigned slot=binding-1;
        auto &history=projected[slot];
        const unsigned bit=1u<<slot;
        if(!(initialized&bit)) {
            const auto &cached=active.uniforms[slot];
            history.next=cached.next;
            for(unsigned i=0;i<cached.values.size();++i) {
                const auto &entry=cached.values[i];
                if(entry.generation==active.uniform_generation)
                    history.values[i]={entry.value.data(),entry.value.size()};
            }
            initialized|=bit;
        }
        if(history.find([&](UniformView entry) {
            return uniform_matches(entry,uniform.data,uniform.bytes);
        }))continue;
        end=((end+align-1)&~(align-1))+uniform.bytes;
        if(end>active.uniform_upload.size)return bytes;
        history.insert()={uniform.data,uniform.bytes};
    }
    return end-active.uniform_used;
}
void recycle_upload(Chunk &chunk) {
    chunk.used=0;
    chunk.generation=next_upload_generation(context.active);
    context.geometry_write_start[context.active]=VK_WHOLE_SIZE;
}
void recycle_uniforms(Chunk &chunk,size_t bytes) {
    if(bytes>chunk.uniform_upload.size) {
        // The command slot is retired and the new recording has no draws.
        // Descriptors in this slot that named the previous buffer are stale.
        CHECK(vkResetDescriptorPool(context.device,chunk.descriptors,0));
        chunk.sets=0;chunk.descriptor_sets.clear();context.bound_descriptors=nullptr;
        Buffer larger=buffer_create(bytes,VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT);
        destroy(chunk.uniform_upload);chunk.uniform_upload=larger;
    }
    chunk.uniform_used=0;
    ++chunk.uniform_generation;
    context.recording_uniform_start=0;
}
void prepare_uniforms(Chunk &chunk,size_t bytes) {
    // Reclaim retired storage before the first draw. Keep the cached ranges
    // while there is still room for another batch of constants.
    if(bytes && (chunk.uniform_used>chunk.uniform_upload.size/2 ||
                 bytes>chunk.uniform_upload.size-chunk.uniform_used))
        recycle_uniforms(chunk,bytes);
}
struct UploadReservation {
    Chunk &commands;
    Chunk &storage;
};
VkDeviceSize geometry_append_offset(unsigned slot) {
    const auto &storage=context.chunks[slot];
    if(storage.upload.coherent || (context.recording && context.geometry_write_start[slot]!=VK_WHOLE_SIZE))
        return storage.used;
    return align_upload(storage.used,context.properties.limits.nonCoherentAtomSize);
}
bool geometry_fits(unsigned slot,size_t bytes) {
    if(!bytes)return true;
    const auto start=geometry_append_offset(slot);
    const auto capacity=context.chunks[slot].upload.size;
    return start<=capacity && bytes<=capacity-start;
}
unsigned geometry_slot(size_t bytes) {
    for(unsigned distance=0;distance<chunk_count;distance++) {
        const unsigned slot=(context.active+distance)%chunk_count;
        if(geometry_fits(slot,bytes))return slot;
    }
    return chunk_count;
}
UploadReservation claim_geometry(Chunk &commands,unsigned slot,size_t bytes) {
    auto &storage=context.chunks[slot];
    if(bytes) {
        // Each recording starts on its own noncoherent atom when sharing a buffer.
        const auto offset=geometry_append_offset(slot);
        auto &start=context.geometry_write_start[slot];
        if(start==VK_WHOLE_SIZE)start=offset;
        storage.used=offset;
        if(!storage.generation)storage.generation=next_upload_generation(slot);
        if(slot!=context.active)commands.read_chunks|=1u<<slot;
    }
    return {commands,storage};
}
UploadReservation reserve(size_t bytes,size_t uniform_bytes=0,size_t fresh_uniform_bytes=0) {
    if(!context.recording) {
        const unsigned slot=geometry_slot(bytes);
        if(slot<chunk_count) {
            auto &command=begin();
            prepare_uniforms(command,fresh_uniform_bytes);
            return claim_geometry(command,slot,bytes);
        }
    } else {
        auto &current=context.chunks[context.active];
        if(current.sets<2048) {
            const bool uniform_fits=uniform_bytes<=current.uniform_upload.size-current.uniform_used;
            if(uniform_fits || !context.bound_pipeline) {
                unsigned slot=context.active;
                if(!geometry_fits(slot,bytes)) {
                    if(!context.bound_pipeline && context.geometry_write_start[slot]==VK_WHOLE_SIZE &&
                       bytes<=current.upload.size && current.last_read<=context.completed &&
                       (!context.vertex_snapshot || context.vertex_snapshot->generation!=current.generation))
                        recycle_upload(current);
                    else slot=geometry_slot(bytes);
                }
                if(slot<chunk_count) {
                    if(!context.bound_pipeline)prepare_uniforms(current,fresh_uniform_bytes);
                    return claim_geometry(current,slot,bytes);
                }
            }
        }
    }
    // Command capacity and exhausted geometry storage keep the existing timeline.
    if(context.recording)submit();
    else context.active=(context.active+1)%chunk_count;
    unsigned slot=geometry_slot(bytes);
    if(slot==chunk_count) {
        const auto &candidate=context.chunks[context.active];
        if(context.vertex_snapshot && candidate.generation==context.vertex_snapshot->generation)
            context.active=(context.active+1)%chunk_count;
    }
    auto &next=begin();
    if(slot==chunk_count) {
        slot=context.active;
        wait_serial(next.last_read);
        recycle_upload(next);
        if(bytes>next.upload.size) {
            Buffer larger=buffer_create(bytes,VK_BUFFER_USAGE_VERTEX_BUFFER_BIT|VK_BUFFER_USAGE_INDEX_BUFFER_BIT|VK_BUFFER_USAGE_TRANSFER_SRC_BIT|VK_BUFFER_USAGE_STORAGE_BUFFER_BIT);
            destroy(next.upload);next.upload=larger;
        }
    }
    prepare_uniforms(next,fresh_uniform_bytes);
    return claim_geometry(next,slot,bytes);
}
VkImageAspectFlags aspects(VkFormat format) {
    return format==VK_FORMAT_D32_SFLOAT_S8_UINT?VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT:VK_IMAGE_ASPECT_COLOR_BIT;
}
struct ImageAccess { VkPipelineStageFlags stages;VkAccessFlags access; };
ImageAccess image_access(VkImageLayout layout) {
    switch(layout) {
    case VK_IMAGE_LAYOUT_UNDEFINED:return {VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT,0};
    case VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL:return {VK_PIPELINE_STAGE_TRANSFER_BIT,VK_ACCESS_TRANSFER_READ_BIT};
    case VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL:return {VK_PIPELINE_STAGE_TRANSFER_BIT,VK_ACCESS_TRANSFER_WRITE_BIT};
    case VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL:return {VK_PIPELINE_STAGE_FRAGMENT_SHADER_BIT,VK_ACCESS_SHADER_READ_BIT};
    case VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL:
        return {VK_PIPELINE_STAGE_COLOR_ATTACHMENT_OUTPUT_BIT,VK_ACCESS_COLOR_ATTACHMENT_READ_BIT|VK_ACCESS_COLOR_ATTACHMENT_WRITE_BIT};
    case VK_IMAGE_LAYOUT_DEPTH_STENCIL_ATTACHMENT_OPTIMAL:
        return {VK_PIPELINE_STAGE_EARLY_FRAGMENT_TESTS_BIT|VK_PIPELINE_STAGE_LATE_FRAGMENT_TESTS_BIT,
                VK_ACCESS_DEPTH_STENCIL_ATTACHMENT_READ_BIT|VK_ACCESS_DEPTH_STENCIL_ATTACHMENT_WRITE_BIT};
    case VK_IMAGE_LAYOUT_PRESENT_SRC_KHR:return {VK_PIPELINE_STAGE_BOTTOM_OF_PIPE_BIT,0};
    default:throw Failure("Unsupported Vulkan image access layout");
    }
}
void barrier(VkCommandBuffer commands,VkImage image,VkImageLayout before,VkImageLayout after,
             VkImageAspectFlags aspect,unsigned layers,ImageAccess source) {
    VkImageMemoryBarrier b{VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER};
    const auto destination=image_access(after);
    b.srcAccessMask=source.access;b.dstAccessMask=destination.access;
    b.oldLayout=before;b.newLayout=after;
    b.srcQueueFamilyIndex=b.dstQueueFamilyIndex=VK_QUEUE_FAMILY_IGNORED;b.image=image;
    b.subresourceRange={aspect,0,1,0,layers};
    vkCmdPipelineBarrier(commands,source.stages,destination.stages,0,0,nullptr,0,nullptr,1,&b);
}
void barrier(VkCommandBuffer commands,VkImage image,VkImageLayout before,VkImageLayout after,
             VkImageAspectFlags aspect,unsigned layers) {
    barrier(commands,image,before,after,aspect,layers,image_access(before));
}
void barrier(VkImage image,VkImageLayout before,VkImageLayout after,VkImageAspectFlags aspect,unsigned layers) {
    end_rendering();
    const bool depth_setup=before==after && after==VK_IMAGE_LAYOUT_DEPTH_STENCIL_ATTACHMENT_OPTIMAL;
    barrier(begin(depth_setup).commands,image,before,after,aspect,layers);
}
PipelineCache pipelines;
using SamplerCache=std::map<SamplerKey,VkSampler>;
SamplerCache samplers;
const SamplerCache::value_type *recent_sampler{};
void retire_pipelines(VkShaderModule module={}) {
    bool waited=false;
    for(auto it=pipelines.begin();it!=pipelines.end();) {
        VkShaderModule modules[3];std::memcpy(modules,it->first.data.data(),sizeof modules);
        if(!module || modules[0]==module || modules[1]==module || modules[2]==module) {
            if(!waited){wait_serial(submit());waited=true;}
            if(context.bound_pipeline==&*it)context.bound_pipeline=nullptr;
            vkDestroyPipeline(context.device,it->second,nullptr);it=pipelines.erase(it);
        } else ++it;
    }
}
template<size_t Capacity,class T> void append(StateKey<Capacity> &key,const T &value) {
    require(key.size+sizeof value<=Capacity,"Native Vulkan state key capacity exceeded");
    std::memcpy(key.data.data()+key.size,&value,sizeof value);key.size+=sizeof value;
}
}

struct NvkImage {
    VkImage image{};VkDeviceMemory memory{};VkImageView view{};
    VkFormat format{};unsigned width{},height{},layers{},depth{};bool volume{};
    VkDeviceSize allocation_bytes{};
    std::list<ImagePage>::iterator page{};
    unsigned page_bit{};
    uint64_t last_use{},window_read{},view_generation{};
    VkImageLayout layout{VK_IMAGE_LAYOUT_UNDEFINED};
};
// The cached allocation retains its layout and can still be in flight.
static NvkImage *idle_depth{};
constexpr VkDeviceSize idle_depth_budget=16*1024*1024;
struct NvkShader {
    VkShaderModule module{};VkShaderStageFlagBits stage{};std::string entry;
    std::vector<uint32_t> code;
    std::vector<std::pair<unsigned,unsigned>> inputs;
    std::array<VkVertexInputAttributeDescription,16> packed_attributes;
    uint32_t packed_input_mask{};
    unsigned texture_slots{};
    bool packed_attributes_valid{},uses_system_inputs{};
    // The split view uses the same reflected slots as the base layout.
    std::array<VkVertexInputAttributeDescription,16> split_attributes;
    uint32_t split_streams{};
    bool prepared{};
    ShaderDigest cache_key{};
};
namespace {
std::vector<NvkShader> prepared_shaders;
NvkShader *lookup_prepared_shader(const ShaderDigest &key,const char *entry,VkShaderStageFlagBits stage) {
    const auto shader=std::find_if(prepared_shaders.begin(),prepared_shaders.end(),[&](const auto &existing) {
        return existing.cache_key==key && existing.stage==stage && existing.entry==entry;
    });
    return shader==prepared_shaders.end()?nullptr:&*shader;
}
NvkShader *lookup_prepared_shader(const std::vector<uint32_t> &code,const char *entry,VkShaderStageFlagBits stage) {
    const auto shader=std::find_if(prepared_shaders.begin(),prepared_shaders.end(),[&](const auto &existing) {
        return existing.stage==stage && existing.entry==entry && existing.code==code;
    });
    return shader==prepared_shaders.end()?nullptr:&*shader;
}
}
namespace { struct OcclusionPool; }
struct NvkQuery {
    OcclusionPool *pool{};
    uint64_t serial{};
    uint32_t index{};
    bool reset_recorded{};
    NvkQuery *next_free{};
};

namespace {
constexpr uint32_t occlusion_queries_per_pool=64;
struct OcclusionPool {
    VkQueryPool handle{};
    std::array<NvkQuery,occlusion_queries_per_pool> queries{};
};
std::list<OcclusionPool> occlusion_pools;
NvkQuery *free_occlusion_query{};

void add_occlusion_pool() {
    auto &pool=occlusion_pools.emplace_back();
    VkQueryPoolCreateInfo info{VK_STRUCTURE_TYPE_QUERY_POOL_CREATE_INFO};
    info.queryType=VK_QUERY_TYPE_OCCLUSION;
    info.queryCount=occlusion_queries_per_pool;
    VkResult result=vkCreateQueryPool(context.device,&info,nullptr,&pool.handle);
    if(result!=VK_SUCCESS) {
        occlusion_pools.pop_back();
        check(result,"vkCreateQueryPool");
    }
    for(uint32_t i=occlusion_queries_per_pool;i>0;--i) {
        auto &slot=pool.queries[i-1];
        slot.pool=&pool;
        slot.index=i-1;
        slot.next_free=free_occlusion_query;
        free_occlusion_query=&slot;
    }
}

void prepare_occlusion_query(Chunk &chunk,NvkQuery &query) {
    if(query.reset_recorded)return;
    auto &pool=*query.pool;
    const auto needs_reset=[](const NvkQuery &slot) {
        return !slot.serial && !slot.reset_recorded;
    };
    uint32_t first=query.index,last=query.index+1;
    while(first && needs_reset(pool.queries[first-1]))--first;
    while(last<occlusion_queries_per_pool && needs_reset(pool.queries[last]))++last;
    end_rendering();
    vkCmdResetQueryPool(chunk.commands,pool.handle,first,last-first);
    /* All recordings submit in order on one queue. A reset orders later
     * commands referencing its slots, also across submissions. */
    for(uint32_t i=first;i<last;++i)pool.queries[i].reset_recorded=true;
}
void transition(NvkImage *image,VkImageLayout layout) {
    require(image!=nullptr,"Missing Vulkan image");
    if(image->layout==layout && (layout==VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL || layout==VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL)) {
        if(!context.recording)begin();
    } else {
        barrier(image->image,image->layout,layout,aspects(image->format),image->layers);
        image->layout=layout;
    }
    // Layout reuse can still reference the image in a new command buffer.
    image->last_use=context.submitted+1;
}
void image_destroy(NvkImage *image) {
    if(!image)return;
    auto &window=context.window_commands;
    wait_timeline(window.timeline,image->window_read,window.submitted,window.completed);
    if(image->view)vkDestroyImageView(context.device,image->view,nullptr);
    if(image->image)vkDestroyImage(context.device,image->image,nullptr);
    if(image->page_bit) {
        auto page=image->page;
        page->used&=~image->page_bit;
        if(!page->used) {
            vkFreeMemory(context.device,page->memory,nullptr);
            context.image_pages.erase(page);
        }
    } else if(image->memory)vkFreeMemory(context.device,image->memory,nullptr);
    delete image;
}
void bind_image_memory(NvkImage *image) {
    VkImageMemoryRequirementsInfo2 info{VK_STRUCTURE_TYPE_IMAGE_MEMORY_REQUIREMENTS_INFO_2};
    info.image=image->image;
    VkMemoryDedicatedRequirements dedicated{VK_STRUCTURE_TYPE_MEMORY_DEDICATED_REQUIREMENTS};
    VkMemoryRequirements2 requirements{VK_STRUCTURE_TYPE_MEMORY_REQUIREMENTS_2};
    requirements.pNext=&dedicated;
    vkGetImageMemoryRequirements2(context.device,&info,&requirements);
    const auto &req=requirements.memoryRequirements;
    image->allocation_bytes=req.size;
    VkMemoryAllocateInfo alloc{VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO};
    alloc.memoryTypeIndex=memory_type(req.memoryTypeBits,VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    const bool single=dedicated.requiresDedicatedAllocation || dedicated.prefersDedicatedAllocation;
    VkDeviceSize offset=0;
    // Only optimal 2D color images share a page. A slot is an entire aligned
    // allocation, independent of the image layout and texture cache identity.
    if(!single && image->format==VK_FORMAT_B8G8R8A8_UNORM && image->layers==1 && !image->volume &&
       req.size>=4096 && req.size<=65536 && !(req.size&(req.size-1)) && req.size%req.alignment==0) {
        auto &pages=context.image_pages;
        auto page=std::find_if(pages.begin(),pages.end(),[&](const ImagePage &p) {
            return p.used!=(1u<<ImagePage::slots)-1 && p.stride==req.size && p.type==alloc.memoryTypeIndex;
        });
        if(page==pages.end()) {
            page=pages.emplace(pages.begin());
            page->stride=req.size;
            page->type=alloc.memoryTypeIndex;
            alloc.allocationSize=req.size*ImagePage::slots;
            const auto result=vkAllocateMemory(context.device,&alloc,nullptr,&page->memory);
            if(result!=VK_SUCCESS) {
                pages.erase(page);
                check(result,"vkAllocateMemory for small images");
            }
        }
        unsigned index=0;
        while(page->used&(1u<<index))++index;
        image->page=page;
        image->page_bit=1u<<index;
        page->used|=image->page_bit;
        image->memory=page->memory;
        offset=req.size*index;
    } else {
        VkMemoryDedicatedAllocateInfo owner{VK_STRUCTURE_TYPE_MEMORY_DEDICATED_ALLOCATE_INFO};
        owner.image=image->image;
        if(single)alloc.pNext=&owner;
        alloc.allocationSize=req.size;
        VkDeviceMemory memory{};
        CHECK(vkAllocateMemory(context.device,&alloc,nullptr,&memory));
        image->memory=memory;
    }
    CHECK(vkBindImageMemory(context.device,image->image,image->memory,offset));
}
NvkImage *image_create(unsigned width,unsigned height,unsigned layers,unsigned depth,VkFormat format,bool cube,bool volume) {
    require(width && height && depth && (cube?layers==6:layers==1) && (volume?!cube && layers==1:depth==1),"Invalid Vulkan image dimensions");
    require(!volume || aspects(format)==VK_IMAGE_ASPECT_COLOR_BIT,"Volume image must be a color texture");
    auto *image=new NvkImage{};image->width=width;image->height=height;image->layers=layers;image->depth=depth;image->volume=volume;image->format=format;
    try {
        VkFormatProperties properties;vkGetPhysicalDeviceFormatProperties(context.physical,format,&properties);
        VkFormatFeatureFlags required=aspects(format)==VK_IMAGE_ASPECT_COLOR_BIT?VK_FORMAT_FEATURE_SAMPLED_IMAGE_BIT|(volume?0:VK_FORMAT_FEATURE_COLOR_ATTACHMENT_BIT):VK_FORMAT_FEATURE_DEPTH_STENCIL_ATTACHMENT_BIT;
        require((properties.optimalTilingFeatures&required)==required,"Unsupported Vulkan image format");
        VkImageCreateInfo info{VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO};
        info.flags=cube?VK_IMAGE_CREATE_CUBE_COMPATIBLE_BIT:0;info.imageType=volume?VK_IMAGE_TYPE_3D:VK_IMAGE_TYPE_2D;
        info.format=format;info.extent={width,height,depth};info.mipLevels=1;info.arrayLayers=layers;
        info.samples=VK_SAMPLE_COUNT_1_BIT;info.tiling=VK_IMAGE_TILING_OPTIMAL;
        info.usage=VK_IMAGE_USAGE_TRANSFER_SRC_BIT|VK_IMAGE_USAGE_TRANSFER_DST_BIT;
        if(aspects(format)==VK_IMAGE_ASPECT_COLOR_BIT)info.usage|=VK_IMAGE_USAGE_SAMPLED_BIT|(volume?0:VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT);
        else info.usage|=VK_IMAGE_USAGE_DEPTH_STENCIL_ATTACHMENT_BIT;
        CHECK(vkCreateImage(context.device,&info,nullptr,&image->image));
        bind_image_memory(image);
        VkImageViewCreateInfo view{VK_STRUCTURE_TYPE_IMAGE_VIEW_CREATE_INFO};view.image=image->image;view.format=format;
        view.viewType=volume?VK_IMAGE_VIEW_TYPE_3D:cube?VK_IMAGE_VIEW_TYPE_CUBE:VK_IMAGE_VIEW_TYPE_2D;
        view.subresourceRange={aspects(format),0,1,0,layers};
        CHECK(vkCreateImageView(context.device,&view,nullptr,&image->view));
        // A driver can recycle a view handle while other descriptor sets in the pool are still useful.
        image->view_generation=++context.generation;
        return image;
    } catch(...) {image_destroy(image);throw;}
}
void window_commands_destroy(WindowCommands &window) {
    for(auto &frame:window.frames)if(frame.acquired)vkDestroySemaphore(context.device,frame.acquired,nullptr);
    if(window.timeline)vkDestroySemaphore(context.device,window.timeline,nullptr);
    if(window.pool)vkDestroyCommandPool(context.device,window.pool,nullptr);
    window={};
}
void window_commands_create(WindowCommands &window) {
    if(window.pool)return;
    try {
        VkCommandPoolCreateInfo pool{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
        pool.queueFamilyIndex=context.family;pool.flags=VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
        CHECK(vkCreateCommandPool(context.device,&pool,nullptr,&window.pool));
        VkSemaphoreTypeCreateInfo type{VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO};
        type.semaphoreType=VK_SEMAPHORE_TYPE_TIMELINE;
        VkSemaphoreCreateInfo semaphore{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
        semaphore.pNext=&type;
        CHECK(vkCreateSemaphore(context.device,&semaphore,nullptr,&window.timeline));
        semaphore.pNext=nullptr;
        std::array<VkCommandBuffer,window_frame_count> buffers;
        VkCommandBufferAllocateInfo alloc{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
        alloc.commandPool=window.pool;alloc.level=VK_COMMAND_BUFFER_LEVEL_PRIMARY;
        alloc.commandBufferCount=static_cast<uint32_t>(buffers.size());
        CHECK(vkAllocateCommandBuffers(context.device,&alloc,buffers.data()));
        for(unsigned i=0;i<buffers.size();i++) {
            auto &frame=window.frames[i];frame.commands=buffers[i];
            CHECK(vkCreateSemaphore(context.device,&semaphore,nullptr,&frame.acquired));
        }
    } catch(...) {
        window_commands_destroy(window);
        throw;
    }
}
bool window_slot_ready(WindowCommands &window,const WindowFrame &frame) {
    if(frame.serial<=window.completed)return true;
    CHECK(vkGetSemaphoreCounterValue(context.device,window.timeline,&window.completed));
    return frame.serial<=window.completed;
}
void window_close() {
    if(context.swapchain) {
        QueueGuard guard;
        CHECK(vkQueueWaitIdle(context.queue));
        context.window_commands.completed=context.window_commands.submitted;
    }
    for(auto s:context.ready)vkDestroySemaphore(context.device,s,nullptr);
    context.ready.clear();context.swap_images.clear();context.presented.clear();
    if(context.swapchain)vkDestroySwapchainKHR(context.device,context.swapchain,nullptr);
    if(context.surface)vkDestroySurfaceKHR(context.instance,context.surface,nullptr);
    context.swapchain={};context.surface={};context.window={};context.window_width=context.window_height=0;
    context.swap_extent={};
}
}

#define NVK_BEGIN try {
#define NVK_END(value) } catch(const std::exception &e) {error=e.what();return value;}

const char *nvk_error(void) { return error.c_str(); }
static void prepare_dxt() {
    static constexpr char vertex_source[]=
        "float4 main(uint id : SV_VertexID) : SV_Position {"
        "return float4(id==1?3:-1,id==2?3:-1,0,1);}";
    static constexpr char pixel_source[]=R"NINEDXT(
struct DecodeParameters {
    uint columns;
};
[[vk::push_constant]] ConstantBuffer<DecodeParameters> params;
[[vk::binding(0,0)]] StructuredBuffer<uint> blocks;
[[vk::constant_id(0)]] const uint words_per_block = 2;

uint d3d8_dxt_rgb565(uint rgb)
{
    uint r = (rgb >> 11) & 0x1Fu;
    uint g = (rgb >> 5) & 0x3Fu;
    uint blue = rgb & 0x1Fu;
    return (((r * 1053u) >> 7) << 16)
         | ((((g * 259u) + 3u) >> 6) << 8)
         | ((blue * 1053u) >> 7);
}


uint dxt5_alpha(uint word, uint texel)
{
    const uint low = blocks[word];
    const uint high = blocks[word + 1];
    // The sixth selector crosses the two 32-bit words.
    const uint shift = 16 + 3 * texel;
    const uint bits = shift == 31 ? ((high << 1) | (low >> 31))
                    : (shift < 32 ? low : high) >> (shift & 31);
    const uint selector = bits & 7;
    const uint a0 = low & 255, a1 = (low >> 8) & 255;
    if(selector < 2)
        return selector ? a1 : a0;
    const uint weight = selector - 1;
    if(a0 > a1)
        return ((7 - weight) * a0 + weight * a1) / 7;
    if(selector < 6)
        return ((5 - weight) * a0 + weight * a1) / 5;
    return selector == 6 ? 0 : 255;
}

float4 main(float4 position : SV_Position) : SV_Target
{
    const uint x = uint(position.x), y = uint(position.y);
    const uint texel = (y & 3) * 4 + (x & 3);
    const uint word = words_per_block * ((y / 4) * params.columns + x / 4);
    const bool dxt5 = words_per_block == 4;
    const uint color_word = word + (dxt5 ? 2 : 0);
    const uint packed = blocks[color_word];
    const uint start = packed & 65535;
    const uint end = packed >> 16;
    const uint selector = (blocks[color_word + 1] >> (texel * 2)) & 3;
    const uint alpha = dxt5 ? dxt5_alpha(word, texel) << 24 : 0xff000000u;
    uint pixel = 0;
    if(selector < 2) {
        pixel = alpha | d3d8_dxt_rgb565(selector ? end : start);
    } else if(dxt5 || start > end) {
        const uint a = d3d8_dxt_rgb565(selector==2 ? start : end);
        const uint b = d3d8_dxt_rgb565(selector==2 ? end : start);
        pixel = alpha;
        [unroll] for(uint i=0; i<3; i++) {
            const uint sh = i * 8, m0 = (a >> sh) & 255, m1 = (b >> sh) & 255;
            pixel |= (((2 * m0 + m1) * 683u) >> 11) << sh;
        }
    } else if(selector==2) {
        const uint a = d3d8_dxt_rgb565(start), b = d3d8_dxt_rgb565(end);
        pixel = alpha | ((a & b) + (((a ^ b) & 0xfefefefeu) >> 1));
    }
    return float4((pixel >> 16) & 255, (pixel >> 8) & 255,
                  pixel & 255, pixel >> 24) * (1.0 / 255.0);
}

)NINEDXT";
    context.dxt_vertex=nvk_shader_create(vertex_source,"main",VK_SHADER_STAGE_VERTEX_BIT);
    require(context.dxt_vertex!=nullptr,error.c_str());
    context.dxt_pixel=nvk_shader_create(pixel_source,"main",VK_SHADER_STAGE_FRAGMENT_BIT);
    require(context.dxt_pixel!=nullptr,error.c_str());

    const VkDescriptorSetLayoutBinding input{0,VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,1,
                                            VK_SHADER_STAGE_FRAGMENT_BIT,nullptr};
    VkDescriptorSetLayoutCreateInfo descriptors{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    descriptors.bindingCount=1;descriptors.pBindings=&input;
    CHECK(vkCreateDescriptorSetLayout(context.device,&descriptors,nullptr,&context.dxt_descriptors));
    const VkPushConstantRange push{VK_SHADER_STAGE_FRAGMENT_BIT,0,sizeof(uint32_t)};
    VkPipelineLayoutCreateInfo layout{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};
    layout.setLayoutCount=1;layout.pSetLayouts=&context.dxt_descriptors;
    layout.pushConstantRangeCount=1;layout.pPushConstantRanges=&push;
    CHECK(vkCreatePipelineLayout(context.device,&layout,nullptr,&context.dxt_layout));

    VkPipelineShaderStageCreateInfo stages[]={
        {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,nullptr,0,VK_SHADER_STAGE_VERTEX_BIT,context.dxt_vertex->module,"main"},
        {VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO,nullptr,0,VK_SHADER_STAGE_FRAGMENT_BIT,context.dxt_pixel->module,"main"}
    };
    const VkPipelineVertexInputStateCreateInfo vertices{VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
    VkPipelineInputAssemblyStateCreateInfo assembly{VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO};
    assembly.topology=VK_PRIMITIVE_TOPOLOGY_TRIANGLE_LIST;
    VkPipelineViewportStateCreateInfo viewport{VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO};
    viewport.viewportCount=viewport.scissorCount=1;
    VkPipelineRasterizationStateCreateInfo raster{VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO};
    raster.polygonMode=VK_POLYGON_MODE_FILL;raster.lineWidth=1;
    VkPipelineMultisampleStateCreateInfo samples{VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO};
    samples.rasterizationSamples=VK_SAMPLE_COUNT_1_BIT;
    VkPipelineColorBlendAttachmentState color{};
    color.colorWriteMask=VK_COLOR_COMPONENT_R_BIT|VK_COLOR_COMPONENT_G_BIT|VK_COLOR_COMPONENT_B_BIT|VK_COLOR_COMPONENT_A_BIT;
    VkPipelineColorBlendStateCreateInfo blend{VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO};
    blend.attachmentCount=1;blend.pAttachments=&color;
    const VkDynamicState dynamic_states[]={VK_DYNAMIC_STATE_VIEWPORT,VK_DYNAMIC_STATE_SCISSOR};
    VkPipelineDynamicStateCreateInfo dynamic{VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO};
    dynamic.dynamicStateCount=2;dynamic.pDynamicStates=dynamic_states;
    const VkFormat format=VK_FORMAT_B8G8R8A8_UNORM;
    VkPipelineRenderingCreateInfo rendering{VK_STRUCTURE_TYPE_PIPELINE_RENDERING_CREATE_INFO};
    rendering.colorAttachmentCount=1;rendering.pColorAttachmentFormats=&format;
    VkGraphicsPipelineCreateInfo pipeline{VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO};
    pipeline.pNext=&rendering;pipeline.stageCount=2;pipeline.pStages=stages;
    pipeline.pVertexInputState=&vertices;pipeline.pInputAssemblyState=&assembly;
    pipeline.pViewportState=&viewport;pipeline.pRasterizationState=&raster;
    pipeline.pMultisampleState=&samples;pipeline.pColorBlendState=&blend;
    pipeline.pDynamicState=&dynamic;pipeline.layout=context.dxt_layout;
    PipelineCacheGuard cache;
    const VkSpecializationMapEntry block_size{0,0,sizeof(uint32_t)};
    uint32_t words=2;
    const VkSpecializationInfo specialization{1,&block_size,sizeof words,&words};
    stages[1].pSpecializationInfo=&specialization;
    for(auto &decode_pipeline:context.dxt_pipelines) {
        CHECK(vkCreateGraphicsPipelines(context.device,context.pipeline_cache,1,&pipeline,nullptr,&decode_pipeline));
        words+=2;
    }
    pipeline_cache_dirty=true;
}

int nvk_initialize(const wchar_t *compiler_path) {
    NVK_BEGIN
    timing_enabled=std::getenv("RECOMP_GPU_TIMING")!=nullptr;
    load_timing_enabled=std::getenv("RECOMP_LOAD_TIMING")!=nullptr;
    require(!context.instance,"Vulkan device already initialized");
    context.loader=LoadLibraryExW(L"vulkan-1.dll",nullptr,LOAD_LIBRARY_SEARCH_SYSTEM32);
    require(context.loader!=nullptr,"Cannot load the system Vulkan loader");
    auto get=reinterpret_cast<PFN_vkGetInstanceProcAddr>(GetProcAddress(context.loader,"vkGetInstanceProcAddr"));
    require(get!=nullptr,"Missing vkGetInstanceProcAddr");
    auto create=reinterpret_cast<PFN_vkCreateInstance>(get({}, "vkCreateInstance"));
    require(create!=nullptr,"Missing vkCreateInstance");
    const char *extensions[]={"VK_KHR_surface","VK_KHR_win32_surface"};
    VkApplicationInfo app{VK_STRUCTURE_TYPE_APPLICATION_INFO};app.pApplicationName="SMT NINE";app.apiVersion=VK_API_VERSION_1_3;
    VkInstanceCreateInfo instance{VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO};
    instance.pApplicationInfo=&app;instance.enabledExtensionCount=2;instance.ppEnabledExtensionNames=extensions;
    CHECK(create(&instance,nullptr,&context.instance));
#define LOAD_INSTANCE(name) vk##name=reinterpret_cast<PFN_vk##name>(get(context.instance,"vk" #name));require(vk##name!=nullptr,"Missing vk" #name);
    NVK_INSTANCE_FUNCTIONS(LOAD_INSTANCE)
#undef LOAD_INSTANCE
    unsigned count=0;CHECK(vkEnumeratePhysicalDevices(context.instance,&count,nullptr));
    std::vector<VkPhysicalDevice> devices(count);CHECK(vkEnumeratePhysicalDevices(context.instance,&count,devices.data()));
    unsigned best=0;
    for(auto device:devices) {
        VkPhysicalDeviceProperties props;vkGetPhysicalDeviceProperties(device,&props);
        if(props.apiVersion<VK_API_VERSION_1_3 || props.deviceType==VK_PHYSICAL_DEVICE_TYPE_CPU)continue;
        VkPhysicalDeviceVulkan13Features f13{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES};
        VkPhysicalDeviceVulkan12Features f12{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES};f12.pNext=&f13;
        VkPhysicalDeviceFeatures2 features{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2};features.pNext=&f12;
        vkGetPhysicalDeviceFeatures2(device,&features);
        if(!features.features.geometryShader || !features.features.occlusionQueryPrecise ||
           !f12.timelineSemaphore || !f12.samplerMirrorClampToEdge || !f13.dynamicRendering)continue;
        unsigned families=0;vkGetPhysicalDeviceQueueFamilyProperties(device,&families,nullptr);
        std::vector<VkQueueFamilyProperties> queues(families);vkGetPhysicalDeviceQueueFamilyProperties(device,&families,queues.data());
        unsigned score=props.deviceType==VK_PHYSICAL_DEVICE_TYPE_DISCRETE_GPU?2:1;
        for(unsigned i=0;i<families;i++)if((queues[i].queueFlags&VK_QUEUE_GRAPHICS_BIT) && score>best) {
            best=score;context.physical=device;context.family=i;context.properties=props;
            context.fill_mode_non_solid=features.features.fillModeNonSolid;
            context.logic_op=features.features.logicOp;break;
        }
    }
    require(context.physical!=VkPhysicalDevice{},"No Vulkan 1.3 graphics device with geometry shaders, timelines and dynamic rendering");
    context.packed28_vertex_input=true;
    const VkFormat packed28_formats[]={VK_FORMAT_R32G32B32A32_SFLOAT,
        VK_FORMAT_B8G8R8A8_UNORM,VK_FORMAT_R32G32_SFLOAT};
    for(VkFormat format:packed28_formats) {
        VkFormatProperties properties;vkGetPhysicalDeviceFormatProperties(context.physical,format,&properties);
        context.packed28_vertex_input&=(properties.bufferFeatures&VK_FORMAT_FEATURE_VERTEX_BUFFER_BIT)!=0;
    }
    vkGetPhysicalDeviceMemoryProperties(context.physical,&context.memory);
    float priority=1;
    VkDeviceQueueCreateInfo queue{VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO};
    queue.queueFamilyIndex=context.family;queue.queueCount=1;queue.pQueuePriorities=&priority;
    VkPhysicalDeviceVulkan13Features f13{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES};f13.dynamicRendering=VK_TRUE;
    VkPhysicalDeviceVulkan12Features f12{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES};f12.pNext=&f13;f12.timelineSemaphore=f12.samplerMirrorClampToEdge=VK_TRUE;
    VkPhysicalDeviceFeatures features{};features.geometryShader=features.occlusionQueryPrecise=VK_TRUE;
    features.fillModeNonSolid=context.fill_mode_non_solid;features.logicOp=context.logic_op;
    unsigned extension_count=0;
    CHECK(vkEnumerateDeviceExtensionProperties(context.physical,nullptr,&extension_count,nullptr));
    std::vector<VkExtensionProperties> available_extensions(extension_count);
    CHECK(vkEnumerateDeviceExtensionProperties(context.physical,nullptr,&extension_count,available_extensions.data()));
    bool border_extension=false;
    for(const auto &extension:available_extensions)
        if(!std::strcmp(extension.extensionName,VK_EXT_CUSTOM_BORDER_COLOR_EXTENSION_NAME))border_extension=true;
    VkPhysicalDeviceCustomBorderColorFeaturesEXT border_features{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_CUSTOM_BORDER_COLOR_FEATURES_EXT};
    if(border_extension) {
        VkPhysicalDeviceFeatures2 supported{VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_FEATURES_2};supported.pNext=&border_features;
        vkGetPhysicalDeviceFeatures2(context.physical,&supported);
        context.custom_border_colors=border_features.customBorderColors;
    }
    border_features.customBorderColorWithoutFormat=VK_FALSE;
    if(context.custom_border_colors)f13.pNext=&border_features;
    const char *device_extensions[]={"VK_KHR_swapchain",VK_EXT_CUSTOM_BORDER_COLOR_EXTENSION_NAME};
    VkDeviceCreateInfo info{VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO};info.pNext=&f12;info.queueCreateInfoCount=1;info.pQueueCreateInfos=&queue;
    info.pEnabledFeatures=&features;info.enabledExtensionCount=context.custom_border_colors?2:1;info.ppEnabledExtensionNames=device_extensions;
    CHECK(vkCreateDevice(context.physical,&info,nullptr,&context.device));
#define LOAD_DEVICE(name) vk##name=reinterpret_cast<PFN_vk##name>(vkGetDeviceProcAddr(context.device,"vk" #name));require(vk##name!=nullptr,"Missing vk" #name);
    NVK_DEVICE_FUNCTIONS(LOAD_DEVICE)
#undef LOAD_DEVICE
    vkGetDeviceQueue(context.device,context.family,0,&context.queue);
    VkCommandPoolCreateInfo pool{VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO};
    pool.queueFamilyIndex=context.family;pool.flags=VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT;
    CHECK(vkCreateCommandPool(context.device,&pool,nullptr,&context.pool));
    VkSemaphoreTypeCreateInfo type{VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO};type.semaphoreType=VK_SEMAPHORE_TYPE_TIMELINE;
    VkSemaphoreCreateInfo semaphore{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};semaphore.pNext=&type;
    CHECK(vkCreateSemaphore(context.device,&semaphore,nullptr,&context.timeline));semaphore.pNext=nullptr;
    std::array<VkDescriptorSetLayoutBinding,20> bindings{};unsigned binding_count=0;
    for(unsigned binding:uniform_bindings)
        bindings[binding_count++]={binding,VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC,1,VK_SHADER_STAGE_ALL_GRAPHICS,nullptr};
    for(unsigned i=0;i<4;i++)bindings[binding_count++]={24+i,VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE,1,VK_SHADER_STAGE_FRAGMENT_BIT,nullptr};
    for(unsigned i=0;i<4;i++)bindings[binding_count++]={28+i,VK_DESCRIPTOR_TYPE_SAMPLER,1,VK_SHADER_STAGE_FRAGMENT_BIT,nullptr};
    VkDescriptorSetLayoutCreateInfo layout{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO};
    layout.bindingCount=binding_count;layout.pBindings=bindings.data();
    CHECK(vkCreateDescriptorSetLayout(context.device,&layout,nullptr,&context.descriptor_layout));
    VkPipelineLayoutCreateInfo pl{VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO};pl.setLayoutCount=1;pl.pSetLayouts=&context.descriptor_layout;
    CHECK(vkCreatePipelineLayout(context.device,&pl,nullptr,&context.pipeline_layout));
    ShaderDigest cache_digest;
    bool restored_cache;
    {
        PipelineCacheGuard guard;
        auto bytes=pipeline_cache_input(&cache_digest);
        restored_cache=!bytes.empty();
        VkPipelineCacheCreateInfo cache{VK_STRUCTURE_TYPE_PIPELINE_CACHE_CREATE_INFO};
        cache.initialDataSize=bytes.size();cache.pInitialData=bytes.data();
        CHECK(vkCreatePipelineCache(context.device,&cache,nullptr,&context.pipeline_cache));
        pipeline_cache_dirty=false;
        pipeline_seed_ready=false;
    }
    VkDescriptorPoolSize sizes[]={{VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC,2048*8},{VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE,2048*4},{VK_DESCRIPTOR_TYPE_SAMPLER,2048*4},{VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,2048}};
    for(auto &chunk:context.chunks) {
        VkCommandBufferAllocateInfo alloc{VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO};
        alloc.commandPool=context.pool;alloc.level=VK_COMMAND_BUFFER_LEVEL_PRIMARY;alloc.commandBufferCount=1;
        CHECK(vkAllocateCommandBuffers(context.device,&alloc,&chunk.commands));
        VkDescriptorPoolCreateInfo dp{VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO};dp.maxSets=2048;dp.poolSizeCount=static_cast<uint32_t>(std::size(sizes));dp.pPoolSizes=sizes;
        CHECK(vkCreateDescriptorPool(context.device,&dp,nullptr,&chunk.descriptors));
        chunk.upload=buffer_create(upload_size,VK_BUFFER_USAGE_VERTEX_BUFFER_BIT|VK_BUFFER_USAGE_INDEX_BUFFER_BIT|VK_BUFFER_USAGE_TRANSFER_SRC_BIT|VK_BUFFER_USAGE_STORAGE_BUFFER_BIT);
        chunk.uniform_upload=buffer_create(uniform_upload_size,VK_BUFFER_USAGE_UNIFORM_BUFFER_BIT);
    }
    CacheFile compiler_file{CreateFileW(compiler_path,GENERIC_READ,FILE_SHARE_READ,nullptr,
                                        OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr)};
    context.compiler_module=LoadLibraryExW(compiler_path,nullptr,LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR|LOAD_LIBRARY_SEARCH_DEFAULT_DIRS);
    require(context.compiler_module!=nullptr,"Cannot load the Vulkan SPIR-V compiler");
    auto factory=reinterpret_cast<DxcCreateInstanceProc>(GetProcAddress(context.compiler_module,"DxcCreateInstance"));
    require(factory!=nullptr,"Missing DxcCreateInstance");
    require(SUCCEEDED(factory(CLSID_DxcCompiler,IID_PPV_ARGS(&context.compiler))),"Cannot create SPIR-V compiler");
    initialize_shader_cache(compiler_file.handle);
    load_bundled_shaders();
    prepare_pipeline_seed(restored_cache?&cache_digest:nullptr);
    prepare_dxt();
    std::fprintf(stderr,"[GPU Vulkan native] %s; Vulkan %u.%u; direct Vulkan queue/resources, no D3D device\n",
        context.properties.deviceName,VK_API_VERSION_MAJOR(context.properties.apiVersion),VK_API_VERSION_MINOR(context.properties.apiVersion));
    return 1;
    NVK_END(0)
}

uint64_t nvk_submit(void) {NVK_BEGIN return submit(true);NVK_END(0)}
uint64_t nvk_fence(void) {return context.submitted+(context.recording?1:0);}
int nvk_wait(uint64_t serial) {NVK_BEGIN wait_recorded_serial(serial);return 1;NVK_END(0)}
// A timeline poll can run repeatedly while the game waits for one fence.
static __declspec(noinline) bool submit_for_completion(uint64_t serial) {
    NVK_BEGIN
    if(serial>context.submitted)submit();
    else flush_frame();
    return true;
    NVK_END(false)
}
static __declspec(noinline) int completion_poll_failure(VkResult result) {
    NVK_BEGIN
    check(result,"vkGetSemaphoreCounterValue(context.device,context.timeline,&done)");
    NVK_END(-1)
    return -1;
}
int nvk_completed(uint64_t serial,int submit_pending) {
    if(serial<=context.completed)return 1;
    if(serial>context.submitted || (serial==context.submitted && context.pending_frame)) {
        if(!submit_pending)return 0;
        if(!submit_for_completion(serial))return -1;
    }
    uint64_t done;
    const VkResult result=vkGetSemaphoreCounterValue(context.device,context.timeline,&done);
    if(result!=VK_SUCCESS)return completion_poll_failure(result);
    context.completed=done;return done>=serial?1:0;
}
NvkImage *nvk_image_create(unsigned w,unsigned h,unsigned layers,VkFormat format,int cube) {
    NVK_BEGIN return image_create(w,h,layers,1,format,cube!=0,false);NVK_END(nullptr)
}
NvkImage *nvk_image_create_volume(unsigned w,unsigned h,unsigned depth,VkFormat format) {
    NVK_BEGIN return image_create(w,h,1,depth,format,false,true);NVK_END(nullptr)
}
VkFormat nvk_image_format(const NvkImage *image) {
    return image->format;
}
void nvk_image_destroy(NvkImage *image) {
    try {
        if(image) {
            wait_recorded_serial(image->last_use);
            image_destroy(image);
        }
    } catch(const std::exception &e) {error=e.what();}
}
NvkImage *nvk_depth_image_replace(NvkImage *previous,unsigned width,unsigned height) {
    NVK_BEGIN
    require(width && height,"Invalid Vulkan image dimensions");
    const bool reuse_idle=idle_depth && idle_depth->width==width && idle_depth->height==height;
    const bool keep_previous=previous && previous->format==VK_FORMAT_D32_SFLOAT_S8_UINT &&
        previous->layers==1 && !previous->volume && previous->allocation_bytes<=idle_depth_budget;
    const uint64_t release_idle=idle_depth && !reuse_idle?idle_depth->last_use:0;
    const uint64_t release_previous=previous && !keep_previous?previous->last_use:0;
    wait_recorded_serial(std::max(release_idle,release_previous));
    NvkImage *replacement=reuse_idle?idle_depth:nullptr;
    if(!reuse_idle)image_destroy(idle_depth);
    if(!keep_previous)image_destroy(previous);
    // Reused images are initialized by the caller, in order on the same
    // queue. Keep their real layout for the next transition.
    idle_depth=keep_previous?previous:nullptr;
    return replacement?replacement:image_create(width,height,1,1,VK_FORMAT_D32_SFLOAT_S8_UINT,false,false);
    NVK_END(nullptr)
}

template<class Write>
static void upload_image(NvkImage *image,Write write,unsigned bytes_per_texel=4,VkImageAspectFlags aspect=VK_IMAGE_ASPECT_COLOR_BIT) {
    const size_t row=(size_t)image->width*bytes_per_texel;
    const size_t rows=(size_t)image->height*image->layers*image->depth;
    const size_t bytes=row*rows;
    auto [chunk,storage]=reserve(bytes+3);
    const VkDeviceSize offset=upload_range(storage.upload,storage.used,bytes,4,[&](char *destination) {
        write(destination,row,rows,bytes);
    });
    transition(image,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
    VkBufferImageCopy copy{};copy.bufferOffset=offset;
    copy.imageSubresource={aspect,0,0,image->layers};copy.imageExtent={image->width,image->height,image->depth};
    vkCmdCopyBufferToImage(chunk.commands,storage.upload.buffer,image->image,image->layout,1,&copy);
}
int nvk_image_upload(NvkImage *image,const void *pixels,size_t pitch) {
    NVK_BEGIN
    require(image && pixels && image->format!=VK_FORMAT_D32_SFLOAT_S8_UINT && pitch>=image->width*4,"Invalid Vulkan color upload");
    upload_image(image,[&](char *destination,size_t row,size_t rows,size_t bytes) {
        if(pitch==row)std::memcpy(destination,pixels,bytes);
        else for(size_t y=0;y<rows;y++)
            std::memcpy(destination+y*row,static_cast<const char *>(pixels)+y*pitch,row);
    });
    return 1;
    NVK_END(0)
}
int nvk_image_upload_written(NvkImage *image,NvkTextureWriter write,const void *source) {
    NVK_BEGIN
    require(image && write && image->format!=VK_FORMAT_D32_SFLOAT_S8_UINT,"Invalid Vulkan color upload writer");
    upload_image(image,[&](char *destination,size_t row,size_t,size_t) {
        write(destination,row,source);
    });
    return 1;
    NVK_END(0)
}
// The target is the ordinary sampled BGRA texture with its existing attachment view.
int nvk_image_upload_dxt(NvkImage *image,const void *blocks,size_t size,NvkDxtFormat format) {
    NVK_BEGIN
    require(image && image->format==VK_FORMAT_B8G8R8A8_UNORM && !image->volume &&
            image->layers==1 && blocks && (format==NVK_DXT1 || format==NVK_DXT5),
            "Invalid Vulkan DXT upload");
    const uint32_t columns=(image->width+3)/4;
    const size_t bytes=size_t(columns)*((image->height+3)/4)*(format==NVK_DXT5?16:8);
    const auto &limits=context.properties.limits;
    require(bytes<=size && bytes<=limits.maxStorageBufferRange,"Invalid Vulkan DXT block span");
    const auto alignment=std::max<VkDeviceSize>(4,limits.minStorageBufferOffsetAlignment);
    auto [chunk,storage]=reserve(bytes+alignment-1);
    const auto offset=upload(storage,blocks,bytes,alignment);
    transition(image,VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL);

    VkDescriptorSet set;
    VkDescriptorSetAllocateInfo alloc{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};
    alloc.descriptorPool=chunk.descriptors;alloc.descriptorSetCount=1;
    alloc.pSetLayouts=&context.dxt_descriptors;
    CHECK(vkAllocateDescriptorSets(context.device,&alloc,&set));
    ++chunk.sets;
    const VkDescriptorBufferInfo input{storage.upload.buffer,offset,bytes};
    VkWriteDescriptorSet write{VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET};
    write.dstSet=set;write.descriptorCount=1;
    write.descriptorType=VK_DESCRIPTOR_TYPE_STORAGE_BUFFER;write.pBufferInfo=&input;
    vkUpdateDescriptorSets(context.device,1,&write,0,nullptr);

    VkRenderingAttachmentInfo color{VK_STRUCTURE_TYPE_RENDERING_ATTACHMENT_INFO};
    color.imageView=image->view;color.imageLayout=image->layout;
    color.loadOp=VK_ATTACHMENT_LOAD_OP_DONT_CARE;color.storeOp=VK_ATTACHMENT_STORE_OP_STORE;
    VkRenderingInfo rendering{VK_STRUCTURE_TYPE_RENDERING_INFO};
    rendering.renderArea.extent={image->width,image->height};
    rendering.layerCount=1;rendering.colorAttachmentCount=1;rendering.pColorAttachments=&color;
    const VkViewport viewport{0,float(image->height),float(image->width),-float(image->height),0,1};
    vkCmdBeginRendering(chunk.commands,&rendering);
    vkCmdBindPipeline(chunk.commands,VK_PIPELINE_BIND_POINT_GRAPHICS,context.dxt_pipelines[format]);
    vkCmdSetViewport(chunk.commands,0,1,&viewport);
    vkCmdSetScissor(chunk.commands,0,1,&rendering.renderArea);
    vkCmdBindDescriptorSets(chunk.commands,VK_PIPELINE_BIND_POINT_GRAPHICS,context.dxt_layout,
                            0,1,&set,0,nullptr);
    vkCmdPushConstants(chunk.commands,context.dxt_layout,VK_SHADER_STAGE_FRAGMENT_BIT,0,sizeof columns,&columns);
    vkCmdDraw(chunk.commands,3,1,0,0);
    vkCmdEndRendering(chunk.commands);

    context.bound_pipeline=nullptr;
    context.bound_descriptors=nullptr;
    context.bound_depth_state=UINT32_MAX;
    context.viewport_width=image->width;context.viewport_height=image->height;
    if(timing_enabled && format==NVK_DXT1) {
        ++g_nvk_dxt1_uploads[0];
        g_nvk_dxt1_uploads[1]+=bytes;
        g_nvk_dxt1_uploads[2]+=(size_t)image->width*image->height*4;
        g_nvk_dxt1_uploads[3]+=image->width==1024 && image->height==1024;
        g_nvk_dxt1_uploads[4]+=image->width==256 && image->height==256;
    }
    return 1;
    NVK_END(0)
}

int nvk_depth_stencil_upload_written(NvkImage *image,NvkTextureWriter write,const void *source) {
    NVK_BEGIN
    require(image && write && source && image->format==VK_FORMAT_D32_SFLOAT_S8_UINT &&
        image->layers==1 && image->depth==1 && !image->volume,"Invalid Vulkan stencil upload writer");
    upload_image(image,[&](char *destination,size_t row,size_t,size_t) {
        write(destination,row,source);
    },1,VK_IMAGE_ASPECT_STENCIL_BIT);
    return 1;
    NVK_END(0)
}
int nvk_image_read(NvkImage *image,void *pixels,size_t pitch) {
    return nvk_image_read_rect(image,pixels,pitch,nullptr);
}
int nvk_image_read_rect(NvkImage *image,void *pixels,size_t pitch,const int32_t bounds[4]) {
    const int32_t full[4]={0,0,image?(int32_t)image->width:0,image?(int32_t)image->height:0};
    if(!bounds)bounds=full;
    const NvkImageRead read{image,{bounds[0],bounds[1],bounds[2],bounds[3]},pixels,pitch,nullptr};
    return nvk_images_read(&read,1);
}
int nvk_images_read(const NvkImageRead *reads,unsigned count) {
    NVK_BEGIN
    require(reads && count && count<=NVK_COLOR_READ_COUNT,"Invalid Vulkan color readback count");
    VkBufferImageCopy copies[NVK_COLOR_READ_COUNT];
    size_t bytes=0;
    for(unsigned i=0;i<count;++i) {
        const auto &read=reads[i];
        const NvkImage *image=read.image;
        require(image && read.destination && image->format!=VK_FORMAT_D32_SFLOAT_S8_UINT,
                "Invalid Vulkan color readback");
        const int32_t *bounds=read.bounds;
        require(bounds[0]>=0 && bounds[1]>=0 && bounds[2]>bounds[0] && bounds[3]>bounds[1] &&
                (uint32_t)bounds[2]<=image->width && (uint32_t)bounds[3]<=image->height,
                "Invalid Vulkan color readback bounds");
        auto &copy=copies[i];
        copy={};
        copy.bufferOffset=bytes;
        copy.imageSubresource={VK_IMAGE_ASPECT_COLOR_BIT,0,0,image->layers};
        copy.imageOffset={bounds[0],bounds[1],0};
        copy.imageExtent={(uint32_t)(bounds[2]-bounds[0]),(uint32_t)(bounds[3]-bounds[1]),image->depth};
        const size_t row=(size_t)copy.imageExtent.width*4;
        require(read.publish || read.pitch>=row,"Invalid Vulkan color readback pitch");
        bytes+=row*copy.imageExtent.height*copy.imageExtent.depth*image->layers;
    }
    /* All regions fit the existing synchronous staging buffer; keep the
     * graphics lock until the fence and all guest publications are complete. */
    Buffer &staging=sync_transfer_storage(bytes);
    try {
        for(unsigned i=0;i<count;++i) {
            auto *image=reads[i].image;
            transition(image,VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
            vkCmdCopyImageToBuffer(begin().commands,image->image,image->layout,staging.buffer,1,&copies[i]);
        }
        wait_serial(submit());host_memory(staging,true);
        for(unsigned i=0;i<count;++i) {
            const auto &read=reads[i];
            const auto &copy=copies[i];
            const char *pixels=static_cast<const char *>(staging.mapped)+copy.bufferOffset;
            const size_t row=(size_t)copy.imageExtent.width*4;
            if(read.publish) {
                read.publish(read.destination,pixels,row);
            } else {
                const size_t rows=(size_t)copy.imageExtent.height*copy.imageExtent.depth*copy.imageSubresource.layerCount;
                if(read.pitch==row)std::memcpy(read.destination,pixels,row*rows);
                else for(size_t y=0;y<rows;++y)
                    std::memcpy(static_cast<char *>(read.destination)+read.pitch*y,pixels+row*y,row);
            }
        }
        return 1;
    }catch(...){destroy(staging);throw;}
    NVK_END(0)
}
int nvk_image_clear(NvkImage *image,const float rgba[4]) {
    NVK_BEGIN
    require(image && image->format!=VK_FORMAT_D32_SFLOAT_S8_UINT,"Invalid Vulkan color clear");
    transition(image,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
    VkClearColorValue value;std::memcpy(value.float32,rgba,16);
    VkImageSubresourceRange range{VK_IMAGE_ASPECT_COLOR_BIT,0,1,0,image->layers};
    vkCmdClearColorImage(begin().commands,image->image,image->layout,&value,1,&range);return 1;
    NVK_END(0)
}
static int depth_transfer(NvkImage *image,void *upload,const NvkDepthRead *reads,unsigned count,unsigned read_step) {
    NVK_BEGIN
    require(image && !image->volume && image->format==VK_FORMAT_D32_SFLOAT_S8_UINT && image->layers==1,"Invalid Vulkan depth transfer");
    require(read_step && image->width%read_step==0 && image->height%read_step==0,"Invalid Vulkan depth sampling step");
    const bool writing=upload!=nullptr;
    constexpr VkImageAspectFlags planes[]={VK_IMAGE_ASPECT_DEPTH_BIT,VK_IMAGE_ASPECT_STENCIL_BIT};
    constexpr VkImageAspectFlags both=planes[0]|planes[1];
    if(writing)require(read_step==1,"Invalid Vulkan depth upload step");
    else require(reads && count && count<=NVK_DEPTH_READ_COUNT,"Invalid Vulkan depth region count");

    struct DepthReadOffsets {
        VkDeviceSize plane[2];
        unsigned physical_width;
    } offsets[NVK_DEPTH_READ_COUNT];
    VkBufferImageCopy copies[NVK_DEPTH_READ_COUNT*2];
    VkDeviceSize bytes=0;
    unsigned copy_count=0;
    const unsigned width=image->width/read_step,height=image->height/read_step;
    const NvkDepthRead whole{0,0,width,height,both,nullptr,nullptr};
    for(unsigned i=0;i<(writing?1:count);++i) {
        const auto &read=writing?whole:reads[i];
        require(read.width && read.height && read.x<width && read.y<height &&
                read.width<=width-read.x && read.height<=height-read.y,
                "Invalid Vulkan depth region bounds");
        require(writing || (read.destination && read.publish && read.aspects && !(read.aspects&~both)),
                "Invalid Vulkan depth region publisher");
        const unsigned physical_width=read.width*read_step,physical_height=read.height*read_step;
        offsets[i]={{VK_WHOLE_SIZE,VK_WHOLE_SIZE},physical_width};
        for(unsigned plane=0;plane<2;++plane)if(read.aspects&planes[plane]) {
            auto &copy=copies[copy_count++];
            copy={};
            bytes=(bytes+3)&~VkDeviceSize(3);
            copy.bufferOffset=offsets[i].plane[plane]=bytes;
            copy.imageSubresource={planes[plane],0,0,1};
            copy.imageOffset={int32_t(read.x*read_step),int32_t(read.y*read_step),0};
            copy.imageExtent={physical_width,physical_height,1};
            bytes+=VkDeviceSize(physical_width)*physical_height*(plane?1:4);
        }
    }
    Buffer &staging=sync_transfer_storage(bytes);
    try {
        auto *mapped=static_cast<char *>(staging.mapped);
        if(writing) {
            size_t pixels=(size_t)image->width*image->height;
            auto *input=static_cast<const char *>(upload);
            for(size_t i=0;i<pixels;i++) {
                std::memcpy(mapped+i*4,input+i*8,4);
                mapped[offsets[0].plane[1]+i]=input[i*8+4];
            }
            host_memory(staging,false);
        }
        transition(image,writing?VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL:VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);
        if(writing)vkCmdCopyBufferToImage(begin().commands,staging.buffer,image->image,image->layout,copy_count,copies);
        else vkCmdCopyImageToBuffer(begin().commands,image->image,image->layout,staging.buffer,copy_count,copies);
        wait_serial(submit());
        if(!writing) {
            host_memory(staging,true);
            for(unsigned i=0;i<count;++i) {
                const auto &view=offsets[i];
                const void *depth=view.plane[0]==VK_WHOLE_SIZE?nullptr:mapped+view.plane[0];
                const void *stencil=view.plane[1]==VK_WHOLE_SIZE?nullptr:mapped+view.plane[1];
                reads[i].publish(reads[i].destination,depth,stencil,view.physical_width,read_step);
            }
        }
        return 1;
    }catch(...){destroy(staging);throw;}
    NVK_END(0)
}
struct DepthTuples {
    char *pixels;
    unsigned height;
};
static void publish_depth_tuples(void *destination,const void *depth,const void *stencil,size_t width,unsigned step) {
    auto &view=*static_cast<DepthTuples *>(destination);
    auto *pixels=view.pixels;
    for(unsigned y=0;y<view.height;y+=step)for(size_t x=0;x<width;x+=step,pixels+=8) {
        const size_t i=(size_t)y*width+x;
        std::memcpy(pixels,static_cast<const char *>(depth)+i*4,4);
        std::memset(pixels+4,0,4);
        pixels[4]=static_cast<const char *>(stencil)[i];
    }
}
int nvk_depth_transfer(NvkImage *image,void *pixels,int writing,unsigned read_step) {
    if(!image || !pixels){error="Invalid Vulkan depth transfer";return 0;}
    if(writing)return depth_transfer(image,pixels,nullptr,0,read_step);
    DepthTuples view{static_cast<char *>(pixels),image->height};
    return nvk_depth_read_published(image,&view,read_step,publish_depth_tuples);
}
int nvk_depth_read_regions(NvkImage *image,const NvkDepthRead *reads,unsigned count,unsigned read_step) {
    return depth_transfer(image,nullptr,reads,count,read_step);
}
int nvk_depth_read_published(NvkImage *image,void *destination,unsigned read_step,NvkDepthPublisher publish) {
    if(!image || !read_step){error="Invalid Vulkan depth readback";return 0;}
    const NvkDepthRead read{0,0,image->width/read_step,image->height/read_step,
        VK_IMAGE_ASPECT_DEPTH_BIT|VK_IMAGE_ASPECT_STENCIL_BIT,destination,publish};
    return nvk_depth_read_regions(image,&read,1,read_step);
}
int nvk_depth_clear(NvkImage *image,VkImageAspectFlags mask,float depth,unsigned stencil,const int32_t bounds[4]) {
    NVK_BEGIN
    require(image && !image->volume && image->format==VK_FORMAT_D32_SFLOAT_S8_UINT && mask && !(mask&~aspects(image->format)),"Invalid Vulkan depth clear");
    if(!bounds) {
        transition(image,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
        VkImageSubresourceRange range{mask,0,1,0,1};VkClearDepthStencilValue value{depth,stencil};
        vkCmdClearDepthStencilImage(begin().commands,image->image,image->layout,&value,1,&range);
    } else {
        require(bounds[0]>=0 && bounds[1]>=0 && bounds[2]>(int)bounds[0] && bounds[3]>(int)bounds[1] && bounds[2]<=(int)image->width && bounds[3]<=(int)image->height,"Invalid Vulkan clear bounds");
        transition(image,VK_IMAGE_LAYOUT_DEPTH_STENCIL_ATTACHMENT_OPTIMAL);
        VkRenderingAttachmentInfo attachment{VK_STRUCTURE_TYPE_RENDERING_ATTACHMENT_INFO};
        attachment.imageView=image->view;
        attachment.imageLayout=image->layout;
        attachment.loadOp=VK_ATTACHMENT_LOAD_OP_CLEAR;
        attachment.storeOp=VK_ATTACHMENT_STORE_OP_STORE;
        attachment.clearValue.depthStencil={depth,stencil};

        // Load/store operations cover the render area. Only the aspects named
        // by the guest's clear need an attachment in this rendering instance.
        VkRenderingInfo rendering{VK_STRUCTURE_TYPE_RENDERING_INFO};
        rendering.renderArea={{bounds[0],bounds[1]},
            {static_cast<uint32_t>(bounds[2]-bounds[0]),static_cast<uint32_t>(bounds[3]-bounds[1])}};
        rendering.layerCount=1;
        if(mask&VK_IMAGE_ASPECT_DEPTH_BIT)rendering.pDepthAttachment=&attachment;
        if(mask&VK_IMAGE_ASPECT_STENCIL_BIT)rendering.pStencilAttachment=&attachment;
        // The depth transition above already began this command buffer.
        const auto commands=context.chunks[context.active].commands;
        vkCmdBeginRendering(commands,&rendering);
        vkCmdEndRendering(commands);
    }
    return 1;NVK_END(0)
}
int nvk_image_copy(NvkImage *src,NvkImage *dst,const int32_t bounds[4],int linear) {
    return nvk_image_copy_rect(src,dst,nullptr,bounds,linear);
}
int nvk_image_copy_rect(NvkImage *src,NvkImage *dst,const int32_t source_bounds[4],const int32_t bounds[4],int linear) {
    NVK_BEGIN
    require(src && dst && !src->volume && !dst->volume && src!=dst && src->layers==1 && dst->layers==1 && src->format!=VK_FORMAT_D32_SFLOAT_S8_UINT && dst->format!=VK_FORMAT_D32_SFLOAT_S8_UINT,"Invalid Vulkan image copy");
    int32_t full[4]={0,0,(int32_t)dst->width,(int32_t)dst->height};if(!bounds)bounds=full;
    int32_t source_full[4]={0,0,(int32_t)src->width,(int32_t)src->height};if(!source_bounds)source_bounds=source_full;
    require(bounds[0]>=0 && bounds[1]>=0 && bounds[2]>bounds[0] && bounds[3]>bounds[1] && bounds[2]<=(int)dst->width && bounds[3]<=(int)dst->height,"Invalid Vulkan copy bounds");
    require(source_bounds[0]>=0 && source_bounds[1]>=0 && source_bounds[2]>source_bounds[0] && source_bounds[3]>source_bounds[1] &&
        source_bounds[2]<=(int)src->width && source_bounds[3]<=(int)src->height,"Invalid Vulkan source bounds");
    transition(src,VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL);transition(dst,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
    const int32_t width=bounds[2]-bounds[0],height=bounds[3]-bounds[1];
    if(!linear && src->format==VK_FORMAT_B8G8R8A8_UNORM && dst->format==src->format &&
       width==source_bounds[2]-source_bounds[0] && height==source_bounds[3]-source_bounds[1]) {
        VkImageCopy copy{};
        copy.srcSubresource=copy.dstSubresource={VK_IMAGE_ASPECT_COLOR_BIT,0,0,1};
        copy.srcOffset={source_bounds[0],source_bounds[1],0};
        copy.dstOffset={bounds[0],bounds[1],0};
        copy.extent={(uint32_t)width,(uint32_t)height,1};
        vkCmdCopyImage(begin().commands,src->image,src->layout,dst->image,dst->layout,1,&copy);
        return 1;
    }
    VkImageBlit blit{};blit.srcSubresource=blit.dstSubresource={VK_IMAGE_ASPECT_COLOR_BIT,0,0,1};
    blit.srcOffsets[0]={source_bounds[0],source_bounds[1],0};blit.srcOffsets[1]={source_bounds[2],source_bounds[3],1};
    blit.dstOffsets[0]={bounds[0],bounds[1],0};blit.dstOffsets[1]={bounds[2],bounds[3],1};
    vkCmdBlitImage(begin().commands,src->image,src->layout,dst->image,dst->layout,1,&blit,linear?VK_FILTER_LINEAR:VK_FILTER_NEAREST);
    return 1;NVK_END(0)
}

static void reflect_shader(NvkShader *shader);
NvkShader *nvk_shader_create(const char *source,const char *entry,VkShaderStageFlagBits stage) {
    NVK_BEGIN
    require(source && entry,"Missing Vulkan shader source");
    const wchar_t *target=stage==VK_SHADER_STAGE_VERTEX_BIT?L"vs_6_0":stage==VK_SHADER_STAGE_GEOMETRY_BIT?L"gs_6_0":L"ps_6_0";
    const wchar_t *shift=stage==VK_SHADER_STAGE_VERTEX_BIT?L"0":stage==VK_SHADER_STAGE_GEOMETRY_BIT?L"8":L"16";
    std::wstring wide_entry(entry,entry+std::strlen(entry));
    LPCWSTR args[]={L"-spirv",L"-T",target,L"-E",wide_entry.c_str(),L"-O3",L"-Gis",
        L"-fspv-target-env=vulkan1.3",L"-fvk-use-dx-layout",L"-fvk-stage-io-order=alpha",
        L"-fvk-b-shift",shift,L"0",L"-fvk-t-shift",L"24",L"0",L"-fvk-s-shift",L"28",L"0",L"-fvk-use-dx-position-w"};
    const UINT32 argument_count=static_cast<UINT32>(std::size(args))-(stage!=VK_SHADER_STAGE_FRAGMENT_BIT);
    DxcBuffer input{source,std::strlen(source),DXC_CP_UTF8};
    ShaderDigest key{};
    const bool keyed=shader_cache_key(input,args,argument_count,key);
    if(keyed) {
        // Startup already validated the bytecode for this compiler and input.
        if(auto *shader=lookup_prepared_shader(key,entry,stage))return shader;
    }
    const auto bundled=keyed?bundled_shaders.find(key):bundled_shaders.end();
    const bool packaged=bundled!=bundled_shaders.end();
    const std::wstring path=keyed && !packaged?shader_cache_path(key):std::wstring{};
    std::vector<uint32_t> words;
    if(packaged)words=bundled->second;
    const bool cached=packaged || read_shader_cache(path,key,words);
    if(!cached) {
        require(context.compiler!=nullptr,"Missing Vulkan shader compiler");
        IDxcResult *result=nullptr;
        const ULONGLONG started=load_timing_clock();
        const HRESULT compiled=context.compiler->Compile(&input,args,argument_count,nullptr,IID_PPV_ARGS(&result));
        if(started) {
            const auto ended=GetTickCount64();
            const wchar_t *record=path.empty()?L"-":path.c_str()+path.find_last_of(L'\\')+1;
            report_graphics_load(started,ended,"dxc_compile",stage,entry,record,compiled);
        }
        require(SUCCEEDED(compiled),"SPIR-V compiler invocation failed");
        HRESULT status=E_FAIL;result->GetStatus(&status);
        if(FAILED(status)) {
            IDxcBlobUtf8 *diagnostic=nullptr;result->GetOutput(DXC_OUT_ERRORS,IID_PPV_ARGS(&diagnostic),nullptr);
            std::string message=diagnostic?diagnostic->GetStringPointer():"SPIR-V compilation failed";
            if(diagnostic)diagnostic->Release();result->Release();throw Failure(message);
        }
        IDxcBlob *code=nullptr;HRESULT hr=result->GetOutput(DXC_OUT_OBJECT,IID_PPV_ARGS(&code),nullptr);result->Release();
        require(SUCCEEDED(hr) && code,"SPIR-V compiler produced no object");
        words.resize(code->GetBufferSize()/sizeof(uint32_t));
        std::memcpy(words.data(),code->GetBufferPointer(),words.size()*sizeof(uint32_t));
        code->Release();
    }
    if(auto *shader=lookup_prepared_shader(words,entry,stage)) {
        if(!cached)write_shader_cache(path,key,words);
        return shader;
    }
    auto *shader=new NvkShader{};shader->stage=stage;shader->entry=entry;
    shader->code=std::move(words);
    VkShaderModuleCreateInfo info{VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO};info.codeSize=shader->code.size()*4;info.pCode=shader->code.data();
    VkResult created=vkCreateShaderModule(context.device,&info,nullptr,&shader->module);
    if(created!=VK_SUCCESS){delete shader;check(created,"vkCreateShaderModule");}
    reflect_shader(shader);
    if(!cached)write_shader_cache(path,key,shader->code);
    return shader;NVK_END(nullptr)
}
void nvk_shader_destroy(NvkShader *shader) {
    // The device owns these modules so their prebuilt pipelines survive title cache eviction.
    if(!shader || shader->prepared)return;
    try {retire_pipelines(shader->module);
        vkDestroyShaderModule(context.device,shader->module,nullptr);delete shader;
    }catch(const std::exception &e){error=e.what();}
}
static void reflect_shader(NvkShader *shader) {
    const bool vertex=shader->stage==VK_SHADER_STAGE_VERTEX_BIT;
    if(!vertex && shader->stage!=VK_SHADER_STAGE_FRAGMENT_BIT)return;
    std::map<uint32_t,std::string> names;std::map<uint32_t,uint32_t> loc;std::vector<uint32_t> inputs;
    for(size_t i=5;i<shader->code.size();) {
        uint32_t head=shader->code[i],count=head>>16,op=head&65535;
        require(count && count<=shader->code.size()-i,"Invalid compiled SPIR-V instruction");
        const uint32_t *p=shader->code.data()+i;
        if(vertex) {
            if(op==5 && count>2)names[p[1]]=reinterpret_cast<const char *>(p+2);
            if(op==71 && count==4 && p[2]==30)loc[p[1]]=p[3];
            if(op==59 && count>=4 && p[3]==1)inputs.push_back(p[2]);
        } else if(op==71 && count==4 && p[2]==33 && p[3]>=24 && p[3]<32) {
            /* The fragment layout pairs image bindings 24-27 with samplers 28-31. */
            shader->texture_slots|=1u<<((p[3]-24)%4);
        }
        i+=count;
    }
    for(uint32_t id:inputs) {
        // A built-in input such as VertexIndex has no Location decoration.
        if(loc.find(id)==loc.end()){shader->uses_system_inputs=true;continue;}
        auto it=names.find(id);if(it==names.end())continue;
        auto start=it->second.find("ATTR");if(start==std::string::npos)continue;
        shader->inputs.emplace_back(loc[id],(unsigned)std::stoul(it->second.substr(start+4)));
    }
}
int nvk_packed28_vertex_input_supported(void) {
    return context.device && context.packed28_vertex_input;
}

unsigned nvk_shader_vertex_attributes(NvkShader *shader,uint32_t input_mask,
                                      const NvkVertexStreams *split,
                                      VkVertexInputAttributeDescription attributes[16]) {
    if(!shader)return 0;
    const auto count=shader->inputs.size();
    if(count>shader->packed_attributes.size())return (unsigned)count;
    if(!shader->packed_attributes_valid || shader->packed_input_mask!=input_mask) {
        for(size_t i=0;i<count;++i) {
            const auto &input=shader->inputs[i];
            uint32_t earlier=input_mask&((1u<<input.second)-1);
            unsigned offset=0;
            for(;earlier;earlier&=earlier-1)offset+=16;
            shader->packed_attributes[i]={input.first,0,VK_FORMAT_R32G32B32A32_SFLOAT,offset};
        }
        shader->packed_input_mask=input_mask;
        shader->packed_attributes_valid=true;
        shader->split_streams=0;
    }
    if(!split) {
        std::copy_n(shader->packed_attributes.data(),count,attributes);
        return (unsigned)count;
    }
    // The FIFO assigns dense offsets in each stream. Only validated
    // interleaved rows use position, BGRA and shared UV byte offsets.
    const bool packed28=split->stride==28;
    const uint32_t streams=split->current_slots|(packed28?1u<<16:0);
    if(shader->split_streams!=streams) {
        for(size_t i=0;i<count;++i) {
            const auto &input=shader->packed_attributes[i];
            const unsigned slot=input.offset/16;
            const unsigned binding=(split->current_slots>>slot)&1u;
            const unsigned offset=split->offsets[slot];
            VkFormat format=VK_FORMAT_R32G32B32A32_SFLOAT;
            if(packed28 && !binding) {
                switch(offset) {
                case 0: break;
                case 16: format=VK_FORMAT_B8G8R8A8_UNORM; break;
                case 20: format=VK_FORMAT_R32G32_SFLOAT; break;
                default: shader->split_streams=0;return UINT32_MAX;
                }
            }
            shader->split_attributes[i]={input.location,binding,format,offset};
        }
        shader->split_streams=streams;
    }
    std::copy_n(shader->split_attributes.data(),count,attributes);
    return (unsigned)count;
}

namespace {
constexpr size_t sampler_mode_bytes=4*sizeof(uint32_t);
static_assert(sizeof(VkSamplerAddressMode)==4 && sizeof(VkFilter)==4 &&
              offsetof(NvkTexture,v)==offsetof(NvkTexture,u)+4 &&
              offsetof(NvkTexture,w)==offsetof(NvkTexture,u)+8 &&
              offsetof(NvkTexture,filter)==offsetof(NvkTexture,u)+12);

VkSampler lookup_sampler(const NvkTexture &texture) {
    SamplerKey key;
    append(key,texture.u);append(key,texture.v);append(key,texture.w);append(key,texture.filter);

    VkBorderColor border=VK_BORDER_COLOR_FLOAT_TRANSPARENT_BLACK;
    if(texture.u==VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_BORDER || texture.v==VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_BORDER ||
       texture.w==VK_SAMPLER_ADDRESS_MODE_CLAMP_TO_BORDER) {
        const float black[4]={0,0,0,0},opaque[4]={0,0,0,1},white[4]={1,1,1,1};
        if(!std::memcmp(texture.border,opaque,16))border=VK_BORDER_COLOR_FLOAT_OPAQUE_BLACK;
        else if(!std::memcmp(texture.border,white,16))border=VK_BORDER_COLOR_FLOAT_OPAQUE_WHITE;
        else if(std::memcmp(texture.border,black,16)) {
            require(context.custom_border_colors,"Vulkan device lacks custom texture border colors");
            border=VK_BORDER_COLOR_FLOAT_CUSTOM_EXT;
        }
        append(key,border);
        if(border==VK_BORDER_COLOR_FLOAT_CUSTOM_EXT) {append(key,texture.border);append(key,texture.image->format);}
    }
    auto found=samplers.find(key);
    if(found!=samplers.end()) {
        recent_sampler=&*found;
        return found->second;
    }

    VkSamplerCreateInfo info{VK_STRUCTURE_TYPE_SAMPLER_CREATE_INFO};
    info.magFilter=info.minFilter=texture.filter;info.mipmapMode=VK_SAMPLER_MIPMAP_MODE_NEAREST;
    info.addressModeU=texture.u;info.addressModeV=texture.v;info.addressModeW=texture.w;
    info.borderColor=border;
    VkSamplerCustomBorderColorCreateInfoEXT custom{VK_STRUCTURE_TYPE_SAMPLER_CUSTOM_BORDER_COLOR_CREATE_INFO_EXT};
    if(border==VK_BORDER_COLOR_FLOAT_CUSTOM_EXT) {
        std::memcpy(custom.customBorderColor.float32,texture.border,16);custom.format=texture.image->format;
        info.pNext=&custom;
    }
    VkSampler result;
    CHECK(vkCreateSampler(context.device,&info,nullptr,&result));
    recent_sampler=&*samplers.emplace(key,result).first;
    return result;
}

VkSampler sampler(const NvkTexture &texture) {
    const auto *entry=recent_sampler;
    // With no border addressing, the four mode fields are the entire key.
    const auto *modes=reinterpret_cast<const unsigned char *>(&texture)+offsetof(NvkTexture,u);
    if(entry && entry->first.size==sampler_mode_bytes &&
       !std::memcmp(entry->first.data.data(),modes,sampler_mode_bytes))return entry->second;
    return lookup_sampler(texture);
}
std::string pipeline_load_details(const PipelineKey &key,const NvkDraw &draw) {
    // Record the actual cache key without process-local Vulkan handles.
    constexpr size_t modules=3*sizeof(VkShaderModule);
    std::string details=" state=";
    append_hex(details,key.data.data()+modules,key.size-modules);
    details+=draw.current_bytes?" current=1":" current=0";
    const char *fields[]={" vs="," gs="," ps="};
    size_t slot=0;
    for(const NvkShader *shader:{draw.vertex,draw.geometry,draw.pixel}) {
        details+=fields[slot++];
        ShaderDigest code;
        if(shader && shader_digest(shader->code.data(),static_cast<DWORD>(shader->code.size()*sizeof(uint32_t)),code))
            append_hex(details,code.data(),code.size());
        else
            details+='-';
    }
    return details;
}
PipelineKey pipeline_key(const NvkDraw &draw,VkFormat depth_format) {
    const VkShaderModule modules[]={draw.vertex->module,
        draw.geometry?draw.geometry->module:VkShaderModule{},draw.pixel->module};
    const uint32_t layout[]={draw.stride,static_cast<uint32_t>(draw.topology),
        static_cast<uint32_t>(draw.color->format),static_cast<uint32_t>(depth_format),draw.attribute_count};
    PipelineKey key;
    static_assert(sizeof modules+sizeof layout+sizeof draw.attributes+sizeof(VkStencilOpState)+
                  10*sizeof(uint32_t)<=std::tuple_size<decltype(key.data)>::value);
    require(draw.attribute_count<=std::size(draw.attributes),"Native Vulkan state key capacity exceeded");
    auto *cursor=key.data.data();
    const auto write=[&cursor](const auto &value) {
        std::memcpy(cursor,&value,sizeof value);
        cursor+=sizeof value;
    };
    write(modules);
    write(layout);
    const size_t attribute_bytes=draw.attribute_count*sizeof draw.attributes[0];
    std::memcpy(cursor,draw.attributes,attribute_bytes);
    cursor+=attribute_bytes;
    /* The extra binding is present only when current attributes are uploaded. */
    if(draw.current_bytes)write(uint32_t{1});
    write(draw.stencil);if(draw.stencil)write(draw.stencil_state);
    write(draw.blend);
    write(draw.logic);if(draw.logic)write(draw.logic_op);
    write(draw.wireframe);
    if(draw.blend){write(draw.source_blend);write(draw.destination_blend);write(draw.blend_op);}
    write(draw.color_mask);
    key.size=static_cast<size_t>(cursor-key.data.data());
    return key;
}

const PipelineCache::value_type *pipeline(const NvkDraw &draw) {
    const VkFormat depth_format=draw.depth?draw.depth->format:VK_FORMAT_UNDEFINED;
    const auto key=pipeline_key(draw,depth_format);
    const auto *bound=context.bound_pipeline;
    if(bound && bound->first==key)return bound;
    auto found=pipelines.find(key);if(found!=pipelines.end())return &*found;
    if(pipelines.size()>=8192)retire_pipelines();
    VkPipelineShaderStageCreateInfo stages[3]{};unsigned count=0;
    for(NvkShader *shader:{draw.vertex,draw.geometry,draw.pixel})if(shader) {
        auto &stage=stages[count++];stage.sType=VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO;
        stage.stage=shader->stage;stage.module=shader->module;stage.pName=shader->entry.c_str();
    }
    const VkVertexInputBindingDescription bindings[]={
        {0,draw.stride,VK_VERTEX_INPUT_RATE_VERTEX},
        {1,0,VK_VERTEX_INPUT_RATE_VERTEX},
    };
    VkPipelineVertexInputStateCreateInfo input{VK_STRUCTURE_TYPE_PIPELINE_VERTEX_INPUT_STATE_CREATE_INFO};
    input.vertexBindingDescriptionCount=draw.current_bytes?2:1;
    input.pVertexBindingDescriptions=bindings;
    input.vertexAttributeDescriptionCount=draw.attribute_count;input.pVertexAttributeDescriptions=draw.attributes;
    VkPipelineInputAssemblyStateCreateInfo assembly{VK_STRUCTURE_TYPE_PIPELINE_INPUT_ASSEMBLY_STATE_CREATE_INFO};assembly.topology=draw.topology;
    VkPipelineViewportStateCreateInfo viewport{VK_STRUCTURE_TYPE_PIPELINE_VIEWPORT_STATE_CREATE_INFO};viewport.viewportCount=viewport.scissorCount=1;
    VkPipelineRasterizationStateCreateInfo raster{VK_STRUCTURE_TYPE_PIPELINE_RASTERIZATION_STATE_CREATE_INFO};
    require(!draw.wireframe || context.fill_mode_non_solid,"Vulkan device does not support wireframe polygons");
    raster.polygonMode=draw.wireframe?VK_POLYGON_MODE_LINE:VK_POLYGON_MODE_FILL;
    raster.cullMode=VK_CULL_MODE_NONE;raster.frontFace=VK_FRONT_FACE_CLOCKWISE;raster.lineWidth=1;
    VkPipelineMultisampleStateCreateInfo samples{VK_STRUCTURE_TYPE_PIPELINE_MULTISAMPLE_STATE_CREATE_INFO};samples.rasterizationSamples=VK_SAMPLE_COUNT_1_BIT;
    VkPipelineDepthStencilStateCreateInfo depth{VK_STRUCTURE_TYPE_PIPELINE_DEPTH_STENCIL_STATE_CREATE_INFO};
    depth.stencilTestEnable=draw.stencil;depth.front=depth.back=draw.stencil_state;
    VkPipelineColorBlendAttachmentState blend{};blend.blendEnable=draw.blend;blend.colorWriteMask=draw.color_mask;
    blend.srcColorBlendFactor=blend.srcAlphaBlendFactor=draw.source_blend;
    blend.dstColorBlendFactor=blend.dstAlphaBlendFactor=draw.destination_blend;
    blend.colorBlendOp=blend.alphaBlendOp=draw.blend_op;
    require(!draw.logic || context.logic_op,"Vulkan device has no colour logic operations");
    VkPipelineColorBlendStateCreateInfo blends{VK_STRUCTURE_TYPE_PIPELINE_COLOR_BLEND_STATE_CREATE_INFO};blends.attachmentCount=1;blends.pAttachments=&blend;
    blends.logicOpEnable=draw.logic;blends.logicOp=draw.logic_op;
    const VkDynamicState states[]={VK_DYNAMIC_STATE_VIEWPORT,VK_DYNAMIC_STATE_SCISSOR,
        VK_DYNAMIC_STATE_DEPTH_TEST_ENABLE,VK_DYNAMIC_STATE_DEPTH_WRITE_ENABLE,VK_DYNAMIC_STATE_DEPTH_COMPARE_OP};
    VkPipelineDynamicStateCreateInfo dynamic{VK_STRUCTURE_TYPE_PIPELINE_DYNAMIC_STATE_CREATE_INFO};
    dynamic.dynamicStateCount=sizeof states/sizeof *states;dynamic.pDynamicStates=states;
    VkPipelineRenderingCreateInfo rendering{VK_STRUCTURE_TYPE_PIPELINE_RENDERING_CREATE_INFO};
    rendering.colorAttachmentCount=1;rendering.pColorAttachmentFormats=&draw.color->format;
    rendering.depthAttachmentFormat=rendering.stencilAttachmentFormat=depth_format;
    VkGraphicsPipelineCreateInfo info{VK_STRUCTURE_TYPE_GRAPHICS_PIPELINE_CREATE_INFO};info.pNext=&rendering;
    info.stageCount=count;info.pStages=stages;info.pVertexInputState=&input;info.pInputAssemblyState=&assembly;
    info.pViewportState=&viewport;info.pRasterizationState=&raster;info.pMultisampleState=&samples;
    info.pDepthStencilState=&depth;info.pColorBlendState=&blends;info.pDynamicState=&dynamic;info.layout=context.pipeline_layout;
    VkPipeline result;
    ULONGLONG started,ended;
    VkResult created;
    {
        PipelineCacheGuard guard;
        started=load_timing_clock();
        created=vkCreateGraphicsPipelines(context.device,context.pipeline_cache,1,&info,nullptr,&result);
        ended=started?GetTickCount64():0;
        if(created==VK_SUCCESS)pipeline_cache_dirty=true;
    }
    if(started && ended-started>=50) {
        const auto details=pipeline_load_details(key,draw);
        report_graphics_load(started,ended,"vk_create_pipeline",VK_SHADER_STAGE_FRAGMENT_BIT,
                             draw.pixel->entry.c_str(),L"-",created,details.c_str());
    }
    check(created,"vkCreateGraphicsPipelines(context.device,context.pipeline_cache,1,&info,nullptr,&result)");
    return &*pipelines.emplace(std::move(key),result).first;
}
#include "nv2a_vulkan_pipeline_seed.inc"
}

int nvk_fill_column_misses_samples(const NvkImage *color,unsigned guest_width,unsigned column_x16) {
    const auto &limits=context.properties.limits;
    if(!color || color->volume || !guest_width || color->width>16384 ||
       color->width%guest_width || column_x16>=guest_width*16 ||
       !limits.standardSampleLocations || limits.subPixelPrecisionBits<8)return 0;
    const unsigned scale=color->width/guest_width;
    const int offset=int((column_x16*scale)&15)-8;
    const double distance=double(offset<0?-offset:offset)/16.0;
    // Include viewport conversion roundoff and a full subpixel step.
    return distance>double(color->width)*0x1p-17+0x1p-8;
}

int nvk_begin_vertex_snapshot(NvkVertexSnapshot *snapshot,size_t bytes) {
    NVK_BEGIN
    require(snapshot && bytes && !context.vertex_snapshot,"Invalid Vulkan vertex snapshot");
    const auto atom=std::max<VkDeviceSize>(16,context.properties.limits.nonCoherentAtomSize);
    const auto reserved=(bytes+atom-1)&~(atom-1);
    auto &chunk=reserve(reserved+atom-1).storage;
    snapshot->offset=static_cast<uint32_t>(upload_range(chunk.upload,chunk.used,bytes,atom,[&](char *destination) {
        snapshot->mapped=destination;
    }));
    chunk.used=snapshot->offset+reserved;
    snapshot->generation=chunk.generation;
    context.vertex_snapshot=snapshot;
    return 1;
    NVK_END(0)
}
void nvk_end_vertex_snapshot(NvkVertexSnapshot *snapshot) {
    // Command recording has transferred ownership to the usual read_chunks timeline.
    context.vertex_snapshot=nullptr;
    *snapshot={};
}
int nvk_draw(NvkDraw *input) {
    NVK_BEGIN
    require(input && input->color && !input->color->volume && (!input->depth || !input->depth->volume) && input->vertex && input->pixel && input->count && input->vertices &&
        input->attribute_count<=16 && input->uniform_count<=8 && input->draw_count &&
        input->draw_first<=input->count && input->draw_count<=input->count-input->draw_first,"Incomplete Vulkan draw");
    const auto &draw=*input;
    if(draw.current_bytes) {
        require(draw.current_bytes<=draw.vertex_bytes && !(draw.current_bytes%16),
            "Invalid Vulkan current attribute range");
        for(unsigned i=0;i<draw.attribute_count;i++) {
            const auto &attribute=draw.attributes[i];
            require(attribute.binding==0 || (attribute.binding==1 &&
                attribute.format==VK_FORMAT_R32G32B32A32_SFLOAT &&
                attribute.offset<=draw.current_bytes-16),
                "Invalid Vulkan vertex attribute binding");
        }
    }
    const size_t index_bytes=draw.indices?draw.count*sizeof(uint32_t):0;
    const size_t stream_bytes=draw.vertex_bytes+index_bytes;
    VkDeviceSize align=std::max<VkDeviceSize>(16,context.properties.limits.minUniformBufferOffsetAlignment);
    unsigned shared_uniform[8];
    const size_t fresh_uniform_bytes=plan_uniforms(draw,shared_uniform,align);
    /* Pipeline retirement may submit and rotate chunks. Select before this
     * draw reserves or captures any upload, descriptor or command ownership. */
    const auto *selected_pipeline=pipeline(draw);
    unsigned stream_chunk=chunk_count;
    if(draw.upload_generation && draw.upload_offset && *draw.upload_generation)
        stream_chunk=upload_slot(*draw.upload_generation,*draw.upload_offset,stream_bytes);
    const auto &active=context.chunks[context.active];
    // A resident stream needs no new vertex space, even on command rotation.
    const size_t bytes=stream_chunk==chunk_count?stream_bytes+32:0;
    const size_t uniform_bytes=current_uniform_reservation(draw,active,shared_uniform,fresh_uniform_bytes,align);
    auto [chunk,storage]=reserve(bytes,uniform_bytes,fresh_uniform_bytes);
    VkBuffer vertex_buffer{};VkDeviceSize vertex_offset=0,index_offset=0;
    input->uploaded=input->upload_started=0;
    if(stream_chunk<chunk_count && context.chunks[stream_chunk].generation==*draw.upload_generation) {
        vertex_buffer=context.chunks[stream_chunk].upload.buffer;vertex_offset=*draw.upload_offset;
        index_offset=vertex_offset+draw.vertex_bytes;chunk.read_chunks|=1u<<stream_chunk;
        if(vertex_offset<context.geometry_write_start[stream_chunk] &&
           context.vertex_snapshot && draw.upload_generation==&context.vertex_snapshot->generation) {
            /* A guarded guest read can submit halfway through the FIFO copy.
             * Flush the completed snapshot if this draw will submit elsewhere. */
            flush_geometry(context.chunks[stream_chunk].upload,vertex_offset,vertex_offset+draw.vertex_bytes);
        }
    }
    if(!vertex_buffer) {
        vertex_buffer=storage.upload.buffer;vertex_offset=upload(storage,draw.vertices,draw.vertex_bytes);
        if(draw.indices) {
            if(draw.prepare_indices)draw.prepare_indices(draw.indices_context);
            index_offset=upload(storage,draw.indices,index_bytes,sizeof(uint32_t));
        }
        input->uploaded=1;input->upload_started=vertex_offset==0;
        if(draw.upload_generation && draw.upload_offset) {
            *draw.upload_generation=storage.generation;*draw.upload_offset=(uint32_t)vertex_offset;
        }
    }
    // A resident stream and a fresh upload use the same byte origin. Keep
    // the subdraw's first index relative to that origin, in uint32_t units.
    uint32_t first=draw.draw_first;
    if(draw.indices) {
        const VkDeviceSize first_index=index_offset/sizeof(uint32_t)+first;
        require(!(index_offset%sizeof(uint32_t)) && first_index<=UINT32_MAX,
            "Invalid Vulkan first index");
        first=static_cast<uint32_t>(first_index);
    } else if(!draw.current_bytes && context.bound_vertex==vertex_buffer &&
              vertex_offset>context.bound_vertex_offset && draw.stride && !draw.vertex->uses_system_inputs) {
        // A later whole row can be selected by firstVertex without moving
        // the binding. Shaders reading vertex IDs need the original start.
        const VkDeviceSize delta=vertex_offset-context.bound_vertex_offset;
        const VkDeviceSize rows=delta/draw.stride;
        if(delta%draw.stride==0 && rows<=UINT32_MAX-draw.count) {
            first+=static_cast<uint32_t>(rows);
            vertex_offset=context.bound_vertex_offset;
        }
    }
    DescriptorKey descriptor_key{};
    std::array<uint32_t,8> dynamic_offsets{};
    // A shared entry refers only to an earlier uniform in this draw.
    uint32_t uniform_offsets[8];
    for(unsigned i=0;i<8;i++)descriptor_key[i]=16;
    for(unsigned i=0;i<draw.uniform_count;i++) {
        const auto &uniform=draw.uniforms[i];
        require(uniform.data && uniform.bytes && uniform.bytes<=context.properties.limits.maxUniformBufferRange,"Invalid Vulkan uniform range");
        unsigned slot=uniform_slot(uniform.binding),shared=shared_uniform[i];
        uniform_offsets[i]=shared<i?uniform_offsets[shared]:upload_uniform(chunk,slot,uniform.data,uniform.bytes,align);
        dynamic_offsets[slot]=uniform_offsets[i];descriptor_key[slot]=uniform.bytes;
    }
    unsigned texture_slots=0;
    for(unsigned i=0;i<4;i++)if(draw.textures[i].image) {
        const auto &texture=draw.textures[i];require(texture.image!=draw.color,"Vulkan color attachment cannot sample itself");
        if(!(draw.pixel->texture_slots&(1u<<i)))continue;
        texture_slots|=1u<<i;
        transition(texture.image,VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL);
        const VkSampler handle=sampler(texture);
        descriptor_key[8+i]=texture.image->view_generation;
        std::memcpy(&descriptor_key[12+i],&handle,sizeof handle);
    }
    const auto *descriptor=context.bound_descriptors;
    if(!descriptor || !same_draw_binding(descriptor->first,descriptor_key)) {
        auto cached=chunk.descriptor_sets.find(descriptor_key);
        if(cached!=chunk.descriptor_sets.end())descriptor=&*cached;
        else {
            VkDescriptorSet descriptors;
            VkDescriptorSetAllocateInfo alloc{VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO};alloc.descriptorPool=chunk.descriptors;
            alloc.descriptorSetCount=1;alloc.pSetLayouts=&context.descriptor_layout;
            CHECK(vkAllocateDescriptorSets(context.device,&alloc,&descriptors));++chunk.sets;
            if(timing_enabled)++g_nvk_timings[6];
            VkWriteDescriptorSet writes[16]{};VkDescriptorBufferInfo buffers[8]{};unsigned write_count=0;
            for(unsigned i=0;i<8;i++) {
                buffers[i]={chunk.uniform_upload.buffer,0,descriptor_key[i]};
                auto &write=writes[write_count++];write.sType=VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;write.dstSet=descriptors;
                write.dstBinding=uniform_bindings[i];write.descriptorCount=1;write.descriptorType=VK_DESCRIPTOR_TYPE_UNIFORM_BUFFER_DYNAMIC;write.pBufferInfo=&buffers[i];
            }
            VkDescriptorImageInfo images[8];
            for(unsigned i=0;i<4;i++)if(texture_slots&(1u<<i)) {
                auto *image=draw.textures[i].image;
                VkSampler handle;
                std::memcpy(&handle,&descriptor_key[12+i],sizeof handle);
                images[i*2]={VkSampler{},image->view,image->layout};
                images[i*2+1]={handle,VkImageView{},VK_IMAGE_LAYOUT_UNDEFINED};
                for(unsigned j=0;j<2;j++) {
                    auto &write=writes[write_count++];write.sType=VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET;write.dstSet=descriptors;
                    write.dstBinding=24+i+j*4;write.descriptorCount=1;
                    write.descriptorType=j?VK_DESCRIPTOR_TYPE_SAMPLER:VK_DESCRIPTOR_TYPE_SAMPLED_IMAGE;write.pImageInfo=&images[i*2+j];
                }
            }
            vkUpdateDescriptorSets(context.device,write_count,writes,0,nullptr);
            descriptor=&*chunk.descriptor_sets.emplace(descriptor_key,descriptors).first;
        }
    }
    if(draw.query)prepare_occlusion_query(chunk,*draw.query);
    if(context.render_color!=draw.color || context.render_depth!=draw.depth) {
        end_rendering();
        transition(draw.color,VK_IMAGE_LAYOUT_COLOR_ATTACHMENT_OPTIMAL);
        if(draw.depth)transition(draw.depth,VK_IMAGE_LAYOUT_DEPTH_STENCIL_ATTACHMENT_OPTIMAL);
    }
    if(!context.render_color) {
        VkRenderingAttachmentInfo color{VK_STRUCTURE_TYPE_RENDERING_ATTACHMENT_INFO};
        color.imageView=draw.color->view;color.imageLayout=draw.color->layout;color.loadOp=VK_ATTACHMENT_LOAD_OP_LOAD;color.storeOp=VK_ATTACHMENT_STORE_OP_STORE;
        VkRenderingAttachmentInfo depth{VK_STRUCTURE_TYPE_RENDERING_ATTACHMENT_INFO};
        if(draw.depth){depth.imageView=draw.depth->view;depth.imageLayout=draw.depth->layout;depth.loadOp=VK_ATTACHMENT_LOAD_OP_LOAD;depth.storeOp=VK_ATTACHMENT_STORE_OP_STORE;}
        VkRenderingInfo render{VK_STRUCTURE_TYPE_RENDERING_INFO};render.renderArea.extent={draw.color->width,draw.color->height};
        render.layerCount=1;render.colorAttachmentCount=1;render.pColorAttachments=&color;
        if(draw.depth)render.pDepthAttachment=render.pStencilAttachment=&depth;
        vkCmdBeginRendering(chunk.commands,&render);
        context.render_color=draw.color;context.render_depth=draw.depth;
    }
    if(context.bound_pipeline!=selected_pipeline) {
        vkCmdBindPipeline(chunk.commands,VK_PIPELINE_BIND_POINT_GRAPHICS,selected_pipeline->second);
        context.bound_pipeline=selected_pipeline;
    }
    /* All our pipelines use dynamic depth state. Keep write/compare settings
     * while testing is disabled, since disabled depth cannot consume them. */
    const uint32_t previous_depth=context.bound_depth_state;
    const bool first_depth_state=previous_depth==UINT32_MAX;
    uint32_t depth_state=first_depth_state?0u:previous_depth&~depth_test_bit;
    if(draw.depth_test)depth_state=depth_test_bit|(draw.depth_write?depth_write_bit:0u)|
        (static_cast<uint32_t>(draw.depth_compare)<<depth_compare_shift);
    const uint32_t changed_depth=first_depth_state?UINT32_MAX:previous_depth^depth_state;
    if(changed_depth) {
        if(changed_depth&depth_test_bit)vkCmdSetDepthTestEnable(chunk.commands,(depth_state&depth_test_bit)!=0);
        if(changed_depth&depth_write_bit)vkCmdSetDepthWriteEnable(chunk.commands,(depth_state&depth_write_bit)!=0);
        if(changed_depth>>depth_compare_shift)vkCmdSetDepthCompareOp(chunk.commands,
            static_cast<VkCompareOp>(depth_state>>depth_compare_shift));
        context.bound_depth_state=depth_state;
    }
    if(context.viewport_width!=draw.color->width || context.viewport_height!=draw.color->height) {
        VkViewport viewport{0,(float)draw.color->height,(float)draw.color->width,-(float)draw.color->height,0,1};
        VkRect2D scissor{{0,0},{draw.color->width,draw.color->height}};
        vkCmdSetViewport(chunk.commands,0,1,&viewport);vkCmdSetScissor(chunk.commands,0,1,&scissor);
        context.viewport_width=draw.color->width;context.viewport_height=draw.color->height;
    }
    /* Every graphics pipeline uses the same layout. The bindings survive
     * changes of pipeline and render target within this command buffer. */
    if(context.bound_descriptors!=descriptor || !same_draw_binding(context.bound_uniform_offsets,dynamic_offsets)) {
        vkCmdBindDescriptorSets(chunk.commands,VK_PIPELINE_BIND_POINT_GRAPHICS,context.pipeline_layout,0,1,
            &descriptor->second,static_cast<uint32_t>(dynamic_offsets.size()),dynamic_offsets.data());
        context.bound_descriptors=descriptor;
        context.bound_uniform_offsets=dynamic_offsets;
    }
    if(draw.current_bytes) {
        const VkDeviceSize current_offset=vertex_offset+draw.vertex_bytes-draw.current_bytes;
        if(context.bound_vertex!=vertex_buffer || context.bound_vertex_offset!=vertex_offset ||
            context.bound_current_vertex!=vertex_buffer || context.bound_current_offset!=current_offset) {
            const VkBuffer buffers[]={vertex_buffer,vertex_buffer};
            const VkDeviceSize offsets[]={vertex_offset,current_offset};
            vkCmdBindVertexBuffers(chunk.commands,0,2,buffers,offsets);
            context.bound_vertex=vertex_buffer;context.bound_vertex_offset=vertex_offset;
            context.bound_current_vertex=vertex_buffer;context.bound_current_offset=current_offset;
        }
    } else if(context.bound_vertex!=vertex_buffer || context.bound_vertex_offset!=vertex_offset) {
        vkCmdBindVertexBuffers(chunk.commands,0,1,&vertex_buffer,&vertex_offset);
        context.bound_vertex=vertex_buffer;context.bound_vertex_offset=vertex_offset;
    }
    if(draw.query) {
        vkCmdBeginQuery(chunk.commands,draw.query->pool->handle,draw.query->index,VK_QUERY_CONTROL_PRECISE_BIT);
        draw.query->reset_recorded=false;
    }
    if(draw.indices) {
        if(context.bound_index!=vertex_buffer) {
            vkCmdBindIndexBuffer(chunk.commands,vertex_buffer,0,VK_INDEX_TYPE_UINT32);
            context.bound_index=vertex_buffer;
        }
        vkCmdDrawIndexed(chunk.commands,draw.draw_count,1,first,0,0);
    } else vkCmdDraw(chunk.commands,draw.draw_count,1,first,0);
    if(draw.query){vkCmdEndQuery(chunk.commands,draw.query->pool->handle,draw.query->index);draw.query->serial=context.submitted+1;}
    return 1;
    NVK_END(0)
}
int nvk_read_upload(uint64_t generation,uint32_t offset,void *output,size_t bytes) {
    NVK_BEGIN
    require(output!=nullptr,"Missing upload inspection destination");
    const unsigned slot=upload_slot(generation,offset,bytes);
    if(slot<chunk_count) {
        const auto &chunk=context.chunks[slot];
        std::memcpy(output,static_cast<const char *>(chunk.upload.mapped)+offset,bytes);return 1;
    }
    throw Failure("Vulkan upload range is no longer live");
    NVK_END(0)
}
NvkQuery *nvk_query_create(void) {
    NVK_BEGIN
    if(!free_occlusion_query)add_occlusion_pool();
    NvkQuery *query=free_occlusion_query;
    free_occlusion_query=query->next_free;
    return query;NVK_END(nullptr)
}
int nvk_query_result(NvkQuery *query,uint64_t *samples,int wait) {
    NVK_BEGIN
    require(query && query->serial && samples,"Invalid Vulkan visibility query");
    if(query->serial>context.submitted)submit();
    if(wait)wait_serial(query->serial);
    else {
        int completed=nvk_completed(query->serial,1);
        if(completed<=0)return completed;
    }
    VkResult result=vkGetQueryPoolResults(context.device,query->pool->handle,query->index,1,sizeof *samples,samples,sizeof *samples,VK_QUERY_RESULT_64_BIT);
    if(result==VK_NOT_READY)return 0;check(result,"vkGetQueryPoolResults");return 1;
    NVK_END(-1)
}
void nvk_query_destroy(NvkQuery *query) {
    if(!query)return;
    try {if(query->serial){if(query->serial>context.submitted)submit();wait_serial(query->serial);}
        /* Reuse only after the last submitted reset and draw have completed. */
        query->serial=0;
        query->next_free=free_occlusion_query;
        free_occlusion_query=query;
    }catch(const std::exception &e){error=e.what();}
}

int nvk_window_present(void *window,NvkImage *image,unsigned width,unsigned height,
                       const int32_t bounds[4],int vsync,CRITICAL_SECTION *recording_lock) {
    NVK_BEGIN
    if(!width || !height)return 2;
    require(window && image && !image->volume && bounds && recording_lock,"Invalid Vulkan display image/window");
    if(context.window && context.window!=(HWND)window)throw Failure("Vulkan display window changed without closing");
    if(image->layout==VK_IMAGE_LAYOUT_UNDEFINED)return 2;
    const VkPresentModeKHR mode=vsync?VK_PRESENT_MODE_FIFO_KHR:VK_PRESENT_MODE_IMMEDIATE_KHR;
    if(context.swapchain && (context.window_width!=width || context.window_height!=height || context.window_mode!=mode))window_close();
    if(!context.surface) {
        VkWin32SurfaceCreateInfoKHR info{VK_STRUCTURE_TYPE_WIN32_SURFACE_CREATE_INFO_KHR};info.hwnd=(HWND)window;info.hinstance=GetModuleHandleW(nullptr);
        CHECK(vkCreateWin32SurfaceKHR(context.instance,&info,nullptr,&context.surface));context.window=(HWND)window;
        VkBool32 supported;CHECK(vkGetPhysicalDeviceSurfaceSupportKHR(context.physical,context.family,context.surface,&supported));
        require(supported!=0,"Vulkan graphics queue cannot present this window");
    }
    if(!context.swapchain) {
        VkSurfaceCapabilitiesKHR caps;CHECK(vkGetPhysicalDeviceSurfaceCapabilitiesKHR(context.physical,context.surface,&caps));
        require((caps.supportedUsageFlags&VK_IMAGE_USAGE_TRANSFER_DST_BIT)!=0,"Vulkan surface cannot receive the completed image");
        unsigned count=0;CHECK(vkGetPhysicalDeviceSurfaceFormatsKHR(context.physical,context.surface,&count,nullptr));
        std::vector<VkSurfaceFormatKHR> formats(count);CHECK(vkGetPhysicalDeviceSurfaceFormatsKHR(context.physical,context.surface,&count,formats.data()));
        auto selected=std::find_if(formats.begin(),formats.end(),[](const auto &f){return f.format==VK_FORMAT_B8G8R8A8_UNORM && f.colorSpace==VK_COLOR_SPACE_SRGB_NONLINEAR_KHR;});
        require(selected!=formats.end(),"Vulkan surface has no BGRA8 UNORM presentation format");
        VkSwapchainCreateInfoKHR info{VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR};
        info.surface=context.surface;info.minImageCount=std::max(2u,caps.minImageCount);
        if(caps.maxImageCount)info.minImageCount=std::min(info.minImageCount,caps.maxImageCount);
        info.imageFormat=selected->format;info.imageColorSpace=selected->colorSpace;
        info.imageExtent=caps.currentExtent.width==UINT32_MAX?VkExtent2D{width,height}:caps.currentExtent;
        if(!info.imageExtent.width || !info.imageExtent.height)return 2;
        info.imageArrayLayers=1;info.imageUsage=VK_IMAGE_USAGE_TRANSFER_DST_BIT;
        info.preTransform=caps.currentTransform;info.compositeAlpha=VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR;
        require((caps.supportedCompositeAlpha&info.compositeAlpha)!=0,"Vulkan surface has no opaque composition mode");
        unsigned mode_count=0;CHECK(vkGetPhysicalDeviceSurfacePresentModesKHR(context.physical,context.surface,&mode_count,nullptr));
        std::vector<VkPresentModeKHR> modes(mode_count);
        CHECK(vkGetPhysicalDeviceSurfacePresentModesKHR(context.physical,context.surface,&mode_count,modes.data()));
        require(std::find(modes.begin(),modes.end(),mode)!=modes.end(),"Vulkan surface does not support the selected VSync setting");
        /* Game pacing remains independent of the requested display mode. */
        info.presentMode=mode;info.clipped=VK_TRUE;
        CHECK(vkCreateSwapchainKHR(context.device,&info,nullptr,&context.swapchain));
        context.window_width=width;context.window_height=height;context.window_mode=mode;
        context.swap_extent=info.imageExtent;
        CHECK(vkGetSwapchainImagesKHR(context.device,context.swapchain,&count,nullptr));context.swap_images.resize(count);
        CHECK(vkGetSwapchainImagesKHR(context.device,context.swapchain,&count,context.swap_images.data()));
        context.ready.resize(count);context.presented.assign(count,false);
        VkSemaphoreCreateInfo semaphore{VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
        for(auto &s:context.ready)CHECK(vkCreateSemaphore(context.device,&semaphore,nullptr,&s));
    }
    auto &presenter=context.window_commands;
    window_commands_create(presenter);
    auto &frame=presenter.frames[presenter.next];
    if(!window_slot_ready(presenter,frame))return 2;
    unsigned index;uint64_t acquisition_started=timing_clock();
    VkResult acquired=vkAcquireNextImageKHR(context.device,context.swapchain,0,frame.acquired,{},&index);
    timing_finish(acquisition_started,3);
    if(acquired==VK_NOT_READY || acquired==VK_TIMEOUT)return 2;
    if(acquired==VK_ERROR_OUT_OF_DATE_KHR){window_close();return 2;}
    require(acquired==VK_SUCCESS || acquired==VK_SUBOPTIMAL_KHR,"Vulkan swapchain acquisition failed");
    // A restored or preserved front buffer may still be in the game recording.
    // Publish its producer before the window uses the staged image layout.
    if(image->last_use>context.submitted)submit();
    auto commands=frame.commands;
    VkCommandBufferBeginInfo start{VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    start.flags=VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT;
    CHECK(vkBeginCommandBuffer(commands,&start));
    const auto layout=image->layout;
    if(layout!=VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL)
        barrier(commands,image->image,layout,VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,aspects(image->format),image->layers);
    VkImage target=context.swap_images[index];
    // Synchronize first use and reacquisition with the transfer semaphore wait.
    barrier(commands,target,context.presented[index]?VK_IMAGE_LAYOUT_PRESENT_SRC_KHR:VK_IMAGE_LAYOUT_UNDEFINED,
        VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,VK_IMAGE_ASPECT_COLOR_BIT,1,{window_acquire_stage,0});
    if(bounds[0]!=0 || bounds[1]!=0 ||
       bounds[2]!=(int32_t)context.swap_extent.width || bounds[3]!=(int32_t)context.swap_extent.height) {
        VkClearColorValue black{{0,0,0,1}};
        VkImageSubresourceRange range{VK_IMAGE_ASPECT_COLOR_BIT,0,1,0,1};
        vkCmdClearColorImage(commands,target,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,&black,1,&range);
        barrier(commands,target,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,VK_IMAGE_ASPECT_COLOR_BIT,1);
    }
    VkImageBlit blit{};blit.srcSubresource=blit.dstSubresource={VK_IMAGE_ASPECT_COLOR_BIT,0,0,1};
    blit.srcOffsets[1]={(int32_t)image->width,(int32_t)image->height,1};
    blit.dstOffsets[0]={bounds[0],bounds[1],0};blit.dstOffsets[1]={bounds[2],bounds[3],1};
    VkFilter filter=(unsigned)(bounds[2]-bounds[0])>image->width?VK_FILTER_NEAREST:VK_FILTER_LINEAR;
    vkCmdBlitImage(commands,image->image,VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,target,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,1,&blit,filter);
    if(layout!=VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL)
        barrier(commands,image->image,VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL,layout,aspects(image->format),image->layers);
    barrier(commands,target,VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,VK_IMAGE_LAYOUT_PRESENT_SRC_KHR,VK_IMAGE_ASPECT_COLOR_BIT,1);
    CHECK(vkEndCommandBuffer(commands));
    const auto serial=presenter.submitted+1;
    VkPresentInfoKHR present{VK_STRUCTURE_TYPE_PRESENT_INFO_KHR};present.waitSemaphoreCount=1;present.pWaitSemaphores=&context.ready[index];
    present.swapchainCount=1;present.pSwapchains=&context.swapchain;present.pImageIndices=&index;
    VkResult result;
    uint64_t presentation_ticks;
    {
        // Keep the queue from the window copy through presentation. FIFO
        // recording can resume after the copy is submitted. Drop the queue
        // before reacquiring the recording lock to preserve lock order.
        QueueGuard queue;
        queue.submit(commands,presenter.timeline,serial,frame.acquired,context.ready[index]);
        frame.serial=image->window_read=presenter.submitted=serial;
        presenter.next=(presenter.next+1)%presenter.frames.size();
        context.presenting=true;
        LeaveCriticalSection(recording_lock);
        const uint64_t presentation_started=timing_clock();
        result=vkQueuePresentKHR(context.queue,&present);
        presentation_ticks=presentation_started?timing_clock()-presentation_started:0;
    }
    EnterCriticalSection(recording_lock);
    context.presenting=false;
    flush_frame();
    context.presented[index]=true;
    g_nvk_timings[2]+=presentation_ticks;
    if(result==VK_ERROR_OUT_OF_DATE_KHR || result==VK_SUBOPTIMAL_KHR || acquired==VK_SUBOPTIMAL_KHR){window_close();return 2;}
    CHECK(result);return 1;NVK_END(0)
}
void nvk_window_close(void) {try{window_close();}catch(const std::exception &e){error=e.what();}}
void nvk_save_pipeline_cache(void) {
    /* Window callbacks can reenter a driver call. Never wait here. */
    if(!TryAcquireSRWLockExclusive(&pipeline_cache_lock))return;
    try {pipeline_cache_save_locked();}catch(...) {}
    ReleaseSRWLockExclusive(&pipeline_cache_lock);
}
void nvk_shutdown(void) {
    try {
        if(context.device) {
            if(context.queue)wait_serial(submit());
            window_close();
            image_destroy(idle_depth);idle_depth=nullptr;
            for(auto pipeline:context.dxt_pipelines)
                if(pipeline)vkDestroyPipeline(context.device,pipeline,nullptr);
            if(context.dxt_layout)vkDestroyPipelineLayout(context.device,context.dxt_layout,nullptr);
            if(context.dxt_descriptors)vkDestroyDescriptorSetLayout(context.device,context.dxt_descriptors,nullptr);
            nvk_shader_destroy(context.dxt_pixel);
            nvk_shader_destroy(context.dxt_vertex);
            context.bound_pipeline=nullptr;
            for(auto &p:pipelines)vkDestroyPipeline(context.device,p.second,nullptr);pipelines.clear();
            for(const auto &shader:prepared_shaders)vkDestroyShaderModule(context.device,shader.module,nullptr);
            prepared_shaders.clear();
            recent_sampler=nullptr;
            for(auto &s:samplers)vkDestroySampler(context.device,s.second,nullptr);samplers.clear();
            for(auto &pool:occlusion_pools)vkDestroyQueryPool(context.device,pool.handle,nullptr);
            occlusion_pools.clear();
            free_occlusion_query=nullptr;
            destroy(context.sync_transfer);
            for(auto &chunk:context.chunks) {
                destroy(chunk.uniform_upload);
                destroy(chunk.upload);
                if(chunk.descriptors)vkDestroyDescriptorPool(context.device,chunk.descriptors,nullptr);
            }
            {
                PipelineCacheGuard guard;
                if(context.pipeline_cache)vkDestroyPipelineCache(context.device,context.pipeline_cache,nullptr);
                context.pipeline_cache=VK_NULL_HANDLE;pipeline_cache_path.clear();pipeline_cache_dirty=false;pipeline_seed_ready=false;
            }
            if(context.pipeline_layout)vkDestroyPipelineLayout(context.device,context.pipeline_layout,nullptr);
            if(context.descriptor_layout)vkDestroyDescriptorSetLayout(context.device,context.descriptor_layout,nullptr);
            window_commands_destroy(context.window_commands);
            if(context.timeline)vkDestroySemaphore(context.device,context.timeline,nullptr);
            if(context.pool)vkDestroyCommandPool(context.device,context.pool,nullptr);
            vkDestroyDevice(context.device,nullptr);
        }
        if(context.instance && vkDestroyInstance)vkDestroyInstance(context.instance,nullptr);
        if(context.compiler)context.compiler->Release();
        /* Driver and compiler modules retain process lifetime, as do the
         * existing graphics runtimes. */
        bundled_shaders.clear();
        context=Context{};
    }catch(const std::exception &e){error=e.what();}
}
