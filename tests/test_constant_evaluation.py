import ast

import pytest

from vyupgrade.constant_evaluation import folded_value
from vyupgrade.rule_groups.numeric_constant_helpers import eval_integer_constant_expr, integer_constant_values


@pytest.mark.parametrize(("expression", "expected"), [
    ("max_value(int128)", 2**127 - 1), ("min_value(int8)", -128),
    ("max_value(uint8)", 255), ("min_value(uint8)", 0),
    ("-5 // 3", -1), ("5 // -3", -1), ("-5 // -3", 1),
    ("-5 % 3", -2), ("5 % -3", 2), ("-5 % -3", -2),
    ("2**256 - 1", 2**256 - 1),
])
def test_fallback_uses_vyper_integer_semantics(expression, expected):
    assert eval_integer_constant_expr(expression, {}) == expected


@pytest.mark.parametrize("expression", [
    "2 ** 1000000000", "2 ** -1", "2**1024", "1 // 0", "1 % 0",
    "True", "max_value(int7)", "max_value(int264)", "max_value(int8, x=1)",
    "1+" * 300 + "1", "unknown(1)", "max_value(bytes32)",
])
def test_fallback_fails_closed_and_bounds_work(expression):
    assert eval_integer_constant_expr(expression, {}) is None


@pytest.mark.parametrize(("expression", "expected"), [
    ("max(A, 5) - min(A, 5)", 2), ("abs(0 - A)", 3), ("len(b'abc') + len('ab')", 5),
    ("bitwise_xor(A, 1) | 8", 10), ("bitwise_not(0)", 2**256 - 1),
    ("shift(A, 2)", 12), ("shift(A, -1)", 1), ("1 << 256", 0), ("~A", 2**256 - 4), ("len(A)", None),
])
def test_folded_value_includes_builtins_and_bit_operators(expression, expected):
    assert folded_value(ast.parse(expression, mode="eval").body, {"A": 3}, signed_invert=False) == expected


def test_folded_invert_was_signed_before_0_3_8():
    assert folded_value(ast.parse("~A & 15", mode="eval").body, {"A": 3}, signed_invert=True) == 12
    assert folded_value(ast.parse("~A", mode="eval").body, {"A": 3}, signed_invert=True) == -4


def test_compiler_constant_evidence_takes_precedence():
    ast = {"ast_type": "Module", "body": [{
        "ast_type": "VariableDecl", "is_constant": True,
        "target": {"ast_type": "Name", "id": "VALUE"},
        "value": {"ast_type": "Int", "value": 7},
    }]}
    assert integer_constant_values("VALUE: constant(int128) = 3\n", ast) == {"VALUE": 7}
