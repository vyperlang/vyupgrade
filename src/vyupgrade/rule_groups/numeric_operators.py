from __future__ import annotations

import re

from ..analysis import infer_expr_type, is_integer_type
from ..models import Diagnostic, Fix
from ..rule_helpers import replace_identifier_expr as _replace_identifier_expr, unconverted_uses
from ..rule_registry import Rule, RuleContext, crossing
from ..source import TextEdit, apply_edits, code_mask, line_number, span_is_code
from ..versions import VyperVersion


_BYTES32_PREVRANDAO = VyperVersion("0.4.0b6")


def _pre_04_expression_rewrites(
    rule_context: RuleContext,
) -> tuple[str, list[Fix], list[Diagnostic]]:
    source = rule_context.source
    current = source
    fixes: list[Fix] = []
    diagnostics: list[Diagnostic] = []
    if rule_context.is_enabled("VY135"):
        current, new_fixes = _convert_prevrandao(rule_context)
        fixes.extend(new_fixes)
    if rule_context.is_enabled("VY220"):
        current, new_fixes = _replace_identifier_expr(
            current,
            "block.difficulty",
            "block.prevrandao",
            "VY220",
            "renamed block.difficulty to block.prevrandao",
        )
        fixes.extend(new_fixes)
    if rule_context.is_enabled("VY230"):
        current, new_fixes = _remove_unary_plus(current)
        fixes.extend(new_fixes)
    if rule_context.any_enabled({"VY231", "VYD013"}):
        current_context = rule_context.with_source(current)
        current, new_fixes, new_diagnostics = _replace_numeric_not(current_context)
        fixes.extend(new_fixes)
        diagnostics.extend(new_diagnostics)
    return current, fixes, diagnostics


def _convert_prevrandao(rule_context: RuleContext) -> tuple[str, list[Fix]]:
    source = rule_context.source
    compiler = rule_context.compiler_facts.compiler_version
    names: list[str] = []
    if compiler is not None and compiler < _BYTES32_PREVRANDAO:
        names.append("block.prevrandao")
    # block.difficulty is a uint256 in every version, until VY220 renames it.
    if rule_context.is_enabled("VY220"):
        names.append("block.difficulty")
    fixes: list[Fix] = []
    edits: list[TextEdit] = []
    for name in names:
        for match in unconverted_uses(source, rule_context.code_mask, name):
            converted = f"convert({name}, uint256)"
            edits.append(TextEdit(match.start(), match.end(), converted))
            fixes.append(
                Fix(
                    "VY135",
                    line_number(source, match.start()),
                    f"converted {name} to uint256; block.prevrandao is a bytes32 since 0.4.0",
                    name,
                    converted,
                )
            )
    return apply_edits(source, edits), fixes


def _remove_unary_plus(source: str) -> tuple[str, list[Fix]]:
    fixes: list[Fix] = []
    edits: list[TextEdit] = []
    mask = code_mask(source)
    pattern = re.compile(
        r"(?P<prefix>(?:^|[=(,\[\{+\-*/%]|[+\-*/%]?=)\s*)\+\s*(?P<expr>[A-Za-z_][A-Za-z0-9_.]*)",
        re.MULTILINE,
    )
    for match in pattern.finditer(source):
        start = match.start("expr") - 1
        if not span_is_code(mask, start, match.end("expr")):
            continue
        edit_start = match.start("prefix") + len(match.group("prefix"))
        if _line_leading_binary_plus(source, edit_start):
            continue
        edit_end = match.start("expr")
        edits.append(TextEdit(edit_start, edit_end, ""))
        fixes.append(Fix("VY230", line_number(source, start), "removed disabled unary plus", "+", ""))
    return apply_edits(source, edits), fixes


def _line_leading_binary_plus(source: str, plus_index: int) -> bool:
    line_start = source.rfind("\n", 0, plus_index) + 1
    if source[line_start:plus_index].strip():
        return False
    previous_end = line_start - 1
    while previous_end > 0:
        previous_start = source.rfind("\n", 0, previous_end - 1) + 1
        previous = source[previous_start:previous_end].strip()
        if previous:
            previous = previous.rstrip("\\").rstrip()
            return not previous.endswith(("(", "[", "{", "=", "+", "-", "*", "/", "%", ","))
        previous_end = previous_start - 1
    return False


def _replace_numeric_not(
    rule_context: RuleContext,
) -> tuple[str, list[Fix], list[Diagnostic]]:
    source = rule_context.source
    facts = rule_context.facts
    fixes: list[Fix] = []
    diagnostics: list[Diagnostic] = []
    edits: list[TextEdit] = []
    mask = rule_context.code_mask
    pattern = re.compile(r"\bnot\s+((?:self\.)?[A-Za-z_][A-Za-z0-9_]*)")
    for match in pattern.finditer(source):
        if not span_is_code(mask, match.start(), match.end()):
            continue
        line = line_number(source, match.start())
        vars_for_line = facts.vars_at_line(line)
        expr = match.group(1)
        expr_type = facts.storage_vars.get(expr[5:]) if expr.startswith("self.") else None
        expr_type = expr_type or infer_expr_type(expr, vars_for_line)
        if expr_type is None:
            if rule_context.is_enabled("VYD013"):
                diagnostics.append(
                    Diagnostic(
                        "VYD013", line, f"cannot infer whether 'not {expr}' is numeric or boolean"
                    )
                )
            continue
        if not is_integer_type(expr_type):
            continue
        replacement = f"{expr} == 0"
        if not rule_context.is_enabled("VY231"):
            continue
        edits.append(TextEdit(match.start(), match.end(), replacement))
        fixes.append(
            Fix(
                "VY231",
                line,
                "changed numeric boolean negation to equality check",
                match.group(0),
                replacement,
            )
        )
    return apply_edits(source, edits), fixes, diagnostics


RULES = (
    Rule(
        "pre_04_expression_rewrites",
        runner=_pre_04_expression_rewrites,
        changes=(
            crossing("VY135", (0, 4, 0)),
            crossing("VY220", (0, 3, 7)),
            crossing("VY230", (0, 3, 8)),
            crossing("VY231", (0, 3, 8)),
            crossing("VYD013", (0, 3, 8)),
        ),
    ),
)
