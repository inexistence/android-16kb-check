# Android 16 KB Check

English | [简体中文](README.zh-CN.md)

Check Android artifacts for 16 KB page-size compatibility using Google's
App Alignment Checker (AAC).

## Quick start

- **[Run AAC directly](#run-aac-directly)** for APKs, ELF binaries such as `libfoo.so`, or directories. Only the executable is needed to run the check.
- **[Use the Python script](#use-the-python-script)** for AAB or APKS inputs, automatic AAC downloads, or JSON reports.

### Run AAC directly

Download the AAC executable for your platform and `manifest.json` from the
[same Release](https://github.com/inexistence/android-16kb-check/releases/latest).
Check the executable's SHA-256 against the manifest, then run the matching
command. AAC can run offline without Python or this repository's source files.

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

**Windows x86-64 (PowerShell)**

```powershell
.\aac-windows-x86_64.exe .\app-release.apk
```

AAC accepts one or more APKs, ELF binaries such as `libfoo.so`, or directories
to scan recursively. It checks APK ZIP alignment and ELF LOAD/RELRO.

### Use the Python script

Use Python 3.10 or later. Clone this repository or extract its source ZIP,
then run these commands from the source directory with your artifact paths.

```sh
python3 check_16kb.py app-release.apk
python3 check_16kb.py app-release.aab app-release.apks --json
```

On Windows, use `py -3 check_16kb.py app-release.apk`.

The script downloads and verifies AAC automatically by default.

## Inputs supported by the Python script

| Input | Checks |
| --- | --- |
| APK or APK Set (`.apks`) | APK ZIP alignment and native ELF LOAD/RELRO |
| AAB | Native ELF LOAD/RELRO across modules |
| SO file or directory | Native ELF LOAD/RELRO; supported packages in directories are scanned recursively |

APEX inputs require the AOSP extraction tool `deapexer`. To check APK ZIP
alignment for an AAB, scan the APKs generated from it.

The script returns `0` for pass, `1` for incompatible, and `2` for incomplete.
After a static pass, test app behavior on a 16 KB device or emulator.

## Advanced usage

### AAC sources and version pinning

| Mode | Source and verification |
| --- | --- |
| `--auto` / `--source auto` (default) | Read the GitHub Release manifest and prefer the matching Release asset. If the asset fails, try Google Range. Both paths check the same manifest SHA-256. |
| `--google` / `--source google` | Use only Google's SDK index. On a cache miss, verify the complete ZIP against Google's checksum before extracting AAC. |

```sh
python3 check_16kb.py --google app-release.apk
```

The GitHub repository is selected from `--github-repo OWNER/REPO`,
`ANDROID_AAC_GITHUB_REPO`, or the GitHub `origin` of the script's clone, in that
order. Without any of those, the script uses `inexistence/android-16kb-check`.
To pin a release, pass its versioned manifest URL or a trusted local manifest:

```sh
python3 check_16kb.py --manifest /path/to/manifest.json app-release.apk
```

For a GitHub Release manifest, `--auto` uses the AAC asset from that same
versioned release. With a local manifest or a non-Release URL, it goes directly
to Google Range. If Range fails, the full SDK ZIP is checked against Google's
archive checksum and the extracted AAC against the manifest's SHA-256. A
binary must pass the relevant checks before it can run or enter the cache.

### Cache and offline mode

Repeat runs use the verified AAC cache. If the manifest is unavailable,
`--auto` first tries its manifest cache, then the Google-only cache. With
neither cache available, it verifies the complete ZIP from the Google SDK
index. `--google` only uses the Google SDK index and its own cache. Use
`--offline` without `--aac` to require a verified cache. Each cache retains two
entries per host and source. The cache lives under
`${XDG_CACHE_HOME:-~/.cache}/android-aac` on macOS/Linux and
`%LOCALAPPDATA%\android-aac` on Windows. Set `ANDROID_AAC_CACHE_DIR` to override it.

### Use a local AAC with the script

For an offline machine with an empty cache, copy the source files, the AAC
for that machine, and `manifest.json` from the same Release. Keep the AAC and
manifest in the same directory. The script finds the manifest and verifies
the AAC SHA-256 before running.

```sh
python3 check_16kb.py --aac ./aac-macosx-universal app-release.apk
```

`--aac` runs without network or cache access. Use `--manifest` if the local
manifest is elsewhere. If you have only a trusted AAC, such as one from a
local Android SDK, the script reports its SHA-256 as a user-supplied binary.

## Release maintenance

GitHub Actions checks the official SDK index every Monday at 03:17 UTC. You
can also run it manually on the default branch. A new version or a change
to an existing archive checksum causes a full ZIP download. The publisher
checks the Google archive size and digest **before extraction**. Unchanged
platform binaries are reused from the previous release after rechecking
their SHA-256. SDK preview revisions are eligible and are identified by
their original Build Tools version in the manifest.

The scheduled run also checks the age of the latest commit on `main`. A
separate job pushes an empty commit only if it is older than 45 days.
Manual runs skip this job.

The first release runs native regression checks on Linux x86-64, macOS and
Windows x86-64. Subsequent releases run the three ELF test cases only on
platforms whose AAC SHA-256 changed. The macOS job also checks both
architecture slices. A Build Tools archive change with the same AAC digest
updates the manifest without starting a native runner for that platform.
The workflow publishes after the required runner checks pass and it verifies
the SHA-256 of every staged AAC. Each Release contains three executables and
`manifest.json`. The manifest records each platform's
Build Tools version, original Google archive name, size, archive checksum
algorithm and value, asset name, and AAC SHA-256. When the Build Tools version
matches across platforms, it appears in the Release title. When versions
differ, the Release notes list the version for each platform.

To verify locally without publishing:

```sh
python3 -B -m unittest discover -s tests
python3 -B prepare_release.py prepare dist
python3 -B prepare_release.py verify dist
python3 -B prepare_release.py verify-assets dist
python3 -B check_16kb.py --manifest dist/manifest.json app-release.apk
# Check the unchanged case against the previous local snapshot.
python3 -B prepare_release.py prepare next-dist --previous-dir dist
```

Preparing a snapshot performs a real SDK download. Local verification executes
the candidate for the current host. The SDK's distribution terms and component
licenses apply to the original Google binaries.

Further reading: [Android 16 KB compatibility](https://developer.android.com/guide/practices/page-sizes)
and [Android SDK terms](https://developer.android.com/studio/terms).
