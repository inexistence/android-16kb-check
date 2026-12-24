"""Prepare or verify a release containing Google SDK AAC binaries and their manifest."""

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import zipfile

from aac_cache import (AacError, FETCH_ERRORS, PLATFORMS, candidates, digest,
                       download_verified_archive, extract_aac, fetch_index, host_identity,
                       platform_key, read_manifest, release_asset, verify_candidate, verify_digest)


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
            return False
        assets = work / "release"
        assets.mkdir()
        manifest = {}
        for key, (candidate, unchanged) in plan.items():
            host, _ = PLATFORMS[key]
            asset = release_asset(key)
            binary = assets / asset
            if unchanged:
                if tag:
                    download_asset(repository, tag, asset, previous_dir)
                archived = previous_dir / asset
                verify_digest(archived, previous[key]["sha256"])
                binary.write_bytes(archived.read_bytes())
            else:
                print(f"Checking complete Google ZIP for {key}: {candidate['version']}", flush=True)
                archive = download_verified_archive(candidate, work)
                with zipfile.ZipFile(archive) as package:
                    extract_aac(package, binary, host)
                archive.unlink()
            manifest[key] = dict(candidate, sha256=digest(binary), asset=asset)
        (assets / "manifest.json").write_text(
            json.dumps({"schema_version": 1, "platforms": manifest}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        assets.rename(output)
    print(f"Prepared {output}")
    return True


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
    check = commands.add_parser("verify")
    check.add_argument("directory", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            prepare(args.directory, args.github_repo, args.previous_dir)
        else:
            verify_release(args.directory)
    except FETCH_ERRORS as error:
        print(f"AAC release check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
