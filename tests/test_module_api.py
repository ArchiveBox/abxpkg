import abxpkg
import subprocess
import sys
import json
import os
from pathlib import Path
from abxpkg import EnvProvider
from abxpkg.__init__ import _PROVIDER_NAME_PRIORITY, _provider_class


class TestModuleApi:
    def test_plain_cli_load_does_not_import_rich_rendering(self, tmp_path):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from abxpkg.cli import main
sys.argv = ['abxpkg', 'load', 'python', '--binproviders', 'env', '--lib', sys.argv[1]]
try:
    main()
except SystemExit as error:
    assert error.code == 0
assert 'rich.highlighter' not in sys.modules
assert 'rich.logging' not in sys.modules
""",
                str(tmp_path / "lib"),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "(env) python" in result.stdout

    def test_cli_help_does_not_import_provider_validation(self):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from abxpkg.cli import main
sys.argv = ['abxpkg', '--help']
try:
    main()
except SystemExit as error:
    assert error.code == 0
assert 'pydantic' not in sys.modules
assert 'abxpkg.binprovider' not in sys.modules
assert 'tomllib' not in sys.modules
""",
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Manage binaries" in result.stdout
        assert "install" in result.stdout

    def test_provider_discovery_preserves_python_import_path(self, tmp_path):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import sys
from pathlib import Path
from abxpkg import EnvProvider, UvProvider, PipProvider, NpmProvider
original = list(sys.path)
for provider_class in (UvProvider, PipProvider, NpmProvider):
    provider = provider_class(install_root=Path(sys.argv[1]) / provider_class.__name__)
    provider.setup_PATH()
    assert str(provider.bin_dir) in provider.PATH.split(':')
    assert sys.path == original, (provider.name, sys.path, original)
provider = EnvProvider(install_root=Path(sys.argv[1]) / 'env')
loaded = provider.load('python')
assert loaded is not None
assert sys.path == original, (sys.path, original)
result = loaded.exec(cmd=['-c', 'import sys; print(sys.version_info.major)'])
assert result.returncode == 0, result.stderr
assert result.stdout.strip() == '3'
""",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_override_schema_does_not_share_values_or_evaluate_callables(
        self,
        tmp_path,
    ):
        from abxpkg import UvProvider

        # These are real public override handlers. Their results depend on the
        # receiving instance and current caller data, not schema-build time.
        arguments = ["--upgrade"]

        def install_args(provider, bin_name):
            return [*arguments, f"{bin_name}=={provider.install_timeout}"]

        overrides = {
            "yt-dlp": {"install_args": install_args},
            "cowsay": {"install_args": ["cowsay"]},
        }
        first = UvProvider(
            install_root=tmp_path / "first",
            overrides=overrides,
            install_timeout=10,
        )
        second = UvProvider(
            install_root=tmp_path / "second",
            overrides=overrides,
            install_timeout=20,
        )
        assert first.overrides["yt-dlp"]["install_args"] is install_args
        assert second.overrides["yt-dlp"]["install_args"] is install_args
        assert first.get_install_args("yt-dlp", no_cache=True) == (
            "--upgrade",
            "yt-dlp==10",
        )
        assert second.get_install_args("yt-dlp", no_cache=True) == (
            "--upgrade",
            "yt-dlp==20",
        )
        arguments[:] = ["--reinstall"]
        assert first.get_install_args("yt-dlp", no_cache=True) == (
            "--reinstall",
            "yt-dlp==10",
        )
        bound = second.default_install_args_handler
        third = UvProvider(
            install_root=tmp_path / "third",
            overrides={"cowsay": {"install_args": bound}},
        )
        assert third.overrides["cowsay"]["install_args"] is bound
        assert third.get_install_args("cowsay", no_cache=True) == tuple(
            second.default_install_args_handler("cowsay"),
        )

        first_args = first.overrides["cowsay"]["install_args"]
        assert isinstance(first_args, list)
        first_args.append("--upgrade")
        first.overrides["cowsay"]["install_timeout"] = 30
        first.overrides["git"] = {"install_args": ["git"]}
        assert second.get_install_args("cowsay", no_cache=True) == ("cowsay",)
        assert "install_timeout" not in second.overrides["cowsay"]
        assert "git" not in second.overrides
        assert overrides["cowsay"] == {"install_args": ["cowsay"]}
        assert "git" not in overrides

        # Provider defaults include nested mutable dictionaries too. Mutating
        # one must not change an existing peer or a subsequently built instance.
        default = UvProvider(install_root=tmp_path / "default")
        peer = UvProvider(install_root=tmp_path / "peer")
        default.overrides["*"]["install_timeout"] = 40
        default.overrides["cowsay"] = {"install_args": []}
        later = UvProvider(install_root=tmp_path / "later")
        for provider in (peer, later):
            assert "install_timeout" not in provider.overrides["*"]
            assert "cowsay" not in provider.overrides

    def test_provider_import_reuses_override_schema(self, tmp_path):
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                """
import cProfile
import sys
from pathlib import Path
profile = cProfile.Profile()
profile.enable()
from abxpkg import ALL_PROVIDERS
providers = [provider(install_root=Path(sys.argv[1]) / provider.__name__)
             for provider in ALL_PROVIDERS]
