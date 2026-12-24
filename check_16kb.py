#!/usr/bin/env python3
"""Cross-platform Android 16 KB checks using Google's official AAC."""

import argparse
import json
import lzma
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from aac_cache import (AacError, acquire, acquire_auto, digest, host_identity, platform_key,
                       read_manifest, verify_digest)

ABI64 = {"arm64-v8a", "x86_64", "riscv64"}
ARTIFACT_SUFFIXES = {".so", ".apk", ".aab", ".apks", ".apex"}
RESULT_LINE = re.compile(r"^\[\s*(PASS|FAIL|WARN)\s*\]\s+(.+)$")
ELF_RULES = ("LOAD Segments", "RELRO Segment")
ZIP_FAILURE = ": Zip alignment verification failed."


def record(path, rule, status, reason=""):
    return {"path": path, "rule": rule, "status": status, "reason": reason}


def safe_entry(name):
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or ".." in path.parts or
            "\\" in name or ":" in name or any(ord(char) < 32 for char in name)):
        raise ValueError(f"Unsafe archive entry: {name!r}")
    return path


def elf_magic(data):
    return data[:4] == b"\x7fELF"


def file_header(path):
    with path.open("rb") as stream:
        return stream.read(5)


def copy_artifact(source, destination):
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


class ScanInput:
    def __init__(self, root):
        self.root = root
        self.root.mkdir()
        self.expected = set()
        self.issues = []
        self.notes = []
        self.artifact_count = 0

    def expect_elf(self, logical, header, require_64=False):
        if require_64 or (elf_magic(header) and header[4:5] == b"\x02"):
            self.expected.update((logical, rule) for rule in ELF_RULES)
            if not elf_magic(header) or header[4:5] != b"\x02":
                self.issues.append(record(logical, "ELF", "INCOMPLETE",
                                          "Expected a valid 64-bit ELF header"))
        elif not elf_magic(header) or header[4:5] != b"\x01":
            self.issues.append(record(logical, "ELF", "INCOMPLETE", "Invalid ELF header"))

    def inspect_archive(self, source, logical, kind):
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            names = set()
            for entry in entries:
                path = safe_entry(entry.filename)
                if path in names:
                    raise ValueError(f"Duplicate archive entry: {entry.filename}")
                names.add(path)
                if entry.is_dir():
                    continue
                if kind == ".apks" and path.suffix == ".apk":
                    # Validate an APK before placing it in AAC's recursive input tree.
                    with tempfile.TemporaryDirectory(dir=self.root.parent) as directory:
                        extracted = Path(directory) / "split.apk"
                        with archive.open(entry) as contents, extracted.open("wb") as dest:
                            shutil.copyfileobj(contents, dest)
                        self.inspect_archive(extracted, f"{logical}/{path}", ".apk")
                        copy_artifact(extracted, self.root / logical / path)
                elif kind != ".apks" and path.suffix == ".so":
                    with archive.open(entry) as contents:
                        header = contents.read(5)
                    name = f"{logical}/{path}"
                    self.expect_elf(name, header, any(part in ABI64 for part in path.parts))
                    if kind == ".aab":
                        target = self.root / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.open(entry) as contents, target.open("wb") as dest:
                            shutil.copyfileobj(contents, dest)
            if kind == ".apk":
                self.expected.add((logical, "ZIP"))
            elif kind == ".apks" and not any(
                    not entry.is_dir() and PurePosixPath(entry.filename).suffix == ".apk"
                    for entry in entries):
                raise ValueError("APKS archive has no APKs")

    def add(self, source, logical):
        source = Path(source)
        logical = str(safe_entry(logical)).replace("\\", "/")
        try:
            if source.is_dir():
                for child in sorted(source.rglob("*")):
                    if child.is_symlink() or not child.is_file():
                        continue
                    if child.suffix.lower() in ARTIFACT_SUFFIXES or elf_magic(file_header(child)):
                        self.add(child, f"{logical}/{child.relative_to(source).as_posix()}")
                return
            if not source.is_file():
                raise ValueError("Input does not exist")
            self.artifact_count += 1
            kind = source.suffix.lower()
            if kind in (".apk", ".aab", ".apks"):
                self.inspect_archive(source, logical, kind)
                if kind == ".apk":
                    copy_artifact(source, self.root / logical)
                if kind == ".aab":
                    self.notes.append(f"{logical}: ELF checks; ZIP alignment applies to generated APKs")
            elif kind == ".apex":
                # APEX extraction requires the host deapexer tool.
                with tempfile.TemporaryDirectory(dir=self.root.parent) as extracted:
                    subprocess.run(["deapexer", "extract", str(source), extracted],
                                   check=True, capture_output=True, timeout=120)
                    self.add(Path(extracted), logical)
            else:
                header = file_header(source)
                self.expect_elf(logical, header, any(part in ABI64 for part in PurePosixPath(logical).parts))
                copy_artifact(source, self.root / logical)
        except (OSError, ValueError, RuntimeError, EOFError, struct.error,
                zipfile.BadZipFile, zlib.error, lzma.LZMAError,
                subprocess.SubprocessError) as error:
            self.issues.append(record(logical, "INPUT", "INCOMPLETE", str(error)))


