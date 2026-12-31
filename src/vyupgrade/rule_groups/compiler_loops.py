"""Loops whose counter type the source compiler reported."""

from __future__ import annotations

import ast
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass, field

from ..analysis import infer_expr_type, is_integer_type
from ..constant_evaluation import eval_integer_binary, eval_integer_constant_expr
from ..models import Fix, IntegerConstant, LoopType
from ..rule_registry import RuleContext
from ..source import TextEdit, ast_offset, logical_statement_tokens, lone_cr_as_lf
from .numeric_types import integer_value_fits_type, is_unsigned_integer_type

# Python words of the same length, so positions in the parsed statement hold.
_PYTHON_WORDS = {
    "elif": "if  ",
    "log": "not",
    "extcall": "await  ",
    "staticcall": "await     ",
}

_SAME_TYPE_BUILTINS = frozenset(
    {
        "bitwise_and",
        "bitwise_not",
        "bitwise_or",
        "bitwise_xor",
        "max",
        "min",
        "unsafe_add",
        "unsafe_div",
        "unsafe_mul",
        "unsafe_sub",
    }
)


@dataclass(frozen=True)
class CompilerLoop:
    header: list[tokenize.TokenInfo]
    body: list[list[tokenize.TokenInfo]]
    evidence: LoopType

    @property
    def counter(self) -> tokenize.TokenInfo:
        return self.header[1]

    def follows_counter(self, *words: str | None) -> bool:
        return [token.string for token in self.header[2 : 2 + len(words)]] == list(words)


def compiler_loops(rule_context: RuleContext) -> list[CompilerLoop]:
    """Pair the current loops with the compiler's; none are returned if any differs."""
    evidence = rule_context.compiler_facts.loop_types
    if not evidence:
        return []
    statements = list(logical_statement_tokens(rule_context.source))
    function = ""
    headers: list[tuple[str, int]] = []
    for index, tokens in enumerate(statements):
        if tokens[0].string == "def":
            function = tokens[1].string
        elif tokens[0].string == "for":
            headers.append((function, index))
    if [(function, statements[index][1].string) for function, index in headers] != [
        (loop.function, loop.counter) for loop in evidence
    ]:
        return []
    return [
        CompilerLoop(statements[index], _body(statements, index), loop)
        for (_function, index), loop in zip(headers, evidence, strict=True)
    ]


def _body(
    statements: list[list[tokenize.TokenInfo]], header: int
) -> list[list[tokenize.TokenInfo]]:
    column = statements[header][0].start[1]
    end = header + 1
    while end < len(statements) and statements[end][0].start[1] > column:
        end += 1
    return statements[header + 1 : end]


def declared_constants(rule_context: RuleContext) -> dict[str, IntegerConstant]:
    """Return the compiler's constants under the names the current source gives them."""
    renames = {fix.before: fix.after for fix in rule_context.prior_fixes if fix.rule == "VY016"}
    return {
        renames.get(name, name): constant
        for name, constant in rule_context.compiler_facts.integer_constants.items()
    }


@dataclass
class CounterOperands:
    """Constants cast to a counter's type, and the spans that settles for other casts."""

    casts: list[tuple[TextEdit, Fix]] = field(default_factory=list)
    # Neither these operands as a whole nor any piece of the frozen text may be cast.
    operands: list[tuple[int, int]] = field(default_factory=list)
    frozen: list[tuple[int, int]] = field(default_factory=list)

    def settles(self, edit: TextEdit) -> bool:
        return any(edit.start <= start and end <= edit.end for start, end in self.operands) or any(
            edit.start < end and start < edit.end for start, end in self.frozen
        )


def counter_operands(rule_context: RuleContext) -> CounterOperands:
    """Type every operand that a compiler-typed counter is combined with.

    Old compilers fold constants to bare numbers before they type a loop, so those
    operands all have the counter's type. Only a constant's declared type can differ.
    """
    operands = CounterOperands()
    for loop in compiler_loops(rule_context):
        if loop.follows_counter(":", loop.evidence.type, "in", "range", "("):
            for tokens in loop.body:
                if any(token.string == loop.counter.string for token in tokens):
                    _type_statement(rule_context, loop, tokens, operands)
    return operands


def _type_statement(
    rule_context: RuleContext,
    loop: CompilerLoop,
    tokens: list[tokenize.TokenInfo],
    operands: CounterOperands,
) -> None:
    source = lone_cr_as_lf(rule_context.source)
    offsets = rule_context.line_offsets
    first_line = tokens[0].start[0]
    start, end = (
        offsets[row - 1] + column for row, column in (tokens[0].start, tokens[-1].end)
    )
    python = source[:end]
    for token in tokens:
        if word := _PYTHON_WORDS.get(token.string):
            position = offsets[token.start[0] - 1] + token.start[1]
            python = python[:position] + word + python[position + len(word) :]
    python = python[start:] + ("\n    pass" if tokens[-1].string == ":" else "")
    try:
        tree = ast.parse(python)
    except SyntaxError:
        operands.frozen.append((start, end))
        return

    python_offsets = [0, *(offset - start for offset in offsets[first_line:])]

    def span(node: ast.expr) -> tuple[int, int]:
        assert node.end_lineno is not None and node.end_col_offset is not None
        return (
            start + ast_offset(python, python_offsets, node.lineno, node.col_offset),
            start + ast_offset(python, python_offsets, node.end_lineno, node.end_col_offset),
        )

    counter_type = loop.evidence.type
    assert counter_type is not None
    constants = declared_constants(rule_context)
    values = {name: constant.value for name, constant in constants.items()}
    for group in _operand_groups(tree):
        leaves = list(_leaves(group))
        if not any(isinstance(leaf, ast.Name) and leaf.id == loop.counter.string for leaf in leaves):
            continue
        operands.operands.extend(span(leaf) for leaf in leaves if isinstance(leaf, ast.expr))
        for part, types in _constant_parts(group, constants):
            part_start, part_end = span(part)
            operands.frozen.append((part_start, part_end))
            before = source[part_start:part_end]
            value = _folded_value(part, values)
            # A step outside the declared type fails in the target, though the old
            # compiler folded it.
            if len(types) == 1 and _steps_fit(part, min(types), values):
                if types == {counter_type}:
                    continue
                after = f"convert({before}, {counter_type})"
            elif types and value is not None:
                after = str(value)
            else:
                continue
            operands.casts.append(
                (
                    TextEdit(part_start, part_end, after),
                    Fix(
                        "VY052",
                        first_line + part.lineno - 1,
                        "gave constant the loop counter's type",
                        before,
                        after,
                    ),
                )
            )


