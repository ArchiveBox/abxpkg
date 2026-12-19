"""Compute the existing lazy export metadata once for installed wheels."""

from pathlib import Path
from pprint import pformat
import runpy
from tempfile import TemporaryDirectory
from textwrap import indent

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        if version == "editable":
            return
        source = Path(self.root) / "abxpkg" / "__init__.py"
        namespace = runpy.run_path(str(source))
        # Run the same stdlib-only discovery used by source/editable installs.
        # Wheels have a fixed module set: rereading every provider's source in
        # each fresh process adds I/O without discovering anything new.
        namespace["_all_public_export_names"]()
        namespace["_provider_class_names_by_name"]()
        namespace["_provider_names_by_installer_bin"]()
        # run_path returns a copy; the functions retain the live module globals
        # where discovery populated its existing caches.
        namespace = namespace["_provider_names_by_installer_bin"].__globals__
        caches = {
            name: value
            for name, value in namespace.items()
            if name.startswith("_") and name.endswith("_CACHE")
        }
        assignments = (
            "\n# Generated from the packaged provider sources at wheel build time.\n"
        )
        assignments += "def _load_provider_metadata():\n"
        assignments += f"    global {', '.join(caches)}, _load_provider_metadata\n"
        for name, value in caches.items():
            assert value is not None, name
            assignments += indent(
                f"{name} = {pformat(value, sort_dicts=False)}\n",
                "    ",
            )
        assignments += "    _load_provider_metadata = lambda: None\n"
        self._temporary_directory = TemporaryDirectory(prefix="abxpkg-wheel-")
        generated = Path(self._temporary_directory.name) / "__init__.py"
        generated.write_text(source.read_text() + assignments)
        build_data["force_include"][str(generated)] = "abxpkg/__init__.py"

    def finalize(self, version, build_data, artifact_path):
        if version != "editable":
            self._temporary_directory.cleanup()
