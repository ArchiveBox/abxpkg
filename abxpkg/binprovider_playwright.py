#!/usr/bin/env python3

__package__ = "abxpkg"

import os
import shlex
import shutil
import sys
import platform
from contextlib import nullcontext
from pathlib import Path
from typing import ClassVar
from collections.abc import Iterable

from pydantic import Field, computed_field

from .base_types import _HOST_BIN_PATH_ADAPTER, _INSTALL_ARGS_ADAPTER
from .base_types import (
    BinName,
    BinProviderName,
    HostBinPath,
    InstallArgs,
    PATHStr,
    abxpkg_install_root_default,
    bin_abspath,
)
from .binprovider import (
    BinProvider,
    BinProviderUnavailableError,
    EnvProvider,
    log_method_call,
    remap_kwargs,
)
from .logging import format_command, format_subprocess_output, get_logger
from .semver import SemVer

logger = get_logger(__name__)

CLAUDE_SANDBOX_NO_PROXY = (
    "localhost,127.0.0.1,169.254.169.254,metadata.google.internal,"
    ".svc.cluster.local,.local"
)


class PlaywrightProvider(BinProvider):
    """Playwright browser installer provider.

    Drives ``playwright install <install_args>`` against the ``playwright``
    package. When ``playwright_root`` is set it acts
    as the abxpkg install root: a dedicated pnpm project is nested under
    it, ``bin_dir`` surfaces each requested browser so ``load(bin_name)``
    finds it directly, and ``PLAYWRIGHT_BROWSERS_PATH`` is pinned to
    ``<install_root>/cache`` for every subprocess the provider runs.
    When ``playwright_root`` is left unset, playwright picks its own
    default browsers path (``$PLAYWRIGHT_BROWSERS_PATH`` from the
    ambient env, otherwise ``~/.cache/ms-playwright`` on Linux), the
    pnpm CLI bootstraps against the host's pnpm global mode, and ``load()``
    returns the resolved ``executablePath()`` directly without
    creating any install_root/bin_dir symlinks.

    ``--with-deps`` installs system packages and requires root on
    Linux, so ``euid`` defaults to ``0``: the base ``BinProvider.exec``
    machinery routes every subprocess through ``sudo -n -- ...`` first
    on non-root hosts, falls back to running without sudo if that
    fails, and merges both stderr outputs if both attempts fail. On
    root hosts it just runs directly.
    """

    name: BinProviderName = "playwright"
    _log_emoji = "🎬"
    INSTALLER_BIN: BinName = "playwright"
    INSTALLER_BINPROVIDERS: ClassVar[tuple[BinProviderName, ...] | None] = (
        "env",
        "pnpm",
    )

    PATH: PATHStr = ""  # Starts empty; setup_PATH() fills it with bin_dir and any install_root/pnpm helper bins.
    postinstall_scripts: bool | None = Field(default=None, repr=False)
    min_release_age: float | None = Field(default=None, repr=False)

    # ``playwright_root`` is the abxpkg-managed provider root dir. Leave
    # unset to let playwright use its own OS-default browsers path.
    # Default: ABXPKG_PLAYWRIGHT_ROOT > ABXPKG_LIB_DIR/playwright > None.
    install_root: Path | None = Field(
        default_factory=lambda: abxpkg_install_root_default("playwright"),
        validation_alias="playwright_root",
    )
    # Only set in managed mode: setup()/default_abspath_handler() use it to create and read
    # stable browser shims under ``<install_root>/bin``; global mode leaves it unset.
    bin_dir: Path | None = None

    # Only Linux needs the sudo-first execution path for
    # ``playwright install --with-deps``. On macOS and elsewhere,
    # run as the normal user by default.
    euid: int | None = 0 if platform.system().lower() == "linux" else None
    install_timeout: int = Field(
        default_factory=lambda: int(
            os.environ.get(
                "ABXPKG_PLAYWRIGHT_INSTALL_TIMEOUT",
                os.environ.get("ABXPKG_INSTALL_TIMEOUT", "300"),
            ),
        ),
        repr=False,
    )

    @computed_field
    @property
    def ENV(self) -> "dict[str, str]":
        # In managed mode we pin ``PLAYWRIGHT_BROWSERS_PATH`` to
        # ``<install_root>/cache``. In unmanaged mode we leave the
        # ambient env (or playwright's own ``~/.cache/ms-playwright``
        # default) untouched.
        env: dict[str, str] = {}
        if self.install_root is not None:
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(self.install_root / "cache")
        # ``playwright install`` downloads browsers from
        # ``cdn.playwright.dev`` (Azure blob storage) and
        # ``storage.googleapis.com`` depending on the build. In
        # sandboxed environments the egress proxy's NO_PROXY often
        # includes ``.googleapis.com`` / ``.google.com``, which forces
        # the direct connection — which then fails DNS resolution or
        # times out. Mirror the PuppeteerProvider fix: override
        # NO_PROXY / no_proxy to a safe sandbox allowlist so the
        # download goes through the proxy instead.
        ambient_no_proxy = os.environ.get("NO_PROXY") or os.environ.get("no_proxy")
        if not ambient_no_proxy or (
            ".googleapis.com" in ambient_no_proxy.lower()
            or ".google.com" in ambient_no_proxy.lower()
        ):
            env["NO_PROXY"] = CLAUDE_SANDBOX_NO_PROXY
            env["no_proxy"] = CLAUDE_SANDBOX_NO_PROXY
        return env

    def supports_min_release_age(self, action, no_cache: bool = False) -> bool:
        return False

    def supports_postinstall_disable(self, action, no_cache: bool = False) -> bool:
        return False

    def INSTALLER_BINARY(self, no_cache: bool = False, *, install: bool = False):
        from .binary import Binary

        lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        if (
            self.install_root is not None
            and lib_dir
            and str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        ):
            local_cli = (
                Path(lib_dir)
                / "pnpm"
                / "packages"
                / "playwright"
                / "node_modules"
                / ".bin"
                / "playwright"
            )
        elif self.install_root is not None:
            local_cli = (
                self.install_root / "pnpm" / "node_modules" / ".bin" / "playwright"
            )
        else:
            local_cli = None

        if (
            local_cli is not None
            and local_cli.is_file()
            and os.access(local_cli, os.X_OK)
        ):
            if not no_cache:
                loaded = self.load_cached_binary(self.INSTALLER_BIN, local_cli)
                if loaded and loaded.loaded_abspath:
                    self._INSTALLER_BINARY = loaded
                    return loaded
            if (
                not no_cache
                and self._INSTALLER_BINARY
                and self._INSTALLER_BINARY.loaded_abspath == local_cli
                and self._INSTALLER_BINARY.is_valid
            ):
                return self._INSTALLER_BINARY
            env_provider = EnvProvider(
                PATH=str(local_cli.parent),
                install_root=None,
                bin_dir=None,
            )
            from .binprovider_pnpm import PnpmProvider

            env_provider.set_projection_providers(
                [PnpmProvider(install_root=local_cli.parents[2])],
            )
            loaded = env_provider.load(
                bin_name=self.INSTALLER_BIN,
                no_cache=no_cache,
            )
            if loaded and loaded.loaded_abspath:
                if loaded.loaded_version and loaded.loaded_sha256:
                    self.write_cached_binary(
                        self.INSTALLER_BIN,
                        loaded.loaded_abspath,
                        loaded.loaded_version,
                        loaded.loaded_sha256,
                        resolved_provider_name=(
                            loaded.loaded_binprovider.name
                            if loaded.loaded_binprovider is not None
                            else self.name
                        ),
                        resolved_provider=loaded.loaded_binprovider,
                        cache_kind="dependency",
                    )
                node_loaded = Binary(
                    name="node",
                    binproviders=[EnvProvider(install_root=None, bin_dir=None)],
                ).load(no_cache=no_cache)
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
                self._INSTALLER_BINARY = loaded
                return self._INSTALLER_BINARY

        env_provider = EnvProvider(install_root=None, bin_dir=None)
        if self.install_root is None:
            try:
                loaded = env_provider.load(
                    bin_name=self.INSTALLER_BIN,
                    no_cache=no_cache,
                )
            except Exception:
                loaded = None
            if loaded and loaded.loaded_abspath:
                if loaded.loaded_version and loaded.loaded_sha256:
                    self.write_cached_binary(
                        self.INSTALLER_BIN,
                        loaded.loaded_abspath,
                        loaded.loaded_version,
                        loaded.loaded_sha256,
                        resolved_provider_name=(
                            loaded.loaded_binprovider.name
                            if loaded.loaded_binprovider is not None
                            else self.name
                        ),
                        resolved_provider=loaded.loaded_binprovider,
                        cache_kind="dependency",
                    )
                self._INSTALLER_BINARY = loaded
                return self._INSTALLER_BINARY
        node_loaded = Binary(
            name="node",
            binproviders=[env_provider],
        ).load(no_cache=no_cache)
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
        raise BinProviderUnavailableError(
            self.__class__.__name__,
            self.INSTALLER_BIN,
        )

    def setup_PATH(self, no_cache: bool = False) -> None:
        """Populate PATH on first use with bin_dir and any install_root/pnpm helper bin dirs."""
        if self.bin_dir is None and self.install_root is not None:
            self.bin_dir = self.install_root / "bin"
        path_entries: list[Path] = []
        if self.bin_dir is not None:
            path_entries.append(self.bin_dir)
        # In hermetic mode (install_root outside ABXPKG_LIB_DIR), add our own
        # pnpm bin dir. When install_root lives outside ABXPKG_LIB_DIR, this provider adds it directly.
        lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        hermetic = self.install_root is not None and (
            not lib_dir
            or not str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        )
        if hermetic and self.install_root is not None:
            path_entries.append(self.install_root / "pnpm" / "node_modules" / ".bin")
        if path_entries:
            self.PATH = self._merge_PATH(
                *path_entries,
                PATH=self.PATH,
                prepend=True,
            )
        super().setup_PATH(no_cache=no_cache)

    @log_method_call(include_result=True)
    def exec(
        self,
        bin_name,
        cmd=(),
        cwd: Path | str | None = None,
        quiet=False,
        should_log_command: bool = True,
        **kwargs,
    ):
        # ``euid=0`` routes every subprocess through the base class's
        # ``sudo -n -- ...`` fallback on non-root hosts so
        # ``--with-deps`` can apt-get install browser system libs.
        # ``sudo`` strips most env vars by default (``env_reset`` in
        # sudoers), so simply setting ``env["PLAYWRIGHT_BROWSERS_PATH"]``
        # would be silently dropped before reaching the child. Wrap the
        # whole command with the abxpkg-resolved ``env KEY=VAL <cmd>`` instead:
        # ``env`` is a trusted utility that sudo executes happily, and
        # the assignments are CLI args (not env vars) so sudo's filter
        # never sees them. ``env`` then sets the vars and execs the
        # real command. Works identically when sudo isn't involved
        # (root host or already-elevated). The first command token
        # must be an absolute path because sudo's secure_path may not
        # contain our bin_dir.
        env = self.build_exec_env(
            providers=self.exec_env_providers(),
            base_env=(kwargs.pop("env", None) or os.environ),
        )
        env_assignments: list[str] = []
        if self.install_root is not None:
            cache_dir = self.install_root / "cache"
            env["PLAYWRIGHT_BROWSERS_PATH"] = str(cache_dir)
            env_assignments.append(
                f"PLAYWRIGHT_BROWSERS_PATH={cache_dir}",
            )
        # ``NO_PROXY`` / ``no_proxy`` are set by ``ENV`` to rescue
        # browser downloads in sandboxes whose egress proxy NO_PROXY
        # blocks ``cdn.playwright.dev`` / ``storage.googleapis.com``.
        # They must also survive sudo's ``env_reset``, so forward them
        # through the abxpkg-resolved ``env KEY=VAL <cmd>`` wrapper below.
        for proxy_key in ("NO_PROXY", "no_proxy"):
            proxy_value = env.get(proxy_key)
            if proxy_value:
                env_assignments.append(f"{proxy_key}={proxy_value}")
        needs_sudo_env_wrapper = os.geteuid() != 0 and self.EUID != os.geteuid()
        if env_assignments and needs_sudo_env_wrapper:
            resolved_bin = bin_name
            if not os.path.isabs(str(bin_name)):
                resolved_bin = bin_abspath(str(bin_name), PATH=self.PATH)
                if resolved_bin is None:
                    raise RuntimeError(f"abxpkg could not resolve {bin_name}")
            # POSIX ``env``: first non-assignment positional arg is the
            # utility to exec; no ``--`` separator (older coreutils
            # don't support it).
            cmd = [*env_assignments, str(resolved_bin), *cmd]
            env_binary = EnvProvider().load("env", no_cache=True)
            if not env_binary or not env_binary.loaded_abspath:
                raise RuntimeError("abxpkg could not resolve env")
            bin_name = env_binary.loaded_abspath
        # Explicit host binaries can be probed before this provider has ever
        # installed anything. Preserve a caller-supplied cwd, but only use the
        # default installation directory once it actually exists.
        resolved_cwd = cwd
        if resolved_cwd is None:
            resolved_cwd = (
                self.install_root
                if self.install_root is not None and self.install_root.is_dir()
                else Path.cwd()
            )
        return super().exec(
            bin_name=bin_name,
            cmd=cmd,
            cwd=resolved_cwd,
            quiet=quiet,
            should_log_command=should_log_command,
            env=env,
            **kwargs,
        )

    @log_method_call()
    def setup(
        self,
        *,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        min_version: SemVer | None = None,
        no_cache: bool = False,
    ) -> None:
        from .binary import Binary
        from .binprovider_pnpm import PnpmProvider

        if self.install_root is not None:
            self.install_root.mkdir(parents=True, exist_ok=True)
        if self.bin_dir is not None:
            self.bin_dir.mkdir(parents=True, exist_ok=True)
        lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        if (
            self.install_root is not None
            and lib_dir
            and str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        ):
            pnpm_install_root = Path(lib_dir) / "pnpm" / "packages" / "playwright"
        elif self.install_root is not None:
            pnpm_install_root = self.install_root / "pnpm"
        else:
            pnpm_install_root = None
        expected_playwright_module = (
            pnpm_install_root / "node_modules" / "playwright"
            if pnpm_install_root is not None
            else None
        )
        try:
            cached = self.INSTALLER_BINARY(no_cache=no_cache, install=True)
        except Exception:
            cached = None
        if (
            cached
            and cached.loaded_abspath
            and (
                expected_playwright_module is None
                or expected_playwright_module.is_dir()
            )
        ):
            path_entries: list[Path] = []
            if self.bin_dir is not None:
                path_entries.append(self.bin_dir)
            if self.install_root is not None and (
                not lib_dir
                or not str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
            ):
                path_entries.append(
                    self.install_root / "pnpm" / "node_modules" / ".bin",
                )
            if path_entries:
                self.PATH = self._merge_PATH(
                    *path_entries,
                    PATH="",
                    prepend=True,
                )
            return
        # Bootstrap the ``playwright`` package (which ships the CLI
        # and its ``playwright-core`` peer). Nest it under
        # ``playwright_root`` when one is pinned; otherwise leave
        # ``pnpm_install_root`` unset so ``PnpmProvider`` falls back to
        # global mode.
        #
        # Security flags are propagated to the bootstrap install so
        # ``--min-release-age`` / ``--postinstall-scripts`` apply to the
        # ``playwright`` package too, not just the browser download.
        effective_postinstall = (
            self.postinstall_scripts
            if postinstall_scripts is None
            else postinstall_scripts
        )
        effective_min_release_age = (
            self.min_release_age if min_release_age is None else min_release_age
        )
        # playwright's postinstall script downloads browsers — it must
        # run for the CLI to work. Default to True only when the caller
        # didn't express a preference.
        if effective_postinstall is None:
            effective_postinstall = True
        if effective_min_release_age is None:
            effective_min_release_age = 0.0

        # Determine where to install the playwright package.
        # Hermetic: install_root/pnpm
        # Managed ABXPKG_LIB_DIR: ABXPKG_LIB_DIR/pnpm/packages/playwright
        # Global: no install_root (PnpmProvider picks global mode)
        if (
            self.install_root is not None
            and lib_dir
            and str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        ):
            pnpm_install_root = Path(lib_dir) / "pnpm" / "packages" / "playwright"
        elif self.install_root is not None:
            pnpm_install_root = self.install_root / "pnpm"
        else:
            pnpm_install_root = None
        cli_provider = PnpmProvider(
            install_root=pnpm_install_root,
            postinstall_scripts=effective_postinstall,
            min_release_age=effective_min_release_age,
        )
        cli = Binary(
            name="playwright",
            binproviders=[cli_provider],
            postinstall_scripts=effective_postinstall,
            min_release_age=effective_min_release_age,
        ).install(no_cache=no_cache)
        path_entries: list[Path] = []
        if self.bin_dir is not None:
            path_entries.append(self.bin_dir)
        if pnpm_install_root is not None:
            path_entries.append(pnpm_install_root / "node_modules" / ".bin")
        if path_entries:
            self.PATH = self._merge_PATH(
                *path_entries,
                PATH="",
                prepend=True,
            )
        loaded_cli = self.load(self.INSTALLER_BIN, quiet=True, no_cache=True)
        self._INSTALLER_BINARY = (
            loaded_cli if loaded_cli is not None else cli
        )  # bootstrap: seed cache after pnpm install

    def _playwright_browser_path(
        self,
        bin_name: str,
        *,
        no_cache: bool = False,
    ) -> Path | None:
        """Return ``playwright[bin_name].executablePath()`` via node.

        Delegates to ``playwright-core`` so we stay consistent with
        upstream layout across OSes and builds without hardcoding
        browser-specific path patterns. When the helper package root is pinned
        we ``require()`` the absolute ``<prefix>/node_modules/playwright``
        path so the install_root copy wins; otherwise we let node's own
        module resolution find whichever ``playwright`` the host ships.
        """
        from .binary import Binary

        # Find the playwright module to call executablePath().
        # Hermetic: install_root/pnpm/node_modules/playwright
        # Managed ABXPKG_LIB_DIR: ABXPKG_LIB_DIR/pnpm/packages/playwright/node_modules/playwright
        # Global: let node's require() find it
        lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        hermetic = self.install_root is not None and (
            not lib_dir
            or not str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        )
        if hermetic and self.install_root is not None:
            pw_require_target = (
                self.install_root / "pnpm" / "node_modules" / "playwright"
            )
        elif lib_dir:
            pw_require_target = (
                Path(lib_dir)
                / "pnpm"
                / "packages"
                / "playwright"
                / "node_modules"
                / "playwright"
            )
        else:
            pw_require_target = None

        if pw_require_target is not None:
            if not pw_require_target.is_dir():
                return None
            require_arg = str(pw_require_target)
        else:
            require_arg = "playwright"
        script = (
            "const pw=require(process.argv[1]);"
            "const bt=pw[process.argv[2]];"
            "if(!bt){process.exit(2);}"
            "try{process.stdout.write(bt.executablePath());}"
            "catch(e){process.exit(3);}"
        )
        # Resolve node via the normal provider API every time instead of
        # caching hidden provider-local state.
        node_binary = Binary(
            name="node",
            binproviders=[
                EnvProvider(
                    postinstall_scripts=True,
                    min_release_age=0,
                ),
            ],
            postinstall_scripts=True,
            min_release_age=0,
        ).load(no_cache=no_cache)
        if node_binary is None or node_binary.loaded_abspath is None:
            return None
        proc = self.exec(
            bin_name=node_binary.loaded_abspath,
            cmd=["-e", script, require_arg, bin_name],
            quiet=True,
            timeout=self.version_timeout,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        path = Path(proc.stdout.strip())
        return path if path.exists() else None

    def _normalize_install_args(self, install_args: Iterable[str]) -> list[str]:
        normalized: list[str] = []
        for arg in install_args:
            arg_str = str(arg)
            if arg_str.startswith("-"):
                normalized.append(arg_str)
                continue
            browser_name = arg_str.split("@", 1)[0]
            normalized.append(
                "chromium" if browser_name in ("chrome", "chromium") else browser_name,
            )
        return normalized

    def _browser_name(self, bin_name: str, install_args: Iterable[str]) -> str:
        for arg in self._normalize_install_args(install_args):
            if arg.startswith("-"):
                continue
            return arg
        return bin_name

    SUPPORTED_BROWSERS: ClassVar[tuple[str, ...]] = (
        "chromium",
        "chromium-headless-shell",
        "chromium-tip-of-tree",
        "chromium-tip-of-tree-headless-shell",
        "chrome",
        "chrome-beta",
        "msedge",
        "msedge-beta",
        "msedge-dev",
        "firefox",
        "firefox-beta",
        "webkit",
        "webkit-wsl",
        "ffmpeg",
        "winldd",
        "android",
    )

    def default_install_args_handler(self, bin_name: BinName, **context) -> InstallArgs:
        # Reject unrelated packages before setup can bootstrap the installer.
        # Use the existing handler surface so explicit package aliases and
        # custom install_args handlers retain their normal override semantics.
        browser = str(bin_name).split("@", 1)[0]
        if browser != self.INSTALLER_BIN and browser not in self.SUPPORTED_BROWSERS:
            raise ValueError(f"{self.name} does not install {browser!r}")
        if str(bin_name) in ("chrome", "chromium"):
            return ("--with-deps", "chromium")
        return _INSTALL_ARGS_ADAPTER.validate_python(
            super().default_install_args_handler(bin_name, **context)
            or [str(bin_name)],
        )

    def _refresh_symlink(self, bin_name: str, target: Path) -> Path:
        """Refresh the managed browser shim, using a tiny launcher for macOS .app bundles."""
        assert self.bin_dir is not None, (
            "_refresh_symlink must only be called when bin_dir is set"
        )
        link = self.bin_dir / bin_name
        link.parent.mkdir(parents=True, exist_ok=True)
        # On macOS the executable is buried inside a ``.app`` bundle, so
        # write a tiny shell shim instead of a symlink (same pattern as
        # PuppeteerProvider).
        use_shell_shim = os.name == "posix" and ".app/Contents/MacOS/" in str(target)
        desired_script = (
            f'#!/bin/sh\nexec {shlex.quote(str(target))} "$@"\n'
            if use_shell_shim
            else None
        )
        # Idempotent refresh: leave the shim untouched when it already
        # points at ``target``. Rewriting on every ``load()`` would bump
        # the shim's mtime (shell-script case), which breaks callers
        # that stat the shim to validate a freshly-installed binary.
        if link.is_symlink():
            try:
                if os.readlink(link) == str(target):
                    return link
            except OSError:
                pass
        elif use_shell_shim and link.is_file():
            try:
                if link.read_text(encoding="utf-8") == desired_script:
                    return link
            except OSError:
                pass
        if link.exists() or link.is_symlink():
            link.unlink(missing_ok=True)
        if use_shell_shim:
            assert desired_script is not None
            link.write_text(desired_script, encoding="utf-8")
            link.chmod(0o755)
            return link
        link.symlink_to(target)
        return link

    def default_abspath_handler(
        self,
        bin_name: BinName | HostBinPath,
        no_cache: bool = False,
        **context,
    ) -> HostBinPath | None:
        # Installer binary: delegate to base class (searches PATH directly)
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
        # Authoritative lookup: ask ``playwright-core`` where the browser
        # actually lives via its ``executablePath()`` API — never trust
        # the managed ``bin_dir`` shim as a source of truth, it may
        # point at a browser that was removed out-of-band. When
        # playwright-core reports nothing, we report nothing.
        bin_name_str = str(bin_name)
        install_args = self._normalize_install_args(
            self.get_install_args(
                bin_name_str,
                quiet=True,
                no_cache=no_cache,
            )
            or [
                bin_name_str,
            ],
        )
        browser_name = self._browser_name(bin_name_str, install_args)
        resolved = self._playwright_browser_path(
            browser_name,
            no_cache=no_cache,
        )
        if not resolved:
            return None
        # When ``install_root`` is pinned, an ``executablePath()`` hit
        # that points outside our managed cache tree (e.g. an ambient
        # system install) should not satisfy ``load()`` — otherwise an
        # unrelated host-wide playwright install would silently hijack
        # resolution.
        if self.install_root is not None:
            cache_real = (self.install_root / "cache").resolve(strict=False)
            if cache_real not in resolved.resolve(strict=False).parents:
                return None
        if self.bin_dir is None:
            return resolved
        try:
            return self._refresh_symlink(str(bin_name), resolved)
        except OSError:
            return resolved

    def default_search_handler(
        self,
        bin_name: BinName,
        min_version: SemVer | None = None,
        min_release_age: float | None = None,
        timeout: int | None = None,
        **context,
    ) -> list:
        """Match bin_name against playwright's fixed list of supported browsers.

        Playwright doesn't have a package index — only a small hardcoded set
        of browsers it knows how to install — so we match the query as a
        substring against that set and return a Binary per match.
        """
        from .binary import Binary

        return [
            Binary(
                name=browser,
                description=f"playwright browser ({browser})",
                binproviders=[self],
                overrides={self.name: {"install_args": [browser]}},
            )
            for browser in self.SUPPORTED_BROWSERS
            if str(bin_name) in browser
        ]

    @remap_kwargs({"packages": "install_args"})
    def default_install_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        timeout: int | None = None,
        no_cache: bool = False,
        **context,
    ) -> str:
        install_args = self._normalize_install_args(
            install_args or self.get_install_args(bin_name),
        )
        browser_name = self._browser_name(bin_name, install_args)
        merged_args = install_args
        if no_cache and "--force" not in merged_args:
            merged_args = ["--force", *merged_args]

        if self.dry_run:
            return f"DRY_RUN would run: playwright install {' '.join(merged_args)}"

        effective_timeout = timeout if timeout is not None else self.install_timeout
        installer_bin = self.INSTALLER_BINARY(
            no_cache=no_cache,
            install=True,
        ).loaded_abspath
        assert installer_bin
        install_cmd = ["install", *merged_args]
        from .binprovider_apt import AptProvider

        # Independent browser roots still share the host's APT database.
        # Playwright's --with-deps runs apt-get itself, bypassing AptProvider's
        # normal serialization. Cold parallel installs otherwise race on APT's
        # locks and fail (or fall through to another slow browser installer).
        # Resolve the installer first so its own dependencies cannot reenter
        # the APT lock while we hold it.
        apt_lock = (
            AptProvider().apt_lock()
            if sys.platform == "linux" and "--with-deps" in merged_args
            else nullcontext()
        )
        with apt_lock:
            proc = self.exec(
                bin_name=installer_bin,
                cmd=install_cmd,
                timeout=effective_timeout,
            )
        if proc.returncode != 0:
            self._raise_proc_error("install", bin_name, proc)

        # When ``playwright install --with-deps`` runs through the
        # base ``BinProvider.exec`` sudo path on a non-root host, the
        # downloaded browser tree ends up owned by root. Hand it back
        # to the calling effective user so subsequent file operations (notably
        # ``tempfile.TemporaryDirectory`` cleanup in tests) don't hit
        # ``PermissionError``. The chown itself routes through the
        # same euid=0 → sudo path, so it gets root permission for
        # free. No-op when we're already root or there is no install_root.
        if (
            self.install_root is not None
            and self.install_root.is_dir()
            and os.geteuid() != 0
        ):
            chown_provider = EnvProvider().get_provider_with_overrides(
                overrides={"chown": {"version": SemVer.parse("1.0.0")}},
            )
            chown = chown_provider.load("chown", no_cache=True)
            if not chown or not chown.loaded_abspath:
                raise RuntimeError("EnvProvider could not resolve chown")
            self.exec(
                bin_name=chown.loaded_abspath,
                cmd=[
                    "-R",
                    # ArchiveBox can retain ruid=0 while running as its service user.
                    f"{os.geteuid()}:{os.getegid()}",
                    str(self.install_root),
                ],
                quiet=True,
            )

        resolved = self._playwright_browser_path(browser_name, no_cache=no_cache)
        if not resolved or not resolved.exists():
            raise FileNotFoundError(
                f"{self.__class__.__name__} could not resolve installed browser "
                f"path for {browser_name} (install_root={self.install_root})",
            )
        if self.bin_dir is not None:
            self._refresh_symlink(bin_name, resolved)
        return format_subprocess_output(proc.stdout, proc.stderr)

    @remap_kwargs({"packages": "install_args"})
    def default_update_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        timeout: int | None = None,
        no_cache: bool = False,
        **context,
    ) -> str:
        from .binprovider_pnpm import PnpmProvider

        # Browser versions are pinned by the ``playwright`` npm package,
        # so a real upgrade means bumping that package first and then
        # re-running ``playwright install`` to pull the new browser
        # builds. When the helper install root is pinned, drive the bump through
        # our install_root-scoped PnpmProvider; otherwise trust the host-installed
        # playwright to already be at the desired version.
        lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        hermetic = self.install_root is not None and (
            not lib_dir
            or not str(self.install_root).startswith(lib_dir.rstrip("/") + "/")
        )
        if hermetic and self.install_root is not None:
            try:
                updated_cli = PnpmProvider(
                    install_root=self.install_root / "pnpm",
                    postinstall_scripts=True,
                    min_release_age=0,
                ).update("playwright", no_cache=no_cache)
                if updated_cli is not None and updated_cli.loaded_abspath is not None:
                    self._INSTALLER_BINARY = (
                        updated_cli  # bootstrap: seed cache after pnpm update
                    )
            except Exception:
                logger.debug(
                    "PlaywrightProvider: pnpm update for ``playwright`` failed, "
                    "falling through to re-running ``playwright install``",
                    exc_info=True,
                )
                self._INSTALLER_BINARY = None  # clear cache to force re-resolution

        merged_args = self._normalize_install_args(
            install_args or self.get_install_args(bin_name),
        )
        if "--force" not in merged_args:
            merged_args = ["--force", *merged_args]
        return self.default_install_handler(
            bin_name,
            install_args=merged_args,
            timeout=timeout,
            no_cache=no_cache,
            **context,
        )

    @remap_kwargs({"packages": "install_args"})
    def default_uninstall_handler(
        self,
        bin_name: str,
        install_args: InstallArgs | None = None,
        **context,
    ) -> bool:
        # Resolve the real browser directory via playwright-core's
        # ``executablePath()`` directly (``_playwright_browser_path``
        # shells out to the node API) so we don't round-trip through
        # ``load()`` → ``default_abspath_handler`` and have it refresh
        # the managed shim right as we're about to delete it. Honours
        # managed ``install_root``, ambient ``PLAYWRIGHT_BROWSERS_PATH``,
        # and playwright's own default (``~/.cache/ms-playwright``)
        # uniformly.
        resolved = self._playwright_browser_path(str(bin_name), no_cache=True)
        if resolved is not None:
            for parent in Path(resolved).resolve().parents:
                if parent.name.startswith(f"{bin_name}-"):
                    logger.info("$ %s", format_command(["rm", "-rf", str(parent)]))
                    shutil.rmtree(parent, ignore_errors=True)
                    break

        # Finally, drop the convenience shim under ``bin_dir``. Doing
        # this last avoids the "unlink → load() refresh → rmtree →
        # dangling shim" ordering bug (playwright's own CLI has no
        # per-browser uninstall argument, so this rmtree dance is
        # still the only way to remove a specific browser).
        if self.bin_dir is not None:
            (self.bin_dir / bin_name).unlink(missing_ok=True)
        return True


if __name__ == "__main__":
    # Usage:
    #   ./binprovider_playwright.py load chromium
    #   ./binprovider_playwright.py install chromium
    result = playwright_provider = PlaywrightProvider()
    func = None
    if len(sys.argv) > 1:
        result = func = getattr(playwright_provider, sys.argv[1])
    if len(sys.argv) > 2 and callable(func):
        result = func(sys.argv[2])
    print(result)
