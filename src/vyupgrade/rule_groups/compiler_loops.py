"""Loops whose counter type the source compiler reported."""

from __future__ import annotations

import ast
import math
import re
import tokenize
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass, field
from fractions import Fraction
from itertools import takewhile

from ..analysis import is_integer_type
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
        "pow_mod256",
        "uint256_addmod",
        "uint256_mulmod",
        "unsafe_add",
        "unsafe_div",
        "unsafe_mul",
        "unsafe_sub",
    }
)
# Old compilers fold these to bare numbers; in the target they have a type of their own.
_FOLDED_BUILTIN_TYPES = {
    "abs": "int256",
    "as_wei_value": "uint256",
    "bitwise_and": "uint256",
    "bitwise_not": "uint256",
    "bitwise_or": "uint256",
    "bitwise_xor": "uint256",
    "ceil": "int256",
    "floor": "int256",
    "len": "uint256",
    "pow_mod256": "uint256",
    "shift": "uint256",
    "uint256_addmod": "uint256",
    "uint256_mulmod": "uint256",
}
_WEI_UNITS = {
    unit: 10**power
    for power, units in {
        0: "wei",
        3: "babbage femtoether kwei",
        6: "lovelace mwei picoether",
        9: "gwei nanoether shannon",
        12: "microether szabo",
        15: "finney milliether",
        18: "ether",
        21: "grand kether",
    }.items()
    for unit in units.split()
}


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


@dataclass(frozen=True)
class _Statement:
    indent: int
    tokens: list[tokenize.TokenInfo]


def compiler_loops(rule_context: RuleContext) -> list[CompilerLoop]:
    """Pair the current loops with the compiler's; none are returned if any differs."""
    evidence = rule_context.compiler_facts.loop_types
    if not evidence:
        return []
    statements = [
        statement
        for tokens in logical_statement_tokens(rule_context.source)
        for statement in _split_one_line_block(tokens)
    ]
    function = ""
    headers: list[tuple[str, int]] = []
    for index, statement in enumerate(statements):
        if statement.tokens[0].string == "def":
            function = statement.tokens[1].string
        elif statement.tokens[0].string == "for":
            headers.append((function, index))
    if [(function, statements[index].tokens[1].string) for function, index in headers] != [
        (loop.function, loop.counter) for loop in evidence
    ]:
        return []
    return [
        CompilerLoop(statements[index].tokens, _body(statements, index), loop)
        for (_function, index), loop in zip(headers, evidence, strict=True)
    ]


def _split_one_line_block(tokens: list[tokenize.TokenInfo]) -> list[_Statement]:
    """Split a one-line `for` or `else`, which Python can't parse alone, from its body."""
    indent = tokens[0].start[1]
    words = [token.string for token in tokens]
    depth = 0
    if words[0] in {"for", "else"}:
        # A counter's annotation has a colon of its own, before `in`.
        first = words.index("in") if words[0] == "for" and "in" in words else 0
        for index in range(first, len(words) - 1):
            if words[index] == ":" and not depth:
                return [
                    _Statement(indent, tokens[: index + 1]),
                    _Statement(indent + 1, tokens[index + 1 :]),
                ]
            depth += (words[index] in "([{") - (words[index] in ")]}")
    return [_Statement(indent, tokens)]


def _body(statements: list[_Statement], header: int) -> list[list[tokenize.TokenInfo]]:
    return [
        statement.tokens
        for statement in takewhile(
            lambda statement: statement.indent > statements[header].indent,
            statements[header + 1 :],
        )
    ]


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


def typed_range_loops(rule_context: RuleContext) -> list[CompilerLoop]:
    """Return the loops that were annotated with the compiler's counter type."""
    return [
        loop
        for loop in compiler_loops(rule_context)
        if loop.follows_counter(":", loop.evidence.type, "in", "range", "(")
    ]


def counter_operands(rule_context: RuleContext) -> CounterOperands:
    """Type every operand that a compiler-typed counter, or a conversion of it, is combined with.

    Old compilers fold constants to bare numbers before they type a loop, so those
    operands all have that one type. Only a constant's declared type can differ.
    """
    operands = CounterOperands()
    for loop in typed_range_loops(rule_context):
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

    constants = declared_constants(rule_context)
    values = {name: constant.value for name, constant in constants.items()}
    for group in _operand_groups(tree):
        leaves = list(_leaves(group))
        group_type = next(
            (known for leaf in leaves if (known := _counter_type(leaf, loop)) is not None), None
        )
        if group_type is None:
            continue
        operands.operands.extend(span(leaf) for leaf in leaves if isinstance(leaf, ast.expr))
        for part, value in _constant_parts(group, values):
            part_start, part_end = span(part)
            operands.frozen.append((part_start, part_end))
            types = _constant_types(part, constants)
            valid = len(types) == 1 and _is_valid(part, min(types), values)
            if (
                not types
                or (valid and types == {group_type})
                or not integer_value_fits_type(value, group_type)
            ):
                continue
            before = source[part_start:part_end]
            after = f"convert({before}, {group_type})" if valid else str(value)
            operands.casts.append(
                (
                    TextEdit(part_start, part_end, after),
                    Fix(
                        "VY052",
                        first_line + part.lineno - 1,
                        "gave constant the type of its loop counter operand",
                        before,
                        after,
                    ),
                )
            )


