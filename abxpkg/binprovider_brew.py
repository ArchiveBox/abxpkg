#!/usr/bin/env python3
__package__ = "abxpkg"

import os
import subprocess
import sys
import platform
import shlex
from pathlib import Path

from pydantic import Field, computed_field, model_validator
from typing import ClassVar, Self

from .base_types import _HOST_BIN_PATH_ADAPTER, _PATH_STR_ADAPTER
from .base_types import (
    BinProviderName,
    PATHStr,
    BinName,
    InstallArgs,
    HostBinPath,
    abxpkg_install_root_default,
    bin_abspath,
)
from .semver import SemVer
from .binprovider import BinProvider, BinaryOverrides, env_flag_is_true, remap_kwargs
from .logging import format_subprocess_output

OS = platform.system().lower()

NEW_MACOS_DIR = Path("/opt/homebrew/bin")
OLD_MACOS_DIR = Path("/usr/local/bin")
DEFAULT_MACOS_DIR = NEW_MACOS_DIR if platform.machine() == "arm64" else OLD_MACOS_DIR
DEFAULT_LINUX_DIR = Path("/home/linuxbrew/.linuxbrew/bin")
GUESSED_BREW_PREFIX = (
    DEFAULT_MACOS_DIR.parent if OS == "darwin" else DEFAULT_LINUX_DIR.parent
)


