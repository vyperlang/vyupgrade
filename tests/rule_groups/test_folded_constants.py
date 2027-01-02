import pytest

from vyupgrade.rules import apply_rules

CONSTANTS = """
SMALL: constant(uint8) = 100
SIGNED: constant(int8) = 100
WIDE: constant(uint256) = 7
TWO: constant(int256) = 2
THREE: constant(int256) = 3
SEVEN: constant(int256) = 7
UNKNOWN: constant(uint256) = as_wei_value(7, "wei")
LIST: constant(uint8[2]) = [100, 2]
INVERTED: constant(uint256) = ~5 % 3
WIDE_LIST: constant(uint256[2]) = [10, 20]
INVERTED_LIST: constant(uint256[2]) = [~5 % 3, 2]
struct Pair:
    a: uint256
    b: uint256
INVERTED_BOOL: constant(bool) = ~0 < 5
INVERTED_PAIR: constant(Pair) = Pair({a: ~5 % 3, b: 2})
EARLY: constant(uint256) = LATE + 1
LATE: constant(uint256) = ~5 % 3
"""


def _migrated_line(config, line: str, version: str) -> str:
    source = f"""# @version {version}
{CONSTANTS}
x: uint256

@external
def f(n: uint8, i: int256, u: uint256) -> int256:
    {line}
    return 0
"""
    result = apply_rules(source, config())
    assert apply_rules(result.source, config()).source == result.source
    return result.source.split("-> int256:\n")[1].removesuffix("    return 0\n").strip()


@pytest.mark.parametrize(
    ("version", "line", "expected"),
    [
        # A variable keeps its width, so its arithmetic still reverts.
        ("0.3.1", "assert 1 <= (n * WIDE)", "assert 1 <= (n * convert(WIDE, uint8))"),
        ("0.3.10", "assert 1 <= (n * (WIDE + 1))", "assert 1 <= (n * (convert(WIDE, uint8) + 1))"),
        ("0.3.10", "assert 1 <= (n * UNKNOWN)", "assert 1 <= (n * convert(UNKNOWN, uint8))"),
        # So does one in a one-line `if`.
        ("0.3.1", "if 1 <= (n * WIDE): self.x = 1", "if 1 <= (n * convert(WIDE, uint8)): self.x = 1"),
        # A part below zero was folded, so the whole operand is cast.
        (
            "0.3.10",
            "self.x *= (TWO - max(THREE, 3)) + max(SEVEN, TWO)",
            "self.x *= convert((TWO - max(THREE, 3)) + max(SEVEN, TWO), uint256)",
        ),
        # No cast keeps the number of an operand with two types, one step of which is too big.
        ("0.3.10", "assert n <= SMALL * 3 - (WIDE + 93)", "assert n <= 200"),
        # Numbers alone had the smallest type that holds them, here int8.
        (
            "0.3.10",
            "return convert((SMALL + 0 if i > 0 and n == SMALL else 3) + 100, int256)",
            "return convert((100 if i > 0 and n == SMALL else 3) + 100, int256)",
        ),
        (
            "0.3.10",
            "assert 1 <= (n + len(b'ab') * (WIDE + 0))",
            "assert 1 <= (n + convert(len(b'ab') * (WIDE + 0), uint8))",
        ),
        # A cast for an index doesn't undo the number that holds its element.
        ("0.3.10", "assert (127 * LIST[TWO - 1]) >= SMALL", "assert (254) >= 100"),
        # Numbers that need no cast don't keep the product from being corrected.
        (
            "0.3.1",
            "assert 1 <= (n * WIDE) and 1 + 1 == 2",
            "assert 1 <= (n * convert(WIDE, uint8)) and 1 + 1 == 2",
        ),
        # `~7` was 2**256 - 8 from 0.3.8, and -8 before.
        ("0.3.10", "self.x *= (TWO - max(THREE, 3)) + (~SEVEN & 15)", "self.x *= 7"),
        ("0.3.7", "assert i < ~SEVEN + WIDE", "assert i < (-1)"),
    ],
)
def test_constants_take_the_type_beside_them(config, version, line, expected) -> None:
    assert _migrated_line(config, line, version) == expected


@pytest.mark.parametrize(
    ("version", "line", "unchanged"),
    [
        # The width of the sum isn't known, so the condition isn't corrected on its own.
        (
            "0.3.10",
            "return convert((len(method_id('f()')) if i > 0 and n == SMALL else 0) + 127, int256)",
            "convert(SMALL, int256)",
        ),
        # A folded call doesn't tell the type of the constants beside it.
        ("0.3.10", "t: int256 = 1 if unsafe_add(SMALL + 0, len(uint2str(1))) > 0 else 0", "convert(SMALL, int256)"),
        # Before 0.3.4, numbers alone had 256 bits.
        ("0.3.3", "t: int256 = 1 if unsafe_add(SMALL + 0, 50) > 0 else 0", "convert(SMALL, int256)"),
        ("0.3.3", "q: uint8 = unsafe_mul(SIGNED + 0, 7) + LIST[0]", "convert(SIGNED, uint256)"),
        # The target would read another element, or fail below zero.
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + LIST[max(~0, 1)]", "convert(THREE, uint256)"),
        ("0.3.10", "self.x *= (TWO - max(THREE, 3)) + LIST[TWO - 3 + 2]", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + INVERTED", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + WIDE_LIST[INVERTED % 3]", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + 3 + INVERTED_LIST[u] % 3", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + THREE + convert(INVERTED_BOOL, uint256)", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + THREE + u + INVERTED_PAIR.a", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + THREE + u + EARLY", "convert(THREE, uint256)"),
        ("0.3.7", "self.x *= (TWO - max(THREE, 3)) + THREE + u + ~5 % as_wei_value(3, 'wei')", "convert(THREE, uint256)"),
        ("0.3.3", "self.x *= (TWO - max(THREE, 3)) + THREE + WIDE_LIST[convert(unsafe_mul(100, 3), uint128) % 3]", "convert(THREE, uint256)"),
    ],
)
def test_unknown_widths_keep_casts_that_the_target_refuses(config, version, line, unchanged) -> None:
    assert unchanged in _migrated_line(config, line, version)


@pytest.mark.parametrize(
    "declaration",
    [
        "A: constant(uint8) = convert()",
        f"A: constant(uint{2**64}) = 1",
        f"A: constant(uint{'9' * 4301}) = 1",
        f"A: constant(uint8) = max_value(uint{'9' * 4301})",
        f"A: constant(uint8[0x{'f' * 4000}]) = [1]",
        "L: constant(uint256[1]) = [1]\nA: constant(uint256) = B\nB: constant(uint256) = A + 1\nA: constant(uint256) = L[0]",
        f"A: constant(uint256) = {'max(' * 180}1{', 1)' * 180}",
        f"A: constant(uint256[{'(1 < ' * 195}1{')' * 195}]) = [1]",
    ],
)
def test_invalid_constants_are_left_to_the_compiler(config, declaration) -> None:
    source = f"# @version 0.3.10\n{declaration}\n"

    assert declaration in apply_rules(source, config()).source
