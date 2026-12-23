# SMT NINE Recomp

A native Windows port of **Shin Megami Tensei NINE** for the original Xbox, built with [xboxrecomp](https://github.com/sp00nznet/xboxrecomp). Game code is statically translated from your Japanese retail disc and compiled locally. The base build provides Japanese and can also include Chinese. The English option uses the RC3 translation by randomprojectsfactory, which you can install during the first build or import through Config.

This repository contains project source, configuration, patch rules and Chinese translation inputs. Supply your own supported Japanese ISO. Game executables, disc assets, generated game C, Microsoft fonts, saves and external translations are excluded from the repository and source archive. Separate release update assets contain programs for existing installations and, only for Chinese-enabled installations, the Chinese runtime image. Original Media, Japanese game images, settings and saves are excluded.

[中文说明](README.zh-CN.md) · [Build instructions](docs/BUILDING.md) · [Controls](docs/CONTROLS.md) · [Status and limits](docs/STATUS.md) · [Build validation](docs/VALIDATION.md) · [Third-party notices](THIRD_PARTY.md)

## System requirements

| Component | Requirement / verified scope |
| --- | --- |
| Operating system | Windows 10/11 x64 with the Windows Media Foundation WMV decoder for movie playback. |
| CPU | x86-64 processor. A minimum CPU model and runtime RAM requirement have not been established. |
| Graphics | Vulkan uses the system driver directly and requires **Vulkan 1.3** with the features listed in the [build guide](docs/BUILDING.md). D3D11 requests feature level **11_0**; D3D12 uses Microsoft D3D11On12 and needs a D3D12-capable driver. OpenGL uses the bundled WineD3D implementation. Supporting an API name alone does not guarantee correct rendering. |
| Graphics memory | **No certified minimum VRAM figure yet. 512 MiB configurations are not verified as supported.** On integrated GPUs, dedicated memory is only part of the available memory; the process budget and shared system memory also matter. |
| Initial settings | Start with **1× render scale, 4:3, 30 Hz**. Higher scales increase render-target memory; 4× has sixteen times the target pixels of 1×, not sixteen times the total application memory. |
| Local compilation | At least **15 GB free disk space** and **16 GB RAM recommended** for extraction and building. These are build recommendations, not a measured gameplay minimum. |

Local street samples with an AMD Ryzen 9 9950X and RTX 5090 exercised D3D11, Vulkan, OpenGL and D3D12; an AMD Radeon Graphics integrated adapter was additionally checked with D3D11. Japanese 1×, 4:3, 30 Hz samples ran around 29–31 FPS without the reported horizontal character gaps. [Measured process-memory samples](docs/VALIDATION.md#process-graphics-memory-samples) are recorded separately. This is a tested reference, not a minimum specification or a full-game guarantee. The exact reported female-player and restaurant scenes remain unverified.

For graphics reports, send `runtime/startup.log` from the affected run, your driver version and a nearby ordinary save. Fatal errors also create **`err.log` beside the game executable**; include it for crash reports. It retains the current run’s settings/log excerpts, error and native/guest diagnostic context. Successful launches and normal exits preserve the last fatal report; check its UTC timestamp. For DXGI-based backends, the log records dedicated/shared capacity and, where the selected runtime supports DXGI memory queries, process `current_bytes` and `budget_bytes` for local/nonlocal segments every five seconds while frames are presented. Unsupported DXGI queries are explicitly marked unavailable. The direct Vulkan backend currently reports its device/API selection without these DXGI memory measurements. Capacity, process usage and budget are different measurements; 512 MiB dedicated memory alone does not prove exhaustion. Translation layers can expose compatibility adapter names and capacity values, so include the GPU/driver information reported by Windows too. A new GUI launch replaces the log, so copy it before launching again.

Config offers Auto, Vulkan, OpenGL, D3D12 and D3D11. Auto tries **Vulkan → OpenGL → D3D12 → D3D11** on initialization errors. D3D12 reuses the existing D3D11 rendering code through [Microsoft D3D11On12](https://learn.microsoft.com/en-us/windows/win32/direct3d12/direct3d-11-on-12); it is not a separate native D3D12 renderer or a promise of lower memory usage.

## Build and run

### Update

- **Update the game, including imported English.** Save in game, then close the game and Config. Open **Updater.exe** in the game folder and choose **Update now**. The same step upgrades Updater.exe when needed. If you have English RC3 and the old window only lists Japanese and Chinese, let it finish, close it, then reopen **Updater.exe** and choose **Update now** for **Base game + English RC3**. Only download [Updater.exe](https://github.com/gymzatan/smt-nine-recomp/releases/latest/download/Updater.exe) separately if it is missing, then place it beside the top-level `smt9_recomp.exe`. No rebuild or ISO is needed.
- **Update the source or rebuild a custom translation.** Run `git pull`, then `.\update.cmd` in the original build environment.

Original game data, settings and ordinary saves are kept. All languages share ordinary saves in **`save/UDATA`**; back up the **`save`** folder or open it with **Config → Save folder**. Old saves are copied automatically on first use, with originals retained. Chinese-enabled installations also receive Chinese runtime text updates; Japanese-only installations do not. [Update details](docs/BUILDING.md#compiled-program-updates).

### First installation

Requires Windows x64, Python 3.14, Visual Studio 2022 C++ Build Tools including Windows SDK/CMake/Ninja, and Rustup. Only the optional Chinese build also requires FFmpeg/FFprobe on PATH and Windows Simplified Chinese supplemental fonts (SimSun and SimHei). See the build guide for the supported disc identity and tool setup.

```bat
git clone https://github.com/gymzatan/smt-nine-recomp.git
cd smt-nine-recomp
setup.cmd
build.cmd --iso "D:\Games\Shin Megami Tensei - Nine (Japan).iso"
Config.exe
smt9_recomp.exe
```

`--iso` automatically accepts bare XISO (`.xiso.iso` or `.iso`), full-disc ISO dumps, or an extracted original game folder containing `default.xbe` and `Media`. No conversion is needed; original game files are verified instead of requiring one whole-disc checksum. Folder contents are checked before copying into the build directory; the source folder is unchanged.

To include Chinese, add the option to the initial build command:

```bat
build.cmd --iso "D:\Games\Shin Megami Tensei - Nine (Japan).iso" --with-chinese
```

The build extracts and verifies the ISO, prepares native code and title resources, translates game functions with the pinned lifter, builds the DSP/runtime and compiles the game and Config. `--with-chinese` also builds Chinese scripts, fonts and subtitled movies through the existing writers. Without that option, those resource steps are skipped. Original movie audio is retained. No image-generation or translation service is called during a build.

The two executables are in the project root. Double-click `smt9_recomp.exe` to play and `Config.exe` for settings. Runtime paths follow the executable, so the folder can be moved to another drive while keeping its resources together. A standard build starts with an English settings interface and Japanese game text. Once the verified English import is ready, it becomes the default game language. Chinese-enabled builds default to Chinese, and saved game-language selections take precedence in both builds.

Config offers **Vertical synchronization (VSync)** beside the refresh-rate setting. It is off by default. Enable it to synchronize presentation with the monitor; the game's 30/60 Hz setting remains independent. Save and restart the game to apply it.

Config also offers **Graphics processing: Multithreaded (default) / Single-threaded**. Multithreaded processing runs the ordered graphics-command consumer alongside game execution. Single-threaded processing runs the same consumer on the game thread for comparison and troubleshooting; it does not set whole-process CPU affinity. Save and restart the game to apply it.

The default **English** game translation is the RC3 patch by randomprojectsfactory. In a locally built source checkout, open Config, choose **Import / update language…** and keep the language ID **English**. The importer builds the translated Windows executable with the tools from the original build. Select the upstream .xdelta patch, then the matching Japanese XISO. This route requires xdelta3 on PATH. You can also select the verified RC3 ISO. Once the import succeeds, Config selects English for you. Click **Save** and restart the game. Use **Updater.exe** for program fixes. Import again only to change the translation itself. Use a separate ID for another translation. [English patch and checksums](https://github.com/randomprojectsfactory/shin-megami-tensei-nine-english/releases/tag/v1.0.0-rc.3)

If Config reports that the installed Japanese file differs from the build, close the game and Config and run `Repair-English-Import.cmd` beside Config. It checks the local build record and only restores a missing or changed `runtime/native_game_jp.xbe` from verified Japanese data. It backs up a changed file under `runtime` before replacement. Retry the import. If it still fails, send `runtime/English-check.log` and `runtime/languages/English.import.log`. Keep disc images and game files private.

To install English during the first build, put `xdelta3` on PATH and pass the downloaded patch alongside the matching Japanese XISO.

```bat
build.cmd --iso "D:\Games\Shin Megami Tensei - Nine (Japan).xiso.iso" --english-patch "D:\Games\SMT-NINE-English-RC3.xdelta"
```

## Repository layout

| Directory | Contents |
| --- | --- |
| `game/` | Native host, Config, game-specific overrides and tests |
| `vendor/xboxrecomp/` | Pinned recompiler/runtime with the project's accepted changes |
| `config/` | Function identities, ABI, dependency downloads and code-generation edits |
| `translations/zh-CN/` | Chinese text, encoding and original-reference identities |
| `font_pipeline/`, `localization/`, `writers/` | Existing font, subtitle and text builders |
| `patches/` | Rebuildable title corrections and staff-list edits |
| `reference/` | DSP and resampler dependency source |
| `tools/` | Disc-to-native-build integration |
| `data/`, `runtime/`, `backends/`, `build/` | Ignored local inputs and generated outputs |

## Project status

The project owner has successfully playtested the final battle through the ending, with no issues reported in that tested route. Intermediate chapters, scenes and routes have not yet been fully tested and are the main remaining gameplay coverage gap. Existing verification also covers startup, ordinary saving/loading, movies, street navigation, shops, story battles, RTS tutorials and chapter two entry.

Display options include multiple aspect ratios, resolution scales, 30/60 Hz, and Vulkan/OpenGL/D3D12/D3D11 selection. Exact-executable instant checkpoints, pause and screenshots are supported. Testing of the final battle and ending does not establish complete coverage of every route or stable 60 FPS on every configuration; see the [current status](docs/STATUS.md).

## License and credits

Project-authored code and Chinese translation inputs are provided under the MIT license. Third-party components retain their own licenses, including LGPL portions of xboxrecomp/WineD3D; see `THIRD_PARTY.md` and the retained notices. SimSun and SimHei are read from the user's Windows installation and are not redistributed. Shin Megami Tensei NINE and its original assets belong to their respective rights holders. This is an independent fan project.

## Custom controls

Open **Config → Bindings**, select one of the 24 Xbox game actions, then choose or capture its keyboard key and XInput controller input independently. This includes both sticks' directions and clicks, the D-pad, face buttons, Start/Back and the original Xbox White/Black/L/R buttons. **Unbound** disables that input; **Restore defaults** restores the original profile. Choose Apply, then Save in the main window. Changes take effect next launch and are stored in `runtime/NINE.ini`; program updates preserve them.

Stick directions can be reassigned or reversed. Analog stick magnitudes and trigger pressure are retained when mapping to analog actions; physical input still requires the game's foreground window. F1–F5, F8 and F9 retain their existing checkpoint/screenshot/pause functions and cannot be assigned as gameplay keys. The Controls help and documentation show the default profile. [Full control instructions](docs/CONTROLS.md).
