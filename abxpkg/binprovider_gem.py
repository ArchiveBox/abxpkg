#!/usr/bin/env python3
__package__ = "abxpkg"

import os

from pathlib import Path

from pydantic import Field, model_validator, computed_field
from typing import Self, ClassVar

from .binary import Binary
from .base_types import _HOST_BIN_PATH_ADAPTER
from .base_types import (
    BinProviderName,
    PATHStr,
    BinName,
    HostBinPath,
    InstallArgs,
    abxpkg_install_root_default,
)
from .semver import SemVer
from .binprovider import (
    BinProvider,
    EnvProvider,
    DEFAULT_ENV_PATH,
    log_method_call,
    remap_kwargs,
)
from .logging import format_subprocess_output


DEFAULT_GEM_HOME = Path(os.environ.get("GEM_HOME", "~/.local/share/gem")).expanduser()


class GemProvider(BinProvider):
    name: BinProviderName = "gem"
    _log_emoji = "💎"
    INSTALLER_BIN: BinName = "gem"
    INSTALLER_BINPROVIDERS: ClassVar[tuple[BinProviderName, ...] | None] = (
        "env",
        "brew",
        "nix",
        "apt",
    )

    PATH: PATHStr = DEFAULT_ENV_PATH  # Starts with ambient system PATH; setup_PATH() prepends/appends gem bin_dir depending on whether install_root/bin_dir were overridden.

    install_root: Path | None = Field(
        default_factory=lambda: abxpkg_install_root_default("gem"),
        validation_alias="gem_home",
    )
    # detect_euid_to_use() expands/fills this to the active gem bindir and setup() ensures
    # it exists before gem writes wrappers that _patch_generated_wrappers() later edits.
    bin_dir: Path | None = Field(default=None, validation_alias="gem_bindir")

    @computed_field
    @property
    def ENV(self) -> "dict[str, str]":
        if not self.install_root:
            return {}
        gem_home = str(self.install_root)
        return {
            "GEM_HOME": gem_home,
            "GEM_PATH": gem_home,
        }

    @computed_field
    @property
    def is_valid(self) -> bool:
        return super().is_valid

    @model_validator(mode="after")
    def detect_euid_to_use(self) -> Self:
        """Resolve gem_home/bin_dir defaults and expand any user-relative paths."""
        if self.install_root is None:
            self.install_root = DEFAULT_GEM_HOME
        else:
            self.install_root = self.install_root.expanduser()
        if self.bin_dir is None:
            self.bin_dir = (self.install_root / "bin").expanduser()
        else:
            self.bin_dir = self.bin_dir.expanduser()

        return self

    def setup_PATH(self, no_cache: bool = False) -> None:
        """Populate PATH on first use with gem's bin_dir plus ambient PATH when using the default global gem home."""
        bin_dir = self.bin_dir
        assert bin_dir is not None
        if self.install_root != DEFAULT_GEM_HOME or "bin_dir" in self.model_fields_set:
            self.PATH = self._merge_PATH(bin_dir)
        else:
            self.PATH = self._merge_PATH(bin_dir, PATH=self.PATH)
        super().setup_PATH(no_cache=no_cache)

    def INSTALLER_BINARY(self, no_cache: bool = False, *, install: bool = False):
        from . import DEFAULT_PROVIDER_NAMES, PROVIDER_CLASS_BY_NAME

        loaded = super().INSTALLER_BINARY(no_cache=no_cache, install=install)
        raw_provider_names = os.environ.get("ABXPKG_BINPROVIDERS")
        selected_provider_names = (
            [provider_name.strip() for provider_name in raw_provider_names.split(",")]
            if raw_provider_names
            else list(DEFAULT_PROVIDER_NAMES)
        )
        if raw_provider_names:
            preferred_provider_names = selected_provider_names
        else:
            installer_binproviders = self.INSTALLER_BINPROVIDERS
            assert installer_binproviders is not None
            preferred_provider_names = list(installer_binproviders)
        dependency_providers: list[BinProvider] = [
            EnvProvider(install_root=None, bin_dir=None)
            if provider_name == "env"
            else PROVIDER_CLASS_BY_NAME[provider_name]()
            for provider_name in preferred_provider_names
            if provider_name
            and provider_name in selected_provider_names
            and provider_name in PROVIDER_CLASS_BY_NAME
            and provider_name != self.name
        ]
        ruby_loaded = (
            Binary(
                name="ruby",
                binproviders=dependency_providers,
            ).load(no_cache=no_cache)
            if dependency_providers
            else None
        )
        if (
            ruby_loaded
            and ruby_loaded.loaded_abspath
            and ruby_loaded.loaded_version
            and ruby_loaded.loaded_sha256
        ):
            self.write_cached_binary(
                "ruby",
                ruby_loaded.loaded_abspath,
                ruby_loaded.loaded_version,
                ruby_loaded.loaded_sha256,
                resolved_provider_name=(
                    ruby_loaded.loaded_binprovider.name
                    if ruby_loaded.loaded_binprovider is not None
                    else self.name
                ),
                resolved_provider=ruby_loaded.loaded_binprovider,
                cache_kind="dependency",
            )
        return loaded

    @log_method_call()
    def setup(
        self,
        *,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
    ) -> None:
        install_root = self.install_root
        bin_dir = self.bin_dir
        assert install_root is not None
        assert bin_dir is not None
        if self.euid is None:
            self.euid = self.detect_euid(
                owner_paths=(install_root, bin_dir),
                preserve_root=True,
            )
        install_root.mkdir(parents=True, exist_ok=True)
        bin_dir.mkdir(parents=True, exist_ok=True)

    def _patch_generated_wrappers(self) -> None:
        """Patch generated Ruby wrappers so they stay bound to this provider's GEM_HOME."""
        install_root = self.install_root
        bin_dir = self.bin_dir
        assert install_root is not None
        assert bin_dir is not None
        gem_home = str(install_root)
        previous_gem_use_paths_line = f'Gem.use_paths("{gem_home}", ["{gem_home}"])'
        # Ruby can preload bundled gems (for example did_you_mean) before the
        # launcher runs. Hiding their specifications makes RubyGems unable to
        # resolve already-active dependencies when it activates the managed CLI.
        gem_use_paths_line = (
            f'Gem.use_paths("{gem_home}", '
            f'["{gem_home}", *Gem.loaded_specs.values.map(&:base_dir)].uniq)'
        )

        for wrapper_path in bin_dir.iterdir():
            if not wrapper_path.is_file():
                continue

            wrapper_text = wrapper_path.read_text(encoding="utf-8")
            if (
                gem_use_paths_line in wrapper_text
                or "Gem.activate_bin_path" not in wrapper_text
            ):
                continue

            if previous_gem_use_paths_line in wrapper_text:
                wrapper_text = wrapper_text.replace(
                    previous_gem_use_paths_line,
                    gem_use_paths_line,
                    1,
                )
            elif "require 'rubygems'" in wrapper_text:
                wrapper_text = wrapper_text.replace(
                    "require 'rubygems'",
                    f"require 'rubygems'\n{gem_use_paths_line}",
                    1,
                )
            else:
                wrapper_lines = wrapper_text.splitlines()
                insert_at = (
                    1 if wrapper_lines and wrapper_lines[0].startswith("#!") else 0
                )
                wrapper_lines[insert_at:insert_at] = [gem_use_paths_line, ""]
                wrapper_text = "\n".join(wrapper_lines) + "\n"

            wrapper_path.write_text(wrapper_text, encoding="utf-8")

    def default_docs_url_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> str | None:
        package = self._docs_url_package_name(bin_name)
        if not package:
            return None
        return f"https://rubygems.org/gems/{package}"

    def default_abspath_handler(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
        **context,
    ) -> HostBinPath | None:
        abspath = super().default_abspath_handler(
            bin_name,
            no_cache=no_cache,
            **context,
        )
        if abspath:
            return _HOST_BIN_PATH_ADAPTER.validate_python(abspath)
        if isinstance(bin_name, Path):
            return None
        assert self.install_root is not None
        package = self.get_package_names(bin_name)[0]
        for gem_dir in sorted(
            (self.install_root / "gems").glob(f"{package}-*"),
            reverse=True,
        ):
            for library_name in self.get_library_names(bin_name):
                library_path = Path(*library_name.split("/"))
                for candidate in (
                    gem_dir / "lib" / library_path.with_suffix(".rb"),
                    gem_dir / "lib" / library_path / "version.rb",
                ):
                    if candidate.is_file():
                        return candidate
        return None

    def default_version_handler(
        self,
        bin_name: BinName,
        abspath: HostBinPath | None = None,
        timeout: int | None = None,
        no_cache: bool = False,
        **context,
    ) -> SemVer | None:
        if abspath and os.access(abspath, os.X_OK):
            try:
                return self._version_from_exec(
                    bin_name,
                    abspath=abspath,
                    timeout=timeout,
                )
            except ValueError:
                pass
        assert self.install_root is not None
        package = self.get_package_names(bin_name)[0]
        versions = [
            SemVer.parse(path.name.removeprefix(f"{package}-"))
            for path in (self.install_root / "gems").glob(f"{package}-*")
        ]
        return max((version for version in versions if version), default=None)

    def default_search_handler(
        self,
        bin_name: str,
        min_version: SemVer | None = None,
        min_release_age: float | None = None,
        timeout: int | None = None,
        **context,
    ) -> list:
        """Search rubygems.org for gems whose name matches bin_name (substring)."""
        from .binary import Binary

        # Use ``self.INSTALLER_BINARY`` so gem's auto-install logic
        # kicks in if env's gem is missing/broken.
        installer = self.INSTALLER_BINARY(no_cache=bool(context.get("no_cache", False)))
        assert installer and installer.loaded_abspath
        # ``gem search`` interprets the query as a regex and returns:
        #   <gem> (<version> [<platform>], ...)
        proc = self.exec(
            bin_name=installer.loaded_abspath,
            cmd=["search", str(bin_name), "--remote", "--no-prerelease"],
            quiet=True,
            timeout=timeout,
        )
        results: list = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line or "(" not in line or not line.endswith(")"):
                continue
            gem_name = line.split("(", 1)[0].strip()
            version_str = line.split("(", 1)[1].rsplit(")", 1)[0].split(",")[0].strip()
            if not gem_name or str(bin_name) not in gem_name:
                continue
            results.append(
                Binary(
                    name=gem_name,
                    description=f"{version_str} ({self.name})",
                    binproviders=[self],
                    overrides={self.name: {"install_args": [gem_name]}},
                ),
            )
        return results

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
        if min_version and not any(arg.startswith("--version") for arg in install_args):
            install_args = ["--version", f">={min_version}", *install_args]
        installer_bin = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert installer_bin

        proc = self.exec(
            bin_name=installer_bin,
            cmd=[
                "install",
                "--install-dir",
                str(self.install_root),
                "--bindir",
                str(self.bin_dir),
                "--no-document",
                *install_args,
            ],
            timeout=timeout,
        )
        if proc.returncode != 0:
            self._raise_proc_error("install", install_args, proc)

        self._patch_generated_wrappers()
        return format_subprocess_output(proc.stdout, proc.stderr)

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
        if min_version and not any(arg.startswith("--version") for arg in install_args):
            # RubyGems supports --version on `gem install`, but not on
            # `gem update`. A version-floor update is still an install in
            # RubyGems terms: it upgrades the named gem while honoring the
            # constraint instead of passing an option the update command rejects.
            return self.default_install_handler(
                bin_name=bin_name,
                install_args=["--version", f">={min_version}", *install_args],
                postinstall_scripts=postinstall_scripts,
                min_release_age=min_release_age,
                min_version=None,
                no_cache=no_cache,
                timeout=timeout,
            )
        installer_bin = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert installer_bin

        proc = self.exec(
            bin_name=installer_bin,
            cmd=[
                "update",
                "--install-dir",
                str(self.install_root),
                "--bindir",
                str(self.bin_dir),
                "--no-document",
                *install_args,
            ],
            timeout=timeout,
        )
        if proc.returncode != 0:
            self._raise_proc_error("update", install_args, proc)

        self._patch_generated_wrappers()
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
            cmd=[
                "uninstall",
                "--all",
                "--executables",
                "--ignore-dependencies",
                "--force",
                "-i",
                str(self.install_root),
                *install_args,
            ],
            timeout=timeout,
        )
        if proc.returncode != 0 and "is not installed in GEM_HOME" not in proc.stderr:
            self._raise_proc_error("uninstall", install_args, proc)

        bindir = self.bin_dir
        assert bindir is not None
        for install_arg in install_args:
            (bindir / install_arg).unlink(missing_ok=True)
        (bindir / bin_name).unlink(missing_ok=True)

        return True
