from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field as dataclass_field, replace
from functools import cache
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType
from typing import cast
from uuid import uuid4
from weakref import finalize

from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
from uv import find_uv_bin

from .ast_facts import compiler_source_sha256, iter_nodes
from .compiler_runner import (
    INTERFACE_AST_FORMAT,
    SOURCE_EVIDENCE_FORMATS,
    SOURCE_VALIDATION_ARGUMENT,
    source_validation_command,
)
from .models import (
    DEFAULT_NETWORK_TIMEOUT_SECONDS,
    CompilerAuthority,
    CompilerDeclaration,
    CompilerOutput,
    CompletionStatus,
    Config,
    ContentIdentity,
    DependencyContext,
    ExitStatus,
    FailureOrigin,
    ResolvedCompiler,
    ResolvedPackage,
)
from .source import code_mask
from .storage_layout import compare_storage_layouts, parse_storage_layout
from .versions import (
    MigrationContext,
    VyperVersion,
    compiler_version_for_spec,
    infer_pragma,
    known_versions_satisfying,
    legacy_prerelease_version,
    parse_version,
)


FORMATS = ("abi", "method_identifiers", "layout")
SOURCE_FORMATS = (*FORMATS, "bytecode", "ast")
TARGET_FORMATS = SOURCE_FORMATS
ADAPTER_TIMEOUT_GRACE_SECONDS = 30
PKG_RESOURCES_REQUIREMENT = "setuptools<82"
ARCHIVE_TARGET_FLOOR = "0.4.0"
OVERLAY_EXCLUDED_PARTS = {
    ".git",
    ".hg",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".svn",
    ".tox",
    ".venv",
    "__pycache__",
    "build",
    "dist",
    "env",
    "node_modules",
    "venv",
}
VALIDATION_SOURCE_SUFFIXES = {".vy", ".vyi", ".json"}
VALIDATION_MODULE_ALIASES = {
    "create2": "create2_address",
}

_COMPILER_ENVIRONMENTS = tempfile.TemporaryDirectory(
    prefix=f"vyupgrade-compiler-environments-{os.getpid()}-"
)
_COMPILER_ENVIRONMENT_ROOT = Path(_COMPILER_ENVIRONMENTS.name)
_PROVISIONED_ENVIRONMENTS: set[str] = set()
_PROVISIONING_LOCKS: dict[str, threading.Lock] = {}
_PROVISIONING_LOCKS_LOCK = threading.RLock()
_PROVISIONING_NAMESPACES: dict[int, str] = {}

_MARKER_ENVIRONMENT_SCRIPT = """
import json
import os
import platform
import sys

version = sys.implementation.version
implementation_version = ".".join(str(part) for part in version[:3])
if version.releaselevel != "final":
    suffix = {"alpha": "a", "beta": "b", "candidate": "rc"}[version.releaselevel]
    implementation_version += suffix + str(version.serial)
print(json.dumps({
    "implementation_name": sys.implementation.name,
    "implementation_version": implementation_version,
    "os_name": os.name,
    "platform_machine": platform.machine(),
    "platform_python_implementation": platform.python_implementation(),
    "platform_release": platform.release(),
    "platform_system": platform.system(),
    "platform_version": platform.version(),
    "python_full_version": platform.python_version(),
    "python_version": ".".join(platform.python_version_tuple()[:2]),
    "sys_platform": sys.platform,
}))
""".strip()


class OverlayLayoutConflictError(ValueError):
    """Two closure members with different content map to one overlay path."""


class ProjectEnvironmentError(ValueError):
    """The selected project interpreter could not satisfy the compile request."""


@dataclass(frozen=True)
class CompilerAdapterInvocation:
    """One compiler adapter launch and the path where it writes its result."""

    interpreter: str
    runner: Path
    result_path: Path
    arguments: tuple[str, ...]
    cwd: Path | None
    env: dict[str, str] | None
    timeout: float

    @property
    def argv(self) -> list[str]:
        return [self.interpreter, str(self.runner), str(self.result_path), *self.arguments]

    def run(self, *, argv: Sequence[str] | None = None) -> subprocess.CompletedProcess[str]:
        """Run the adapter or a caller-supplied wrapper with the same process options."""
        return subprocess.run(
            self.argv if argv is None else list(argv),
            cwd=self.cwd,
            capture_output=True,
            text=True,
            env=self.env,
            timeout=self.timeout,
        )


@dataclass(frozen=True)
class CompilerEnvironmentRequest:
    """The compiler virtualenv to populate and its remaining provisioning budget."""

    environment: Path
    project: Path | None
    python: str | None
    frozen: bool
    no_default_groups: bool
    groups: tuple[str, ...]
    extras: tuple[str, ...]
    overlay_requirements: tuple[str, ...]
    uv: str
    cwd: Path | None
    timeout: float


@dataclass(frozen=True, eq=False)
class CompilerHooks:
    """Optional execution hooks for Python callers.

    Parallel original-source compiles can call both hooks on multiple threads.
    Provisioning is serialized for a given environment and runs on the
    calling thread. Different environments and adapter launches
    can overlap, so callers must synchronize any state shared across invocations.
    """

    provision_environment: Callable[[CompilerEnvironmentRequest], None] | None = None
    run_adapter: Callable[[CompilerAdapterInvocation], subprocess.CompletedProcess[str]] | None = None

    def _provisioning_namespace(self) -> str:
        identity = id(self)
        with _PROVISIONING_LOCKS_LOCK:
            namespace = _PROVISIONING_NAMESPACES.get(identity)
            if namespace is None:
                namespace = uuid4().hex
                _PROVISIONING_NAMESPACES[identity] = namespace
                finalize(self, self._drop_provisioning_namespace, identity)
            return namespace

    @staticmethod
    def _drop_provisioning_namespace(identity: int) -> None:
        with _PROVISIONING_LOCKS_LOCK:
            _PROVISIONING_NAMESPACES.pop(identity, None)


@dataclass
class CompileResult:
    status: str
    artifacts: dict[str, object] | None = None
    stderr: str | None = None
    command: list[str] | None = None
    unavailable_formats: tuple[str, ...] = ()
    resolved_compiler: str | None = None
    dependency_context: DependencyContext | None = None
    compiler_started: bool = False
    failure_origin: FailureOrigin | None = None
    error_type: str | None = None
    compiler_output: CompilerOutput | None = None
    compiler_identity: ResolvedCompiler | None = None
    compiler_authority: CompilerAuthority = "default"
    compiler_declarations: tuple[CompilerDeclaration, ...] = ()
    completion_status: CompletionStatus = "not-started"
    exit_status: ExitStatus = dataclass_field(default_factory=lambda: ExitStatus(None))
    validated_sources: tuple[ContentIdentity, ...] = ()


@dataclass(frozen=True)
class _CompilerProcess:
    command: list[str]
    context: DependencyContext
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    resolved_compiler: str | None = None
    compiler_started: bool = False
    failure_origin: FailureOrigin | None = None
    error_type: str | None = None
    error: str | None = None
    compiler_identity: ResolvedCompiler | None = None
    compiler_authority: CompilerAuthority = "default"
    compiler_declarations: tuple[CompilerDeclaration, ...] = ()
    completion_status: CompletionStatus = "not-started"
    exit_status: ExitStatus = dataclass_field(default_factory=lambda: ExitStatus(None))
    validated_sources: tuple[ContentIdentity, ...] = ()
    rewrite_evidence: object = None


@dataclass(frozen=True)
class TargetOverlay:
    root: Path
    paths: Mapping[Path, Path]
    source_roots: tuple[Path, ...]
    search_paths: tuple[Path, ...]


@dataclass(frozen=True)
class ImportClosure:
    roots: tuple[Path, ...]
    dependencies: tuple[Path, ...]
    consumers: Mapping[Path, tuple[Path, ...]]
    source_roots: tuple[Path, ...]
    common_root: Path
    contents: Mapping[Path, bytes]
    layouts: Mapping[Path, Path]
    import_roots: tuple[Path, ...]
    search_roots: tuple[Path, ...]
    _layout_roots: Mapping[Path, Path]
    _imports: Mapping[Path, tuple[Path, ...]]
    # Lexical paths keep resolving to the same member if a symlink is retargeted.
    _import_candidates: Mapping[Path, Path]

    @property
    def sources(self) -> dict[Path, str]:
        return {path: content.decode("utf-8") for path, content in self.contents.items()}

    @property
    def files(self) -> tuple[Path, ...]:
        return self.roots + self.dependencies

    def resolve_import(self, consumer: Path, module: str) -> Path | None:
        """Look up a dotted import in the captured consumer's dependencies."""
        consumer = self.captured_path(consumer)
        if consumer is None:
            return None
        source_root = self._layout_roots[consumer]
        imports = self._imports[consumer]
        containing, fallback = _project_import_roots(consumer, self.source_roots)
        bases, parts = _validation_import_bases(
            consumer, source_root, module, (*self.search_roots, *containing, *fallback), None
        )
        for base, _root, _relative_base in bases:
            for candidate in _validation_module_candidates(base.joinpath(*parts)):
                member = self._import_candidates.get(candidate)
                if member is not None and member in imports:
                    return member
        return None

    def layout_root(self, path: Path) -> Path:
        member = self.captured_path(path)
        if member is None:
            raise ValueError(f"source is outside the captured import closure: {path}")
        return self._layout_roots[member]

    def captured_path(self, path: Path) -> Path | None:
        if path in self.contents:
            return path
        member = self._import_candidates.get(path.absolute())
        return member if member is not None and member in self.contents else None


@dataclass(frozen=True)
class _ResolvedValidationImport:
    path: Path
    root: Path
    relative_path: Path


def unavailable_validation_artifacts(result: CompileResult) -> list[str]:
    artifacts = result.artifacts or {}
    validators: dict[str, Callable[[object], bool]] = {
        "abi": _valid_abi_artifact,
        "method_identifiers": _valid_method_identifiers_artifact,
        "layout": _valid_layout_artifact,
    }
    return [name for name, validator in validators.items() if not validator(artifacts.get(name))]


def _valid_abi_artifact(value: object) -> bool:
    if not isinstance(value, list):
        return False
    return all(_valid_abi_entry(entry) for entry in value)


def _valid_abi_entry(value: object) -> bool:
    if not isinstance(value, dict) or not _nonempty_string(value.get("type")):
        return False
    if "name" in value and not isinstance(value["name"], str):
        return False
    for field in ("inputs", "outputs"):
        if field in value and not _valid_abi_parameters(value[field]):
            return False
    return True


def _valid_abi_parameters(value: object) -> bool:
    if not isinstance(value, list):
        return False
    for parameter in value:
        if not isinstance(parameter, dict) or not _nonempty_string(parameter.get("type")):
            return False
        if "name" in parameter and not isinstance(parameter["name"], str):
            return False
        if "components" in parameter and not _valid_abi_parameters(parameter["components"]):
            return False
    return True


def _valid_method_identifiers_artifact(value: object) -> bool:
    return isinstance(value, dict) and all(
        _nonempty_string(signature) and _nonempty_string(selector)
        for signature, selector in value.items()
    )


def _valid_layout_artifact(value: object) -> bool:
    return parse_storage_layout(value) is not None


def _nonempty_string(value: object) -> bool:
    return isinstance(value, str) and bool(value)


_COMPILER_ERROR_LOCATION = re.compile(
    r'^(?P<prefix>[ \t]*contract "|Error compiling: )(?P<path>[^\r\n]+?)(?=:\d+",|$)',
    re.MULTILINE,
)


def _restore_compile_error_paths(
    result: CompileResult,
    paths: Mapping[Path, Path],
    entry: Path,
    *,
    cwd: Path | None = None,
) -> CompileResult:
    """Restore source paths in diagnostics while keeping raw compiler output intact."""
    if result.status != "failed" or not result.stderr or not paths:
        return result
    if not _COMPILER_ERROR_LOCATION.search(result.stderr):
        return result

    originals: dict[Path, Path] = {}
    entries = list(paths.items())
    # Identical inputs can share a staged path. Prefer the current entry for it.
    if (staged_entry := paths.get(entry.resolve())) is not None:
        entries.append((entry, staged_entry))
    for original, staged in entries:
        originals[staged.absolute()] = original
        originals[staged.resolve()] = original

    working_dir = cwd or Path.cwd()
    root = working_dir
    version = parse_version(result.resolved_compiler)
    if version is not None and version < Version("0.4.0"):
        # Legacy compilers name contracts relative to their import root.
        command = result.command or []
        for flag, value in pairwise(command):
            if flag == "-p":
                root = working_dir / value

    def replace_location(match: re.Match[str]) -> str:
        staged = Path(os.path.abspath(root / match.group("path")))
        original = originals.get(staged)
        if original is None:
            return match.group()
        try:
            display = os.path.relpath(original)
        except ValueError:
            display = str(original)
        return f"{match.group('prefix')}{display}"

    return replace(result, stderr=_COMPILER_ERROR_LOCATION.sub(replace_location, result.stderr))


@contextmanager
def _source_compile_path(
    path: Path, config: Config
) -> Iterator[tuple[Path, Config, Mapping[Path, Path]]]:
    if config.source_snapshot is None:
        yield path, config, {path.resolve(): path}
        return
    snapshot = config.source_snapshot
    entry = snapshot.captured_path(path) or path.resolve()
    snapshot = _entry_closure(snapshot, entry)
    with target_overlay(
        {entry: snapshot.contents[entry].decode("utf-8")},
        config.target_version,
        snapshot.search_roots,
        snapshot=snapshot,
        include_dependencies=True,
    ) as overlay:
        assert overlay is not None
        compile_config = replace(
            config, compiler_search_paths=_overlay_search_paths(overlay, snapshot.search_roots)
        )
        yield overlay.paths[entry], compile_config, overlay.paths