def _counter_type(leaf: ast.AST, loop: CompilerLoop) -> str | None:
    """Return the integer type of the counter or of a conversion of it."""
    match leaf:
        case ast.Name(id=loop.counter.string):
            return loop.evidence.type
        case ast.Call(func=ast.Name(id="convert"), args=[value, ast.Name(id=target)]) if (
            is_integer_type(target)
            and any(
                isinstance(node, ast.Name) and node.id == loop.counter.string
                for node in ast.walk(value)
            )
        ):
            return target
    return None


def _operands(node: ast.AST) -> list[ast.expr]:
    """Return the operands that must have one type, if the node has any."""
    if isinstance(node, ast.BinOp) and not isinstance(node.op, (ast.Pow, ast.LShift, ast.RShift)):
        return [node.left, node.right]
    if isinstance(node, ast.UnaryOp) and not isinstance(node.op, ast.Not):
        return [node.operand]
    match node:
        case ast.Compare(ops=[ast.In() | ast.NotIn()], comparators=[ast.List(elts=elements)]):
            return [node.left, *elements]
        case ast.Compare(ops=[ast.In() | ast.NotIn()]):
            return []
        case ast.Compare():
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


@dataclass(frozen=True)
class LineOperands:
    """Spans of a line's operands that can't stay as they are."""

    to_cast: list[tuple[int, int]]
    to_fold: list[tuple[int, int]]


def line_operands(
    line: str, infer_type: Callable[[str], str | None], constants: Collection[str]
) -> LineOperands:
    """Cast operands beside one of another type, fold those with only constants beside them.

    All of a line that Python can't parse is to cast.
    """
    statement = line.lstrip()
    indent = len(line) - len(statement)
    try:
        tree = ast.parse(
            re.sub(r"^elif\b|\blog\b", lambda word: _PYTHON_WORDS[word[0]], statement)
        )
    except SyntaxError:
        return LineOperands([(0, len(line))], [])

    def span(node: ast.expr) -> tuple[int, int]:
        assert node.end_col_offset is not None
        return (
            indent + ast_offset(statement, [0], 1, node.col_offset),
            indent + ast_offset(statement, [0], 1, node.end_col_offset),
        )

    operands = LineOperands([], [])
    for group in _operand_groups(tree):
        leaves = [leaf for leaf in _leaves(group) if isinstance(leaf, ast.expr)]
        texts = {
            line[slice(*span(node))]
            for leaf in leaves
            # A power, shift or conditional has the types of what it is made of.
            for node in (ast.walk(leaf) if isinstance(leaf, (ast.BinOp, ast.IfExp)) else [leaf])
            if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript, ast.Call))
        }
        types = {infer_type(text) or text for text in texts} | {
            _FOLDED_BUILTIN_TYPES[node.func.id]
            for node in ast.walk(group)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _FOLDED_BUILTIN_TYPES
        }
        names = [
            span(leaf)
            for leaf in leaves
            if isinstance(leaf, (ast.Name, ast.Attribute, ast.BinOp, ast.IfExp))
        ]
        only_constants = all(
            text in constants or text.startswith(("max_value", "min_value")) for text in texts
        )
        # The target refuses an assertion that it can fold to false, and gives
        # the arguments of an unsafe builtin a type by themselves.
        needs_type = isinstance(group, ast.Compare) or any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id.startswith("unsafe_")
            for node in ast.walk(group)
        )
        if len(types) > 1 or (only_constants and needs_type):
            operands.to_cast.extend(names)
        elif only_constants:
            operands.to_fold.extend(names)
    return operands


def _constant_parts(node: ast.AST, values: dict[str, int]) -> Iterator[tuple[ast.expr, int]]:
    """Yield the largest operands the old compiler folded, with their values."""
    if isinstance(node, ast.expr) and (value := _folded_value(node, values)) is not None:
        yield node, value
        return
    for operand in _operands(node):
        yield from _constant_parts(operand, values)


def _steps(node: ast.expr) -> Iterator[ast.expr]:
    yield node
    for operand in _folded_operands(node):
        yield from _steps(operand)


