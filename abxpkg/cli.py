from __future__ import annotations

import json
import os
import re
import sys

# Keep typing-only imports off the warm CLI path.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping
    from typing import Any, cast
else:

    def cast(_type, value):
        return value


_NONE_STRINGS = frozenset({"", "none", "null"})
_HANDLER_KEYS = frozenset({"abspath", "version", "install_args", "packages"})
_VALUE_OPTIONS = frozenset(
    {
        "--lib",
        "--binproviders",
        "--overrides",
        "--abspath",
        "--version",
        "--install-args",
        "--packages",
        "--postinstall-scripts",
        "--min-release-age",
        "--install-timeout",
        "--version-timeout",
        "--deps-from",
        "--no-cache",
        "--debug",
        "--dry-run",
    },
)


class ScriptOptions:
    """Minimal option surface used before the full CLI is imported."""

    dry_run = False
    debug = False
    no_cache = False
    min_version = None
    max_version = None
    postinstall_scripts = None
    min_release_age = None
    overrides = None
    install_root = None
    bin_dir = None
    euid = None
    install_timeout = None
    version_timeout = None

    def __init__(self, *, lib_dir: str, provider_names: list[str]) -> None:
        self.lib_dir = lib_dir
        self.provider_names = provider_names


def _none_or_stripped(raw: str | None) -> str | None:
    if raw is None:
        return None
    stripped = raw.strip()
    return None if stripped.lower() in _NONE_STRINGS else stripped


