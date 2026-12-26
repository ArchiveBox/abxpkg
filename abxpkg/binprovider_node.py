#!/usr/bin/env python3

__package__ = "abxpkg"

import hashlib
import os
import platform
import re
import shutil
import sys
import tempfile

from collections.abc import Generator, Iterable, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import ClassVar, NamedTuple, Self

from pydantic import Field, PrivateAttr, computed_field, model_validator

from .base_types import (
    BinName,
    BinProviderName,
    HostBinPath,
    InstallArgs,
    PATHStr,
    DEFAULT_ABXPKG_LIB_DIR,
    abxpkg_cache_dir_default,
    abxpkg_ephemeral_cache_dir_default,
    abxpkg_install_root_default,
    bin_abspath,
)
from .binprovider import BinProvider, log_method_call, remap_kwargs
from .semver import SemVer


NODE_VERSION = "26"
NODE_BINARIES = frozenset({"node", "npm", "npx", "corepack"})


class NodeArtifact(NamedTuple):
    archive_name: str
    url: str
    sha256: str
    version: str


NODE_ARTIFACTS: dict[tuple[str, str], str] = {
    ("linux", "x86_64"): "linux-x64.tar.xz",
    ("linux", "arm64"): "linux-arm64.tar.xz",
    ("darwin", "x86_64"): "darwin-x64.tar.gz",
    ("darwin", "arm64"): "darwin-arm64.tar.gz",
}


def node_artifact(
    *,
    system: str | None = None,
    machine: str | None = None,
    timeout: int = 120,
) -> NodeArtifact:
    normalized_machine = (machine or platform.machine()).lower()
    if normalized_machine in {"amd64", "x64"}:
        normalized_machine = "x86_64"
    elif normalized_machine == "aarch64":
        normalized_machine = "arm64"
    target = ((system or platform.system()).lower(), normalized_machine)
    if target[0] == "linux" and platform.libc_ver()[0].lower() == "musl":
        raise RuntimeError(
            "NodeProvider official Linux binaries require glibc; musl is unsupported",
        )
    try:
        suffix = NODE_ARTIFACTS[target]
    except KeyError as err:
        supported = ", ".join(f"{os_name}/{arch}" for os_name, arch in NODE_ARTIFACTS)
        raise RuntimeError(
            f"NodeProvider does not support {target[0]}/{target[1]}; "
            f"supported targets are {supported}",
        ) from err
    # Resolve the version and checksum from one manifest, only at install/update
    # time. Use its immutable release URL so a new latest release cannot change
    # the archive between checksum lookup and download.
    import urllib.request

    manifest_url = f"https://nodejs.org/dist/latest-v{NODE_VERSION}.x/SHASUMS256.txt"
    pattern = re.compile(
        rf"([a-fA-F0-9]{{64}})\s+(node-v({re.escape(NODE_VERSION)}\.\d+\.\d+)-{re.escape(suffix)})",
    )
    artifacts = []
    with urllib.request.urlopen(manifest_url, timeout=timeout) as response:
        for line in response:
            match = pattern.fullmatch(line.decode("ascii").strip())
            if match:
                sha256, archive_name, version = match.groups()
                artifacts.append(
                    NodeArtifact(
                        archive_name=archive_name,
                        url=f"https://nodejs.org/dist/v{version}/{archive_name}",
                        sha256=sha256.lower(),
                        version=version,
                    ),
                )
    if len(artifacts) != 1:
        raise RuntimeError(
            f"Expected one checksum for Node {NODE_VERSION} {suffix} in {manifest_url}",
        )
    return artifacts[0]


