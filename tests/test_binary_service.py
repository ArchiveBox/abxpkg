from .conftest import (
    count_calls,
    _real_python_binary,
)
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast
from importlib.metadata import distributions

import pytest
import abxbus
from rich.text import Text

from abxpkg import Binary, EnvProvider, NodeProvider
from abxpkg.semver import SemVer


def test_dependency_projection_does_not_cross_python_minors(tmp_path: Path):
    """A real cached console tool must not export a foreign Python's libraries."""
    source = Path(__file__).resolve().parents[1]
    script = tmp_path / "resolve_dependency.py"
    script.write_text(
        """
import asyncio, json, os, sys
from pathlib import Path
import abxbus
from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

async def main():
    root = Path(sys.argv[1])
    bus = abxbus.EventBus(name='cross_python_dependency')
    BinaryService(bus, lib_dir=root, base_env=json.loads(sys.argv[3]))
    try:
        request = await bus.emit(BinaryRequestEvent(
            name='cowsay', binproviders='uv', auto_install=sys.argv[2] == 'install',
            min_release_age=0, postinstall_scripts=True,
            overrides={'uv': {'install_root': str(root / 'uv/packages/cowsay'), 'install_args': ['cowsay==6.1']}},
        )).now()
        result = await bus.find(BinaryEvent, child_of=request, past=True, future=False)
        print(json.dumps({'runtime': sys.version.split()[0], 'found': result is not None, 'pythonpath': result.env.get('PYTHONPATH', '') if result else ''}))
    finally:
        await bus.wait_until_idle()
        await bus.destroy(clear=False)

asyncio.run(main())
""",
    )
    # Callers may supply the same hook environment to two real interpreters.
    # Their compiled dependency paths still have different ABI requirements.
    base_env = json.dumps(
        {
            key: os.environ[key]
            for key in ("PATH", "VIRTUAL_ENV", "PYTHONPATH", "HOME", "XDG_CONFIG_HOME")
            if key in os.environ
        },
    )
    runtimes = []
    for version in ("3.13", "3.14"):
        runtime_root = tmp_path / version
        subprocess.run(
            ["uv", "venv", "--python", version, str(runtime_root)],
            check=True,
            capture_output=True,
            text=True,
        )
        runtime = runtime_root / "bin/python3"
        # Workspace dependency overrides must not replace the source under test
        # with a published wheel in these isolated interpreters.
        subprocess.run(
            [
                "uv",
                "--no-config",
                "pip",
                "install",
                "--python",
                str(runtime),
                "--editable",
                str(source),
                "abxbus>=2.5.9",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        runtimes.append(runtime)

    def resolve(runtime, mode):
        result = subprocess.run(
            [str(runtime), str(script), str(tmp_path / "lib"), mode, base_env],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout.strip().splitlines()[-1])

    first = resolve(runtimes[0], "install")
    assert first["runtime"].startswith("3.13.")
    assert first["found"] and "python3.13/site-packages" in first["pythonpath"]
    assert resolve(runtimes[0], "load") == first
    foreign = resolve(runtimes[1], "load")
    assert foreign["runtime"].startswith("3.14.")
    assert foreign["found"] is False, foreign
    # A read-only lookup must explain how to repair the shared installation
    # without changing it for the Python that can still use it.
    for action in ("load", "run"):
        result = subprocess.run(
            [
                str(runtimes[1].with_name("abxpkg")),
                action,
                "--binproviders=uv",
                f"--lib={tmp_path / 'lib'}",
                "cowsay",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, result.stderr
        # Rich highlights individual flags even in captured GitHub Actions output.
        stderr = Text.from_ansi(result.stderr).plain
        assert "installed for Python 3.13" in stderr
        assert "running Python 3.14" in stderr
        assert "abxpkg install --binproviders=uv cowsay" in stderr
        if action == "run":
            assert f"--lib {tmp_path / 'lib'}" in stderr
        assert "ERRORS={}" not in stderr

    # A pinned command can't be reinstalled. Report both failures when env
    # rejects its version too, and neither if env can run it.
    command = tmp_path / "lib/uv/packages/cowsay/venv/bin/cowsay"
    hook = tmp_path / "speak.py"
    for max_version in ("5.0.0", "6.1.0"):
        hook.write_text(
            "# /// script\n"
            "# [[dependencies]]\n"
            f'# name = "{command}"\n'
            '# binproviders = ["uv", "env"]\n'
            '# install_args = ["cowsay==6.1"]\n'
            f'# max_version = "{max_version}"\n'
            "# ///\n"
            "import subprocess\n"
            f"subprocess.run([{str(command)!r}, '-t', 'abxpkg'], check=True)\n",
        )
        result = subprocess.run(
            [
                str(runtimes[1].with_name("abxpkg")),
                f"--lib={tmp_path / 'lib'}",
                "run",
                "--script",
                "python3",
                str(hook),
            ],
            capture_output=True,
            text=True,
        )
        if max_version == "5.0.0":
            assert result.returncode == 1, result.stderr
            assert not result.stdout
            assert str(command) in result.stderr
            assert "installed for Python 3.13" in result.stderr
            assert "running Python 3.14" in result.stderr
            assert "abxpkg install --binproviders=uv cowsay" in result.stderr
            assert (
                "env: cowsay 6.1.0 does not satisfy max_version 5.0.0"
                in result.stderr.splitlines()
            )
        else:
            assert result.returncode == 0, result.stderr
            assert "abxpkg" in result.stdout
            assert not result.stderr
    assert resolve(runtimes[0], "load") == first
    second = resolve(runtimes[1], "install")
    assert second["found"] and "python3.14/site-packages" in second["pythonpath"]
    assert "python3.13/site-packages" not in second["pythonpath"]
    assert resolve(runtimes[1], "load") == second
    # A running hook may still need the environment prepared at crawl setup.
    # Installing for another interpreter must not remove it.
    assert resolve(runtimes[0], "load") == first


@pytest.mark.parametrize("absolute", [False, True])
def test_binary_service_reconciles_uv_dependency_pins(tmp_path: Path, absolute: bool):
    from abxpkg import UvProvider
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    root = tmp_path / "lib"
    install_root = root / "uv" / "packages" / "cowsay"
    provider = UvProvider(
        install_root=install_root,
        postinstall_scripts=True,
        min_release_age=0,
    ).get_provider_with_overrides(
        overrides={"cowsay": {"install_args": ["cowsay==6.1", "idna==3.10"]}},
    )
    installed = provider.install("cowsay")
    assert installed is not None and installed.loaded_abspath is not None
    old_path = installed.loaded_abspath
    site_packages = provider._runtime_site_packages(install_root / "venv")
    assert (
        next(iter(distributions(name="idna", path=[str(site_packages)]))).version
        == "3.10"
    )

    async def run():
        bus = abxbus.EventBus(name="uv_dependency_pin_reconciliation")
        BinaryService(bus, lib_dir=root)

        async def resolve(auto_install):
            request = await bus.emit(
                BinaryRequestEvent(
                    name=str(old_path) if absolute else "cowsay",
                    binproviders="uv,env",
                    auto_install=auto_install,
                    postinstall_scripts=True,
                    min_release_age=0,
                    overrides={
                        "uv": {
                            "install_root": str(install_root),
                            "install_args": ["cowsay==6.1", "idna==3.11"],
                        },
                        "env": {"PATH": str(old_path.parent)},
                    },
                ),
            ).now()
            return await bus.find(
                BinaryEvent,
                child_of=request,
                past=True,
                future=False,
            )

        try:
            assert await resolve(False) is None
            assert (
                next(
                    iter(distributions(name="idna", path=[str(site_packages)])),
                ).version
                == "3.10"
            )
            for _ in range(2):
                result = await resolve(True)
                assert isinstance(result, BinaryEvent)
                assert Path(result.abspath).resolve() == old_path.resolve()
                assert SemVer(result.version) == installed.loaded_version
                assert (
                    next(
                        iter(distributions(name="idna", path=[str(site_packages)])),
                    ).version
                    == "3.11"
                )
        finally:
            await bus.wait_until_idle()
            await bus.destroy(clear=False)

    asyncio.run(run())


def test_binary_service_max_version_rejects_cached_version_and_installs_pin(
    tmp_path: Path,
) -> None:
    from abxpkg import UvProvider
    from abxpkg.binary_service import (
        BinaryCacheService,
        BinaryEvent,
        BinaryRequestEvent,
        BinaryService,
        JSONFileBinaryCacheBackend,
    )

    lib_dir = tmp_path / "lib"
    installed = Binary(
        name="black",
        binproviders=[
            UvProvider(install_root=lib_dir / "uv", postinstall_scripts=True),
        ],
        overrides={"uv": {"install_args": ["black==24.4.2"]}},
    ).install()
    assert installed.loaded_version == SemVer("24.4.2")
    backend = JSONFileBinaryCacheBackend(tmp_path / "binary-cache.json")
    backend.set(BinaryRequestEvent(name="black"), installed)

    async def run():
        bus = abxbus.EventBus(name="maximum_version_real_install")
        BinaryCacheService(bus, backend=backend)
        BinaryService(bus, lib_dir=lib_dir)

        async def resolve(*, auto_install, max_version=None, name="black"):
            request = await bus.emit(
                BinaryRequestEvent(
                    name=name,
                    binproviders="uv",
                    auto_install=auto_install,
                    min_version="23.1.0",
                    max_version=max_version,
                    postinstall_scripts=True,
                    overrides={
                        "uv": {
                            "install_args": [
                                "black==23.1.0" if max_version else "black",
                            ],
                        },
                    },
                ),
            ).now()
            return await bus.find(
                BinaryEvent,
                child_of=request,
                past=True,
                future=False,
            )

        try:
            # Populate the existing request projection with an unconstrained hit.
            unconstrained = await resolve(auto_install=False)
            assert isinstance(unconstrained, BinaryEvent)
            assert unconstrained.version == "24.4.2"
            assert (
                await resolve(
                    auto_install=False,
                    max_version="23.1.0",
                    name=unconstrained.abspath,
                )
                is None
            )
            assert await resolve(auto_install=False, max_version="23.1.0") is None
            assert backend.get(BinaryRequestEvent(name="black")) is None
            for _ in range(2):
                resolved = await resolve(auto_install=True, max_version="23.1.0")
                assert isinstance(resolved, BinaryEvent)
                assert resolved.version == "23.1.0"
                assert Path(resolved.abspath) == installed.loaded_abspath
        finally:
            await bus.wait_until_idle()
            await bus.destroy(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize("no_cache", [False, True])
def test_explicit_managed_binary_request_preserves_runtime_projection(
    tmp_path: Path,
    no_cache: bool,
) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService
    from abxpkg.config import load_derived_cache

    lib_dir = tmp_path / "lib"
    venv = lib_dir / "uv" / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv)], check=True)
    node_provider = NodeProvider(install_root=lib_dir / "node")
    installed = node_provider.install("node")
    assert installed is not None
    assert installed.loaded_abspath is not None
    assert installed.loaded_version is not None
    assert installed.loaded_sha256 is not None
    env_provider = EnvProvider(install_root=lib_dir / "env")
    projected = env_provider.project_binary(installed, "node")
    assert projected == lib_dir / "env" / "bin" / "node"
    assert projected.resolve() == installed.loaded_abspath.resolve()

    async def resolve_explicit_path() -> BinaryEvent | None:
        bus = abxbus.EventBus(name="explicit_managed_runtime")
        BinaryService(bus, auto_install=False, lib_dir=lib_dir)
        request = bus.emit(
            BinaryRequestEvent(
                name=str(installed.loaded_abspath),
                binproviders="env,node,uv",
                min_version=str(installed.loaded_version),
                no_cache=no_cache,
            ),
        )
        try:
            await request.now()
            result = await bus.find(
                BinaryEvent,
                child_of=request,
                past=True,
                future=False,
            )
            return result if isinstance(result, BinaryEvent) else None
        finally:
            await bus.wait_until_idle()
            await bus.destroy(clear=False)

    resolved = asyncio.run(resolve_explicit_path())
    assert resolved is not None
    assert Path(resolved.abspath).resolve() == installed.loaded_abspath.resolve()
    assert resolved.version == str(installed.loaded_version)
    assert str(venv) not in resolved.env.get("PYTHONPATH", "")
    assert resolved.env.get("VIRTUAL_ENV") != str(venv)

    # Env must still refuse to cache another provider's native executable.
    # That refusal must leave its separately owned projection intact.
    cache_path = lib_dir / "env" / "derived.env"
    projection_cache = load_derived_cache(cache_path)
    assert projection_cache
    assert env_provider.load_cached_binary("node", installed.loaded_abspath) is None
    assert (
        env_provider.write_cached_binary(
            "node",
            installed.loaded_abspath,
            installed.loaded_version,
            installed.loaded_sha256,
        )
        is None
    )
    assert load_derived_cache(cache_path) == projection_cache

    # A later installer discovers node by name in this same collection.
    # Inspecting its explicit managed path must not make that discovery
    # replace the selected runtime with an unrelated host installation.
    reloaded = EnvProvider(install_root=lib_dir / "env").load("node", no_cache=True)
    assert reloaded is not None
    assert reloaded.loaded_abspath == projected
    assert projected.resolve() == installed.loaded_abspath.resolve()
    assert reloaded.loaded_version == installed.loaded_version
    version = subprocess.run(
        [str(projected), "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert version.stdout.strip() == f"v{installed.loaded_version}"

    # Preserving a valid projection must not preserve a usable cache hit after
    # the owning provider removes the real installation.
    assert node_provider.uninstall("node") is True
    assert not installed.loaded_abspath.exists()
    assert (
        EnvProvider(install_root=lib_dir / "env").load_cached_binary("node", projected)
        is None
    )


def test_binary_service_preserves_explicit_path_after_deletion(tmp_path: Path) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    binary_path = tmp_path / Path(sys.executable).name
    binary_path.symlink_to(sys.executable)

    async def resolve(auto_install: bool = False) -> BinaryEvent | None:
        bus = abxbus.EventBus(name="explicit_binary_path")
        BinaryService(bus, auto_install=auto_install, lib_dir=tmp_path / "lib")
        request = bus.emit(BinaryRequestEvent(name=str(binary_path), no_cache=True))
        try:
            await request.now()
            await request.event_results_list()
            result = await bus.find(
                BinaryEvent,
                child_of=request,
                past=True,
                future=False,
            )
            return result if isinstance(result, BinaryEvent) else None
        finally:
            await bus.wait_until_idle()
            await bus.destroy(clear=False)

    installed = asyncio.run(resolve())
    assert installed is not None
    assert Path(installed.abspath) == binary_path
    assert (
        installed.version
        == f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    )
    binary_path.unlink()
    assert asyncio.run(resolve()) is None
    assert asyncio.run(resolve(auto_install=True)) is None


def test_binary_request_events_allow_parallel_scheduling_by_default(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    event = BinaryRequestEvent(name="python")
    service = BinaryService(
        abxbus.EventBus(name="test_binary_request_events_allow_parallel_scheduling"),
        install_root=tmp_path / "shared-root",
    )
    other_service = BinaryService(
        abxbus.EventBus(
            name="test_binary_request_events_allow_parallel_scheduling_other",
        ),
        install_root=tmp_path / "other-root",
    )

    assert event.event_concurrency == abxbus.EventConcurrencyMode.PARALLEL
    assert event.event_handler_concurrency == abxbus.EventHandlerConcurrencyMode.SERIAL
    assert "install_args" not in BinaryRequestEvent.model_fields
    with pytest.raises(Exception, match="Extra inputs are not permitted"):
        BinaryRequestEvent.model_validate(
            {"name": "tool", "install_args": ["tool-package"]},
        )
    for app_field in (
        "plugin_name",
        "hook_name",
        "output_dir",
        "binary_id",
        "machine_id",
        "install_cache_key",
        "install_cache_hit",
    ):
        assert app_field not in BinaryRequestEvent.model_fields
        with pytest.raises(Exception, match="Extra inputs are not permitted"):
            BinaryRequestEvent.model_validate(
                {"name": "tool", app_field: "app-value"},
            )
    assert service._install_semaphore_name(event) == service._install_semaphore_name(
        event,
    )
    assert service._install_semaphore_name(
        event,
    ) != other_service._install_semaphore_name(
        event,
    )
    assert service._provider_names(["pip", "npm", "pip"]) == ["pip", "npm"]

    lib_service = BinaryService(
        abxbus.EventBus(name="test_binary_request_events_lib_dir"),
        lib_dir=tmp_path / "lib",
    )
    lib_event = BinaryRequestEvent(name="tool", binproviders="pip,npm")
    lib_roots = [
        provider.install_root
        for provider in lib_service._providers_for_event(lib_event)
    ]
    assert lib_roots == [tmp_path / "lib" / "pip", tmp_path / "lib" / "npm"]

    real_lib = tmp_path / "real-lib"
    real_lib.mkdir()
    linked_lib = tmp_path / "linked-lib"
    linked_lib.symlink_to(real_lib, target_is_directory=True)
    linked_service = BinaryService(
        abxbus.EventBus(name="test_binary_request_events_linked_lib_dir"),
        lib_dir=linked_lib,
    )
    linked_provider = linked_service._providers_for_event(
        BinaryRequestEvent(name="tool", binproviders="env"),
    )[0]
    assert linked_provider.install_root == real_lib.resolve() / "env"
    linked_override_event = BinaryRequestEvent(
        name="tool",
        binproviders="env",
        overrides={"env": {"install_root": linked_lib}},
    )
    linked_override_provider = linked_service._binary_for_event(
        linked_override_event,
    ).get_binprovider("env")
    assert linked_override_provider.install_root == real_lib.resolve()
    cached_provider = linked_provider._resolved_provider_from_cache_record(
        {
            "resolved_provider_name": "env",
            "resolved_provider_install_root": str(linked_lib),
            "resolved_provider_bin_dir": str(linked_lib / "bin"),
        },
    )
    assert cached_provider.install_root == real_lib.resolve()
    assert cached_provider.bin_dir == real_lib.resolve() / "bin"

    override_event = BinaryRequestEvent(
        name="tool",
        description="Tool binary",
        binproviders=["pip"],
        lib_dir=tmp_path / "event-lib",
        bin_dir=tmp_path / "event-bin",
        euid=123,
        dry_run=True,
        no_cache=True,
        install_timeout=3,
        version_timeout=4,
    )
    override_provider = lib_service._providers_for_event(override_event)[0]
    assert override_provider.install_root == tmp_path / "event-lib" / "pip"
    assert override_provider.bin_dir == tmp_path / "event-bin"
    assert override_provider.euid == 123
    assert override_provider.dry_run is True
    assert override_provider.install_timeout == 3
    assert override_provider.version_timeout == 4
    assert lib_service._no_cache_for_event(override_event) is True
    assert lib_service._binary_for_event(override_event).description == "Tool binary"

    explicit_root_event = BinaryRequestEvent(
        name="tool",
        binproviders="pip",
        lib_dir=tmp_path / "ignored-lib",
        install_root=tmp_path / "explicit-root",
    )
    explicit_provider = lib_service._providers_for_event(explicit_root_event)[0]
    assert explicit_provider.install_root == tmp_path / "explicit-root"

    defaulted_service = BinaryService(
        abxbus.EventBus(name="test_binary_request_events_binary_defaults"),
        description="Default description",
        min_version="1.2.3",
        postinstall_scripts=False,
        min_release_age=7,
        overrides={"pip": {"install_args": ["default-package"]}},
        extra_env={"DEFAULT_EXTRA_ENV": "default"},
    )
    defaulted_event = BinaryRequestEvent(name="tool", binproviders="pip")
    defaulted_binary = defaulted_service._binary_for_event(defaulted_event)
    assert defaulted_binary.description == "Default description"
    assert defaulted_binary.min_version == SemVer("1.2.3")
    assert defaulted_binary.postinstall_scripts is False
    assert defaulted_binary.min_release_age == 7
    assert defaulted_binary.overrides == {
        "pip": {"install_args": ["default-package"]},
    }
    assert defaulted_service._extra_env_for_event(defaulted_event) == {
        "DEFAULT_EXTRA_ENV": "default",
    }

    event_overrides = BinaryRequestEvent(
        name="tool",
        description="Event description",
        binproviders="pip",
        min_version="2.0.0",
        postinstall_scripts=True,
        min_release_age=3,
        overrides={"pip": {"install_args": ["event-package"]}},
        extra_env={"DEFAULT_EXTRA_ENV": "event", "EVENT_EXTRA_ENV": "event"},
    )
    event_binary = defaulted_service._binary_for_event(event_overrides)
    assert event_binary.description == "Event description"
    assert event_binary.min_version == SemVer("2.0.0")
    assert event_binary.postinstall_scripts is True
    assert event_binary.min_release_age == 3
    assert event_binary.overrides == {
        "pip": {"install_args": ["event-package"]},
    }
    assert defaulted_service._extra_env_for_event(event_overrides) == {
        "DEFAULT_EXTRA_ENV": "event",
        "EVENT_EXTRA_ENV": "event",
    }

    context_event = BinaryRequestEvent(
        name="tool",
        extra_context={
            "plugin_name": "example",
            "binary_id": "binary-123",
            "nested": {"key": "value"},
        },
    )
    assert context_event.extra_context == {
        "plugin_name": "example",
        "binary_id": "binary-123",
        "nested": {"key": "value"},
    }


def test_parallel_cross_provider_cache_checks_do_not_deadlock(
    tmp_path: Path,
) -> None:
    script = """
import asyncio
import sys
import abxbus
from abxpkg.binary_service import BinaryRequestEvent, BinaryService

async def main():
    bus = abxbus.EventBus(name="parallel_cross_provider_cache_checks")
    BinaryService(bus, auto_install=False, lib_dir=sys.argv[1])
    requests = [
        BinaryRequestEvent(name=name, binproviders=providers, auto_install=False)
        for _ in range(8)
        for name, providers in (
            ("node", "env,node,brew,apt"),
            ("postlight-parser", "env,npm"),
        )
    ]
    await asyncio.gather(*(bus.emit(request).now() for request in requests))

asyncio.run(main())
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "lib")],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_binary_request_cache_key_normalizes_inputs(tmp_path: Path) -> None:
    from abxpkg.config import binary_request_cache_key

    request = {"name": "python3", "binproviders": "env"}
    base_key = binary_request_cache_key(
        request,
        default_provider_names=["env"],
        env={"ABXPKG_TMP_CACHE_DIR": "/tmp/first"},
    )
    assert (
        binary_request_cache_key(
            request,
            default_provider_names=["env"],
            env={"ABXPKG_TMP_CACHE_DIR": "/tmp/second"},
        )
        == base_key
    )
    for name in ("ABXPKG_DRY_RUN", "ABXPKG_DEBUG", "ABXPKG_NO_CACHE"):
        assert (
            binary_request_cache_key(
                request,
                default_provider_names=["env"],
                env={name: "False"},
            )
            == base_key
        )
    assert (
        binary_request_cache_key(
            request,
            default_provider_names=["env"],
            env={"ABXPKG_ENV_ROOT": "/opt/alternate-env"},
        )
        != base_key
    )
    assert (
        binary_request_cache_key(
            request,
            default_provider_names=["env"],
            env={"VIRTUAL_ENV": "/opt/alternate-runtime"},
        )
        != base_key
    )
    assert (
        binary_request_cache_key(
            {**request, "overrides": {}},
            default_provider_names=["env"],
            env={},
        )
        == base_key
    )
    assert binary_request_cache_key(
        {
            **request,
            "overrides": {"env": {"min_release_age": 0}},
        },
        default_provider_names=["env"],
        env={},
    ) == binary_request_cache_key(
        {
            **request,
            "overrides": {"env": {"min_release_age": 0.0}},
        },
        default_provider_names=["env"],
        env={},
    )

    real_root = tmp_path / "real-root"
    real_root.mkdir()
    linked_root = tmp_path / "linked-root"
    linked_root.symlink_to(real_root, target_is_directory=True)

    def path_request(root: Path) -> dict[str, object]:
        return {
            "name": str(root / "python"),
            "binproviders": "env",
            "install_root": root / "install",
            "bin_dir": root / "bin",
            "overrides": {
                "env": {
                    "install_root": str(root / "provider"),
                    "abspath": str(root / "python"),
                },
            },
        }

    assert binary_request_cache_key(
        path_request(linked_root),
        default_provider_names=["env"],
        env={},
    ) == binary_request_cache_key(
        path_request(real_root),
        default_provider_names=["env"],
        env={},
    )
    assert binary_request_cache_key(
        {**request, "abspath": "python3"},
        default_provider_names=["env"],
        env={},
    ) != binary_request_cache_key(
        {**request, "abspath": str(Path.cwd() / "python3")},
        default_provider_names=["env"],
        env={},
    )


def test_binary_service_request_projection_uses_effective_service_options(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService
    from abxpkg.config import (
        binary_request_cache_key,
        load_derived_cache,
        save_derived_cache,
    )

    lib_dir = tmp_path / "lib"
    run_id = 0

    async def run(*, dry_run: bool = False) -> None:
        nonlocal run_id
        run_id += 1
        bus = abxbus.EventBus(name=f"test_effective_service_projection_{run_id}")
        BinaryService(
            bus,
            auto_install=False,
            lib_dir=lib_dir,
            min_version="3.0.0",
        )
        await bus.emit(
            BinaryRequestEvent(name="python3", binproviders="env", dry_run=dry_run),
        ).now()
        await bus.wait_until_idle()
        await bus.destroy(clear=False)

    asyncio.run(run())

    projection_keys = {
        key
        for record in load_derived_cache(lib_dir / "env" / "derived.env").values()
        for key in cast(
            dict[str, object],
            record.get("request_exec_projections", {}),
        )
    }
    raw_key = binary_request_cache_key(
        {"name": "python3", "binproviders": "env"},
        default_provider_names=["env"],
    )
    effective_key = binary_request_cache_key(
        {
            "name": "python3",
            "binproviders": "env",
            "min_version": "3.0.0",
        },
        default_provider_names=["env"],
    )

    assert effective_key in projection_keys
    assert raw_key not in projection_keys

    with count_calls(BinaryService._load) as binary_load_calls:
        asyncio.run(run())
    assert binary_load_calls[0] == 0

    cache_before_dry_run = load_derived_cache(lib_dir / "env" / "derived.env")
    asyncio.run(run(dry_run=True))
    assert load_derived_cache(lib_dir / "env" / "derived.env") == cache_before_dry_run

    def request_projections(record: dict[str, Any]) -> dict[str, Any]:
        projections = record.get("request_exec_projections")
        return (
            cast(dict[str, Any], projections) if isinstance(projections, dict) else {}
        )

    cache_path = lib_dir / "env" / "derived.env"
    cache = load_derived_cache(cache_path)
    record = next(
        record
        for record in cache.values()
        if effective_key in request_projections(record)
    )
    projections = request_projections(record)
    projections[effective_key]["validation"]["fingerprint"][0]["mtime_ns"] = 0
    save_derived_cache(cache_path, cache)
    asyncio.run(run())

    refreshed = load_derived_cache(cache_path)
    refreshed_projections = next(
        request_projections(record)
        for record in refreshed.values()
        if effective_key in request_projections(record)
    )
    assert effective_key in refreshed_projections
    assert (
        refreshed_projections[effective_key]["validation"]["fingerprint"][0]["mtime_ns"]
        > 0
    )


# The same interpreter may be launched as python or python3, independently
# of the name declared by the caller.
@pytest.mark.parametrize("name", ["python", "python3"])
def test_binary_service_reuses_binary_and_projection_for_same_launcher(
    tmp_path: Path,
    name: str,
):
    from abxpkg.config import (
        _load_cached_request_projection,
        binary_request_cache_key,
        load_derived_cache,
        save_derived_cache,
    )

    lib = tmp_path / "lib"
    provider = EnvProvider(install_root=lib / "env")
    loaded = provider.load(name)
    assert loaded is not None and loaded.loaded_abspath is not None
    request: dict[str, object] = {"name": name}
    key = binary_request_cache_key(
        request,
        default_provider_names=["env"],
        env=os.environ,
    )
    cache = lib / "env" / "derived.env"

    # Save both real install contexts before combining them. Otherwise the
    # writer updates whichever matching record sorts first by cache hash.
    def save_request(owner: EnvProvider):
        owner.write_cached_request_projection(
            name,
            loaded.loaded_abspath,
            request_key=key,
            exec_provider=owner,
        )
        return load_derived_cache(cache)

    original = save_request(provider)
    save_derived_cache(cache, {})
    projected = EnvProvider(install_root=lib / "env", version_timeout=17)
    link = projected.project_binary(loaded, name)
    assert link is not None and link.samefile(loaded.loaded_abspath)
    combined = {**original, **save_request(projected)}
    assert {record["cache_kind"] for record in combined.values()} == {
        "binary",
        "projection",
    }
    save_derived_cache(cache, combined)

    result = _load_cached_request_projection(lib, request, ["env"])
    assert result is not None
    record, _, path, _ = result
    assert record["cache_kind"] == "binary"
    assert Path(path) == loaded.loaded_abspath

    # A pinned request can only read the exact launcher record. Writing it
    # to whichever equivalent record sorts first causes permanent misses.
    for launcher in (loaded.loaded_abspath, link):
        if launcher.name != name:
            # The named install alone cannot authorize an unrelated alias.
            assert (
                _load_cached_request_projection(
                    lib,
                    {"name": str(launcher)},
                    ["env"],
                )
                is None
            )
        request = {"name": str(launcher), "min_version": "3.0"}
        provider.write_cached_request_projection(
            name,
            launcher,
            request_key=binary_request_cache_key(
                request,
                default_provider_names=["env"],
            ),
            exec_provider=provider,
        )
        result = _load_cached_request_projection(lib, request, ["env"])
        assert result is not None
        assert result[0]["abspath"] == str(launcher)


@pytest.mark.parametrize("install_by_name", [False, True])
@pytest.mark.parametrize("hydrate_binary_env", [False, True])
def test_binary_service_reuses_absolute_path_request_projection(
    tmp_path: Path,
    install_by_name: bool,
    hydrate_binary_env: bool,
) -> None:
    # Images install by name before runners hydrate absolute paths. Testing only
    # absolute -> absolute missed that first runner request and its selector env
    # change, allowing every crawl to repeat expensive version/hash probes.
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    lib_dir = tmp_path / "lib"
    provider = EnvProvider(install_root=lib_dir / "env")
    loaded = provider.load("python3")
    assert loaded is not None
    projected_path = provider.project_binary(loaded, "python3")
    assert projected_path is not None

    run_id = 0

    async def run() -> None:
        nonlocal run_id
        run_id += 1
        bus = abxbus.EventBus(name=f"test_absolute_request_projection_{run_id}")
        BinaryService(bus, auto_install=False, lib_dir=lib_dir)
        name = "python3" if install_by_name and run_id == 1 else str(projected_path)
        await bus.emit(
            BinaryRequestEvent(
                name=name,
                binproviders="env",
                base_env={**os.environ, "PYTHON3_BINARY": name}
                if hydrate_binary_env
                else None,
            ),
        ).now()
        await bus.wait_until_idle()
        await bus.destroy(clear=False)

    asyncio.run(run())

    with count_calls(BinaryService._load) as binary_load_calls:
        asyncio.run(run())

    assert binary_load_calls[0] == 0


@pytest.mark.parametrize("same_path", [True, False])
def test_named_request_with_hydrated_binary_selector(
    tmp_path: Path,
    same_path: bool,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    lib = tmp_path / "lib"
    provider = EnvProvider(install_root=lib / "env")
    loaded = provider.load("python3")
    assert loaded is not None
    projected = provider.project_binary(loaded, "python3")
    assert projected is not None
    # Another path to the same interpreter could select another virtualenv.
    other = tmp_path / "python3"
    other.symlink_to(projected)

    async def run(selector: Path | None) -> None:
        bus = abxbus.EventBus(name="test_named_request_selector")
        BinaryService(bus, auto_install=False, lib_dir=lib)
        env = dict(os.environ)
        env.pop("PYTHON3_BINARY", None)
        if selector:
            env["PYTHON3_BINARY"] = str(selector)
        request = BinaryRequestEvent(name="python3", binproviders="env", base_env=env)
        await bus.emit(request).now()
        await bus.wait_until_idle()
        await request.event_results_list(raise_if_none=False)
        await bus.destroy(clear=False)

    asyncio.run(run(None))
    with count_calls(BinaryService._load) as loads:
        asyncio.run(run(projected if same_path else other))
    assert loads[0] == (0 if same_path else 1)


def test_binary_service_reuses_normalized_absolute_path_request_projection(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    lib_dir = tmp_path / "lib"
    provider = EnvProvider(install_root=lib_dir / "env")
    loaded = provider.load("python3")
    assert loaded is not None
    projected_path = provider.project_binary(loaded, "python3")
    assert projected_path is not None
    requested_path = (
        projected_path.parent / ".." / projected_path.parent.name / projected_path.name
    )

    run_id = 0

    async def run() -> None:
        nonlocal run_id
        run_id += 1
        bus = abxbus.EventBus(name=f"test_normalized_request_projection_{run_id}")
        BinaryService(bus, auto_install=False, lib_dir=lib_dir)
        await bus.emit(
            BinaryRequestEvent(
                name=str(requested_path),
                binproviders="env",
            ),
        ).now()
        await bus.wait_until_idle()
        await bus.destroy(clear=False)

    asyncio.run(run())

    with count_calls(BinaryService._load) as binary_load_calls:
        asyncio.run(run())

    assert binary_load_calls[0] == 0


def test_binary_event_env_does_not_prepend_shared_host_projections(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    runtime_bin = str(Path(sys.executable).parent)

    async def run() -> BinaryEvent:
        bus = abxbus.EventBus(name="test_binary_event_env_keeps_caller_runtime")
        BinaryService(bus, lib_dir=tmp_path / "lib", auto_install=False)
        request = await bus.emit(
            BinaryRequestEvent(
                name="python3",
                binproviders="env",
                base_env={"PATH": f"{runtime_bin}{os.pathsep}{os.defpath}"},
            ),
        ).now()
        event = await bus.find(
            BinaryEvent,
            child_of=request,
            past=True,
            future=False,
            name="python3",
        )
        assert isinstance(event, BinaryEvent)
        return event

    event = asyncio.run(run())

    assert event.env["PATH"].split(os.pathsep)[0] == runtime_bin


def test_binary_cache_service_emits_cached_binary_before_resolver(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import (
        BinaryCacheService,
        BinaryEvent,
        JSONFileBinaryCacheBackend,
        BinaryRequestEvent,
    )

    cached_binary = _real_python_binary(tmp_path)
    cached_path = cached_binary.loaded_abspath
    assert cached_path is not None
    cached_binary.env = {"CACHED_ENV": "1"}
    backend = JSONFileBinaryCacheBackend(tmp_path / "binary-cache.json")
    backend.set(BinaryRequestEvent(name="python"), cached_binary)

    async def run() -> tuple[Any, BinaryEvent, list[Any]]:
        from abxpkg.binary_service import BinaryService

        bus = abxbus.EventBus(name="test_binary_cache_service_hit")
        BinaryCacheService(bus, backend=backend)
        BinaryService(bus, auto_install=False)

        request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
                extra_context={
                    "plugin_name": "cache-plugin",
                    "nested": {"key": "value"},
                },
            ),
        ).now()
        event = await bus.find(
            BinaryEvent,
            child_of=request,
            past=True,
            future=False,
            name="python",
        )
        assert isinstance(event, BinaryEvent)
        return request, event, await request.event_results_list()

    request, event, results = asyncio.run(run())

    assert results == [str(cached_path), str(cached_path)]
    assert event.abspath == str(cached_path)
    assert event.version == str(cached_binary.loaded_version)
    assert event.sha256 == cached_binary.loaded_sha256
    assert event.binproviders == "env"
    assert event.binprovider == "env"
    assert event.env == {"CACHED_ENV": "1"}
    assert event.extra_context == request.extra_context
    assert event.extra_context is not request.extra_context
    persisted = backend.get(request)
    assert persisted is not None
    assert persisted.loaded_abspath == cached_path
    assert backend.path.is_file()


def test_binary_cache_service_stores_resolved_binary_event(tmp_path: Path) -> None:
    from abxpkg.binary_service import (
        BinaryCacheService,
        JSONFileBinaryCacheBackend,
        BinaryRequestEvent,
        BinaryService,
    )

    backend = JSONFileBinaryCacheBackend(tmp_path / "binary-cache.json")

    async def run() -> tuple[Any, Binary]:
        bus = abxbus.EventBus(name="test_binary_cache_service_stores_event")
        BinaryCacheService(bus, backend=backend)
        BinaryService(bus, auto_install=False)
        request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
                extra_context={"binary_id": "python-cache"},
            ),
        ).now()
        await request.event_results_list()
        cached = backend.get(request)
        assert cached is not None
        return request, cached

    request, cached = asyncio.run(run())

    assert cached.name == "python"
    assert cached.loaded_abspath is not None
    assert cached.loaded_version is not None
    assert cached.loaded_binprovider is not None
    assert cached.loaded_binprovider.name == "env"
    assert cached.model_extra
    assert "env" in cached.model_extra
    assert "extra_context" not in cached.model_extra
    assert request.extra_context == {"binary_id": "python-cache"}


def test_binary_service_projects_managed_uv_install_through_env_bin(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import (
        BinaryEvent,
        BinaryRequestEvent,
        BinaryService,
    )

    lib = tmp_path / "lib"
    package_root = lib / "uv" / "packages" / "forum-dl"
    projected_entrypoint = lib / "env" / "bin" / "forum-dl"
    managed_entrypoint = package_root / "venv" / "bin" / "forum-dl"

    async def run(bus_name: str, *, no_cache: bool = False) -> tuple[Any, BinaryEvent]:
        bus = abxbus.EventBus(name=bus_name)
        BinaryService(bus)
        request = await bus.emit(
            BinaryRequestEvent(
                name="forum-dl",
                binproviders="env,uv",
                lib_dir=lib,
                min_release_age=3,
                no_cache=no_cache,
                overrides={
                    "uv": {
                        "install_root": str(package_root),
                        "install_args": [
                            "--no-deps",
                            "forum-dl",
                            "chardet==5.2.0",
                            "pydantic==2.12.3",
                            "pydantic-core==2.41.4",
                            "typing-extensions>=4.14.1",
                            "annotated-types>=0.6.0",
                            "typing-inspection>=0.4.2",
                            "beautifulsoup4",
                            "soupsieve",
                            "lxml",
                            "requests",
                            "urllib3",
                            "certifi",
                            "idna",
                            "charset-normalizer",
                            "tenacity",
                            "python-dateutil",
                            "six",
                            "html2text",
                            "warcio",
                        ],
                        "postinstall_scripts": True,
                    },
                },
            ),
        ).now()
        await request.event_results_list()
        event = await bus.find(
            BinaryEvent,
            child_of=request,
            past=True,
            future=False,
            name="forum-dl",
        )
        assert isinstance(event, BinaryEvent)
        await bus.destroy(clear=False)
        return request, event

    _, event = asyncio.run(
        run("test_binary_service_projects_uv_via_env_first", no_cache=True),
    )

    assert event.abspath == str(projected_entrypoint)
    assert event.binprovider == "uv"
    assert projected_entrypoint.is_symlink()
    assert projected_entrypoint.resolve() == managed_entrypoint
    assert os.access(managed_entrypoint, os.X_OK)

    asyncio.run(run("test_binary_service_projects_uv_via_env_prime_cache"))

    with count_calls(BinaryService._load) as binary_load_calls:
        started_at = time.perf_counter()
        try:
            _, cached_event = asyncio.run(
                run("test_binary_service_projects_uv_via_env_cached"),
            )
        finally:
            elapsed = time.perf_counter() - started_at

    assert cached_event.abspath == event.abspath
    assert binary_load_calls[0] == 0
    assert elapsed < 0.1


def test_binary_cache_service_invalidates_stale_cached_binary(tmp_path: Path) -> None:
    from abxpkg.binary_service import (
        BinaryCacheService,
        JSONFileBinaryCacheBackend,
        BinaryRequestEvent,
    )

    stale_binary = _real_python_binary(tmp_path)
    assert stale_binary.loaded_abspath is not None
    missing_path = tmp_path / "cached-python"
    missing_path.symlink_to(stale_binary.loaded_abspath)
    stale_binary = stale_binary.model_copy(update={"loaded_abspath": missing_path})
    backend = JSONFileBinaryCacheBackend(tmp_path / "binary-cache.json")
    cache_request = BinaryRequestEvent(name="python")
    backend.set(cache_request, stale_binary)
    missing_path.unlink()

    async def run() -> list[Any]:
        bus = abxbus.EventBus(name="test_binary_cache_service_invalidates")
        BinaryCacheService(bus, backend=backend)
        request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
                auto_install=False,
            ),
        ).now()
        return await request.event_results_list(raise_if_none=False)

    results = asyncio.run(run())

    assert results == []
    assert backend.get(cache_request) is None


def test_binary_service_emits_resolved_event_for_same_request(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    async def run() -> tuple[BinaryRequestEvent, BinaryEvent, list[Any]]:
        bus = abxbus.EventBus(name="test_binary_service_same_request_event")
        BinaryService(bus, auto_install=False, lib_dir=tmp_path / "service")

        request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
            ),
        ).now()
        event = await bus.find(
            BinaryEvent,
            child_of=request,
            past=True,
            future=False,
            name="python",
        )
        assert isinstance(event, BinaryEvent)
        return request, event, await request.event_results_list()

    request, event, results = asyncio.run(run())

    assert Path(event.abspath).exists()
    assert event.event_parent_id == request.event_id
    assert results == [event.abspath]


def test_binary_service_scopes_events_to_their_real_requests(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    async def run() -> tuple[
        BinaryRequestEvent,
        BinaryEvent,
        BinaryRequestEvent,
        BinaryEvent,
    ]:
        bus = abxbus.EventBus(name="test_binary_service_request_scoping")
        BinaryService(bus, auto_install=False, lib_dir=tmp_path / "resolved")
        first_request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
            ),
        ).now()
        first_event = await bus.find(
            BinaryEvent,
            child_of=first_request,
            past=True,
            future=False,
            name="python",
        )
        assert isinstance(first_event, BinaryEvent)
        second_request = await bus.emit(
            BinaryRequestEvent(
                name="python3",
                binproviders="env",
            ),
        ).now()
        second_event = await bus.find(
            BinaryEvent,
            child_of=second_request,
            past=True,
            future=False,
            name="python3",
        )
        assert isinstance(second_event, BinaryEvent)
        return first_request, first_event, second_request, second_event

    first_request, first_event, second_request, second_event = asyncio.run(run())

    assert first_event.event_parent_id == first_request.event_id
    assert second_event.event_parent_id == second_request.event_id
    assert first_event.event_parent_id != second_event.event_parent_id
    assert Path(first_event.abspath).exists()
    assert Path(second_event.abspath).exists()


def test_binary_service_allows_parallel_installs_for_different_provider_roots(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    async def run() -> tuple[list[Any], list[Any]]:
        bus = abxbus.EventBus(name="test_binary_service_parallel_installs")
        service = BinaryService(bus)
        requests = [
            bus.emit(
                BinaryRequestEvent(
                    name="black",
                    binproviders="pip",
                    install_root=tmp_path / "black-root",
                    postinstall_scripts=True,
                    min_release_age=3,
                    overrides={"pip": {"install_args": ["black"]}},
                ),
            ),
            bus.emit(
                BinaryRequestEvent(
                    name="isort",
                    binproviders="pip",
                    install_root=tmp_path / "isort-root",
                    postinstall_scripts=True,
                    min_release_age=3,
                    overrides={"pip": {"install_args": ["isort"]}},
                ),
            ),
        ]
        assert service._install_semaphore_name(
            requests[0],
        ) != service._install_semaphore_name(
            requests[1],
        )
        await asyncio.gather(*(request.now() for request in requests))
        return (
            await requests[0].event_results_list(),
            await requests[1].event_results_list(),
        )

    black_results, isort_results = asyncio.run(run())
    assert len(black_results) == 1 and Path(black_results[0]).exists()
    assert len(isort_results) == 1 and Path(isort_results[0]).exists()


def test_binary_service_serializes_installs_for_same_provider_root(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    async def run() -> tuple[list[Any], list[Any]]:
        bus = abxbus.EventBus(name="test_binary_service_serial_installs")
        BinaryService(bus, install_root=tmp_path / "shared-pip-root")
        requests = [
            bus.emit(
                BinaryRequestEvent(
                    name="black",
                    binproviders="pip",
                    postinstall_scripts=True,
                    min_release_age=3,
                    overrides={"pip": {"install_args": ["black"]}},
                ),
            ),
            bus.emit(
                BinaryRequestEvent(
                    name="isort",
                    binproviders="pip",
                    postinstall_scripts=True,
                    min_release_age=3,
                    overrides={"pip": {"install_args": ["isort"]}},
                ),
            ),
        ]

        await asyncio.gather(*(request.now() for request in requests))
        return (
            await requests[0].event_results_list(),
            await requests[1].event_results_list(),
        )

    black_results, isort_results = asyncio.run(run())
    assert len(black_results) == 1 and Path(black_results[0]).exists()
    assert len(isort_results) == 1 and Path(isort_results[0]).exists()
    assert Path(black_results[0]).is_relative_to(tmp_path / "shared-pip-root")
    assert Path(isort_results[0]).is_relative_to(tmp_path / "shared-pip-root")


def test_binary_service_rechecks_same_request_after_install_semaphore(
    tmp_path: Path,
) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    async def run() -> tuple[list[Any], list[Any]]:
        bus = abxbus.EventBus(name="test_binary_service_same_root_race")
        BinaryService(bus, install_root=tmp_path / "shared-root")
        first = bus.emit(
            BinaryRequestEvent(
                name="black",
                binproviders="pip",
                postinstall_scripts=True,
                min_release_age=3,
                overrides={"pip": {"install_args": ["black"]}},
            ),
        )
        second = bus.emit(
            BinaryRequestEvent(
                name="black",
                binproviders="pip",
                postinstall_scripts=True,
                min_release_age=3,
                overrides={"pip": {"install_args": ["black"]}},
            ),
        )

        await asyncio.gather(first.now(), second.now())
        return await first.event_results_list(), await second.event_results_list()

    first_results, second_results = asyncio.run(run())

    assert first_results == second_results
    assert len(first_results) == 1
    assert Path(first_results[0]).exists()


def test_binary_service_failed_install_raises_from_handler(tmp_path: Path) -> None:
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService
    from abxpkg.exceptions import BinaryInstallError

    async def run() -> None:
        bus = abxbus.EventBus(name="test_binary_service_failed_install")
        BinaryService(bus, install_root=tmp_path / "pip-root")
        request = await bus.emit(
            BinaryRequestEvent(
                name="abxpkg-package-that-does-not-exist",
                binproviders="pip",
                overrides={
                    "pip": {
                        "install_args": ["abxpkg-package-that-does-not-exist"],
                    },
                },
            ),
        ).now()

        errors = [
            result.error
            for result in request.event_results.values()
            if isinstance(result.error, BinaryInstallError)
        ]
        assert len(errors) == 1
        with pytest.raises(BinaryInstallError):
            await request.event_results_list()

    asyncio.run(run())


def test_binary_service_loads_env_binary_from_request() -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    async def run() -> tuple[BinaryRequestEvent, BinaryEvent]:
        bus = abxbus.EventBus(name="test_binary_service_loads_env_binary_from_request")
        BinaryService(bus, auto_install=False)

        request = await bus.emit(
            BinaryRequestEvent(
                name="python",
                binproviders="env",
                description="Python interpreter",
                base_env={"ABXPKG_BINARY_SERVICE_TEST": "base"},
                extra_env={"ABXPKG_BINARY_SERVICE_TEST_EXTRA": "extra"},
                extra_context={
                    "plugin_name": "python-plugin",
                    "binary_id": "python-binary",
                    "machine_id": "machine-123",
                },
            ),
        ).now()

        event = await bus.find(BinaryEvent, past=True, future=False, name="python")
        assert isinstance(event, BinaryEvent)
        assert await request.event_results_list() == [event.abspath]
        return request, event

    request, event = asyncio.run(run())

    assert Path(event.abspath).exists()
    assert event.version
    assert event.binproviders == "env"
    assert event.binprovider == "env"
    assert event.description == "Python interpreter"
    assert event.env["ABXPKG_BINARY_SERVICE_TEST"] == "base"
    assert event.env["ABXPKG_BINARY_SERVICE_TEST_EXTRA"] == "extra"
    assert event.extra_context == {
        "plugin_name": "python-plugin",
        "binary_id": "python-binary",
        "machine_id": "machine-123",
    }
    assert event.extra_context == request.extra_context
    assert event.extra_context is not request.extra_context
    assert event.extra_context["machine_id"] == request.extra_context["machine_id"]


def test_binary_service_installs_real_pip_binary_from_request(tmp_path: Path) -> None:
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    async def run() -> BinaryEvent:
        bus = abxbus.EventBus(
            name="test_binary_service_installs_real_pip_binary_from_request",
        )
        BinaryService(bus, install_root=tmp_path / "pip-root")

        request = await bus.emit(
            BinaryRequestEvent(
                name="black",
                binproviders="pip",
                postinstall_scripts=True,
                min_release_age=3,
                overrides={
                    "pip": {
                        "install_args": ["black"],
                    },
                },
            ),
        ).now()

        event = await bus.find(BinaryEvent, past=True, future=False, name="black")
        assert isinstance(event, BinaryEvent)
        assert await request.event_results_list() == [event.abspath]
        return event

    event = asyncio.run(run())

    assert Path(event.abspath).exists()
    assert event.version
    assert event.binproviders == "pip"
    assert event.binprovider == "pip"
    assert event.env.get("VIRTUAL_ENV")
    assert "PYTHONPATH" in event.env


def test_file_cache_checks_request_and_launcher(tmp_path: Path):
    from abxpkg.binary_service import BinaryRequestEvent, JSONFileBinaryCacheBackend

    installed = _real_python_binary(tmp_path)
    assert installed.loaded_abspath
    path = tmp_path / "python"
    path.symlink_to(installed.loaded_abspath)
    binary = installed.model_copy(update={"loaded_abspath": path})
    request = BinaryRequestEvent(name="python", lib_dir=tmp_path)
    backend = JSONFileBinaryCacheBackend(tmp_path / "binary-cache.json")
    backend.set(request, binary)
    assert backend.get(request) is not None
    for change in (
        {"binproviders": "uv"},
        {"lib_dir": tmp_path / "other"},
        {"min_version": "3.12"},
        {"base_env": {"PATH": str(tmp_path)}},
        {"no_cache": True},
    ):
        assert backend.get(request.model_copy(update=change)) is None
    path.unlink()
    path.symlink_to(Path("/bin/sh").resolve())
    assert backend.get(request) is None


def test_binary_service_reuses_exact_launcher_with_shared_target(tmp_path: Path):
    from abxpkg.binary_service import BinaryRequestEvent, BinaryService

    # Two venv launchers can resolve to one interpreter but select different
    # runtimes. Each absolute request needs a projection on its own record.
    lib = tmp_path / "lib"
    launchers = [tmp_path / directory / "python3" for directory in ("bin", "venv/bin")]
    for launcher in launchers:
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(sys.executable)

    from abxpkg.config import binary_request_cache_key

    assert len(
        {
            binary_request_cache_key(
                {"name": str(path)},
                default_provider_names=["env"],
            )
            for path in launchers
        },
    ) == len(launchers)

    async def run(launcher: Path) -> None:
        bus = abxbus.EventBus(name="test_exact_launcher")
        BinaryService(bus, auto_install=False, lib_dir=lib)
        request = BinaryRequestEvent(name=str(launcher), binproviders="env")
        await bus.emit(request).now()
        await bus.wait_until_idle()
        assert await request.event_result() == str(launcher)
        await bus.destroy(clear=False)

    for launcher in launchers:
        asyncio.run(run(launcher))
    with count_calls(BinaryService._load) as loads:
        for launcher in launchers:
            asyncio.run(run(launcher))
    assert loads[0] == 0


def test_explicit_host_binary_uses_its_own_environment(tmp_path: Path):
    from abxpkg.binary_service import BinaryEvent, BinaryRequestEvent, BinaryService

    lib = tmp_path / "lib"
    venv = lib / "uv" / "venv"
    subprocess.run(["uv", "venv", "--python", sys.executable, str(venv)], check=True)

    async def run() -> None:
        bus = abxbus.EventBus(name="explicit_host_binary")
        BinaryService(bus, auto_install=False, lib_dir=lib)
        request = BinaryRequestEvent(name=sys.executable, binproviders="env,uv")
        await bus.emit(request).now()
        await bus.wait_until_idle()
        event = await bus.find(BinaryEvent, child_of=request, past=True, future=False)
        await bus.destroy(clear=False)
        assert isinstance(event, BinaryEvent)
        assert event.abspath == sys.executable
        # Discovery candidates can own wheels for a different Python minor.
        # A pinned host launcher must keep its own imports, including on hits.
        assert str(venv) not in event.env.get("PYTHONPATH", "")
        assert event.env.get("VIRTUAL_ENV") != str(venv)

    asyncio.run(run())
    with count_calls(BinaryService._load) as loads:
        asyncio.run(run())
    assert loads[0] == 0
