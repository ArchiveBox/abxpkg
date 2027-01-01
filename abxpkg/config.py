from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Iterable, Mapping, MutableMapping
from functools import lru_cache

# Keep typing-only imports off cache reads.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import ClassVar, Literal, Protocol, cast, overload

    class SupportsExecEnv(Protocol):
        name: str
        PATH: str
        install_root: Path | None
        bin_dir: Path | None
        EXEC_ONLY_ENV_KEYS: ClassVar[frozenset[str]]
        FIRST_WRITER_ENV_KEYS: ClassVar[frozenset[str]]

        def setup_PATH(self) -> None: ...

        def execution_PATH(self) -> str: ...

        @property
        def ENV(self) -> dict[str, str]: ...
else:

    def cast(_type, value):
        return value


DERIVED_CACHE_KEY = "ABXPKG_DERIVED_CACHE"
_SHELL_SINGLE_QUOTE_ESCAPE = "'\"'\"'"
_BINARY_REQUEST_CACHE_FIELDS = (
    "name",
    "min_version",
    "max_version",
    "postinstall_scripts",
    "min_release_age",
    "binproviders",
    "overrides",
    "install_root",
    "bin_dir",
    "euid",
    "dry_run",
    "no_cache",
    "install_timeout",
    "version_timeout",
    "abspath",
    "version",
    "install_args",
    "packages",
)
_BINARY_REQUEST_PATH_FIELDS = frozenset({"abspath", "bin_dir", "install_root"})
_OPERATIONAL_ABXPKG_ENV_KEYS = frozenset(
    {
        "ABXPKG_BINPROVIDERS",
        "ABXPKG_DEBUG",
        "ABXPKG_DRY_RUN",
        "ABXPKG_LIB_DIR",
        "ABXPKG_NO_CACHE",
        "ABXPKG_TMP_CACHE_DIR",
    },
)


def abxpkg_cache_env(env: Mapping[str, str]) -> dict[str, str]:
    """Project environment variables that can change binary resolution."""
    return {
        key: value
        for key, value in sorted(env.items())
        if key == "VIRTUAL_ENV"
        or key.startswith("ABXPKG_")
        and key not in _OPERATIONAL_ABXPKG_ENV_KEYS
    }


def resolve_env_projection(source_path: str | os.PathLike[str]) -> str:
    """Peel abxpkg env/bin aliases without resolving the host launcher itself.

    Python finds its venv from the path used to execute it, not just the final
    executable inode. An alias from another lib root must therefore be peeled
    on both cold execution and cached-plan execution. Full realpath() would
    instead discard the venv, and a real venv named `env` is not a projection.
    Keep this rule shared: old cached plans may still name a foreign alias.
    """
    source_path = os.path.abspath(os.path.expanduser(os.fspath(source_path)))
    seen: set[str] = set()
    while os.path.islink(source_path) and source_path not in seen:
        bin_dir = os.path.dirname(source_path)
        env_dir = os.path.dirname(bin_dir)
        if (
            os.path.basename(bin_dir) != "bin"
            or os.path.basename(env_dir) != "env"
            or os.path.isfile(os.path.join(env_dir, "pyvenv.cfg"))
        ):
            break
        seen.add(source_path)
        target = os.readlink(source_path)
        source_path = os.path.abspath(os.path.join(bin_dir, target))
    return source_path


def _canonical_request_path(value: object) -> object:
    if not isinstance(value, (str, os.PathLike)):
        return value
    path = os.path.expanduser(os.fspath(value))
    return os.path.realpath(path) if os.path.isabs(path) else path


def binary_request_cache_key(
    request: Mapping[str, object],
    *,
    default_provider_names: Iterable[str],
    env: Mapping[str, str] | None = None,
) -> str:
    """Return the exact cache identity shared by event and script requests.

    Keep names distinct from paths: identical basenames can select different
    installations. Only a validated record can prove name-to-path equivalence.
    Python environment identity also matters even when the executable is shared.
    See docs/provider-caching.md for the failures behind these boundaries.
    """

    provider_names = request.get("binproviders") or default_provider_names
    if isinstance(provider_names, str):
        provider_names = [
            name.strip() for name in provider_names.split(",") if name.strip()
        ]
    elif isinstance(provider_names, Iterable):
        provider_names = [
            str(name).strip() for name in provider_names if str(name).strip()
        ]
    else:
        provider_names = [str(name).strip() for name in default_provider_names]
    payload = {
        field: request.get(field)
        for field in _BINARY_REQUEST_CACHE_FIELDS
        if field != "binproviders"
    }
    raw_name = payload["name"]
    if isinstance(raw_name, (str, os.PathLike)) and os.path.isabs(
        os.path.expanduser(os.fspath(raw_name)),
    ):
        # A symlink to the directory is another spelling of the same install.
        # The final component is the launcher: following that link would make
        # distinct virtualenvs sharing an interpreter overwrite each other.
        parent, launcher = os.path.split(os.path.expanduser(os.fspath(raw_name)))
        payload["name"] = os.path.join(os.path.realpath(parent), launcher)
    for field in _BINARY_REQUEST_PATH_FIELDS:
        payload[field] = _canonical_request_path(payload[field])
    min_release_age = payload["min_release_age"]
    if isinstance(min_release_age, (int, float)):
        payload["min_release_age"] = float(min_release_age)
    raw_overrides = payload["overrides"]
    if isinstance(raw_overrides, Mapping):
        payload["overrides"] = {
            provider_name: {
                key: _canonical_request_path(value)
                if key in _BINARY_REQUEST_PATH_FIELDS
                else float(value)
                if key == "min_release_age" and isinstance(value, (int, float))
                else value
                for key, value in provider_overrides.items()
            }
            if isinstance(provider_overrides, Mapping)
            else provider_overrides
            for provider_name, provider_overrides in raw_overrides.items()
        }
    if payload["overrides"] == {}:
        payload["overrides"] = None
    payload["dry_run"] = bool(payload["dry_run"])
    payload["no_cache"] = bool(payload["no_cache"])
    payload["binproviders"] = provider_names
    # Dependency projections carry caller-compatible Python library paths even
    # when the requested executable is not Python (e.g. forum-dl). A launcher
    # fingerprint alone cannot make those paths safe in another interpreter.
    payload["runtime_python"] = {
        "executable": os.path.abspath(sys.executable),
        "cache_tag": sys.implementation.cache_tag,
    }
    if payload["name"] in {"python", "python3"} and "env" in provider_names:
        payload["runtime_prefix"] = os.path.abspath(sys.prefix)
    payload["abxpkg_env"] = abxpkg_cache_env(
        env if env is not None else os.environ,
    )
    canonical = json.dumps(payload, default=str, separators=(",", ":"), sort_keys=True)
    # Simple warm CLI plans already carry their context; only request keys
    # need hashing. Avoid loading the crypto extension for every cache read.
    import hashlib

    return hashlib.sha256(canonical.encode()).hexdigest()


