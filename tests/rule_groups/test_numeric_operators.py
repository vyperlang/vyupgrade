from __future__ import annotations

import pytest

from vyupgrade.models import CompilerFacts
from vyupgrade.rules import apply_rules
from vyupgrade.versions import VyperVersion


def test_block_difficulty_alias_is_rewritten_when_crossing_0_3_7(config) -> None:
    source = """# @version 0.3.6
@external
def f() -> uint256:
    return block.difficulty
"""

    result = apply_rules(source, config(target_version="0.3.7"))

    assert "block.prevrandao" in result.source
    assert "block.difficulty" not in result.source
    assert any(fix.rule == "VY220" for fix in result.fixes)


def _rewrite(config, version: str, body: str, compiler: str | None = None, **settings):
    source = f"# @version {version}\n@external\ndef f():\n    {body}\n"
    facts = CompilerFacts(compiler_version=VyperVersion(compiler) if compiler else None)
    settings = config(**{"target_version": "0.4.3", **settings})
    return apply_rules(source, settings, compiler_facts=facts)


@pytest.mark.parametrize(
    ("version", "compiler", "body", "expected"),
    [
        (
            "0.3.10", "0.3.10", "x: uint256 = block.prevrandao % 10",
            "x: uint256 = convert(block.prevrandao, uint256) % 10",
        ),
        (
            "0.3.10", "0.3.10", "x: uint256 = block.prevrandao / 10",
            "x: uint256 = convert(block.prevrandao, uint256) // 10",
        ),
        (
            "0.3.10", "0.3.10", "x: int256 = convert(block.prevrandao, int256)",
            "x: int256 = convert(convert(block.prevrandao, uint256), int256)",
        ),
        (
            "0.3.10", "0.3.10", "x: bytes32 = convert(block.prevrandao, bytes32)",
            "x: bytes32 = block.prevrandao",
        ),
        (
            "0.3.3", "0.3.3", "x: uint256 = block.difficulty",
            "x: uint256 = convert(block.prevrandao, uint256)",
        ),
        (
            ">=0.3.3", "0.4.3", "x: uint256 = block.difficulty",
            "x: uint256 = convert(block.prevrandao, uint256)",
        ),
    ],
)
def test_prevrandao_keeps_its_uint256_value(
    config, version: str, compiler: str, body: str, expected: str
) -> None:
    result = _rewrite(config, version, body, compiler)

    assert f"    {expected}\n" in result.source
    assert apply_rules(result.source, config(target_version="0.4.3")).source == result.source


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("block . difficulty", "convert(block . prevrandao, uint256)"),
        ("(block).difficulty", "convert((block).prevrandao, uint256)"),
        ("((block.difficulty))", "convert(((block.prevrandao)), uint256)"),
        ("f(block.difficulty)", "f(convert(block.prevrandao, uint256))"),
        (
            "(block.  # seed\n        difficulty)",
            "convert((block.  # seed\n        prevrandao), uint256)",
        ),
        (
            "convert((block).difficulty, int256)",
            "convert(convert((block).prevrandao, uint256), int256)",
        ),
        ("convert(block.difficulty, uint256,)", "convert(block.prevrandao, uint256,)"),
        ("convert(block .difficulty, uint256)", "convert(block .prevrandao, uint256)"),
        ("(convert)((block.difficulty), (uint256))", "(convert)((block.prevrandao), (uint256))"),
        (
            "convert(block.difficulty,  # a, b\n        uint256)",
            "convert(block.prevrandao,  # a, b\n        uint256)",
        ),
        (
            "convert((block.difficulty), bytes32)",
            "convert(convert((block.prevrandao), uint256), bytes32)",
        ),
        (
            "convert(block.difficulty,  # seed\n        bytes32)",
            "convert(convert(block.prevrandao, uint256),  # seed\n        bytes32)",
        ),
    ],
)
def test_difficulty_is_converted_in_every_spelling(config, before: str, after: str) -> None:
    result = _rewrite(config, "0.3.3", f"x = {before}", "0.3.3")

    assert f"    x = {after}\n" in result.source
    assert not result.diagnostics


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("return(block.prevrandao)", "return convert((block.prevrandao), uint256)"),
        ("return(block.prevrandao) / 2", "return convert((block.prevrandao), uint256) // 2"),
        ("return(block).prevrandao", "return convert((block).prevrandao, uint256)"),
        (
            "return (block.  # seed\n        prevrandao) / 10",
            "return convert((block.  # seed\n        prevrandao), uint256) // 10",
        ),
        (
            "return 10 / (\n        block.prevrandao)",
            "return 10 // convert((\n        block.prevrandao), uint256)",
        ),
    ],
)
def test_converted_prevrandao_fits_its_statement(config, before: str, after: str) -> None:
    result = _rewrite(config, "0.3.10", before, "0.3.10")

    assert f"    {after}\n" in result.source