profile.disable()
builds = sum(call.callcount for call in profile.getstats()
             if getattr(call.code, 'co_name', None) == '_typed_dict_schema')
# Import the actual provider classes in a fresh process. Their shared overrides
# must not regenerate the same TypedDict schema once per provider.
assert builds < len(providers), (builds, len(providers))
for provider in providers:
    restored = type(provider).model_validate_json(provider.model_dump_json(round_trip=True))
    assert restored.model_dump(round_trip=True) == provider.model_dump(round_trip=True)
""",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_override_schema_preserves_custom_provider_configuration(self):
        import pytest
        from pydantic import (
            ConfigDict,
            Field,
            TypeAdapter,
            ValidationError,
            create_model,
        )
        from abxpkg import UvProvider
        from abxpkg.binprovider import BinProviderOverrides, HandlerDict

        strict = create_model(
            "StrictUvProvider",
            __base__=UvProvider,
            __config__=ConfigDict(strict=True, defer_build=True),
        )
        permissive = create_model(
            "ExtraUvProvider",
            __base__=UvProvider,
            __config__=ConfigDict(extra="allow"),
        )
        aliased = create_model(
            "AliasUvProvider",
            __base__=UvProvider,
            __config__=ConfigDict(alias_generator=str.upper),
        )
        arguments = {"overrides": {"git": {"install_timeout": "3"}}}
        for _ in range(2):
            with pytest.raises(ValidationError):
                strict.model_validate(arguments)
            assert (
                UvProvider(**arguments).model_dump(round_trip=True)["overrides"]["git"][
                    "install_timeout"
                ]
                == 3
            )
            assert (
                strict.model_validate(arguments, strict=False).model_dump(
                    round_trip=True,
                )["overrides"]["git"]["install_timeout"]
                == 3
            )
            assert (
                aliased(OVERRIDES={"git": {"INSTALL_TIMEOUT": 4}}).model_dump(
                    round_trip=True,
                )["overrides"]["git"]["install_timeout"]
                == 4
            )
            extra = permissive(overrides={"git": {"custom": "retained"}})
            assert (
                extra.model_dump(round_trip=True)["overrides"]["git"]["custom"]
                == "retained"
            )
            with pytest.raises(ValidationError):
                UvProvider(overrides={"git": {"custom": "rejected"}})

        class ExtendedHandlerDict(HandlerDict, total=False):
            custom: int

        extended = create_model(
            "ExtendedUvProvider",
            __base__=UvProvider,
            overrides=(dict[str, ExtendedHandlerDict], {}),
        )
        assert (
            extended(overrides={"git": {"custom": "5"}}).model_dump(round_trip=True)[
                "overrides"
            ]["git"]["custom"]
            == 5
        )
        # Standalone uses inherit their own adapter configuration, never the
        # configuration left behind by the most recently imported provider.
        adapter = TypeAdapter(dict[str, HandlerDict], config=ConfigDict(extra="allow"))
        assert adapter.validate_python({"git": {"custom": "retained"}}) == {
            "git": {"custom": "retained"},
        }

        options = create_model(
            "ProviderOptions",
            __config__=ConfigDict(extra="allow", defer_build=True),
            overrides=(dict[str, ExtendedHandlerDict], {}),
        )
        nested = create_model(
            "ConfiguredUvProvider",
            __base__=UvProvider,
            options=(options, ...),
        )
        assert nested(
            options={"overrides": {"git": {"custom": 6, "other": "nested"}}},
        ).model_dump(round_trip=True)["options"]["overrides"] == {
            "git": {"custom": 6, "other": "nested"},
        }
        constrained = create_model(
            "ConstrainedUvProvider",
            __base__=UvProvider,
            overrides=(BinProviderOverrides, Field(min_length=1)),
        )
        with pytest.raises(ValidationError):
            constrained(overrides={})
        assert (
            constrained(overrides={"git": {"install_timeout": 3}}).model_dump(
                round_trip=True,
            )["overrides"]["git"]["install_timeout"]
            == 3
        )
        assert (
            constrained.model_json_schema()["properties"]["overrides"]["minProperties"]
            == 1
        )

    def test_built_wheel_preserves_discovery_metadata(self, tmp_path):
        repository = Path(__file__).resolve().parents[1]
        dist = tmp_path / "dist"
        installed = tmp_path / "installed"
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(dist)],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        )
        (wheel,) = dist.glob("*.whl")
        subprocess.run(
            # Workspace dependency overrides must not replace the built wheel
            # with another release while checking the distributed artifact.
            [
                "uv",
                "pip",
                "install",
                "--no-config",
                "--python",
                sys.executable,
                "--target",
                str(installed),
                "--no-deps",
                str(wheel),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        # Install the actual wheel, outside the source checkout. Its mappings
        # must match source discovery without rereading provider source files.
        code = """