def _reachable_imports(
    entries: Iterable[Path], imports: Mapping[Path, tuple[Path, ...]]
) -> set[Path]:
    pending = list(entries)
    members = set(pending)
    while pending:
        for dependency in imports[pending.pop()]:
            if dependency not in members:
                members.add(dependency)
                pending.append(dependency)
    return members


def _entry_closure(snapshot: ImportClosure, entry: Path) -> ImportClosure:
    """Narrow the snapshot to the entry's project inputs and their captured imports.

    Separate projects can use the same overlay-relative paths. Keep the entry's
    project inputs together so their imports still work if the scanner misses an edge.
    """
    entry_root = snapshot.layout_root(entry)
    same_root = {path for path in snapshot.roots if snapshot._layout_roots[path] == entry_root}
    members = _reachable_imports(same_root | {entry}, snapshot._imports)
    dependencies = tuple(sorted(members - {entry}))
    return replace(
        snapshot,
        roots=(entry,),
        dependencies=dependencies,
        consumers=MappingProxyType({path: (entry,) for path in dependencies}),
        source_roots=tuple(
            root
            for root in snapshot.source_roots
            if any(path.is_relative_to(root) for path in members)
        ),
        contents=MappingProxyType(
            {path: content for path, content in snapshot.contents.items() if path in members}
        ),
        layouts=MappingProxyType(
            {path: layout for path, layout in snapshot.layouts.items() if path in members}
        ),
    )


def compile_source_file(path: Path, config: Config, source_version: str | None) -> CompileResult:
    if path.suffix != ".vy":
        return CompileResult("skipped")
    with _source_compile_path(path, config) as (staged, compile_config, paths):
        command, suppress_warnings = _prepare_command(
            config.source_vyper, source_version or infer_pragma(staged.read_text()), config.source_python
        )
        result = _run_compile_with_formats(
            command, staged, compile_config, SOURCE_FORMATS, (), suppress_warnings,
            project_compiler=True, allow_format_retries=False, environment_path=path,
        )
        if config.source_vyper and _needs_public_error_evidence(result, config):
            result = _add_explicit_error_evidence(
                result, command, staged, path, compile_config, suppress_warnings
            )
        evidence = (result.artifacts or {}).get(INTERFACE_AST_FORMAT)
        if isinstance(evidence, dict):
            result = _with_interface_ast_paths(result, evidence, paths)
        return _restore_compile_error_paths(result, paths, path)


def compile_target_source(
    path: Path, source: str, config: Config, overlay: TargetOverlay | None = None
) -> CompileResult:
    if path.suffix not in {".vy", ".vyi"}:
        return CompileResult("skipped")
    if overlay is not None:
        tmp_path = overlay.paths.get(path) or overlay.paths.get(path.resolve())
        if tmp_path is None:
            return CompileResult(
                "failed", stderr=f"target entry was not staged in its project overlay: {path}"
            )
        command, suppress_warnings = _prepare_command(
            config.target_vyper, config.target_version, config.target_python
        )
        compile_config = _target_compile_config(source, config)
        compile_config = replace(
            compile_config,
            compiler_search_paths=_overlay_search_paths(
                overlay, compile_config.compiler_search_paths
            ),
        )
        if path.suffix == ".vyi":
            result = _compile_target_interface(
                command,
                tmp_path,
                source,
                compile_config,
                (),
                suppress_warnings,
                environment_path=path,
            )
        else:
            result = _run_compile(
                command,
                tmp_path,
                compile_config,
                extra_paths=(),
                suppress_warnings=suppress_warnings,
                environment_path=path,
            )
        return _restore_compile_error_paths(result, overlay.paths, path)
    command, suppress_warnings = _prepare_command(
        config.target_vyper, config.target_version, config.target_python
    )
    compile_config = _target_compile_config(source, config)
    if path.suffix == ".vyi":
        return _compile_target_interface(
            command,
            path,
            source,
            compile_config,
            (path.parent,),
            suppress_warnings,
            environment_path=path,
        )
    try:
        tmp = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix=f".{path.stem}.vyupgrade.",
            suffix=".vy",
            dir=path.parent,
            delete=False,
        )
    except OSError:
        tmp = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix=f".{path.stem}.vyupgrade.",
            suffix=".vy",
            delete=False,
        )
    tmp_path = Path(tmp.name)
    try:
        with tmp:
            tmp.write(source)
        result = _run_compile(
            command,
            tmp_path,
            compile_config,
            extra_paths=(path.parent,),
            suppress_warnings=suppress_warnings,
            environment_path=path,
        )
        result = _restore_compile_error_paths(result, {path.resolve(): tmp_path}, path)
    finally:
        cleanup_error = _remove_temporary_files(tmp_path)
    if cleanup_error is not None:
        raise cleanup_error
    return result


def _compile_target_interface(
    command: list[str],
    path: Path,
    source: str,
    config: Config,
    extra_paths: tuple[Path, ...],
    suppress_warnings: bool,
    *,
    environment_path: Path,
) -> CompileResult:
    try:
        interface_file = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix="vyupgrade_interface_",
            suffix=".vyi",
            dir=path.parent,
            delete=False,
        )
    except OSError as exc:
        return CompileResult(
            "failed", stderr=f"could not stage interface for target validation: {exc}"
        )
    interface_path = Path(interface_file.name)
    harness_path: Path | None = None
    try:
        with interface_file:
            interface_file.write(source)
        harness_file = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            prefix="vyupgrade_interface_harness_",
            suffix=".vy",
            dir=path.parent,
            delete=False,
        )
        harness_path = Path(harness_file.name)
        with harness_file:
            harness_file.write(
                f"#pragma version {config.target_version}\n"
                f"import {interface_path.stem} as InterfaceUnderTest\n"
            )
        original_interface = environment_path.resolve()
    except OSError as exc:
        return CompileResult(
            "failed", stderr=f"could not create interface validation harness: {exc}"
        )
    else:
        result = _run_compile(
            command,
            harness_path,
            config,
            extra_paths=tuple(dict.fromkeys((path.parent, *extra_paths))),
            suppress_warnings=suppress_warnings,
            environment_path=environment_path,
        )
        result = _restore_compile_error_paths(
            result, {original_interface: interface_path}, environment_path
        )
    finally:
        cleanup_error = _remove_temporary_files(interface_path, harness_path)
    if cleanup_error is not None:
        raise cleanup_error
    return result


def _remove_temporary_files(*paths: Path | None) -> OSError | None:
    first_error = None
    for path in paths:
        if path is not None:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                first_error = first_error or exc
    return first_error


def compile_target_archive(
    path: Path,
    source: str,
    config: Config,
    overlay: TargetOverlay,
    output: Path,
) -> CompileResult:
    try:
        staged = overlay.paths.get(path.resolve())
        if staged is None:
            return CompileResult(
                "failed", stderr=f"archive entry was not staged in target overlay: {path}"
            )

        command, suppress_warnings = _prepare_command(
            config.target_vyper, config.target_version, config.target_python
        )
        compile_config = _target_compile_config(source, config)
        compile_config = replace(
            compile_config,
            compiler_search_paths=_overlay_search_paths(overlay, compile_config.compiler_search_paths),
        )
        tmp_out = output.with_name(f".{output.name}.vyupgrade-{os.getpid()}-{uuid4().hex}")
        full = [
            *command,
            "-f",
            "archive",
            "-o",
            str(tmp_out),
            *_compiler_search_path_args(command, staged, compile_config, ()),
        ]
        if compile_config.enable_decimals:
            full.append("--enable-decimals")
        if suppress_warnings:
            full.extend(["-W", "none"])
        full.append(str(staged.relative_to(overlay.root)))
    except OSError as exc:
        return CompileResult("failed", stderr=str(exc))

    try:
        process = _run_compiler_process(
            full,
            path,
            project_compiler=False,
            python_pin=config.target_python,
            compiler_timeout=config.compiler_timeout,
            network_timeout=config.network_timeout,
            compiler_hooks=config.compiler_hooks,
            cwd=overlay.root,
            source_text=source,
        )
        result = _publish_target_archive(process, path, staged, overlay, tmp_out, output)
    finally:
        cleanup_error = _remove_temporary_files(tmp_out)
    if cleanup_error is not None and result.status == "passed":
        return replace(result, status="failed", artifacts=None, failure_origin="adapter", stderr=str(cleanup_error))
    return result


def _publish_target_archive(
    process: _CompilerProcess,
    path: Path,
    staged: Path,
    overlay: TargetOverlay,
    temporary_archive: Path,
    output: Path,
) -> CompileResult:
    try:
        if process.compiler_started:
            process = replace(
                process,
                validated_sources=(_content_identity(path, content_path=staged),),
            )
        if process.returncode is None:
            return _failed_compile_result(
                process,
                process.error or "compiler process did not return a result",
            )
        if process.returncode != 0:
            failure = _failed_compile_result(
                process,
                process.stderr.strip() or process.stdout.strip(),
            )
            return _restore_compile_error_paths(failure, overlay.paths, path, cwd=overlay.root)
        if not temporary_archive.is_file():
            return _failed_compile_result(
                replace(process, failure_origin="adapter"),
                "target compiler did not produce archive output",
            )
        os.replace(temporary_archive, output)
    except OSError as exc:
        return _failed_compile_result(replace(process, failure_origin="adapter"), str(exc))
    return CompileResult(
        "passed",
        artifacts={"archive": str(output)},
        stderr=process.stderr.strip() or None,
        command=process.command,
        resolved_compiler=process.resolved_compiler,
        dependency_context=process.context,
        compiler_started=process.compiler_started,
        compiler_identity=process.compiler_identity,
        compiler_authority=process.compiler_authority,
        compiler_declarations=process.compiler_declarations,
        completion_status=process.completion_status,
        exit_status=process.exit_status,
        validated_sources=process.validated_sources,
    )


def resolve_import_closure(
    sources: Mapping[Path, str],
    search_paths: tuple[Path, ...] = (),
) -> ImportClosure:
    """Resolve the full transitive closure, including external search-path files.

    Capture all discovered contract and import bytes for source compilation,
    target validation, and closure exports.
    """
    input_paths = {path.absolute(): path.resolve() for path in sources}
    resolved_sources = {input_paths[path.absolute()]: source for path, source in sources.items()}
    if not resolved_sources:
        raise ValueError("resolve_import_closure requires at least one source")
    search_roots = tuple(path.resolve() for path in search_paths)
    source_roots, import_roots, common_root = _overlay_roots(resolved_sources, search_roots)
    import_candidates: dict[Path, Path | None] = dict(input_paths)
    members = {
        location.path: (location, source, imports)
        for location, source, imports in _walk_validation_closure(
            source_roots, search_roots, resolved_sources, import_candidates
        )
    }
    imports_by_source = {
        path: tuple(dependency.path for dependency in imports if dependency.path in members)
        for path, (_location, _source, imports) in members.items()
    }
    dependencies = set(members) - resolved_sources.keys()
    consumers: dict[Path, list[Path]] = {path: [] for path in sorted(dependencies)}
    for root in sorted(resolved_sources):
        for path in _reachable_imports((root,), imports_by_source) & dependencies:
            consumers[path].append(root)
    return ImportClosure(
        roots=tuple(sorted(resolved_sources)),
        dependencies=tuple(sorted(dependencies)),
        consumers=MappingProxyType({path: tuple(roots) for path, roots in consumers.items()}),
        source_roots=source_roots,
        common_root=common_root,
        contents=MappingProxyType({
            path: source.encode("utf-8") for path, (_location, source, _imports) in members.items()
        }),
        layouts=MappingProxyType({
            path: location.relative_path for path, (location, _source, _imports) in members.items()
        }),
        import_roots=import_roots,
        search_roots=search_roots,
        _layout_roots=MappingProxyType({
            path: location.root for path, (location, _source, _imports) in members.items()
        }),
        _imports=MappingProxyType(imports_by_source),
        _import_candidates=MappingProxyType({
            candidate: member for candidate, member in import_candidates.items()
            if member is not None and member in members
        }),
    )


@contextmanager
def target_overlay(
    sources: Mapping[Path, str],
    target_version: str,
    search_paths: tuple[Path, ...] = (),
    *,
    include_dependencies: bool = False,
    snapshot: ImportClosure | None = None,
) -> Iterator[TargetOverlay | None]:
    resolved_sources = {
        (snapshot.captured_path(path) if snapshot else None) or path.resolve(): source
        for path, source in sources.items()
    }
    if not resolved_sources:
        yield None
        return
    with _temporary_directory("vyupgrade-target-") as root:
        overlay = materialize_target_overlay(
            resolved_sources,
            target_version,
            root,
            search_paths,
            include_dependencies=include_dependencies,
            snapshot=snapshot,
        )
        assert overlay is not None
        yield overlay


@contextmanager
def _temporary_directory(prefix: str) -> Iterator[Path]:
    directory = tempfile.TemporaryDirectory(prefix=prefix)
    try:
        yield Path(directory.name)
    except BaseException:
        with suppress(OSError):
            directory.cleanup()
        raise
    else:
        directory.cleanup()


