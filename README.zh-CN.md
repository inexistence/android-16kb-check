# Android 16 KB 兼容性检查

[English](README.md) | 简体中文

使用 Google 的 App Alignment Checker（AAC）检查 Android 构建产物的 16 KB 内存页兼容性。

## 快速开始

- **[直接运行 AAC](#直接运行-aac)**。下载可执行文件即可检查 APK、ELF 文件（如 `libfoo.so`）或目录。
- **[使用 Python 脚本](#使用-python-脚本)**。适合检查 AAB 或 APKS、自动下载 AAC，或输出 JSON 报告。

### 直接运行 AAC

从[同一个 Release](https://github.com/inexistence/android-16kb-check/releases/latest) 下载对应平台的 AAC 和 `manifest.json`。根据清单核对可执行文件的 SHA-256 后，运行对应命令。AAC 可以离线运行，无需 Python 或本仓库源码。

**macOS**

```sh
chmod +x ./aac-macosx-universal
./aac-macosx-universal app-release.apk
```

**Linux x86-64**

```sh
chmod +x ./aac-linux-x86_64
./aac-linux-x86_64 app-release.apk
```

**Windows x86-64（PowerShell）**

```powershell
.\aac-windows-x86_64.exe .\app-release.apk
```

AAC 可以接收一个或多个 APK、ELF 文件（如 `libfoo.so`）或目录，并递归扫描目录。它会检查 APK 的 ZIP 对齐和 ELF 的 LOAD、RELRO。

### 使用 Python 脚本

需要 Python 3.10 或更高版本。克隆仓库或解压源码 ZIP 后，在源码目录运行以下命令，并替换成自己的产物路径。

```sh
python3 check_16kb.py app-release.apk
python3 check_16kb.py app-release.aab app-release.apks --json
```

Windows 上可以使用 `py -3 check_16kb.py app-release.apk`。

脚本默认会自动下载并校验 AAC。

## Python 脚本支持的输入

| 输入 | 检查范围 |
| --- | --- |
| APK 或 APK Set（`.apks`） | APK 的 ZIP 对齐，以及原生库的 ELF LOAD、RELRO 检查 |
| AAB | 各模块原生库的 ELF LOAD、RELRO 检查 |
| SO 文件或目录 | 原生库的 ELF LOAD、RELRO 检查，也会递归扫描目录中支持的安装包 |

通过 AOSP 的 `deapexer` 解包工具，脚本也可检查 APEX。如需检查由 AAB 生成的 APK 的 ZIP 对齐，请传入生成的 APK。

脚本退出码 `0` 表示通过，`1` 表示存在不兼容项，`2` 表示检查未完成。静态检查通过后，仍需在 16 KB 设备或模拟器上验证应用行为。

## 进阶用法

### AAC 来源与版本固定

| 模式 | 下载与校验 |
| --- | --- |
| `--auto` / `--source auto`（默认） | 读取 GitHub Release 清单，优先下载同一 Release 的 AAC。附件下载失败时改走 Google Range，两条路径都核对清单中的同一个 SHA-256。 |
| `--google` / `--source google` | 只访问 Google SDK 索引。缓存未命中时，下载完整 ZIP，核对 Google 公布的摘要后再提取 AAC。 |

```sh
python3 check_16kb.py --google app-release.apk
```

脚本依次使用 `--github-repo OWNER/REPO`、环境变量 `ANDROID_AAC_GITHUB_REPO` 或脚本仓库的 GitHub `origin` 查找 Release 清单。都未配置时，使用 `inexistence/android-16kb-check`。

要固定版本，可以用 `--manifest` 传入具体 Release 的清单 URL 或可信的本地清单。

```sh
python3 check_16kb.py --manifest /path/to/manifest.json app-release.apk
```

使用 GitHub Release 清单时，`--auto` 优先从清单对应的固定 Release 下载 AAC。使用本地清单或普通 HTTPS 清单时，直接尝试 Google Range。Range 失败后会校验完整 SDK ZIP 的官方摘要，再核对提取出的 AAC 的 SHA-256。**校验通过后才会执行和缓存。**

### 缓存与离线模式

重复检查时复用已验证的缓存。清单取不到时，`--auto` 先尝试该清单对应的缓存，再尝试 Google 专用缓存。两份缓存都没有可用工具时，查询 Google SDK 索引并校验完整 ZIP。`--google` 只访问 Google SDK，并使用自己的缓存。单独使用 `--offline` 时只读取已验证的缓存。

每个宿主平台和来源最多保留两条记录。默认目录为 macOS/Linux 上的 `${XDG_CACHE_HOME:-~/.cache}/android-aac` 和 Windows 上的 `%LOCALAPPDATA%\android-aac`。可用 `ANDROID_AAC_CACHE_DIR` 自定义。

### 用脚本运行本地 AAC

在有网的电脑上下载源码，以及同一个 Release 里的对应平台 AAC 和 `manifest.json`，再复制到离线电脑。把 AAC 和清单放在同一个目录，脚本会自动找到清单并核对 SHA-256。

```sh
python3 check_16kb.py --aac ./aac-macosx-universal app-release.apk
```

使用 `--aac` 时，脚本无需网络或缓存。清单放在其他目录时，用 `--manifest` 指定路径。如果手上只有已信任的 AAC（例如本地 Android SDK 提供的 AAC），脚本会将其标记为用户提供，并显示文件的 SHA-256。

## 发布维护

GitHub Actions 每周一在 UTC 03:17 检查 Google 官方 SDK 索引，也可以从默认分支手动触发。发现新版本，或现有版本的归档摘要变动时，发布流程会下载完整 ZIP，**先校验 Google 公布的大小与摘要，再提取 AAC**。归档未变的平台会从上一版 Release 复用 AAC，并重新核对 SHA-256。清单保留原始 Build Tools 版本号，也可能包含 SDK 预览版本。

每周定时运行时，单独的保活 job 会检查 `main` 的最新提交，只有超过 45 天才推送一个空提交。手动运行会跳过这个 job。

首次发布会在 Linux x86-64、macOS 和 Windows x86-64 上验证。后续只为 AAC 的 SHA-256 发生变化的平台启动 runner，继续运行三个 ELF 样本。macOS job 还会确认可执行文件包含两种架构切片。

如果 Build Tools 归档变了但 AAC 摘要相同，只更新清单里的归档信息。所需 runner 验证通过后，发布流程还会再次核对所有待发布 AAC 的 SHA-256。每个 Release 包含三个可执行文件和 `manifest.json`。清单记录各平台的 Build Tools 版本、原始归档名、大小、归档校验算法及摘要、附件名，以及 AAC 的 SHA-256。三个平台的 Build Tools 版本一致时，Release 标题会显示版本；版本不一致时，正文按平台列出。

在本地验证流程时，可以执行以下命令：

```sh
python3 -B -m unittest discover -s tests
python3 -B prepare_release.py prepare dist
python3 -B prepare_release.py verify dist
python3 -B prepare_release.py verify-assets dist
python3 -B check_16kb.py --manifest dist/manifest.json app-release.apk
# 用上一份本地清单验证上游未变化时的行为。
python3 -B prepare_release.py prepare next-dist --previous-dir dist
```

生成发布候选会实际下载 SDK 归档。本地验证会运行当前宿主平台的 AAC。Google 原始二进制适用 SDK 的分发条款及相应组件的许可。

参考资料：[Android 16 KB 兼容性指南](https://developer.android.com/guide/practices/page-sizes)、[Android SDK 条款](https://developer.android.com/studio/terms)。
