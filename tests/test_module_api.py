import abxpkg
import subprocess
import sys
import json
import os
from pathlib import Path
from abxpkg import EnvProvider
from abxpkg.__init__ import _PROVIDER_NAME_PRIORITY, _provider_class


class TestModuleApi:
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