def _user_dir(
    appname: str,
    appauthor: str | None = None,
    *,
    cache: bool = False,
) -> str:
    # macOS and Linux only need HOME/XDG paths. Loading platformdirs here also
    # imports pathlib, typing and platform-specific classes on every warm CLI.
    # Keep native folder discovery for Windows/mobile and other platforms in
    # platformdirs, including Android runtimes that identify themselves as Linux.
    if (
        sys.platform not in {"linux", "darwin"}
        or hasattr(sys, "getandroidapilevel")
        or (
            os.environ.get("ANDROID_DATA") == "/data"
            and os.environ.get("ANDROID_ROOT") == "/system"
        )
    ):
        from platformdirs import user_cache_dir, user_config_dir

        return (user_cache_dir if cache else user_config_dir)(appname, appauthor)
    xdg = os.environ.get("XDG_CACHE_HOME" if cache else "XDG_CONFIG_HOME", "").strip()
    if os.path.isabs(xdg):
        root = xdg
    else:
        home = os.environ.get("HOME")
        if not home:
            import pwd

            try:
                home = pwd.getpwuid(os.getuid()).pw_dir
            except KeyError as err:
                raise RuntimeError(
                    "could not determine the home directory; set HOME or an absolute XDG variable",
                ) from err
        if not home:
            raise RuntimeError(
                "could not determine the home directory; set HOME or an absolute XDG variable",
            )
        root = (
            os.path.join(home, "Library", "Caches" if cache else "Application Support")
            if sys.platform == "darwin"
            else os.path.join(home, ".cache" if cache else ".config")
        )
    return os.path.join(root, appname)


def user_cache_path(appname: str, appauthor: str | None = None) -> Path:
    from pathlib import Path

    return Path(_user_dir(appname, appauthor, cache=True))


if TYPE_CHECKING:

    @overload
    def default_abxpkg_lib_dir(*, as_path: Literal[True] = True) -> Path: ...
    @overload
    def default_abxpkg_lib_dir(*, as_path: Literal[False]) -> str: ...


def default_abxpkg_lib_dir(*, as_path: bool = True) -> Path | str:
    directory = os.path.join(_user_dir("abx"), "lib")
    if not as_path:
        return directory
    from pathlib import Path

    return Path(directory)


@lru_cache(maxsize=32)
def _forbidden_convenience_lib_bins(abxpkg_lib_dir: str | None) -> frozenset[Path]:
    from pathlib import Path

    lib_dirs = [Path(abxpkg_lib_dir)] if abxpkg_lib_dir else []
    lib_dirs.append(default_abxpkg_lib_dir())
    return frozenset((lib_dir.expanduser().absolute() / "bin") for lib_dir in lib_dirs)


def is_forbidden_convenience_lib_bin(
    path: str | Path | None,
    lib_dir: str | None = None,
) -> bool:
    """True only for flat abxpkg lib ``bin`` convenience directories.

    Install flows can create that directory for humans, but abxpkg must not
    use it for PATH-based discovery or runtime execution. Provider-owned dirs
    like ``ABXPKG_LIB_DIR/env/bin`` and ``ABXPKG_LIB_DIR/playwright/bin``
    remain valid runtime paths.

    ``lib_dir`` names the environment's ABXPKG_LIB_DIR when it is not this
    process's own environment, e.g. when resolving a hook's exec env in-process.
    """
    if path is None:
        return False
    try:
        from pathlib import Path

        candidate = Path(path).expanduser().absolute()
        forbidden_dirs = _forbidden_convenience_lib_bins(
            os.environ.get("ABXPKG_LIB_DIR") if lib_dir is None else lib_dir,
        )
    except Exception:
        return False
    return candidate in forbidden_dirs


