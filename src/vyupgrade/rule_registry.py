from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Literal

from .analysis import SourceFacts, parse_source_facts
from .models import CompilerFacts, Config, Diagnostic, Fix
from .source import TextEdit, code_mask, line_offsets
from .versions import MigrationContext, VyperVersion


Activation = Literal["crossing", "target_floor", "target_update"]


@dataclass(frozen=True)
class RuleChange:
    introduced: VyperVersion
    activation: Activation = "crossing"


CodeChange = tuple[str, RuleChange]
RuleRunner = Callable[["RuleContext"], tuple[str, list[Fix], list[Diagnostic]]]


@dataclass(frozen=True)
class RuleEdits:
    edits: list[TextEdit] = field(default_factory=list)
    fixes: list[Fix] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)


def is_enabled(
    rule: str,
    config: Config,
    context: MigrationContext,
    changes: Mapping[str, RuleChange],
) -> bool:
    if config.select and rule not in config.select:
        return False
    if rule in config.ignore:
        return False
    change = changes.get(rule)
    if change is None:
        return True
    if change.activation in {"target_floor", "target_update"}:
        return context.target_at_least(change.introduced)
    return context.crosses(change.introduced)


@dataclass(frozen=True)
class RuleContext:
    source: str
    config: Config
    migration: MigrationContext
    path: Path | None
    rule_changes: Mapping[str, RuleChange]
    original_source: str | None = None
    compiler_facts: CompilerFacts = field(default_factory=CompilerFacts)
    prior_fixes: tuple[Fix, ...] = ()

    @cached_property
    def code_mask(self) -> list[bool]:
        return code_mask(self.source)

    @cached_property
    def facts(self) -> SourceFacts:
        return parse_source_facts(self.source)

    @cached_property
    def line_offsets(self) -> list[int]:
        return line_offsets(self.source)

    def with_source(self, source: str, fixes: tuple[Fix, ...] = ()) -> RuleContext:
        if source == self.source and not fixes:
            return self
        return replace(self, source=source, prior_fixes=self.prior_fixes + fixes)

    def is_enabled(self, rule: str) -> bool:
        return is_enabled(rule, self.config, self.migration, self.rule_changes)

    def any_enabled(self, rules: set[str]) -> bool:
        return any(self.is_enabled(rule) for rule in rules)


@dataclass(frozen=True)
class Rule:
    name: str
    runner: RuleRunner | None = None
    changes: tuple[CodeChange, ...] = ()

    def bind(self) -> RuleRunner | None:
        runner = self.runner
        if runner is None:
            return None

        def gated_runner(context: RuleContext) -> tuple[str, list[Fix], list[Diagnostic]]:
            if not self.is_enabled(context):
                return context.source, [], []
            return runner(context)

        return gated_runner

    def is_enabled(self, context: RuleContext) -> bool:
        if not self.changes:
            return True
        return any(context.is_enabled(code) for code, _change in self.changes)


def crossing(code: str, version: str | tuple[int, int, int]) -> CodeChange:
    return _change(code, version)


def target_floor(code: str, version: str | tuple[int, int, int]) -> CodeChange:
    return _change(code, version, "target_floor")


def target_update(code: str, version: str | tuple[int, int, int]) -> CodeChange:
    return _change(code, version, "target_update")


def rule_changes(rules: tuple[Rule, ...]) -> dict[str, RuleChange]:
    changes: dict[str, RuleChange] = {}
    for rule in rules:
        for code, change in rule.changes:
            if code in changes and changes[code] != change:
                raise ValueError(f"duplicate rule descriptor for {code}")
            changes[code] = change
    return changes


def _change(
    code: str,
    version: str | tuple[int, int, int],
    activation: Activation = "crossing",
) -> CodeChange:
    raw_version = ".".join(str(part) for part in version) if isinstance(version, tuple) else version
    return code, RuleChange(VyperVersion(raw_version), activation)
