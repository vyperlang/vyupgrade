from __future__ import annotations

import re

from ..analysis import infer_expr_type, is_integer_type
from ..models import Diagnostic, Fix
from ..rule_helpers import block_uses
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
        current, new_fixes = _rename_difficulty(current)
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
    members: list[str] = []
    if compiler is not None and compiler < _BYTES32_PREVRANDAO:
        members.append("prevrandao")
    # block.difficulty is a uint256 in every version, until VY220 renames it.
    if rule_context.is_enabled("VY220"):
        members.append("difficulty")
    fixes: list[Fix] = []
    edits: list[TextEdit] = []
    for member in members:
        # VY051 removes these casts, and the other casts to bytes32 need a uint256.
        plain_bytes32_casts = {
            match.start("use")
            for match in re.finditer(
                rf"\bconvert\s*\(\s*(?P<use>block\.{member})\s*,\s*bytes32\s*\)", source
            )
        }
        for use in block_uses(source, member):
            if use.is_cast_to_uint256 or use.start in plain_bytes32_casts:
                continue
            before = source[use.start : use.end]
            # `return(block.prevrandao)` has no space to keep `convert` apart.
            gap = " " if re.match(r"\w", source[use.start - 1 : use.start]) else ""
            edits.append(TextEdit(use.start, use.start, f"{gap}convert("))
            edits.append(TextEdit(use.end, use.end, ", uint256)"))
            fixes.append(
                Fix(
                    "VY135",
                    line_number(source, use.start),
                    f"converted block.{member} to uint256, its type before 0.4.0",
                    before,
                    f"convert({before}, uint256)",
                )
            )
    return apply_edits(source, edits), fixes


def _rename_difficulty(source: str) -> tuple[str, list[Fix]]:
    fixes: list[Fix] = []
    edits: list[TextEdit] = []
    for use in block_uses(source, "difficulty"):
        edits.append(
            TextEdit(use.member_start, use.member_start + len("difficulty"), "prevrandao")
        )
        fixes.append(
            Fix(
                "VY220",
                line_number(source, use.start),
                "renamed block.difficulty to block.prevrandao",
                "block.difficulty",
                "block.prevrandao",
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
