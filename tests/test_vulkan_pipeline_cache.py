"""Run the real cache file helpers without creating a GPU or game window."""
from pathlib import Path
import os
import shutil
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != 'nt', reason='Windows cache file helpers')
def test_pipeline_cache_atomic_roundtrip_identity_and_reentrant_exit(tmp_path):
    compiler = shutil.which('cl')
    assert compiler, 'requires existing MSVC environment'
    directory = ROOT / 'vendor/xboxrecomp/src/d3d'
    backend = (directory / 'nv2a_vulkan.cpp').read_text()
    helpers = backend.split('constexpr DWORD shader_cache_max_bytes=', 1)[1].split('unsigned memory_type(', 1)[0]
    save = 'void nvk_save_pipeline_cache(void)' + backend.split('void nvk_save_pipeline_cache(void)', 1)[1].split('void nvk_shutdown(', 1)[0]
    source = r'''
#define VK_NO_PROTOTYPES
#include <windows.h>
#include <objbase.h>
#include <oleauto.h>
#include <bcrypt.h>
#include "vulkan/vulkan_core.h"
#include "dxc/dxcapi.h"
#include <algorithm>
#include <array>
#include <vector>
#include <map>
#include <string>
#include <cwchar>
#include <cassert>
using ShaderDigest=std::array<uint8_t,32>;
struct {
 VkDevice device{};VkPipelineCache pipeline_cache{};VkPhysicalDeviceProperties properties{};
 ShaderDigest shader_compiler_digest{};bool shader_compiler_identified{};std::wstring shader_cache_directory;
} context;
static unsigned reads;
static VKAPI_ATTR VkResult VKAPI_CALL get_data(VkDevice,VkPipelineCache,size_t *size,void *output) {
 ++reads;VkPipelineCacheHeaderVersionOne header{};header.headerSize=sizeof header;
 header.headerVersion=VK_PIPELINE_CACHE_HEADER_VERSION_ONE;header.vendorID=context.properties.vendorID;
 header.deviceID=context.properties.deviceID;memcpy(header.pipelineCacheUUID,context.properties.pipelineCacheUUID,VK_UUID_SIZE);
 if(output)memcpy(output,&header,sizeof header);*size=sizeof header;return VK_SUCCESS;
}
static PFN_vkGetPipelineCacheData vkGetPipelineCacheData=get_data;
'''
    source += 'constexpr DWORD shader_cache_max_bytes=' + helpers + save
    source += r'''
int wmain(int argc,wchar_t **argv) {
 assert(argc==2);assert(SetEnvironmentVariableW(L"LOCALAPPDATA",argv[1]));
 nvk_save_pipeline_cache();assert(reads==0 && pipeline_cache_path.empty());
 context.properties.vendorID=0x10de;context.properties.deviceID=123;context.properties.driverVersion=7;
 context.properties.pipelineCacheUUID[0]=99;
 assert(pipeline_cache_input().empty());std::wstring original_path=pipeline_cache_path;
 context.pipeline_cache=(VkPipelineCache)1;pipeline_cache_dirty=true;
 {PipelineCacheGuard guard;nvk_save_pipeline_cache();assert(reads==0 && pipeline_cache_dirty);}
 nvk_save_pipeline_cache();assert(reads==2 && !pipeline_cache_dirty);
 nvk_save_pipeline_cache();assert(reads==2);
 assert(pipeline_cache_input().size()==sizeof(VkPipelineCacheHeaderVersionOne));
 context.properties.driverVersion++;assert(pipeline_cache_input().empty());
 context.properties.driverVersion--;context.properties.pipelineCacheUUID[0]++;assert(pipeline_cache_input().empty());
 context.properties.pipelineCacheUUID[0]--;assert(pipeline_cache_input().size()==sizeof(VkPipelineCacheHeaderVersionOne));
 HANDLE file=CreateFileW(original_path.c_str(),GENERIC_WRITE,0,nullptr,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,nullptr);
 assert(file!=INVALID_HANDLE_VALUE);DWORD sent;unsigned char bad=13;
 assert(WriteFile(file,&bad,1,&sent,nullptr)&&sent==1);CloseHandle(file);
 assert(pipeline_cache_input().empty());
 pipeline_cache_dirty=true;nvk_save_pipeline_cache();assert(!pipeline_cache_input().empty());
 ShaderDigest verified{},recipe{42},unrelated{43};
 assert(!pipeline_cache_input(&verified).empty());
 assert(!pipeline_seed_matches(verified,recipe));
 pipeline_seed_digest=recipe;pipeline_seed_ready=true;
 pipeline_cache_dirty=true;nvk_save_pipeline_cache();
 assert(!pipeline_cache_input(&verified).empty() && pipeline_seed_matches(verified,recipe));
 assert(!pipeline_seed_matches(verified,unrelated) && !pipeline_seed_matches(unrelated,recipe));

 const std::wstring compiler=std::wstring(argv[1])+L"\\dxcompiler.dll";
 HANDLE compiler_file=CreateFileW(compiler.c_str(),GENERIC_READ|GENERIC_WRITE,FILE_SHARE_READ,
                                  nullptr,CREATE_NEW,FILE_ATTRIBUTE_NORMAL,nullptr);
 assert(compiler_file!=INVALID_HANDLE_VALUE);
 assert(WriteFile(compiler_file,&bad,1,&sent,nullptr)&&sent==1);
 initialize_shader_cache(compiler_file);
 assert(context.shader_compiler_identified && !context.shader_cache_directory.empty());
 const std::vector<uint32_t> packaged={0x07230203,0x10000,0,1,0};
 const std::vector<uint32_t> existing={0x07230203,0x10000,1,1,0};
 ShaderDigest absent{},kept{1},damaged{2},truncated{3},wrong{4};

 write_shader_cache(shader_cache_path(kept),kept,existing);
 std::vector<uint8_t> pack(context.shader_compiler_digest.begin(),context.shader_compiler_digest.end());
 auto add=[&](const ShaderDigest &key,bool corrupt) {
     std::vector<uint32_t> words(sizeof(ShaderDigest)/sizeof(uint32_t)+packaged.size());
     memcpy(words.data()+sizeof(ShaderDigest)/sizeof(uint32_t),packaged.data(),packaged.size()*sizeof(uint32_t));
     ShaderDigest auth;
     const uint32_t bytes=static_cast<uint32_t>(words.size()*sizeof(uint32_t));
     assert(shader_record_digest(key,words.data(),bytes,auth));
     memcpy(words.data(),auth.data(),auth.size());
     if(corrupt)words.back()^=1;
     pack.insert(pack.end(),key.begin(),key.end());
     const auto *count=reinterpret_cast<const uint8_t *>(&bytes);
     pack.insert(pack.end(),count,count+sizeof(bytes));
     const auto *data=reinterpret_cast<const uint8_t *>(words.data());
     pack.insert(pack.end(),data,data+bytes);
 };
 add(absent,false);
 add(kept,false);
 add(damaged,true);
 add(truncated,false);
 pack.pop_back();

 pack[0]^=1;
 load_bundled_shader_records(pack.data(),pack.size());
 assert(bundled_shaders.empty());
 pack[0]^=1;
 load_bundled_shaders();
 assert(bundled_shaders.empty());
 const std::wstring original_shader_directory=context.shader_cache_directory;
 context.shader_cache_directory.clear();
 assert(SetEnvironmentVariableW(L"LOCALAPPDATA",compiler.c_str()));
 initialize_shader_cache(compiler_file);
 assert(context.shader_compiler_identified && context.shader_cache_directory.empty());
 assert(shader_cache_path(absent).empty());
 DxcBuffer input{"shader",6,DXC_CP_UTF8};
 const LPCWSTR options[] = {nullptr};
 ShaderDigest input_key{};
 assert(shader_cache_key(input,options,0,input_key));
 load_bundled_shader_records(pack.data(),pack.size());
 assert(bundled_shaders.size()==2 && bundled_shaders.at(absent)==packaged && bundled_shaders.at(kept)==packaged);

 assert(SetEnvironmentVariableW(L"LOCALAPPDATA",argv[1]));
 initialize_shader_cache(compiler_file);
 assert(context.shader_cache_directory==original_shader_directory);
 ShaderDigest same_key{};
 assert(shader_cache_key(input,options,0,same_key) && same_key==input_key);
 std::vector<uint32_t> code;
 assert(!read_shader_cache(shader_cache_path(absent),absent,code));
 assert(read_shader_cache(shader_cache_path(kept),kept,code) && code==existing);
 assert(!read_shader_cache(shader_cache_path(damaged),damaged,code));
 assert(!read_shader_cache(shader_cache_path(truncated),truncated,code));
 assert(!read_shader_cache(shader_cache_path(wrong),wrong,code));
 CloseHandle(compiler_file);
 return 0;
}
'''
    fixture = tmp_path / 'cache.cpp'
    fixture.write_text(source)
    executable = tmp_path / 'cache.exe'
    command = [compiler, '/nologo', '/O2', '/EHsc', '/std:c++17',
               '/DWIN32_LEAN_AND_MEAN', '/DNOMINMAX', '/I'+str(directory), str(fixture),
               '/Fe:'+str(executable), '/link', 'bcrypt.lib']
    built = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True)
    assert built.returncode == 0, built.stdout + built.stderr
    ran = subprocess.run([str(executable), str(tmp_path)], capture_output=True, text=True, timeout=10)
    assert ran.returncode == 0, ran.stdout + ran.stderr
