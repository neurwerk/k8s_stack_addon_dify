"""Verify immutable image pins offline, without trusting mutable registry tags."""

import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
REVISION = "1" * 40
INDEX = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
DIGEST = "sha256:" + hashlib.sha256(INDEX).hexdigest()

MOCK_CURL = """#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
url, = [arg for arg in args if arg.startswith("https://")]
root = Path(os.environ["FIXTURE_ROOT"])
output = Path(args[args.index("--output") + 1])
mode = os.environ.get("FIXTURE_MODE", "")
with (root / "requests").open("a") as log:
    log.write(url + "\\n")
if url == "https://github.com/langgenius/dify/archive/refs/tags/fixture.tar.gz":
    output.write_bytes((root / "archive.tar.gz").read_bytes())
elif url == "https://auth.docker.io/token":
    output.write_text(json.dumps({"token": "offline-fixture"}))
elif url.startswith("https://registry-1.docker.io/v2/"):
    expected = os.environ["FIXTURE_DIGEST"]
    allowed = {
        f"https://registry-1.docker.io/v2/{repo}/manifests/{expected}"
        for repo in ("langgenius/dify-api", "library/node", "library/alpine")
    }
    if url not in allowed:
        raise SystemExit("Unexpected manifest reference: " + url)
    body = (root / "index.json").read_bytes()
    digest = expected
    media_type = "application/vnd.oci.image.index.v1+json"
    if mode == "corrupt-body":
        body += b" "
    elif mode == "different-image":
        body += b" "
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
    elif mode == "missing-digest":
        digest = ""
    elif mode == "invalid-digest":
        digest = "not-a-digest"
    elif mode == "wrong-media-type":
        media_type = "application/vnd.oci.image.manifest.v1+json"
    output.write_bytes(body)
    headers = Path(args[args.index("--dump-header") + 1])
    headers.write_text(f"Content-Type: {media_type}\\nDocker-Content-Digest: {digest}\\n")
else:
    raise SystemExit("Unexpected request: " + url)
"""


class VerifySourcesTests(unittest.TestCase):
    def verify(self, mode=""):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "scripts").mkdir()
            shutil.copyfile(ROOT / "scripts/verify-sources.sh", root / "scripts/verify-sources.sh")
            (root / "customizations/scripts").mkdir(parents=True)
            (root / "customizations/scripts/patch_dify.py").write_text(
                "import os, sys\nfrom pathlib import Path\n"
                "assert Path(sys.argv[2]).is_dir()\n"
                "with (Path(os.environ['FIXTURE_ROOT']) / 'patches').open('a') as log:\n"
                "    log.write(sys.argv[1] + '\\n')\n"
            )
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w:gz") as tar:
                for name in ("api", "web"):
                    entry = tarfile.TarInfo(f"dify-fixture/{name}")
                    entry.type = tarfile.DIRTYPE
                    tar.addfile(entry)
            source = archive.getvalue()
            (root / "archive.tar.gz").write_bytes(source)
            for name, value in {
                "DIFY_VERSION": "fixture",
                "DIFY_SOURCE_REVISION": REVISION,
                "DIFY_SOURCE_SHA256": (
                    "0" * 64 if mode == "wrong-archive" else hashlib.sha256(source).hexdigest()
                ),
                "DIFY_API_IMAGE_DIGEST": DIGEST,
                "NODE_IMAGE_DIGEST": DIGEST,
                "ALPINE_IMAGE_DIGEST": DIGEST,
            }.items():
                (root / name).write_text(value + "\n")
            plugins = root / "customizations/plugins"
            plugins.mkdir()
            (plugins / "fixture.difypkg").write_bytes(b"fixture")
            checksum = hashlib.sha256(b"fixture").hexdigest()
            (plugins / "SHA256SUMS.txt").write_text(f"{checksum}  fixture.difypkg\n")
            if mode == "wrong-plugin":
                (plugins / "fixture.difypkg").write_bytes(b"changed")
            (root / "index.json").write_bytes(INDEX)
            binary = root / "bin"
            binary.mkdir()
            for name, text in {
                "curl": MOCK_CURL,
                "git": (
                    "#!/usr/bin/env python3\nimport os, sys\n"
                    "assert sys.argv[1:] == ['ls-remote', "
                    "'https://github.com/langgenius/dify.git', 'refs/tags/fixture']\n"
                    "print(('2' * 40 if os.environ.get('FIXTURE_MODE') == "
                    f"'wrong-revision' else '{REVISION}') + '\\trefs/tags/fixture')\n"
                ),
            }.items():
                path = binary / name
                path.write_text(text)
                path.chmod(0o755)
            result = subprocess.run(
                ["bash", str(root / "scripts/verify-sources.sh")],
                env={
                    **os.environ,
                    "PATH": str(binary) + os.pathsep + os.environ["PATH"],
                    "FIXTURE_ROOT": str(root),
                    "FIXTURE_MODE": mode,
                    "FIXTURE_DIGEST": DIGEST,
                },
                capture_output=True,
                text=True,
                check=False,
            )
            requests = (root / "requests").read_text() if (root / "requests").exists() else ""
            patches = (root / "patches").read_text() if (root / "patches").exists() else ""
            return result, requests.splitlines(), patches.splitlines()

    def test_verifies_each_pinned_index_and_preserves_source_and_plugin_checks(self):
        result, requests, patches = self.verify()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(patches, ["api", "web"])
        self.assertIn("fixture.difypkg: OK", result.stdout)
        self.assertEqual(
            [url for url in requests if "registry-1.docker.io" in url],
            [
                f"https://registry-1.docker.io/v2/{repo}/manifests/{DIGEST}"
                for repo in ("langgenius/dify-api", "library/node", "library/alpine")
            ],
        )

    def test_rejects_invalid_registry_content_and_headers(self):
        for mode, message in {
            "corrupt-body": "manifest content does not match",
            "different-image": "Dify API image digest is",
            "missing-digest": "no valid manifest digest",
            "invalid-digest": "no valid manifest digest",
            "wrong-media-type": "non-OCI-index media type",
        }.items():
            with self.subTest(mode=mode):
                result, _, _ = self.verify(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_rejects_source_and_plugin_changes(self):
        for mode, message in {
            "wrong-revision": "Dify tag fixture resolves to",
            "wrong-archive": "Dify source checksum is",
            "wrong-plugin": "checksum",
        }.items():
            with self.subTest(mode=mode):
                result, _, _ = self.verify(mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
