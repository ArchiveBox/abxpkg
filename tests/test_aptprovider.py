import logging
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest

import abxpkg.binprovider_apt as apt_module
from abxpkg import AptProvider, Binary, EnvProvider
from abxpkg.logging import format_subprocess_output


class TestAptProviderConfig:
    def test_path_discovery_reads_installed_package_file_list(
        self,
        tmp_path,
        test_machine,
    ):
        test_machine.require_tool("apt-get")
        code = """
import json, os, subprocess, sys
from pathlib import Path
from abxpkg import AptProvider
listed = subprocess.run(['dpkg-query', '-L', 'bash'], capture_output=True, text=True, check=True).stdout.splitlines()
commands = []
sys.addaudithook(lambda event, args: commands.append(args[1]) if event == 'subprocess.Popen' else None)
provider = AptProvider()
provider.setup_PATH()
runtime_dirs = set(provider.PATH.split(os.pathsep))
for path in listed:
    if path.endswith('/bin'):
        for directory in (Path(path), Path(path).with_name('sbin')):
            if directory.is_dir():
                assert str(directory) in runtime_dirs, (directory, runtime_dirs)
assert not any('-L' in command for command in commands), commands
# An explicitly selected database still uses dpkg-query, including no_cache.
commands.clear()
os.environ['DPKG_ADMINDIR'] = '/var/lib/dpkg'
other = AptProvider()
other.setup_PATH(no_cache=True)
assert set(other.PATH.split(os.pathsep)) == runtime_dirs
assert any('-L' in command for command in commands), commands
print(json.dumps(sorted(runtime_dirs)))
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

    def test_package_discovery_does_not_invoke_sudo(self, tmp_path, test_machine):
        test_machine.require_tool("apt-get")
        # Audit real subprocess launches in a fresh process. Metadata queries
        # must work as the caller even though Apt installations require root.
        code = """
