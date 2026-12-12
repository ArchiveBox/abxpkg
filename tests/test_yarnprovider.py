from .conftest import (
    _berry_provider,
    _classic_provider,
    _run_with_lib_dir,
)
import logging
import tempfile
import textwrap
from pathlib import Path

import pytest

from abxpkg import Binary, SemVer, YarnProvider
from abxpkg.exceptions import BinaryInstallError, BinProviderInstallError


class TestYarnProvider:
    def test_managed_install_bootstraps_yarn_only_when_requested(
        self,
        tmp_path,
        test_machine,
    ):
        npm = Path(test_machine.require_tool("npm")).resolve()
        node = Path(test_machine.require_tool("node")).resolve()
        host_bin = tmp_path / "host-bin"
        host_bin.mkdir()
        (host_bin / "npm").symlink_to(npm)
        (host_bin / "node").symlink_to(node)
        proc = _run_with_lib_dir(
            str(tmp_path / "lib"),
            textwrap.dedent(
                """
                import os
                import shutil
                from pathlib import Path

                from abxpkg import SemVer, YarnProvider
                from abxpkg.exceptions import BinaryLoadError

                for key in ("YARN_BINARY", "ABXPKG_YARN_ROOT", "ABXPKG_NPM_ROOT"):
                    os.environ.pop(key, None)
                assert shutil.which("yarn") is None
                lib_dir = Path(os.environ["ABXPKG_LIB_DIR"])
                installer_path = lib_dir / "npm" / "node_modules" / ".bin" / "yarn"
                provider = YarnProvider(postinstall_scripts=False, min_release_age=3)

                try:
                    provider.INSTALLER_BINARY()
                except BinaryLoadError:
                    pass
                else:
                    raise AssertionError("Yarn lookup unexpectedly found an installer")
                assert not installer_path.exists()

                installed = provider.install("cowsay")
                assert installed is not None
                assert installed.loaded_abspath == (
                    lib_dir / "yarn" / "node_modules" / ".bin" / "cowsay"
                )
                assert "Hello" in installed.exec(cmd=("Hello",), quiet=True).stdout
                resolved = YarnProvider().INSTALLER_BINARY(no_cache=True)
                assert resolved.loaded_abspath == installer_path
                assert resolved.loaded_binprovider.name == "npm"
                assert resolved.loaded_version >= SemVer("4.10.0")
                assert set((lib_dir / "yarn" / ".yarnrc.yml").read_text().splitlines()) == {
                    "nodeLinker: node-modules",
                    "npmMinimalAgeGate: 3d",
                    "enableScripts: false",
                }
                """,
            ),
            extra_env={"PATH": str(host_bin), "NPM_BINARY": str(host_bin / "npm")},
            cwd=tmp_path,
        )
        assert proc.returncode == 0, proc.stderr

    def test_install_root_alias_installs_into_the_requested_prefix(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_root = Path(temp_dir) / "yarn-root"
            provider = YarnProvider.model_validate(
                {
                    "install_root": install_root,
                    "postinstall_scripts": True,
                    "min_release_age": 0,
                },
            )

            installed = provider.install("zx")

            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert provider.install_root == install_root.resolve()
            assert (
                provider.bin_dir == (install_root / "node_modules" / ".bin").resolve()
            )
            assert installed.loaded_abspath.parent == provider.bin_dir
            # The auto-initialized install_root project dir must exist on disk.
            assert (install_root / "package.json").exists()
            assert (install_root / "node_modules" / "zx" / "package.json").exists()
            # The corepack-trap field must NOT be written, otherwise Yarn 1
            # would refuse to run in the same install_root project dir.
            import json as _json

            pkg = _json.loads((install_root / "package.json").read_text())
            assert "packageManager" not in pkg

    def test_explicit_prefix_bin_dir_takes_precedence_over_existing_PATH_entries(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_dir_path = Path(temp_dir)
            ambient_provider = YarnProvider(
                install_root=temp_dir_path / "ambient-yarn",
                postinstall_scripts=True,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"zx": {"install_args": ["zx@7.2.3"]}},
            )
            ambient_installed = ambient_provider.install(
                "zx",
                min_version=SemVer("1.0.0"),
            )
            assert ambient_installed is not None
            assert ambient_installed.loaded_abspath is not None
            assert ambient_installed.loaded_abspath.parent == ambient_provider.bin_dir

            install_root = temp_dir_path / "yarn-root"
            provider = YarnProvider(
                PATH=str(ambient_provider.bin_dir),
                install_root=install_root,
                postinstall_scripts=True,
                min_release_age=3,
            )

            installed = provider.install("zx", min_version=SemVer("8.8.0"))

            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert provider.install_root == install_root.resolve()
            assert (
                provider.bin_dir == (install_root / "node_modules" / ".bin").resolve()
            )
            assert installed.loaded_abspath.parent == provider.bin_dir
            assert installed.loaded_abspath != ambient_installed.loaded_abspath
            assert installed.loaded_version is not None
            assert ambient_installed.loaded_version is not None
            assert installed.loaded_version > ambient_installed.loaded_version

    def test_provider_direct_methods_exercise_real_lifecycle(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = YarnProvider(
                install_root=Path(temp_dir) / "yarn",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed, _ = test_machine.exercise_provider_lifecycle(
                provider,
                bin_name="zx",
            )
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert provider.install_root is not None
            assert installed.loaded_abspath.is_relative_to(provider.install_root)

    def test_provider_direct_min_version_revalidates_old_install_and_upgrades(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            yarn_prefix = Path(tmpdir) / "yarn"
            old_provider = YarnProvider(
                install_root=yarn_prefix,
                postinstall_scripts=True,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"zx": {"install_args": ["zx@7.2.3"]}},
            )
            old_installed = old_provider.install("zx", min_version=SemVer("1.0.0"))
            assert old_installed is not None
            assert old_installed.loaded_version == SemVer("7.2.3")

            upgraded = YarnProvider(
                install_root=yarn_prefix,
                postinstall_scripts=True,
                min_release_age=3,
            ).install("zx", min_version=SemVer("8.8.0"))
            test_machine.assert_shallow_binary_loaded(
                upgraded,
                expected_version=SemVer("8.8.0"),
            )
            assert upgraded is not None
            assert upgraded.loaded_version is not None
            assert old_installed.loaded_version is not None
            assert upgraded.loaded_version > old_installed.loaded_version

    def test_provider_defaults_and_binary_overrides_enforce_min_release_age(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = _berry_provider(
                install_root=Path(tmpdir) / "strict-yarn",
                postinstall_scripts=True,
                min_release_age=36500,
            )
            assert strict_provider.supports_min_release_age("install")

            with pytest.raises(BinProviderInstallError):
                strict_provider.install("zx")
            test_machine.assert_provider_missing(strict_provider, "zx")

            # The .yarnrc.yml side effect must reflect the strict 36500 days.
            yarnrc = Path(tmpdir) / "strict-yarn" / ".yarnrc.yml"
            assert yarnrc.exists()
            assert "npmMinimalAgeGate: 36500d" in yarnrc.read_text()

            direct_override = strict_provider.install("zx", min_release_age=3)
            test_machine.assert_shallow_binary_loaded(direct_override)
            assert strict_provider.uninstall("zx", min_release_age=3)

            # After the override, the .yarnrc.yml entry must reflect the
            # requested action-level release-age gate.
            assert "npmMinimalAgeGate: 3d" in yarnrc.read_text()

            binary = Binary(
                name="zx",
                binproviders=[
                    _berry_provider(
                        install_root=Path(tmpdir) / "binary-yarn",
                        postinstall_scripts=True,
                        min_release_age=36500,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = binary.install()
            test_machine.assert_shallow_binary_loaded(installed)

    def test_min_release_age_pins_to_older_version_when_strict(self, test_machine):
        min_days = test_machine.npm_release_age_excluding_latest("zx")
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = _berry_provider(
                install_root=Path(tmpdir) / "yarn",
                postinstall_scripts=True,
                min_release_age=min_days,
            )
            assert strict_provider.supports_min_release_age("install")
            installed = strict_provider.install("zx")
            assert installed is not None
            assert installed.loaded_version is not None
            test_machine.assert_npm_release_age_gate(
                "zx",
                installed.loaded_version,
                min_days,
            )
            # Side effect: the .yarnrc.yml records the gate.
            yarnrc = Path(tmpdir) / "yarn" / ".yarnrc.yml"
            assert yarnrc.exists()
            assert f"npmMinimalAgeGate: {min_days}d" in yarnrc.read_text()

    def test_provider_defaults_and_binary_overrides_enforce_postinstall_scripts(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = _berry_provider(
                install_root=Path(tmpdir) / "strict-yarn",
                postinstall_scripts=False,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"optipng": {"install_args": ["optipng-bin"]}},
            )
            assert strict_provider.supports_postinstall_disable("install")

            strict_installed = strict_provider.install("optipng")
            assert strict_installed is not None
            assert strict_installed.loaded_abspath is not None
            strict_proc = strict_installed.exec(cmd=("--version",), quiet=True)
            assert strict_proc.returncode != 0, (
                "strict optipng install with postinstall_scripts=False "
                "should have left the binary broken (no vendor download)"
            )
            yarnrc = Path(tmpdir) / "strict-yarn" / ".yarnrc.yml"
            assert "enableScripts: false" in yarnrc.read_text()

            # Use a fresh prefix for the override case so we don't reuse the
            # cached package from the previous --mode skip-build run.
            override_provider = _berry_provider(
                install_root=Path(tmpdir) / "override-yarn",
                postinstall_scripts=False,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"optipng": {"install_args": ["optipng-bin"]}},
            )
            direct_override = override_provider.install(
                "optipng",
                postinstall_scripts=True,
            )
            assert direct_override is not None
            assert direct_override.loaded_abspath is not None
            override_proc = direct_override.exec(cmd=("--version",), quiet=True)
            assert override_proc.returncode == 0, (
                f"postinstall_scripts=True override should produce a working "
                f"binary, but exec returned {override_proc.returncode}: "
                f"stdout={override_proc.stdout!r} stderr={override_proc.stderr!r}"
            )

            binary = Binary(
                name="optipng",
                binproviders=[
                    _berry_provider(
                        install_root=Path(tmpdir) / "binary-yarn",
                        postinstall_scripts=False,
                        min_release_age=3,
                    ).get_provider_with_overrides(
                        overrides={"optipng": {"install_args": ["optipng-bin"]}},
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = binary.install()
            assert installed is not None
            assert installed.loaded_abspath is not None
            installed_proc = installed.exec(cmd=("--version",), quiet=True)
            assert installed_proc.returncode == 0

    def test_no_cache_install_replaces_broken_cached_package_when_scripts_reenabled(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "yarn"
            strict_provider = _berry_provider(
                install_root=install_root,
                postinstall_scripts=False,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"optipng": {"install_args": ["optipng-bin"]}},
            )

            strict_installed = strict_provider.install("optipng")
            assert strict_installed is not None
            assert strict_installed.loaded_abspath is not None
            strict_proc = strict_installed.exec(cmd=("--version",), quiet=True)
            if strict_provider.supports_postinstall_disable("install"):
                assert strict_proc.returncode != 0
            else:
                assert strict_proc.returncode == 0

            refreshed = (
                _berry_provider(
                    install_root=install_root,
                    postinstall_scripts=True,
                    min_release_age=3,
                )
                .get_provider_with_overrides(
                    overrides={"optipng": {"install_args": ["optipng-bin"]}},
                )
                .install(
                    "optipng",
                    no_cache=True,
                )
            )
            assert refreshed is not None
            assert refreshed.loaded_abspath is not None
            refreshed_proc = refreshed.exec(cmd=("--version",), quiet=True)
            assert refreshed_proc.returncode == 0, (
                f"no_cache=True should force Yarn to refresh the broken cached "
                f"package when postinstall scripts are re-enabled, but exec "
                f"returned {refreshed_proc.returncode}: "
                f"stdout={refreshed_proc.stdout!r} stderr={refreshed_proc.stderr!r}"
            )

    def test_no_cache_update_replaces_broken_cached_package_when_scripts_reenabled(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "yarn"
            strict_provider = _berry_provider(
                install_root=install_root,
                postinstall_scripts=False,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"optipng": {"install_args": ["optipng-bin"]}},
            )

            strict_installed = strict_provider.install("optipng")
            assert strict_installed is not None
            assert strict_installed.loaded_abspath is not None
            strict_proc = strict_installed.exec(cmd=("--version",), quiet=True)
            if strict_provider.supports_postinstall_disable("install"):
                assert strict_proc.returncode != 0
            else:
                assert strict_proc.returncode == 0

            updated = (
                _berry_provider(
                    install_root=install_root,
                    postinstall_scripts=True,
                    min_release_age=3,
                )
                .get_provider_with_overrides(
                    overrides={"optipng": {"install_args": ["optipng-bin"]}},
                )
                .update(
                    "optipng",
                    no_cache=True,
                )
            )
            assert updated is not None
            assert updated.loaded_abspath is not None
            updated_proc = updated.exec(cmd=("--version",), quiet=True)
            assert updated_proc.returncode == 0, (
                f"no_cache=True should force Yarn to refresh the broken cached "
                f"package during update when postinstall scripts are "
                f"re-enabled, but exec returned {updated_proc.returncode}: "
                f"stdout={updated_proc.stdout!r} stderr={updated_proc.stderr!r}"
            )

    def test_binary_direct_methods_exercise_real_lifecycle(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            binary = Binary(
                name="zx",
                binproviders=[
                    YarnProvider(
                        install_root=Path(temp_dir) / "yarn",
                        postinstall_scripts=True,
                        min_release_age=3,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=3,
            )
            test_machine.exercise_binary_lifecycle(binary)

    def test_provider_dry_run_does_not_install_zx(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = YarnProvider(
                install_root=Path(temp_dir) / "yarn",
                postinstall_scripts=True,
                min_release_age=3,
            )
            test_machine.exercise_provider_dry_run(provider, bin_name="zx")
            modules_dir = Path(temp_dir) / "yarn" / "node_modules"
            if modules_dir.exists():
                assert not (modules_dir / "zx").exists()

    def test_workspace_setup_writes_node_modules_linker(self):
        # Yarn 4 defaults to PnP. The provider must write a .yarnrc.yml that
        # forces ``nodeLinker: node-modules`` so binaries land in
        # ``<install_root>/node_modules/.bin``.
        with tempfile.TemporaryDirectory() as tmpdir:
            yarn_prefix = Path(tmpdir) / "yarn"
            provider = _berry_provider(
                install_root=yarn_prefix,
                postinstall_scripts=True,
                min_release_age=3,
            )
            provider.setup()
            yarnrc = yarn_prefix / ".yarnrc.yml"
            assert yarnrc.exists()
            content = yarnrc.read_text()
            assert "nodeLinker: node-modules" in content
            # The auto-init must NOT write a packageManager field, since
            # Yarn 1.22 corepack would refuse to run.
            import json as _json

            pkg = _json.loads((yarn_prefix / "package.json").read_text())
            assert "packageManager" not in pkg

    def test_berry_supports_methods_do_not_emit_unsupported_warnings(self, caplog):
        with tempfile.TemporaryDirectory() as tmpdir:
            with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
                provider = _berry_provider(
                    install_root=Path(tmpdir) / "yarn",
                    postinstall_scripts=False,
                    min_release_age=3,
                )
                installed = provider.install("zx")
                assert installed is not None
            assert provider.supports_postinstall_disable("install")
            assert "ignoring unsupported postinstall_scripts" not in caplog.text
            assert "ignoring unsupported min_release_age" not in caplog.text

    def test_classic_yarn_warns_and_falls_back_for_unsupported_security_controls(
        self,
        caplog,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
                provider = _classic_provider(
                    install_root=Path(tmpdir) / "yarn",
                    postinstall_scripts=False,
                    min_release_age=365,
                )
                installed = provider.install("zx")
                assert installed is not None
                assert installed.loaded_abspath is not None
                proc = installed.exec(cmd=("--version",), quiet=True)
                assert proc.returncode == 0
            assert not provider.supports_postinstall_disable("install")
            assert not provider.supports_min_release_age("install")
            assert "ignoring unsupported postinstall_scripts=False" in caplog.text
            assert "ignoring unsupported min_release_age=365" in caplog.text

    def test_binary_install_failure_propagates_as_BinaryInstallError(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            failing_binary = Binary(
                name="zx",
                binproviders=[
                    _berry_provider(
                        install_root=Path(tmpdir) / "yarn",
                        postinstall_scripts=True,
                        min_release_age=36500,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=36500,
            )
            failing_provider = failing_binary.binproviders[0]
            assert isinstance(failing_provider, YarnProvider)
            assert failing_provider.supports_min_release_age("install")
            with pytest.raises(BinaryInstallError):
                failing_binary.install()

    def test_search_finds_real_npm_package_via_registry(self):
        # yarn 4+ removed ``yarn search`` so YarnProvider.search hits the
        # npm registry HTTP API directly. This test only exercises that
        # search path — it doesn't install anything because installing
        # via yarn requires the host's yarn workspace setup, which is
        # exercised by the other test_*_lifecycle tests in this file.
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = YarnProvider(
                install_root=Path(temp_dir) / "yarn",
                postinstall_scripts=True,
                min_release_age=3,
            )
            results = provider.search("zx")
            assert results, "yarn search zx (via npm registry) should return matches"
            names = [r.name for r in results]
            assert "zx" in names
            match = next(r for r in results if r.name == "zx")
            assert match.overrides == {"yarn": {"install_args": ["zx"]}}
            assert match.loaded_abspath is None
            assert match.loaded_version is None