def _split_path(path_value: str | None, lib_dir: str | None = None) -> list[str]:
    return [
        entry
        for entry in str(path_value or "").split(os.pathsep)
        if entry and not is_forbidden_convenience_lib_bin(entry, lib_dir)
    ]


def apply_exec_env(
    exec_env: Mapping[str, str],
    env: MutableMapping[str, str],
) -> None:
    """Apply one execution-time env layer to ``env`` in place.

    Value semantics:
    - ``"value"`` overwrites the existing value
    - ``":value"`` appends to the existing value
    - ``"value:"`` prepends to the existing value
    """

    for key, value in exec_env.items():
        if value.startswith(":"):
            existing = env.get(key, "")
            env[key] = f"{existing}{value}" if existing else value[1:]
        elif value.endswith(":"):
            existing = env.get(key, "")
            env[key] = f"{value}{existing}" if existing else value[:-1]
        else:
            env[key] = value


def merge_exec_path(
    *path_layers: str | None,
    base_path: str | None = None,
    lib_dir: str | None = None,
) -> str:
    """Merge PATH prefixes in precedence order, then append ``base_path``.

    Earlier ``path_layers`` have higher precedence than later ones.
    Duplicate entries are removed while preserving first occurrence.
    """

    merged: list[str] = []
    seen: set[str] = set()

    for layer in (*path_layers, base_path):
        for entry in _split_path(layer, lib_dir):
            if entry in seen:
                continue
            seen.add(entry)
            merged.append(entry)

    return os.pathsep.join(merged)


def build_exec_env(
    providers: Iterable[SupportsExecEnv | Mapping[str, object]] = (),
    *,
    base_env: Mapping[str, str] | None = None,
    extra_env: Mapping[str, str] | None = None,
    include_exec_only_env: bool = True,
    lib_dir: str | None = None,
) -> dict[str, str]:
    """Build the final env used for runtime execution.

    This is intentionally execution-only. Provider resolution continues to use
    each provider's own ``PATH`` and lookup logic independently.
    """

    env = dict(os.environ if base_env is None else base_env)
    provider_path_prepend_layers: list[str] = []
    provider_path_append_layers: list[str] = []
    extra_path_prepend_layers: list[str] = []
    extra_path_append_layers: list[str] = []
    pathlike_prepend_layers: dict[str, list[str]] = {
        "NODE_PATH": [],
        "PYTHONPATH": [],
    }
    pathlike_append_layers: dict[str, list[str]] = {
        "NODE_PATH": [],
        "PYTHONPATH": [],
    }

    def consume_PATH_env(
        layer: MutableMapping[str, str],
        *,
        prepend_layers: list[str],
        append_layers: list[str],
    ) -> None:
        value = layer.pop("PATH", None)
        if not value:
            return
        if value.startswith(":"):
            append_layers.append(value[1:])
        elif value.endswith(":"):
            prepend_layers.append(value[:-1])
        else:
            prepend_layers.append(value)

    def consume_pathlike_env(layer: MutableMapping[str, str]) -> None:
        for key in pathlike_append_layers:
            value = layer.pop(key, None)
            if not value:
                continue
            if value.startswith(":"):
                pathlike_append_layers[key].append(value[1:])
            elif value.endswith(":"):
                pathlike_prepend_layers[key].append(value[:-1])
            else:
                pathlike_append_layers[key].append(value)

    if extra_env:
        extra_layer = dict(extra_env)
        consume_PATH_env(
            extra_layer,
            prepend_layers=extra_path_prepend_layers,
            append_layers=extra_path_append_layers,
        )
        consume_pathlike_env(extra_layer)
        apply_exec_env(extra_layer, env)

    seen_providers: set[int] = set()
    first_writer_provider_keys: set[str] = set()
    for provider in providers:
        provider_id = id(provider)
        if provider_id in seen_providers:
            continue
        seen_providers.add(provider_id)
        if isinstance(provider, Mapping):
            layer: dict[str, object] = {
                str(key): value for key, value in provider.items()
            }
            raw_env = layer.get("env")
            if not isinstance(raw_env, Mapping):
                continue
            provider_env = {
                str(key): value
                for key, value in raw_env.items()
                if isinstance(key, str) and isinstance(value, str)
            }
            raw_exec_only_keys = layer.get("exec_only_env_keys")
            exec_only_keys = (
                raw_exec_only_keys if isinstance(raw_exec_only_keys, list) else []
            )
            raw_first_writer_keys = layer.get("first_writer_env_keys")
            first_writer_keys = (
                raw_first_writer_keys if isinstance(raw_first_writer_keys, list) else []
            )
            provider_path = layer.get("execution_path")
        else:
            provider.setup_PATH()
            provider_env = dict(provider.ENV)
            exec_only_keys = provider.EXEC_ONLY_ENV_KEYS
            first_writer_keys = provider.FIRST_WRITER_ENV_KEYS
            provider_path = provider.execution_PATH()
        if not include_exec_only_env:
            for key in exec_only_keys:
                if isinstance(key, str):
                    provider_env.pop(key, None)
        for key in first_writer_keys:
            if not isinstance(key, str):
                continue
            if key in first_writer_provider_keys:
                provider_env.pop(key, None)
            elif provider_env.get(key):
                first_writer_provider_keys.add(key)
        consume_PATH_env(
            provider_env,
            prepend_layers=provider_path_prepend_layers,
            append_layers=provider_path_append_layers,
        )
        if provider_path:
            provider_path_prepend_layers.append(str(provider_path))
        consume_pathlike_env(provider_env)
        apply_exec_env(provider_env, env)

    merged_path = merge_exec_path(
        *provider_path_prepend_layers,
        *extra_path_prepend_layers,
        env.get("PATH", ""),
        *provider_path_append_layers,
        *extra_path_append_layers,
        lib_dir=lib_dir,
    )
    if merged_path:
        env["PATH"] = merged_path
    for key, append_layers in pathlike_append_layers.items():
        merged_pathlike = merge_exec_path(
            *pathlike_prepend_layers[key],
            env.get(key, ""),
            *append_layers,
            lib_dir=lib_dir,
        )
        if merged_pathlike:
            env[key] = merged_pathlike

    return env