def _operands(node: ast.AST) -> list[ast.expr]:
    """Return the operands that must have one type, if the node has any."""
    if isinstance(node, ast.BinOp) and not isinstance(node.op, (ast.Pow, ast.LShift, ast.RShift)):
        return [node.left, node.right]
    if isinstance(node, ast.UnaryOp) and not isinstance(node.op, ast.Not):
        return [node.operand]
    if isinstance(node, ast.Compare) and not isinstance(node.ops[0], (ast.In, ast.NotIn)):
        return [node.left, *node.comparators]
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _SAME_TYPE_BUILTINS
    ):
        return node.args
    return []


def _leaves(node: ast.AST) -> Iterator[ast.AST]:
    operands = _operands(node)
    if not operands:
        yield node
    for operand in operands:
        # A comparison's result is a bool, whatever its operands are.
        if isinstance(operand, ast.Compare):
            yield operand
        else:
            yield from _leaves(operand)


def _operand_groups(tree: ast.AST) -> Iterator[ast.AST]:
    yield tree
    for leaf in _leaves(tree):
        inner = [leaf] if leaf is not tree and _operands(leaf) else ast.iter_child_nodes(leaf)
        for node in inner:
            yield from _operand_groups(node)


def _constant_parts(
    node: ast.AST, constants: dict[str, IntegerConstant]
) -> Iterator[tuple[ast.expr, set[str]]]:
    types = _constant_types(node, constants)
    if types is not None and isinstance(node, ast.expr):
        yield node, types
        return
    for operand in _operands(node):
        yield from _constant_parts(operand, constants)


def _constant_types(node: ast.AST, constants: dict[str, IntegerConstant]) -> set[str] | None:
    """Return the types declared inside a constant expression, or None if it isn't one."""
    if isinstance(node, ast.Constant):
        return set() if type(node.value) is int else None
    if isinstance(node, ast.Name):
        return {constants[node.id].type} if node.id in constants else None
    if isinstance(node, ast.Compare):
        return None
    operands = _operands(node)
    if isinstance(node, ast.BinOp) and not operands:
        operands = [node.left, node.right]
    if operands:
        types = [_constant_types(operand, constants) for operand in operands]
        if any(found is None for found in types):
            return None
        # A shift has its left operand's type.
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.LShift, ast.RShift)):
            return types[0]
        return set().union(*types)
    if isinstance(node, ast.Call) and all(
        isinstance(argument, ast.Constant)
        or (isinstance(argument, ast.Name) and is_integer_type(argument.id))
        or _constant_types(argument, constants) is not None
        for argument in node.args
    ):
        if isinstance(node.func, ast.Name) and node.func.id == "shift":
            types = _constant_types(node.args[0], constants)
            return None if types is None else types | {"uint256"}
        call_type = infer_expr_type(ast.unparse(node), {})
        return {call_type} if call_type is not None and is_integer_type(call_type) else None
    return None


def _folded_value(node: ast.expr, values: dict[str, int]) -> int | None:
    operands: list[ast.expr] = []
    if isinstance(node, ast.BinOp):
        operands = [node.left, node.right]
    elif isinstance(node, ast.UnaryOp):
        operands = [node.operand]
    elif isinstance(node, ast.Call):
        operands = node.args
    known = [
        value for operand in operands if (value := _folded_value(operand, values)) is not None
    ]
    if not operands or len(known) < len(operands):
        return eval_integer_constant_expr(ast.unparse(node), values)
    if isinstance(node, ast.BinOp):
        return eval_integer_binary(type(node.op).__name__, *known)
    if isinstance(node, ast.UnaryOp):
        return -known[0] if isinstance(node.op, ast.USub) else None
    match ast.unparse(node.func), known:
        case "max", _:
            return max(known)
        case "min", _:
            return min(known)
        case "bitwise_and", [left, right]:
            return left & right
        case "bitwise_or", [left, right]:
            return left | right
        case "bitwise_xor", [left, right]:
            return left ^ right
        case "bitwise_not", [value]:
            return 2**256 - 1 - value
        case "shift", [value, bits] if value >= 0 and abs(bits) <= 256:
            return (value << bits) % 2**256 if bits >= 0 else value >> -bits
    return None


def _steps_fit(part: ast.expr, type_name: str, values: dict[str, int]) -> bool:
    steps = [step for step in ast.walk(part) if isinstance(step, ast.expr)]
    # Unsigned types have no negation, even of zero.
    if is_unsigned_integer_type(type_name) and any(isinstance(s, ast.UnaryOp) for s in steps):
        return False
    # An unknown step, such as `len(b"abc")`, has the type the target gives it.
    folded = (_folded_value(step, values) for step in steps)
    return all(value is None or integer_value_fits_type(value, type_name) for value in folded)
