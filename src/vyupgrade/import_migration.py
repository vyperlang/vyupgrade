from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePath

from packaging.version import Version

from .compiler import CompileResult, ImportClosure, observe_source_imports
from .compiler_runner import ImportBinding
from .models import Config, SiblingImportBindings
from .source import plain_imports
from .versions import known_versions_satisfying, parse_version


_LEGACY_IMPORT_VERSION = Version("0.4.0")
_SOURCE_SUFFIXES = (".vy", ".vyi")


@dataclass(frozen=True)
class ImportConsumer:
    path: Path
    spec: str | None
    validation: CompileResult

    @property
    def legacy_fallback(self) -> bool:
        return (
            self.validation.compiler_authority not in {"project-lock", "project-manifest", "explicit-executable"}
            and _LEGACY_IMPORT_VERSION in known_versions_satisfying(self.spec)
        )


@dataclass(frozen=True)
class _ConsumerVote:
    sources: frozenset[Path]
    bindings: dict[Path, set[ImportBinding]]


def plan_sibling_imports(
    snapshot: ImportClosure,
    config: Config,
    consumers: Iterable[ImportConsumer],
    planned_paths: Iterable[Path],
) -> dict[Path, SiblingImportBindings]:
    consumers = tuple(consumers)
    if config.source_vyper or not any(
        consumer.validation.resolved_compiler == str(_LEGACY_IMPORT_VERSION) or consumer.legacy_fallback
        for consumer in consumers
    ):
        return {}
    possible = _local_import_candidates(snapshot, planned_paths)
    if not possible:
        return {}

    candidates: dict[Path, set[ImportBinding]] = {}
    votes: list[_ConsumerVote] = []
    for consumer in consumers:
        version = parse_version(consumer.validation.resolved_compiler)
        observation = (
            observe_source_imports(
                consumer.path, config, snapshot, str(version),
                legacy_fallback=version != _LEGACY_IMPORT_VERSION and consumer.legacy_fallback,
            )
            if version is not None and version >= _LEGACY_IMPORT_VERSION
            else None
        )
        if observation is None:
            sources = (
                snapshot.legacy_import_sources(consumer.path, consumer.validation.command)
                if version is not None and version.release < (0, 4)
                else snapshot.staged_sources(consumer.path)
            )
            votes.append(_ConsumerVote(sources, {}))
            continue
        bindings: dict[Path, set[ImportBinding]] = {}
        for binding in observation.bindings:
            importer = Path(binding.importer)
            target = Path(binding.target)
            local = possible.get(importer, {}).get(binding.name, ())
            if target not in local or PurePath(binding.request) != target.relative_to(importer.parent):
                continue
            bindings.setdefault(importer, set()).add(binding)
            if observation.compiler_version == str(_LEGACY_IMPORT_VERSION):
                candidates.setdefault(importer, set()).add(binding)
        votes.append(_ConsumerVote(observation.sources, bindings))

    agreed = {path: bindings.copy() for path, bindings in candidates.items()}
    for vote in votes:
        for importer in agreed.keys() & vote.sources:
            agreed[importer].intersection_update(vote.bindings.get(importer, ()))
    return {
        path: SiblingImportBindings(
            frozenset(binding.name for binding in agreed[path]),
            frozenset(binding.name for binding in bindings - agreed[path]),
        )
        for path, bindings in candidates.items()
    }


def _local_import_candidates(
    snapshot: ImportClosure, paths: Iterable[Path]
) -> dict[Path, dict[str, set[Path]]]:
    possible: dict[Path, dict[str, set[Path]]] = {}
    for importer in paths:
        path = snapshot.captured_path(importer)
        if path is None:
            continue
        source = snapshot.contents[path].decode("utf-8")
        for statement in plain_imports(source):
            name = statement.module
            stem = path.parent.joinpath(*name.split("."))
            local = {stem.with_suffix(suffix) for suffix in _SOURCE_SUFFIXES} & snapshot.contents.keys()
            if local:
                possible.setdefault(path, {})[name] = local
    return possible