def materialize_target_overlay(
    sources: Mapping[Path, str],
    target_version: str,
    root: Path,
    search_paths: tuple[Path, ...] = (),
    *,
    include_dependencies: bool = False,
    snapshot: ImportClosure | None = None,
) -> TargetOverlay | None:
    """Stage captured bytes without repairing imports, pragmas, or interfaces."""
    resolved_sources = {
        (snapshot.captured_path(path) if snapshot else None) or path.resolve(): source
        for path, source in sources.items()
    }
    if not resolved_sources:
        return None
    snapshot = snapshot or resolve_import_closure(resolved_sources, search_paths)
    version = parse_version(target_version)
    include_dependencies = include_dependencies or (version is not None and version < Version("0.4.0"))
    contents = dict(snapshot.contents)
    contents.update({path: source.encode("utf-8") for path, source in resolved_sources.items()})
    paths: dict[Path, Path] = {}
    placed: dict[Path, Path] = {}
    staged_search_paths: set[Path] = set()
    common = Path(os.path.commonpath([str(snapshot.common_root), *(str(p.parent) for p in contents)]))
    for path, content in contents.items():
        if include_dependencies:
            relative = snapshot.layouts.get(path)
            if relative is None:
                source_root = _containing_import_roots(path, snapshot.import_roots)[0]
                relative = path.relative_to(source_root)
        else:
            # Preserve the original filesystem hierarchy, including external roots.
            relative = path.relative_to(common)
        target = root / relative
        if _claim_overlay_destination(placed, target, path, content.decode("utf-8")):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        paths[path] = target
        staged_search_paths.add(target.parent)
    if not include_dependencies:
        for search_path in snapshot.import_roots:
            if search_path.is_relative_to(common):
                staged_root = root / search_path.relative_to(common)
                if staged_root.is_dir():
                    staged_search_paths.add(staged_root)
    configured = tuple(path.resolve() for path in search_paths)
    for source_root in snapshot.source_roots:
        if include_dependencies and source_root in configured:
            continue
        _copy_project_configs(
            source_root, root, excluded_roots=configured if include_dependencies else ()
        )
    return TargetOverlay(
        root=root, paths=MappingProxyType(paths), source_roots=snapshot.import_roots,
        search_paths=tuple(sorted(staged_search_paths - {root})),
    )


def _overlay_roots(
    resolved_sources: Mapping[Path, str],
    search_paths: tuple[Path, ...],
) -> tuple[tuple[Path, ...], tuple[Path, ...], Path]:
    roots = tuple(
        dict.fromkeys(
            root for path in resolved_sources for root in _validation_roots(path, search_paths)
        )
    )
    import_roots = tuple(
        dict.fromkeys((*roots, *(search_path.resolve() for search_path in search_paths)))
    )
    common = Path(os.path.commonpath([str(root) for root in roots]))
    return roots, import_roots, common


def _claim_overlay_destination(
    placed: dict[Path, Path],
    target: Path,
    source_path: Path,
    content: str,
) -> bool:
    existing_source = placed.get(target)
    if existing_source is None:
        placed[target] = source_path
        return True
    if existing_source == source_path:
        return True
    if target.read_bytes() == content.encode("utf-8"):
        return False
    raise OverlayLayoutConflictError(
        f"overlay destination {target} maps both {existing_source} and {source_path}"
    )


def _overlay_search_paths(
    overlay: TargetOverlay, search_paths: tuple[Path, ...]
) -> tuple[Path, ...]:
    covered = tuple(path.resolve() for path in overlay.source_roots)
    return (
        overlay.root,
        *overlay.search_paths,
        *(
            search_path
            for search_path in search_paths
            if not any(_paths_overlap(search_path.resolve(), root) for root in covered)
        ),
    )


def _paths_overlap(left: Path, right: Path) -> bool:
    try:
        left.relative_to(right)
        return True
    except ValueError:
        pass
    try:
        right.relative_to(left)
        return True
    except ValueError:
        return False


def _validation_roots(path: Path, search_paths: tuple[Path, ...]) -> tuple[Path, ...]:
    resolved = path.resolve()
    candidates: list[Path] = []
    for search_path in search_paths:
        root = search_path.resolve()
        try:
            resolved.relative_to(root)
        except ValueError:
            continue
        candidates.append(root)
    if candidates:
        return tuple(sorted(candidates, key=lambda candidate: len(candidate.parts)))
    return (_nearest_project_root(path.parent) or path.parent,)


def _project_import_roots(path: Path, roots: tuple[Path, ...]) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    containing, fallback = [], []
    for root in roots:
        (containing if path.is_relative_to(root) else fallback).append(root)
    return tuple(containing), tuple(fallback)


def _walk_validation_closure(
    source_roots: tuple[Path, ...],
    search_roots: tuple[Path, ...],
    overrides: Mapping[Path, str],
    import_candidates: dict[Path, Path | None],
) -> Iterator[tuple[_ResolvedValidationImport, str, tuple[_ResolvedValidationImport, ...]]]:
    """Capture sources and their import edges using each file's own roots first."""
    source_cache = dict(overrides)
    import_cache: dict[_ResolvedValidationImport, tuple[_ResolvedValidationImport, ...]] = {}

    def imports_at(location: _ResolvedValidationImport) -> tuple[_ResolvedValidationImport, ...]:
        if location not in import_cache:
            containing, fallback = _project_import_roots(location.path, source_roots)
            import_cache[location] = _validation_import_sources(
                location.path,
                source_cache[location.path],
                location.root,
                (*search_roots, *containing),
                location.relative_path,
                import_candidates,
                fallback_roots=fallback,
            )
        return import_cache[location]

    roots_by_path = {path: _containing_import_roots(path, source_roots) for path in overrides}
    incoming = {
        dependency.path
        for path, roots in roots_by_path.items()
        for root in roots
        for dependency in imports_at(_ResolvedValidationImport(path, root, path.relative_to(root)))
        if dependency.path in overrides
    }
    root_locations = {
        path: _ResolvedValidationImport(path, roots[0], path.relative_to(roots[0]))
        for path, roots in roots_by_path.items()
    }
    pending = deque(root_locations[path] for path in sorted(overrides.keys() - incoming))
    remaining = iter(sorted(overrides))
    uncaptured = set(overrides)
    layouts: dict[Path, Path] = {}
    while pending or uncaptured:
        if not pending:
            path = next(path for path in remaining if path in uncaptured)
            pending.append(root_locations[path])
        location = pending.popleft()
        path, relative = location.path, location.relative_path
        if path in layouts:
            old_relative = layouts[path]
            if old_relative != relative:
                raise OverlayLayoutConflictError(
                    f"closure member {path} maps to both {old_relative} and {relative}"
                )
            continue
        try:
            if path not in source_cache:
                source_cache[path] = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        layouts[path] = relative
        uncaptured.discard(path)
        dependencies = imports_at(location)
        yield location, source_cache[path], dependencies
        pending.extend(dependencies)


def _containing_import_roots(path: Path, import_roots: tuple[Path, ...]) -> tuple[Path, ...]:
    roots = tuple(root for root in import_roots if _is_relative_to(path, root))
    assert roots, f"closure member is outside import roots: {path}"
    return tuple(sorted(roots, key=lambda root: len(root.parts)))


def _validation_import_sources(
    path: Path,
    source: str,
    source_root: Path,
    import_roots: tuple[Path, ...],
    relative_path: Path,
    import_candidates: dict[Path, Path | None],
    *,
    fallback_roots: tuple[Path, ...] = (),
) -> tuple[_ResolvedValidationImport, ...]:
    """Resolve each import against ``import_roots``, else against ``fallback_roots``."""

    def resolve(module: str, names: tuple[str, ...]) -> tuple[_ResolvedValidationImport, ...]:
        resolved = _resolve_validation_import(
            path, source_root, module, names, import_roots, relative_path, import_candidates
        )
        if not resolved and fallback_roots:
            resolved = _resolve_validation_import(
                path, source_root, module, names, fallback_roots, relative_path, import_candidates
            )
        return resolved

    imports: list[_ResolvedValidationImport] = []
    mask = code_mask(source)
    code_source = "".join(
        char if is_code or char in "\r\n" else " "
        for char, is_code in zip(source, mask, strict=True)
    )
    for stripped in _joined_code_lines(code_source):
        if not stripped:
            continue
        import_match = re.match(
            r"import\s+([A-Za-z_][A-Za-z0-9_]*(?:\s*\.\s*[A-Za-z_][A-Za-z0-9_]*)*)\b",
            stripped,
        )
        if import_match:
            imports.extend(resolve(re.sub(r"\s+", "", import_match.group(1)), ()))
            continue
        from_match = re.match(
            # ``.`` and ``(`` are tokens of their own: ``from.lib import x``,
            # ``from . lib import x``, ``from .import x`` and ``from . import(x)``
            # are all legal.
            r"from(?:\s+|(?=\.))([.A-Za-z_][.A-Za-z0-9_\s]*?)(?:\s+|(?<=\.))import\b\s*(.+)$",
            stripped,
        )
        if from_match:
            module = re.sub(r"\s+", "", from_match.group(1))
            # Each name falls back on its own: ``from x import a, b`` may find
            # ``a`` in the file's roots and ``b`` only in another project.
            for name in tuple(_imported_module_names(from_match.group(2))) or (None,):
                imports.extend(resolve(module, () if name is None else (name,)))
    return tuple(dict.fromkeys(imports))


def _joined_code_lines(code_source: str) -> Iterator[str]:
    """Yield stripped code lines, joining backslash and parenthesized continuations."""
    pending = ""
    for line in code_source.splitlines():
        pending = f"{pending} {line.split('#', 1)[0].strip()}"
        if pending.endswith("\\"):
            pending = pending[:-1]
        elif pending.count("(") <= pending.count(")"):
            yield pending.strip()
            pending = ""
    if pending.strip():
        yield pending.strip()


def _imported_module_names(imports: str) -> Iterator[str]:
    for part in imports.strip().removeprefix("(").removesuffix(")").split(","):
        name = part.split("#", 1)[0].strip()
        if not name or name == "*":
            continue
        name = name.split()[0]
        if re.match(r"[A-Za-z_][A-Za-z0-9_]*$", name):
            yield name


def _resolve_validation_import(
    path: Path,
    source_root: Path,
    module: str,
    names: tuple[str, ...],
    import_roots: tuple[Path, ...],
    relative_path: Path,
    import_candidates: dict[Path, Path | None],
) -> tuple[_ResolvedValidationImport, ...]:
    """Resolve an import against the filesystem during snapshot capture."""
    bases, module_parts = _validation_import_bases(
        path, source_root, module, import_roots, relative_path
    )
    candidates: list[tuple[Path, Path, Path]] = []
    for base, import_root, relative_base in bases:
        module_path = base.joinpath(*module_parts) if module_parts else base
        relative_module = relative_base.joinpath(*module_parts) if module_parts else relative_base
        if names:
            for name in names:
                candidates.extend(
                    _validation_module_candidate_layouts(
                        module_path / name,
                        relative_module / name,
                        import_root,
                    )
                )
            candidates.extend(
                _validation_module_candidate_layouts(module_path, relative_module, import_root)
            )
        else:
            candidates.extend(
                _validation_module_candidate_layouts(module_path, relative_module, import_root)
            )
    resolved: dict[Path, tuple[Path, Path]] = {}
    roots = (source_root, *import_roots)
    for candidate, import_root, candidate_relative in candidates:
        if candidate not in import_candidates:
            try:
                import_candidates[candidate] = candidate.resolve(strict=True)
            except (OSError, RuntimeError, ValueError):
                import_candidates[candidate] = None
        resolved_candidate = import_candidates[candidate]
        if (
            resolved_candidate is not None
            and resolved_candidate.suffix in VALIDATION_SOURCE_SUFFIXES
            and any(resolved_candidate.is_relative_to(root) for root in roots)
        ):
            resolved.setdefault(resolved_candidate, (import_root, candidate_relative))
    return tuple(
        _ResolvedValidationImport(path, import_root, candidate_relative)
        for path, (import_root, candidate_relative) in resolved.items()
    )


def _validation_import_bases(
    path: Path,
    source_root: Path,
    module: str,
    import_roots: tuple[Path, ...],
    relative_path: Path | None,
) -> tuple[tuple[tuple[Path, Path, Path], ...], tuple[str, ...]]:
    relative_parent = relative_path.parent if relative_path is not None else Path()
    if not module.startswith("."):
        bases = (
            (path.parent, source_root, relative_parent),
            (source_root, source_root, Path()),
            *((root, root, Path()) for root in import_roots),
        )
        unique_bases: dict[Path, tuple[Path, Path]] = {}
        for base, root, relative_base in bases:
            unique_bases.setdefault(base, (root, relative_base))
        return tuple(
            (base, root, relative_base) for base, (root, relative_base) in unique_bases.items()
        ), tuple(part for part in module.split(".") if part)
    level = len(module) - len(module.lstrip("."))
    base = path.parent
    relative_base = relative_parent
    for _ in range(max(level - 1, 0)):
        base = base.parent
        relative_base = relative_base.parent
    return ((base, source_root, relative_base),), tuple(
        part for part in module[level:].split(".") if part
    )


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _validation_module_candidates(path: Path) -> tuple[Path, ...]:
    paths = [path]
    alias = VALIDATION_MODULE_ALIASES.get(path.name)
    if alias is not None:
        paths.append(path.with_name(alias))
    return tuple(
        candidate.with_suffix(suffix)
        for candidate in paths
        for suffix in sorted(VALIDATION_SOURCE_SUFFIXES)
    )


def _validation_module_candidate_layouts(
    path: Path, relative_path: Path, import_root: Path
) -> tuple[tuple[Path, Path, Path], ...]:
    return tuple(
        (
            candidate,
            import_root,
            relative_path.with_name(candidate.name) if relative_path.name else Path(candidate.name),
        )
        for candidate in _validation_module_candidates(path)
    )


def _project_config_paths(
    source_root: Path,
    excluded_roots: tuple[Path, ...],
) -> Iterator[Path]:
    names = ("pyproject.toml", "uv.lock", "uv.toml")
    if not excluded_roots:
        for name in names:
            yield from source_root.rglob(name)
        return
    for directory, directories, files in os.walk(source_root):
        current = Path(directory)
        directories[:] = [
            name
            for name in directories
            if not any(
                _is_relative_to((current / name).resolve(), excluded_root)
                for excluded_root in excluded_roots
            )
        ]
        for name in names:
            if name in files:
                yield current / name


