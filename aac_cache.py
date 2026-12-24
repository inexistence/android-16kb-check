"""Resolve, verify and cache Google's host App Alignment Checker (AAC)."""

import contextlib
import hashlib
import http.client
import io
import json
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path

REPOSITORY = "https://dl.google.com/android/repository/"
INDEX = REPOSITORY + "repository2-1.xml"
PACKAGE = re.compile(r"build-tools;(\d+)\.(\d+)\.(\d+)(?:-rc(\d+))?")
SHA256 = re.compile(r"[a-f0-9]{64}")
MAX_AAC_SIZE = 32 * 1024 * 1024
DEFAULT_GITHUB_REPO = "inexistence/android-16kb-check"
GITHUB_REPO = r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+"
RELEASE_TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
PLATFORMS = {
    "macosx-universal": ("macosx", "arm64"),
    "linux-x86_64": ("linux", "x86_64"),
    "windows-x86_64": ("windows", "x86_64"),
}


class AacError(Exception):
    """An AAC version could not be acquired or verified."""


class ManifestUnavailable(AacError):
    """The trusted manifest could not be retrieved."""


class CacheMiss(AacError):
    """No verified AAC is available offline."""


FETCH_ERRORS = (OSError, ValueError, AacError, zipfile.BadZipFile, EOFError, RuntimeError,
                struct.error, zlib.error, http.client.HTTPException, subprocess.SubprocessError,
                ET.ParseError)


def require_https(url):
    if urlsplit(url).scheme != "https":
        raise AacError("AAC downloads require HTTPS")


class HttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


HTTPS_OPENER = urllib.request.build_opener(HttpsRedirectHandler())


def open_https(request, *, timeout):
    require_https(request.full_url if isinstance(request, urllib.request.Request) else request)
    return HTTPS_OPENER.open(request, timeout=timeout)


def digest(path, algorithm="sha256"):
    result = hashlib.new(algorithm)
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def host_identity():
    system = platform.system()
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "aarch64": "arm64", "x64": "x86_64"}.get(arch, arch)
    host = {"Darwin": "macosx", "Linux": "linux", "Windows": "windows"}.get(system)
    if not host or arch not in ("arm64", "x86_64"):
        raise AacError(f"Unsupported AAC host: {system}/{arch}")
    return host, arch


def cache_root():
    if os.environ.get("ANDROID_AAC_CACHE_DIR"):
        return Path(os.environ["ANDROID_AAC_CACHE_DIR"])
    if platform.system() == "Windows":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "android-aac"
    return Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache"))) / "android-aac"


@contextlib.contextmanager
def cache_lock(folder):
    """Lock the persistent cache while downloading, snapshotting or pruning."""
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "lock").open("a+b") as lock:
        if platform.system() == "Windows":
            import msvcrt
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            deadline = time.monotonic() + 300
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise AacError("Timed out acquiring AAC cache lock")
                    time.sleep(0.25)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def fetch_index():
    with open_https(INDEX, timeout=30) as response:
        return response.read()


def candidates(xml, host, arch, version=None):
    packages = []
    for package in ET.fromstring(xml):
        path = package.get("path", "")
        match = PACKAGE.fullmatch(path)
        if not match or (version and path != version):
            continue
        major, minor, micro, preview = match.groups()
        order = (int(major), int(minor), int(micro), preview is None, int(preview or 0))
        for archive in package.findall("archives/archive"):
            if archive.findtext("host-os") != host:
                continue
            archive_arch = archive.findtext("host-arch")
            if archive_arch:
                archive_arch = {"aarch64": "arm64", "amd64": "x86_64", "x64": "x86_64"}.get(
                    archive_arch.lower(), archive_arch.lower())
                if archive_arch != arch:
                    continue
            elif arch != "x86_64" and host != "macosx":
                # Current unqualified Linux/Windows SDK archives are x86-64.
                continue
            name = archive.findtext("complete/url", "")
            checksum = archive.find("complete/checksum")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+\.zip", name) or checksum is None:
                continue
            algorithm = checksum.get("type", "sha1").lower().replace("-", "")
            value = (checksum.text or "").strip().lower()
            expected_length = {"sha1": 40, "sha256": 64}.get(algorithm)
            if not expected_length or not re.fullmatch(rf"[a-f0-9]{{{expected_length}}}", value):
                continue
            packages.append((order, {
                "version": path, "archive": name, "archive_checksum": value,
                "algorithm": algorithm, "size": int(archive.findtext("complete/size", "0")),
            }))
    return [item for _, item in sorted(packages, key=lambda entry: entry[0], reverse=True)]


