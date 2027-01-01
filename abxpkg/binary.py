__package__ = "abxpkg"

from typing import Any, TYPE_CHECKING
from typing import Self
from pathlib import Path

from pydantic import (
    Field,
    model_validator,
    computed_field,
    field_validator,
    validate_call,
    field_serializer,
    ConfigDict,
    InstanceOf,
)

from .semver import SemVer
from .config import resolve_env_projection
from .shallowbinary import ShallowBinary
from .binprovider import BinProvider, EnvProvider, BinaryOverrides
from .logging import (
    format_exception_with_output,
    format_raised_exception,
    get_logger,
    log_method_call,
)
from .exceptions import (
    BinaryInstallError,
    BinaryLoadError,
    BinaryUpdateError,
    BinaryUninstallError,
)
from .base_types import (
    BinName,
    bin_abspath,
    bin_abspaths,
    HostBinPath,
    BinProviderName,
    PATHStr,
)

if TYPE_CHECKING:
    from concurrent.futures import Future

DEFAULT_PROVIDER = EnvProvider()
logger = get_logger(__name__)


class Binary(ShallowBinary):
    model_config = ConfigDict(
        extra="allow",
        populate_by_name=True,
        validate_default=True,
        validate_assignment=True,
        from_attributes=True,
        revalidate_instances="always",
        arbitrary_types_allowed=True,
    )

    name: BinName = ""
    description: str = ""

    binproviders: list[InstanceOf[BinProvider]] = Field(  # ty: ignore[invalid-assignment] https://github.com/astral-sh/ty/issues/2403
        default_factory=lambda: [DEFAULT_PROVIDER],
        # EnvProvider has already validated the default. Revalidating that
        # Python object in JSON mode rejects its Path-valued install_root.
        # Explicit provider lists still go through InstanceOf validation.
        validate_default=False,
    )
    overrides: BinaryOverrides = Field(default_factory=dict)

    min_version: SemVer | None = None
    max_version: SemVer | None = None

    postinstall_scripts: bool | None = Field(
        default=None,
        description=(
            "Allow post-install scripts during package installation. "
            "Defaults to the selected provider's configured behavior if unset."
        ),
    )
    min_release_age: float | None = Field(
        default=None,
        description=(
            "Minimum days since publication before a package can be installed. "
            "Defaults to the selected provider's configured behavior if unset."
        ),
    )

    # bin_filename:  see below
    # is_executable: see below
    # is_script
    # is_valid: see below

    @model_validator(mode="before")
    @classmethod
    def preserve_explicit_path(cls, data: Any) -> Any:
        # BinName reduces paths to basenames. Capture the requested launcher
        # first, without resolving symlinks (venvs and package wrappers rely
        # on their launch path). Never mutate a caller's provider defaults.
        if not isinstance(data, dict):
            return data
        name = data.get("name")
        if not isinstance(name, str) or not name.startswith(("/", "./", "../", "~/")):
            return data
        path = Path(name).expanduser().absolute()
        overrides = dict(data.get("overrides") or {})
        for provider in data.get("binproviders", [DEFAULT_PROVIDER]) or ():
            if not isinstance(provider, BinProvider):
                return data
            overrides[provider.name] = {
                **overrides.get(provider.name, {}),
                **provider.explicit_abspath_overrides(path)[provider.name],
            }
        return {**data, "name": path.name, "overrides": overrides}

    @model_validator(mode="after")
    def validate_model(self) -> Self:
        assert self.binproviders, f"No providers were given for package {self.name}"

        # pull in any overrides from the binproviders
        for binprovider in self.binproviders:
            overrides_for_bin = binprovider.overrides.get(self.name, {})
            if overrides_for_bin:
                self.overrides[binprovider.name] = {
                    **overrides_for_bin,
                    **self.overrides.get(binprovider.name, {}),
                }

        return self

    @field_validator("loaded_abspath", mode="before")
    def parse_abspath(cls, value: Any) -> str | None:
        # Pydantic's JSON path validator needs a string even when a launcher
        # was resolved here. HostBinPath validates it and returns a Path.
        path = bin_abspath(value) if value else None
        return str(path) if path else None

    @field_validator("loaded_version", mode="before")
    def parse_version(cls, value: Any) -> SemVer | None:
        return SemVer(value) if value else None

    @field_validator("min_version", "max_version", mode="before")
    def parse_version_bound(cls, value: Any) -> SemVer | None:
        # None leaves this version bound unconstrained.
        return SemVer(value) if value else None

    @field_serializer("overrides", when_used="json")
    def serialize_overrides(
        self,
        overrides: BinaryOverrides,
    ) -> dict[BinProviderName, dict[str, Any]]:
        def serialize_value(value: Any) -> Any:
            if value is None or isinstance(value, str | int | float | bool):
                return value
            if isinstance(value, SemVer):
                return str(value)
            if isinstance(value, dict):
                return {
                    str(key): serialize_value(nested_value)
                    for key, nested_value in value.items()
                }
            if isinstance(value, list | tuple):
                return [serialize_value(item) for item in value]
            return str(value)

        return {
            binprovider_name: {
                override_key: serialize_value(override_value)
                for override_key, override_value in binprovider_overrides.items()
            }
            for binprovider_name, binprovider_overrides in overrides.items()
        }

    @computed_field
    @property
    def loaded_abspaths(self) -> dict[BinProviderName, list[HostBinPath]]:
        if not self.loaded_abspath:
            # binary has not been loaded yet
            return {}

        all_bin_abspaths = (
            {self.loaded_binprovider.name: [self.loaded_abspath]}
            if self.loaded_binprovider
            else {}
        )
        for binprovider in self.binproviders:
            if not binprovider.PATH:
                continue
            for abspath in bin_abspaths(self.name, PATH=binprovider.PATH):
                existing = all_bin_abspaths.get(binprovider.name, [])
                if abspath not in existing:
                    all_bin_abspaths[binprovider.name] = [
                        *existing,
                        abspath,
                    ]
        return all_bin_abspaths

    @computed_field
    @property
    def loaded_bin_dirs(self) -> dict[BinProviderName, PATHStr]:
        return {
            provider_name: ":".join(
                [str(bin_abspath.parent) for bin_abspath in bin_abspaths],
            )
            for provider_name, bin_abspaths in self.loaded_abspaths.items()
        }

    @property
    def abspaths(self) -> dict[BinProviderName, list[HostBinPath]]:
        """Backward-compatible read alias for loaded_abspaths."""
        return self.loaded_abspaths

    @computed_field
    @property
    def python_name(self) -> str:
        return self.name.replace("-", "_").replace(".", "_")

    @computed_field
    @property
    def is_valid(self) -> bool:
        """Pure loaded-state check used by debug logging.

        Logging calls this while formatting return values, so it must stay fast
        and side-effect free. Keep overrides as cheap predicates only; never do
        resolution, subprocess work, cache mutation, or any other side effect.
        """
        if not (self.name and self.loaded_abspath and self.loaded_version):
            return False
        if self.min_version and self.loaded_version < self.min_version:
            return False
        if self.max_version and self.loaded_version > self.max_version:
            return False
        return True

    @log_method_call()
    def get_binprovider(
        self,
        binprovider_name: BinProviderName,
        **extra_overrides,
    ) -> InstanceOf[BinProvider]:
        for binprovider in self.binproviders:
            if binprovider.name == binprovider_name:
                overrides_for_binprovider = {
                    self.name: self.overrides.get(binprovider_name, {}),
                }
                provider = binprovider.get_provider_with_overrides(
                    overrides=overrides_for_binprovider,
                    **extra_overrides,
                )
                if isinstance(provider, EnvProvider) and provider.name == "env":
                    # Only env searches PATH for compatible releases. Bash
                    # inherits EnvProvider but probes a single managed path,
                    # whose cached version must be shared across requests.
                    provider._min_version = self.min_version
                    provider._max_version = self.max_version
                provider.set_projection_providers(self.binproviders, discovery=True)
                return provider

        raise KeyError(
            f"{binprovider_name} is not a supported BinProvider for Binary(name={self.name})",
        )

    def _debug_provider_failure(
        self,
        operation: str,
        provider: BinProvider,
        err: Exception,
    ) -> None:
        logger.debug("%s", format_raised_exception(err))

    def _binprovider_order(
        self,
        binproviders: list[BinProviderName] | None = None,
    ) -> list[BinProvider]:
        selected_providers: list[BinProvider] = []
        for binprovider in self.binproviders:
            if binproviders and binprovider.name not in binproviders:
                continue
            selected_providers.append(binprovider)
        return selected_providers

    def _validated_loaded_copy(
        self,
        provider: BinProvider,
        *,
        abspath: HostBinPath | None,
        version: SemVer | None,
        sha256: str | None,
        mtime: int | None,
        euid: int | None,
    ) -> Self:
        """Return a loaded copy and enforce the Binary-level version bounds.

        Providers can legitimately resolve a binary that still fails this
        Binary's declared version bounds. Keeping the final validation here makes
        install/load/update all share one consistent check.
        """
        result = self.model_copy(
            deep=True,
            update={
                "loaded_binprovider": provider,
                "loaded_abspath": abspath,
                "loaded_version": version,
                "loaded_sha256": sha256,
                "loaded_mtime": mtime,
                "loaded_euid": euid,
            },
        )
        if not result.is_valid:
            # BinaryOperationError already labels each failure by provider.
            bounds = []
            if self.min_version is not None:
                bounds.append(f"min_version {self.min_version}")
            if self.max_version is not None:
                bounds.append(f"max_version {self.max_version}")
            if not bounds or not result.loaded_version:
                raise ValueError(f"Could not resolve {self.name} and its version")
            raise ValueError(
                f"{self.name} {result.loaded_version} does not satisfy {' and '.join(bounds)}",
            )
        if abspath is not None:
            source_path = Path(resolve_env_projection(abspath))
            for candidate in self.binproviders:
                owner = self.get_binprovider(candidate.name)
                if owner.env_projection_target(source_path) is None:
                    continue
                if owner.name == provider.name and owner.get_install_args(
                    self.name,
                    quiet=True,
                ) == provider.get_install_args(self.name, quiet=True):
                    continue
                # Env may expose a managed entrypoint, but only its owner can
                # validate the current request's installation requirements.
                owned = owner.load(self.name)
                if (
                    owned is None
                    or owned.loaded_abspath is None
                    or Path(resolve_env_projection(owned.loaded_abspath)) != source_path
                ):
                    raise ValueError(
                        f"{owner.name} does not accept {source_path} for {self.name}",
                    )
        return result

    # Build each call schema only when used, as BinProvider already does.
    # Loading/installing a binary must not compile update/uninstall validators.
    @validate_call(config=ConfigDict(defer_build=True))
    @log_method_call(include_result=True)
    def install(
        self,
        binproviders: list[BinProviderName] | None = None,
        no_cache: bool = False,
        dry_run: bool | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        **extra_overrides,
    ) -> Self:
        assert self.name, f"No binary name was provided! {self}"

        if self.is_valid and not no_cache:
            logger.debug(
                "Skipping install for %s because it is already valid",
                self.name,
            )
            return self

        if binproviders is not None and len(list(binproviders)) == 0:
            logger.debug(
                "Skipping install for %s because binproviders list was empty",
                self.name,
            )
            return self

        inner_exc: Exception | None = None
        errors = {}
        binary_postinstall_scripts = (
            self.postinstall_scripts
            if postinstall_scripts is None
            else postinstall_scripts
        )
        binary_min_release_age = (
            self.min_release_age if min_release_age is None else min_release_age
        )
        selected_providers = self._binprovider_order(binproviders)
        # A fallback chain can reuse an existing binary, but an explicit
        # install must still resolve the selected provider's install cache key
        # and honor its package and security controls, not just find a CLI.
        if (
            len(selected_providers) > 1
            and not no_cache
            and not dry_run
            and not (
                dry_run is None
                and any(provider.dry_run for provider in selected_providers)
            )
            and not self.overrides
            and not extra_overrides
            and binary_postinstall_scripts is None
            and binary_min_release_age is None
        ):
            try:
                return self._load(binproviders=binproviders, parallel=True)
            except BinaryLoadError:
                pass
        for binprovider in selected_providers:
            provider = binprovider
            try:
                provider = self.get_binprovider(
                    binprovider_name=binprovider.name,
                    dry_run=dry_run,
                    **extra_overrides,
                )
                with provider._install_context(selected_providers):
                    installed_bin = provider.install(
                        self.name,
                        no_cache=no_cache,
                        dry_run=dry_run,
                        # Only pass Binary/caller-level controls as overrides. Provider
                        # defaults must remain provider-owned so cached installs can
                        # return before probing package-manager feature support.
                        postinstall_scripts=binary_postinstall_scripts,
                        min_release_age=binary_min_release_age,
                        min_version=self.min_version,
                        max_version=self.max_version,
                    )
                if installed_bin is not None and installed_bin.loaded_abspath:
                    installed = self._validated_loaded_copy(
                        installed_bin.loaded_binprovider or provider,
                        abspath=installed_bin.loaded_abspath,
                        version=installed_bin.loaded_version,
                        sha256=installed_bin.loaded_sha256,
                        mtime=installed_bin.loaded_mtime,
                        euid=installed_bin.loaded_euid,
                    )
                    if (
                        not provider.dry_run
                        and selected_providers
                        and provider.name != selected_providers[0].name
                    ):
                        return self.load(
                            binproviders=binproviders,
                            no_cache=no_cache,
                            **extra_overrides,
                        )
                    return installed
            except Exception as err:
                inner_exc = err
                errors[binprovider.name] = format_exception_with_output(err)
                self._debug_provider_failure("install", provider, err)

        provider_names = ", ".join(
            binproviders or [p.name for p in self.binproviders],
        )
        raise BinaryInstallError(self.name, provider_names, errors) from inner_exc

    @validate_call(config=ConfigDict(defer_build=True))
    @log_method_call(include_result=True)
    def load(
        self,
        binproviders: list[BinProviderName] | None = None,
        no_cache=False,
        **extra_overrides,
    ) -> Self:
        return self._load(
            binproviders=binproviders,
            no_cache=no_cache,
            **extra_overrides,
        )

    def _load(
        self,
        binproviders: list[BinProviderName] | None = None,
        no_cache: bool = False,
        *,
        parallel: bool = False,
        **extra_overrides,
    ) -> Self:
        assert self.name, f"No binary name was provided! {self}"

        # if we're already loaded, skip loading
        if self.is_valid and not no_cache:
            logger.debug("Skipping load for %s because it is already valid", self.name)
            return self

        # if binproviders list is passed but it's empty, skip loading
        if binproviders is not None and len(list(binproviders)) == 0:
            logger.debug(
                "Skipping load for %s because binproviders list was empty",
                self.name,
            )
            return self

        inner_exc: Exception | None = None
        errors = {}
        selected_providers = self._binprovider_order(binproviders)

        def load_provider(
            binprovider: BinProvider,
        ) -> tuple[BinProvider, ShallowBinary | None]:
            provider = self.get_binprovider(
                binprovider_name=binprovider.name,
                **extra_overrides,
            )
            if parallel and (
                getattr(provider.set_projection_providers, "__func__", None)
                is not BinProvider.set_projection_providers
            ):
                # Projection discovery can initialize another provider's PATH.
                # Keep that context private too, so workers never mutate the
                # original models while another worker is copying them.
                provider.set_projection_providers(
                    [item.model_copy(deep=True) for item in self.binproviders],
                    discovery=True,
                )
            return provider, provider.load(self.name, no_cache=no_cache)

        futures: list[Future[tuple[BinProvider, ShallowBinary | None]]] = []
        for index, binprovider in enumerate(selected_providers):
            provider = binprovider
            try:
                if parallel and index == 1 and len(selected_providers) > 2:
                    import os
                    from concurrent.futures import ThreadPoolExecutor
                    from contextvars import copy_context

                    # A hit in the first provider should not start any fallback
                    # work. Otherwise overlap subprocess/disk discovery, retaining
                    # each provider's own load/cache path and isolated model copy.
                    # Mixed sudo identities still need a Python preexec callback,
                    # which is unsafe after forking from worker threads.
                    if os.getuid() == os.geteuid():
                        with ThreadPoolExecutor(
                            max_workers=min(8, len(selected_providers) - 1),
                        ) as pool:
                            futures = [
                                pool.submit(copy_context().run, load_provider, item)
                                for item in selected_providers[1:]
                            ]
                        # Join before selection: Env discovery may publish a
                        # projection, and no check may race a subsequent install
                        # or validation. Completion order never changes priority.
                provider, installed_bin = (
                    futures[index - 1].result()
                    if futures
                    else load_provider(binprovider)
                )
                if installed_bin is not None and installed_bin.loaded_abspath:
                    return self._validated_loaded_copy(
                        installed_bin.loaded_binprovider or provider,
                        abspath=installed_bin.loaded_abspath,
                        version=installed_bin.loaded_version,
                        sha256=installed_bin.loaded_sha256,
                        mtime=installed_bin.loaded_mtime,
                        euid=installed_bin.loaded_euid,
                    )
                if detail := provider.get_load_error(self.name):
                    errors[provider.name] = detail
            except Exception as err:
                inner_exc = err
                errors[binprovider.name] = format_exception_with_output(err)
                self._debug_provider_failure("load", provider, err)

        provider_names = ", ".join(
            binproviders or [p.name for p in self.binproviders],
        )
        raise BinaryLoadError(self.name, provider_names, errors) from inner_exc

    @validate_call(config=ConfigDict(defer_build=True))
    @log_method_call(include_result=True)
    def update(
        self,
        binproviders: list[BinProviderName] | None = None,
        no_cache: bool = False,
        dry_run: bool | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        **extra_overrides,
    ) -> Self:
        assert self.name, f"No binary name was provided! {self}"

        if binproviders is not None and len(list(binproviders)) == 0:
            logger.debug(
                "Skipping update for %s because binproviders list was empty",
                self.name,
            )
            return self

        inner_exc: Exception | None = None
        errors = {}
        binary_postinstall_scripts = (
            self.postinstall_scripts
            if postinstall_scripts is None
            else postinstall_scripts
        )
        binary_min_release_age = (
            self.min_release_age if min_release_age is None else min_release_age
        )
        selected_providers = self._binprovider_order(binproviders)
        for binprovider in selected_providers:
            provider = binprovider
            try:
                provider = self.get_binprovider(
                    binprovider_name=binprovider.name,
                    dry_run=dry_run,
                    **extra_overrides,
                )
                with provider._install_context(selected_providers):
                    updated_bin = provider.update(
                        self.name,
                        no_cache=no_cache,
                        dry_run=dry_run,
                        postinstall_scripts=binary_postinstall_scripts,
                        min_release_age=binary_min_release_age,
                        min_version=self.min_version,
                        max_version=self.max_version,
                    )
                if updated_bin is not None and updated_bin.loaded_abspath:
                    return self._validated_loaded_copy(
                        updated_bin.loaded_binprovider or provider,
                        abspath=updated_bin.loaded_abspath,
                        version=updated_bin.loaded_version,
                        sha256=updated_bin.loaded_sha256,
                        mtime=updated_bin.loaded_mtime,
                        euid=updated_bin.loaded_euid,
                    )
            except Exception as err:
                inner_exc = err
                errors[binprovider.name] = format_exception_with_output(err)
                self._debug_provider_failure("update", provider, err)

        provider_names = ", ".join(
            binproviders or [p.name for p in self.binproviders],
        )
        raise BinaryUpdateError(self.name, provider_names, errors) from inner_exc

    @validate_call(config=ConfigDict(defer_build=True))
    @log_method_call(include_result=True)
    def uninstall(
        self,
        binproviders: list[BinProviderName] | None = None,
        no_cache: bool = False,
        dry_run: bool | None = None,
        postinstall_scripts: bool | None = None,
        min_release_age: float | None = None,
        **extra_overrides,
    ) -> Self:
        assert self.name, f"No binary name was provided! {self}"

        if binproviders is not None and len(list(binproviders)) == 0:
            logger.debug(
                "Skipping uninstall for %s because binproviders list was empty",
                self.name,
            )
            return self

        inner_exc: Exception | None = None
        errors = {}
        binary_postinstall_scripts = (
            self.postinstall_scripts
            if postinstall_scripts is None
            else postinstall_scripts
        )
        binary_min_release_age = (
            self.min_release_age if min_release_age is None else min_release_age
        )
        uninstall_candidates: list[BinProvider] = []
        for binprovider in self._binprovider_order(binproviders):
            if binprovider.prepare_uninstall(self.name, dry_run=dry_run):
                continue
            uninstall_candidates.append(binprovider)
        if not uninstall_candidates:
            for binprovider in self.binproviders:
                if binproviders and binprovider.name not in binproviders:
                    continue
                if binprovider.prepare_uninstall(self.name, dry_run=dry_run):
                    continue
                uninstall_candidates.append(binprovider)

        for binprovider in uninstall_candidates:
            provider = binprovider
            try:
                provider = self.get_binprovider(
                    binprovider_name=binprovider.name,
                    dry_run=dry_run,
                    **extra_overrides,
                )
                resolved_postinstall_scripts = (
                    provider.postinstall_scripts
                    if binary_postinstall_scripts is None
                    else binary_postinstall_scripts
                )
                resolved_min_release_age = (
                    provider.min_release_age
                    if binary_min_release_age is None
                    else binary_min_release_age
                )
                uninstalled = provider.uninstall(
                    self.name,
                    no_cache=no_cache,
                    dry_run=dry_run,
                    postinstall_scripts=resolved_postinstall_scripts,
                    min_release_age=resolved_min_release_age,
                    min_version=self.min_version,
                )
                if uninstalled:
                    return self.model_copy(
                        deep=True,
                        update={
                            "loaded_binprovider": None,
                            "loaded_abspath": None,
                            "loaded_version": None,
                            "loaded_sha256": None,
                            "loaded_mtime": None,
                            "loaded_euid": None,
                        },
                    )
            except Exception as err:
                inner_exc = err
                errors[binprovider.name] = format_exception_with_output(err)
                self._debug_provider_failure("uninstall", provider, err)

        provider_names = ", ".join(
            binproviders or [p.name for p in self.binproviders],
        )
        raise BinaryUninstallError(self.name, provider_names, errors) from inner_exc