def _copy_project_configs(
    source_root: Path,
    target_root: Path,
    *,
    excluded_roots: tuple[Path, ...] = (),
) -> None:
    resolved_target = target_root.resolve()
    for config_path in _project_config_paths(source_root, excluded_roots):
        resolved_config = config_path.resolve()
        if (
            resolved_config == resolved_target
            or resolved_target in resolved_config.parents
            or any(
                _is_relative_to(resolved_config, excluded_root) for excluded_root in excluded_roots
            )
        ):
            continue
        if any(part in {".git", ".venv", "venv", "node_modules"} for part in config_path.parts):
            continue
        try:
            relative = config_path.relative_to(source_root)
        except ValueError:
            continue
        target = target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(config_path, target)


def compile_source_ast(path: Path, config: Config, source_version: str | None) -> CompileResult:
    """Load rewrite facts without requiring a module to be a deployable entry point."""
    if path.suffix != ".vy":
        return CompileResult("skipped")
    with _source_compile_path(path, config) as (staged, compile_config, paths):
        command, suppress_warnings = _prepare_command(
            config.source_vyper, source_version or infer_pragma(staged.read_text()), config.source_python
        )
        result: CompileResult | None = None
        formats = ("annotated_ast", "ast")
        if _command_vyper_version(command) == "0.3.10" and not _project_declares_vyper(
            _nearest_pyproject(path.parent)
        ):
            formats = ("ast",)  # This exact managed compiler only exposes a raw AST.
        for output_format in formats:
            result = _run_compile_with_formats(
                command,
                staged,
                compile_config,
                (output_format,),
                (),
                suppress_warnings,
                allow_unsupported_formats=True,
                project_compiler=True,
                environment_path=path,
            )
            artifact = (result.artifacts or {}).get(output_format)
            if result.status == "passed" and isinstance(artifact, dict):
                facts = {**(result.artifacts or {}), "ast": artifact}
                if output_format == "annotated_ast":
                    facts.pop("annotated_ast")
                    if (
                        _wants_interface_ast(config)
                        and result.resolved_compiler == "0.4.3"
                        and _matches_source(result, staged, artifact.get("ast"))
                    ):
                        return _with_interface_ast_paths(
                            replace(result, artifacts=facts), artifact, paths
                        )
                    if _needs_public_error_evidence(
                        result, config, ast=artifact
                    ) and _matches_source(result, staged, artifact.get("ast")):
                        facts["annotated_ast"] = artifact
                return replace(result, artifacts=facts)
        assert result is not None
        return _restore_compile_error_paths(result, paths, path)


def _source_evidence_formats(config: Config) -> tuple[str, ...]:
    target = parse_version(compiler_version_for_spec(config.target_version))
    if target is None:
        return ()
    formats = []
    call_codes = {"VY040", "VY041", "VYD003", "VY057"}
    selected = (call_codes & config.select) if config.select else call_codes
    if target >= Version("0.4.0") and selected - config.ignore:
        formats.append("external_calls_v1")
    if _wants_interface_ast(config):
        formats.append(INTERFACE_AST_FORMAT)
    if (
        target >= Version("0.5.0b2")
        and "VY127" not in config.ignore
        and (not config.select or "VY127" in config.select)
    ):
        formats.append("annotated_ast")
    return tuple(formats)


def _wants_interface_ast(config: Config) -> bool:
    if config.source_vyper:
        return False
    codes = {"VY125", "VYD022", "VYD023"}
    selected = codes & config.select if config.select else codes
    context = MigrationContext.from_specs(config.source_version, config.target_version)
    return bool(selected - config.ignore) and context.crosses("0.5.0a2")


def _with_interface_ast_paths(
    result: CompileResult, evidence: dict, original_paths: Mapping[Path, Path],
) -> CompileResult:
    # Resolve the overlay's absolute paths while they are still available. An
    # imported module outside this map is not part of the captured snapshot.
    staged_paths: dict[str, str | None] = {}
    for original, staged in original_paths.items():
        resolved = str(staged.resolve())
        # Two same-content sources can share one staged destination. The
        # compiler path cannot attest which original declaration was used.
        staged_paths[resolved] = None if resolved in staged_paths else str(original)
    imports = evidence.get("imports")
    modules = [evidence.get("ast"), *(imports if isinstance(imports, list) else [])]
    source_paths = {}
    for module in modules:
        if (
            isinstance(module, dict)
            and isinstance(resolved := module.get("resolved_path"), str)
            and (original_path := staged_paths.get(resolved)) is not None
        ):
            source_paths[resolved] = original_path
    artifacts = dict(result.artifacts or {})
    artifacts.pop(INTERFACE_AST_FORMAT, None)
    artifacts["annotated_ast"] = evidence
    artifacts["annotated_ast_source_paths"] = source_paths
    return replace(result, artifacts=artifacts)


def _needs_public_error_evidence(result: CompileResult, config: Config, *, ast=None) -> bool:
    if result.status != "passed" or result.compiler_identity is None:
        return False
    try:
        version = Version(result.resolved_compiler or "").public
    except InvalidVersion:
        return False
    if (
        SOURCE_EVIDENCE_FORMATS.get(version) != "annotated_ast"
        or "annotated_ast" not in _source_evidence_formats(config)
    ):
        return False
    ast = ast if ast is not None else (result.artifacts or {}).get("ast")
    root = ast.get("ast") if isinstance(ast, dict) else None
    if not isinstance(root, dict) or not isinstance(root.get("body"), list):
        return False
    for node in iter_nodes(root):
        if node.get("ast_type") in ("Raise", "Assert"):
            reason = node.get("exc") or node.get("msg")
            if isinstance(reason, dict) and reason.get("ast_type") == "Call" and reason.get("args"):
                return True
    return False


def _matches_source(result: CompileResult, staged: Path, identity: object) -> bool:
    if (
        result.compiler_identity is None
        or result.compiler_identity.version != result.resolved_compiler
        or len(result.validated_sources) != 1
        or not isinstance(identity, dict)
    ):
        return False
    try:
        raw = staged.read_bytes()
        file_digest = hashlib.sha256(raw).hexdigest()
        compiler_digest = compiler_source_sha256(raw.decode("utf-8"))
        return result.validated_sources[0].sha256 == file_digest and (
            identity.get("source_sha256sum") == compiler_digest
        )
    except (OSError, UnicodeError):
        return False


def _add_explicit_error_evidence(
    result: CompileResult,
    command: list[str],
    staged: Path,
    path: Path,
    config: Config,
    suppress_warnings: bool,
) -> CompileResult:
    # Reuse the captured imports and identity of the successful executable.
    artifacts = result.artifacts or {}
    root = artifacts["ast"]["ast"]
    if config.source_snapshot is None and any(
        isinstance(node, dict) and node.get("ast_type") in {"Import", "ImportFrom"}
        for node in root["body"]
    ):
        return result
    try:
        probe = _run_compile_with_formats(
            command,
            staged,
            config,
            ("annotated_ast",),
            (),
            suppress_warnings,
            project_compiler=True,
            allow_format_retries=False,
            environment_path=path,
        )
    except (OSError, UnicodeError):
        return result
    evidence = (probe.artifacts or {}).get("annotated_ast")
    if (
        probe.status == "passed"
        and probe.compiler_identity == result.compiler_identity
        and probe.validated_sources == result.validated_sources
        and probe.dependency_context == result.dependency_context
        and isinstance(evidence, dict)
        and _matches_source(result, staged, evidence.get("ast"))
    ):
        return replace(result, artifacts={**artifacts, "annotated_ast": evidence})
    return result


@dataclass(frozen=True)
class ArtifactComparison:
    equal: bool | None = None
    differences: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArtifactComparisons:
    abi: ArtifactComparison
    method_identifiers: ArtifactComparison
    storage_layout: ArtifactComparison

    @property
    def equalities(self) -> tuple[bool | None, bool | None, bool | None]:
        return self.abi.equal, self.method_identifiers.equal, self.storage_layout.equal

    @property
    def details(self) -> tuple[list[str], list[str], list[str]]:
        return (
            list(self.abi.differences),
            list(self.method_identifiers.differences),
            list(self.storage_layout.differences),
        )


def compare_validation_artifacts(source: CompileResult, target: CompileResult) -> ArtifactComparisons:
    if source.artifacts is None or target.artifacts is None:
        return ArtifactComparisons(ArtifactComparison(), ArtifactComparison(), ArtifactComparison())
    source_layout = parse_storage_layout(source.artifacts.get("layout"))
    target_layout = parse_storage_layout(target.artifacts.get("layout"))
    layout = ArtifactComparison()
    if source_layout is not None and target_layout is not None:
        result = compare_storage_layouts(
            source_layout,
            target_layout,
            source_ast=source.artifacts.get("ast"),
            target_ast=target.artifacts.get("ast"),
        )
        layout = ArtifactComparison(result.equal, tuple(result.differences))
    source_abi = source.artifacts.get("abi")
    target_abi = target.artifacts.get("abi")
    source_methods = source.artifacts.get("method_identifiers")
    target_methods = target.artifacts.get("method_identifiers")
    abi = ArtifactComparison()
    methods = ArtifactComparison()
    if source_abi is not None and target_abi is not None:
        canonical_source, canonical_target = _canonical_abi(source_abi), _canonical_abi(target_abi)
        abi = ArtifactComparison(
            canonical_source == canonical_target,
            tuple(_canonical_abi_diff(canonical_source, canonical_target)),
        )
    if source_methods is not None and target_methods is not None:
        methods = ArtifactComparison(
            _canonical_method_identifiers(source_methods) == _canonical_method_identifiers(target_methods),
            tuple(_method_identifier_diff(source_methods, target_methods)),
        )
    return ArtifactComparisons(abi, methods, layout)


def compare_artifacts(
    source: CompileResult, target: CompileResult
) -> tuple[bool | None, bool | None, bool | None]:
    return compare_validation_artifacts(source, target).equalities


def compare_artifact_details(
    source: CompileResult, target: CompileResult
) -> tuple[list[str], list[str], list[str]]:
    return compare_validation_artifacts(source, target).details


def _canonical_abi(abi: object) -> object:
    if not isinstance(abi, list):
        return abi
    entries = [_strip_abi_metadata(entry) for entry in abi if isinstance(entry, dict)]
    return sorted(entries, key=lambda entry: json.dumps(_abi_sort_key(entry), sort_keys=True))


def _strip_abi_metadata(value: object) -> object:
    if isinstance(value, dict):
        stripped = {
            key: _canonical_abi_value(key, item, value)
            for key, item in sorted(value.items())
            if key not in {"gas", "internalType", "unit"}
            and not (key == "name" and not _is_abi_entry(value))
            and not (
                value.get("type") == "constructor"
                and key == "stateMutability"
                and item == "nonpayable"
            )
            and key != "constant"
            and key != "payable"
            and not (value.get("type") == "constructor" and key == "outputs")
            and not (key == "components" and _is_tuple_abi_type(value.get("type")))
        }
        if _is_abi_entry(value) and "stateMutability" not in stripped:
            mutability = _legacy_abi_mutability(value)
            if mutability is not None:
                stripped["stateMutability"] = mutability
        return stripped
    if isinstance(value, list):
        return [_strip_abi_metadata(item) for item in value]
    return value


def _canonical_abi_value(key: str, value: object, parent: Mapping[str, object]) -> object:
    if key == "stateMutability" and value == "pure":
        return "view"
    if key == "outputs":
        return _canonical_abi_outputs(value)
    if key == "type" and isinstance(value, str):
        return _canonical_abi_type(value, parent.get("components"))
    return _strip_abi_metadata(value)


def _is_abi_entry(value: Mapping[str, object]) -> bool:
    return value.get("type") in {"function", "event", "error"}


def _legacy_abi_mutability(value: Mapping[str, object]) -> str | None:
    if value.get("payable") is True:
        return "payable"
    if value.get("constant") is True:
        return "view"
    if value.get("type") in {"function", "constructor"} and (
        value.get("payable") is False or value.get("constant") is False
    ):
        return "nonpayable"
    return None


def _canonical_abi_outputs(value: object) -> object:
    if (
        isinstance(value, list)
        and len(value) == 1
        and isinstance(value[0], dict)
        and value[0].get("type") == "tuple"
        and _static_abi_parameter(value[0])
    ):
        return _strip_abi_metadata(value[0]["components"])
    return _strip_abi_metadata(value)


def _static_abi_parameter(parameter: object) -> bool:
    """Only static tuples have the same encoding as their unwrapped outputs."""
    if not isinstance(parameter, dict):
        return False
    type_name = parameter.get("type")
    if not isinstance(type_name, str):
        return False
    if re.fullmatch(r"tuple(?:\[[0-9]+\])*", type_name):
        components = parameter.get("components")
        return isinstance(components, list) and bool(components) and all(
            _static_abi_parameter(component) for component in components
        )
    return re.fullmatch(
        r"(?:u?int[0-9]*|address|bool|bytes[0-9]+|u?fixed[0-9]+x[0-9]+)(?:\[[0-9]+\])*",
        type_name,
    ) is not None


def _canonical_abi_type(type_name: str, components: object = None) -> str:
    fixed_match = re.fullmatch(r"u?fixed(?P<bits>\d+)x(?P<scale>\d+)", type_name)
    if fixed_match is not None:
        prefix = "uint" if type_name.startswith("ufixed") else "int"
        return f"{prefix}{fixed_match.group('bits')}"
    if _is_tuple_abi_type(type_name):
        suffix = type_name.removeprefix("tuple")
        if isinstance(components, list):
            inner = ",".join(
                _canonical_abi_type(str(component.get("type", "?")), component.get("components"))
                if isinstance(component, dict)
                else "?"
                for component in components
            )
            return f"({inner}){suffix}"
    return type_name


