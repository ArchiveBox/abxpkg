#!/usr/bin/env python3

__package__ = "abxpkg"

import os
import sys
import json
import shlex

from pathlib import Path
from typing import ClassVar, Self

from pydantic import Field, model_validator, computed_field
from .config import user_cache_path

from .binary import Binary
from .base_types import _HOST_BIN_PATH_ADAPTER, _INSTALL_ARGS_ADAPTER
from .base_types import (
    BinProviderName,
    PATHStr,
    BinName,
    InstallArgs,
    HostBinPath,
    abxpkg_cache_dir_default,
    abxpkg_ephemeral_cache_dir_default,
    abxpkg_install_root_default,
    bin_abspath,
)
from .semver import SemVer
from .binprovider import (
    BinProvider,
    EnvProvider,
    env_flag_is_true,
    log_method_call,
    remap_kwargs,
)
from .logging import format_subprocess_output


USER_CACHE_PATH = user_cache_path(
    appname="npm",
    appauthor="abxpkg",
)


class NpmProvider(BinProvider):
    name: BinProviderName = "npm"
    _log_emoji = "📦"
    INSTALLER_BIN: BinName = "npm"
    INSTALLER_BINPROVIDERS: ClassVar[tuple[BinProviderName, ...] | None] = (
        "env",
        "node",
        "brew",
        "apt",
    )
    INSTALLER_VERSION_ARGS: ClassVar[tuple[str, ...] | None] = ()
    FIRST_WRITER_ENV_KEYS: ClassVar[frozenset[str]] = frozenset(
        {"NODE_MODULES_DIR", "NODE_MODULE_DIR"},
    )

    PATH: PATHStr = ""  # Starts empty; setup_PATH() lazily discovers npm local/global bin dirs. When install_root is set this becomes bin_dir only, otherwise it comes from npm prefix state.
    postinstall_scripts: bool | None = Field(
        default_factory=lambda: env_flag_is_true("ABXPKG_POSTINSTALL_SCRIPTS"),
        repr=False,
    )
    min_release_age: float | None = Field(
        default_factory=lambda: float(os.environ.get("ABXPKG_MIN_RELEASE_AGE", "7")),
        repr=False,
    )

    # None = -g global, otherwise it's a path.
    # Default: ABXPKG_NPM_ROOT > ABXPKG_LIB_DIR/npm > None.
    install_root: Path | None = Field(
        default_factory=lambda: abxpkg_install_root_default("npm"),
        validation_alias="npm_prefix",
    )
    # detect_euid_to_use() fills this with ``<install_root>/node_modules/.bin`` in managed
    # mode; ambient mode leaves it unset so _load_PATH() discovers npm's real global bins.
    bin_dir: Path | None = None
    # Optional export directory for logical names that differ from the package's
    # real executable name (for example ``yarn-berry`` -> ``yarn``). Keeping the
    # alias outside node_modules/.bin lets callers expose only the logical name
    # without also putting every package executable on their runtime PATH.
    alias_bin_dir: Path | None = None

    @computed_field
    @property
    def ENV(self) -> "dict[str, str]":
        if not self.install_root:
            return {}
        node_modules_dir = str(self.install_root / "node_modules")
        return {
            "NODE_MODULES_DIR": node_modules_dir,
            "NODE_MODULE_DIR": node_modules_dir,
            "NODE_PATH": node_modules_dir,
            "npm_config_prefix": str(self.install_root),
        }

    def installer_version_handler(
        self,
        bin_name: BinName,
        abspath: HostBinPath | None = None,
        timeout: int | None = None,
        **context,
    ) -> "SemVer | str | None":
        """Read npm's package metadata without starting its full JavaScript CLI."""
        npm_candidate = abspath or bin_abspath(bin_name, PATH=self.PATH)
        if npm_candidate is None:
            return None

        resolved_npm = Path(npm_candidate).resolve(strict=False)
        for parent in (resolved_npm.parent, *resolved_npm.parents):
            package_json = parent / "package.json"
            if not package_json.is_file():
                continue
            try:
                package = json.loads(package_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if package.get("name") == "npm" and SemVer.parse(package.get("version")):
                return package["version"]
        return None

    @property
    def cache_dir(self) -> Path:
        """Return npm's shared package cache dir used for install/update mutations."""
        if env_flag_is_true("ABXPKG_NO_CACHE"):
            return abxpkg_ephemeral_cache_dir_default("npm")
        return abxpkg_cache_dir_default("npm") or Path(USER_CACHE_PATH)

    def _cache_dir(self, no_cache: bool = False) -> Path:
        if no_cache:
            return abxpkg_ephemeral_cache_dir_default("npm")
        return self.cache_dir

    def _cache_arg(self, no_cache: bool = False) -> str:
        cache_dir = self._cache_dir(no_cache)
        return (
            "--no-cache"
            if not self._ensure_writable_cache_dir(cache_dir)
            else f"--cache={cache_dir}"
        )

    def get_cache_info(
        self,
        bin_name: BinName,
        abspath: HostBinPath,
    ) -> dict[str, list[Path]] | None:
        cache_info = super().get_cache_info(bin_name, abspath)
        if cache_info is None or self.install_root is None:
            return cache_info

        package = self.get_package_names(str(bin_name))[0]
        package_json = self.install_root / "node_modules" / package / "package.json"
        if package_json.exists():
            cache_info["fingerprint_paths"].append(package_json)
        return cache_info

    def supports_min_release_age(self, action, no_cache: bool = False) -> bool:
        if action not in ("install", "update"):
            return False

        try:
            npm_abspath = self.INSTALLER_BINARY(
                no_cache=no_cache,
                install=True,
            ).loaded_abspath
            assert npm_abspath
        except Exception:
            return False

        # npm 11+ supports ``--min-release-age``. Probe ``npm install --help``
        # rather than version-sniffing because the flag was backported to
        # several 10.x releases and the exact version varies by distro.
        proc = self.exec(
            bin_name=npm_abspath,
            cmd=["install", "--help"],
            quiet=True,
            timeout=self.version_timeout,
        )
        help_text = "\n".join(
            part.strip() for part in (proc.stdout, proc.stderr) if part.strip()
        )
        return proc.returncode == 0 and "--min-release-age" in help_text

    def supports_postinstall_disable(self, action, no_cache: bool = False) -> bool:
        return action in ("install", "update")

    @staticmethod
    def _install_args_have_option(args: InstallArgs, *options: str) -> bool:
        """Return True when install_args already contains any of the requested options."""
        return any(
            arg == option or arg.startswith(f"{option}=")
            for arg in args
            for option in options
        )

    @staticmethod
    def _install_arg_value(args: InstallArgs, *options: str) -> str | None:
        """Return the explicit value for the first matching CLI option in install_args."""
        for idx, arg in enumerate(args):
            for option in options:
                if arg == option and idx + 1 < len(args):
                    return args[idx + 1]
                if arg.startswith(f"{option}="):
                    return arg.split("=", 1)[1]
        return None

    def default_install_args_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> InstallArgs:
        if str(bin_name) == "puppeteer":
            return ("puppeteer", "@puppeteer/browsers")
        if str(bin_name) in {"browsers", "puppeteer-browsers"}:
            return ("@puppeteer/browsers",)
        return _INSTALL_ARGS_ADAPTER.validate_python(
            super().default_install_args_handler(bin_name, **context)
            or [str(bin_name)],
        )

    def default_docs_url_handler(
        self,
        bin_name: BinName,
        **context,
    ) -> str | None:
        package = self._docs_url_package_name(bin_name)
        if not package:
            return None
        return f"https://www.npmjs.com/package/{package}"

    @computed_field
    @property
    def is_valid(self) -> bool:
        """False if install_root is not created yet or if npm binary is not found in PATH"""
        return super().is_valid

    @model_validator(mode="after")
    def detect_euid_to_use(self) -> Self:
        """Detect the user (UID) to run as when executing npm."""
        if self.bin_dir is None and self.install_root is not None:
            self.bin_dir = self.install_root / "node_modules" / ".bin"

        return self

    def _load_PATH(self, no_cache: bool = False) -> str:
        """Resolve npm's effective bin PATH from the current local/global npm prefixes."""
        PATH = self.PATH

        installer_dir = (
            self._INSTALLER_BINARY.loaded_abspath.parent
            if self._INSTALLER_BINARY and self._INSTALLER_BINARY.loaded_abspath
            else None
        )
        if self.bin_dir:
            entries = [self.alias_bin_dir or self.bin_dir]
            if installer_dir is not None:
                entries.append(installer_dir)
            return self._merge_PATH(*entries)

        try:
            installer_binary = self.INSTALLER_BINARY(no_cache=no_cache)
        except Exception:
            return PATH
        npm_abspath = installer_binary.loaded_abspath
        if not npm_abspath:
            return PATH
        env_provider = EnvProvider(install_root=None, bin_dir=None, euid=self.euid)

        npm_bin_dirs: set[Path] = set()

        # find all local and global npm PATHs
        npm_local_dir = Path(
            env_provider.exec(
                bin_name=npm_abspath,
                cmd=["prefix"],
                quiet=True,
            ).stdout.strip(),
        )

        # start at npm_local_dir and walk up to $HOME (or /), finding all npm bin dirs along the way
        search_dir = npm_local_dir
        stop_if_reached = [str(Path("/")), str(Path("~").expanduser().absolute())]
        num_hops, max_hops = 0, 6
        while num_hops < max_hops and str(search_dir) not in stop_if_reached:
            try:
                npm_bin_dirs.add(list(search_dir.glob("node_modules/.bin"))[0])
                break
            except (IndexError, OSError, Exception):
                # could happen because we dont have permission to access the parent dir, or it's been moved, or many other weird edge cases...
                pass
            search_dir = search_dir.parent
            num_hops += 1

        npm_global_dir = (
            Path(
                env_provider.exec(
                    bin_name=npm_abspath,
                    cmd=["prefix", "-g"],
                    quiet=True,
                ).stdout.strip(),
            )
            / "bin"
        )
        npm_bin_dirs.add(npm_global_dir)

        return self._merge_PATH(*sorted(npm_bin_dirs), PATH=PATH)

    def setup_PATH(self, no_cache: bool = False) -> None:
        """Populate PATH on first use from npm prefix state; install_root mode uses bin_dir only, ambient mode discovers local/global npm bin dirs."""
        self.PATH = self._load_PATH(no_cache=no_cache)
        super().setup_PATH(no_cache=no_cache)

    def INSTALLER_BINARY(self, no_cache: bool = False, *, install: bool = False):
        loaded = super().INSTALLER_BINARY(no_cache=no_cache, install=install)

        # A NodeProvider-owned npm ships with its own runtime. Keep that
        # runtime for the installed package's shebang, including when the
        # package is reloaded through an EnvProvider projection.
        installer_provider = loaded.loaded_binprovider
        try:
            if installer_provider is not None and installer_provider.name == "node":
                node_loaded = installer_provider.load("node", no_cache=no_cache)
            else:
                node_loaded = Binary(
                    name="node",
                    binproviders=[EnvProvider(install_root=None, bin_dir=None)],
                ).load(no_cache=no_cache)
        except Exception:
            node_loaded = None
        if (
            node_loaded
            and node_loaded.loaded_abspath
            and node_loaded.loaded_version
            and node_loaded.loaded_sha256
        ):
            self.write_cached_binary(
                "node",
                node_loaded.loaded_abspath,
                node_loaded.loaded_version,
                node_loaded.loaded_sha256,
                resolved_provider_name=(
                    node_loaded.loaded_binprovider.name
                    if node_loaded.loaded_binprovider is not None
                    else self.name
                ),
                resolved_provider=node_loaded.loaded_binprovider,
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
        """create npm install prefix and node_modules_dir if needed"""
        if not self.PATH:
            self.PATH = self._load_PATH(no_cache=no_cache)
        if self.euid is None:
            self.euid = self.detect_euid(
                owner_paths=(self.install_root, self.bin_dir),
                preserve_root=True,
            )

        if not no_cache:
            self._ensure_writable_cache_dir(self.cache_dir)

        if self.bin_dir:
            self.bin_dir.mkdir(parents=True, exist_ok=True)

    def _build_mutation_args(
        self,
        install_args: InstallArgs,
        *,
        cache_arg: str | None = None,
        postinstall_scripts: bool,
        min_release_age: float,
    ) -> list[str]:
        """Shared ``install``/``update`` CLI args (security flags + prefix)."""
        resolved_cache_arg = cache_arg or self._cache_arg()
        explicit_args = [
            "--force",
            "--no-audit",
            "--no-fund",
            "--loglevel=error",
            resolved_cache_arg,
            *install_args,
        ]
        min_release_age_days = f"{min_release_age:g}"
        extra: list[str] = []
        if not postinstall_scripts and not self._install_args_have_option(
            explicit_args,
            "--ignore-scripts",
        ):
            extra.append("--ignore-scripts")
        if min_release_age > 0 and not self._install_args_have_option(
            explicit_args,
            "--min-release-age",
        ):
            extra.append(f"--min-release-age={min_release_age_days}")

        mutation_args = [
            "--force",
            "--no-audit",
            "--no-fund",
            "--loglevel=error",
            resolved_cache_arg,
            *extra,
        ]
        if self.install_root:
            mutation_args.append(f"--prefix={self.install_root}")
        else:
            mutation_args.append("--global")
        return mutation_args

    def _linked_bin_path(self, bin_name: BinName | HostBinPath) -> Path | None:
        """Return the managed shim path for an npm-installed executable, if any."""
        link_dir = self.alias_bin_dir or self.bin_dir
        if link_dir is None:
            return None
        return link_dir / str(bin_name)

    def _refresh_bin_link(
        self,
        bin_name: BinName | HostBinPath,
        target: HostBinPath,
    ) -> HostBinPath:
        """Recreate the managed shim symlink pointing at the resolved npm executable."""
        link_path = self._linked_bin_path(bin_name)
        assert link_path is not None, "_refresh_bin_link requires bin_dir to be set"
        link_path.parent.mkdir(parents=True, exist_ok=True)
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

    def default_search_handler(
        self,
        bin_name: BinName,
        min_version: SemVer | None = None,
        min_release_age: float | None = None,
        timeout: int | None = None,
        **context,
    ) -> list:
        """Search the npm registry and return installable npm package matches."""
        from .binary import Binary

        results: list = []
        seen: set[str] = set()

        def append_result(pkg: dict) -> None:
            pkg_name = pkg.get("name", "")
            if (
                not pkg_name
                or not (pkg_name[0].isalpha() or pkg_name[0] == "@")
                or pkg_name in seen
                or str(bin_name).lower() not in pkg_name.lower()
            ):
                return
            version_str = pkg.get("version", "")
            description = pkg.get("description", "") or pkg_name
            seen.add(pkg_name)
            results.append(
                Binary(
                    name=pkg_name,
                    description=f"{version_str} - {description}".strip(" -"),
                    binproviders=[self],
                    overrides={self.name: {"install_args": [pkg_name]}},
                ),
            )

        # Registry search uses HTTP; loading or installing through the CLI does not.
        import urllib.parse
        import urllib.request

        registry_url = (
            "https://registry.npmjs.org/-/v1/search?text="
            + urllib.parse.quote(str(bin_name))
            + "&size=25"
        )
        try:
            with urllib.request.urlopen(
                registry_url,
                timeout=timeout or self.version_timeout,
            ) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}

        for entry in data.get("objects", []):
            append_result(entry.get("package", {}))

        if str(bin_name) not in seen:
            exact_url = (
                "https://registry.npmjs.org/"
                + urllib.parse.quote(str(bin_name), safe="")
                + "/latest"
            )
            try:
                with urllib.request.urlopen(
                    exact_url,
                    timeout=timeout or self.version_timeout,
                ) as resp:
                    append_result(json.loads(resp.read().decode("utf-8")))
            except (OSError, json.JSONDecodeError):
                pass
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
        npm_abspath = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert npm_abspath
        assert postinstall_scripts is not None
        install_args = install_args or self.get_install_args(bin_name)
        if min_version:
            install_args = [
                f"{arg}@>={min_version}"
                if arg
                and not arg.startswith(("-", ".", "/"))
                and ":" not in arg.split("/")[0]
                and "@" not in arg.split("/")[-1]
                else arg
                for arg in install_args
            ]
        if self._install_args_have_option(install_args, "--ignore-scripts"):
            postinstall_scripts = False
        explicit_min_release_age = self._install_arg_value(
            install_args,
            "--min-release-age",
        )
        if explicit_min_release_age is not None:
            try:
                min_release_age = float(explicit_min_release_age)
            except ValueError as err:
                raise ValueError(
                    f"{self.__class__.__name__} got invalid --min-release-age value: {explicit_min_release_age!r}",
                ) from err
        else:
            min_release_age = 7.0 if min_release_age is None else min_release_age

        mutation_args = self._build_mutation_args(
            install_args,
            cache_arg=self._cache_arg(no_cache),
            postinstall_scripts=postinstall_scripts,
            min_release_age=min_release_age,
        )
        if no_cache and not self._install_args_have_option(
            [*mutation_args, *install_args],
            "--prefer-online",
            "--prefer-offline",
            "--offline",
        ):
            mutation_args.append("--prefer-online")
        proc = self.exec(
            bin_name=npm_abspath,
            cmd=["install", *mutation_args, *install_args],
            timeout=timeout,
        )

        if proc.returncode != 0:
            self._raise_proc_error("install", install_args, proc)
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
        npm_abspath = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert npm_abspath
        assert postinstall_scripts is not None
        install_args = install_args or self.get_install_args(bin_name)
        if min_version:
            install_args = [
                f"{arg}@>={min_version}"
                if arg
                and not arg.startswith(("-", ".", "/"))
                and ":" not in arg.split("/")[0]
                and "@" not in arg.split("/")[-1]
                else arg
                for arg in install_args
            ]
        if self._install_args_have_option(install_args, "--ignore-scripts"):
            postinstall_scripts = False
        explicit_min_release_age = self._install_arg_value(
            install_args,
            "--min-release-age",
        )
        if explicit_min_release_age is not None:
            try:
                min_release_age = float(explicit_min_release_age)
            except ValueError as err:
                raise ValueError(
                    f"{self.__class__.__name__} got invalid --min-release-age value: {explicit_min_release_age!r}",
                ) from err
        else:
            min_release_age = 7.0 if min_release_age is None else min_release_age

        mutation_args = self._build_mutation_args(
            install_args,
            cache_arg=self._cache_arg(no_cache),
            postinstall_scripts=postinstall_scripts,
            min_release_age=min_release_age,
        )
        if no_cache and not self._install_args_have_option(
            [*mutation_args, *install_args],
            "--prefer-online",
            "--prefer-offline",
            "--offline",
        ):
            mutation_args.append("--prefer-online")
        mutation_verb = "install" if min_version is not None else "update"
        proc = self.exec(
            bin_name=npm_abspath,
            cmd=[mutation_verb, *mutation_args, *install_args],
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
        npm_abspath = self.INSTALLER_BINARY(no_cache=no_cache).loaded_abspath
        assert npm_abspath
        assert postinstall_scripts is not None
        install_args = install_args or self.get_install_args(bin_name)
        if str(bin_name) == "puppeteer" and tuple(install_args) == (
            "puppeteer",
            "@puppeteer/browsers",
        ):
            install_args = ["puppeteer"]
        if self._install_args_have_option(install_args, "--ignore-scripts"):
            postinstall_scripts = False

        cache_arg = self._cache_arg(no_cache)
        explicit_args = [
            "--force",
            "--no-audit",
            "--no-fund",
            "--loglevel=error",
            cache_arg,
            *install_args,
        ]
        uninstall_args = [
            "--force",
            "--no-audit",
            "--no-fund",
            "--loglevel=error",
            cache_arg,
            *(
                ["--ignore-scripts"]
                if (
                    not postinstall_scripts
                    and not self._install_args_have_option(
                        explicit_args,
                        "--ignore-scripts",
                    )
                )
                else []
            ),
        ]
        if self.install_root:
            uninstall_args.append(f"--prefix={self.install_root}")
        else:
            uninstall_args.append("--global")

        proc = self.exec(
            bin_name=npm_abspath,
            cmd=["uninstall", *uninstall_args, *install_args],
            timeout=timeout,
        )

        if proc.returncode != 0:
            self._raise_proc_error("uninstall", install_args, proc)

        return True

    def default_abspath_handler(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
        **context,
    ) -> HostBinPath | None:
        # try searching for the bin_name in BinProvider.PATH first (fastest)
        try:
            abspath = super().default_abspath_handler(bin_name, **context)
            if abspath:
                return _HOST_BIN_PATH_ADAPTER.validate_python(abspath)
        except Exception:
            pass

        # Resolve alternate executable names from the package that was actually
        # installed. This is both authoritative and available offline; a second
        # registry request after a successful install makes entrypoint discovery
        # needlessly flaky.
        try:
            package = self.get_package_names(str(bin_name))[0]
            package_json = (
                self.install_root / "node_modules" / package / "package.json"
                if self.install_root
                else None
            )
            package_info = (
                json.loads(package_json.read_text(encoding="utf-8"))
                if package_json and package_json.is_file()
                else {}
            )
            package_bins = (
                package_info.get("bin", {}) if isinstance(package_info, dict) else {}
            )
            if isinstance(package_bins, str):
                package_bins = {package.rsplit("/", 1)[-1]: package_bins}

            alt_bin_names = package_bins.keys()
            for alt_bin_name in alt_bin_names:
                abspath = bin_abspath(
                    alt_bin_name,
                    PATH=str(self.bin_dir) if self.bin_dir else self.PATH,
                )
                if abspath:
                    direct_abspath = _HOST_BIN_PATH_ADAPTER.validate_python(abspath)
                    if str(alt_bin_name) == str(bin_name) or self.bin_dir is None:
                        return direct_abspath
                    return self._refresh_bin_link(bin_name, direct_abspath)
            if package_json and package_json.is_file():
                return _HOST_BIN_PATH_ADAPTER.validate_python(package_json)
        except Exception:
            pass

        # A managed prefix is authoritative: registry metadata cannot make a
        # missing local package installed. Probing npm here also makes a lookup
        # of an unrelated binary wait for Node startup and a network request.
        if self.install_root is not None:
            return None

        # Global mode can expose an alternate executable on PATH without local
        # prefix metadata. Preserve that discovery path only for ambient tools.
        try:
            npm_abspath = self.INSTALLER_BINARY(no_cache=no_cache).loaded_abspath
            assert npm_abspath
        except Exception:
            return None

        try:
            main_package = self.get_package_names(str(bin_name))[0]
            package_info = json.loads(
                self.exec(
                    bin_name=npm_abspath,
                    cmd=[
                        "show",
                        self._cache_arg(no_cache),
                        "--json",
                        main_package,
                        "bin",
                    ],
                    timeout=self.version_timeout,
                    quiet=True,
                ).stdout.strip(),
            )
            alt_bin_names = (
                package_info.get("bin", package_info)
                if isinstance(package_info, dict)
                else {}
            ).keys()
            for alt_bin_name in alt_bin_names:
                abspath = bin_abspath(
                    alt_bin_name,
                    PATH=str(self.bin_dir) if self.bin_dir else self.PATH,
                )
                if abspath:
                    direct_abspath = _HOST_BIN_PATH_ADAPTER.validate_python(abspath)
                    if str(alt_bin_name) == str(bin_name) or self.bin_dir is None:
                        return direct_abspath
                    return self._refresh_bin_link(bin_name, direct_abspath)
        except Exception:
            pass
        return None

    @staticmethod
    def package_bin(launcher: Path) -> tuple[Path, SemVer, Path] | None:
        """Find the npm bin entry, version and declaring manifest without running npm."""
        executable = launcher.resolve()
        # npm usually symlinks the CLI. Nix wraps it with the packaged Node
        # interpreter instead. Inspect the wrapper for metadata only, leaving
        # the original interpreter and environment intact when executing it.
        if executable.parent.name == "bin":
            modules = executable.parent.parent / "lib" / "node_modules"
            if modules.is_dir():
                try:
                    with executable.open("rb") as f:
                        if f.read(2) != b"#!":
                            return None
                        lines = f.read(65536).decode().splitlines()
                    for line in lines:
                        if not line.startswith("exec "):
                            continue
                        argv = shlex.split(line)
                        if (
                            len(argv) == 4
                            and Path(argv[1]).name == "node"
                            and argv[3] == "$@"
                        ):
                            script = Path(argv[2]).resolve()
                            if script.is_relative_to(modules) and script.is_file():
                                executable = script
                        break
                except (OSError, ValueError):
                    return None

        # Env projections retain the executable, not its install arguments.
        # Require a matching bin entry so an enclosing project's version
        # cannot be mistaken for the installed tool's version.
        for parent in executable.parents:
            try:
                info = json.loads((parent / "package.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(info, dict) or not isinstance(info.get("version"), str):
                continue
            bins = info.get("bin", {})
            entries = bins.values() if isinstance(bins, dict) else [bins]
            if any(
                isinstance(entry, str) and (parent / entry).resolve() == executable
                for entry in entries
            ):
                version = SemVer.parse(info["version"])
                if version:
                    return executable, version, parent / "package.json"
        return None

    def default_version_handler(
        self,
        bin_name: BinName,
        abspath: HostBinPath | None = None,
        timeout: int | None = None,
        no_cache: bool = False,
        **context,
    ) -> SemVer | None:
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

        candidate = abspath or bin_abspath(bin_name, PATH=self.PATH)
        if candidate is not None:
            package = self.package_bin(Path(candidate))
            if package is not None:
                return package[1]

        try:
            npm_abspath = self.INSTALLER_BINARY(no_cache=no_cache).loaded_abspath
            assert npm_abspath
        except Exception:
            return None

        package = None

        # fallback to using npm list to get the installed package version
        try:
            package = self.get_package_names(str(bin_name))[0]

            # npm list --depth=0 --json --prefix=<prefix> "@postlight/parser"
            # (dont use 'npm info @postlight/parser version', it shows *any* available version, not installed version)
            json_output = self.exec(
                bin_name=npm_abspath,
                cmd=[
                    "list",
                    self._cache_arg(no_cache),
                    f"--prefix={self.install_root}"
                    if self.install_root
                    else "--global",
                    "--depth=0",
                    "--json",
                    package,
                ],
                timeout=timeout,
                quiet=True,
            ).stdout.strip()
            # {
            #   "name": "lib",
            #   "dependencies": {
            #     "@postlight/parser": {
            #       "version": "2.2.3",
            #       "overridden": false
            #     }
            #   }
            # }
            package_listing = json.loads(json_output)
            if isinstance(package_listing, list):
                package_listing = package_listing[0] if package_listing else {}
            return package_listing["dependencies"][package]["version"]
        except Exception:
            pass

        try:
            assert package
            root_args = (
                ["root", f"--prefix={self.install_root}"]
                if self.install_root
                else ["root", "--global"]
            )
            modules_dir = Path(
                self.exec(
                    bin_name=npm_abspath,
                    cmd=root_args,
                    timeout=timeout,
                    quiet=True,
                ).stdout.strip(),
            )
            version_str = json.loads(
                (modules_dir / package / "package.json").read_text(),
            )["version"]
            return version_str
        except Exception:
            raise
        return None


if __name__ == "__main__":
    # Usage:
    # ./binprovider_npm.py load @postlight/parser
    # ./binprovider_npm.py install @postlight/parser
    # ./binprovider_npm.py get_version @postlight/parser
    # ./binprovider_npm.py get_abspath @postlight/parser
    result = npm = NpmProvider()
    func = None

    if len(sys.argv) > 1:
        result = func = getattr(npm, sys.argv[1])  # e.g. install

    if len(sys.argv) > 2 and callable(func):
        result = func(sys.argv[2])  # e.g. install ffmpeg

    print(result)