def provider_exec_env_layers(
    providers: Iterable[SupportsExecEnv],
) -> list[dict[str, object]]:
    """Serialize provider-owned runtime environment behavior for cache reuse."""

    layers: list[dict[str, object]] = []
    seen_providers: set[int] = set()
    for provider in providers:
        provider_id = id(provider)
        if provider_id in seen_providers:
            continue
        seen_providers.add(provider_id)
        provider.setup_PATH()
        layers.append(
            {
                "provider_name": provider.name,
                "install_root": (
                    str(provider.install_root)
                    if provider.install_root is not None
                    else None
                ),
                "bin_dir": str(provider.bin_dir)
                if provider.bin_dir is not None
                else None,
                "env": dict(provider.ENV),
                "execution_path": str(provider.execution_PATH()),
                "exec_only_env_keys": sorted(provider.EXEC_ONLY_ENV_KEYS),
                "first_writer_env_keys": sorted(provider.FIRST_WRITER_ENV_KEYS),
            },
        )
    return layers


def parse_dotenv_values(contents: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in contents.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, raw_value = line.split("=", 1)
        key = key.strip()
        value = raw_value.strip()
        if not key:
            continue
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            if value.startswith("'"):
                # write_dotenv_values uses shell quoting for arbitrary strings.
                # Single-quoted JSON must be unwrapped as shell text first:
                # ast.literal_eval would consume JSON backslashes and corrupt
                # nested cache keys such as ["provider","bin",...,"{\"...\"}"].
                # A provider's JSON can be many MB. Most records contain no
                # apostrophes, so avoid searching for a multi-byte escape on
                # every hook launch unless there's a quote to unescape.
                inner = value[1:-1]
                values[key] = (
                    inner.replace(_SHELL_SINGLE_QUOTE_ESCAPE, "'")
                    if "'" in inner
                    else inner
                )
                continue
            try:
                import ast

                values[key] = str(ast.literal_eval(value))
                continue
            except Exception:
                pass
            try:
                import shlex

                values[key] = shlex.split(value)[0]
                continue
            except Exception:
                pass
        values[key] = value

    return values


def _read_regular_file(path: Path) -> str | None:
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, encoding="utf-8") as file:
            fd = -1
            return file.read()
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def load_dotenv_values(dotenv_path: Path) -> dict[str, str]:
    contents = _read_regular_file(dotenv_path)
    return parse_dotenv_values(contents) if contents is not None else {}


