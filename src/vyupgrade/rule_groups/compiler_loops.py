"""Loops whose counter type the source compiler reported."""

from __future__ import annotations

import ast
import tokenize
from collections.abc import Iterator
from dataclasses import dataclass, field

from ..constant_evaluation import eval_integer_constant_expr
from ..models import Fix, LoopType
from ..rule_registry import RuleContext
from ..source import TextEdit, ast_offset, logical_statement_tokens, lone_cr_as_lf
from .numeric_types import integer_value_fits_type

# Python words of the same length, so positions in the parsed statement hold.
_PYTHON_WORDS = {
    "elif": "if  ",
    "log": "not",
    "extcall": "await  ",
    "staticcall": "await     ",
}

_SAME_TYPE_BUILTINS = frozenset(
    {"max", "min", "unsafe_add", "unsafe_div", "unsafe_mul", "unsafe_sub"}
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
    evidence = rule_context.compiler_facts.loop_types or ()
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


@dataclass
class CounterOperands:
    """Constants cast to a counter's type, and the spans no other cast may touch."""

    casts: list[tuple[TextEdit, Fix]] = field(default_factory=list)
    settled: list[tuple[int, int]] = field(default_factory=list)

    def settles(self, edit: TextEdit) -> bool:
        return any(edit.start < end and start < edit.end for start, end in self.settled)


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
        operands.settled.append((start, end))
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
    constants = rule_context.compiler_facts.integer_constants
    values = {name: constant.value for name, constant in constants.items()}
    for group in _operand_groups(tree):
        names = [leaf for leaf in _leaves(group) if isinstance(leaf, ast.Name)]
        if loop.counter.string not in {name.id for name in names}:
            continue
        operands.settled.extend(span(name) for name in names)
        for part in _constant_parts(group, values):
            types = {
                constants[leaf.id].type for leaf in _leaves(part) if isinstance(leaf, ast.Name)
            }
            value = eval_integer_constant_expr(ast.unparse(part), values)
            if types <= {counter_type} or value is None:
                continue
            part_start, part_end = span(part)
            before = source[part_start:part_end]
            # A step outside the declared type fails in the target, though the old
            # compiler folded it.
            after = (
                f"convert({before}, {counter_type})"
                if len(types) == 1 and _every_step_fits(part, min(types), values)
                else str(value)
            )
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


def _constant_parts(node: ast.AST, values: dict[str, int]) -> Iterator[ast.expr]:
    if isinstance(node, ast.expr) and all(
        type(leaf.value) is int if isinstance(leaf, ast.Constant)
        else isinstance(leaf, ast.Name) and leaf.id in values
        for leaf in _leaves(node)
    ):
        yield node
        return
    for operand in _operands(node):
        yield from _constant_parts(operand, values)


def _every_step_fits(part: ast.expr, type_name: str, values: dict[str, int]) -> bool:
    steps = (
        eval_integer_constant_expr(ast.unparse(step), values)
        for step in ast.walk(part)
        if isinstance(step, ast.expr)
    )
    return all(value is not None and integer_value_fits_type(value, type_name) for value in steps)
