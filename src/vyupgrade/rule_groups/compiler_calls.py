"""Plan external call edits from the source compiler's per-use evidence."""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
import re
from dataclasses import dataclass, field
from tokenize import NAME, OP, TokenInfo
from typing import Any

from ..analysis import SourceFacts, parse_source_facts
from ..ast_facts import CompilerSource, SourceSpan, iter_nodes, node_span
from ..models import Fix
from ..rule_registry import RuleContext
from ..source import (
    TextEdit,
    apply_edits,
    code_identifiers,
    line_offsets,
    logical_statement_tokens,
    lone_cr_as_lf,
)
from .legacy_interfaces import IMPORT_RENAMES


@dataclass
class _Tokens:
    source: str
    lines: list[int] = field(init=False)
    functions: dict[str, list[list[TokenInfo]]] = field(default_factory=dict)
    imports: list[tuple[str, ...]] = field(default_factory=list)

    def __post_init__(self) -> None:
        text = lone_cr_as_lf(self.source)
        self.lines = line_offsets(text)
        function = None
        for statement in logical_statement_tokens(text):
            first = statement[0]
            if first.start[1] == 0:
                function = None
                if first.string == "def" and len(statement) > 1:
                    name = statement[1].string
                    if name in self.functions:
                        self.functions[name] = []
                    else:
                        function = []
                        self.functions[name] = function
                elif first.string in {"from", "import"}:
                    self.imports.append(tuple(t.string for t in statement))
            if function is not None:
                function.append(statement)

    def offset(self, position: tuple[int, int]) -> int:
        row, column = position
        return self.lines[row - 1] + column


@dataclass(frozen=True)
class _FunctionOffsets:
    starts: dict[int, int] = field(default_factory=dict)
    ends: dict[int, int] = field(default_factory=dict)
    divisions: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class _Alignment:
    original: _Tokens
    current: _Tokens
    before: SourceFacts
    after: SourceFacts
    aliases: dict[str, str]
    original_names: set[int]
    changed_bindings: set[str]
    statements: set[tuple[str, str]]
    integer_division: bool

    @classmethod
    def from_context(
        cls,
        context: RuleContext,
        source: CompilerSource,
        module: dict,
        source_id: int,
        *,
        allow_integer_division: bool = False,
    ) -> _Alignment | None:
        original, current = _Tokens(source.original), _Tokens(context.source)
        if not _same_import_bindings(original, current, context.prior_fixes):
            return None
        before = parse_source_facts(original.source)
        aliases = dict(_identifier_renames(context, module["body"], before))
        original_names = {
            span.start
            for node in iter_nodes(module, "Name")
            if isinstance(node.get("id"), str)
            and node["id"] in aliases
            and (span := source.span(node, source_id=source_id))
        }
        statements = {
            (fix.before.strip(), fix.after.strip())
            for fix in context.prior_fixes
            if fix.rule in {"VY070", "VY112"}
        }
        integer_division = allow_integer_division and any(
            fix.rule == "VY050" for fix in context.prior_fixes
        )
        return cls(
            original,
            current,
            before,
            context.facts,
            aliases,
            original_names,
            _changed_bindings(before, context.facts, aliases),
            statements,
            integer_division,
        )

    def _matches(self, old: TokenInfo, new: TokenInfo, renames: set[tuple[str, str]]) -> bool:
        if old.string == new.string:
            return True
        if old.type == new.type == NAME:
            return (
                self.original.offset(old.start) in self.original_names
                and (old.string, new.string) in renames
            )
        return (
            self.integer_division
            and old.type == new.type == OP
            and (old.string, new.string) == ("/", "//")
        )

    def function_offsets(self, name: str) -> _FunctionOffsets | None:
        old = self.original.functions.get(name)
        new = self.current.functions.get(name)
        if not old or not new or len(old) != len(new):
            return None
        local = self.before.function_vars.get(old[0][0].start[0], {})
        renames = {(a, b) for a, b in self.aliases.items() if a not in local and b not in local}
        offsets = _FunctionOffsets()
        for left, right in zip(old, new, strict=True):
            if left[0].line[: left[0].start[1]] != right[0].line[: right[0].start[1]]:
                return None
            if any(token.type == NAME and token.string in self.changed_bindings for token in left):
                return None
            if len(left) == len(right) and all(
                self._matches(a, b, renames) for a, b in zip(left, right, strict=True)
            ):
                for a, b in zip(left, right, strict=True):
                    start = self.original.offset(a.start)
                    offsets.starts[start] = self.current.offset(b.start)
                    offsets.ends[self.original.offset(a.end)] = self.current.offset(b.end)
                    if a.type == b.type == OP and (a.string, b.string) == ("/", "//"):
                        offsets.divisions.append(start)
                continue
            # Replaced statements have no call-site provenance.
            before = self.original.source[
                self.original.offset(left[0].start) : self.original.offset(left[-1].end)
            ]
            after = self.current.source[
                self.current.offset(right[0].start) : self.current.offset(right[-1].end)
            ]
            if (before, after) not in self.statements:
                return None
        return offsets

    def preserves_call(self, span: SourceSpan, start: int, end: int, divisions: list[int]) -> bool:
        original_call = self.original.source[span.start : span.end]
        rewritten_call = apply_edits(original_call, [
            TextEdit(offset - span.start, offset - span.start + 1, "//")
            for offset in divisions
            if span.start <= offset < span.end
        ])
        if rewritten_call != self.current.source[start:end]:
            return False
        before = self.before.vars_at_line(bisect_right(self.original.lines, span.start))
        after = self.after.vars_at_line(bisect_right(self.current.lines, start))
        return all(before.get(name) == after.get(name) for name in code_identifiers(original_call))