def executable_name(host):
    return "aac.exe" if host == "windows" else "aac"


def binary_path(folder, entry, host):
    checksum = entry.get("sha256", "")
    if not SHA256.fullmatch(checksum):
        raise AacError("Invalid AAC cache checksum")
    return folder / ("aac-" + checksum + (".exe" if host == "windows" else ""))


def valid_entries(folder, entries, host):
    verified = []
    for entry in entries:
        if not isinstance(entry, dict) or not all(
                isinstance(entry.get(key), str) for key in ("version", "archive_checksum", "sha256")):
            continue
        try:
            path = binary_path(folder, entry, host)
            if path.is_file() and digest(path) == entry["sha256"]:
                verified.append(entry)
        except (OSError, AacError):
            continue
    return verified


def read_state(folder):
    try:
        data = json.loads((folder / "state.json").read_text(encoding="utf-8"))
        if not isinstance(data.get("entries"), list):
            raise ValueError("Invalid cache state")
        return data
    except (OSError, ValueError, AttributeError):
        return {"entries": []}


def save_state(folder, entries, host):
    # At most two verified versions. Active scans use a private executable copy.
    entries = entries[:2]
    temporary = folder / "state.tmp"
    temporary.write_text(json.dumps({"entries": entries}, indent=2), encoding="utf-8")
    temporary.replace(folder / "state.json")
    retained = {binary_path(folder, entry, host) for entry in entries}
    for path in folder.glob("aac-*"):
        suffix = ".exe" if host == "windows" else ""
        if re.fullmatch(r"aac-[a-f0-9]{64}" + re.escape(suffix), path.name) and path not in retained:
            path.unlink()


def fixture_elf(load_alignment=0x4000, relro_end=0x8000):
    """Small synthetic ELF64 with independent LOAD and RELRO validation cases."""
    data = bytearray(0x9000)
    names = b"\0.data.rel.ro\0.data\0.shstrtab\0"
    data[0x200:0x200 + len(names)] = names
    relro_size = relro_end - 0x4000
    phdrs = [
        (1, 5, 0, 0, 0, 0x1000, 0x1000, 0x4000),
        (1, 6, 0x4000, 0x4000, 0x4000, 0x5000, 0x5000, load_alignment),
        (0x6474e552, 4, 0x4000, 0x4000, 0x4000, relro_size, relro_size, 1),
    ]
    shdrs = [
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (1, 1, 3, 0x4000, 0x4000, 0x1000, 0, 0, 8, 0),
        (14, 1, 3, relro_end, relro_end, 0x100, 0, 0, 8, 0),
        (20, 3, 0, 0, 0x200, len(names), 0, 0, 1, 0),
    ]
    struct.pack_into("<16sHHIQQQIHHHHHH", data, 0, b"\x7fELF\x02\x01\x01" + b"\0" * 9,
                     3, 183, 1, 0, 64, 0x300, 0, 64, 56, len(phdrs), 64, len(shdrs), 3)
    for index, header in enumerate(phdrs):
        struct.pack_into("<II6Q", data, 64 + index * 56, *header)
    for index, header in enumerate(shdrs):
        struct.pack_into("<II4QII2Q", data, 0x300 + index * 64, *header)
    return data


def verify_candidate(binary, staging):
    cases = {
        "aligned.so": (fixture_elf(), "PASS", "PASS"),
        "later-load.so": (fixture_elf(load_alignment=0x1000), "FAIL", "PASS"),
        "relro.so": (fixture_elf(relro_end=0x5000), "PASS", "FAIL"),
    }
    for name, (data, load, relro) in cases.items():
        file = staging / name
        file.write_bytes(data)
        result = subprocess.run([str(binary), str(file)], capture_output=True, text=True,
                                errors="replace", timeout=20)
        expected = 0 if load == relro == "PASS" else 1
        if (result.returncode != expected or
                f"[ {load} ] {name} (LOAD Segments)" not in result.stdout or
                f"[ {relro} ] {name} (RELRO Segment)" not in result.stdout):
            raise AacError(f"AAC regression check failed: {name}")


