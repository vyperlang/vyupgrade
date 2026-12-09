"""Operator rewrites for legacy ``shift()`` calls whose amount is only known at runtime."""

from __future__ import annotations

import ast
from dataclasses import dataclass, replace

from ..analysis import INT_TYPE_RE, SourceFacts, infer_expr_type, is_integer_type, normalize_type
from ..ast_facts import CompilerSource, SourceSpan, calls, node_span, root_ast
from ..rule_helpers import operator_operand
from ..rule_registry import RuleContext
from ..source import TextEdit, apply_edits, line_offsets
from .compiler_calls import aligned_call_arguments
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
    if compiler_types is not None and compiler_types.folded_value is not None and "#" not in value:
        value = str(compiler_types.folded_value)
    value_expr, amount_expr = _pure_expression(value), _pure_expression(amount)
    if value_expr is None or amount_expr is None:
        return None
    constants = constant_values or {}
    if compiler_types is None:
        if (
            any(isinstance(node, ast.Name) and node.id in constants for node in ast.walk(value_expr))
            or not _constants_in_shift_arithmetic(amount_expr, constants)
        ):
            return None
        try:
            value_type = _integer_expression_type(value_expr, vars_for_line, facts, constants)
            if value_type not in ("int256", "uint256"):
                return None
            amount_type = _integer_expression_type(
                amount_expr, vars_for_line, facts, constants, arithmetic_only=True,
            )
        except RecursionError:
            return None
    else:
        if compiler_types.constants is None:
            return None
        constants = compiler_types.constants
        amount_type = compiler_types.amount
        value = _inline_integer_constants(value, value_expr, constants)
    amount = _inline_integer_constants(amount, amount_expr, constants)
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
    folded_value: int | None
    constants: dict[str, int] | None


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
                if edit.start < site.span.end and call_start < edit.end:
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
        folded_value, constants = row.get("folded_value"), row.get("constants")
        if (
            not isinstance(amount_type, str)
            or INT_TYPE_RE.fullmatch(amount_type) is None
            or value_type not in ("int256", "uint256")
            or (folded_value is not None and type(folded_value) is not int)
            or (
                constants is not None and (
                    not isinstance(constants, dict)
                    or not all(isinstance(name, str) and type(value) is int for name, value in constants.items())
                )
            )
        ):
            continue
        amount = original.span(call.args[1], source_id=module_span.source_id)
        if (
            amount is not None
            and span.start < amount.start < amount.end < span.end
        ):
            spans[span] = _AmountSite(amount, ShiftTypes(amount_type, value_type, folded_value, constants))
    aligned = aligned_call_arguments(
        context, original, module, module_span.source_id,
        {call: site.span for call, site in spans.items()},
    )
    return ShiftAmountTypes({
        site.call_start: replace(spans[call], span=site.argument)
        for call, site in aligned.items()
    })


def _inline_integer_constants(expr: str, tree: ast.expr, constants: dict[str, int]) -> str:
    """Preserve legacy constant coercion without removing checked casts or arithmetic."""
    offsets = [*line_offsets(expr), len(expr)]
    edits: list[TextEdit] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Name) or node.id not in constants:
            continue
        line_start = offsets[node.lineno - 1]
        line = expr[line_start : offsets[node.lineno]].encode("utf-8")
        start = line_start + len(line[:node.col_offset].decode("utf-8"))
        end = line_start + len(line[:node.end_col_offset].decode("utf-8"))
        value = constants[node.id]
        replacement = f"({value})" if value < 0 else str(value)
        edits.append(TextEdit(start, end, replacement))
    return apply_edits(expr, edits)


def _constants_in_shift_arithmetic(
    expr: ast.expr, constants: dict[str, int],
) -> bool:
    arithmetic = [expr]
    allowed = set()
    for node in arithmetic:
        if isinstance(node, ast.Name):
            allowed.add(node)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (
            ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
        )):
            arithmetic.extend((node.left, node.right))
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            arithmetic.append(node.operand)
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "convert" and node.args and isinstance(node.args[0], ast.Name)
        ):
            allowed.add(node.args[0])
    return all(
        node in allowed for node in ast.walk(expr)
        if isinstance(node, ast.Name) and node.id in constants
    )


def _integer_expression_type(
    expr: ast.expr, vars_for_line: dict[str, str], facts: SourceFacts, constants: dict[str, int],
    *, arithmetic_only: bool = False,
) -> str | None:
    if isinstance(expr, ast.Constant) or (isinstance(expr, ast.Name) and expr.id in constants):
        return None
    if (
        isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
        and expr.func.id not in {"convert", "empty", "min", "max"}
    ):
        return None
    if isinstance(expr, ast.UnaryOp):
        if not (
            isinstance(expr.op, (ast.UAdd, ast.USub))
            or (not arithmetic_only and isinstance(expr.op, ast.Invert))
        ):
            return None
        return _integer_expression_type(
            expr.operand, vars_for_line, facts, constants, arithmetic_only=arithmetic_only,
        )
    if isinstance(expr, ast.IfExp):
        if arithmetic_only:
            return None
        operands = (expr.body, expr.orelse)
    elif (
        isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name)
        and expr.func.id in {"min", "max"}
    ):
        if arithmetic_only:
            return None
        operands = expr.args
    elif isinstance(expr, ast.BinOp):
        if not arithmetic_only and isinstance(expr.op, (ast.LShift, ast.RShift)):
            return _integer_expression_type(expr.left, vars_for_line, facts, constants)
        if not (
            isinstance(expr.op, (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod))
            or (not arithmetic_only and isinstance(expr.op, (ast.BitAnd, ast.BitOr, ast.BitXor)))
        ):
            return None
        operands = (expr.left, expr.right)
    else:
        inferred = infer_expr_type(ast.unparse(expr), vars_for_line, facts)
        return normalize_type(inferred) if is_integer_type(inferred) else None
    operand_types = set()
    for operand in operands:
        if isinstance(operand, ast.UnaryOp) and isinstance(operand.op, (ast.UAdd, ast.USub)):
            literal = operand.operand
        else:
            literal = operand
        if (
            (isinstance(literal, ast.Constant) and type(literal.value) is int)
            or (isinstance(literal, ast.Name) and literal.id in constants)
        ):
            continue
        typ = _integer_expression_type(
            operand, vars_for_line, facts, constants, arithmetic_only=arithmetic_only,
        )
        if typ is None:
            return None
        operand_types.add(typ)
    return operand_types.pop() if len(operand_types) == 1 else None


def _pure_expression(expr: str) -> ast.expr | None:
    if "#" in expr:
        return None
    try:
        expression = ast.parse(expr, mode="eval")
    except (SyntaxError, ValueError, RecursionError):
        return None
    for node in ast.walk(expression):
        if isinstance(node, ast.Call) and (
            not isinstance(node.func, ast.Name) or node.func.id not in _PURE_BUILTINS
        ):
            return None
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "msg"
            and node.attr == "gas"
        ):
            return None
    return expression.body