def _is_tuple_abi_type(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"tuple(?:\[[0-9]*\])*", value) is not None


def _abi_sort_key(entry: dict[str, object]) -> tuple[object, ...]:
    inputs = entry.get("inputs")
    input_types: tuple[object, ...] = ()
    if isinstance(inputs, list):
        input_types = tuple(item.get("type") if isinstance(item, dict) else None for item in inputs)
    return (entry.get("type"), entry.get("name", ""), input_types, entry.get("stateMutability", ""))


def _canonical_method_identifiers(methods: object) -> object:
    if not isinstance(methods, dict):
        return methods
    return {key: value for key, value in sorted(methods.items()) if not key.startswith("__init__(")}


def _abi_diff(source: object, target: object) -> list[str]:
    if source is None or target is None:
        return []
    return _canonical_abi_diff(_canonical_abi(source), _canonical_abi(target))


def _canonical_abi_diff(source: object, target: object) -> list[str]:
    source_entries = _abi_entry_map(source)
    target_entries = _abi_entry_map(target)
    return _mapping_diff_lines(
        source_entries,
        target_entries,
        removed=lambda key, value: f"removed ABI entry: {key}",
        added=lambda key, value: f"added ABI entry: {key}",
        changed=_changed_abi_lines,
    )


def _abi_entry_diff(source: object, target: object) -> list[str]:
    if not isinstance(source, dict) or not isinstance(target, dict):
        return []
    details: list[str] = []
    for field, label in (
        ("inputs", "inputs"),
        ("outputs", "outputs"),
    ):
        if source.get(field) != target.get(field):
            details.append(
                f"{label} {_format_abi_params(source.get(field))} -> {_format_abi_params(target.get(field))}"
            )
    for field in ("stateMutability", "anonymous"):
        if source.get(field) != target.get(field):
            details.append(f"{field} {source.get(field)!r} -> {target.get(field)!r}")
    if details:
        return details
    return [f"{json.dumps(source, sort_keys=True)} -> {json.dumps(target, sort_keys=True)}"]


def _format_abi_params(value: object) -> str:
    if not isinstance(value, list):
        return str(value)
    if not value:
        return "()"
    return "(" + ", ".join(_format_abi_param(item) for item in value) + ")"


def _format_abi_param(value: object) -> str:
    if not isinstance(value, dict):
        return str(value)
    type_name = str(value.get("type", "?"))
    if type_name == "tuple":
        type_name = f"tuple{_format_abi_params(value.get('components'))}"
    name = value.get("name")
    return f"{name}: {type_name}" if isinstance(name, str) and name else type_name


def _method_identifier_diff(source: object, target: object) -> list[str]:
    if source is None or target is None:
        return []
    source_methods = _canonical_method_identifiers(source)
    target_methods = _canonical_method_identifiers(target)
    if not isinstance(source_methods, dict) or not isinstance(target_methods, dict):
        return []
    return _mapping_diff_lines(
        source_methods,
        target_methods,
        removed=lambda key, value: f"removed selector: {key} = {value}",
        added=lambda key, value: f"added selector: {key} = {value}",
        changed=lambda key, before, after: [f"changed selector: {key} {before} -> {after}"],
    )


def _mapping_diff_lines(
    source: Mapping[str, object],
    target: Mapping[str, object],
    *,
    removed: Callable[[str, object], str],
    added: Callable[[str, object], str],
    changed: Callable[[str, object, object], list[str]],
    skip_removed: set[str] | None = None,
    skip_added: set[str] | None = None,
    equivalent: Callable[[str, object, object], bool] | None = None,
) -> list[str]:
    skip_removed = skip_removed or set()
    skip_added = skip_added or set()
    lines = [
        removed(key, source[key]) for key in sorted((source.keys() - target.keys()) - skip_removed)
    ]
    lines.extend(
        added(key, target[key]) for key in sorted((target.keys() - source.keys()) - skip_added)
    )
    for key in sorted(source.keys() & target.keys()):
        if not (
            equivalent(key, source[key], target[key]) if equivalent else source[key] == target[key]
        ):
            lines.extend(changed(key, source[key], target[key]))
    return lines


def _changed_abi_lines(key: str, source: object, target: object) -> list[str]:
    details = _abi_entry_diff(source, target)
    if not details:
        return [f"changed ABI entry: {key}"]
    return [f"changed ABI entry: {key}: {detail}" for detail in details]


def _abi_entry_map(abi: object) -> dict[str, object]:
    if not isinstance(abi, list):
        return {}
    return {_abi_entry_key(entry): entry for entry in abi if isinstance(entry, dict)}


def _abi_entry_key(entry: dict[str, object]) -> str:
    entry_type = str(entry.get("type", "unknown"))
    if entry_type in {"function", "event", "error"}:
        return f"{entry_type} {entry.get('name', '')}({_abi_input_types(entry)})"
    return entry_type


def _abi_input_types(entry: dict[str, object]) -> str:
    inputs = entry.get("inputs")
    if not isinstance(inputs, list):
        return ""
    return ", ".join(
        str(item.get("type", "?")) if isinstance(item, dict) else "?" for item in inputs
    )


def _prepare_command(
    explicit: str | None, version: str | None, python: str | None
) -> tuple[list[str], bool]:
    normalized = _normalize_version(version)
    return _compiler_command(explicit, normalized, python), _supports_warning_policy(normalized)


def _compiler_command(explicit: str | None, version: str | None, python: str | None) -> list[str]:
    if explicit:
        return [explicit]
    normalized = _normalize_version(version) or "0.4.3"
    python = python or _default_python(normalized)
    command = [
        _uv_bin(),
        "run",
        "--no-project",
        "--python",
        python,
        "--with",
        f"vyper=={normalized}",
    ]
    if _predates_vyper_0_3_1(normalized):
        # These compilers import pkg_resources at startup, but uv environments do
        # not seed setuptools and setuptools 82 removed pkg_resources.
        command += ["--with", PKG_RESOURCES_REQUIREMENT]
    if legacy_prerelease_version(normalized) is not None:
        return [
            *command,
            "--with",
            "typed-ast",
            "python",
            str(Path(__file__).with_name("legacy_vyper.py")),
        ]
    return [*command, "vyper"]


@cache
def _uv_bin() -> str:
    try:
        return find_uv_bin()
    except TypeError as exc:
        if "NoneType" not in str(exc):
            raise
        uv = shutil.which("uv")
        if uv is None:
            raise exc
        return uv


def _normalize_version(version: str | None) -> str | None:
    return compiler_version_for_spec(version)


def _default_python(version: str) -> str:
    if _predates_vyper_0_3_1(version):
        return "3.8"
    # Modern Vyper releases run cleanly on Python 3.11. Pinning the subprocess
    # interpreter avoids accidentally using a bleeding-edge project venv, where
    # old compiler dependencies can break.
    return "3.11"


def _predates_vyper_0_3_1(version: str) -> bool:
    if legacy_prerelease_version(version) is not None:
        return True
    parsed = parse_version(version)
    return parsed is not None and parsed < VyperVersion("0.3.1")


def _supports_warning_policy(version: str | None) -> bool:
    parsed = parse_version(version)
    return parsed is not None and parsed >= VyperVersion("0.4.1")


def _target_compile_config(source: str, config: Config) -> Config:
    if config.enable_decimals or not _uses_decimal(source):
        return config
    return replace(config, enable_decimals=True)


def _uses_decimal(source: str) -> bool:
    if re.search(r"\bdecimal\b", source):
        return True
    return bool(
        re.search(r"^\s*(?:from\s+math\s+import\b|import\s+math(?:\s|,|$))", source, re.MULTILINE)
    )


def _run_compile(
    command: list[str],
    path: Path,
    config: Config,
    extra_paths: tuple[Path, ...] = (),
    suppress_warnings: bool = False,
    environment_path: Path | None = None,
) -> CompileResult:
    return _run_compile_with_formats(
        command,
        path,
        config,
        TARGET_FORMATS,
        extra_paths,
        suppress_warnings,
        optional_formats=frozenset({"ast"}),
        environment_path=environment_path,
    )


def _run_compile_with_formats(
    command: list[str],
    path: Path,
    config: Config,
    formats: tuple[str, ...],
    extra_paths: tuple[Path, ...],
    suppress_warnings: bool,
    *,
    allow_unsupported_formats: bool = False,
    allow_format_retries: bool = True,
    unavailable_formats: tuple[str, ...] = (),
    optional_formats: frozenset[str] = frozenset(),
    project_compiler: bool = False,
    environment_path: Path | None = None,
) -> CompileResult:
    environment_path = environment_path or path
    full = [
        *command,
        "-f",
        ",".join(formats),
        *_compiler_search_path_args(command, path, config, extra_paths),
    ]
    if config.enable_decimals:
        full.append("--enable-decimals")
    if suppress_warnings and not (
        project_compiler and _project_declares_vyper(_nearest_pyproject(environment_path.parent))
    ):
        full.extend(["-W", "none"])
    full.append(str(path))
    source_text = path.read_bytes().decode("utf-8") if path.is_file() else None
    requested_evidence = (
        _source_evidence_formats(config)
        if project_compiler and "ast" in formats and not config.source_vyper
        else ()
    )
    process = _run_compiler_process(
        full,
        environment_path,
        project_compiler=project_compiler,
        python_pin=config.source_python if project_compiler else config.target_python,
        compiler_timeout=config.compiler_timeout,
        network_timeout=config.network_timeout,
        compiler_hooks=config.compiler_hooks,
        source_text=source_text,
        requested_evidence=requested_evidence,
    )
    if project_compiler and process.compiler_started and "layout" in formats:
        # Mirror the adapter's effective source command using the resolved identity.
        effective_command = source_validation_command(process.command, process.resolved_compiler)
        if effective_command != process.command:
            process = replace(process, command=effective_command)
            unavailable_formats = (*unavailable_formats, "layout")
            formats = tuple(name for name in formats if name != "layout")
    if process.compiler_started and path.is_file():
        process = replace(
            process,
            validated_sources=(ContentIdentity(str(environment_path.resolve()), hashlib.sha256(source_text.encode()).hexdigest()),)
            if source_text is not None else (),
        )
    if process.returncode is None:
        return _failed_compile_result(
            process,
            process.error or "compiler process did not return a result",
            unavailable_formats,
        )
    if process.returncode != 0:
        stderr = process.stderr.strip() or process.stdout.strip()
        if not allow_format_retries:
            return _failed_compile_result(process, stderr, unavailable_formats)
        unsupported = _unsupported_output_format(stderr, formats)
        if unsupported is not None:
            unavailable = tuple(dict.fromkeys((*unavailable_formats, unsupported)))
            if not allow_unsupported_formats and unsupported not in optional_formats:
                return _failed_compile_result(
                    process,
                    (
                        "target compiler did not support required output format "
                        f"'{unsupported}': {stderr}"
                    ),
                    unavailable,
                )
            fallback_formats = tuple(name for name in formats if name != unsupported)
            if not fallback_formats:
                return _failed_compile_result(
                    process,
                    "source compiler did not support any requested output formats",
                    unavailable,
                )
            return _run_compile_with_formats(
                command,
                path,
                config,
                fallback_formats,
                extra_paths,
                suppress_warnings,
                allow_unsupported_formats=allow_unsupported_formats,
                allow_format_retries=allow_format_retries,
                unavailable_formats=unavailable,
                optional_formats=optional_formats,
                project_compiler=project_compiler,
                environment_path=environment_path,
            )
        span_error_format = _legacy_span_error_format(stderr, formats)
        if (
            span_error_format is not None
            and not allow_unsupported_formats
            and span_error_format not in optional_formats
        ):
            span_error_format = None
        if span_error_format is not None:
            unavailable = tuple(dict.fromkeys((*unavailable_formats, span_error_format)))
            fallback_formats = tuple(name for name in formats if name != span_error_format)
            if not fallback_formats:
                return _failed_compile_result(
                    process,
                    "source compiler could not produce any requested output formats",
                    unavailable,
                )
            return _run_compile_with_formats(
                command,
                path,
                config,
                fallback_formats,
                extra_paths,
                suppress_warnings,
                allow_unsupported_formats=allow_unsupported_formats,
                allow_format_retries=allow_format_retries,
                unavailable_formats=unavailable,
                optional_formats=optional_formats,
                project_compiler=project_compiler,
                environment_path=environment_path,
            )
        return _failed_compile_result(process, stderr, unavailable_formats)
    try:
        artifacts = _parse_outputs(process.stdout, formats)
    except ValueError as exc:
        return _failed_compile_result(
            replace(process, failure_origin="adapter"),
            f"could not parse compiler output: {exc}",
            unavailable_formats,
        )
    result = CompileResult(
        "degraded"
        if any(name not in optional_formats for name in unavailable_formats)
        else "passed",
        artifacts=artifacts,
        stderr=process.stderr.strip() or None,
        command=process.command,
        unavailable_formats=unavailable_formats,
        resolved_compiler=process.resolved_compiler,
        dependency_context=process.context,
        compiler_started=process.compiler_started,
        compiler_identity=process.compiler_identity,
        compiler_authority=process.compiler_authority,
        compiler_declarations=process.compiler_declarations,
        completion_status=process.completion_status,
        exit_status=process.exit_status,
        validated_sources=process.validated_sources,
    )
    if result.status == "passed" and isinstance(process.rewrite_evidence, dict):
        for name in requested_evidence:
            evidence = process.rewrite_evidence.get(name)
            if not isinstance(evidence, dict):
                continue
            identity = (
                evidence.get("ast") if name in {"annotated_ast", INTERFACE_AST_FORMAT} else evidence
            )
            if _matches_source(result, path, identity):
                artifacts[name] = evidence
    return result