def write_dotenv_values(
    dotenv_path: Path,
    values: Mapping[str, str],
) -> None:
    import shlex
    import tempfile
    from pathlib import Path

    if not values:
        dotenv_path.unlink(missing_ok=True)
        return

    dotenv_path.parent.mkdir(parents=True, exist_ok=True)
    contents = "".join(
        f"{key}={shlex.quote(str(value))}\n" for key, value in sorted(values.items())
    )
    file_mode = dotenv_path.stat().st_mode & 0o755 if dotenv_path.exists() else 0o600
    temp_fd, temp_name = tempfile.mkstemp(
        dir=dotenv_path.parent,
        prefix=f".{dotenv_path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        os.fchmod(temp_fd, file_mode)
        with os.fdopen(temp_fd, "w", encoding="utf-8") as temp_file:
            temp_file.write(contents)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, dotenv_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def load_derived_cache_text(contents: str) -> dict[str, dict[str, object]]:
    raw_value = parse_dotenv_values(contents).get(DERIVED_CACHE_KEY, "").strip()
    if not raw_value:
        return {}
    try:
        parsed = json.loads(raw_value)
    except json.JSONDecodeError:
        return {}
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except json.JSONDecodeError:
            return {}
    return parsed if isinstance(parsed, dict) else {}


def load_derived_cache(dotenv_path: Path) -> dict[str, dict[str, object]]:
    contents = _read_regular_file(dotenv_path)
    return load_derived_cache_text(contents) if contents is not None else {}


def _realpath(
    path: str,
    resolved: dict[str, str],
    stat_result: os.stat_result | None = None,
) -> str:
    """Share ancestor lookups within one validation, never across cache reads."""
    # Stored keys are absolute and normalized. Most calls revisit an ancestor
    # or executable already checked during this validation, so skip repeated
    # expanduser/abspath work as well as repeated filesystem lookups.
    if path in resolved:
        return resolved[path]
    path = os.path.expanduser(path)
    # Collapsing '..' before resolving a symlink can select a different file.
    # Keep the standard resolver for these uncommon paths.
    if ".." in path.split(os.path.sep):
        return os.path.realpath(path)
    path = os.path.abspath(path)
    if path in resolved:
        return resolved[path]
    parent, name = os.path.split(path)
    if parent == path:
        result = os.path.sep
    else:
        candidate = os.path.join(_realpath(parent, resolved), name)
        is_link = (
            stat.S_ISLNK(stat_result.st_mode)
            if stat_result is not None
            else os.path.islink(candidate)
        )
        result = os.path.realpath(candidate) if is_link else candidate
    resolved[path] = result
    return result


def _browser_library_cache(path: str) -> str | None:
    # A mounted Chrome launcher can outlive the container that installed
    # its shared libraries. ldconfig rebuilds this file when APT changes them.
    if (
        sys.platform == "linux"
        and path.endswith(("/chromium", "/chrome", "/chrome-headless-shell"))
        and os.path.isfile("/etc/ld.so.cache")
    ):
        return os.path.realpath("/etc/ld.so.cache")
    return None


def _fingerprints_match(
    raw_fingerprints: object,
    current_fingerprints: object = None,
    *,
    exact_timestamps: bool = False,
    realpaths: dict[str, str] | None = None,
) -> bool:
    if not isinstance(raw_fingerprints, list) or not raw_fingerprints:
        return False
    if current_fingerprints is not None and (
        not isinstance(current_fingerprints, list)
        or len(current_fingerprints) != len(raw_fingerprints)
    ):
        return False
    # Hundreds of cached files share their installation's ancestors. Resolving
    # each full path separately repeats thousands of lstat calls on every CLI.
    realpaths = {} if realpaths is None else realpaths
    for index, raw_fingerprint in enumerate(raw_fingerprints):
        if not isinstance(raw_fingerprint, dict):
            return False
        fingerprint = cast(dict[str, object], raw_fingerprint)
        raw_path = fingerprint.get("path")
        mtime_ns = fingerprint.get("mtime_ns")
        if not isinstance(raw_path, str) or not isinstance(mtime_ns, int):
            return False
        # Fast request projections read the stored paths without constructing
        # a provider. Reject old launcher-only entries on this path too.
        if current_fingerprints is None and sys.platform == "linux":
            loader = _browser_library_cache(raw_path)
            if loader and not any(
                isinstance(item, dict) and item.get("path") == loader
                for item in raw_fingerprints
            ):
                return False
        if isinstance(current_fingerprints, list):
            current = current_fingerprints[index]
        else:
            try:
                # lstat supplies both the fingerprint and symlink evidence for
                # ordinary files; avoid a second filesystem call per file.
                link_stat = os.lstat(raw_path)
                stat_result = (
                    os.stat(raw_path) if stat.S_ISLNK(link_stat.st_mode) else link_stat
                )
            except OSError:
                return False
            current = {
                "path": _realpath(raw_path, realpaths, link_stat),
                "size": stat_result.st_size,
                "mtime_ns": stat_result.st_mtime_ns,
                "mode": stat.S_IMODE(stat_result.st_mode),
                "euid": stat_result.st_uid,
            }
        if not isinstance(current, dict):
            return False
        current_mtime_ns = current.get("mtime_ns")
        if not isinstance(current_mtime_ns, int):
            return False
        # OCI/tar can truncate a captured timestamp to whole seconds.
        # Preserve precision otherwise, including same-size edits in a second
        # and edits made after restoring an image with rounded timestamps.
        if not exact_timestamps and current_mtime_ns % 1_000_000_000 == 0:
            mtime_ns -= mtime_ns % 1_000_000_000
        if {**fingerprint, "mtime_ns": mtime_ns} != current:
            return False
    return True


# Runners resolve every hook launch in-process (resolve_script_exec), and each
# lookup reads ~17 providers' derived.env files. Decoding them again on every
# launch cost ~100ms per hook with a 24MB env/derived.env (and tens of ms with
# small ones), GIL-bound work that also stalls the runner's event loop. Reuse
# the decoded cache while the file's identity is unchanged: every write replaces
# content and so changes size/mtime/ctime (or the inode). Ownership and permission
# checks still run on each lookup, before this memo is consulted. Records are
# shared read-only; callers must copy before changing them.
_DECODED_DERIVED_CACHES: dict[
    str,
    tuple[tuple[int, ...], dict[str, dict[str, object]]],
] = {}


def _file_identity(stat_result: os.stat_result) -> tuple[int, ...]:
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
        stat_result.st_ctime_ns,
        stat_result.st_uid,
        stat_result.st_mode,
    )


def _load_trusted_derived_cache(derived_env_path: str) -> dict[str, dict[str, object]]:
    """Read a cache through the same trust and concurrent-write checks for every CLI."""
    try:
        fd = os.open(
            derived_env_path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError:
        return {}
    try:
        before = os.fstat(fd)
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_uid != os.geteuid()
            or before.st_mode & 0o022
        ):
            return {}
        identity = _file_identity(before)
        memo = _DECODED_DERIVED_CACHES.get(derived_env_path)
        if memo is not None and memo[0] == identity:
            return memo[1]
        with os.fdopen(fd, encoding="utf-8") as cache_file:
            fd = -1
            contents = cache_file.read()
            after = os.fstat(cache_file.fileno())
        if _file_identity(after) != identity:
            return {}
        cache = load_derived_cache_text(contents)
        _DECODED_DERIVED_CACHES[derived_env_path] = (identity, cache)
        return cache
    except (OSError, UnicodeError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)


