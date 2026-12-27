from __future__ import annotations

import asyncio
import hashlib
import json
import os
from copy import deepcopy
from inspect import isawaitable
from collections.abc import Awaitable, Mapping
from pathlib import Path
from typing import Any, ClassVar, Protocol, cast

from pydantic import ConfigDict, Field

from . import DEFAULT_PROVIDER_NAMES, PROVIDER_CLASS_BY_NAME, Binary, BinProvider
from .exceptions import BinaryLoadError
from .semver import SemVer


_REQUEST_PROJECTION_FIELDS = {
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
}

try:
    from abxbus import (
        BaseEvent,
        EventBus,
        EventConcurrencyMode,
        EventHandlerConcurrencyMode,
    )
    from abxbus.retry import retry
except (
    ModuleNotFoundError
) as err:  # pragma: no cover - exercised only without optional peer dependency
    raise ImportError(
        "abxpkg.binary_service requires the optional peer dependency abxbus. "
        "Install abxbus alongside abxpkg to use BinaryService.",
    ) from err


class BinaryRequestEvent(BaseEvent):
    """Request that abxpkg resolve or install one binary."""

    model_config = ConfigDict(extra="forbid")

    event_concurrency: EventConcurrencyMode | None = EventConcurrencyMode.PARALLEL
    event_handler_concurrency: EventHandlerConcurrencyMode | None = (
        EventHandlerConcurrencyMode.SERIAL
    )
    name: str = Field(min_length=1)
    description: str = ""
    min_version: str | None = None
    max_version: str | None = None
    postinstall_scripts: bool | None = None
    min_release_age: float | None = None
    binproviders: str | list[str] = "env"
    overrides: dict[str, Any] | None = None
    auto_install: bool | None = None
    lib_dir: Path | None = None
    install_root: Path | None = None
    bin_dir: Path | None = None
    euid: int | None = None
    dry_run: bool | None = None
    no_cache: bool | None = None
    install_timeout: int | None = None
    version_timeout: int | None = None
    base_env: dict[str, str] | None = None
    extra_env: dict[str, str] | None = None
    extra_context: dict[str, Any] = Field(default_factory=dict)
    event_timeout: float | None = 300.0