def _failed_compile_result(
    process: _CompilerProcess,
    error: str,
    unavailable_formats: tuple[str, ...] = (),
) -> CompileResult:
    compiler_output = (
        CompilerOutput(process.stdout, process.stderr) if process.compiler_started else None
    )
    return CompileResult(
        "failed",
        stderr=error,
        command=process.command,
        unavailable_formats=unavailable_formats,
        resolved_compiler=process.resolved_compiler,
        dependency_context=process.context,
        compiler_started=process.compiler_started,
        failure_origin=process.failure_origin or "adapter",
        error_type=process.error_type,
        compiler_output=compiler_output,
        compiler_identity=process.compiler_identity,
        compiler_authority=process.compiler_authority,
        compiler_declarations=process.compiler_declarations,
        completion_status=process.completion_status,
        exit_status=process.exit_status,
        validated_sources=process.validated_sources,
    )


def _compiler_search_path_args(
    command: list[str],
    path: Path,
    config: Config,
    extra_paths: tuple[Path, ...],
) -> list[str]:
    if not _supports_search_paths(command):
        return []
    paths = [
        *config.compiler_search_paths,
        *(
            (project_root,)
            if (project_root := _nearest_project_root(path.parent)) is not None
            else ()
        ),
        *extra_paths,
        path.parent,
    ]
    version = parse_version(_command_vyper_version(command))
    if version is not None and version < Version("0.4.0"):
        # Legacy argparse accepts one import root; repeated -p silently keeps the last.
        paths = paths[:1]
    return [argument for search_path in dict.fromkeys(paths) for argument in ("-p", str(search_path))]


def _unsupported_output_format(stderr: str, formats: tuple[str, ...]) -> str | None:
    for name in formats:
        if f"Unsupported format type '{name}'" in stderr or f"KeyError: '{name}'" in stderr:
            return name
    return None


def _legacy_span_error_format(stderr: str, formats: tuple[str, ...]) -> str | None:
    if not _legacy_span_error(stderr):
        return None
    for name in ("ast", "layout", "method_identifiers"):
        if name in formats:
            return name
    return None


def _legacy_span_error(stderr: str) -> bool:
    return "ValueError: start (" in stderr and "precedes previous end" in stderr


def _supports_search_paths(command: list[str]) -> bool:
    return legacy_prerelease_version(_command_vyper_version(command)) is None


def _command_vyper_version(command: list[str]) -> str | None:
    for package in _uv_option_values(command, "--with"):
        if package.startswith("vyper=="):
            return package.removeprefix("vyper==")
    return None


def _compiler_coherence(source_spec: str | None) -> str:
    if source_spec is None:
        return ""
    versions = [str(version) for version in known_versions_satisfying(source_spec)]
    return json.dumps(
        {"declaration": source_spec, "versions": versions},
        sort_keys=True,
        separators=(",", ":"),
    )


def _run_compiler_process(
    command: list[str],
    path: Path,
    *,
    project_compiler: bool,
    compiler_timeout: float,
    network_timeout: float,
    compiler_hooks: CompilerHooks | None = None,
    python_pin: str | None = None,
    cwd: Path | None = None,
    source_text: str | None = None,
    requested_evidence: tuple[str, ...] = (),
) -> _CompilerProcess:
    prepared = ExitStack()
    context = DependencyContext(mode="isolated")
    try:
        try:
            pyproject = _nearest_pyproject(path.parent)
            marker_environment: Mapping[str, str] | None = None
            if pyproject is not None:
                context = DependencyContext(mode="project", project_root=str(pyproject.parent))
                try:
                    marker_environment = _project_marker_environment(
                        pyproject,
                        command,
                        python_pin=python_pin,
                        pin_name="source" if project_compiler else "target",
                        timeout=network_timeout,
                    )
                except ProjectEnvironmentError:
                    project = _project_data(pyproject).get("project")
                    constraint = project.get("requires-python") if isinstance(project, dict) else None
                    context = DependencyContext(
                        mode="project",
                        project_root=str(_owning_uv_workspace(pyproject).parent.resolve()),
                        python_constraint=constraint if isinstance(constraint, str) else None,
                    )
                    raise
            project_declares_vyper = project_compiler and _project_declares_vyper(
                pyproject,
                marker_environment,
            )
            source_spec = infer_pragma(
                source_text if source_text is not None else path.read_text(encoding="utf-8")
            )
            declarations = _compiler_declarations(
                command,
                path,
                project_compiler=project_compiler,
                marker_environment=marker_environment,
                source_spec=source_spec,
            )
            coherence = _compiler_coherence(source_spec) if project_declares_vyper else ""
            full, context = prepared.enter_context(_declared_project_environment(
                command,
                path,
                project_compiler=project_compiler,
                marker_environment=marker_environment,
                python_pin=python_pin,
                network_timeout=network_timeout,
            ))
            authority = _compiler_authority(
                command,
                path,
                project_compiler=project_compiler,
                locked=context.lockfile is not None,
                marker_environment=marker_environment,
                source_spec=source_spec,
            )
        except (OSError, ProjectEnvironmentError) as exc:
            return _CompilerProcess(
                command=command,
                context=context,
                failure_origin="environment",
                error=str(exc),
                compiler_authority="default" if project_compiler else "fixed-target",
            )
        try:
            adapter_python = _provision_environment(
                full,
                context=context,
                network_timeout=network_timeout,
                cwd=cwd,
                compiler_hooks=compiler_hooks,
            )
        except ProjectEnvironmentError as exc:
            return _CompilerProcess(
                command=full,
                context=context,
                failure_origin="environment",
                error=str(exc),
                compiler_authority=authority,
                compiler_declarations=declarations,
            )
        runner_command = _compiler_runner_command(full)
        managed_compiler = (
            _is_uv_run_command(full) and (
                runner_command[:1] == ["vyper"]
                or runner_command[:2] == ["python", str(Path(__file__).with_name("legacy_vyper.py"))]
            )
        )
        result = _run_compiler_adapter(
            full,
            context,
            managed_compiler=managed_compiler,
            source_compiler=project_compiler,
            requested_evidence=requested_evidence,
            compiler_authority=authority,
            compiler_declarations=declarations,
            coherence_spec=coherence,
            adapter_python=adapter_python,
            compiler_timeout=compiler_timeout,
            cwd=cwd,
            run_adapter=compiler_hooks.run_adapter if compiler_hooks is not None else None,
        )
    finally:
        try:
            prepared.close()
        except OSError as exc:
            cleanup_error = exc
        else:
            cleanup_error = None
    if cleanup_error is not None:
        return _compiler_cleanup_failure(
            result, "environment", f"could not remove compiler project mirror: {cleanup_error}"
        )
    return result


def _compiler_cleanup_failure(
    result: _CompilerProcess, origin: FailureOrigin, detail: str
) -> _CompilerProcess:
    if result.returncode != 0:
        return result
    return replace(result, returncode=None, failure_origin=origin, error=detail)


def _provision_environment(
    command: list[str],
    *,
    context: DependencyContext,
    network_timeout: float,
    cwd: Path | None,
    compiler_hooks: CompilerHooks | None = None,
) -> Path | None:
    """Prepare the environment emitted by the compiler command builders."""
    if not _is_uv_run_command(command):
        return None
    key = _compiler_environment_key(command, context)
    provision_environment = None
    if compiler_hooks is not None and compiler_hooks.provision_environment is not None:
        provision_environment = compiler_hooks.provision_environment
        key = f"{compiler_hooks._provisioning_namespace()}-{key}"
    environment = _COMPILER_ENVIRONMENT_ROOT / key
    adapter_python = _environment_python(environment)
    lock = _provisioning_lock(key)
    timeout_error = f"compiler environment provisioning timed out after {network_timeout:g} seconds"
    deadline = time.monotonic() + network_timeout
    if not lock.acquire(timeout=network_timeout):
        raise ProjectEnvironmentError(timeout_error)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectEnvironmentError(timeout_error)
        with _PROVISIONING_LOCKS_LOCK:
            if key in _PROVISIONED_ENVIRONMENTS:
                return adapter_python
        try:
            environment.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ProjectEnvironmentError(f"could not create compiler environment directory: {exc}") from exc
        if provision_environment is None:
            _run_environment_provisioning(
                command, environment, cwd=cwd, deadline=deadline, timeout_error=timeout_error
            )
        else:
            provision_environment(
                _compiler_environment_request(command, environment, cwd=cwd, timeout=remaining)
            )
            if time.monotonic() >= deadline:
                raise ProjectEnvironmentError(timeout_error)
            if not adapter_python.is_file() or not os.access(adapter_python, os.X_OK):
                raise ProjectEnvironmentError(f"compiler provisioning did not create an executable: {adapter_python}")
        with _PROVISIONING_LOCKS_LOCK:
            _PROVISIONED_ENVIRONMENTS.add(key)
        return adapter_python
    finally:
        lock.release()


def _compiler_environment_request(
    command: list[str], environment: Path, *, cwd: Path | None, timeout: float
) -> CompilerEnvironmentRequest:
    options = command[2 : _uv_run_command_index(command)]
    project = _uv_option_value(options, "--project")
    return CompilerEnvironmentRequest(
        environment=environment,
        project=Path(project) if project is not None else None,
        python=_uv_option_value(options, "--python"),
        frozen="--frozen" in options,
        no_default_groups="--no-default-groups" in options,
        groups=_uv_option_values(options, "--group"),
        extras=_uv_option_values(options, "--extra"),
        overlay_requirements=_uv_option_values(options, "--with"),
        uv=command[0],
        cwd=cwd,
        timeout=timeout,
    )


