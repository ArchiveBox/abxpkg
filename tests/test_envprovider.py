import cProfile
import logging
import json
import os
import shutil
import sys
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any, cast

import pytest

from abxpkg import (
    AptProvider,
    Binary,
    BrewProvider,
    EnvProvider,
    PipProvider,
    PnpmProvider,
    SemVer,
    UvProvider,
)
from abxpkg.base_types import UNKNOWN_SHA256, bin_abspaths
from abxpkg.config import load_derived_cache, save_derived_cache
from abxpkg.exceptions import BinaryUninstallError


class TestEnvProvider:
    def test_missing_host_binary_only_discovers_providers_that_can_project(
        self,
        tmp_path,
    ):
        apt = AptProvider(install_root=tmp_path / "apt")
        pip = PipProvider(install_root=tmp_path / "pip")
        uv = UvProvider(install_root=tmp_path / "uv")
        provider = EnvProvider(install_root=tmp_path / "env")
        provider.set_projection_providers([apt, pip, uv])
        profile = cProfile.Profile()
        with profile:
            assert provider.load("abxpkg-missing-test-binary") is None
        # A failed host lookup must not initialize unrelated package managers.
        # UV's existing projection contract still gets its normal cache lookup.
        setup_calls = {
            call.code
            for call in profile.getstats()
            if getattr(call.code, "co_name", None) == "setup_PATH"
        }
        assert AptProvider.setup_PATH.__code__ not in setup_calls
        assert PipProvider.setup_PATH.__code__ not in setup_calls
        assert UvProvider.setup_PATH.__code__ in setup_calls

    def test_host_discovery_does_not_resolve_each_unrelated_provider_root(
        self,
        tmp_path,
    ):
        # Use real Git and the filesystem, including a library reached
        # through a symlink. Ordinary sibling directories need no separate
        # realpath traversal; symlinked provider roots still own their targets.
        library = tmp_path / "library"
        library.mkdir()
        linked_library = tmp_path / "linked-library"
        linked_library.symlink_to(library, target_is_directory=True)
        for index in range(24):
            (library / f"provider{index}").mkdir()
        git = shutil.which("git")
        assert git is not None
        provider = EnvProvider(
            install_root=linked_library / "env",
            PATH=str(Path(git).parent),
        )
        profile = cProfile.Profile()
        profile.enable()
        loaded = provider.load("git", no_cache=True)
        profile.disable()
        assert loaded is not None and loaded.is_valid
        assert loaded.exec(cmd=("--version",)).returncode == 0
        ownership = next(
            call
            for call in profile.getstats()
            if getattr(call.code, "co_name", None) == "_is_managed_by_other_provider"
        )
        resolve_calls = sum(
            call.callcount
            for call in ownership.calls or []
            if getattr(call.code, "co_name", None) == "resolve"
        )
        assert resolve_calls <= 2 * ownership.callcount

        (library / "uv").symlink_to(
            Path(git).resolve().parent,
            target_is_directory=True,
        )
        fresh_provider = EnvProvider(
            install_root=linked_library / "other-env",
            PATH=str(Path(git).parent),
        )
        assert fresh_provider.load("git", no_cache=True) is None

    def test_cold_host_load_reuses_projected_version_validation(self, tmp_path):
        # Observe real Git probes in a fresh process. Both launcher paths need
        # validation, but load() must reuse the projected path's validated cache.
        code = """
import json, os, sys
commands = []
sys.addaudithook(lambda event, args: commands.append(args[1]) if event == 'subprocess.Popen' else None)
from abxpkg import EnvProvider
provider = EnvProvider()
loaded = provider.load('git')
assert loaded is not None and loaded.is_valid
first = len(commands)
again = provider.load('git')
assert again is not None and again.loaded_abspath == loaded.loaded_abspath
assert again.loaded_version == loaded.loaded_version
print(json.dumps({'first': first, 'commands': commands}))
"""
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "ABXPKG_LIB_DIR": str(tmp_path / "lib")},
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
        assert result["first"] == 2, result
        assert len(result["commands"]) == 2, result
        assert all(cmd[1:] == ["--version"] for cmd in result["commands"])

    def test_new_provider_captures_current_ambient_path(self, tmp_path):
        git = shutil.which("git")
        assert git is not None
        providers = []
        old_path = os.environ.get("PATH")
        try:
            for name in ("first", "second"):
                host_bin = tmp_path / name / "host-bin"
                host_bin.mkdir(parents=True)
                host_git = host_bin / "git"
                host_git.symlink_to(git)
                os.environ["PATH"] = str(host_bin)
                providers.append(
                    (EnvProvider(install_root=tmp_path / name / "env"), host_git),
                )
            for provider, host_git in providers:
                loaded = provider.load("git", no_cache=True)
                assert loaded is not None and loaded.loaded_abspath is not None
                assert loaded.loaded_abspath.is_symlink()
                assert loaded.loaded_abspath.readlink() == host_git
                result = loaded.exec(cmd=("--version",))
                assert result.returncode == 0
                assert result.stdout.startswith("git version ")
        finally:
            if old_path is None:
                os.environ.pop("PATH", None)
            else:
                os.environ["PATH"] = old_path

    def test_revalidating_projection_uses_owning_provider_version_metadata(
        self,
        tmp_path,
    ):
        managed_provider = UvProvider(
            install_root=tmp_path / "lib" / "uv",
            postinstall_scripts=True,
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={
                "opendataloader-pdf": {"install_args": ["opendataloader-pdf==2.5.8"]},
            },
        )
        managed = managed_provider.install("opendataloader-pdf")
        assert managed is not None
        assert managed.loaded_abspath is not None
        assert managed.loaded_version == SemVer("2.5.8")
        # This real CLI has no --version flag; the uv distribution owns its
        # version metadata. A failed executable probe must not erase its link.
        probe = subprocess.run(
            [str(managed.loaded_abspath), "--version"],
            capture_output=True,
            text=True,
        )
        assert probe.returncode != 0
        assert "input_path" in probe.stderr
        env_root = tmp_path / "lib" / "env"
        projected = EnvProvider(install_root=env_root).project_binary(
            managed,
            "opendataloader-pdf",
        )
        assert projected is not None and projected.is_symlink()
        loaded = EnvProvider(install_root=env_root).load(
            "opendataloader-pdf",
            no_cache=True,
        )
        assert loaded is not None
        assert loaded.loaded_abspath == projected
        assert loaded.loaded_version == managed.loaded_version
        assert loaded.loaded_sha256 == managed.loaded_sha256
        assert loaded.loaded_binprovider is not None
        assert loaded.loaded_binprovider.name == "uv"
        assert projected.resolve() == managed.loaded_abspath.resolve()
        command = subprocess.run(
            [str(projected), "--help"],
            capture_output=True,
            text=True,
        )
        assert command.returncode == 0, command.stderr
        assert "input_path" in command.stdout

    def test_quiet_version_probe_does_not_warn_before_provider_fallback(
        self,
        tmp_path,
        caplog,
    ):
        git_shell_path = shutil.which("git-shell")
        assert git_shell_path is not None, "git-shell must be installed with git"
        git_shell = Path(git_shell_path)
        provider = EnvProvider(install_root=tmp_path / "env")
        with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
            assert (
                provider.get_version(
                    "git-shell",
                    abspath=git_shell,
                    quiet=True,
                    no_cache=True,
                )
                is None
            )
        assert not caplog.records
        with pytest.raises(Exception):
            provider.get_version(
                "git-shell",
                abspath=git_shell,
                quiet=False,
                no_cache=True,
            )
        assert "failed to resolve version" in caplog.text

    def test_projects_execute_only_host_binary(self, tmp_path, test_machine):
        host_git = Path(test_machine.require_tool("git"))
        execute_only_git = tmp_path / "host" / "git"
        execute_only_git.parent.mkdir()
        shutil.copyfile(host_git, execute_only_git)
        execute_only_git.chmod(0o111)

        assert execute_only_git.is_file()
        assert execute_only_git.stat().st_mode & 0o444 == 0
        assert os.access(execute_only_git, os.X_OK)

        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(execute_only_git.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        loaded = provider.load("git", no_cache=True)

        assert loaded is not None
        assert loaded.loaded_abspath == tmp_path / "lib" / "env" / "bin" / "git"
        assert loaded.loaded_abspath.is_symlink()
        assert loaded.loaded_abspath.readlink() == execute_only_git
        assert loaded.loaded_sha256 == (
            UNKNOWN_SHA256
            if not os.access(execute_only_git, os.R_OK)
            else provider.get_sha256("git", abspath=loaded.loaded_abspath)
        )
        version = subprocess.run(
            [str(loaded.loaded_abspath), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert version.returncode == 0, version.stderr
        assert version.stdout.startswith("git version ")

    def test_derived_cache_writes_replace_complete_file(self, tmp_path):
        derived_env_path = tmp_path / "lib" / "env" / "derived.env"
        original_cache = {"original": {"bin_name": "original"}}
        replacement_cache = {"replacement": {"bin_name": "replacement"}}
        save_derived_cache(derived_env_path, original_cache)

        with derived_env_path.open(encoding="utf-8") as original_file:
            original_inode = os.fstat(original_file.fileno()).st_ino
            original_contents = original_file.read()

            save_derived_cache(derived_env_path, replacement_cache)

            original_file.seek(0)
            assert original_file.read() == original_contents
            assert derived_env_path.stat().st_ino != original_inode

        assert load_derived_cache(derived_env_path) == replacement_cache

    def test_concurrent_cache_writes_preserve_every_binary(self, tmp_path):
        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            postinstall_scripts=True,
            min_release_age=0,
        )
        loaded_python = provider.load("python")
        assert loaded_python is not None
        assert loaded_python.loaded_abspath is not None
        assert loaded_python.loaded_version is not None
        assert loaded_python.loaded_sha256 is not None

        worker_count = 32
        ready = Barrier(worker_count)

        def cache_binary(index: int) -> None:
            ready.wait()
            provider.write_cached_binary(
                f"python-cache-{index}",
                loaded_python.loaded_abspath,
                loaded_python.loaded_version,
                loaded_python.loaded_sha256,
            )

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            list(pool.map(cache_binary, range(worker_count)))

        cached_names = {
            record.get("bin_name")
            for record in load_derived_cache(
                provider.install_root / "derived.env",
            ).values()
        }
        assert {
            f"python-cache-{index}" for index in range(worker_count)
        } <= cached_names

    def test_stale_cache_snapshot_cannot_overwrite_new_record(self, tmp_path):
        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            postinstall_scripts=True,
            min_release_age=0,
        )
        loaded_python = provider.load("python")
        assert loaded_python is not None
        assert loaded_python.loaded_abspath is not None
        assert loaded_python.loaded_version is not None
        assert loaded_python.loaded_sha256 is not None

        provider.write_cached_binary(
            "first",
            loaded_python.loaded_abspath,
            loaded_python.loaded_version,
            loaded_python.loaded_sha256,
        )
        derived_env_path = provider.install_root / "derived.env"
        stale_cache = load_derived_cache(derived_env_path)
        first_record = next(
            record
            for record in stale_cache.values()
            if record.get("bin_name") == "first"
        )
        first_record.pop("mtime")

        provider.write_cached_binary(
            "second",
            loaded_python.loaded_abspath,
            loaded_python.loaded_version,
            loaded_python.loaded_sha256,
        )
        refreshed = provider.load_cached_binary(
            "first",
            loaded_python.loaded_abspath,
            cache=stale_cache,
        )

        assert refreshed is not None
        assert {
            record.get("bin_name")
            for record in load_derived_cache(derived_env_path).values()
        } >= {"first", "second"}

    def test_stale_fallback_cache_record_is_removed_by_its_actual_key(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path / "lib" / "env")
        loaded = provider.load("python3")
        assert loaded is not None
        assert loaded.loaded_abspath is not None

        derived_env_path = provider.install_root / "derived.env"
        cache = load_derived_cache(derived_env_path)
        cache_key, record = next(iter(cache.items()))
        record = cast(dict[str, Any], record)
        record["fingerprint"][0]["mtime_ns"] = -1
        cache["legacy-cache-key"] = record
        cache.pop(cache_key)
        save_derived_cache(derived_env_path, cache)

        assert provider.load_cached_binary("python3", loaded.loaded_abspath) is None
        assert "legacy-cache-key" not in load_derived_cache(derived_env_path)

    def test_forced_host_reload_hashes_the_selected_launcher_once(self, tmp_path):
        git = shutil.which("git")
        assert git is not None
        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(Path(git).parent),
        )
        warm = provider.load("git")
        assert warm is not None and warm.is_valid

        profile = cProfile.Profile()
        with profile:
            refreshed = provider.load("git", no_cache=True)
        assert refreshed is not None and refreshed.is_valid
        assert refreshed.loaded_abspath == warm.loaded_abspath
        assert refreshed.loaded_version == warm.loaded_version
        assert refreshed.loaded_sha256 == warm.loaded_sha256 != UNKNOWN_SHA256
        assert refreshed.exec(cmd=("--version",)).returncode == 0
        assert (
            sum(
                call.callcount
                for call in profile.getstats()
                if getattr(call.code, "co_name", None) == "get_sha256"
            )
            == 1
        )

    def test_unchanged_projection_does_not_replace_cache_file(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path / "lib" / "env")
        loaded = provider.load("python3")
        assert loaded is not None

        derived_env_path = provider.install_root / "derived.env"
        provider.project_binary(loaded, "python3")
        cache = load_derived_cache(derived_env_path)
        cache_key = next(
            key for key, record in cache.items() if record.get("bin_name") == "python3"
        )
        cache[cache_key]["exec_plan"] = {"version": 5}
        cache[cache_key]["script_exec_plans"] = {"script": {"version": 5}}
        save_derived_cache(derived_env_path, cache)

        first_stat = derived_env_path.stat()
        provider.project_binary(loaded, "python3")
        second_stat = derived_env_path.stat()
        projected_record = load_derived_cache(derived_env_path)[cache_key]

        assert second_stat.st_ino == first_stat.st_ino
        assert second_stat.st_mtime_ns == first_stat.st_mtime_ns
        assert projected_record["exec_plan"] == {"version": 5}
        assert projected_record["script_exec_plans"] == {"script": {"version": 5}}

        alternate_provider = EnvProvider(
            install_root=provider.install_root,
            install_timeout=provider.install_timeout + 1,
        )
        alternate_provider.write_cached_request_projection(
            "python3",
            loaded.loaded_abspath,
            request_key="alternate-provider-context",
            exec_provider=alternate_provider,
            base_env=os.environ,
        )
        projected_record = load_derived_cache(derived_env_path)[cache_key]
        request_projections = cast(
            dict[str, object],
            projected_record.get("request_exec_projections", {}),
        )
        assert "alternate-provider-context" in request_projections

        cache = load_derived_cache(derived_env_path)
        cache["legacy-cache-key"] = cache.pop(cache_key)
        save_derived_cache(derived_env_path, cache)

        assert provider.load_cached_binary("python3", loaded.loaded_abspath) is not None
        normalized_cache = load_derived_cache(derived_env_path)
        assert "legacy-cache-key" not in normalized_cache
        normalized_record = next(
            record
            for record in normalized_cache.values()
            if record.get("bin_name") == "python3"
        )
        assert "alternate-provider-context" in cast(
            dict[str, object],
            normalized_record.get("request_exec_projections", {}),
        )

    def test_cache_fingerprint_survives_artifact_materialization(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path / "lib" / "env")
        artifact = tmp_path / "artifact"
        artifact.write_text("#!/bin/sh\nexit 0\n")
        artifact.chmod(0o755)
        original_stat = artifact.stat()
        original = provider._fingerprint_paths([artifact])

        replacement = tmp_path / "replacement"
        shutil.copy2(artifact, replacement)
        os.replace(replacement, artifact)
        materialized_stat = artifact.stat()
        materialized = provider._fingerprint_paths([artifact])

        assert materialized_stat.st_ino != original_stat.st_ino
        assert materialized == original

        artifact.chmod(0o700)
        assert provider._fingerprint_paths([artifact]) != original

    def test_fresh_binary_load_reuses_exact_provider_cache_once(self, tmp_path):
        install_root = tmp_path / "lib" / "env"
        seeded = Binary(
            name="git",
            binproviders=[EnvProvider(install_root=install_root)],
        ).load()
        assert seeded.loaded_abspath is not None
        assert seeded.loaded_version is not None

        derived_env_path = install_root / "derived.env"
        cache_stat = derived_env_path.stat()
        fresh = Binary(
            name="git",
            binproviders=[EnvProvider(install_root=install_root)],
        )
        profiler = cProfile.Profile()
        profiler.enable()
        loaded = fresh.load()
        profiler.disable()

        def call_count(func) -> int:
            return sum(
                entry.callcount
                for entry in profiler.getstats()
                if entry.code is func.__code__
            )

        assert loaded.loaded_abspath == seeded.loaded_abspath
        assert loaded.loaded_version == seeded.loaded_version
        assert call_count(EnvProvider.setup_PATH) == 1
        assert call_count(load_derived_cache) == 1
        assert call_count(EnvProvider._get_version_at_abspath) == 0
        assert derived_env_path.stat().st_ino == cache_stat.st_ino
        assert derived_env_path.stat().st_mtime_ns == cache_stat.st_mtime_ns

    def test_warm_load_reuses_valid_binary_after_unchanged_broken_path_entry(
        self,
        tmp_path,
        test_machine,
    ):
        host_git = Path(test_machine.require_tool("git"))
        false_abspath = shutil.which("false")
        assert false_abspath is not None
        host_false = Path(false_abspath)
        shadow_bin = tmp_path / "shadow" / "bin"
        shadow_bin.mkdir(parents=True)
        (shadow_bin / "git").symlink_to(host_false)
        install_root = tmp_path / "lib" / "env"
        host_path = os.pathsep.join((str(shadow_bin), str(host_git.parent)))

        seeded = EnvProvider(install_root=install_root, PATH=host_path).load("git")
        assert seeded is not None
        assert seeded.loaded_abspath is not None
        assert seeded.loaded_abspath.resolve() == host_git.resolve()

        derived_env_path = install_root / "derived.env"
        cache_stat = derived_env_path.stat()
        fresh = EnvProvider(install_root=install_root, PATH=host_path)
        profiler = cProfile.Profile()
        profiler.enable()
        loaded = fresh.load("git")
        profiler.disable()

        assert loaded is not None
        assert loaded.loaded_abspath == seeded.loaded_abspath
        assert not any(
            entry.callcount
            for entry in profiler.getstats()
            if entry.code is EnvProvider._get_version_at_abspath.__code__
        )
        assert derived_env_path.stat().st_ino == cache_stat.st_ino
        assert derived_env_path.stat().st_mtime_ns == cache_stat.st_mtime_ns

    def test_installer_binary_uses_fixed_version_override(self):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)

        installer = provider.INSTALLER_BINARY(no_cache=True)

        assert installer.loaded_abspath is not None
        assert installer.loaded_version is not None
        assert installer.loaded_euid is not None

    def test_cached_installer_preserves_ambient_provider_roots(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path)
        provider.setup_PATH()
        installer = provider.INSTALLER_BINARY()
        assert installer.loaded_binprovider is not None
        assert installer.loaded_binprovider.install_root is None
        assert installer.loaded_binprovider.bin_dir is None
        cached = EnvProvider(install_root=tmp_path).load_cached_binary_by_name("which")
        assert cached is not None and cached.loaded_binprovider is not None
        assert cached.loaded_abspath == installer.loaded_abspath
        assert cached.loaded_version == installer.loaded_version
        assert cached.loaded_binprovider.install_root is None
        assert cached.loaded_binprovider.bin_dir is None
        assert installer.loaded_abspath.name.startswith("which")
        expected_version = SemVer.parse("1.0.0")
        assert expected_version is not None
        assert installer.loaded_version == expected_version

    def test_provider_direct_methods_use_real_host_binaries(self, test_machine):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)

        install_args = provider.get_install_args("python")
        assert install_args == ("python",)
        assert provider.get_packages("python") == install_args

        python_bin = provider.load("python")
        test_machine.assert_shallow_binary_loaded(python_bin)
        assert python_bin is not None
        assert python_bin.loaded_respath == Path(sys.executable).resolve()
        assert python_bin.loaded_version == SemVer(
            "{}.{}.{}".format(*sys.version_info[:3]),
        )

        installed = provider.install("python", min_version=SemVer("3.0.0"))
        updated = provider.update("python", min_version=SemVer("3.0.0"))
        loaded_or_installed = provider.install(
            "python",
            min_version=SemVer("3.0.0"),
        )

        test_machine.assert_shallow_binary_loaded(installed)
        assert updated is None
        test_machine.assert_shallow_binary_loaded(loaded_or_installed)

        assert provider.uninstall("python") is False
        test_machine.assert_shallow_binary_loaded(provider.load("python"))

    def test_provider_projects_first_valid_host_git_from_path(
        self,
        tmp_path,
        test_machine,
    ):
        test_machine.require_tool("git")
        host_path = os.pathsep.join(
            entry
            for entry in os.environ.get("PATH", "").split(os.pathsep)
            if entry
            and not (Path(entry).name == "bin" and Path(entry).parent.name == "env")
        )
        probe = tmp_path / "projection-probe" / "git"
        probe.parent.mkdir()
        projectability = {}
        for candidate in bin_abspaths("git", PATH=host_path):
            probe.unlink(missing_ok=True)
            probe.symlink_to(candidate)
            result = subprocess.run(
                [str(probe), "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
            projectability[Path(candidate)] = result.returncode == 0

        unprojectable_git = next(
            (
                candidate
                for candidate, is_projectable in projectability.items()
                if not is_projectable
            ),
            None,
        )
        host_entries = host_path.split(os.pathsep)
        if unprojectable_git is not None:
            unprojectable_parent = str(unprojectable_git.parent)
            host_entries = [
                unprojectable_parent,
                *(entry for entry in host_entries if entry != unprojectable_parent),
            ]
        ordered_host_path = os.pathsep.join(host_entries)

        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=ordered_host_path,
            postinstall_scripts=True,
            min_release_age=0,
        )
        valid_host_gits = [
            candidate
            for candidate in bin_abspaths("git", PATH=ordered_host_path)
            if provider.get_version(
                "git",
                abspath=candidate,
                quiet=True,
                no_cache=True,
            )
            is not None
        ]
        first_projectable_git = next(
            (
                candidate
                for candidate in valid_host_gits
                if projectability[Path(candidate)]
            ),
            None,
        )
        assert first_projectable_git is not None

        loaded = provider.load("git", no_cache=True)

        assert loaded is not None
        assert loaded.loaded_abspath == tmp_path / "lib" / "env" / "bin" / "git"
        assert loaded.loaded_abspath.is_symlink()
        assert loaded.loaded_abspath.readlink() == first_projectable_git
        result = subprocess.run(
            [str(loaded.loaded_abspath), "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    def test_provider_projects_host_python_atomically_under_concurrency(self, tmp_path):
        """Parallel hook launches must all reuse the same host Python link."""
        provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            postinstall_scripts=True,
            min_release_age=0,
        )
        host_python = Path(sys.executable).absolute()
        provider.setup_PATH()
        worker_count = 32
        ready = Barrier(worker_count)

        def project_host_python() -> Path:
            ready.wait()
            return Path(provider._link_loaded_binary("python3", host_python))

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            projected = list(
                pool.map(lambda _index: project_host_python(), range(worker_count)),
            )

        expected_link = tmp_path / "lib" / "env" / "bin" / "python3"
        assert projected == [expected_link] * worker_count
        assert expected_link.is_symlink()
        assert expected_link.readlink() == host_python

    def test_projected_host_brew_executes_with_its_host_prefix(
        self,
        tmp_path,
        test_machine,
    ):
        host_brew = Path(test_machine.require_tool("brew")).resolve()
        host_prefix = host_brew.parent.parent
        python_lib = f"python{sys.version_info.major}.{sys.version_info.minor}"
        uv_site_packages = (
            tmp_path / "lib" / "uv" / "venv" / "lib" / python_lib / "site-packages"
        )
        uv_site_packages.mkdir(parents=True)
        uv_provider = UvProvider(
            install_root=tmp_path / "lib" / "uv",
            postinstall_scripts=True,
            min_release_age=0,
        )
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in BrewProvider.EXEC_ONLY_ENV_KEYS
        }
        env_provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(host_brew.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        env_provider.set_projection_providers([BrewProvider(), uv_provider])
        loaded = env_provider.load("brew", no_cache=True)
        assert loaded is not None
        assert loaded.loaded_abspath == tmp_path / "lib" / "env" / "bin" / "brew"
        assert loaded.loaded_abspath.is_symlink()
        exec_env = loaded.loaded_binprovider.build_exec_env(
            providers=loaded.loaded_binprovider.exec_env_providers(),
            base_env={},
        )
        assert str(uv_site_packages) not in exec_env.get("PYTHONPATH", "")

        contaminated_env = {
            **clean_env,
            "HOMEBREW_PREFIX": str(tmp_path / "lib" / "brew"),
            "HOMEBREW_CELLAR": str(tmp_path / "lib" / "brew" / "Cellar"),
        }

        result = loaded.exec(cmd=("--prefix",), env=contaminated_env)
        assert result.returncode == 0, result.stderr
        assert Path(result.args[0]) == host_brew
        assert Path(result.stdout.strip()) == host_prefix

    def test_combined_dependency_env_does_not_retarget_projected_host_brew(
        self,
        tmp_path,
        test_machine,
    ):
        host_brew = Path(test_machine.require_tool("brew")).resolve()
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in BrewProvider.EXEC_ONLY_ENV_KEYS
        }
        host_prefix_result = subprocess.run(
            [str(host_brew), "--prefix"],
            capture_output=True,
            text=True,
            check=True,
            env=clean_env,
        )
        host_prefix = Path(host_prefix_result.stdout.strip())

        env_provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(host_brew.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        env_provider.set_projection_providers([BrewProvider()])
        loaded = env_provider.load("brew", no_cache=True)
        assert loaded is not None
        assert loaded.loaded_abspath is not None

        managed_brew = BrewProvider(
            install_root=tmp_path / "lib" / "brew",
            postinstall_scripts=True,
            min_release_age=0,
        )
        combined_env = BrewProvider.build_exec_env(
            providers=[env_provider, managed_brew],
            base_env=clean_env,
            include_exec_only_env=False,
        )
        assert "HOMEBREW_PREFIX" not in combined_env
        assert "HOMEBREW_CELLAR" not in combined_env
        assert "HOMEBREW_NO_INSTALL_CLEANUP" not in combined_env

        result = loaded.exec(cmd=("--prefix",), env=combined_env)
        assert result.returncode == 0, result.stderr
        assert Path(result.stdout.strip()) == host_prefix

        scoped_env = managed_brew.build_exec_env(
            providers=[managed_brew],
            base_env=clean_env,
        )
        assert scoped_env["HOMEBREW_PREFIX"] == str(managed_brew.install_root)
        assert scoped_env["HOMEBREW_CELLAR"] == str(
            managed_brew.install_root / "Cellar",
        )
        assert scoped_env["HOMEBREW_NO_INSTALL_CLEANUP"] == "1"

    def test_brew_provider_executes_projected_installer_through_env_provider(
        self,
        tmp_path,
        test_machine,
    ):
        host_brew = Path(test_machine.require_tool("brew")).absolute()
        while (
            host_brew.is_symlink()
            and host_brew.parent.name == "bin"
            and host_brew.parent.parent.name == "env"
        ):
            target = host_brew.readlink()
            host_brew = target if target.is_absolute() else host_brew.parent / target
        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in BrewProvider.EXEC_ONLY_ENV_KEYS
        }
        host_prefix_result = subprocess.run(
            [str(host_brew), "--prefix"],
            capture_output=True,
            text=True,
            check=True,
            env=clean_env,
        )
        host_prefix = Path(host_prefix_result.stdout.strip())
        env_provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(host_brew.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        env_provider.set_projection_providers([BrewProvider()])
        installer = env_provider.load("brew", no_cache=True)
        assert installer is not None
        assert installer.loaded_abspath is not None
        # EnvProvider may unwrap its own env/bin projection, but Homebrew's
        # launcher is itself a symlink on Linux. That host-owned hop must be
        # preserved because brew derives HOMEBREW_PREFIX from argv[0].
        assert env_provider._exec_bin_abspath(host_brew) == host_brew

        provider = BrewProvider(
            install_root=tmp_path / "lib" / "brew",
            postinstall_scripts=True,
            min_release_age=0,
        )
        provider._INSTALLER_BINARY = installer
        contaminated_env = {
            **clean_env,
            "HOMEBREW_PREFIX": str(provider.install_root),
            "HOMEBREW_CELLAR": str(provider.install_root / "Cellar"),
        }

        result = provider.exec(
            installer.loaded_abspath,
            cmd=("--prefix",),
            env=contaminated_env,
        )
        assert result.returncode == 0, result.stderr
        assert Path(result.args[0]) == host_brew
        assert Path(result.stdout.strip()) == host_prefix

    def test_nested_env_projection_keeps_the_original_host_brew_launcher(
        self,
        tmp_path,
        test_machine,
    ):
        host_brew = Path(test_machine.require_tool("brew")).absolute()
        while (
            host_brew.is_symlink()
            and host_brew.parent.name == "bin"
            and host_brew.parent.parent.name == "env"
        ):
            target = host_brew.readlink()
            host_brew = target if target.is_absolute() else host_brew.parent / target
        first_provider = EnvProvider(
            install_root=tmp_path / "first" / "env",
            PATH=str(host_brew.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        first_provider.set_projection_providers([BrewProvider()])
        first = first_provider.load("brew", no_cache=True)
        assert first is not None
        assert first.loaded_abspath is not None

        second_provider = EnvProvider(
            install_root=tmp_path / "second" / "env",
            PATH=str(first.loaded_abspath.parent),
            postinstall_scripts=True,
            min_release_age=0,
        )
        second_provider.set_projection_providers([BrewProvider()])
        second = second_provider.load("brew", no_cache=True)
        assert second is not None
        assert second.loaded_abspath is not None
        assert second.loaded_abspath.readlink() == host_brew

        result = second.exec(cmd=("--prefix",))
        assert result.returncode == 0, result.stderr
        assert Path(result.args[0]) == host_brew

    def test_provider_direct_min_version_rejection_keeps_binary_available(
        self,
        test_machine,
    ):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)

        with pytest.raises(ValueError):
            provider.install("python", min_version=SemVer("999.0.0"))

        test_machine.assert_shallow_binary_loaded(provider.load("python"))

    def test_binary_direct_methods_use_env_provider(self, test_machine):
        binary = Binary(
            name="python",
            binproviders=[
                EnvProvider(postinstall_scripts=True, min_release_age=3),
            ],
            min_version=SemVer("3.0.0"),
            postinstall_scripts=True,
            min_release_age=3,
        )

        installed = binary.install()
        loaded = test_machine.unloaded_binary(binary).install()

        test_machine.assert_shallow_binary_loaded(installed)
        test_machine.assert_shallow_binary_loaded(loaded)
        with pytest.raises(BinaryUninstallError):
            installed.uninstall()
        test_machine.assert_shallow_binary_loaded(binary.load())

    def test_provider_dry_run_does_not_change_host_python(self, test_machine):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)
        before = provider.load("python", quiet=True, no_cache=True)
        test_machine.assert_shallow_binary_loaded(
            before,
            assert_version_command=False,
        )

        dry_run_provider = provider.get_provider_with_overrides(dry_run=True)

        with pytest.raises(ValueError):
            dry_run_provider.install(
                "python",
                no_cache=True,
                min_version=SemVer("999.0.0"),
            )

        dry_installed = dry_run_provider.install("python", no_cache=True)
        test_machine.assert_shallow_binary_loaded(
            dry_installed,
            assert_version_command=False,
        )

        assert dry_run_provider.update("python", no_cache=True) is None
        assert isinstance(dry_run_provider.uninstall("python", no_cache=True), bool)

        after = provider.load("python", quiet=True, no_cache=True)
        test_machine.assert_shallow_binary_loaded(after, assert_version_command=False)
        assert after is not None
        assert before is not None
        assert after.loaded_abspath == before.loaded_abspath
        assert after.loaded_version == before.loaded_version

    def test_provider_with_install_root_caches_runtime_python_without_linking(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "env"
            provider = EnvProvider(
                install_root=install_root,
                postinstall_scripts=True,
                min_release_age=3,
            )

            loaded = provider.load("python3")

            assert loaded is not None
            assert loaded.loaded_abspath is not None
            assert loaded.loaded_version is not None
            assert provider.bin_dir == (install_root / "bin").resolve()
            assert provider.bin_dir is not None
            assert not provider.bin_dir.exists()
            assert loaded.loaded_abspath == Path(sys.executable).absolute()
            assert loaded.loaded_respath == Path(sys.executable).resolve()
            linked_binary = provider.bin_dir / "python3"
            assert not linked_binary.exists()

            derived_env_path = install_root / "derived.env"
            cache = load_derived_cache(derived_env_path)
            assert cache
            cache_key, cached_record = next(iter(cache.items()))
            assert f'"{provider.name}","python3"' in cache_key
            assert cached_record["provider_name"] == provider.name
            assert cached_record["bin_name"] == "python3"
            assert cached_record["abspath"] == str(loaded.loaded_abspath)
            assert cached_record["install_args"] == ["python3"]
            cache_context = cached_record["cache_context"]
            assert isinstance(cache_context, str)
            assert json.loads(cache_context)["runtime_python"] == str(
                Path(sys.executable).absolute(),
            )
            stat_result = loaded.loaded_abspath.stat()
            assert cached_record["mtime"] == stat_result.st_mtime_ns
            assert (
                cast(list[dict[str, Any]], cached_record["fingerprint"])[0]["mode"]
                == stat_result.st_mode & 0o7777
            )

            assert provider.uninstall("python3") is False
            assert not linked_binary.exists()
            assert load_derived_cache(derived_env_path) == {}
            assert provider.load("python3", no_cache=True) is not None

    def test_provider_load_recovers_when_cached_context_changes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "env"
            provider = EnvProvider(
                install_root=install_root,
                postinstall_scripts=True,
                min_release_age=3,
            )
            original_override = os.environ.pop("PYTHON3_BINARY", None)
            try:
                loaded = provider.load("python3")

                assert loaded is not None
                assert loaded.loaded_abspath is not None
                derived_env_path = install_root / "derived.env"
                cache = load_derived_cache(derived_env_path)
                assert cache
                cached_record = next(iter(cache.values()))
                assert isinstance(cached_record["cache_context"], str)
                assert cached_record["install_args"] == ["python3"]
                default_context = cached_record["cache_context"]

                os.environ["PYTHON3_BINARY"] = str(loaded.loaded_abspath)
                overridden = provider.load("python3")
                os.environ.pop("PYTHON3_BINARY")
                reloaded = provider.load("python3")

                assert overridden is not None
                assert reloaded is not None
                assert overridden.loaded_abspath == loaded.loaded_abspath
                assert reloaded.loaded_abspath == loaded.loaded_abspath
                contexts = {
                    context
                    for record in load_derived_cache(derived_env_path).values()
                    if record.get("provider_name") == provider.name
                    and record.get("bin_name") == "python3"
                    and isinstance((context := record.get("cache_context")), str)
                }
                assert default_context in contexts
                assert any(
                    json.loads(context).get("manual_binary_env")
                    == {"PYTHON3_BINARY": str(loaded.loaded_abspath)}
                    for context in contexts
                )

                cache = load_derived_cache(derived_env_path)
                default_key = next(
                    key
                    for key, record in cache.items()
                    if record.get("cache_context") == default_context
                )
                cache[default_key]["cache_context"] = "old-cache-context"
                cache[default_key]["exec_plan"] = {"version": 5}
                cache[default_key]["script_exec_plans"] = {
                    "script": {"version": 5},
                }
                save_derived_cache(derived_env_path, cache)

                repaired = provider.load("python3")

                assert repaired is not None
                refreshed = load_derived_cache(derived_env_path)
                assert refreshed[default_key]["cache_context"] == default_context
                assert refreshed[default_key]["exec_plan"] == {"version": 5}
                assert refreshed[default_key]["script_exec_plans"] == {
                    "script": {"version": 5},
                }
                assert (
                    len(
                        {
                            record.get("cache_context_hash")
                            for record in refreshed.values()
                            if record.get("provider_name") == provider.name
                            and record.get("bin_name") == "python3"
                        },
                    )
                    == 2
                )
            finally:
                if original_override is None:
                    os.environ.pop("PYTHON3_BINARY", None)
                else:
                    os.environ["PYTHON3_BINARY"] = original_override

    def test_provider_does_not_claim_binaries_managed_by_other_providers(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            lib_dir = Path(tmpdir)
            pip_provider = PipProvider(
                install_root=lib_dir / "pip",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = pip_provider.install("black")

            assert installed is not None
            assert installed.loaded_abspath is not None
            assert pip_provider.bin_dir is not None

            env_provider = EnvProvider(
                install_root=lib_dir / "env",
                PATH=str(pip_provider.bin_dir),
                postinstall_scripts=True,
                min_release_age=3,
            )
            loaded = env_provider.load("black", no_cache=True)

            assert loaded is None
            assert env_provider.install_root is not None
            assert load_derived_cache(env_provider.install_root / "derived.env") == {}
            assert env_provider.has_cached_binary("black") is False
            assert env_provider.bin_dir is not None
            assert not (env_provider.bin_dir / "black").exists()

            assert pip_provider.uninstall("black") is True

    def test_binary_uses_pnpm_provider_without_env_relinking_relative_launcher(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            lib_dir = Path(tmpdir)
            pnpm_provider = PnpmProvider(
                install_root=lib_dir / "pnpm" / "packages" / "zx",
                postinstall_scripts=True,
                min_release_age=0,
            )
            installed = pnpm_provider.install("zx")

            assert installed is not None
            assert installed.loaded_abspath is not None
            assert pnpm_provider.bin_dir is not None

            env_bin_dir = lib_dir / "env" / "bin"
            # pnpm package installation projects its Node runtime here
            # before this stale package-launcher case is exercised.
            env_bin_dir.mkdir(parents=True, exist_ok=True)
            stale_env_link = env_bin_dir / "zx"
            stale_env_link.symlink_to(installed.loaded_abspath)

            env_provider = EnvProvider(
                install_root=lib_dir / "env",
                PATH=str(pnpm_provider.bin_dir),
                postinstall_scripts=True,
                min_release_age=0,
            )
            binary = Binary(
                name="zx",
                binproviders=[env_provider, pnpm_provider],
                postinstall_scripts=True,
                min_release_age=0,
            ).load(no_cache=True)

            assert binary.loaded_binprovider is not None
            assert binary.loaded_binprovider.name == "pnpm"
            assert binary.loaded_abspath == installed.loaded_abspath
            assert not stale_env_link.exists()
            assert not stale_env_link.is_symlink()

            result = binary.exec(cmd=("--version",), quiet=True)
            assert result.returncode == 0, result.stderr

    @pytest.mark.parametrize(
        ("package", "requested_bin", "projected_bin"),
        [
            ("prettier", "prettier", "prettier"),
            ("defuddle", "defuddle", "defuddle"),
            ("@llamaindex/liteparse", "lit", "liteparse"),
            (
                "readability-extractor",
                "readability-extractor",
                "readability-extractor",
            ),
        ],
    )
    def test_projected_host_pnpm_launcher_keeps_its_package_runtime(
        self,
        tmp_path,
        package,
        requested_bin,
        projected_bin,
    ):
        host_provider = PnpmProvider(
            install_root=tmp_path / "host-pnpm",
            postinstall_scripts=True,
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={requested_bin: {"install_args": [package]}},
        )
        host_binary = host_provider.install(requested_bin)
        assert host_binary is not None
        assert host_provider.install_root is not None
        assert host_provider.bin_dir is not None
        host_launcher = host_provider.bin_dir / projected_bin
        assert host_launcher.is_file()

        env_provider = EnvProvider(
            install_root=tmp_path / "lib" / "env",
            PATH=str(host_provider.bin_dir),
            postinstall_scripts=True,
            min_release_age=0,
        )
        env_provider.set_projection_providers([host_provider])
        loaded = env_provider.load(projected_bin, no_cache=True)

        assert loaded is not None
        assert loaded.loaded_abspath is not None
        projected = tmp_path / "lib" / "env" / "bin" / projected_bin
        assert loaded.loaded_abspath == projected
        assert projected.is_symlink()
        assert projected.readlink().is_absolute()
        assert projected.resolve().is_relative_to(
            host_provider.install_root / "node_modules" / ".pnpm",
        )
        assert loaded.loaded_sha256 == env_provider.get_sha256(
            projected_bin,
            abspath=projected,
            no_cache=True,
        )
        assert not (tmp_path / "lib" / "env" / ".pnpm").exists()
        result = subprocess.run(
            [str(projected), "--version"],
            check=False,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert (result.stdout + result.stderr).strip()

    def test_env_only_executes_pnpm_launcher_from_separate_install_root(
        self,
        tmp_path,
    ):
        # Docker installs dependencies under /opt and rebuilds env/bin on
        # tmpfs. A PATH-only lookup there has no package provider registered.
        name = "readability-extractor"
        pnpm = PnpmProvider(
            install_root=tmp_path / "lib" / "pnpm" / "packages" / "readability",
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={name: {"install_args": [f"{name}@0.0.16"]}},
        )
        installed = pnpm.install(name)
        assert installed and installed.loaded_abspath and pnpm.bin_dir
        root = tmp_path / "tmp" / "env"
        for _ in range(2):
            provider = EnvProvider(install_root=root, PATH=str(pnpm.bin_dir))
            loaded = provider.load(name)
            assert loaded and loaded.loaded_abspath == root / "bin" / name
            result = subprocess.run(
                [str(loaded.loaded_abspath), "--version"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode == 0, result.stderr
            assert "0.0.16" in result.stdout + result.stderr

    def test_revalidating_projection_preserves_managed_provider_runtime(
        self,
        tmp_path,
    ):
        managed_provider = PnpmProvider(
            install_root=tmp_path / "lib" / "pnpm" / "packages" / "zx",
            postinstall_scripts=True,
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={"zx": {"install_args": ["zx"]}},
        )
        managed = managed_provider.install("zx")
        assert managed is not None
        assert managed.loaded_version is not None
        assert managed.loaded_sha256 is not None

        env_root = tmp_path / "lib" / "env"
        projection_provider = EnvProvider(install_root=env_root)
        projected = projection_provider.project_binary(managed, "zx")
        assert projected is not None

        consumer = EnvProvider(install_root=env_root).get_provider_with_overrides(
            overrides={"zx": {"version": str(managed.loaded_version)}},
        )
        consumer.setup_PATH()
        consumer.write_cached_binary(
            "zx",
            projected,
            managed.loaded_version,
            managed.loaded_sha256,
        )
        env_owned_projection = managed.model_copy(
            update={
                "loaded_abspath": projected,
                "loaded_binprovider": consumer,
                "binproviders": [consumer],
            },
        )
        projection_provider.project_binary(env_owned_projection, "zx")

        projection_records = [
            record
            for record in load_derived_cache(env_root / "derived.env").values()
            if record.get("bin_name") == "zx"
        ]
        assert len(projection_records) == 2
        assert (
            len(
                {record["cache_context_hash"] for record in projection_records},
            )
            == 2
        )
        assert all(
            record["cache_kind"] == "projection" for record in projection_records
        )
        assert all(
            record["resolved_provider_name"] == "pnpm" for record in projection_records
        )

        reloaded = consumer.load("zx")
        assert reloaded is not None
        assert reloaded.loaded_binprovider is not None
        assert reloaded.loaded_binprovider.name == "pnpm"
        assert str(managed_provider.install_root / "node_modules") in (
            reloaded.loaded_binprovider.ENV["NODE_PATH"].split(os.pathsep)
        )

    def test_binary_load_preserves_cached_projection_owner(self, tmp_path):
        managed_provider = PnpmProvider(
            install_root=tmp_path / "lib" / "pnpm" / "packages" / "zx",
            postinstall_scripts=True,
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={"zx": {"install_args": ["zx"]}},
        )
        managed = managed_provider.install("zx")
        assert managed is not None

        env_root = tmp_path / "lib" / "env"
        projection_provider = EnvProvider(install_root=env_root)
        projected = projection_provider.project_binary(managed, "zx")
        assert projected is not None

        loaded = Binary(
            name="zx",
            binproviders=[EnvProvider(install_root=env_root)],
        ).load()

        assert loaded.loaded_binprovider is not None
        assert loaded.loaded_binprovider.name == "pnpm"
        assert loaded.loaded_binprovider.install_root == managed_provider.install_root
        exec_env = loaded.loaded_binprovider.build_exec_env(
            providers=loaded.loaded_binprovider.exec_env_providers(),
            base_env={"PATH": "/usr/bin:/bin"},
        )
        assert exec_env["NODE_MODULES_DIR"] == str(
            managed_provider.install_root / "node_modules",
        )

    def test_search_returns_empty_for_env_provider(self):
        # EnvProvider has no package index — it just exposes ambient PATH —
        # so search must be an empty list rather than a crash or fallback.
        assert EnvProvider().search("python") == []
        assert EnvProvider().search("nonexistent-binary-xyz") == []


def test_env_prefers_host_over_existing_uv_projection(tmp_path: Path) -> None:
    host = shutil.which("ruff")
    assert host
    uv = UvProvider(install_root=tmp_path / "uv", min_release_age=0)
    managed = uv.install("ruff")
    assert managed is not None and managed.loaded_abspath
    env_root = tmp_path / "env"
    projection = EnvProvider(install_root=env_root, PATH="/usr/bin:/bin")
    projected = projection.project_binary(managed, "ruff")
    assert projected and projected.samefile(managed.loaded_abspath)
    for action in ("load", "install"):
        binary = Binary(
            name="ruff",
            binproviders=[
                EnvProvider(install_root=env_root, PATH=os.environ["PATH"]),
                uv,
            ],
        )
        result = getattr(binary, action)()
        assert result.loaded_abspath and result.loaded_abspath.samefile(host)
        assert result.loaded_binprovider.name == "env"
        assert managed.loaded_abspath.is_file()


def test_env_discovers_installed_uv_library(tmp_path: Path) -> None:
    import packaging

    binary = Binary(
        name="packaging",
        overrides={"env": {"library_names": ["packaging"]}},
        binproviders=[
            EnvProvider(install_root=tmp_path / "env"),
            UvProvider(install_root=tmp_path / "uv"),
        ],
    ).load()
    assert binary.loaded_binprovider and binary.loaded_binprovider.name == "env"
    assert binary.loaded_abspath and binary.loaded_abspath.samefile(packaging.__file__)
    assert str(binary.loaded_version) == str(SemVer(packaging.__version__))
    assert not (tmp_path / "env/bin/packaging").exists()


def test_env_uses_later_compatible_path_entry(tmp_path: Path) -> None:
    # Two real releases exercise both the warm lookup and PATH scan without
    # depending on which optional system package managers the host uses.
    releases = []
    for version in ("0.12.1", "0.12.2"):
        provider = UvProvider(
            install_root=tmp_path / version,
            min_release_age=0,
        ).get_provider_with_overrides(
            overrides={"ruff": {"install_args": [f"ruff=={version}"]}},
        )
        managed = provider.install("ruff")
        assert managed and managed.loaded_abspath
        releases.append(managed.loaded_abspath)

    env = EnvProvider(
        install_root=tmp_path / "separate" / "env",
        PATH=os.pathsep.join(str(path.parent) for path in releases),
    )
    for minimum, expected in (("0.12.1", releases[0]), ("0.12.2", releases[1])):
        binary = Binary(name="ruff", binproviders=[env], min_version=SemVer(minimum))
        for result in (binary.load(), binary.install()):
            assert result.loaded_abspath and result.loaded_abspath.samefile(expected)
            assert result.loaded_version == SemVer(minimum)


@pytest.mark.parametrize("global_install", [False, True])
def test_env_requires_complete_node_library_set(
    tmp_path: Path,
    test_machine,
    global_install: bool,
) -> None:
    test_machine.require_tool("node")
    test_machine.require_tool("npm")
    prefix = tmp_path / "host"
    modules = (prefix / "lib" if global_install else prefix) / "node_modules"
    bin_dir = prefix / "bin" if global_install else modules / ".bin"
    subprocess.run(
        [
            "npm",
            "install",
            "--prefix",
            str(prefix),
            *(["--global"] if global_install else []),
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "is-number@7.0.0",
        ],
        check=True,
    )
    env = EnvProvider(
        install_root=tmp_path / "lib" / "env",
        PATH=os.pathsep.join((str(bin_dir), os.environ["PATH"])),
        library_names=("is-number",),
    )
    env.set_projection_providers([PnpmProvider()])
    loaded = env.load("is-number")
    assert loaded and loaded.loaded_abspath
    assert loaded.loaded_abspath == modules / "is-number/index.js"
    assert loaded.loaded_version == SemVer("7.0.0")
    result = subprocess.run(
        ["node", "-p", "require('is-number')(42)"],
        cwd=tmp_path,
        env=env.build_exec_env(providers=[env], base_env=dict(os.environ)),
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "true"
    env.library_names = ("is-number", "is-odd")
    assert env.load("is-number") is None


def test_dry_run_keeps_env_cache_and_does_not_publish_links(tmp_path):
    provider = EnvProvider(install_root=tmp_path / "env")
    loaded = provider.load("python3", no_cache=True)
    assert loaded is not None
    cache = provider.derived_env_path
    assert cache and cache.is_file()
    before = cache.read_bytes()
    binary = Binary(name="python3", binproviders=[provider])
    with pytest.raises(BinaryUninstallError):
        binary.uninstall(dry_run=True)
    assert cache.read_bytes() == before
    assert provider.install("git", dry_run=True, no_cache=True)
    assert not (tmp_path / "env/bin/git").exists()
    assert cache.read_bytes() == before