import json, os, sys
commands = []
sys.addaudithook(lambda event, args: commands.append(os.fsdecode(args[0])) if event == 'subprocess.Popen' else None)
from abxpkg import AptProvider
provider = AptProvider()
provider.setup_PATH()
assert provider.get_abspath('abxpkg-missing-test-binary') is None
print(json.dumps({'PATH': provider.PATH, 'commands': commands}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        commands = {Path(command).name for command in result["commands"]}
        assert "dpkg-query" in commands
        assert "dpkg" not in commands
        assert "sudo" not in commands
        assert any(Path(path).name == "bin" for path in result["PATH"].split(":"))

    @pytest.mark.root_required
    @pytest.mark.skipif(sys.platform != "linux", reason="Linux privilege-drop coverage")
    def test_apt_lock_can_be_reused_after_root_drops_privileges(self):
        lock_path = apt_module.APT_LOCK_PATH
        lock_command = (
            "from abxpkg import AptProvider\nwith AptProvider().apt_lock():\n    pass\n"
        )

        cleanup = ["rm", "-f", str(lock_path)]
        if os.geteuid() != 0:
            root_command_args = [
                "sudo",
                "-n",
                sys.executable,
                "-c",
                lock_command,
            ]
            user_command_args = [sys.executable, "-c", lock_command]
            cleanup = ["sudo", "-n", *cleanup]
        else:
            root_command_args = [sys.executable, "-c", lock_command]
            user_command_args = [
                "sudo",
                "-n",
                "-u",
                "nobody",
                sys.executable,
                "-c",
                lock_command,
            ]

        subprocess.run(cleanup, check=True)

        try:
            root_result = subprocess.run(
                root_command_args,
                capture_output=True,
                text=True,
            )
            assert root_result.returncode == 0, root_result.stderr or root_result.stdout
            assert lock_path.stat().st_uid == 0
            assert lock_path.stat().st_mode & 0o777 == 0o644

            user_result = subprocess.run(
                user_command_args,
                capture_output=True,
                text=True,
            )
            assert user_result.returncode == 0, user_result.stderr or user_result.stdout
        finally:
            subprocess.run(cleanup, check=True)

    def test_provider_accepts_custom_repository_and_system_account_overrides(self):
        provider = AptProvider().get_provider_with_overrides(
            overrides={
                "sonic": {
                    "install_args": ["sonic"],
                    "apt_gpg_keys": {
                        "https://packagecloud.io/valeriansaliou/sonic/gpgkey": "valeriansaliou_sonic.asc",
                    },
                    "apt_sources": {
                        "valeriansaliou_sonic.list": "deb [signed-by=/etc/apt/keyrings/valeriansaliou_sonic.asc] https://packagecloud.io/valeriansaliou/sonic/debian/ bookworm main",
                    },
                    "apt_system_groups": {"sonic": {}},
                    "apt_system_users": {
                        "sonic": {
                            "gid": "sonic",
                            "home": "/var/lib/sonic",
                            "shell": "/usr/sbin/nologin",
                            "create_home": False,
                        },
                    },
                },
            },
        )

        assert provider.get_install_args("sonic") == ("sonic",)
        assert provider.apt_gpg_keys == {
            "https://packagecloud.io/valeriansaliou/sonic/gpgkey": "valeriansaliou_sonic.asc",
        }
        assert provider.apt_sources == {
            "valeriansaliou_sonic.list": "deb [signed-by=/etc/apt/keyrings/valeriansaliou_sonic.asc] https://packagecloud.io/valeriansaliou/sonic/debian/ bookworm main",
        }
        assert provider.apt_system_groups == {"sonic": {}}
        assert provider.apt_system_users == {
            "sonic": {
                "gid": "sonic",
                "home": "/var/lib/sonic",
                "shell": "/usr/sbin/nologin",
                "create_home": False,
            },
        }

    def test_provider_skips_unnecessary_update_when_apt_lists_are_recent(
        self,
        tmp_path,
    ):
        lists_dir = tmp_path / "lists"
        lists_dir.mkdir()
        list_file = lists_dir / "archive.ubuntu.com_ubuntu_dists_noble_InRelease"
        list_file.write_text("Package list marker", encoding="utf-8")

        previous_update_check = apt_module._LAST_UPDATE_CHECK
        apt_module._LAST_UPDATE_CHECK = None
        try:
            provider = AptProvider()

            assert provider.apt_lists_recent(lists_dir)
            assert not provider.should_update_apt_cache(
                custom_repositories_configured=False,
                lists_dir=lists_dir,
            )
            assert provider.should_update_apt_cache(
                custom_repositories_configured=True,
                lists_dir=lists_dir,
            )

            stale_mtime = time.time() - apt_module.UPDATE_CHECK_INTERVAL - 60
            os.utime(list_file, (stale_mtime, stale_mtime))
            assert not provider.apt_lists_recent(lists_dir)
            assert provider.should_update_apt_cache(
                custom_repositories_configured=False,
                lists_dir=lists_dir,
            )
        finally:
            apt_module._LAST_UPDATE_CHECK = previous_update_check

    def test_provider_updates_when_apt_lists_are_missing(self, tmp_path):
        provider = AptProvider()

        assert not provider.apt_lists_recent(tmp_path / "missing")
        assert provider.should_update_apt_cache(
            custom_repositories_configured=False,
            lists_dir=tmp_path / "missing",
        )


@pytest.mark.root_required
class TestAptProvider:
    def test_env_command_projects_new_host_binary_into_env(
        self,
        test_machine,
        tmp_path,
    ):
        test_machine.require_tool("apt-get")
        package = test_machine.pick_missing_apt_package()
        projected = tmp_path / "env" / "bin" / package
        executable = Path(sys.executable).parent / "abxpkg"
        assert executable.is_file()
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith("ABXPKG_")
        }

        try:
            proc = subprocess.run(
                [
                    str(executable),
                    f"--lib={tmp_path}",
                    "--binproviders=env,apt",
                    "--no-cache=True",
                    "env",
                    "--install",
                    package,
                ],
                capture_output=True,
                text=True,
                env=env,
                timeout=600,
            )

            assert proc.returncode == 0, proc.stderr
            assert projected.is_symlink()
            assert projected.resolve().is_file()
            assert not projected.resolve().is_relative_to(tmp_path)
            path_line = next(
                line for line in proc.stdout.splitlines() if line.startswith("PATH=")
            )
            resolved_path = shlex.split(path_line.removeprefix("PATH="))[0]
            assert resolved_path.split(os.pathsep)[0] == str(projected.parent)

            reloaded = EnvProvider(install_root=tmp_path / "env").load(
                package,
                no_cache=True,
            )
            assert reloaded.loaded_binprovider is not None
            assert reloaded.loaded_binprovider.name == "env"
            assert reloaded.loaded_abspath == projected
        finally:
            AptProvider().uninstall(package, quiet=True, no_cache=True)

    def test_fresh_provider_loads_cached_installer_before_setting_up_path(
        self,
        test_machine,
        tmp_path,
    ):
        test_machine.require_tool("apt-get")

        install_root = tmp_path / "apt"
        seeded_provider = AptProvider(install_root=install_root)
        seeded_installer = seeded_provider.INSTALLER_BINARY()
        assert seeded_installer.is_valid
        assert seeded_provider.derived_env_path is not None
        assert seeded_provider.derived_env_path.is_file()

        fresh_provider = AptProvider(install_root=install_root)
        fresh_provider.setup_PATH()

        assert fresh_provider._INSTALLER_BINARY is not None
        loaded_installer = fresh_provider.INSTALLER_BINARY()
        assert loaded_installer.is_valid
        assert loaded_installer.loaded_abspath == seeded_installer.loaded_abspath
        assert str(loaded_installer.loaded_abspath.parent) in fresh_provider.PATH.split(
            ":",
        )
        loaded_bash = fresh_provider.load("bash")
        assert loaded_bash is not None
        assert loaded_bash.is_valid

    def test_provider_path_includes_package_sbin_directories(self, test_machine):
        test_machine.require_tool("apt-get")

        provider = AptProvider()
        provider.setup_PATH(no_cache=True)

        runtime_dirs = [Path(path) for path in provider.PATH.split(os.pathsep)]
        assert any(path.name == "bin" for path in runtime_dirs)
        assert any(path.name == "sbin" for path in runtime_dirs)

    @pytest.mark.parametrize(
        ("bin_name", "package_name"),
        (("exportfs", "nfs-kernel-server"), ("mount.cifs", "cifs-utils")),
    )
    def test_provider_loads_sbin_binary_version_from_package_metadata(
        self,
        test_machine,
        bin_name,
        package_name,
    ):
        test_machine.require_tool("apt-get")
        provider = AptProvider().get_provider_with_overrides(
            overrides={bin_name: {"install_args": [package_name]}},
        )

        try:
            installed = provider.install(bin_name, no_cache=True)
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed.loaded_abspath is not None
            assert installed.loaded_abspath.parent.name == "sbin"
            assert installed.loaded_version is not None
        except subprocess.TimeoutExpired as exc:
            exc.add_note(format_subprocess_output(exc.stdout, exc.stderr))
            raise
        finally:
            provider.uninstall(bin_name, quiet=True, no_cache=True)

    def test_provider_loads_apt_owned_binary_outside_system_path(
        self,
        test_machine,
    ):
        test_machine.require_tool("apt-get")
        provider = AptProvider().get_provider_with_overrides(
            overrides={
                "initdb": {
                    "install_args": ["postgresql"],
                },
            },
        )

        installed = provider.install("initdb", no_cache=True)

        test_machine.assert_shallow_binary_loaded(installed)
        assert installed.loaded_abspath is not None
        assert "/postgresql/" in str(installed.loaded_abspath)
        assert installed.loaded_abspath.name == "initdb"
        assert installed.loaded_version is not None

    def test_provider_direct_methods_exercise_real_lifecycle(self, test_machine):
        test_machine.require_tool("apt-get")

        provider = AptProvider(postinstall_scripts=True, min_release_age=3)
        test_machine.exercise_provider_lifecycle(
            provider,
            bin_name=test_machine.pick_missing_apt_package(),
        )

    def test_unsupported_security_controls_warn_and_continue(
        self,
        test_machine,
        caplog,
    ):
        test_machine.require_tool("apt-get")
        package = test_machine.pick_missing_apt_package()

        with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
            installed = AptProvider().install(
                package,
                postinstall_scripts=False,
                min_release_age=1,
            )
        test_machine.assert_shallow_binary_loaded(installed)
        assert "ignoring unsupported min_release_age=1" in caplog.text
        assert "ignoring unsupported postinstall_scripts=False" in caplog.text

        caplog.clear()
        binary = Binary(
            name=test_machine.pick_missing_apt_package(),
            binproviders=[AptProvider()],
            postinstall_scripts=False,
            min_release_age=1,
        )
        with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
            installed = binary.install()
        test_machine.assert_shallow_binary_loaded(installed)
        assert "ignoring unsupported min_release_age=1" in caplog.text
        assert "ignoring unsupported postinstall_scripts=False" in caplog.text

    def test_binary_direct_methods_exercise_real_lifecycle(self, test_machine):
        test_machine.require_tool("apt-get")

        binary = Binary(
            name=test_machine.pick_missing_apt_package(),
            binproviders=[
                AptProvider(postinstall_scripts=True, min_release_age=3),
            ],
            postinstall_scripts=True,
            min_release_age=3,
        )
        test_machine.exercise_binary_lifecycle(binary)

    def test_provider_dry_run_does_not_install_package(self, test_machine):
        test_machine.require_tool("apt-get")
        provider = AptProvider(postinstall_scripts=True, min_release_age=3)
        test_machine.exercise_provider_dry_run(
            provider,
            bin_name=test_machine.pick_missing_apt_package(),
        )

    def test_search_finds_real_apt_package_and_install_works(self, test_machine):
        test_machine.require_tool("apt-get")
        provider = AptProvider(postinstall_scripts=True, min_release_age=3)
        results = provider.search("wget")
        assert results, "apt-cache search wget should return matches"
        names = [r.name for r in results]
        assert "wget" in names
        wget_match = next(r for r in results if r.name == "wget")
        assert wget_match.overrides == {"apt": {"install_args": ["wget"]}}
        # The returned Binary is non-loaded — it has no abspath/version yet.
        assert wget_match.loaded_abspath is None
        assert wget_match.loaded_version is None
        # ...but installing it must produce a real, valid binary on disk.
        provider.uninstall("wget", quiet=True, no_cache=True)
        installed = wget_match.install()
        test_machine.assert_shallow_binary_loaded(installed)
        assert installed.name == "wget"

    def test_helper_install_args_used_by_native_apt_backend(self, test_machine):
        test_machine.require_tool("apt-get")

        primary = test_machine.pick_missing_apt_package()
        extra = "jq" if primary != "jq" else "tree"

        provider = AptProvider(
            postinstall_scripts=True,
            min_release_age=3,
        ).get_provider_with_overrides(
            overrides={primary: {"install_args": [primary, extra]}},
        )

        for pkg in (primary, extra):
            provider.uninstall(pkg, quiet=True, no_cache=True)

        provider.install(primary, no_cache=True)
        assert provider.load(extra, quiet=True, no_cache=True) is not None

        provider.uninstall(primary, no_cache=True)
        provider.uninstall(extra, quiet=True, no_cache=True)