def _run_environment_provisioning(
    command: list[str],
    environment: Path,
    *,
    cwd: Path | None,
    deadline: float,
    timeout_error: str,
) -> None:
    variables = _environment_variables(environment)
    for provision_command in _environment_provisioning_commands(command, environment):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ProjectEnvironmentError(timeout_error)
        try:
            process = subprocess.run(
                provision_command,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=remaining,
                env=variables,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProjectEnvironmentError(timeout_error) from exc
        except OSError as exc:
            raise ProjectEnvironmentError(
                f"compiler environment provisioning failed to start: {exc}"
            ) from exc
        if process.returncode != 0:
            detail = process.stderr.strip() or process.stdout.strip() or "uv exited unsuccessfully"
            raise ProjectEnvironmentError(f"could not provision compiler environment: {detail}")


def _compiler_environment_key(command: list[str], context: DependencyContext) -> str:
    environment_command = command[: _uv_run_command_index(command)]
    if (project := _uv_option_value(environment_command, "--project")) is not None:
        environment_command = environment_command.copy()
        project_index = environment_command.index("--project") + 1
        environment_command[project_index] = _project_environment_key(Path(project))
    identity = json.dumps(
        {
            "command": environment_command,
            "context": context.to_json_obj(),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(identity.encode()).hexdigest()


def _project_environment_key(project: Path) -> str:
    manifest = project / "pyproject.toml"
    try:
        workspace = _owning_uv_workspace(manifest).parent
        relative_manifest = manifest.relative_to(workspace)
        manifest_sha256 = hashlib.sha256(manifest.read_bytes()).hexdigest()
    except (OSError, ValueError):
        return str(project.resolve())
    return f"{relative_manifest.as_posix()}:{manifest_sha256}"


def _provisioning_lock(key: str) -> threading.Lock:
    with _PROVISIONING_LOCKS_LOCK:
        return _PROVISIONING_LOCKS.setdefault(key, threading.Lock())


def _environment_python(environment: Path) -> Path:
    return environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def _environment_variables(environment: Path) -> dict[str, str]:
    variables = os.environ.copy()
    binary_path = str(_environment_python(environment).parent)
    existing_path = variables.get("PATH")
    variables["PATH"] = (
        f"{binary_path}{os.pathsep}{existing_path}" if existing_path else binary_path
    )
    variables["VIRTUAL_ENV"] = str(environment)
    return variables


def _environment_provisioning_commands(
    command: list[str], environment: Path
) -> list[list[str]]:
    command_index = _uv_run_command_index(command)
    options = command[2:command_index]
    project = _uv_option_value(options, "--project")
    python = _uv_option_value(options, "--python")
    venv = [
        command[0],
        "venv",
        "--clear",
        *(("--project", project) if project is not None else ("--no-project",)),
        *(("--python", python) if python is not None else ()),
        str(environment),
    ]
    commands = [venv]
    if project is not None:
        # The adapter needs dependencies, not the project package. Copying local
        # dependencies keeps unlocked-project environments valid after their mirror is removed.
        commands.append(
            [
                command[0],
                "sync",
                "--project",
                project,
                "--active",
                "--no-editable",
                "--no-install-project",
                *(("--frozen",) if "--frozen" in options else ()),
                *_uv_dependency_selection(options),
            ]
        )
    install_arguments = _uv_option_values(options, "--with")
    assert all(
        requirement in {"typed-ast", PKG_RESOURCES_REQUIREMENT}
        or (
            requirement.startswith("vyper==")
            and parse_version(requirement.removeprefix("vyper==")) is not None
        )
        for requirement in install_arguments
    )
    if install_arguments:
        commands.append(
            [
                command[0],
                "pip",
                "install",
                "--python",
                str(_environment_python(environment)),
                *install_arguments,
            ]
        )
    return commands


def _uv_dependency_selection(options: Sequence[str]) -> list[str]:
    selection = ["--no-default-groups"] if "--no-default-groups" in options else []
    for index, option in enumerate(options[:-1]):
        if option in {"--group", "--extra"}:
            selection.extend((option, options[index + 1]))
    return selection


def _run_compiler_adapter(
    command: list[str],
    context: DependencyContext,
    *,
    managed_compiler: bool,
    source_compiler: bool,
    requested_evidence: tuple[str, ...] = (),
    compiler_authority: CompilerAuthority,
    compiler_declarations: tuple[CompilerDeclaration, ...],
    coherence_spec: str | None,
    compiler_timeout: float,
    cwd: Path | None,
    adapter_python: Path | None,
    run_adapter: Callable[[CompilerAdapterInvocation], subprocess.CompletedProcess[str]] | None = None,
) -> _CompilerProcess:
    completed: _CompilerProcess | None = None
    try:
        with _compiler_adapter_result_path() as result_path:
            invocation = CompilerAdapterInvocation(
                interpreter=str(adapter_python or sys.executable),
                runner=Path(__file__).with_name("compiler_runner.py"),
                result_path=result_path,
                arguments=(
                    f"{compiler_timeout:g}",
                    "managed" if managed_compiler else "explicit",
                    coherence_spec or "",
                    *((SOURCE_VALIDATION_ARGUMENT,) if source_compiler else ()),
                    *(
                        ("--source-evidence", ",".join(requested_evidence))
                        if managed_compiler and requested_evidence
                        else ()
                    ),
                    *_compiler_runner_command(command),
                ),
                cwd=cwd,
                env=_environment_variables(adapter_python.parent.parent)
                if adapter_python is not None
                else None,
                timeout=compiler_timeout + ADAPTER_TIMEOUT_GRACE_SECONDS,
            )
            try:
                process = invocation.run() if run_adapter is None else run_adapter(invocation)
            except subprocess.TimeoutExpired:
                payload = _compiler_runner_result(result_path)
                return _CompilerProcess(
                    command=command,
                    context=_context_with_resolved_packages(context, payload),
                    resolved_compiler=_payload_string(payload, "resolved_compiler"),
                    compiler_started=payload is not None,
                    failure_origin="timeout",
                    error=f"compiler timed out after {compiler_timeout:g} seconds",
                    compiler_identity=_payload_compiler_identity(payload),
                    compiler_authority=compiler_authority,
                    compiler_declarations=compiler_declarations,
                    completion_status="timed-out",
                )
            except OSError as exc:
                return _CompilerProcess(
                    command=command,
                    context=context,
                    failure_origin="environment" if _is_uv_run_command(command) else "launch",
                    error=f"compiler environment failed to start: {exc}",
                    compiler_authority=compiler_authority,
                    compiler_declarations=compiler_declarations,
                )

            payload = _compiler_runner_result(result_path)
            if payload is None or payload.get("state") != "complete":
                wrapper_error = (process.stderr or "").strip() or (process.stdout or "").strip()
                signaled = process.returncode < 0
                failure_origin: FailureOrigin
                if signaled:
                    failure_origin = "compiler-internal"
                elif payload is None and _is_uv_run_command(command) and process.returncode != 0:
                    failure_origin = "environment"
                else:
                    failure_origin = "adapter"
                return _CompilerProcess(
                    command=command,
                    context=_context_with_resolved_packages(context, payload),
                    compiler_started=payload is not None,
                    failure_origin=failure_origin,
                    error=wrapper_error or "compiler adapter returned no result",
                    compiler_identity=_payload_compiler_identity(payload),
                    compiler_authority=compiler_authority,
                    compiler_declarations=compiler_declarations,
                    completion_status="signaled" if signaled else "adapter-failed",
                    exit_status=ExitStatus(
                        process.returncode,
                        -process.returncode if signaled else None,
                    ),
                )
            completed = _compiler_process_from_payload(
                command,
                context,
                payload,
                compiler_authority=compiler_authority,
                compiler_declarations=compiler_declarations,
            )
            return completed
    except OSError as exc:
        detail = f"could not handle compiler adapter result file: {exc}"
        if completed is not None:
            return _compiler_cleanup_failure(completed, "adapter", detail)
        return _CompilerProcess(
            command=command,
            context=context,
            failure_origin="adapter",
            error=detail,
            compiler_authority=compiler_authority,
            compiler_declarations=compiler_declarations,
        )


@contextmanager
def _compiler_adapter_result_path() -> Iterator[Path]:
    result_file = tempfile.NamedTemporaryFile(
        prefix="vyupgrade-compiler-result-",
        suffix=".json",
        delete=False,
    )
    result_path = Path(result_file.name)
    result_file.close()
    result_path.unlink()
    try:
        yield result_path
    finally:
        cleanup_error = _remove_temporary_files(result_path)
    if cleanup_error is not None:
        raise cleanup_error


def _compiler_runner_command(command: list[str]) -> list[str]:
    if not _is_uv_run_command(command):
        return command
    return command[_uv_run_command_index(command) :]


def _compiler_runner_result(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _compiler_process_from_payload(
    command: list[str],
    context: DependencyContext,
    payload: dict[str, object],
    *,
    compiler_authority: CompilerAuthority,
    compiler_declarations: tuple[CompilerDeclaration, ...],
) -> _CompilerProcess:
    raw_origin = payload.get("failure_origin")
    origin = (
        cast(FailureOrigin, raw_origin)
        if raw_origin
        in {"compiler", "compiler-internal", "environment", "launch", "timeout", "adapter"}
        else None
    )
    raw_returncode = payload.get("returncode")
    returncode = raw_returncode if type(raw_returncode) is int else None
    raw_completion = payload.get("completion_status")
    completion_status = (
        cast(CompletionStatus, raw_completion)
        if raw_completion in {"not-started", "completed", "timed-out", "signaled", "adapter-failed"}
        else "adapter-failed"
    )
    return _CompilerProcess(
        command=command,
        rewrite_evidence=payload.get("rewrite_evidence"),
        context=_context_with_resolved_packages(context, payload),
        returncode=returncode,
        stdout=_payload_string(payload, "stdout") or "",
        stderr=_payload_string(payload, "stderr") or "",
        resolved_compiler=_payload_string(payload, "resolved_compiler"),
        compiler_started=payload.get("compiler_started") is True,
        failure_origin=origin,
        error_type=_payload_string(payload, "error_type"),
        error=_payload_string(payload, "error"),
        compiler_identity=_payload_compiler_identity(payload),
        compiler_authority=compiler_authority,
        compiler_declarations=compiler_declarations,
        completion_status=completion_status,
        exit_status=ExitStatus(
            returncode,
            -returncode if returncode is not None and returncode < 0 else None,
        ),
    )


def _payload_string(payload: dict[str, object] | None, key: str) -> str | None:
    if payload is None:
        return None
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _payload_compiler_identity(
    payload: dict[str, object] | None,
) -> ResolvedCompiler | None:
    if payload is None:
        return None
    value = payload.get("compiler_identity")
    if not isinstance(value, dict):
        return None
    version = value.get("version")
    executable = _payload_content_identity(value.get("executable"))
    artifact = _payload_content_identity(value.get("artifact"))
    if not isinstance(version, str) or executable is None or artifact is None:
        return None
    return ResolvedCompiler(version, executable, artifact)


def _payload_content_identity(value: object) -> ContentIdentity | None:
    if not isinstance(value, dict):
        return None
    path = value.get("path")
    digest = value.get("sha256")
    if not isinstance(path, str) or not isinstance(digest, str):
        return None
    return ContentIdentity(path, digest)


def _context_with_resolved_packages(
    context: DependencyContext,
    payload: dict[str, object] | None,
) -> DependencyContext:
    if payload is None:
        return context
    raw_packages = payload.get("resolved_packages")
    if not isinstance(raw_packages, list):
        return context
    packages: list[ResolvedPackage] = []
    for value in raw_packages:
        if not isinstance(value, dict):
            return context
        name = value.get("name")
        version = value.get("version")
        source = value.get("source")
        artifact_sha256 = value.get("artifact_sha256")
        if (
            not isinstance(name, str)
            or not isinstance(version, str)
            or (source is not None and not isinstance(source, str))
            or not isinstance(artifact_sha256, str)
        ):
            return context
        packages.append(ResolvedPackage(name, version, source, artifact_sha256))
    return replace(context, resolved_packages=tuple(packages))


def _content_identity(path: Path, *, content_path: Path | None = None) -> ContentIdentity:
    content = content_path or path
    return ContentIdentity(
        str(path.resolve()),
        hashlib.sha256(content.read_bytes()).hexdigest(),
    )


def _compiler_authority(
    command: list[str],
    path: Path,
    *,
    project_compiler: bool,
    locked: bool,
    source_spec: str | None,
    marker_environment: Mapping[str, str] | None = None,
) -> CompilerAuthority:
    pyproject = _nearest_pyproject(path.parent)
    if not _is_uv_run_command(command):
        return "explicit-executable"
    if project_compiler and _project_declares_vyper(pyproject, marker_environment):
        return "project-lock" if locked else "project-manifest"
    if not project_compiler:
        return "fixed-target"
    if source_spec is None:
        return "default"
    return "source-exact" if parse_version(source_spec) is not None else "source-range"


def _compiler_declarations(
    command: list[str],
    path: Path,
    *,
    project_compiler: bool,
    source_spec: str | None,
    marker_environment: Mapping[str, str] | None = None,
) -> tuple[CompilerDeclaration, ...]:
    declarations: list[CompilerDeclaration] = []
    pyproject = _nearest_pyproject(path.parent)
    if project_compiler:
        if pyproject is not None:
            declarations.extend(
                CompilerDeclaration("project", spec, str(pyproject.resolve()))
                for spec in _project_vyper_specs(pyproject, marker_environment)
            )
        if source_spec is not None:
            declarations.append(
                CompilerDeclaration("source-pragma", source_spec, str(path.resolve()))
            )
    else:
        target_version = _command_vyper_version(command)
        if target_version is not None:
            declarations.append(CompilerDeclaration("target-version", target_version))
    if not _is_uv_run_command(command):
        declarations.append(CompilerDeclaration("explicit-executable", command[0]))
    return tuple(declarations)


def _project_vyper_specs(
    pyproject: Path,
    marker_environment: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    return tuple(
        dependency
        for _selection, dependency in _project_dependency_specs(
            _project_data(pyproject),
            marker_environment,
        )
        if _dependency_name(dependency) == "vyper"
    )


def _owning_uv_workspace(pyproject: Path) -> Path:
    selected_root = pyproject.parent.resolve()
    for root in (selected_root, *selected_root.parents):
        workspace_manifest = root / "pyproject.toml"
        workspace = _uv_workspace(_project_data(workspace_manifest))
        if workspace is None:
            continue
        if root == selected_root or selected_root in _uv_workspace_member_roots(root, workspace):
            return workspace_manifest
    return pyproject


def _uv_workspace(data: dict[str, object]) -> dict[str, object] | None:
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    workspace = uv.get("workspace") if isinstance(uv, dict) else None
    return workspace if isinstance(workspace, dict) else None


def _uv_workspace_member_roots(
    root: Path,
    workspace: dict[str, object],
) -> tuple[Path, ...]:
    members = _workspace_glob_roots(root, workspace.get("members"))
    excluded = set(_workspace_glob_roots(root, workspace.get("exclude")))
    return tuple(
        member
        for member in members
        if member not in excluded and (member / "pyproject.toml").is_file()
    )


def _workspace_glob_roots(root: Path, value: object) -> tuple[Path, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        sorted(
            {
                candidate.resolve()
                for pattern in value
                if isinstance(pattern, str)
                for candidate in root.glob(pattern)
                if candidate.is_dir()
            }
        )
    )


def _project_marker_environment(
    pyproject: Path,
    command: Sequence[str],
    *,
    python_pin: str | None,
    pin_name: str,
    timeout: float,
) -> dict[str, str]:
    requested_python = (
        None
        if _use_project_interpreter(command, pyproject, python_pin=python_pin)
        else python_pin or _uv_option_value(command, "--python")
    )
    marker_command = [
        _uv_bin(),
        "run",
        "--isolated",
        "--project",
        str(pyproject.parent.resolve()),
        "--no-sync",
        *((("--python", requested_python)) if requested_python is not None else ()),
        "python",
        "-I",
        "-c",
        _MARKER_ENVIRONMENT_SCRIPT,
    ]
    try:
        process = subprocess.run(
            marker_command,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProjectEnvironmentError(f"could not select project Python: {exc}") from exc
    if process.returncode != 0:
        detail = process.stderr.strip() or process.stdout.strip() or "interpreter selection failed"
        project = _project_data(pyproject).get("project")
        constraint = project.get("requires-python") if isinstance(project, dict) else None
        if (
            python_pin is not None
            and isinstance(constraint, str)
            and "incompatible with the project's Python requirement" in detail
        ):
            raise ProjectEnvironmentError(
                f"{pin_name} Python pin {python_pin!r} conflicts with "
                f"project requires-python {constraint!r}: {detail}"
            )
        raise ProjectEnvironmentError(f"could not select project Python: {detail}")
    try:
        environment = json.loads(process.stdout)
    except json.JSONDecodeError as exc:
        raise ProjectEnvironmentError(
            "selected project Python returned invalid marker data"
        ) from exc
    if not isinstance(environment, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in environment.items()
    ):
        raise ProjectEnvironmentError("selected project Python returned invalid marker data")
    return environment


@contextmanager
def _declared_project_environment(
    command: list[str],
    path: Path,
    *,
    project_compiler: bool,
    network_timeout: float = DEFAULT_NETWORK_TIMEOUT_SECONDS,
    marker_environment: Mapping[str, str] | None = None,
    python_pin: str | None = None,
) -> Iterator[tuple[list[str], DependencyContext]]:
    pyproject = _nearest_pyproject(path.parent)
    if pyproject is None:
        yield command, DependencyContext(mode="isolated")
        return

    if marker_environment is None:
        marker_environment = _project_marker_environment(
            pyproject,
            command,
            python_pin=python_pin,
            pin_name="source" if project_compiler else "target",
            timeout=network_timeout,
        )

    workspace_manifest = _owning_uv_workspace(pyproject)
    root = workspace_manifest.parent.resolve()
    selected_root = pyproject.parent.resolve()
    lockfile = root / "uv.lock"
    # A lock that no longer matches its manifest cannot provision what the manifest declares, so
    # it is resolved like an unlocked project: from the manifest, in a mirror without the lock.
    locked = lockfile.is_file() and _lock_matches_manifest(root, timeout=network_timeout)
    selected_data = _project_data(pyproject)
    root_data = _project_data(workspace_manifest)
    project = selected_data.get("project")
    python_constraint = project.get("requires-python") if isinstance(project, dict) else None
    workspace = _uv_workspace(root_data)
    workspace_members = _uv_workspace_member_roots(root, workspace) if workspace is not None else ()
    declared_source_paths = _declared_local_source_paths(
        workspace_manifest,
        root_data,
        workspace_members,
    )
    context = DependencyContext(
        mode="project",
        project_root=str(root),
        manifest=_content_identity(workspace_manifest),
        lockfile=_content_identity(lockfile) if locked else None,
        python_constraint=python_constraint if isinstance(python_constraint, str) else None,
        declared_sources=tuple(
            sorted(
                (_tree_identity(path) for path in declared_source_paths),
                key=lambda identity: identity.path,
            )
        ),
    )
    if locked:
        yield (
            _project_environment_command(
                command,
                selected_root,
                pyproject,
                project_compiler=project_compiler,
                frozen=True,
                marker_environment=marker_environment,
                python_pin=python_pin,
            ),
            context,
        )
        return

    with _temporary_directory("vyupgrade-project-") as directory:
        temporary_root = _mirror_declared_project(
            root,
            directory,
            _declared_relative_source_paths(workspace_manifest, root_data),
        )
        temporary_project = temporary_root / selected_root.relative_to(root)
        yield (
            _project_environment_command(
                command,
                temporary_project,
                pyproject,
                project_compiler=project_compiler,
                frozen=False,
                marker_environment=marker_environment,
                python_pin=python_pin,
            ),
            context,
        )


def _lock_matches_manifest(root: Path, *, timeout: float) -> bool:
    try:
        process = subprocess.run(
            [_uv_bin(), "lock", "--check", "--project", str(root)],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return process.returncode == 0


def _project_environment_command(
    command: list[str],
    root: Path,
    pyproject: Path,
    *,
    project_compiler: bool,
    frozen: bool,
    marker_environment: Mapping[str, str],
    python_pin: str | None,
) -> list[str]:
    environment = [
        _uv_bin(),
        "run",
        "--isolated",
        "--project",
        str(root),
        *(("--frozen",) if frozen else ()),
        *_project_dependency_selection(pyproject, marker_environment),
    ]
    if not _is_uv_run_command(command):
        return [*environment, *command]
    project_declares_vyper = _project_declares_vyper(pyproject, marker_environment)

    command_index = _uv_run_command_index(command)
    options = _project_uv_options(
        command[2:command_index],
        remove_vyper=project_compiler and project_declares_vyper,
        remove_python=_use_project_interpreter(command, pyproject, python_pin=python_pin),
    )
    return [*environment, *options, *command[command_index:]]


def _use_project_interpreter(
    command: Sequence[str],
    pyproject: Path,
    *,
    python_pin: str | None,
) -> bool:
    if python_pin is not None:
        return False
    if _project_has_vyper_requirement(pyproject):
        return True
    constraint = _project_data(pyproject).get("project")
    constraint = constraint.get("requires-python") if isinstance(constraint, dict) else None
    requested = _uv_option_value(command, "--python")
    if not isinstance(constraint, str) or requested is None:
        return False
    try:
        return not SpecifierSet(constraint).contains(Version(requested), prereleases=True)
    except (InvalidSpecifier, InvalidVersion):
        return True


def _uv_option_value(command: Sequence[str], option: str) -> str | None:
    try:
        index = command.index(option)
    except ValueError:
        return None
    return command[index + 1] if index + 1 < len(command) else None


def _uv_option_values(command: Sequence[str], option: str) -> tuple[str, ...]:
    return tuple(value for argument, value in pairwise(command) if argument == option)


def _project_data(pyproject: Path) -> dict[str, object]:
    try:
        return tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def _declared_local_source_paths(
    pyproject: Path,
    data: dict[str, object],
    workspace_members: tuple[Path, ...] = (),
) -> tuple[Path, ...]:
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    sources = uv.get("sources") if isinstance(uv, dict) else None
    if not isinstance(sources, dict):
        return ()
    paths: list[Path] = []
    for name, source in sources.items():
        if not isinstance(source, dict):
            continue
        path_value = source.get("path")
        path = (
            (pyproject.parent / path_value).resolve()
            if isinstance(path_value, str)
            else _workspace_source_path(name, source, workspace_members)
        )
        if path is not None and path.exists():
            paths.append(path)
    return tuple(sorted(set(paths)))


def _declared_relative_source_paths(
    pyproject: Path,
    data: dict[str, object],
) -> tuple[Path, ...]:
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    sources = uv.get("sources") if isinstance(uv, dict) else None
    if not isinstance(sources, dict):
        return ()
    return tuple(
        sorted(
            {
                (pyproject.parent / path_value).resolve()
                for source in sources.values()
                if isinstance(source, dict)
                and isinstance((path_value := source.get("path")), str)
                and not Path(path_value).is_absolute()
                and (pyproject.parent / path_value).exists()
            }
        )
    )


def _workspace_source_path(
    name: object,
    source: dict[str, object],
    workspace_members: tuple[Path, ...],
) -> Path | None:
    if not isinstance(name, str) or source.get("workspace") is not True:
        return None
    normalized_name = _normalized_dependency_name(name)
    matching = [
        member
        for member in workspace_members
        if _project_name(member / "pyproject.toml") == normalized_name
    ]
    return matching[0] if len(matching) == 1 else None


def _project_name(pyproject: Path) -> str | None:
    project = _project_data(pyproject).get("project")
    name = project.get("name") if isinstance(project, dict) else None
    return _normalized_dependency_name(name) if isinstance(name, str) else None


def _tree_identity(path: Path) -> ContentIdentity:
    if path.is_file():
        return _content_identity(path)
    digest = hashlib.sha256()
    for child in sorted(path.rglob("*")):
        relative = child.relative_to(path)
        if not child.is_file() or any(part in OVERLAY_EXCLUDED_PARTS for part in relative.parts):
            continue
        digest.update(relative.as_posix().encode())
        digest.update(b"\0")
        digest.update(child.read_bytes())
        digest.update(b"\0")
    return ContentIdentity(str(path.resolve()), digest.hexdigest())


def _mirror_declared_project(
    root: Path,
    target: Path,
    relative_sources: tuple[Path, ...],
) -> Path:
    layout_root = Path(os.path.commonpath((root, *relative_sources)))
    entries = sorted(
        {root, *relative_sources},
        key=lambda path: len(path.relative_to(layout_root).parts),
        reverse=True,
    )
    for source in entries:
        destination = target / source.relative_to(layout_root)
        if source.is_dir():
            _mirror_project_root(source, destination)
            continue
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.symlink_to(source)
    return target / root.relative_to(layout_root)


def _mirror_project_root(source: Path, target: Path) -> None:
    for config in _project_config_paths(source, ()):
        relative = config.relative_to(source)
        if config.name == "uv.lock" or any(
            part in OVERLAY_EXCLUDED_PARTS for part in relative.parts
        ):
            continue
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(config, destination)
    _mirror_project_entries(source, target)


def _mirror_project_entries(source: Path, target: Path) -> None:
    for child in source.iterdir():
        if child.name == "uv.lock" or child.name in OVERLAY_EXCLUDED_PARTS:
            continue
        destination = target / child.name
        if destination.exists():
            if child.is_dir():
                _mirror_project_entries(child, destination)
            continue
        destination.symlink_to(child, target_is_directory=child.is_dir())


def _project_uv_options(
    options: Sequence[str], *, remove_vyper: bool, remove_python: bool
) -> list[str]:
    kept: list[str] = []
    index = 0
    while index < len(options):
        option = options[index]
        if option == "--no-project":
            index += 1
            continue
        if remove_python and option == "--python":
            index += 2
            continue
        if (
            remove_vyper
            and option == "--with"
            and index + 1 < len(options)
            and options[index + 1].startswith("vyper==")
        ):
            index += 2
            continue
        kept.append(option)
        index += 1
        if option in {"--with", "--with-editable", "--with-requirements", "--env-file"}:
            kept.append(options[index])
            index += 1
    return kept


def _uv_run_command_index(command: Sequence[str]) -> int:
    index = 2
    options_with_value = {
        "--python",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--env-file",
        "--project",
        "--group",
        "--extra",
    }
    while index < len(command):
        argument = command[index]
        if argument == "--":
            return index + 1
        if not argument.startswith("-"):
            return index
        index += 1
        if argument in options_with_value and index < len(command):
            index += 1
    return len(command)


def _is_uv_run_command(command: Sequence[str]) -> bool:
    return len(command) >= 3 and Path(command[0]).name.lower() in {"uv", "uv.exe"} and command[1] == "run"


def _project_has_vyper_requirement(pyproject: Path) -> bool:
    return any(
        _dependency_name(dependency) == "vyper"
        for _selection, dependency in _project_dependency_specs(
            _project_data(pyproject),
            evaluate_markers=False,
        )
    )


def _project_declares_vyper(
    pyproject: Path | None,
    marker_environment: Mapping[str, str] | None = None,
) -> bool:
    return pyproject is not None and bool(_project_vyper_specs(pyproject, marker_environment))


def _project_dependency_selection(
    pyproject: Path,
    marker_environment: Mapping[str, str],
) -> list[str]:
    """Select the main dependencies plus every extra or group that declares Vyper.

    A Vyper requirement in an extra or group is the project's compiler declaration, so
    that table is part of the compile environment. Other groups and extras hold tooling
    such as test or lint dependencies, which compilation never needs and which may not
    build on every platform.
    """
    selections = dict.fromkeys(
        selection
        for selection, dependency in _project_dependency_specs(
            _project_data(pyproject),
            marker_environment,
        )
        if selection and _dependency_name(dependency) == "vyper"
    )
    return ["--no-default-groups", *(option for selection in selections for option in selection)]


def _project_dependency_specs(
    data: dict[str, object],
    marker_environment: Mapping[str, str] | None = None,
    *,
    evaluate_markers: bool = True,
) -> Iterator[tuple[tuple[str, ...], str]]:
    """Yield active requirements with the uv options that select their declaring table."""
    project = data.get("project")
    if isinstance(project, dict):
        for dependency in _active_string_dependencies(
            project.get("dependencies"),
            marker_environment=marker_environment,
            evaluate_markers=evaluate_markers,
        ):
            yield (), dependency
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for extra, dependencies in optional.items():
                for dependency in _active_string_dependencies(
                    dependencies,
                    marker_environment=marker_environment,
                    evaluate_markers=evaluate_markers,
                    extra=extra if isinstance(extra, str) else None,
                ):
                    yield ("--extra", extra), dependency
    groups = data.get("dependency-groups")
    if isinstance(groups, dict):
        for group, dependencies in groups.items():
            for dependency in _active_string_dependencies(
                dependencies,
                marker_environment=marker_environment,
                evaluate_markers=evaluate_markers,
            ):
                yield ("--group", group), dependency
    tool = data.get("tool")
    uv = tool.get("uv") if isinstance(tool, dict) else None
    if isinstance(uv, dict):
        # uv installs the legacy `tool.uv.dev-dependencies` table as the `dev` group.
        for dependency in _active_string_dependencies(
            uv.get("dev-dependencies"),
            marker_environment=marker_environment,
            evaluate_markers=evaluate_markers,
        ):
            yield ("--group", "dev"), dependency


def _active_string_dependencies(
    value: object,
    *,
    marker_environment: Mapping[str, str] | None = None,
    evaluate_markers: bool = True,
    extra: str | None = None,
) -> Iterator[str]:
    if not isinstance(value, list):
        return
    for dependency in value:
        if not isinstance(dependency, str):
            continue
        try:
            requirement = Requirement(dependency)
        except InvalidRequirement:
            continue
        environment = (
            {**marker_environment, "extra": extra or ""}
            if marker_environment is not None
            else {"extra": extra or ""}
        )
        if (
            not evaluate_markers
            or requirement.marker is None
            or requirement.marker.evaluate(environment)
        ):
            yield dependency


def _dependency_name(dependency: str) -> str | None:
    try:
        return _normalized_dependency_name(Requirement(dependency).name)
    except InvalidRequirement:
        return None


def _normalized_dependency_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _nearest_project_root(start: Path) -> Path | None:
    pyproject = _nearest_pyproject(start)
    return pyproject.parent if pyproject is not None else None


def _nearest_pyproject(start: Path) -> Path | None:
    for directory in (start, *start.parents):
        pyproject = directory / "pyproject.toml"
        if pyproject.exists():
            return pyproject
    return None


def _parse_outputs(stdout: str, formats: tuple[str, ...] = FORMATS) -> dict[str, object]:
    chunks = [line for line in stdout.splitlines() if line.strip()]
    if len(chunks) != len(formats):
        raise ValueError(f"expected {len(formats)} compiler outputs, received {len(chunks)}")
    artifacts: dict[str, object] = {}
    for name, raw in zip(formats, chunks, strict=True):
        if name == "bytecode":
            if re.fullmatch(r"0x(?:[0-9a-fA-F]{2})+", raw) is None:
                raise ValueError("compiler did not produce valid deployment bytecode")
            artifacts[name] = raw
        else:
            artifacts[name] = json.loads(raw)
    return artifacts
