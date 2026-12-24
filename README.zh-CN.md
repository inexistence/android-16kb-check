# Android 16 KB 兼容性检查

[English](README.md) | 简体中文

使用 Google 的 App Alignment Checker（AAC）检查 Android 构建产物的 16 KB 内存页兼容性。Python 源码直接维护在仓库中。GitHub Release 提供各平台的 AAC 可执行文件和 SHA-256 校验清单。

## 运行检查

需要 Python 3.10 或更高版本。克隆仓库后，在仓库根目录运行以下命令，并替换成自己的产物路径。脚本会根据 GitHub `origin` 找到最新的 Release 清单。

```sh
python3 check_16kb.py app-release.apk
python3 check_16kb.py app-release.aab app-release.apks --json
```

Windows 上可以使用 `py -3 check_16kb.py app-release.apk`。

| 模式 | 下载与校验 |
| --- | --- |
| `--auto` / `--source auto`（默认） | 读取 GitHub Release 清单，优先下载同一 Release 的 AAC。附件下载失败时改走 Google Range，两条路径都核对清单中的同一个 SHA-256。 |
| `--google` / `--source google` | 只访问 Google SDK 索引。缓存未命中时，下载完整 ZIP，核对 Google 公布的摘要后再提取 AAC。 |

```sh
python3 check_16kb.py --auto app-release.apk
python3 check_16kb.py --google app-release.apk
```

如果通过源码 ZIP 获取脚本，或仓库的 `origin` 不在 GitHub，可以用 `--github-repo OWNER/REPO` 或环境变量 `ANDROID_AAC_GITHUB_REPO` 指定信任的仓库。要固定版本，可以通过 `--manifest` 传入具体 Release 的清单 URL 或可信的本地清单：

```sh
python3 check_16kb.py --manifest /path/to/manifest.json app-release.apk
```

使用 GitHub Release 清单时，`--auto` 优先从清单对应的固定 Release 下载 AAC。使用本地清单或普通 HTTPS 清单时，直接尝试 Google Range。Range 失败后会校验完整 SDK ZIP 的官方摘要，再核对提取出的 AAC 的 SHA-256。**校验通过后才会执行和缓存。**

重复检查时复用已验证的缓存。清单取不到时，`--auto` 先尝试该清单对应的缓存，再尝试 Google 专用缓存。两份缓存都没有可用工具时，查询 Google SDK 索引并校验完整 ZIP。`--google` 只访问 Google SDK，并使用自己的缓存。`--offline` 只使用已验证的缓存。每个宿主平台和来源最多保留两条记录。默认目录为 macOS/Linux 上的 `${XDG_CACHE_HOME:-~/.cache}/android-aac` 和 Windows 上的 `%LOCALAPPDATA%\android-aac`。可用 `ANDROID_AAC_CACHE_DIR` 自定义。

| 输入 | 检查范围 |
| --- | --- |
| APK 或 APK Set（`.apks`） | APK 的 ZIP 对齐，以及原生库的 ELF LOAD、RELRO 检查 |
| AAB | 各模块原生库的 ELF LOAD、RELRO 检查 |
| SO 文件或目录 | 原生库的 ELF LOAD、RELRO 检查，也会递归扫描目录中支持的安装包 |

安装 `deapexer` 后也可检查 APEX。AAB 对应的 ZIP 对齐要检查最终生成的 APK。退出码 `0` 表示通过，`1` 表示存在不兼容项，`2` 表示检查未完成。静态检查通过后，仍需在 16 KB 设备或模拟器上验证应用行为。

## 发布与验证

GitHub Actions 每天在 UTC 03:17 检查 Google 官方 SDK 索引，也可以从默认分支手动触发。发现新版本，或现有版本的归档摘要变动时，发布流程会下载完整 ZIP，**先校验 Google 公布的大小与摘要，再提取 AAC**。归档未变的平台会从上一版 Release 复用 AAC，并重新核对 SHA-256。清单保留原始 Build Tools 版本号，也可能包含 SDK 预览版本。

发布前分别在 Linux x86-64、macOS 和 Windows x86-64 上运行回归检查，macOS 还会确认可执行文件包含两种架构切片。三个平台均通过后才发布。每个 Release 包含三个可执行文件和 `manifest.json`。清单记录各平台的 Build Tools 版本、原始归档名、大小、归档校验算法及摘要、附件名，以及 AAC 的 SHA-256。

在本地验证流程时，可以执行以下命令：

```sh
python3 -B -m unittest discover -s tests
python3 -B prepare_release.py prepare dist
python3 -B prepare_release.py verify dist
python3 -B check_16kb.py --manifest dist/manifest.json app-release.apk
# 用上一份本地清单验证上游未变化时的行为。
python3 -B prepare_release.py prepare next-dist --previous-dir dist
```

生成发布候选会实际下载 SDK 归档。本地验证会运行当前宿主平台的 AAC。GitHub 定时任务可能延迟，公开仓库长时间无活动时可能需要重新启用定时任务。Google 原始二进制适用 SDK 的分发条款及相应组件的许可。

参考资料：[Android 16 KB 兼容性指南](https://developer.android.com/guide/practices/page-sizes)、[Android SDK 条款](https://developer.android.com/studio/terms)、[GitHub 定时工作流](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)。