import cProfile, json, sys
profile = cProfile.Profile()
profile.enable()
import abxpkg
assert abxpkg.__file__.startswith(sys.argv[1]), abxpkg.__file__
assert abxpkg._PROVIDER_CLASS_NAMES_BY_NAME_CACHE is None
metadata = [abxpkg.__all__, abxpkg._provider_class_names_by_name(), abxpkg._provider_class_literal_fields_by_name()]
assert abxpkg._PROVIDER_CLASS_NAMES_BY_NAME_CACHE is not None
profile.disable()
assert not any(getattr(call.code, 'co_name', None) == 'literal_eval' for call in profile.getstats())
print(json.dumps(metadata))
"""
        env = {**os.environ, "PYTHONPATH": str(installed)}
        result = subprocess.run(
            [sys.executable, "-c", code, str(installed)],
            cwd=tmp_path,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        expected = [
            abxpkg.__all__,
            abxpkg._provider_class_names_by_name(),
            abxpkg._provider_class_literal_fields_by_name(),
        ]
        assert json.loads(result.stdout) == json.loads(json.dumps(expected))
        help_result = subprocess.run(
            [str(installed / "bin" / "abxpkg"), "--help"],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert help_result.returncode == 0, help_result.stderr
        assert "Manage binaries" in help_result.stdout

    def test_empty_uv_discovery_does_not_inspect_package_metadata(self, tmp_path):
        # An empty provider root has no distributions to inspect. Exercise the
        # real cold loader before pytest's other providers populate sys.modules.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import cProfile, sys; from pathlib import Path; from abxpkg import UvProvider; "
                "provider = UvProvider(install_root=Path(sys.argv[1])); "
                "profile = cProfile.Profile(); "
                "assert profile.runcall(provider.load, 'abxpkg-missing-test-binary') is None; "
                "assert not any(getattr(call.code, 'co_name', None) == 'distributions' for call in profile.getstats()); "
                "assert 'packaging.requirements' not in sys.modules; "
                "assert 'abxpkg.binary' not in sys.modules",
                str(tmp_path / "uv"),
            ],
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr

    def test_provider_construction_does_not_import_download_clients(self):
        # A fresh interpreter exposes import costs that pytest's provider and
        # network fixtures have already paid before collecting this test.
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, abxpkg; "
                "providers = [cls() for cls in abxpkg.ALL_PROVIDERS]; "
                "assert [p.name for p in providers] == list(abxpkg.ALL_PROVIDER_NAMES); "
                "assert 'urllib.request' not in sys.modules; "
                "assert 'tarfile' not in sys.modules",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr

    def test_public_exports_are_available_directly_and_by_wildcard_import(self):
        public_names = abxpkg.__all__
        namespace = {}
        exec("from abxpkg import *", namespace)

        assert isinstance(public_names, list)
        assert "EnvProvider" in public_names
        assert namespace["EnvProvider"] is EnvProvider

    def test_provider_class_normalization_accepts_classes_and_instances(self):
        normalized_from_class = _provider_class(EnvProvider)
        normalized_from_instance = _provider_class(
            EnvProvider(postinstall_scripts=True, min_release_age=3),
        )

        assert normalized_from_class is EnvProvider
        assert normalized_from_instance is EnvProvider
        assert normalized_from_instance.model_fields["name"].default == "env"
        assert normalized_from_instance.__name__ == "EnvProvider"

    def test_mixed_provider_entries_produce_valid_names_class_names_and_classes(self):
        providers = [
            EnvProvider,
            EnvProvider(postinstall_scripts=True, min_release_age=3),
        ]

        provider_names = [
            _provider_class(provider).model_fields["name"].default
            for provider in providers
        ]
        provider_class_names = [
            _provider_class(provider).__name__ for provider in providers
        ]
        provider_class_by_name = {
            _provider_class(provider).model_fields["name"].default: _provider_class(
                provider,
            )
            for provider in providers
        }

        assert provider_names == ["env", "env"]
        assert provider_class_names == ["EnvProvider", "EnvProvider"]
        assert provider_class_by_name["env"] is EnvProvider

    def test_default_provider_priority_prefers_nonroot_before_root_and_source(self):
        assert _PROVIDER_NAME_PRIORITY.index("env") == 0
        for provider_name in ("brew", "nix", "docker"):
            assert _PROVIDER_NAME_PRIORITY.index("uv") < _PROVIDER_NAME_PRIORITY.index(
                provider_name,
            )
        apt_index = _PROVIDER_NAME_PRIORITY.index("apt")

        for provider_name in ("brew", "uv", "pip", "node", "npm", "bash", "nix"):
            assert _PROVIDER_NAME_PRIORITY.index(provider_name) < apt_index

        for provider_name in ("gem", "goget", "cargo"):
            assert apt_index < _PROVIDER_NAME_PRIORITY.index(provider_name)