def parse_aac(stdout, root_name):
    results = []
    for line in stdout.splitlines():
        match = RESULT_LINE.match(line.strip())
        if not match:
            if results and line.startswith(" ") and line.strip() and not line.strip().startswith(
                    ("NDK Version:", "Toolchain:", "|")) and not results[-1]["reason"]:
                results[-1]["reason"] = line.strip()
            continue
        status, body = match.groups()
        rule = "SCAN" if status == "WARN" else "ZIP"
        reason = ""
        for candidate in ELF_RULES:
            suffix = f" ({candidate})"
            if body.endswith(suffix):
                rule = candidate
                body = body[:-len(suffix)]
                break
        if body.endswith(ZIP_FAILURE):
            body = body[:-len(ZIP_FAILURE)]
            reason = ZIP_FAILURE[2:]
        path = body.replace("\\", "/")
        prefix = root_name + "/"
        if path.startswith(prefix):
            path = path[len(prefix):]
        if status == "WARN":
            status = "INCOMPLETE"
        results.append(record(path, rule, status, reason))
    return results


def run_scan(binary, prepared):
    results = list(prepared.issues)
    if prepared.artifact_count == 0:
        results.append(record("(input)", "SCAN", "INCOMPLETE", "No supported artifacts found"))
    raw = ""
    if any(prepared.root.iterdir()):
        try:
            proc = subprocess.run([str(binary), str(prepared.root)], capture_output=True, text=True,
                                  errors="replace", timeout=900)
            raw = proc.stdout
            if proc.stderr:
                raw += "\n" + proc.stderr
            parsed = parse_aac(proc.stdout, prepared.root.name)
            results.extend(parsed)
            if proc.returncode not in (0, 1) or (
                    proc.returncode == 1 and not any(item["status"] == "FAIL" for item in parsed)):
                results.append(record("(AAC)", "SCAN", "INCOMPLETE", f"AAC exited {proc.returncode}"))
        except (OSError, subprocess.SubprocessError) as error:
            results.append(record("(AAC)", "SCAN", "INCOMPLETE", str(error)))
    seen = {(item["path"], item["rule"]) for item in results}
    for path, rule in sorted(prepared.expected - seen):
        results.append(record(path, rule, "INCOMPLETE", "AAC did not report this expected check"))
    return results, raw


def scan(binary, inputs, folder):
    prepared = ScanInput(folder)
    for source, logical in inputs:
        prepared.add(source, logical)
    results, raw = run_scan(binary, prepared)
    return {"status": scan_status(results), "checks": results, "notes": prepared.notes,
            "raw": raw}


def scan_status(results):
    if any(item["status"] == "INCOMPLETE" for item in results):
        return "INCOMPLETE"
    if any(item["status"] == "FAIL" for item in results):
        return "FAIL"
    return "PASS"


def display_state(item, details=False):
    status = {"PASS": "ALIGNED", "FAIL": "UNALIGNED", "INCOMPLETE": "INCOMPLETE"}[item["status"]]
    text = f"{status}:{item['path']} [{item['rule']}]"
    if details and item["reason"]:
        text += " - " + " ".join(item["reason"].splitlines())
    return text


def failures(report):
    return sorted({display_state(item, details=True) for item in report["checks"]
                   if item["status"] != "PASS"})