def _env_flag_is_true(name: str, env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_lib_dir(
    raw_value: str | None,
    env: MutableMapping[str, str] | None = None,
) -> str:
    env = os.environ if env is None else env
    env_value = env.get("ABXPKG_LIB_DIR")
    if _none_or_stripped(raw_value) is None and raw_value is not None:
        env.pop("ABXPKG_LIB_DIR", None)
        from .config import default_abxpkg_lib_dir

        return os.path.realpath(
            os.path.expanduser(default_abxpkg_lib_dir(as_path=False)),
        )
    if _none_or_stripped(env_value) is None and env_value is not None:
        env.pop("ABXPKG_LIB_DIR", None)
        from .config import default_abxpkg_lib_dir

        return os.path.realpath(
            os.path.expanduser(default_abxpkg_lib_dir(as_path=False)),
        )

    if raw_value or _none_or_stripped(env_value):
        lib_dir = raw_value or str(env_value)
    else:
        from .config import default_abxpkg_lib_dir

        lib_dir = os.fspath(default_abxpkg_lib_dir(as_path=False))
    resolved = os.path.realpath(os.path.expanduser(lib_dir))
    env["ABXPKG_LIB_DIR"] = resolved
    return resolved


def merge_binary_overrides(
    base: dict[str, Any] | None,
    override: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Merge Binary.overrides maps with the second argument taking precedence."""

    if not base:
        return json.loads(json.dumps(override)) if override else None
    merged = json.loads(json.dumps(base))
    if not override:
        return merged

    stack: list[tuple[dict[str, Any], dict[str, Any]]] = [(merged, override)]
    while stack:
        target, source = stack.pop()
        for key, value in source.items():
            existing = target.get(key)
            if isinstance(existing, dict) and isinstance(value, dict):
                stack.append((existing, value))
            else:
                target[key] = value
    return merged


def normalize_binary_overrides(
    provider_names: list[str],
    *,
    overrides: dict[str, Any] | None = None,
    handler_overrides: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Normalize every override spelling into Binary.overrides before use.

    Cache keys are derived from provider state, so CLI aliases like --abspath
    and the equivalent --overrides JSON must converge before providers are
    constructed. Keeping only one representation prevents stale-cache bugs
    where two user-facing spellings accidentally assemble different contexts.
    """

    provider_defaults = (
        {provider_name: dict(handler_overrides) for provider_name in provider_names}
        if handler_overrides
        else None
    )
    return merge_binary_overrides(provider_defaults, overrides)


def parse_script_metadata(
    script_path: str | os.PathLike[str],
    max_lines: int = 50,
) -> dict[str, Any] | None:
    import tomllib

    script_path = os.fspath(script_path)
    try:
        with open(script_path, encoding="utf-8", errors="replace") as script_file:
            text = script_file.read()
    except OSError as err:
        raise RuntimeError(f"cannot read script {script_path}: {err}") from err

    lines = text.splitlines()
    scan_limit = min(len(lines), max_lines)
    block_start: int | None = None
    for i in range(scan_limit):
        if "/// script" in lines[i]:
            block_start = i + 1
            break
    if block_start is None:
        return None

    block_end: int | None = None
    for i in range(block_start, len(lines)):
        stripped = lines[i].strip()
        if stripped.endswith("///") and "/// script" not in stripped:
            block_end = i
            break
    if block_end is None:
        return None

    toml_lines: list[str] = []
    for i in range(block_start, block_end):
        parts = lines[i].strip().split(None, 1)
        toml_lines.append(parts[1] if len(parts) > 1 else "")

    try:
        return tomllib.loads("\n".join(toml_lines))
    except Exception as err:
        raise RuntimeError(
            f"invalid TOML in /// script block of {script_path}: {err}",
        ) from err


def _pop_option_value(argv: list[str], index: int) -> tuple[str | None, int]:
    token = argv[index]
    if "=" in token:
        return token.split("=", 1)[1], index + 1
    if index + 1 >= len(argv):
        return None, index + 1
    return argv[index + 1], index + 2


def _parse_script_argv(
    argv: list[str],
) -> tuple[dict[str, str], str, str, list[str]] | None:
    options: dict[str, str] = {}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in {"run", "exec"}:
            i += 1
            break
        if token == "--update":
            return None
        if token == "--install":
            i += 1
            continue
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name in _VALUE_OPTIONS:
                value, i = _pop_option_value(argv, i)
                if value is not None:
                    options[name] = value
                continue
            i += 1
            continue
        return None
    else:
        return None

    script_mode = False
    while i < len(argv):
        token = argv[i]
        if token == "--script":
            script_mode = True
            i += 1
            continue
        if token == "--install":
            i += 1
            continue
        if token == "--update":
            return None
        if token.startswith("--"):
            name = token.split("=", 1)[0]
            if name in _VALUE_OPTIONS:
                value, i = _pop_option_value(argv, i)
                if value is not None:
                    options[name] = value
                continue
            i += 1
            continue
        break

    if not script_mode or i + 1 >= len(argv):
        return None
    binary_name = argv[i]
    script_args = argv[i + 1 :]
    return options, binary_name, script_args[0], script_args


def _expand_dependency_value(value: Any, values: dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(
            r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
            lambda match: values.get(match.group(1), match.group(0)),
            value,
        )
    if isinstance(value, list):
        return [_expand_dependency_value(item, values) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _expand_dependency_value(item, values)
            for key, item in value.items()
        }
    return value


def _deps_from_config_specs(
    raw_specs: list[str] | tuple[str, ...],
    *,
    base_path: str | os.PathLike[str],
    lib_dir: str | os.PathLike[str],
    env: Mapping[str, str] | None = None,
    script_runtime: str | None = None,
) -> list[Any]:
    from pathlib import Path

    deps: list[Any] = []
    values = {
        key: str(value) for key, value in (os.environ if env is None else env).items()
    }
    values["ABXPKG_LIB_DIR"] = os.fspath(lib_dir)
    # A script can borrow another directory's dependency list. Its own
    # manifest decides whether to run, even when the borrowed list is enabled.
    # Keep the interpreter so the script can report its normal skipped result.
    disabled = False
    manifest = Path(base_path) / "config.json"
    if script_runtime and any(raw_specs) and manifest.is_file():
        config = json.loads(manifest.read_text())
        if isinstance(config, dict) and config.get("name"):
            key = f"{config['name'].upper()}_ENABLED"
            prop = config.get("properties", {}).get(key, {})
            if prop.get("type") == "boolean":
                names = [key, *prop.get("x-aliases", [])]
                value = next(
                    (values[k] for k in names if k in values),
                    prop.get("default"),
                )
                disabled = str(value).strip().lower() in {"false", "0", "no", "off"}
    for raw_spec_group in raw_specs:
        for raw_spec in str(raw_spec_group or "").split(","):
            spec = raw_spec.strip()
            if not spec:
                continue
            raw_path, _, selector = spec.partition(":")
            deps_path = Path(raw_path)
            if not deps_path.is_absolute():
                deps_path = Path(base_path) / deps_path
            root = json.loads(deps_path.read_text())
            selected: Any = root
            for part in (selector or "dependencies").split("."):
                selected = selected[part]

            properties = root.get("properties") if isinstance(root, dict) else None
            if isinstance(properties, dict):
                for key, prop in properties.items():
                    if (
                        key not in values
                        and isinstance(prop, dict)
                        and "default" in prop
                    ):
                        values[str(key)] = str(prop["default"])

            selected_items = selected if isinstance(selected, list) else [selected]
            for selected_item in selected_items:
                expanded = _expand_dependency_value(selected_item, values)
                if isinstance(selected_item, dict) and isinstance(expanded, dict):
                    template_name = str(selected_item.get("name") or "").strip()
                    template_match = re.fullmatch(
                        r"\{([A-Za-z_][A-Za-z0-9_]*)\}",
                        template_name,
                    )
                    if template_match:
                        expanded = dict(expanded)
                        env_key = template_match.group(1)
                        expanded["_abxpkg_env_key"] = env_key
                        prop = (
                            properties.get(env_key)
                            if isinstance(properties, dict)
                            else None
                        )
                        if isinstance(prop, dict) and isinstance(
                            prop.get("default"),
                            str,
                        ):
                            expanded["_abxpkg_declared_name"] = prop["default"]
                if disabled:
                    if isinstance(expanded, dict):
                        if script_runtime not in (
                            expanded.get("name"),
                            expanded.get("_abxpkg_declared_name"),
                        ):
                            continue
                    elif expanded != script_runtime:
                        continue
                deps.append(expanded)
    return deps


def _script_cache_context(
    raw_options: dict[str, str],
    binary_name: str,
    script_path: str | os.PathLike[str],
    meta: dict[str, Any],
    options: Any,
    explicit_provider_selection: bool,
    env: Mapping[str, str] | None = None,
) -> str | None:
    from pathlib import Path

    env = os.environ if env is None else env
    if set(raw_options) - {"--lib", "--binproviders", "--deps-from"}:
        return None
    base_context = warm_run_context(options, binary_name, env)
    if base_context is None:
        return None

    resolved_script = Path(script_path).expanduser().resolve(strict=False)
    try:
        dependencies = _deps_from_config_specs(
            (raw_options.get("--deps-from", ""),),
            base_path=resolved_script.parent,
            lib_dir=options.lib_dir,
            env=env,
            script_runtime=binary_name,
        )
    except (OSError, KeyError, json.JSONDecodeError):
        return None
    tool_section = meta.get("tool")
    tool_config = (
        tool_section.get("abxpkg", {}) if isinstance(tool_section, dict) else {}
    )
    tool_env_names = sorted(
        str(key) for key in tool_config if key != "runtime_binproviders"
    )
    projected_bin_dir = os.path.abspath(os.path.join(options.lib_dir, "env", "bin"))
    caller_path = os.pathsep.join(
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if not entry or os.path.abspath(entry) != projected_bin_dir
    )
    context = json.dumps(
        {
            "base": json.loads(base_context),
            "binary_name": binary_name,
            "script_path": str(resolved_script),
            "dependencies": dependencies,
            "exec_env_inputs": {
                "PATH": caller_path,
                **{
                    name: env.get(name)
                    for name in ("NODE_PATH", "PYTHONPATH", "LD_LIBRARY_PATH")
                },
            },
            "explicit_provider_selection": explicit_provider_selection,
            "metadata": meta,
            "tool_env": {name: env.get(name) for name in tool_env_names},
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return context


def warm_run_context(
    options: Any,
    binary_name: str | None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Return the canonical context for CLI runs eligible for direct cache exec."""
    if any(
        (
            options.dry_run,
            options.debug,
            options.no_cache,
            options.min_version is not None,
            options.max_version is not None,
            options.postinstall_scripts is not None,
            options.min_release_age is not None,
            options.overrides is not None,
            options.install_root is not None,
            options.bin_dir is not None,
            options.euid is not None,
            options.install_timeout is not None,
            options.version_timeout is not None,
        ),
    ):
        return None
    from .config import abxpkg_cache_env

    context = {
        "lib_dir": str(options.lib_dir),
        "provider_names": list(options.provider_names),
        "abxpkg_env": abxpkg_cache_env(os.environ if env is None else env),
    }
    if binary_name is None:
        if not (os.environ if env is None else env).get("ABXPKG_LIB_DIR"):
            return None
        # Environment plans depend on the importing runtime and cwd even when
        # no particular executable was requested. Never share them with runs.
        context.update(
            command="env",
            cwd=os.getcwd(),
            runtime_prefix=sys.prefix,
            runtime_executable=sys.executable,
        )
    if binary_name in {"python", "python3"} and "env" in options.provider_names:
        context["runtime_prefix"] = os.path.abspath(sys.prefix)
    return json.dumps(
        context,
        separators=(",", ":"),
        sort_keys=True,
    )


def _parse_warm_argv(
    argv: list[str],
) -> tuple[str, str | None, str | None, str, list[str]] | None:
    lib_dir: str | None = None
    provider_names: str | None = None
    command: str | None = None
    env_args: list[str] = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if command is None and token in {
            "load",
            "install",
            "add",
            "run",
            "exec",
            "env",
        }:
            command = token
            i += 1
            continue
        if token.startswith("--lib") or token.startswith("--binproviders"):
            name = token.split("=", 1)[0]
            if name not in {"--lib", "--binproviders"}:
                return None
            value, i = _pop_option_value(argv, i)
            if value is None:
                return None
            if name == "--lib":
                lib_dir = value
            else:
                provider_names = value
            continue
        if command == "env":
            if token != "--json":
                return None
            env_args.append(token)
            i += 1
            continue
        if token.startswith("-") or command is None:
            return None
        return command, lib_dir, provider_names, token, argv[i + 1 :]
    return (
        (command, lib_dir, provider_names, "", env_args) if command == "env" else None
    )


def _script_request(
    dependency: object,
    default_provider_names: list[str],
) -> tuple[dict[str, object], list[str], str | None, str | None] | None:
    request = {"name": dependency} if isinstance(dependency, str) else None
    if isinstance(dependency, dict):
        typed_dependency = cast(dict[str, object], dependency)
        if "name" in typed_dependency:
            request = typed_dependency
    if request is None:
        return None
    if not isinstance(request.get("name"), str) or not request["name"]:
        raise ValueError("invalid binary name")
    raw_provider_names = (
        request["binproviders"] if "binproviders" in request else default_provider_names
    )
    if isinstance(raw_provider_names, str):
        provider_names = [
            name.strip() for name in raw_provider_names.split(",") if name.strip()
        ]
    elif isinstance(raw_provider_names, list):
        provider_names = [
            str(name).strip() for name in raw_provider_names if str(name).strip()
        ]
    else:
        raise ValueError("invalid binary providers")
    if not provider_names or any(
        re.fullmatch(r"[a-z][a-z0-9_-]*", name) is None for name in provider_names
    ):
        raise ValueError("invalid binary providers")
    request = dict(request)
    request["binproviders"] = provider_names
    env_key = request.pop("_abxpkg_env_key", None)
    declared_name = request.pop("_abxpkg_declared_name", None)
    return (
        request,
        provider_names,
        str(env_key) if env_key else None,
        str(declared_name) if declared_name else None,
    )


def _cached_request_projection(
    lib_dir: str | os.PathLike[str],
    request: dict[str, object],
    provider_names: list[str],
    *,
    ignored_env_base_keys: tuple[str, ...] = (),
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, object], dict[str, object], str, dict[str, str]] | None:
    from .config import _load_cached_request_projection

    return _load_cached_request_projection(
        lib_dir,
        request,
        provider_names,
        base_env=base_env,
        ignored_env_base_keys=ignored_env_base_keys,
    )


def _cached_script_request_projection(
    lib_dir: str | os.PathLike[str],
    request: dict[str, object],
    provider_names: list[str],
    env_key: str | None,
    declared_name: str | None,
    base_env: Mapping[str, str] | None = None,
) -> tuple[dict[str, object], dict[str, object], str, dict[str, str]] | None:
    resolved = _cached_request_projection(
        lib_dir,
        request,
        provider_names,
        ignored_env_base_keys=(env_key,) if env_key else (),
        base_env=base_env,
    )
    requested_name = request.get("name")
    if (
        resolved is not None
        or declared_name is None
        or not isinstance(requested_name, str)
        or not os.path.isabs(requested_name)
    ):
        return resolved

    # Schema aliases need not equal the executable basename. Preserve that
    # declared identity after hydration, but prove it still names the requested
    # file below; a same-named installation elsewhere must not satisfy the pin.
    declared_request = {**request, "name": declared_name}
    resolved = _cached_request_projection(
        lib_dir,
        declared_request,
        provider_names,
        ignored_env_base_keys=(env_key,) if env_key else (),
        base_env=base_env,
    )
    if resolved is None:
        return None
    record = resolved[0]
    resolved_abspath = record.get("abspath")
    if not isinstance(resolved_abspath, str) or os.path.realpath(
        resolved_abspath,
    ) != os.path.realpath(requested_name):
        return None
    return resolved


def _cached_records(
    lib_dir: str | os.PathLike[str],
    provider_names: list[str],
    binary_name: str,
    *,
    base_env: Mapping[str, str] | None = None,
):
    from .config import _cached_records as records

    yield from records(lib_dir, provider_names, binary_name, base_env=base_env)


def _cached_script_requests_target(
    *,
    lib_dir: str | os.PathLike[str],
    provider_names: list[str],
    binary_name: str,
    dependencies: list[object],
    explicit_provider_selection: bool,
    script_args: list[str],
    env: Mapping[str, str],
    cwd: str,
) -> tuple[str, list[str], dict[str, str]] | None:
    resolved_dependencies: list[
        tuple[dict[str, object], dict[str, object], str | None]
    ] = []
    target_request: dict[str, object] = {
        "name": binary_name,
        "binproviders": provider_names,
    }
    target_provider_names = provider_names
    target_env_key: str | None = None
    target_declared_name: str | None = None
    target_declaration_seen = False

    for dependency in dependencies:
        try:
            parsed = _script_request(dependency, provider_names)
        except ValueError:
            return None
        if parsed is None:
            continue
        request, dependency_provider_names, env_key, declared_name = parsed
        if request["name"] == binary_name or declared_name == binary_name:
            if target_declaration_seen:
                return None
            target_declaration_seen = True
            target_request = request
            target_env_key = env_key
            if explicit_provider_selection:
                target_request["binproviders"] = provider_names
            else:
                target_provider_names = dependency_provider_names
            target_declared_name = declared_name
            continue
        resolved = _cached_script_request_projection(
            lib_dir,
            request,
            dependency_provider_names,
            env_key,
            declared_name,
            env,
        )
        if resolved is None:
            return None
        record, projection, _exec_abspath, _validation_env = resolved
        resolved_dependencies.append((record, projection, env_key))

    target = _cached_script_request_projection(
        lib_dir,
        target_request,
        target_provider_names,
        target_env_key,
        target_declared_name,
        env,
    )
    if target is None:
        return None
    target_record, target_projection, exec_abspath, target_validation_env = target
    if not os.access(exec_abspath, os.X_OK):
        return None

    from .config import build_exec_env, resolve_env_projection

    final_env = dict(env)
    for record, _projection, env_key in resolved_dependencies:
        if env_key:
            abspath = record.get("abspath")
            if not isinstance(abspath, str):
                return None
            final_env[env_key] = abspath
    if target_env_key:
        target_abspath = target_record.get("abspath")
        if not isinstance(target_abspath, str):
            return None
        final_env[target_env_key] = target_abspath
    dependency_layers = [
        layer
        for _record, projection, _env_key in resolved_dependencies
        for layer in cast(list[dict[str, object]], projection.get("provider_layers"))
    ]
    target_provider_layers = cast(
        list[dict[str, object]],
        target_projection.get("provider_layers"),
    )
    target_provider_layer = target_provider_layers[0]
    dependency_layers = [
        layer
        for layer in dependency_layers
        if not (
            layer.get("provider_name") == target_provider_layer.get("provider_name")
            and (
                target_provider_layer.get("install_root") is None
                and target_provider_layer.get("bin_dir") is None
                or (
                    layer.get("install_root")
                    == target_provider_layer.get("install_root")
                    and layer.get("bin_dir") == target_provider_layer.get("bin_dir")
                )
            )
        )
    ]
    target_layers = cast(
        list[dict[str, object]],
        target_projection.get("target_layers"),
    )
    user_env = {
        key: target_validation_env[key]
        for key in ("HOME", "LOGNAME", "USER")
        if key in target_validation_env
    }
    lib_dir_value = env.get("ABXPKG_LIB_DIR")
    final_env = build_exec_env(
        dependency_layers,
        base_env=final_env,
        lib_dir=lib_dir_value,
    )
    final_env = build_exec_env(
        target_layers,
        base_env=final_env,
        lib_dir=lib_dir_value,
    )
    final_env.update(user_env)
    final_env["PWD"] = cwd
    exec_abspath = resolve_env_projection(exec_abspath)
    return exec_abspath, [exec_abspath, *script_args], final_env


def _validated_cached_plan(
    raw_plan: object,
    run_context: str,
    *,
    base_env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> tuple[str, dict[str, str]] | None:
    from .config import _validated_cached_plan as validate

    validated = validate(raw_plan, run_context, base_env=base_env, cwd=cwd)
    if validated is None or validated[0] is None:
        return None
    return validated[0], validated[1]


def _cached_plan_target(
    raw_plan: object,
    run_context: str,
    binary_args: list[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> tuple[str, list[str], dict[str, str]] | None:
    from .config import resolve_env_projection

    validated = _validated_cached_plan(raw_plan, run_context, base_env=env, cwd=cwd)
    if validated is None:
        return None
    exec_abspath, final_env = validated
    # Old plans can still be valid while naming a foreign env/bin alias. Repair
    # only execution, preserving stable metadata and all cache validation rules.
    exec_abspath = resolve_env_projection(exec_abspath)
    return exec_abspath, [exec_abspath, *binary_args], final_env


def _exec_target(target: tuple[str, list[str], dict[str, str]]) -> int:
    exec_abspath, exec_argv, final_env = target
    try:
        os.execvpe(exec_abspath, exec_argv, final_env)
    except OSError as err:
        print(f"abxpkg: failed to exec {exec_abspath}: {err}", file=sys.stderr)
        return 1
    return 1


def _exec_cached_plan(
    raw_plan: object,
    run_context: str,
    binary_args: list[str],
) -> int | None:
    target = _cached_plan_target(raw_plan, run_context, binary_args)
    return None if target is None else _exec_target(target)


def _format_cached_load(record: dict[str, object]) -> str | None:
    version = record.get("loaded_version")
    abspath = record.get("abspath")
    provider_name = record.get("resolved_provider_name")
    bin_name = record.get("bin_name")
    if (
        not isinstance(version, str)
        or not isinstance(abspath, str)
        or not os.path.isabs(abspath)
        or not isinstance(provider_name, str)
        or not isinstance(bin_name, str)
    ):
        return None

    rendered_abspath = f'"{abspath}"' if " " in abspath else abspath
    line = f"{version.ljust(12)} {rendered_abspath} ({provider_name}) {bin_name}"
    cwd = os.getcwd()
    if cwd != "/":
        line = line.replace(cwd + os.sep, "." + os.sep).replace(cwd, ".")
    home = os.path.expanduser("~")
    if home and home != "/":
        line = line.replace(home + os.sep, "~" + os.sep).replace(home, "~")
    return line


def _load_cached(argv: list[str]) -> int | None:
    parsed = _parse_warm_argv(argv)
    if parsed is None:
        return None
    command, raw_lib_dir, raw_names, binary_name, binary_args = parsed
    if (
        command not in {"load", "install", "add"}
        or binary_args
        or os.path.isabs(binary_name)
    ):
        return None

    lib_dir = _resolve_lib_dir(raw_lib_dir)
    if raw_names is None:
        raw_names = os.environ.get("ABXPKG_BINPROVIDERS")
    if raw_names is None:
        import abxpkg as package

        provider_names = list(package.DEFAULT_PROVIDER_NAMES)
    else:
        provider_names = [name.strip() for name in raw_names.split(",") if name.strip()]
    if not provider_names or any(
        re.fullmatch(r"[a-z][a-z0-9_-]*", name) is None for name in provider_names
    ):
        return None

    # Binary.install already returns load() for a plain fallback chain.
    # Reuse load's validated execution plan before importing every provider.
    # A single-provider install has additional provider-owned requirements;
    # it must still enter install(), even when that provider can load a binary.
    if command != "load" and len(set(provider_names)) < 2:
        return None

    os.environ["ABXPKG_LIB_DIR"] = str(lib_dir)
    if raw_names is not None:
        os.environ["ABXPKG_BINPROVIDERS"] = ",".join(provider_names)
    else:
        os.environ.pop("ABXPKG_BINPROVIDERS", None)
    run_context = warm_run_context(
        ScriptOptions(lib_dir=lib_dir, provider_names=provider_names),
        binary_name,
    )
    if run_context is None:
        return None

    for provider_name in provider_names:
        matches: list[str] = []
        for record in _cached_records(lib_dir, [provider_name], binary_name):
            raw_plan = record.get("exec_plan")
            if command != "load" and (
                not isinstance(raw_plan, dict) or raw_plan.get("install") is not True
            ):
                continue
            if _validated_cached_plan(raw_plan, run_context) is None:
                continue
            line = _format_cached_load(record)
            if line is None:
                continue
            matches.append(line)
        if len(matches) > 1:
            return None
        if matches:
            print(matches[0])
            return 0
    return None


def _cached_script_target(
    script_parsed: tuple[dict[str, str], str, str, list[str]],
    env: MutableMapping[str, str],
    cwd: str,
) -> tuple[str, list[str], dict[str, str]] | None:
    """Resolve a warm `run --script` request to its exec target, or None.

    `env` is the environment the wrapper process would run with and is mutated
    exactly as the wrapper mutates its own os.environ, so the returned exec env
    and any cold fallback observe identical inputs.
    """
    raw_options, binary_name, script_path, script_args = script_parsed
    if not os.path.isfile(script_path):
        return None
    try:
        meta = parse_script_metadata(script_path)
    except RuntimeError:
        return None
    if meta is None:
        return None
    raw_lib_dir = raw_options.get("--lib")
    lib_dir = _resolve_lib_dir(raw_lib_dir, env)
    raw_names = raw_options.get("--binproviders")
    if raw_names is None:
        raw_names = env.get("ABXPKG_BINPROVIDERS")
    if raw_names is None:
        import abxpkg as package

        provider_names = list(package.DEFAULT_PROVIDER_NAMES)
    else:
        provider_names = [name.strip() for name in raw_names.split(",") if name.strip()]
    if not provider_names or any(
        re.fullmatch(r"[a-z][a-z0-9_-]*", name) is None for name in provider_names
    ):
        return None
    env["ABXPKG_LIB_DIR"] = str(lib_dir)
    if raw_names is not None:
        env["ABXPKG_BINPROVIDERS"] = ",".join(provider_names)
    else:
        env.pop("ABXPKG_BINPROVIDERS", None)

    tool_section = meta.get("tool")
    tool_config = (
        tool_section.get("abxpkg", {}) if isinstance(tool_section, dict) else {}
    )
    for key, value in tool_config.items():
        if key != "runtime_binproviders":
            env.setdefault(str(key), str(value))
    cache_context = _script_cache_context(
        raw_options,
        binary_name,
        script_path,
        meta,
        ScriptOptions(lib_dir=lib_dir, provider_names=provider_names),
        explicit_provider_selection=raw_names is not None,
        env=env,
    )
    if cache_context is None:
        return None
    import hashlib
    import abxpkg as package

    run_context = cache_context
    plan_key = hashlib.sha256(run_context.encode()).hexdigest()
    for record in _cached_records(
        lib_dir,
        list(package.ALL_PROVIDER_NAMES),
        binary_name,
        base_env=env,
    ):
        raw_plans = record.get("script_exec_plans")
        if not isinstance(raw_plans, dict):
            continue
        target = _cached_plan_target(
            raw_plans.get(plan_key),
            run_context,
            script_args,
            env=env,
            cwd=cwd,
        )
        if target is not None:
            return target
    if tool_config.get("runtime_binproviders"):
        return None
    dependencies = [
        *meta.get("dependencies", []),
        *_deps_from_config_specs(
            (raw_options.get("--deps-from", ""),),
            base_path=os.path.dirname(os.path.realpath(script_path)),
            lib_dir=lib_dir,
            env=env,
            script_runtime=binary_name,
        ),
    ]
    return _cached_script_requests_target(
        lib_dir=lib_dir,
        provider_names=provider_names,
        binary_name=binary_name,
        dependencies=dependencies,
        explicit_provider_selection=raw_names is not None,
        script_args=script_args,
        env=env,
        cwd=cwd,
    )


def _run_cached(argv: list[str]) -> int | None:
    if any(
        _env_flag_is_true(name)
        for name in ("ABXPKG_DRY_RUN", "DRY_RUN", "ABXPKG_DEBUG", "ABXPKG_NO_CACHE")
    ):
        return None

    loaded_returncode = _load_cached(argv)
    if loaded_returncode is not None:
        return loaded_returncode

    script_parsed = _parse_script_argv(argv)
    if script_parsed is not None:
        # The wrapper's own environment is the hook's environment: resolve
        # against it in place so a cold fallback sees the same mutations.
        target = _cached_script_target(script_parsed, os.environ, os.getcwd())
        return None if target is None else _exec_target(target)

    parsed = _parse_warm_argv(argv)
    if parsed is None:
        return None
    command, raw_lib_dir, raw_provider_names, binary_name, binary_args = parsed
    if command not in {"run", "exec", "env"}:
        return None
    if command == "env" and any(
        value is not None and _none_or_stripped(value) is None
        for value in (raw_lib_dir, os.environ.get("ABXPKG_LIB_DIR"))
    ):
        return None
    lib_dir = _resolve_lib_dir(raw_lib_dir)

    raw_names = raw_provider_names
    if raw_names is None:
        raw_names = os.environ.get("ABXPKG_BINPROVIDERS")
    if raw_names is None:
        import abxpkg as package

        provider_names = list(package.DEFAULT_PROVIDER_NAMES)
    else:
        provider_names = [name.strip() for name in raw_names.split(",") if name.strip()]
    if not provider_names or any(
        re.fullmatch(r"[a-z][a-z0-9_-]*", name) is None for name in provider_names
    ):
        return None
    os.environ["ABXPKG_LIB_DIR"] = str(lib_dir)
    if raw_names is not None:
        os.environ["ABXPKG_BINPROVIDERS"] = ",".join(provider_names)
    else:
        os.environ.pop("ABXPKG_BINPROVIDERS", None)

    context = warm_run_context(
        ScriptOptions(lib_dir=lib_dir, provider_names=provider_names),
        None if command == "env" else binary_name,
    )
    if context is None:
        return None

    if command == "env":
        from .config import _load_trusted_derived_cache, _validated_cached_plan

        cache = _load_trusted_derived_cache(
            os.path.join(lib_dir, "cache", "derived.env"),
        )
        record = cache.get("env")
        if not isinstance(record, dict):
            return None
        validated = _validated_cached_plan(
            record.get("exec_plan"),
            context,
            require_executable=False,
        )
        if validated is None or validated[0] is not None:
            return None
        final_env = validated[1]
        if "--json" in binary_args:
            print(
                json.dumps(
                    render_env_delta_values(dict(os.environ), final_env),
                    indent=2,
                ),
            )
        else:
            lines = render_env_assignment_lines(dict(os.environ), final_env)
            if lines:
                print("\n".join(lines))
        return 0

    for record in _cached_records(lib_dir, provider_names, binary_name):
        result = _exec_cached_plan(
            record.get("exec_plan"),
            context,
            binary_args,
        )
        if result is not None:
            return result
    return None


_SHEBANG_SHELL_SYNTAX = frozenset("\"'\\$#")


def resolve_script_exec(
    script_path: str,
    script_args: list[str],
    *,
    env: Mapping[str, str],
    cwd: str,
) -> tuple[str, list[str], dict[str, str]] | None:
    """Return the argv/env a warm `#!/usr/bin/env -S abxpkg run --script` would exec.

    Runners that already imported abxpkg (abx-dl spawns ~60 hooks per snapshot)
    can launch the resolved interpreter directly instead of paying for a fresh
    Python interpreter, imports and cache reads in a wrapper process per hook.
    This calls the same resolver the wrapper uses, against the hook's own env.
    It returns None whenever the wrapper could observe something different
    from this process (another abxpkg install, process-global inputs such as
    HOME or a relative path, locale coercion) or the cache is cold; the caller
    must then execute the script normally so the wrapper owns that case.
    """
    if not os.path.isabs(script_path) or os.getuid() != os.geteuid():
        return None
    try:
        with open(script_path, "rb") as script_file:
            first_line = script_file.readline(4096)
    except OSError:
        return None
    if not first_line.startswith(b"#!") or not first_line.endswith(b"\n"):
        return None
    tokens = first_line[2:].decode("utf-8", errors="replace").split()
    # Only the plain form, where whitespace splitting is exactly what both the
    # kernel and `env -S` do: no quoting, escapes, ${VAR} or comments.
    if (
        len(tokens) < 4
        or not os.path.isabs(tokens[0])
        or os.path.basename(tokens[0]) != "env"
        or tokens[1] != "-S"
        or tokens[2] != "abxpkg"
        or any(char in _SHEBANG_SHELL_SYNTAX for token in tokens for char in token)
    ):
        return None

    # `env` finds abxpkg on the hook's PATH. Only that launcher running this
    # very interpreter (same venv, same sys.prefix, same abxpkg code) is
    # guaranteed to resolve exactly like this process does.
    path_entries = env.get("PATH", "").split(os.pathsep)
    if not env.get("PATH") or any(not os.path.isabs(entry) for entry in path_entries):
        return None
    launcher = next(
        (
            candidate
            for candidate in (os.path.join(entry, "abxpkg") for entry in path_entries)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK)
        ),
        None,
    )
    interpreter_dir = os.path.dirname(os.path.abspath(sys.executable))
    if launcher is None or os.path.dirname(launcher) != interpreter_dir:
        return None
    try:
        with open(launcher, "rb") as launcher_file:
            launcher_line = launcher_file.readline(4096)
    except OSError:
        return None
    launcher_interpreter = launcher_line[2:].decode("utf-8", errors="replace").strip()
    if (
        not launcher_line.startswith(b"#!")
        or os.path.dirname(
            launcher_interpreter,
        )
        != interpreter_dir
    ):
        return None

    # Values the wrapper derives from its own process state rather than `env`:
    # the default lib dir and `~` expansion (which read HOME/XDG), and
    # PEP 538 locale coercion, which exports LC_CTYPE into the wrapper's env.
    if any(env.get(key) != os.environ.get(key) for key in ("HOME", "XDG_CONFIG_HOME")):
        return None
    if env.get("PYTHONCOERCECLOCALE") != "0" and not env.get("LC_ALL"):
        effective_locale = env.get("LC_CTYPE") or env.get("LANG") or "C"
        if effective_locale in {"C", "POSIX"}:
            return None

    script_parsed = _parse_script_argv([*tokens[3:], script_path, *script_args])
    if script_parsed is None:
        return None
    raw_lib_dir = script_parsed[0].get("--lib") or env.get("ABXPKG_LIB_DIR")
    if (
        raw_lib_dir
        and _none_or_stripped(raw_lib_dir) is not None
        and not os.path.isabs(os.path.expanduser(raw_lib_dir))
    ):
        return None

    exec_env = dict(env)
    # Importing abxpkg in the wrapper sets this default (see abxpkg/__init__.py)
    # before resolution, so hooks have always inherited it.
    exec_env.setdefault("PYDANTIC_DISABLE_PLUGINS", "1")
    if any(
        _env_flag_is_true(name, exec_env)
        for name in ("ABXPKG_DRY_RUN", "DRY_RUN", "ABXPKG_DEBUG", "ABXPKG_NO_CACHE")
    ):
        return None
    # The wrapper reports PWD from getcwd(), which is the physical path.
    return _cached_script_target(script_parsed, exec_env, os.path.realpath(cwd))


def _render_env_delta_value(
    before: str | None,
    after: str,
) -> str | None:
    if before == after:
        return None
    if before:
        if after.endswith(before):
            prefix = after[: -len(before)]
            if prefix:
                return prefix
        if after.startswith(before):
            suffix = after[len(before) :]
            if suffix:
                # A path suffix already starts with its separator. Adding a
                # second colon creates an empty entry when applying the delta,
                # which can unintentionally add the current directory to PATH.
                return suffix if suffix.startswith(":") else f":{suffix}"
    return after


def render_env_delta_values(
    base_env: dict[str, str],
    final_env: dict[str, str],
) -> dict[str, str]:
    changed_values: dict[str, str] = {}
    for key, value in final_env.items():
        rendered = _render_env_delta_value(base_env.get(key), value)
        if rendered is not None:
            changed_values[key] = rendered

    ordered_keys = [
        *(["VIRTUAL_ENV"] if "VIRTUAL_ENV" in changed_values else []),
        *(["PATH"] if "PATH" in changed_values else []),
        *sorted(key for key in changed_values if key not in {"VIRTUAL_ENV", "PATH"}),
    ]
    return {key: changed_values[key] for key in ordered_keys}


def render_env_assignment_lines(
    base_env: dict[str, str],
    final_env: dict[str, str],
    *,
    prefix: str = "",
) -> list[str]:
    def render_assignment_value(value: str) -> str:
        if value and re.fullmatch(r"[A-Za-z0-9_./,:@%+=-]+", value):
            return value
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("$", "\\$")
            .replace("`", "\\`")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f'"{escaped}"'

    changed_values = render_env_delta_values(base_env, final_env)
    return [
        f"{prefix}{key}={render_assignment_value(changed_values[key])}"
        for key in changed_values
    ]


def main() -> None:
    cached_returncode = _run_cached(sys.argv[1:])
    if cached_returncode is not None:
        raise SystemExit(cached_returncode)

    from .click_cli import main as click_main

    click_main()


def abx_main() -> None:
    from .click_cli import abx_main as click_abx_main

    click_abx_main()


def __getattr__(name: str) -> Any:
    if name.startswith("__"):
        raise AttributeError(name)
    if name in {
        "ALL_PROVIDER_NAMES",
        "DEFAULT_PROVIDER_NAMES",
        "PROVIDER_CLASS_BY_NAME",
    }:
        import abxpkg as package

        value = getattr(package, name)
        globals()[name] = value
        return value
    from . import click_cli

    for override_name in (
        "build_binary",
        "build_providers",
        "run_binary_command",
    ):
        if override_name in globals():
            setattr(click_cli, override_name, globals()[override_name])
    value = getattr(click_cli, name)
    return value


__all__ = [
    "abx_main",
    "main",
    "parse_script_metadata",
    "resolve_script_exec",
]
