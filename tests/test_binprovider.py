# ci-runner: hosted
# The runtime PATH test installs Chromium through Playwright, which needs
# the same working download route as test_playwrightprovider.py.
import cProfile
import os
import json
import pty
import subprocess
import tempfile
import threading
import signal
import shutil
import time
from pathlib import Path
import sys

import pytest

from abxpkg import (
    BinName,
    BinProvider,
    BinProviderName,
    BunProvider,
    DenoProvider,
    EnvProvider,
    GemProvider,
    GoGetProvider,
    NpmProvider,
    PipProvider,
    PnpmProvider,
    PlaywrightProvider,
    PuppeteerProvider,
    SemVer,
    UvProvider,
    YarnProvider,
)
from abxpkg.binprovider import ShallowBinary
from abxpkg.logging import format_subprocess_output


class TestBinProvider:
    @pytest.mark.parametrize(
        "handler_type",
        ["Abspath", "Version", "InstallArgs", "Install", "Action", "DocsUrl"],
    )
    def test_string_handler_overrides_need_no_method_name_validation(
        self,
        handler_type,
    ):
        from pydantic import ConfigDict, TypeAdapter, ValidationError
        from abxpkg import binprovider

        adapter = TypeAdapter(
            getattr(binprovider, f"{handler_type}HandlerValue"),
            config=ConfigDict(arbitrary_types_allowed=True),
        )
        profiler = cProfile.Profile()
        for value in ("self.default_install_handler", "yt-dlp", ""):
            assert profiler.runcall(adapter.validate_python, value) == value
        # These handlers accept literal strings as well as method references.
        # Testing each string as a method first cannot reject any extra input.
        assert not any(
            getattr(entry.code, "co_name", None) == "is_name_of_method_on_self"
            for entry in profiler.getstats()
        )
        with pytest.raises(ValidationError):
            adapter.validate_python({"invalid": "handler"})

    def test_missing_cached_binary_does_not_resolve_install_args(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path / "env")
        assert provider.load("python") is not None
        profiler = cProfile.Profile()
        assert profiler.runcall(provider.load_cached_binary_by_name, "yt-dlp") is None
        # Cache misses must not resolve package names or invoke handler code.
        # Those inputs matter only when there is a matching record to validate.
        assert not any(
            getattr(entry.code, "co_name", None) == "_cache_context"
            for entry in profiler.getstats()
        )

    @pytest.mark.parametrize(
        "provider_class, package",
        [
            (NpmProvider, "typescript"),
            (PnpmProvider, "typescript"),
            (YarnProvider, "typescript"),
            (BunProvider, "typescript"),
            (DenoProvider, "typescript"),
            (PlaywrightProvider, "chromium"),
            (PuppeteerProvider, "chromium"),
        ],
    )
    def test_install_args_reuse_schema_without_caching_values(
        self,
        tmp_path,
        provider_class,
        package,
    ):
        provider = provider_class(install_root=tmp_path / "packages")
        expected = provider.get_install_args(package, no_cache=True)
        assert expected
        profiler = cProfile.Profile()
        assert (
            profiler.runcall(provider.get_install_args, package, no_cache=True)
            == expected
        )
        assert not any(
            getattr(entry.code, "co_name", None) == "__init__"
            and getattr(entry.code, "co_filename", "").endswith(
                "/pydantic/type_adapter.py",
            )
            for entry in profiler.getstats()
        )
        # A compiled schema must still reject a new invalid value.
        with pytest.raises(ValueError):
            provider.default_install_args_handler("")

    def test_path_validation_reuses_schema_but_rechecks_files(self, tmp_path):
        from abxpkg.base_types import bin_abspath, bin_abspaths

        executable = tmp_path / "true"
        source = shutil.which("true")
        assert source is not None
        shutil.copy(source, executable)

        def resolve():
            assert bin_abspath(executable) == executable
            assert bin_abspaths(executable) == [executable]
            assert bin_abspath(executable, PATH="") == executable
            assert bin_abspaths(executable, PATH="") == [executable]
            assert bin_abspath("true", PATH="") is None
            assert bin_abspaths("true", PATH="") == []

        resolve()
        profiler = cProfile.Profile()
        profiler.runcall(resolve)
        assert not any(
            getattr(entry.code, "co_name", None) == "__init__"
            and getattr(entry.code, "co_filename", "").endswith(
                "/pydantic/type_adapter.py",
            )
            for entry in profiler.getstats()
        )
        executable.unlink()
        assert bin_abspath(executable) is None
        assert bin_abspaths(executable) == []

    @pytest.mark.parametrize("provider_class", [PlaywrightProvider, PuppeteerProvider])
    def test_browser_provider_rejects_unrelated_package_before_setup(
        self,
        tmp_path,
        provider_class,
    ):
        provider = provider_class(install_root=tmp_path / "browsers")
        with pytest.raises(ValueError, match="yt-dlp"):
            provider.get_install_args("yt-dlp")
        profiler = cProfile.Profile()
        for quiet in (False, True):
            with pytest.raises(ValueError, match="yt-dlp"):
                profiler.runcall(provider.install, "yt-dlp", quiet=quiet)
        assert not any(
            getattr(entry.code, "co_name", None) == "_run_exec"
            for entry in profiler.getstats()
        )
        assert not (tmp_path / "browsers" / "node_modules").exists()
        assert not (tmp_path / "browsers" / "cache").exists()
        assert not (tmp_path / "browsers" / "pnpm").exists()
        aliased = provider.get_provider_with_overrides(
            overrides={"browser": {"install_args": ["chromium"]}},
        )
        assert list(aliased.get_install_args("browser")) == ["chromium"]

    @pytest.mark.parametrize(
        "provider_class",
        [NpmProvider, PipProvider, YarnProvider, PuppeteerProvider],
    )
    def test_missing_managed_package_lookup_needs_no_subprocess(
        self,
        tmp_path,
        provider_class,
    ):
        provider = provider_class(install_root=tmp_path / "packages")
        profiler = cProfile.Profile()
        result = profiler.runcall(provider.load, "yt-dlp", no_cache=True)
        assert result is None
        subprocess_calls = [
            entry
            for entry in profiler.getstats()
            if getattr(entry.code, "co_name", None) == "_run_exec"
        ]
        assert not subprocess_calls

    def test_writable_cache_keeps_private_permissions(self, tmp_path):
        cache = tmp_path / "cache"
        cache.mkdir(mode=0o700)
        provider = EnvProvider(euid=os.geteuid())
        assert provider._ensure_writable_cache_dir(cache)
        assert cache.stat().st_mode & 0o777 == 0o700

    def test_exec_preserves_caller_home_without_changing_identity(self, tmp_path):
        import pwd

        identity = pwd.getpwuid(os.geteuid())
        result = EnvProvider(euid=identity.pw_uid).exec(
            "/usr/bin/env",
            env={
                **os.environ,
                "HOME": str(tmp_path),
                "USER": "caller",
                "LOGNAME": "caller",
            },
            quiet=True,
        )

        assert result.returncode == 0, result.stderr
        assert f"HOME={tmp_path}" in result.stdout.splitlines()
        assert f"USER={identity.pw_name}" in result.stdout.splitlines()
        assert f"LOGNAME={identity.pw_name}" in result.stdout.splitlines()

    def test_exec_home_rejects_a_home_from_before_elevation(
        self,
        tmp_path,
        monkeypatch,
    ):
        from abxpkg.config import _exec_home

        for getter in ("getuid", "geteuid", "getgid", "getegid"):
            monkeypatch.setattr(os, getter, lambda: 0)
        home = str(tmp_path)
        monkeypatch.setenv("SUDO_UID", "65534")

        assert _exec_home("/root", 0, 0, {"HOME": home}) == "/root"
        assert _exec_home("/root", 0, 0, {"HOME": home, "SUDO_UID": ""}) == "/root"

        monkeypatch.delenv("SUDO_UID")
        assert _exec_home("/root", 0, 0, {"HOME": home, "SUDO_UID": "65534"}) == "/root"
        assert _exec_home("/root", 0, 0, {"HOME": home}) == home

    def test_exec_preserves_package_transport_environment(self, tmp_path):
        can_sudo = (
            os.geteuid() != 0
            and shutil.which("sudo") is not None
            and subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        provider = EnvProvider(euid=0 if can_sudo else os.geteuid())
        apt_config = tmp_path / "apt.conf"
        apt_config.write_text(
            'Acquire::https::CAInfo "/etc/ssl/certs/ca-certificates.crt";\n',
        )
        transport_env = {
            "http_proxy": "http://127.0.0.1:3128",
            "https_proxy": "http://127.0.0.1:3128",
            "HTTP_PROXY": "http://127.0.0.1:3128",
            "HTTPS_PROXY": "http://127.0.0.1:3128",
            "all_proxy": "http://127.0.0.1:3128",
            "ALL_PROXY": "http://127.0.0.1:3128",
            "no_proxy": "localhost,127.0.0.1",
            "NO_PROXY": "localhost,127.0.0.1",
            "APT_CONFIG": str(apt_config),
            "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt",
            "SSL_CERT_DIR": "/etc/ssl/certs",
            "CURL_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
            "REQUESTS_CA_BUNDLE": "/etc/ssl/certs/ca-certificates.crt",
            "NODE_EXTRA_CA_CERTS": "/etc/ssl/certs/ca-certificates.crt",
            "NODE_USE_ENV_PROXY": "1",
            "GIT_SSL_CAINFO": "/etc/ssl/certs/ca-certificates.crt",
            "CARGO_HTTP_CAINFO": "/etc/ssl/certs/ca-certificates.crt",
            "PIP_CERT": "/etc/ssl/certs/ca-certificates.crt",
            "HOMEBREW_CURLRC": str(tmp_path / "brew.curlrc"),
            "WGETRC": str(tmp_path / "wgetrc"),
        }
        result = provider.exec(
            "/usr/bin/env",
            env={**os.environ, **transport_env},
            quiet=True,
        )
        assert result.returncode == 0, result.stderr
        actual = dict(
            line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
        )
        assert {name: actual.get(name) for name in transport_env} == transport_env
        uid = provider.exec("/usr/bin/id", cmd=["-u"], quiet=True)
        assert uid.returncode == 0 and int(uid.stdout.strip()) == provider.EUID

    @pytest.mark.parametrize(
        ("provider_class", "artifact_name", "install_arg", "package_name"),
        (
            (UvProvider, "sonic", "sonic-client>=1.0", "sonic-client"),
            (PipProvider, "sonic", "sonic-client>=1.0", "sonic-client"),
            (NpmProvider, "babel", "@babel/core@^7", "@babel/core"),
            (PnpmProvider, "babel", "@babel/core@^7", "@babel/core"),
            (YarnProvider, "babel", "@babel/core@^7", "@babel/core"),
            (BunProvider, "babel", "@babel/core@^7", "@babel/core"),
            (GemProvider, "http", "net-http", "net-http"),
            (
                GoGetProvider,
                "shfmt",
                "mvdan.cc/sh/v3/cmd/shfmt@latest",
                "mvdan.cc/sh/v3/cmd/shfmt",
            ),
        ),
    )
    def test_artifact_package_and_library_names_share_one_provider_contract(
        self,
        provider_class,
        artifact_name,
        install_arg,
        package_name,
    ):
        provider = provider_class(
            overrides={artifact_name: {"install_args": [install_arg]}},
        ).get_provider_with_overrides(
            overrides={artifact_name: {"install_args": [install_arg]}},
        )

        assert provider.get_package_names(artifact_name) == (package_name,)
        assert provider.get_library_names(artifact_name) == (artifact_name,)

    def test_explicit_package_and_library_names_override_install_arg_inference(self):
        provider = UvProvider().get_provider_with_overrides(
            overrides={
                "logical-name": {
                    "install_args": ["distribution-name>=1"],
                    "package_names": ["canonical-distribution"],
                    "library_names": ["first_import", "second.import"],
                },
            },
        )

        assert provider.get_package_names("logical-name") == ("canonical-distribution",)
        assert provider.get_library_names("logical-name") == (
            "first_import",
            "second.import",
        )

    def test_invalidate_cache_clears_every_in_process_context(self, tmp_path):
        provider = EnvProvider(install_root=tmp_path / "env")

        first = provider.get_install_args("python3")
        second = provider.get_install_args("python3", quiet=True)

        assert first == second
        assert provider._cache
        assert any(provider._cache.values())

        provider.invalidate_cache("python3")

        assert all(
            cache_key[0] != "python3"
            for method_cache in provider._cache.values()
            for cache_key in method_cache
        )

    @pytest.mark.parametrize("installation", [False, True])
    def test_mutation_lock_is_root_keyed_reentrant_and_setup_neutral(
        self,
        tmp_path,
        installation,
    ):
        install_root = tmp_path / "not-created"
        first = NpmProvider(install_root=install_root)
        second = PnpmProvider(install_root=install_root)
        disjoint = NpmProvider(install_root=tmp_path / "other-root")

        first_lock_path = first.mutation_lock_path(installation=installation)
        assert first_lock_path is not None
        assert first_lock_path == second.mutation_lock_path(installation=installation)
        assert first_lock_path != disjoint.mutation_lock_path(installation=installation)
        assert first_lock_path.parent == Path("/tmp/abxpkg-mutation-locks")
        assert first_lock_path != first.mutation_lock_path(
            installation=not installation,
        )
        assert not install_root.exists()

        with first.mutation_lock(installation=installation) as outer_contended:
            with second.mutation_lock(installation=installation) as inner_contended:
                assert outer_contended is False
                assert inner_contended is False

        assert not install_root.exists()

    @pytest.mark.parametrize("installation", [False, True])
    def test_mutation_lock_serializes_same_root_across_instances_and_threads(
        self,
        tmp_path,
        installation,
    ):
        install_root = tmp_path / "shared-root"
        first = NpmProvider(install_root=install_root)
        second = NpmProvider(install_root=install_root)
        first_acquired = threading.Event()
        release_first = threading.Event()
        second_acquired = threading.Event()
        contention: list[bool] = []

        def hold_first_lock() -> None:
            with first.mutation_lock(installation=installation):
                first_acquired.set()
                release_first.wait()

        def wait_for_same_lock() -> None:
            first_acquired.wait()
            with second.mutation_lock(installation=installation) as contended:
                contention.append(contended)
                second_acquired.set()

        first_thread = threading.Thread(target=hold_first_lock)
        second_thread = threading.Thread(target=wait_for_same_lock)
        first_thread.start()
        second_thread.start()
        assert first_acquired.wait(5)
        assert not second_acquired.wait(0.1)
        release_first.set()
        first_thread.join(5)
        second_thread.join(5)

        assert not first_thread.is_alive()
        assert not second_thread.is_alive()
        assert second_acquired.is_set()
        assert contention == [True]

    def test_mutation_lock_file_can_be_reused_by_a_second_process(self):
        install_root = Path("/tmp") / f"abxpkg-cross-user-lock-{os.getpid()}"
        provider = NpmProvider(install_root=install_root)
        lock_path = provider.mutation_lock_path()
        assert lock_path is not None
        root_command = (
            "import sys\n"
            "from pathlib import Path\n"
            "from abxpkg import NpmProvider\n"
            "with NpmProvider(install_root=Path(sys.argv[1])).mutation_lock():\n"
            "    pass\n"
        )

        cleanup = ["rm", "-f", str(lock_path)]
        can_sudo = (
            os.geteuid() != 0
            and subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True,
            ).returncode
            == 0
        )
        expected_owner = os.geteuid()
        if can_sudo:
            root_command_args = [
                "sudo",
                "-n",
                sys.executable,
                "-c",
                root_command,
                str(install_root),
            ]
            user_command_args = [sys.executable, "-c", root_command, str(install_root)]
            cleanup = ["sudo", "-n", *cleanup]
            expected_owner = 0
        else:
            root_command_args = [sys.executable, "-c", root_command, str(install_root)]
            user_command_args = [sys.executable, "-c", root_command, str(install_root)]
            if os.geteuid() == 0:
                user_command_args = [
                    "sudo",
                    "-n",
                    "-u",
                    "nobody",
                    sys.executable,
                    "-c",
                    root_command,
                    str(install_root),
                ]

        subprocess.run(cleanup, check=True)

        try:
            root_result = subprocess.run(
                root_command_args,
                capture_output=True,
                text=True,
            )
            assert root_result.returncode == 0, root_result.stderr or root_result.stdout
            assert lock_path.stat().st_uid == expected_owner
            assert lock_path.stat().st_mode & 0o777 == 0o644

            user_result = subprocess.run(
                user_command_args,
                capture_output=True,
                text=True,
            )
            assert user_result.returncode == 0, user_result.stderr or user_result.stdout
        finally:
            subprocess.run(cleanup, check=True)

    def test_default_env_path_keeps_ambient_and_standard_package_dirs(
        self,
        tmp_path,
    ):
        ambient_bin = tmp_path / "ambient-bin"
        ambient_bin.mkdir()
        env = {
            **os.environ,
            "PATH": str(ambient_bin),
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        }

        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "from abxpkg.binprovider import DEFAULT_ENV_PATH\n"
                    "from abxpkg.binprovider_ansible import AnsibleProvider\n"
                    "from abxpkg.binprovider_pyinfra import PyinfraProvider\n"
                    "paths = DEFAULT_ENV_PATH.split(':')\n"
                    f"assert {str(ambient_bin)!r} in paths\n"
                    "assert str(AnsibleProvider().PATH) == DEFAULT_ENV_PATH\n"
                    "assert str(PyinfraProvider().PATH) == DEFAULT_ENV_PATH\n"
                ),
            ],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

        assert proc.returncode == 0, proc.stderr

    @pytest.mark.parametrize(
        ("provider_cls", "installer_bin"),
        (
            (PipProvider, "pip"),
            (NpmProvider, "npm"),
            (PnpmProvider, "pnpm"),
            (UvProvider, "uv"),
            (YarnProvider, "yarn"),
        ),
    )
    def test_provider_init_is_lazy_until_setup(
        self,
        provider_cls,
        installer_bin,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            provider = provider_cls(
                install_root=Path(tmpdir) / "install-root",
                euid=None,
                postinstall_scripts=True,
                min_release_age=3,
            )

            assert provider.euid is None
            assert not (Path(tmpdir) / "install-root").exists()

            provider.setup(no_cache=True)

        assert provider.euid is not None

    @pytest.mark.parametrize(
        ("provider_cls", "installer_bin"),
        (
            (PipProvider, "pip"),
            (NpmProvider, "npm"),
            (PnpmProvider, "pnpm"),
            (UvProvider, "uv"),
            (YarnProvider, "yarn"),
        ),
    )
    def test_installer_binary_abspath_resolves_without_recursing(
        self,
        provider_cls,
        installer_bin,
    ):
        provider = provider_cls(postinstall_scripts=True, min_release_age=3)

        # Provision explicitly before checking discovery without installation.
        provider.INSTALLER_BINARY(install=True)
        abspath = provider.get_abspath(installer_bin, quiet=True, no_cache=True)
        installer = provider.INSTALLER_BINARY(no_cache=True)

        assert abspath is not None
        assert installer.loaded_abspath is not None
        assert installer.name == installer_bin
        assert installer.loaded_version is not None

    @pytest.mark.parametrize("provider_cls", [UvProvider, NpmProvider, PnpmProvider])
    def test_configured_installer_precedes_cache_and_path(self, tmp_path, provider_cls):
        from abxpkg.exceptions import BinProviderUnavailableError

        provider = provider_cls(install_root=tmp_path / "lib" / provider_cls.__name__)
        installer = str(provider.INSTALLER_BIN)
        key = f"{installer.upper()}_BINARY"
        original = os.environ.get(key)
        private = tmp_path / f"private-{installer}"
        try:
            os.environ.pop(key, None)
            host = provider.INSTALLER_BINARY(install=True).loaded_abspath
            assert host and host != private
            private.symlink_to(host)
            os.environ[key] = str(private)
            for no_cache in (False, True):
                loaded = provider.INSTALLER_BINARY(no_cache=no_cache)
                assert loaded.loaded_abspath == private
                assert loaded.name == installer
            private.unlink()
            with pytest.raises(BinProviderUnavailableError):
                provider.INSTALLER_BINARY()
        finally:
            if original is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = original

    def test_installer_binary_auto_installs_missing_dependency_into_configured_lib(
        self,
    ):
        class BlackInstallerProvider(BinProvider):
            name: BinProviderName = "black_bootstrap"
            INSTALLER_BIN: BinName = "black"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            old_providers = os.environ.get("ABXPKG_BINPROVIDERS")
            old_lib_dir = os.environ.get("ABXPKG_LIB_DIR")
            os.environ["ABXPKG_BINPROVIDERS"] = "pip"
            os.environ["ABXPKG_LIB_DIR"] = str(tmpdir_path / "abxlib")
            try:
                installer = BlackInstallerProvider(
                    postinstall_scripts=True,
                    min_release_age=3,
                ).INSTALLER_BINARY(no_cache=True, install=True)
            finally:
                if old_providers is None:
                    os.environ.pop("ABXPKG_BINPROVIDERS", None)
                else:
                    os.environ["ABXPKG_BINPROVIDERS"] = old_providers
                if old_lib_dir is None:
                    os.environ.pop("ABXPKG_LIB_DIR", None)
                else:
                    os.environ["ABXPKG_LIB_DIR"] = old_lib_dir

            assert installer.loaded_binprovider is not None
            assert installer.loaded_binprovider.name == "pip"
            assert installer.loaded_abspath is not None
            assert installer.loaded_abspath.resolve().is_relative_to(
                (tmpdir_path / "abxlib" / "pip" / "venv" / "bin").resolve(),
            )
            assert installer.loaded_version is not None

    def test_base_public_getters_resolve_real_host_python(self, test_machine):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)

        assert provider.get_install_args("python") == ("python",)
        assert provider.get_packages("python") == ("python",)
        loaded_python = provider.load("python")
        assert loaded_python is not None
        assert provider.get_abspath("python") == loaded_python.loaded_abspath
        assert provider.get_version("python") == SemVer.parse(
            "{}.{}.{}".format(*sys.version_info[:3]),
        )
        assert provider.get_sha256("python") == loaded_python.loaded_sha256

        loaded_or_installed = provider.install(
            "python",
            min_version=SemVer("3.0.0"),
        )
        test_machine.assert_shallow_binary_loaded(loaded_or_installed)

    def test_env_provider_searches_common_host_chrome_names_for_chromium(self):
        provider = EnvProvider()

        assert provider._host_candidate_names("chromium") == (
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
            "chrome",
        )
        assert provider._host_candidate_names("chrome") == (
            "chrome",
            "chromium",
            "chromium-browser",
            "google-chrome",
            "google-chrome-stable",
        )

    def test_provider_ENV_includes_runtime_and_installer_context(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)

            pip_provider = PipProvider(
                install_root=tmpdir_path / "pip",
                postinstall_scripts=True,
                min_release_age=3,
            )
            uv_provider = UvProvider(
                install_root=tmpdir_path / "uv",
                postinstall_scripts=True,
                min_release_age=3,
            )
            old_uv_tool_dir = os.environ.get("UV_TOOL_DIR")
            os.environ["UV_TOOL_DIR"] = str(tmpdir_path / "uv-tools")
            uv_tool_provider = UvProvider(
                install_root=None,
                bin_dir=tmpdir_path / "uv-bin",
                postinstall_scripts=True,
                min_release_age=3,
            )
            pnpm_provider = PnpmProvider(
                install_root=tmpdir_path / "pnpm",
                postinstall_scripts=True,
                min_release_age=3,
            )
            yarn_provider = YarnProvider(
                install_root=tmpdir_path / "yarn",
                postinstall_scripts=True,
                min_release_age=3,
            )
            if old_uv_tool_dir is None:
                os.environ.pop("UV_TOOL_DIR", None)
            else:
                os.environ["UV_TOOL_DIR"] = old_uv_tool_dir
            bun_provider = BunProvider(
                install_root=tmpdir_path / "bun",
                postinstall_scripts=True,
                min_release_age=3,
            )
            deno_provider = DenoProvider(
                install_root=tmpdir_path / "deno",
                postinstall_scripts=True,
                min_release_age=3,
            )

            assert {"VIRTUAL_ENV"} <= set(pip_provider.ENV)
            assert {"VIRTUAL_ENV", "UV_CACHE_DIR"} <= set(uv_provider.ENV)
            assert {"UV_TOOL_DIR", "UV_TOOL_BIN_DIR", "UV_CACHE_DIR"} <= set(
                uv_tool_provider.ENV,
            )
            assert {"PNPM_HOME", "NODE_MODULES_DIR", "NODE_PATH"} <= set(
                pnpm_provider.ENV,
            )
            assert {
                "YARN_GLOBAL_FOLDER",
                "YARN_CACHE_FOLDER",
                "NODE_MODULES_DIR",
            } <= set(yarn_provider.ENV)
            assert {"BUN_INSTALL", "NODE_MODULES_DIR", "NODE_PATH"} <= set(
                bun_provider.ENV,
            )
            assert {"DENO_INSTALL_ROOT", "DENO_DIR", "DENO_TLS_CA_STORE"} <= set(
                deno_provider.ENV,
            )

    def test_build_exec_env_merges_materialized_runtime_module_paths(
        self,
        tmp_path,
    ):
        base_node_modules = tmp_path / "base" / "node_modules"
        base_site_packages = tmp_path / "base" / "site-packages"
        first_site_packages = (
            tmp_path
            / "pip"
            / "first"
            / "venv"
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        second_site_packages = (
            tmp_path
            / "pip"
            / "second"
            / "venv"
            / "lib"
            / f"python{sys.version_info.major}.{sys.version_info.minor}"
            / "site-packages"
        )
        first_site_packages.mkdir(parents=True)
        second_site_packages.mkdir(parents=True)

        first_pnpm = PnpmProvider(
            install_root=tmp_path / "pnpm" / "packages" / "singlefile",
            postinstall_scripts=True,
            min_release_age=3,
        )
        second_pnpm = PnpmProvider(
            install_root=tmp_path / "pnpm" / "packages" / "chrome",
            postinstall_scripts=True,
            min_release_age=3,
        )
        first_pip = PipProvider(
            install_root=tmp_path / "pip" / "first",
            postinstall_scripts=True,
            min_release_age=3,
        )
        second_pip = PipProvider(
            install_root=tmp_path / "pip" / "second",
            postinstall_scripts=True,
            min_release_age=3,
        )

        first_event_env = BinProvider.build_exec_env(
            providers=[first_pnpm, first_pip],
            base_env={},
        )
        second_event_env = BinProvider.build_exec_env(
            providers=[second_pnpm, second_pip],
            base_env={},
        )
        env = BinProvider.build_exec_env(
            base_env={
                "PATH": os.environ["PATH"],
                "NODE_PATH": str(base_node_modules),
                "PYTHONPATH": str(base_site_packages),
            },
            extra_env=first_event_env,
        )
        env = BinProvider.build_exec_env(base_env=env, extra_env=second_event_env)

        assert first_pnpm.install_root is not None
        assert second_pnpm.install_root is not None
        assert env["NODE_PATH"].split(":") == [
            str(base_node_modules),
            str(first_pnpm.install_root / "node_modules"),
            str(second_pnpm.install_root / "node_modules"),
        ]
        assert env["PYTHONPATH"].split(":") == [
            str(base_site_packages),
            str(first_site_packages),
            str(second_site_packages),
        ]

    def test_build_exec_env_keeps_first_js_module_alias_while_merging_node_path(
        self,
        tmp_path,
    ):
        pnpm_provider = PnpmProvider(
            install_root=tmp_path / "pnpm" / "packages" / "chrome",
            postinstall_scripts=True,
            min_release_age=3,
        )
        yarn_provider = YarnProvider(
            install_root=tmp_path / "yarn",
            postinstall_scripts=True,
            min_release_age=3,
        )

        env = BinProvider.build_exec_env(
            providers=[pnpm_provider, yarn_provider],
            base_env={},
        )

        assert pnpm_provider.install_root is not None
        assert yarn_provider.install_root is not None
        assert env["NODE_MODULES_DIR"] == str(
            pnpm_provider.install_root / "node_modules",
        )
        assert env["NODE_MODULE_DIR"] == env["NODE_MODULES_DIR"]
        assert env["NODE_PATH"].split(os.pathsep) == [
            str(pnpm_provider.install_root / "node_modules"),
            str(yarn_provider.install_root / "node_modules"),
        ]

    def test_js_provider_node_path_layers_do_not_emit_empty_segments(self, tmp_path):
        """Provider NODE_PATH values are merge layers, never literal empty cwd segments."""

        providers = [
            PnpmProvider(
                install_root=tmp_path / "pnpm" / "packages" / "target",
                postinstall_scripts=True,
                min_release_age=0,
            ),
            NpmProvider(
                install_root=tmp_path / "npm" / "packages" / "target",
                postinstall_scripts=True,
                min_release_age=0,
            ),
            YarnProvider(
                install_root=tmp_path / "yarn" / "packages" / "target",
                postinstall_scripts=True,
                min_release_age=0,
            ),
            BunProvider(
                install_root=tmp_path / "bun" / "packages" / "target",
                postinstall_scripts=True,
                min_release_age=0,
            ),
        ]

        for provider in providers:
            node_path = provider.ENV["NODE_PATH"]
            assert node_path
            assert "" not in node_path.split(os.pathsep)

        env = BinProvider.build_exec_env(
            providers=providers,
            base_env={"NODE_PATH": str(tmp_path / "ambient" / "node_modules")},
        )

        assert "" not in env["NODE_PATH"].split(os.pathsep)
        assert str(
            providers[0].install_root / "node_modules",
        ) in env["NODE_PATH"].split(os.pathsep)

    def test_pnpm_provider_projects_package_owned_bin_alias(self, tmp_path):
        install_root = tmp_path / "pnpm" / "packages" / "mercury"
        package_dir = (
            install_root
            / "node_modules"
            / ".pnpm"
            / "@postlight+parser@2.2.3"
            / "node_modules"
            / "@postlight"
            / "parser"
        )
        bin_dir = install_root / "node_modules" / ".bin"
        package_dir.mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        (install_root / "package.json").write_text(
            json.dumps({"dependencies": {"@postlight/parser": "2.2.3"}}),
        )
        (package_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "@postlight/parser",
                    "version": "2.2.3",
                    "bin": {
                        "mercury-parser": "cli.js",
                    },
                },
            ),
        )
        mercury_parser = package_dir / "cli.js"
        mercury_parser.write_text("#!/bin/sh\nexit 0\n")
        mercury_parser.chmod(0o755)

        provider = PnpmProvider(
            install_root=install_root,
            overrides={
                "postlight-parser": {
                    "install_args": (
                        "--config.blockExoticSubdeps=false",
                        "@postlight/parser",
                    ),
                },
            },
            postinstall_scripts=True,
            min_release_age=0,
        )
        provider.setup_PATH()

        abspath = provider.default_abspath_handler(BinName("postlight-parser"))

        assert abspath == install_root / "node_modules" / ".bin" / "postlight-parser"
        assert abspath.is_file()
        assert os.access(abspath, os.X_OK)
        assert (
            subprocess.run(
                [str(abspath), "--version"],
                check=False,
                capture_output=True,
            ).returncode
            == 0
        )

    def test_pnpm_provider_uses_package_arg_after_provider_flags(self):
        install_args = (
            "--config.blockExoticSubdeps=false",
            "@postlight/parser",
        )

        assert (
            PnpmProvider().get_package_names("parser", install_args)[0]
            == "@postlight/parser"
        )

    def test_pnpm_provider_projects_declared_package_exec_wrapper(self, tmp_path):
        install_root = tmp_path / "pnpm" / "packages" / "mercury"
        pnpm_abspath = tmp_path / "env" / "bin" / "pnpm"
        pnpm_abspath.parent.mkdir(parents=True)
        pnpm_abspath.write_text("#!/bin/sh\nexit 0\n")
        pnpm_abspath.chmod(0o755)
        install_root.mkdir(parents=True)
        (install_root / "package.json").write_text(
            json.dumps({"dependencies": {"@postlight/parser": "2.2.3"}}),
        )

        provider = PnpmProvider(
            install_root=install_root,
            overrides={
                "postlight-parser": {
                    "install_args": (
                        "--config.blockExoticSubdeps=false",
                        "@postlight/parser",
                    ),
                },
            },
            postinstall_scripts=True,
            min_release_age=0,
        )
        provider._INSTALLER_BINARY = ShallowBinary(
            name="pnpm",
            abspath=pnpm_abspath,
            version=SemVer("10.0.0"),
            sha256="0" * 64,
            mtime=0,
            euid=os.geteuid(),
            binproviders=[provider],
        )
        provider.setup_PATH()

        abspath = provider.default_abspath_handler(BinName("postlight-parser"))

        assert abspath == install_root / "node_modules" / ".bin" / "postlight-parser"
        assert abspath.is_file()
        assert os.access(abspath, os.X_OK)
        wrapper = abspath.read_text()
        assert str(pnpm_abspath) in wrapper
        assert f"--dir {install_root}" in wrapper
        assert "exec postlight-parser" in wrapper

    def test_build_exec_env_replaces_stale_ambient_js_module_alias(self, tmp_path):
        pnpm_provider = PnpmProvider(
            install_root=tmp_path / "pnpm" / "packages" / "target",
            postinstall_scripts=True,
            min_release_age=3,
        )

        env = BinProvider.build_exec_env(
            providers=[pnpm_provider],
            base_env={
                "NODE_MODULES_DIR": str(tmp_path / "stale" / "node_modules"),
                "NODE_MODULE_DIR": str(tmp_path / "stale" / "node_modules"),
            },
        )

        assert pnpm_provider.install_root is not None
        assert env["NODE_MODULES_DIR"] == str(
            pnpm_provider.install_root / "node_modules",
        )
        assert env["NODE_MODULE_DIR"] == env["NODE_MODULES_DIR"]

    def test_build_exec_env_keeps_provider_path_before_ambient_path(
        self,
        tmp_path,
    ):
        provider_bin = tmp_path / "provider" / "bin"
        ambient_bin = tmp_path / "ambient" / "bin"
        extra_prepend_bin = tmp_path / "extra-prepend" / "bin"
        extra_append_bin = tmp_path / "extra-append" / "bin"
        for path in (provider_bin, ambient_bin, extra_prepend_bin, extra_append_bin):
            path.mkdir(parents=True)

        provider = EnvProvider(PATH=str(provider_bin), install_root=None)
        prepend_env = BinProvider.build_exec_env(
            providers=[provider],
            base_env={"PATH": str(ambient_bin)},
            extra_env={"PATH": f"{extra_prepend_bin}{os.pathsep}"},
        )
        append_env = BinProvider.build_exec_env(
            providers=[provider],
            base_env={"PATH": str(ambient_bin)},
            extra_env={"PATH": f"{os.pathsep}{extra_append_bin}"},
        )

        assert prepend_env["PATH"].split(os.pathsep) == [
            str(provider_bin),
            str(extra_prepend_bin),
            str(ambient_bin),
        ]
        assert append_env["PATH"].split(os.pathsep) == [
            str(provider_bin),
            str(ambient_bin),
            str(extra_append_bin),
        ]

    def test_env_runtime_path_uses_projected_bins_before_managed_fallbacks(
        self,
        tmp_path,
        test_machine,
    ):
        test_machine.require_tool("node")
        test_machine.require_tool("npm")
        try:
            chromium = PlaywrightProvider(
                install_root=tmp_path / "host-playwright",
                postinstall_scripts=True,
                min_release_age=3,
            ).install("chromium")
        except subprocess.TimeoutExpired as exc:
            exc.add_note(format_subprocess_output(exc.stdout, exc.stderr))
            raise
        test_machine.assert_shallow_binary_loaded(
            chromium,
            assert_version_command=False,
        )
        assert chromium.loaded_abspath is not None
        host_binary = chromium.loaded_abspath
        host_bin = host_binary.parent
        env_root = tmp_path / "lib" / "env"
        managed_bin = tmp_path / "lib" / "playwright" / "bin"
        managed_bin.mkdir(parents=True)

        env_provider = EnvProvider(PATH=str(host_bin), install_root=env_root)
        loaded = env_provider.load("chromium", no_cache=True)
        assert loaded is not None
        assert loaded.loaded_abspath == env_root / "bin" / "chromium"
        assert loaded.loaded_abspath.resolve() == host_binary.resolve()
        version = loaded.exec(cmd=("--version",), quiet=True)
        assert version.returncode == 0, version.stderr

        managed_provider = BinProvider(
            name="playwright",
            PATH=str(managed_bin),
            install_root=managed_bin.parent,
            bin_dir=managed_bin,
            postinstall_scripts=True,
            min_release_age=0,
        )
        env = BinProvider.build_exec_env(
            providers=[env_provider, managed_provider],
            base_env={"PATH": str(host_bin)},
        )

        assert env["PATH"].split(os.pathsep) == [
            str(env_root / "bin"),
            str(managed_bin),
            str(host_bin),
        ]

    def test_get_provider_with_overrides_changes_real_install_behavior(
        self,
        test_machine,
    ):
        with tempfile.TemporaryDirectory() as tmpdir:
            base_provider = PipProvider(
                install_root=Path(tmpdir) / "venv",
                postinstall_scripts=True,
                min_release_age=3,
            )
            overridden = base_provider.get_provider_with_overrides(
                overrides={"black": {"install_args": ["black==23.1.0"]}},
            )

            assert base_provider.get_install_args("black") == ("black",)
            assert overridden.get_install_args("black") == ("black==23.1.0",)

            installed = overridden.install("black")
            test_machine.assert_shallow_binary_loaded(installed)
            assert installed is not None
            assert installed.loaded_version == SemVer("23.1.0")

    def test_exec_uses_provider_PATH_for_nested_subprocesses(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            provider = PipProvider(
                install_root=Path(tmpdir) / "venv",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = provider.install("black")
            assert installed is not None

            proc = provider.exec(
                sys.executable,
                cmd=[
                    "-c",
                    "import subprocess, sys; proc = subprocess.run(['black', '--version'], capture_output=True, text=True); sys.stdout.write((proc.stdout or proc.stderr).strip()); sys.exit(proc.returncode)",
                ],
                quiet=True,
            )

            assert proc.returncode == 0, proc.stderr or proc.stdout
            assert installed.loaded_version is not None
            assert str(installed.loaded_version) in proc.stdout

    def test_shallow_binary_exec_uses_loaded_provider_runtime_env(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            provider = PipProvider(
                install_root=Path(tmpdir) / "venv",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = provider.install("black")
            assert installed is not None

            proc = installed.exec(
                sys.executable,
                cmd=[
                    "-c",
                    "import subprocess, sys; proc = subprocess.run(['black', '--version'], capture_output=True, text=True); sys.stdout.write((proc.stdout or proc.stderr).strip()); sys.exit(proc.returncode)",
                ],
                quiet=True,
            )

            assert proc.returncode == 0, proc.stderr or proc.stdout
            assert installed.loaded_version is not None
            assert str(installed.loaded_version) in proc.stdout

    def test_exec_prefers_provider_PATH_over_explicit_env_PATH(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmpdir_path = Path(tmpdir)
            ambient_provider = PipProvider(
                install_root=tmpdir_path / "ambient-venv",
                postinstall_scripts=True,
                min_release_age=3,
            ).get_provider_with_overrides(
                overrides={"black": {"install_args": ["black==23.1.0"]}},
            )
            ambient_installed = ambient_provider.install(
                "black",
                min_version=SemVer("1.0.0"),
            )
            assert ambient_installed is not None

            provider = PipProvider(
                install_root=tmpdir_path / "provider-venv",
                postinstall_scripts=True,
                min_release_age=3,
            )
            installed = provider.install("black", min_version=SemVer("24.0.0"))
            assert installed is not None
            proc = provider.exec(
                sys.executable,
                cmd=[
                    "-c",
                    "import subprocess, sys; proc = subprocess.run(['black', '--version'], capture_output=True, text=True); sys.stdout.write((proc.stdout or proc.stderr).strip()); sys.exit(proc.returncode)",
                ],
                env={"PATH": str(ambient_provider.bin_dir)},
                quiet=True,
            )

            assert proc.returncode == 0, proc.stderr or proc.stdout
            assert ambient_installed.loaded_version is not None
            assert installed.loaded_version is not None
            assert str(installed.loaded_version) in proc.stdout
            assert str(ambient_installed.loaded_version) not in proc.stdout

    def test_exec_timeout_is_enforced_for_real_commands(self, caplog):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)

        with pytest.raises(subprocess.TimeoutExpired):
            provider.exec(
                sys.executable,
                cmd=["-c", "import time; time.sleep(5)"],
                timeout=2,
                quiet=True,
            )
        if sys.platform.startswith("linux"):
            samples = [
                record.message
                for record in caplog.records
                if "Timed-out command kernel I/O" in record.message
            ]
            assert len(samples) == 1
            assert "read_bytes:" in samples[0] and "write_bytes:" in samples[0]
            assert "No owned TCP sockets" in samples[0]

    def test_exec_timeout_terminates_child_commands(self, caplog):
        can_sudo = (
            os.geteuid() != 0
            and shutil.which("sudo") is not None
            and subprocess.run(
                ["sudo", "-n", "true"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        provider = EnvProvider(
            euid=0 if can_sudo else os.geteuid(),
            postinstall_scripts=True,
            min_release_age=3,
        )
        child_pid = None
        started = time.monotonic()
        old_columns = os.environ.get("COLUMNS")
        os.environ["COLUMNS"] = "80"
        try:
            with pytest.raises(subprocess.TimeoutExpired) as caught:
                provider.exec(
                    "/bin/sh",
                    cmd=[
                        "-c",
                        "id -u; sleep 30 & echo $!; wait # timeout-private-argument",
                    ],
                    env={**os.environ, "TIMEOUT_PRIVATE_ENV": "timeout-private-value"},
                    timeout=1,
                    quiet=True,
                )
            command_uid, child = caught.value.output.strip().splitlines()
            child_pid = int(child)
            if sys.platform.startswith("linux"):
                samples = [
                    record.message
                    for record in caplog.records
                    if "Timed-out command session" in record.message
                ]
                assert len(samples) == 1
                assert str(child_pid) in samples[0]
                rows = [line.split() for line in samples[0].splitlines()[2:]]
                assert any(
                    row[0] == str(child_pid) and row[-1] == "sleep" for row in rows
                )
                assert "STARTED" in samples[0] and "WCHAN" in samples[0]
                assert "timeout-private-argument" not in samples[0]
                assert "timeout-private-value" not in samples[0]
            assert int(command_uid) == provider.EUID
            assert time.monotonic() - started < 10
            child = subprocess.run(
                ["ps", "-p", str(child_pid), "-o", "stat=,comm="],
                capture_output=True,
                text=True,
                check=False,
            )
            assert not child.stdout.strip() or child.stdout.lstrip().startswith("Z"), (
                child.stdout
            )
        finally:
            if old_columns is None:
                os.environ.pop("COLUMNS", None)
            else:
                os.environ["COLUMNS"] = old_columns
            if child_pid is not None:
                if can_sudo:
                    subprocess.run(
                        ["sudo", "-n", "--", "kill", "-TERM", str(child_pid)],
                        capture_output=True,
                        check=False,
                    )
                else:
                    try:
                        os.kill(child_pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass

    @pytest.mark.parametrize("text", [True, False])
    def test_exec_preserves_captured_input_and_checked_failure(self, text):
        provider = EnvProvider(postinstall_scripts=True, min_release_age=3)
        payload = "captured input\n" if text else b"captured input\n"
        result = provider.exec("/bin/cat", input=payload, text=text, check=True)
        assert result.stdout == payload
        assert result.returncode == 0
        with pytest.raises(subprocess.CalledProcessError) as caught:
            provider.exec(
                "/bin/sh",
                ["-c", "printf output; printf error >&2; exit 7"],
                text=text,
                check=True,
            )
        assert caught.value.returncode == 7
        assert caught.value.stdout == ("output" if text else b"output")
        assert caught.value.stderr == ("error" if text else b"error")

    @pytest.mark.parametrize("inherit_stdin", [False, True])
    def test_captured_exec_leaves_terminal_input_with_the_caller(self, inherit_stdin):
        # A real terminal exposes the difference from PIPE/DEVNULL-backed pytest
        # stdin. Captured probes run in their own session; inheriting an unowned
        # PTY let Chrome --version revoke the caller's terminal on macOS. Explicit
        # stdin=None remains an opt-in to subprocess's inheritance semantics.
        master, slave = pty.openpty()
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    """
import json, os, sys
from abxpkg import EnvProvider
before = os.isatty(0)
options = {"stdin": None} if sys.argv[1] == "inherit" else {}
result = EnvProvider().exec(
    sys.executable, ["-c", "import os; print(os.isatty(0))"],
    timeout=5, check=True, **options,
)
print(json.dumps({"before": before, "after": os.isatty(0),
                  "child_tty": result.stdout.strip()}))
""",
                    "inherit" if inherit_stdin else "default",
                ],
                stdin=slave,
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
                start_new_session=True,
            )
        finally:
            os.close(slave)
            os.close(master)
        assert json.loads(result.stdout) == {
            "before": True,
            "after": True,
            "child_tty": str(inherit_stdin),
        }

    def test_exec_does_not_run_python_after_fork(self):
        # Python callbacks after fork can inherit locks held by discovery
        # threads. Observe an actual child launch in an isolated interpreter so
        # the at-fork observer cannot affect other tests or their subprocesses.
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import json, os, sys
from abxpkg import EnvProvider
read_fd, write_fd = os.pipe()
os.set_blocking(read_fd, False)
os.register_at_fork(after_in_child=lambda: os.write(write_fd, b'python callback'))
result = EnvProvider().exec(
    sys.executable,
    ['-c', 'import json, os; print(json.dumps([os.getuid(), os.geteuid(), os.getgid(), os.getegid(), os.getsid(0) == os.getpid()]))'],
    timeout=5, check=True,
)
assert json.loads(result.stdout) == [os.getuid(), os.geteuid(), os.getgid(), os.getegid(), True]
os.close(write_fd)
assert os.read(read_fd, 100) == b'', 'Python ran after fork'
os.close(read_fd)
""",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert result.returncode == 0, result.stderr

    def test_docs_url_returns_provider_specific_link_for_unloaded_binary(self):
        from abxpkg import Binary, ShallowBinary

        assert (
            PipProvider().get_docs_url("pip_search")
            == "https://pypi.org/project/pip_search"
        )
        assert UvProvider().get_docs_url("black") == "https://pypi.org/project/black"
        assert (
            NpmProvider().get_docs_url("@puppeteer/browsers")
            == "https://www.npmjs.com/package/@puppeteer/browsers"
        )
        assert EnvProvider().get_docs_url("python") is None

        # Binary that's not yet loaded falls back across binproviders.
        binary = Binary(name="pip_search", binproviders=[EnvProvider(), PipProvider()])
        assert binary.docs_url() == "https://pypi.org/project/pip_search"

        # Loaded ShallowBinary uses the provider it was loaded from.
        loaded = ShallowBinary.model_validate(
            {
                "name": "pip_search",
                "binprovider": PipProvider(),
                "version": SemVer.parse("3.2.1"),
                "abspath": Path(sys.executable),
            },
        )
        assert loaded.docs_url() == "https://pypi.org/project/pip_search"


def test_metadata_probes_without_package_managers(tmp_path):
    # Run with an empty search path so even developer machines with both
    # installers exercise read-only discovery on a clean host.
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from abxpkg import PnpmProvider, UvProvider
assert UvProvider(install_root=None)._version_from_uv_metadata("black", no_cache=True) is None
assert PnpmProvider(install_root=None)._node_modules_dir() is None
""",
        ],
        env={
            "PATH": str(tmp_path),
            "HOME": str(tmp_path),
            "ABXPKG_LIB_DIR": str(tmp_path),
        },
        check=True,
        timeout=20,
    )


def test_dry_run_does_not_create_managed_environment(tmp_path):
    root = tmp_path / "pip"
    provider = PipProvider(install_root=root, bin_dir=root / "bin")
    lock = provider.mutation_lock_path(installation=True)
    assert lock is not None and not lock.exists()
    for action in (provider.install, provider.update):
        result = action("black", dry_run=True, no_cache=True)
        assert result and result.name == "black"
        assert not root.exists()
    assert provider.uninstall("black", dry_run=True, no_cache=True) is False
    assert not root.exists()

    binary = root / "bin" / Path(sys.executable).name
    binary.parent.mkdir(parents=True)
    binary.symlink_to(sys.executable)
    assert provider.uninstall(binary.name, dry_run=True, no_cache=True) is True
    assert binary.is_symlink() and binary.samefile(sys.executable)
    assert not lock.exists()