class BinaryEvent(BaseEvent):
    """Resolved binary metadata emitted after a successful request."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1)
    description: str = ""
    abspath: str = Field(min_length=1)
    version: str = ""
    sha256: str = ""
    mtime: int | None = None
    euid: int | None = None
    binproviders: str = ""
    binprovider: str = ""
    overrides: dict[str, Any] | None = None
    env: dict[str, str] = Field(default_factory=dict)
    extra_context: dict[str, Any] = Field(default_factory=dict)
    event_timeout: float | None = 10.0


class BinaryCacheBackend(Protocol):
    """Storage/projection policy used by BinaryCacheService."""

    def get(
        self,
        request: BinaryRequestEvent,
    ) -> Binary | None | Awaitable[Binary | None]: ...

    def set(
        self,
        request: BinaryRequestEvent | None,
        binary: Binary,
    ) -> None | Awaitable[None]: ...


class JSONFileBinaryCacheBackend:
    """Persistent binary cache backend backed by one real JSON file."""

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {}
        contents = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(contents, dict):
            raise ValueError(f"Invalid binary cache at {self.path}")
        return contents

    def _write(self, contents: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        pending_path = self.path.with_name(f".{self.path.name}.pending")
        pending_path.write_text(
            json.dumps(dict(contents), indent=2, sort_keys=True),
            encoding="utf-8",
        )
        pending_path.replace(self.path)

    @staticmethod
    def _request_key(request: BinaryRequestEvent) -> str:
        from .config import binary_request_cache_key

        # This backend stores an entire resolved environment. A name alone
        # cannot distinguish roots, provider choices or the caller's PATH.
        env = os.environ if request.base_env is None else request.base_env
        key = binary_request_cache_key(
            request.model_dump(include=_REQUEST_PROJECTION_FIELDS, mode="json"),
            default_provider_names=_provider_names(request.binproviders),
            env=env,
        )
        context = (
            key,
            request.lib_dir,
            os.geteuid(),
            dict(env),
            request.extra_env,
        )
        return hashlib.sha256(
            json.dumps(context, default=str, sort_keys=True).encode(),
        ).hexdigest()

    def get(self, request: BinaryRequestEvent) -> Binary | None:
        from .config import _fingerprints_match

        if request.no_cache or request.dry_run:
            return None
        cached = self._read().get(request.name)
        if not isinstance(cached, dict) or cached.pop(
            "request_key",
            None,
        ) != self._request_key(request):
            return None
        # A launcher can still exist after its symlink target has changed.
        path = cached.get("loaded_abspath")
        fingerprints = cached.pop("fingerprint", None)
        if (
            not isinstance(path, str)
            or not _fingerprints_match(fingerprints)
            or os.path.realpath(path) != fingerprints[0]["path"]
        ):
            return None
        provider_names = _provider_names(cached.pop("binproviders", "env"))
        loaded_provider_name = cached.pop("loaded_binprovider", "")
        return Binary.model_validate(
            {
                **cached,
                "binproviders": [
                    PROVIDER_CLASS_BY_NAME[name]() for name in provider_names
                ],
                "loaded_binprovider": (
                    PROVIDER_CLASS_BY_NAME[loaded_provider_name]()
                    if loaded_provider_name in PROVIDER_CLASS_BY_NAME
                    else None
                ),
            },
        )

    def set(
        self,
        request: BinaryRequestEvent | None,
        binary: Binary,
    ) -> None:
        contents = self._read()
        cached = binary.model_dump(
            mode="json",
            exclude={"binproviders", "loaded_binprovider"},
        )
        cached["binproviders"] = ",".join(
            str(provider.name) for provider in binary.binproviders
        )
        cached["loaded_binprovider"] = (
            str(binary.loaded_binprovider.name) if binary.loaded_binprovider else ""
        )
        request = request or BinaryRequestEvent(name=binary.name)
        if (
            request.no_cache
            or request.dry_run
            or not binary.loaded_binprovider
            or not binary.loaded_abspath
        ):
            return
        cached["request_key"] = self._request_key(request)
        cached["fingerprint"] = binary.loaded_binprovider._fingerprint_paths(
            [Path(binary.loaded_abspath)],
        )
        contents[request.name] = cached
        self._write(contents)

    def invalidate(
        self,
        request: BinaryRequestEvent,
        binary: Binary,
        reason: str,
    ) -> None:
        del binary, reason
        contents = self._read()
        contents.pop(request.name, None)
        self._write(contents)


async def _maybe_await(value: Any) -> Any:
    return await value if isawaitable(value) else value


def _provider_names(
    requested: str | list[str] | None,
    *,
    default_provider_names: str | list[str] | None = None,
) -> list[str]:
    names: list[str] = []
    raw_requested = (
        requested if requested not in (None, "", []) else default_provider_names
    )
    if isinstance(raw_requested, str):
        if raw_requested.strip() == "*":
            raw_names = list(DEFAULT_PROVIDER_NAMES)
        else:
            raw_names = [part.strip() for part in raw_requested.split(",")]
    elif raw_requested:
        raw_names = [str(part).strip() for part in raw_requested]
    else:
        raw_names = list(DEFAULT_PROVIDER_NAMES)

    for name in raw_names:
        if not name or name in names:
            continue
        if name not in PROVIDER_CLASS_BY_NAME:
            valid = ", ".join(PROVIDER_CLASS_BY_NAME)
            raise ValueError(
                f"Unknown abxpkg provider {name!r}. Valid providers: {valid}",
            )
        names.append(name)
    if not names:
        raise ValueError(
            "BinaryRequestEvent.binproviders did not include any providers",
        )
    return names


def _binary_event_from_binary(
    request: BinaryRequestEvent,
    binary: Binary,
    *,
    description: str,
    binproviders: str,
    overrides: dict[str, Any] | None,
    base_env: Mapping[str, str] | None,
    extra_env: Mapping[str, str] | None,
) -> BinaryEvent:
    if not binary.loaded_abspath:
        raise ValueError(f"{request.name} did not resolve to an abspath")
    provider = binary.loaded_binprovider
    provider_name = provider.name if provider is not None else ""
    binary_extra = getattr(binary, "model_extra", None) or {}
    cached_env = binary_extra.get("env")
    env = (
        dict(cached_env)
        if isinstance(cached_env, Mapping)
        else (
            BinProvider.build_exec_env(
                providers=provider.exec_env_providers(),
                base_env=base_env,
                extra_env=dict(extra_env or {}),
            )
            if provider is not None
            else BinProvider.build_exec_env(
                providers=[],
                base_env=base_env,
                extra_env=dict(extra_env or {}),
            )
        )
    )
    return BinaryEvent(
        name=request.name,
        description=description,
        abspath=str(binary.loaded_abspath),
        version=str(binary.loaded_version or ""),
        sha256=str(binary.loaded_sha256 or ""),
        mtime=binary.loaded_mtime,
        euid=binary.loaded_euid,
        binproviders=binproviders,
        binprovider=provider_name,
        overrides=overrides,
        env=env,
        extra_context=deepcopy(request.extra_context),
    )


def _binary_from_event(event: BinaryEvent) -> Binary:
    provider_names = _provider_names(
        event.binproviders or event.binprovider or "env",
        default_provider_names="env",
    )
    providers = [PROVIDER_CLASS_BY_NAME[name]() for name in provider_names]
    loaded_provider = (
        PROVIDER_CLASS_BY_NAME[event.binprovider]()
        if event.binprovider in PROVIDER_CLASS_BY_NAME
        else None
    )
    return Binary.model_validate(
        {
            "name": event.name,
            "description": event.description,
            "binproviders": providers,
            "overrides": event.overrides or {},
            "loaded_binprovider": loaded_provider,
            "loaded_abspath": event.abspath,
            "loaded_version": event.version or None,
            "loaded_sha256": event.sha256 or None,
            "loaded_mtime": event.mtime,
            "loaded_euid": event.euid,
            "env": dict(event.env),
        },
    )


def _cache_request_projection(
    request: BinaryRequestEvent,
    binary: Binary,
    *,
    env: Mapping[str, str] | None,
    request_data: Mapping[str, object] | None = None,
) -> None:
    payload = (
        dict(request_data)
        if request_data is not None
        else request.model_dump(
            include=_REQUEST_PROJECTION_FIELDS,
            mode="json",
        )
    )
    if (
        payload.get("no_cache")
        or payload.get("dry_run")
        or not binary.loaded_binprovider
        or not binary.loaded_abspath
    ):
        return
    from .config import binary_request_cache_key

    request_key = binary_request_cache_key(
        payload,
        default_provider_names=_provider_names(
            cast(str | list[str] | None, payload.get("binproviders")),
        ),
        env=env,
    )
    exec_provider = binary.loaded_binprovider
    if payload.get("euid") is None:
        exec_provider = exec_provider.get_provider_with_overrides(euid=os.geteuid())
    binary.loaded_binprovider.write_cached_request_projection(
        binary.name,
        binary.loaded_abspath,
        request_key=request_key,
        exec_provider=exec_provider,
        base_env=env,
    )


class BinaryCacheService:
    """abxbus service that projects cached Binary objects onto BinaryRequestEvent."""

    LISTENS_TO: ClassVar[list[type[BaseEvent]]] = [BinaryRequestEvent, BinaryEvent]
    EMITS: ClassVar[list[type[BaseEvent]]] = [BinaryEvent]

    def __init__(
        self,
        bus: EventBus,
        *,
        backend: BinaryCacheBackend,
        validate_cached_path: bool = True,
        base_env: Mapping[str, str] | None = None,
        extra_env: Mapping[str, str] | None = None,
    ):
        self.bus = bus
        self.backend = backend
        self.validate_cached_path = validate_cached_path
        self.base_env = base_env
        self.extra_env = extra_env
        self.bus.on(BinaryRequestEvent, self.on_BinaryRequestEvent)
        self.bus.on(BinaryEvent, self.on_BinaryEvent)

    def _cache_request(self, event: BinaryRequestEvent) -> BinaryRequestEvent:
        # Cache reads and writes must see the same effective environment,
        # including service defaults and an explicitly empty caller environment.
        if self.base_env is None and not self.extra_env:
            return event
        return event.model_copy(
            update={
                "base_env": self.base_env if event.base_env is None else event.base_env,
                "extra_env": {**(self.extra_env or {}), **(event.extra_env or {})},
            },
        )

    async def on_BinaryRequestEvent(self, event: BinaryRequestEvent) -> str | None:
        if event.no_cache or event.dry_run:
            return None

        request = self._cache_request(event)
        cached = await _maybe_await(self.backend.get(request))
        if cached is None:
            return None
        if not isinstance(cached, Binary):
            cached = Binary.model_validate(cached)

        invalid_reason = self._invalid_cached_binary_reason(event, cached)
        if invalid_reason:
            invalidate = getattr(self.backend, "invalidate", None)
            if invalidate is not None:
                await _maybe_await(invalidate(request, cached, invalid_reason))
            return None

        binary_event = _binary_event_from_binary(
            event,
            cached,
            description=event.description or cached.description,
            binproviders=",".join(_provider_names(event.binproviders)),
            overrides=dict(event.overrides or cached.overrides or {}),
            base_env=request.base_env,
            extra_env=request.extra_env,
        )
        _cache_request_projection(
            event,
            cached,
            env=request.base_env,
        )
        await event.emit(binary_event).now()
        return binary_event.abspath

    async def on_BinaryEvent(self, event: BinaryEvent) -> None:
        request = await self.bus.find(
            BinaryRequestEvent,
            past=True,
            future=False,
            where=lambda candidate: self.bus.event_is_child_of(event, candidate),
        )
        request = (
            self._cache_request(request)
            if isinstance(request, BinaryRequestEvent)
            else None
        )
        if request is not None and (request.no_cache or request.dry_run):
            return
        binary = _binary_from_event(event)
        await _maybe_await(self.backend.set(request, binary))

    def _invalid_cached_binary_reason(
        self,
        event: BinaryRequestEvent,
        binary: Binary,
    ) -> str:
        if binary.name and binary.name != event.name:
            return (
                f"cached binary name {binary.name!r} did not match "
                f"request {event.name!r}"
            )
        if not binary.loaded_abspath:
            return "cached binary did not include loaded_abspath"
        if self.validate_cached_path and not Path(binary.loaded_abspath).exists():
            return f"cached binary path does not exist: {binary.loaded_abspath}"
        min_version = SemVer(event.min_version) if event.min_version else None
        if (
            min_version
            and binary.loaded_version
            and binary.loaded_version < min_version
        ):
            return (
                f"cached binary version {binary.loaded_version} is below "
                f"requested minimum {min_version}"
            )
        max_version = SemVer(event.max_version) if event.max_version else None
        if max_version and (
            binary.loaded_version is None or binary.loaded_version > max_version
        ):
            return (
                f"cached binary version {binary.loaded_version} exceeds "
                f"requested maximum {max_version}"
            )
        return ""


class BinaryService:
    """abxbus service that resolves BinaryRequestEvent using native abxpkg providers."""

    LISTENS_TO: ClassVar[list[type[BaseEvent]]] = [BinaryRequestEvent]
    EMITS: ClassVar[list[type[BaseEvent]]] = [BinaryEvent]

    def __init__(
        self,
        bus: EventBus,
        *,
        auto_install: bool = True,
        provider_names: str | list[str] | None = None,
        description: str = "",
        min_version: str | None = None,
        max_version: str | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        overrides: Mapping[str, Any] | None = None,
        lib_dir: Path | None = None,
        install_root: Path | None = None,
        bin_dir: Path | None = None,
        euid: int | None = None,
        dry_run: bool = False,
        no_cache: bool = False,
        install_timeout: int | None = None,
        version_timeout: int | None = None,
        base_env: Mapping[str, str] | None = None,
        extra_env: Mapping[str, str] | None = None,
    ):
        self.bus = bus
        self.auto_install = auto_install
        self.provider_names = provider_names
        self.description = description
        self.min_version = min_version
        self.max_version = max_version
        self.postinstall_scripts = postinstall_scripts
        self.min_release_age = min_release_age
        self.overrides = dict(overrides or {})
        self.lib_dir = lib_dir
        self.install_root = install_root
        self.bin_dir = bin_dir
        self.euid = euid
        self.dry_run = dry_run
        self.no_cache = no_cache
        self.install_timeout = install_timeout
        self.version_timeout = version_timeout
        self.base_env = base_env
        self.extra_env = extra_env
        self.bus.on(BinaryRequestEvent, self.on_BinaryRequestEvent)

    async def on_BinaryRequestEvent(self, event: BinaryRequestEvent) -> str | None:
        existing = await self._find_binary_event(event)
        if existing is not None:
            return existing.abspath

        cached = self._cached_binary_event(event)
        if cached is not None:
            await event.emit(cached).now()
            return cached.abspath

        try:
            loaded = await asyncio.to_thread(self._load, event)
        except BinaryLoadError:
            # An installed package may still need dependency reconciliation.
            pass
        else:
            # _load returns None for a missing or unusable explicit path.
            # Its basename is not a request to install a replacement package.
            if loaded is None:
                return None
            if loaded.loaded_abspath:
                return await self._emit_binary_event(event, loaded)

        auto_install = (
            self.auto_install if event.auto_install is None else event.auto_install
        )
        if not auto_install:
            return None

        existing = await self._find_binary_event(event)
        if existing is not None:
            return existing.abspath
        installed = await self._install_or_find(event)
        if isinstance(installed, BinaryEvent):
            return installed.abspath
        return await self._emit_binary_event(event, installed)

    async def _find_binary_event(
        self,
        event: BinaryRequestEvent,
    ) -> BinaryEvent | None:
        existing = await self.bus.find(
            BinaryEvent,
            child_of=event,
            past=True,
            future=False,
            name=event.name,
            where=lambda candidate: bool(candidate.abspath),
        )
        return existing if isinstance(existing, BinaryEvent) else None

    def _load(self, event: BinaryRequestEvent) -> Binary | None:
        if event.name.startswith(("/", "./", "../", "~/")):
            path = Path(event.name).expanduser()
            if not path.is_file():
                return None
            # An explicit host command must be executable. Package-only
            # requests can instead point at readable module/extension artifacts.
            if "env" in self._provider_names(event.binproviders) and not os.access(
                path,
                os.X_OK,
            ):
                return None
        return self._binary_for_event(event).load(
            no_cache=self._no_cache_for_event(event),
        )

    def _cached_binary_event(self, event: BinaryRequestEvent) -> BinaryEvent | None:
        if self._no_cache_for_event(event):
            return None
        from .config import (
            _load_cached_request_projection,
            build_exec_env,
            default_abxpkg_lib_dir,
        )

        provider_names = self._provider_names(event.binproviders)
        cached = _load_cached_request_projection(
            event.lib_dir or self.lib_dir or default_abxpkg_lib_dir(),
            self._projection_request_for_event(event),
            provider_names,
            base_env=self._base_env_for_event(event),
        )
        if cached is None:
            return None
        record, _projection, abspath, cached_env = cached
        extra_env = self._extra_env_for_event(event)
        raw_mtime = record.get("mtime")
        raw_euid = record.get("loaded_euid")
        return BinaryEvent(
            name=event.name,
            description=self._description_for_event(event),
            abspath=abspath,
            version=(
                str(record["loaded_version"])
                if record.get("loaded_version") is not None
                else ""
            ),
            sha256=(
                str(record["loaded_sha256"])
                if record.get("loaded_sha256") is not None
                else ""
            ),
            mtime=raw_mtime if isinstance(raw_mtime, int) else None,
            euid=raw_euid if isinstance(raw_euid, int) else None,
            binproviders=",".join(provider_names),
            binprovider=str(
                record.get("resolved_provider_name")
                or record.get("provider_name")
                or "",
            ),
            overrides=self._overrides_for_event(event),
            env=build_exec_env([], base_env=cached_env, extra_env=extra_env),
            extra_context=dict(event.extra_context),
        )

    # Providers already serialize installs across processes with kernel flock.
    # This gate only bounds local worker threads. Persisting a second PID-based
    # lock in a download cache survives aborted Docker builds and PID reuse.
    @retry(
        max_attempts=1,
        semaphore_limit=1,
        semaphore_scope="global",
        semaphore_name=lambda self, event: self._install_semaphore_name(event),
        semaphore_timeout=300,
        semaphore_lax=False,
    )
    async def _install_or_find(self, event: BinaryRequestEvent) -> Binary | BinaryEvent:
        existing = await self._find_binary_event(event)
        if existing is not None:
            return existing
        return await asyncio.to_thread(
            self._binary_for_event(event).install,
            no_cache=self._no_cache_for_event(event),
            dry_run=self._dry_run_for_event(event),
            postinstall_scripts=self._postinstall_scripts_for_event(event),
            min_release_age=self._min_release_age_for_event(event),
        )

    def _install_semaphore_name(self, event: BinaryRequestEvent) -> str:
        roots: list[str] = []
        for provider in self._providers_for_event(event):
            root = provider.install_root or provider.bin_dir
            roots.append(
                str(Path(root).expanduser().resolve())
                if root is not None
                else provider.name,
            )
        return "abxpkg:install:" + "|".join(roots)

    def _binary_for_event(self, event: BinaryRequestEvent) -> Binary:
        return Binary(
            name=event.name,
            description=self._description_for_event(event),
            min_version=(
                SemVer(min_version)
                if (min_version := self._min_version_for_event(event))
                else None
            ),
            max_version=(
                SemVer(max_version)
                if (max_version := self._max_version_for_event(event))
                else None
            ),
            postinstall_scripts=self._postinstall_scripts_for_event(event),
            min_release_age=self._min_release_age_for_event(event),
            binproviders=self._providers_for_event(event),
            overrides=self._overrides_for_event(event),
        )

    def _providers_for_event(self, event: BinaryRequestEvent) -> list[BinProvider]:
        names = self._provider_names(event.binproviders)
        providers: list[BinProvider] = []
        for name in names:
            install_root = (
                self.install_root if event.install_root is None else event.install_root
            )
            lib_dir = self.lib_dir if event.lib_dir is None else event.lib_dir
            kwargs: dict[str, Any] = {"dry_run": self._dry_run_for_event(event)}
            for key, value in (
                ("install_root", install_root),
                ("bin_dir", self.bin_dir if event.bin_dir is None else event.bin_dir),
                ("euid", self.euid if event.euid is None else event.euid),
                (
                    "install_timeout",
                    self.install_timeout
                    if event.install_timeout is None
                    else event.install_timeout,
                ),
                (
                    "version_timeout",
                    self.version_timeout
                    if event.version_timeout is None
                    else event.version_timeout,
                ),
            ):
                if value is not None:
                    kwargs[key] = value
            if install_root is None and lib_dir is not None:
                kwargs["install_root"] = lib_dir / name
            providers.append(PROVIDER_CLASS_BY_NAME[name](**kwargs))
        return providers

    def _dry_run_for_event(self, event: BinaryRequestEvent) -> bool:
        return self.dry_run if event.dry_run is None else event.dry_run

    def _no_cache_for_event(self, event: BinaryRequestEvent) -> bool:
        no_cache = self.no_cache if event.no_cache is None else event.no_cache
        return no_cache or self._dry_run_for_event(event)

    def _description_for_event(self, event: BinaryRequestEvent) -> str:
        return event.description or self.description

    def _max_version_for_event(self, event: BinaryRequestEvent) -> str | None:
        return self.max_version if event.max_version is None else event.max_version

    def _min_version_for_event(self, event: BinaryRequestEvent) -> str | None:
        return self.min_version if event.min_version is None else event.min_version

    def _postinstall_scripts_for_event(
        self,
        event: BinaryRequestEvent,
    ) -> bool | None:
        return (
            self.postinstall_scripts
            if event.postinstall_scripts is None
            else event.postinstall_scripts
        )

    def _min_release_age_for_event(self, event: BinaryRequestEvent) -> float | None:
        return (
            self.min_release_age
            if event.min_release_age is None
            else event.min_release_age
        )

    def _overrides_for_event(self, event: BinaryRequestEvent) -> dict[str, Any]:
        overrides = dict(self.overrides if event.overrides is None else event.overrides)
        if event.name.startswith(("/", "./", "../", "~/")):
            # Binary.name normalizes paths to basenames. Keep an explicitly
            # requested path pinned so a missing file cannot resolve via PATH.
            # Warm-cache name equivalence must not relax this cold-load contract:
            # it is evidence reuse for one exact file, not permission to replace it.
            abspath = str(Path(event.name).expanduser().absolute())
            for provider_name in self._provider_names(event.binproviders):
                overrides[provider_name] = {
                    **overrides.get(provider_name, {}),
                    "abspath": abspath,
                }
        return overrides

    def _base_env_for_event(
        self,
        event: BinaryRequestEvent,
    ) -> Mapping[str, str] | None:
        return self.base_env if event.base_env is None else event.base_env

    def _extra_env_for_event(self, event: BinaryRequestEvent) -> dict[str, str]:
        return {
            **dict(self.extra_env or {}),
            **dict(event.extra_env or {}),
        }

    def _projection_request_for_event(
        self,
        event: BinaryRequestEvent,
    ) -> dict[str, object]:
        request = event.model_dump(include=_REQUEST_PROJECTION_FIELDS, mode="json")
        request.update(
            {
                "min_version": self._min_version_for_event(event),
                "max_version": self._max_version_for_event(event),
                "postinstall_scripts": self._postinstall_scripts_for_event(event),
                "min_release_age": self._min_release_age_for_event(event),
                "binproviders": self._provider_names(event.binproviders),
                "overrides": (
                    event.overrides
                    if event.overrides is not None
                    else (self.overrides or None)
                ),
                "install_root": event.install_root or self.install_root,
                "bin_dir": event.bin_dir or self.bin_dir,
                "euid": self.euid if event.euid is None else event.euid,
                "dry_run": self._dry_run_for_event(event),
                "no_cache": self._no_cache_for_event(event),
                "install_timeout": (
                    self.install_timeout
                    if event.install_timeout is None
                    else event.install_timeout
                ),
                "version_timeout": (
                    self.version_timeout
                    if event.version_timeout is None
                    else event.version_timeout
                ),
            },
        )
        return request

    def _provider_names(self, requested: str | list[str] | None) -> list[str]:
        return _provider_names(
            requested,
            default_provider_names=self.provider_names,
        )

    async def _emit_binary_event(
        self,
        request: BinaryRequestEvent,
        binary: Binary,
    ) -> str:
        event = _binary_event_from_binary(
            request,
            binary,
            description=self._description_for_event(request),
            binproviders=",".join(self._provider_names(request.binproviders)),
            overrides=self._overrides_for_event(request),
            base_env=self._base_env_for_event(request),
            extra_env=self._extra_env_for_event(request),
        )
        _cache_request_projection(
            request,
            binary,
            env=self._base_env_for_event(request),
            request_data=self._projection_request_for_event(request),
        )
        await request.emit(event).now()
        return event.abspath
