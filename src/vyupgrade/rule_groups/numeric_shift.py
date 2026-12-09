"""Operator rewrites for legacy ``shift()`` calls whose amount is only known at runtime."""

from __future__ import annotations

import ast
from dataclasses import dataclass, replace
import re

from ..analysis import INT_TYPE_RE, SourceFacts, infer_expr_type, is_integer_type, normalize_type
from ..ast_facts import CompilerSource, SourceSpan, calls, node_span, root_ast
from ..rule_helpers import operator_operand
from ..rule_registry import RuleContext
from ..source import TextEdit, apply_edits, find_matching
from .compiler_calls import unchanged_call_starts
from .numeric_types import is_signed_integer_type, is_unsigned_integer_type

# Builtins without side effects. The sign-dispatching rewrite evaluates the amount
# twice, and before the shifted value, which only pure operands make unobservable.
_PURE_BUILTINS = frozenset(
    {
        "abs",
        "convert",
        "empty",
        "len",
        "max",
        "max_value",
        "min",
        "min_value",
        "unsafe_add",
        "unsafe_div",
        "unsafe_mul",
        "unsafe_sub",
    }
)
_INTEGER_LITERAL = re.compile(r"0x[0-9A-Fa-f_]+|\d[\d_]*")


def constant_shift_replacement(value: str, amount: int) -> str:
    word = amount % 2**256
    signed_amount = word - 2**256 if word >= 2**255 else word
    operator = "<<" if signed_amount >= 0 else ">>"
    return f"({operator_operand(value)} {operator} {abs(signed_amount)})"


def runtime_shift_replacement(
    value: str, amount: str, vars_for_line: dict[str, str], facts: SourceFacts,
    constant_values: dict[str, int] | None = None,
    *, compiler_types: ShiftTypes | None = None,
) -> str | None:
    """Return ``<<``/``>>`` source equal to ``shift(value, amount)``, or None.

    Legacy ``shift`` compiles to ``if slt(amount, 0) then gshr(0 - amount, value)
    else shl(amount, value)``: bit 255 of the amount word picks the direction and
    the right-shift distance is that word's two's-complement negation. The rewrite
    mirrors both, so ``min_value(int256)`` still shifts right by ``2**255`` where
    ``-amount`` would revert, and a ``uint256`` amount of at least ``2**255`` still
    shifts right.
    """
    if not (_pure(value) and _pure(amount)):
        return None
    amount_type = integer_expression_type(amount, vars_for_line, facts, constant_values)
    if compiler_types is not None:
        amount_type = amount_type or compiler_types.amount
    amount = _inline_integer_constants(amount, constant_values or {})
    shifted, distance = operator_operand(value), operator_operand(amount)
    if compiler_types is not None:
        shifted = f"({shifted} + empty({compiler_types.value}))"
    if is_signed_integer_type(amount_type):
        magnitude = f"unsafe_sub(0, convert(convert({amount}, bytes32), uint256))"
        return (
            f"(({shifted} >> {magnitude}) if {distance} < 0 "
            f"else ({shifted} << convert({amount}, uint256)))"
        )
    if amount_type == "uint256":
        return (
            f"(({shifted} >> unsafe_sub(0, {amount})) if {distance} >= 2**255 "
            f"else ({shifted} << {distance}))"
        )
    if is_unsigned_integer_type(amount_type):
        return f"({shifted} << {distance})"
    return None


@dataclass(frozen=True)
class ShiftTypes:
    amount: str
    value: str


@dataclass(frozen=True)
class _AmountSite:
    span: SourceSpan
    types: ShiftTypes


@dataclass
class ShiftAmountTypes:
    _sites: dict[int, _AmountSite]

    def at(self, call_start: int) -> ShiftTypes | None:
        site = self._sites.get(call_start)
        return site.types if site is not None else None

    def apply_edits(self, edits: list[TextEdit]) -> None:
        sites = {}
        for call_start, site in self._sites.items():
            call_offset = amount_offset = 0
            for edit in edits:
                if (
                    edit.start <= call_start < edit.end
                    or (edit.start < site.span.end and site.span.start < edit.end)
                ):
                    break
                delta = len(edit.replacement) - (edit.end - edit.start)
                if edit.end <= call_start:
                    call_offset += delta
                if edit.end <= site.span.start:
                    amount_offset += delta
            else:
                sites[call_start + call_offset] = replace(
                    site, span=replace(site.span, start=site.span.start + amount_offset),
                )
        self._sites = sites