class BrewProvider(BinProvider):
    name: BinProviderName = "brew"
    _log_emoji = "🍺"
    INSTALLER_BIN: BinName = "brew"
    INSTALLER_BINPROVIDERS: ClassVar[tuple[BinProviderName, ...] | None] = (
        "env",
        "bash",
    )
    INSTALLER_OVERRIDES: ClassVar[BinaryOverrides] = {
        "bash": {
            "install": (
                'NONINTERACTIVE=1 /bin/bash -c "$(curl -fsSL '
                'https://raw.githubusercontent.com/Homebrew/install/35da6871c4be7d7fdab2fd505fb7fa667926a2a5/install.sh)"'
                f' && ln -sf {shlex.quote(str(GUESSED_BREW_PREFIX / "bin/brew"))} "$BIN_DIR/brew"'
            ),
        },
    }
    INSTALLER_VERSION_ARGS: ClassVar[tuple[str, ...] | None] = ()
    # These variables control Homebrew itself. They belong on subprocesses
    # executed by this provider, but must not leak into a combined dependency
    # environment where `brew` may be a host binary selected by EnvProvider.
    EXEC_ONLY_ENV_KEYS: ClassVar[frozenset[str]] = frozenset(
        {
            "HOMEBREW_PREFIX",
            "HOMEBREW_CELLAR",
            "HOMEBREW_NO_INSTALL_CLEANUP",
        },
    )

    PATH: PATHStr = f"{DEFAULT_LINUX_DIR}:{NEW_MACOS_DIR}:{OLD_MACOS_DIR}"  # Seeded with common brew bin roots; setup_PATH() lazily normalizes it to the resolved brew/runtime bin dirs.
    postinstall_scripts: bool | None = Field(
        default_factory=lambda: env_flag_is_true("ABXPKG_POSTINSTALL_SCRIPTS"),
        repr=False,
    )

    install_root: Path | None = Field(
        default_factory=lambda: (
            abxpkg_install_root_default("brew") or GUESSED_BREW_PREFIX
        ),
        validation_alias="brew_prefix",
    )
    # Starts unset so setup_PATH() can infer the real brew prefix first, then normalizes
    # to ``<install_root>/bin`` for the shim/link refresh paths used by load().
    bin_dir: Path | None = None

    @model_validator(mode="after")
    def add_formula_aliases(self) -> Self:
        self.overrides["cargo"] = {
            **self.overrides.get("cargo", {}),
            "install_args": ["rust"],
        }
        self.overrides["gem"] = {
            **self.overrides.get("gem", {}),
            "install_args": ["ruby"],
        }
        return self

    @computed_field
    @property
    def ENV(self) -> "dict[str, str]":
        if not self.install_root:
            return {}
        return {
            "HOMEBREW_PREFIX": str(self.install_root),
            "HOMEBREW_CELLAR": str(self.install_root / "Cellar"),
            # `brew install` may otherwise run a periodic full cleanup and
            # remove dependencies belonging to unrelated host formulae. A
            # provider install must not mutate packages outside its target.
            "HOMEBREW_NO_INSTALL_CLEANUP": "1",
        }

    def installer_version_handler(
        self,
        bin_name: BinName,
        abspath: HostBinPath | None = None,
        timeout: int | None = None,
        **context,
    ) -> "SemVer | str | None":
        """Read Homebrew's repository version from its own git metadata cache."""
        brew_candidate = abspath or bin_abspath(bin_name, PATH=self.PATH)
        if brew_candidate is None:
            return None

        brew_script, describe_cache, _ = self._installer_version_files(brew_candidate)
        try:
            if describe_cache is not None:
                cached_version = describe_cache.read_text(encoding="utf-8").strip()
                if not cached_version.endswith("-dirty") and SemVer.parse(
                    cached_version,
                ):
                    return cached_version
        except OSError:
            pass

        # Homebrew itself uses this lower bound when a shallow/no-git checkout
        # cannot produce a describe result. Read it from the installed script
        # so fallback semantics remain owned by Homebrew, not guessed here.
        try:
            for line in brew_script.read_text(encoding="utf-8").splitlines():
                if 'HOMEBREW_VERSION=">=' not in line:
                    continue
                return SemVer.parse(line.partition(">=")[2])
        except OSError:
            pass
        return None

    @staticmethod
    def _installer_version_files(
        abspath: HostBinPath,
    ) -> tuple[Path, Path | None, list[Path]]:
        repository = Path(abspath).resolve().parent.parent
        brew_script = repository / "Library" / "Homebrew" / "brew.sh"
        git_dir = repository / ".git"
        inputs = [brew_script]
        try:
            if git_dir.is_file():
                inputs.append(git_dir)
                entry = git_dir.read_text(encoding="utf-8").strip()
                if entry.startswith("gitdir:"):
                    git_dir = (
                        repository / entry.removeprefix("gitdir:").strip()
                    ).resolve()
            if git_dir.is_dir():
                head = git_dir / "HEAD"
                inputs.append(head)
                revision = head.read_text(encoding="utf-8").strip()
                if revision.startswith("ref:"):
                    head_ref = revision.removeprefix("ref:").strip()
                    loose_ref = git_dir / head_ref
                    if loose_ref.is_file():
                        inputs.append(loose_ref)
                        revision = loose_ref.read_text(encoding="utf-8").strip()
                    else:
                        packed_refs = git_dir / "packed-refs"
                        if packed_refs.is_file():
                            inputs.append(packed_refs)
                            revision = next(
                                (
                                    line.split(" ", 1)[0]
                                    for line in packed_refs.read_text(
                                        encoding="utf-8",
                                    ).splitlines()
                                    if line.endswith(f" {head_ref}")
                                ),
                                "",
                            )
                describe_cache = git_dir / "describe-cache" / revision
                if describe_cache.is_file():
                    inputs.append(describe_cache)
                    return brew_script, describe_cache, inputs
        except OSError:
            pass
        return brew_script, None, inputs

    @classmethod
    def installer_version_fingerprint_paths(cls, abspath: HostBinPath) -> list[Path]:
        return [
            path for path in cls._installer_version_files(abspath)[2] if path.is_file()
        ]

    def supports_min_release_age(self, action, no_cache: bool = False) -> bool:
        return False

    def supports_postinstall_disable(self, action, no_cache: bool = False) -> bool:
        return action == "install"

    def _exec_bin_abspath(self, bin_abspath: Path) -> Path:
        installer = self._INSTALLER_BINARY
        if (
            installer is not None
            and installer.loaded_abspath == bin_abspath
            and installer.loaded_binprovider is not None
        ):
            return installer.loaded_binprovider._exec_bin_abspath(bin_abspath)
        return super()._exec_bin_abspath(bin_abspath)

    def _brew_prefixes(self, no_cache: bool = False) -> list[Path]:
        """Collect candidate Homebrew prefixes from the installer binary and current PATH."""
        prefixes: list[Path] = []
        seen: set[str] = set()

        def add_prefix(bin_dir_or_prefix: Path) -> None:
            prefix = (
                bin_dir_or_prefix.parent
                if bin_dir_or_prefix.name == "bin"
                else bin_dir_or_prefix
            )
            prefix_str = str(prefix)
            if prefix_str in seen:
                return
            seen.add(prefix_str)
            prefixes.append(prefix)

        installer_binary = None if no_cache else self._INSTALLER_BINARY
        if installer_binary is None or installer_binary.loaded_abspath is None:
            try:
                installer_binary = self._resolve_installer_binary(no_cache=no_cache)
            except Exception:
                installer_binary = None
        installer_abspath = (
            installer_binary.loaded_abspath
            if installer_binary and installer_binary.loaded_abspath
            else None
        )
        if installer_abspath:
            add_prefix(Path(installer_abspath).parent)

        for bin_dir in self.PATH.split(":"):
            if not bin_dir:
                continue
            add_prefix(Path(bin_dir))

        return prefixes

    def _brew_search_paths(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
    ) -> PATHStr:
        """Build the brew-specific bin search PATH for the requested formula names."""
        package_names = [
            package
            for package in self.get_install_args(str(bin_name), quiet=True)
            if isinstance(package, str) and package and not package.startswith("-")
        ] or [str(bin_name)]

        search_paths: list[str] = []
        seen: set[str] = set()

        def add_path(path: Path) -> None:
            path_str = str(path)
            if path_str in seen:
                return
            seen.add(path_str)
            search_paths.append(path_str)

        for prefix in self._brew_prefixes(no_cache=no_cache):
            for package in package_names:
                add_path(prefix / "opt" / package / "bin")
                add_path(prefix / "opt" / package / "libexec" / "bin")
                for cellar_bin in (prefix / "Cellar" / package).glob("*/bin"):
                    add_path(cellar_bin)
                for cellar_bin in (prefix / "Cellar" / package).glob("*/libexec/bin"):
                    add_path(cellar_bin)

        for bin_dir in self.PATH.split(":"):
            if bin_dir:
                add_path(Path(bin_dir))

        return _PATH_STR_ADAPTER.validate_python(search_paths)

    def _linked_bin_path(self, bin_name: BinName | HostBinPath) -> Path | None:
        """Return the managed shim path for a loaded brew binary, if shimming is enabled."""
        if self.bin_dir is None:
            return None
        return self.bin_dir / str(bin_name)

    def _refresh_bin_link(
        self,
        bin_name: BinName | HostBinPath,
        target: HostBinPath,
    ) -> HostBinPath:
        """Repoint the managed shim path at the latest resolved brew binary target."""
        link_path = self._linked_bin_path(bin_name)
        assert link_path is not None, "_refresh_bin_link requires bin_dir to be set"
        link_path.parent.mkdir(parents=True, exist_ok=True)
        # When running as root but brew itself drops to its owner uid via
        # ``self.exec``, we also need the managed shim dir (and its parents)
        # traversable by that target uid so version probes / load() calls from
        # the dropped-privilege subprocess can reach the symlink.
        current_euid = os.geteuid()
        target_uid = self.EUID
        if current_euid == 0 and target_uid not in (0, current_euid):
            try:
                pw_record = self.get_pw_record(target_uid)
                os.chown(link_path.parent, target_uid, pw_record.pw_gid)
            except Exception:
                pass
            walk_path = link_path.parent
            while walk_path != walk_path.parent:
                try:
                    mode = walk_path.stat().st_mode
                    walk_path.chmod(mode | 0o055)
                except Exception:
                    break
                walk_path = walk_path.parent
        # Idempotent refresh: skip when shim already points at target.
        # Rewriting on every load() bumps mtime and churns the inode,
        # which invalidates fingerprint caches unnecessarily.
        if link_path.is_symlink():
            try:
                if link_path.readlink() == Path(target):
                    return _HOST_BIN_PATH_ADAPTER.validate_python(link_path)
            except OSError:
                pass
        if link_path.exists() or link_path.is_symlink():
            link_path.unlink(missing_ok=True)
        link_path.symlink_to(target)
        return _HOST_BIN_PATH_ADAPTER.validate_python(link_path)

    def setup_PATH(self, no_cache: bool = False) -> None:
        """Populate PATH on first use from the resolved brew prefix and known runtime brew bin dirs."""
        # Rebuild PATH on first use, when the caller forces no_cache, or when
        # PATH is still empty — the last case covers provider copies that
        # inherited a resolved ``_INSTALLER_BINARY`` but an unset ``PATH``.
        if (
            no_cache
            or not self.PATH
            or self._INSTALLER_BINARY is None
            or self._INSTALLER_BINARY.loaded_abspath is None
        ):
            install_root = self.install_root
            assert install_root is not None
            if self.bin_dir is None:
                self.bin_dir = install_root / "bin"

            brew_binary = None
            try:
                # A fallback provider may be probed before apt installs a missing
                # formula. Looking for installed packages must not install brew.
                brew_binary = self._resolve_installer_binary(no_cache=no_cache)
            except Exception:
                brew_binary = None
            brew_abspath = (
                brew_binary.loaded_abspath
                if brew_binary and brew_binary.loaded_abspath
                else None
            )
            if not brew_abspath:
                self.PATH = ""
            else:
                bin_dirs: list[str] = []
                seen: set[str] = set()

                def add_bin_dir(path: Path) -> None:
                    path_str = str(path)
                    if path_str in seen:
                        return
                    seen.add(path_str)
                    bin_dirs.append(path_str)

                add_bin_dir(Path(brew_abspath).parent)

                if OS == "darwin":
                    for path in (DEFAULT_MACOS_DIR, NEW_MACOS_DIR, OLD_MACOS_DIR):
                        if os.path.isdir(path) and os.access(path, os.R_OK):
                            add_bin_dir(path)
                else:
                    if os.path.isdir(DEFAULT_LINUX_DIR) and os.access(
                        DEFAULT_LINUX_DIR,
                        os.R_OK,
                    ):
                        add_bin_dir(DEFAULT_LINUX_DIR)

                if self.install_root == GUESSED_BREW_PREFIX:
                    self.install_root = self._brew_prefixes(no_cache=no_cache)[0]
                    self.bin_dir = self.install_root / "bin"
                self.PATH = _PATH_STR_ADAPTER.validate_python(bin_dirs)
        super().setup_PATH(no_cache=no_cache)

    def default_docs_url_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> str | None:
        package = self._docs_url_package_name(bin_name)
        if not package:
            return None
        return f"https://formulae.brew.sh/formula/{package}"

    @remap_kwargs({"packages": "install_args"})
    def default_install_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
        timeout: int | None = None,
    ) -> str:
        install_args = install_args or self.get_install_args(bin_name)

        installer_bin = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert installer_bin

        assert postinstall_scripts is not None
        # Homebrew owns auto-update timing and HOMEBREW_NO_AUTO_UPDATE. A
        # process-local timer forced a full update on every fresh abxpkg call.

        proc = self.exec(
            bin_name=installer_bin,
            cmd=[
                "install",
                *(
                    ["--skip-post-install"]
                    if (
                        not postinstall_scripts
                        and not any(
                            arg.startswith("--skip-post-install")
                            for arg in install_args
                        )
                    )
                    else []
                ),
                *install_args,
            ],
            timeout=timeout,
        )
        proc_output = format_subprocess_output(proc.stdout, proc.stderr)
        if (
            proc.returncode != 0
            and "The `brew link` step did not complete successfully" in proc_output
        ):
            for package in dict.fromkeys(
                arg
                for arg in install_args
                if isinstance(arg, str) and not arg.startswith("-")
            ):
                link_proc = self.exec(
                    bin_name=installer_bin,
                    cmd=["link", "--overwrite", package],
                    timeout=timeout,
                )
                if link_proc.returncode != 0:
                    self._raise_proc_error("install", install_args, link_proc)
            return proc_output
        if proc.returncode != 0:
            self._raise_proc_error("install", install_args, proc)

        # If brew said "already installed" but the resulting binary doesn't
        # actually run (e.g. an upstream uninstall removed a shared library
        # the formula was linked against — happens on stale CI runners
        # where ``brew install rust`` is a no-op even though
        # ``cargo --version`` exits 127 with "libllhttp.so not found"),
        # automatically ``brew reinstall`` to relink against the current
        # set of dependencies. Only run the reinstall when both signals
        # match so a healthy already-installed package is just a fast path.
        if (
            "already installed" in proc_output.lower()
            and not self._installed_binary_executes(bin_name)
        ):
            for package in dict.fromkeys(
                arg
                for arg in install_args
                if isinstance(arg, str) and not arg.startswith("-")
            ):
                reinstall_proc = self.exec(
                    bin_name=installer_bin,
                    cmd=["reinstall", package],
                    timeout=timeout,
                )
                if reinstall_proc.returncode != 0:
                    self._raise_proc_error(
                        "install",
                        install_args,
                        reinstall_proc,
                    )
        return proc_output

    def _installed_binary_executes(self, bin_name: str) -> bool:
        """Return True iff ``<brew-installed bin_name> --version`` exits cleanly.

        Used to detect the case where ``brew install`` reports the package
        is already installed but the on-disk binary is broken (e.g. its
        dynamic-link dependencies got purged by a separate uninstall).
        """
        self.setup_PATH(no_cache=True)
        candidate = bin_abspath(bin_name, PATH=self.PATH)
        if not candidate:
            # No binary on disk to test — defer the call (the post-install
            # load() will still validate the install via the version probe).
            return True
        try:
            proc = subprocess.run(
                [str(candidate), "--version"],
                capture_output=True,
                text=True,
                timeout=self.version_timeout,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return proc.returncode == 0

    @remap_kwargs({"packages": "install_args"})
    def default_update_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
        timeout: int | None = None,
    ) -> str:
        install_args = install_args or self.get_install_args(bin_name)

        installer_bin = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert installer_bin

        # Homebrew owns auto-update timing and HOMEBREW_NO_AUTO_UPDATE. A
        # process-local timer forced a full update on every fresh abxpkg call.

        proc = self.exec(
            bin_name=installer_bin,
            cmd=[
                "upgrade",
                *install_args,
            ],
            timeout=timeout,
        )
        if proc.returncode != 0:
            self._raise_proc_error("update", install_args, proc)
        return format_subprocess_output(proc.stdout, proc.stderr)

    @remap_kwargs({"packages": "install_args"})
    def default_uninstall_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
        timeout: int | None = None,
    ) -> bool:
        install_args = install_args or self.get_install_args(bin_name)

        installer_bin = self.INSTALLER_BINARY(no_cache=no_cache).loaded_abspath
        assert installer_bin

        proc = self.exec(
            bin_name=installer_bin,
            cmd=["uninstall", *install_args],
            timeout=timeout,
        )
        if proc.returncode != 0:
            self._raise_proc_error("uninstall", install_args, proc)

        linked_bin = self._linked_bin_path(bin_name)
        if linked_bin is not None:
            linked_bin.unlink(missing_ok=True)

        return True

    def default_search_handler(
        self,
        bin_name: BinName,
        min_version: SemVer | None = None,
        min_release_age: float | None = None,
        timeout: int | None = None,
        **context,
    ) -> list:
        """Search homebrew formulae for packages whose name matches bin_name (substring)."""
        from .binary import Binary

        # Use ``self.INSTALLER_BINARY`` so brew's auto-install logic
        # kicks in if env's brew is missing/broken. The deadlock filter
        # in ``BinProvider.INSTALLER_BINARY`` keeps this safe under
        # restrictive ``--binproviders`` configs.
        installer = self.INSTALLER_BINARY(no_cache=bool(context.get("no_cache", False)))
        assert installer and installer.loaded_abspath
        # ``brew search --formula <text>`` returns one matching formula name per line.
        proc = self.exec(
            bin_name=installer.loaded_abspath,
            cmd=["search", "--formula", str(bin_name)],
            quiet=True,
            timeout=timeout,
        )
        results: list = []
        for line in proc.stdout.splitlines():
            pkg_name = line.strip().rstrip(" *")
            if (
                not pkg_name
                or str(bin_name) not in pkg_name
                or pkg_name.startswith("=")
            ):
                continue
            results.append(
                Binary(
                    name=pkg_name,
                    description=f"{pkg_name} ({self.name} formula)",
                    binproviders=[self],
                    overrides={self.name: {"install_args": [pkg_name]}},
                ),
            )
        return results

    def default_abspath_handler(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
        **context,
    ) -> HostBinPath | None:
        # Installer binary: delegate to base class (avoids recursion via _brew_search_paths)
        if str(bin_name) == self.INSTALLER_BIN:
            try:
                abspath = super().default_abspath_handler(
                    bin_name,
                    no_cache=no_cache,
                    **context,
                )
                if abspath:
                    return _HOST_BIN_PATH_ADAPTER.validate_python(abspath)
            except Exception:
                return None
            return None

        if not self.PATH:
            return None

        # Authoritative lookup: search brew's own Cellar / opt / PATH
        # entries for the real formula binary. The managed ``bin_dir``
        # shim is a convenience side-effect of install — never a source
        # of truth — so we always consult brew's paths first and only
        # refresh the shim to match the freshly-resolved target.
        linked_bin = self._linked_bin_path(bin_name)
        search_paths = self._brew_search_paths(bin_name, no_cache=no_cache)
        abspath = bin_abspath(bin_name, PATH=search_paths)
        if abspath:
            if linked_bin is None or Path(abspath).parent == self.bin_dir:
                return abspath
            return self._refresh_bin_link(bin_name, abspath)

        # Homebrew can only list installed formula files from its Cellar. An
        # empty Cellar needs no Ruby process (or formula API download), even
        # when the requested name is an alias. Read the directories each time
        # so an installation by another process becomes visible immediately.
        try:
            if not any(
                child.is_dir()
                for prefix in self._brew_prefixes(no_cache=no_cache)
                for child in (prefix / "Cellar").glob("*")
            ):
                return None
        except OSError:
            pass

        try:
            brew_abspath = self._resolve_installer_binary(
                no_cache=no_cache,
            ).loaded_abspath
            assert brew_abspath
        except Exception:
            return None

        for package in self.get_install_args(str(bin_name)) or [str(bin_name)]:
            try:
                paths = (
                    self.exec(
                        bin_name=brew_abspath,
                        cmd=["list", "--formula", package],
                        timeout=self.version_timeout,
                        quiet=True,
                    )
                    .stdout.strip()
                    .split("\n")
                )
                for path_str in paths:
                    path = Path(path_str.strip())
                    if path.name != str(bin_name):
                        continue
                    if path.is_file() and os.access(path, os.X_OK):
                        direct_abspath = bin_abspath(path)
                        if not direct_abspath:
                            continue
                        if linked_bin is None or direct_abspath.parent == self.bin_dir:
                            return direct_abspath
                        return self._refresh_bin_link(bin_name, direct_abspath)
            except Exception:
                pass

    def default_version_handler(
        self,
        bin_name: BinName,
        abspath: HostBinPath | None = None,
        timeout: int | None = None,
        no_cache: bool = False,
        **context,
    ) -> SemVer | None:
        # shortcut: if we already have the Cellar abspath, extract the version from it
        if abspath and "/Cellar/" in str(abspath):
            # /opt/homebrew/Cellar/curl/8.10.1/bin/curl -> 8.10.1
            version = str(abspath).rsplit(f"/bin/{bin_name}", 1)[0].rsplit("/", 1)[-1]
            if version:
                parsed_version = SemVer.parse(version)
                if parsed_version:
                    return parsed_version

        # fallback to running $ <bin_name> --version
        try:
            version = self._version_from_exec(
                bin_name,
                abspath=abspath,
                timeout=timeout,
            )
            if version:
                return version
        except ValueError:
            pass

        try:
            brew_abspath = self.INSTALLER_BINARY(no_cache=no_cache).loaded_abspath
            assert brew_abspath
        except Exception:
            return None

        # fallback to using brew list to get the package version (faster than brew info)
        for package in self.get_install_args(str(bin_name)) or [str(bin_name)]:
            try:
                paths = (
                    self.exec(
                        bin_name=brew_abspath,
                        cmd=[
                            "list",
                            "--formulae",
                            package,
                        ],
                        timeout=timeout,
                        quiet=True,
                    )
                    .stdout.strip()
                    .split("\n")
                )
                # /opt/homebrew/Cellar/curl/8.10.1/bin/curl
                cellar_abspath = [
                    line
                    for line in paths
                    if "/Cellar/" in line and line.rstrip("/").endswith(f"/{bin_name}")
                ][0].strip()
                path = Path(cellar_abspath)
                if "Cellar" in path.parts:
                    cellar_idx = path.parts.index("Cellar")
                    if len(path.parts) > cellar_idx + 2:
                        version = path.parts[cellar_idx + 2]
                        if version:
                            parsed_version = SemVer.parse(version)
                            if parsed_version:
                                return parsed_version
            except Exception:
                pass

        # fallback to using brew info to get the version (slowest method of all)
        install_args = self.get_install_args(str(bin_name)) or [str(bin_name)]
        main_package = install_args[0]  # assume first package in list is the main one
        try:
            version_str = (
                self.exec(
                    bin_name=brew_abspath,
                    cmd=[
                        "info",
                        "--quiet",
                        main_package,
                    ],
                    quiet=True,
                    timeout=timeout,
                )
                .stdout.strip()
                .split("\n")[0]
            )
            # ==> curl: stable 8.10.1 (bottled), HEAD [keg-only]
            return version_str
        except Exception:
            return None

        return None


if __name__ == "__main__":
    # Usage:
    # ./binprovider_brew.py load yt-dlp
    # ./binprovider_brew.py install pip
    # ./binprovider_brew.py get_version pip
    # ./binprovider_brew.py get_abspath pip
    result = brew = BrewProvider()
    func = None

    if len(sys.argv) > 1:
        result = func = getattr(brew, sys.argv[1])  # e.g. install

    if len(sys.argv) > 2 and callable(func):
        result = func(sys.argv[2])  # e.g. install ffmpeg

    print(result)