@dataclass(frozen=True)
class _Site:
    src: str
    method: str
    interface: str | None = None
    mode: str | None = None
    returns: str | None = None


def _sites(rows: object, *, members: bool = False) -> dict[int, _Site] | None:
    if not isinstance(rows, list):
        return None
    sites = {}
    for row in rows:
        if not isinstance(row, dict):
            return None
        node_id, method = row.get("node_id"), row.get("method")
        if (
            type(node_id) is not int
            or node_id < 0
            or node_id in sites
            or node_span(row) is None
            or not isinstance(method, str)
            or not method.isidentifier()
        ):
            return None
        if members:
            if method not in {"append", "pop"}:
                return None
            sites[node_id] = _Site(row["src"], method)
        else:
            interface, mode, returns = (
                row.get("interface"),
                row.get("mutability"),
                row.get("return_type"),
            )
            if (
                not isinstance(interface, str)
                or not interface.isidentifier()
                or mode not in ("view", "pure", "nonpayable", "payable")
                or (
                    returns is not None
                    and (
                        not isinstance(returns, str) or not re.fullmatch(r"[\w.,()\[\] ]+", returns)
                    )
                )
            ):
                return None
            sites[node_id] = _Site(row["src"], method, interface, mode, returns)
    return sites


@dataclass(frozen=True)
class _Program:
    source: CompilerSource
    source_id: int
    current: _Tokens
    external: dict[int, _Site]
    members: dict[int, _Site]
    local_interfaces: set[str]
    aliases: dict[str, str]


@dataclass(frozen=True)
class AlignedCallArgument:
    call_start: int
    argument: SourceSpan


def aligned_call_arguments(
    context: RuleContext,
    original: CompilerSource,
    module: dict,
    source_id: int,
    arguments: dict[SourceSpan, SourceSpan],
) -> dict[SourceSpan, AlignedCallArgument]:
    """Project call and argument offsets when the call and its bindings still match."""
    alignment = _Alignment.from_context(
        context, original, module, source_id, allow_integer_division=True
    )
    if alignment is None:
        return {}
    offsets = _FunctionOffsets()
    for name in alignment.original.functions:
        aligned = alignment.function_offsets(name)
        if aligned is not None:
            offsets.starts.update(aligned.starts)
            offsets.ends.update(aligned.ends)
            offsets.divisions.extend(aligned.divisions)
    sites = {}
    for call, argument in arguments.items():
        start, end = offsets.starts.get(call.start), offsets.ends.get(call.end)
        arg_start = offsets.starts.get(argument.start)
        arg_end = offsets.ends.get(argument.end)
        if (
            start is not None and end is not None and arg_start is not None and arg_end is not None
            and start < arg_start < arg_end < end
            and alignment.preserves_call(call, start, end, offsets.divisions)
        ):
            sites[call] = AlignedCallArgument(
                start, SourceSpan(arg_start, arg_end - arg_start, argument.source_id)
            )
    return sites