def compiler_shift_amount_types(context: RuleContext) -> ShiftAmountTypes:
    facts = context.compiler_facts
    evidence = facts.external_calls or {}
    types = evidence.get("shift_amounts")
    if (
        not isinstance(types, dict)
        or not types
        or facts.ast is None
        or context.original_source is None
    ):
        return ShiftAmountTypes({})
    original = CompilerSource(context.original_source)
    module = root_ast(facts.ast)
    module_span = node_span(module)
    if module_span is None or not original.matches_digest(evidence.get("source_sha256sum")):
        return ShiftAmountTypes({})
    spans: dict[SourceSpan, _AmountSite] = {}
    for call in calls(facts.ast, "shift"):
        span = original.span(call.node, source_id=module_span.source_id)
        if span is None or len(call.args) != 2 or call.node["src"] not in types:
            continue
        row = types[call.node["src"]]
        if not isinstance(row, dict):
            continue
        amount_type, value_type = row.get("amount"), row.get("value")
        if (
            not isinstance(amount_type, str)
            or INT_TYPE_RE.fullmatch(amount_type) is None
            or value_type not in ("int256", "uint256")
        ):
            continue
        amount = original.span(call.args[1], source_id=module_span.source_id)
        if (
            amount is not None
            and span.start < amount.start < amount.end < span.end
        ):
            spans[span] = _AmountSite(amount, ShiftTypes(amount_type, value_type))
    starts = unchanged_call_starts(context, original, module, module_span.source_id, list(spans))
    sites = {}
    for call, site in spans.items():
        start = starts.get(call.start)
        if start is not None:
            amount_start = site.span.start + (start - call.start)
            sites[start] = replace(site, span=replace(site.span, start=amount_start))
    return ShiftAmountTypes(sites)


def _inline_integer_constants(expr: str, constants: dict[str, int]) -> str:
    """Preserve legacy constant coercion without removing checked casts or arithmetic."""
    lines = expr.splitlines(keepends=True)
    edits: list[TextEdit] = []
    # _pure already parsed this expression. AST names exclude attributes and text
    # inside literals; Python's column offsets count UTF-8 bytes, not characters.
    for node in ast.walk(ast.parse(expr, mode="eval")):
        if not isinstance(node, ast.Name) or node.id not in constants:
            continue
        prefix = lines[node.lineno - 1].encode("utf-8")[:node.col_offset].decode("utf-8")
        start = sum(map(len, lines[:node.lineno - 1])) + len(prefix)
        value = constants[node.id]
        replacement = f"({value})" if value < 0 else str(value)
        edits.append(TextEdit(start, start + len(node.id), replacement))
    return apply_edits(expr, edits)


def integer_expression_type(
    expr: str, vars_for_line: dict[str, str], facts: SourceFacts,
    constant_values: dict[str, int] | None = None,
) -> str | None:
    """Return the integer type of ``expr``, or None when source text does not determine it.

    Vyper requires both operands of ``+ - * / %`` to share one type (untyped
    literals adapt), so arithmetic has the type its typed operands agree on.
    """
    expr = _strip_parens(expr.strip())
    inferred = infer_expr_type(expr, vars_for_line, facts)
    if is_integer_type(inferred):
        return normalize_type(inferred)
    operands = _arithmetic_operands(expr)
    if operands == [expr]:
        return None
    operand_types = {
        integer_expression_type(operand, vars_for_line, facts, constant_values)
        for operand in operands
        if not _INTEGER_LITERAL.fullmatch(operand)
        and operand not in (constant_values or {})
    }
    return operand_types.pop() if len(operand_types) == 1 else None


def _pure(expr: str) -> bool:
    """True when ``expr`` can be copied as text and evaluated repeatedly, in any order."""
    if "#" in expr:
        return False
    try:
        expression = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError):
        return False
    for node in ast.walk(expression):
        if isinstance(node, ast.Call) and (
            not isinstance(node.func, ast.Name) or node.func.id not in _PURE_BUILTINS
        ):
            return False
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "msg"
            and node.attr == "gas"
        ):
            return False
    return True


def _arithmetic_operands(expr: str) -> list[str]:
    """Split ``expr`` at top-level ``+ - * / %``; unary and doubled operators add no operand."""
    operands: list[str] = []
    depth = 0
    start = 0
    for index, char in enumerate(expr):
        if char in "([":
            depth += 1
        elif char in ")]":
            depth -= 1
        elif depth == 0 and char in "+-*/%":
            operands.append(expr[start:index].strip())
            start = index + 1
    operands.append(expr[start:].strip())
    return [operand for operand in operands if operand]


def _strip_parens(expr: str) -> str:
    while expr.startswith("(") and find_matching(expr, 0) == len(expr) - 1:
        expr = expr[1:-1].strip()
    return expr