def failed_report(error):
    return {"status": "INCOMPLETE", "checks": [record("(AAC)", "SCAN", "INCOMPLETE", str(error))],
            "notes": [], "raw": ""}


def exit_status(report):
    return {"PASS": 0, "FAIL": 1, "INCOMPLETE": 2}[report["status"]]


def print_result(report, metadata, as_json):
    if as_json:
        print(json.dumps({**report, "aac": metadata}, ensure_ascii=False, indent=2))
        return
    if metadata.get("cache_status") == "local":
        verification = "manifest verified" if metadata["manifest_verified"] else "user-supplied"
        print(f"AAC {metadata['version']} ({verification}) SHA-256 {metadata['sha256']}")
    elif metadata:
        print(f"AAC {metadata['version']} ({metadata['cache_status']}, "
              f"download: {metadata.get('download_mode', 'unknown')}) SHA-256 {metadata['sha256']}")
    if report["raw"]:
        print(report["raw"].rstrip())
    for note in report["notes"]:
        print(note)
    for issue in failures(report):
        print(issue)
    print(f"16 KB compatibility: {report['status']}")


def local_aac(path, manifest, workspace):
    source = Path(path).expanduser().resolve()
    if not source.is_file():
        raise AacError(f"Local AAC executable not found: {source}")
    binary = workspace / ("aac.exe" if os.name == "nt" else "aac")
    shutil.copyfile(source, binary)
    manifest_path = Path(manifest).expanduser() if manifest else source.with_name("manifest.json")
    manifest_found = bool(manifest) or manifest_path.exists()
    if manifest_found:
        key = platform_key(*host_identity())
        entry = read_manifest(manifest_path).get(key)
        if entry is None:
            raise AacError(f"Local manifest has no AAC for {key}")
        verify_digest(binary, entry["sha256"])
    else:
        entry = {"version": source.name, "sha256": digest(binary)}
    binary.chmod(0o755)
    return binary, dict(entry, cache_status="local", manifest_verified=manifest_found)


def standalone(args, workspace):
    metadata = {}
    try:
        if args.aac:
            binary, metadata = local_aac(args.aac, args.manifest, workspace)
        elif args.source == "google":
            binary, metadata = acquire(workspace, None, offline=args.offline)
        else:
            binary, metadata = acquire_auto(workspace, args.manifest, args.github_repo, offline=args.offline)
        names = set()
        inputs = []
        for path in args.inputs:
            source = Path(path).resolve()
            logical = source.name
            if logical in names:
                logical = f"{len(inputs) + 1}/{logical}"
            names.add(logical)
            inputs.append((source, logical))
        report = scan(binary, inputs, workspace / "scan")
    except (AacError, OSError, ValueError) as error:
        report = failed_report(error)
    print_result(report, metadata, args.json)
    return exit_status(report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", help="SO, APK, AAB, APKS, APEX or directory")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--source", choices=("auto", "google"), default="auto",
                      help="Prefer GitHub Release (default) or use the Google SDK index alone")
    mode.add_argument("--auto", dest="source", action="store_const", const="auto",
                      help="Alias for --source auto")
    mode.add_argument("--google", dest="source", action="store_const", const="google",
                      help="Alias for --source google")
    manifest = parser.add_mutually_exclusive_group()
    manifest.add_argument("--github-repo", help="Trusted GitHub owner/repository for the latest manifest")
    manifest.add_argument("--manifest", help="Trusted local manifest or HTTPS manifest URL")
    parser.add_argument("--aac", metavar="PATH", help="Run a local AAC with no downloads or cache access")
    parser.add_argument("--offline", action="store_true", help="Disable downloads and use a local AAC or cache")
    parser.add_argument("--json", action="store_true", help="Print structured results")
    args = parser.parse_args(argv)
    if args.aac and (args.source == "google" or args.github_repo):
        parser.error("--aac cannot be combined with Google-only mode or --github-repo")
    if args.source == "google" and (args.github_repo or args.manifest):
        parser.error("Google-only mode does not accept --github-repo or --manifest")
    with tempfile.TemporaryDirectory(prefix="android-16kb-") as directory:
        return standalone(args, Path(directory))


if __name__ == "__main__":
    sys.exit(main())
