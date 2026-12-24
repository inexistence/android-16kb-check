"""Prepare or verify a release containing Google SDK AAC binaries and their manifest."""

import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

from aac_cache import (AacError, FETCH_ERRORS, PLATFORMS, candidates, digest,
                       download_verified_archive, extract_aac, fetch_index, host_identity,
                       platform_key, read_manifest, release_asset, verify_candidate, verify_digest)


RUNNERS = {
    "macosx-universal": "macos-latest",
    "linux-x86_64": "ubuntu-latest",
    "windows-x86_64": "windows-latest",
}


def latest_release(repository, directory):
    result = subprocess.run(
        ["gh", "release", "list", "--repo", repository, "--limit", "100",
         "--json", "tagName,isLatest"],
        check=True, capture_output=True, text=True, timeout=30)
    tag = next((item["tagName"] for item in json.loads(result.stdout) if item["isLatest"]), None)
    if tag:
        download_asset(repository, tag, "manifest.json", directory)
    return tag


def download_asset(repository, tag, filename, destination):
    subprocess.run(["gh", "release", "download", tag, "--repo", repository, "--pattern", filename,
                    "--dir", str(destination)], check=True, timeout=90)


def plan_release(index, previous):
    plan = {}
    for key, (host, arch) in PLATFORMS.items():
        packages = candidates(index, host, arch)
        if not packages:
            raise AacError(f"Google's SDK index has no Build Tools package for {key}")
        candidate = packages[0]
        previous_entry = previous.get(key)
        unchanged = previous_entry is not None and all(
            previous_entry.get(field) == candidate[field] for field in candidate)
        plan[key] = (candidate, unchanged)
    return plan


def prepare(output, repository=None, previous_dir=None):
    """Stage a release and return the platforms with changed AAC, or None if up to date."""
    if output.exists():
        raise AacError(f"Output already exists: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aac-release-", dir=output.parent) as workspace:
        work = Path(workspace)
        prior = work / "previous"
        prior.mkdir()
        tag = latest_release(repository, prior) if repository else None
        previous_dir = previous_dir or prior
        manifest_file = previous_dir / "manifest.json"
        previous = read_manifest(manifest_file) if tag or previous_dir != prior else {}
        plan = plan_release(fetch_index(), previous)
        if all(unchanged for _, unchanged in plan.values()):
            print("All platform archives match the last release.")
            return None
        assets = work / "release"
        assets.mkdir()
        manifest = {}
        changed_platforms = []
        for key, (candidate, unchanged) in plan.items():
            host, _ = PLATFORMS[key]
            asset = release_asset(key)
            binary = assets / asset
            if unchanged:
                if tag:
                    download_asset(repository, tag, asset, previous_dir)
                checksum = previous[key]["sha256"]
                shutil.copyfile(previous_dir / asset, binary)
                verify_digest(binary, checksum)
            else:
                print(f"Checking complete Google ZIP for {key}: {candidate['version']}", flush=True)
                archive = download_verified_archive(candidate, work)
                with zipfile.ZipFile(archive) as package:
                    extract_aac(package, binary, host)
                archive.unlink()
                checksum = digest(binary)
                if checksum != previous.get(key, {}).get("sha256"):
                    changed_platforms.append(key)
            manifest[key] = dict(candidate, sha256=checksum, asset=asset)
        (assets / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "platforms": manifest}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        assets.rename(output)
    print(f"Prepared {output}")
    return changed_platforms


def write_workflow_outputs(path, changed_platforms):
    runners = [RUNNERS[key] for key in changed_platforms or []]
    ready = "true" if changed_platforms is not None else "false"
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"release_ready={ready}\nrunners={json.dumps(runners)}\n")


def read_release_manifest(directory):
    manifest = read_manifest(directory / "manifest.json")
    if set(manifest) != set(PLATFORMS):
        raise AacError("Release manifest must contain all AAC platforms")
    return manifest


def verify_assets(directory):
    for entry in read_release_manifest(directory).values():
        verify_digest(directory / entry["asset"], entry["sha256"])
    print("Verified SHA-256 for all release assets.")


def write_release_notes(directory, notes_file):
    manifest = read_release_manifest(directory)
    versions = {key: manifest[key]["version"].removeprefix("build-tools;") for key in PLATFORMS}
    unique_versions = set(versions.values())
    notes = ["Prebuilt App Alignment Checker (AAC) for macOS, Linux x86-64, and Windows x86-64."]
    if len(unique_versions) == 1:
        title = f"AAC from Build Tools {next(iter(unique_versions))}"
    else:
        title = "AAC from multiple Build Tools versions"
        notes.extend(["", "| Platform | Build Tools version |", "| --- | --- |"])
        notes.extend(f"| `{key}` | `{version}` |" for key, version in versions.items())
    notes.extend(["", "See `manifest.json` for the original SDK archives and SHA-256 checksums."])
    notes_file.write_text("\n".join(notes) + "\n", encoding="utf-8")
    return title


def verify_release(directory):
    host, arch = host_identity()
    key = platform_key(host, arch)
    manifest = read_manifest(directory / "manifest.json")
    binary = (directory / release_asset(key)).resolve()
    verify_digest(binary, manifest[key]["sha256"])
    binary.chmod(0o755)
    if host == "macosx":
        subprocess.run(["lipo", str(binary), "-verify_arch", "arm64", "x86_64"],
                       check=True, timeout=20)
    with tempfile.TemporaryDirectory(prefix="aac-verify-") as directory:
        verify_candidate(binary, Path(directory))
    print(f"Verified {binary.name} on {host}/{arch}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare")
    build.add_argument("directory", type=Path)
    source = build.add_mutually_exclusive_group()
    source.add_argument("--github-repo", help="Use the current release as the previous snapshot")
    source.add_argument("--previous-dir", type=Path, help="Use a previous local release directory")
    build.add_argument("--github-output", type=Path, help="Append release and runner outputs for GitHub Actions")
    for command in ("verify", "verify-assets"):
        check = commands.add_parser(command)
        check.add_argument("directory", type=Path)
    notes = commands.add_parser("release-notes")
    notes.add_argument("directory", type=Path)
    notes.add_argument("notes_file", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            changed_platforms = prepare(args.directory, args.github_repo, args.previous_dir)
            if args.github_output is not None:
                write_workflow_outputs(args.github_output, changed_platforms)
        elif args.command == "verify":
            verify_release(args.directory)
        elif args.command == "verify-assets":
            verify_assets(args.directory)
        else:
            print(write_release_notes(args.directory, args.notes_file))
    except FETCH_ERRORS as error:
        print(f"AAC release check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