class NodeProvider(BinProvider):
    """Install the official prebuilt Node.js runtime without root privileges."""

    name: BinProviderName = "node"
    _log_emoji = "🟢"
    INSTALLER_BIN: BinName = "node"
    INSTALLER_BINPROVIDERS: ClassVar[tuple[BinProviderName, ...] | None] = ("env",)
    PATH: PATHStr = ""
    install_root: Path | None = Field(
        default_factory=lambda: abxpkg_install_root_default("node"),
        validation_alias="node_root",
    )
    bin_dir: Path | None = None
    _runtime_apt: BinProvider | None = PrivateAttr(default=None)

    @contextmanager
    def _install_context(
        self,
        providers: Iterable[BinProvider],
    ) -> Generator[None, None, None]:
        previous = self._runtime_apt
        self._runtime_apt = next((p for p in providers if p.name == "apt"), None)
        try:
            yield
        finally:
            self._runtime_apt = previous

    @computed_field
    @property
    def ENV(self) -> dict[str, str]:
        if self.install_root is None:
            return {}
        return {"NODE_PATH": str(self.install_root / "lib" / "node_modules")}

    @model_validator(mode="after")
    def detect_euid_to_use(self) -> Self:
        if self.install_root is None:
            self.install_root = DEFAULT_ABXPKG_LIB_DIR / "node"
        if self.bin_dir is None:
            self.bin_dir = self.install_root / "bin"
        return self

    def setup_PATH(self, no_cache: bool = False) -> None:
        assert self.bin_dir is not None
        self.PATH = self._merge_PATH(self.bin_dir, PATH=self.PATH, prepend=True)
        super().setup_PATH(no_cache=no_cache)

    @log_method_call()
    def setup(
        self,
        *,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
    ) -> None:
        assert self.install_root is not None
        if self.euid is None:
            self.euid = self._managed_install_euid()
        self.install_root.parent.mkdir(parents=True, exist_ok=True)

    def _managed_install_euid(self) -> int:
        if self.install_root is not None and self.install_root.is_dir():
            return self.detect_euid(
                owner_paths=(self.install_root,),
                preserve_root=True,
            )
        sudo_uid = self._sudo_managed_install_euid()
        if sudo_uid is not None:
            return sudo_uid
        return self.detect_euid(
            owner_paths=(self.install_root,),
            preserve_root=True,
        )

    def _sudo_managed_install_euid(
        self,
        *,
        current_euid: int | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> int | None:
        if current_euid is None:
            current_euid = os.geteuid()
        if current_euid != 0:
            return None
        sudo_uid = (environ or os.environ).get("SUDO_UID")
        if not sudo_uid:
            return None
        try:
            uid = int(sudo_uid)
        except ValueError:
            return None
        if uid > 0 and self.uid_has_passwd_entry(uid):
            return uid
        return None

    def default_install_args_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> InstallArgs:
        return (f"node@{NODE_VERSION}",)

    def default_docs_url_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> str:
        return f"https://nodejs.org/download/release/latest-v{NODE_VERSION}.x/"

    def default_abspath_handler(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
        **context,
    ) -> HostBinPath | None:
        """Resolve Node's own executables directly from its managed archive."""
        assert self.bin_dir is not None
        return bin_abspath(bin_name, PATH=str(self.bin_dir))

    def _download_archive(
        self,
        *,
        artifact: NodeArtifact,
        no_cache: bool,
    ) -> tuple[NodeArtifact, Path]:
        assert self.install_root is not None
        cache_root = (
            abxpkg_ephemeral_cache_dir_default("node")
            if no_cache
            else abxpkg_cache_dir_default("node")
            or self.install_root.parent / "cache" / "node"
        )
        cache_dir = cache_root / f"v{artifact.version}"
        cache_dir.mkdir(parents=True, exist_ok=True)
        archive_path = cache_dir / artifact.archive_name

        if archive_path.is_file():
            cached_sha256 = self.get_sha256(
                "node",
                abspath=archive_path,
                no_cache=True,
            )
            if cached_sha256 != artifact.sha256:
                archive_path.unlink()
            else:
                return artifact, archive_path

        temp_fd, temp_name = tempfile.mkstemp(
            dir=cache_dir,
            prefix=f".{artifact.archive_name}.",
            suffix=".tmp",
        )
        temp_path = Path(temp_name)
        digest = hashlib.sha256()
        # Discovery must not load the HTTP/TLS stack used only for downloads.
        import urllib.request

        try:
            request = urllib.request.Request(
                artifact.url,
                headers={"User-Agent": f"abxpkg node bootstrap/{NODE_VERSION}"},
            )
            with (
                os.fdopen(temp_fd, "wb") as archive_file,
                urllib.request.urlopen(
                    request,
                    timeout=self.install_timeout,
                ) as response,
            ):
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    digest.update(chunk)
                    archive_file.write(chunk)
                archive_file.flush()
                os.fsync(archive_file.fileno())

            downloaded_sha256 = digest.hexdigest()
            if downloaded_sha256 != artifact.sha256:
                raise RuntimeError(
                    f"Refusing downloaded {artifact.url}: expected SHA256 "
                    f"{artifact.sha256}, got {downloaded_sha256}",
                )
            os.replace(temp_path, archive_path)
        finally:
            temp_path.unlink(missing_ok=True)

        return artifact, archive_path

    def _validate_staged_node(
        self,
        binary: Path,
        artifact: NodeArtifact,
        *,
        timeout: int,
        no_cache: bool,
    ) -> None:
        import subprocess

        def probe() -> subprocess.CompletedProcess[str]:
            # Keep this probe under the current identity. In particular, a
            # version check must not invoke an installer or acquire privilege.
            return subprocess.run(
                [str(binary), "--version"],
                capture_output=True,
                text=True,
                timeout=min(timeout, self.version_timeout),
                env={**os.environ, "LC_ALL": "C"},
            )

        result = probe()
        missing_libatomic = (
            sys.platform == "linux"
            and result.returncode == 127
            and "error while loading shared libraries: libatomic.so.1:" in result.stderr
        )
        if missing_libatomic:
            from .binprovider_apt import AptProvider

            apt = self._runtime_apt
            # Node's official Linux binaries need libatomic. Only use the
            # already-selected native package provider under existing root.
            if (
                not isinstance(apt, AptProvider)
                or apt.dry_run
                or os.getuid() != 0
                or os.geteuid() != 0
                or self.EUID != 0
                or apt.EUID != 0
                or self._sudo_managed_install_euid() is not None
            ):
                raise RuntimeError(
                    "Official Linux Node.js requires libatomic.so.1; install "
                    "the host runtime package (libatomic1 on Debian/Ubuntu)",
                )
            apt.model_copy(deep=True).default_install_handler(
                "libatomic1",
                install_args=("libatomic1",),
                no_cache=no_cache,
                timeout=timeout,
            )
            result = probe()

        if result.returncode != 0 or result.stdout.strip() != f"v{artifact.version}":
            diagnostic = result.stderr.strip() or result.stdout.strip()
            raise RuntimeError(
                f"Staged Node.js {artifact.version} did not run as expected "
                f"(exit {result.returncode}): {diagnostic}",
            )

    @remap_kwargs({"packages": "install_args"})
    def default_install_handler(
        self,
        bin_name: BinName,
        install_args: InstallArgs | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
        timeout: int | None = None,
    ) -> str:
        if str(bin_name) not in NODE_BINARIES:
            raise ValueError(
                f"NodeProvider can install {sorted(NODE_BINARIES)}, not {bin_name!r}",
            )
        requested_args = install_args or self.get_install_args(bin_name)
        if tuple(map(str, requested_args)) != (f"node@{NODE_VERSION}",):
            raise ValueError(
                f"NodeProvider only supports node@{NODE_VERSION}, not "
                f"{', '.join(map(str, requested_args))}",
            )
        if (
            str(bin_name) == "node"
            and min_version
            and min_version.major > int(NODE_VERSION)
        ):
            raise ValueError(
                f"NodeProvider installs Node {NODE_VERSION}, below required {min_version}",
            )
        if self.dry_run:
            return f"DRY RUN would install {', '.join(requested_args)}"

        effective_timeout = timeout or self.install_timeout
        artifact = node_artifact(timeout=effective_timeout)
        installed_version = SemVer.parse(artifact.version)
        if (
            str(bin_name) == "node"
            and min_version
            and installed_version
            and installed_version < min_version
        ):
            raise ValueError(
                f"Latest Node {NODE_VERSION} is {artifact.version}, below required {min_version}",
            )

        artifact, archive_path = self._download_archive(
            artifact=artifact,
            no_cache=no_cache,
        )
        assert self.install_root is not None
        archive_root = artifact.archive_name.removesuffix(".tar.xz").removesuffix(
            ".tar.gz",
        )
        # Other providers can install without reading a Node distribution archive.
        import tarfile

        class NodeArchive(tarfile.TarFile):
            def chown(
                self,
                tarinfo: tarfile.TarInfo,
                targetpath: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                numeric_owner: bool,
            ) -> None:
                # The data filter strips owner IDs, but tarfile still issues
                # chown(-1, -1) for every member as root. Only the handoff
                # below knows which runtime user should own this installation.
                return

        with tempfile.TemporaryDirectory(
            dir=self.install_root.parent,
            prefix=".node-install-",
        ) as temp_dir:
            staging_dir = Path(temp_dir)
            with NodeArchive.open(archive_path, mode="r:*") as archive:
                archive.extractall(staging_dir, filter="data")
            extracted_root = staging_dir / archive_root
            staged_node = extracted_root / "bin" / "node"
            if not staged_node.is_file():
                raise RuntimeError(
                    f"Node archive {artifact.archive_name} did not contain bin/node",
                )
            if not (extracted_root / "bin" / str(bin_name)).is_file():
                raise RuntimeError(
                    f"Node archive {artifact.archive_name} did not contain bin/{bin_name}",
                )
            self._validate_staged_node(
                staged_node,
                artifact,
                timeout=effective_timeout,
                no_cache=no_cache,
            )
            if self.install_root.exists():
                shutil.rmtree(self.install_root)
            os.replace(extracted_root, self.install_root)

        if os.geteuid() == 0 and self.EUID != 0:
            target_gid = self.get_pw_record(self.EUID).pw_gid
            for root in (archive_path.parent, self.install_root):
                for current_root, dir_names, file_names in os.walk(root):
                    current_path = Path(current_root)
                    for path in (
                        current_path,
                        *[current_path / name for name in dir_names],
                        *[current_path / name for name in file_names],
                    ):
                        if path.is_symlink():
                            os.lchown(path, self.EUID, target_gid)
                        else:
                            os.chown(path, self.EUID, target_gid)

        return f"Installed Node.js {artifact.version} from {artifact.url}"

    default_update_handler = default_install_handler

    @remap_kwargs({"packages": "install_args"})
    def default_uninstall_handler(
        self,
        bin_name: BinName,
        install_args: InstallArgs | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
        timeout: int | None = None,
    ) -> bool:
        assert self.install_root is not None
        if self.install_root.exists():
            shutil.rmtree(self.install_root)
        return True
