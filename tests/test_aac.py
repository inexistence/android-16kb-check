import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import zipfile

import aac_cache as aac
import check_16kb as cli
import prepare_release as publisher


class Response(io.BytesIO):
    status = 200
    headers = {}


class AacDistributionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.binary = b"test executable"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("android-38/aac", self.binary)
        self.archive = buffer.getvalue()
        self.entry = {
            "version": "build-tools;38.0.0-rc2",
            "archive": "build-tools_r38-rc2_macosx.zip",
            "archive_checksum": hashlib.sha1(self.archive).hexdigest(),
            "algorithm": "sha1",
            "size": len(self.archive),
            "sha256": hashlib.sha256(self.binary).hexdigest(),
            "asset": "aac-macosx-universal",
        }
        self.manifest = self.root / "manifest.json"
        self.manifest.write_text(json.dumps(
            {"schema_version": 1, "platforms": {"macosx-universal": self.entry}}))
        self.repo = "example/android-16kb-check"
        self.release_base = f"https://github.com/{self.repo}/releases/download/aac-456-1"
        host = patch.object(aac, "host_identity", return_value=("macosx", "arm64"))
        host.start()
        self.addCleanup(host.stop)

    def range_response(self, request, timeout):
        value = None if isinstance(request, str) else request.get_header("Range")
        if not value:
            return Response(self.archive)
        start, end = map(int, value.removeprefix("bytes=").split("-"))
        response = Response(self.archive[start:end + 1])
        response.status = 206
        response.headers = {"Content-Range": f"bytes {start}-{end}/{len(self.archive)}",
                            "ETag": '"one"'}
        return response

    def github_response(self, request, timeout):
        if request == f"https://github.com/{self.repo}/releases/latest":
            response = Response()
            response.geturl = lambda: f"https://github.com/{self.repo}/releases/tag/aac-456-1"
            return response
        if request == self.release_base + "/manifest.json":
            return Response(self.manifest.read_bytes())
        if request == self.release_base + "/aac-macosx-universal":
            return Response(self.binary)
        raise AssertionError(f"Unexpected network request: {request!r}")

    def test_auto_uses_the_asset_from_the_same_pinned_github_release(self):
        cache = self.root / "cache"
        with patch.object(aac, "open_https", side_effect=self.github_response) as download, \
                patch.object(aac, "verify_candidate") as verify:
            binary, first = aac.acquire_auto(self.root / "one", repository=self.repo, cache_dir=cache)
            _, second = aac.acquire_auto(self.root / "two", repository=self.repo, cache_dir=cache)
        self.assertEqual(binary.read_bytes(), self.binary)
        self.assertEqual((first["download_mode"], first["sha256"], second["cache_status"]),
                         ("github", self.entry["sha256"], "cache"))
        self.assertEqual([call.args[0] for call in download.call_args_list].count(
            self.release_base + "/aac-macosx-universal"), 1)
        verify.assert_called_once()

    def test_latest_release_redirect_must_stay_in_the_configured_repository(self):
        source = f"https://github.com/{self.repo}/releases/latest/download/manifest.json"
        response = Response()
        response.geturl = lambda: "https://github.com/other/project/releases/tag/aac-456-1"
        with patch.object(aac, "open_https", return_value=response) as download:
            with self.assertRaises(aac.ManifestUnavailable):
                aac.release_manifest(source)
        download.assert_called_once_with(f"https://github.com/{self.repo}/releases/latest", timeout=20)

    def test_auto_falls_back_to_google_range_with_the_same_digest(self):
        for wrong_binary in (False, True):
            with self.subTest(wrong_binary=wrong_binary):
                def respond(request, timeout):
                    if request == self.release_base + "/aac-macosx-universal":
                        if wrong_binary:
                            return Response(b"wrong executable")
                        raise OSError("GitHub asset unavailable")
                    if not isinstance(request, str):
                        return self.range_response(request, timeout)
                    return self.github_response(request, timeout)
                with patch.object(aac, "open_https", side_effect=respond), \
                        patch.object(aac, "verify_candidate") as verify:
                    binary, info = aac.acquire_auto(self.root / "one", repository=self.repo,
                                                    cache_dir=self.root / f"cache-{wrong_binary}")
                self.assertEqual(binary.read_bytes(), self.binary)
                self.assertEqual((info["download_mode"], info["sha256"]), ("range", self.entry["sha256"]))
                verify.assert_called_once()

    def test_missing_manifest_prefers_its_verified_cache(self):
        cache = self.root / "cache"
        with patch.object(aac, "open_https", side_effect=self.github_response), \
                patch.object(aac, "verify_candidate"):
            aac.acquire_auto(self.root / "one", repository=self.repo, cache_dir=cache)
        with patch.object(aac, "open_https", side_effect=OSError("unavailable")), \
                patch.object(aac, "fetch_index") as index:
            binary, info = aac.acquire_auto(self.root / "two", repository=self.repo, cache_dir=cache)
        self.assertEqual(binary.read_bytes(), self.binary)
        self.assertEqual(info["cache_status"], "manifest-fallback")
        index.assert_not_called()

    def test_missing_manifest_with_empty_cache_verifies_google_zip(self):
        package = {k: self.entry[k] for k in ("version", "archive", "archive_checksum", "algorithm", "size")}
        cache = self.root / "cache"
        missing = self.root / "missing.json"
        with patch.object(aac, "fetch_index") as index, patch.object(aac, "candidates", return_value=[package]), \
                patch.object(aac, "verify_candidate"), \
                patch.object(aac, "open_https", return_value=Response(self.archive)) as download:
            _, first = aac.acquire_auto(self.root / "one", str(missing), cache_dir=cache)
            _, second = aac.acquire_auto(self.root / "two", str(missing), cache_dir=cache)
        self.assertEqual((first["download_mode"], first["cache_status"], second["cache_status"]),
                         ("full", "google-fallback-download", "google-fallback-offline"))
        index.assert_called_once()
        download.assert_called_once_with(aac.REPOSITORY + package["archive"], timeout=90)

    def test_invalid_manifest_does_not_trigger_google_only_fallback(self):
        self.manifest.write_text('{"schema_version":99}')
        with patch.object(aac, "fetch_index") as index:
            with self.assertRaisesRegex(aac.AacError, "manifest schema"):
                aac.acquire_auto(self.root / "one", str(self.manifest), cache_dir=self.root / "cache")
        index.assert_not_called()

    def test_range_is_verified_before_executing_and_then_cached(self):
        calls = []
        def verify(binary, _):
            calls.append(binary.read_bytes())
            self.assertEqual(aac.digest(binary), self.entry["sha256"])
        with patch.object(aac, "open_https", side_effect=self.range_response), \
                patch.object(aac, "verify_candidate", side_effect=verify):
            binary, info = aac.acquire(self.root / "one", self.manifest, self.root / "cache")
            cached, second = aac.acquire(self.root / "two", self.manifest, self.root / "cache")
        self.assertEqual(binary.read_bytes(), cached.read_bytes())
        self.assertEqual((info["download_mode"], second["cache_status"]), ("range", "cache"))
        self.assertEqual(calls, [self.binary])

    def test_bad_manifest_digest_never_executes_or_caches(self):
        entry = dict(self.entry, sha256="0" * 64)
        self.manifest.write_text(json.dumps(
            {"schema_version": 1, "platforms": {"macosx-universal": entry}}))
        with patch.object(aac, "open_https", side_effect=self.range_response), \
                patch.object(aac, "verify_candidate") as verify:
            with self.assertRaisesRegex(aac.AacError, "SHA-256"):
                aac.acquire(self.root / "one", self.manifest, self.root / "cache")
            verify.assert_not_called()
        self.assertFalse(list(self.root.rglob("state.json")))

    def test_range_unavailable_falls_back_to_both_digest_checks(self):
        with patch.object(aac, "open_https", side_effect=lambda *a, **k: Response(self.archive)):
            binary, mode, size = aac.download_client_binary(self.entry, self.root, "macosx")
        self.assertEqual((binary.read_bytes(), mode, size), (self.binary, "full", len(self.archive)))

    def test_full_archive_rejects_wrong_official_digest(self):
        with patch.object(aac, "open_https", return_value=Response(self.archive)):
            with self.assertRaisesRegex(aac.AacError, "checksum"):
                aac.download_verified_archive(dict(self.entry, archive_checksum="0" * 40), self.root)

    def test_offline_cache_is_scoped_to_the_trusted_manifest_source(self):
        cache = self.root / "cache"
        with patch.object(aac, "open_https", side_effect=self.range_response), \
                patch.object(aac, "verify_candidate"):
            aac.acquire(self.root / "one", self.manifest, cache)
        _, info = aac.acquire(self.root / "two", self.manifest, cache, offline=True)
        self.assertEqual(info["cache_status"], "offline")
        with self.assertRaisesRegex(aac.AacError, "offline cache"):
            aac.acquire(self.root / "three", self.root / "other.json", cache, offline=True)

    def test_google_mode_verifies_full_archive_without_reading_a_manifest(self):
        package = {k: self.entry[k] for k in ("version", "archive", "archive_checksum", "algorithm", "size")}
        cache = self.root / "cache"
        with patch.object(aac, "fetch_index"), patch.object(aac, "candidates", return_value=[package]), \
                patch.object(aac, "read_manifest") as manifest, patch.object(aac, "verify_candidate") as verify, \
                patch.object(aac, "open_https", return_value=Response(self.archive)) as download:
            binary, first = aac.acquire(self.root / "one", None, cache)
            _, second = aac.acquire(self.root / "two", None, cache)
        self.assertEqual(binary.read_bytes(), self.binary)
        self.assertEqual((first["download_mode"], second["cache_status"]), ("full", "cache"))
        download.assert_called_once_with(aac.REPOSITORY + package["archive"], timeout=90)
        verify.assert_called_once()
        manifest.assert_not_called()
        with self.assertRaisesRegex(aac.AacError, "offline cache"):
            aac.acquire(self.root / "three", self.manifest, cache, offline=True)

    def test_manifest_repository_precedence(self):
        with patch.dict(os.environ, clear=True), \
                patch.object(aac, "__file__", str(self.root / "aac_cache.py")), \
                patch.object(aac.subprocess, "check_output", return_value="") as origin:
            self.assertIn("/inexistence/android-16kb-check/releases/", aac.manifest_source())
            origin.assert_not_called()
            (self.root / ".git").mkdir()
            self.assertIn("/inexistence/android-16kb-check/releases/", aac.manifest_source())
            origin.return_value = "https://git.example.invalid/company/project.git"
            self.assertIn("/inexistence/android-16kb-check/releases/", aac.manifest_source())
            origin.return_value = "git@github.com:fork/project.git"
            self.assertIn("/fork/project/releases/", aac.manifest_source())
            with patch.dict(os.environ, {"ANDROID_AAC_GITHUB_REPO": "env/project"}):
                self.assertIn("/env/project/releases/", aac.manifest_source())
                self.assertIn("/flag/project/releases/", aac.manifest_source(repository="flag/project"))

    def test_local_aac_verifies_before_scanning_without_acquisition(self):
        binary = self.root / "local-aac"
        binary.write_bytes(self.binary)
        report = {"status": "PASS", "checks": [], "notes": [], "raw": ""}
        with patch.object(cli, "host_identity", return_value=aac.host_identity()), \
                patch.object(cli, "acquire_auto") as automatic, patch.object(cli, "acquire") as google, \
                patch.object(cli, "scan", return_value=report) as scan, patch.object(cli, "print_result") as output:
            inputs = ["--aac", str(binary), "app.apk"]
            self.assertEqual(cli.main(inputs), 0)
            self.assertTrue(output.call_args.args[1]["manifest_verified"])
            override = self.root / "override.json"
            override.write_bytes(self.manifest.read_bytes())
            self.manifest.write_text("{}")
            verified = [*inputs, "--manifest", str(override)]
            self.assertEqual(cli.main(verified), 0)
            self.assertTrue(output.call_args.args[1]["manifest_verified"])
            self.assertEqual(cli.main(inputs), 2)
            self.assertEqual(output.call_args.args[0]["status"], "INCOMPLETE")
            override.replace(self.manifest)
            binary.write_bytes(b"changed")
            self.assertEqual(cli.main(inputs), 2)
            self.assertEqual(output.call_args.args[0]["status"], "INCOMPLETE")
            self.assertEqual(scan.call_count, 2)
            self.manifest.unlink()
            self.assertEqual(cli.main(inputs), 0)
            self.assertFalse(output.call_args.args[1]["manifest_verified"])
        automatic.assert_not_called()
        google.assert_not_called()

    def test_source_aliases_select_the_expected_mode(self):
        with patch.object(cli, "standalone", return_value=0) as standalone:
            for flags, expected in (([], "auto"), (["--auto"], "auto"), (["--google"], "google"),
                                    (["--source", "google"], "google")):
                self.assertEqual(cli.main([*flags, "app.apk"]), 0)
                self.assertEqual(standalone.call_args.args[0].source, expected)

    def test_unchanged_index_does_not_download_or_stage_a_release(self):
        prior = self.root / "previous"
        prior.mkdir()
        (prior / "manifest.json").write_bytes(self.manifest.read_bytes())
        package = {k: self.entry[k] for k in ("version", "archive", "archive_checksum", "algorithm", "size")}
        with patch.dict(publisher.PLATFORMS, {"macosx-universal": ("macosx", "arm64")}, clear=True), \
                patch.object(publisher, "fetch_index"), patch.object(publisher, "candidates", return_value=[package]), \
                patch.object(publisher, "download_verified_archive") as download:
            self.assertIsNone(publisher.prepare(self.root / "release", previous_dir=prior))
        self.assertFalse((self.root / "release").exists())
        download.assert_not_called()

    def test_publisher_rechecks_a_replaced_archive_at_same_version(self):
        current = {k: self.entry[k] for k in ("version", "archive", "archive_checksum", "algorithm", "size")}
        previous = {"macosx-universal": dict(self.entry, archive_checksum="0" * 40)}
        with patch.dict(publisher.PLATFORMS, {"macosx-universal": ("macosx", "arm64")}, clear=True), \
                patch.object(publisher, "candidates", return_value=[current]):
            self.assertEqual(publisher.plan_release(b"index", previous), {"macosx-universal": (current, False)})

    def test_publisher_selects_runners_by_aac_digest(self):
        linux = "linux-x86_64"
        for scenario, use_previous, new_linux_binary, expected_platforms in (
                ("first", False, self.binary, list(publisher.PLATFORMS)),
                ("one changed AAC", True, b"updated linux AAC", [linux]),
                ("archive metadata only", True, self.binary, [])):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory(dir=self.root) as directory:
                work = Path(directory)
                previous = work / "previous"
                previous.mkdir()
                packages = {
                    host: dict(self.entry, archive=f"build-tools_r38-rc2_{host}.zip")
                    for host, _ in publisher.PLATFORMS.values()
                }
                for package in packages.values():
                    del package["asset"], package["sha256"]
                if use_previous:
                    entries = {}
                    for key, (host, _) in publisher.PLATFORMS.items():
                        asset = aac.release_asset(key)
                        entries[key] = dict(packages[host], asset=asset, sha256=self.entry["sha256"])
                        (previous / asset).write_bytes(self.binary)
                    (previous / "manifest.json").write_text(json.dumps(
                        {"schema_version": 1, "platforms": entries}), encoding="utf-8")
                    packages["linux"]["archive_checksum"] = "0" * 40

                def download(package, staging):
                    host = next(host for host, candidate in packages.items() if candidate == package)
                    archive = staging / "build-tools.zip"
                    with zipfile.ZipFile(archive, "w") as contents:
                        binary = new_linux_binary if host == "linux" else self.binary
                        contents.writestr(aac.executable_name(host), binary)
                    return archive

                output = work / "release"
                with patch.object(publisher, "fetch_index"), \
                        patch.object(publisher, "candidates", side_effect=lambda index, host, arch: [packages[host]]), \
                        patch.object(publisher, "download_verified_archive", side_effect=download) as fetch:
                    changed = publisher.prepare(output, previous_dir=previous if use_previous else None)
                self.assertEqual(changed, expected_platforms)
                self.assertEqual(fetch.call_count, 1 if use_previous else len(publisher.PLATFORMS))
                manifest = aac.read_manifest(output / "manifest.json")
                self.assertEqual(manifest[linux]["archive_checksum"], packages["linux"]["archive_checksum"])
                self.assertEqual(manifest[linux]["sha256"], hashlib.sha256(new_linux_binary).hexdigest())
                github_output = work / "github-output"
                publisher.write_workflow_outputs(github_output, changed)
                values = dict(line.split("=", 1) for line in github_output.read_text().splitlines())
                self.assertEqual(values["release_ready"], "true")
                self.assertEqual(json.loads(values["runners"]), [publisher.RUNNERS[key] for key in expected_platforms])
                publisher.verify_assets(output)
                if use_previous:
                    (output / aac.release_asset("windows-x86_64")).write_bytes(b"corrupted reused AAC")
                    with self.assertRaisesRegex(aac.AacError, "SHA-256"):
                        publisher.verify_assets(output)

    def test_release_title_and_notes_use_build_tools_versions(self):
        entries = {key: dict(self.entry, asset=aac.release_asset(key)) for key in publisher.PLATFORMS}
        notes = self.root / "notes.md"
        for versions_match in (True, False):
            with self.subTest(versions_match=versions_match):
                if not versions_match:
                    entries["linux-x86_64"]["version"] = "build-tools;38.0.0-rc3"
                self.manifest.write_text(json.dumps(
                    {"schema_version": 1, "platforms": entries}), encoding="utf-8")
                title = publisher.write_release_notes(self.root, notes)
                body = notes.read_text(encoding="utf-8")
                self.assertIn("`manifest.json`", body)
                if versions_match:
                    self.assertEqual(title, "AAC from Build Tools 38.0.0-rc2")
                else:
                    self.assertEqual(title, "AAC from multiple Build Tools versions")
                    for key, entry in entries.items():
                        version = entry["version"].removeprefix("build-tools;")
                        self.assertIn(f"| `{key}` | `{version}` |", body)

    def test_download_rejects_http_requests_and_redirects(self):
        with self.assertRaisesRegex(aac.AacError, "require HTTPS"):
            aac.open_https("http://example.invalid/manifest.json", timeout=1)
        handler = aac.HttpsRedirectHandler()
        request = aac.urllib.request.Request("https://example.invalid/manifest.json")
        with self.assertRaisesRegex(aac.AacError, "require HTTPS"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.invalid/asset")
        secure = handler.redirect_request(request, None, 302, "Found", {}, "https://assets.example.invalid/")
        self.assertEqual(secure.full_url, "https://assets.example.invalid/")

    def test_manifest_cannot_supply_an_arbitrary_binary_url(self):
        self.entry["archive"] = "https://example.invalid/build-tools.zip"
        with self.assertRaisesRegex(aac.AacError, "Invalid AAC manifest entry"):
            aac.validate_manifest({"schema_version": 1, "platforms": {"macosx-universal": self.entry}})


if __name__ == "__main__":
    unittest.main()