def _cached_records(
    lib_dir: str | os.PathLike[str],
    provider_names: list[str],
    binary_name: str,
    install_roots: dict[str, str] | None = None,
    *,
    require_executable: bool = True,
    request_key: str | None = None,
    base_env: Mapping[str, str] | None = None,
):
    requested_path = os.path.expanduser(os.fspath(binary_name))
    requested_abspath = (
        os.path.abspath(requested_path) if os.path.isabs(requested_path) else None
    )
    env = os.environ if base_env is None else base_env
    for provider_name in provider_names:
        # Providers store plans under their configured install root. ArchiveBox
        # sets a writable ABXPKG_ENV_ROOT alongside its image library. Looking
        # only in the image made every hook repeat cold dependency resolution.
        # A relative override depends on the child cwd, so leave it to discovery.
        root = env.get(f"ABXPKG_{provider_name.upper()}_ROOT", "").strip()
        default_root = root or os.path.join(lib_dir, provider_name)
        if root and not os.path.isabs(root):
            default_root = ""
        provider_roots = dict.fromkeys(
            filter(None, ((install_roots or {}).get(provider_name), default_root)),
        )
        for provider_root in provider_roots:
            derived_env_path = os.path.join(provider_root, "derived.env")
            cache = _load_trusted_derived_cache(derived_env_path)
            for record in cache.values():
                raw_fingerprints = (
                    record.get("fingerprint") if isinstance(record, dict) else None
                )
                record_abspath = (
                    record.get("abspath") if isinstance(record, dict) else None
                )
                primary_fingerprint = (
                    raw_fingerprints[0]
                    if isinstance(raw_fingerprints, list) and raw_fingerprints
                    else None
                )
                record_name = (
                    record.get("bin_name") if isinstance(record, dict) else None
                )
                projections = (
                    record.get("request_exec_projections")
                    if isinstance(record, dict)
                    else None
                )
                # A declared name can differ from its pinned launcher. Only
                # the exact request key can prove that association. Keep the
                # basename check for reuse of a named install by path.
                record_name_matches = record_name == binary_name or (
                    requested_abspath is not None
                    and isinstance(record_name, str)
                    and (
                        os.path.basename(record_name)
                        == os.path.basename(requested_path)
                        or (
                            request_key is not None
                            and isinstance(projections, dict)
                            and isinstance(projections.get(request_key), dict)
                        )
                    )
                    and isinstance(record_abspath, str)
                    and os.path.abspath(os.path.expanduser(record_abspath))
                    == requested_abspath
                )
                if (
                    isinstance(record, dict)
                    and record.get("provider_name") == provider_name
                    and record_name_matches
                    # Install-only records cannot answer a request lookup. Skip
                    # their filesystem walks, keeping validation for every hit.
                    and (request_key is None or projections)
                    and isinstance(record_abspath, str)
                    and os.path.isabs(record_abspath)
                    and (not require_executable or os.access(record_abspath, os.X_OK))
                    and isinstance(primary_fingerprint, dict)
                    and os.path.realpath(record_abspath)
                    == cast(dict[str, object], primary_fingerprint).get("path")
                    and _fingerprints_match(raw_fingerprints)
                ):
                    yield record


def _find_executable(name: str, path: str) -> str | None:
    candidates = (
        (name,)
        if os.path.dirname(name)
        else (os.path.join(directory, name) for directory in path.split(os.pathsep))
    )
    return next(
        (
            candidate
            for candidate in candidates
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK)
        ),
        None,
    )


def _exec_home(
    account_home: str,
    uid: int,
    gid: int,
    caller_env: Mapping[str, str],
) -> str:
    # A caller can isolate application state with HOME when no identity changes.
    # An already-elevated sudo process can have matching root IDs while still
    # carrying an earlier user's HOME. Honor provenance even if caller_env
    # omits SUDO_UID for the child.
    home = caller_env.get("HOME", "")
    if (
        os.path.isabs(home)
        and uid == os.getuid() == os.geteuid()
        and gid == os.getgid() == os.getegid()
        and (
            uid != 0
            or all(
                env.get("SUDO_UID") in (None, "", "0")
                for env in (os.environ, caller_env)
            )
        )
    ):
        return home
    return account_home