def proven_call_keywords(context: RuleContext) -> tuple[str, list[Fix], set[str]] | None:
    facts = context.compiler_facts
    evidence = facts.external_calls
    module = (facts.ast or {}).get("ast")
    if (
        not isinstance(evidence, dict)
        or not isinstance(module, dict)
        or context.original_source is None
    ):
        return None
    source = CompilerSource(context.original_source)
    if not source.matches_digest(evidence.get("source_sha256sum")):
        return None
    external = _sites(evidence.get("calls"))
    members = _sites(evidence.get("member_calls", []), members=True)
    module_span = node_span(module)
    if (
        external is None
        or members is None
        or not (external or members)
        or external.keys() & members.keys()
        or module_span is None
        or not isinstance(module.get("body"), list)
        or not all(isinstance(n, dict) for n in module["body"])
    ):
        return None
    alignment = _Alignment.from_context(context, source, module, module_span.source_id)
    if alignment is None:
        return None
    module_body = module["body"]
    local_interfaces = {
        n["name"]
        for n in module_body
        if n.get("ast_type") == "InterfaceDef" and isinstance(n.get("name"), str)
    }
    program = _Program(
        source,
        module_span.source_id,
        alignment.current,
        external,
        members,
        local_interfaces,
        alignment.aliases,
    )
    taken = code_identifiers(context.source)
    edits, fixes, owned = [], [], set()
    for function in module_body:
        if function.get("ast_type") != "FunctionDef":
            continue
        name = function.get("name")
        if not isinstance(name, str) or not name.isidentifier():
            return None
        aligned = alignment.function_offsets(name)
        if aligned is None:
            continue
        next_taken = taken.copy()
        planned = _function_edits(context, function, aligned, program, next_taken)
        if planned is not None:
            local_edits, local_fixes = planned
            edits.extend(local_edits)
            fixes.extend(local_fixes)
            owned.add(name)
            taken = next_taken
    return (apply_edits(context.source, edits), fixes, owned) if owned else None


def _same_import_bindings(original: _Tokens, current: _Tokens, fixes: tuple[Fix, ...]) -> bool:
    def tokens(text: str) -> tuple[str, ...]:
        return tuple(t.string for part in logical_statement_tokens(text) for t in part)

    import_updates = {
        (tokens(f.before), tokens(f.after))
        for f in fixes
        if f.rule == "VY020" and f.before.startswith("from ")
    }
    return len(original.imports) == len(current.imports) and all(
        old == new or (old, new) in import_updates
        for old, new in zip(original.imports, current.imports, strict=True)
    )


def _identifier_renames(
    context: RuleContext, module_body: list[dict], before: SourceFacts
) -> set[tuple[str, str]]:
    source_names = code_identifiers(context.original_source)
    immutables = {
        n["target"]["id"]
        for n in module_body
        if n.get("ast_type") == "VariableDecl"
        and n.get("is_immutable")
        and isinstance(n.get("target"), dict)
        and isinstance(n["target"].get("id"), str)
    }
    builtin_imports = {
        n.get("name")
        for n in module_body
        if n.get("ast_type") == "ImportFrom"
        and n.get("module") == "vyper.interfaces"
        and not n.get("alias")
        and isinstance(n.get("name"), str)
    }
    renames = set()
    for fix in context.prior_fixes:
        a, b = fix.before, fix.after
        if a not in source_names or b in source_names:
            continue
        if fix.rule == "VY020" and a in builtin_imports and IMPORT_RENAMES.get(a) == b:
            renames.add((a, b))
        if (
            fix.rule == "VY013"
            and a in immutables
            and b.isidentifier()
            and (
                before.global_vars.get(a) == context.facts.global_vars.get(b)
                and b in context.facts.global_vars
            )
        ):
            renames.add((a, b))
    return renames


def _changed_bindings(before: SourceFacts, after: SourceFacts, aliases: dict[str, str]) -> set[str]:
    def migrated_type(typ: str) -> str:
        return re.sub(r"\b\w+\b", lambda m: aliases.get(m[0], m[0]), typ)

    changed_bindings = set()
    for old_map, new_map in (
        (before.global_vars, after.global_vars),
        (before.function_return_names, after.function_return_names),
    ):
        for symbol, typ in old_map.items():
            new_name = symbol if symbol in new_map else aliases.get(symbol, symbol)
            if migrated_type(typ) != new_map.get(new_name):
                changed_bindings.add(symbol)
    for struct, fields in before.struct_fields.items():
        updated = after.struct_fields.get(struct, {})
        for name, typ in fields.items():
            if migrated_type(typ) != updated.get(name):
                changed_bindings.add(name)
    return changed_bindings


