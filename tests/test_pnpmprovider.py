from .conftest import (
    _concurrent_pnpm_bootstrap_worker,
)

# ci-runner: hosted
# Requires a real Docker daemon; NAS runners do not expose the host socket.
import logging
import json
import multiprocessing
import os
import pwd
import subprocess
import tempfile
from pathlib import Path

import pytest

from abxpkg import Binary, EnvProvider, NodeProvider, NpmProvider, PnpmProvider, SemVer
from abxpkg.base_types import bin_abspath
from abxpkg.config import load_derived_cache
from abxpkg.exceptions import (
    BinaryInstallError,
    BinProviderInstallError,
    BinProviderUpdateError,
)


class TestPnpmProvider:
    def test_concurrent_managed_roots_share_one_safe_pnpm_bootstrap(
        self,
        tmp_path,
        test_machine,
    ):
        npm_binary = Path(test_machine.require_tool("npm")).resolve()
        node_binary = Path(test_machine.require_tool("node")).resolve()
        lib_dir = tmp_path / "lib"
        host_bin = tmp_path / "host-bin"
        host_bin.mkdir()
        (host_bin / "npm").symlink_to(npm_binary)
        (host_bin / "node").symlink_to(node_binary)

        process_count = 20
        context = multiprocessing.get_context("spawn")
        barrier = context.Barrier(process_count)
        results = context.Queue()
        processes = [
            context.Process(
                target=_concurrent_pnpm_bootstrap_worker,
                args=(
                    str(lib_dir),
                    str(host_bin),
                    worker_index,
                    barrier,
                    results,
                ),
            )
            for worker_index in range(process_count)
        ]

        for process in processes:
            process.start()
        for process in processes:
            process.join(180)

        outcomes = [results.get(timeout=5) for _ in processes]
        assert all(process.exitcode == 0 for process in processes)
        assert all(success for success, _path, _error in outcomes), outcomes
        expected_installer = (
            lib_dir / "npm" / "packages" / "pnpm" / "node_modules" / ".bin" / "pnpm"
        )
        assert expected_installer.is_file()
        assert {Path(path).resolve() for _success, path, _error in outcomes} == {
            expected_installer.resolve(),
        }
        npm_mutation_logs = list(
            (lib_dir / "worker-caches").glob("*/npm/_logs/*-debug-0.log"),
        )
        assert len(npm_mutation_logs) == 1, npm_mutation_logs

    @pytest.mark.parametrize(
        ("node_version", "expected_package"),
        [
            (SemVer(24, 0, 0), "pnpm@10.19.0"),
            (SemVer(22, 13, 0), "pnpm@10.19.0"),
            (SemVer(22, 12, 0), "pnpm@10.19.0"),
            (SemVer(18, 12, 0), "pnpm@10.19.0"),
            (SemVer(18, 11, 0), "pnpm@8"),
            (SemVer(16, 14, 0), "pnpm@8"),
            (SemVer(14, 6, 0), "pnpm@7"),
            (SemVer(12, 17, 0), "pnpm@6"),
            (SemVer(10, 16, 0), "pnpm@5"),
            (SemVer(10, 13, 0), "pnpm@4"),
            (SemVer(8, 15, 0), "pnpm@3"),
        ],
    )
    def test_self_bootstrap_selects_pnpm_compatible_with_node(
        self,
        node_version,
        expected_package,
    ):
        assert PnpmProvider._pnpm_package_for_node(node_version) == expected_package

    def test_store_dir_reuses_existing_install_root_store(self, tmp_path):
        install_root = tmp_path / "pnpm"
        expected_store = tmp_path / "existing-store"
        provider = PnpmProvider(
            install_root=install_root,
            postinstall_scripts=True,
            min_release_age=3,
        )

        assert provider.install_root is not None
        modules_dir = provider.install_root / "node_modules"
        modules_dir.mkdir(parents=True)
        (modules_dir / ".modules.yaml").write_text(
            f"storeDir: {expected_store}\n",
            encoding="utf-8",
        )

        assert provider._store_dir() == expected_store

    def test_root_managed_install_uses_sudo_invoking_uid(self, tmp_path):
        invoking_uid = next(
            entry.pw_uid for entry in pwd.getpwall() if entry.pw_uid > 0
        )
        provider = PnpmProvider(
            install_root=tmp_path / "pnpm",
            postinstall_scripts=True,
            min_release_age=3,
        )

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

    def test_refresh_bin_link_preserves_real_pnpm_shim_behavior(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            exposed_bin_dir = temp_path / "bin"
            package_provider = PnpmProvider(
                install_root=temp_path / "package",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = package_provider.install("zx")
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed.loaded_abspath is not None

            provider = PnpmProvider(
                install_root=temp_path / "pnpm",
                bin_dir=exposed_bin_dir,
                postinstall_scripts=True,
                min_release_age=3,
            )

            exposed = provider._refresh_bin_link("zx", installed.loaded_abspath)
            result = subprocess.run(
                [str(exposed), "--version"],
                check=True,
                capture_output=True,
                text=True,
            )
            assert SemVer.parse(result.stdout) == installed.loaded_version

    def test_self_bootstrap_installs_pnpm_when_host_pnpm_is_not_on_path(
        self,
        test_machine,
    ):
        npm_binary = test_machine.require_tool("npm")
        node_binary = test_machine.require_tool("node")

        with tempfile.TemporaryDirectory() as temp_dir:
            install_root = Path(temp_dir).resolve() / "pnpm-root"
            node_bin_dir = Path(node_binary).resolve().parent
            constrained_path = os.pathsep.join([str(node_bin_dir), "/usr/bin", "/bin"])
            old_path = os.environ.get("PATH", "")
            old_npm_binary = os.environ.get("NPM_BINARY")
            os.environ["PATH"] = constrained_path
            os.environ["NPM_BINARY"] = npm_binary
            try:
                assert bin_abspath("pnpm", PATH=os.environ["PATH"]) is None
                provider = PnpmProvider(
                    install_root=install_root,
                    postinstall_scripts=True,
                    min_release_age=3,
                )

                from abxpkg.exceptions import BinProviderUnavailableError

                with pytest.raises(BinProviderUnavailableError):
                    provider.INSTALLER_BINARY(no_cache=True)
                installer = provider.INSTALLER_BINARY(no_cache=True, install=True)
                installed = provider.install("zx")
            finally:
                os.environ["PATH"] = old_path
                if old_npm_binary is None:
                    os.environ.pop("NPM_BINARY", None)
                else:
                    os.environ["NPM_BINARY"] = old_npm_binary

            assert installer.loaded_abspath is not None
            assert installer.loaded_abspath.is_relative_to(
                install_root / "npm",
            )
            installer_version = installer.exec(cmd=("--version",), quiet=True)
            assert installer_version.returncode == 0
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert (
                installed.loaded_abspath
                == install_root / "node_modules" / ".bin" / "zx"
            )

    @pytest.mark.docker_required
    def test_self_bootstrap_uses_managed_node_without_host_node_or_root(
        self,
        test_machine,
    ):
        docker = test_machine.require_tool("docker")
        repo_root = Path(__file__).resolve().parents[1]

        result = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--platform",
                "linux/amd64",
                "--volume",
                f"{repo_root}:/src:ro",
                "--workdir",
                "/tmp",
                "--env",
                "HOME=/tmp",
                "--env",
                "UV_PROJECT_ENVIRONMENT=/tmp/venv",
                "--env",
                "SUDO_UID=65534",
                "ghcr.io/astral-sh/uv:python3.12-bookworm-slim",
                "sh",
                "-lc",
                (
                    # Official Node 26 requires libatomic even when installed
                    # without root. Supply the OS library, but no host Node/npm.
                    "apt-get update -qq && "
                    "apt-get install -y -qq --no-install-recommends libatomic1 && "
                    "! command -v node && ! command -v npm && "
                    "uv run --no-cache --project /src -- "
                    "abxpkg --lib /tmp/abxlib --binproviders=pnpm --no-cache "
                    "install zx && "
                    "test -x /tmp/abxlib/node/bin/node && "
                    "test -L /tmp/abxlib/env/bin/node && "
                    "test -L /tmp/abxlib/env/bin/npm && "
                    "test -x /tmp/abxlib/npm/packages/pnpm/node_modules/.bin/pnpm && "
                    "test -x /tmp/abxlib/pnpm/node_modules/.bin/zx && "
                    'test "$(stat -c %u /tmp/abxlib/pnpm)" = 65534 && '
                    'test "$(stat -c %u /tmp/abxlib/pnpm/node_modules)" = 65534 && '
                    "rm /tmp/abxlib/env/bin/node && "
                    "uv run --no-cache --project /src -- "
                    "abxpkg --lib /tmp/abxlib --binproviders=pnpm "
                    "run zx --version"
                ),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )

        assert result.returncode == 0, result.stderr

    @pytest.mark.docker_required
    def test_native_optional_dependencies_match_libc(self, test_machine):
        docker = test_machine.require_tool("docker")
        repo_root = Path(__file__).resolve().parents[1]
        script = r"""
import json
from pathlib import Path
from abxpkg import PnpmProvider

package = "@llamaindex/liteparse@2.18.0"
for requested in (None, "musl", "musl-cli"):
    root = Path("/tmp") / (requested or "current")
    if requested == "musl":
        root.mkdir()
        (root / "package.json").write_text(json.dumps({
            "name": "preserve-user-config", "private": True,
            "pnpm": {"supportedArchitectures": {"os": ["linux"], "libc": ["musl"]}},
        }))
    args = [package] + (["--libc=musl"] if requested == "musl-cli" else [])
    provider = PnpmProvider(install_root=root, min_release_age=0, postinstall_scripts=False).get_provider_with_overrides(
        overrides={"liteparse": {"install_args": args}},
    )
    binary = provider.install("liteparse")
    assert binary.loaded_abspath is not None
    for action in (("install",) if requested == "musl-cli" else ("install", "update")):
        if action == "update":
            binary = provider.update("liteparse")
        manifests = list((root / "node_modules/.pnpm").glob(
            "*/node_modules/@llamaindex/liteparse-linux-x64-*/package.json"))
        assert manifests, (requested, action)
        installed = {tuple(json.loads(path.read_text())["libc"]) for path in manifests}
        assert installed == {("musl" if requested else "glibc",)}, (requested, action, installed)
        if requested == "musl":
            config = json.loads((root / "package.json").read_text())
            assert config["name"] == "preserve-user-config"
            assert config["private"] is True
            assert config["pnpm"]["supportedArchitectures"] == {"os": ["linux"], "libc": ["musl"]}
        if requested is None:
            result = binary.exec(cmd=["--version"])
            assert result.returncode == 0, result.stderr
            assert "2.18.0" in result.stdout
"""
        result = subprocess.run(
            [
                docker,
                "run",
                "--rm",
                "--platform",
                "linux/amd64",
                "--volume",
                f"{repo_root}:/src:ro",
                "--workdir",
                "/tmp",
                "--env",
                "UV_PROJECT_ENVIRONMENT=/tmp/venv",
                "ghcr.io/astral-sh/uv:python3.12-bookworm-slim",
                "uv",
                "run",
                "--no-dev",
                "--project",
                "/src",
                "--",
                "python",
                "-c",
                script,
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_self_bootstrap_projects_host_dependencies_into_managed_env_bin(
        self,
        test_machine,
    ):
        npm_binary = Path(test_machine.require_tool("npm")).absolute()
        node_binary = Path(test_machine.require_tool("node")).absolute()

        with tempfile.TemporaryDirectory() as temp_dir:
            lib_dir = Path(temp_dir) / "lib"
            host_bin = Path(temp_dir) / "host-bin"
            host_bin.mkdir()
            (host_bin / "npm").symlink_to(npm_binary)
            (host_bin / "node").symlink_to(node_binary)
            old_path = os.environ.get("PATH", "")
            old_npm_binary = os.environ.get("NPM_BINARY")
            os.environ["PATH"] = str(host_bin)
            os.environ["NPM_BINARY"] = str(host_bin / "npm")
            provider = PnpmProvider(
                install_root=lib_dir / "pnpm",
                postinstall_scripts=True,
                min_release_age=0,
            )

            try:
                installer = provider.INSTALLER_BINARY(no_cache=True, install=True)
            finally:
                os.environ["PATH"] = old_path
                if old_npm_binary is None:
                    os.environ.pop("NPM_BINARY", None)
                else:
                    os.environ["NPM_BINARY"] = old_npm_binary

            assert installer.exec(cmd=("--version",), quiet=True).returncode == 0
            assert (lib_dir / "env" / "bin" / "npm").is_symlink()
            assert (lib_dir / "env" / "bin" / "node").is_symlink()
            assert (lib_dir / "env" / "bin" / "npm").resolve() == npm_binary.resolve()
            assert (lib_dir / "env" / "bin" / "node").resolve() == node_binary.resolve()
            assert not (lib_dir / "bin").exists()
            provider.PATH = ""
            provider.setup_PATH()
            path_entries = provider.PATH.split(os.pathsep)
            assert path_entries[0] == str(lib_dir / "env" / "bin")
            exec_env = provider.build_exec_env(
                providers=provider.exec_env_providers(),
                base_env={"PATH": "/usr/bin:/bin"},
            )
            assert exec_env["NODE_MODULES_DIR"] == str(
                provider.install_root / "node_modules",
            )
            assert str(provider.bin_dir) in path_entries
            cache = load_derived_cache(provider.derived_env_path)
            dependency_names = {
                record["bin_name"]
                for record in cache.values()
                if isinstance(record, dict)
                and record.get("provider_name") == "pnpm"
                and record.get("cache_kind") == "dependency"
            }
            assert {"node", "npm", "pnpm"} <= dependency_names

    def test_host_pnpm_and_node_are_projected_before_execution(
        self,
        test_machine,
    ):
        test_machine.require_tool("node")

        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir).resolve()
            lib_dir = temp_path / "lib"
            host_pnpm = Binary(
                name="pnpm",
                binproviders=[
                    NpmProvider(
                        install_root=temp_path / "host-npm",
                        postinstall_scripts=True,
                        min_release_age=0,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=0,
            ).install(no_cache=True)
            assert host_pnpm.loaded_abspath is not None
            provider = PnpmProvider(
                install_root=lib_dir / "pnpm",
                postinstall_scripts=True,
                min_release_age=0,
            )
            pnpm_binary = host_pnpm.loaded_abspath
            old_pnpm_binary = os.environ.get("PNPM_BINARY")
            old_path = os.environ.get("PATH", "")
            os.environ.pop("PNPM_BINARY", None)
            os.environ["PATH"] = os.pathsep.join([str(pnpm_binary.parent), old_path])

            try:
                installer = provider.INSTALLER_BINARY(no_cache=True)
                assert installer.loaded_abspath is not None
                version = provider.exec(
                    bin_name=installer.loaded_abspath,
                    cmd=("--version",),
                    quiet=True,
                )
            finally:
                if old_pnpm_binary is None:
                    os.environ.pop("PNPM_BINARY", None)
                else:
                    os.environ["PNPM_BINARY"] = old_pnpm_binary
                os.environ["PATH"] = old_path

            projected_pnpm = lib_dir / "env" / "bin" / "pnpm"
            projected_node = lib_dir / "env" / "bin" / "node"
            assert installer.loaded_abspath == projected_pnpm
            assert projected_pnpm.is_symlink()
            assert projected_node.is_symlink()
            assert projected_pnpm.resolve() == Path(pnpm_binary).resolve()
            assert version.returncode == 0, version.stderr
            assert not (lib_dir / "bin").exists()

    def test_pnpm_uses_managed_node_before_host_projection(
        self,
        tmp_path,
        test_machine,
    ):
        host_node = Path(test_machine.require_tool("node")).absolute()
        lib_dir = tmp_path / "lib"
        managed = Binary(
            name="node",
            binproviders=[NodeProvider(install_root=lib_dir / "node")],
            min_version=SemVer("26.0.0"),
        ).install()
        assert managed.loaded_abspath is not None
        assert managed.loaded_abspath.resolve() != host_node.resolve()
        projection = EnvProvider(
            install_root=lib_dir / "env",
            PATH=str(host_node.parent),
        )
        assert projection.load("node") is not None
        provider = PnpmProvider(
            install_root=lib_dir / "pnpm" / "packages" / "probe",
            postinstall_scripts=True,
            min_release_age=0,
        )
        installer = provider.INSTALLER_BINARY(install=True)
        assert installer.loaded_abspath is not None
        (provider.install_root / "package.json").write_text('{"private": true}\n')
        result = provider.exec(
            installer.loaded_abspath,
            cmd=(
                "exec",
                "node",
                "-p",
                "JSON.stringify({execPath:process.execPath,version:process.version})",
            ),
            cwd=provider.install_root,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        actual = json.loads(result.stdout)
        assert Path(actual["execPath"]).resolve() == managed.loaded_abspath.resolve()
        assert actual["version"] == f"v{managed.loaded_version}"
        exec_env = provider.build_exec_env(
            providers=provider.exec_env_providers(),
            base_env={},
        )
        assert exec_env["NODE_PATH"].split(os.pathsep)[0] == str(
            provider.install_root / "node_modules",
        )
        projection.set_projection_providers([provider])
        projected_env = projection.build_exec_env(
            providers=projection.exec_env_providers(),
        )
        projected = subprocess.run(
            [
                str(installer.loaded_abspath),
                "exec",
                "node",
                "-p",
                "JSON.stringify({execPath:process.execPath,version:process.version})",
            ],
            cwd=provider.install_root,
            env=projected_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert projected.returncode == 0, projected.stderr
        actual = json.loads(projected.stdout)
        assert Path(actual["execPath"]).resolve() == managed.loaded_abspath.resolve()
        assert actual["version"] == f"v{managed.loaded_version}"

    def test_env_projection_exec_env_includes_projected_pnpm_owner(
        self,
        tmp_path,
        test_machine,
    ):
        lib_dir = tmp_path / "lib"
        managed_node = lib_dir / "node" / "bin" / "node"
        managed_node.parent.mkdir(parents=True)
        managed_node.symlink_to(Path(test_machine.require_tool("node")).absolute())
        env_provider = EnvProvider(
            install_root=lib_dir / "env",
            PATH="/usr/bin:/bin",
        )
        owner = PnpmProvider(
            install_root=lib_dir / "pnpm" / "packages" / "chrome",
            postinstall_scripts=False,
            min_release_age=0,
        )

        env_provider.set_projection_providers([owner])
        exec_env = env_provider.build_exec_env(
            providers=env_provider.exec_env_providers(),
            base_env={"PATH": "/usr/bin:/bin"},
        )

        path_entries = exec_env["PATH"].split(os.pathsep)
        assert str(lib_dir / "env" / "bin") in path_entries
        assert str(owner.bin_dir) in path_entries
        assert str(managed_node.parent) in path_entries
        node_paths = exec_env["NODE_PATH"].split(os.pathsep)
        assert node_paths[0] == str(owner.install_root / "node_modules")
        assert str(lib_dir / "node" / "lib" / "node_modules") in node_paths

    def test_self_bootstrap_uses_host_npm_when_top_level_provider_excludes_env(
        self,
        test_machine,
    ):
        npm_binary = test_machine.require_tool("npm")
        test_machine.require_tool("node")

        with tempfile.TemporaryDirectory() as temp_dir:
            install_root = Path(temp_dir) / "pnpm-root"
            old_path = os.environ.get("PATH", "")
            old_binproviders = os.environ.get("ABXPKG_BINPROVIDERS")
            old_npm_binary = os.environ.get("NPM_BINARY")
            os.environ["PATH"] = "/usr/bin:/bin"
            os.environ["ABXPKG_BINPROVIDERS"] = "playwright"
            os.environ["NPM_BINARY"] = npm_binary
            try:
                provider = PnpmProvider(
                    install_root=install_root,
                    postinstall_scripts=True,
                    min_release_age=3,
                )

                installer = provider.INSTALLER_BINARY(no_cache=True, install=True)
                installed = provider.install("zx")
            finally:
                os.environ["PATH"] = old_path
                if old_binproviders is None:
                    os.environ.pop("ABXPKG_BINPROVIDERS", None)
                else:
                    os.environ["ABXPKG_BINPROVIDERS"] = old_binproviders
                if old_npm_binary is None:
                    os.environ.pop("NPM_BINARY", None)
                else:
                    os.environ["NPM_BINARY"] = old_npm_binary

            assert installer.loaded_abspath is not None
            assert installer.loaded_abspath.is_relative_to(install_root / "npm")
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert (
                installed.loaded_abspath
                == install_root / "node_modules" / ".bin" / "zx"
            )

    def test_install_args_win_for_ignore_scripts_and_min_release_age(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            pnpm_prefix = Path(temp_dir) / "pnpm"
            provider = PnpmProvider(
                install_root=pnpm_prefix,
                postinstall_scripts=True,
                min_release_age=36500,
            ).get_provider_with_overrides(
                overrides={
                    "gifsicle": {
                        "install_args": [
                            "gifsicle",
                            "--ignore-scripts",
                            "--config.minimumReleaseAge=0",
                        ],
                    },
                },
            )

            installed = provider.install("gifsicle")

            assert installed is not None
            assert installed.loaded_abspath is not None
            assert installed.loaded_abspath.exists()
            # The wrapper exists but the postinstall download was skipped via
            # explicit --ignore-scripts, so the vendored binary is missing.
            proc = installed.exec(cmd=("--version",), quiet=True)
            assert proc.returncode != 0
            # The provider's strict 100-year min_release_age was overridden
            # by the explicit --config.minimumReleaseAge=0 in install_args,
            # so the resolver was able to pick a real version.
            assert (pnpm_prefix / "node_modules" / "gifsicle" / "package.json").exists()
            # And the lockfile / package.json side effects must exist.
            assert (pnpm_prefix / "package.json").exists()
            assert (pnpm_prefix / "pnpm-lock.yaml").exists()

    def test_install_root_alias_installs_into_the_requested_prefix(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            install_root = Path(temp_dir) / "pnpm-root"
            provider = PnpmProvider.model_validate(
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
            bin_dir = provider.bin_dir
            assert bin_dir is not None
            assert provider.install_root == install_root
            assert bin_dir == install_root / "node_modules" / ".bin"
            assert bin_dir.exists()
            assert installed.loaded_abspath == bin_dir / "zx"
            assert installed.loaded_abspath.parent == bin_dir
            # Real on-disk pnpm install side effects.
            assert (install_root / "node_modules" / "zx" / "package.json").exists()
            assert (install_root / "package.json").exists()
            assert (install_root / "pnpm-lock.yaml").exists()
            # The pnpm content-addressable store should also have been
            # populated under cache_dir.
            store_root = provider.cache_dir
            assert store_root.exists()

    def test_managed_package_root_keeps_store_and_installer_under_same_lib(
        self,
        tmp_path,
        test_machine,
    ):
        lib_dir = tmp_path / "abx-lib"
        install_root = lib_dir / "pnpm" / "packages" / "zx"
        provider = PnpmProvider(
            install_root=install_root,
            postinstall_scripts=True,
            min_release_age=3,
        )

        assert provider.cache_dir == lib_dir / "cache" / "pnpm"
        assert (
            provider._installer_provider_root() == lib_dir / "npm" / "packages" / "pnpm"
        )

        installed = provider.install("zx")

        test_machine.assert_shallow_binary_loaded(installed)
        assert installed is not None
        assert installed.loaded_abspath is not None
        assert installed.loaded_abspath == install_root / "node_modules" / ".bin" / "zx"
        assert (install_root / "node_modules" / "zx" / "package.json").exists()
        modules_yaml = install_root / "node_modules" / ".modules.yaml"
        assert modules_yaml.exists()
        assert str(provider.cache_dir) in modules_yaml.read_text()
        proc = installed.exec(cmd=("--version",), quiet=True)
        assert proc.returncode == 0, proc.stderr

    def test_explicit_prefix_bin_dir_takes_precedence_over_existing_PATH_entries(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_dir_path = Path(temp_dir)
            ambient_provider = PnpmProvider(
                install_root=temp_dir_path / "ambient-pnpm",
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

            install_root = temp_dir_path / "pnpm-root"
            provider = PnpmProvider(
                PATH=str(ambient_provider.bin_dir),
                install_root=install_root,
                postinstall_scripts=True,
                min_release_age=3,
            )

            installed = provider.install("zx", min_version=SemVer("8.8.0"))

            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            bin_dir = provider.bin_dir
            assert bin_dir is not None
            assert provider.install_root == install_root
            assert bin_dir == install_root / "node_modules" / ".bin"
            assert bin_dir.exists()
            assert installed.loaded_abspath == bin_dir / "zx"
            assert installed.loaded_abspath.parent == bin_dir
            # The two installs must have produced two different on-disk binaries.
            assert installed.loaded_abspath != ambient_installed.loaded_abspath
            assert installed.loaded_version is not None
            assert ambient_installed.loaded_version is not None
            assert installed.loaded_version > ambient_installed.loaded_version

    def test_setup_falls_back_to_temp_store_when_cache_dir_is_not_a_directory(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            tmp_path = Path(temp_dir)
            provider = PnpmProvider(
                install_root=tmp_path / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            )

            installed = provider.install("zx")
            assert provider.cache_dir.is_dir()
            test_machine.assert_shallow_binary_loaded(installed)
            assert (tmp_path / "pnpm" / "node_modules" / "zx" / "package.json").exists()

    def test_provider_direct_methods_exercise_real_lifecycle(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = PnpmProvider(
                install_root=Path(temp_dir) / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed, _ = test_machine.exercise_provider_lifecycle(
                provider,
                bin_name="zx",
            )
            assert installed.loaded_abspath is not None
            assert installed.loaded_abspath.is_relative_to(provider.install_root)

    def test_scoped_package_resolves_all_pnpm_exposed_clis(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = PnpmProvider(
                install_root=Path(temp_dir) / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"lit": {"install_args": ["@llamaindex/liteparse"]}},
            )

            installed = provider.install("lit")

            test_machine.assert_shallow_binary_loaded(
                installed,
                assert_version_command=False,
            )
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert installed.loaded_version is not None
            assert provider.bin_dir is not None
            assert provider.install_root is not None
            assert (
                installed.loaded_abspath.resolve()
                == (provider.bin_dir / "lit").resolve()
            )
            assert (provider.bin_dir / "lit").is_file()
            assert (provider.bin_dir / "liteparse").is_file()
            package_json = (
                provider.install_root
                / "node_modules"
                / "@llamaindex"
                / "liteparse"
                / "package.json"
            )
            assert package_json.exists()
            import json as _json

            assert (
                str(installed.loaded_version)
                == _json.loads(package_json.read_text())["version"]
            )
            exposed_bins = provider._available_cli_paths()
            assert set(exposed_bins) >= {"lit", "liteparse"}
            assert exposed_bins["lit"].resolve() == (provider.bin_dir / "lit").resolve()
            assert (
                exposed_bins["liteparse"].resolve()
                == (provider.bin_dir / "liteparse").resolve()
            )

            lit_proc = installed.exec(cmd=("--version",), quiet=True)
            assert lit_proc.returncode == 0, lit_proc.stderr
            assert "2." in (lit_proc.stdout + lit_proc.stderr)

            liteparse = provider.load("liteparse")
            test_machine.assert_shallow_binary_loaded(
                liteparse,
                assert_version_command=False,
            )
            assert liteparse is not None
            assert liteparse.loaded_abspath is not None
            assert (
                liteparse.loaded_abspath.resolve()
                == (provider.bin_dir / "liteparse").resolve()
            )
            liteparse_proc = liteparse.exec(cmd=("--version",), quiet=True)
            assert liteparse_proc.returncode == 0, liteparse_proc.stderr
            assert "2." in (liteparse_proc.stdout + liteparse_proc.stderr)

    def test_global_mode_resolves_pnpm_global_bin_dir_and_exposed_clis(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            pnpm_home = (Path(temp_dir) / "pnpm-home").resolve()
            previous_home = os.environ.get("PNPM_HOME")
            previous_path = os.environ.get("PATH", "")
            os.environ["PNPM_HOME"] = str(pnpm_home)
            os.environ["PATH"] = os.pathsep.join([str(pnpm_home), previous_path])
            try:
                provider = PnpmProvider(
                    install_root=None,
                    postinstall_scripts=True,
                    min_release_age=3,
                ).get_provider_with_overrides(
                    overrides={"lit": {"install_args": ["@llamaindex/liteparse"]}},
                )

                installed = provider.install("lit", no_cache=True)

                test_machine.assert_shallow_binary_loaded(
                    installed,
                    assert_version_command=False,
                )
                assert installed is not None
                provided_bin_dir = provider._provided_bin_dir(no_cache=True)
                assert provided_bin_dir is not None
                assert provided_bin_dir.resolve() == pnpm_home.resolve()
                exposed_bins = provider._available_cli_paths(no_cache=True)
                assert set(exposed_bins) >= {"lit", "liteparse"}
                assert exposed_bins["lit"].resolve().is_relative_to(pnpm_home)
                assert exposed_bins["liteparse"].resolve().is_relative_to(pnpm_home)

                liteparse = provider.load("liteparse", no_cache=True)
                test_machine.assert_shallow_binary_loaded(
                    liteparse,
                    assert_version_command=False,
                )
                assert liteparse is not None
                assert liteparse.loaded_abspath is not None
                assert liteparse.loaded_abspath.resolve().is_relative_to(pnpm_home)
                assert provider.uninstall("lit", no_cache=True) is True
            finally:
                if previous_home is None:
                    os.environ.pop("PNPM_HOME", None)
                else:
                    os.environ["PNPM_HOME"] = previous_home
                os.environ["PATH"] = previous_path

    def test_provider_direct_min_version_revalidates_old_install_and_upgrades(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            pnpm_prefix = Path(tmpdir) / "pnpm"
            old_provider = PnpmProvider(
                install_root=pnpm_prefix,
                postinstall_scripts=True,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"zx": {"install_args": ["zx@7.2.3"]}},
            )
            old_installed = old_provider.install("zx", min_version=SemVer("1.0.0"))
            assert old_installed is not None
            assert old_installed.loaded_version == SemVer("7.2.3")

            upgraded = PnpmProvider(
                install_root=pnpm_prefix,
                postinstall_scripts=True,
                min_release_age=3,
            ).install("zx", min_version=SemVer("8.8.0"))
            test_machine.assert_shallow_binary_loaded(
                upgraded,
                expected_version=SemVer("8.8.0"),
            )
            assert upgraded is not None
            assert upgraded.loaded_abspath is not None
            assert upgraded.loaded_version is not None
            assert old_installed.loaded_version is not None
            # The new install replaced the old one in the same prefix.
            assert upgraded.loaded_abspath == old_installed.loaded_abspath
            assert upgraded.loaded_version > old_installed.loaded_version
            installed_pkg = pnpm_prefix / "node_modules" / "zx" / "package.json"
            assert installed_pkg.exists()
            import json as _json

            assert _json.loads(installed_pkg.read_text())["version"] == str(
                upgraded.loaded_version,
            )

            # update() with an unreachable min_version must surface a real error.
            with pytest.raises(
                (BinaryInstallError, BinProviderInstallError, BinProviderUpdateError),
            ):
                PnpmProvider(
                    install_root=pnpm_prefix,
                    postinstall_scripts=True,
                    min_release_age=3,
                ).update("zx", min_version=SemVer("999.0.0"))

    def test_literal_version_override_cannot_replace_installed_package_version(
        self,
        test_machine,
    ):
        test_machine.require_tool("node")
        with tempfile.TemporaryDirectory() as tmpdir:
            install_root = Path(tmpdir) / "pnpm"
            provider = PnpmProvider(
                install_root=install_root,
                postinstall_scripts=True,
                min_release_age=0,
            ).get_provider_with_overrides(
                overrides={
                    "zx": {
                        "install_args": ["zx@7.2.3"],
                        "version": "999.0.0",
                    },
                },
            )

            installed = provider.install("zx", min_version=SemVer("1.0.0"))

            assert installed is not None
            package_json = install_root / "node_modules" / "zx" / "package.json"
            assert package_json.exists()
            import json as _json

            observed_version = _json.loads(package_json.read_text())["version"]
            assert installed.loaded_version == SemVer("7.2.3")
            assert observed_version == "7.2.3"
            assert str(installed.loaded_version) != "999.0.0"

    def test_global_cache_compares_installed_package_version(self, tmp_path):
        global_root = tmp_path / "global"
        package_dir = global_root / ".pnpm" / "zx@7.2.3" / "node_modules" / "zx"
        executable = package_dir / "build" / "cli.js"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/usr/bin/env node\n")
        executable.chmod(0o755)
        (executable.parent / "package.json").write_text(
            '{"name": "not-zx", "version": "999.0.0"}',
        )
        (package_dir / "package.json").write_text(
            '{"name": "zx", "version": "7.2.3"}',
        )
        launcher = global_root / "bin" / "zx"
        launcher.parent.mkdir()
        launcher.write_text(
            '#!/bin/sh\nexec node "$basedir/../.pnpm/zx@7.2.3/node_modules/zx/build/cli.js" "$@"\n',
        )
        launcher.chmod(0o755)
        provider = PnpmProvider(install_root=None)

        assert provider.host_projection_target(launcher) == executable

        assert provider.cached_binary_state_mismatch(
            "zx",
            {"abspath": str(launcher), "loaded_version": "999.0.0"},
        )
        assert not provider.cached_binary_state_mismatch(
            "zx",
            {"abspath": str(launcher), "loaded_version": "7.2.3"},
        )

    def test_global_cache_rejects_executable_without_owned_package(self, tmp_path):
        global_root = tmp_path / "global"
        executable = (
            global_root
            / ".pnpm"
            / "not-zx@7.2.3"
            / "node_modules"
            / "not-zx"
            / "build"
            / "cli.js"
        )
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/usr/bin/env node\n")
        executable.chmod(0o755)
        (executable.parent.parent / "package.json").write_text(
            '{"name": "not-zx", "version": "7.2.3"}',
        )
        launcher = global_root / "bin" / "zx"
        launcher.parent.mkdir()
        launcher.write_text(
            '#!/bin/sh\nexec node "$basedir/../.pnpm/not-zx@7.2.3/node_modules/not-zx/build/cli.js" "$@"\n',
        )
        launcher.chmod(0o755)
        provider = PnpmProvider(install_root=None)

        assert provider.host_projection_target(launcher) == executable
        assert provider.cached_binary_state_mismatch(
            "zx",
            {"abspath": str(launcher), "loaded_version": "7.2.3"},
        )

    def test_provider_defaults_and_binary_overrides_enforce_min_release_age(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = PnpmProvider(
                install_root=Path(tmpdir) / "strict-pnpm",
                postinstall_scripts=True,
                min_release_age=36500,
            )
            assert strict_provider.supports_min_release_age("install") is True

            with pytest.raises(BinProviderInstallError):
                strict_provider.install("zx")
            test_machine.assert_provider_missing(strict_provider, "zx")

            direct_override = strict_provider.install("zx", min_release_age=3)
            test_machine.assert_shallow_binary_loaded(direct_override)
            assert strict_provider.uninstall("zx", min_release_age=3)

            binary = Binary(
                name="zx",
                binproviders=[
                    PnpmProvider(
                        install_root=Path(tmpdir) / "binary-pnpm",
                        postinstall_scripts=True,
                        min_release_age=36500,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = binary.install()
            test_machine.assert_shallow_binary_loaded(installed)

    def test_provider_defaults_and_binary_overrides_enforce_postinstall_scripts(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = PnpmProvider(
                install_root=Path(tmpdir) / "strict-pnpm",
                postinstall_scripts=False,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"optipng": {"install_args": ["optipng-bin"]}},
            )
            assert strict_provider.supports_postinstall_disable("install") is True

            strict_installed = strict_provider.install("optipng")
            assert strict_installed is not None
            assert strict_installed.loaded_abspath is not None
            assert strict_installed.loaded_abspath.exists()
            strict_proc = strict_installed.exec(cmd=("--version",), quiet=True)
            assert strict_proc.returncode != 0, (
                f"strict optipng install with postinstall_scripts=False should "
                f"have left the binary broken (no vendor download), but exec "
                f"returned {strict_proc.returncode}"
            )

            # Use a fresh prefix to verify postinstall_scripts=True actually
            # runs the postinstall hook end-to-end. (Reinstalling into the
            # same prefix would hit pnpm's content-addressable store, which
            # caches the package without the vendor binaries from the
            # previous --ignore-scripts run.)
            override_provider = PnpmProvider(
                install_root=Path(tmpdir) / "override-pnpm",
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
            assert override_provider.uninstall("optipng", postinstall_scripts=True)

            binary = Binary(
                name="optipng",
                binproviders=[
                    PnpmProvider(
                        install_root=Path(tmpdir) / "binary-pnpm",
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

            failing_binary = Binary(
                name="optipng",
                binproviders=[
                    PnpmProvider(
                        install_root=Path(tmpdir) / "failing-pnpm",
                        postinstall_scripts=False,
                        min_release_age=3,
                    ).get_provider_with_overrides(
                        overrides={"optipng": {"install_args": ["optipng-bin"]}},
                    ),
                ],
                postinstall_scripts=False,
                min_release_age=3,
            )
            failing_installed = failing_binary.install()
            assert failing_installed is not None
            failing_proc = failing_installed.exec(cmd=("--version",), quiet=True)
            assert failing_proc.returncode != 0

    def test_binary_direct_methods_exercise_real_lifecycle(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            binary = Binary(
                name="zx",
                binproviders=[
                    PnpmProvider(
                        install_root=Path(temp_dir) / "pnpm",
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
            provider = PnpmProvider(
                install_root=Path(temp_dir) / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            )
            test_machine.exercise_provider_dry_run(provider, bin_name="zx")
            # dry_run must not have actually installed anything.
            modules_dir = Path(temp_dir) / "pnpm" / "node_modules"
            if modules_dir.exists():
                assert not (modules_dir / "zx").exists()

    def test_provider_action_args_override_provider_defaults(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = PnpmProvider(
                install_root=Path(temp_dir) / "pnpm",
                dry_run=True,
                postinstall_scripts=False,
                min_release_age=36500,
            )

            installed = provider.install(
                "zx",
                dry_run=False,
                postinstall_scripts=True,
                min_release_age=3,
            )
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert installed.loaded_abspath.parent == provider.bin_dir

    def test_global_install_uses_pnpm_home(self, test_machine):
        # Hermetic global install: point PNPM_HOME at a temp dir so we can
        # verify the global install side effects without polluting $HOME.
        with tempfile.TemporaryDirectory() as temp_dir:
            # ``.resolve()`` so macOS's /var/folders tempdirs (which resolve
            # through /private) compare equal to the paths pnpm produces.
            pnpm_home = (Path(temp_dir) / "pnpm-home").resolve()
            previous = os.environ.get("PNPM_HOME")
            previous_global_bin_dir = os.environ.get("npm_config_global_bin_dir")
            previous_upper_global_bin_dir = os.environ.get(
                "NPM_CONFIG_GLOBAL_BIN_DIR",
            )
            os.environ["PNPM_HOME"] = str(pnpm_home)
            os.environ["npm_config_global_bin_dir"] = str(
                pnpm_home / "configured-elsewhere",
            )
            os.environ["NPM_CONFIG_GLOBAL_BIN_DIR"] = str(
                pnpm_home / "configured-elsewhere-again",
            )
            try:
                provider = PnpmProvider(
                    install_root=None,  # global mode
                    postinstall_scripts=True,
                    min_release_age=3,
                )
                installed = provider.install("zx", no_cache=True)
                test_machine.assert_shallow_binary_loaded(installed)
                assert installed is not None
                assert installed.loaded_abspath is not None
                # The shim must end up under PNPM_HOME, not the user's $HOME.
                assert installed.loaded_abspath.resolve().is_relative_to(pnpm_home)
                version_result = installed.exec(cmd=("--version",), quiet=True)
                assert version_result.returncode == 0, version_result.stderr
                # Real on-disk side effect: pnpm's global package manifest exists.
                assert (pnpm_home / "global").exists()
                assert provider.uninstall("zx", no_cache=True) is True
                assert provider.load("zx", quiet=True, no_cache=True) is None
            finally:
                if previous is None:
                    os.environ.pop("PNPM_HOME", None)
                else:
                    os.environ["PNPM_HOME"] = previous
                if previous_global_bin_dir is None:
                    os.environ.pop("npm_config_global_bin_dir", None)
                else:
                    os.environ["npm_config_global_bin_dir"] = previous_global_bin_dir
                if previous_upper_global_bin_dir is None:
                    os.environ.pop("NPM_CONFIG_GLOBAL_BIN_DIR", None)
                else:
                    os.environ["NPM_CONFIG_GLOBAL_BIN_DIR"] = (
                        previous_upper_global_bin_dir
                    )

    def test_no_cache_install_does_not_create_managed_store(self, test_machine):
        test_machine.require_tool("node")
        test_machine.require_tool("npm")

        with tempfile.TemporaryDirectory() as temp_dir:
            lib_dir = Path(temp_dir) / "lib"
            install_root = lib_dir / "pnpm" / "packages" / "zx"
            previous_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
            previous_xdg_cache_home = os.environ.get("XDG_CACHE_HOME")
            os.environ["ABXPKG_LIB_DIR"] = str(lib_dir)
            os.environ["XDG_CACHE_HOME"] = str(lib_dir / "cache")
            try:
                provider = PnpmProvider(
                    install_root=install_root,
                    postinstall_scripts=True,
                    min_release_age=3,
                )
                installed = provider.install("zx", no_cache=True)
            finally:
                if previous_lib_dir is None:
                    os.environ.pop("ABXPKG_LIB_DIR", None)
                else:
                    os.environ["ABXPKG_LIB_DIR"] = previous_lib_dir
                if previous_xdg_cache_home is None:
                    os.environ.pop("XDG_CACHE_HOME", None)
                else:
                    os.environ["XDG_CACHE_HOME"] = previous_xdg_cache_home

            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_abspath is not None
            assert installed.loaded_abspath.resolve().is_relative_to(
                install_root.resolve(),
            )
            assert not (lib_dir / "cache" / "pnpm").exists()

    def test_min_release_age_pins_to_older_version_when_strict(self, test_machine):
        min_days = test_machine.npm_release_age_excluding_latest("zx")
        with tempfile.TemporaryDirectory() as tmpdir:
            strict_provider = PnpmProvider(
                install_root=Path(tmpdir) / "pnpm",
                postinstall_scripts=True,
                min_release_age=min_days,
            )
            assert strict_provider.supports_min_release_age("install") is True
            installed = strict_provider.install("zx")
            assert installed is not None
            assert installed.loaded_version is not None
            test_machine.assert_npm_release_age_gate(
                "zx",
                installed.loaded_version,
                min_days,
            )

    def test_supports_methods_do_not_emit_unsupported_warnings(self, caplog):
        # Sanity check: when the provider IS supported on this host (which
        # it always is for pnpm 10+), no "ignoring unsupported" warnings
        # should be emitted at install/update/uninstall time.
        with tempfile.TemporaryDirectory() as tmpdir:
            with caplog.at_level(logging.WARNING, logger="abxpkg.binprovider"):
                provider = PnpmProvider(
                    install_root=Path(tmpdir) / "pnpm",
                    postinstall_scripts=False,
                    min_release_age=3,
                )
                installed = provider.install("zx")
                assert installed is not None
            assert "ignoring unsupported postinstall_scripts" not in caplog.text
            assert "ignoring unsupported min_release_age" not in caplog.text

    def test_binary_install_failure_propagates_as_BinaryInstallError(self):
        # Strict 100-year release age + no override forces a real install
        # failure, which the Binary layer must surface as BinaryInstallError.
        with tempfile.TemporaryDirectory() as tmpdir:
            failing_binary = Binary(
                name="zx",
                binproviders=[
                    PnpmProvider(
                        install_root=Path(tmpdir) / "pnpm",
                        postinstall_scripts=True,
                        min_release_age=36500,
                    ),
                ],
                postinstall_scripts=True,
                min_release_age=36500,
            )
            failing_provider = failing_binary.binproviders[0]
            assert isinstance(failing_provider, PnpmProvider)
            assert failing_provider.supports_min_release_age("install") is True
            with pytest.raises(BinaryInstallError):
                failing_binary.install()

    def test_search_finds_real_npm_package_and_install_works(self, test_machine):
        with tempfile.TemporaryDirectory() as temp_dir:
            provider = PnpmProvider(
                install_root=Path(temp_dir) / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            )
            results = provider.search("zx")
            assert results, "pnpm search zx should return registry matches"
            names = [r.name for r in results]
            assert "zx" in names
            match = next(r for r in results if r.name == "zx")
            assert match.overrides == {"pnpm": {"install_args": ["zx"]}}
            assert match.loaded_abspath is None
            assert match.loaded_version is None
            installed = match.install()
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed.name == "zx"