def _folded_operands(node: ast.expr) -> list[ast.expr]:
    match node:
        case ast.BinOp(left=left, right=right):
            return [left, right]
        case ast.UnaryOp(operand=operand):
            return [operand]
        case ast.Call(func=ast.Name(id="as_wei_value"), args=[amount, _]):
            return [amount] if _decimal(amount) is None else []
        case ast.Call(func=ast.Name(id=name), args=arguments) if name not in {
            "ceil",
            "floor",
            "len",
            "max_value",
            "min_value",
        }:
            return arguments
    return []


def _constant_types(part: ast.expr, constants: dict[str, IntegerConstant]) -> set[str]:
    types = set()
    for step in _steps(part):
        match step:
            case ast.Name(id=name):
                types.add(constants[name].type)
            case ast.Call(func=ast.Name(id="max_value" | "min_value"), args=[ast.Name(id=name)]):
                types.add(name)
            case ast.Call(func=ast.Name(id=name)) if name in _FOLDED_BUILTIN_TYPES:
                types.add(_FOLDED_BUILTIN_TYPES[name])
    return types


def is_bound_of_type(
    bound: str, type_name: str, constants: dict[str, IntegerConstant]
) -> bool:
    """Return whether the target accepts a bound that the old compiler folded as this type."""
    part = ast.parse(f"({bound}\n)", mode="eval").body
    if any(isinstance(step, ast.Name) and step.id not in constants for step in _steps(part)):
        return False
    values = {name: constant.value for name, constant in constants.items()}
    return _constant_types(part, constants) <= {type_name} and _is_valid(part, type_name, values)


def _is_valid(part: ast.expr, type_name: str, values: dict[str, int]) -> bool:
    """Return whether the target can evaluate every step of a constant part in one type."""
    for step in _steps(part):
        value = _folded_value(step, values)
        if value is None or not integer_value_fits_type(value, type_name):
            return False
        # Unsigned types have no negation, even of zero.
        if isinstance(step, ast.UnaryOp) and is_unsigned_integer_type(type_name):
            return False
    return True


def _folded_value(node: ast.expr, values: dict[str, int]) -> int | None:
    operands = _folded_operands(node)
    known = [
        value for operand in operands if (value := _folded_value(operand, values)) is not None
    ]
    if len(known) < len(operands):
        return None
    match node:
        case ast.BinOp(op=operator):
            # `/` between integers, where its operands' types aren't known yet.
            name = "FloorDiv" if isinstance(operator, ast.Div) else type(operator).__name__
            return eval_integer_binary(name, *known)
        case ast.UnaryOp(op=ast.USub()):
            return -known[0]
        case ast.Call(func=ast.Name(id="len"), args=[ast.Constant(value=bytes() | str() as text)]):
            return len(text)
        case ast.Call(func=ast.Name(id="ceil" | "floor" as name), args=[number]):
            decimal = _decimal(number)
            return None if decimal is None else getattr(math, name)(decimal)
        case ast.Call(
            func=ast.Name(id="as_wei_value"), args=[amount, ast.Constant(value=str() as unit)]
        ) if unit in _WEI_UNITS:
            return int((known[0] if known else _decimal(amount)) * _WEI_UNITS[unit])
        case ast.Call(func=ast.Name(id=name)) if operands:
            return _folded_call(name, known)
    return eval_integer_constant_expr(ast.unparse(node), values)


def _decimal(node: ast.expr) -> Fraction | None:
    """Read a decimal literal. With Vyper's ten places, a float this small has every digit."""
    try:
        number = ast.literal_eval(node)
    except ValueError:
        return None
    return Fraction(repr(number)) if isinstance(number, float) and abs(number) < 10**5 else None


def _folded_call(name: str, arguments: list[int]) -> int | None:
    match name, arguments:
        case "abs", [value]:
            return abs(value)
        case "max", _:
            return max(arguments)
        case "min", _:
            return min(arguments)
        case "bitwise_and", [left, right]:
            return left & right
        case "bitwise_or", [left, right]:
            return left | right
        case "bitwise_xor", [left, right]:
            return left ^ right
        case "bitwise_not", [value]:
            return 2**256 - 1 - value
        case "pow_mod256", [base, exponent] if exponent >= 0:
            return pow(base, exponent, 2**256)
        case "shift", [value, bits] if value >= 0 and abs(bits) <= 256:
            return (value << bits) % 2**256 if bits >= 0 else value >> -bits
        case "uint256_addmod", [left, right, modulus] if modulus:
            return (left + right) % modulus
        case "uint256_mulmod", [left, right, modulus] if modulus:
            return (left * right) % modulus
    return None