def _validated_cached_plan(
    raw_plan: object,
    run_context: str,
    *,
    base_env: Mapping[str, str] | None = None,
    ignored_env_base_keys: Iterable[str] = (),
    require_executable: bool = True,
    cwd: str | None = None,
) -> tuple[str | None, dict[str, str]] | None:
    # Warm plans must prove their inputs still match, not just that a binary
    # exists. Ignoring PATH or venv changes previously reused the wrong runtime.
    # Return stable metadata here; execution alone may peel env/bin aliases.
    if os.getuid() != os.geteuid() or not isinstance(raw_plan, dict):
        return None
    exec_plan = cast(dict[str, object], raw_plan)
    environment_only = exec_plan.get("abspath") is None
    realpaths: dict[str, str] = {}
    if (
        exec_plan.get("version") != (9 if environment_only else 10)
        or (
            not environment_only
            and not (exec_plan.get("egid") == os.getgid() == os.getegid())
        )
        or exec_plan.get("run_context") != run_context
        or exec_plan.get("euid") != os.geteuid()
        or not _fingerprints_match(
            exec_plan.get("fingerprint"),
            exact_timestamps=environment_only,
            realpaths=realpaths,
        )
    ):
        return None
    exec_abspath = exec_plan.get("abspath")
    is_script = exec_plan.get("script")
    env = exec_plan.get("env")
    env_base = exec_plan.get("env_base")
    cache_context_env = exec_plan.get("cache_context_env")
    resolutions = exec_plan.get("resolutions")
    if (
        (environment_only and require_executable)
        or (
            not environment_only
            and (
                not isinstance(exec_abspath, str)
                or not os.path.isabs(exec_abspath)
                or (require_executable and not os.access(exec_abspath, os.X_OK))
            )
        )
        or not isinstance(is_script, bool)
        or not isinstance(env, dict)
        or not isinstance(env_base, dict)
        or not isinstance(cache_context_env, dict)
        or not isinstance(resolutions, list)
        or (not resolutions and not environment_only)
        or any(not isinstance(key, str) for key in env)
        or any(not isinstance(value, str) for value in env.values())
        or any(not isinstance(key, str) for key in env_base)
        or any(
            value is not None and not isinstance(value, str)
            for value in env_base.values()
        )
        or any(not isinstance(key, str) for key in cache_context_env)
        or any(
            value is not None and not isinstance(value, str)
            for value in cache_context_env.values()
        )
    ):
        return None
    typed_env = cast(dict[str, str], env)
    typed_env_base = cast(dict[str, str | None], env_base)
    typed_cache_context_env = cast(dict[str, str | None], cache_context_env)
    ignored_env_keys = frozenset(ignored_env_base_keys)
    current_env = os.environ if base_env is None else base_env
    if any(
        current_env.get(key) != value
        for key, value in typed_cache_context_env.items()
        if not (is_script and key in typed_env)
    ):
        return None
    if any(
        current_env.get(key) != value
        for key, value in typed_env_base.items()
        if key not in ignored_env_keys and not (is_script and key in typed_env)
    ):
        return None
    final_env = dict(current_env)
    final_env.update(typed_env)
    if not environment_only:
        account_home = typed_env.get("HOME")
        if account_home is None:
            return None
        final_env["HOME"] = _exec_home(
            account_home,
            os.geteuid(),
            os.getegid(),
            current_env,
        )
        final_env["PWD"] = os.getcwd() if cwd is None else cwd
    for raw_resolution in resolutions:
        if not isinstance(raw_resolution, dict):
            return None
        resolution = cast(dict[str, object], raw_resolution)
        name = resolution.get("name")
        abspath = resolution.get("abspath")
        selected_path = resolution.get("selected_path")
        ambient_abspath = resolution.get("ambient_abspath")
        if (
            not isinstance(name, str)
            or not isinstance(abspath, str)
            or not isinstance(selected_path, str)
            or (ambient_abspath is not None and not isinstance(ambient_abspath, str))
        ):
            return None
        selected_command = None
        if selected_path:
            selected_command = _find_executable(name, selected_path)
            if selected_command is None or _realpath(
                selected_command,
                realpaths,
            ) != _realpath(abspath, realpaths):
                return None
        # Identical PATH inputs have identical resolution in this validation.
        # Reuse the lookup, without persisting it across calls where installs,
        # permission changes or a different cwd could select another binary.
        ambient_path = current_env.get("PATH", "")
        current_ambient = (
            selected_command
            if selected_path and selected_path == ambient_path
            else _find_executable(name, ambient_path)
        )
        resolved_ambient = (
            _realpath(current_ambient, realpaths)
            if current_ambient is not None
            else None
        )
        projected_ambient = is_script and resolved_ambient == _realpath(
            abspath,
            realpaths,
        )
        if resolved_ambient != ambient_abspath and not projected_ambient:
            return None
    # BinaryService also uses this validation for metadata: its public abspath
    # must remain the stable projection, including on cache hits. Only an exec
    # caller may peel aliases to preserve the launcher's argv[0] semantics.
    return cast(str | None, exec_abspath), final_env