def _function_edits(
    context: RuleContext,
    function: dict[str, Any],
    aligned: _FunctionOffsets,
    program: _Program,
    taken: set[str],
) -> tuple[list[TextEdit], list[Fix]] | None:
    source, source_id = program.source, program.source_id
    starts, ends = aligned.starts, aligned.ends
    function_span = source.span(function, source_id=source_id)
    if function_span is None or function_span.start not in starts:
        return None
    # Sort prefixes outermost-first when a receiver chain shares a start.
    prefixes: dict[int, list[tuple[int, str]]] = defaultdict(list)
    closings: list[TextEdit] = []
    fixes: list[Fix] = []
    grouped, discarded = set(), {}
    for parent in iter_nodes(function):
        base = parent.get("value")
        if (
            not isinstance(base, dict)
            or base.get("ast_type") != "Call"
            or type(base.get("node_id")) is not int
        ):
            continue
        if parent.get("ast_type") == "Expr":
            discarded[base.get("node_id")] = parent
        if parent.get("ast_type") in ("Subscript", "Attribute"):
            inner, outer = node_span(base), node_span(parent)
            if inner and outer and inner.start == outer.start:
                grouped.add(base.get("node_id"))
    consumed = False
    for call in iter_nodes(function, "Call"):
        func = call.get("func")
        if not isinstance(func, dict):
            return None
        if func.get("ast_type") == "Name":
            continue
        if func.get("ast_type") != "Attribute" or not isinstance(func.get("value"), dict):
            return None
        method = func.get("attr")
        call_id = call.get("node_id")
        if type(call_id) is not int or not isinstance(method, str) or not method.isidentifier():
            return None
        proof = program.external.get(call_id)
        if proof is None:
            receiver = func.get("value", {})
            if (
                isinstance(receiver, dict)
                and receiver.get("ast_type") == "Name"
                and receiver.get("id") == "self"
            ):
                continue
            proof = program.members.get(call_id)
            if proof is None:
                return None
        span = source.span(call, source_id=source_id)
        if (
            span is None
            or not function_span.start <= span.start < span.end <= function_span.end
            or proof.src != call.get("src")
            or proof.method != method
            or span.start not in starts
            or span.end not in ends
        ):
            return None
        consumed = True
        if proof.mode is None:
            # The producer positively identified a native dynamic-array member.
            continue
        start, end = starts[span.start], ends[span.end]
        mode = proof.mode
        interface = program.aliases.get(proof.interface, proof.interface)
        local_interface = proof.interface in program.local_interfaces
        if (
            local_interface or interface != proof.interface
        ) and context.facts.interfaces.get(interface, {}).get(method) != mode:
            return None
        keyword, code = (
            ("staticcall", "VY041") if mode in {"view", "pure"} else ("extcall", "VY040")
        )
        if not context.is_enabled(code):
            continue
        row = bisect_right(program.current.lines, start)
        before = context.source[start:end]
        after = f"{keyword} {before}"
        prefix = keyword + " "
        fixes.append(Fix(code, row, f"added {keyword} to {mode} external call", before, after))
        if call_id in grouped and context.is_enabled("VY042"):
            prefix = "(" + prefix
            closings.append(TextEdit(end, end, ")"))
            fixes.append(
                Fix(
                    "VY042",
                    row,
                    "parenthesized external call before member access",
                    after,
                    f"({after})",
                )
            )
        return_type = proof.returns
        if call_id in discarded and code == "VY041" and return_type and context.is_enabled("VY057"):
            expr = source.span(discarded[call_id], source_id=source_id)
            if expr is None or expr.start not in starts:
                return None
            if local_interface:
                # Earlier rules can change inline return bounds. Imported names can
                # collide with the built-in interface table, so use compiler evidence for them.
                current_type = context.facts.interface_returns.get(interface, {}).get(method)
                return_type = current_type or return_type
            variable = discard_assignment_name(row, taken)
            assignment = f"{variable}: {return_type} = "
            prefixes[starts[expr.start]].append((-(len(context.source) + 1), assignment))
            fixes.append(
                Fix(
                    "VY057", row, "assigned ignored external call result", after, assignment + after
                )
            )
        prefixes[start].append((-end, prefix))
    if not consumed:
        return None
    edits = [
        TextEdit(pos, pos, "".join(s for _, s in sorted(parts))) for pos, parts in prefixes.items()
    ]
    return [*closings, *edits], fixes


def discard_assignment_name(line_no: int, taken: set[str]) -> str:
    base = f"__vyupgrade_discard_{line_no}"
    candidate = base
    suffix = 2
    while candidate in taken:
        candidate = f"{base}_{suffix}"
        suffix += 1
    taken.add(candidate)
    return candidate
