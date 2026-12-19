import os
import shutil
from pathlib import Path

import pytest

from abxpkg import (
    Binary,
    CargoProvider,
    GemProvider,
    GoGetProvider,
    NixProvider,
    NpmProvider,
    PipProvider,
    PlaywrightProvider,
    PnpmProvider,
    PuppeteerProvider,
    PyinfraProvider,
)
from abxpkg.exceptions import BinProviderUnavailableError


class TestInstallerBinaryContracts:
    @pytest.mark.parametrize(
        (
            "provider_cls",
            "package_name",
            "installer_name",
            "install_arg",
            "expected_version",
        ),
        (
            (
                PuppeteerProvider,
                "puppeteer",
                "browsers",
                "@puppeteer/browsers@3.0.4",
                "3.0.4",
            ),
            (
                PlaywrightProvider,
                "playwright",
                "playwright",
                "playwright@1.58.1",
                "1.58.1",
            ),
        ),
    )
    def test_managed_browser_cli_reload_uses_managed_node(
        self,
        tmp_path: Path,
        test_machine,
        provider_cls,
        package_name: str,
        installer_name: str,
        install_arg: str,
        expected_version: str,
    ):
        test_machine.require_tool("node")
        test_machine.require_tool("npm")

        lib_dir = tmp_path / "lib"
        cli_root = lib_dir / "pnpm" / "packages" / package_name
        old_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
        old_path = os.environ.get("PATH", "")
        os.environ["ABXPKG_LIB_DIR"] = str(lib_dir)
        try:
            installed_cli = Binary(
                name=installer_name,
                binproviders=[
                    PnpmProvider(
                        install_root=cli_root,
                        postinstall_scripts=False,
                        min_release_age=0,
                    ),
                ],
                overrides={"pnpm": {"install_args": [install_arg]}},
                postinstall_scripts=False,
                min_release_age=0,
            ).install(no_cache=True)
            assert installed_cli.loaded_abspath == (
                cli_root / "node_modules" / ".bin" / installer_name
            )

            clean_path = []
            for entry in old_path.split(os.pathsep):
                if any(
                    (Path(entry) / binary_name).is_file()
                    for binary_name in ("node", "npm", installer_name)
                ):
                    continue
                clean_path.append(entry)
            # On Ubuntu, removing system Node also removes the utilities
            # required by pnpm's real launcher. Keep those, not the runtime.
            utils_dir = tmp_path / "utils"
            utils_dir.mkdir()
            for name in ("dirname", "sed", "uname"):
                source = shutil.which(name, path=old_path)
                assert source is not None
                (utils_dir / name).symlink_to(source)
            os.environ["PATH"] = os.pathsep.join([str(utils_dir), *clean_path])
            assert shutil.which("node") is None
            assert shutil.which("npm") is None

            provider = provider_cls(
                install_root=lib_dir / package_name,
                postinstall_scripts=False,
                min_release_age=0,
            )
            reloaded_cli = provider.INSTALLER_BINARY(no_cache=True)
            version = reloaded_cli.exec(cmd=("--version",), quiet=True)
        finally:
            os.environ["PATH"] = old_path
            if old_lib_dir is None:
                os.environ.pop("ABXPKG_LIB_DIR", None)
            else:
                os.environ["ABXPKG_LIB_DIR"] = old_lib_dir

        assert version.returncode == 0, version.stderr
        assert expected_version in version.stdout

    @pytest.mark.parametrize(
        ("provider_cls", "version_args"),
        (
            (CargoProvider, ("--version",)),
            (GemProvider, ("--version",)),
            (GoGetProvider, ("version",)),
            (NixProvider, ("--version",)),
            (NpmProvider, ("--version",)),
            (PipProvider, ("--version",)),
            (PyinfraProvider, ("--version",)),
        ),
    )
    def test_external_installer_providers_resolve_real_installer(
        self,
        test_machine,
        provider_cls,
        version_args: tuple[str, ...],
    ):
        provider = provider_cls(postinstall_scripts=True, min_release_age=3)
        provider.INSTALLER_BINARY(install=True)
        installer = provider.INSTALLER_BINARY(no_cache=True)

        test_machine.assert_shallow_binary_loaded(
            installer,
            version_args=version_args,
            assert_version_command=True,
        )
        assert installer.name == provider.INSTALLER_BIN
        assert installer.loaded_abspath == provider.get_abspath(
            provider.INSTALLER_BIN,
            quiet=True,
            no_cache=True,
        )

    def test_pnpm_provider_preserves_installer_source_ownership(self):
        provider = PnpmProvider(postinstall_scripts=True, min_release_age=3)
        # Provision explicitly before checking discovery without installation.
        provider.INSTALLER_BINARY(install=True)
        abspath = provider.get_abspath("pnpm", quiet=True, no_cache=True)
        installer = provider.INSTALLER_BINARY(no_cache=True)

        assert abspath is not None
        assert installer.loaded_binprovider is not None
        assert installer.loaded_abspath == abspath
        if abspath.resolve().is_relative_to(
            provider._installer_provider_root().resolve(),
        ):
            assert installer.loaded_binprovider.name == "pnpm"
        else:
            assert installer.loaded_binprovider.name == "env"

    def test_puppeteer_release_age_support_matches_its_pnpm_bootstrap(self):
        puppeteer = PuppeteerProvider(postinstall_scripts=True, min_release_age=3)
        pnpm = PnpmProvider(postinstall_scripts=True, min_release_age=3)

        assert pnpm.supports_min_release_age("install") is True
        assert puppeteer.supports_min_release_age("install") is True
        assert puppeteer.supports_min_release_age("update") is True
        assert puppeteer.supports_min_release_age("uninstall") is False

    @pytest.mark.parametrize(
        ("provider_cls", "package_name", "installer_name"),
        (
            (PlaywrightProvider, "playwright", "playwright"),
            (PuppeteerProvider, "puppeteer", "browsers"),
        ),
    )
    def test_browser_installer_resolution_requires_its_managed_package_cli(
        self,
        tmp_path: Path,
        provider_cls,
        package_name: str,
        installer_name: str,
    ):
        lib_dir = tmp_path / "lib"
        install_root = lib_dir / package_name
        expected_cli = (
            lib_dir
            / "pnpm"
            / "packages"
            / package_name
            / "node_modules"
            / ".bin"
            / installer_name
        )
        provider = provider_cls(install_root=install_root)

        assert not expected_cli.exists()
        with pytest.raises(BinProviderUnavailableError) as exc_info:
            provider.INSTALLER_BINARY(no_cache=True)

        assert exc_info.value.provider_name == provider_cls.__name__
        assert exc_info.value.installer_bin == provider.INSTALLER_BIN
        assert provider._INSTALLER_BINARY is None


def test_uncached_installer_resolution_revalidates_without_reinstalling_runtime(
    tmp_path,
):
    from .conftest import _run_with_lib_dir

    result = _run_with_lib_dir(
        str(tmp_path / "lib"),
        """
from pathlib import Path
from abxpkg import NpmProvider
provider = NpmProvider()
first = provider.INSTALLER_BINARY()
runtime = first.loaded_abspath.resolve()
print('installer owner:', first.loaded_binprovider.name)
before = runtime.stat()
second = provider.INSTALLER_BINARY(no_cache=True)
assert second.loaded_abspath == first.loaded_abspath
assert second.loaded_version == first.loaded_version
assert second.loaded_sha256 == first.loaded_sha256
assert (runtime.stat().st_ino, runtime.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
assert second.exec(cmd=['--version']).returncode == 0
""",
    )
    assert result.returncode == 0, result.stderr
