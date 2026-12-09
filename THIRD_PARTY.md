# Third-party source and dependencies

Project-authored code and Chinese translation inputs use the root MIT license. The components below retain their original notices and licenses.

| Component | Source and identity | Retained license |
| --- | --- | --- |
| xboxrecomp | [sp00nznet/xboxrecomp](https://github.com/sp00nznet/xboxrecomp), base commit `193e2995ffaec871bb3be43a43bd66aa5fccfeb1`, with this project's runtime/lifter changes | `vendor/xboxrecomp/LICENSE`, `NOTICE`, `LICENSES/`; MIT with specified LGPL components |
| DSP56300 JIT | [mborgerson/dsp56300](https://github.com/mborgerson/dsp56300); vendored source and locked Cargo dependencies | `reference/dsp56300_release/dsp56300-0.1.3/LICENSE`; MIT and the individual Cargo crate licenses |
| libsamplerate | [libsndfile/libsamplerate](https://github.com/libsndfile/libsamplerate), commit `c96f5e3de9c4488f4e6c97f59f5245f22fda22f7` | `reference/libsamplerate/COPYING`; BSD 2-clause |
| Zydis | [zyantific/zydis](https://github.com/zyantific/zydis/tree/a2278f1d254e492f6a6b39f6cb5d1f5d515659dc) | MIT, `LICENSES/ZYDIS_LICENSE` |
| Zycore | [zyantific/zycore-c](https://github.com/zyantific/zycore-c/tree/0b2432ced0884fd152b471d97ecf0258ff4d859f) | MIT, `LICENSES/ZYCORE_LICENSE` |
| Vulkan interface headers | [KhronosGroup/Vulkan-Headers](https://github.com/KhronosGroup/Vulkan-Headers/tree/vulkan-sdk-1.4.341.0) | SPDX notices retained in `vendor/xboxrecomp/src/d3d/vulkan/` and `vk_video/` |
| DirectX Shader Compiler | [microsoft/DirectXShaderCompiler](https://github.com/microsoft/DirectXShaderCompiler); SPIR-V compiler download declared in `config/dependencies.json` | `LICENSES/DXC_LICENSE_LLVM`, `LICENSES/DXC_LICENSE_MS` |
| WineD3D for Windows | [adolfintel/wined3d4win](https://github.com/adolfintel/wined3d4win), [Wine source](https://github.com/wine-mirror/wine); download declared in `config/dependencies.json` | `LICENSES/WINED3D_COPYING.LIB` |

GPU dependencies are downloaded into ignored local build directories. Preparation validates archive contents and x64 DLL structure. DirectX Shader Compiler is copied from the archive's `bin/x64` directory without import changes. WineD3D's D3D11 DLL uses the PE import table to locate and rename its eight-byte DXGI import module to `nogi.dll`; the corresponding DXGI DLL bytes remain unchanged. WineD3D's existing command-stream event is selected on native Windows by clearing both optional `NtAlertThreadByThreadId` and `NtWaitForAlertByThreadId` lookup names in its readable data. This avoids unrelated Windows critical-section wakeups while retaining WineD3D's queue and worker. The original download remains unchanged in the cache; `tools/dependencies.py` contains the complete preparation change and rejects ambiguous probe layouts. GPU archives and DLLs have no fixed hash requirement. Vulkan uses the system loader and has no DXVK dependency.

Python build dependencies are pinned in `requirements.txt`; their packages retain their own licenses. FFmpeg/FFprobe, Visual Studio, Python and Rustup are user-installed build tools. Microsoft SimSun and SimHei are read from the user's Windows installation and are not redistributed. The accepted title correction inputs contain a small reconstructed background region and alpha masks; original logo/image RGB is read from the user's retail disc during the build.

Original game assets and the game itself remain the property of their respective rights holders. External translations, including English patches, are separate user-provided inputs. No original disc content or external translation is licensed by this repository.