class HttpRangeReader(io.RawIOBase):
    """Seekable read-only ZIP source backed by conditional HTTP byte ranges."""

    MAX_READ = 16 * 1024 * 1024

    def __init__(self, url, size):
        super().__init__()
        if size <= 0:
            raise AacError("SDK archive size is unavailable for Range download")
        self.url = url
        self.size = size
        self.position = 0
        self.bytes_read = 0
        self.validator_name = None
        self.validator = None

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        if self.closed:
            raise ValueError("Range reader is closed")
        if whence == os.SEEK_CUR:
            offset += self.position
        elif whence == os.SEEK_END:
            offset += self.size
        elif whence != os.SEEK_SET:
            raise ValueError("Invalid seek mode")
        if offset < 0:
            raise OSError("Negative ZIP seek")
        self.position = offset
        return offset

    def read(self, size=-1):
        if self.closed:
            raise ValueError("Range reader is closed")
        available = max(0, self.size - self.position)
        length = available if size < 0 else min(size, available)
        if length == 0:
            return b""
        if length > self.MAX_READ:
            raise AacError("ZIP range is too large; use full archive download")

        start = self.position
        end = start + length - 1
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        if self.validator:
            headers["If-Range"] = self.validator
        with open_https(urllib.request.Request(self.url, headers=headers), timeout=30) as response:
            if response.status != 206:
                raise AacError(f"Server did not honor HTTP Range (HTTP {response.status})")
            if response.headers.get("Content-Range") != f"bytes {start}-{end}/{self.size}":
                raise AacError("Unexpected SDK archive Content-Range")
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            if encoding != "identity":
                raise AacError("Unexpected encoding for SDK archive range")
            if self.validator_name:
                if response.headers.get(self.validator_name) != self.validator:
                    raise AacError("SDK archive changed during Range download")
            else:
                etag = response.headers.get("ETag")
                if etag and not etag.startswith("W/"):
                    self.validator_name, self.validator = "ETag", etag
                else:
                    last_modified = response.headers.get("Last-Modified")
                    if not last_modified:
                        raise AacError("SDK archive has no Range consistency validator")
                    self.validator_name, self.validator = "Last-Modified", last_modified
            data = response.read(length + 1)
        if len(data) != length:
            raise AacError("Incomplete SDK archive range")
        self.bytes_read += len(data)
        self.position += length
        return data


def platform_key(host, arch):
    key = "macosx-universal" if host == "macosx" else f"{host}-{arch}"
    if key not in PLATFORMS:
        raise AacError(f"No published AAC for {host}/{arch}")
    return key


def release_asset(platform_id):
    return f"aac-{platform_id}" + (".exe" if platform_id.startswith("windows-") else "")


def manifest_source(location=None, repository=None):
    if location:
        parsed = urlsplit(location)
        if not parsed.scheme or os.name == "nt" and len(parsed.scheme) == 1:
            return Path(location).expanduser().resolve()
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise AacError("The manifest URL must use HTTPS")
        return location
    repository = repository or os.environ.get("ANDROID_AAC_GITHUB_REPO")
    source_dir = Path(__file__).resolve().parent
    if not repository and (source_dir / ".git").exists():
        try:
            origin = subprocess.check_output(
                ["git", "-C", str(source_dir), "remote", "get-url", "origin"],
                stderr=subprocess.DEVNULL, text=True, timeout=5).strip()
        except (OSError, subprocess.SubprocessError):
            origin = ""
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                             r"([\w.-]+/[\w.-]+?)(?:\.git)?/?", origin)
        if match:
            repository = match[1]
    repository = repository or DEFAULT_GITHUB_REPO
    if not re.fullmatch(GITHUB_REPO, repository):
        raise AacError("Specify a trusted --github-repo OWNER/REPO or --manifest")
    return f"https://github.com/{repository}/releases/latest/download/manifest.json"


def validate_manifest(data):
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise AacError("Unsupported AAC manifest schema")
    releases = data.get("platforms")
    if not isinstance(releases, dict) or not releases:
        raise AacError("AAC manifest has no platforms")
    for key, item in releases.items():
        if key not in PLATFORMS or not isinstance(item, dict):
            raise AacError("Invalid platform in AAC manifest")
        sizes = {"sha1": 40, "sha256": 64}
        width = sizes.get(item.get("algorithm")) if isinstance(item.get("algorithm"), str) else None
        fields = {"version": PACKAGE, "archive": re.compile(r"build-tools_[A-Za-z0-9_.-]+\.zip"),
                  "archive_checksum": re.compile(rf"[a-f0-9]{{{width or 0}}}"), "sha256": SHA256}
        if (not width
                or any(not isinstance(item.get(name), str) or not regex.fullmatch(item[name])
                       for name, regex in fields.items())
                or type(item.get("size")) is not int or item["size"] <= 0
                or item.get("asset") != release_asset(key)):
            raise AacError(f"Invalid AAC manifest entry for {key}")
    return releases