@pytest.mark.parametrize(
    ("version", "compiler", "body", "flagged"),
    [
        (">=0.3.10", "0.4.3", "x: bytes32 = block.prevrandao", True),
        (">=0.3.10", "0.4.0b6", "x: bytes32 = block.prevrandao", True),
        ("0.3.10", None, "x: uint256 = block.prevrandao", True),
        ("0.3.10", None, "x: int256 = convert((block).prevrandao, int256)", True),
        (">=0.3.10", "0.4.3", "x: uint256 = convert(block.prevrandao, uint256)", False),
        ("0.3.10", "0.3.10", "x: uint256 = block.difficulty", False),
        ("0.3.10", "0.3.10", 'x: String[16] = "block.prevrandao"  # block.prevrandao', False),
    ],
)
def test_prevrandao_is_kept_without_evidence_of_a_uint256(
    config, version: str, compiler: str | None, body: str, flagged: bool
) -> None:
    result = _rewrite(config, version, body, compiler)

    assert f"    {body}\n" in result.source
    assert any(diagnostic.rule == "VYD010" for diagnostic in result.diagnostics) is flagged


@pytest.mark.parametrize(
    "line",
    [
        "import block.prevrandao as Beacon",
        "from block.prevrandao import Beacon",
        "import block.difficulty as Beacon",
    ],
)
def test_import_path_named_like_a_block_member_is_kept(config, line: str) -> None:
    facts = CompilerFacts(compiler_version=VyperVersion("0.3.3"))
    source = f"# @version 0.3.3\n{line}\n"

    result = apply_rules(source, config(target_version="0.4.3"), compiler_facts=facts)

    assert f"{line}\n" in result.source
    assert not any(diagnostic.rule == "VYD010" for diagnostic in result.diagnostics)


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"ignore": frozenset({"VY220"})}, "block.difficulty"),
        ({"ignore": frozenset({"VY135"})}, "block.prevrandao"),
        ({"select": frozenset({"VY135"})}, "block.difficulty"),
        ({"target_version": "0.3.10"}, "block.prevrandao"),
    ],
)
def test_difficulty_is_converted_only_with_its_rename(config, settings, expected: str) -> None:
    result = _rewrite(config, "0.3.3", "x: uint256 = block.difficulty", "0.3.3", **settings)

    assert f"    x: uint256 = {expected}\n" in result.source


def test_unary_plus_and_numeric_not_rewrite_when_crossing_0_3_8(config) -> None:
    source = """# @version 0.3.7
@external
def f(amount: uint256, ok: bool) -> bool:
    x: uint256 = +amount
    if not amount:
        return ok
    return not ok
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "x: uint256 = amount" in result.source
    assert "if amount == 0:" in result.source
    assert "return not ok" in result.source
    assert {fix.rule for fix in result.fixes} >= {"VY230", "VY231"}


def test_unary_plus_after_augmented_assignment_is_rewritten(config) -> None:
    source = """# @version 0.3.7
liquidity: uint256

@external
def f(new_balance: uint256):
    self.liquidity += + new_balance
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "self.liquidity += new_balance" in result.source
    assert any(fix.rule == "VY230" for fix in result.fixes)


def test_line_leading_binary_plus_is_preserved_in_tuple_sum(config) -> None:
    source = """# @version 0.3.7
@external
def f(a: uint256, b: uint256) -> uint256:
    return (
        a
        + b
    )
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "        + b" in result.source
    assert not any(fix.rule == "VY230" for fix in result.fixes)


def test_line_leading_binary_plus_is_preserved_after_backslash(config) -> None:
    source = """# @version 0.3.7
@external
def f(a: uint256, b: uint256) -> uint256:
    total: uint256 = a \\
        + b
    return total
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "        + b" in result.source
    assert not any(fix.rule == "VY230" for fix in result.fixes)


def test_line_leading_unary_plus_after_open_paren_is_rewritten(config) -> None:
    source = """# @version 0.3.7
@external
def f(a: uint256) -> uint256:
    return (
        + a
    )
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "        a" in result.source
    assert any(fix.rule == "VY230" for fix in result.fixes)


def test_numeric_not_unknown_type_is_diagnostic_only(config) -> None:
    source = """# @version 0.3.7
@external
def f():
    if not amount:
        pass
"""

    result = apply_rules(source, config(target_version="0.3.8"))

    assert "if not amount:" in result.source
    assert any(diag.rule == "VYD013" for diag in result.diagnostics)