def _load_cached_request_projection(
    lib_dir: str | os.PathLike[str],
    request: dict[str, object],
    provider_names: list[str],
    *,
    base_env: Mapping[str, str] | None = None,
    ignored_env_base_keys: Iterable[str] = (),
) -> tuple[dict[str, object], dict[str, object], str, dict[str, str]] | None:
    # Shared by service preflight and script execution so hydration does not
    # reintroduce separate cache rules. See docs/provider-caching.md before
    # changing identity equivalence, environment validation or ownership.
    current_env = os.environ if base_env is None else base_env
    request_key = binary_request_cache_key(
        request,
        default_provider_names=provider_names,
        env=current_env,
    )
    install_roots: dict[str, str] = {}
    top_level_install_root = request.get("install_root")
    if isinstance(top_level_install_root, (str, os.PathLike)):
        install_roots.update(
            dict.fromkeys(provider_names, os.fspath(top_level_install_root)),
        )
    raw_overrides = request.get("overrides")
    if isinstance(raw_overrides, dict):
        typed_overrides = cast(dict[str, object], raw_overrides)
        for provider_name in provider_names:
            provider_overrides = typed_overrides.get(provider_name)
            if not isinstance(provider_overrides, dict):
                continue
            install_root = cast(dict[str, object], provider_overrides).get(
                "install_root",
            )
            if isinstance(install_root, (str, os.PathLike)):
                install_roots[provider_name] = os.fspath(install_root)

    for provider_name in provider_names:
        matches = []
        # Dependency requests may resolve non-executable artifacts such as
        # browser extension metadata or importable module entrypoints.
        for record in _cached_records(
            lib_dir,
            [provider_name],
            str(request["name"]),
            install_roots,
            require_executable=False,
            request_key=request_key,
            base_env=current_env,
        ):
            raw_projections = record.get("request_exec_projections")
            projection_key = request_key
            projection_ignored_env_keys = tuple(ignored_env_base_keys)
            projection = (
                raw_projections.get(projection_key)
                if isinstance(raw_projections, dict)
                else None
            )
            if (
                not isinstance(projection, dict)
                and isinstance(raw_projections, dict)
                and os.path.isabs(str(request["name"]))
                and isinstance(record.get("bin_name"), str)
            ):
                # Images install by name; runners later pass that installation's
                # absolute path. _cached_records already verified this exact path
                # and its fingerprint. Reuse the named request only when every
                # other option still matches, without letting env claim ownership
                # or rerun version/hash probes for another provider's binary.
                projection_key = binary_request_cache_key(
                    {**request, "name": record["bin_name"]},
                    default_provider_names=provider_names,
                    env=current_env,
                )
                projection = raw_projections.get(projection_key)
            # Hydration can set FOO_BINARY to the verified projection while
            # the request itself still says "foo". Compare the exact spelling
            # of the path, since two aliases can select different runtimes.
            if isinstance(projection, dict) and isinstance(record.get("bin_name"), str):
                binary_env_key = (
                    f"{str(record['bin_name']).upper().replace('-', '_')}_BINARY"
                )
                validation = projection.get("validation")
                env_base = (
                    validation.get("env_base") if isinstance(validation, dict) else None
                )
                if (
                    isinstance(env_base, dict)
                    and env_base.get(binary_env_key) in (None, record["bin_name"])
                    and current_env.get(binary_env_key)
                    == (
                        request["name"]
                        if os.path.isabs(str(request["name"]))
                        else record["abspath"]
                    )
                ):
                    projection_ignored_env_keys += (binary_env_key,)
            if not isinstance(projection, dict):
                continue
            typed_projection = cast(dict[str, object], projection)
            if typed_projection.get("version") != 1 or any(
                not isinstance(typed_projection.get(key), list)
                or any(
                    not isinstance(layer, dict)
                    for layer in cast(list[object], typed_projection.get(key))
                )
                for key in ("provider_layers", "target_layers")
            ):
                continue
            if not typed_projection.get("provider_layers"):
                continue
            validated = _validated_cached_plan(
                typed_projection.get("validation"),
                projection_key,
                base_env=current_env,
                ignored_env_base_keys=projection_ignored_env_keys,
                require_executable=False,
            )
            if validated is not None and validated[0] is not None:
                matches.append((record, typed_projection, validated[0], validated[1]))
        if len(matches) == 2:
            # Installing by name and then through env/bin can leave both the
            # binary and its projection in the cache. Their validation inputs
            # differ, but once both have passed we can compare the actual
            # launch paths and environments without resolving venv symlinks.
            first, second = matches
            if first[0].get("cache_kind") == "projection":
                first, second = second, first
            binary, projection, path, _ = first
            alias, alias_projection, _, _ = second
            if (
                binary.get("cache_kind") == "binary"
                and alias.get("cache_kind") == "projection"
                and binary.get("abspath") in (path, alias.get("abspath"))
                and first[2:] == second[2:]
                and projection["provider_layers"] == alias_projection["provider_layers"]
                and projection["target_layers"] == alias_projection["target_layers"]
                and all(
                    binary.get(key) == alias.get(key)
                    for key in (
                        "resolved_provider_name",
                        "loaded_version",
                        "loaded_sha256",
                        "mtime",
                        "loaded_euid",
                    )
                )
            ):
                return first
        if len(matches) > 1:
            return None
        if not matches:
            continue
        return matches[0]
    return None


def save_derived_cache(
    dotenv_path: Path,
    cache: Mapping[str, object],
) -> None:
    values = load_dotenv_values(dotenv_path)
    if cache:
        # Every cold script reads the whole provider file. Distinct script
        # paths and PATHs can survive fingerprint checks for months and made
        # even a Python startup read 100 MB. Bound plans across interpreters,
        # keeping each one's newest entries and all installed binary metadata.
        records = dict(sorted(cache.items()))
        groups = {
            key: plans
            for key, record in records.items()
            if isinstance(record, dict)
            and isinstance(plans := record.get("script_exec_plans"), dict)
            and plans
        }
        total = sum(map(len, groups.values()))
        limit = 1024
        if total > limit:
            # Leave room for subsequent cold starts. Even a provider with
            # thousands of one-script interpreters must fit the same budget.
            remaining = limit
            for key, plans in sorted(groups.items(), key=lambda item: -len(item[1])):
                keep = min(remaining, max(1, len(plans) * (limit // 2) // total))
                remaining -= keep
                record = cast(dict[str, object], records[key])
                records[key] = {
                    **record,
                    "script_exec_plans": dict(list(plans.items())[len(plans) - keep :]),
                }
        # Keep provider lookup order deterministic, but preserve insertion
        # order inside script_exec_plans for eviction across processes.
        values[DERIVED_CACHE_KEY] = json.dumps(
            records,
            separators=(",", ":"),
        )
    else:
        values.pop(DERIVED_CACHE_KEY, None)
    write_dotenv_values(dotenv_path, values)