def read_json(source, limit):
    if isinstance(source, Path):
        stream = source.open("rb")
    else:
        stream = open_https(source, timeout=20)
    with stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise AacError("AAC metadata exceeds size limit")
    return json.loads(data)


def read_manifest(source):
    return validate_manifest(read_json(source, 64 * 1024))


def release_manifest(source):
    """Return the manifest and the versioned base URL for its GitHub assets, if any."""
    url = str(source)
    latest = re.fullmatch(rf"https://github\.com/({GITHUB_REPO})/releases/latest/download/manifest\.json", url)
    pinned = re.fullmatch(rf"(https://github\.com/{GITHUB_REPO}/releases/download/{RELEASE_TAG})/manifest\.json", url)
    try:
        if latest:
            repository = latest[1]
            releases_url = f"https://github.com/{repository}/releases"
            with open_https(releases_url + "/latest", timeout=20) as release:
                target = release.geturl()
            tag = re.fullmatch(rf"{re.escape(releases_url)}/tag/({RELEASE_TAG})", target, re.IGNORECASE)
            if not tag:
                raise ManifestUnavailable("GitHub repository has no resolvable latest AAC release")
            base = f"{releases_url}/download/{tag[1]}"
            return read_manifest(base + "/manifest.json"), base
        return read_manifest(source), pinned[1] if pinned else None
    except (OSError, http.client.HTTPException) as error:
        raise ManifestUnavailable(f"Cannot retrieve the trusted AAC manifest: {error}") from error


def extract_aac(package, destination, host):
    entries = [entry for entry in package.infolist()
               if not entry.is_dir() and entry.filename.rsplit("/", 1)[-1] == executable_name(host)]
    if len(entries) != 1:
        raise AacError("Expected exactly one AAC executable in the Google SDK archive")
    entry = entries[0]
    if not 0 < entry.file_size <= MAX_AAC_SIZE:
        raise AacError("Invalid AAC ZIP entry size")
    with package.open(entry) as source, destination.open("wb") as output:
        shutil.copyfileobj(source, output, 1024 * 1024)
    if destination.stat().st_size != entry.file_size:
        raise AacError("AAC ZIP entry size mismatch")
    return destination


def download_verified_archive(candidate, staging):
    archive = staging / "build-tools.zip"
    expected = candidate["size"]
    if expected <= 0:
        raise AacError("Missing Google SDK archive size")
    hasher = hashlib.new(candidate["algorithm"])
    size = 0
    with open_https(REPOSITORY + candidate["archive"], timeout=90) as response:
        with archive.open("wb") as output:
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                size += len(chunk)
                if size > expected:
                    raise AacError("Google SDK archive exceeds declared size")
                hasher.update(chunk)
                output.write(chunk)
    if size != expected or hasher.hexdigest() != candidate["archive_checksum"]:
        raise AacError("Google SDK archive checksum or size mismatch")
    return archive


def verify_digest(binary, expected):
    if digest(binary) != expected:
        raise AacError("AAC SHA-256 does not match the trusted manifest")


def download_full_binary(candidate, staging, host):
    archive = download_verified_archive(candidate, staging)
    binary = staging / executable_name(host)
    with zipfile.ZipFile(archive) as package:
        extract_aac(package, binary, host)
    return binary, "full", candidate["size"]


def download_release_binary(candidate, binary, release_base):
    size = 0
    with open_https(f"{release_base}/{candidate['asset']}", timeout=30) as response:
        with binary.open("wb") as output:
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                size += len(chunk)
                if size > MAX_AAC_SIZE:
                    raise AacError("GitHub AAC asset exceeds size limit")
                output.write(chunk)
    verify_digest(binary, candidate["sha256"])
    return binary, "github", size


