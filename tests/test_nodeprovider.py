import pwd
import os
import urllib.error
import urllib.request
import tempfile
import subprocess
import sys
from email.message import Message
from pathlib import Path

from abxpkg import NodeProvider, SemVer
import pytest


class TestNodeProvider:
    def test_corrupt_cached_archive_is_verified_and_replaced(self, tmp_path):
        script = f"""
import hashlib
import sys
from pathlib import Path
from abxpkg import NodeProvider
from abxpkg.binprovider_node import node_artifact
artifact = node_artifact()
root = Path({str(tmp_path / "node")!r})
provider = NodeProvider(install_root=root)
installed = provider.install('node')
assert installed is not None
archive = Path({str(tmp_path / "cache")!r}) / ('v' + artifact.version) / artifact.archive_name
with archive.open('rb') as stream:
    assert hashlib.file_digest(stream, 'sha256').hexdigest() == artifact.sha256
requests = []
sys.addaudithook(lambda event, args: requests.append(args[0]) if event == 'urllib.Request' else None)
assert provider.load('node') is not None
assert requests == [], requests
archive.write_bytes(b'interrupted download')
updated = provider.update('node', no_cache=True)
assert updated is not None
assert provider.exec('node', cmd=['--version'], quiet=True).stdout.strip() == 'v' + artifact.version
with archive.open('rb') as stream:
    assert hashlib.file_digest(stream, 'sha256').hexdigest() == artifact.sha256
assert requests == ['https://nodejs.org/dist/latest-v26.x/SHASUMS256.txt', artifact.url], requests
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            env={**os.environ, "ABXPKG_NODE_CACHE_DIR": str(tmp_path / "cache")},
            text=True,
            capture_output=True,
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_existing_node_is_reused_without_release_requests(self, tmp_path):
        script = f"""
import sys
from pathlib import Path
from abxpkg import Binary, EnvProvider, NodeProvider, SemVer
requests = []
sys.addaudithook(lambda event, args: requests.append(args[0]) if event == 'urllib.Request' else None)
host = EnvProvider(install_root=None).load('node')
assert host is not None
assert host.loaded_version is not None
root = Path({str(tmp_path / "node")!r})
provider = NodeProvider(install_root=root)
assert provider.load('node') is None
# The installed runtime meets this request even on runners with older Node.
# Version upgrades are covered separately; this checks reuse without HTTP.
loaded = Binary(name='node', binproviders=[EnvProvider(install_root=None), provider], min_version=host.loaded_version).install()
assert loaded.loaded_abspath.resolve() == host.loaded_abspath.resolve()
assert loaded.loaded_version == host.loaded_version
assert not root.exists()
assert requests == [], requests
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_failed_update_reports_download_error_when_old_node_is_too_old(
        self,
        tmp_path,
        monkeypatch,
    ):
        root = tmp_path / "node"
        binary = root / "bin" / "node"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/bin/sh\nprintf 'v22.23.5\\n'\n")
        binary.chmod(0o755)
        provider = NodeProvider(install_root=root)

        def unavailable(url, *args, **kwargs):
            raise urllib.error.HTTPError(
                url,
                502,
                "download unavailable",
                Message(),
                None,
            )

        monkeypatch.setattr(urllib.request, "urlopen", unavailable)
        with pytest.raises(urllib.error.HTTPError, match="502"):
            provider.install("node", quiet=True, min_version=SemVer("24.0.0"))
        assert provider.load("node").loaded_version == SemVer("22.23.5")

    def test_install_default_tracks_node_major_without_resolving_a_release(
        self,
        tmp_path,
    ):
        provider = NodeProvider(install_root=tmp_path / "node")
        assert provider.get_install_args("node") == ("node@26",)
        assert not provider.install_root.exists()

    def test_root_managed_install_uses_sudo_invoking_uid(self, tmp_path):
        invoking_uid = next(
            entry.pw_uid for entry in pwd.getpwall() if entry.pw_uid > 0
        )
        provider = NodeProvider(install_root=tmp_path / "node")

        assert (
            provider._sudo_managed_install_euid(
                current_euid=0,
                environ={"SUDO_UID": str(invoking_uid)},
            )
            == invoking_uid
        )
        assert (
            provider._sudo_managed_install_euid(
                current_euid=invoking_uid,
                environ={"SUDO_UID": str(invoking_uid)},
            )
            is None
        )
        assert (
            provider._sudo_managed_install_euid(
                current_euid=0,
                environ={"SUDO_UID": "not-a-uid"},
            )
            is None
        )

    def test_official_distribution_provides_node_and_npm_without_root(
        self,
        tmp_path,
    ):
        # The release index can refresh independently of the checksum manifest.
        script = r"""
import re
import sys
from pathlib import Path
from abxpkg import Binary, NodeProvider
from tests.conftest import TestMachine

requests = []
sys.addaudithook(lambda event, args: requests.append(args[0]) if event == 'urllib.Request' else None)
install_root = Path(sys.argv[1]).resolve()
provider = NodeProvider(install_root=install_root)
installed = Binary(name="npm", binproviders=[provider]).install(no_cache=True)
TestMachine().assert_shallow_binary_loaded(installed)
assert installed is not None
assert installed.loaded_abspath == install_root / "bin" / "npm"
assert (install_root / "bin" / "node").is_file()
assert (install_root / "bin" / "npm").exists()
assert provider.get_abspath("node") == install_root / "bin" / "node"

assert len(requests) == 2, requests
manifest, archive = requests
assert manifest == "https://nodejs.org/dist/latest-v26.x/SHASUMS256.txt", requests
release = re.fullmatch(
    r"https://nodejs\.org/dist/(v26\.\d+\.\d+)/node-\1-(?:darwin|linux)-(?:arm64|x64)\.tar\.(?:gz|xz)",
    archive,
)
assert release is not None, requests
node = provider.exec("node", cmd=("--version",), quiet=True)
assert node.returncode == 0
assert node.stdout.strip() == release.group(1)
assert provider.exec("npm", cmd=("--version",), quiet=True).returncode == 0
"""
        result = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / "node")],
            env={**os.environ, "ABXPKG_NODE_CACHE_DIR": str(tmp_path / "cache")},
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_node_version_floor_is_enforced_before_download(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_root = Path(temp_dir) / "node"
            provider = NodeProvider(install_root=install_root)

            with pytest.raises(ValueError):
                provider.install(
                    "node",
                    min_version=SemVer("27.0.0"),
                    no_cache=True,
                )

            assert not install_root.exists()