def download_client_binary(candidate, staging, host, release_base=None):
    binary = staging / executable_name(host)
    if release_base:
        try:
            return download_release_binary(candidate, binary, release_base)
        except FETCH_ERRORS as error:
            print(f"GitHub AAC download failed ({error}); trying Google Range", file=sys.stderr)
    try:
        with HttpRangeReader(REPOSITORY + candidate["archive"], candidate["size"]) as source:
            with zipfile.ZipFile(source) as package:
                extract_aac(package, binary, host)
            verify_digest(binary, candidate["sha256"])
            return binary, "range", source.bytes_read
    except FETCH_ERRORS as error:
        print(f"AAC Range download failed ({error}); verifying the full SDK ZIP", file=sys.stderr)
    binary, mode, size = download_full_binary(candidate, staging, host)
    verify_digest(binary, candidate["sha256"])
    return binary, mode, size


def snapshot(folder, entry, host, work_dir, cache_status):
    destination = work_dir / executable_name(host)
    shutil.copy2(binary_path(folder, entry, host), destination)
    destination.chmod(0o755)
    return destination, dict(entry, cache_status=cache_status)


def acquire(work_dir, source, cache_dir=None, offline=False):
    """Use the trusted manifest at source, or Google's SDK index when source is None."""
    work_dir.mkdir(parents=True, exist_ok=True)
    host, arch = host_identity()
    key = platform_key(host, arch)
    base = cache_dir or cache_root()
    google_only = source is None
    if google_only:
        base = base / "google"
    else:
        identity = hashlib.sha256(str(source).encode()).hexdigest()
        base = base / "manifests" / identity
    folder = base / f"{host}-{arch}"
    with cache_lock(folder):
        for path in folder.glob("download-*"):
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
        entries = valid_entries(folder, read_state(folder)["entries"], host)
        if offline:
            if entries:
                return snapshot(folder, entries[0], host, work_dir, "offline")
            raise CacheMiss("No verified AAC in the offline cache")
        if google_only:
            try:
                available = candidates(fetch_index(), host, arch)
                if not available:
                    raise AacError(f"The Google SDK index has no Build Tools for {key}")
                candidate = available[0]
            except FETCH_ERRORS as error:
                if entries:
                    print(f"Google SDK index unavailable; using verified cache: {error}", file=sys.stderr)
                    return snapshot(folder, entries[0], host, work_dir, "index-fallback")
                raise AacError(f"Cannot use the Google SDK index: {error}") from error
        else:
            try:
                manifest, release_base = release_manifest(source)
            except ManifestUnavailable as error:
                if not entries:
                    raise
                print(f"AAC manifest unavailable; using verified cache: {error}", file=sys.stderr)
                return snapshot(folder, entries[0], host, work_dir, "manifest-fallback")
            if key not in manifest:
                raise AacError(f"The AAC manifest has no binary for {key}")
            candidate = manifest[key]
        existing = next((entry for entry in entries if all(
            entry.get(name) == value for name, value in candidate.items())), None)
        if existing:
            if existing != entries[0]:
                save_state(folder, [existing] + [entry for entry in entries if entry != existing], host)
            return snapshot(folder, existing, host, work_dir, "cache")
        with tempfile.TemporaryDirectory(prefix="download-", dir=folder) as directory:
            staging = Path(directory)
            try:
                if google_only:
                    binary, mode, downloaded = download_full_binary(candidate, staging, host)
                else:
                    binary, mode, downloaded = download_client_binary(candidate, staging, host, release_base)
                binary.chmod(0o755)
                verify_candidate(binary, staging)
            except FETCH_ERRORS as error:
                raise AacError(f"Cannot obtain or validate AAC: {error}") from error
            entry = dict(candidate, sha256=digest(binary), download_mode=mode, download_bytes=downloaded)
            binary.replace(binary_path(folder, entry, host))
            save_state(folder, [entry] + entries, host)
            return snapshot(folder, entry, host, work_dir, "download")


def acquire_auto(work_dir, manifest=None, repository=None, cache_dir=None, offline=False):
    try:
        source = manifest_source(manifest, repository)
        return acquire(work_dir, source, cache_dir, offline)
    except (ManifestUnavailable, CacheMiss) as error:
        print(f"{error}; trying the Google SDK cache", file=sys.stderr)
    try:
        binary, metadata = acquire(work_dir, None, cache_dir, offline=True)
    except CacheMiss:
        if offline:
            raise
        print("No verified cache; verifying the full ZIP from the Google SDK index", file=sys.stderr)
        binary, metadata = acquire(work_dir, None, cache_dir)
    return binary, dict(metadata, cache_status="google-fallback-" + metadata["cache_status"])
